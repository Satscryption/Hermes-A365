"""Hermes gateway platform adapter — Microsoft Agent 365.

Slice 19n ports the bridge runtime under ``Agent365Adapter``: the
FastAPI ``/api/messages`` route, JWT validation, idempotency dedupe,
serviceUrl host-suffix gate, and outbound user-FIC chain that have
been baking in ``hermes_a365.activity_bridge`` since slices 19a-19j
now live behind Hermes' ``BasePlatformAdapter`` lifecycle.

Inbound flow::

    A365 / MCP Platform
        → POST {tunnel}/api/messages
        → JWT validation (slice 19f, AAD-v2)
        → idempotency dedupe (slice 19i)
        → serviceUrl suffix gate (slice 19j)
        → MessageEvent → self.handle_message(event)
        → Hermes agent loop runs

Outbound flow::

    Hermes calls self.send(chat_id, content, metadata=...)
        → look up cached inbound activity for chat_id
        → render reply activity (text + optional Adaptive Card)
        → mint outbound user-FIC bearer (slice 19e)
        → POST {serviceUrl}/v3/conversations/{conv}/activities/{activity}

The plugin imports the existing bridge helpers from
``hermes_a365.activity_bridge`` rather than copy-pasting ~600 lines —
that module is the single source of truth for the inbound validation
+ outbound auth machinery, and stays intact for the legacy ``serve``
entry point operators may still be running.

Configuration in ``config.yaml``::

    gateway:
      platforms:
        agent365:
          enabled: true
          extra:
            slug: inbox-helper
            port: 3978
            host: 127.0.0.1                       # bind interface
            blueprint_client_secret: ""           # or via env
            generated_config_path: ""             # default cwd/a365.generated.config.json
            notice_delivery: private              # withhold ops notices off 1:1
            reactions_dispatch_agent_turn: false # #180 — record reactions only

Or via environment variables:

- ``A365_TENANT_ID`` — tenant the bridge serves
- ``A365_APP_ID`` — blueprint app id
- ``AA_INSTANCE_ID`` — agent instance id
- ``HERMES_BRIDGE_PORT`` — port for FastAPI (default 3978)
- ``A365_BLUEPRINT_CLIENT_SECRET`` — bootstrap credential for
  user-FIC chain (otherwise read from generated config)
- ``A365_AGENT_IDENTITY_IDS`` — optional comma-separated Entra
  agentIdentity app ids that may mint outbound tokens. Gateway
  fallback is ``extra.agent_identity_ids``. Unset means only the
  blueprint id is accepted.

The plugin imports the Hermes harness's ``BasePlatformAdapter`` at
module level. When running outside a Hermes process (CI / unit tests
in this repo), the test fixture ``tests/test_agent365_plugin.py``
inserts stub modules into ``sys.modules`` so the import resolves
without requiring the harness on PYTHONPATH.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import stat
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def _configure_plugin_logging() -> None:
    """Relax a too-strict ``hermes_a365`` logger without pinning verbosity.

    Hermes routes file logging through the root logger. Leave the package
    logger at ``NOTSET`` so it inherits ``logging.level`` on ``agent.log``.
    Only lower an explicit child level that is stricter than the root.
    """
    root = logging.getLogger()
    pkg = logging.getLogger("hermes_a365")
    if pkg.level == logging.NOTSET:
        return
    root_level = root.getEffectiveLevel()
    if pkg.level > root_level:
        pkg.setLevel(logging.DEBUG if root_level <= logging.DEBUG else logging.INFO)


def _turn_buffer_stage_logged(buf: dict[str, Any] | None, stage: str) -> bool:
    if not isinstance(buf, dict):
        return False
    logged = buf.get("_keepalive_stage_logged")
    if not isinstance(logged, set):
        logged = set()
        buf["_keepalive_stage_logged"] = logged
    if stage in logged:
        return True
    logged.add(stage)
    return False


def _log_turn_buffer_stage(
    buf: dict[str, Any] | None,
    chat_id: str,
    stage: str,
    message: str,
    *args: Any,
    level: int = logging.INFO,
) -> None:
    """Rate-limit keep-alive stage lines to once per buffer per stage."""
    if level == logging.INFO and _turn_buffer_stage_logged(buf, stage):
        return
    logger.log(level, message, *args)


# ---------------------------------------------------------------------------
# Hermes harness imports.
# ---------------------------------------------------------------------------

from gateway.config import Platform, PlatformConfig  # noqa: E402
from gateway.platforms.base import (  # noqa: E402
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from gateway.session import SessionSource, build_session_key  # noqa: E402

from hermes_a365 import invoke  # noqa: E402
from hermes_a365._common import quote_path_segment, validate_slug  # noqa: E402

# #19: secrets-at-rest provider. Fills a MISS only — env/config/
# generated-config values still win, so wiring it cannot change which
# credential a running deployment uses.
from hermes_a365.secrets_provider import (  # noqa: E402
    probe_provider as _probe_provider,
)
from hermes_a365.secrets_provider import (  # noqa: E402
    resolve_secret as _resolve_secret_at_rest,
)

# Plugin-local imports — these don't depend on the Hermes harness.
from .conversations import (  # noqa: E402
    ConversationRef,
    ConversationRegistry,
    ConversationSidecarError,
)


def _profile_env(name: str, default: str | None = None) -> str | None:
    """Read a credential without crossing a multiplex profile boundary.

    Secondary adapters are created inside Hermes' context-local secret scope.
    A scoped miss is authoritative and must not borrow the default profile's
    process environment. The default profile itself is intentionally
    constructed unscoped; when multiplexing is active, rebuild its isolated
    map from the active Hermes home rather than weakening that boundary.
    Standalone imports keep the legacy environment behavior when the Hermes
    API is unavailable.
    """
    try:
        from agent.secret_scope import UnscopedSecretError, get_secret
    except (ImportError, AttributeError):
        value = os.getenv(name)
        return value if value is not None else default

    try:
        value = get_secret(name, default)
    except UnscopedSecretError as scope_error:
        # Hermes normally installs a scope around every secondary profile.
        # Its default profile is constructed unscoped, but falling back to the
        # process environment while multiplexing is active weakens the very
        # isolation contract signalled by this exception. Rebuild that one
        # profile's authoritative map instead.
        try:
            from agent.secret_scope import (
                build_profile_secret_scope,
                is_multiplex_active,
            )
        except (ImportError, AttributeError):
            raise scope_error from None
        if not is_multiplex_active():
            raise scope_error
        value = build_profile_secret_scope(_active_hermes_home()).get(name, default)
    return value if value is not None else default


def _active_hermes_home() -> Path:
    """Return the context-local Hermes home, with a standalone fallback."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()).expanduser()
    except (ImportError, AttributeError):
        return Path(os.path.expanduser(os.getenv("HERMES_HOME") or "~/.hermes"))


def _multiplex_active() -> bool:
    """Return Hermes' multiplex state when that API is available."""
    try:
        from agent.secret_scope import is_multiplex_active

        return bool(is_multiplex_active())
    except (ImportError, AttributeError):
        return False


def _validate_profile_env_permissions(hermes_home: Path) -> None:
    """Reject a profile environment file readable by other local users."""
    path = hermes_home / ".env"
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        return
    except OSError as e:
        raise RuntimeError(f"cannot verify profile .env permissions: {e}") from e
    if mode & 0o077:
        raise RuntimeError(
            f"profile .env is group/world-readable (mode 0{mode:o}); chmod 600 {path}"
        )


_AGENT_TURN_LIFECYCLE: ContextVar[tuple[int, str, int, int, asyncio.Event] | None] = ContextVar(
    "agent365_agent_turn_lifecycle", default=None
)


@dataclass(frozen=True, slots=True)
class TurnAuthorityRecord:
    user_id: str
    conversation_id: str
    tenant_id: str
    session_key: str
    message_id: str
    reply_activity: dict[str, Any]
    adapter_id: int
    first_inbound_for_conversation: bool = False


class _UnboundTurnFrameType:
    __slots__ = ()


_UNBOUND_TURN_FRAME = _UnboundTurnFrameType()

_AGENT_TURN_FRAME: ContextVar[TurnAuthorityRecord | _UnboundTurnFrameType | None] = ContextVar(
    "agent365_agent_turn_frame",
    default=None,
)
_RUN_AGENT_FRAME_PATCHED = False
# Hermes snapshots ``streaming_overflow_limit()`` per stream-consumer task.
# Scope the raised cap with a ContextVar so concurrent non-personal turns
# never inherit a personal chat's budget (#184).
_STREAM_OVERFLOW_LIMIT: ContextVar[int | None] = ContextVar(
    "agent365_stream_overflow_limit", default=None
)
_STREAM_OVERFLOW_RESET_TOKEN: ContextVar[Token | None] = ContextVar(
    "agent365_stream_overflow_reset_token", default=None
)
_PERSIST_STATE_GUARD = threading.Lock()
_PERSIST_STATES: dict[str, dict[str, Any]] = {}
_MEDIA_STATE_GUARD = threading.Lock()
_MEDIA_STATES: dict[str, dict[str, Any]] = {}
_BRIDGE_PID_GUARD = threading.Lock()
_BRIDGE_PID_OWNERS: dict[str, str] = {}


def _bridge_pid_owner_key(path: Path) -> str:
    return str(path.expanduser().resolve(strict=False))


def _claim_bridge_pid_owner(path: Path, token: str) -> None:
    with _BRIDGE_PID_GUARD:
        _BRIDGE_PID_OWNERS[_bridge_pid_owner_key(path)] = token


def _bridge_pid_owner_current(path: Path) -> str | None:
    with _BRIDGE_PID_GUARD:
        return _BRIDGE_PID_OWNERS.get(_bridge_pid_owner_key(path))


def _release_bridge_pid_owner(path: Path, token: str) -> None:
    with _BRIDGE_PID_GUARD:
        key = _bridge_pid_owner_key(path)
        if _BRIDGE_PID_OWNERS.get(key) == token:
            _BRIDGE_PID_OWNERS.pop(key, None)


def _persist_state(path: Path) -> dict[str, Any]:
    key = str(path.expanduser().resolve(strict=False))
    return _PERSIST_STATES.setdefault(
        key,
        {
            "lock": threading.Lock(),
            "next": 0,
            "written": 0,
            "owner_next": 0,
            "current_owner": 0,
            "handoff_owner": 0,
            "handoff_cutoff": 0,
            "pending": set(),
            "mutation_next": 0,
            "mutations": set(),
            "retired_owners": {},
        },
    )


def _claim_persist_owner(
    path: Path,
) -> tuple[dict[str, Any], int, int, int] | None:
    with _PERSIST_STATE_GUARD:
        state = _persist_state(path)
        if int(state["handoff_owner"]):
            return None
        previous_owner = int(state["current_owner"])
        state["owner_next"] += 1
        owner = int(state["owner_next"])
        state["handoff_owner"] = owner
        state["handoff_cutoff"] = state["next"]
        return (
            state,
            owner,
            int(state["handoff_cutoff"]),
            previous_owner,
        )


def _reserve_persist_sequence(path: Path, owner: int) -> tuple[dict[str, Any], int | None]:
    with _PERSIST_STATE_GUARD:
        state = _persist_state(path)
        current_owner = int(state["current_owner"])
        handoff_owner = int(state["handoff_owner"])
        if owner != current_owner:
            return state, None
        state["next"] += 1
        sequence = int(state["next"])
        state["pending"].add(sequence)
        if handoff_owner:
            state["handoff_cutoff"] = sequence
        return state, sequence


def _reserve_persist_mutation(path: Path, owner: int) -> tuple[dict[str, Any], int | None]:
    with _PERSIST_STATE_GUARD:
        state = _persist_state(path)
        if owner != int(state["current_owner"]):
            return state, None
        state["mutation_next"] += 1
        mutation = int(state["mutation_next"])
        state["mutations"].add(mutation)
        return state, mutation


def _promote_persist_mutation(state: dict[str, Any], mutation: int, owner: int) -> int | None:
    """Atomically turn a mutation lease into its post-mutation write order."""
    with _PERSIST_STATE_GUARD:
        state["mutations"].discard(mutation)
        if owner != int(state["current_owner"]):
            return None
        state["next"] += 1
        sequence = int(state["next"])
        state["pending"].add(sequence)
        if int(state["handoff_owner"]):
            state["handoff_cutoff"] = sequence
        return sequence


def _complete_persist_mutation(state: dict[str, Any], mutation: int) -> None:
    with _PERSIST_STATE_GUARD:
        state["mutations"].discard(mutation)


def _persist_write_is_admitted(state: dict[str, Any], owner: int, sequence: int) -> bool:
    with _PERSIST_STATE_GUARD:
        return owner == int(state["current_owner"]) or sequence <= int(state["handoff_cutoff"])


def _complete_persist_sequence(state: dict[str, Any], sequence: int) -> None:
    with _PERSIST_STATE_GUARD:
        state["pending"].discard(sequence)


def _registry_fingerprint(registry: ConversationRegistry) -> bytes:
    payload = json.dumps(
        registry.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).digest()


def _media_cache_state(path: Path) -> dict[str, Any]:
    key = str(path.expanduser().resolve(strict=False))
    with _MEDIA_STATE_GUARD:
        return _MEDIA_STATES.setdefault(
            key,
            {
                "lock": threading.Lock(),
                "reserved": 0,
                "inflight": set(),
                "leased": set(),
            },
        )


# Bridge helpers are imported lazily inside methods so missing optional
# extras (e.g. fastapi for `activity-bridge serve`) produce a clear runtime
# error rather than blowing up at gateway-load time.

# #76 — inbound Teams file/media. A file upload arrives as an attachment with
# this contentType and a ``content.downloadUrl`` (pre-authenticated); inline
# images arrive as ``image/*`` attachments whose ``contentUrl`` needs the bot's
# reply bearer. Downloaded media lands in the platform media cache and its local
# path goes into ``MessageEvent.media_urls`` for the gateway's auto-vision /
# document path (mirrors the whatsapp_cloud adapter). Copilot Chat sends no
# attachments (files unsupported there), so this is a no-op on CC turns.
_TEAMS_FILE_DOWNLOAD_INFO = "application/vnd.microsoft.teams.file.download.info"
# 25 MiB safety cap; the gateway enforces its own config-driven cap downstream.
_MAX_INBOUND_MEDIA_BYTES = 25 * 1024 * 1024
_MAX_INBOUND_ATTACHMENTS = 8
_MAX_INBOUND_ACTIVITY_MEDIA_BYTES = 50 * 1024 * 1024
_MEDIA_CACHE_QUOTA_BYTES = 256 * 1024 * 1024
_MEDIA_CACHE_TTL_SEC = 24 * 3600.0
_MAX_MEDIA_CACHE_FILES = 4096
_MEDIA_ACTIVITY_DEADLINE_SEC = 60.0

# #76c — outbound Teams file transfer. A local file is offered via a
# FileConsentCard; on Accept the user's ``fileConsent/invoke`` carries a
# pre-authenticated OneDrive ``uploadUrl`` we PUT the bytes to, then we confirm
# with a FileInfoCard. Personal (Teams 1:1) scope only — group/channel needs
# Graph (#76 slice d) and degrades to a text fallback here.
_FILE_CONSENT_CONTENT_TYPE = "application/vnd.microsoft.teams.card.file.consent"
_FILE_INFO_CONTENT_TYPE = "application/vnd.microsoft.teams.card.file.info"
_FILE_CONSENT_INVOKE = "fileConsent/invoke"
_FILE_CONSENT_DECLINED_NOTICE = "Declined — nothing uploaded."
# Single-PUT upload cap (the OneDrive session accepts one range for the whole
# file well above this); chunked upload for larger files is a follow-up.
_MAX_OUTBOUND_FILE_BYTES = 25 * 1024 * 1024
# Review-F3 — a FileConsentCard the user never answers is stale after this; the
# pending entry is also popped on accept/decline and bounded by _MAX_CORRELATOR_ENTRIES.
_PENDING_UPLOAD_TTL_SEC = 3600.0

# Review-F1/F2 — trust-boundary allowlists for file transfer (same #100 threat
# model: activity-body URLs are attacker-influencable). Inbound image
# ``contentUrl`` is served by the Bot Framework *connector* and receives the reply
# bearer, so it is pinned to the connector allowlist
# (``DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES``) via ``_is_safe_fetch_url``.
#
# R2-P1: SharePoint/OneDrive file hosts (inbound ``downloadUrl`` + outbound
# ``uploadUrl``) are NOT pinned by a ``.sharepoint.com`` suffix — that zone is
# CUSTOMER-registrable (Microsoft documents that a requested SharePoint domain may
# already belong to another tenant), so a suffix match would accept an
# attacker-owned tenant's upload session and exfiltrate the user's file. They must
# be pinned to the deployment's own tenant hosts, supplied EXACTLY via
# ``A365_FILE_HOST_ALLOWLIST`` (comma-separated, e.g.
# ``contoso.sharepoint.com,contoso-my.sharepoint.com``). Empty ⇒ fail-closed: file
# transfer is refused until the operator configures the tenant host(s).


def _is_safe_fetch_url(url: str, suffixes: tuple[str, ...]) -> bool:
    """Review-F1/F2: True iff ``url`` is an https URL on an allowlisted Microsoft
    host and NOT an IP literal — the precondition before we attach the reply bearer
    to an inbound image ``contentUrl``. Reuses the bridge's fail-closed
    ``_is_trusted_service_url`` shape-matcher (https + non-registrable suffix /
    exact-host pin), then rejects IP-literal hosts as defence-in-depth. Used for
    the *connector* allowlist only — NOT for SharePoint file hosts (see
    ``_is_allowed_file_host``). Fail-closed on anything malformed / off-allowlist."""
    bridge = _import_bridge()
    if not bridge._is_trusted_service_url(url, suffixes):
        return False
    try:
        host = (urlparse(url).hostname or "").rstrip(".")
    except ValueError:
        return False
    try:
        ipaddress.ip_address(host)
        return False  # a named allowlisted host is never an IP literal
    except ValueError:
        return True


def _is_allowed_file_host(url: str, allowed_hosts: tuple[str, ...]) -> bool:
    """R2-P1: True iff ``url`` is https and its hostname is an EXACT match for one
    of the operator-configured tenant SharePoint/OneDrive hosts. Exact-match (not
    suffix) because ``*.sharepoint.com`` is customer-registrable — a suffix match
    would accept an attacker-owned tenant's upload/download session. Empty
    ``allowed_hosts`` ⇒ False (fail-closed: file transfer disabled until
    configured)."""
    if not allowed_hosts:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return bool(host) and host in allowed_hosts


def _read_file_bounded(path: str, max_bytes: int) -> bytes | None:
    """R2-P2: read at most ``max_bytes`` from ``path`` through a single open
    descriptor, returning None if the file exceeds the cap (read ``max_bytes+1``
    and check) or can't be read. One fd + a hard bound closes the
    getsize()-then-read TOCTOU: the bytes returned are exactly what we hash and
    upload, and a file that grew past the cap is rejected rather than allocated
    unbounded."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError:
        return None
    if len(data) > max_bytes:
        return None
    return data


# #73(c)/#82 — bound the per-lifetime feedback / handoff-token correlator maps
# so a long-running gateway can't grow them without limit (feedback is
# default-on; unclicked handoff links are never popped). Oldest entry is
# dropped past the cap (dict preserves insertion order).
_MAX_CORRELATOR_ENTRIES = 2048
_MAX_FEEDBACK_TEXT_BYTES = 2048
_MAX_FEEDBACK_CACHE_BYTES = 256 * 1024
_CARD_CAPABILITY_TTL_SEC = 900.0

# #82 — one-time Copilot→Teams continuation. Same window as a card capability:
# an unclicked link cannot rebind a session after it expires.
_HANDOFF_TOKEN_TTL_SEC = 900.0
# Hermes refuses to pin a row the user explicitly ended, because
# ``switch_session`` reopens its target. These are the user-boundary reasons
# in ``gateway/run.py`` (``_USER_BOUNDARY_END_REASONS``) at the contract pin.
# Any ``ended_at`` is also refused — idle and compression ends included — so
# this adapter never asks the gateway to resurrect a closed row.
_HANDOFF_EXPLICIT_END_REASONS = frozenset(
    {"session_reset", "user_exit", "session_switch", "new_session"}
)


# L2 (#105): cap the per-lifetime "seen this chat" set so a long-running
# gateway can't grow it without limit. Generous — it only holds chat-id
# strings and drives first-message detection; over-cap eviction just re-treats
# an old chat as "first" once (one extra greeting).
_MAX_SEEN_INBOUNDS = 8192

# M11 (#105): cap the durable conversation registry so it (and its on-disk
# save) can't grow without limit. Over-cap → LRU eviction skipping pinned +
# in-flight sessions (see ConversationRegistry.enforce_cap).
_MAX_REGISTRY_ENTRIES = 10000

# #77 — interactive-UI cards. Approve/deny, slash-confirm, and clarify prompts
# render as Adaptive Cards whose buttons are ``Action.Submit`` (documented CC-
# supported; both surfaces). A click returns an inbound ``message`` activity
# whose ``value`` is the button's ``data`` dict, tagged with ``hermes_kind`` so
# the route can route it back to the gateway's pending-approval resolvers
# (``tools.approval`` / ``tools.slash_confirm`` / ``tools.clarify_gateway``)
# instead of the agent loop.
_CARD_KIND_EXEC_APPROVAL = "exec_approval"
_CARD_KIND_SLASH_CONFIRM = "slash_confirm"
_CARD_KIND_CLARIFY = "clarify"
_CARD_ACTION_KINDS = frozenset(
    {_CARD_KIND_EXEC_APPROVAL, _CARD_KIND_SLASH_CONFIRM, _CARD_KIND_CLARIFY}
)
_PENDING_MERGE_REGISTRY: dict[int, weakref.ReferenceType[Any]] = {}
_HERMES_MERGE_PENDING_ORIGINAL: Any = None
_MERGE_PENDING_PATCHED = False
_DEFAULT_PENDING_TURN_FIFO_MAX = 32

_DEFAULT_PORT = 3978

# Slice 19s-bis: Hermes' stream consumer appends a "cursor" character
# (default " ▉" from ``gateway/config.py::DEFAULT_STREAMING_CURSOR``)
# to intermediate streaming chunks so the user sees an animated
# in-progress indicator. BF's "Request streamed content should contain
# the previously streamed content" rule requires each chunk to start
# with the prior chunk's text — and a trailing cursor on chunk N puts
# a glyph at a position that chunk N+1 fills with real text, breaking
# the prefix match. Microsoft rejects with 403 ContentStreamNotAllowed.
#
# We strip the cursor before POSTing. Listed defensively rather than
# imported so the plugin stays importable in pytest contexts that
# don't pull in the Hermes harness.
_STREAMING_CURSORS_TO_STRIP: tuple[str, ...] = (" ▉", "▉")


def _bound_map(m: dict[str, Any], cap: int | None = None) -> None:
    """Drop oldest entries until ``m`` is within ``cap`` (in place). Dicts
    preserve insertion order, so the first key is the oldest. Keeps the
    per-lifetime feedback / handoff correlator maps from growing without
    limit on a long-running gateway. ``cap`` defaults to
    ``_MAX_CORRELATOR_ENTRIES`` (read at call time so it stays tunable)."""
    limit = _MAX_CORRELATOR_ENTRIES if cap is None else cap
    while len(m) > limit:
        m.pop(next(iter(m)))


def _bound_feedback_map(m: dict[str, dict[str, Any]]) -> None:
    _bound_map(m)
    while (
        m
        and sum(
            len(json.dumps(value, ensure_ascii=True, default=str).encode("utf-8"))
            for value in m.values()
        )
        > _MAX_FEEDBACK_CACHE_BYTES
    ):
        m.pop(next(iter(m)))


# #80 — Teams messageReaction. One activity lists a handful of add/remove
# entries; the per-message map keeps the latest action per (user, type).
_MAX_REACTIONS_PER_ACTIVITY = 16
_MAX_NATIVE_REACTIONS_PER_MESSAGE = 32
_MAX_REACTION_IDENTITY_CHARS = 64
_MAX_REACTION_USER_CHARS = 256


def _normalize_reaction_identity(raw: Any) -> str | None:
    """Teams ``MessageReaction.type`` as one stable token.

    Case-folded and stripped. Empty, oversized, and values containing a
    colon, slash, or whitespace are rejected so the Hermes
    ``reaction:added:<identity>`` / ``reaction:removed:<identity>`` text
    cannot be split into a second event.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip().casefold()
    if not text or len(text) > _MAX_REACTION_IDENTITY_CHARS:
        return None
    if any(ord(ch) < 32 or ch in ":/\\ \t" for ch in text):
        return None
    return text


def _message_reaction_tenant_ids(activity: dict[str, Any]) -> set[str]:
    """Tenant ids the activity body claims, lowercased.

    Teams puts the tenant on ``conversation.tenantId`` and sometimes also
    on ``channelData.tenant.id``. Disagreeing claims are returned as a set
    so the caller can fail closed instead of picking one.
    """
    found: list[str] = []
    conv = activity.get("conversation")
    if isinstance(conv, dict):
        raw = conv.get("tenantId")
        if isinstance(raw, str) and raw.strip():
            found.append(raw.strip().lower())
    channel = activity.get("channelData")
    if isinstance(channel, dict):
        raw = channel.get("tenantId")
        if isinstance(raw, str) and raw.strip():
            found.append(raw.strip().lower())
        tenant = channel.get("tenant")
        if isinstance(tenant, dict):
            raw = tenant.get("id")
            if isinstance(raw, str) and raw.strip():
                found.append(raw.strip().lower())
    return set(found)


def _message_reaction_changes(
    activity: dict[str, Any],
) -> list[tuple[str, str]] | None:
    """``(added|removed, identity)`` pairs, or None when the lists are unusable."""
    if "reactionsAdded" not in activity and "reactionsRemoved" not in activity:
        return None
    added = activity.get("reactionsAdded")
    removed = activity.get("reactionsRemoved")
    if added is None:
        added = []
    if removed is None:
        removed = []
    if not isinstance(added, list) or not isinstance(removed, list):
        return None
    changes: list[tuple[str, str]] = []
    for action, entries in (("added", added), ("removed", removed)):
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            identity = _normalize_reaction_identity(entry.get("type"))
            if identity is None:
                return None
            changes.append((action, identity))
    if not changes or len(changes) > _MAX_REACTIONS_PER_ACTIVITY:
        return None
    return changes


def _connector_activity_id(response: Any) -> str:
    """Activity id from a Bot Framework connector 2xx body, or ``""``."""
    if response is None:
        return ""
    try:
        body = response.json() if callable(getattr(response, "json", None)) else None
    except Exception:
        return ""
    if not isinstance(body, dict):
        return ""
    raw = body.get("id")
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _teams_utf16_len(text: str) -> int:
    """Length in UTF-16 code units (Teams activity size accounting)."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def _strip_streaming_cursor(text: str) -> str:
    """Remove a trailing cursor glyph that Hermes' stream consumer
    appends to intermediate chunks. Idempotent + no-op when text
    doesn't end with one."""
    for cursor in _STREAMING_CURSORS_TO_STRIP:
        if cursor and text.endswith(cursor):
            return text[: -len(cursor)]
    return text


# Friendly Hermes tool-progress lines (``display.friendly_tool_labels``,
# default on). ``gateway/run_turn_progress.py`` renders
# ``{emoji} {verb}{connector}{preview}`` from the tool's registered emoji
# and ``display.verb.<tool>``. Terminal ``date`` is ``💻 Running date``.
# ``connector`` is ``""`` when the verb is rendered alone. A line that
# only shares the verb (``📝 Writing the patch is done.``) is an answer.
# ``(emoji, verb, connector)``. Longer verbs for one emoji come first.
_HERMES_TOOL_PROGRESS_SHAPES: tuple[tuple[str, str, str], ...] = (
    ("\U0001f4bb", "Running", " "),  # terminal
    ("\U0001f40d", "Running code", " "),  # execute_code
    ("\U0001f4d6", "Reading", " "),  # read_file
    ("\U0001f4c4", "Reading", " "),  # web_extract
    ("\u270d\ufe0f", "Writing", " "),  # write_file
    ("\U0001f527", "Editing", " "),  # patch
    ("\U0001f50e", "Searching files", " for "),  # search_files
    ("\U0001f50d", "Searching past sessions", ""),  # session_search
    ("\U0001f50d", "Searching the web", " for "),  # web_search
    ("\U0001f4da", "Reading skill", " "),
    ("\U0001f4da", "Updating skill", " "),
    ("\U0001f4da", "Listing skills", ""),
    ("\U0001f310", "Browsing", " "),  # browser_navigate
    ("\U0001f446", "Clicking", " "),  # browser_click
    ("\u2328\ufe0f", "Typing", " "),  # browser_type
    ("\U0001f3a8", "Generating image", " "),
    ("\U0001f3ac", "Generating video", " "),
    ("\U0001f50a", "Generating speech", " "),
    ("\U0001f441\ufe0f", "Looking at the image", " "),  # vision_analyze
    ("\U0001f500", "Delegating", " "),
    ("\u23f0", "Scheduling", " "),
    ("\U0001f9e0", "Updating memory", " "),
    ("\U0001f4cb", "Updating tasks", " "),
)
# Hermes appends a parenthesized repeat count that uses U+00D7.
_HERMES_TOOL_PROGRESS_REPEAT = re.compile(" \\(\u00d7\\d+\\)$")
_HERMES_TOOL_PROGRESS_PLAIN_BY_SHAPE: dict[tuple[str, str], str] = {}
for _shape_emoji, _shape_verb, _shape_connector in _HERMES_TOOL_PROGRESS_SHAPES:
    _shape_key = (_shape_emoji, _shape_verb)
    if _shape_key in _HERMES_TOOL_PROGRESS_PLAIN_BY_SHAPE:
        continue
    if _shape_emoji == "\U0001f4bb" and _shape_verb == "Running":
        _HERMES_TOOL_PROGRESS_PLAIN_BY_SHAPE[_shape_key] = f"{_shape_emoji} Running a command"
    elif _shape_emoji == "\u270d\ufe0f" and _shape_verb == "Writing":
        _HERMES_TOOL_PROGRESS_PLAIN_BY_SHAPE[_shape_key] = f"{_shape_emoji} Writing a draft"
    else:
        _HERMES_TOOL_PROGRESS_PLAIN_BY_SHAPE[_shape_key] = "Working on it"
_HERMES_TOOL_PROGRESS_PLAIN_DEFAULT = "Working on it"


def _hermes_tool_progress_line_shape(line: str) -> tuple[str, str] | None:
    stripped = _HERMES_TOOL_PROGRESS_REPEAT.sub("", line.strip())
    if not stripped:
        return None
    for emoji, verb, connector in _HERMES_TOOL_PROGRESS_SHAPES:
        head = f"{emoji} {verb}"
        if stripped == head:
            return (emoji, verb)
        if not connector or not stripped.startswith(head + connector):
            continue
        target = stripped[len(head + connector) :].strip()
        if target and not _hermes_progress_target_is_sentence(target):
            return (emoji, verb)
    return None


def _plain_tool_progress_summary(text: str) -> str:
    """Map tool-progress lines to fixed phrases with no targets or commands."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        if not _is_hermes_tool_progress_line(line):
            continue
        shape = _hermes_tool_progress_line_shape(line)
        if shape is None:
            phrase = _HERMES_TOOL_PROGRESS_PLAIN_DEFAULT
        else:
            phrase = _HERMES_TOOL_PROGRESS_PLAIN_BY_SHAPE.get(
                shape, _HERMES_TOOL_PROGRESS_PLAIN_DEFAULT
            )
        if phrase in seen:
            continue
        seen.add(phrase)
        out.append(phrase)
    return "\n".join(out)


def _is_hermes_tool_progress_segment(text: str) -> bool:
    """True when every non-empty line is an exact Hermes progress bubble.

    A merged non-personal reply joins every ``send`` from the turn.
    Tool progress is its own segment and must not become the answer.
    A segment that also contains answer text is kept whole.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False
    return all(_is_hermes_tool_progress_line(line) for line in lines)


def _is_hermes_interim_thread_send(
    metadata: Any | None, prior_segments: list[dict[str, Any]]
) -> bool:
    """Hermes 0.19 interim commentary: unscoped send with thread metadata only."""
    if not isinstance(metadata, dict):
        return False
    return (
        bool(metadata.get("thread_id"))
        and not metadata.get("notify")
        and not metadata.get("expect_edits")
        and not prior_segments
    )


def _metadata_marks_informative_segment(
    metadata: Any | None, *, turn_segments: list[dict[str, Any]] | None = None
) -> bool:
    """True when Hermes marks an unscoped send as interim informative text (#186)."""
    if not isinstance(metadata, dict):
        return False
    if metadata.get("informative_update"):
        return True
    # Hermes 0.19 commentary reuses thread metadata; a lone queued resend also
    # carries thread metadata but is the only segment on the turn.
    prior = list(turn_segments or [])
    return bool(
        metadata.get("thread_id")
        and not metadata.get("notify")
        and not metadata.get("expect_edits")
        and prior
    )


def _segment_stores_informative_update_flag(
    metadata: Any | None, *, turn_segments: list[dict[str, Any]] | None = None
) -> bool:
    """Whether to persist ``informative_update`` on the segment for flush rules."""
    prior = list(turn_segments or [])
    if not _metadata_marks_informative_segment(metadata, turn_segments=prior):
        return False
    # Queued resend after interim commentary shares thread metadata (#186 walk).
    return not (
        prior
        and isinstance(metadata, dict)
        and metadata.get("thread_id")
        and not metadata.get("informative_update")
    )


def _segment_is_marked_answer_from_send(reply_to: Any | None, metadata: Any | None) -> bool:
    if reply_to is not None and str(reply_to):
        return True
    if not isinstance(metadata, dict):
        return False
    if metadata.get("notify"):
        return True
    return bool(metadata.get("expect_edits"))


def _segment_is_marked_answer(segment: dict[str, Any]) -> bool:
    if str(segment.get("reply_to") or ""):
        return True
    if segment.get("notify"):
        return True
    return bool(segment.get("expect_edits"))


def _reconcile_turn_buffer_kinds_for_flush(segments: list[dict[str, Any]], seq: str) -> None:
    """Apply #186 flush rules using the send shape Hermes actually uses."""
    turn_segments = _turn_segments_for_seq(segments, seq)
    has_marked_answer = any(_segment_is_marked_answer(segment) for segment in turn_segments)
    for segment in turn_segments:
        text = str(segment.get("text") or "")
        if _is_hermes_tool_progress_segment(text):
            segment["kind"] = "progress"
    if has_marked_answer:
        for segment in turn_segments:
            text = str(segment.get("text") or "")
            if _is_hermes_tool_progress_segment(text):
                continue
            if segment.get("informative_update"):
                segment["kind"] = "commentary"
                continue
            if _segment_is_marked_answer(segment):
                segment["kind"] = "answer"
                continue
            segment["kind"] = "commentary"
        _reclassify_marked_answer_leadin_before_tool_progress(segments, seq)
        return
    prose = [
        segment
        for segment in turn_segments
        if not _is_hermes_tool_progress_segment(str(segment.get("text") or ""))
    ]
    if not prose:
        return
    for segment in prose[:-1]:
        if str(segment.get("kind") or "") == "answer":
            segment["kind"] = "commentary"
    last = prose[-1]
    last["kind"] = "answer"
    last["informative_update"] = False


def _classify_turn_buffer_segment_kind(
    text: str,
    *,
    reply_to: Any | None,
    metadata: Any | None = None,
    turn_segments: list[dict[str, Any]] | None = None,
) -> str:
    """Classify a buffered segment for informative vs answer delivery (#186)."""
    if _is_hermes_tool_progress_segment(text):
        return "progress"
    prior = list(turn_segments or [])
    if _segment_is_marked_answer_from_send(reply_to, metadata):
        return "answer"
    if _is_hermes_interim_thread_send(metadata, prior):
        return "commentary"
    if _metadata_marks_informative_segment(metadata, turn_segments=prior):
        return "commentary"
    if any(_segment_is_marked_answer(segment) for segment in prior):
        return "commentary"
    return "answer"


def _turn_segments_for_seq(segments: list[dict[str, Any]], turn_seq: str) -> list[dict[str, Any]]:
    return [
        segment
        for segment in segments
        if str(segment.get("turn") or "") == turn_seq and isinstance(segment, dict)
    ]


_INTENT_PREAMBLE_MAX_CHARS = 200
_INTENT_PREAMBLE_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")
_INTENT_PREAMBLE_TRAILING_PAREN = re.compile(r"\s*\([^)]{0,80}\)$")
_INTENT_PREAMBLE_SENTENCE_CUE = re.compile(
    r"^(?:(?:ok|okay|sure|alright|right)(?:[,\u2014\u2013-]\s+|\s+))?"
    r"(?:i['\u2019]ll|i will|i['\u2019]m going to|i am going to|"
    r"i['\u2019]m about to|i am about to|let me|allow me to)\b",
    re.IGNORECASE,
)


def _normalize_intent_preamble_text(text: str) -> str:
    collapsed = " ".join(_strip_streaming_cursor(text).split())
    while True:
        match = _INTENT_PREAMBLE_TRAILING_PAREN.search(collapsed)
        if not match:
            break
        collapsed = collapsed[: match.start()].rstrip()
    return collapsed


def _segment_is_intent_preamble(text: str) -> bool:
    """True when marked text is a short, intent-shaped lead-in (#226)."""
    normalized = _normalize_intent_preamble_text(text)
    if not normalized or len(normalized) > _INTENT_PREAMBLE_MAX_CHARS:
        return False
    sentences = _INTENT_PREAMBLE_SENTENCE_SPLIT.split(normalized)
    if not sentences:
        return False
    return all(
        bool(_INTENT_PREAMBLE_SENTENCE_CUE.match(sentence.strip()))
        for sentence in sentences
        if sentence.strip()
    )


def _last_tool_progress_index(turn_segments: list[dict[str, Any]]) -> int | None:
    progress_indexes = [
        index
        for index, segment in enumerate(turn_segments)
        if _is_hermes_tool_progress_segment(str(segment.get("text") or ""))
    ]
    if not progress_indexes:
        return None
    return progress_indexes[-1]


def _segment_is_answer_like_for_rotation(segment: dict[str, Any]) -> bool:
    text = str(segment.get("text") or "")
    if not text:
        return False
    kind = segment.get("kind")
    if kind:
        return str(kind) == "answer"
    return not _is_hermes_tool_progress_segment(text)


def _reclassify_marked_answer_leadin_before_tool_progress(
    segments: list[dict[str, Any]], turn_seq: str
) -> None:
    """Demote intent-shaped marked lead-ins before tool progress (#214, #226)."""
    turn_segments = _turn_segments_for_seq(segments, turn_seq)
    last_progress_idx = _last_tool_progress_index(turn_segments)
    if last_progress_idx is None:
        return
    for index, segment in enumerate(turn_segments):
        if not _segment_is_marked_answer(segment):
            continue
        if _is_hermes_tool_progress_segment(str(segment.get("text") or "")):
            continue
        if index <= last_progress_idx and _segment_is_intent_preamble(
            str(segment.get("text") or "")
        ):
            segment["kind"] = "commentary"


def _reclassify_interim_segments_before_marked_answer(
    segments: list[dict[str, Any]], turn_seq: str
) -> None:
    """Promote earlier unscoped sends to commentary once an answer exists (#186)."""
    turn_segments = [
        segment
        for segment in segments
        if str(segment.get("turn") or "") == turn_seq and isinstance(segment, dict)
    ]
    if not any(_segment_is_marked_answer(segment) for segment in turn_segments):
        return
    for segment in turn_segments:
        if _segment_is_marked_answer(segment):
            continue
        if _is_hermes_tool_progress_segment(str(segment.get("text") or "")):
            continue
        segment["kind"] = "commentary"


def _refresh_turn_buffer_segment_kind_after_edit(segment: dict[str, str]) -> None:
    """Reconcile kind after ``edit_message`` replaces segment text."""
    if segment.get("kind") == "answer":
        return
    text = str(segment.get("text") or "")
    if _is_hermes_tool_progress_segment(text):
        segment["kind"] = "progress"
    elif segment.get("kind") in ("progress", "commentary"):
        segment["kind"] = "answer"
        segment["informative_update"] = False


def _hermes_progress_target_is_sentence(target: str) -> bool:
    """A finished sentence is an answer, not a tool preview.

    Truncated previews end in ``...`` and stay progress. ``Writing the
    patch is done.`` ends in a single period and stays in the reply.
    """
    if target.endswith("..."):
        return False
    return target.endswith((".", "!", "?"))


# A finished turn whose post failed for a reason that cannot mean the
# activity was already stored is retried later, not inside the same flush.
_TURN_BUFFER_RETRY_DELAY_SEC = 0.2
_TURN_BUFFER_DEFERRED_RETRY_LIMIT = 3
_TURN_BUFFER_FORCE_PLAIN_MAX_ATTEMPTS = 3
# ``send_reply`` raises this only when the activity POST itself times out
# after the request was sent. A token-mint timeout does not use it.
_POST_SEND_TIMEOUT_MARKER = "timeout after the request was sent"

# Copilot Chat stops treating a silent turn as alive after about 45
# seconds between activities (custom-engine async flow: an initial
# response is expected within 15s, then a 45s gap between streaming
# updates drops the turn). A short buffered reply already renders, and
# a plain ``typing`` activity is accepted but then swallows the reply
# (#154). The keep-alive is therefore a streaming informative update
# on its own task, not a typing pulse and not the answer.
#
# The first update waits past the short-turn path (~16s on the 0.9.0
# walk) and still lands inside the 45s window, with room for a token
# mint. Later updates use the same gap, which is under 45s. A stream
# must be completed within two minutes or Bot Framework returns 403
# ``Content stream finished due to exceeded streaming time``;
# informative updates do not extend that cap. Rotate when the next
# sample interval would exceed that cap (not earlier: a 30s answer-final
# budget applies only to answer delivery, not keep-alive rotation).
# Informative text is at most 1000 characters. Teardown sends one final
# for a stream that already returned an id, and gives up after a short
# bound.
_TURN_BUFFER_KEEPALIVE_FIRST_SEC = 25.0
_TURN_BUFFER_KEEPALIVE_INTERVAL_SEC = 25.0
# Test-only: when True, do not spawn the automatic keep-alive sleeper (manual emit).
_TURN_BUFFER_KEEPALIVE_DISABLE_SLEEPER = False
_TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC = 120.0
_TURN_BUFFER_KEEPALIVE_FINAL_BUDGET_SEC = 30.0
_TURN_BUFFER_KEEPALIVE_STREAM_MAX_AGE_SEC = (
    _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC - _TURN_BUFFER_KEEPALIVE_FINAL_BUDGET_SEC
)
_TURN_BUFFER_KEEPALIVE_TEARDOWN_FINAL_SEC = 5.0
_TURN_BUFFER_KEEPALIVE_TEXT = "Working on it."
_KEEPALIVE_NEUTRAL_STATUS_TEXT = "Still working on this."
_KEEPALIVE_ROTATION_STATUS_TEXT = "Still working on this. I'll send the answer as a new message."
_KEEPALIVE_ROTATION_DUE_RETRY_SLEEP_SEC = 1.0
_INFORMATIVE_TEXT_MAX_CHARS = 1000


_COPILOT_STREAM_TIMING_DEFAULT_SEC = 3.0
_COPILOT_FIRST_TURN_STREAM_TIMING_DEFAULT_SEC = 10.0
_COPILOT_STREAM_TIMING_MAX_SEC = 10.0
_COPILOT_MEMBER_ADDED_PENDING_TTL_SEC = 600.0


def _copilot_stream_timing_sec(
    name: str, default: float = _COPILOT_STREAM_TIMING_DEFAULT_SEC
) -> float:
    """Parse a Copilot stream-timing env var with sane finite bounds (#235)."""
    raw = _profile_env(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < 0.0:
        return default
    return min(parsed, _COPILOT_STREAM_TIMING_MAX_SEC)


class _KeepalivePost(NamedTuple):
    """One informative or final POST.

    ``untracked`` is an opening request the service may already have
    turned into a stream whose id this process does not have: a 2xx
    body with no id, or a timeout after the request was sent.
    ``timeout_after_send`` is set when a ``ReadTimeout`` or
    ``WriteTimeout`` on the activity POST may mean it was already stored.
    ``retry_after_sec`` is honoured for throttling and transient 5xx.
    """

    status: int | None
    stream_id: str
    detail: str
    untracked: bool
    timeout_after_send: bool = False
    retry_after_sec: float = 0.0
    connect_before_send: bool = False
    during_mint: bool = False
    budget_exhausted_before_send: bool = False


def _keepalive_rotation_age_sec() -> float:
    """Stream age at which the informative sequence must close (#247)."""
    return _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC - _ANSWER_FINAL_STREAM_CAP_MARGIN_SEC


def _keepalive_rotation_due(age: float) -> bool:
    """True when the informative stream must close before the 120s cap."""
    return age >= _keepalive_rotation_age_sec()


def _keepalive_rotation_wait_sec(age: float) -> float:
    """Sleep only when the next interval would pass the rotation age."""
    target = _keepalive_rotation_age_sec()
    if age >= target:
        return 0.0
    interval = _TURN_BUFFER_KEEPALIVE_INTERVAL_SEC
    if interval <= 0 or age + interval < target:
        return 0.0
    return min(interval, target - age)


def _rotation_close_failure_plain_retire(result: _KeepalivePost) -> bool:
    """True when a failed rotation final should plain-retire instead of spinning."""
    status = result.status
    if status is None:
        return bool(result.budget_exhausted_before_send or result.connect_before_send)
    if status is not None and 200 <= status < 300:
        return False
    if status == 429:
        return False
    if status is not None and status >= 500:
        return True
    if status in (400, 401, 404):
        return True
    if status == 403 and not _answer_final_terminal_403(result.detail):
        return True
    bucket = _classify_answer_final_post(result)
    return bucket not in (
        _ANSWER_FINAL_MAY_HAVE_LANDED,
        _ANSWER_FINAL_DEFER,
        _ANSWER_FINAL_DELIVERED,
    )


def _keepalive_sleeper_wait_after_emit(stream: dict[str, Any]) -> float | None:
    """Seconds to sleep before the next keep-alive emit (#247).

    ``None`` means use the normal keep-alive interval. ``0.0`` means rotation
    is already due and the loop should re-enter emit immediately.
    """
    stream_id = str(stream.get("stream_id") or "")
    opened = stream.get("opened_mono")
    if not stream_id or not isinstance(opened, (int, float)):
        return None
    age = time.monotonic() - float(opened)
    target = _keepalive_rotation_age_sec()
    if age >= target:
        return 0.0
    rotation_wait = _keepalive_rotation_wait_sec(age)
    return rotation_wait if rotation_wait > 0 else None


def _keepalive_user_cancelled(detail: str) -> bool:
    low = detail.casefold()
    return "canceled by user" in low or "cancelled by user" in low


def _parse_retry_after_seconds(resp: Any) -> float:
    from hermes_a365.outbound_retry import parse_retry_after_seconds

    return parse_retry_after_seconds(resp, cap_sec=_ANSWER_FINAL_RETRY_AFTER_CAP_SEC)


def _keepalive_stream_age_sec(stream: dict[str, Any]) -> float:
    opened = stream.get("opened_mono")
    if not isinstance(opened, (int, float)):
        return 0.0
    return time.monotonic() - float(opened)


def _answer_final_cap_remaining_sec(stream: dict[str, Any]) -> float:
    """Seconds left before the Copilot two-minute stream cap (with margin)."""
    return max(
        0.0,
        _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC
        - _ANSWER_FINAL_STREAM_CAP_MARGIN_SEC
        - _keepalive_stream_age_sec(stream),
    )


def _cap_answer_final_retry_delay(stream: dict[str, Any], delay: float) -> float:
    remaining = _answer_final_cap_remaining_sec(stream)
    if remaining <= 0.0:
        return 0.0
    return min(delay, _ANSWER_FINAL_RETRY_AFTER_CAP_SEC, remaining)


def _answer_final_terminal_403(detail: str) -> bool:
    """403 cases that end the stream and allow a plain fallback (#182)."""
    low = detail.casefold()
    if "already completed" in low:
        return False
    return (
        "exceeded streaming time" in low
        or _keepalive_user_cancelled(detail)
        or "content stream is not allowed" in low
    )


def _classify_answer_final_post(result: _KeepalivePost) -> str:
    """Classify one answer-final POST for delivery policy."""
    if result.during_mint:
        return _ANSWER_FINAL_NOT_SENT
    status = result.status
    if status is not None and 200 <= status < 300:
        return _ANSWER_FINAL_DELIVERED
    if status == 403:
        low = result.detail.casefold()
        if "already completed" in low:
            return _ANSWER_FINAL_ALREADY_COMPLETED
        if _answer_final_terminal_403(result.detail):
            return _ANSWER_FINAL_REJECTED_TERMINAL
        return _ANSWER_FINAL_DEFER
    if status in _ANSWER_FINAL_RETRY_STATUSES:
        return _ANSWER_FINAL_RETRYABLE
    if status is None:
        if result.budget_exhausted_before_send:
            return _ANSWER_FINAL_NOT_SENT
        if result.timeout_after_send:
            return _ANSWER_FINAL_MAY_HAVE_LANDED
        if result.connect_before_send:
            return _ANSWER_FINAL_NOT_SENT
        if not result.detail and not result.untracked:
            return _ANSWER_FINAL_NOT_SENT
        return _ANSWER_FINAL_MAY_HAVE_LANDED
    if status is not None and status >= 400:
        return _ANSWER_FINAL_DEFER
    return _ANSWER_FINAL_NOT_SENT


def _keepalive_final_closed(result: _KeepalivePost) -> bool:
    """True when the service has accepted the final or already ended it."""
    status = result.status
    if status is not None and 200 <= status < 300:
        return True
    if status != 403:
        return False
    low = result.detail.casefold()
    return (
        "exceeded streaming time" in low
        or "already completed" in low
        or _keepalive_user_cancelled(result.detail)
    )


def _consume_turn_buffer_retry_result(task: asyncio.Task[Any]) -> None:
    with contextlib.suppress(asyncio.CancelledError, Exception):
        if not task.cancelled():
            task.result()


def _is_hermes_tool_progress_line(line: str) -> bool:
    stripped = _HERMES_TOOL_PROGRESS_REPEAT.sub("", line.strip())
    if not stripped:
        return False
    for emoji, verb, connector in _HERMES_TOOL_PROGRESS_SHAPES:
        head = f"{emoji} {verb}"
        if stripped == head:
            return True
        if not connector or not stripped.startswith(head + connector):
            continue
        target = stripped[len(head + connector) :].strip()
        if target and not _hermes_progress_target_is_sentence(target):
            return True
    return False


def _strip_one_mention(text: str, mention_text: str) -> str:
    """Remove every occurrence of ``mention_text`` plus the horizontal
    whitespace immediately around it.

    The seam collapses to a single space only when the mention sat between
    two non-space characters (so words don't fuse); at a line or string
    boundary it is removed entirely (no stray leading/trailing space).
    Whitespace *elsewhere* — interior runs and newlines — is never touched,
    so a legitimate multi-line body is not reflowed.
    """

    def _replace(match: re.Match[str]) -> str:
        start, end = match.span()
        before = text[start - 1] if start > 0 else ""
        after = text[end] if end < len(text) else ""
        if before and after and not before.isspace() and not after.isspace():
            return " "
        return ""

    return re.compile(r"[ \t]*" + re.escape(mention_text) + r"[ \t]*").sub(_replace, text)


def _strip_recipient_mention(text: str, entities: Any, recipient_id: str) -> str:
    """Remove the bot's own ``<at>…</at>`` recipient-mention markup from
    inbound group/channel text — BF ``RemoveRecipientMention`` style (#78).

    Entity-driven: only a ``mention`` entity whose ``mentioned.id`` equals
    the activity's ``recipient.id`` (the bot itself, the same identity used
    for bot-self detection elsewhere) is stripped, so user-to-user mentions
    in the same message are preserved. Matching is on ``id`` not ``name`` —
    the entity's ``mentioned.name`` is a display name that differs from
    ``recipient.name``. The mention and the horizontal whitespace right
    around it are removed (see ``_strip_one_mention``); interior whitespace
    runs and newlines elsewhere are preserved, and the outer ends are
    trimmed only when a mention was actually removed — so a message with no
    recipient mention is returned byte-for-byte unchanged. The activity's
    ``entities`` list and ``raw_message`` are left untouched.

    A verified no-op on surfaces that pre-strip (Copilot Chat: the mention
    entity carries no ``text`` field) or carry no entities at all.
    """
    if not text or not recipient_id or not isinstance(entities, list):
        return text
    removed = False
    for entity in entities:
        if not isinstance(entity, dict) or entity.get("type") != "mention":
            continue
        mentioned = entity.get("mentioned")
        if not isinstance(mentioned, dict):
            continue
        if str(mentioned.get("id") or "") != recipient_id:
            continue
        mention_text = entity.get("text")
        if isinstance(mention_text, str) and mention_text:
            new_text = _strip_one_mention(text, mention_text)
            if new_text != text:
                text = new_text
                removed = True
    return text.strip() if removed else text


# Slice 19s — BF streaming-response protocol pacing.
#
# Microsoft's documented hard throttle is 1 req/s, but the official
# guidance ("Buffer the tokens from the model for 1.5 to two seconds
# to ensure a smooth streaming process") recommends 1.5-2 s. We aim
# for the recommended pacing; this is the minimum gap between
# ``edit_message`` POSTs against the same stream.
#
# Reference: https://learn.microsoft.com/en-us/microsoftteams/platform/bots/streaming-ux
_STREAMING_MIN_GAP_SEC = 1.5
_STREAMING_FORCE_DROP_AFTER_SEC = 130.0
_STREAMING_FINALIZE_MAX_FAILURES = 2
# #83: retry a personal-stream edit only when the connector may not have
# applied it. 403 is terminal. Other 4xx is a payload error — keep the
# stream (accept-and-continue) so a later final can still close it.
# Opening POSTs are not retried: a 5xx may already have created a stream
# we cannot name, and a second start would be a second bubble.
_STREAM_EDIT_MAX_ATTEMPTS = 3
_STREAM_EDIT_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_ANSWER_FINAL_MAX_ATTEMPTS = 5
_ANSWER_FINAL_RETRY_STATUSES = _STREAM_EDIT_RETRY_STATUSES
_ANSWER_FINAL_RETRY_AFTER_CAP_SEC = 60.0
_ANSWER_FINAL_STREAM_CAP_MARGIN_SEC = 5.0
# One answer-final POST attempt is classified into exactly one bucket.
_ANSWER_FINAL_NOT_SENT = "NOT_SENT"
_ANSWER_FINAL_MAY_HAVE_LANDED = "MAY_HAVE_LANDED"
_ANSWER_FINAL_DELIVERED = "DELIVERED"
_ANSWER_FINAL_REJECTED_TERMINAL = "REJECTED_TERMINAL"
_ANSWER_FINAL_ALREADY_COMPLETED = "ALREADY_COMPLETED"
_ANSWER_FINAL_RETRYABLE = "RETRYABLE"
_ANSWER_FINAL_DEFER = "DEFER"
_COALESCED_REPLY_FLUSH_AFTER_SEC = _STREAMING_FORCE_DROP_AFTER_SEC
_MAX_COALESCED_REPLY_GENERATIONS_PER_CHAT = 32
_MAX_COALESCED_REPLY_GENERATIONS = 1024
_MAX_COALESCED_REPLY_SURVIVORS = _MAX_COALESCED_REPLY_GENERATIONS * 3
_MAX_INBOUND_TASKS = _MAX_COALESCED_REPLY_GENERATIONS
_UVICORN_STARTUP_TIMEOUT_SEC = 10.0
_PERSIST_HANDOFF_TIMEOUT_SEC = 10.0
_MAX_ACTIVE_AGENT_TURNS = _MAX_INBOUND_TASKS
_MAX_LIFECYCLE_OWNER_SURVIVORS = _MAX_INBOUND_TASKS * 2
_MAX_CHAT_LIFECYCLE_GENERATIONS = 4096
_MAX_COALESCED_TURN_TARGETS_PER_CHAT = 64
_MAX_COALESCED_TURN_TARGETS = 2048
_COALESCED_TURN_TARGET_TTL_SEC = 300.0
_MAX_RECENTLY_FINALIZED = 4096
_PERSONAL_STREAM_BF_ERROR_CODES = frozenset(
    {
        "ContentStreamNotAllowed",
        "ContentStreamSequenceOrderPreConditionFailed",
        "TooManyRequests",
        "BadGateway",
        "BadSyntax",
        "ServiceUnavailable",
    }
)
_COALESCED_REPLY_SHUTDOWN_TIMEOUT_SEC = 10.0
# Hermes ``interrupt()`` can block in CompressionCommitFence with no
# timeout. Uninstall waits at most this long, off the event loop, then
# continues. Matches the session-cancel budget in cancel_session_processing.
_HARD_INTERRUPT_TIMEOUT_SEC = 5.0

# #53 — Hermes' status/lifecycle callbacks (retry/fallback traces, a
# terminal-failure summary) arrive as a rapid burst of same-``status_key``
# calls. Copilot Chat renders each as its own bubble because BF
# ``groupChat`` cannot edit a bubble in place (the Telegram trick from
# issue #30045). We coalesce the burst into one bubble; this debounce is
# how long we wait for the burst to settle before flushing. A terminal
# failure produces no reply, so a couple of seconds of latency on the
# consolidated notice is invisible.
_STATUS_COALESCE_FLUSH_AFTER_SEC = 2.0
_MAX_STATUS_LINE_CHARS = 1000
_MAX_STATUS_LINES = 16
_MAX_STATUS_BUFFER_AGE_SEC = 30.0

# Status keys that carry a single substantive, user-must-see notice rather
# than a burst of transient retry/fallback traces. The agent emits these via
# ``status_callback("warn", ...)`` for degraded side paths (auxiliary
# compression / memory-flush failures: "the user needs to know something
# important failed", run_agent.py:_emit_warning). They are never a retry
# storm, so collapsing-into-one-bubble buys nothing — and the coalesce path's
# debounce/active-turn suppression can silently drop a leading notice that
# arrives just before a reply opens. Route them through plain ``send`` so they
# post immediately (or are CEA-suppressed by send() while a turn is active),
# never buffered-then-dropped at flush time.
#
# NOTE: the compression / context-pressure warning shares the *same*
# ``"lifecycle"`` key as transient retry/fallback traces
# (conversation_compression.py + run_agent.py:_emit_status both call
# ``status_callback("lifecycle", ...)``), so it is intentionally NOT covered
# here — there is no key-level way to tell a substantive lifecycle notice from
# retry noise, and bypassing coalesce for all "lifecycle" would defeat #53's
# terminal-failure burst collapse. A leading "lifecycle" notice emitted just
# before a reply opens within the debounce window is therefore knowingly
# lossy on Copilot Chat; that is an accepted tradeoff of sharing the key.
_STATUS_PASS_THROUGH_KEYS = frozenset({"warn"})


# Slice 19q (round-5 walkthrough finding, 2026-05-06): the BF connector
# delivers a handful of activities that aren't user messages and
# shouldn't reach the Hermes agent loop:
#
# - Classic channel-control activities (``conversationUpdate``,
#   ``typing``, ``endOfConversation``).
# - ``agents``-channel synthetic events Microsoft sends as part of the
#   AI Teammate onboarding / lifecycle flow. These carry a
#   conversation_id but the conversation isn't a chat — calling
#   ``send_typing`` against it 404s on the BF connector with
#   ``ServiceError``. Two observed shapes:
#     * ``type=event``, often with ``name=agentLifecycle``.
#     * ``type=message``, ``from.id=system`` (synthetic email-template
#       render activities).
#
# Routing any of these to ``handle_message`` wastes an agent turn,
# emits an empty Adaptive Card reply, and triggers the typing-pulse
# 404 spam. Ack-and-bail at the route level instead.
_CHANNEL_CONTROL_TYPES: frozenset[str] = frozenset(
    {"conversationUpdate", "typing", "endOfConversation"}
)

# User turns: only plain ``message`` activities reach ``handle_message``.
# Invoke, ``messageReaction``, card Action.Submit, and lifecycle events
# are handled on dedicated branches before this allowlist runs.
_DISPATCHABLE_ACTIVITY_TYPES: frozenset[str] = frozenset({"message"})


def _extra_bool(extra: dict[str, Any], key: str, default: bool = False) -> bool:
    raw = extra.get(key, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if raw is None:
        return default
    return bool(raw)


def _inbound_message_has_agent_content(activity: dict[str, Any]) -> bool:
    """True when a ``message`` activity carries text or attachments for the agent."""
    text = activity.get("text")
    if isinstance(text, str) and text.strip():
        return True
    attachments = activity.get("attachments")
    return isinstance(attachments, list) and bool(attachments)


def _lifecycle_registry_action(activity: dict[str, Any]) -> str | None:
    """Classify a BF lifecycle activity into a registry action (#79).

    Returns:

    - ``"upsert"`` — capture/refresh the conversation reference so
      proactive delivery (#33/#67) can reach a chat the operator
      installed the agent into but nobody has messaged yet. Fires for
      ``installationUpdate`` (add) and ``conversationUpdate`` carrying
      ``membersAdded``.
    - ``"evict"`` — drop the conversation reference. Fires for
      ``installationUpdate`` (remove): the tenant uninstalled the agent,
      so proactive POSTs into the conversation must stop immediately.
    - ``None`` — not a lifecycle activity we act on; the caller's normal
      ``_should_dispatch`` channel-control / dispatch handling applies.

    Lifecycle activities are channel-control, NOT user turns: the route
    captures/evicts then ack-and-bails without an agent turn, and does
    NOT add the conversation to ``_seen_inbounds_this_lifetime`` — a
    lifecycle activity has no user-message activity id to
    ``replyToActivity`` against, so ``send()`` must route via the
    proactive ``sendToConversation`` path.

    Eviction fires for ``installationUpdate`` remove (the canonical
    uninstall hook) AND for ``conversationUpdate`` ``membersRemoved``
    carrying the bot itself (``recipient.id``) — the symmetric counterpart
    of the ``membersAdded`` bot-add capture below. On some channels/surfaces
    a group-chat bot removal is signalled by ``conversationUpdate``
    ``membersRemoved`` (bot) rather than ``installationUpdate`` remove, so
    not evicting on it would leave a stale ref that keeps proactive POSTing
    into a chat the bot was kicked from. An ordinary *user* leaving a
    still-live group (``membersRemoved`` without the bot id) must NOT evict
    — only the bot's own removal does.

    Synthetic ``agents``-channel probes (``from.id`` ``system`` or
    ``no-reply@…``) are classified as ``None`` here so they never reach
    the durable registry — they share the ``_should_dispatch``
    synthetic-sender screen but would otherwise bypass it, since the
    lifecycle interception runs *before* ``_should_dispatch``.

    ``conversationUpdate`` ``membersAdded`` only upserts when the bot
    itself (``recipient.id``) is among the added members — i.e. the agent
    was added to the conversation, the documented "operator installed the
    agent into this chat" signal. An ordinary user joining a still-live
    group is left to ``_should_dispatch``'s ack-and-bail so it neither
    churns the registry nor clobbers the cached inbound.
    """
    activity_type = str(activity.get("type") or "")
    if activity_type not in ("installationUpdate", "conversationUpdate"):
        return None
    # Screen synthetic agents-channel probes before any registry action:
    # the lifecycle interception runs ahead of _should_dispatch, so the
    # synthetic-sender filter there is unreachable for these types.
    if str(activity.get("channelId") or "") == "agents":
        sender = activity.get("from")
        sender_id = str(sender.get("id") or "") if isinstance(sender, dict) else ""
        if sender_id == "system" or sender_id.startswith("no-reply@"):
            return None
    if activity_type == "installationUpdate":
        if str(activity.get("action") or "").lower() == "remove":
            return "evict"
        return "upsert"
    recipient = activity.get("recipient")
    bot_id = str(recipient.get("id") or "") if isinstance(recipient, dict) else ""
    # A missing recipient/bot id can't be matched against members, so
    # neither the add nor the remove branch can fire — fall through to None.
    if not bot_id:
        return None

    def _member_ids(key: str) -> set[str]:
        members = activity.get(key)
        if not isinstance(members, list):
            return set()
        return {str(m.get("id") or "") for m in members if isinstance(m, dict)}

    # Only act when the bot ITSELF was added/removed (install/uninstall
    # into-this-chat), not an ordinary user join/leave of a still-live
    # group. Removal is checked first so a single activity carrying the
    # bot in both lists (pathological) resolves to evict.
    if bot_id in _member_ids("membersRemoved"):
        return "evict"
    if bot_id in _member_ids("membersAdded"):
        return "upsert"
    return None


# Teams / Copilot present the same person and the same bot under more than
# one identifier. ``from.id`` is a channel account (often ``29:…``) and can
# differ between the personal ``a:…`` chat and a Copilot ``19:…`` groupChat;
# ``from.aadObjectId`` is the only user id that may cross conversations.
# The bot's ``recipient.id`` is a channel account on one surface and the
# app GUID on another. Uninstall fan-out fails closed:
#
# - Same user only when both sides have an ``aadObjectId`` and those sets
#   are equal. A ref with no object id matches no sibling, even when
#   ``from.id`` is shared. The activity's own conversation is still retired.
# - Same bot only when both sides have the same nonempty set of app GUIDs.
#   ``28:`` and ``28:orgid:`` prefixes normalize to that GUID. Any extra or
#   different GUID vetoes. A non-GUID ``agenticAppId`` / ``appId`` /
#   ``applicationId``, a channel account that is not a GUID, and the JWT
#   ``aud`` never authorize a sibling by themselves.
# - Absorbing the named conversation's cached ref copies a strong id only
#   when this side has none. Disagreeing strong ids are not unioned; that
#   conflict retires only the named conversation.
_APP_GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_BOT_APP_ID_KEYS = ("agenticAppId", "appId", "applicationId")


def _normalized_token(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _bot_app_guid(value: Any) -> str:
    """Bare app-id GUID, including the Teams ``28:`` / ``28:orgid:`` forms."""
    text = _normalized_token(value)
    if not text:
        return ""
    if _APP_GUID_RE.fullmatch(text):
        return text
    if text.startswith("28:"):
        rest = text[3:]
        if rest.startswith("orgid:"):
            rest = rest[6:]
        if _APP_GUID_RE.fullmatch(rest):
            return rest
    return ""


class _PartyIdentity:
    """Strong identifiers for one user (``aadObjectId``) or one bot (app GUID)."""

    __slots__ = ("strong",)

    def __init__(self) -> None:
        self.strong: set[str] = set()

    def add_aad(self, value: Any) -> None:
        token = _normalized_token(value)
        if token:
            self.strong.add(token)

    def add_bot_app_id(self, value: Any) -> None:
        guid = _bot_app_guid(value)
        if guid:
            self.strong.add(guid)

    def conflicts(self, other: _PartyIdentity) -> bool:
        return bool(self.strong and other.strong and self.strong != other.strong)

    def absorb(self, other: _PartyIdentity) -> None:
        """Copy ``other`` when this side has no strong id. Never unions."""
        if not self.strong:
            self.strong.update(other.strong)


class _ConversationParties:
    """User and bot identities recorded for one conversation."""

    __slots__ = ("bot", "user")

    def __init__(self) -> None:
        self.user = _PartyIdentity()
        self.bot = _PartyIdentity()

    def can_fan_out(self) -> bool:
        return bool(self.user.strong) and bool(self.bot.strong)

    def absorb(self, other: _ConversationParties) -> bool:
        """Enrich from ``other``. Disagreeing strong ids leave this unchanged."""
        if self.user.conflicts(other.user) or self.bot.conflicts(other.bot):
            return False
        self.user.absorb(other.user)
        self.bot.absorb(other.bot)
        return True


def _same_uninstall_parties(anchor: _ConversationParties, other: _ConversationParties) -> bool:
    """True when ``other`` is the same Entra user and the same bot app."""
    return bool(
        anchor.user.strong
        and anchor.user.strong == other.user.strong
        and anchor.bot.strong
        and anchor.bot.strong == other.bot.strong
    )


def _parties_from_mapping(
    sender: Any,
    recipient: Any,
) -> _ConversationParties:
    parties = _ConversationParties()
    if isinstance(sender, dict):
        parties.user.add_aad(sender.get("aadObjectId"))
    if isinstance(recipient, dict):
        parties.bot.add_bot_app_id(recipient.get("id"))
        for key in _BOT_APP_ID_KEYS:
            # Only a GUID counts. A shared blueprint name or other non-GUID
            # application id must not authorize retiring a sibling.
            parties.bot.add_bot_app_id(recipient.get(key))
    return parties


def _parties_from_activity(activity: dict[str, Any] | None) -> _ConversationParties:
    if not isinstance(activity, dict):
        return _ConversationParties()
    return _parties_from_mapping(activity.get("from"), activity.get("recipient"))


def _parties_from_ref(ref: ConversationRef) -> _ConversationParties:
    raw = ref.raw if isinstance(ref.raw, dict) else {}
    return _parties_from_mapping(raw.get("from"), raw.get("recipient"))


def _should_dispatch(activity: dict[str, Any]) -> bool:
    """Return ``True`` for activities the agent loop should reason about.

    Allowlist: only ``type=message`` may become a user turn. ``False`` for
    BF channel-control, non-message types (edits/deletes/reactions/events),
    and synthetic ``agents``-channel probes. Pure-function so the route
    stays small and tests can exercise the matrix without a TestClient.

    The ``agents``-channel synthetic-sender filter was extended after
    the §9d round-5 walkthrough caught the email-template render
    activity slipping through under the literal ``"system"`` filter
    (real ``from.id`` is ``no-reply@teams.mail.microsoft``).
    """
    activity_type = str(activity.get("type") or "message")
    if activity_type not in _DISPATCHABLE_ACTIVITY_TYPES:
        return False
    if activity_type in _CHANNEL_CONTROL_TYPES:
        return False
    channel_id = str(activity.get("channelId") or "")
    if channel_id == "agents":
        if activity_type == "event":
            return False
        sender = activity.get("from")
        sender_id = ""
        if isinstance(sender, dict):
            sender_id = str(sender.get("id") or "")
        # ``system`` is the literal Microsoft uses for lifecycle
        # event senders. ``no-reply@…`` covers the email-template
        # render activities Teams ships when an unread Copilot
        # notification arrives. Both classes are synthetic and
        # waste agent turns; real Teams users never use either id.
        if sender_id == "system" or sender_id.startswith("no-reply@"):
            return False
    return True


def _conversations_activities_url(service_url: str, conv_id: str) -> str:
    """``{serviceUrl}/v3/conversations/{id}/activities`` with the id encoded.

    #103 / M4: conversation ids come from inbound activities (or a
    registry seeded by them); percent-encoding the id as a single path
    segment stops ``/``, ``?``, ``#``, or ``../`` inside it from
    shifting the request target on the trusted host while the bearer
    stays attached. BF accepts encoded segments (Teams ids like
    ``19:abc@thread.tacv2`` become ``19%3Aabc%40thread.tacv2``).
    """
    return f"{service_url}/v3/conversations/{quote_path_segment(str(conv_id))}/activities"


def _import_bridge() -> Any:
    """Import the bridge module on demand. Returns the module object."""
    from hermes_a365 import activity_bridge

    return activity_bridge


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class Agent365Adapter(BasePlatformAdapter):
    """Hermes platform adapter for Microsoft Agent 365 surfaces."""

    # A365 BF connector times out around 15 s. Replies must fit under
    # that for interactive turns; #4 covers the proactive pattern for
    # longer reasoning.
    MAX_MESSAGE_LENGTH = 4000
    # Teams agent messages allow much larger payloads than the interactive
    # send cap above (Microsoft documents ~100 KB per activity, ~80 KB
    # recommended for text). Hermes' stream consumer uses
    # ``streaming_overflow_limit()`` for personal BF streaming only (#184).
    # Teams documents ~80 KB of message text in UTF-16; keep headroom for
    # stream entities, AI label, and feedback channelData.
    _TEAMS_PERSONAL_STREAM_OVERFLOW_UTF16_LIMIT = 32768

    # Slice 19s — Microsoft's BF streaming requires an explicit
    # ``endStream()`` (i.e. a final activity with
    # ``streamType=final``); the surface treats the message as
    # still-streaming otherwise. The flag tells Hermes' stream
    # consumer to route the final ``edit_message(finalize=True)``
    # through even when content is unchanged.
    REQUIRES_EDIT_FINALIZE: bool = True

    @property
    def message_len_fn(self) -> Callable[[str], int]:
        """Teams measures activity text in UTF-16 code units."""
        return _teams_utf16_len

    def streaming_overflow_limit(self) -> int | None:
        """Per-task stream-consumer split budget (personal 1:1 only, #184)."""
        return _STREAM_OVERFLOW_LIMIT.get()

    def __init__(self, config: PlatformConfig, **_kwargs: Any) -> None:
        super().__init__(config=config, platform=Platform("agent365"))

        # Hermes reads ``adapter.config.extra["notice_delivery"]`` when
        # routing setup/operational notices (the ``/sethome`` home-channel
        # prompt). The gateway default is public, which posts that notice
        # into Copilot Chat and it becomes the turn's visible reply.
        # Private tells the gateway to call ``send_private_notice`` instead.
        config_extra = getattr(config, "extra", None)
        if isinstance(config_extra, dict):
            config_extra.setdefault("notice_delivery", "private")

        extra = getattr(config, "extra", {}) or {}
        self._hermes_home = _active_hermes_home()
        _validate_profile_env_permissions(self._hermes_home)

        # Connection / runtime config
        # #103/M9 + review P2: an EXPLICITLY configured slug must be
        # path-safe. Fail closed (refuse to construct the adapter) on an
        # invalid one — falling back to "" would route this profile's
        # durable state to ~/.hermes/agents/default/, where under multiplex
        # two invalid profiles (or an invalid one + a real "default")
        # would share and clobber conversations.json / bridge.log /
        # bridge.pid. A genuinely absent slug still resolves to "default".
        _slug_raw = str(extra.get("slug") or _profile_env("AGENT_IDENTITY") or "")
        if _slug_raw:
            try:
                self.slug: str = validate_slug(_slug_raw)
            except ValueError:
                raise ValueError("agent365 configured slug is not path-safe") from None
        else:
            self.slug = ""
        self.host: str = str(extra.get("host") or "127.0.0.1")
        self.port: int = int(
            _profile_env("HERMES_BRIDGE_PORT") or extra.get("port") or _DEFAULT_PORT
        )

        # Tenant + blueprint identity (also pulled by load_bridge_config when
        # available, but env-first lookup keeps the plugin loadable when
        # generated config isn't on disk in the gateway's cwd).
        self.tenant_id: str = _profile_env("A365_TENANT_ID") or str(extra.get("tenant_id") or "")
        self.blueprint_app_id: str = _profile_env("A365_APP_ID") or str(extra.get("app_id") or "")
        self.blueprint_client_secret: str = _profile_env("A365_BLUEPRINT_CLIENT_SECRET") or str(
            extra.get("blueprint_client_secret") or ""
        )

        # #36: optional separate non-agentic Path B identity. Empty
        # defaults to the blueprint app (which fails AADSTS82001 on
        # outbound for #36's reasons). Operators following the #36
        # walk register a second Entra app + set these env vars.
        self.bf_app_id: str = _profile_env("A365_BF_APP_ID") or str(extra.get("bf_app_id") or "")
        self.bf_client_secret: str = _profile_env("A365_BF_CLIENT_SECRET") or str(
            extra.get("bf_client_secret") or ""
        )
        # #19: provider-resolved secrets are lazy and cached separately from
        # their plaintext slots. Adapter construction runs synchronously on
        # the gateway event loop, so it must never launch a keychain process.
        # Both lookups happen from `_make_bridge_config`, which `connect`
        # offloads to a worker thread.
        self._provider_secret: str = ""
        self._provider_bf_secret: str = ""

        generated_config_default = (
            self._hermes_home / "a365.generated.config.json"
            if _multiplex_active()
            else Path.cwd() / "a365.generated.config.json"
        )
        self._generated_config_path: Path = Path(
            extra.get("generated_config_path")
            or _profile_env("A365_GENERATED_CONFIG_PATH")
            or generated_config_default
        )

        # #160: same resolver as ``load_bridge_config``. Profile file, process
        # env, and per-agent env use one refusal rule, including when this
        # gateway has no slug.
        sender_policy = self._load_sender_allowlist()
        self._allowed_users: tuple[str, ...] = sender_policy.allowed_users
        self._allowed_user_aliases = sender_policy.allowed_user_aliases
        self._allow_all_users = sender_policy.allow_all_users
        self._upn_resolver: Any = None
        self._sender_allowlist_configured = sender_policy.configured
        self._allow_client_bf_channels = self._load_allow_client_bf_channels(extra)
        self._reactions_dispatch_agent_turn = _extra_bool(
            extra, "reactions_dispatch_agent_turn", default=False
        )
        if not sender_policy.configured:
            logger.warning(
                "agent365 sender allowlist is not configured; denying every "
                "end user until A365_ALLOWED_USERS or A365_ALLOW_ALL_USERS "
                "is set in the profile env"
            )
        if warning := _import_bridge().sender_allowlist_path_b_warning(sender_policy):
            logger.warning(warning)

        # Slice 19o — durable conversation registry keyed on
        # `conversation.id`. Persists to
        # `~/.hermes/agents/<slug>/conversations.json` so proactive
        # sends and longer conversations work across uvicorn restarts.
        self._conversations_path: Path = Path(
            extra.get("conversations_path")
            or _profile_env("A365_CONVERSATIONS_PATH")
            or (self._hermes_home / "agents" / (self.slug or "default") / "conversations.json")
        )
        with _PERSIST_STATE_GUARD:
            initial_persist_state = _persist_state(self._conversations_path)
        with initial_persist_state["lock"]:
            self._conversations: ConversationRegistry = ConversationRegistry.load(
                self._conversations_path
            )
            self._persist_loaded_sequence = int(initial_persist_state["written"])
            self._persist_loaded_fingerprint = _registry_fingerprint(self._conversations)

        # Slice 19x-d (#4): conversations registry prune threshold.
        # Default 30 days matches Hermes' SessionStore reset policy.
        # Operators wire `await adapter.prune_conversations()` from cron
        # to drop dead chats without restarting the gateway.
        raw_prune = extra.get("conversations_prune_max_age_days")
        try:
            self._conversations_prune_max_age_days: float = (
                float(raw_prune) if raw_prune is not None else 30.0
            )
        except (ValueError, TypeError):
            self._conversations_prune_max_age_days = 30.0

        # #105 review follow-up: hard memory bound for the in-memory inbound
        # retry cache. Platform ``extra`` is the plugin's supported config
        # surface — and the ONLY place this cap is operator-supplied.
        #
        # Deliberately NOT coerced here: ``int(True)`` is 1 and ``int(3.7)`` is
        # 3, so coercing would silently turn a plausible mis-entry
        # (``idempotency_max_entries: true``) into a cap of 1 — which
        # near-destroys dedupe — and would pre-empt the normalization in
        # ``_IdempotencyCache.__post_init__``, the one place both runtimes
        # share. Pass the operator's value through untouched and let the cache
        # validate, clamp, and warn. Absent → the shipped default.
        raw_idempotency_cap = extra.get("idempotency_max_entries")
        self._idempotency_max_entries: Any = (
            10_000 if raw_idempotency_cap is None else raw_idempotency_cap
        )

        # Lazily-built runtime objects (populated in connect()).
        self._http_client: Any = None
        self._jwks_cache: Any = None  # AAD-v2 / A365 path (slice 19f)
        self._bf_jwks_cache: Any = None  # Bot Framework inbound (#34)
        self._idempotency_cache: Any = None
        self._fmi_cache: Any = None  # Path A T1/T2 cache (slice 19e)
        self._user_cache: Any = None  # Path A per-user final token cache
        self._bf_token_cache: Any = None  # Path B outbound bearer cache (#33)
        self._bridge_cfg: Any = None
        self._app: Any = None
        self._uvicorn_server: Any = None
        self._uvicorn_task: asyncio.Task | None = None
        self._bridge_pid_path: Path | None = None
        self._bridge_pid_owner_token: str | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._disconnecting = False
        self._disconnect_cleanup_active = False
        self._connect_starting = False
        self._connect_failed = False
        self._connect_ready = asyncio.Event()
        self._connect_ready.set()
        self._lifecycle_generation = 0
        self._chat_lifecycle_sequence = 0
        self._chat_lifecycle_generation: dict[str, int] = {}
        self._retiring_chats: set[str] = set()
        # Session keys whose hard interrupt is still inside the worker
        # thread. A timed-out wait must not start a second fence wait.
        self._hard_interrupt_inflight: set[str] = set()
        self._registry_evicting_chats: set[str] = set()
        self._registry_eviction_tasks: dict[str, asyncio.Task[bool]] = {}
        self._chat_teardown_tasks: dict[str, asyncio.Task[None]] = {}
        self._inbound_tasks_by_chat: dict[str, set[asyncio.Task[Any]]] = {}
        self._pre_auth_tasks: set[asyncio.Task[Any]] = set()
        self._pre_auth_tasks_by_chat: dict[str, set[asyncio.Task[Any]]] = {}
        self._pre_auth_semaphore = asyncio.Semaphore(_import_bridge().MAX_PRE_AUTH_IN_FLIGHT_POSTS)

        # Slice 19s — per-stream state for BF streaming-response protocol.
        # Keyed on the Hermes-side ``message_id`` (the activity id returned
        # by ``send()``). Values: ``{"bf_stream_id", "sequence", "last_emit_ts"}``.
        # Each ``edit_message`` call increments ``sequence``; the first call
        # captures the BF-side ``streamId`` from the 201 response. Entries
        # are dropped on ``finalize=True`` or terminal 403.
        self._streams: dict[tuple[str, str], dict[str, Any]] = {}

        # Slice 19s-bis — at most one active BF stream per conversation
        # (Microsoft's "one streaming sequence per user turn" rule from the
        # custom-engine-agents doc). Maps chat_id → message_id key into
        # ``self._streams``. ``send()`` consults this to decide whether to
        # start a stream or emit a non-streaming reply. Cleared on finalize
        # or terminal 403.
        self._active_stream_by_chat: dict[str, str] = {}
        # Personal chats: after ``streamType=final`` the BF stream slot is
        # cleared but Hermes' ``_keep_typing`` loop may still pulse until
        # ``on_processing_complete`` (#185). Suppress ``send_typing`` for
        # the rest of that turn once a final has landed.
        self._personal_stream_final_posted: set[str] = set()
        # Personal streams stopped via connector user-cancel 403: suppress
        # adapter typing pulses and fresh stream opens until the next outer
        # personal turn starts (#326 M2).
        self._personal_stream_cancelled: set[str] = set()
        self._personal_stream_plain_fallback_pending: dict[str, str] = {}
        # Personal turns nest when Hermes runs an in-band follow-up before
        # the outer stream consumer is cancelled. The outer 1:1 stream is
        # finalized only when this count returns to 0 (#161).
        self._personal_processing_depth: dict[str, int] = {}
        # A retried final that learns the stream is already completed is
        # success. Keyed by chat id → reply anchors for that landed turn.
        # A later final send for the same anchor does not open another
        # bubble. A follow-up whose reply_to is a different activity still
        # posts, even if the 403 is accepted after the nested start.
        self._personal_final_landed: dict[str, set[str]] = {}
        # Text for a nested personal follow-up while the outer 1:1 stream
        # is still open. Previews stay here; one plain reply is posted
        # when the follow-up final arrives.
        self._nested_personal_reply: dict[str, dict[str, Any]] = {}
        self._nested_personal_seq = 0

        # #54 branch-walk correction: Copilot Chat arrives as
        # ``groupChat`` and renders BF streaming activities silently,
        # even though BF accepts them. For non-personal conversations,
        # keep Hermes' stream-consumer out of fallback mode by buffering
        # streamed chunks under a synthetic message id and emitting one
        # normal ``send_reply`` only when ``edit_message(finalize=True)``
        # arrives. Maps synthetic message_id -> buffer state.
        self._coalesced_replies: dict[str, dict[str, Any]] = {}
        self._active_coalesced_reply_by_chat: dict[str, str] = {}
        self._active_coalesced_reply_by_turn: dict[tuple[str, str], str] = {}
        self._active_coalesced_reply_ids_by_chat: dict[str, set[str]] = {}
        self._coalesced_reply_tasks: dict[str, asyncio.Task] = {}
        self._coalesced_reply_survivors: dict[asyncio.Task[Any], str] = {}
        self._coalesced_reply_survivor_count_by_chat: dict[str, int] = {}
        self._lifecycle_owner_survivors: dict[asyncio.Task[Any], str] = {}
        self._lifecycle_owner_survivor_count_by_chat: dict[str, int] = {}
        self._coalesced_delivery_tail_by_turn: dict[tuple[str, str], asyncio.Event] = {}
        self._coalesced_generation_count_by_chat: dict[str, int] = {}
        self._coalesced_generation_count_by_turn: dict[tuple[str, str], int] = {}
        self._coalesced_turn_owners: dict[tuple[str, str], tuple[dict[str, Any], str]] = {}
        self._coalesced_turn_targets: dict[tuple[str, str], tuple[dict[str, Any], str, float]] = {}
        self._coalesced_turn_target_order_by_chat: dict[str, dict[tuple[str, str], None]] = {}
        self._coalesced_turn_target_count_by_chat: dict[str, int] = {}
        self._coalesced_turn_authority: dict[tuple[str, str], TurnAuthorityRecord] = {}

        # #123 live retest: Hermes cancels the stream-consumer task at turn
        # end while a non-personal ``send()`` is still awaiting its POST.
        # That cancellation is reported as "outbound operation cancelled",
        # and Hermes treats the chunk as already streamed, so the rest of
        # the answer is dropped. While a turn buffer is open, ``send`` and
        # ``edit_message`` only mutate local segments (ids ``turnbuf:<n>``);
        # ``on_processing_complete`` posts one merged reply on the session
        # task, which is not the cancelled consumer. Opened only for a
        # non-personal chat that has seen an inbound this lifetime.
        # A nested ``on_processing_start`` (Hermes queued follow-up) appends
        # another turn with its own inbound snapshot. ``on_processing_complete``
        # closes and posts only that innermost turn. Outer segments and their
        # ``turnbuf:`` ids stay while the outer turn is open. Each chunk is
        # posted once. A definite failure schedules a deferred retry only
        # when no turn is open. A timeout after the request was sent is
        # treated as delivered and is not posted again.
        # A background keep-alive (#155) posts a BF streaming informative
        # update only if the turn is still open inside the ~45s idle
        # window. ``on_processing_complete`` delivers the merged reply as
        # ``streamType=final`` on that stream (or opens one informative
        # sequence at flush when none exists). Plain ``send_reply`` is
        # only for rejected opens, user-cancelled streams, cap expiry,
        # and overflow chunks after the final. ``send`` does not await
        # those POSTs. Personal chats never open this buffer.
        # ``{"turns": [{"seq", "inbound", "validated_path", "activity_id",
        #   "open"}], "segments": [{"id", "text", "turn"}], "depth", "lock",
        #   "keepalive": {"stream_id", "sequence", "opened_mono",
        #   "last_emit_mono", "untracked", "stopped"}, "keepalive_task"}``.
        # The id is cleared only after a final the service accepted, or a
        # 403 that says the stream is already finished or cancelled. An
        # id that could not be stored (the buffer was replaced while the
        # opening POST was in flight) lives in ``_orphan_keepalive`` so
        # the next tick does not open a second stream.
        self._turn_buffers: dict[str, dict[str, Any]] = {}
        # #217 — first user turn after membersAdded / install on Copilot Chat.
        self._copilot_member_added_pending: dict[str, float] = {}
        self._copilot_member_added_claims: dict[str, dict[str, Any]] = {}
        self._copilot_min_stream_age_before_final_sec = _copilot_stream_timing_sec(
            "HERMES_A365_COPILOT_MIN_STREAM_AGE_BEFORE_FINAL_SEC",
        )
        self._copilot_first_turn_min_stream_age_before_final_sec = _copilot_stream_timing_sec(
            "HERMES_A365_COPILOT_FIRST_TURN_MIN_STREAM_AGE_SEC",
            default=_COPILOT_FIRST_TURN_STREAM_TIMING_DEFAULT_SEC,
        )
        self._copilot_short_turn_max_duration_sec = _copilot_stream_timing_sec(
            "HERMES_A365_COPILOT_SHORT_TURN_MAX_DURATION_SEC",
        )
        self._orphan_keepalive: dict[str, dict[str, Any]] = {}
        # Incremented when a turn buffer is dropped; late openers from an older
        # epoch must be finalized, even after a new turn starts (#203).
        self._keepalive_drop_epoch: dict[str, int] = {}
        self._turn_buffer_seq = 0
        self._suppressed_progress_seq = 0

        # Slice 19x-e (#27) — per-lifetime set of chat_ids the gateway has
        # captured an inbound for since boot. Used as ``send()``'s gate
        # for routing through the proactive ``sendToConversation`` path
        # rather than ``replyToActivity``: the latter requires a fresh
        # ``activity_id`` from this lifetime; the former does not.
        #
        # NOT persisted — every gateway restart starts fresh, so a
        # send() to a chat the registry knows about but the gateway
        # hasn't heard from this lifetime correctly takes the proactive
        # path. Surfaced during the v0.5.0 soak (2026-05-13); see #27
        # for the gating finding the registry-raw-as-gate logic missed.
        self._seen_inbounds_this_lifetime: set[str] = set()

        # M11 (#105): bridge the base's whole-turn in-flight signal
        # (`_active_sessions`, keyed by session key) into the registry's
        # conversation-id space. Recorded at dispatch: session_key → the
        # conversation_id it belongs to. `_active_conversation_ids()`
        # intersects this with the live `_active_sessions` so the registry
        # cap/prune never evict a conversation whose turn is running.
        # Self-cleans mappings whose session has ended.
        #
        # #130: that in-flight set is not enough for a card the human has not
        # answered yet. `handle_message` can return while the approval is
        # still outstanding, and Hermes may not keep `_active_sessions` for
        # the whole think-time. `_registry_protected_conversation_ids()`
        # also keeps chats with a live card capability or an open-ended
        # clarify, independent of the session guard.
        self._session_key_to_conv: dict[str, str] = {}
        self._pending_turn_fifo: dict[str, deque[Any]] = {}
        self._pending_queue_full_origins: dict[int, TurnAuthorityRecord] = {}
        extra_cfg = getattr(config, "extra", None) or {}
        try:
            fifo_max = int(extra_cfg.get("pending_turn_fifo_max", _DEFAULT_PENDING_TURN_FIFO_MAX))
        except (TypeError, ValueError):
            fifo_max = _DEFAULT_PENDING_TURN_FIFO_MAX
        self._pending_turn_fifo_max = max(1, fifo_max)
        self._agent_turn_guards: dict[str, asyncio.Event] = {}
        self._agent_turn_admissions: dict[str, asyncio.Task[Any]] = {}
        self._media_leases_by_session: dict[str, set[Path]] = {}

        # M11 (#105): registry snapshots receive a process-wide, per-path
        # sequence before their off-loop write is admitted. The shared writer
        # skips an older snapshot if a replacement adapter already landed a
        # newer one for the same path.
        self._persist_tasks: set[asyncio.Task[None]] = set()
        self._persist_semaphore = asyncio.Semaphore(_MAX_INBOUND_TASKS)
        self._persist_owner_sequence: int | None = None
        self._persist_previous_owner_sequence: int | None = None
        self._persist_activation_lock = asyncio.Lock()
        self._persist_activation_task: asyncio.Task[int] | None = None

        # Slice 19s-bis follow-up — Hermes' stream consumer can call
        # ``edit_message`` more than once with the same ``message_id``
        # after a legitimate ``finalize=True`` succeeds (e.g. an
        # ``_already_sent``/``_final_response_sent`` ordering quirk
        # double-finalises the same stream). After we drop stream state
        # on the legitimate close, those follow-ups arrive with
        # ``is_first=True`` and POST malformed activities:
        # ``streamType=final`` without ``streamId`` → 400 BadSyntax, or
        # ``streamSequence>1`` without ``streamId`` → 400. Both leave a
        # stuck "thinking" bubble on the user's surface.
        #
        # We track recently-finalized message_ids so duplicate calls
        # no-op (return success). 5-minute TTL is plenty (a BF stream
        # can't outlive 2 minutes; 5 covers slow-clock skew).
        self._recently_finalized: dict[tuple[str, str], float] = {}
        self._recently_finalized_ttl_sec = 300.0
        self._terminal_stream_failure_markers: dict[tuple[str, str], float] = {}

        # #53 — gateway status/lifecycle callbacks (retry/fallback traces,
        # terminal-failure summaries) are routed through
        # ``send_or_update_status`` when the adapter implements it (see
        # ``gateway/run.py`` ``_send_or_update_status_coro``). Copilot Chat
        # cannot edit a bubble in place (unlike Telegram, #30045), so for
        # non-personal chats we coalesce a burst of same-key status lines
        # into ONE bubble: append distinct lines under a synthetic key and
        # flush via a short debounce watchdog (mirrors the coalesced-reply
        # machinery above). Personal (Teams 1:1) status passes straight
        # through to ``send`` — Path A behaviour is preserved.
        self._coalesced_status: dict[str, dict[str, Any]] = {}
        self._coalesced_status_tasks: dict[str, asyncio.Task] = {}

        # #76c — outbound file transfer. Maps our generated ``consentId`` ->
        # {"path": <safe local path>, "name": <file name>} for a FileConsentCard
        # awaiting the user's Accept/Decline. Consumed (popped) by the
        # ``fileConsent/invoke`` handler; a consent the user never answers is
        # simply never uploaded. In-memory + per-lifetime (mirrors
        # ``_active_stream_by_chat``) — a gateway restart drops pending offers,
        # so a late Accept acks gracefully without an upload.
        self._pending_file_uploads: dict[str, dict[str, Any]] = {}
        self._file_consent_upload_tasks: set[asyncio.Task[Any]] = set()
        self._slash_confirm_followup_tasks_by_chat: dict[str, set[asyncio.Task[Any]]] = {}
        # Decline notices are sent once per consentId (BF invoke retries).
        self._file_consent_decline_notified: set[str] = set()
        self._card_capabilities: dict[str, dict[str, Any]] = {}
        # #130: a typed-answer wait has no live card capability. Open-ended
        # clarify never mints one. "Something else" consumes the choice card
        # and then waits the same way. chat_id → monotonic time the wait
        # started. Cap/prune skip these until the user answers, the chat is
        # torn down, or the card TTL elapses.
        self._awaiting_text_chats: dict[str, float] = {}
        self._card_action_tasks_by_chat: dict[str, set[asyncio.Task[Any]]] = {}
        self._outbound_tasks_by_chat: dict[str, set[asyncio.Task[Any]]] = {}

        # #73(c) — feedback-loop opt-in. Default on; operators disable via
        # A365_FEEDBACK_LOOP=0. Gates the channelData.feedbackLoop stamp so the
        # thumbs up/down affordance can be turned off without a code change.
        self._feedback_enabled = (
            _profile_env("A365_FEEDBACK_LOOP", "1") or "1"
        ).strip().lower() not in ("0", "false", "no", "off", "")

        # #82 — "continue in Teams" deep-link affordance on degraded Copilot Chat
        # replies. Default OFF (a UX-changing surface that needs walk validation
        # and could read as noise); operators opt in with A365_HANDOFF_LINK=1.
        self._handoff_link_enabled = (
            _profile_env("A365_HANDOFF_LINK", "0") or "0"
        ).strip().lower() in ("1", "true", "yes", "on")

        # R2/R3-P1 — EXACT tenant SharePoint/OneDrive hosts allowed as inbound file
        # downloadUrl / outbound uploadUrl destinations. Empty ⇒ fail-closed: file
        # transfer degrades to a text fallback until the operator pins the tenant
        # host(s) — a `*.sharepoint.com` suffix would accept an attacker-owned
        # tenant's session (customer-registrable zone).
        #
        # R3-P1: sourced from the PROFILE config (``extra.file_host_allowlist`` —
        # a list or a comma-separated string) first, so multiplexed profiles
        # (gateway.multiplex_profiles) each pin their OWN tenant rather than
        # sharing a process-env union. ``A365_FILE_HOST_ALLOWLIST`` is the
        # single-profile compatibility fallback.
        _fha = extra.get("file_host_allowlist")
        if _fha is None:
            _fha = _profile_env("A365_FILE_HOST_ALLOWLIST", "") or ""
        if isinstance(_fha, str):
            _fha_items: list[Any] = _fha.split(",")
        elif isinstance(_fha, (list, tuple)):
            _fha_items = list(_fha)
        else:
            # Misconfig (e.g. `file_host_allowlist: 5` / `true` / a mapping) — a
            # non-str/non-list is not a host list. Fail-closed (empty) rather than
            # crashing plugin load on ``list(<scalar>)``.
            _fha_items = []
        self._file_host_allowlist: tuple[str, ...] = tuple(
            str(h).strip().lower() for h in _fha_items if str(h).strip()
        )

        # #73(c) — message-id -> {reaction, feedback, ...} captured from
        # ``message/submitAction`` feedback invokes. Teams stores nothing, so we
        # keep the latest reaction per replied message (in-memory, per-lifetime).
        # #80 extends the same record with ``native_reactions`` for Teams
        # ``messageReaction`` add/remove.
        self._feedback_by_message_id: dict[str, dict[str, Any]] = {}
        # #80 — outbound activity id -> {conversation_id, tenant_id} for replies
        # this process produced. A messageReaction is accepted only when
        # ``replyToId`` hits this map. Bounded and cleared with the feedback map.
        self._bot_reply_ids: dict[str, dict[str, str]] = {}

        # #82 — Copilot→Teams handoff. Maps a minted continuation token ->
        # the origin conversation, tenant, Entra object id, and live Hermes
        # session id. In-memory + per-lifetime — a restart drops tokens and
        # the deep link acks without rebinding. ``_handoff_dispatch_tasks``
        # are the post-ack pins; disconnect cancels anything still queued.
        self._handoff_tokens: dict[str, dict[str, Any]] = {}
        self._handoff_dispatch_tasks: set[asyncio.Task[Any]] = set()

        # #73(c)/#82 — per-instance invoke registry: the shared #18 table plus
        # adapter-bound children that need adapter state (feedback map / handoff
        # tokens / ConversationRegistry). Passed to ``dispatch_invoke`` so the
        # module-level ``INVOKE_REGISTRY`` stays plugin-free.
        self._invoke_registry: dict[str, invoke.InvokeHandler] = {
            **invoke.INVOKE_REGISTRY,
            "message/submitAction": self._handle_feedback_submit,
            "message/fetchTask": self._handle_message_fetch_task,
            "handoff/action": self._handle_handoff_action,
        }
        self._register_pending_merge_guard()
        self._turn_authority_ledger: dict[tuple[str, str], TurnAuthorityRecord] = {}
        self._turn_authority_owners: dict[tuple[str, str], asyncio.Task[Any]] = {}
        self._turn_authority_watched_tasks: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()
        self._turn_frame_stack_tokens: dict[
            str, list[TurnAuthorityRecord | _UnboundTurnFrameType]
        ] = {}
        self._install_run_agent_turn_frame_wrapper()

    @property
    def name(self) -> str:
        return "Agent 365"

    # ── Configuration helpers ─────────────────────────────────────────────

    def _validate_generated_config_permissions(self) -> None:
        """Reject a configured plaintext file unless only its owner can read it."""
        try:
            mode = self._generated_config_path.stat().st_mode & 0o777
        except FileNotFoundError:
            return
        except OSError as e:
            raise RuntimeError(f"cannot verify generated-config permissions: {e}") from e
        if mode & 0o077:
            raise RuntimeError(
                "generated config is group/world-readable "
                f"(mode 0{mode:o}); chmod 600 {self._generated_config_path}"
            )

    def _load_secret_from_generated_config(self) -> str:
        """Best-effort read of `agentBlueprintClientSecret` from the
        local generated config. Returns empty string on miss."""
        self._validate_generated_config_permissions()
        try:
            data = json.loads(self._generated_config_path.read_text())
        except (OSError, json.JSONDecodeError):
            return ""
        secret = data.get("agentBlueprintClientSecret") if isinstance(data, dict) else None
        if not isinstance(secret, str) or not secret:
            return ""
        return secret

    def _ensure_secret(self) -> str:
        if self.blueprint_client_secret:
            return self.blueprint_client_secret
        secret = self._load_secret_from_generated_config()
        if secret:
            return secret
        # #19: the provider tier, consulted only after env AND the generated
        # config have both missed.
        #
        # The result is cached in its OWN field, never written back into
        # `blueprint_client_secret`. Writing it back would put a keychain
        # value in the slot the plaintext tiers own, so the very next call
        # would short-circuit on it and a secret rotated into the generated
        # config afterwards could never win — falsifying the rotation-safety
        # property this precedence exists to provide.
        #
        # Only a HIT is cached. `resolve_secret` degrades a transient provider
        # failure — backend down, keychain locked, lookup timed out — to the
        # same "" a genuine miss returns, so caching "" would pin that failure
        # for the life of this object. Re-consulting instead costs one keychain
        # subprocess per connect attempt, not per turn: `_make_bridge_config`
        # has a single call site, in `connect`.
        #
        # This does not depend on how the gateway retries. It happens to build
        # a fresh adapter per reconnect attempt, so a cached "" would be
        # discarded anyway — but that is the harness's choice, not a contract
        # this module can lean on, and an embedder calling `connect()` twice on
        # one instance still recovers from a transient outage. Note the
        # converse does not hold: a HIT is pinned for the object's life, so
        # such an embedder will not see a secret rotated at rest until it
        # builds a new adapter. That is the same trade the plaintext tiers
        # make, and rotation into the generated config still wins immediately.
        cached = self._provider_secret
        if cached:
            return cached
        found = _resolve_secret_at_rest(self.tenant_id, self.blueprint_app_id, existing="")
        self._provider_secret = found
        return found

    def _ensure_bf_secret(self) -> str:
        """Resolve the Path B secret with the same fill-a-miss contract."""
        if self.bf_client_secret:
            return self.bf_client_secret
        if self._provider_bf_secret:
            return self._provider_bf_secret
        found = _resolve_secret_at_rest(self.tenant_id, self.bf_app_id, existing="")
        self._provider_bf_secret = found
        return found

    def _clear_provider_secret_cache(self) -> None:
        """Force a reconnect to observe provider-only credential rotation."""
        self._provider_secret = ""
        self._provider_bf_secret = ""

    def _load_sender_allowlist(self) -> Any:
        """Resolve the sender policy shared with ``activity-bridge serve``."""
        bridge = _import_bridge()
        scoped: dict[str, str] = {}
        for key in bridge.SENDER_ALLOWLIST_ENV_KEYS:
            value = _profile_env(key)
            if value is not None:
                scoped[key] = value
        return bridge.resolve_runtime_sender_allowlist(
            self._hermes_home,
            process_env=scoped,
            slug=self.slug or "",
        )

    def _load_allow_client_bf_channels(self, extra: dict[str, Any]) -> bool:
        bridge = _import_bridge()
        scoped: dict[str, str] = {}
        value = _profile_env(bridge.ALLOW_CLIENT_BF_CHANNELS_ENV_KEY)
        if value is not None:
            scoped[bridge.ALLOW_CLIENT_BF_CHANNELS_ENV_KEY] = value
        enabled = bridge.resolve_allow_client_bf_channels(
            self._hermes_home,
            process_env=scoped,
        )
        return enabled or _extra_bool(extra, "allow_client_bf_channels", default=False)

    def _make_bridge_config(self) -> Any:
        """Construct a `BridgeConfig` for the bridge helpers (token
        acquisition, JWT validation, send_reply)."""
        bridge = _import_bridge()
        # A plaintext secret file remains an exposure even when a higher
        # precedence environment value wins, so validate it unconditionally.
        self._validate_generated_config_permissions()
        secret = self._ensure_secret()
        bf_secret = self._ensure_bf_secret()
        if not (self.tenant_id and self.blueprint_app_id and secret):
            raise RuntimeError(
                "agent365 adapter is missing tenant_id / blueprint_app_id / "
                "blueprint_client_secret — check A365_TENANT_ID, A365_APP_ID, "
                "and A365_BLUEPRINT_CLIENT_SECRET (or generated config path)"
            )
        if bool(self.bf_app_id) != bool(bf_secret):
            missing = "A365_BF_CLIENT_SECRET" if self.bf_app_id else "A365_BF_APP_ID"
            raise RuntimeError(
                "agent365 Path B identity is only partially configured; "
                f"{missing} is required when its matching value is set"
            )
        log_path = self._hermes_home / "agents" / (self.slug or "default") / "bridge.log"
        pid_path = log_path.with_name("bridge.pid")
        # Env wins. ``extra.agent_identity_ids`` (string or list) is the
        # fallback when the env var is unset or blank. Parsed here, at
        # the BridgeConfig boundary, so a reconnect observes a rotated
        # allowlist. The activity body is not an input.
        extra = getattr(self.config, "extra", {}) or {}
        raw_identity_ids = _profile_env("A365_AGENT_IDENTITY_IDS")
        if not (isinstance(raw_identity_ids, str) and raw_identity_ids.strip()):
            raw_identity_ids = extra.get("agent_identity_ids")
        return bridge.BridgeConfig(
            slug=self.slug or "default",
            tenant_id=self.tenant_id,
            blueprint_client_id=self.blueprint_app_id,
            blueprint_client_secret=secret,
            webhook_url="",  # unused — we dispatch via handle_message instead
            log_path=log_path,
            pid_path=pid_path,
            bf_app_id=self.bf_app_id,
            bf_client_secret=bf_secret,
            idempotency_max_entries=self._idempotency_max_entries,
            agent_identity_ids=bridge.parse_agent_identity_ids(raw_identity_ids),
            allowed_users=self._allowed_users,
            allowed_user_aliases=self._allowed_user_aliases,
            allow_all_users=self._allow_all_users,
            sender_allowlist_configured=self._sender_allowlist_configured,
            allow_client_bf_channels=self._allow_client_bf_channels,
        )

    # ── FastAPI app construction (separated for testability) ──────────────

    def build_app(self) -> Any:
        """Build the FastAPI app this adapter serves on `connect()`.

        Exposed on the instance so unit tests can drive routes via
        ``fastapi.testclient.TestClient(adapter.build_app())`` without
        binding a real socket.
        """
        bridge = _import_bridge()
        from fastapi import Body, FastAPI, Header, HTTPException
        from fastapi.responses import JSONResponse

        app = FastAPI(
            title=f"agent365 adapter — {self.slug or 'default'}",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )

        app.add_middleware(
            bridge.BoundedRequestBodyMiddleware,
            max_bytes=bridge.MAX_ACTIVITY_BODY_BYTES,
        )
        # Starlette wraps middleware in reverse registration order. Admission
        # is outermost so slow/chunked bodies are counted before buffering; the
        # inner limiter still bounds every admitted body before JWT work.
        app.add_middleware(
            bridge.PreAuthAdmissionMiddleware,
            semaphore=self._pre_auth_semaphore,
            owner=self,
        )

        # Caches are bound here so build_app() is callable from tests
        # without having to also call connect(). Production connect()
        # builds them once before this method runs.
        if self._jwks_cache is None:
            self._jwks_cache = bridge._JwksCache()
        if self._bf_jwks_cache is None:
            self._bf_jwks_cache = bridge._JwksCache()
        if self._idempotency_cache is None:
            self._idempotency_cache = bridge._IdempotencyCache(
                ttl_seconds=bridge.DEFAULT_IDEMPOTENCY_TTL_SECONDS,
                max_entries=getattr(
                    self._bridge_cfg,
                    "idempotency_max_entries",
                    self._idempotency_max_entries,
                ),
            )

        @app.get("/healthz")
        async def healthz() -> dict[str, Any]:
            return {"ok": True}

        @app.post("/api/messages")
        async def messages(
            activity: dict[str, Any] = Body(...),  # noqa: B008
            authorization: str | None = Header(default=None),
        ) -> Any:
            if self._connect_failed:
                return JSONResponse(
                    {"status": "unavailable", "reason": "connect_failed"},
                    status_code=503,
                )
            if self._connect_starting:
                await self._connect_ready.wait()
                if self._connect_failed:
                    return JSONResponse(
                        {"status": "unavailable", "reason": "connect_failed"},
                        status_code=503,
                    )
            await self._activate_persist_owner()
            try:
                bridge._validate_activity_structure(activity)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            # Slice 19j — serviceUrl gate before anything else.
            service_url = activity.get("serviceUrl") or ""
            trusted_suffixes = bridge.DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES
            if not trusted_suffixes:
                logger.warning("inbound 403 reason=config-bug detail=empty-trusted-suffixes")
                raise HTTPException(
                    status_code=403,
                    detail="trusted_service_url_suffixes is empty — refusing to "
                    "process inbound activity. This is a config bug.",
                )
            if not bridge._is_trusted_service_url(service_url, trusted_suffixes):
                logger.warning(
                    "inbound 403 reason=untrusted-service-url host=%s",
                    bridge._safe_url_host(service_url),
                )
                raise HTTPException(
                    status_code=403,
                    detail="untrusted serviceUrl",
                )

            _in_conv = activity.get("conversation")
            _in_conv = _in_conv if isinstance(_in_conv, dict) else {}
            _in_from = activity.get("from")
            _in_from = _in_from if isinstance(_in_from, dict) else {}
            chat_id = str(_in_conv.get("id") or "")
            lifecycle_action = _lifecycle_registry_action(activity)
            request_generation = self._lifecycle_generation
            request_chat_generation = self._chat_generation(chat_id)
            request_client = self._http_client
            self._register_pre_auth_chat_task(chat_id)

            # Bearer presence check (shared by Path A and Path B).
            try:
                token = bridge._extract_bearer_token(authorization)
            except bridge.JwtValidationError as exc:
                logger.warning(
                    "inbound 401 reason=%s",
                    "missing-bearer-token" if not authorization else "invalid-bearer-token",
                )
                detail = "missing bearer token" if not authorization else "invalid bearer token"
                raise HTTPException(status_code=401, detail=detail) from exc

            # #34 — peek unverified `iss` to pick the right validator.
            # BF tokens (Direct Line / Teams via Bot Service / Test in
            # Web Chat) say ``https://api.botframework.com``; A365 /
            # MCP Platform tokens say
            # ``https://login.microsoftonline.com/<tid>/v2.0``.
            # Unverified peek is a routing hint only — both validator
            # branches do full signature checks, so a malformed token
            # gets rejected either way; default to the A365 path on
            # peek failure to preserve pre-#34 behaviour.
            claims: dict[str, Any] = {}
            iss = bridge.peek_unverified_iss(token)
            # L4 (#100, #106 review) — capture the JWT-validated path (which
            # validator passes: BF -> Path B, AAD-v2 -> Path A) so decoupled
            # agent-loop sends bind to it via the ConversationRef, never
            # re-deriving the path from the untrusted activity body.
            validated_path: str | None = "B" if iss == bridge.BF_ISSUER else "A"
            if iss == bridge.BF_ISSUER:
                # #36: when the operator has migrated the bot's
                # `--appid` to the non-agentic Path B identity, BF
                # signs inbound tokens with `aud = bf_app_id` rather
                # than the blueprint. Use bf_app_id when set; fall
                # back to blueprint to preserve pre-#36 behaviour
                # (bot's --appid still being the blueprint).
                bf_expected_aud = self.bf_app_id or self.blueprint_app_id
                logger.info(
                    "inbound path=B (iss=%s aud=%s…)",
                    bridge._safe_log_field(iss),
                    bf_expected_aud[:8] if bf_expected_aud else "",
                )
                try:
                    claims = await bridge.validate_inbound_jwt_bf(
                        token=token,
                        expected_app_id=bf_expected_aud,
                        expected_service_url=service_url,
                        channel_id=activity.get("channelId"),
                        client=self._http_client,
                        cache=self._bf_jwks_cache,
                    )
                except bridge.JwtValidationError as e:
                    logger.warning("inbound 403 path=B reason=%s", bridge._safe_log_field(e))
                    raise HTTPException(status_code=403, detail="invalid bearer token") from e

            else:
                logger.info("inbound path=A (iss=%s)", bridge._safe_log_field(iss))
                try:
                    claims = await bridge.validate_inbound_jwt(
                        token=token,
                        tenant_id=self.tenant_id,
                        expected_app_id=self.blueprint_app_id,
                        azp_allowlist=bridge.DEFAULT_INBOUND_AZP_ALLOWLIST,
                        client=self._http_client,
                        cache=self._jwks_cache,
                    )
                except bridge.JwtValidationError as e:
                    logger.warning("inbound 403 path=A reason=%s", bridge._safe_log_field(e))
                    raise HTTPException(status_code=403, detail="invalid bearer token") from e

            channel_reject = bridge._inbound_channel_rejection_reason(
                activity, allow_client_bf_channels=self._allow_client_bf_channels
            )
            if channel_reject is not None:
                logger.warning("inbound 403 reason=%s", bridge._safe_log_field(channel_reject))
                raise HTTPException(status_code=403, detail="end user is not authorized")

            if self._disconnecting:
                return JSONResponse(
                    {"status": "unavailable", "reason": "disconnecting"},
                    status_code=503,
                )
            if not self._lifecycle_is_current(
                request_generation, request_client
            ) or not self._chat_lifecycle_is_current(chat_id, request_chat_generation):
                return JSONResponse(
                    {"status": "unavailable", "reason": "lifecycle_changed"},
                    status_code=503,
                )

            pairing_ids = bridge._activity_body_user_candidates(activity)
            sender_ids = bridge._activity_user_candidates(activity, claims=claims)
            authorized_sender_id = bridge._canonical_activity_user(activity, claims=claims)
            chat_type = bridge._activity_chat_type(activity)
            if bridge._activity_requires_end_user_auth(activity):
                auth_check = getattr(self, "_is_sender_authorized", None)
                alias_decisions: list[Any] = []
                if callable(auth_check):
                    alias_decisions = [
                        auth_check(sender_id, chat_type, chat_id) for sender_id in pairing_ids
                    ]
                    decision = (
                        True
                        if True in alias_decisions
                        else False
                        if False in alias_decisions
                        else None
                    )
                    if decision:
                        authorized_sender_id = next(
                            sender_id
                            for sender_id, alias_decision in zip(
                                pairing_ids, alias_decisions, strict=True
                            )
                            if alias_decision is True
                        )
                else:
                    decision = None
                # #160: the profile list is the decision ``serve`` uses.
                # Hermes may not widen it. A Hermes deny is extra only for
                # a sender that list also rejects — pairing often returns
                # True for opaque ``from.id`` while the operator listed an
                # AAD object id or UPN, and that sender is still admitted.
                # The event identity is then the listed alias. On allow-all,
                # the Hermes-true alias chosen above stays the event identity.
                allowed_users = self._allowed_users
                aliases = {}
                if self._upn_resolver is not None:
                    self._upn_resolver.refresh_in_background()
                    aliases = self._upn_resolver.resolved_aliases(
                        allow_stale=validated_path == "B"
                    )
                    allowed_users += tuple(aliases)
                local_ok = bridge._activity_user_authorized(
                    activity,
                    allowed_users=allowed_users,
                    allow_all=self._allow_all_users,
                    claims=claims,
                )
                if not local_ok:
                    decision = False
                else:
                    decision = True
                    if not self._allow_all_users:
                        listed_identity = self._listed_allowlist_user_identity(
                            activity, sender_ids=sender_ids, aliases=aliases
                        )
                        if listed_identity is not None:
                            authorized_sender_id = listed_identity
                if not decision:
                    logger.warning("inbound 403 reason=unauthorized-end-user")
                    raise HTTPException(status_code=403, detail="end user is not authorized")

            if self._disconnecting:
                return JSONResponse(
                    {"status": "unavailable", "reason": "disconnecting"},
                    status_code=503,
                )
            if (
                chat_id in self._retiring_chats or chat_id in self._registry_evicting_chats
            ) and lifecycle_action != "evict":
                return JSONResponse({"status": "acked", "reason": "conversation_retiring"})
            # The eviction request owns teardown and must not register itself
            # as message work: its child teardown task cancels every other
            # inbound owner for the chat.
            if lifecycle_action != "evict" and not self._register_inbound_task(chat_id):
                return JSONResponse(
                    {"status": "unavailable", "reason": "inbound_backlog_full"},
                    status_code=503,
                )

            logger.info(
                "inbound activity type=%s action=%s channelId=%s from=%s "
                "convType=%s conv=%s membersAdded=%s membersRemoved=%s",
                bridge._safe_log_field(activity.get("type")),
                bridge._safe_log_field(activity.get("action")),
                bridge._safe_log_field(activity.get("channelId")),
                bridge._safe_log_field(_in_from.get("id")),
                bridge._safe_log_field(_in_conv.get("conversationType")),
                bridge._safe_log_field(_in_conv.get("id")),
                bool(activity.get("membersAdded")),
                bool(activity.get("membersRemoved")),
            )

            # Slice 19w-a (#18) — invoke activities are a synchronous
            # request/response wire: the reply is the HTTP response of THIS POST
            # (HTTP body = the invokeResponse body, HTTP status = the invoke
            # status). They must NOT fall through to handle_message (fire-and-
            # forget, no sync return channel) — the pre-#18 bug (Microsoft logs
            # 200, user sees no response).
            #
            # Intercepted BEFORE the idempotency dedupe (#96): an invoke is
            # synchronous and today's names (task/fetch) are local + idempotent,
            # so a Bot Framework retry must re-render its taskInfo, not receive
            # the {status:duplicate} marker (which is not a valid invokeResponse
            # body). Invokes never enter the agent loop, so bypassing the message
            # dedupe cannot double-fire it; when a side-effectful invoke name
            # lands, 19w-g adds per-name response replay. A handler crash
            # returns the canonical empty ack (HTTP 200 + JSON {}, #132),
            # never a 5xx — Teams reads the HTTP status as the invoke status.
            if str(activity.get("type") or "") == "invoke":
                invoke_name = str(activity.get("name") or "")
                # #76c — fileConsent/invoke is the user's Accept/Decline on an
                # outbound FileConsentCard. It drives an upload side-effect (PUT
                # bytes to a OneDrive session) + a FileInfoCard ack, so it is NOT
                # a #18 typed-invoke child (task/fetch/search) and never enters
                # the agent loop. Handled here, ahead of the message dedupe, so a
                # BF retry re-acks idempotently (the pending entry is popped on
                # first handling — see ``_handle_file_consent``).
                if invoke_name == _FILE_CONSENT_INVOKE:
                    try:
                        resp = await self._handle_file_consent(
                            activity, validated_path=validated_path
                        )
                    except Exception as e:
                        logger.error("agent365 fileConsent handler crashed: %s", e)
                        # No real invokeResponse. Same wire as serve (#132).
                        resp = invoke.empty_invoke_ack()
                    logger.info("inbound invoke name=%s status=%s", invoke_name, resp.status)
                    return JSONResponse(resp.body, status_code=resp.status)
                # Context assembly (_inbound_path_tag / build_invoke_context) is
                # inside the try too: a wire-shape surprise on the live walk must
                # degrade to the canonical empty ack (#132), never an unhandled
                # HTTP 500 that Microsoft reads as an outage.
                try:
                    path_tag = validated_path if validated_path in ("A", "B") else "unknown"
                    ctx = invoke.build_invoke_context(activity, claims=claims, path_tag=path_tag)
                    resp = await invoke.dispatch_invoke(ctx, registry=self._invoke_registry)
                except Exception as e:
                    logger.error("agent365 invoke handler failed: name=%s %s", invoke_name, e)
                    resp = invoke.empty_invoke_ack()
                logger.info("inbound invoke name=%s status=%s", invoke_name, resp.status)
                # BF wire: the HTTP body is the invokeResponse *body*, and the
                # HTTP status is its status — NOT a {status, body} wrapper (an
                # SDK abstraction the transport unwraps). v0.8.0 walk: Teams
                # rejected the wrapper with "Unable to reach app"; the taskInfo
                # must be the top-level body.
                return JSONResponse(resp.body, status_code=resp.status)

            # Slice 19i — dedupe (conversationId, activityId). A retryable
            # teardown-backlog response forgets its key below so the connector
            # can retry; successful lifecycle controls remain deduped so a
            # stale remove/add retry cannot cross a later reinstall/uninstall.
            delivery_id = bridge._activity_delivery_id(
                activity,
                validated_path=validated_path or "",
                tenant_id=self.tenant_id,
            )
            if delivery_id is not None and self._idempotency_cache.is_duplicate(delivery_id):
                return JSONResponse({"status": "duplicate"})

            # #80 — Teams messageReaction add/remove, only after the serviceUrl,
            # JWT, end-user, and replay gates above. The body tenant is checked
            # inside the handler (fail closed). This does not update the
            # conversation registry: a reaction is not a reply target.
            if str(activity.get("type") or "").casefold() == "messagereaction":
                return await self._handle_message_reaction(
                    activity, authorized_sender_id=authorized_sender_id
                )

            # #77 — a card Action.Submit arrives as a ``message`` with ``value``
            # (our ``hermes_kind`` tag) and no user text. It is an approval/
            # clarify control signal, not a user turn: route it to the gateway
            # resolver and ack, never dispatch it to the agent loop. After the
            # dedupe so a BF retry is dropped (a re-resolve is harmless but
            # wasteful).
            card_action = self._extract_card_action(activity)
            if card_action is not None:
                return await self._handle_card_action(
                    activity, card_action, authorized_sender_id=authorized_sender_id
                )

            # #79 — BF lifecycle activities (install add/remove,
            # membersAdded) are channel-control, not user turns, but they
            # carry the conversation reference we need for proactive
            # delivery. Capture it on add (so #33/#67 proactive can reach a
            # chat the operator installed the agent into but nobody has
            # messaged), and evict on uninstall (so we stop POSTing into a
            # conversation the tenant removed us from, rather than waiting
            # out the 30-day prune). We deliberately do NOT add to
            # ``_seen_inbounds_this_lifetime``: a lifecycle activity has no
            # user-message activity id, so ``send()`` must route via the
            # proactive ``sendToConversation`` path, never replyToActivity.
            # Out of the agent loop either way — ack-and-bail.
            if lifecycle_action is not None:
                conv = activity.get("conversation")
                lifecycle_conv_id = (
                    conv.get("id")
                    if isinstance(conv, dict) and isinstance(conv.get("id"), str)
                    else None
                )
                ref = None
                if lifecycle_action == "evict":
                    # Uninstall needs only the validated conversation id. Do
                    # not make cleanup depend on projecting unrelated fields:
                    # an oversized activity id/name must not leave stale
                    # registry, stream, or watchdog state behind.
                    #
                    # installationUpdate remove on the personal Teams 1:1 evicts
                    # only that registry record. Sibling Copilot app threads for
                    # the same user and bot still run teardown (#156) but keep
                    # their cached ref (#358). conversationUpdate bot removal
                    # stays single-chat.
                    if (
                        str(activity.get("type") or "") == "installationUpdate"
                        and str(activity.get("action") or "").lower() == "remove"
                    ):
                        # JWT aud is not a bot id. A weak audience must not
                        # widen uninstall to another app's conversations.
                        registry_ids = self._uninstall_conversation_ids(activity)
                        teardown_ids = self._uninstall_teardown_conversation_ids(
                            activity
                        )
                        registry_evict_ids = (
                            set(registry_ids)
                            if set(registry_ids) != set(teardown_ids)
                            else None
                        )
                        target_ids = teardown_ids
                    else:
                        registry_evict_ids = None
                        target_ids = [lifecycle_conv_id] if lifecycle_conv_id else []
                    if target_ids and not await self._evict_conversations(
                        target_ids, registry_evict_ids=registry_evict_ids
                    ):
                        if delivery_id is not None:
                            self._idempotency_cache.forget(delivery_id)
                        return JSONResponse(
                            {
                                "status": "unavailable",
                                "reason": "eviction_backlog_full",
                            },
                            status_code=503,
                        )
                else:
                    if not self._inbound_lifecycle_is_current(
                        chat_id,
                        request_generation,
                        request_chat_generation,
                    ):
                        return JSONResponse({"status": "acked", "reason": "lifecycle_changed"})
                    ref = ConversationRef.from_activity(activity)
                if ref is not None:
                    self._note_copilot_member_added_pending(
                        lifecycle_conv_id,
                        activity,
                        validated_path,
                    )
                    # L4 (#100, #106 review follow-up): stamp the JWT-validated
                    # path on lifecycle-captured refs too, so a later proactive
                    # mint off this ref binds to the validated path rather than
                    # re-deriving it from the untrusted body. The main dispatch
                    # branch below already stamps it; the lifecycle capture path
                    # (install-then-proactive-without-a-user-message) was missed.
                    ref.validated_path = validated_path
                    # "upsert" — capture-if-missing only. A lifecycle activity
                    # has no replyToActivity-able id and no agentic ids, so it
                    # must NEVER overwrite a richer captured user-message ref.
                    existing = self._conversations.get(ref.conversation_id)
                    if existing is None or not existing.raw:
                        reservation = await self._reserve_registry_mutation()
                        if reservation is None:
                            if delivery_id is not None:
                                self._idempotency_cache.forget(delivery_id)
                            return JSONResponse(
                                {
                                    "status": "unavailable",
                                    "reason": "persistence_handoff",
                                },
                                status_code=503,
                            )
                        try:
                            self._conversations.upsert(ref)
                            # M11 (#105): lifecycle capture is a growth path too.
                            self._enforce_registry_cap(ref.conversation_id)
                        except BaseException:
                            _complete_persist_mutation(reservation[0], reservation[1])
                            raise
                        await self._persist_conversations(reservation)
                logger.info(
                    "inbound lifecycle type=%s action=%s conv=%s",
                    str(activity.get("type") or ""),
                    lifecycle_action,
                    lifecycle_conv_id or "?(no conv.id)",
                )
                return JSONResponse({"status": "acked", "lifecycle": lifecycle_action})

            # Slice 19q — channel-control + synthetic agents-channel
            # probes ack-and-bail before the registry upsert. They're
            # transient or aren't user messages, so persisting them in
            # the registry would just churn ``last_inbound_activity_id``.
            if not _should_dispatch(activity):
                channel_data = activity.get("channelData")
                event_type = ""
                if isinstance(channel_data, dict):
                    event_type = str(channel_data.get("eventType") or "")
                logger.debug(
                    "inbound acked without dispatch: unhandled activity type=%s eventType=%s",
                    bridge._safe_log_field(activity.get("type")),
                    bridge._safe_log_field(event_type),
                )
                return JSONResponse({"status": "acked", "reason": "unhandled_type"})

            if not self._inbound_lifecycle_is_current(
                chat_id,
                request_generation,
                request_chat_generation,
            ):
                return JSONResponse({"status": "acked", "reason": "lifecycle_changed"})

            # Dispatchable messages need a real activity id: the steady-state
            # outbound path replies to that activity. Lifecycle/control events
            # may legitimately omit it, but they have already acked above.
            activity_id = activity.get("id")
            if not isinstance(activity_id, str) or not activity_id:
                logger.warning("inbound acked without dispatch: missing or invalid activity id")
                return JSONResponse({"status": "acked", "reason": "unroutable"})

            if not _inbound_message_has_agent_content(activity):
                logger.debug(
                    "inbound acked without dispatch: empty message type=%s id=%s",
                    bridge._safe_log_field(activity.get("type")),
                    bridge._safe_log_field(activity_id),
                )
                return JSONResponse({"status": "acked", "reason": "empty_message"})

            admission_event = self._activity_to_event(
                activity,
                media=([], [], MessageType.TEXT),
                authorized_user_id=authorized_sender_id,
            )
            sk = self._session_key_for(admission_event)
            admission_key = sk or f"agent365:{chat_id}"
            if not self._reserve_agent_turn_admission(admission_key):
                return JSONResponse(
                    {"status": "unavailable", "reason": "active_turns_full"},
                    status_code=503,
                )

            # Slice 19o — upsert into the durable registry. ``send()``,
            # ``send_typing()``, and ``send_image()`` all look up by
            # ``conversation.id`` here.
            ref = ConversationRef.from_activity(activity)
            if ref is None:
                # M11 (#105) review follow-up: from_activity() rejects a
                # missing conversation id or an identity projection that
                # cannot fit the durable-entry ceiling. Ack the webhook so BF
                # does not retry a permanently unroutable payload, but stop
                # before media extraction and the agent loop. Dispatching here
                # would either leave a new chat with no outbound target or let
                # an existing chat reply against its previously cached activity.
                logger.warning(
                    "inbound acked without dispatch: unroutable conversation reference type=%s",
                    str(activity.get("type") or ""),
                )
                return JSONResponse({"status": "acked", "reason": "unroutable"})

            # L4 (#100): stamp the validated path so later decoupled mints
            # off this ref bind to it, not the body.
            ref.validated_path = validated_path
            reservation = await self._reserve_registry_mutation()
            if reservation is None:
                if delivery_id is not None:
                    self._idempotency_cache.forget(delivery_id)
                return JSONResponse(
                    {"status": "unavailable", "reason": "persistence_handoff"},
                    status_code=503,
                )
            try:
                # Check the durable registry before recording this inbound.
                first_inbound_for_conversation = ref.conversation_id not in self._conversations
                self._capture_coalesced_turn_target(ref)
                self._conversations.upsert(ref)
                # Slice 19x-e (#27): record that this gateway lifetime
                # has captured an inbound for this chat. Drives the
                # send() gate that picks replyToActivity vs
                # sendToConversation. Per-lifetime, not persisted.
                seen = self._seen_inbounds_this_lifetime
                first_inbound_this_lifetime = not seen
                seen.add(ref.conversation_id)
                if first_inbound_this_lifetime:
                    _configure_plugin_logging()
                # L2 (#105): bound the set, but NEVER evict the chat we just
                # received — the send() gate above routes reply-vs-proactive
                # off its membership, so evicting it would misroute THIS turn's
                # response to sendToConversation. Trim arbitrary OTHER entries
                # down to the cap (set.pop() can't hit a discarded key).
                if len(seen) > _MAX_SEEN_INBOUNDS:
                    seen.discard(ref.conversation_id)
                    # ``and seen`` guards the degenerate cap<=0 case (would
                    # otherwise pop() an empty set → KeyError).
                    while len(seen) >= _MAX_SEEN_INBOUNDS and seen:
                        seen.pop()
                    seen.add(ref.conversation_id)
                # M11 (#105): bound the registry on the hot growth path.
                # #130: this inbound is the answer to an open-ended clarify, so
                # the prompt no longer needs its own protection. The current
                # conversation id still cannot be evicted by this upsert.
                self._awaiting_text_chats.pop(ref.conversation_id, None)
                self._enforce_registry_cap(ref.conversation_id)
            except BaseException:
                _complete_persist_mutation(reservation[0], reservation[1])
                raise
            await self._persist_conversations(reservation)

            if not self._inbound_lifecycle_is_current(
                chat_id,
                request_generation,
                request_chat_generation,
            ):
                return JSONResponse({"status": "acked", "reason": "lifecycle_changed"})

            # Build event + dispatch through Hermes' loop.
            # #76 — download any inbound attachments (images/files) into the
            # media cache so the agent's auto-vision / document path sees them.
            request_media_leases: set[Path] = set()
            try:
                media = await self._extract_inbound_media(
                    activity,
                    validated_path=validated_path,
                    lease_paths=request_media_leases,
                )
            except BaseException:
                self._release_media_paths(request_media_leases)
                raise
            if not self._inbound_lifecycle_is_current(
                chat_id,
                request_generation,
                request_chat_generation,
            ):
                self._release_media_paths(request_media_leases)
                return JSONResponse({"status": "acked", "reason": "lifecycle_changed"})
            try:
                event = self._activity_to_event(
                    activity,
                    media=media,
                    authorized_user_id=authorized_sender_id,
                )
            except BaseException:
                self._release_media_paths(request_media_leases)
                raise
            # M11 (#105): `handle_message` spawns the real turn as a base
            # background task and returns — the turn (incl. any approval/clarify
            # suspend) outlives this call. Record session_key → conversation_id
            # before dispatch so concurrent teardown can find the task from the
            # instant it is spawned. The ContextVar is inherited by that task
            # and every child it creates; teardown sets the guard before asking
            # Hermes to cancel the session, so a cancellation-resistant old turn
            # remains unable to emit into a later reinstall of the same chat.
            #
            # so `_active_conversation_ids()` can see this conversation as
            # in-flight (via the base's live `_active_sessions`) for the WHOLE
            # turn and keep the registry cap/prune from evicting its reply
            # target underneath it.
            turn_guard = asyncio.Event()
            origin_key = sk if sk is not None else admission_key
            if not self.admit_turn_authority(
                activity,
                origin_key,
                message_id=str(getattr(event, "message_id", "") or activity.get("id") or ""),
                authorized_user_id=authorized_sender_id,
                first_inbound_for_conversation=first_inbound_for_conversation,
            ):
                self._release_media_paths(request_media_leases)
                self._release_agent_turn_admission(admission_key)
                return JSONResponse({"status": "acked", "reason": "unroutable"})
            activity_id = str(activity.get("id") or "")
            if activity_id:
                admitted = self._ledger_record_for_message(activity_id, ref.conversation_id)
                if admitted is not None:
                    self._attach_coalesced_turn_authority(admitted)
            if sk is not None:
                self._session_key_to_conv[sk] = ref.conversation_id
                turn_guard = self._agent_turn_guards.setdefault(sk, turn_guard)
                self._media_leases_by_session.setdefault(sk, set()).update(request_media_leases)
            turn_token = _AGENT_TURN_LIFECYCLE.set(
                (
                    id(self),
                    ref.conversation_id,
                    request_generation,
                    request_chat_generation,
                    turn_guard,
                )
            )
            try:
                await self.handle_message(event)
            except BaseException:
                if sk is not None:
                    self._release_request_media_leases(sk, request_media_leases)
                else:
                    self._release_media_paths(request_media_leases)
                raise
            finally:
                _AGENT_TURN_LIFECYCLE.reset(turn_token)
            if sk is not None:
                owner = getattr(self, "_session_tasks", {}).get(sk)
                if isinstance(owner, asyncio.Task):
                    self._note_session_task_chat(sk)
                    self._watch_agent_turn_owner(sk, turn_guard, owner)
                elif sk not in getattr(self, "_active_sessions", {}):
                    self._agent_turn_guards.pop(sk, None)
                    self._release_request_media_leases(sk, request_media_leases)
                else:
                    self._release_request_media_leases(sk, request_media_leases)
            else:
                self._release_media_paths(request_media_leases)
                self._release_agent_turn_admission(admission_key)
            return JSONResponse({"status": "dispatched"})

        return app

    # ── #76 inbound file/media ────────────────────────────────────────────

    def _media_cache_dir(self) -> Path:
        """#76: platform media cache — ``{HERMES_HOME}/platforms/agent365/media``.
        Absolute paths under here go into ``MessageEvent.media_urls``; the gateway
        reads them for auto-vision / documents (matches the whatsapp_cloud
        adapter's per-platform cache convention)."""
        return self._hermes_home / "platforms" / "agent365" / "media"

    @staticmethod
    def _release_media_paths(paths: set[Path]) -> None:
        by_cache: dict[Path, set[Path]] = {}
        for path in paths:
            by_cache.setdefault(path.parent, set()).add(path)
        for cache_dir, cache_paths in by_cache.items():
            media_state = _media_cache_state(cache_dir)
            with media_state["lock"]:
                media_state["leased"].difference_update(cache_paths)

    def _release_session_media_leases(self, session_key: str) -> None:
        paths = self._media_leases_by_session.pop(session_key, set())
        self._release_media_paths(paths)

    def _release_request_media_leases(self, session_key: str, request_paths: set[Path]) -> None:
        session_paths = self._media_leases_by_session.get(session_key)
        if session_paths is not None:
            session_paths.difference_update(request_paths)
            if not session_paths:
                self._media_leases_by_session.pop(session_key, None)
        self._release_media_paths(request_paths)

    def _prepare_media_cache(self, *, protected_paths: set[Path] | None = None) -> Path:
        cache_dir = self._media_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(cache_dir, 0o700)
        now = time.time()
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for item in cache_dir.iterdir():
            try:
                st = item.lstat()
            except OSError:
                continue
            if protected_paths is not None and item in protected_paths:
                continue
            if not stat.S_ISREG(st.st_mode) or item.is_symlink():
                continue
            if now - st.st_mtime > _MEDIA_CACHE_TTL_SEC:
                with contextlib.suppress(OSError):
                    item.unlink()
                continue
            os.chmod(item, 0o600)
            entries.append((st.st_mtime, st.st_size, item))
            total += st.st_size
        for _mtime, size, item in sorted(entries):
            if total <= _MEDIA_CACHE_QUOTA_BYTES:
                break
            try:
                item.unlink()
                total -= size
            except OSError:
                pass
        return cache_dir

    async def _reply_bearer(
        self, activity: dict[str, Any], validated_path: str | None
    ) -> str | None:
        """Mint the reply bearer, reused to download an inbound image's
        ``contentUrl`` (Teams serves inline-image content with the bot's
        Connector token). Returns None on any failure. The token audience for
        attachment download is walk-validated at #89."""
        chat_id = str((activity.get("conversation") or {}).get("id") or "")
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if client is None or self._bridge_cfg is None:
            return None
        try:
            bridge = _import_bridge()
            token, _p = await self._await_outbound(
                chat_id,
                bridge.acquire_reply_token(
                    client=client,
                    cfg=self._bridge_cfg,
                    activity=activity,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=validated_path,
                ),
                propagate_cancel=True,
            )
            if not self._lifecycle_is_current(
                generation, client
            ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                return None
            return token
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("agent365 inbound-media token mint failed: %s", e)
            return None

    async def _download_inbound_media(
        self,
        url: str,
        *,
        headers: dict[str, str] | None,
        extension: str,
        max_bytes: int,
        chat_id: str = "",
        lease_paths: set[Path] | None = None,
    ) -> tuple[str, int] | None:
        """Download one inbound attachment into the media cache; return its local
        path or None. Best-effort (a failed download is logged + skipped so the
        text still dispatches) and size-capped. ``cache_name`` must be
        caller-sanitised — it is joined onto the cache dir."""
        chat_id = str(chat_id)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if (
            client is None
            or not self._lifecycle_is_current(generation, client)
            or not self._chat_lifecycle_is_current(chat_id, chat_generation)
        ):
            return None
        cap = min(_MAX_INBOUND_MEDIA_BYTES, max(0, max_bytes))
        if cap <= 0:
            return None
        cache_dir = self._media_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        media_state = _media_cache_state(cache_dir)
        with media_state["lock"]:
            cache_dir = self._prepare_media_cache(
                protected_paths=media_state["inflight"] | media_state["leased"]
            )
            used = 0
            completed_files: list[tuple[float, int, Path]] = []
            eviction_candidates: list[tuple[float, int, Path]] = []
            for item in cache_dir.iterdir():
                if item in media_state["inflight"]:
                    continue
                try:
                    st = item.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and not item.is_symlink():
                    used += st.st_size
                    completed_files.append((st.st_mtime, st.st_size, item))
                    if item not in media_state["leased"]:
                        eviction_candidates.append((st.st_mtime, st.st_size, item))
            # A byte quota alone still permits millions of zero-byte files.
            # Reserve one inode under the same process-wide cache lock used for
            # bytes, evicting the oldest completed files while never touching a
            # download another adapter instance has in flight.
            inflight_count = len(media_state["inflight"])
            for _mtime, size, item in sorted(eviction_candidates):
                if len(completed_files) + inflight_count < _MAX_MEDIA_CACHE_FILES:
                    break
                try:
                    item.unlink()
                except OSError:
                    continue
                used -= size
                completed_files.remove((_mtime, size, item))
            if len(completed_files) + inflight_count >= _MAX_MEDIA_CACHE_FILES:
                logger.warning("agent365 inbound media cache file cap reserved; dropped")
                return None
            if used + int(media_state["reserved"]) + cap > _MEDIA_CACHE_QUOTA_BYTES:
                logger.warning("agent365 inbound media cache quota reserved; dropped")
                return None
            media_state["reserved"] += cap
            out = cache_dir / f"{secrets.token_hex(20)}{extension}"
            media_state["inflight"].add(out)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = -1
        written = 0
        completed = False
        try:
            outbound_task, outbound_added = self._register_outbound_task(chat_id)
        except RuntimeError as e:
            logger.warning("agent365 inbound media download rejected: %s", e)
            with media_state["lock"]:
                media_state["reserved"] = max(0, int(media_state["reserved"]) - cap)
                media_state["inflight"].discard(out)
            return None
        try:
            # R2-P1: stream + bound. Never buffer resp.content (an allowed endpoint
            # could return an arbitrarily large body → memory exhaustion). Reject an
            # oversized Content-Length up front, then read incrementally and abort
            # once we exceed the cap — without consuming the rest of the body.
            # Review-F1: follow_redirects=False + explicit 2xx so a 3xx can't
            # re-target the (bearer-bearing) request past the validated URL.
            async with client.stream(
                "GET", url, headers=headers or {}, timeout=30.0, follow_redirects=False
            ) as resp:
                status_code = int(getattr(resp, "status_code", 0) or 0)
                if status_code < 200 or status_code >= 300:
                    logger.warning(
                        "agent365 inbound media non-2xx status=%s host=%s",
                        status_code,
                        _import_bridge()._safe_url_host(url),
                    )
                    return None
                clen = resp.headers.get("Content-Length") if resp.headers else None
                if clen is not None:
                    try:
                        if int(clen) > cap:
                            logger.warning(
                                "agent365 inbound media Content-Length %s over cap; dropped", clen
                            )
                            return None
                    except ValueError:
                        pass  # unparseable — fall through to the streamed bound
                fd = os.open(out, flags, 0o600)
                async for chunk in resp.aiter_bytes():
                    written += len(chunk)
                    if written > cap:
                        logger.warning(
                            "agent365 inbound media over %d-byte cap while streaming; aborted", cap
                        )
                        return None
                    view = memoryview(chunk)
                    while view:
                        consumed = os.write(fd, view)
                        view = view[consumed:]
                os.fchmod(fd, 0o600)
                os.fsync(fd)
            if not self._lifecycle_is_current(
                generation, client
            ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                return None
            completed = True
        except asyncio.CancelledError:
            logger.warning("agent365 inbound media download cancelled by lifecycle")
            raise
        except Exception as e:
            logger.warning(
                "agent365 inbound media download failed host=%s error=%s",
                _import_bridge()._safe_url_host(url),
                type(e).__name__,
            )
            return None
        finally:
            if fd >= 0:
                os.close(fd)
            if not completed:
                with contextlib.suppress(OSError):
                    out.unlink()
            self._unregister_outbound_task(chat_id, outbound_task, outbound_added)
            with media_state["lock"]:
                media_state["reserved"] = max(0, int(media_state["reserved"]) - cap)
                media_state["inflight"].discard(out)
                if completed and lease_paths is not None:
                    media_state["leased"].add(out)
                    lease_paths.add(out)
        return (str(out), written) if completed and out.exists() else None

    async def _extract_inbound_media(
        self,
        activity: dict[str, Any],
        *,
        validated_path: str | None,
        lease_paths: set[Path] | None = None,
    ) -> tuple[list[str], list[str], MessageType]:
        """#76(a/b): download Teams inbound attachments into the media cache so
        the agent's auto-vision (images) / document path sees them. Returns
        ``(media_urls, media_types, message_type)``. Best-effort; a failed
        attachment is skipped. No-op when there are no attachments (the common
        text turn, and every Copilot Chat turn — files are unsupported on CC)."""
        attachments = activity.get("attachments")
        if not isinstance(attachments, list) or not attachments:
            return [], [], MessageType.TEXT
        if len(attachments) > _MAX_INBOUND_ATTACHMENTS:
            logger.warning("agent365 inbound attachment count exceeds cap; attachments dropped")
            return [], [], MessageType.TEXT
        media_urls: list[str] = []
        media_types: list[str] = []
        saw_image = saw_file = False
        chat_id = str((activity.get("conversation") or {}).get("id") or "")
        remaining = _MAX_INBOUND_ACTIVITY_MEDIA_BYTES
        deadline = time.monotonic() + _MEDIA_ACTIVITY_DEADLINE_SEC
        # Review-F1: the connector allowlist gates where the reply bearer may be
        # sent (image contentUrls). Prefer the operator-configured suffixes; fall
        # back to the bridge default so validation is never silently disabled.
        bridge = _import_bridge()
        connector_suffixes = (
            self._bridge_cfg.trusted_service_url_suffixes
            if self._bridge_cfg is not None
            else bridge.DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES
        )
        image_bearer: str | None = None  # minted once, lazily, for image contentUrls
        for _i, att in enumerate(attachments):
            if time.monotonic() > deadline or remaining <= 0:
                logger.warning("agent365 inbound media activity budget exhausted")
                break
            if not isinstance(att, dict):
                continue
            ctype = str(att.get("contentType") or "")
            if ctype.startswith("image/"):
                url = att.get("contentUrl")
                if not isinstance(url, str) or not url or url.startswith("data:"):
                    continue  # inline data: URIs carry bytes directly — deferred
                # Review-F1: never mint/send the reply bearer to a body-supplied
                # host that isn't the Bot Framework connector (SSRF / bearer exfil).
                if not _is_safe_fetch_url(url, connector_suffixes):
                    logger.warning(
                        "agent365 inbound image contentUrl off connector allowlist; "
                        "skipped host=%s",
                        bridge._safe_url_host(url),
                    )
                    continue
                if image_bearer is None:
                    image_bearer = await self._reply_bearer(activity, validated_path)
                if image_bearer is None:
                    continue
                ext = mimetypes.guess_extension(ctype.split(";", 1)[0]) or ".bin"
                downloaded = await self._download_inbound_media(
                    url,
                    headers={"Authorization": f"Bearer {image_bearer}"},
                    extension=ext,
                    max_bytes=remaining,
                    chat_id=chat_id,
                    lease_paths=lease_paths,
                )
                if downloaded is not None:
                    path, size = downloaded
                    remaining -= size
                    media_urls.append(path)
                    media_types.append(ctype)
                    saw_image = True
            elif ctype == _TEAMS_FILE_DOWNLOAD_INFO:
                content = att.get("content")
                content = content if isinstance(content, dict) else {}
                url = content.get("downloadUrl")
                if not isinstance(url, str) or not url:
                    continue
                # downloadUrl is a pre-authenticated SharePoint/OneDrive link.
                # R2-P1: pin it to the configured tenant hosts (exact match) before
                # the GET — a `*.sharepoint.com` suffix would accept another
                # customer's tenant. Empty allowlist ⇒ fail-closed.
                if not _is_allowed_file_host(url, self._file_host_allowlist):
                    logger.warning(
                        "agent365 inbound file downloadUrl not on the configured "
                        "tenant host allowlist; skipped host=%s",
                        bridge._safe_url_host(url),
                    )
                    continue
                file_type = str(content.get("fileType") or "").lower()
                ext = f".{file_type}" if file_type and file_type.isalnum() else ".bin"
                downloaded = await self._download_inbound_media(
                    url,
                    headers=None,
                    extension=ext,
                    max_bytes=remaining,
                    chat_id=chat_id,
                    lease_paths=lease_paths,
                )
                if downloaded is not None:
                    path, size = downloaded
                    remaining -= size
                    media_urls.append(path)
                    media_types.append(_TEAMS_FILE_DOWNLOAD_INFO)
                    saw_file = True
        message_type = (
            MessageType.PHOTO
            if saw_image
            else MessageType.DOCUMENT
            if saw_file
            else MessageType.TEXT
        )
        return media_urls, media_types, message_type

    def _activity_to_event(
        self,
        activity: dict[str, Any],
        media: tuple[list[str], list[str], MessageType] | None = None,
        authorized_user_id: str | None = None,
    ) -> MessageEvent:
        conv = activity.get("conversation") or {}
        sender = activity.get("from") or {}
        recipient = activity.get("recipient")
        recipient_id = str(recipient.get("id") or "") if isinstance(recipient, dict) else ""
        text = _strip_recipient_mention(
            str(activity.get("text") or ""),
            activity.get("entities"),
            recipient_id,
        )
        chat_id = str(conv.get("id") or "")
        chat_type = _import_bridge()._activity_chat_type(activity)
        source = SessionSource(
            platform=self.platform,
            chat_id=chat_id,
            chat_name=chat_id,  # 19o replaces with the resolved display name
            chat_type=chat_type,
            user_id=(
                authorized_user_id
                if authorized_user_id is not None
                else _import_bridge()._canonical_activity_user(activity)
            ),
            user_name=str(sender.get("name") or ""),
            message_id=str(activity.get("id") or ""),
        )
        # #76 — media downloaded by the async _extract_inbound_media step; the
        # message_type reflects the attachment kind (PHOTO/DOCUMENT) or TEXT.
        media_urls, media_types, media_message_type = media or ([], [], MessageType.TEXT)
        return MessageEvent(
            text=text,
            message_type=media_message_type,
            source=source,
            raw_message=activity,
            message_id=str(activity.get("id") or ""),
            timestamp=datetime.now(),
            media_urls=media_urls,
            media_types=media_types,
        )

    def _prepare_bridge_pid_publication(self) -> None:
        cfg = self._bridge_cfg
        if cfg is None:
            self._bridge_pid_path = None
            self._bridge_pid_owner_token = None
            return
        self._bridge_pid_path = Path(cfg.pid_path)
        self._bridge_pid_owner_token = secrets.token_hex(16)

    def _publish_bridge_pid_if_ready(self) -> None:
        path = self._bridge_pid_path
        token = self._bridge_pid_owner_token
        task = self._uvicorn_task
        if path is None or token is None or task is None or task.done():
            return
        bridge = _import_bridge()
        try:
            _claim_bridge_pid_owner(path, token)
            bridge.write_pid_file(path)
        except OSError as exc:
            self._retire_bridge_pid_file()
            if _bridge_pid_owner_current(path) == token:
                _release_bridge_pid_owner(path, token)
            logger.warning(
                "agent365 bridge pid publish failed at %s: %s",
                path,
                type(exc).__name__,
            )

    def _retire_bridge_pid_file(self) -> None:
        path = self._bridge_pid_path
        token = self._bridge_pid_owner_token
        if path is None or token is None:
            return
        if _bridge_pid_owner_current(path) != token:
            return
        try:
            if path.is_file():
                try:
                    recorded = int(path.read_text().strip())
                except OSError as exc:
                    logger.warning(
                        "agent365 bridge pid retire failed at %s: %s",
                        path,
                        type(exc).__name__,
                    )
                    return
                except ValueError:
                    return
                if recorded != os.getpid():
                    return
            bridge = _import_bridge()
            bridge.remove_pid_file(path)
        except OSError as exc:
            logger.warning(
                "agent365 bridge pid retire failed at %s: %s",
                path,
                type(exc).__name__,
            )
        else:
            _release_bridge_pid_owner(path, token)

    def _bridge_pid_uvicorn_done(self, task: asyncio.Task[Any]) -> None:
        with contextlib.suppress(Exception):
            self._retire_bridge_pid_file()

    # ── Connection lifecycle ──────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        async with self._lifecycle_lock:
            return await self._connect(is_reconnect=is_reconnect)

    async def _connect(self, *, is_reconnect: bool = False) -> bool:
        """Build the bridge runtime + start uvicorn on `self.port`.

        ``is_reconnect`` is part of the ``BasePlatformAdapter.connect``
        contract — the gateway's reconnection watcher forwards it
        (``gateway/run.py`` calls ``adapter.connect(is_reconnect=...)``).
        The a365 adapter rebuilds its runtime the same way on a fresh
        connect or a reconnect (``close()`` tears down the prior uvicorn
        task + http client, so a reconnect starts clean), so the flag is
        accepted for contract compatibility. Without this parameter the
        gateway raises ``unexpected keyword argument 'is_reconnect'`` and
        the platform never connects.
        """
        if self._disconnecting:
            logger.warning("agent365 connect deferred while outbound tasks retire")
            return False
        self._register_pending_merge_guard()
        _configure_plugin_logging()
        if is_reconnect:
            # Provider hits are intentionally cached during one connection,
            # but a reconnect is the operator-visible boundary for picking up
            # a keychain/Vault rotation without replacing the adapter object.
            self._clear_provider_secret_cache()
        self._lifecycle_generation += 1
        bridge = _import_bridge()
        try:
            import httpx
            import uvicorn
        except ImportError as e:
            logger.error("agent365 adapter missing extras: %s", e)
            self._set_fatal_error("missing_extras", str(e), retryable=False)
            return False

        try:
            # Keychain providers are synchronous and may wait for an OS
            # credential prompt up to their timeout. Keep that wait off the
            # shared gateway loop so other platforms and the gateway connect
            # watchdog continue to run.
            self._bridge_cfg = await asyncio.to_thread(self._make_bridge_config)
            if not self._allow_all_users and any("@" in entry for entry in self._allowed_users):
                self._upn_resolver = bridge.UpnObjectIdResolver(self._bridge_cfg)
                await asyncio.to_thread(self._upn_resolver.refresh)
            self._prepare_bridge_pid_publication()
        except RuntimeError as e:
            logger.error("agent365 adapter config error: %s", e)
            self._set_fatal_error("config_error", str(e), retryable=False)
            return False

        if self._http_client is None:
            self._http_client = httpx.AsyncClient()
        if self._fmi_cache is None:
            self._fmi_cache = bridge._FmiCache()
        if self._user_cache is None:
            self._user_cache = bridge._UserTokenCache()
        if self._bf_token_cache is None:
            self._bf_token_cache = bridge._BfTokenCache()

        if self._app is None:
            self._app = self.build_app()

        config = uvicorn.Config(
            self._app,
            host=self.host,
            port=self.port,
            log_level="info",
            access_log=False,
            lifespan="on",
        )
        self._uvicorn_server = uvicorn.Server(config)
        self._connect_starting = True
        self._connect_failed = False
        self._connect_ready.clear()
        self._uvicorn_task = asyncio.create_task(self._uvicorn_server.serve())
        self._uvicorn_task.add_done_callback(self._bridge_pid_uvicorn_done)

        # Wait for uvicorn to flip its ``started`` flag before we
        # report ready — otherwise the gateway's status check could
        # race the bind.
        deadline = time.monotonic() + _UVICORN_STARTUP_TIMEOUT_SEC
        try:
            while time.monotonic() < deadline:
                if getattr(self._uvicorn_server, "started", False):
                    break
                if self._uvicorn_task.done():
                    exc = self._uvicorn_task.exception()
                    logger.error("agent365 uvicorn died during startup: %s", exc)
                    self._set_fatal_error(
                        "uvicorn_startup_failed",
                        str(exc) if exc else "unknown",
                        retryable=True,
                    )
                    if await self._run_failed_connect_cleanup():
                        raise asyncio.CancelledError()
                    return False
                await asyncio.sleep(0.05)
            else:
                logger.error("agent365 uvicorn did not start within 10s")
                self._set_fatal_error(
                    "uvicorn_startup_timeout",
                    "uvicorn did not flip started=True within 10s",
                    retryable=True,
                )
                if await self._run_failed_connect_cleanup():
                    raise asyncio.CancelledError()
                return False
        except asyncio.CancelledError:
            await self._run_failed_connect_cleanup()
            raise

        try:
            await self._activate_persist_owner(tentative=True)
        except asyncio.CancelledError:
            await self._run_failed_connect_cleanup()
            raise
        except Exception as e:
            logger.error("agent365 persistence activation failed: %s", e)
            if await self._run_failed_connect_cleanup():
                raise asyncio.CancelledError() from e
            self._set_fatal_error("persistence_activation_failed", str(e), retryable=True)
            return False
        self._commit_persist_owner()
        self._publish_bridge_pid_if_ready()
        self._mark_connected()
        self._connect_starting = False
        self._connect_ready.set()
        logger.info(
            "agent365 adapter listening on http://%s:%s/api/messages",
            self.host,
            self.port,
        )
        return True

    async def _cleanup_failed_connect_runtime(self) -> None:
        http_client = self._http_client
        self._http_client = None
        self._connect_failed = True
        self._connect_starting = False
        self._connect_ready.set()
        self._disconnecting = True
        self._disconnect_cleanup_active = True
        self._lifecycle_generation += 1
        self._retire_all_agent_turns()
        self._chat_lifecycle_generation.clear()
        self._mark_disconnected()
        await self._disconnect(http_client)
        self._release_failed_persist_owner()

    async def _run_failed_connect_cleanup(self) -> bool:
        cleanup = asyncio.create_task(self._cleanup_failed_connect_runtime())
        current = asyncio.current_task()
        cancelled = bool(current is not None and current.cancelling())
        if current is not None:
            while current.cancelling():
                current.uncancel()
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
                if current is not None:
                    current.uncancel()
        cleanup.result()
        return cancelled

    async def disconnect(self) -> None:
        async with self._lifecycle_lock:
            self._disconnecting = True
            self._disconnect_cleanup_active = True
            self._lifecycle_generation += 1
            self._retire_all_agent_turns()
            for session_key in set(self._pending_messages) | set(self._pending_turn_fifo):
                self._clear_session_pending_turn_state(session_key)
            self._chat_lifecycle_generation.clear()
            http_client = self._http_client
            await self._finalize_keepalive_streams_before_http_teardown()
            self._http_client = None
            self._mark_disconnected()
            cleanup_task = asyncio.create_task(self._disconnect(http_client))
            cancelled = False
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup_task.result()
            if cancelled:
                raise asyncio.CancelledError()

    async def _disconnect(self, http_client: Any) -> None:
        self._retire_bridge_pid_file()
        current = asyncio.current_task()
        try:
            await self._stop_uvicorn()
            await self._drain_pre_auth_tasks(current)
            await self.cancel_background_tasks()
            await self._drain_chat_teardowns()
            await self._drain_persist_tasks()
            await self._drain_coalesced_reply_tasks(current)
            await self._drain_file_consent_upload_tasks()
        finally:
            await self._finish_disconnect(http_client, current)

    async def _drain_chat_teardowns(self) -> None:
        # One eviction owns its nested teardown and then durable persistence.
        # Track the outer owner when present; counting both would double the
        # admission bound and could drop the task that actually spans persist.
        task_chats = {
            task: chat_id
            for chat_id, task in self._registry_eviction_tasks.items()
            if not task.done()
        }
        owned_chats = set(task_chats.values())
        task_chats.update(
            {
                task: chat_id
                for chat_id, task in self._chat_teardown_tasks.items()
                if chat_id not in owned_chats and not task.done()
            }
        )
        if not task_chats:
            return
        done, pending = await asyncio.wait(
            task_chats,
            timeout=_COALESCED_REPLY_SHUTDOWN_TIMEOUT_SEC,
        )
        for task in done:
            self._consume_coalesced_reply_task_result(task)
        if pending:
            logger.warning(
                "agent365 disconnect left %d lifecycle owner(s) draining",
                len(pending),
            )
            for task in pending:
                self._track_lifecycle_owner_survivor(task, task_chats[task])

    async def _drain_pre_auth_tasks(self, current: asyncio.Task[Any] | None) -> None:
        tasks = {task for task in self._pre_auth_tasks if task is not current and not task.done()}
        for task in tasks:
            task.cancel()
        if not tasks:
            return
        done, pending = await asyncio.wait(
            tasks,
            timeout=_COALESCED_REPLY_SHUTDOWN_TIMEOUT_SEC,
        )
        for task in done:
            self._consume_coalesced_reply_task_result(task)
        for task in pending:
            self._track_lifecycle_owner_survivor(task, "")

    async def _stop_uvicorn(self) -> None:
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        if self._uvicorn_task is not None:
            try:
                await asyncio.wait_for(self._uvicorn_task, timeout=10.0)
            except (TimeoutError, asyncio.CancelledError) as e:
                logger.warning("agent365 uvicorn shutdown noise: %s", e)
            except Exception as e:
                logger.warning("agent365 uvicorn shutdown noise: %s", e)
            self._uvicorn_task = None
            self._uvicorn_server = None

    async def _drain_persist_tasks(self) -> None:
        tasks = {task for task in self._persist_tasks if not task.done()}
        if self._persist_activation_task is not None and not self._persist_activation_task.done():
            tasks.add(self._persist_activation_task)
        if not tasks:
            return
        done, pending = await asyncio.wait(
            tasks,
            timeout=_COALESCED_REPLY_SHUTDOWN_TIMEOUT_SEC,
        )
        for task in done:
            self._consume_coalesced_reply_task_result(task)
        if pending:
            logger.warning(
                "agent365 disconnect left %d registry write(s) draining",
                len(pending),
            )
            for task in pending:
                self._track_lifecycle_owner_survivor(task, "")

    async def _drain_coalesced_reply_tasks(self, current: asyncio.Task[Any] | None) -> None:
        existing_survivors = set(self._coalesced_reply_survivors)
        task_chats = dict(self._coalesced_reply_survivors)
        for message_id, task in self._coalesced_reply_tasks.items():
            state = self._coalesced_replies.get(message_id) or {}
            task_chats[task] = str(state.get("chat_id") or "")
        for state in self._coalesced_replies.values():
            chat_id = str(state.get("chat_id") or "")
            for task in (
                state.get("finalize_task"),
                state.get("finalize_owner_task"),
            ):
                if isinstance(task, asyncio.Task):
                    task_chats[task] = chat_id
        for chat_id, tasks in self._card_action_tasks_by_chat.items():
            for task in tasks:
                task_chats[task] = chat_id
        for key, task in self._coalesced_status_tasks.items():
            state = self._coalesced_status.get(key) or {}
            task_chats[task] = str(state.get("chat_id") or "")
        for chat_id, tasks in self._outbound_tasks_by_chat.items():
            for task in tasks:
                task_chats[task] = chat_id
        for chat_id, tasks in self._inbound_tasks_by_chat.items():
            for task in tasks:
                task_chats[task] = chat_id
        shutdown_tasks = [task for task in task_chats if task is not current]
        for task in shutdown_tasks:
            if task not in existing_survivors:
                task.cancel()
        for message_id in list(self._coalesced_replies):
            self._drop_coalesced_reply_state(
                message_id,
                cancel_task=False,
                restore_turn_target=False,
            )
        if shutdown_tasks:
            done, pending = await asyncio.wait(
                shutdown_tasks,
                timeout=_COALESCED_REPLY_SHUTDOWN_TIMEOUT_SEC,
            )
            for task in done:
                self._consume_coalesced_reply_task_result(task)
            if pending:
                logger.warning(
                    "agent365 coalesced reply shutdown timed out with %d task(s)",
                    len(pending),
                )
                for task in pending:
                    if task not in existing_survivors:
                        task.cancel()
                    self._track_coalesced_reply_survivor(task, task_chats.get(task, ""))

    async def _finalize_keepalive_streams_before_http_teardown(self) -> None:
        """Post keep-alive finals while ``_http_client`` is still usable."""
        self._cancel_turn_buffer_retries()
        for chat_id, buf in list(self._turn_buffers.items()):
            self._cancel_keepalive_prompt_task(buf)
            self._cancel_segment_informative_task(buf)
            await self._cancel_keepalive_and_close(str(chat_id), buf)
        self._turn_buffers.clear()
        self._copilot_member_added_claims.clear()
        for orphan_chat in list(self._orphan_keepalive):
            state = self._orphan_keepalive.get(orphan_chat) or {}
            inbound = state.get("inbound")
            await self._teardown_orphan_keepalive(
                str(orphan_chat),
                inbound=inbound if isinstance(inbound, dict) else None,
            )

    async def _finish_disconnect(
        self,
        http_client: Any,
        current: asyncio.Task[Any] | None,
    ) -> None:
        late_tasks: dict[asyncio.Task[Any], str] = {}
        for message_id, task in self._coalesced_reply_tasks.items():
            state = self._coalesced_replies.get(message_id) or {}
            late_tasks[task] = str(state.get("chat_id") or "")
        for state in self._coalesced_replies.values():
            chat_id = str(state.get("chat_id") or "")
            for task in (
                state.get("finalize_task"),
                state.get("finalize_owner_task"),
            ):
                if isinstance(task, asyncio.Task) and task is not current:
                    late_tasks[task] = chat_id
        for task, chat_id in late_tasks.items():
            task.cancel()
            self._track_coalesced_reply_survivor(task, chat_id)
        for message_id in list(self._coalesced_replies):
            self._drop_coalesced_reply_state(
                message_id,
                cancel_task=False,
                restore_turn_target=False,
            )
        self._coalesced_reply_tasks.clear()
        self._coalesced_replies.clear()
        self._active_coalesced_reply_by_chat.clear()
        self._active_coalesced_reply_by_turn.clear()
        self._active_coalesced_reply_ids_by_chat.clear()
        self._coalesced_delivery_tail_by_turn.clear()
        self._coalesced_generation_count_by_chat.clear()
        self._coalesced_generation_count_by_turn.clear()
        self._coalesced_turn_owners.clear()
        self._coalesced_turn_targets.clear()
        self._coalesced_turn_target_order_by_chat.clear()
        self._coalesced_turn_target_count_by_chat.clear()
        self._cancel_turn_buffer_retries()
        informative_tasks: list[asyncio.Task[Any]] = []
        for _chat_id, buf in list(self._turn_buffers.items()):
            self._cancel_keepalive_prompt_task(buf)
            seg_task = buf.get("segment_informative_task")
            self._cancel_segment_informative_task(buf)
            if isinstance(seg_task, asyncio.Task) and not seg_task.done():
                informative_tasks.append(seg_task)
        if informative_tasks:
            await asyncio.gather(*informative_tasks, return_exceptions=True)
        self._turn_buffers.clear()
        self._copilot_member_added_claims.clear()
        self._orphan_keepalive.clear()
        for stream_key in list(self._streams):
            message_id = stream_key[1]
            chat_id = stream_key[0]
            if chat_id:
                self._record_recently_finalized(message_id, chat_id)
        self._streams.clear()
        self._active_stream_by_chat.clear()
        self._personal_stream_final_posted.clear()
        self._personal_stream_cancelled.clear()
        self._personal_stream_plain_fallback_pending.clear()
        self._personal_processing_depth.clear()
        self._personal_final_landed.clear()
        self._nested_personal_reply.clear()
        for task in list(self._coalesced_status_tasks.values()):
            task.cancel()
        self._coalesced_status_tasks.clear()
        self._coalesced_status.clear()
        # #73(c)/#82/#80 — drop per-lifetime correlator maps on disconnect.
        # Cancel a pin that has not entered ``handle_message`` yet so a
        # token consumed during shutdown cannot rebind after the adapter
        # has dropped its conversation cache.
        for task in list(self._handoff_dispatch_tasks):
            task.cancel()
        self._handoff_dispatch_tasks.clear()
        self._feedback_by_message_id.clear()
        self._bot_reply_ids.clear()
        self._handoff_tokens.clear()
        # Review-F3 — drop pending file-consent offers on disconnect too.
        self._pending_file_uploads.clear()
        self._file_consent_decline_notified.clear()
        self._card_capabilities.clear()
        self._awaiting_text_chats.clear()
        for session_key in set(self._pending_messages) | set(self._pending_turn_fifo):
            self._clear_session_pending_turn_state(session_key)
        self._unregister_pending_merge_guard()
        self._coalesced_turn_authority.clear()
        self._retire_turn_authorities()
        self._agent_turn_guards.clear()
        self._session_key_to_conv.clear()
        self._chat_teardown_tasks.clear()
        self._registry_eviction_tasks.clear()
        self._registry_evicting_chats.clear()
        self._inbound_tasks_by_chat.clear()
        self._pre_auth_tasks_by_chat.clear()
        self._outbound_tasks_by_chat.clear()
        self._card_action_tasks_by_chat.clear()
        if not self._coalesced_reply_survivors and not self._lifecycle_owner_survivors:
            self._retiring_chats.clear()
        try:
            if http_client is not None:
                bridge_mod = _import_bridge()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await bridge_mod.shutdown_jwks_cache_refresh(self._jwks_cache)
                    await bridge_mod.shutdown_jwks_cache_refresh(self._bf_jwks_cache)
                    await http_client.aclose()
        finally:
            self._disconnect_cleanup_active = False
            self._disconnecting = bool(
                self._coalesced_reply_survivors or self._lifecycle_owner_survivors
            )

    @staticmethod
    def _consume_coalesced_reply_task_result(task: asyncio.Task[Any]) -> None:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            task.result()

    def _track_coalesced_reply_survivor(self, task: asyncio.Task[Any], chat_id: str) -> None:
        if task in self._coalesced_reply_survivors:
            return
        if len(self._coalesced_reply_survivors) >= _MAX_COALESCED_REPLY_SURVIVORS:
            logger.error("agent365 coalesced reply survivor registry full")
            task.add_done_callback(self._consume_coalesced_reply_task_result)
            return
        owner_chat_id = str(chat_id)
        self._coalesced_reply_survivors[task] = owner_chat_id
        self._coalesced_reply_survivor_count_by_chat[owner_chat_id] = (
            self._coalesced_reply_survivor_count_by_chat.get(owner_chat_id, 0) + 1
        )
        task.add_done_callback(self._coalesced_reply_survivor_done)

    def _coalesced_reply_survivor_done(self, task: asyncio.Task[Any]) -> None:
        chat_id = self._coalesced_reply_survivors.pop(task, None)
        if chat_id is not None:
            count = self._coalesced_reply_survivor_count_by_chat.get(chat_id, 0)
            if count <= 1:
                self._coalesced_reply_survivor_count_by_chat.pop(chat_id, None)
            else:
                self._coalesced_reply_survivor_count_by_chat[chat_id] = count - 1
            if (
                chat_id not in self._coalesced_reply_survivor_count_by_chat
                and chat_id not in self._chat_teardown_tasks
            ):
                self._retiring_chats.discard(chat_id)
        if (
            not self._coalesced_reply_survivors
            and not self._lifecycle_owner_survivors
            and not self._disconnect_cleanup_active
        ):
            self._disconnecting = False
        self._consume_coalesced_reply_task_result(task)

    def _track_lifecycle_owner_survivor(self, task: asyncio.Task[Any], chat_id: str) -> None:
        if task in self._lifecycle_owner_survivors:
            return
        if len(self._lifecycle_owner_survivors) >= _MAX_LIFECYCLE_OWNER_SURVIVORS:
            logger.error("agent365 lifecycle owner survivor registry full")
            task.add_done_callback(self._consume_coalesced_reply_task_result)
            return
        owner = str(chat_id)
        self._lifecycle_owner_survivors[task] = owner
        self._lifecycle_owner_survivor_count_by_chat[owner] = (
            self._lifecycle_owner_survivor_count_by_chat.get(owner, 0) + 1
        )
        task.add_done_callback(self._lifecycle_owner_survivor_done)

    def _lifecycle_owner_survivor_done(self, task: asyncio.Task[Any]) -> None:
        chat_id = self._lifecycle_owner_survivors.pop(task, None)
        if chat_id is not None:
            count = self._lifecycle_owner_survivor_count_by_chat.get(chat_id, 0)
            if count <= 1:
                self._lifecycle_owner_survivor_count_by_chat.pop(chat_id, None)
            else:
                self._lifecycle_owner_survivor_count_by_chat[chat_id] = count - 1
            if (
                chat_id not in self._lifecycle_owner_survivor_count_by_chat
                and chat_id not in self._coalesced_reply_survivor_count_by_chat
                and chat_id not in self._chat_teardown_tasks
            ):
                self._retiring_chats.discard(chat_id)
        if (
            not self._lifecycle_owner_survivors
            and not self._coalesced_reply_survivors
            and not self._disconnect_cleanup_active
        ):
            self._disconnecting = False
        self._consume_coalesced_reply_task_result(task)

    def _register_outbound_task(self, chat_id: str) -> tuple[asyncio.Task[Any] | None, bool]:
        if not self._agent_turn_lifecycle_is_current():
            raise RuntimeError("agent365 agent turn lifecycle changed")
        owner = str(chat_id)
        task = asyncio.current_task()
        if task is None:
            return None, False
        tasks = self._outbound_tasks_by_chat.setdefault(owner, set())
        added = task not in tasks
        if added:
            live_tasks = {
                live_task
                for owners in self._outbound_tasks_by_chat.values()
                for live_task in owners
            }
            if (
                len(tasks) + self._coalesced_reply_survivor_count_by_chat.get(owner, 0)
                >= _MAX_COALESCED_REPLY_GENERATIONS_PER_CHAT
                or len(live_tasks) + len(self._coalesced_reply_survivors)
                >= _MAX_COALESCED_REPLY_GENERATIONS
            ):
                if not tasks:
                    self._outbound_tasks_by_chat.pop(owner, None)
                raise RuntimeError("agent365 outbound backlog full")
            tasks.add(task)
        return task, added

    def _unregister_outbound_task(
        self, chat_id: str, task: asyncio.Task[Any] | None, added: bool
    ) -> None:
        if task is None or not added:
            return
        owner = str(chat_id)
        tasks = self._outbound_tasks_by_chat.get(owner)
        if tasks is None:
            return
        tasks.discard(task)
        if not tasks:
            self._outbound_tasks_by_chat.pop(owner, None)

    def _outbound_teardown_cancel(self, chat_id: str) -> bool:
        """True when this chat's outbound work is being torn down.

        Hermes also cancels the progress/typing task at ordinary turn end
        (``_run_agent_cleanup_turn_tasks`` → ``send_progress_messages`` →
        ``send_typing``). That is not teardown. Rewriting it as
        ``RuntimeError`` lets ``send_typing`` swallow it, the progress loop
        retries forever, cleanup waits, and ``on_processing_complete``
        never runs (F8).
        """
        chat_id = str(chat_id)
        return (
            self._disconnecting
            or chat_id in self._retiring_chats
            or chat_id in self._registry_evicting_chats
        )

    async def _await_outbound(
        self, chat_id: str, awaitable: Any, *, propagate_cancel: bool = False
    ) -> Any:
        """Run one external network await under teardown accounting.

        A cancellation from the caller propagates as ``CancelledError``.
        The ``RuntimeError("agent365 outbound operation cancelled")``
        conversion is only for adapter teardown (disconnect, chat
        retirement, or registry eviction), so best-effort callers such as
        ``send_typing`` can finish shutdown instead of aborting it.
        ``propagate_cancel=True`` still re-raises during teardown; inbound
        media minting uses that so a cancelled download stays cancelled.
        """
        try:
            task, added = self._register_outbound_task(chat_id)
        except Exception:
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            raise
        try:
            return await awaitable
        except asyncio.CancelledError as exc:
            if propagate_cancel or not self._outbound_teardown_cancel(chat_id):
                raise
            raise RuntimeError("agent365 outbound operation cancelled") from exc
        finally:
            self._unregister_outbound_task(chat_id, task, added)

    def _lifecycle_is_current(self, generation: int, client: Any | None = None) -> bool:
        return (
            not self._disconnecting
            and generation == self._lifecycle_generation
            and (client is None or client is self._http_client)
        )

    def _register_inbound_task(self, chat_id: str) -> bool:
        task = asyncio.current_task()
        if task is None:
            return True
        owner = str(chat_id)
        tasks = self._inbound_tasks_by_chat.setdefault(owner, set())
        if task in tasks:
            return True
        live_count = sum(len(items) for items in self._inbound_tasks_by_chat.values())
        if live_count >= _MAX_INBOUND_TASKS:
            if not tasks:
                self._inbound_tasks_by_chat.pop(owner, None)
            return False
        tasks.add(task)
        task.add_done_callback(
            lambda completed, owner=owner: self._inbound_task_done(owner, completed)
        )
        return True

    def _register_pre_auth_chat_task(self, chat_id: str) -> None:
        task = asyncio.current_task()
        if task is None:
            return
        owner = str(chat_id)
        tasks = self._pre_auth_tasks_by_chat.setdefault(owner, set())
        if task in tasks:
            return
        tasks.add(task)
        task.add_done_callback(
            lambda completed, owner=owner: self._pre_auth_chat_task_done(owner, completed)
        )

    def _pre_auth_chat_task_done(self, chat_id: str, task: asyncio.Task[Any]) -> None:
        tasks = self._pre_auth_tasks_by_chat.get(chat_id)
        if tasks is None:
            return
        tasks.discard(task)
        if not tasks:
            self._pre_auth_tasks_by_chat.pop(chat_id, None)

    def _inbound_task_done(self, chat_id: str, task: asyncio.Task[Any]) -> None:
        tasks = self._inbound_tasks_by_chat.get(chat_id)
        if tasks is None:
            return
        tasks.discard(task)
        if not tasks:
            self._inbound_tasks_by_chat.pop(chat_id, None)

    def _inbound_lifecycle_is_current(
        self,
        chat_id: str,
        generation: int,
        chat_generation: int,
    ) -> bool:
        return (
            self._lifecycle_is_current(generation)
            and self._chat_lifecycle_is_current(chat_id, chat_generation)
            and str(chat_id) not in self._registry_evicting_chats
        )

    def _chat_generation(self, chat_id: str) -> int:
        return self._chat_lifecycle_generation.get(str(chat_id), 0)

    def _chat_lifecycle_is_current(self, chat_id: str, generation: int) -> bool:
        return str(chat_id) not in self._retiring_chats and generation == self._chat_generation(
            chat_id
        )

    def _chat_has_live_lifecycle_state(
        self,
        chat_id: str,
        active_conversation_ids: set[str] | None = None,
    ) -> bool:
        chat_id = str(chat_id)
        if active_conversation_ids is None:
            active_conversation_ids = self._active_conversation_ids()
        return (
            chat_id in active_conversation_ids
            or chat_id in self._retiring_chats
            or chat_id in self._registry_evicting_chats
            or chat_id in self._chat_teardown_tasks
            or bool(self._pre_auth_tasks_by_chat.get(chat_id))
            or bool(self._inbound_tasks_by_chat.get(chat_id))
            or bool(self._outbound_tasks_by_chat.get(chat_id))
            or bool(self._card_action_tasks_by_chat.get(chat_id))
            or self._coalesced_reply_survivor_count_by_chat.get(chat_id, 0) > 0
            or self._lifecycle_owner_survivor_count_by_chat.get(chat_id, 0) > 0
            or chat_id in self._active_stream_by_chat
            or self._coalesced_generation_count_by_chat.get(chat_id, 0) > 0
            or any(key[0] == chat_id for key in self._streams)
            or any(
                str(state.get("chat_id") or "") == chat_id
                for state in self._coalesced_status.values()
            )
            or any(
                str(pending.get("conversation_id") or "") == chat_id
                for pending in self._pending_file_uploads.values()
            )
            or any(
                str(capability.get("conversation_id") or "") == chat_id
                for capability in self._card_capabilities.values()
            )
        )

    def _advance_chat_generation(self, chat_id: str) -> int | None:
        chat_id = str(chat_id)
        if (
            chat_id not in self._chat_lifecycle_generation
            and len(self._chat_lifecycle_generation) >= _MAX_CHAT_LIFECYCLE_GENERATIONS
        ):
            active_conversation_ids = self._active_conversation_ids()
            for candidate in list(self._chat_lifecycle_generation):
                if not self._chat_has_live_lifecycle_state(candidate, active_conversation_ids):
                    self._chat_lifecycle_generation.pop(candidate, None)
                    break
            if len(self._chat_lifecycle_generation) >= _MAX_CHAT_LIFECYCLE_GENERATIONS:
                logger.warning(
                    "agent365 chat lifecycle generation cap occupied by "
                    "live chats; teardown admission deferred"
                )
                return None
        self._chat_lifecycle_sequence += 1
        self._chat_lifecycle_generation.pop(chat_id, None)
        self._chat_lifecycle_generation[chat_id] = self._chat_lifecycle_sequence
        return self._chat_lifecycle_sequence

    def _live_session_task_keys(self) -> set[str]:
        """Session keys whose base task is still running.

        Hermes can drop ``_active_sessions`` while ``_session_tasks`` still
        holds the turn. Those tasks pin a chat, so admission must count them
        toward ``_MAX_ACTIVE_AGENT_TURNS`` (#158)."""
        session_tasks = getattr(self, "_session_tasks", {}) or {}
        return {
            str(session_key)
            for session_key, task in session_tasks.items()
            if isinstance(task, asyncio.Task) and not task.done()
        }

    def _reserve_agent_turn_admission(self, session_key: str) -> bool:
        active = set(getattr(self, "_active_sessions", {}) or {})
        live_tasks = self._live_session_task_keys()
        for key, task in list(self._agent_turn_admissions.items()):
            if task.done():
                self._agent_turn_admissions.pop(key, None)
        if (
            session_key in active
            or session_key in self._agent_turn_admissions
            or session_key in live_tasks
        ):
            return True
        occupied = active | set(self._agent_turn_admissions) | live_tasks
        if len(occupied) >= _MAX_ACTIVE_AGENT_TURNS:
            return False
        task = asyncio.current_task()
        if task is None:
            return False
        self._agent_turn_admissions[session_key] = task

        def release(completed: asyncio.Task[Any], *, key: str = session_key) -> None:
            if self._agent_turn_admissions.get(key) is completed:
                self._agent_turn_admissions.pop(key, None)

        task.add_done_callback(release)
        return True

    # ── Outbound ──────────────────────────────────────────────────────────

    def _session_key_for(self, event: Any) -> str | None:
        """Compute ``event``'s base session key exactly as
        ``BasePlatformAdapter.handle_message`` does, so this conversation can
        be found in the base's ``_active_sessions`` (which is session-key
        keyed). Returns ``None`` if it can't be computed — the caller then
        falls back to recency-only protection (#105/M11)."""
        try:
            extra = getattr(self.config, "extra", {}) or {}
            return build_session_key(
                event.source,
                group_sessions_per_user=extra.get("group_sessions_per_user", True),
                thread_sessions_per_user=extra.get("thread_sessions_per_user", False),
            )
        except Exception:
            return None

    def _watch_agent_turn_owner(
        self,
        session_key: str,
        guard: asyncio.Event,
        task: asyncio.Task[Any],
    ) -> None:
        task.add_done_callback(
            lambda completed, key=session_key, owner_guard=guard: self._agent_turn_owner_done(
                key, owner_guard, completed
            )
        )

    def _agent_turn_owner_done(
        self,
        session_key: str,
        guard: asyncio.Event,
        task: asyncio.Task[Any],
    ) -> None:
        owner = getattr(self, "_session_tasks", {}).get(session_key)
        if isinstance(owner, asyncio.Task) and owner is not task:
            self._watch_agent_turn_owner(session_key, guard, owner)
            return
        if self._agent_turn_guards.get(session_key) is guard:
            self._agent_turn_guards.pop(session_key, None)
        self._release_session_media_leases(session_key)

    def admit_turn_authority(
        self,
        activity: dict[str, Any],
        session_key: str,
        *,
        message_id: str | None = None,
        reply_activity: dict[str, Any] | None = None,
        authorized_user_id: str | None = None,
        first_inbound_for_conversation: bool = False,
    ) -> bool:
        mid = str(message_id or activity.get("id") or "").strip()
        conv = activity.get("conversation")
        conv_id = str(conv.get("id") or "") if isinstance(conv, dict) else ""
        if not mid or not conv_id or (conv_id, mid) in self._turn_authority_ledger:
            return False
        bridge = _import_bridge()
        user_id = (authorized_user_id or bridge._canonical_activity_user(activity)).strip().lower()
        if not user_id:
            return False
        sk = str(session_key or "")
        if not sk:
            return False
        record = TurnAuthorityRecord(
            user_id=user_id,
            conversation_id=conv_id,
            tenant_id=self.tenant_id.lower(),
            session_key=sk,
            message_id=mid,
            reply_activity=copy.deepcopy(activity if reply_activity is None else reply_activity),
            adapter_id=id(self),
            first_inbound_for_conversation=first_inbound_for_conversation,
        )
        self._turn_authority_ledger[(conv_id, mid)] = record
        return True

    def _turn_authority_claims_reply_to(self, record: TurnAuthorityRecord, reply_to: str) -> bool:
        anchor = str(reply_to or "").strip()
        if not anchor:
            return False
        if str(record.message_id or "").strip() == anchor:
            return True
        reply_anchor = str(record.reply_activity.get("id") or "").strip()
        return bool(reply_anchor and reply_anchor == anchor)

    def _origin_for_reply_to(self, chat_id: str, reply_to: str) -> TurnAuthorityRecord | None:
        anchor = str(reply_to or "").strip()
        if not anchor:
            return None
        chat_id = str(chat_id)
        frame = _AGENT_TURN_FRAME.get()
        if isinstance(frame, TurnAuthorityRecord) and self._is_own_turn_authority(frame):
            ledger_obj = self._ledger_record_for_message(frame.message_id, chat_id)
            if (
                frame.conversation_id == chat_id
                and self._turn_authority_claims_reply_to(frame, anchor)
                and ledger_obj is frame
            ):
                return frame
        claimants = [
            record
            for (conv_id, _message_id), record in self._turn_authority_ledger.items()
            if conv_id == chat_id
            and self._is_own_turn_authority(record)
            and self._turn_authority_claims_reply_to(record, anchor)
        ]
        if len(claimants) == 1:
            return claimants[0]
        return None

    def _attach_coalesced_turn_authority(self, record: TurnAuthorityRecord) -> None:
        anchor = str(record.reply_activity.get("id") or "").strip()
        if not anchor:
            return
        key = self._coalesced_reply_turn_key(record.conversation_id, anchor)
        existing = self._coalesced_turn_authority.get(key)
        if (
            existing is not None
            and existing is not record
            and self._ledger_record_for_message(existing.message_id, existing.conversation_id)
            is existing
        ):
            return
        self._coalesced_turn_authority[key] = record
        self._prune_coalesced_turn_authority(record.conversation_id)

    def _retained_turn_authority_record_ids(
        self, *, conversation_id: str | None = None
    ) -> set[int]:
        retained = {
            id(frame) for stack in self._turn_frame_stack_tokens.values() for frame in stack
        }
        pending = list(self._pending_messages.values())
        for fifo in self._pending_turn_fifo.values():
            pending.extend(fifo)
        retained.update(id(self._event_turn_authority(event)) for event in pending)
        for state in self._streams.values():
            auth = state.get("authority_record")
            if not isinstance(auth, TurnAuthorityRecord) or not self._is_own_turn_authority(auth):
                continue
            if (
                self._ledger_record_for_message(auth.message_id, auth.conversation_id) is auth
                and (conversation_id is None or auth.conversation_id == conversation_id)
            ):
                retained.add(id(auth))
        return retained

    def _coalesced_turn_authority_still_retained(self, record: TurnAuthorityRecord) -> bool:
        if id(record) in self._retained_turn_authority_record_ids():
            return True
        owner = self._turn_authority_owners.get((record.conversation_id, record.message_id))
        return owner is not None and not owner.done()

    def _prune_coalesced_turn_authority(self, chat_id: str) -> None:
        chat_id = str(chat_id or "")
        while True:
            chat_count = sum(1 for key in self._coalesced_turn_authority if key[0] == chat_id)
            if chat_count <= _MAX_COALESCED_TURN_TARGETS_PER_CHAT:
                break
            dropped = False
            for key in list(self._coalesced_turn_authority):
                if key[0] != chat_id:
                    continue
                record = self._coalesced_turn_authority[key]
                if self._coalesced_turn_authority_still_retained(record):
                    continue
                self._coalesced_turn_authority.pop(key, None)
                dropped = True
                break
            if not dropped:
                break
        while len(self._coalesced_turn_authority) > _MAX_COALESCED_TURN_TARGETS:
            dropped = False
            for key in list(self._coalesced_turn_authority):
                record = self._coalesced_turn_authority[key]
                if self._coalesced_turn_authority_still_retained(record):
                    continue
                self._coalesced_turn_authority.pop(key, None)
                dropped = True
                break
            if not dropped:
                break

    def _drop_coalesced_turn_authority_record(self, record: TurnAuthorityRecord) -> None:
        for key in list(self._coalesced_turn_authority):
            if self._coalesced_turn_authority[key] is record:
                self._coalesced_turn_authority.pop(key, None)

    def _ledger_record_for_message(
        self, message_id: str, conversation_id: str
    ) -> TurnAuthorityRecord | None:
        return self._turn_authority_ledger.get(
            (str(conversation_id or ""), str(message_id or "").strip())
        )

    def _event_turn_authority(self, event: Any) -> TurnAuthorityRecord | None:
        metadata = getattr(event, "metadata", None) or {}
        message_id = metadata.get("_agent365_turn_authority_id") or getattr(event, "message_id", "")
        return self._ledger_record_for_message(
            str(message_id or ""), self._chat_id_from_processing_event(event)
        )

    def _retire_turn_authorities(self, *, conversation_id: str | None = None) -> None:
        """Release records once dispatch, queued work and active scopes release them."""
        retained = self._retained_turn_authority_record_ids(conversation_id=conversation_id)
        for key, record in list(self._turn_authority_ledger.items()):
            if conversation_id is not None and record.conversation_id != conversation_id:
                continue
            owner = self._turn_authority_owners.get(key)
            if id(record) in retained or (owner is not None and not owner.done()):
                continue
            self._turn_authority_ledger.pop(key, None)
            self._turn_authority_owners.pop(key, None)
            self._drop_coalesced_turn_authority_record(record)

    def _release_turn_authority_owner(self, record: TurnAuthorityRecord) -> None:
        key = (record.conversation_id, record.message_id)
        if self._turn_authority_ledger.get(key) is record:
            self._turn_authority_owners.pop(key, None)
            self._retire_turn_authorities(conversation_id=record.conversation_id)

    def _turn_authority_owner_done(self, task: asyncio.Task[Any]) -> None:
        for key, owner in list(self._turn_authority_owners.items()):
            if owner is task:
                self._turn_authority_owners.pop(key, None)
        self._retire_turn_authorities()

    def _own_turn_authority(self, record: TurnAuthorityRecord, task: asyncio.Task[Any]) -> None:
        self._turn_authority_owners[(record.conversation_id, record.message_id)] = task
        if task not in self._turn_authority_watched_tasks:
            self._turn_authority_watched_tasks.add(task)
            task.add_done_callback(self._turn_authority_owner_done)

    def _own_scheduled_turn_authority(self, event: Any, session_key: str) -> None:
        record = self._event_turn_authority(event)
        owner = self._session_tasks.get(session_key)
        if record is not None and isinstance(owner, asyncio.Task) and not owner.done():
            self._own_turn_authority(record, owner)

    def _start_session_processing(self, event: Any, session_key: str, **kwargs: Any) -> bool:
        started = super()._start_session_processing(event, session_key, **kwargs)
        self._own_scheduled_turn_authority(event, session_key)
        return started

    def _spawn_drain_task(self, event: Any, session_key: str, delay: float = 0.0) -> None:
        super()._spawn_drain_task(event, session_key, delay=delay)
        self._own_scheduled_turn_authority(event, session_key)

    @staticmethod
    def _authority_key(record: TurnAuthorityRecord | None) -> tuple[str, ...]:
        if record is None:
            return ()
        return (
            record.user_id,
            record.conversation_id,
            record.tenant_id,
            record.session_key,
        )

    @contextlib.contextmanager
    def _turn_frame_scope(
        self,
        session_key: str,
        frame: TurnAuthorityRecord | _UnboundTurnFrameType,
    ):
        token = _AGENT_TURN_FRAME.set(frame)
        key = str(session_key or "")
        stack = self._turn_frame_stack_tokens.setdefault(key, [])
        stack.append(frame)
        try:
            yield
        finally:
            _AGENT_TURN_FRAME.reset(token)
            # Concurrent tasks may leave in a different order than they entered.
            for index in range(len(stack) - 1, -1, -1):
                if stack[index] is frame:
                    del stack[index]
                    break
            if not stack:
                self._turn_frame_stack_tokens.pop(key, None)
            self._retire_turn_authorities()

    def _is_own_turn_authority(self, record: TurnAuthorityRecord) -> bool:
        return record.adapter_id == id(self)

    def _own_record_for_outbound(self, chat_id: str = "") -> TurnAuthorityRecord | None:
        frame = _AGENT_TURN_FRAME.get()
        if (
            isinstance(frame, TurnAuthorityRecord)
            and self._is_own_turn_authority(frame)
            and (not chat_id or frame.conversation_id == chat_id)
        ):
            return frame
        if chat_id:
            resolved = self._resolve_turn_frame("", conversation_id=chat_id)
            if isinstance(resolved, TurnAuthorityRecord) and self._is_own_turn_authority(resolved):
                return resolved
        return None

    def _inbound_for_record(
        self, record: TurnAuthorityRecord | None, chat_id: str = ""
    ) -> dict[str, Any] | None:
        if not isinstance(record, TurnAuthorityRecord) or not self._is_own_turn_authority(record):
            return None
        if chat_id and record.conversation_id != chat_id:
            return None
        return copy.deepcopy(record.reply_activity)

    def _resolve_turn_frame(
        self, session_key: str, *, conversation_id: str = ""
    ) -> TurnAuthorityRecord | _UnboundTurnFrameType | None:
        frame = _AGENT_TURN_FRAME.get()
        if frame is not None:
            return frame
        stack = self._turn_frame_stack_tokens.get(str(session_key or ""), [])
        if not session_key and conversation_id:
            stack = [
                entry
                for key, entries in self._turn_frame_stack_tokens.items()
                for entry in entries
                if (
                    isinstance(entry, TurnAuthorityRecord)
                    and entry.conversation_id == conversation_id
                )
                or self._session_key_to_conv.get(key) == conversation_id
            ]
        if stack:
            # A gateway callback without task context can only use an
            # unambiguous active turn. Never borrow another task's origin.
            return stack[0] if all(entry is stack[0] for entry in stack) else _UNBOUND_TURN_FRAME
        return None

    def _frame_for_run_agent(
        self, message_id: str, conversation_id: str
    ) -> TurnAuthorityRecord | _UnboundTurnFrameType:
        # Synthetic turns have their own ledger key while retaining the
        # gateway's existing reply anchor (possibly empty for a handoff).
        current = _AGENT_TURN_FRAME.get()
        if (
            isinstance(current, TurnAuthorityRecord)
            and self._ledger_record_for_message(current.message_id, conversation_id) is current
            and str(current.reply_activity.get("id") or "") == message_id
        ):
            return current
        record = self._ledger_record_for_message(message_id, conversation_id)
        if record is not None:
            return record
        anchor = str(message_id or "").strip()
        if not anchor:
            return _UNBOUND_TURN_FRAME
        claimants = [
            entry
            for (conv_id, ledger_id), entry in self._turn_authority_ledger.items()
            if conv_id == conversation_id
            and self._is_own_turn_authority(entry)
            and str(ledger_id or "").strip() != anchor
            and str(entry.reply_activity.get("id") or "").strip() == anchor
        ]
        if len(claimants) == 1:
            return claimants[0]
        return _UNBOUND_TURN_FRAME

    def _install_run_agent_turn_frame_wrapper(self) -> None:
        global _RUN_AGENT_FRAME_PATCHED
        if _RUN_AGENT_FRAME_PATCHED:
            return
        try:
            from gateway.run_turn import GatewayRunner
        except ImportError:
            return
        original = GatewayRunner._run_agent_inner
        if getattr(original, "_agent365_turn_frame_wrapped", False):
            _RUN_AGENT_FRAME_PATCHED = True
            return
        signature = inspect.signature(original)

        async def _wrapped(runner: Any, /, *args: Any, **kwargs: Any) -> Any:
            bound = signature.bind(runner, *args, **kwargs)
            bound.apply_defaults()
            source = bound.arguments["source"]
            session_key = bound.arguments.get("session_key")
            inbound_message_id = bound.arguments.get("inbound_message_id")
            adapter = runner._delivery_adapter_for(source)
            if type(adapter) is not Agent365Adapter:
                return await original(runner, *args, **kwargs)
            sk = str(session_key or runner._session_key_for_source(source) or "")
            frame = adapter._frame_for_run_agent(
                str(inbound_message_id or ""), str(getattr(source, "chat_id", "") or "")
            )
            with adapter._turn_frame_scope(sk, frame):
                return await original(runner, *args, **kwargs)

        _wrapped._agent365_turn_frame_wrapped = True  # type: ignore[attr-defined]
        GatewayRunner._run_agent_inner = _wrapped
        _RUN_AGENT_FRAME_PATCHED = True

    def _pending_turn_origins_compatible(self, existing: Any, incoming: Any) -> bool:
        return self._authority_key(self._event_turn_authority(existing)) == self._authority_key(
            self._event_turn_authority(incoming)
        )

    def _register_pending_merge_guard(self) -> None:
        global _MERGE_PENDING_PATCHED, _HERMES_MERGE_PENDING_ORIGINAL
        import gateway.platforms.base as base_mod

        if getattr(base_mod, "_agent365_merge_pending_original", None) is None:
            original = base_mod.merge_pending_message_event
            base_mod._agent365_merge_pending_original = original

            def guarded(
                pending_messages: dict[str, Any],
                session_key: str,
                event: Any,
                *,
                merge_text: bool = False,
            ) -> None:
                adapter_ref = _PENDING_MERGE_REGISTRY.get(id(pending_messages))
                adapter = adapter_ref() if adapter_ref is not None else None
                if adapter is not None:
                    if not adapter._agent365_admit_pending_turn_event(
                        session_key, event, merge_text=merge_text
                    ):
                        adapter._schedule_pending_turn_queue_full_reply(event, session_key)
                    return
                base_mod._agent365_merge_pending_original(
                    pending_messages, session_key, event, merge_text=merge_text
                )

            base_mod.merge_pending_message_event = guarded

        _HERMES_MERGE_PENDING_ORIGINAL = base_mod._agent365_merge_pending_original
        _MERGE_PENDING_PATCHED = True
        pending_messages = getattr(self, "_pending_messages", None)
        if pending_messages is not None:
            key = id(pending_messages)
            _PENDING_MERGE_REGISTRY[key] = weakref.ref(
                self,
                lambda _ref, registry_key=key: _PENDING_MERGE_REGISTRY.pop(registry_key, None),
            )

    def _unregister_pending_merge_guard(self) -> None:
        pending_messages = getattr(self, "_pending_messages", None)
        if pending_messages is not None:
            _PENDING_MERGE_REGISTRY.pop(id(pending_messages), None)

    def _pending_turn_fifo_for(self, session_key: str) -> deque[Any]:
        return self._pending_turn_fifo.setdefault(session_key, deque())

    def _session_turn_dispatch_frozen(self, session_key: str) -> bool:
        if self._disconnecting or self._disconnect_cleanup_active:
            return True
        chat_id = self._session_key_to_conv.get(session_key)
        if chat_id and str(chat_id) in self._retiring_chats:
            return True
        guard = self._agent_turn_guards.get(session_key)
        return guard is not None and guard.is_set()

    def _clear_session_pending_turn_state(self, session_key: str) -> None:
        discarded = [self._pending_messages.pop(session_key, None)]
        discarded.extend(self._pending_turn_fifo.pop(session_key, ()))
        for event in discarded:
            record = self._event_turn_authority(event)
            if record is not None:
                self._release_turn_authority_owner(record)
        self._retire_turn_authorities()

    def _coalesce_adjacent_pending_event(
        self, session_key: str, event: Any, *, merge_text: bool = False
    ) -> bool:
        if _HERMES_MERGE_PENDING_ORIGINAL is None:
            return False
        existing_record = None
        fifo = self._pending_turn_fifo.get(session_key)
        if fifo:
            if self._pending_turn_origins_compatible(fifo[-1], event):
                existing_record = self._event_turn_authority(fifo[-1])
                scratch: dict[str, Any] = {"_head": fifo[-1]}
                _HERMES_MERGE_PENDING_ORIGINAL(scratch, "_head", event, merge_text=merge_text)
                fifo[-1] = scratch["_head"]
                for record in (existing_record, self._event_turn_authority(event)):
                    if record is not None:
                        self._release_turn_authority_owner(record)
                return True
            return False
        slot = self._pending_messages.get(session_key)
        if slot is not None and self._pending_turn_origins_compatible(slot, event):
            existing_record = self._event_turn_authority(slot)
            _HERMES_MERGE_PENDING_ORIGINAL(
                self._pending_messages, session_key, event, merge_text=merge_text
            )
            for record in (existing_record, self._event_turn_authority(event)):
                if record is not None:
                    self._release_turn_authority_owner(record)
            return True
        return False

    def _agent365_admit_pending_turn_event(
        self, session_key: str, event: Any, *, merge_text: bool = False
    ) -> bool:
        if self._session_turn_dispatch_frozen(session_key):
            record = self._event_turn_authority(event)
            if record is not None:
                self._release_turn_authority_owner(record)
            return False
        if self._coalesce_adjacent_pending_event(session_key, event, merge_text=merge_text):
            return True
        if session_key not in self._pending_messages and not self._pending_turn_fifo.get(
            session_key
        ):
            if _HERMES_MERGE_PENDING_ORIGINAL is None:
                self._pending_messages[session_key] = event
            else:
                _HERMES_MERGE_PENDING_ORIGINAL(
                    self._pending_messages, session_key, event, merge_text=merge_text
                )
            return True
        fifo = self._pending_turn_fifo_for(session_key)
        if len(fifo) >= self._pending_turn_fifo_max:
            record = self._event_turn_authority(event)
            if record is not None:
                self._pending_queue_full_origins[id(event)] = record
                self._release_turn_authority_owner(record)
            return False
        fifo.append(event)
        return True

    def _agent365_promote_fifo_head_to_slot(self, session_key: str) -> bool:
        if self._session_turn_dispatch_frozen(session_key):
            return False
        if session_key in self._pending_messages:
            return False
        fifo = self._pending_turn_fifo.get(session_key)
        if not fifo:
            return False
        next_event = fifo.popleft()
        if not fifo:
            self._pending_turn_fifo.pop(session_key, None)
        if _HERMES_MERGE_PENDING_ORIGINAL is None:
            self._pending_messages[session_key] = next_event
        else:
            _HERMES_MERGE_PENDING_ORIGINAL(self._pending_messages, session_key, next_event)
        return True

    def _schedule_pending_turn_queue_full_reply(
        self,
        event: Any,
        session_key: str,
        *,
        reply_origin: TurnAuthorityRecord | None = None,
    ) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        reply_task = loop.create_task(
            self._send_pending_turn_queue_full_reply(
                event, session_key, reply_origin=reply_origin
            )
        )
        reply_task.add_done_callback(lambda _task: None)

    async def _send_pending_turn_queue_full_reply(
        self,
        event: Any,
        session_key: str,
        *,
        reply_origin: TurnAuthorityRecord | None = None,
    ) -> None:
        chat_id = self._session_key_to_conv.get(session_key) or self._chat_id_from_processing_event(
            event
        )
        if not chat_id or self._turn_reply_blocked(str(chat_id)):
            return
        if reply_origin is None:
            logger.warning(
                "agent365 pending queue-full notice skipped: no turn authority record"
            )
            return
        text = "This conversation is busy with earlier messages. Please try again in a moment."
        with contextlib.suppress(Exception):
            await self._send_reply_activity(
                inbound={},
                content=text,
                log_context="queue-full",
                reply_origin=reply_origin,
            )

    def _agent365_merge_pending_message_event(
        self, session_key: str, event: Any, *, merge_text: bool = False
    ) -> None:
        if not self._agent365_admit_pending_turn_event(session_key, event, merge_text=merge_text):
            reply_origin = self._pending_queue_full_origins.pop(id(event), None)
            if reply_origin is not None:
                self._schedule_pending_turn_queue_full_reply(
                    event, session_key, reply_origin=reply_origin
                )

    def _finish_session_task(self, session_key: str, interrupt_event: asyncio.Event | None) -> None:
        if self._session_turn_dispatch_frozen(session_key):
            self._clear_session_pending_turn_state(session_key)
            current_task = asyncio.current_task()
            if current_task is not None and self._session_tasks.get(session_key) is current_task:
                self._cleanup_finished_session_task(session_key, interrupt_event)
            return
        if session_key not in self._pending_messages:
            self._agent365_promote_fifo_head_to_slot(session_key)
        super()._finish_session_task(session_key, interrupt_event)

    async def handle_message(self, event: Any) -> None:
        record = self._event_turn_authority(event)
        if record is None:
            logger.warning("agent365 dispatch rejected: event has no turn authority ledger entry")
            return
        key = (record.conversation_id, record.message_id)
        current = asyncio.current_task()
        if current is not None:
            self._turn_authority_owners[key] = current
        try:
            await super().handle_message(event)
        except BaseException:
            self._release_turn_authority_owner(record)
            raise
        else:
            if self._turn_authority_ledger.get(key) is not record:
                return
            owner = self._session_tasks.get(record.session_key)
            if owner is not None and not owner.done():
                self._own_turn_authority(record, owner)
            else:
                self._release_turn_authority_owner(record)

    async def cancel_session_processing(self, session_key: str, **kwargs: Any) -> None:
        self._clear_session_pending_turn_state(session_key)
        await super().cancel_session_processing(session_key, **kwargs)

    async def _process_message_background(self, event: Any, session_key: str) -> None:
        record = self._event_turn_authority(event)
        if record is None:
            with self._turn_frame_scope(session_key, _UNBOUND_TURN_FRAME):
                guard = self._active_sessions.get(session_key)
                if guard is not None and self._active_sessions.get(session_key) is guard:
                    self._release_session_guard(session_key, guard=guard)
            return
        try:
            with self._turn_frame_scope(session_key, record):
                await super()._process_message_background(event, session_key)
        finally:
            self._release_turn_authority_owner(record)

    def _release_agent_turn_admission(self, admission_key: str) -> None:
        if admission_key:
            self._agent_turn_admissions.pop(admission_key, None)

    def _turn_reply_blocked(self, chat_id: str) -> bool:
        """True when this chat must not open a buffer or post a reply.

        Uninstall arms ``_retiring_chats`` before any await. The turn guard
        stays set for a session whose interrupt has not finished. Either one
        blocks a later ``on_processing_start``, flush, or reply post (#158).
        """
        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return True
        return not self._agent_turn_lifecycle_is_current()

    def _agent_turn_lifecycle_is_current(self) -> bool:
        token = _AGENT_TURN_LIFECYCLE.get()
        if token is None:
            return True
        if token[0] != id(self):
            return False
        _adapter_id, source_chat_id, generation, chat_generation, guard = token
        return (
            not guard.is_set()
            and self._lifecycle_is_current(generation)
            and self._chat_lifecycle_is_current(source_chat_id, chat_generation)
        )

    def _retire_all_agent_turns(self) -> None:
        for guard in self._agent_turn_guards.values():
            guard.set()

    def _note_session_task_chat(self, session_key: str) -> None:
        """Stamp the owner chat on the live session task.

        ``_session_key_to_conv`` can be dropped while the task is still
        running. The stamp lets uninstall find that task again (#158).
        """
        chat_id = self._session_key_to_conv.get(session_key)
        if not chat_id:
            return
        task = (getattr(self, "_session_tasks", {}) or {}).get(session_key)
        if isinstance(task, asyncio.Task):
            task._agent365_chat_id = chat_id  # type: ignore[attr-defined]

    def _session_keys_for_chat(self, chat_id: str) -> list[str]:
        """Session keys whose Hermes turn targets ``chat_id``.

        Live ``_session_tasks`` are consulted first, including a task whose
        mapping was already dropped but which still carries the chat stamp.
        Mapped keys with no task entry (the runner still holds the agent, or
        the task has not been spawned) are included after that.
        """
        target = str(chat_id)
        keys: list[str] = []
        seen: set[str] = set()
        session_tasks = getattr(self, "_session_tasks", {}) or {}

        def add(session_key: str) -> None:
            sk = str(session_key)
            if not sk or sk in seen:
                return
            seen.add(sk)
            keys.append(sk)

        for session_key, task in list(session_tasks.items()):
            if not isinstance(task, asyncio.Task) or task.done():
                continue
            stamped = getattr(task, "_agent365_chat_id", None)
            mapped = self._session_key_to_conv.get(session_key)
            owner = stamped or mapped
            if owner != target:
                continue
            if mapped != target:
                self._session_key_to_conv[str(session_key)] = target
            elif stamped is None:
                task._agent365_chat_id = target  # type: ignore[attr-defined]
            add(session_key)
        for session_key, owner_chat_id in list(self._session_key_to_conv.items()):
            if owner_chat_id == target:
                add(session_key)
                self._note_session_task_chat(session_key)
        return keys

    def _running_agent(self, session_key: str) -> Any | None:
        """Agent object Hermes is running for ``session_key``, if any.

        The model turn lives on this object inside ``run_conversation``.
        ``cancel_session_processing`` only cancels the asyncio waiter.
        """
        runner = getattr(self, "gateway_runner", None)
        if runner is None:
            return None
        agents = getattr(runner, "_running_agents", None)
        getter = getattr(agents, "get", None)
        if not callable(getter):
            return None
        try:
            agent = getter(session_key)
        except Exception:
            return None
        if agent is None or self._interrupt_callable(agent) is None:
            return None
        sentinel = getattr(runner, "_AGENT_PENDING_SENTINEL", None)
        if sentinel is not None and agent is sentinel:
            return None
        return agent

    @staticmethod
    def _interrupt_callable(agent: Any) -> Any | None:
        """Bound ``hard_interrupt`` / ``interrupt``, ignoring mock proxies.

        ``getattr(agent, name)`` binds the method. ``type(agent).hard_interrupt``
        is an unbound function, and calling it as ``interrupt(message)`` drops
        ``self``.
        """
        if agent is None:
            return None
        if getattr(type(agent), "__module__", "").startswith("unittest.mock"):
            return None
        for name in ("hard_interrupt", "interrupt"):
            candidate = getattr(agent, name, None)
            if not callable(candidate):
                continue
            if getattr(type(candidate), "__module__", "").startswith("unittest.mock"):
                continue
            func = getattr(candidate, "__func__", candidate)
            if getattr(type(func), "__module__", "").startswith("unittest.mock"):
                continue
            return candidate
        return None

    async def _hard_interrupt_session(self, session_key: str) -> bool:
        """Stop the executor-thread model turn, off the event loop.

        Hermes ``interrupt()`` can block in
        ``CompressionCommitFence.cancel_before_commit`` with no timeout.
        That wait must not run on the gateway loop: the commit body can be
        waiting on this loop while it holds the fence. The call runs in a
        worker thread inside ``_HARD_INTERRUPT_TIMEOUT_SEC``. On timeout a
        warning is logged and uninstall continues; the fence thread is not
        joined.

        Returns True only when an interrupt callable accepted the request.
        """
        if session_key in self._hard_interrupt_inflight:
            return False
        agent = self._running_agent(session_key)
        if agent is None:
            return False
        message = "Session ended while the turn was running"
        tool_reason = "agent uninstalled"
        try:
            from agent.interrupt_compat import request_hard_interrupt
        except Exception:
            request_hard_interrupt = None
        interrupt = None if request_hard_interrupt is not None else self._interrupt_callable(agent)
        if request_hard_interrupt is None and interrupt is None:
            return False

        self._hard_interrupt_inflight.add(session_key)
        loop = asyncio.get_running_loop()

        def _clear_inflight() -> None:
            self._hard_interrupt_inflight.discard(session_key)

        def _call() -> bool:
            try:
                if request_hard_interrupt is not None:
                    return bool(request_hard_interrupt(agent, message, tool_reason=tool_reason))
                if interrupt is None:
                    return False
                interrupt(message)
                return True
            except Exception:
                logger.warning(
                    "agent365 hard interrupt failed for session %s",
                    session_key,
                    exc_info=True,
                )
                return False
            finally:
                try:
                    loop.call_soon_threadsafe(_clear_inflight)
                except RuntimeError:
                    _clear_inflight()

        try:
            return bool(
                await asyncio.wait_for(
                    asyncio.to_thread(_call),
                    timeout=_HARD_INTERRUPT_TIMEOUT_SEC,
                )
            )
        except TimeoutError:
            logger.warning(
                "agent365 hard interrupt timed out for session %s; continuing uninstall",
                session_key,
            )
            return False
        except Exception:
            self._hard_interrupt_inflight.discard(session_key)
            logger.warning(
                "agent365 hard interrupt failed for session %s",
                session_key,
                exc_info=True,
            )
            return False

    def _turn_mapping_releasable(
        self,
        session_key: str,
        prior: Any,
        interrupted: bool,
    ) -> bool:
        """True when the session-key mapping may be dropped (#158).

        Keep it while the runner still holds the agent, while cancel failed,
        and while a drain task replaced the slot during the wait. Release
        once that turn has finished, or the hard interrupt was accepted and
        no worker remains.
        """
        current = (getattr(self, "_session_tasks", {}) or {}).get(session_key)
        if isinstance(current, asyncio.Task) and not current.done() and current is not prior:
            return False
        if self._running_agent(session_key) is not None:
            return False
        prior_done = not isinstance(prior, asyncio.Task) or prior.done()
        return bool(prior_done or interrupted)

    async def _retire_chat_agent_turns(self, chat_id: str) -> None:
        await self._cancel_matched_agent_turns([chat_id])

    def _active_conversation_ids(self) -> set[str]:
        """Conversation ids whose Hermes turn is currently in flight.

        The base's ``_active_sessions`` guard is keyed by session key. Bridge
        it to the registry's conversation-id space via ``_session_key_to_conv``
        (recorded at dispatch), self-cleaning any mapping whose session has
        since ended. Keep mappings while the base's ``_session_tasks`` entry
        is still running, or the gateway runner still holds the agent, even
        if ``_active_sessions`` was already released (#158). This set does not
        cover a conversation whose turn has already returned while an approval
        or clarify card is still outstanding (#130); use
        ``_registry_protected_conversation_ids``."""
        active_sks = set(getattr(self, "_active_sessions", {}) or {})
        live_task_keys = self._live_session_task_keys()
        for sk in list(self._session_key_to_conv):
            if sk in active_sks or sk in live_task_keys:
                continue
            if self._running_agent(sk) is not None:
                continue
            self._session_key_to_conv.pop(sk, None)
        return set(self._session_key_to_conv.values())

    def _registry_protected_conversation_ids(self) -> set[str]:
        """Conversations cap and prune must not evict (#105/M11, #130).

        Unions in-flight Hermes turns with chats that still have an
        unanswered approval/clarify/slash-confirm card, or a free-text
        clarify wait (an open-ended prompt, or "Something else" after the
        choice card is consumed), inside ``_CARD_CAPABILITY_TTL_SEC``.
        Protection does not depend on ``_active_sessions`` still holding
        the turn."""
        now = time.monotonic()
        protected = self._active_conversation_ids()
        for capability in self._card_capabilities.values():
            if not isinstance(capability, dict):
                continue
            created = float(capability.get("created_at") or 0.0)
            if now - created > _CARD_CAPABILITY_TTL_SEC:
                continue
            conversation_id = str(capability.get("conversation_id") or "")
            if conversation_id:
                protected.add(conversation_id)
        expired = [
            chat_id
            for chat_id, created in self._awaiting_text_chats.items()
            if now - created > _CARD_CAPABILITY_TTL_SEC
        ]
        for chat_id in expired:
            self._awaiting_text_chats.pop(chat_id, None)
        protected.update(self._awaiting_text_chats)
        return protected

    def _enforce_registry_cap(self, current_conversation_id: str) -> None:
        """M11 (#105): bound the durable registry after a growth-capable
        upsert. LRU-evict down to ``_MAX_REGISTRY_ENTRIES``, never dropping a
        pinned entry, a conversation whose Hermes turn is in flight, a
        conversation with an outstanding approval/clarify (#130), or the
        conversation just upserted (``current_conversation_id`` — this turn's
        reply target). Shared by the dispatch AND lifecycle-capture upserts so
        every growth path is bounded."""
        self._conversations.enforce_cap(
            _MAX_REGISTRY_ENTRIES,
            active_conversation_ids=(
                self._registry_protected_conversation_ids() | {current_conversation_id}
            ),
        )

    async def _reserve_registry_mutation(
        self,
    ) -> tuple[dict[str, Any], int, int] | None:
        """Reserve a handoff-visible lease before mutating the registry."""
        owner = await self._activate_persist_owner()
        state, mutation = _reserve_persist_mutation(self._conversations_path, owner)
        if mutation is None:
            return None
        return state, mutation, owner

    async def _persist_conversations(
        self,
        reservation: tuple[dict[str, Any], int, int] | None = None,
    ) -> None:
        """Best-effort save of the registry, OFF the event loop (#105/M11).

        The registry snapshot (``to_payload``) is built on the loop thread —
        so ``_by_id`` is never mutated mid-iteration — then the blocking
        serialize + fsync + os.replace runs in the default executor. This
        keeps a large save (~0.6s at 20k entries in the pre-M11 shape) from
        stalling inbound processing. Failures are logged, never raised.

        The ordered write is ``asyncio.shield``-ed and retained: cancelling
        the caller does not lose ownership of its executor work. A shared
        per-path sequence makes stale writes no-op even across replacement
        adapter instances."""
        path = self._conversations_path
        if reservation is None:
            owner = await self._activate_persist_owner()
            state, sequence = _reserve_persist_sequence(path, owner)
            if sequence is None:
                logger.info(
                    "agent365 conversations: stale adapter save skipped for %s",
                    path,
                )
                return
        else:
            state, mutation, owner = reservation
            sequence = _promote_persist_mutation(state, mutation, owner)
            if sequence is None:
                logger.info(
                    "agent365 conversations: stale adapter mutation skipped for %s",
                    path,
                )
                return
        try:
            await self._persist_semaphore.acquire()
        except BaseException:
            _complete_persist_sequence(state, sequence)
            raise
        try:
            if sequence < int(state["written"]):
                _complete_persist_sequence(state, sequence)
                self._persist_semaphore.release()
                return
            payload = self._conversations.to_payload()
            registry_cls = type(self._conversations)
            task = asyncio.create_task(
                self._write_persist(
                    registry_cls,
                    path,
                    payload,
                    state,
                    sequence,
                    owner,
                )
            )
        except BaseException:
            _complete_persist_sequence(state, sequence)
            self._persist_semaphore.release()
            raise
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_done)
        await asyncio.shield(task)

    async def _activate_persist_owner(self, *, tentative: bool = False) -> int:
        async with self._persist_activation_lock:
            task = self._persist_activation_task
            if task is None:
                task = asyncio.create_task(self._activate_persist_owner_impl())
                self._persist_activation_task = task

        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                if tentative:
                    task.cancel()
            except BaseException:
                # Read and normalize the retained task's terminal exception
                # below so a failed claim always releases its handoff state.
                break
        try:
            owner = task.result()
        except BaseException:
            self._release_failed_persist_owner()
            raise
        if not tentative:
            self._commit_persist_owner()
        if cancelled:
            raise asyncio.CancelledError()
        return owner

    async def _activate_persist_owner_impl(self) -> int:
        if self._persist_owner_sequence is not None:
            return self._persist_owner_sequence
        claim = _claim_persist_owner(self._conversations_path)
        while claim is None:
            await asyncio.sleep(0.01)
            claim = _claim_persist_owner(self._conversations_path)
        state, owner, _cutoff, previous_owner = claim
        self._persist_owner_sequence = owner
        self._persist_previous_owner_sequence = previous_owner
        deadline = time.monotonic() + _PERSIST_HANDOFF_TIMEOUT_SEC

        # Keep the previous owner live while this adapter is tentative. Every
        # reservation it makes extends the handoff cutoff, so no accepted
        # mutation is lost merely because a replacement is still starting.
        while True:
            with _PERSIST_STATE_GUARD:
                cutoff = int(state["handoff_cutoff"])
                pending = any(sequence <= cutoff for sequence in state["pending"]) or bool(
                    state["mutations"]
                )
                if not pending:
                    # Flip ownership under the same guard used to reserve a
                    # sequence. The previous owner can no longer admit work,
                    # while the handoff marker serializes later replacements
                    # until this adapter has reloaded the completed snapshot.
                    state["current_owner"] = owner
                    break
            if time.monotonic() >= deadline:
                raise TimeoutError("conversation persistence handoff timed out")
            await asyncio.sleep(0.01)

        acquired = False
        try:
            while not state["lock"].acquire(blocking=False):
                await asyncio.sleep(0.01)
            acquired = True
            if int(state["written"]) > self._persist_loaded_sequence:
                if _registry_fingerprint(self._conversations) != self._persist_loaded_fingerprint:
                    raise RuntimeError(
                        "conversation registry mutated before persistence ownership activation"
                    )
                self._conversations = type(self._conversations).load(self._conversations_path)
                self._persist_loaded_sequence = int(state["written"])
                self._persist_loaded_fingerprint = _registry_fingerprint(self._conversations)
        finally:
            if acquired:
                state["lock"].release()
        with _PERSIST_STATE_GUARD:
            if int(state["handoff_owner"]) == owner:
                state["handoff_owner"] = 0
        return owner

    def _commit_persist_owner(self) -> None:
        """Make the current ownership handoff ineligible for rollback."""
        self._persist_previous_owner_sequence = None

    def _release_failed_persist_owner(self) -> None:
        owner = self._persist_owner_sequence
        previous_owner = self._persist_previous_owner_sequence
        if owner is None:
            self._persist_activation_task = None
            return
        if previous_owner is None:
            return
        with _PERSIST_STATE_GUARD:
            state = _persist_state(self._conversations_path)
            retired = state["retired_owners"]
            fallback = int(previous_owner)
            traversed: list[int] = []
            while fallback in retired:
                traversed.append(fallback)
                fallback = int(retired[fallback])
            for retired_owner in traversed:
                retired.pop(retired_owner, None)
            was_handoff = int(state["handoff_owner"]) == owner
            if was_handoff:
                state["handoff_owner"] = 0
            is_current = int(state["current_owner"]) == owner
            if is_current:
                state["current_owner"] = fallback
                if int(state["handoff_owner"]):
                    # A successor may already have captured this owner as its
                    # rollback target. Preserve the compressed fallback until
                    # that handoff either commits or fails, so it cannot
                    # resurrect this failed adapter.
                    retired[owner] = fallback
                else:
                    retired.pop(owner, None)
            elif not was_handoff:
                retired[owner] = fallback
        self._persist_owner_sequence = None
        self._persist_previous_owner_sequence = None
        self._persist_activation_task = None

    def _persist_done(self, task: asyncio.Task[None]) -> None:
        self._persist_tasks.discard(task)
        self._persist_semaphore.release()

    async def _write_persist(
        self,
        registry_cls: Any,
        path: Path,
        payload: dict[str, Any],
        state: dict[str, Any],
        sequence: int,
        owner: int,
    ) -> None:
        acquired = False
        try:
            # Never occupy one executor worker per replacement adapter while a
            # previous write owns this path. Wait cooperatively, then submit at
            # most one blocking filesystem write for the path.
            while not state["lock"].acquire(blocking=False):
                await asyncio.sleep(0.01)
            acquired = True
            if not _persist_write_is_admitted(state, owner, sequence) or sequence < int(
                state["written"]
            ):
                return
            write = asyncio.get_running_loop().run_in_executor(
                None, registry_cls.write_payload, path, payload
            )
            cancelled = False
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    cancelled = True
            write.result()
            state["written"] = sequence
            if cancelled:
                raise asyncio.CancelledError()
        except ConversationSidecarError:
            logger.warning(
                "agent365 conversations: save refused for %s (invalid sidecar schema fields)",
                path,
            )
        except OSError as e:
            logger.warning(
                "agent365 conversations: save failed for %s: %s",
                path,
                e,
            )
        finally:
            if acquired:
                state["lock"].release()
            _complete_persist_sequence(state, sequence)

    async def prune_conversations(self) -> int:
        """Slice 19x-d (#4): drop stale ConversationRegistry entries.

        Mirrors Hermes' ``SessionStore.prune_old_entries`` shape —
        skips entries that are operator-pinned, in flight, awaiting an
        approval/clarify answer (#130), or have no ``last_used_at`` stamp.
        Threshold is ``extra.conversations_prune_max_age_days`` (default 30).

        Operators wire this from cron (no built-in periodic loop;
        keeping it one-shot avoids adding a maintenance-task pattern
        the gateway doesn't otherwise use). Saves to disk if anything
        dropped.

        Returns the number of entries removed.
        """
        reservation = await self._reserve_registry_mutation()
        if reservation is None:
            return 0
        # #105/#130: protect in-flight turns and chats with an outstanding
        # approval/clarify, in the registry's conversation-id space.
        active_keys = self._registry_protected_conversation_ids()
        try:
            dropped = self._conversations.prune_old_entries(
                max_age_days=self._conversations_prune_max_age_days,
                active_session_keys=active_keys,
            )
        except BaseException:
            _complete_persist_mutation(reservation[0], reservation[1])
            raise
        if dropped > 0:
            await self._persist_conversations(reservation)
            logger.info(
                "agent365 prune_conversations: dropped %d stale entry(ies); %d remain.",
                dropped,
                len(self._conversations),
            )
        else:
            _complete_persist_mutation(reservation[0], reservation[1])
        return dropped

    def _cached_inbound_for(self, chat_id: str) -> dict[str, Any] | None:
        """Return the most recent inbound activity for ``chat_id``,
        sourced from the registry's ``raw`` field. Slice 19o's
        registry is the only authoritative source; legacy callers
        should not reach into ``_chat_contexts`` (gone)."""
        ref = self._conversations.get(chat_id)
        if ref is None or not ref.raw:
            return None
        return ref.raw

    def _validated_path_for(self, chat_id: str) -> str | None:
        """L4 (#100): the JWT-validated inbound path ("A"/"B") captured on the
        ConversationRef, used to bind decoupled outbound mints instead of
        re-deriving the path from the untrusted body. None for legacy/lifecycle
        refs → the mint site passes it through and ``acquire_reply_token`` falls
        back to body-derived routing."""
        ref = self._conversations.get(chat_id)
        return ref.validated_path if ref is not None else None

    def _validated_path_for_inbound(self, inbound: dict[str, Any]) -> str | None:
        """L4 (#100): validated path for a cached inbound the mint site holds as a
        raw dict (rather than a chat_id) — keyed by its conversation id."""
        conv = inbound.get("conversation")
        conv = conv if isinstance(conv, dict) else {}
        chat_id = conv.get("id")
        return self._validated_path_for(str(chat_id)) if chat_id else None

    def _build_proactive_target_spec(self, chat_id: str) -> dict[str, Any] | None:
        """Slice 19x-a (#4): pure-function read over the registry.

        Returns the minimal target spec needed to construct an outbound
        Activity + mint the outbound token chain for a chat the gateway
        hasn't necessarily seen this lifetime. Returns ``None`` when the
        registry has no entry for ``chat_id``.

        Shape::

            {
                "service_url": str,
                "conversation_id": str,
                "channel_id": str,           # default "msteams" if missing
                "chat_type": str,             # personal / groupChat / channel
                "tenant_id": str,
                "agentic_app_id": str,        # empty when not a Path A inbound
                "agentic_user_id": str,       # empty when not a Path A inbound
                "from": dict,                 # outbound sender (= inbound recipient)
                "recipient": dict,            # outbound recipient (= inbound sender)
                "path": "A" | "B" | "unknown",  # convenience tag for callers
            }

        Path-tagging rule (refined #33):

        - **Path A** when the cached inbound's ``recipient`` carries
          both ``agenticAppId`` and ``agenticUserId`` (the Microsoft
          A365 agentic-user routing signal).
        - **Path B** when those fields are absent AND the cached
          ``serviceUrl`` has a host suffix matching a classic Bot
          Framework destination (``.botframework.com`` /
          ``.trafficmanager.net``). Slice 20e (#33) shipped the BF
          S2S outbound token mint so these inbounds can now reply via
          ``acquire_reply_token``'s Path B branch.
        - **unknown** otherwise — callers raise rather than guess.

        Pure: no network, no token minting, no state mutation. Safe
        to call from sync contexts.
        """
        ref = self._conversations.get(chat_id)
        if ref is None or not ref.raw:
            return None

        raw = ref.raw
        recipient_inbound = raw.get("recipient") if isinstance(raw.get("recipient"), dict) else {}
        sender_inbound = raw.get("from") if isinstance(raw.get("from"), dict) else {}
        conversation = raw.get("conversation") if isinstance(raw.get("conversation"), dict) else {}

        agentic_app_id = str(recipient_inbound.get("agenticAppId") or "")
        agentic_user_id = str(recipient_inbound.get("agenticUserId") or "")
        tenant_id = (
            str(recipient_inbound.get("tenantId") or "")
            or str(conversation.get("tenantId") or "")
            or (ref.tenant_id or "")
        )
        bridge = _import_bridge()
        path_tag = bridge._inbound_path_tag(
            {
                "recipient": recipient_inbound,
                "conversation": conversation,
                "serviceUrl": ref.service_url,
            }
        )

        return {
            "service_url": ref.service_url,
            "conversation_id": ref.conversation_id,
            "channel_id": str(raw.get("channelId") or "msteams"),
            "chat_type": ref.chat_type,
            "tenant_id": tenant_id,
            "agentic_app_id": agentic_app_id,
            "agentic_user_id": agentic_user_id,
            # In a reply, the inbound's recipient becomes the outbound
            # sender (the agentic user identity) and vice-versa.
            "from": dict(recipient_inbound),
            "recipient": dict(sender_inbound),
            "path": path_tag,
            # L4 (#100): the JWT-validated path captured at inbound time (None for
            # legacy/lifecycle refs). Callers pass this to acquire_reply_token so
            # the mint binds to it rather than the body-derived `path` above.
            "validated_path": ref.validated_path,
        }

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Any | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Render `content` as a reply Activity and POST via serviceUrl.

        Looks up the most recent inbound activity for ``chat_id`` in the
        durable registry (slice 19o). Routing decision (slice 19x-e, #27):

        - **This gateway lifetime captured an inbound for ``chat_id``** →
          use ``replyToActivity`` against the cached inbound's
          ``activity_id``. This is the steady-state Hermes reply flow.
        - **Otherwise** (gateway restarted since last inbound, or
          cron-driven send for a chat the registry knows about but
          this lifetime hasn't seen) → fall through to
          ``_send_proactive`` which posts a non-reply Activity via the
          ``sendToConversation`` BF endpoint. Avoids stale-activity-id
          rejections from BF channels.

        Path A proactive is live-walked. Path B proactive code shipped
        in #33 and uses the BF S2S branch of ``acquire_reply_token``;
        its end-to-end ``sendToConversation`` round trip is tracked
        separately for live validation.

        Slice 19s-bis: in personal chats with no active stream for the
        conversation, ``send()`` emits a BF streaming-start activity
        (typing + streaminfo + streamSequence:1) and captures the
        returned ``streamId``. Subsequent ``edit_message`` calls
        continue that same stream rather than creating a separate one.
        This satisfies Microsoft's "one streaming sequence per user
        turn" rule (custom-engine-agents doc) and gives a single
        growing bubble per Hermes segment.

        #54 / #182: Copilot Chat arrives as ``groupChat``. Chunk edits
        with ``streamType=streaming`` are not rendered there; this path
        buffers locally and delivers the merged body as one informative
        stream's ``streamType=final`` from ``on_processing_complete``.
        When ``on_processing_start`` has opened a per-turn buffer,
        ``send`` appends a local segment and returns without a network
        await. Chats with no open turn buffer keep the coalesced path:
        a stream-consumer first chunk (``reply_to`` present) buffers
        locally, and ``edit_message(finalize=True)`` or the turn-end
        coalesced flush emits one normal ``send_reply``.

        Suppress one-shot non-streaming sends while a stream is active;
        Copilot Chat renders interleaved progress/fallback activities
        as separate bubbles. A new streaming first chunk must first
        finalize the prior stream successfully before opening another.
        An unscoped send is suppressed for an open coalesced reply only
        when it belongs to that same turn, and the result is a failure
        so dropped text is not reported as delivered.

        Fallback to a non-streaming ``message`` activity when the
        streaming-start POST itself fails.
        """
        if not self._agent_turn_lifecycle_is_current():
            return SendResult(
                success=False,
                error="agent365 send: agent turn lifecycle changed",
            )
        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return SendResult(
                success=False,
                error="agent365 send: adapter or chat is disconnecting",
            )
        # Open turn buffer: stay on the caller task. Awaiting a POST here
        # is what Hermes cancels when it stops the stream consumer.
        if str(chat_id) in self._turn_buffers:
            self._conversations.mark_used(chat_id)
            return self._append_turn_buffer_content(
                str(chat_id),
                content,
                reply_to=reply_to,
                metadata=metadata,
            )

        if (
            reply_to is None
            and not self._metadata_requests_stream_final(metadata)
            and _is_hermes_tool_progress_segment(content)
        ):
            self._suppressed_progress_seq += 1
            logger.info(
                "agent365 tool progress not posted: chat_id=%s",
                chat_id,
            )
            return SendResult(
                success=True,
                message_id=f"progressoff:{self._suppressed_progress_seq}",
            )

        turn_key: tuple[str, str] | None = None
        turn_validated_path: str | None = None
        coalesced_origin: TurnAuthorityRecord | None = None
        if reply_to is not None:
            turn_key = self._coalesced_reply_turn_key(chat_id, reply_to)
            coalesced_origin = self._origin_for_reply_to(chat_id, str(reply_to))
            if coalesced_origin is None or not self._is_own_turn_authority(coalesced_origin):
                return SendResult(
                    success=False,
                    error=(f"agent365 send: no turn authority for exact turn chat_id={chat_id!r}"),
                )
            target = self._coalesced_turn_target(turn_key)
            if target is None:
                return SendResult(
                    success=False,
                    error=(f"agent365 send: no cached inbound for exact turn chat_id={chat_id!r}"),
                )
            inbound, turn_validated_path = target
        else:
            # Slice 19x-e (#27): the gate is "did this lifetime capture an
            # inbound for chat_id", not "is the registry populated". The
            # registry's raw persists across restarts (slice 19o), so the
            # earlier ``_cached_inbound_for is None`` check never fired in
            # production — every send took the cached-inbound path with a
            # potentially stale activity_id.
            if chat_id not in self._seen_inbounds_this_lifetime:
                return await self._send_proactive(chat_id, content)

            inbound = self._cached_inbound_for(chat_id)
            if not inbound:
                # Defensive fallback: lifetime set says we saw an inbound,
                # but the registry doesn't have raw. Should be unreachable
                # under normal flow (capture writes both atomically); treat
                # like a fresh-lifetime call and route via proactive.
                return await self._send_proactive(chat_id, content)

        # Slice 19x-d (#4): bump the registry's last_used_at so prune
        # honours actively-driven chats even when no fresh inbound has
        # arrived recently (e.g. operator-driven outbound only).
        self._conversations.mark_used(chat_id)

        if self._http_client is None or self._bridge_cfg is None:
            msg = "agent365 send: adapter not connected"
            logger.error(msg)
            return SendResult(success=False, error=msg)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 send: chat is disconnecting",
            )

        # Slice 19s-bis: try streaming-start only when in a streaming
        # context. ``reply_to`` is the signal — Hermes' stream consumer's
        # first-chunk-send passes ``reply_to=event_message_id`` (the
        # inbound activity id, see ``stream_consumer.py:1233``).
        # Commentary (interim_assistant_messages), tool-progress, and
        # ``base.py:_send_with_retry`` all default to ``reply_to=None`` —
        # those are one-shot messages, not streams. Starting a BF stream
        # for them creates a "typing" activity that never closes,
        # leaving the user's surface stuck in the streaming indicator
        # until Microsoft's 2-min cap fires.
        conv = inbound.get("conversation") or {}
        chat_type = str(conv.get("conversationType") or "")

        # Slice 19s-bis follow-up — Hermes' stream consumer occasionally
        # starts a fresh segment (segment break, interim_assistant_messages,
        # commentary handoff) without first calling
        # ``edit_message(finalize=True)`` on the previous stream's
        # message_id. The old stream stays open in our state and as a
        # typing indicator on the user's surface until BF's 2-min cap
        # fires.
        #
        # #54 / CEA ordering rule: do not interleave non-streaming
        # progress/fallback messages into an active stream. Copilot Chat
        # renders those as additional bubbles. Only a new streaming
        # first-chunk (reply_to != None) may force-finalize the old
        # stream, and the next activity is allowed only if finalization
        # succeeded.
        #
        # #161: a completed personal reply must close the stream already
        # on screen. Hermes marks that send with notify and without
        # expect_edits. Opening another streaming activity (or
        # suppressing the send) leaves the Stop button up.
        #
        # A retried final that was already applied is success. Only a
        # later final for that same reply anchor is suppressed. A
        # follow-up with a different reply_to still posts.
        if (
            chat_type == "personal"
            and self._personal_final_anchor_landed(chat_id, reply_to)
            and self._metadata_requests_stream_final(metadata)
        ):
            return SendResult(success=True, message_id="")
        # A nested follow-up runs before Hermes cancels the outer
        # consumer. Do not close or rewrite that 1:1 stream. Hold
        # previews and post one plain reply when the follow-up final
        # arrives. Tombstone only after that text has been sent.
        if (
            chat_type == "personal"
            and chat_id in self._active_stream_by_chat
            and self._personal_outer_turn_still_open(chat_id)
            and (reply_to is not None or self._metadata_requests_stream_final(metadata))
        ):
            return await self._accept_nested_personal_send(
                chat_id=str(chat_id),
                content=content,
                metadata=metadata,
                inbound=inbound,
                validated_path=turn_validated_path,
            )
        if (
            chat_type == "personal"
            and chat_id in self._active_stream_by_chat
            and self._metadata_requests_stream_final(metadata)
        ):
            active_id = self._active_stream_by_chat[chat_id]
            return await self.edit_message(chat_id, active_id, content, finalize=True)

        if chat_id in self._active_stream_by_chat:
            stale_msg_id = self._active_stream_by_chat[chat_id]
            if reply_to is None:
                logger.info(
                    "agent365 send suppressed while stream active: chat_id=%s active_message_id=%s",
                    chat_id,
                    stale_msg_id,
                )
                return SendResult(success=True, message_id=str(stale_msg_id))
            finalized = await self._auto_finalize_stale_stream(
                chat_id=chat_id,
                message_id=stale_msg_id,
                inbound=inbound,
            )
            if not self._lifecycle_is_current(
                generation, client
            ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                return SendResult(
                    success=False,
                    error="agent365 send: adapter lifecycle changed",
                )
            if not finalized and chat_id in self._active_stream_by_chat:
                return SendResult(
                    success=False,
                    error="active stream still open; suppressed next send",
                )

        if (
            reply_to is None
            and self._coalesced_generation_count_by_chat.get(chat_id, 0) > 0
            and self._unscoped_send_shares_active_coalesced_turn(chat_id)
        ):
            active_msg_id = self._active_coalesced_reply_by_chat.get(chat_id, "")
            logger.info(
                "agent365 send suppressed while coalesced reply active: "
                "chat_id=%s active_message_id=%s",
                chat_id,
                active_msg_id,
            )
            # Same-turn progress is not a separate bubble. Reporting success
            # would tell Hermes the text was delivered.
            return SendResult(
                success=False,
                error=(
                    "agent365 send suppressed while coalesced reply active: "
                    f"chat_id={chat_id} active_message_id={active_msg_id}"
                ),
            )

        plain_after_failed_personal_open = False
        if (
            chat_type == "personal"
            and reply_to is not None
            and chat_id in self._personal_stream_cancelled
        ):
            return SendResult(
                success=False,
                error="agent365 send: personal stream suppressed after user cancellation",
            )
        plain_stream_id = self._personal_stream_plain_fallback_pending.get(str(chat_id))
        if chat_type == "personal" and reply_to is not None and plain_stream_id:
            if (metadata or {}).get("expect_edits") and not self._metadata_requests_stream_final(
                metadata
            ):
                return SendResult(success=True, message_id=plain_stream_id)
            if self._metadata_requests_stream_final(metadata):
                self._personal_stream_plain_fallback_pending.pop(str(chat_id), None)
                if not await self._delete_activity(
                    inbound=inbound,
                    activity_id=plain_stream_id,
                    chat_id=str(chat_id),
                    validated_path=turn_validated_path,
                ):
                    logger.warning(
                        "agent365 personal stream plain fallback partial removal failed: "
                        "chat_id=%s stream_id=%s",
                        chat_id,
                        plain_stream_id,
                    )
                result = await self._send_reply_activity(
                    inbound=inbound,
                    content=content,
                    log_context="send",
                    citations=(metadata or {}).get("citations"),
                    validated_path=turn_validated_path,
                    reply_origin=coalesced_origin,
                )
                logger.info(
                    "agent365 personal stream fallback after rejected edit: "
                    "path=plain_send chat_id=%s outcome=%s",
                    chat_id,
                    "delivered" if result.success else "rejected",
                )
                if result.success and result.message_id:
                    anchor = self._personal_reply_anchor(reply_to, inbound)
                    self._record_recently_finalized(result.message_id, chat_id)
                    self._remember_personal_final_anchor(chat_id, anchor)
                    self._mark_personal_stream_final_posted(chat_id)
                elif plain_stream_id:
                    self._personal_stream_plain_fallback_pending[str(chat_id)] = plain_stream_id
                return result
        if (
            chat_type == "personal"
            and reply_to is not None
            and chat_id not in self._active_stream_by_chat
        ):
            stream_result = await self._send_stream_start(
                chat_id=chat_id,
                content=content,
                inbound=inbound,
                validated_path=turn_validated_path,
                finalize=self._metadata_requests_stream_final(metadata),
                reply_to=reply_to,
                authority_record=coalesced_origin or self._own_record_for_outbound(chat_id),
            )
            if stream_result is not None:
                return stream_result
            # Stream start failed (logged inside _send_stream_start);
            # fall through to non-streaming reply.
            plain_after_failed_personal_open = True

        if chat_type != "personal" and reply_to is not None:
            if self._disconnecting or str(chat_id) in self._retiring_chats:
                return SendResult(
                    success=False,
                    error="agent365 send: adapter or chat is disconnecting",
                )
            assert turn_key is not None
            message_id = self._active_coalesced_reply_by_turn.get(turn_key)
            if message_id is None:
                message_id = self._coalesced_reply_message_id()
            return self._buffer_coalesced_reply(
                chat_id=chat_id,
                content=content,
                message_id=message_id,
                inbound=inbound,
                turn_key=turn_key,
                validated_path=str(turn_validated_path or ""),
                authority_record=coalesced_origin,
            )

        result = await self._send_reply_activity(
            inbound=inbound,
            content=content,
            log_context="send",
            # #73(b): the agent surfaces sources under metadata["citations"];
            # render_reply_activity converts them to Teams citation entities.
            citations=(metadata or {}).get("citations"),
            validated_path=turn_validated_path,
            reply_origin=coalesced_origin,
        )
        # The plain reply is already on screen. Hermes still calls
        # edit_message(finalize=True) because REQUIRES_EDIT_FINALIZE is
        # set. Tombstone the id we returned so that edit cannot open a
        # second streaming bubble (#83).
        if (
            plain_after_failed_personal_open
            and result.success
            and result.message_id
            and self._metadata_requests_stream_final(metadata)
        ):
            self._record_recently_finalized(result.message_id, chat_id)
        return result

    async def _send_reply_activity(
        self,
        *,
        inbound: dict[str, Any],
        content: str,
        log_context: str,
        citations: Any = None,
        validated_path: str | None = None,
        turn_buffer_flush: tuple[str, dict[str, Any], tuple[str, ...]] | None = None,
        reply_origin: TurnAuthorityRecord | None = None,
    ) -> SendResult:
        bridge = _import_bridge()
        generation = self._lifecycle_generation
        chat_id = str((inbound.get("conversation") or {}).get("id") or "")
        origin = reply_origin
        if origin is None:
            frame = self._resolve_turn_frame("", conversation_id=chat_id)
            if frame is _UNBOUND_TURN_FRAME:
                return SendResult(
                    success=False,
                    error=f"agent365 {log_context}: unbound turn frame",
                )
            if isinstance(frame, TurnAuthorityRecord):
                origin = frame
        elif not isinstance(origin, TurnAuthorityRecord) or not self._is_own_turn_authority(origin):
            return SendResult(
                success=False,
                error=f"agent365 {log_context}: invalid reply_origin",
            )
        if isinstance(origin, TurnAuthorityRecord):
            if chat_id and chat_id != origin.conversation_id:
                return SendResult(
                    success=False,
                    error=(
                        f"agent365 {log_context}: conversation mismatch "
                        f"chat_id={chat_id!r} frame={origin.conversation_id!r}"
                    ),
                )
            inbound = copy.deepcopy(origin.reply_activity)
            chat_id = str((inbound.get("conversation") or {}).get("id") or chat_id)
        if self._turn_reply_blocked(chat_id):
            return SendResult(
                success=False,
                error=f"agent365 {log_context}: adapter or chat is disconnecting",
            )
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if (
            client is None
            or not self._lifecycle_is_current(generation, client)
            or not self._chat_lifecycle_is_current(chat_id, chat_generation)
        ):
            return SendResult(
                success=False,
                error=f"agent365 {log_context}: adapter not connected",
            )
        webhook_response: dict[str, Any] = {"text": content}
        # #73(b) citations (metadata-driven) + #73(c) feedback loop (env-gated).
        if citations:
            webhook_response["citations"] = citations
        if self._feedback_enabled:
            webhook_response["feedback"] = True
        reply = bridge.render_reply_activity(inbound, webhook_response)
        flush_guard: tuple[str, dict[str, Any], tuple[str, ...]] | None = None
        retry_sleep = None
        if turn_buffer_flush is not None:
            flush_chat_id = str(turn_buffer_flush[0])
            flush_buf = turn_buffer_flush[1]
            flush_segment_ids = tuple(turn_buffer_flush[2]) if len(turn_buffer_flush) > 2 else ()
            flush_guard = (flush_chat_id, flush_buf, flush_segment_ids)
            flush_buf["plain_reply_flush_in_progress"] = True
            flush_buf["plain_reply_flush_segment_ids"] = flush_segment_ids

            async def retry_sleep(delay: float) -> None:
                await self._sleep_turn_buffer_locked(flush_chat_id, flush_buf, delay)
                if not self._plain_flush_retry_still_valid(
                    flush_chat_id, flush_buf, flush_segment_ids
                ):
                    raise RuntimeError("agent365 turn buffer plain flush superseded during retry")

            retry_sleep = retry_sleep
        try:
            response = await self._await_outbound(
                chat_id,
                bridge.send_reply(
                    inbound=inbound,
                    reply=reply,
                    cfg=self._bridge_cfg,
                    client=client,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    validated_path=(
                        validated_path
                        if validated_path is not None
                        else self._validated_path_for_inbound(inbound)
                    ),  # L4 (#100)
                    sleep=retry_sleep,
                ),
            )
        except Exception as e:
            logger.error("agent365 %s send_reply failed: %s", log_context, e)
            return SendResult(success=False, error=str(e))
        finally:
            if flush_guard is not None:
                flush_chat_id, flush_buf, _flush_segment_ids = flush_guard
                flush_buf.pop("plain_reply_flush_in_progress", None)
                flush_buf.pop("plain_reply_flush_segment_ids", None)
                if flush_buf.pop("plain_flush_followup", False):
                    followup = flush_buf.get("plain_flush_followup_task")
                    current = asyncio.current_task()
                    if not (
                        isinstance(followup, asyncio.Task)
                        and not followup.done()
                        and followup is not current
                    ):
                        flush_buf["plain_flush_followup_task"] = asyncio.create_task(
                            self._flush_turn_buffer(flush_chat_id)
                        )
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error=f"agent365 {log_context}: adapter lifecycle changed",
            )
        self._remember_bot_reply(_connector_activity_id(response), conversation_id=chat_id)
        return SendResult(success=True, message_id=str(inbound.get("id") or ""))

    @staticmethod
    def _chat_id_from_processing_event(event: Any) -> str:
        source = getattr(event, "source", None)
        chat_id = getattr(source, "chat_id", None)
        if chat_id:
            return str(chat_id)
        raw = getattr(event, "raw_message", None)
        if isinstance(raw, dict):
            conv = raw.get("conversation")
            if isinstance(conv, dict) and conv.get("id"):
                return str(conv["id"])
        return ""

    async def on_processing_start(self, event: Any) -> None:
        """Open a local per-turn buffer for a live non-personal chat.

        Hermes calls this on the session task before the stream consumer
        starts sending. The buffer holds a copy of the cached inbound and
        its validated path so the later merged POST does not follow a
        registry update mid-turn. Personal chats keep streaming. A chat
        with no inbound this gateway lifetime is left alone (proactive
        sends stay on ``sendToConversation``).

        A queued follow-up calls start again before the outer complete.
        That nested start keeps the outer turn's segments and snapshots
        the follow-up's own inbound. It does not replace the buffer.

        The keep-alive task is started here, on the session task, and
        posts only after the short-turn window. ``send`` does not await it.
        """
        chat_id = self._chat_id_from_processing_event(event)
        if chat_id:
            _STREAM_OVERFLOW_RESET_TOKEN.set(self._enter_stream_overflow_limit(chat_id))
        if (
            chat_id
            and chat_id in self._seen_inbounds_this_lifetime
            and not self._turn_reply_blocked(chat_id)
        ):
            activity_id = str(getattr(event, "message_id", "") or "")
            record = self._event_turn_authority(event)
            if record is not None:
                self._attach_coalesced_turn_authority(record)
            inbound = copy.deepcopy(record.reply_activity) if record is not None else None
            conv = (inbound or {}).get("conversation") or {}
            chat_type = str(conv.get("conversationType") or "")
            if inbound and chat_type and chat_type != "personal":
                self._open_or_nest_turn_buffer(
                    chat_id, inbound, activity_id=activity_id, authority_record=record
                )
            elif inbound and chat_type == "personal":
                # A new turn gets its own held follow-up. The
                # already-completed guard stays keyed to the landed
                # reply anchor, so a late 403 cannot block a different
                # follow-up anchor.
                self._nested_personal_reply.pop(chat_id, None)
                prev_depth = self._personal_processing_depth.get(chat_id, 0)
                self._personal_processing_depth[chat_id] = prev_depth + 1
                if prev_depth == 0:
                    self._clear_personal_typing_suppression(chat_id)
                    self._personal_stream_cancelled.discard(str(chat_id))
                    self._personal_stream_plain_fallback_pending.pop(str(chat_id), None)
                    if record is not None:
                        session_key = str(record.session_key or "").strip()
                        if session_key:
                            session_ref = hashlib.sha256(session_key.encode("utf-8")).hexdigest()
                            turn_ref = self._personal_turn_ref_digest(
                                str(record.conversation_id or ""),
                                str(record.message_id or ""),
                            )
                            ref = self._conversations.get(chat_id)
                            validated_path = (
                                str(ref.validated_path or "") if ref is not None else ""
                            )
                            logger.info(
                                "agent365 personal turn start: session_ref=%s "
                                "turn_ref=%s validated_path=%s",
                                session_ref,
                                turn_ref,
                                validated_path,
                            )
        parent = getattr(super(), "on_processing_start", None)
        if callable(parent):
            await parent(event)

    def _open_or_nest_turn_buffer(
        self,
        chat_id: str,
        inbound: dict[str, Any],
        *,
        activity_id: str,
        authority_record: TurnAuthorityRecord | None = None,
    ) -> None:
        """Open a buffer, or append a turn inside the one already open."""
        if self._turn_reply_blocked(chat_id):
            return
        snapshot = copy.deepcopy(inbound)
        if activity_id:
            snapshot["id"] = activity_id
        buf = self._turn_buffers.get(chat_id)
        seq = "1" if buf is None else str(len(buf.get("turns") or []) + 1)
        turn = {
            "seq": seq,
            "inbound": snapshot,
            "validated_path": self._validated_path_for(chat_id),
            "activity_id": str(snapshot.get("id") or ""),
            "open": True,
            "started_mono": time.monotonic(),
            "authority_record": authority_record,
        }
        noted = self._copilot_member_added_pending.get(str(chat_id))
        turn["copilot_first_contact"] = bool(
            authority_record is not None
            and authority_record.first_inbound_for_conversation
            and self._is_copilot_turn_buffer_turn(turn)
            and (noted is None or noted > turn["started_mono"])
        )
        self._apply_copilot_member_added_to_turn(chat_id, turn)
        if buf is None:
            self._turn_buffers[chat_id] = {
                "turns": [turn],
                "segments": [],
                "depth": 1,
                "lock": asyncio.Lock(),
                "keepalive": self._orphan_keepalive.pop(str(chat_id), {}),
                "processing_active": True,
                "buf_identity": str(uuid.uuid4()),
                "keepalive_drop_epoch": int(self._keepalive_drop_epoch.get(str(chat_id), 0)),
                "answer_delivered_epoch": 0,
            }
        else:
            self._ensure_turn_buffer_identity(buf)
            buf.setdefault("turns", []).append(turn)
            buf["depth"] = sum(1 for item in buf["turns"] if item.get("open"))
            buf["processing_active"] = True
        # One task per chat. A nested start leaves the running task in
        # place; a task that already exited is replaced.
        self._schedule_turn_buffer_keepalive(chat_id)

    def _close_innermost_turn(self, chat_id: str) -> None:
        """Mark the newest open turn finished. Leave every outer turn open."""
        buf = self._turn_buffers.get(chat_id)
        if buf is None:
            return
        for turn in reversed(buf.get("turns") or []):
            if turn.get("open"):
                turn["open"] = False
                break
        buf["depth"] = sum(1 for turn in buf.get("turns") or [] if turn.get("open"))

    @staticmethod
    def _cancel_segment_informative_task(buf: dict[str, Any]) -> None:
        task = buf.get("segment_informative_task")
        current = asyncio.current_task()
        if isinstance(task, asyncio.Task) and not task.done() and task is not current:
            task.cancel()

    @staticmethod
    def _cancel_keepalive_prompt_task(buf: dict[str, Any]) -> None:
        task = buf.get("keepalive_prompt_task")
        current = asyncio.current_task()
        if isinstance(task, asyncio.Task) and not task.done() and task is not current:
            task.cancel()

    def _log_turn_buffer_keepalive_at_turn_end(self, chat_id: str, buf: dict[str, Any]) -> None:
        task = buf.get("keepalive_task")
        scheduled = buf.get("keepalive_scheduled_mono")
        elapsed: float | None = None
        if isinstance(scheduled, (int, float)):
            elapsed = time.monotonic() - float(scheduled)
        pending = isinstance(task, asyncio.Task) and not task.done()
        logger.debug(
            "agent365 turn buffer keep-alive at turn end: "
            "chat_id=%s task_pending=%s scheduled_elapsed_sec=%s depth=%s "
            "processing_active=%s stream_id=%s",
            chat_id,
            pending,
            f"{elapsed:.3f}" if elapsed is not None else "n/a",
            int(buf.get("depth") or 0),
            bool(buf.get("processing_active")),
            str(self._keepalive_state(buf).get("stream_id") or ""),
        )
        _log_turn_buffer_stage(
            buf,
            chat_id,
            "turn_end",
            "agent365 turn buffer keep-alive stage: chat_id=%s stage=turn_end "
            "task_pending=%s scheduled_elapsed_sec=%s depth=%s processing_active=%s stream_id=%s",
            chat_id,
            pending,
            f"{elapsed:.3f}" if elapsed is not None else "n/a",
            int(buf.get("depth") or 0),
            bool(buf.get("processing_active")),
            str(self._keepalive_state(buf).get("stream_id") or ""),
        )

    async def _drop_turn_buffer(self, chat_id: str) -> None:
        """Drop the buffer, cancel its retry, and close a keep-alive stream.

        The buffer is removed before the keep-alive final is awaited so a
        cancellation during that final cannot leave a deferred retry able
        to post.
        """
        chat_id = str(chat_id)
        buf = self._turn_buffers.get(chat_id)
        teardown_inbound: dict[str, Any] | None = None
        if isinstance(buf, dict):
            self._log_turn_buffer_keepalive_at_turn_end(chat_id, buf)
            turn = self._keepalive_turn(buf)
            if isinstance(turn, dict):
                inbound = turn.get("inbound")
                if isinstance(inbound, dict):
                    teardown_inbound = inbound
        buf = self._turn_buffers.pop(chat_id, None)
        self._copilot_member_added_claims.pop(chat_id, None)
        if buf is not None:
            self._cancel_keepalive_prompt_task(buf)
            self._cancel_segment_informative_task(buf)
            self._cancel_turn_buffer_retry(buf)
            await self._cancel_keepalive_and_close(chat_id, buf)
        await self._teardown_orphan_keepalive(chat_id, inbound=teardown_inbound)
        self._keepalive_drop_epoch[chat_id] = int(self._keepalive_drop_epoch.get(chat_id, 0)) + 1

    @staticmethod
    def _keepalive_state(buf: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(buf, dict):
            return {}
        stream = buf.get("keepalive")
        return stream if isinstance(stream, dict) else {}

    def _keepalive_blocks_reply(self, stream: Any) -> bool:
        """True while an informative stream would swallow the next activity.

        A user-cancelled sequence is already closed. An untracked opening
        (no id) blocks until the two-minute cap, which is when the service
        finishes a stream on its own.
        """
        if not isinstance(stream, dict) or stream.get("stopped"):
            return False
        if stream.get("untracked"):
            opened = float(stream.get("opened_mono") or 0.0)
            if opened <= 0.0:
                return True
            return time.monotonic() - opened < _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC
        stream_id = str(stream.get("stream_id") or "")
        if not stream_id:
            return False
        opened = float(stream.get("opened_mono") or 0.0)
        if opened <= 0.0:
            return True
        return time.monotonic() - opened < _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC

    def _turn_buffer_retry_pending(self, buf: dict[str, Any]) -> bool:
        if int(buf.get("depth") or 0) != 0:
            return False
        if buf.get("segments"):
            return True
        return self._keepalive_blocks_reply(self._keepalive_state(buf))

    async def _wait_out_untracked_keepalive(self, buf: dict[str, Any]) -> None:
        """Let an id-less opening stream reach the service cap before a retry.

        The reply cannot name that stream, so it waits out the cap on this
        background task instead of posting into it.
        """
        stream = self._keepalive_state(buf)
        if not stream.get("untracked"):
            return
        opened = float(stream.get("opened_mono") or 0.0)
        remaining = _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC
        if opened > 0.0:
            remaining -= time.monotonic() - opened
        if remaining > 0.0:
            await asyncio.sleep(remaining)

    @staticmethod
    def _ensure_turn_buffer_identity(buf: dict[str, Any]) -> None:
        if not str(buf.get("buf_identity") or ""):
            buf["buf_identity"] = str(uuid.uuid4())

    @staticmethod
    def _turn_buffers_share_identity(left: dict[str, Any], right: dict[str, Any]) -> bool:
        left_id = str(left.get("buf_identity") or "")
        right_id = str(right.get("buf_identity") or "")
        return bool(left_id) and left_id == right_id

    def _keepalive_opener_is_stale(self, chat_id: str, opener_drop_epoch: int) -> bool:
        return int(self._keepalive_drop_epoch.get(str(chat_id), 0)) > int(opener_drop_epoch)

    def _schedule_stale_keepalive_opener_teardown(
        self,
        chat_id: str,
        stream_id: str,
        *,
        inbound: dict[str, Any] | None,
    ) -> None:
        if not stream_id:
            return
        if not isinstance(inbound, dict):
            inbound = self._cached_inbound_for(chat_id)
        if not isinstance(inbound, dict):
            logger.warning(
                "agent365 turn buffer keep-alive stale opener teardown skipped: "
                "chat_id=%s stream_id=%s",
                chat_id,
                stream_id,
            )
            return
        started = asyncio.create_task(
            self._teardown_orphan_stream(chat_id, stream_id, inbound=inbound)
        )
        started.add_done_callback(_consume_turn_buffer_retry_result)

    def _remember_keepalive(self, chat_id: str, buf: dict[str, Any], state: dict[str, Any]) -> None:
        """Store stream state on the live buffer, or as an orphan.

        The opening POST can outlive the buffer object that started it.
        The id, or the fact that a stream was opened without one, has to
        survive that so the next tick does not start a second stream.
        """
        opener_epoch = self._resolve_keepalive_drop_epoch(state, buf)
        state = dict(state)
        if state.get("stream_id") or state.get("untracked"):
            state.setdefault("drop_epoch", opener_epoch)
        if self._keepalive_opener_is_stale(chat_id, opener_epoch):
            stream_id = str(state.get("stream_id") or "")
            inbound = state.get("inbound")
            if isinstance(inbound, dict):
                self._schedule_stale_keepalive_opener_teardown(chat_id, stream_id, inbound=inbound)
            return
        live = self._turn_buffers.get(chat_id)
        if live is buf:
            buf["keepalive"] = state
            return
        if isinstance(live, dict) and self._turn_buffers_share_identity(live, buf):
            live["keepalive"] = state
            return
        if live is None or isinstance(live, dict):
            if state.get("stream_id") or state.get("untracked") or state.get("stopped"):
                self._orphan_keepalive[str(chat_id)] = state
            return
        if state.get("stream_id") or state.get("untracked") or state.get("stopped"):
            self._orphan_keepalive[str(chat_id)] = state

    def _adopt_opened_keepalive_stream(
        self,
        chat_id: str,
        buf: dict[str, Any],
        opened_state: dict[str, Any],
        *,
        posted_text: str = "",
        turn_for_text: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Attach a new opener stream id to the right buffer, or orphan it."""
        live = self._turn_buffers.get(chat_id)
        if live is buf:
            target: dict[str, Any] | None = buf
        elif isinstance(live, dict) and self._turn_buffers_share_identity(live, buf):
            target = live
        else:
            opener_epoch = self._resolve_keepalive_drop_epoch(opened_state, buf)
            if self._keepalive_opener_is_stale(chat_id, opener_epoch):
                stream_id = str(opened_state.get("stream_id") or "")
                logger.debug(
                    "agent365 turn buffer keep-alive closing stale opener after drop: "
                    "chat_id=%s stream_id=%s opener_epoch=%s current_epoch=%s",
                    chat_id,
                    stream_id or "(none)",
                    opener_epoch,
                    self._keepalive_drop_epoch.get(str(chat_id), 0),
                )
                if stream_id and isinstance(turn_for_text, dict):
                    inbound = turn_for_text.get("inbound")
                    if isinstance(inbound, dict):
                        self._schedule_stale_keepalive_opener_teardown(
                            chat_id, stream_id, inbound=inbound
                        )
                return None
            self._orphan_keepalive[str(chat_id)] = opened_state
            logger.debug(
                "agent365 turn buffer keep-alive orphan opener: chat_id=%s stream_id=%s",
                chat_id,
                opened_state.get("stream_id"),
            )
            return None
        prior_visible = self._keepalive_state(buf).get("last_visible_post")
        if isinstance(prior_visible, dict):
            opened_state = dict(opened_state)
            opened_state["last_visible_post"] = copy.deepcopy(prior_visible)
        self._remember_keepalive(chat_id, target, opened_state)
        if posted_text and isinstance(turn_for_text, dict):
            self._mark_informative_displayed_segments(target, turn_for_text, posted_text)
        return target

    def _cancel_turn_buffer_retries(self) -> None:
        for buf in self._turn_buffers.values():
            self._cancel_turn_buffer_retry(buf)
            self._cancel_turn_buffer_keepalive(buf)

    @staticmethod
    def _cancel_turn_buffer_retry(buf: dict[str, Any]) -> None:
        task = buf.get("retry_task")
        current = asyncio.current_task()
        if isinstance(task, asyncio.Task) and not task.done() and task is not current:
            task.cancel()
            task.add_done_callback(_consume_turn_buffer_retry_result)

    @staticmethod
    def _first_buffered_turn_key(buf: dict[str, Any]) -> str | None:
        from hermes_a365.plugin.turn_buffer_answer_delivery import turn_delivery_key

        turns = [t for t in (buf.get("turns") or []) if isinstance(t, dict)]
        by_seq = {str(t.get("seq") or ""): t for t in turns}
        for segment in buf.get("segments") or []:
            seq = str(segment.get("turn") or "")
            turn = by_seq.get(seq)
            if turn is not None:
                return turn_delivery_key(turn)
        retry = buf.get("retry_turn_key")
        if retry:
            return str(retry)
        return None

    def _retry_turn_key_for_buffer(self, buf: dict[str, Any]) -> str | None:
        key = self._first_buffered_turn_key(buf)
        if key:
            return key
        turn = self._keepalive_turn(buf)
        if turn is None:
            return None
        return self._delivery_record(buf, turn)["turn_key"]

    def _delivery_record_for_key(self, buf: dict[str, Any], turn_key: str) -> dict[str, Any] | None:
        from hermes_a365.plugin.turn_buffer_answer_delivery import delivery_map

        record = delivery_map(buf).get(turn_key)
        return record if isinstance(record, dict) else None

    @staticmethod
    def _plain_flush_followup_blocks_deferred_retry(buf: dict[str, Any]) -> bool:
        task = buf.get("plain_flush_followup_task")
        current = asyncio.current_task()
        return isinstance(task, asyncio.Task) and not task.done() and task is not current

    def _schedule_turn_buffer_retry_if_allowed(
        self, chat_id: str, turn_key: str | None = None
    ) -> None:
        buf = self._turn_buffers.get(chat_id)
        if buf is not None and self._plain_flush_followup_blocks_deferred_retry(buf):
            return
        self._schedule_turn_buffer_retry(chat_id, turn_key)

    @staticmethod
    def _handoff_link_plain_flush_segment_ids(
        kept: list[dict[str, str]], drop_ids: list[str]
    ) -> tuple[str, ...]:
        kept_ids = {
            str(segment.get("id") or "") for segment in kept if str(segment.get("id") or "")
        }
        return tuple(
            segment_id for segment_id in drop_ids if segment_id and segment_id not in kept_ids
        )

    def _schedule_turn_buffer_retry(self, chat_id: str, turn_key: str | None = None) -> None:
        """Schedule a deferred flush for one turn's delivery record."""
        buf = self._turn_buffers.get(chat_id)
        if buf is None or self._disconnecting:
            return
        if int(buf.get("depth") or 0) != 0:
            return
        if not self._turn_buffer_retry_pending(buf):
            return
        if turn_key is None:
            turn_key = str(buf.get("retry_turn_key") or "")
        if not turn_key:
            return
        record = self._delivery_record_for_key(buf, turn_key)
        if record is None:
            return
        if record.get("force_plain_exhausted"):
            return
        current = asyncio.current_task()
        task = buf.get("retry_task")
        if isinstance(task, asyncio.Task) and not task.done() and task is not current:
            return
        deferrals = int(record.get("deferral_count") or 0)
        if deferrals >= _TURN_BUFFER_DEFERRED_RETRY_LIMIT:
            plain_attempts = int(record.get("plain_attempts") or 0)
            if record.get("force_plain") and (
                plain_attempts >= _TURN_BUFFER_FORCE_PLAIN_MAX_ATTEMPTS
            ):
                logger.error(
                    "agent365 turn buffer plain fallback exhausted: chat_id=%s attempts=%s",
                    chat_id,
                    plain_attempts,
                )
                record["force_plain_exhausted"] = True
                record["plain_due"] = False
                record["plain_reason"] = ""
                return
            if not record.get("force_plain"):
                logger.warning(
                    "agent365 turn buffer deferred retry stopped: chat_id=%s deferrals=%s turn=%s",
                    chat_id,
                    deferrals,
                    turn_key,
                )
                record["force_plain"] = True
                record["state"] = "FORCED_PLAIN"
                record["plain_attempts"] = 0
            if not buf.get("segments"):
                return
            record["plain_due"] = True
            record["plain_reason"] = "retry_exhausted"
            buf["retry_turn_key"] = turn_key
            buf["retry_task"] = asyncio.create_task(self._deferred_turn_buffer_retry(chat_id))
            return
        record["deferral_count"] = deferrals + 1
        record["state"] = "DEFERRED"
        buf["retry_turn_key"] = turn_key
        buf["retry_task"] = asyncio.create_task(self._deferred_turn_buffer_retry(chat_id))

    def _schedule_turn_buffer_keepalive(self, chat_id: str) -> None:
        """Start the informative-update task if this chat does not have one.

        The task sleeps until the turn has been open long enough that a
        short reply would already have been posted, then posts on its
        own task. ``send`` stays free of that network await.
        """
        if _TURN_BUFFER_KEEPALIVE_DISABLE_SLEEPER or _TURN_BUFFER_KEEPALIVE_FIRST_SEC >= 3600:
            # FIRST_SEC>=3600 is a legacy test-only sentinel for manual emit.
            return
        buf = self._turn_buffers.get(chat_id)
        if buf is None or self._disconnecting or str(chat_id) in self._retiring_chats:
            return
        current = asyncio.current_task()
        task = buf.get("keepalive_task")
        if isinstance(task, asyncio.Task) and not task.done() and task is not current:
            return
        started = asyncio.create_task(self._turn_buffer_keepalive(chat_id))
        started.add_done_callback(
            lambda task, bound_chat_id=chat_id: self._turn_buffer_keepalive_task_done(
                bound_chat_id, task
            )
        )
        buf["keepalive_task"] = started
        buf["keepalive_scheduled_mono"] = time.monotonic()
        logger.debug(
            "agent365 turn buffer keep-alive scheduled: chat_id=%s",
            chat_id,
        )
        _log_turn_buffer_stage(
            buf,
            chat_id,
            "scheduled",
            "agent365 turn buffer keep-alive stage: chat_id=%s stage=scheduled",
            chat_id,
        )

    @staticmethod
    def _turn_buffer_live_for_keepalive(buf: dict[str, Any]) -> bool:
        return int(buf.get("depth") or 0) > 0 or bool(buf.get("processing_active"))

    def _maybe_revive_turn_buffer_keepalive(self, chat_id: str, buf: dict[str, Any]) -> None:
        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return
        if not self._turn_buffer_live_for_keepalive(buf):
            return
        if buf.get("keepalive_revive_used"):
            return
        buf["keepalive_revive_used"] = True
        self._schedule_turn_buffer_keepalive(chat_id)

    def _turn_buffer_keepalive_task_done(self, chat_id: str, task: asyncio.Task[Any]) -> None:
        """Reschedule keep-alive once when a live turn loses its sleeper to cancel."""
        _consume_turn_buffer_retry_result(task)
        if not task.cancelled():
            return
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return
        if buf.get("keepalive_task") is task:
            buf["keepalive_task"] = None
        self._maybe_revive_turn_buffer_keepalive(chat_id, buf)

    @staticmethod
    def _cancel_turn_buffer_keepalive(buf: dict[str, Any]) -> None:
        Agent365Adapter._cancel_keepalive_prompt_task(buf)
        task = buf.get("keepalive_task")
        current = asyncio.current_task()
        if isinstance(task, asyncio.Task) and not task.done() and task is not current:
            task.cancel()

    async def _cancel_keepalive_and_close(self, chat_id: str, buf: dict[str, Any]) -> None:
        """Stop the sleeper, then final a stream that already has an id.

        Best effort. The wait and the final each give up after
        ``_TURN_BUFFER_KEEPALIVE_TEARDOWN_FINAL_SEC`` so uninstall cannot
        hang on a connector that does not answer.
        """
        task = buf.get("keepalive_task")
        self._cancel_turn_buffer_keepalive(buf)
        if (
            isinstance(task, asyncio.Task)
            and not task.done()
            and task is not asyncio.current_task()
        ):
            with contextlib.suppress(Exception):
                await asyncio.wait({task}, timeout=_TURN_BUFFER_KEEPALIVE_TEARDOWN_FINAL_SEC)
        await self._best_effort_keepalive_final(chat_id, buf)

    async def _best_effort_keepalive_final(self, chat_id: str, buf: dict[str, Any]) -> None:
        stream_id = str(self._keepalive_state(buf).get("stream_id") or "")
        if not stream_id:
            return
        turn = self._keepalive_turn(buf)
        if turn is None:
            return
        await self._teardown_orphan_stream(chat_id, stream_id, inbound=turn.get("inbound"))

    async def _teardown_orphan_keepalive(
        self, chat_id: str, *, inbound: dict[str, Any] | None = None
    ) -> None:
        """Close a live orphan stream_id instead of discarding it (#203)."""
        state = self._orphan_keepalive.pop(str(chat_id), None)
        if not isinstance(state, dict):
            return
        stream_id = str(state.get("stream_id") or "")
        if not stream_id:
            return
        resolved_inbound = inbound
        if not isinstance(resolved_inbound, dict):
            stored = state.get("inbound")
            if isinstance(stored, dict):
                resolved_inbound = stored
        await self._teardown_orphan_stream(chat_id, stream_id, inbound=resolved_inbound)

    async def _teardown_orphan_stream(
        self,
        chat_id: str,
        stream_id: str,
        *,
        inbound: Any | None = None,
    ) -> None:
        resolved = inbound if isinstance(inbound, dict) else self._cached_inbound_for(chat_id)
        if not isinstance(resolved, dict):
            logger.warning(
                "agent365 turn buffer keep-alive orphan teardown skipped: "
                "chat_id=%s stream_id=%s reason=no inbound",
                chat_id,
                stream_id,
            )
            return
        turn = {
            "inbound": resolved,
            "validated_path": self._validated_path_for(chat_id),
        }
        try:
            await asyncio.wait_for(
                self._post_keepalive_activity(
                    chat_id,
                    turn,
                    stream_id=stream_id,
                    sequence=0,
                    final=True,
                    for_teardown=True,
                ),
                timeout=_TURN_BUFFER_KEEPALIVE_TEARDOWN_FINAL_SEC,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "agent365 turn buffer keep-alive teardown final failed: "
                "chat_id=%s stream_id=%s error=%s",
                chat_id,
                stream_id,
                exc,
            )

    def _turn_buffer_keepalive_needed(self, chat_id: str) -> bool:
        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return False
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return False
        if buf.get("keepalive_rotated"):
            return False
        if buf.get("processing_active"):
            return True
        if int(buf.get("depth") or 0) > 0:
            return True
        return bool(self._keepalive_blocks_reply(self._keepalive_state(buf)))

    def _turn_buffer_keepalive_skip_reason(self, chat_id: str) -> str:
        if self._disconnecting:
            return "disconnecting"
        if str(chat_id) in self._retiring_chats:
            return "retiring"
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return "needed=false (depth 0 or buffer gone)"
        depth = int(buf.get("depth") or 0)
        if (
            not buf.get("processing_active")
            and depth <= 0
            and not self._keepalive_blocks_reply(self._keepalive_state(buf))
        ):
            return "needed=false (depth 0 or buffer gone)"
        return "needed=false"

    @staticmethod
    def _turn_buffer_segment_kind(segment: dict[str, str]) -> str:
        kind = segment.get("kind")
        if isinstance(kind, str) and kind:
            return kind
        text = str(segment.get("text") or "")
        if _is_hermes_tool_progress_segment(text):
            return "progress"
        return "answer"

    @staticmethod
    def _mark_informative_displayed_segments(
        buf: dict[str, Any], turn: dict[str, Any], posted_text: str
    ) -> None:
        posted = str(posted_text or "").strip()
        if not posted or posted == _TURN_BUFFER_KEEPALIVE_TEXT:
            return
        seq = str(turn.get("seq") or "")
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            kind = Agent365Adapter._turn_buffer_segment_kind(segment)
            if kind not in ("progress", "commentary"):
                continue
            text = str(segment.get("text") or "").strip()
            if text == posted and not _is_hermes_tool_progress_segment(text):
                segment["informative_displayed"] = True

    @staticmethod
    def _is_placeholder_informative_text(text: str) -> bool:
        return str(text or "").strip() == _TURN_BUFFER_KEEPALIVE_TEXT

    @staticmethod
    def _placeholder_informative_opener_allowed(buf: dict[str, Any]) -> bool:
        return bool(buf.get("keepalive_first_interval_elapsed"))

    def _answer_segment_texts_for_turn(
        self, buf: dict[str, Any], turn: dict[str, Any]
    ) -> list[str]:
        seq = str(turn.get("seq") or "")
        parts: list[str] = []
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            if self._turn_buffer_segment_kind(segment) != "answer":
                continue
            text = str(segment.get("text") or "").strip()
            if text:
                parts.append(text)
        return parts

    def _informative_text_is_answer_body_leak(
        self, buf: dict[str, Any], turn: dict[str, Any], posted: str
    ) -> bool:
        """True when informative/typing text would duplicate final answer body (#227)."""
        posted = str(posted or "").strip()
        if not posted:
            return False
        parts = self._answer_segment_texts_for_turn(buf, turn)
        if not parts:
            return False
        merged = "\n\n".join(parts)
        bodies = list(parts)
        if merged:
            bodies.append(merged)
        for body in bodies:
            if posted == body:
                return True
            clipped = body[:_INFORMATIVE_TEXT_MAX_CHARS]
            if posted == clipped:
                return True
            if body.startswith(posted) and posted in parts:
                return True
            if merged.startswith(posted) and posted != merged:
                return True
        return False

    def _informative_status_claims_new_message(self, buf: dict[str, Any]) -> bool:
        """True when keep-alive copy may promise answer delivery as a new message (#357)."""
        if buf.get("keepalive_rotated"):
            return True
        stream = self._keepalive_state(buf)
        stream_id = str(stream.get("stream_id") or "")
        opened = stream.get("opened_mono")
        if (
            stream_id
            and isinstance(opened, (int, float))
            and _keepalive_rotation_due(time.monotonic() - float(opened))
        ):
            return True
        turn = self._keepalive_turn(buf)
        if isinstance(turn, dict):
            record = self._delivery_record(buf, turn)
            if record.get("plain_due"):
                return True
        return False

    def _visible_informative_fallback_text(self, buf: dict[str, Any], turn: dict[str, Any]) -> str:
        """Non-empty informative body for slow-turn heartbeats (#247 / walk095).

        Copilot Chat can render bare ``Working on it.`` on informative streams as
        an empty chrome shell; prefer the latest tool progress or commentary.
        """
        seq = str(turn.get("seq") or "")
        commentary = ""
        marked_turn = self._turn_has_marked_answer(buf, turn)
        for segment in reversed(buf.get("segments") or []):
            if str(segment.get("turn") or "") != seq:
                continue
            if segment.get("defer_to_final_merge"):
                continue
            if not marked_turn and segment.get("informative_update"):
                continue
            if _segment_is_marked_answer(segment):
                continue
            kind = self._turn_buffer_segment_kind(segment)
            if kind == "answer":
                continue
            if kind not in ("progress", "commentary"):
                continue
            text = str(segment.get("text") or "").strip()
            if not text or text == _TURN_BUFFER_KEEPALIVE_TEXT:
                continue
            if kind == "progress" or _is_hermes_tool_progress_segment(text):
                return text[:_INFORMATIVE_TEXT_MAX_CHARS]
            if not commentary:
                commentary = text
        if commentary:
            return commentary[:_INFORMATIVE_TEXT_MAX_CHARS]
        if self._informative_status_claims_new_message(buf):
            return _KEEPALIVE_ROTATION_STATUS_TEXT
        return _KEEPALIVE_NEUTRAL_STATUS_TEXT

    def _sanitize_informative_stream_text(
        self,
        buf: dict[str, Any],
        turn: dict[str, Any],
        text: str,
        *,
        for_answer: bool,
    ) -> str:
        """Keep answer bodies off post-interval informative updates (#227 / walk095)."""
        posted = str(text or "").strip()
        if not posted or self._is_placeholder_informative_text(posted):
            if posted or not buf.get("keepalive_first_interval_elapsed"):
                return posted
            return self._visible_informative_fallback_text(buf, turn)
        if not buf.get("keepalive_first_interval_elapsed"):
            return posted
        if self._informative_text_is_answer_body_leak(buf, turn, posted):
            return self._visible_informative_fallback_text(buf, turn)
        return posted

    def _informative_segments_pending_display(
        self, buf: dict[str, Any], turn: dict[str, Any]
    ) -> list[dict[str, str]]:
        seq = str(turn.get("seq") or "")
        pending: list[dict[str, str]] = []
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            kind = self._turn_buffer_segment_kind(segment)
            if kind not in ("progress", "commentary"):
                continue
            text = str(segment.get("text") or "").strip()
            if not text:
                continue
            if segment.get("informative_displayed") and not _is_hermes_tool_progress_segment(text):
                continue
            pending.append(segment)
        return pending

    def _turn_has_marked_answer(self, buf: dict[str, Any], turn: dict[str, Any]) -> bool:
        seq = str(turn.get("seq") or "")
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            if _segment_is_marked_answer(segment):
                return True
        return False

    def _split_marked_answer_pending(self, buf: dict[str, Any], turn: dict[str, Any]) -> bool:
        """True when a marked answer will flush as stream final plus plain overflow."""
        if not isinstance(turn, dict):
            return False
        seq = str(turn.get("seq") or "")
        answer_segments: list[dict[str, str]] = []
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            if not _segment_is_marked_answer(segment):
                continue
            if str(segment.get("text") or "").strip():
                answer_segments.append(segment)
        if not answer_segments:
            return False
        return len(self._chunk_turn_segments(answer_segments)) > 1

    def _marked_answer_blocks_informative_keepalive(
        self, buf: dict[str, Any], turn: dict[str, Any]
    ) -> bool:
        """Suppress informative typing once a split marked answer is buffered (#357)."""
        return self._split_marked_answer_pending(buf, turn)

    async def _close_keepalive_before_plain_send(
        self, chat_id: str, buf: dict[str, Any]
    ) -> bool:
        """Close an open informative stream before a plain chunk send. Caller holds the lock."""
        stream_id = str(self._keepalive_state(buf).get("stream_id") or "")
        if not stream_id:
            return True
        self._cancel_turn_buffer_keepalive(buf)
        if self._turn_buffers.get(chat_id) is not buf:
            return False
        return await self._close_turn_buffer_keepalive_locked(chat_id)

    def _defer_turn_buffer_plain_chunk(
        self, chat_id: str, buf: dict[str, Any], turn: dict[str, Any]
    ) -> None:
        record = self._delivery_record(buf, turn)
        if record.get("force_plain"):
            record["plain_attempts"] = int(record.get("plain_attempts") or 0) + 1
        else:
            record["state"] = "DEFERRED"
        buf["retry_turn_key"] = record["turn_key"]
        self._schedule_turn_buffer_retry_if_allowed(chat_id, record["turn_key"])

    def _unmarked_final_merge_active(self, buf: dict[str, Any], turn: dict[str, Any]) -> bool:
        if self._turn_has_marked_answer(buf, turn):
            return False
        seq = str(turn.get("seq") or "")
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            kind = self._turn_buffer_segment_kind(segment)
            if kind == "answer":
                return True
            if kind == "commentary" and segment.get("informative_update"):
                return True
        return False

    def _turn_has_unmarked_informative_commentary(
        self, buf: dict[str, Any], turn: dict[str, Any]
    ) -> bool:
        if self._turn_has_marked_answer(buf, turn):
            return False
        seq = str(turn.get("seq") or "")
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            if self._turn_buffer_segment_kind(segment) == "commentary" and segment.get(
                "informative_update"
            ):
                return True
        return False

    def _segment_reserved_for_unmarked_final(
        self, buf: dict[str, Any], turn: dict[str, Any], segment: dict[str, str]
    ) -> bool:
        if self._turn_has_marked_answer(buf, turn):
            return False
        if self._turn_buffer_segment_kind(segment) != "commentary":
            return False
        if segment.get("defer_to_final_merge"):
            return True
        return bool(segment.get("informative_update"))

    def _undisplayed_informative_segments(
        self, buf: dict[str, Any], turn: dict[str, Any]
    ) -> list[dict[str, str]]:
        if not self._turn_has_marked_answer(buf, turn):
            return []
        return [
            segment
            for segment in self._informative_segments_pending_display(buf, turn)
            if not _is_hermes_tool_progress_segment(str(segment.get("text") or ""))
        ]

    def _text_merged_into_unmarked_final(
        self, buf: dict[str, Any], turn: dict[str, Any], text: str
    ) -> bool:
        if not self._unmarked_final_merge_active(buf, turn):
            return False
        posted = str(text or "").strip()
        if not posted or posted == _TURN_BUFFER_KEEPALIVE_TEXT:
            return False
        seq = str(turn.get("seq") or "")
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            if (
                segment.get("defer_to_final_merge")
                and str(segment.get("text") or "").strip() == posted
            ):
                return True
        segments_copy = copy.deepcopy(list(buf.get("segments") or []))
        kept, _drop_ids = self._partition_turn_flush_segments(
            segments_copy,
            seq,
            chat_id=None,
        )
        merged = "\n\n".join(str(segment.get("text") or "") for segment in kept)
        if posted == merged:
            return False
        return any(str(segment.get("text") or "").strip() == posted for segment in kept)

    def _answer_informative_prefix_segments(
        self, buf: dict[str, Any], turn: dict[str, Any]
    ) -> list[dict[str, str]]:
        if not self._turn_has_marked_answer(buf, turn):
            return []
        seq = str(turn.get("seq") or "")
        pending: list[dict[str, str]] = []
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            if self._turn_buffer_segment_kind(segment) != "commentary":
                continue
            if segment.get("informative_displayed"):
                continue
            text = str(segment.get("text") or "").strip()
            if not text or _is_hermes_tool_progress_segment(text):
                continue
            if _segment_is_intent_preamble(text):
                continue
            pending.append(segment)
        return pending

    @staticmethod
    def _resolve_keepalive_drop_epoch(state: dict[str, Any], buf: dict[str, Any]) -> int:
        raw = state.get("drop_epoch")
        if raw is not None:
            return int(raw)
        buf_epoch = buf.get("keepalive_drop_epoch")
        if buf_epoch is not None:
            return int(buf_epoch)
        return 0

    async def _join_segment_informative_task(self, buf: dict[str, Any]) -> None:
        task = buf.get("segment_informative_task")
        if isinstance(task, asyncio.Task) and not task.done():
            buf.pop("segment_informative_pending", None)
            await asyncio.gather(task, return_exceptions=True)
        buf["segment_informative_task"] = None

    async def _post_undisplayed_segment_locked(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        segment: dict[str, str],
        *,
        during_answer_delivery: bool = False,
    ) -> bool:
        """Post one undisplayed segment. True when a 403 restart is needed."""
        text = str(segment.get("text") or "").strip()
        if not text:
            segment["informative_displayed"] = True
            return False
        before = bool(segment.get("informative_displayed"))
        restart = await self._post_informative_locked(
            chat_id,
            buf,
            allow_restart=True,
            turn_for_text=turn,
            text_override=text,
            during_answer_delivery=during_answer_delivery,
            segment=segment,
        )
        if self._turn_buffers.get(chat_id) is not buf:
            return False
        if segment.get("informative_displayed") and not before:
            return restart
        return restart

    async def _flush_undisplayed_informative_for_turn_locked(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        *,
        during_answer_delivery: bool = False,
    ) -> None:
        """Post every undisplayed segment in order. Caller holds the buffer lock."""
        while self._turn_buffers.get(chat_id) is buf:
            if self._turn_buffer_delivery_blocks_keepalive(buf) and not during_answer_delivery:
                return
            pending = self._undisplayed_informative_segments(buf, turn)
            if not pending:
                return
            segment = pending[0]
            restart = await self._post_undisplayed_segment_locked(
                chat_id,
                buf,
                turn,
                segment,
                during_answer_delivery=during_answer_delivery,
            )
            if self._turn_buffers.get(chat_id) is not buf:
                return
            if restart:
                continue
            if segment.get("informative_displayed"):
                continue
            return

    async def _flush_undisplayed_informative_for_turn(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
    ) -> None:
        async with self._turn_buffer_lock(buf):
            if self._turn_buffers.get(chat_id) is not buf:
                return
            await self._flush_undisplayed_informative_for_turn_locked(chat_id, buf, turn)

    def _informative_text_for_turn(
        self,
        buf: dict[str, Any],
        turn: dict[str, Any] | None,
        *,
        answer_preview: str | None = None,
    ) -> str:
        if not isinstance(turn, dict):
            return _TURN_BUFFER_KEEPALIVE_TEXT
        pending = self._informative_segments_pending_display(buf, turn)
        pending = [
            segment
            for segment in pending
            if not self._segment_reserved_for_unmarked_final(buf, turn, segment)
        ]
        if pending:
            return str(pending[0].get("text") or "").strip()[:_INFORMATIVE_TEXT_MAX_CHARS]
        preview = str(answer_preview or "").strip()
        if preview and self._turn_has_unmarked_informative_commentary(buf, turn):
            preview = ""
        if preview:
            return preview[:_INFORMATIVE_TEXT_MAX_CHARS]
        return self._visible_informative_fallback_text(buf, turn)

    def _rotation_stream_close_text(self, buf: dict[str, Any], turn: dict[str, Any]) -> str:
        """Final body when retiring an informative stream at rotation age (#247)."""
        return self._visible_informative_fallback_text(buf, turn)

    def _marked_answer_preview_for_turn(self, buf: dict[str, Any], turn: dict[str, Any]) -> str:
        seq = str(turn.get("seq") or "")
        parts: list[str] = []
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            kind = self._turn_buffer_segment_kind(segment)
            if not _segment_is_marked_answer(segment) and kind != "answer":
                continue
            text = str(segment.get("text") or "").strip()
            if text:
                parts.append(text)
        return "\n\n".join(parts)

    def _schedule_prompt_keepalive_emit(self, chat_id: str) -> None:
        """Open or refresh the informative stream without waiting for the idle window."""
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict) or self._turn_buffer_delivery_blocks_keepalive(buf):
            return
        if not self._turn_buffer_live_for_keepalive(buf):
            return
        stream = self._keepalive_state(buf)
        if stream.get("stopped") or stream.get("untracked") or buf.get("skip_stream_open"):
            return
        task = buf.get("keepalive_prompt_task")
        if isinstance(task, asyncio.Task) and not task.done():
            return
        started = asyncio.create_task(self._prompt_keepalive_emit(chat_id))
        started.add_done_callback(_consume_turn_buffer_retry_result)
        buf["keepalive_prompt_task"] = started

    async def _prompt_keepalive_emit(self, chat_id: str) -> None:
        try:
            await self._emit_turn_buffer_keepalive(chat_id)
        except asyncio.CancelledError:
            raise
        except RuntimeError as exc:
            if str(exc) == "agent365 outbound operation cancelled":
                logger.debug(
                    "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                    chat_id,
                    "swallowed RuntimeError",
                )
                return
            raise

    def _schedule_informative_segment_refresh(self, chat_id: str) -> None:
        """Push progress/commentary into an open informative stream when possible."""
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict) or self._turn_buffer_delivery_blocks_keepalive(buf):
            return
        stream = self._keepalive_state(buf)
        if stream.get("stopped") or stream.get("untracked"):
            return
        if not str(stream.get("stream_id") or ""):
            self._schedule_prompt_keepalive_emit(chat_id)
            return
        task = buf.get("segment_informative_task")
        if isinstance(task, asyncio.Task) and not task.done():
            buf["segment_informative_pending"] = True
            return
        buf["segment_informative_pending"] = False
        started = asyncio.create_task(self._push_informative_segment_text(chat_id))
        started.add_done_callback(_consume_turn_buffer_retry_result)
        buf["segment_informative_task"] = started

    async def _push_informative_segment_text(self, chat_id: str) -> None:
        try:
            buf = self._turn_buffers.get(chat_id)
            if isinstance(buf, dict) and self._turn_buffer_delivery_blocks_keepalive(buf):
                return
            turn = self._keepalive_turn(buf) if isinstance(buf, dict) else None
            if isinstance(buf, dict) and isinstance(turn, dict):
                async with self._turn_buffer_lock(buf):
                    if self._turn_buffers.get(chat_id) is not buf:
                        return
                    if self._turn_buffer_delivery_blocks_keepalive(buf):
                        return
                    await self._flush_undisplayed_informative_for_turn_locked(chat_id, buf, turn)
            else:
                await self._post_informative_under_lock(chat_id, allow_restart=False)
        except asyncio.CancelledError:
            raise
        except RuntimeError as exc:
            if str(exc) == "agent365 outbound operation cancelled":
                logger.debug(
                    "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                    chat_id,
                    "swallowed RuntimeError",
                )
                return
            raise
        finally:
            buf = self._turn_buffers.get(chat_id)
            if isinstance(buf, dict) and buf.pop("segment_informative_pending", False):
                self._schedule_informative_segment_refresh(chat_id)

    async def _turn_buffer_keepalive(self, chat_id: str) -> None:
        """Keep a long non-personal turn alive without touching ``send``.

        The first post waits out short turns. Each later post stays
        inside the 45s gap. A sequence that would pass the two-minute
        stream cap is closed and replaced. Cancellation is the turn
        ending or the chat being torn down; it must propagate so the
        task does not post after the buffer is gone.
        """
        scheduled_mono: float | None = None
        buf0 = self._turn_buffers.get(chat_id)
        if isinstance(buf0, dict):
            raw = buf0.get("keepalive_scheduled_mono")
            if isinstance(raw, (int, float)):
                scheduled_mono = float(raw)
        try:
            await asyncio.sleep(_TURN_BUFFER_KEEPALIVE_FIRST_SEC)
            elapsed_first: float | None = None
            if scheduled_mono is not None:
                elapsed_first = time.monotonic() - scheduled_mono
            buf_after_sleep = self._turn_buffers.get(chat_id)
            if isinstance(buf_after_sleep, dict):
                buf_after_sleep["keepalive_first_interval_elapsed"] = True
            will_post = False
            if isinstance(buf_after_sleep, dict):
                stream_after = self._keepalive_state(buf_after_sleep)
                will_post = (
                    self._turn_buffer_keepalive_needed(chat_id)
                    and self._turn_buffer_live_for_keepalive(buf_after_sleep)
                    and not self._turn_buffer_delivery_blocks_keepalive(buf_after_sleep)
                    and not stream_after.get("stopped")
                    and not stream_after.get("untracked")
                )
            logger.debug(
                "agent365 turn buffer keep-alive first interval elapsed: "
                "chat_id=%s elapsed_sec=%s will_post=%s",
                chat_id,
                f"{elapsed_first:.3f}" if elapsed_first is not None else "n/a",
                will_post,
            )
            _log_turn_buffer_stage(
                buf_after_sleep if isinstance(buf_after_sleep, dict) else None,
                chat_id,
                "first_interval",
                "agent365 turn buffer keep-alive stage: chat_id=%s stage=first_interval "
                "elapsed_sec=%s will_post=%s",
                chat_id,
                f"{elapsed_first:.3f}" if elapsed_first is not None else "n/a",
                will_post,
            )
            last_sleeper_wait_was_zero = False
            while self._turn_buffer_keepalive_needed(chat_id):
                buf = self._turn_buffers.get(chat_id)
                stream = self._keepalive_state(buf)
                if stream.get("stopped"):
                    logger.debug(
                        "agent365 turn buffer keep-alive exit: chat_id=%s reason=stopped",
                        chat_id,
                    )
                    return
                if stream.get("untracked"):
                    logger.debug(
                        "agent365 turn buffer keep-alive exit: chat_id=%s reason=untracked",
                        chat_id,
                    )
                    return
                await self._emit_turn_buffer_keepalive(chat_id)
                if not self._turn_buffer_keepalive_needed(chat_id):
                    logger.debug(
                        "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                        chat_id,
                        self._turn_buffer_keepalive_skip_reason(chat_id),
                    )
                    return
                buf = self._turn_buffers.get(chat_id)
                if not isinstance(buf, dict):
                    return
                stream = self._keepalive_state(buf)
                wait = _keepalive_sleeper_wait_after_emit(stream)
                interval = _TURN_BUFFER_KEEPALIVE_INTERVAL_SEC
                sleep_sec = wait if wait is not None else interval
                rotation_due_zero = sleep_sec == 0.0
                if rotation_due_zero and last_sleeper_wait_was_zero:
                    sleep_sec = _KEEPALIVE_ROTATION_DUE_RETRY_SLEEP_SEC
                await asyncio.sleep(sleep_sec)
                last_sleeper_wait_was_zero = rotation_due_zero
            logger.debug(
                "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                chat_id,
                self._turn_buffer_keepalive_skip_reason(chat_id),
            )
        except asyncio.CancelledError:
            logger.debug(
                "agent365 turn buffer keep-alive exit: chat_id=%s reason=cancelled",
                chat_id,
            )
            raise
        except RuntimeError as exc:
            if str(exc) == "agent365 outbound operation cancelled":
                logger.debug(
                    "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                    chat_id,
                    "swallowed RuntimeError",
                )
                buf = self._turn_buffers.get(chat_id)
                if isinstance(buf, dict):
                    self._maybe_revive_turn_buffer_keepalive(chat_id, buf)
                return
            logger.warning(
                "agent365 turn buffer keep-alive stopped: chat_id=%s error=%s",
                chat_id,
                exc,
            )

    @staticmethod
    def _turn_buffer_delivery_blocks_keepalive(buf: dict[str, Any]) -> bool:
        return bool(
            buf.get("answer_final_in_progress")
            or buf.get("plain_reply_flush_in_progress")
            or buf.get("plain_overflow_keepalive_block")
        )

    def _plain_flush_retry_still_valid(
        self,
        chat_id: str,
        buf: dict[str, Any],
        segment_ids: tuple[str, ...],
    ) -> bool:
        live = self._turn_buffers.get(chat_id)
        if live is not buf or not buf.get("plain_reply_flush_in_progress"):
            return False
        if not segment_ids:
            return True
        present = {
            str(segment.get("id") or "")
            for segment in buf.get("segments") or []
            if isinstance(segment, dict)
        }
        return all(seg_id in present for seg_id in segment_ids if seg_id)

    @staticmethod
    def _turn_buffer_lock(buf: dict[str, Any]) -> asyncio.Lock:
        lock = buf.get("lock")
        if not isinstance(lock, asyncio.Lock):
            lock = asyncio.Lock()
            buf["lock"] = lock
        return lock

    @staticmethod
    def _keepalive_turn(buf: dict[str, Any]) -> dict[str, Any] | None:
        """The open turn whose inbound the keep-alive posts against.

        A nested follow-up uses its own snapshot. When every turn is
        already closed (the final that precedes the last reply), the
        newest snapshot still names this conversation.
        """
        turns = [turn for turn in (buf.get("turns") or []) if isinstance(turn, dict)]
        for turn in reversed(turns):
            if turn.get("open") and isinstance(turn.get("inbound"), dict):
                return turn
        for turn in reversed(turns):
            if isinstance(turn.get("inbound"), dict):
                return turn
        return None

    async def _post_keepalive_rotation_final_locked(
        self, chat_id: str, buf: dict[str, Any]
    ) -> bool:
        """Close an aging informative stream with real text; no second stream (#247)."""
        turn = self._keepalive_turn(buf)
        if not isinstance(turn, dict):
            return False
        stream = self._keepalive_state(buf)
        stream_id = str(stream.get("stream_id") or "")
        opened = stream.get("opened_mono")
        if not stream_id or not isinstance(opened, (int, float)):
            return False
        close_text = self._rotation_stream_close_text(buf, turn)
        cap_deadline = float(opened) + _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC
        now = time.monotonic()
        record = self._delivery_record(buf, turn)

        def _mark_plain_retired() -> bool:
            stream_state = self._keepalive_state(buf)
            stream_state["stream_id"] = ""
            stream_state["closed_by"] = "keepalive"
            buf["keepalive"] = stream_state
            buf["keepalive_rotated"] = True
            buf["skip_stream_open"] = True
            record["plain_due"] = True
            if record.get("plain_reason") != "retry_exhausted":
                record["plain_reason"] = "rotated"
            self._cancel_turn_buffer_keepalive(buf)
            return True

        if cap_deadline <= now:
            logger.warning(
                "agent365 turn buffer keep-alive rotation skipped past cap: chat_id=%s",
                chat_id,
            )
            return _mark_plain_retired()
        post_result: list[_KeepalivePost] = []
        closed = await self._post_keepalive_final_locked(
            chat_id,
            buf,
            final_text=close_text,
            outbound_deadline=cap_deadline,
            post_result=post_result,
        )
        if not closed:
            if post_result and _rotation_close_failure_plain_retire(post_result[0]):
                logger.warning(
                    "agent365 turn buffer keep-alive rotation close failed; "
                    "plain-retiring stream: chat_id=%s status=%s",
                    chat_id,
                    post_result[0].status,
                )
                return _mark_plain_retired()
            return False
        buf["keepalive_rotated"] = True
        buf["skip_stream_open"] = True
        record["plain_due"] = True
        if record.get("plain_reason") != "retry_exhausted":
            record["plain_reason"] = "rotated"
        self._cancel_turn_buffer_keepalive(buf)
        return True

    async def _emit_turn_buffer_keepalive(self, chat_id: str) -> None:
        """Post the next informative update, rotating the stream if it is old.

        The pacing sleep between a closing final and the next start, and
        between a 403 and the one replacement start, is outside the buffer
        lock, so a reply that became ready during that gap is not held
        behind it. The POST itself runs under the lock so it cannot
        interleave with the merged reply.
        """
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            logger.debug(
                "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                chat_id,
                "needed=false (depth 0 or buffer gone)",
            )
            return
        if buf.get("keepalive_rotated"):
            return
        rotated = False
        rotation_due_no_informative = False
        async with self._turn_buffer_lock(buf):
            if self._turn_buffers.get(chat_id) is not buf:
                logger.debug(
                    "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                    chat_id,
                    "needed=false (depth 0 or buffer gone)",
                )
                return
            if self._turn_buffer_delivery_blocks_keepalive(buf):
                logger.debug(
                    "agent365 turn buffer keep-alive skip emit: "
                    "chat_id=%s reason=delivery_in_progress",
                    chat_id,
                )
                return
            turn = self._keepalive_turn(buf)
            if isinstance(turn, dict) and self._marked_answer_blocks_informative_keepalive(
                buf, turn
            ):
                logger.debug(
                    "agent365 turn buffer keep-alive skip emit: "
                    "chat_id=%s reason=split_marked_answer_buffered",
                    chat_id,
                )
                return
            if not self._turn_buffer_keepalive_needed(chat_id):
                logger.debug(
                    "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                    chat_id,
                    self._turn_buffer_keepalive_skip_reason(chat_id),
                )
                return
            stream = self._keepalive_state(buf)
            if stream.get("stopped") or stream.get("untracked"):
                # An id-less opening cannot be continued. A new informative
                # start would be a second stream on this chat, and a bare
                # typing activity is accepted and then swallows the reply
                # that follows (#154). The turn stays quiet until the
                # two-minute cap, which is when the service finishes the
                # stream this process cannot name.
                reason = "stopped" if stream.get("stopped") else "untracked"
                logger.debug(
                    "agent365 turn buffer keep-alive exit: chat_id=%s reason=%s",
                    chat_id,
                    reason,
                )
                return
            stream_id = str(stream.get("stream_id") or "")
            opened = stream.get("opened_mono")
            # ``time.monotonic()`` can be below the age we subtract in
            # tests on a freshly booted runner, so the stamp may be
            # negative. Zero is a real stamp; a missing key is not.
            if stream_id and isinstance(opened, (int, float)):
                age = time.monotonic() - float(opened)
                if _keepalive_rotation_due(age):
                    rotation_due_no_informative = True
                    rotated = await self._post_keepalive_rotation_final_locked(chat_id, buf)
        if rotated:
            return
        if rotation_due_no_informative:
            return
        restart = await self._post_informative_under_lock(chat_id, allow_restart=True)
        if not restart:
            return
        if _STREAMING_MIN_GAP_SEC > 0:
            await asyncio.sleep(_STREAMING_MIN_GAP_SEC)
        await self._post_informative_under_lock(chat_id, allow_restart=False)

    async def _post_informative_under_lock(self, chat_id: str, *, allow_restart: bool) -> bool:
        """POST one informative update. True when the caller should restart.

        The restart itself is the caller's job, after the pacing gap and
        outside this lock.
        """
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return False
        async with self._turn_buffer_lock(buf):
            if self._turn_buffers.get(chat_id) is not buf:
                return False
            if not self._turn_buffer_keepalive_needed(chat_id):
                return False
            return await self._post_informative_locked(chat_id, buf, allow_restart=allow_restart)

    async def _close_turn_buffer_keepalive_locked(self, chat_id: str) -> bool:
        """Close an open informative sequence. Caller holds the buffer lock.

        Returns True when no stream is left that would swallow the reply.
        A transport failure is retried once under this same lock. The id
        stays until a final is accepted or the service says the stream is
        already finished, and the merged reply is not posted until then.
        """
        if not self._keepalive_blocks_reply(self._keepalive_state(self._turn_buffers.get(chat_id))):
            self._clear_expired_untracked(chat_id)
            return True
        closed = await self._post_keepalive_final_locked(chat_id, buf=None)
        if closed:
            return True
        if self._disconnecting:
            return False
        return await self._post_keepalive_final_locked(chat_id, buf=None)

    def _clear_expired_untracked(self, chat_id: str) -> None:
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return
        stream = self._keepalive_state(buf)
        if stream.get("untracked") and not self._keepalive_blocks_reply(stream):
            buf["keepalive"] = {}
            buf["skip_stream_open"] = True
            return
        stream_id = str(stream.get("stream_id") or "")
        if stream_id and _keepalive_stream_age_sec(stream) >= _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC:
            logger.warning(
                "agent365 turn buffer keep-alive stream cap expired: chat_id=%s stream_id=%s",
                chat_id,
                stream_id,
            )
            stream["stream_id"] = ""
            if not stream.get("closed_by"):
                stream["closed_by"] = "turn:other"
            buf["keepalive"] = stream
            buf["skip_stream_open"] = True

    async def _post_informative_locked(
        self,
        chat_id: str,
        buf: dict[str, Any],
        *,
        allow_restart: bool,
        for_answer: bool = False,
        turn_for_text: dict[str, Any] | None = None,
        text_override: str | None = None,
        during_answer_delivery: bool = False,
        segment: dict[str, str] | None = None,
    ) -> bool:
        """Return True when a 403 should be followed by one new sequence."""
        if self._turn_buffers.get(chat_id) is not buf:
            return False
        if (
            not for_answer
            and self._turn_buffer_delivery_blocks_keepalive(buf)
            and not during_answer_delivery
        ):
            return False
        turn = turn_for_text if isinstance(turn_for_text, dict) else self._keepalive_turn(buf)
        if (
            not for_answer
            and isinstance(turn, dict)
            and self._marked_answer_blocks_informative_keepalive(buf, turn)
        ):
            return False
        if not for_answer and not self._turn_buffer_keepalive_needed(chat_id):
            return False
        if not for_answer and not self._turn_buffer_live_for_keepalive(buf):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: chat_id=%s reason=turn ended",
                chat_id,
            )
            return False
        stream = self._keepalive_state(buf)
        if stream.get("stopped") or stream.get("untracked"):
            return False
        stream_id = str(stream.get("stream_id") or "")
        if not stream_id and buf.get("skip_stream_open"):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: chat_id=%s reason=skip_stream_open",
                chat_id,
            )
            return False
        epoch_before = 0
        stream_id_before = ""
        if not for_answer and stream_id:
            epoch_before = self._answer_delivered_epoch(buf)
            stream_id_before = stream_id
            await self._sleep_turn_buffer_stream_gap_locked(chat_id, buf)
            if self._turn_buffers.get(chat_id) is not buf:
                return False
            if self._informative_stream_gap_raced(
                buf,
                epoch_before=epoch_before,
                stream_id_before=stream_id_before,
            ):
                return False
            stream = self._keepalive_state(buf)
            stream_id = str(stream.get("stream_id") or "")
        if (
            not for_answer
            and self._turn_buffer_delivery_blocks_keepalive(buf)
            and not during_answer_delivery
        ):
            return False
        turn = turn_for_text if isinstance(turn_for_text, dict) else self._keepalive_turn(buf)
        if turn is None:
            logger.debug(
                "agent365 turn buffer keep-alive exit: chat_id=%s reason=_keepalive_turn None",
                chat_id,
            )
            return False
        sequence = 1 if not stream_id else int(stream.get("sequence") or 0) + 1
        answer_preview = self._marked_answer_preview_for_turn(buf, turn) if for_answer else None
        informative_text = (
            str(text_override).strip()
            if text_override is not None
            else self._informative_text_for_turn(buf, turn, answer_preview=answer_preview)
        )
        informative_text = self._sanitize_informative_stream_text(
            buf, turn, informative_text, for_answer=for_answer
        )
        if not str(informative_text or "").strip():
            informative_text = self._visible_informative_fallback_text(buf, turn)
        if not for_answer and self._text_merged_into_unmarked_final(buf, turn, informative_text):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: chat_id=%s "
                "reason=text merged into unmarked final",
                chat_id,
            )
            return False
        if (
            not for_answer
            and not stream_id
            and self._is_placeholder_informative_text(informative_text)
            and not self._placeholder_informative_opener_allowed(buf)
        ):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: chat_id=%s "
                "reason=deferred placeholder opener",
                chat_id,
            )
            return False
        if segment is not None and segment.get("informative_post_inflight"):
            return False
        if segment is not None:
            segment["informative_post_inflight"] = True
        try:
            result = await self._post_keepalive_activity(
                chat_id,
                turn,
                stream_id=stream_id,
                sequence=sequence,
                final=False,
                text=informative_text,
            )
        finally:
            if segment is not None:
                segment.pop("informative_post_inflight", None)
        if result.untracked and not stream_id:
            self._remember_keepalive(
                chat_id,
                buf,
                {"untracked": True, "opened_mono": time.monotonic()},
            )
            logger.warning(
                "agent365 turn buffer keep-alive opened without an id; "
                "not starting another: chat_id=%s",
                chat_id,
            )
            return False
        status = result.status
        new_id = result.stream_id
        if status is not None and 200 <= status < 300 and new_id and not stream_id:
            inbound_snap = turn.get("inbound")
            opened_state = {
                "stream_id": new_id,
                "sequence": 1,
                "opened_mono": time.monotonic(),
                "drop_epoch": self._resolve_keepalive_drop_epoch({}, buf),
            }
            if isinstance(inbound_snap, dict):
                opened_state["inbound"] = inbound_snap
            target = self._adopt_opened_keepalive_stream(
                chat_id,
                buf,
                opened_state,
                posted_text=informative_text,
                turn_for_text=turn,
            )
            if target is None:
                self._remember_bot_reply(new_id, conversation_id=str(chat_id))
                return False
            self._touch_keepalive_emit(chat_id, target)
            self._remember_bot_reply(new_id, conversation_id=str(chat_id))
            self._mark_informative_displayed_segments(buf, turn, informative_text)
            logger.info(
                "agent365 turn buffer keep-alive started: chat_id=%s stream_id=%s",
                chat_id,
                new_id,
            )
            return False
        if status is not None and 200 <= status < 300 and stream_id:
            stream["sequence"] = sequence
            self._remember_keepalive(chat_id, buf, stream)
            self._touch_keepalive_emit(chat_id, buf)
            self._mark_informative_displayed_segments(buf, turn, informative_text)
            logger.info(
                "agent365 turn buffer keep-alive: chat_id=%s stream_id=%s sequence=%s",
                chat_id,
                stream_id,
                sequence,
            )
            return False
        if status == 403 and stream_id and _keepalive_user_cancelled(result.detail):
            self._remember_keepalive(chat_id, buf, {"stopped": True})
            logger.info(
                "agent365 turn buffer keep-alive stopped by the user: chat_id=%s",
                chat_id,
            )
            return False
        if status == 403 and stream_id and allow_restart:
            opened_mono = stream.get("opened_mono")
            stream_age = (
                time.monotonic() - float(opened_mono)
                if isinstance(opened_mono, (int, float))
                else 0.0
            )
            if (
                _answer_final_terminal_403(result.detail)
                and "exceeded streaming time" in result.detail.casefold()
                and stream_age >= _keepalive_rotation_age_sec()
            ):
                logger.warning(
                    "agent365 turn buffer keep-alive stream expired; "
                    "retiring without a new sequence: chat_id=%s status=%s",
                    chat_id,
                    status,
                )
                stream_state = self._keepalive_state(buf)
                stream_state["stream_id"] = ""
                stream_state["closed_by"] = "keepalive"
                buf["keepalive"] = stream_state
                buf["keepalive_rotated"] = True
                buf["skip_stream_open"] = True
                record = self._delivery_record(buf, turn)
                record["plain_due"] = True
                if record.get("plain_reason") != "retry_exhausted":
                    record["plain_reason"] = "rotated"
                self._cancel_turn_buffer_keepalive(buf)
                return False
            logger.warning(
                "agent365 turn buffer keep-alive rejected; opening a new "
                "sequence: chat_id=%s status=%s",
                chat_id,
                status,
            )
            self._remember_keepalive(chat_id, buf, {})
            if _STREAMING_MIN_GAP_SEC > 0:
                await self._sleep_turn_buffer_locked(chat_id, buf, _STREAMING_MIN_GAP_SEC)
            if self._turn_buffers.get(chat_id) is not buf:
                return False
            return await self._post_informative_locked(
                chat_id,
                buf,
                allow_restart=False,
                turn_for_text=turn,
                text_override=text_override if text_override is not None else informative_text,
                during_answer_delivery=during_answer_delivery,
                segment=segment,
            )
        logger.warning(
            "agent365 turn buffer keep-alive failed: chat_id=%s status=%s",
            chat_id,
            status,
        )
        if (
            not stream_id
            and not result.untracked
            and for_answer
            and status is not None
            and not (200 <= status < 300 and new_id)
        ):
            failed = dict(self._keepalive_state(buf))
            failed["open_failed"] = True
            self._remember_keepalive(chat_id, buf, failed)
        return False

    async def _post_keepalive_final_locked(
        self,
        chat_id: str,
        buf: dict[str, Any] | None,
        *,
        for_answer_delivery: bool = False,
        final_text: str | None = None,
        outbound_deadline: float | None = None,
        post_result: list[_KeepalivePost] | None = None,
    ) -> bool:
        """POST ``streamType=final``. True only when the stream is closed.

        The id is removed after a 2xx final, or a 403 whose body says the
        stream already finished or was cancelled. A skipped or failed
        final leaves the id in place.
        """
        live = self._turn_buffers.get(chat_id)
        if buf is None:
            buf = live if isinstance(live, dict) else None
        if not isinstance(buf, dict) or live is not buf:
            return False
        if not for_answer_delivery and self._turn_buffer_delivery_blocks_keepalive(buf):
            return False
        stream = self._keepalive_state(buf)
        if stream.get("stopped"):
            return True
        if stream.get("untracked"):
            return not self._keepalive_blocks_reply(stream)
        stream_id = str(stream.get("stream_id") or "")
        if not stream_id:
            return True
        turn = self._keepalive_turn(buf)
        if turn is None:
            logger.debug(
                "agent365 turn buffer keep-alive exit: chat_id=%s reason=_keepalive_turn None",
                chat_id,
            )
            return False
        result = await self._post_keepalive_activity(
            chat_id,
            turn,
            stream_id=stream_id,
            sequence=0,
            final=True,
            text=final_text,
            outbound_deadline=outbound_deadline,
        )
        if post_result is not None:
            post_result.append(result)
        if self._turn_buffers.get(chat_id) is not buf:
            self._remember_keepalive(chat_id, buf, stream)
            return False
        if _keepalive_final_closed(result):
            stream = self._keepalive_state(buf)
            stream["closed_by"] = "keepalive"
            stream["stream_id"] = ""
            buf["keepalive"] = stream
            self._touch_keepalive_emit(chat_id, buf)
            logger.info(
                "agent365 turn buffer keep-alive final: chat_id=%s stream_id=%s",
                chat_id,
                stream_id,
            )
            return True
        logger.warning(
            "agent365 turn buffer keep-alive final failed: chat_id=%s stream_id=%s status=%s",
            chat_id,
            stream_id,
            result.status,
        )
        return False

    def _touch_keepalive_emit(self, chat_id: str, buf: dict[str, Any]) -> None:
        stream = self._keepalive_state(buf)
        if not stream:
            return
        stream["last_emit_mono"] = time.monotonic()
        self._remember_keepalive(chat_id, buf, stream)

    @staticmethod
    def _keepalive_visible_post_snapshot(activity: dict[str, Any]) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "text": str(activity.get("text") or ""),
            "entities": copy.deepcopy(activity.get("entities") or []),
            "channelData": (
                copy.deepcopy(activity.get("channelData"))
                if activity.get("channelData") is not None
                else None
            ),
        }
        attachments = activity.get("attachments")
        if attachments:
            snapshot["attachments"] = copy.deepcopy(attachments)
        return snapshot

    @staticmethod
    def _keepalive_final_activity_from_visible_post(
        last_visible: dict[str, Any],
        *,
        stream_id: str,
        inbound: dict[str, Any],
        conv: dict[str, Any],
    ) -> dict[str, Any]:
        entities = copy.deepcopy(last_visible.get("entities") or [])
        for entity in entities:
            if entity.get("type") == "streaminfo":
                entity["streamType"] = "final"
                entity.pop("streamSequence", None)
                if stream_id:
                    entity["streamId"] = stream_id
        activity: dict[str, Any] = {
            "type": "message",
            "text": str(last_visible.get("text") or ""),
            "from": inbound.get("recipient") or {},
            "recipient": inbound.get("from") or {},
            "conversation": conv,
            "entities": entities,
        }
        channel_data = last_visible.get("channelData")
        if channel_data is not None:
            activity["channelData"] = copy.deepcopy(channel_data)
        attachments = last_visible.get("attachments")
        if attachments:
            activity["attachments"] = copy.deepcopy(attachments)
        return activity

    @staticmethod
    def _keepalive_ensure_message_chrome(
        activity: dict[str, Any], bridge: Any, *, feedback_enabled: bool
    ) -> None:
        ai_type = bridge.AI_GENERATED_CONTENT_ENTITY.get("type")
        entities = activity.setdefault("entities", [])
        if not any(entity.get("type") == ai_type for entity in entities):
            entities.append(dict(bridge.AI_GENERATED_CONTENT_ENTITY))
        if feedback_enabled:
            activity["channelData"] = dict(bridge.FEEDBACK_LOOP_CHANNEL_DATA)

    def _keepalive_use_message_chrome(
        self,
        buf: dict[str, Any] | None,
        turn: dict[str, Any],
        *,
        final: bool,
        message_chrome: bool,
        body_text: str,
    ) -> bool:
        if message_chrome:
            return True
        if final or not isinstance(buf, dict):
            return False
        preview = self._marked_answer_preview_for_turn(buf, turn).strip()
        return bool(preview and body_text.strip() == preview)

    def _record_keepalive_visible_post(self, chat_id: str, activity: dict[str, Any]) -> None:
        if not str(activity.get("text") or "").strip():
            return
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return
        stream = self._keepalive_state(buf)
        stream["last_visible_post"] = self._keepalive_visible_post_snapshot(activity)
        self._remember_keepalive(chat_id, buf, stream)

    def _keepalive_stream_outbound_deadline(
        self,
        chat_id: str,
        *,
        shared_deadline: float | None = None,
    ) -> float:
        """Absolute monotonic deadline for keep-alive POST retries.

        Uses the post-ack 25s adapter budget. Answer-final delivery passes
        ``shared_deadline`` (stream soft cap at loop start) so outer 429
        retries do not reset the budget and no POST starts after the cap.
        """
        from hermes_a365.outbound_retry import OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC

        now = time.monotonic()
        deadline = now + OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC
        if shared_deadline is not None:
            deadline = min(deadline, shared_deadline)
        return deadline

    async def _post_keepalive_activity(
        self,
        chat_id: str,
        turn: dict[str, Any],
        *,
        stream_id: str,
        sequence: int,
        final: bool,
        for_teardown: bool = False,
        text: str | None = None,
        message_chrome: bool = False,
        outbound_deadline: float | None = None,
    ) -> _KeepalivePost:
        """POST one informative update or a stream final.

        The id is taken from any 2xx body that carries one, not only 201.
        An opening ``ReadTimeout`` or ``WriteTimeout`` from ``client.post``
        is ``untracked``: the service may already have created the stream.
        ``ConnectTimeout`` and ``PoolTimeout`` are not. ``for_teardown``
        still posts while the chat is retiring, so uninstall can close a
        stream that already returned an id. Informative text defaults to
        the keep-alive phrase. Answer finals pass the merged body and may
        request AI-label and feedback chrome on the final only.
        """
        empty = _KeepalivePost(None, "", "", False)
        if final and not stream_id:
            return empty
        raw_final = text if text is not None else _TURN_BUFFER_KEEPALIVE_TEXT
        capped_final = final and text is not None and len(text) <= self.MAX_MESSAGE_LENGTH
        body_text = raw_final if capped_final else raw_final.strip()
        buf = self._turn_buffers.get(chat_id)
        placeholder = Agent365Adapter._is_placeholder_informative_text(body_text)
        if (
            not final
            and stream_id
            and isinstance(buf, dict)
            and buf.get("keepalive_first_interval_elapsed")
            and placeholder
        ):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: chat_id=%s "
                "reason=placeholder on open stream",
                chat_id,
            )
            return empty
        if (
            not final
            and isinstance(buf, dict)
            and buf.get("keepalive_first_interval_elapsed")
            and (not body_text or placeholder)
        ):
            body_text = self._visible_informative_fallback_text(buf, turn).strip()
        if not body_text:
            logger.debug(
                "agent365 turn buffer keep-alive skip post: chat_id=%s reason=empty text",
                chat_id,
            )
            return empty
        if (
            not final
            and not stream_id
            and Agent365Adapter._is_placeholder_informative_text(body_text)
        ):
            allowed = Agent365Adapter._placeholder_informative_opener_allowed(buf)
            if isinstance(buf, dict) and not allowed:
                logger.debug(
                    "agent365 turn buffer keep-alive skip post: chat_id=%s "
                    "reason=deferred placeholder opener",
                    chat_id,
                )
                return empty
        if _is_hermes_tool_progress_segment(body_text):
            body_text = _plain_tool_progress_summary(body_text)
        if capped_final:
            if (
                not message_chrome
                and text is not None
                and _is_hermes_tool_progress_segment(text)
            ):
                payload_text = body_text
            else:
                payload_text = text
        elif final and text is not None:
            payload_text = body_text[: self.MAX_MESSAGE_LENGTH]
        else:
            payload_text = body_text[:_INFORMATIVE_TEXT_MAX_CHARS]
        inbound = turn.get("inbound")
        if not isinstance(inbound, dict):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: chat_id=%s reason=_keepalive_turn None",
                chat_id,
            )
            return empty
        retiring = self._disconnecting or str(chat_id) in self._retiring_chats
        if self._http_client is None or self._bridge_cfg is None:
            logger.debug(
                "agent365 turn buffer keep-alive skip post: "
                "chat_id=%s reason=http client or bridge config missing",
                chat_id,
            )
            return empty
        if retiring and not for_teardown:
            logger.debug(
                "agent365 turn buffer keep-alive skip post: "
                "chat_id=%s reason=retiring and not teardown",
                chat_id,
            )
            return empty
        raw_conv = inbound.get("conversation")
        conv = raw_conv if isinstance(raw_conv, dict) else {}
        service_url = str(inbound.get("serviceUrl") or "").rstrip("/")
        conv_id = conv.get("id")
        if not service_url or not conv_id:
            logger.debug(
                "agent365 turn buffer keep-alive skip post: "
                "chat_id=%s reason=missing serviceUrl or conversation id",
                chat_id,
            )
            return empty
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if not for_teardown and (
            not self._lifecycle_is_current(generation, client)
            or not self._chat_lifecycle_is_current(chat_id, chat_generation)
        ):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: "
                "chat_id=%s reason=lifecycle not current",
                chat_id,
            )
            return empty
        use_chrome = self._keepalive_use_message_chrome(
            buf if isinstance(buf, dict) else None,
            turn,
            final=final,
            message_chrome=message_chrome,
            body_text=body_text,
        )
        stream_state = self._keepalive_state(buf) if isinstance(buf, dict) else {}
        last_visible = (
            stream_state.get("last_visible_post") if isinstance(stream_state, dict) else None
        )
        bridge = _import_bridge()
        if (
            final
            and isinstance(last_visible, dict)
            and str(last_visible.get("text") or "") == payload_text
        ):
            activity = self._keepalive_final_activity_from_visible_post(
                last_visible,
                stream_id=stream_id,
                inbound=inbound,
                conv=conv if isinstance(conv, dict) else {},
            )
            if use_chrome or message_chrome:
                self._keepalive_ensure_message_chrome(
                    activity,
                    bridge,
                    feedback_enabled=self._feedback_enabled,
                )
        else:
            entity: dict[str, Any] = {
                "type": "streaminfo",
                "streamType": "final" if final else "informative",
            }
            if stream_id:
                entity["streamId"] = stream_id
            if not final:
                entity["streamSequence"] = sequence
            activity = {
                "type": "message" if final else "typing",
                "text": payload_text,
                "from": inbound.get("recipient") or {},
                "recipient": inbound.get("from") or {},
                "conversation": conv,
                "entities": [entity],
            }
            if use_chrome:
                activity["entities"].append(dict(bridge.AI_GENERATED_CONTENT_ENTITY))
                if self._feedback_enabled:
                    activity["channelData"] = dict(bridge.FEEDBACK_LOOP_CHANNEL_DATA)
        validated = turn.get("validated_path")
        path = validated if isinstance(validated, str) else None
        url = _conversations_activities_url(service_url, conv_id)
        opening = not final and not stream_id
        # A timeout while minting the token is before this activity POST.
        # Only the POST itself can have created a stream.
        token: str | None = None
        mint_path = path if path is not None else self._validated_path_for_inbound(inbound)
        # Retry mint timeouts only when a stream id is already held; an
        # opener mint failure is retried by the deferred flush retry.
        buf_for_log = self._turn_buffers.get(chat_id)
        logger.debug(
            "agent365 turn buffer keep-alive post: chat_id=%s stage=before_acquire_reply_token "
            "opening=%s final=%s stream_id=%s",
            chat_id,
            opening,
            final,
            stream_id or "(none)",
        )
        _log_turn_buffer_stage(
            buf_for_log if isinstance(buf_for_log, dict) else None,
            chat_id,
            "before_acquire_reply_token",
            "agent365 turn buffer keep-alive stage: chat_id=%s stage=before_acquire_reply_token "
            "opening=%s final=%s stream_id=%s",
            chat_id,
            opening,
            final,
            stream_id or "(none)",
        )
        for mint_attempt in range(2 if stream_id else 1):
            try:
                token, _minted = await self._await_outbound(
                    chat_id,
                    bridge.acquire_reply_token(
                        client=client,
                        cfg=self._bridge_cfg,
                        activity=inbound,
                        fmi_cache=self._fmi_cache,
                        user_cache=self._user_cache,
                        bf_cache=self._bf_token_cache,
                        validated_path=mint_path,
                    ),
                )
                break
            except asyncio.CancelledError:
                raise
            except RuntimeError as exc:
                if str(exc) == "agent365 outbound operation cancelled":
                    raise
                if mint_attempt == 0 and self._keepalive_timeout_after_send(exc):
                    _log_turn_buffer_stage(
                        buf_for_log if isinstance(buf_for_log, dict) else None,
                        chat_id,
                        "mint_timeout",
                        "agent365 turn buffer keep-alive stage: chat_id=%s stage=mint_timeout "
                        "opening=%s final=%s error=%s",
                        chat_id,
                        opening,
                        final,
                        exc,
                        level=logging.WARNING,
                    )
                    continue
                return self._keepalive_post_exception(
                    chat_id, exc, opening=opening, during_mint=True
                )
            except Exception as exc:
                if mint_attempt == 0 and self._keepalive_timeout_after_send(exc):
                    _log_turn_buffer_stage(
                        buf_for_log if isinstance(buf_for_log, dict) else None,
                        chat_id,
                        "mint_timeout",
                        "agent365 turn buffer keep-alive stage: chat_id=%s stage=mint_timeout "
                        "opening=%s final=%s error=%s",
                        chat_id,
                        opening,
                        final,
                        exc,
                        level=logging.WARNING,
                    )
                    continue
                return self._keepalive_post_exception(
                    chat_id, exc, opening=opening, during_mint=True
                )
        if token is None:
            _log_turn_buffer_stage(
                buf_for_log if isinstance(buf_for_log, dict) else None,
                chat_id,
                "mint_failed",
                "agent365 turn buffer keep-alive stage: chat_id=%s stage=mint_failed "
                "opening=%s final=%s",
                chat_id,
                opening,
                final,
                level=logging.WARNING,
            )
            return empty
        if not for_teardown and (
            not self._lifecycle_is_current(generation, client)
            or not self._chat_lifecycle_is_current(chat_id, chat_generation)
        ):
            logger.debug(
                "agent365 turn buffer keep-alive skip post: "
                "chat_id=%s reason=stale lifecycle after mint",
                chat_id,
            )
            return empty
        logger.debug(
            "agent365 turn buffer keep-alive post: chat_id=%s stage=before_activity_post "
            "opening=%s final=%s",
            chat_id,
            opening,
            final,
        )
        _log_turn_buffer_stage(
            buf_for_log if isinstance(buf_for_log, dict) else None,
            chat_id,
            "before_activity_post",
            "agent365 turn buffer keep-alive stage: chat_id=%s stage=before_activity_post "
            "opening=%s final=%s",
            chat_id,
            opening,
            final,
        )
        from hermes_a365.outbound_retry import (
            OUTBOUND_DEFAULT_MAX_ATTEMPTS,
            OutboundBudgetExhausted,
            request_with_outbound_retry,
        )

        async def _post_once(timeout_sec: float) -> Any:
            return await client.post(
                url,
                json=activity,
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout_sec,
            )

        eff_deadline = self._keepalive_stream_outbound_deadline(
            chat_id,
            shared_deadline=outbound_deadline,
        )
        try:
            resp = await self._await_outbound(
                chat_id,
                request_with_outbound_retry(
                    _post_once,
                    call_site="adapter._post_keepalive_activity",
                    max_attempts=OUTBOUND_DEFAULT_MAX_ATTEMPTS,
                    allow_transient_5xx=False,
                    deadline=eff_deadline,
                ),
            )
        except asyncio.CancelledError:
            raise
        except OutboundBudgetExhausted:
            resp = None
        except RuntimeError as exc:
            if str(exc) == "agent365 outbound operation cancelled":
                raise
            return self._keepalive_post_exception(chat_id, exc, opening=opening)
        except Exception as exc:
            return self._keepalive_post_exception(chat_id, exc, opening=opening)
        if resp is None:
            return _KeepalivePost(
                None,
                "",
                "",
                False,
                False,
                0.0,
                False,
                False,
                True,
            )
        status_after = getattr(resp, "status_code", None)
        logger.debug(
            "agent365 turn buffer keep-alive post: chat_id=%s stage=after_activity_post "
            "status=%s opening=%s final=%s",
            chat_id,
            status_after,
            opening,
            final,
        )
        _log_turn_buffer_stage(
            buf_for_log if isinstance(buf_for_log, dict) else None,
            chat_id,
            "after_activity_post",
            "agent365 turn buffer keep-alive stage: chat_id=%s stage=after_activity_post "
            "status=%s opening=%s final=%s",
            chat_id,
            status_after,
            opening,
            final,
        )
        # A lifecycle change after the response must not drop an id the
        # service already issued. The caller stores it, including when
        # this buffer object is no longer the live one.
        status = getattr(resp, "status_code", None)
        if not isinstance(status, int):
            return empty
        new_id = ""
        if 200 <= status < 300:
            try:
                body = resp.json() if callable(getattr(resp, "json", None)) else None
            except Exception:
                body = None
            if isinstance(body, dict):
                new_id = str(body.get("id") or "")
            self._record_keepalive_visible_post(chat_id, activity)
        detail = self._extract_error_message(resp) if status == 403 else ""
        untracked = not final and not stream_id and 200 <= status < 300 and not new_id
        retry_after_sec = (
            _parse_retry_after_seconds(resp) if status in _ANSWER_FINAL_RETRY_STATUSES else 0.0
        )
        return _KeepalivePost(status, new_id, detail, untracked, False, retry_after_sec)

    @staticmethod
    def _turn_delivery_key(turn: dict[str, Any]) -> str:
        from hermes_a365.plugin.turn_buffer_answer_delivery import turn_delivery_key

        return turn_delivery_key(turn)

    def _delivery_record(self, buf: dict[str, Any], turn: dict[str, Any]) -> dict[str, Any]:
        from hermes_a365.plugin.turn_buffer_answer_delivery import (
            get_delivery_record,
            refresh_segment_ids,
        )

        record = get_delivery_record(buf, turn)
        refresh_segment_ids(record, buf)
        return record

    @staticmethod
    def _purge_turn_delivery_records(buf: dict[str, Any]) -> None:
        from hermes_a365.plugin.turn_buffer_answer_delivery import purge_done_records

        purge_done_records(buf)

    @staticmethod
    def _buffer_has_kept_answer_segments(buf: dict[str, Any]) -> bool:
        segments = buf.get("segments") or []
        turns: dict[str, list[dict[str, Any]]] = {}
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            turn_seq = str(segment.get("turn") or "")
            turns.setdefault(turn_seq, []).append(segment)
        for turn_segments in turns.values():
            last_progress_idx = _last_tool_progress_index(turn_segments)
            for index, segment in enumerate(turn_segments):
                if not _segment_is_answer_like_for_rotation(segment):
                    continue
                if last_progress_idx is None or index > last_progress_idx:
                    return True
        return False

    def _keepalive_stream(self, buf: dict[str, Any]) -> dict[str, Any]:
        stream = self._keepalive_state(buf)
        stream.setdefault("closed_by", "")
        return stream

    def _answer_uncertain_for_turn(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        record: dict[str, Any],
        *,
        stream_id: str,
        context: str,
        chunk_segment_ids: list[str],
    ) -> tuple[str, str | None]:
        stream = self._keepalive_stream(buf)
        logger.warning(
            "agent365 turn buffer answer delivery uncertain: chat_id=%s "
            "stream_id=%s context=%s; not plain-posting a duplicate",
            chat_id,
            stream_id,
            context,
        )
        record["state"] = "DONE"
        record["plain_due"] = False
        record["plain_reason"] = ""
        record["answer_final_settled"] = True
        if not stream.get("closed_by"):
            stream["closed_by"] = f"turn:{record['turn_key']}"
        stream["stream_id"] = ""
        buf["keepalive"] = stream
        self._bump_answer_delivered_epoch(buf)
        self._remove_turn_segments(buf, chunk_segment_ids)
        self._purge_turn_delivery_records(buf)
        self._release_copilot_member_added_for_turn(chat_id, turn)
        return ("uncertain", None)

    def _apply_user_cancel(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        record: dict[str, Any],
        *,
        chunk_segment_ids: list[str],
    ) -> tuple[str, str | None]:
        stream = self._keepalive_stream(buf)
        stream_id = str(stream.get("stream_id") or "")
        if record.get("may_have_landed"):
            return self._answer_uncertain_for_turn(
                chat_id,
                buf,
                turn,
                record,
                stream_id=stream_id,
                context="user cancelled",
                chunk_segment_ids=chunk_segment_ids,
            )
        if record.get("had_landed"):
            if record.get("answer_final_settled"):
                stream["stream_id"] = ""
                if not stream.get("closed_by"):
                    stream["closed_by"] = "turn:other"
                buf["keepalive"] = stream
                logger.warning(
                    "agent365 turn buffer answer plain fallback: chat_id=%s reason=user cancelled",
                    chat_id,
                )
                return ("fallback", "user cancelled")
            record["state"] = "DONE"
            record["answer_final_settled"] = True
            self._remove_turn_segments(buf, chunk_segment_ids)
            self._purge_turn_delivery_records(buf)
            self._bump_answer_delivered_epoch(buf)
            self._release_copilot_member_added_for_turn(chat_id, turn)
            return ("delivered", None)
        stream["stream_id"] = ""
        if not stream.get("closed_by"):
            stream["closed_by"] = "turn:other"
        buf["keepalive"] = stream
        logger.warning(
            "agent365 turn buffer answer plain fallback: chat_id=%s reason=user cancelled",
            chat_id,
        )
        return ("fallback", "user cancelled")

    def _answer_deliver_pre_post(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        record: dict[str, Any],
        *,
        chunk_segment_ids: list[str],
    ) -> tuple[str, str | None] | None:
        from hermes_a365.plugin.turn_buffer_answer_delivery import (
            closed_by_turn_key,
        )

        stream = self._keepalive_stream(buf)
        stream_id = str(stream.get("stream_id") or "")
        closed_by = str(stream.get("closed_by") or "")
        turn_key = str(record.get("turn_key") or "")

        if record.get("force_plain_exhausted"):
            return ("retry", None)
        if buf.get("keepalive_rotated") or (
            record.get("plain_due") and not record.get("force_plain")
        ):
            if stream_id:
                return None
            reason = str(
                record.get("plain_reason")
                or ("rotated" if buf.get("keepalive_rotated") else "unknown")
            )
            log = logger.info if reason in {"age_budget", "rotated"} else logger.warning
            log(
                "agent365 turn buffer answer plain fallback: chat_id=%s reason=%s",
                chat_id,
                reason,
            )
            return ("fallback", reason)
        if record.get("plain_due"):
            if record.get("may_have_landed"):
                return self._answer_uncertain_for_turn(
                    chat_id,
                    buf,
                    turn,
                    record,
                    stream_id=stream_id,
                    context="forced plain after stream retries",
                    chunk_segment_ids=chunk_segment_ids,
                )
            if stream_id and (
                stream_id == record.get("bound_stream_id") or closed_by == f"turn:{turn_key}"
            ):
                stream["stream_id"] = ""
            buf["keepalive"] = stream
            reason = str(record.get("plain_reason") or "retry_exhausted")
            logger.warning(
                "agent365 turn buffer answer plain fallback: chat_id=%s reason=%s",
                chat_id,
                reason,
            )
            return ("fallback", reason)
        if stream.get("stopped"):
            return self._apply_user_cancel(
                chat_id, buf, turn, record, chunk_segment_ids=chunk_segment_ids
            )
        other_key = closed_by_turn_key(closed_by)
        if other_key and other_key != turn_key:
            stream["stream_id"] = ""
            buf["keepalive"] = stream
            logger.warning(
                "agent365 turn buffer answer plain fallback: chat_id=%s "
                "status=403 reason=stream already closed",
                chat_id,
            )
            return ("fallback", "stream already closed")
        if closed_by == "turn:other":
            stream["stream_id"] = ""
            buf["keepalive"] = stream
            if record.get("may_have_landed"):
                return self._answer_uncertain_for_turn(
                    chat_id,
                    buf,
                    turn,
                    record,
                    stream_id=stream_id,
                    context="unknown stream closer",
                    chunk_segment_ids=chunk_segment_ids,
                )
            logger.warning(
                "agent365 turn buffer answer plain fallback: chat_id=%s "
                "status=403 reason=stream already closed",
                chat_id,
            )
            return ("fallback", "stream already closed")
        if stream.get("untracked") and self._keepalive_blocks_reply(stream):
            return ("blocked", None)
        if not stream_id and (stream.get("open_failed") or buf.get("skip_stream_open")):
            buf.pop("skip_stream_open", None)
            logger.warning(
                "agent365 turn buffer answer plain fallback: chat_id=%s reason=open rejected",
                chat_id,
            )
            return ("fallback", "open rejected")
        if not stream_id and turn.get("copilot_first_contact"):
            # Claim a late marker exactly as stream delivery would, so plain
            # delivery releases it for this turn rather than pacing the next.
            self._copilot_needs_min_stream_age_before_final(chat_id, turn)
            turn["copilot_member_added_decided"] = True
            logger.info(
                "agent365 turn buffer answer plain fallback: chat_id=%s reason=first contact",
                chat_id,
            )
            return ("fallback", "first contact")
        return None

    async def _post_answer_final(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        record: dict[str, Any],
        *,
        stream_id: str,
        content: str,
        count_attempt: bool,
        outbound_deadline: float | None = None,
    ) -> _KeepalivePost:
        if count_attempt:
            record["answer_final_attempts"] = int(record.get("answer_final_attempts") or 0) + 1
            record["state"] = "POSTING"
            record["bound_stream_id"] = stream_id
        return await self._post_keepalive_activity(
            chat_id,
            turn,
            stream_id=stream_id,
            sequence=0,
            final=True,
            text=content,
            message_chrome=True,
            outbound_deadline=outbound_deadline,
        )

    async def _maybe_route_plain_turn_answer(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        record: dict[str, Any],
        *,
        chunk_segment_ids: list[str],
    ) -> tuple[str, str | None] | None:
        """Close an open informative stream and plain-post when rotation or age requires it."""
        stream = self._keepalive_stream(buf)
        stream_id = str(stream.get("stream_id") or "")
        age = _keepalive_stream_age_sec(stream) if stream_id else 0.0
        plain = bool(record.get("plain_due") or buf.get("keepalive_rotated"))
        if not plain and stream_id and age > _TURN_BUFFER_KEEPALIVE_STREAM_MAX_AGE_SEC:
            if record.get("may_have_landed"):
                return self._answer_uncertain_for_turn(
                    chat_id,
                    buf,
                    turn,
                    record,
                    stream_id=stream_id,
                    context="stream outbound budget exhausted",
                    chunk_segment_ids=chunk_segment_ids,
                )
            plain = True
            record["plain_due"] = True
            record["plain_reason"] = "age_budget"
        if not plain:
            return None
        if stream_id:
            await self._sleep_turn_buffer_stream_gap_locked(chat_id, buf)
            if self._turn_buffers.get(chat_id) is not buf:
                return ("retry", None)
            stream = self._keepalive_stream(buf)
            stream_id = str(stream.get("stream_id") or "")
            if not stream_id:
                reason = str(
                    record.get("plain_reason")
                    or ("rotated" if buf.get("keepalive_rotated") else "unknown")
                )
                log = logger.info if reason in {"age_budget", "rotated"} else logger.warning
                log(
                    "agent365 turn buffer answer plain fallback: chat_id=%s reason=%s",
                    chat_id,
                    reason,
                )
                return ("fallback", reason)
            close_text = self._rotation_stream_close_text(buf, turn)
            opened = stream.get("opened_mono")
            if isinstance(opened, (int, float)):
                cap_deadline = float(opened) + _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC
                if cap_deadline <= time.monotonic():
                    stream["stream_id"] = ""
                    stream["closed_by"] = "keepalive"
                    buf["keepalive"] = stream
                else:
                    closed = await self._post_keepalive_final_locked(
                        chat_id,
                        buf,
                        for_answer_delivery=True,
                        final_text=close_text,
                        outbound_deadline=cap_deadline,
                    )
                    if not closed:
                        record["plain_due"] = True
                        if record.get("plain_reason") != "retry_exhausted":
                            record["plain_reason"] = "rotated"
                        return ("retry", None)
            else:
                stream["stream_id"] = ""
                buf["keepalive"] = stream
        reason = str(
            record.get("plain_reason") or ("rotated" if buf.get("keepalive_rotated") else "unknown")
        )
        log = logger.info if reason in {"age_budget", "rotated"} else logger.warning
        log(
            "agent365 turn buffer answer plain fallback: chat_id=%s reason=%s",
            chat_id,
            reason,
        )
        return ("fallback", reason)

    def _finish_delivered(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        record: dict[str, Any],
        *,
        stream_id: str,
        content: str,
        activity_id: str | None,
        chunk_segment_ids: list[str],
        prefix_carry: str = "",
        log_suffix: str = "",
    ) -> tuple[str, str | None]:
        if prefix_carry:
            buf["answer_prefix_carry"] = prefix_carry
            self._prepend_answer_prefix_carry_to_following_segment(
                buf, turn, chunk_segment_ids, prefix_carry
            )
        stream = self._keepalive_stream(buf)
        stream["closed_by"] = f"turn:{record['turn_key']}"
        stream["stream_id"] = ""
        buf["keepalive"] = stream
        self._bump_answer_delivered_epoch(buf)
        self._touch_keepalive_emit(chat_id, buf)
        if activity_id:
            self._remember_bot_reply(activity_id, conversation_id=str(chat_id))
        record["state"] = "DONE"
        record["answer_final_settled"] = True
        self._remove_turn_segments(buf, chunk_segment_ids)
        self._purge_turn_delivery_records(buf)
        msg = (
            f"agent365 turn buffer answer final: chat_id={chat_id} "
            f"stream_id={stream_id} chars={len(content)}"
        )
        if log_suffix:
            msg += f" ({log_suffix})"
        routing = record.get("routing_summary")
        if isinstance(routing, dict):
            self._log_turn_buffer_routing_summary(
                chat_id,
                buf,
                turn,
                drop_ids=list(routing.get("drop_ids") or []),
                final_chars=int(routing.get("final_chars") or len(content)),
            )
            record.pop("routing_summary", None)
        self._clear_copilot_post_member_added(chat_id, turn)
        logger.info(msg)
        return ("delivered", activity_id)

    async def _deliver_turn_answer_locked(
        self,
        chat_id: str,
        turn: dict[str, Any],
        content: str,
        chunk_segment_ids: list[str],
    ) -> tuple[str, str | None]:
        from hermes_a365.plugin.turn_buffer_answer_delivery import (
            landing_bits,
            set_had_landed,
            set_may_have_landed,
            user_cancel_phrase,
        )

        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return ("retry", None)
        self._clear_expired_untracked(chat_id)
        buf = self._turn_buffers.get(chat_id)
        if not isinstance(buf, dict):
            return ("retry", None)
        record = self._delivery_record(buf, turn)
        record["answer_final_attempts"] = 0
        record["not_sent_probes_left"] = 1
        record["may_have_landed_probes_left"] = 1

        early = self._answer_deliver_pre_post(
            chat_id,
            buf,
            turn,
            record,
            chunk_segment_ids=chunk_segment_ids,
        )
        if early is not None:
            return early

        buf["answer_final_in_progress"] = True
        self._cancel_segment_informative_task(buf)
        await self._flush_undisplayed_informative_for_turn_locked(
            chat_id, buf, turn, during_answer_delivery=True
        )
        if self._turn_buffers.get(chat_id) is not buf:
            return ("retry", None)
        pending_informative = [
            str(segment.get("text") or "").strip()
            for segment in self._answer_informative_prefix_segments(buf, turn)
        ]
        prefix_carry = ""
        if pending_informative:
            prefix = "\n\n".join(pending_informative)
            if str(content or "").strip():
                content, prefix_carry = self._prefixed_body_head_and_carry(prefix, content)
            else:
                content = prefix

        plain_route = await self._maybe_route_plain_turn_answer(
            chat_id,
            buf,
            turn,
            record,
            chunk_segment_ids=chunk_segment_ids,
        )
        if plain_route is not None:
            return plain_route

        stream = self._keepalive_stream(buf)
        stream_id = str(stream.get("stream_id") or "")
        if not stream_id:
            opener_text = self._informative_text_for_turn(
                buf,
                turn,
                answer_preview=self._marked_answer_preview_for_turn(buf, turn),
            )
            skip_opener = False
            seq = str(turn.get("seq") or "")
            posted = opener_text.strip()
            if posted:
                for segment in buf.get("segments") or []:
                    if str(segment.get("turn") or "") != seq:
                        continue
                    if (
                        segment.get("defer_to_final_merge")
                        and str(segment.get("text") or "").strip() == posted
                    ):
                        skip_opener = True
                        break
            if not skip_opener:
                await self._post_informative_locked(
                    chat_id,
                    buf,
                    allow_restart=False,
                    for_answer=True,
                    turn_for_text=turn,
                    during_answer_delivery=True,
                )
            if self._turn_buffers.get(chat_id) is not buf:
                return ("retry", None)
            stream = self._keepalive_stream(buf)
            if stream.get("untracked"):
                return ("blocked", None)
            stream_id = str(stream.get("stream_id") or "")
            if not stream_id:
                logger.warning(
                    "agent365 turn buffer answer plain fallback: chat_id=%s reason=open rejected",
                    chat_id,
                )
                return ("fallback", "open rejected")
            early = self._answer_deliver_pre_post(
                chat_id,
                buf,
                turn,
                record,
                chunk_segment_ids=chunk_segment_ids,
            )
            if early is not None:
                return early
            stream_id = str(stream.get("stream_id") or "")

        try:
            await self._sleep_turn_buffer_stream_gap_locked(chat_id, buf)
            buf = self._turn_buffers.get(chat_id)
            if not isinstance(buf, dict):
                return ("retry", None)
            await self._ensure_copilot_min_stream_age_before_final_locked(chat_id, buf, turn)
            buf = self._turn_buffers.get(chat_id)
            if not isinstance(buf, dict):
                return ("retry", None)
            record = self._delivery_record(buf, turn)
            stream = self._keepalive_stream(buf)
            stream_id = str(stream.get("stream_id") or "")
            early = self._answer_deliver_pre_post(
                chat_id,
                buf,
                turn,
                record,
                chunk_segment_ids=chunk_segment_ids,
            )
            if early is not None:
                return early
            if not stream_id:
                if stream.get("untracked") and self._keepalive_blocks_reply(stream):
                    return ("blocked", None)
                return ("retry", None)

            answer_outbound_deadline = time.monotonic() + _answer_final_cap_remaining_sec(stream)
            result = await self._post_answer_final(
                chat_id,
                buf,
                turn,
                record,
                stream_id=stream_id,
                content=content,
                count_attempt=True,
                outbound_deadline=answer_outbound_deadline,
            )
            while self._turn_buffers.get(chat_id) is buf:
                classified = _classify_answer_final_post(result)
                if classified == _ANSWER_FINAL_NOT_SENT:
                    if result.budget_exhausted_before_send:
                        if record.get("may_have_landed"):
                            return self._answer_uncertain_for_turn(
                                chat_id,
                                buf,
                                turn,
                                record,
                                stream_id=stream_id,
                                context="stream outbound budget exhausted",
                                chunk_segment_ids=chunk_segment_ids,
                            )
                        stream = self._keepalive_stream(buf)
                        if not stream.get("closed_by"):
                            stream["closed_by"] = f"turn:{record['turn_key']}"
                        stream["stream_id"] = ""
                        buf["keepalive"] = stream
                        logger.warning(
                            "agent365 turn buffer answer plain fallback: chat_id=%s "
                            "reason=stream outbound budget exhausted",
                            chat_id,
                        )
                        return ("fallback", "stream outbound budget exhausted")
                    if result.status is None and int(record.get("not_sent_probes_left") or 0) > 0:
                        record["not_sent_probes_left"] = int(record["not_sent_probes_left"]) - 1
                        result = await self._post_answer_final(
                            chat_id,
                            buf,
                            turn,
                            record,
                            stream_id=stream_id,
                            content=content,
                            count_attempt=False,
                            outbound_deadline=answer_outbound_deadline,
                        )
                        continue
                    record["state"] = "DEFERRED"
                    return ("retry", None)
                if classified == _ANSWER_FINAL_MAY_HAVE_LANDED:
                    set_may_have_landed(record)
                    if result.timeout_after_send:
                        return self._finish_delivered(
                            chat_id,
                            buf,
                            turn,
                            record,
                            stream_id=stream_id,
                            content=content,
                            activity_id=None,
                            chunk_segment_ids=chunk_segment_ids,
                            prefix_carry=prefix_carry,
                            log_suffix="timeout",
                        )
                    if int(record.get("may_have_landed_probes_left") or 0) > 0:
                        record["may_have_landed_probes_left"] = (
                            int(record["may_have_landed_probes_left"]) - 1
                        )
                        record["state"] = "MAY_HAVE_LANDED"
                        result = await self._post_answer_final(
                            chat_id,
                            buf,
                            turn,
                            record,
                            stream_id=stream_id,
                            content=content,
                            count_attempt=False,
                            outbound_deadline=answer_outbound_deadline,
                        )
                        continue
                    record["state"] = "DEFERRED"
                    return ("retry", None)
                if classified == _ANSWER_FINAL_DELIVERED:
                    set_had_landed(record)
                    self._touch_keepalive_emit(chat_id, buf)
                    activity_id = result.stream_id or stream_id
                    return self._finish_delivered(
                        chat_id,
                        buf,
                        turn,
                        record,
                        stream_id=stream_id,
                        content=content,
                        activity_id=activity_id or None,
                        chunk_segment_ids=chunk_segment_ids,
                        prefix_carry=prefix_carry,
                    )
                if classified == _ANSWER_FINAL_ALREADY_COMPLETED:
                    if landing_bits(record):
                        return self._finish_delivered(
                            chat_id,
                            buf,
                            turn,
                            record,
                            stream_id=stream_id,
                            content=content,
                            activity_id=None,
                            chunk_segment_ids=chunk_segment_ids,
                            prefix_carry=prefix_carry,
                            log_suffix="already completed",
                        )
                    stream = self._keepalive_stream(buf)
                    stream["stream_id"] = ""
                    if not stream.get("closed_by"):
                        stream["closed_by"] = "turn:other"
                    buf["keepalive"] = stream
                    logger.warning(
                        "agent365 turn buffer answer plain fallback: chat_id=%s "
                        "status=403 reason=stream already closed",
                        chat_id,
                    )
                    return ("fallback", "stream already closed")
                if classified == _ANSWER_FINAL_REJECTED_TERMINAL:
                    if record.get("may_have_landed"):
                        return self._answer_uncertain_for_turn(
                            chat_id,
                            buf,
                            turn,
                            record,
                            stream_id=stream_id,
                            context="terminal stream response",
                            chunk_segment_ids=chunk_segment_ids,
                        )
                    stream = self._keepalive_stream(buf)
                    stream["stream_id"] = ""
                    if not stream.get("closed_by"):
                        stream["closed_by"] = "turn:other"
                    buf["keepalive"] = stream
                    reason = (
                        "user cancelled"
                        if user_cancel_phrase(result.detail)
                        else "stream already closed"
                    )
                    logger.warning(
                        "agent365 turn buffer answer plain fallback: chat_id=%s "
                        "status=%s reason=%s",
                        chat_id,
                        result.status,
                        reason,
                    )
                    return ("fallback", reason)
                if classified == _ANSWER_FINAL_DEFER:
                    record["state"] = "DEFERRED"
                    return ("retry", None)
                if classified == _ANSWER_FINAL_RETRYABLE:
                    attempts = int(record.get("answer_final_attempts") or 0)
                    cap_left = _answer_final_cap_remaining_sec(stream)
                    delay = result.retry_after_sec
                    if delay <= 0.0:
                        delay = min(
                            2.0**attempts,
                            _ANSWER_FINAL_RETRY_AFTER_CAP_SEC,
                        )
                    delay = _cap_answer_final_retry_delay(stream, delay)
                    if attempts < _ANSWER_FINAL_MAX_ATTEMPTS and cap_left > 0.0 and delay > 0.0:
                        await self._sleep_turn_buffer_locked(chat_id, buf, delay)
                        if self._turn_buffers.get(chat_id) is not buf:
                            return ("retry", None)
                        stream = self._keepalive_stream(buf)
                        stream_id = str(stream.get("stream_id") or "")
                        if not stream_id:
                            return ("retry", None)
                        result = await self._post_answer_final(
                            chat_id,
                            buf,
                            turn,
                            record,
                            stream_id=stream_id,
                            content=content,
                            count_attempt=True,
                            outbound_deadline=answer_outbound_deadline,
                        )
                        continue
                    if record.get("may_have_landed"):
                        return self._answer_uncertain_for_turn(
                            chat_id,
                            buf,
                            turn,
                            record,
                            stream_id=stream_id,
                            context="stream retry exhausted",
                            chunk_segment_ids=chunk_segment_ids,
                        )
                    stream = self._keepalive_stream(buf)
                    stream["stream_id"] = ""
                    buf["keepalive"] = stream
                    reason = str(record.get("plain_reason") or "retry_exhausted")
                    logger.warning(
                        "agent365 turn buffer answer plain fallback: chat_id=%s "
                        "status=%s reason=%s",
                        chat_id,
                        result.status,
                        reason,
                    )
                    return ("fallback", reason)
                record["state"] = "DEFERRED"
                return ("retry", None)
            return ("retry", None)
        finally:
            buf = self._turn_buffers.get(chat_id)
            if isinstance(buf, dict):
                buf.pop("answer_final_in_progress", None)

    def _note_copilot_member_added_pending(
        self,
        conv_id: str | None,
        activity: dict[str, Any],
        validated_path: str | None,
    ) -> None:
        """Remember Copilot Chat member-added so the next turn can pace the final (#217)."""
        if not conv_id or validated_path != "B":
            return
        activity_type = str(activity.get("type") or "")
        if activity_type not in ("conversationUpdate", "installationUpdate"):
            return
        conv = activity.get("conversation")
        if not isinstance(conv, dict):
            return
        if str(conv.get("conversationType") or "").lower() != "groupchat":
            return
        self._copilot_member_added_pending[str(conv_id)] = time.monotonic()

    @staticmethod
    def _is_copilot_turn_buffer_turn(turn: dict[str, Any]) -> bool:
        if str(turn.get("validated_path") or "") != "B":
            return False
        inbound = turn.get("inbound")
        inbound = inbound if isinstance(inbound, dict) else {}
        conv = inbound.get("conversation")
        conv = conv if isinstance(conv, dict) else {}
        return str(conv.get("conversationType") or "").lower() == "groupchat"

    def _turn_buffer_turn_duration_sec(self, turn: dict[str, Any]) -> float:
        started = turn.get("started_mono")
        if not isinstance(started, (int, float)):
            return float("inf")
        return time.monotonic() - float(started)

    def _expire_stale_copilot_member_added_pending(self, chat_id: str) -> None:
        noted = self._copilot_member_added_pending.get(str(chat_id))
        if noted is None:
            return
        if time.monotonic() - float(noted) > _COPILOT_MEMBER_ADDED_PENDING_TTL_SEC:
            self._copilot_member_added_pending.pop(str(chat_id), None)
            self._copilot_member_added_claims.pop(str(chat_id), None)

    def _apply_copilot_member_added_to_turn(self, chat_id: str, turn: dict[str, Any]) -> None:
        self._expire_stale_copilot_member_added_pending(chat_id)
        noted = self._copilot_member_added_pending.get(str(chat_id))
        if noted is None:
            return
        started = turn.get("started_mono")
        if isinstance(started, (int, float)) and float(noted) > float(started):
            return
        self._remember_copilot_post_member_added(chat_id, turn)

    def _remember_copilot_post_member_added(self, chat_id: str, turn: dict[str, Any]) -> None:
        owner = self._copilot_member_added_claims.setdefault(str(chat_id), turn)
        if owner is not turn:
            return
        turn["copilot_post_member_added"] = True
        pending = self._copilot_member_added_pending.get(str(chat_id))
        if pending is not None:
            turn["copilot_member_added_consumed_mono"] = float(pending)

    def _release_copilot_member_added_for_turn(
        self, chat_id: str, turn: dict[str, Any] | None
    ) -> None:
        if not isinstance(turn, dict):
            return
        owner = self._copilot_member_added_claims.get(str(chat_id))
        if owner is not None and owner is not turn:
            return
        self._copilot_member_added_claims.pop(str(chat_id), None)
        had_flag = bool(turn.get("copilot_post_member_added"))
        consumed = turn.pop("copilot_member_added_consumed_mono", None)
        turn.pop("copilot_post_member_added", None)
        noted = self._copilot_member_added_pending.get(str(chat_id))
        if noted is None:
            return
        started = turn.get("started_mono")
        if had_flag:
            if consumed is not None:
                if float(noted) == float(consumed):
                    self._copilot_member_added_pending.pop(str(chat_id), None)
            elif isinstance(started, (int, float)) and float(noted) <= float(started):
                self._copilot_member_added_pending.pop(str(chat_id), None)
            return
        if isinstance(started, (int, float)) and float(noted) <= float(started):
            self._copilot_member_added_pending.pop(str(chat_id), None)

    @staticmethod
    def _answer_delivered_epoch(buf: dict[str, Any]) -> int:
        return int(buf.get("answer_delivered_epoch") or 0)

    @staticmethod
    def _bump_answer_delivered_epoch(buf: dict[str, Any]) -> None:
        buf["answer_delivered_epoch"] = int(buf.get("answer_delivered_epoch") or 0) + 1

    @staticmethod
    def _informative_stream_gap_raced(
        buf: dict[str, Any],
        *,
        epoch_before: int,
        stream_id_before: str,
    ) -> bool:
        """True when an answer final landed while an informative gap sleep was in flight."""
        if Agent365Adapter._answer_delivered_epoch(buf) != epoch_before:
            return True
        if stream_id_before:
            stream_id_now = str(Agent365Adapter._keepalive_state(buf).get("stream_id") or "")
            if stream_id_now != stream_id_before:
                return True
        return False

    def _copilot_needs_min_stream_age_before_final(
        self, chat_id: str, turn: dict[str, Any]
    ) -> bool:
        if not self._is_copilot_turn_buffer_turn(turn):
            return False
        self._apply_copilot_member_added_to_turn(chat_id, turn)
        if (
            not turn.get("copilot_post_member_added")
            and str(chat_id) in self._copilot_member_added_pending
            and not turn.get("copilot_member_added_decided")
        ):
            self._remember_copilot_post_member_added(chat_id, turn)
        if turn.get("copilot_post_member_added"):
            return True
        return (
            self._turn_buffer_turn_duration_sec(turn) <= self._copilot_short_turn_max_duration_sec
        )

    async def _ensure_copilot_min_stream_age_before_final_locked(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
    ) -> None:
        """Hold the final until the Copilot informative stream meets minimum age (#217)."""
        if not self._copilot_needs_min_stream_age_before_final(chat_id, turn):
            turn["copilot_member_added_decided"] = True
            return
        if turn.get("copilot_post_member_added"):
            min_age = self._copilot_first_turn_min_stream_age_before_final_sec
            if not math.isfinite(min_age) or min_age < 0:
                min_age = _COPILOT_FIRST_TURN_STREAM_TIMING_DEFAULT_SEC
        else:
            min_age = self._copilot_min_stream_age_before_final_sec
            if not math.isfinite(min_age) or min_age < 0:
                min_age = _COPILOT_STREAM_TIMING_DEFAULT_SEC
        min_age = min(min_age, _COPILOT_STREAM_TIMING_MAX_SEC)
        if min_age <= 0:
            turn["copilot_member_added_decided"] = True
            return
        recheck_member_added = not turn.get("copilot_post_member_added")
        while self._turn_buffers.get(chat_id) is buf:
            stream = self._keepalive_stream(buf)
            if not str(stream.get("stream_id") or ""):
                turn["copilot_member_added_decided"] = True
                return
            age = _keepalive_stream_age_sec(stream)
            if age >= min_age:
                turn["copilot_member_added_decided"] = True
                return
            # Keep a marker received during this age wait scoped to this turn.
            self._copilot_member_added_claims.setdefault(str(chat_id), turn)
            await self._sleep_turn_buffer_locked(chat_id, buf, min_age - age)
            if self._turn_buffers.get(chat_id) is not buf:
                return
            if recheck_member_added:
                # A lifecycle marker may arrive while the ordinary age wait
                # releases the lock. Apply it to this final once, using the
                # same accepted opener to measure the remaining first-turn age.
                recheck_member_added = False
                self._copilot_needs_min_stream_age_before_final(chat_id, turn)
                if turn.get("copilot_post_member_added"):
                    min_age = self._copilot_first_turn_min_stream_age_before_final_sec
                    if not math.isfinite(min_age) or min_age < 0:
                        min_age = _COPILOT_FIRST_TURN_STREAM_TIMING_DEFAULT_SEC
                    min_age = min(min_age, _COPILOT_STREAM_TIMING_MAX_SEC)
        turn["copilot_member_added_decided"] = True

    def _clear_copilot_post_member_added(self, chat_id: str, turn: dict[str, Any]) -> None:
        self._release_copilot_member_added_for_turn(chat_id, turn)

    async def _sleep_turn_buffer_stream_gap_locked(self, chat_id: str, buf: dict[str, Any]) -> None:
        """Pace informative→final pairs without blocking the keep-alive task."""
        stream = self._keepalive_state(buf)
        last = float(stream.get("last_emit_mono") or 0.0)
        if last <= 0.0:
            return
        gap = _STREAMING_MIN_GAP_SEC - (time.monotonic() - last)
        if gap <= 0.0:
            return
        lock = self._turn_buffer_lock(buf)
        if not lock.locked():
            await asyncio.sleep(gap)
            return
        lock.release()
        try:
            await asyncio.sleep(gap)
        finally:
            await lock.acquire()

    async def _sleep_turn_buffer_locked(
        self, chat_id: str, buf: dict[str, Any], delay: float
    ) -> None:
        """Sleep without blocking other keep-alive work on this buffer."""
        if delay <= 0:
            return
        lock = self._turn_buffer_lock(buf)
        if not lock.locked():
            await asyncio.sleep(delay)
            return
        lock.release()
        try:
            await asyncio.sleep(delay)
        finally:
            await lock.acquire()

    @staticmethod
    def _keepalive_timeout_after_send(exc: BaseException) -> bool:
        """True for an httpx timeout that can mean the POST already left.

        ``ReadTimeout`` and ``WriteTimeout`` are the types ``send_reply``
        treats as "after the request was sent". ``ConnectTimeout`` and
        ``PoolTimeout`` happen before that and must not mark a stream open.
        """
        import httpx

        return isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout))

    def _keepalive_post_exception(
        self,
        chat_id: str,
        exc: BaseException,
        *,
        opening: bool,
        during_mint: bool = False,
    ) -> _KeepalivePost:
        message = str(exc)
        timeout_after_send = not during_mint and self._keepalive_timeout_after_send(exc)
        untracked = opening and timeout_after_send
        logger.warning(
            "agent365 turn buffer keep-alive POST failed: chat_id=%s error=%s",
            chat_id,
            exc,
        )
        import httpx

        connect_before_send = not during_mint and isinstance(
            exc,
            (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError),
        )
        return _KeepalivePost(
            None,
            "",
            message,
            untracked,
            timeout_after_send,
            0.0,
            connect_before_send,
            during_mint,
        )

    async def _deferred_turn_buffer_retry(self, chat_id: str) -> None:
        try:
            buf = self._turn_buffers.get(chat_id)
            delay = _TURN_BUFFER_RETRY_DELAY_SEC
            if isinstance(buf, dict):
                turn_key = str(buf.get("retry_turn_key") or "")
                record = self._delivery_record_for_key(buf, turn_key)
                if isinstance(record, dict) and record.get("force_plain"):
                    plain_attempts = int(record.get("plain_attempts") or 0)
                    delay = min(
                        2.0**plain_attempts * _TURN_BUFFER_RETRY_DELAY_SEC,
                        5.0,
                    )
            await asyncio.sleep(delay)
            buf = self._turn_buffers.get(chat_id)
            if buf is None or self._disconnecting:
                return
            await self._wait_out_untracked_keepalive(buf)
            buf = self._turn_buffers.get(chat_id)
            if buf is None or self._disconnecting:
                return
            if not self._turn_buffer_retry_pending(buf):
                return
            await self._flush_turn_buffer(chat_id)
        except asyncio.CancelledError:
            raise

    async def on_processing_complete(self, event: Any, outcome: Any = None) -> None:
        """Post the turn that just finished, then flush any earlier failure.

        The merged post runs on the session task, after Hermes has
        cancelled that turn's stream consumer, so it is not the in-flight
        ``send()`` that used to die as ``outbound operation cancelled``.
        A nested complete closes only the follow-up. The outer turn's
        segments and ``turnbuf:`` ids stay until the outer complete, so
        the outer stream can still edit them. Each post uses the inbound
        snapshotted when that turn started. Any coalesced buffer still
        open is flushed afterwards.
        """
        chat_id = self._chat_id_from_processing_event(event)
        try:
            if chat_id:
                self._close_innermost_turn(chat_id)
                await self._flush_turn_buffer(chat_id)
                await self._flush_pending_coalesced_replies(chat_id)
                # #161: the stream consumer's finalize edit runs on a task
                # Hermes cancels at turn end. A short reply often still has
                # the pacing gap left, so streamType=final never lands and
                # Teams keeps the Stop button. Close it on this session task.
                # A nested follow-up complete runs before that cancel, so it
                # must not close the outer 1:1 stream. Non-personal chats are
                # not in ``_active_stream_by_chat``.
                outer_personal_ended = self._release_personal_processing(chat_id)
                try:
                    if outer_personal_ended:
                        await self._finalize_open_personal_stream(chat_id)
                        # #185: Hermes' typing task outlives this hook; drop
                        # suppression only after turn-end finalize.
                        self._clear_personal_typing_suppression(chat_id)
                except asyncio.CancelledError:
                    self._clear_personal_typing_suppression(chat_id)
                    raise
        finally:
            if chat_id:
                buf = self._turn_buffers.get(chat_id)
                if isinstance(buf, dict):
                    self._log_turn_buffer_keepalive_at_turn_end(chat_id, buf)
                    if int(buf.get("depth") or 0) == 0:
                        buf["processing_active"] = False
                self._reset_stream_overflow_limit_for_task()
        parent = getattr(super(), "on_processing_complete", None)
        if callable(parent):
            await parent(event, outcome)

    def _append_turn_buffer_content(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: Any | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Append one logical reply body, splitting across segments when needed."""
        text = _strip_streaming_cursor(content)
        limit = self.MAX_MESSAGE_LENGTH
        if len(text) <= limit:
            return self._append_turn_buffer_segment(
                chat_id, content, reply_to=reply_to, metadata=metadata
            )
        if (metadata or {}).get("expect_edits"):
            return self._append_turn_buffer_segment(
                chat_id,
                content,
                reply_to=reply_to,
                metadata=metadata,
                allow_oversized=True,
            )
        pieces = self._split_text_for_message_limit(text, limit)
        buf = self._turn_buffers.get(chat_id)
        if buf is not None:
            turn = self._turn_for_send(buf, reply_to)
            if turn is not None:
                turn_seq = str(turn.get("seq") or "")
                own = [
                    segment
                    for segment in buf["segments"]
                    if str(segment.get("turn") or "") == turn_seq
                ]
                if len(own) >= len(pieces) and [s["text"] for s in own[-len(pieces) :]] == pieces:
                    return SendResult(success=True, message_id=own[-1]["id"])
        last: SendResult | None = None
        for index, piece in enumerate(pieces):
            if metadata is None:
                piece_metadata = None
            elif index == 0:
                piece_metadata = dict(metadata)
            else:
                piece_metadata = {
                    key: metadata[key]
                    for key in ("notify", "expect_edits")
                    if metadata.get(key)
                } or None
            last = self._append_turn_buffer_segment(
                chat_id,
                piece,
                reply_to=reply_to,
                metadata=piece_metadata,
                allow_tail_dedup=False,
            )
            if not last.success:
                return last
        assert last is not None
        return last

    def _append_turn_buffer_segment(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: Any | None = None,
        metadata: dict[str, Any] | None = None,
        allow_oversized: bool = False,
        allow_tail_dedup: bool = True,
    ) -> SendResult:
        """Append one local segment onto the turn it belongs to. No network."""
        buf = self._turn_buffers.get(chat_id)
        if buf is None:
            return SendResult(
                success=False,
                error=f"agent365 send: no turn buffer for chat_id={chat_id!r}",
            )
        turn = self._turn_for_send(buf, reply_to)
        if turn is None:
            return SendResult(
                success=False,
                error=f"agent365 send: no turn buffer for chat_id={chat_id!r}",
            )
        text = _strip_streaming_cursor(content)
        if len(text) > self.MAX_MESSAGE_LENGTH and not allow_oversized:
            return SendResult(
                success=False,
                error=(
                    "agent365 send: turn buffer segment exceeds "
                    f"{self.MAX_MESSAGE_LENGTH} characters"
                ),
            )
        segments: list[dict[str, str]] = buf["segments"]
        self._delivery_record(buf, turn)
        turn_seq = str(turn.get("seq") or "")
        own = [segment for segment in segments if str(segment.get("turn") or "") == turn_seq]
        if allow_tail_dedup and own and own[-1]["text"] == text:
            return SendResult(success=True, message_id=own[-1]["id"])
        self._turn_buffer_seq += 1
        segment_id = f"turnbuf:{self._turn_buffer_seq}"
        kind = _classify_turn_buffer_segment_kind(
            text,
            reply_to=reply_to,
            metadata=metadata,
            turn_segments=own,
        )
        segments.append(
            {
                "id": segment_id,
                "text": text,
                "turn": turn_seq,
                "kind": kind,
                "reply_to": str(reply_to) if reply_to is not None else "",
                "notify": bool((metadata or {}).get("notify")),
                "expect_edits": bool((metadata or {}).get("expect_edits")),
                "informative_update": _segment_stores_informative_update_flag(
                    metadata, turn_segments=own
                ),
            }
        )
        _reclassify_interim_segments_before_marked_answer(segments, turn_seq)
        _reclassify_marked_answer_leadin_before_tool_progress(segments, turn_seq)
        kind = str(segments[-1].get("kind") or kind)
        last_segment = segments[-1]
        if (
            str(last_segment.get("kind") or "") == "commentary"
            and last_segment.get("informative_update")
            and not any(
                _segment_is_marked_answer(segment)
                for segment in segments
                if str(segment.get("turn") or "") == turn_seq
            )
        ):
            last_segment["defer_to_final_merge"] = True
            for segment in segments:
                if str(segment.get("turn") or "") != turn_seq:
                    continue
                if str(segment.get("kind") or "") == "commentary" and segment.get(
                    "informative_update"
                ):
                    segment["defer_to_final_merge"] = True
        if _is_hermes_interim_thread_send(metadata, own):
            self._schedule_prompt_keepalive_emit(str(chat_id))
        if not last_segment.get("defer_to_final_merge") and (
            kind in ("progress", "commentary")
            or any(
                str(segment.get("kind") or "") in ("progress", "commentary")
                for segment in segments
                if str(segment.get("turn") or "") == turn_seq
            )
        ):
            self._schedule_informative_segment_refresh(str(chat_id))
        return SendResult(success=True, message_id=segment_id)

    @staticmethod
    def _turn_matches_reply(turn: dict[str, Any], token: str) -> bool:
        if str(turn.get("activity_id") or "") == token:
            return True
        inbound = turn.get("inbound")
        inbound = inbound if isinstance(inbound, dict) else {}
        return str(inbound.get("id") or "") == token

    def _turn_for_send(self, buf: dict[str, Any], reply_to: Any | None) -> dict[str, Any] | None:
        """Pick the turn a send belongs to.

        A stream chunk carries ``reply_to`` equal to that turn's activity
        id, including an outer stream that is still sending after a nested
        start. An unscoped send (tool progress, commentary) belongs to the
        innermost open turn.
        """
        turns: list[dict[str, Any]] = list(buf.get("turns") or [])
        if not turns:
            return None
        token = "" if reply_to is None else str(reply_to)
        if token:
            for turn in turns:
                if turn.get("open") and self._turn_matches_reply(turn, token):
                    return turn
            for turn in turns:
                if self._turn_matches_reply(turn, token):
                    return turn
        for turn in reversed(turns):
            if turn.get("open"):
                return turn
        return turns[-1]

    def _replace_turn_buffer_segment(
        self, chat_id: str, message_id: str, content: str
    ) -> SendResult:
        """Replace one ``turnbuf:<n>`` segment in place. No network."""
        text = _strip_streaming_cursor(content)
        chat_id = str(chat_id)
        message_id = str(message_id)
        own = self._turn_buffers.get(chat_id)
        if own is not None:
            for segment in own["segments"]:
                if segment["id"] == message_id:
                    prior_text = str(segment.get("text") or "")
                    segment["text"] = text
                    _refresh_turn_buffer_segment_kind_after_edit(segment)
                    turn_seq = str(segment.get("turn") or "")
                    if turn_seq:
                        _reclassify_marked_answer_leadin_before_tool_progress(
                            own["segments"], turn_seq
                        )
                    kind = str(segment.get("kind") or "")
                    if text != prior_text and kind == "commentary":
                        segment["informative_displayed"] = False
                    if kind in ("progress", "commentary"):
                        self._schedule_informative_segment_refresh(chat_id)
                    return SendResult(success=True, message_id=message_id)
        for other_id, buf in self._turn_buffers.items():
            if other_id == chat_id:
                continue
            if any(segment["id"] == message_id for segment in buf["segments"]):
                return SendResult(
                    success=False,
                    error=("agent365 edit_message: turn buffer segment belongs to another chat"),
                )
        return SendResult(
            success=False,
            error="agent365 edit_message: unknown turn buffer segment",
        )

    @staticmethod
    def _markdown_fence_open_info(text: str) -> str | None:
        open_info: str | None = None
        for line in text.split("\n"):
            stripped = line.strip()
            if not stripped.startswith("```"):
                continue
            open_info = None if open_info is not None else stripped[3:].strip()
        return open_info

    @staticmethod
    def _markdown_fence_piece_has_body(piece: str) -> bool:
        in_fence = False
        for line in piece.split("\n"):
            s = line.strip()
            if s.startswith("```"):
                in_fence = not in_fence
            elif in_fence and s:
                return True
        return not in_fence

    @staticmethod
    def _split_text_for_message_limit(text: str, limit: int) -> list[str]:
        """Split ``text`` into ordered pieces each at most ``limit`` characters.

        Prefer paragraph, line, then whitespace boundaries. Never drop
        characters; only hard-split when no boundary fits in the window.
        """
        if len(text) <= limit:
            return [text]
        parts: list[str] = []
        rest = text
        fence_close = "\n```"
        while rest:
            if len(rest) <= limit:
                parts.append(rest)
                break
            window = rest[:limit]
            split_at = 0
            for separator in ("\n\n", "\n", " "):
                index = window.rfind(separator)
                if index > 0:
                    split_at = index + len(separator)
                    break
            if split_at > 0 and not Agent365Adapter._markdown_fence_piece_has_body(
                rest[:split_at]
            ):
                split_at = 0
            if split_at <= 0:
                split_at = limit
                if split_at > 0 and split_at < len(rest):
                    high = rest[split_at - 1]
                    low = rest[split_at]
                    if "\ud800" <= high <= "\udbff" and "\udc00" <= low <= "\udfff":
                        split_at -= 1
                if split_at <= 0 and len(rest) >= 2 and (
                    "\ud800" <= rest[0] <= "\udbff" and "\udc00" <= rest[1] <= "\udfff"
                ):
                    split_at = 2
                elif split_at <= 0:
                    split_at = min(limit, len(rest))
            piece = rest[:split_at]
            rest = rest[split_at:]
            # Splitting inside an open fence breaks rendering unless we
            # close the fence at the piece boundary and reopen it next.
            reopen_info = Agent365Adapter._markdown_fence_open_info(piece)
            if reopen_info is not None:
                while len(piece) + len(fence_close) > limit and piece:
                    rest = piece[-1] + rest
                    piece = piece[:-1]
                fence_has_body = Agent365Adapter._markdown_fence_piece_has_body(piece)
                if piece and len(piece) + len(fence_close) <= limit and fence_has_body:
                    piece += fence_close
                    reopen = f"```{reopen_info}\n" if reopen_info else "```\n"
                    rest = reopen + rest
            parts.append(piece)
        return parts

    def _prefixed_body_head_and_carry(self, prefix: str, content: str) -> tuple[str, str]:
        body = f"{prefix}\n\n{content}"
        limit = self.MAX_MESSAGE_LENGTH
        if len(body) <= limit:
            return body, ""
        pieces = self._split_text_for_message_limit(body, limit)
        return pieces[0], "".join(pieces[1:])

    def _prepend_answer_prefix_carry_to_following_segment(
        self,
        buf: dict[str, Any],
        turn: dict[str, Any],
        delivered_segment_ids: list[str],
        carry: str,
    ) -> None:
        if not carry:
            return
        seq = str(turn.get("seq") or "")
        skip = {str(segment_id) for segment_id in delivered_segment_ids if segment_id}
        segments: list[dict[str, Any]] = list(buf.get("segments") or [])
        template: dict[str, Any] | None = None
        for segment in segments:
            if str(segment.get("turn") or "") != seq:
                continue
            seg_id = str(segment.get("id") or "")
            if seg_id in skip:
                template = segment
                continue
            segment["text"] = carry + str(segment.get("text") or "")
            buf["segments"] = segments
            return
        reply_to = ""
        notify = False
        expect_edits = False
        kind = "answer"
        if template is not None:
            reply_to = str(template.get("reply_to") or "")
            notify = bool(template.get("notify"))
            expect_edits = bool(template.get("expect_edits"))
            kind = str(template.get("kind") or kind)
        self._turn_buffer_seq += 1
        segments.append(
            {
                "id": f"turnbuf:{self._turn_buffer_seq}",
                "text": carry,
                "turn": seq,
                "kind": kind,
                "reply_to": reply_to,
                "notify": notify,
                "expect_edits": expect_edits,
                "informative_update": False,
            }
        )
        buf["segments"] = segments

    def _prepare_turn_buffer_plain_carry_content(
        self,
        buf: dict[str, Any],
        turn: dict[str, Any],
        chunk_segment_ids: list[str],
        content: str,
    ) -> str:
        carry = str(buf.pop("answer_prefix_carry", "") or "")
        if carry:
            content = carry + content
        limit = self.MAX_MESSAGE_LENGTH
        if len(content) <= limit:
            return content
        pieces = self._split_text_for_message_limit(content, limit)
        remainder = "".join(pieces[1:])
        if remainder:
            buf["answer_prefix_carry"] = remainder
        return pieces[0]

    def _expand_oversized_flush_segments(
        self, buf: dict[str, Any], segments: list[dict[str, str]]
    ) -> list[dict[str, str]]:
        limit = self.MAX_MESSAGE_LENGTH
        segments_list: list[dict[str, str]] = list(buf.get("segments") or [])
        expanded: list[dict[str, str]] = []
        for segment in segments:
            text = str(segment.get("text") or "")
            seg_id = str(segment.get("id") or "")
            if len(text) <= limit:
                expanded.append(segment)
                continue
            pieces = self._split_text_for_message_limit(text, limit)
            replacements: list[dict[str, str]] = []
            for piece in pieces:
                self._turn_buffer_seq += 1
                piece_segment = dict(segment)
                piece_segment["id"] = f"turnbuf:{self._turn_buffer_seq}"
                piece_segment["text"] = piece
                replacements.append(piece_segment)
            if seg_id:
                for index, stored in enumerate(segments_list):
                    if str(stored.get("id") or "") == seg_id:
                        segments_list[index : index + 1] = replacements
                        break
            buf["segments"] = segments_list
            expanded.extend(replacements)
        return expanded

    def _chunk_turn_segments(self, segments: list[dict[str, str]]) -> list[list[dict[str, str]]]:
        """Split one turn's segments into ordered posts that fit the wire limit.

        Segments are joined with a blank line. When the joined text or a
        single segment exceeds ``MAX_MESSAGE_LENGTH``, split on text boundaries.
        """
        limit = self.MAX_MESSAGE_LENGTH
        chunks: list[list[dict[str, str]]] = []
        current: list[dict[str, str]] = []
        current_len = 0

        def flush_current() -> None:
            nonlocal current, current_len
            if current:
                chunks.append(current)
                current = []
                current_len = 0

        for segment in segments:
            text = str(segment.get("text") or "")
            if len(text) > limit:
                flush_current()
                pieces = self._split_text_for_message_limit(text, limit)
                for piece in pieces:
                    piece_segment = dict(segment)
                    piece_segment["text"] = piece
                    chunks.append([piece_segment])
                continue
            extra = len(text) if not current else len(text) + 2
            if current and current_len + extra > limit:
                flush_current()
                current = [segment]
                current_len = len(text)
            else:
                current.append(segment)
                current_len += extra
        flush_current()
        return chunks

    def _partition_turn_flush_segments(
        self, segments: list[dict[str, str]], seq: str, *, chat_id: str = ""
    ) -> tuple[list[dict[str, str]], list[str]]:
        """Split one turn's segments into answer bodies vs informative-only drops."""
        _reconcile_turn_buffer_kinds_for_flush(segments, seq)
        turn_segments = [segment for segment in segments if str(segment.get("turn") or "") == seq]
        has_marked_answer = any(_segment_is_marked_answer(segment) for segment in turn_segments)
        kept: list[dict[str, str]] = []
        drop_ids: list[str] = []
        for segment in turn_segments:
            text = str(segment.get("text") or "")
            if not text:
                drop_ids.append(str(segment.get("id") or ""))
                continue
            if _is_hermes_tool_progress_segment(text):
                if chat_id:
                    logger.debug(
                        "agent365 turn buffer omitting tool-progress segment: chat_id=%s",
                        chat_id,
                    )
                drop_ids.append(str(segment.get("id") or ""))
                continue
            kind = self._turn_buffer_segment_kind(segment)
            if kind in ("progress", "commentary"):
                if has_marked_answer:
                    drop_ids.append(str(segment.get("id") or ""))
                    continue
                if segment.get("informative_displayed"):
                    drop_ids.append(str(segment.get("id") or ""))
                    continue
                kept.append(segment)
                continue
            kept.append(segment)
        if not kept:
            for segment in reversed(turn_segments):
                text = str(segment.get("text") or "")
                if not text or _is_hermes_tool_progress_segment(text):
                    continue
                if has_marked_answer and not _segment_is_marked_answer(segment):
                    continue
                kept = [segment]
                break
        return kept, drop_ids

    def _log_turn_buffer_routing_summary(
        self,
        chat_id: str,
        buf: dict[str, Any],
        turn: dict[str, Any],
        *,
        drop_ids: list[str],
        final_chars: int,
    ) -> None:
        seq = str(turn.get("seq") or "")
        commentary_informative = 0
        for segment in buf.get("segments") or []:
            if str(segment.get("turn") or "") != seq:
                continue
            if self._turn_buffer_segment_kind(segment) != "commentary":
                continue
            if segment.get("informative_displayed"):
                commentary_informative += 1
        logger.info(
            "agent365 turn buffer routing summary: chat_id=%s "
            "commentary_informative=%s segments_omitted_from_final=%s final_chars=%s",
            chat_id,
            commentary_informative,
            len(drop_ids),
            final_chars,
        )

    def _turn_buffer_handoff_suffix(self, chat_id: str) -> str:
        """The opt-in handoff line, minted once, or empty when it does not apply."""
        if not self._handoff_link_enabled:
            return ""
        ref = self._conversations.get(chat_id)
        if ref is None or ref.chat_type == "personal":
            return ""
        link = self._mint_handoff_link(chat_id, reason="cc_degraded")
        if not link:
            return ""
        return f"\n\n[Continue in Teams]({link})"

    async def _flush_turn_buffer(self, chat_id: str) -> None:
        """Post finished turns once. Leave every open turn's segments in place.

        A nested complete has already closed only the innermost turn.
        Segments of a turn that is still open are not posted and their
        ``turnbuf:`` ids are not removed, so the outer stream can keep
        editing them. Each finished turn uses the inbound snapshotted at
        its own start. A joined body over ``MAX_MESSAGE_LENGTH`` is split
        on segment boundaries. One attempt per chunk. Segment ids are
        removed only after the post returns success. A definite failure
        leaves the text and, when no turn is open, schedules a deferred
        retry. A timeout after the request was sent is treated as
        delivered and is not posted again. The buffer is dropped only
        when every turn is finished and nothing remains.
        """
        chat_id = str(chat_id)
        buf = self._turn_buffers.get(chat_id)
        if not buf or self._turn_reply_blocked(chat_id):
            return
        lock = buf.get("lock")
        if not isinstance(lock, asyncio.Lock):
            lock = asyncio.Lock()
            buf["lock"] = lock
        async with lock:
            await self._flush_closed_turns(chat_id)

    def _plain_flush_followup_needed(self, chat_id: str, buf: dict[str, Any]) -> bool:
        in_flight = {
            str(segment_id)
            for segment_id in (buf.get("plain_reply_flush_segment_ids") or ())
            if str(segment_id)
        }
        pending_ids = {
            str(segment.get("id") or "")
            for segment in buf.get("segments") or []
            if isinstance(segment, dict) and str(segment.get("id") or "")
        }
        if not pending_ids:
            return False
        if not in_flight:
            return True
        return not pending_ids <= in_flight

    async def _flush_closed_turns(self, chat_id: str) -> None:
        buf = self._turn_buffers.get(chat_id)
        if not buf or self._disconnecting:
            return
        if buf.get("plain_reply_flush_in_progress"):
            if self._plain_flush_followup_needed(chat_id, buf):
                buf["plain_flush_followup"] = True
            return
        turns: list[dict[str, Any]] = list(buf.get("turns") or [])
        include_handoff = not any(turn.get("open") for turn in turns)
        plan: list[tuple[dict[str, Any], list[dict[str, str]], list[str]]] = []
        for turn in turns:
            if turn.get("open"):
                continue
            seq = str(turn.get("seq") or "")
            kept, drop_ids = self._partition_turn_flush_segments(
                list(buf.get("segments") or []),
                seq,
                chat_id=chat_id,
            )
            plan.append((turn, kept, drop_ids))
        last_postable = -1
        for index, (_turn, kept, _drop_ids) in enumerate(plan):
            if kept:
                last_postable = index
        for index, (turn, kept, drop_ids) in enumerate(plan):
            if not self._turn_buffers.get(chat_id) or self._disconnecting:
                return
            if not kept:
                self._remove_turn_segments(buf, drop_ids)
                continue
            inbound = turn.get("inbound")
            if not isinstance(inbound, dict):
                logger.warning(
                    "agent365 turn buffer flush skipped: invalid inbound chat_id=%s",
                    chat_id,
                )
                turn_key = self._delivery_record(buf, turn)["turn_key"]
                buf["retry_turn_key"] = turn_key
                self._schedule_turn_buffer_retry_if_allowed(chat_id, turn_key)
                return
            kept = self._expand_oversized_flush_segments(buf, kept)
            chunks: list[tuple[list[dict[str, str]], str]] = []
            for chunk in self._chunk_turn_segments(kept):
                chunks.append(
                    (
                        chunk,
                        "\n\n".join(str(segment.get("text") or "") for segment in chunk),
                    )
                )
            suffix = ""
            if include_handoff and index == last_postable:
                suffix = self._turn_buffer_handoff_suffix(chat_id)
            link_alone = False
            if chunks and suffix:
                last_segments, last_text = chunks[-1]
                if len(last_text) + len(suffix) <= self.MAX_MESSAGE_LENGTH:
                    chunks[-1] = (last_segments, last_text + suffix)
                elif len(suffix.strip()) <= self.MAX_MESSAGE_LENGTH:
                    link_alone = True
            validated_path = turn.get("validated_path")
            path = validated_path if isinstance(validated_path, str) else None
            origin = turn.get("authority_record")
            reply_origin = origin if isinstance(origin, TurnAuthorityRecord) else None
            stream_record = self._delivery_record(buf, turn)
            first_chunk_on_stream = not stream_record.get("answer_final_settled")
            chunked_flush = len(chunks) > 1
            if chunked_flush and str(self._keepalive_state(buf).get("stream_id") or ""):
                self._cancel_turn_buffer_keepalive(buf)
            for chunk_segments, content in chunks:
                if not self._turn_buffers.get(chat_id) or self._turn_reply_blocked(chat_id):
                    return
                if first_chunk_on_stream:
                    chunk_ids = [str(segment.get("id") or "") for segment in chunk_segments]
                    record = self._delivery_record(buf, turn)
                    record["routing_summary"] = {
                        "drop_ids": list(drop_ids),
                        "final_chars": len(content),
                    }
                    outcome, _final_id = await self._deliver_turn_answer_locked(
                        chat_id,
                        turn,
                        content,
                        chunk_ids,
                    )
                    if outcome == "blocked":
                        if not self._turn_reply_blocked(chat_id):
                            buf["retry_turn_key"] = record["turn_key"]
                            self._schedule_turn_buffer_retry_if_allowed(chat_id, record["turn_key"])
                        return
                    if outcome == "retry":
                        if not self._turn_reply_blocked(chat_id):
                            record = self._delivery_record(buf, turn)
                            if not record.get("force_plain_exhausted"):
                                buf["retry_turn_key"] = record["turn_key"]
                                self._schedule_turn_buffer_retry_if_allowed(
                                    chat_id, record["turn_key"]
                                )
                        return
                    if outcome == "uncertain":
                        first_chunk_on_stream = False
                        continue
                    if outcome == "delivered":
                        first_chunk_on_stream = False
                        continue
                    if outcome == "fallback":
                        result = await self._send_reply_activity(
                            inbound=inbound,
                            content=content,
                            log_context="turn buffer",
                            validated_path=path,
                            reply_origin=reply_origin,
                            turn_buffer_flush=(
                                chat_id,
                                buf,
                                tuple(str(segment.get("id") or "") for segment in chunk_segments),
                            ),
                        )
                        if not result.success:
                            error = str(result.error or "")
                            live = self._turn_buffers.get(chat_id)
                            if live is None:
                                return
                            buf = live
                            if _POST_SEND_TIMEOUT_MARKER in error.casefold():
                                logger.warning(
                                    "agent365 turn buffer treating timed-out post as "
                                    "delivered: chat_id=%s error=%s",
                                    chat_id,
                                    error,
                                )
                                record = self._delivery_record(buf, turn)
                                record["state"] = "DONE"
                                record["plain_due"] = False
                                record["plain_reason"] = ""
                                record["answer_final_settled"] = True
                                buf.pop("keepalive_rotated", None)
                                self._remove_turn_segments(
                                    buf,
                                    [str(segment.get("id") or "") for segment in chunk_segments],
                                )
                                self._purge_turn_delivery_records(buf)
                                self._bump_answer_delivered_epoch(buf)
                                self._release_copilot_member_added_for_turn(chat_id, turn)
                                first_chunk_on_stream = False
                                continue
                            logger.warning(
                                "agent365 turn buffer flush failed: chat_id=%s error=%s",
                                chat_id,
                                error,
                            )
                            record = self._delivery_record(buf, turn)
                            if record.get("force_plain"):
                                record["plain_attempts"] = (
                                    int(record.get("plain_attempts") or 0) + 1
                                )
                            else:
                                record["state"] = "DEFERRED"
                            buf["retry_turn_key"] = record["turn_key"]
                            self._schedule_turn_buffer_retry_if_allowed(chat_id, record["turn_key"])
                            return
                        live = self._turn_buffers.get(chat_id)
                        if live is None:
                            return
                        buf = live
                        record = self._delivery_record(buf, turn)
                        record["state"] = "DONE"
                        record["plain_due"] = False
                        record["plain_reason"] = ""
                        record["answer_final_settled"] = True
                        buf.pop("keepalive_rotated", None)
                        self._remove_turn_segments(
                            buf,
                            [str(segment.get("id") or "") for segment in chunk_segments],
                        )
                        self._purge_turn_delivery_records(buf)
                        self._bump_answer_delivered_epoch(buf)
                        self._release_copilot_member_added_for_turn(chat_id, turn)
                        first_chunk_on_stream = False
                        continue
                plain_chunk = not first_chunk_on_stream
                if plain_chunk:
                    live = self._turn_buffers.get(chat_id)
                    if isinstance(live, dict):
                        if not await self._close_keepalive_before_plain_send(chat_id, live):
                            self._defer_turn_buffer_plain_chunk(chat_id, live, turn)
                            return
                        live["plain_overflow_keepalive_block"] = True
                        buf = live
                    chunk_ids = [str(segment.get("id") or "") for segment in chunk_segments]
                    content = self._prepare_turn_buffer_plain_carry_content(
                        buf, turn, chunk_ids, content
                    )
                try:
                    result = await self._send_reply_activity(
                        inbound=inbound,
                        content=content,
                        log_context="turn buffer",
                        validated_path=path,
                        reply_origin=reply_origin,
                        turn_buffer_flush=(
                            chat_id,
                            buf,
                            tuple(str(segment.get("id") or "") for segment in chunk_segments),
                        ),
                    )
                    if not result.success:
                        error = str(result.error or "")
                        live = self._turn_buffers.get(chat_id)
                        if live is None:
                            return
                        buf = live
                        if _POST_SEND_TIMEOUT_MARKER in error.casefold():
                            logger.warning(
                                "agent365 turn buffer treating timed-out post as "
                                "delivered: chat_id=%s error=%s",
                                chat_id,
                                error,
                            )
                            record = self._delivery_record(buf, turn)
                            record["state"] = "DONE"
                            record["plain_due"] = False
                            record["plain_reason"] = ""
                            record["answer_final_settled"] = True
                            buf.pop("keepalive_rotated", None)
                            self._remove_turn_segments(
                                buf,
                                [str(segment.get("id") or "") for segment in chunk_segments],
                            )
                            self._purge_turn_delivery_records(buf)
                            self._bump_answer_delivered_epoch(buf)
                            self._release_copilot_member_added_for_turn(chat_id, turn)
                            continue
                        logger.warning(
                            "agent365 turn buffer flush failed: chat_id=%s error=%s",
                            chat_id,
                            error,
                        )
                        turn_key = self._delivery_record(buf, turn)["turn_key"]
                        buf["retry_turn_key"] = turn_key
                        self._schedule_turn_buffer_retry_if_allowed(chat_id, turn_key)
                        return
                    live = self._turn_buffers.get(chat_id)
                    if live is None:
                        return
                    buf = live
                    self._remove_turn_segments(
                        buf,
                        [str(segment.get("id") or "") for segment in chunk_segments],
                    )
                finally:
                    if plain_chunk:
                        live = self._turn_buffers.get(chat_id)
                        if isinstance(live, dict):
                            live.pop("plain_overflow_keepalive_block", None)
            while str((self._turn_buffers.get(chat_id) or {}).get("answer_prefix_carry") or ""):
                if not self._turn_buffers.get(chat_id) or self._disconnecting:
                    return
                live = self._turn_buffers.get(chat_id)
                if not isinstance(live, dict):
                    return
                if not await self._close_keepalive_before_plain_send(chat_id, live):
                    self._defer_turn_buffer_plain_chunk(chat_id, live, turn)
                    return
                live["plain_overflow_keepalive_block"] = True
                buf = live
                try:
                    extra_content = self._prepare_turn_buffer_plain_carry_content(
                        buf, turn, [], ""
                    )
                    result = await self._send_reply_activity(
                        inbound=inbound,
                        content=extra_content,
                        log_context="turn buffer",
                        validated_path=path,
                        reply_origin=reply_origin,
                        turn_buffer_flush=(chat_id, buf, ()),
                    )
                    if not result.success:
                        error = str(result.error or "")
                        live = self._turn_buffers.get(chat_id)
                        if live is None:
                            return
                        buf = live
                        if _POST_SEND_TIMEOUT_MARKER in error.casefold():
                            logger.warning(
                                "agent365 turn buffer treating timed-out post as "
                                "delivered: chat_id=%s error=%s",
                                chat_id,
                                error,
                            )
                            record = self._delivery_record(buf, turn)
                            record["state"] = "DONE"
                            record["plain_due"] = False
                            record["plain_reason"] = ""
                            record["answer_final_settled"] = True
                            buf.pop("keepalive_rotated", None)
                            buf.pop("answer_prefix_carry", None)
                            self._purge_turn_delivery_records(buf)
                            self._bump_answer_delivered_epoch(buf)
                            self._release_copilot_member_added_for_turn(chat_id, turn)
                            continue
                        turn_key = self._delivery_record(buf, turn)["turn_key"]
                        buf["retry_turn_key"] = turn_key
                        self._schedule_turn_buffer_retry_if_allowed(chat_id, turn_key)
                        return
                finally:
                    live = self._turn_buffers.get(chat_id)
                    if isinstance(live, dict):
                        live.pop("plain_overflow_keepalive_block", None)
                        buf = live
            if link_alone and suffix.strip():
                link_closed = await self._close_turn_buffer_keepalive_locked(chat_id)
                if not self._turn_buffers.get(chat_id) or self._turn_reply_blocked(chat_id):
                    return
                if not link_closed:
                    turn_key = self._delivery_record(buf, turn)["turn_key"]
                    buf["retry_turn_key"] = turn_key
                    self._schedule_turn_buffer_retry_if_allowed(chat_id, turn_key)
                    return
                link_result = await self._send_reply_activity(
                    inbound=inbound,
                    content=suffix.strip(),
                    log_context="turn buffer",
                    validated_path=path,
                    reply_origin=reply_origin,
                    turn_buffer_flush=(
                        chat_id,
                        buf,
                        self._handoff_link_plain_flush_segment_ids(kept, drop_ids),
                    ),
                )
                if not link_result.success:
                    logger.warning(
                        "agent365 turn buffer handoff link post failed: chat_id=%s error=%s",
                        chat_id,
                        link_result.error,
                    )
            live = self._turn_buffers.get(chat_id)
            if live is None:
                return
            buf = live
            self._remove_turn_segments(buf, drop_ids)
        buf = self._turn_buffers.get(chat_id)
        if buf is None:
            return
        if int(buf.get("depth") or 0) == 0:
            # Progress-only turns never reached a send_reply. Close the
            # sequence here so the client is not left in it. A final that
            # did not land keeps the buffer so the id can be retried.
            closed = await self._close_turn_buffer_keepalive_locked(chat_id)
            buf = self._turn_buffers.get(chat_id)
            if buf is None:
                return
            if closed:
                buf["skip_stream_open"] = True
                self._cancel_turn_buffer_keepalive(buf)
            if not closed:
                turn_key = self._retry_turn_key_for_buffer(buf)
                if turn_key:
                    buf["retry_turn_key"] = turn_key
                    self._schedule_turn_buffer_retry_if_allowed(chat_id, turn_key)
                return
        if int(buf.get("depth") or 0) == 0 and not buf.get("segments"):
            await self._drop_turn_buffer(chat_id)
            return
        if int(buf.get("depth") or 0) == 0 and buf.get("segments"):
            turn_key = self._retry_turn_key_for_buffer(buf)
            if turn_key:
                buf["retry_turn_key"] = turn_key
                self._schedule_turn_buffer_retry_if_allowed(chat_id, turn_key)

    @staticmethod
    def _remove_turn_segments(buf: dict[str, Any], ids: list[str]) -> None:
        if not ids:
            return
        drop = {segment_id for segment_id in ids if segment_id}
        if not drop:
            return
        buf["segments"] = [
            segment
            for segment in buf.get("segments") or []
            if str(segment.get("id") or "") not in drop
        ]
        Agent365Adapter._purge_turn_delivery_records(buf)

    async def send_private_notice(
        self,
        chat_id: str,
        user_id: str | None,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Deliver a Hermes operational notice without stealing a shared reply.

        ``notice_delivery: private`` routes the ``/sethome`` home-channel
        prompt here. Copilot Chat arrives as ``groupChat`` and has no
        private surface, so posting the notice makes it the turn's visible
        bubble. Withhold it there (INFO); in personal chats withhold only
        the home-channel prompt. Report success so the gateway does not
        fall back to a public send and post the withheld notice.
        """
        del user_id  # Bot Framework has no per-user ephemeral channel.
        inbound = self._cached_inbound_for(str(chat_id))
        conv = (inbound or {}).get("conversation") or {}
        chat_type = str(conv.get("conversationType") or "")
        if chat_type and chat_type != "personal":
            logger.info(
                "agent365 withholding operational notice on non-personal chat: "
                "chat_id=%s chat_type=%s",
                chat_id,
                chat_type,
            )
            return SendResult(success=True, message_id="")
        if chat_type == "personal" and "/sethome" in content:
            # This operator hint would add a second bubble for end users.
            # Deferring still adds a bubble; folding it in needs stream/buffer edits.
            logger.info(
                "agent365 withholding home-channel notice on personal chat: "
                "chat_id=%s (run /sethome in the chat that should receive notifications)",
                chat_id,
            )
            return SendResult(success=True, message_id="")
        return await self.send(
            chat_id=str(chat_id),
            content=content,
            reply_to=reply_to,
            metadata=metadata,
        )

    def _unscoped_send_shares_active_coalesced_turn(self, chat_id: str) -> bool:
        """Whether a ``reply_to is None`` send belongs to the open coalesced turn.

        The chat-level generation count stays raised for the whole buffer
        lifetime, including a previous turn that is still waiting to flush.
        Suppressing every unscoped send in that window drops the next turn
        and, if reported as success, loses it. Only progress that shares
        the current inbound activity with every live buffer for this chat
        is the same turn.
        """
        chat_id = str(chat_id)
        turn_ids: list[str] = []
        for state in self._coalesced_replies.values():
            if str(state.get("chat_id") or "") != chat_id:
                continue
            turn_key = state.get("turn_key")
            if (
                isinstance(turn_key, tuple)
                and len(turn_key) == 2
                and isinstance(turn_key[1], str)
                and turn_key[1]
            ):
                turn_ids.append(turn_key[1])
        if not turn_ids:
            return False
        ref = self._conversations.get(chat_id)
        current = str(getattr(ref, "last_inbound_activity_id", "") or "")
        return bool(current) and all(turn_id == current for turn_id in turn_ids)

    async def _flush_pending_coalesced_replies(self, chat_id: str) -> None:
        """Finalize every still-buffered coalesced reply for ``chat_id``."""
        pending = [
            message_id
            for message_id, state in list(self._coalesced_replies.items())
            if str(state.get("chat_id") or "") == str(chat_id)
        ]
        for message_id in pending:
            if message_id not in self._coalesced_replies:
                continue
            result = await self._finalize_coalesced_reply(message_id)
            if not result.success:
                logger.warning(
                    "agent365 turn-end coalesced flush failed: chat_id=%s message_id=%s error=%s",
                    chat_id,
                    message_id,
                    result.error,
                )

    @staticmethod
    def _coalesced_reply_turn_key(chat_id: str, reply_to: Any) -> tuple[str, str]:
        return str(chat_id), str(reply_to)

    @staticmethod
    def _coalesced_reply_message_id() -> str:
        # Opaque per-generation identity: no caller-controlled chat/activity
        # values enter logs, task names, or recently-finalized cache keys.
        return f"coalesced:{uuid.uuid4().hex}"

    def _drop_coalesced_turn_target(self, turn_key: tuple[str, str]) -> bool:
        target = self._coalesced_turn_targets.pop(turn_key, None)
        if target is None:
            return False
        chat_id = turn_key[0]
        count = self._coalesced_turn_target_count_by_chat.get(chat_id, 0)
        if count <= 1:
            self._coalesced_turn_target_count_by_chat.pop(chat_id, None)
        else:
            self._coalesced_turn_target_count_by_chat[chat_id] = count - 1
        order = self._coalesced_turn_target_order_by_chat.get(chat_id)
        if order is not None:
            order.pop(turn_key, None)
            if not order:
                self._coalesced_turn_target_order_by_chat.pop(chat_id, None)
        return True

    def _capture_coalesced_turn_target(self, ref: ConversationRef) -> None:
        if not ref.last_inbound_activity_id:
            return
        turn_key = self._coalesced_reply_turn_key(ref.conversation_id, ref.last_inbound_activity_id)
        self._store_coalesced_turn_target(turn_key, ref.raw, str(ref.validated_path or ""))

    def _store_coalesced_turn_target(
        self,
        turn_key: tuple[str, str],
        inbound: dict[str, Any],
        validated_path: str,
    ) -> None:
        if turn_key in self._coalesced_turn_targets:
            return

        chat_id = turn_key[0]
        order = self._coalesced_turn_target_order_by_chat.setdefault(chat_id, {})
        while (
            self._coalesced_turn_target_count_by_chat.get(chat_id, 0)
            >= _MAX_COALESCED_TURN_TARGETS_PER_CHAT
        ):
            oldest_for_chat = next(iter(order))
            self._drop_coalesced_turn_target(oldest_for_chat)
        while len(self._coalesced_turn_targets) >= _MAX_COALESCED_TURN_TARGETS:
            oldest = next(iter(self._coalesced_turn_targets))
            self._drop_coalesced_turn_target(oldest)

        order = self._coalesced_turn_target_order_by_chat.setdefault(chat_id, {})
        self._coalesced_turn_targets[turn_key] = (
            copy.deepcopy(inbound),
            validated_path,
            time.monotonic(),
        )
        order[turn_key] = None
        self._coalesced_turn_target_count_by_chat[chat_id] = (
            self._coalesced_turn_target_count_by_chat.get(chat_id, 0) + 1
        )

    def _coalesced_turn_target(
        self,
        turn_key: tuple[str, str],
    ) -> tuple[dict[str, Any], str] | None:
        owner = self._coalesced_turn_owners.get(turn_key)
        if owner is not None:
            return copy.deepcopy(owner[0]), owner[1]
        target = self._coalesced_turn_targets.get(turn_key)
        if target is not None:
            if time.monotonic() - target[2] > _COALESCED_TURN_TARGET_TTL_SEC:
                self._drop_coalesced_turn_target(turn_key)
                return None
            return copy.deepcopy(target[0]), target[1]
        ref = self._conversations.get(turn_key[0])
        if (
            ref is not None
            and turn_key[0] in self._seen_inbounds_this_lifetime
            and ref.last_inbound_activity_id == turn_key[1]
            and ref.raw
        ):
            return copy.deepcopy(ref.raw), str(ref.validated_path or "")
        return None

    def _buffer_coalesced_reply(
        self,
        *,
        chat_id: str,
        content: str,
        message_id: str,
        inbound: dict[str, Any],
        turn_key: tuple[str, str],
        validated_path: str,
        authority_record: TurnAuthorityRecord | None = None,
    ) -> SendResult:
        loop = asyncio.get_event_loop()
        now = loop.time()
        buffered_content = _strip_streaming_cursor(content)
        if len(buffered_content) > self.MAX_MESSAGE_LENGTH:
            return SendResult(
                success=False,
                error=(
                    "agent365 send: coalesced reply content exceeds "
                    f"{self.MAX_MESSAGE_LENGTH} characters"
                ),
            )
        state = self._coalesced_replies.get(message_id)
        if state is None:
            generation_count = self._coalesced_generation_count_by_chat.get(chat_id, 0)
            live_status_count = sum(
                1
                for item in self._coalesced_status.values()
                if str(item.get("chat_id") or "") == str(chat_id)
            )
            survivor_count = self._coalesced_reply_survivor_count_by_chat.get(chat_id, 0)
            if (
                generation_count + live_status_count + survivor_count
                >= _MAX_COALESCED_REPLY_GENERATIONS_PER_CHAT
            ):
                return SendResult(
                    success=False,
                    error=(f"agent365 send: coalesced reply backlog full for chat_id={chat_id!r}"),
                )
            if (
                len(self._coalesced_replies)
                + len(self._coalesced_status)
                + len(self._coalesced_reply_survivors)
                >= _MAX_COALESCED_REPLY_GENERATIONS
            ):
                return SendResult(
                    success=False,
                    error="agent365 send: global coalesced reply backlog full",
                )
            auth = authority_record or self._coalesced_turn_authority.get(turn_key)
            if auth is None or not self._is_own_turn_authority(auth):
                return SendResult(
                    success=False,
                    error=f"agent365 send: no turn authority for coalesced chat_id={chat_id!r}",
                )
            delivered = asyncio.Event()
            state = {
                "chat_id": chat_id,
                "turn_key": turn_key,
                "content": "",
                "inbound": copy.deepcopy(auth.reply_activity),
                "validated_path": validated_path,
                "authority_record": auth,
                "opened_ts": now,
                "last_update_ts": now,
                "lifecycle_generation": self._lifecycle_generation,
                "chat_generation": self._chat_generation(chat_id),
                "predecessor_delivery": self._coalesced_delivery_tail_by_turn.get(turn_key),
                "delivery_complete": delivered,
            }
            self._coalesced_replies[message_id] = state
            self._coalesced_generation_count_by_chat[chat_id] = generation_count + 1
            self._coalesced_generation_count_by_turn[turn_key] = (
                self._coalesced_generation_count_by_turn.get(turn_key, 0) + 1
            )
            self._coalesced_delivery_tail_by_turn[turn_key] = delivered
            self._coalesced_turn_owners.setdefault(
                turn_key, (copy.deepcopy(inbound), validated_path)
            )
            self._drop_coalesced_turn_target(turn_key)
        elif state.get("turn_key") != turn_key or state.get("chat_id") != chat_id:
            return SendResult(
                success=False,
                error="agent365 send: coalesced message belongs to another turn",
            )
        else:
            state["last_update_ts"] = now
        state["content"] = buffered_content
        self._active_coalesced_reply_by_chat[chat_id] = message_id
        self._active_coalesced_reply_by_turn[turn_key] = message_id
        self._active_coalesced_reply_ids_by_chat.setdefault(chat_id, set()).add(message_id)
        self._ensure_coalesced_reply_task(message_id)
        return SendResult(success=True, message_id=message_id)

    async def _edit_coalesced_reply(
        self,
        *,
        chat_id: str,
        message_id: str,
        content: str,
        finalize: bool,
        inbound: dict[str, Any],
        loop_now: float,
    ) -> SendResult:
        requested_state = self._coalesced_replies.get(message_id)
        if requested_state is not None and str(requested_state.get("chat_id") or "") != str(
            chat_id
        ):
            return SendResult(
                success=False,
                error="agent365 edit_message: coalesced message belongs to another chat",
            )

        state = self._coalesced_replies.get(message_id)
        if state is not None and state.get("finalizing"):
            if finalize:
                return await self._finalize_coalesced_reply(message_id)
            return SendResult(success=True, message_id=message_id)

        if state is None:
            return SendResult(
                success=False,
                error="agent365 edit_message: unknown coalesced message id",
            )
        else:
            turn_key = state.get("turn_key")
            if not (
                isinstance(turn_key, tuple)
                and len(turn_key) == 2
                and all(isinstance(part, str) for part in turn_key)
            ):
                return SendResult(
                    success=False,
                    error="agent365 edit_message: invalid coalesced reply ownership",
                )
            buffered = self._buffer_coalesced_reply(
                chat_id=chat_id,
                content=content,
                message_id=message_id,
                inbound=state["inbound"],
                turn_key=turn_key,
                validated_path=str(state.get("validated_path") or ""),
            )
            if not buffered.success:
                return buffered

        if not finalize:
            return SendResult(success=True, message_id=message_id)

        return await self._finalize_coalesced_reply(message_id)

    def _deactivate_coalesced_reply(self, message_id: str, state: dict[str, Any]) -> None:
        chat_id = str(state.get("chat_id") or "")
        turn_key = state.get("turn_key")
        if (
            isinstance(turn_key, tuple)
            and self._active_coalesced_reply_by_turn.get(turn_key) == message_id
        ):
            self._active_coalesced_reply_by_turn.pop(turn_key, None)
        active_ids = self._active_coalesced_reply_ids_by_chat.get(chat_id)
        if active_ids is not None:
            active_ids.discard(message_id)
            if not active_ids:
                self._active_coalesced_reply_ids_by_chat.pop(chat_id, None)
        if self._active_coalesced_reply_by_chat.get(chat_id) != message_id:
            return
        replacement = next(iter(active_ids), None) if active_ids else None
        if replacement is None:
            self._active_coalesced_reply_by_chat.pop(chat_id, None)
        else:
            self._active_coalesced_reply_by_chat[chat_id] = replacement

    def _claim_coalesced_reply_finalize(
        self,
        message_id: str,
    ) -> tuple[asyncio.Task[SendResult] | None, bool]:
        state = self._coalesced_replies.get(message_id)
        if state is None:
            return None, False
        task = state.get("finalize_task")
        if isinstance(task, asyncio.Task) and not task.done():
            return task, False

        state["finalizing"] = True
        self._deactivate_coalesced_reply(message_id, state)
        state["finalize_owner_task"] = asyncio.current_task()
        task = asyncio.create_task(self._deliver_coalesced_reply(message_id))
        state["finalize_task"] = task
        return task, True

    async def _finalize_coalesced_reply(self, message_id: str) -> SendResult:
        task, _claimed = self._claim_coalesced_reply_finalize(message_id)
        if task is None:
            return SendResult(success=True, message_id="")
        return await asyncio.shield(task)

    async def _deliver_coalesced_reply(self, message_id: str) -> SendResult:
        state = self._coalesced_replies.get(message_id)
        if state is None:
            return SendResult(success=True, message_id="")
        chat_id = str(state.get("chat_id") or "")
        inbound = state.get("inbound")
        predecessor = state.get("predecessor_delivery")
        if isinstance(predecessor, asyncio.Event):
            await predecessor.wait()
        if self._coalesced_replies.get(message_id) is not state:
            return SendResult(success=True, message_id="")
        if state.get("lifecycle_generation") != self._lifecycle_generation or state.get(
            "chat_generation"
        ) != self._chat_generation(chat_id):
            self._drop_coalesced_reply_state(
                message_id,
                cancel_task=False,
                restore_turn_target=False,
            )
            return SendResult(
                success=False,
                error="agent365 edit_message: coalesced reply lifecycle expired",
            )
        if self._http_client is None or self._bridge_cfg is None:
            result = SendResult(
                success=False,
                error="agent365 edit_message: adapter not connected",
            )
        elif not chat_id or not isinstance(inbound, dict):
            result = SendResult(
                success=False,
                error="agent365 edit_message: incomplete coalesced reply state",
            )
        else:
            final_content = str(state.get("content") or "")
            # #82 — the coalesced path is the "degraded-from-stream" surface
            # for every non-personal chat (Copilot Chat AND genuine Teams
            # groups are wire-indistinguishable here). Offer a policy-gated
            # "continue in Teams" link.
            final_content = self._maybe_append_handoff_link(chat_id, final_content)
            origin = state.get("authority_record")
            if not isinstance(origin, TurnAuthorityRecord):
                result = SendResult(
                    success=False,
                    error="agent365 edit_message: coalesced reply has no authority record",
                )
            else:
                result = await self._send_reply_activity(
                    inbound=inbound,
                    content=final_content,
                    log_context="coalesced edit_message",
                    validated_path=str(state.get("validated_path") or ""),
                    reply_origin=origin,
                )
        if self._coalesced_replies.get(message_id) is not state:
            return SendResult(
                success=False,
                error="agent365 edit_message: coalesced reply was cancelled",
            )
        if result.success:
            self._drop_coalesced_reply_state(message_id)
            self._record_recently_finalized(message_id, chat_id)
            return SendResult(success=True, message_id=result.message_id)

        current_state = self._coalesced_replies.get(message_id)
        if current_state is state:
            current_state["finalizing"] = False
            current_state.pop("finalize_task", None)
            current_state.pop("finalize_owner_task", None)
        return result

    def _ensure_coalesced_reply_task(self, message_id: str) -> None:
        task = self._coalesced_reply_tasks.get(message_id)
        if task is not None and not task.done():
            return
        self._coalesced_reply_tasks[message_id] = asyncio.create_task(
            self._watch_coalesced_reply(message_id)
        )

    async def _watch_coalesced_reply(self, message_id: str) -> None:
        try:
            while True:
                state = self._coalesced_replies.get(message_id)
                if state is None:
                    return
                loop_now = asyncio.get_event_loop().time()
                last_update_ts = state.get("last_update_ts")
                if not isinstance(last_update_ts, (int, float)):
                    last_update_ts = state.get("opened_ts", loop_now)
                    if not isinstance(last_update_ts, (int, float)):
                        last_update_ts = loop_now
                    state["last_update_ts"] = last_update_ts
                age = loop_now - float(last_update_ts)
                remaining = _COALESCED_REPLY_FLUSH_AFTER_SEC - age
                if remaining > 0:
                    await asyncio.sleep(remaining)
                    continue
                flushed = await self._flush_stale_coalesced_reply(message_id, cancel_task=False)
                if flushed or message_id not in self._coalesced_replies:
                    return
                state = self._coalesced_replies[message_id]
                state["last_update_ts"] = asyncio.get_event_loop().time()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "agent365 coalesced reply watchdog failed: message_id=%s error=%s",
                message_id,
                e,
            )

    async def _flush_stale_coalesced_reply(
        self,
        message_id: str,
        *,
        cancel_task: bool = True,
        restore_turn_target: bool = True,
    ) -> bool:
        state = self._coalesced_replies.get(message_id)
        if state is None:
            return True
        chat_id = str(state.get("chat_id") or "")
        inbound = state.get("inbound")
        if not chat_id or not isinstance(inbound, dict):
            logger.warning(
                "agent365 dropping stale coalesced reply with incomplete state: "
                "message_id=%s chat_id=%s",
                message_id,
                chat_id,
            )
            self._drop_coalesced_reply_state(message_id, cancel_task=cancel_task)
            return False

        if self._http_client is None or self._bridge_cfg is None:
            logger.warning(
                "agent365 dropping stale coalesced reply while disconnected: "
                "chat_id=%s message_id=%s",
                chat_id,
                message_id,
            )
            self._drop_coalesced_reply_state(message_id, cancel_task=cancel_task)
            return False

        task, claimed = self._claim_coalesced_reply_finalize(message_id)
        if task is None:
            return True
        result = await asyncio.shield(task)
        if result.success:
            if claimed:
                logger.warning(
                    "agent365 auto-flushed stale coalesced reply: chat_id=%s message_id=%s",
                    chat_id,
                    message_id,
                )
            return True

        logger.warning(
            "agent365 dropping stale coalesced reply after flush failure: "
            "chat_id=%s message_id=%s error=%s",
            chat_id,
            message_id,
            result.error,
        )
        failed_state = self._coalesced_replies.get(message_id)
        if claimed and failed_state is not None and not failed_state.get("finalize_task"):
            self._drop_coalesced_reply_state(message_id, cancel_task=cancel_task)
        return False

    def _drop_coalesced_reply_state(
        self,
        message_id: str,
        *,
        cancel_task: bool = True,
        restore_turn_target: bool = True,
    ) -> None:
        state = self._coalesced_replies.pop(message_id, None)
        if state is None:
            task = self._coalesced_reply_tasks.pop(message_id, None)
            if cancel_task and task is not None and task is not asyncio.current_task():
                task.cancel()
            return
        chat_id = str(state.get("chat_id") or "")
        turn_key = state.get("turn_key")
        self._deactivate_coalesced_reply(message_id, state)
        count = self._coalesced_generation_count_by_chat.get(chat_id, 0)
        if count <= 1:
            self._coalesced_generation_count_by_chat.pop(chat_id, None)
        else:
            self._coalesced_generation_count_by_chat[chat_id] = count - 1
        if isinstance(turn_key, tuple):
            turn_count = self._coalesced_generation_count_by_turn.get(turn_key, 0)
            if turn_count <= 1:
                self._coalesced_generation_count_by_turn.pop(turn_key, None)
            else:
                self._coalesced_generation_count_by_turn[turn_key] = turn_count - 1
        delivered = state.get("delivery_complete")
        if isinstance(delivered, asyncio.Event):
            delivered.set()
            if (
                isinstance(turn_key, tuple)
                and self._coalesced_delivery_tail_by_turn.get(turn_key) is delivered
            ):
                self._coalesced_delivery_tail_by_turn.pop(turn_key, None)
        if isinstance(turn_key, tuple) and turn_key not in self._coalesced_generation_count_by_turn:
            turn_owner = self._coalesced_turn_owners.pop(turn_key, None)
            if restore_turn_target and turn_owner is not None:
                self._store_coalesced_turn_target(turn_key, turn_owner[0], turn_owner[1])
        current = asyncio.current_task()
        owner = state.get("finalize_owner_task")
        tasks = [
            self._coalesced_reply_tasks.pop(message_id, None),
            state.get("finalize_task"),
        ]
        if cancel_task:
            for task in tasks:
                if (
                    task is not None
                    and task is not current
                    and not (task is owner and task is tasks[0])
                ):
                    task.cancel()

    # ── Status coalescing (Copilot Chat, #53) ────────────────────────────
    @staticmethod
    def _coalesced_status_key(chat_id: str, status_key: str) -> str:
        return f"status:{chat_id}:{status_key}"

    def _buffer_coalesced_status(
        self,
        *,
        chat_id: str,
        status_key: str,
        content: str,
        inbound: dict[str, Any],
    ) -> SendResult:
        """Append a status line to the per-(chat_id, status_key) buffer and
        (re)arm the debounce watchdog. Distinct lines accumulate so the
        flushed bubble preserves the whole trace; an exact repeat of the
        last line is dropped (retry bookkeeping can fire the same callback
        twice)."""
        key = self._coalesced_status_key(chat_id, status_key)
        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return SendResult(
                success=False,
                error="agent365 status: adapter or chat is disconnecting",
            )
        now = asyncio.get_event_loop().time()
        line = _strip_streaming_cursor(content).strip()[:_MAX_STATUS_LINE_CHARS]
        record = self._own_record_for_outbound(chat_id)
        state = self._coalesced_status.get(key)
        if state is None:
            if record is None:
                return SendResult(
                    success=False,
                    error=f"agent365 status: no turn authority for chat_id={chat_id!r}",
                )
            live_status_count = sum(
                1
                for item in self._coalesced_status.values()
                if str(item.get("chat_id") or "") == str(chat_id)
            )
            generation_count = self._coalesced_generation_count_by_chat.get(chat_id, 0)
            survivor_count = self._coalesced_reply_survivor_count_by_chat.get(chat_id, 0)
            if (
                generation_count + live_status_count + survivor_count
                >= _MAX_COALESCED_REPLY_GENERATIONS_PER_CHAT
            ):
                return SendResult(
                    success=False,
                    error=(f"agent365 status: outbound backlog full for chat_id={chat_id!r}"),
                )
            if (
                len(self._coalesced_replies)
                + len(self._coalesced_status)
                + len(self._coalesced_reply_survivors)
                >= _MAX_COALESCED_REPLY_GENERATIONS
            ):
                return SendResult(
                    success=False,
                    error="agent365 status: global outbound backlog full",
                )
            state = {
                "chat_id": chat_id,
                "lines": [],
                "inbound": copy.deepcopy(record.reply_activity),
                "authority_record": record,
                "opened_ts": now,
                "last_update_ts": now,
                "lifecycle_generation": self._lifecycle_generation,
                "chat_generation": self._chat_generation(chat_id),
            }
            self._coalesced_status[key] = state
        lines = state["lines"]
        if not line or (lines and lines[-1] == line):
            self._ensure_coalesced_status_task(key)
            return SendResult(success=True, message_id=key)
        aggregate_chars = sum(len(str(item)) for item in lines) + len(lines)
        if len(lines) >= _MAX_STATUS_LINES or aggregate_chars + len(line) > self.MAX_MESSAGE_LENGTH:
            return SendResult(
                success=False,
                error="agent365 status: coalesced status buffer full",
            )
        lines.append(line)
        state["last_update_ts"] = now
        self._ensure_coalesced_status_task(key)
        return SendResult(success=True, message_id=key)

    def _ensure_coalesced_status_task(self, key: str) -> None:
        task = self._coalesced_status_tasks.get(key)
        if task is not None and not task.done():
            return
        self._coalesced_status_tasks[key] = asyncio.create_task(self._watch_coalesced_status(key))

    async def _watch_coalesced_status(self, key: str) -> None:
        try:
            while True:
                state = self._coalesced_status.get(key)
                if state is None:
                    return
                loop_now = asyncio.get_event_loop().time()
                last_update_ts = state.get("last_update_ts")
                if not isinstance(last_update_ts, (int, float)):
                    last_update_ts = state.get("opened_ts", loop_now)
                    if not isinstance(last_update_ts, (int, float)):
                        last_update_ts = loop_now
                    state["last_update_ts"] = last_update_ts
                age = loop_now - float(last_update_ts)
                opened_ts = state.get("opened_ts", loop_now)
                if not isinstance(opened_ts, (int, float)):
                    opened_ts = loop_now
                    state["opened_ts"] = opened_ts
                lifetime_remaining = _MAX_STATUS_BUFFER_AGE_SEC - (loop_now - float(opened_ts))
                remaining = min(
                    _STATUS_COALESCE_FLUSH_AFTER_SEC - age,
                    lifetime_remaining,
                )
                if remaining > 0:
                    await asyncio.sleep(remaining)
                    continue
                await self._flush_coalesced_status(key)
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "agent365 coalesced status watchdog failed: key=%s error=%s",
                key,
                e,
            )

    async def _flush_coalesced_status(self, key: str) -> bool:
        """Emit the accumulated status lines as ONE reply bubble, then drop
        the buffer + watchdog. Returns False (and still drops state) on
        empty/incomplete buffers or a send failure — a stale status notice
        must never wedge the buffer.

        Two windows are guarded explicitly:

        - A turn may have *opened* while the burst was settling (a status
          buffered before any reply/stream existed). Re-check active-turn
          state and suppress the bubble rather than interleaving it into
          the active turn — the entry guard only covers calls that arrive
          *after* the turn opened, so the flush must mirror it.
        - A new same-key line may be *appended* during the ``await`` below
          (the watchdog task is suspended here, so ``_ensure_…`` would not
          re-arm). Status lines accumulate, so a dropped line is lost for
          good; re-arm a fresh watchdog for the trailing remainder instead.
        """
        state = self._coalesced_status.get(key)
        if state is None:
            return True
        chat_id = str(state.get("chat_id") or "")
        if (
            state.get("lifecycle_generation") != self._lifecycle_generation
            or state.get("chat_generation") != self._chat_generation(chat_id)
            or self._disconnecting
        ):
            self._drop_coalesced_status_state(key)
            return False
        inbound = state.get("inbound")
        lines = state.get("lines") or []
        content = "\n".join(str(line) for line in lines).strip()
        if not content or not isinstance(inbound, dict):
            self._drop_coalesced_status_state(key)
            return False
        if self._http_client is None or self._bridge_cfg is None:
            logger.warning(
                "agent365 dropping coalesced status while disconnected: chat_id=%s key=%s",
                chat_id,
                key,
            )
            self._drop_coalesced_status_state(key)
            return False
        # A reply/stream that opened while this burst settled must suppress
        # the status — never interleave a status bubble into an active turn
        # (mirrors the entry guard in send_or_update_status).
        if (
            chat_id in self._active_stream_by_chat
            or self._coalesced_generation_count_by_chat.get(chat_id, 0) > 0
        ):
            logger.info(
                "agent365 coalesced status suppressed (turn opened during "
                "debounce): chat_id=%s key=%s",
                chat_id,
                key,
            )
            self._drop_coalesced_status_state(key)
            return False
        sent_count = len(lines)
        origin = state.get("authority_record")
        reply_origin = origin if isinstance(origin, TurnAuthorityRecord) else None
        if reply_origin is None:
            self._drop_coalesced_status_state(key)
            return False
        result = await self._send_reply_activity(
            inbound=inbound,
            content=content,
            log_context="coalesced status",
            reply_origin=reply_origin,
        )
        if (
            self._coalesced_status.get(key) is not state
            or state.get("lifecycle_generation") != self._lifecycle_generation
            or state.get("chat_generation") != self._chat_generation(chat_id)
        ):
            self._drop_coalesced_status_state(key)
            return False
        if not result.success:
            logger.warning(
                "agent365 coalesced status flush failed: chat_id=%s key=%s error=%s",
                chat_id,
                key,
                result.error,
            )
        # If new lines were appended during the send (append-during-flush
        # race), the watchdog task we are running in is suspended, so
        # _ensure_coalesced_status_task could not re-arm. Trim the already
        # sent lines and re-arm a fresh watchdog for the remainder so the
        # trailing line is not silently lost.
        live = self._coalesced_status.get(key)
        if live is state and len(state.get("lines") or []) > sent_count:
            del state["lines"][:sent_count]
            state["last_update_ts"] = asyncio.get_event_loop().time()
            self._rearm_coalesced_status_task(key)
            return result.success
        self._drop_coalesced_status_state(key)
        return result.success

    def _rearm_coalesced_status_task(self, key: str) -> None:
        """Force a fresh watchdog for ``key``. Unlike
        ``_ensure_coalesced_status_task`` this does not early-return when the
        current task is still running — it is called from inside the flush
        (the watchdog task is about to return), so the stale entry must be
        replaced rather than reused."""
        self._coalesced_status_tasks[key] = asyncio.create_task(self._watch_coalesced_status(key))

    def _drop_coalesced_status_state(self, key: str) -> None:
        self._coalesced_status.pop(key, None)
        task = self._coalesced_status_tasks.pop(key, None)
        current = asyncio.current_task()
        if task is not None and task is not current:
            task.cancel()

    async def _send_proactive(self, chat_id: str, content: str) -> SendResult:
        """Slice 19x-b (#4): cron-driven outbound for a chat the gateway
        hasn't seen an inbound for this lifetime.

        Reads the target spec from ``_build_proactive_target_spec``;
        falls cleanly on three conditions:

        - No registry entry → ``no registry entry`` error.
        - Target tagged ``path == "unknown"`` → cannot safely choose
          the Path A user-FIC chain or the Path B BF S2S chain.
        - Adapter not connected (HTTP client / bridge cfg unset) →
          ``adapter not connected`` error.

        Happy path: dispatches token minting through
        ``acquire_reply_token`` against a synthetic activity-shaped
        dict. Path A reads ``recipient`` + ``conversation`` to extract
        the agentic ids; Path B classifies the BF ``serviceUrl`` and
        mints a Bot Framework S2S bearer. Both paths then POST a
        non-reply Activity to
        ``<serviceUrl>/v3/conversations/<conv_id>/activities`` (the
        ``sendToConversation`` BF endpoint — no ``replyToId``, no
        ``/activities/<id>`` suffix). Returns the new activity id from
        the server response when available.
        """
        target = self._build_proactive_target_spec(chat_id)
        if target is None:
            msg = (
                f"no registry entry for chat_id={chat_id!r} — "
                "cannot reach a chat the bridge has never seen"
            )
            logger.error("agent365 proactive send: %s", msg)
            return SendResult(success=False, error=msg)

        # Slice 19x-d (#4): bump last_used_at — proactive sends are
        # exactly the case where outbound traffic should keep the
        # registry entry warm.
        self._conversations.mark_used(chat_id)

        if target["path"] == "unknown":
            msg = (
                "agent365 proactive send: cannot classify target as "
                "Path A or Path B (no agentic identifiers + serviceUrl "
                f"not on the BF host-suffix allowlist). serviceUrl="
                f"{target['service_url']!r}. This usually means the "
                "registry entry pre-dates #33 path-tag refinement; "
                "re-walk an inbound through /api/messages to refresh."
            )
            logger.error(msg)
            return SendResult(success=False, error=msg)

        if self._http_client is None or self._bridge_cfg is None:
            msg = "agent365 proactive send: adapter not connected"
            logger.error(msg)
            return SendResult(success=False, error=msg)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 proactive send: chat is disconnecting",
            )

        # Synthetic activity-shape for the dispatcher. For Path A the
        # dispatcher reads recipient.agenticAppId/agenticUserId/tenantId;
        # for Path B it reads serviceUrl host suffix. Include both so
        # the dispatcher can route without re-walking the registry.
        token_input = {
            "recipient": dict(target["from"]),  # outbound sender = agentic identity
            "conversation": {
                "id": target["conversation_id"],
                "tenantId": target["tenant_id"],
            },
            "serviceUrl": target["service_url"],
        }

        bridge = _import_bridge()
        try:
            token, _path = await self._await_outbound(
                chat_id,
                bridge.acquire_reply_token(
                    client=client,
                    cfg=self._bridge_cfg,
                    activity=token_input,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=target.get("validated_path"),  # L4 (#100)
                ),
            )
        except Exception as e:
            logger.error("agent365 proactive token mint failed: %s", e)
            return SendResult(success=False, error=f"token: {e}")
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 proactive send: adapter lifecycle changed",
            )

        activity = {
            "type": "message",
            "from": dict(target["from"]),
            "recipient": dict(target["recipient"]),
            "conversation": {"id": target["conversation_id"]},
            "text": content,
            # #73(a): proactive sends are AI-generated content too.
            "entities": [dict(bridge.AI_GENERATED_CONTENT_ENTITY)],
        }
        service_url = target["service_url"].rstrip("/")
        url = _conversations_activities_url(service_url, target["conversation_id"])

        from hermes_a365.outbound_retry import (
            OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC,
            OUTBOUND_DEFAULT_MAX_ATTEMPTS,
            request_with_outbound_retry,
        )

        async def _post_once(timeout_sec: float) -> Any:
            return await client.post(
                url,
                json=activity,
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout_sec,
            )

        try:
            resp = await self._await_outbound(
                chat_id,
                request_with_outbound_retry(
                    _post_once,
                    call_site="adapter._send_proactive",
                    max_attempts=OUTBOUND_DEFAULT_MAX_ATTEMPTS,
                    total_budget_sec=OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC,
                ),
            )
        except Exception as e:
            logger.error("agent365 proactive POST failed: %s", e)
            return SendResult(success=False, error=f"post: {e}")
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 proactive send: adapter lifecycle changed",
            )
        if resp is None:
            return SendResult(
                success=False,
                error="proactive POST: outbound budget exhausted",
            )

        # httpx raises on .raise_for_status; do the same shape but avoid
        # hard-coupling to httpx specifics (the tests use MagicMock).
        status = getattr(resp, "status_code", None)
        if status is not None and not (200 <= int(status) < 300):
            msg = f"proactive POST returned status={status}"
            logger.error("agent365 proactive: %s", msg)
            return SendResult(success=False, error=msg)

        new_id = ""
        try:
            body = resp.json() if callable(getattr(resp, "json", None)) else None
            if isinstance(body, dict):
                new_id = str(body.get("id") or "")
        except Exception:
            # Server may return empty body — that's fine.
            pass

        self._remember_bot_reply(new_id, conversation_id=str(chat_id))
        return SendResult(success=True, message_id=new_id)

    async def _send_stream_start(
        self,
        *,
        chat_id: str,
        content: str,
        inbound: dict[str, Any],
        validated_path: str | None = None,
        finalize: bool = False,
        reply_to: Any | None = None,
        authority_record: TurnAuthorityRecord | None = None,
    ) -> SendResult | None:
        """Slice 19s-bis: open a new BF stream from ``send()``.

        Returns the captured ``bf_stream_id`` as ``SendResult.message_id``
        so subsequent ``edit_message`` calls — which Hermes drives with
        whatever ``message_id`` we return — find the stream state by the
        same chat-scoped key in ``self._streams``.

        Returns ``None`` on stream-start failure so ``send()`` can fall
        back to a non-streaming activity rather than dropping the reply.

        ``finalize=True`` (#161) is a short or single-chunk reply: Hermes
        has already marked the send final (``notify``, no ``expect_edits``).
        After the 201, this posts ``streamType=final`` and returns success
        only when that final activity is accepted. A streaming start alone
        is not success — Teams keeps the Stop button until the final lands.
        """
        record = authority_record or self._own_record_for_outbound(chat_id)
        inbound = self._inbound_for_record(record, chat_id)
        if inbound is None:
            return SendResult(
                success=False,
                error=f"agent365 stream-start: no turn authority for chat_id={chat_id!r}",
            )
        bridge = _import_bridge()
        conv = inbound.get("conversation") or {}
        service_url = str(inbound.get("serviceUrl") or "").rstrip("/")
        conv_id = conv.get("id")
        if not service_url or not conv_id:
            return None
        path_at_open = (
            validated_path
            if validated_path is not None
            else self._validated_path_for(chat_id)
        )
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if client is None or not self._lifecycle_is_current(generation, client):
            return SendResult(
                success=False,
                error="agent365 stream-start: adapter not connected",
            )

        activity = {
            "type": "typing",
            # Strip the streaming cursor — see _strip_streaming_cursor
            # docstring for why this matters for BF's prefix-match rule.
            "text": _strip_streaming_cursor(content),
            "from": inbound.get("recipient") or {},
            "recipient": inbound.get("from") or {},
            "conversation": conv,
            "entities": [
                {
                    "type": "streaminfo",
                    "streamType": "streaming",
                    "streamSequence": 1,
                },
                dict(bridge.AI_GENERATED_CONTENT_ENTITY),
            ],
        }
        url = _conversations_activities_url(service_url, conv_id)
        try:
            token, _path = await self._await_outbound(
                chat_id,
                bridge.acquire_reply_token(
                    client=client,
                    cfg=self._bridge_cfg,
                    activity=inbound,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=(
                        validated_path
                        if validated_path is not None
                        else self._validated_path_for_inbound(inbound)
                    ),  # L4 (#100)
                ),
            )
            if not self._lifecycle_is_current(
                generation, client
            ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                return SendResult(
                    success=False,
                    error="agent365 stream-start: adapter lifecycle changed",
                )
            resp = await self._await_outbound(
                chat_id,
                client.post(
                    url,
                    json=activity,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=15.0,
                ),
            )
        except Exception as e:
            self._log_personal_stream_edit_failure(
                phase="stream-start",
                chat_id=chat_id,
                message_id="",
                finalize=finalize,
                http_status="none",
                bf_error_code="",
                bf_error_body=str(e),
                attempt=1,
            )
            return None

        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 stream-start: adapter lifecycle changed",
            )

        if resp.status_code != 201:
            code, body = self._bf_error_parts(resp)
            self._log_personal_stream_edit_failure(
                phase="stream-start",
                chat_id=chat_id,
                message_id="",
                finalize=finalize,
                http_status=resp.status_code,
                bf_error_code=code,
                bf_error_body=body,
                attempt=1,
            )
            return None

        try:
            bf_stream_id = (resp.json() or {}).get("id")
        except Exception:
            bf_stream_id = None
        if not bf_stream_id:
            logger.warning("agent365 stream-start 201 without id; falling back")
            return None
        bf_stream_id = str(bf_stream_id)
        self._remember_bot_reply(bf_stream_id, conversation_id=str(chat_id))

        loop = asyncio.get_event_loop()
        now = loop.time()
        clean_content = _strip_streaming_cursor(content)
        self._streams[(str(chat_id), bf_stream_id)] = {
            "bf_stream_id": bf_stream_id,
            "chat_id": str(chat_id),
            "sequence": 1,
            "last_emit_ts": now,
            "opened_ts": now,
            "finalize_failures": 0,
            "lifecycle_generation": generation,
            "chat_generation": chat_generation,
            "reply_anchor": self._personal_reply_anchor(reply_to, inbound),
            "authority_record": record,
            "validated_path": path_at_open,
            # Track last-sent content so auto-finalize-stale-stream has
            # something non-empty to POST as the close (BF rejects
            # empty-text final activities with 400 BadSyntax).
            "last_content": clean_content,
            "last_accepted_content": clean_content,
        }
        self._active_stream_by_chat[chat_id] = bf_stream_id
        if not finalize:
            return SendResult(success=True, message_id=bf_stream_id)
        final_result = await self.edit_message(chat_id, bf_stream_id, clean_content, finalize=True)
        if final_result.success:
            return SendResult(
                success=True,
                message_id=str(final_result.message_id or bf_stream_id),
            )
        return final_result

    async def _post_activity(self, *, inbound: dict[str, Any], activity: dict[str, Any]) -> None:
        """POST a fresh activity (not a reply) to the inbound's
        serviceUrl. Used by ``send_typing``. Reuses ``send_reply``'s
        outbound user-FIC token chain via the bridge module."""
        bridge = _import_bridge()
        if self._http_client is None or self._bridge_cfg is None:
            raise RuntimeError("agent365: adapter not connected")
        service_url = str(inbound.get("serviceUrl") or "").rstrip("/")
        conv_id = (inbound.get("conversation") or {}).get("id")
        if not service_url or not conv_id:
            raise RuntimeError("agent365 _post_activity: serviceUrl / conversation.id missing")
        chat_id = str(conv_id)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if not self._chat_lifecycle_is_current(chat_id, chat_generation):
            raise RuntimeError("agent365: chat is disconnecting")
        url = _conversations_activities_url(service_url, conv_id)
        token, _path = await self._await_outbound(
            chat_id,
            bridge.acquire_reply_token(
                client=client,
                cfg=self._bridge_cfg,
                activity=inbound,
                fmi_cache=self._fmi_cache,
                user_cache=self._user_cache,
                bf_cache=self._bf_token_cache,
                validated_path=self._validated_path_for_inbound(inbound),  # L4 (#100)
            ),
        )
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            raise RuntimeError("agent365: adapter lifecycle changed")
        from hermes_a365.outbound_retry import (
            OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC,
            OUTBOUND_TYPING_MAX_ATTEMPTS,
            request_with_outbound_retry,
        )

        async def _post_once(timeout_sec: float) -> Any:
            return await client.post(
                url,
                json=activity,
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout_sec,
            )

        resp = await self._await_outbound(
            chat_id,
            request_with_outbound_retry(
                _post_once,
                call_site="adapter._post_activity",
                max_attempts=OUTBOUND_TYPING_MAX_ATTEMPTS,
                allow_transient_5xx=False,
                total_budget_sec=OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC,
            ),
        )
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            raise RuntimeError("agent365: adapter lifecycle changed")
        if resp is None:
            raise RuntimeError("agent365 _post_activity: outbound budget exhausted")
        if resp.status_code >= 300:
            raise RuntimeError(f"agent365 _post_activity: {resp.status_code} {resp.text[:200]}")

    async def _delete_activity(
        self,
        *,
        inbound: dict[str, Any],
        activity_id: str,
        chat_id: str,
        validated_path: str | None,
    ) -> bool:
        """Best-effort DELETE for a conversation activity (#183 FileConsentCard)."""
        activity_id = str(activity_id or "").strip()
        if not activity_id or validated_path is None:
            return False
        if self._http_client is None or self._bridge_cfg is None:
            return False
        service_url = str(inbound.get("serviceUrl") or "").rstrip("/")
        conv = inbound.get("conversation") if isinstance(inbound.get("conversation"), dict) else {}
        conv_id = conv.get("id")
        if not service_url or not conv_id:
            return False
        chat_id = str(chat_id or conv_id)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return False
        url = (
            f"{service_url}/v3/conversations/{quote_path_segment(str(conv_id))}"
            f"/activities/{quote_path_segment(activity_id)}"
        )
        bridge = _import_bridge()
        try:
            token, _path = await self._await_outbound(
                chat_id,
                bridge.acquire_reply_token(
                    client=client,
                    cfg=self._bridge_cfg,
                    activity=inbound,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=validated_path,
                ),
            )
            if not self._lifecycle_is_current(
                generation, client
            ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                return False
            resp = await self._await_outbound(
                chat_id,
                client.delete(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=15.0,
                ),
            )
            if not self._lifecycle_is_current(
                generation, client
            ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                return False
            if 200 <= int(getattr(resp, "status_code", 0) or 0) < 300:
                return True
            logger.warning(
                "agent365 delete_activity HTTP %s activity=%s",
                resp.status_code,
                activity_id[:12],
            )
        except Exception as e:
            logger.warning(
                "agent365 delete_activity failed activity=%s: %s",
                activity_id[:12],
                e,
            )
        return False

    async def _remove_file_consent_card(
        self,
        activity: dict[str, Any],
        *,
        chat_id: str,
        card_activity_id: str,
        validated_path: str | None,
    ) -> None:
        """Remove only the stored FileConsentCard via this request's validated path."""
        if card_activity_id:
            await self._delete_activity(
                inbound=activity,
                activity_id=card_activity_id,
                chat_id=chat_id,
                validated_path=validated_path,
            )

    async def _send_file_consent_decline_notice(
        self, activity: dict[str, Any], *, validated_path: str | None
    ) -> None:
        try:
            await self._send_reply_activity(
                inbound=activity,
                content=_FILE_CONSENT_DECLINED_NOTICE,
                log_context="fileConsent decline",
                validated_path=validated_path,
            )
        except Exception as e:
            logger.warning("agent365 fileConsent decline notice failed: %s", e)

    async def send_or_update_status(
        self,
        chat_id: str,
        status_key: str,
        content: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Render a gateway status/lifecycle callback, collapsing Copilot
        Chat bursts into a single bubble (#53).

        The gateway routes every status callback (retry/fallback traces,
        context-pressure notices, terminal-failure summaries) through this
        method when the adapter implements it
        (``gateway/run.py:_send_or_update_status_coro``); adapters without
        it fall back to plain ``send``. Telegram (issue #30045) edits one
        bubble in place per ``status_key``. Copilot Chat arrives as
        ``groupChat`` and does not visibly render a BF edit (#54
        branch-walk finding), so the edit-in-place trick is unavailable —
        a terminal-failure flush would otherwise render as N raw bubbles.

        Behaviour:

        - **Personal (Teams 1:1) / unknown chat type** → pass straight
          through to ``send`` (identical to the gateway's no-method
          fallback; Path A status behaviour is preserved — #53 discipline
          says do not filter personal status).
        - **Copilot Chat / non-personal** →
            - while a stream or coalesced reply is already active for the
              chat, suppress the status — interleaving a status bubble into
              an active turn is the same CEA-ordering problem ``send``
              already guards against (Copilot Chat would render it as an
              extra bubble);
            - otherwise coalesce: append the line under
              ``(chat_id, status_key)`` and flush one consolidated bubble
              once the burst settles (``_watch_coalesced_status``).
        """
        if not self._agent_turn_lifecycle_is_current():
            return SendResult(
                success=False,
                error="agent365 status: agent turn lifecycle changed",
            )
        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return SendResult(
                success=False,
                error="agent365 status: adapter or chat is disconnecting",
            )
        inbound = self._cached_inbound_for(chat_id)
        conv = (inbound or {}).get("conversation") or {}
        chat_type = str(conv.get("conversationType") or "")

        # Personal / unknown → preserve the gateway's plain-send fallback
        # exactly (this is also the path for chats we have no inbound for).
        #
        # Also fall back to plain send() when no inbound was captured *this
        # lifetime* (slice 19x-e / #27): the coalesce flush always uses
        # replyToActivity against the cached inbound's activity_id, but
        # ``_cached_inbound_for`` reads the persistent registry which survives
        # gateway restarts, so the cached activity_id can be stale. send()'s
        # own gate (``chat_id not in _seen_inbounds_this_lifetime`` → robust
        # ``_send_proactive`` via sendToConversation) is the replyToActivity
        # precondition; a resumed-turn status (built from persisted origin,
        # never through the webhook that populates the lifetime set) would
        # otherwise coalesce into a stale-activity-id reply BF can reject.
        if (
            inbound is None
            or chat_type == "personal"
            or not chat_type
            or chat_id not in self._seen_inbounds_this_lifetime
        ):
            return await self.send(chat_id, content, metadata=metadata)

        # Substantive single notices (``"warn"``) must never be buffered and
        # then silently dropped at flush time when a reply opens during the
        # debounce window. Route them through plain ``send`` so they post
        # immediately when no turn is active, or are CEA-suppressed by send()
        # when one is — same correctness as a transient trace, no silent loss
        # (#53 leading-notice finding). See ``_STATUS_PASS_THROUGH_KEYS``.
        if status_key in _STATUS_PASS_THROUGH_KEYS:
            return await self.send(chat_id, content, metadata=metadata)

        # Non-personal (Copilot Chat). Never interleave a status bubble into
        # an active turn — mirror send()'s reply_to=None suppression.
        if (
            chat_id in self._active_stream_by_chat
            or self._coalesced_generation_count_by_chat.get(chat_id, 0) > 0
        ):
            active = (
                self._active_coalesced_reply_by_chat.get(chat_id)
                or self._active_stream_by_chat.get(chat_id)
                or ""
            )
            logger.info(
                "agent365 status suppressed while turn active: chat_id=%s status_key=%s active=%s",
                chat_id,
                status_key,
                active,
            )
            return SendResult(success=True, message_id=str(active))

        if not (content or "").strip():
            return SendResult(success=True, message_id="")

        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return SendResult(
                success=False,
                error="agent365 status: adapter or chat is disconnecting",
            )
        return self._buffer_coalesced_status(
            chat_id=chat_id,
            status_key=status_key,
            content=content,
            inbound=inbound,
        )

    async def send_typing(self, chat_id: str, metadata: dict[str, Any] | None = None) -> None:
        """Send a BF ``typing`` activity on a personal (Teams 1:1) chat.

        Copilot Chat arrives as ``groupChat``. A typing activity there is
        accepted, but the reply that follows is never rendered and the
        client times out. ``send_typing`` is a no-op unless the cached
        ``conversationType`` is exactly ``personal``.
        """
        if not self._agent_turn_lifecycle_is_current():
            return None
        inbound = self._cached_inbound_for(chat_id)
        if not inbound:
            # No-op: the gateway pulses typing periodically; without
            # a cached inbound we have nowhere to post.
            return None
        conv = inbound.get("conversation") if isinstance(inbound.get("conversation"), dict) else {}
        if str(conv.get("conversationType") or "") != "personal":
            return None
        # #185: BF has no "stop typing" activity. While a personal stream is
        # open, typing is redundant; after ``streamType=final`` Hermes may still
        # pulse until ``on_processing_complete`` — skip those late ticks.
        if (
            chat_id in self._active_stream_by_chat
            or chat_id in self._personal_stream_final_posted
            or chat_id in self._personal_stream_cancelled
        ):
            return None
        # Slice 19x-d (#4): bump last_used_at on typing too.
        self._conversations.mark_used(chat_id)
        typing_activity = {
            "type": "typing",
            "from": inbound.get("recipient") or {},
            "recipient": inbound.get("from") or {},
            "conversation": inbound.get("conversation") or {},
        }
        try:
            await self._post_activity(inbound=inbound, activity=typing_activity)
        except asyncio.CancelledError:
            # Caller cancellation (Hermes ending the progress task at turn
            # end) must leave this task. Swallowing it makes the progress
            # loop retry forever, so cleanup never reaches
            # on_processing_complete. PR #153 F6 only lowered the log for
            # the converted RuntimeError; that log was this bug's symptom,
            # not the fix. Real send_typing failures stay warnings.
            raise
        except Exception as e:
            # Typing failures are best-effort — never raise into the
            # gateway's pulse loop. The converted RuntimeError is only
            # produced when the adapter itself is tearing the chat down.
            if isinstance(e, RuntimeError) and str(e) == "agent365 outbound operation cancelled":
                logger.debug(
                    "agent365 send_typing cancelled during teardown for %s: %s",
                    chat_id,
                    e,
                )
            else:
                logger.warning("agent365 send_typing failed for %s: %s", chat_id, e)
        return None

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Render an Adaptive Card with an Image element + optional
        caption, route through send()'s outbound POST path."""
        if not self._agent_turn_lifecycle_is_current():
            return SendResult(
                success=False,
                error="agent365 send_image: agent turn lifecycle changed",
            )
        bridge = _import_bridge()
        inbound = self._cached_inbound_for(chat_id)
        if not inbound:
            msg = f"agent365 send_image: no cached inbound for {chat_id!r}"
            logger.error(msg)
            return SendResult(success=False, error=msg)
        # Slice 19x-d (#4): bump last_used_at on image outbound.
        self._conversations.mark_used(chat_id)
        if self._http_client is None or self._bridge_cfg is None:
            msg = "agent365 send_image: adapter not connected"
            logger.error(msg)
            return SendResult(success=False, error=msg)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 send_image: chat is disconnecting",
            )
        if chat_id in self._active_stream_by_chat:
            msg = "agent365 send_image: active stream still open"
            logger.warning("%s for %s", msg, chat_id)
            return SendResult(success=False, error=msg)

        body: list[dict[str, Any]] = [{"type": "Image", "url": image_url}]
        if caption:
            body.append({"type": "TextBlock", "text": caption, "wrap": True})
        card = {
            "type": "AdaptiveCard",
            "version": "1.6",
            "body": body,
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        }
        reply = bridge.render_reply_activity(inbound, {"text": "", "card": card})
        try:
            response = await self._await_outbound(
                chat_id,
                bridge.send_reply(
                    inbound=inbound,
                    reply=reply,
                    cfg=self._bridge_cfg,
                    client=client,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    validated_path=self._validated_path_for_inbound(inbound),  # L4 (#100)
                ),
            )
        except Exception as e:
            logger.error("agent365 send_image failed: %s", e)
            return SendResult(success=False, error=str(e))
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 send_image: adapter lifecycle changed",
            )
        self._remember_bot_reply(_connector_activity_id(response), conversation_id=str(chat_id))
        return SendResult(success=True, message_id=str(inbound.get("id") or ""))

    # ── #76c outbound file transfer (FileConsentCard → OneDrive) ───────────

    @staticmethod
    def _reply_with_attachment(
        inbound: dict[str, Any],
        attachment: dict[str, Any],
        *,
        text: str = "",
    ) -> dict[str, Any]:
        """Build a BF ``message`` reply carrying a single non-Adaptive
        attachment (Teams file consent/info cards). Mirrors
        ``bridge.render_reply_activity``'s conversation/recipient/from triple but
        deliberately OMITS the AI-generated-content entity — a file-transfer card
        is a platform affordance, not model output, so #73(a)'s label doesn't
        apply."""
        reply: dict[str, Any] = {
            "type": "message",
            "from": inbound.get("recipient", {}),
            "recipient": inbound.get("from", {}),
            "conversation": inbound.get("conversation", {}),
            "replyToId": inbound.get("id"),
            "attachments": [attachment],
        }
        if text:
            reply["text"] = text
        return reply

    async def _file_text_fallback(
        self,
        chat_id: str,
        file_name: str,
        caption: str,
        reply_to: str | None,
        metadata: dict[str, Any] | None,
    ) -> SendResult:
        """Degrade a file delivery to a plain-text notice (📎 name) via ``send``.
        Used when file consent isn't available: non-personal chats, or no pinned
        tenant host (R3-P1) — so the agent still communicates the file rather than
        offering a consent flow that can't complete."""
        text = f"📎 {file_name}"
        if caption:
            text = f"{caption}\n{text}"
        return await self.send(chat_id=chat_id, content=text, reply_to=reply_to, metadata=metadata)

    async def _send_file_consent(
        self,
        chat_id: str,
        file_path: str,
        caption: str,
        file_name: str,
        *,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """#76c: offer a local file to a Teams 1:1 chat via a FileConsentCard.
        The bytes are NOT sent now — on Accept the user's ``fileConsent/invoke``
        (see ``_handle_file_consent``) carries the OneDrive upload session we PUT
        to. Personal scope only: a non-personal chat (Copilot Chat / group /
        channel) has no file-consent affordance, so it degrades to the base text
        fallback so the agent still communicates the file."""
        if not self._agent_turn_lifecycle_is_current():
            return SendResult(
                success=False,
                error="agent365 send_file: agent turn lifecycle changed",
            )
        inbound = self._cached_inbound_for(chat_id)
        if not inbound:
            msg = f"agent365 send_file: no cached inbound for {chat_id!r}"
            logger.error(msg)
            return SendResult(success=False, error=msg)
        conv = inbound.get("conversation") or {}
        if str(conv.get("conversationType") or "") != "personal":
            logger.info("agent365 send_file: non-personal chat %s → text fallback", chat_id)
            return await self._file_text_fallback(chat_id, file_name, caption, reply_to, metadata)
        # R3-P1: if no tenant host is pinned, file transfer is disabled — degrade
        # to the text fallback BEFORE offering a FileConsentCard that can never
        # complete (the accept-time upload would be refused by the empty
        # allowlist, leaving the user with a dead-end consent flow).
        if not self._file_host_allowlist:
            logger.warning(
                "agent365 send_file: A365_FILE_HOST_ALLOWLIST / "
                "extra.file_host_allowlist unset → text fallback (file transfer "
                "disabled; pin the tenant SharePoint/OneDrive host to enable)"
            )
            return await self._file_text_fallback(chat_id, file_name, caption, reply_to, metadata)
        if self._http_client is None or self._bridge_cfg is None:
            msg = "agent365 send_file: adapter not connected"
            logger.error(msg)
            return SendResult(success=False, error=msg)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 send_file: chat is disconnecting",
            )

        # Path-safety + existence + size via the gateway's shared validator
        # (resolves symlinks, blocks credential/system paths).
        safe_path = self.validate_media_delivery_path(file_path)
        if safe_path is None:
            msg = f"agent365 send_file: unsafe or missing path for {file_name!r}"
            logger.warning(msg)
            return SendResult(success=False, error=msg)
        # R2-P2: read the offered bytes ONCE through a bounded descriptor and bind
        # the consent to their SHA-256, so the accept-time upload can prove it is
        # sending exactly the content the user consented to. A same-size
        # replacement or a post-offer grow is caught by the digest / bound, not a
        # bare getsize() (which the TOCTOU exploited).
        offered = _read_file_bounded(safe_path, _MAX_OUTBOUND_FILE_BYTES)
        if offered is None:
            msg = f"agent365 send_file: unreadable or over-cap file for {file_name!r}"
            logger.warning(msg)
            return SendResult(success=False, error=msg)
        size = len(offered)
        if size <= 0:
            msg = f"agent365 send_file: empty file for {file_name!r}"
            logger.warning(msg)
            return SendResult(success=False, error=msg)
        digest = hashlib.sha256(offered).hexdigest()

        self._conversations.mark_used(chat_id)
        consent_id = uuid.uuid4().hex
        card = {
            "contentType": _FILE_CONSENT_CONTENT_TYPE,
            "name": file_name,
            "content": {
                "description": caption or file_name,
                "sizeInBytes": size,
                "acceptContext": {"consentId": consent_id},
                "declineContext": {"consentId": consent_id},
            },
        }
        reply = self._reply_with_attachment(inbound, card)
        try:
            response = await self._await_outbound(
                chat_id,
                _import_bridge().send_reply(
                    inbound=inbound,
                    reply=reply,
                    cfg=self._bridge_cfg,
                    client=client,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=self._validated_path_for_inbound(inbound),  # L4 (#100)
                ),
            )
        except Exception as e:
            logger.error("agent365 send_file consent card failed: %s", e)
            return SendResult(success=False, error=str(e))
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return SendResult(
                success=False,
                error="agent365 send_file: adapter lifecycle changed",
            )
        # Record the pending upload only AFTER the card is accepted by BF — a
        # failed send leaves no consent the user can act on.
        #
        # Security model (Review-F2 / R2-P1): the primary boundary is the
        # unguessable single-use ``consent_id`` (uuid4, minted here, sent ONLY in
        # this card to this conversation, popped once) presented by a
        # JWT-validated platform caller. The stored conversation/user/serviceUrl
        # are body-derived and are checked at accept as *consistency*
        # defence-in-depth, NOT as authenticated identity (BF service tokens carry
        # no end-user claim — see ``_handle_file_consent``). ``sha256`` binds the
        # accept to the exact offered content.
        self._pending_file_uploads[consent_id] = {
            "path": safe_path,
            "name": file_name,
            "size": size,
            "sha256": digest,
            "card_activity_id": _connector_activity_id(response),
            "conversation_id": str(conv.get("id") or ""),
            "user_id": str((inbound.get("from") or {}).get("id") or ""),
            "service_url": str(inbound.get("serviceUrl") or ""),
            "validated_path": self._validated_path_for_inbound(inbound),
            "lifecycle_generation": generation,
            "chat_generation": chat_generation,
            "created_at": time.time(),
        }
        _bound_map(self._pending_file_uploads)
        return SendResult(success=True, message_id=consent_id)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: str | None = None,
        file_name: str | None = None,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SendResult:
        """#76c: deliver a local file to a Teams 1:1 chat as a downloadable
        attachment via the FileConsentCard → OneDrive flow. Non-personal chats
        degrade to the base text fallback."""
        name = file_name or os.path.basename(file_path) or "file"
        return await self._send_file_consent(
            chat_id,
            file_path,
            caption or "",
            name,
            reply_to=reply_to,
            metadata=metadata,
        )

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SendResult:
        """#76c: deliver a local image file to a Teams 1:1 chat as a downloadable
        attachment (FileConsentCard → OneDrive). Unlike ``send_image`` (URL →
        inline Adaptive Card), this hands over the actual bytes. Non-personal →
        text fallback."""
        name = os.path.basename(image_path) or "image"
        return await self._send_file_consent(
            chat_id,
            image_path,
            caption or "",
            name,
            reply_to=reply_to,
            metadata=metadata,
        )

    def _post_ack_outbound_task_done(self, task: asyncio.Task[Any]) -> None:
        self._file_consent_upload_tasks.discard(task)
        if task.cancelled():
            logger.debug("agent365 post-ack outbound task cancelled")
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("agent365 post-ack outbound task failed: %s", exc)

    def _spawn_file_consent_post_ack(self, coro: Awaitable[None], *, label: str) -> None:
        async def _runner() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("agent365 fileConsent post-ack %s failed: %s", label, exc)

        task = asyncio.create_task(_runner())
        self._file_consent_upload_tasks.add(task)
        task.add_done_callback(self._post_ack_outbound_task_done)

    def _spawn_slash_confirm_followup(self, conv_id: str, coro: Awaitable[None]) -> None:
        async def _runner() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("agent365 slash_confirm follow-up post failed: %s", exc)

        task = asyncio.create_task(_runner())
        self._file_consent_upload_tasks.add(task)
        if conv_id:
            self._slash_confirm_followup_tasks_by_chat.setdefault(conv_id, set()).add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._post_ack_outbound_task_done(t)
            if not conv_id:
                return
            tasks = self._slash_confirm_followup_tasks_by_chat.get(conv_id)
            if tasks is None:
                return
            tasks.discard(t)
            if not tasks:
                self._slash_confirm_followup_tasks_by_chat.pop(conv_id, None)

        task.add_done_callback(_done)

    def _file_consent_pending_matches_activity(
        self, activity: dict[str, Any], pending: dict[str, Any]
    ) -> bool:
        pending_chat_id = str(pending.get("conversation_id") or "")
        if (
            self._disconnecting
            or pending.get("lifecycle_generation") != self._lifecycle_generation
            or pending.get("chat_generation") != self._chat_generation(pending_chat_id)
        ):
            return False
        act_conv = str((activity.get("conversation") or {}).get("id") or "")
        act_user = str((activity.get("from") or {}).get("id") or "")
        act_surl = str(activity.get("serviceUrl") or "")
        if (
            act_conv != pending.get("conversation_id")
            or act_user != pending.get("user_id")
            or act_surl != pending.get("service_url")
        ):
            return False
        return time.time() - float(pending.get("created_at") or 0.0) <= _PENDING_UPLOAD_TTL_SEC

    def _file_consent_pending_live_context_mismatch(
        self, activity: dict[str, Any], pending: dict[str, Any]
    ) -> bool:
        """True when the pending entry is live but the invoke names another user/chat."""
        pending_chat_id = str(pending.get("conversation_id") or "")
        if (
            self._disconnecting
            or pending.get("lifecycle_generation") != self._lifecycle_generation
            or pending.get("chat_generation") != self._chat_generation(pending_chat_id)
        ):
            return False
        if time.time() - float(pending.get("created_at") or 0.0) > _PENDING_UPLOAD_TTL_SEC:
            return False
        act_conv = str((activity.get("conversation") or {}).get("id") or "")
        act_user = str((activity.get("from") or {}).get("id") or "")
        act_surl = str(activity.get("serviceUrl") or "")
        return (
            act_conv != pending.get("conversation_id")
            or act_user != pending.get("user_id")
            or act_surl != pending.get("service_url")
        )

    async def _handle_file_consent(
        self, activity: dict[str, Any], *, validated_path: str | None
    ) -> invoke.InvokeResponse:
        """#76c: handle a ``fileConsent/invoke`` — the user's Accept/Decline on a
        FileConsentCard we sent. On Accept: PUT the file bytes to the OneDrive
        upload session, then confirm with a FileInfoCard. On Decline / unknown
        consent: ack without uploading. ALWAYS returns a 200 InvokeResponse —
        Teams renders a non-200 as an upload-failure banner, and the outcome here
        (uploaded, declined, or lost-to-restart) is not a protocol error.

        The pending entry is popped BEFORE the upload, so a BF retry of the same
        invoke acks idempotently rather than uploading the file twice."""
        value = activity.get("value")
        value = value if isinstance(value, dict) else {}
        action = str(value.get("action") or "")
        context = value.get("context")
        context = context if isinstance(context, dict) else {}
        consent_id = str(context.get("consentId") or "")
        pending = self._pending_file_uploads.get(consent_id)
        consent_chat_id = str((activity.get("conversation") or {}).get("id") or "")
        if pending is not None and (
            consent_chat_id != pending.get("conversation_id")
            or str((activity.get("from") or {}).get("id") or "") != pending.get("user_id")
            or str(activity.get("serviceUrl") or "") != pending.get("service_url")
        ):
            return invoke.empty_invoke_ack()

        async def _remove_consent_card() -> None:
            await self._remove_file_consent_card(
                activity,
                chat_id=consent_chat_id,
                card_activity_id=str((pending or {}).get("card_activity_id") or ""),
                validated_path=validated_path,
            )

        def _schedule_remove_consent_card(*, label: str) -> None:
            self._spawn_file_consent_post_ack(_remove_consent_card(), label=label)

        if action != "accept":
            logger.info("agent365 fileConsent action=%s consent=%s", action, consent_id[:8])
            if action == "decline":
                if pending is None:
                    return invoke.empty_invoke_ack()
                if self._file_consent_pending_matches_activity(activity, pending):
                    send_decline_notice = (
                        consent_id and consent_id not in self._file_consent_decline_notified
                    )
                    if send_decline_notice:
                        self._file_consent_decline_notified.add(consent_id)

                    async def _decline_followup() -> None:
                        await _remove_consent_card()
                        if send_decline_notice:
                            await self._send_file_consent_decline_notice(
                                activity, validated_path=validated_path
                            )

                    self._spawn_file_consent_post_ack(_decline_followup(), label="decline")
                    self._pending_file_uploads.pop(consent_id, None)
                    return invoke.empty_invoke_ack()
                if self._file_consent_pending_live_context_mismatch(activity, pending):
                    return invoke.empty_invoke_ack()
                _schedule_remove_consent_card(label="expired_lifecycle")
                return invoke.empty_invoke_ack()
            return invoke.empty_invoke_ack()
        if pending is None:
            # Consent we don't know about — restart dropped the in-memory map, a
            # replay, or a spoofed id. Ack without uploading. A Bot Framework
            # retry lands here after the pending entry was popped; the wire is
            # the same empty ack serve returns for a deduped invoke (#132).
            logger.warning("agent365 fileConsent accept for unknown consent=%s", consent_id[:8])
            return invoke.empty_invoke_ack()

        pending_chat_id = str(pending.get("conversation_id") or "")
        if not self._file_consent_pending_matches_activity(activity, pending):
            logger.warning(
                "agent365 fileConsent accept for expired lifecycle consent=%s",
                consent_id[:8],
            )
            _schedule_remove_consent_card(label="expired_lifecycle")
            return invoke.InvokeResponse(status=200, body={})

        # Review-F2 / R2-P1 — capability model, not authenticated-user check.
        upload_info = value.get("uploadInfo")
        upload_info = upload_info if isinstance(upload_info, dict) else {}
        upload_url = str(upload_info.get("uploadUrl") or "")
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(pending_chat_id)
        client = self._http_client
        if (
            not upload_url
            or client is None
            or not self._lifecycle_is_current(generation, client)
            or not self._chat_lifecycle_is_current(pending_chat_id, chat_generation)
        ):
            logger.warning("agent365 fileConsent accept missing uploadUrl/client")
            _schedule_remove_consent_card(label="missing_upload_url")
            return invoke.InvokeResponse(status=200, body={})
        # R2-P1: only POST bytes to an EXACT configured tenant SharePoint/OneDrive
        # host — a `*.sharepoint.com` suffix would accept an attacker-owned tenant's
        # upload session (customer-registrable zone). Empty allowlist ⇒ refuse.
        if not _is_allowed_file_host(upload_url, self._file_host_allowlist):
            logger.warning(
                "agent365 fileConsent uploadUrl not on the configured tenant host "
                "allowlist; refused (%.60s)",
                upload_url,
            )
            _schedule_remove_consent_card(label="upload_host_denied")
            return invoke.InvokeResponse(status=200, body={})

        # Re-validate the path (may have been removed since the offer).
        safe_path = self.validate_media_delivery_path(str(pending.get("path") or ""))
        if safe_path is None:
            logger.warning("agent365 fileConsent accept: file no longer available")
            _schedule_remove_consent_card(label="file_unavailable")
            return invoke.InvokeResponse(status=200, body={})
        # R2-P2: read the current bytes ONCE through a bounded descriptor, then
        # verify size + SHA-256 against the offer. A file that grew past the cap,
        # shrank, or was swapped for same-size different content since the offer is
        # rejected — the bytes we upload are provably the ones the user consented
        # to, closing the getsize()-then-read TOCTOU.
        data = _read_file_bounded(safe_path, _MAX_OUTBOUND_FILE_BYTES)
        if data is None:
            logger.warning("agent365 fileConsent: file unreadable or over-cap at accept")
            _schedule_remove_consent_card(label="file_unreadable")
            return invoke.InvokeResponse(status=200, body={})
        size = len(data)
        if size <= 0 or size != int(pending.get("size") or -1):
            logger.warning("agent365 fileConsent: size changed since offer")
            _schedule_remove_consent_card(label="size_mismatch")
            return invoke.InvokeResponse(status=200, body={})
        if hashlib.sha256(data).hexdigest() != pending.get("sha256"):
            logger.warning("agent365 fileConsent: content changed since offer (digest)")
            _schedule_remove_consent_card(label="digest_mismatch")
            return invoke.InvokeResponse(status=200, body={})
        if self._pending_file_uploads.pop(consent_id, None) is not pending:
            logger.warning(
                "agent365 fileConsent accept lost pending entry consent=%s",
                consent_id[:8],
            )
            _schedule_remove_consent_card(label="pending_lost")
            return invoke.InvokeResponse(status=200, body={})
        upload_task = asyncio.create_task(
            self._run_file_consent_upload_accept(
                activity=activity,
                validated_path=validated_path,
                pending=pending,
                upload_info=upload_info,
                upload_url=upload_url,
                data=data,
                size=size,
                consent_id=consent_id,
                pending_chat_id=pending_chat_id,
                generation=generation,
                chat_generation=chat_generation,
                client=client,
                remove_consent_card=_remove_consent_card,
            )
        )
        self._file_consent_upload_tasks.add(upload_task)
        upload_task.add_done_callback(self._post_ack_outbound_task_done)
        return invoke.InvokeResponse(status=200, body={})

    async def _drain_file_consent_upload_tasks(self) -> None:
        """Wait for post-ack file-consent upload tasks (tests and shutdown)."""
        for _ in range(200):
            if not self._file_consent_upload_tasks:
                return
            tasks = list(self._file_consent_upload_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)

    async def _run_file_consent_upload_accept(
        self,
        *,
        activity: dict[str, Any],
        validated_path: str | None,
        pending: dict[str, Any],
        upload_info: dict[str, Any],
        upload_url: str,
        data: bytes,
        size: int,
        consent_id: str,
        pending_chat_id: str,
        generation: int,
        chat_generation: int,
        client: Any,
        remove_consent_card: Any,
    ) -> None:
        """Upload bytes and post the FileInfoCard off the invoke ack path."""
        from hermes_a365.outbound_retry import (
            OUTBOUND_DEFAULT_MAX_ATTEMPTS,
            OUTBOUND_FILE_UPLOAD_TOTAL_BUDGET_SEC,
            OUTBOUND_ONEDRIVE_UPLOAD_ATTEMPT_TIMEOUT_SEC,
            request_with_outbound_retry,
        )

        async def _put_once(timeout_sec: float) -> Any:
            return await client.put(
                upload_url,
                content=data,
                headers={
                    "Content-Length": str(size),
                    "Content-Range": f"bytes 0-{size - 1}/{size}",
                },
                timeout=timeout_sec,
                follow_redirects=False,
            )

        try:
            put_resp = await self._await_outbound(
                pending_chat_id,
                request_with_outbound_retry(
                    _put_once,
                    call_site="adapter._handle_file_consent.upload",
                    max_attempts=OUTBOUND_DEFAULT_MAX_ATTEMPTS,
                    allow_transient_5xx=True,
                    total_budget_sec=OUTBOUND_FILE_UPLOAD_TOTAL_BUDGET_SEC,
                    attempt_timeout_sec=OUTBOUND_ONEDRIVE_UPLOAD_ATTEMPT_TIMEOUT_SEC,
                ),
            )
            if put_resp is None:
                logger.error("agent365 fileConsent upload: outbound budget exhausted")
                await remove_consent_card()
                return
            status_code = int(getattr(put_resp, "status_code", 0) or 0)
            if status_code < 200 or status_code >= 300:
                logger.error("agent365 fileConsent upload HTTP %s", status_code)
                await remove_consent_card()
                return
        except Exception as e:
            logger.error("agent365 fileConsent upload failed: %s", e)
            await remove_consent_card()
            return

        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(pending_chat_id, chat_generation):
            logger.warning(
                "agent365 fileConsent upload completed after lifecycle change consent=%s",
                consent_id[:8],
            )
            await remove_consent_card()
            return

        await remove_consent_card()

        info_card = {
            "contentType": _FILE_INFO_CONTENT_TYPE,
            "contentUrl": upload_info.get("contentUrl"),
            "name": upload_info.get("name") or pending.get("name"),
            "content": {
                "uniqueId": upload_info.get("uniqueId"),
                "fileType": upload_info.get("fileType"),
            },
        }
        try:
            reply = self._reply_with_attachment(activity, info_card)
            response = await self._await_outbound(
                pending_chat_id,
                _import_bridge().send_reply(
                    inbound=activity,
                    reply=reply,
                    cfg=self._bridge_cfg,
                    client=client,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=validated_path,
                ),
            )
            self._remember_bot_reply(
                _connector_activity_id(response),
                conversation_id=str(pending_chat_id),
            )
        except Exception as e:
            logger.warning("agent365 fileConsent info card failed: %s", e)

        logger.info("agent365 fileConsent uploaded %d bytes consent=%s", size, consent_id[:8])

    # ── #80 Teams messageReaction + #73(c) feedback correlation ───────────

    def _remember_bot_reply(self, message_id: str, *, conversation_id: str) -> None:
        """Record an outbound activity id this process created.

        Teams delivers ``messageReaction`` with ``replyToId`` set to that
        activity. Ids we did not create are ignored. The map shares the
        feedback correlator's cap and is cleared on disconnect and when the
        chat is torn down.
        """
        message_id = str(message_id or "").strip()
        conversation_id = str(conversation_id or "").strip()
        if (
            not message_id
            or not conversation_id
            or len(message_id) > 2048
            or len(conversation_id) > 2048
        ):
            return
        tenant_id = self.tenant_id.strip().lower()
        if not tenant_id:
            return
        self._bot_reply_ids.pop(message_id, None)
        self._bot_reply_ids[message_id] = {
            "conversation_id": conversation_id,
            "tenant_id": tenant_id,
        }
        _bound_map(self._bot_reply_ids)

    def _record_native_reaction(
        self,
        message_id: str,
        *,
        action: str,
        identity: str,
        conversation_id: str,
        user_id: str,
    ) -> bool:
        """Merge one add/remove into the #73 feedback record for ``message_id``.

        An existing thumbs-feedback record is updated in place. A record that
        already belongs to a different conversation is left untouched.
        Returns False when the write did not stick (cap eviction or mismatch).
        """
        existing = self._feedback_by_message_id.get(message_id)
        if existing is not None:
            existing_conv = str(existing.get("conversation_id") or "")
            if existing_conv and existing_conv != conversation_id:
                return False
        rec = self._feedback_by_message_id.pop(message_id, None)
        if rec is None:
            rec = {
                "reaction": None,
                "feedback": None,
                "conversation_id": conversation_id,
                "user_oid": user_id,
            }
        elif not str(rec.get("conversation_id") or ""):
            rec["conversation_id"] = conversation_id
        native = rec.get("native_reactions")
        if not isinstance(native, dict):
            native = {}
            rec["native_reactions"] = native
        bucket = native.get(user_id)
        if not isinstance(bucket, dict):
            bucket = {}
            native[user_id] = bucket
        # Refresh insertion order so the latest action is the newest slot.
        bucket.pop(identity, None)
        bucket[identity] = {"action": action, "type": identity}
        while self._native_reaction_slots(native) > _MAX_NATIVE_REACTIONS_PER_MESSAGE:
            oldest_user = next(iter(native))
            oldest_bucket = native.get(oldest_user)
            if not isinstance(oldest_bucket, dict) or not oldest_bucket:
                native.pop(oldest_user, None)
                continue
            oldest_bucket.pop(next(iter(oldest_bucket)))
            if not oldest_bucket:
                native.pop(oldest_user, None)
        self._feedback_by_message_id[message_id] = rec
        _bound_feedback_map(self._feedback_by_message_id)
        stored = self._feedback_by_message_id.get(message_id)
        if not isinstance(stored, dict):
            return False
        stored_native = stored.get("native_reactions")
        if not isinstance(stored_native, dict):
            return False
        stored_bucket = stored_native.get(user_id)
        if not isinstance(stored_bucket, dict):
            return False
        slot = stored_bucket.get(identity)
        return isinstance(slot, dict) and slot.get("action") == action

    @staticmethod
    def _native_reaction_slots(native: dict[str, Any]) -> int:
        total = 0
        for bucket in native.values():
            if isinstance(bucket, dict):
                total += len(bucket)
        return total

    async def _handle_message_reaction(
        self, activity: dict[str, Any], *, authorized_sender_id: str
    ) -> Any:
        """Record a Teams ``messageReaction`` and emit Hermes reaction events.

        Runs only after the route's serviceUrl, JWT, end-user, and replay
        gates. The body tenant is checked here and fails closed. A reaction
        is stored on the #73 feedback record only when ``replyToId`` is a
        reply this process sent in the same conversation. When
        ``extra.reactions_dispatch_agent_turn`` is true (default false),
        Hermes' reaction convention (Feishu / Telegram) delivers
        ``reaction:added:<identity>`` / ``reaction:removed:<identity>`` as
        an agent turn; otherwise reactions are recorded only. Malformed,
        cross-tenant, replayed, and unrelated
        reactions do not write a feedback record.

        Edits, soft-delete, and undelete are #122 and are not handled here.
        A live Teams round trip is still required on the #116 / #89 walks.
        """
        from fastapi import HTTPException
        from fastapi.responses import JSONResponse

        tenants = _message_reaction_tenant_ids(activity)
        configured = self.tenant_id.strip().lower()
        if tenants and tenants != {configured}:
            logger.warning("agent365 messageReaction rejected reason=cross-tenant")
            raise HTTPException(status_code=403, detail="cross-tenant activity")

        reason = self._message_reaction_reject_reason(
            activity, authorized_sender_id=authorized_sender_id, configured=configured
        )
        if reason is not None:
            logger.info("agent365 messageReaction acked reason=%s", reason)
            return JSONResponse({"status": "acked", "reason": reason})

        conv = activity.get("conversation")
        conv_id = str(conv.get("id") or "").strip() if isinstance(conv, dict) else ""
        reply_to = str(activity.get("replyToId") or "").strip()
        user_id = (authorized_sender_id or "").strip()
        changes = _message_reaction_changes(activity) or []
        for action, identity in changes:
            self._record_native_reaction(
                reply_to,
                action=action,
                identity=identity,
                conversation_id=conv_id,
                user_id=user_id,
            )
            logger.info(
                "agent365 messageReaction %s type=%s msg=%s",
                action,
                identity,
                reply_to[:16],
            )
        applied = self._stored_reaction_changes(reply_to, user_id, changes)
        if not applied:
            return JSONResponse({"status": "acked", "reason": "unrelated"})
        if self._reactions_dispatch_agent_turn:
            await self._dispatch_reaction_events(activity, applied, authorized_sender_id=user_id)
        return JSONResponse({"status": "acked", "reactions": len(applied)})

    def _stored_reaction_changes(
        self,
        message_id: str,
        user_id: str,
        changes: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        """Changes from this activity that are still the stored action.

        A later add/remove of the same identity in the same activity replaces
        the slot, and the per-message cap can drop the oldest slot. Only the
        surviving action is emitted, so the agent turn matches the record.
        """
        stored = self._feedback_by_message_id.get(message_id)
        native = stored.get("native_reactions") if isinstance(stored, dict) else None
        bucket = native.get(user_id) if isinstance(native, dict) else None
        if not isinstance(bucket, dict):
            return []
        last_index: dict[str, int] = {}
        for index, (_action, identity) in enumerate(changes):
            last_index[identity] = index
        applied: list[tuple[str, str]] = []
        for index, (action, identity) in enumerate(changes):
            if last_index.get(identity) != index:
                continue
            slot = bucket.get(identity)
            if isinstance(slot, dict) and slot.get("action") == action:
                applied.append((action, identity))
        return applied

    def _message_reaction_reject_reason(
        self,
        activity: dict[str, Any],
        *,
        authorized_sender_id: str,
        configured: str,
    ) -> str | None:
        """``malformed`` / ``ignored`` / ``unrelated``, or None when it may be stored.

        Cross-tenant is decided by the caller before this runs. This method
        does not write.
        """
        if str(activity.get("channelId") or "") != "msteams":
            return "ignored"
        if not configured or _message_reaction_tenant_ids(activity) != {configured}:
            return "malformed"
        conv = activity.get("conversation")
        if not isinstance(conv, dict):
            return "malformed"
        conv_id = conv.get("id")
        if not isinstance(conv_id, str) or not conv_id.strip():
            return "malformed"
        conv_id = conv_id.strip()
        reply_to = activity.get("replyToId")
        if not isinstance(reply_to, str) or not reply_to.strip():
            return "malformed"
        reply_to = reply_to.strip()
        if len(reply_to) > 2048 or len(conv_id) > 2048:
            return "malformed"
        user_id = (authorized_sender_id or "").strip()
        if not user_id or len(user_id) > _MAX_REACTION_USER_CHARS:
            return "malformed"
        if _message_reaction_changes(activity) is None:
            return "malformed"
        meta = self._bot_reply_ids.get(reply_to)
        if not isinstance(meta, dict):
            return "unrelated"
        if meta.get("conversation_id") != conv_id or meta.get("tenant_id") != configured:
            return "unrelated"
        existing = self._feedback_by_message_id.get(reply_to)
        if isinstance(existing, dict):
            existing_conv = str(existing.get("conversation_id") or "")
            if existing_conv and existing_conv != conv_id:
                return "unrelated"
        if self._disconnecting or conv_id in self._retiring_chats:
            return "unrelated"
        return None

    async def _dispatch_reaction_events(
        self,
        activity: dict[str, Any],
        changes: list[tuple[str, str]],
        *,
        authorized_sender_id: str,
    ) -> None:
        """Emit one Hermes reaction event per applied add/remove.

        The text is the Feishu / Telegram convention
        (``reaction:added:<emoji>`` / ``reaction:removed:<emoji>``), which
        is an agent turn. The event's message id is the cached user
        activity, not the ``messageReaction`` id: ``on_processing_start``
        copies that id onto the turn snapshot, and a personal ``send``
        looks up the coalesced target by it. The reaction activity is not
        a ``replyToActivity`` target, and the registry is not updated.
        """
        conv = activity.get("conversation")
        conv_id = str(conv.get("id") or "").strip() if isinstance(conv, dict) else ""
        user_activity_id = self._cached_user_activity_id(conv_id)
        if not user_activity_id:
            logger.warning(
                "agent365 messageReaction recorded without a turn: no cached user activity"
            )
            return
        for action, identity in changes:
            event = self._activity_to_event(
                activity,
                media=([], [], MessageType.TEXT),
                authorized_user_id=authorized_sender_id,
            )
            event.text = f"reaction:{action}:{identity}"
            event.message_id = user_activity_id
            source = getattr(event, "source", None)
            if source is not None:
                source.message_id = user_activity_id
            sk = self._session_key_for(event)
            admission_key = sk or f"agent365:{conv_id}"
            if not self._reserve_agent_turn_admission(admission_key):
                logger.warning(
                    "agent365 messageReaction recorded without a turn: active turns full"
                )
                continue
            turn_guard = asyncio.Event()
            origin_key = sk if sk is not None else admission_key
            # Several reactions can share the same cached reply target. Each
            # dispatched event still needs its own authority, from the actor.
            authority_id = f"reaction:{uuid.uuid4().hex}"
            event.metadata["_agent365_turn_authority_id"] = authority_id
            reply_activity = copy.deepcopy(activity)
            reply_activity["id"] = user_activity_id
            if not self.admit_turn_authority(
                activity,
                origin_key,
                message_id=authority_id,
                reply_activity=reply_activity,
                authorized_user_id=authorized_sender_id,
            ):
                self._release_agent_turn_admission(admission_key)
                continue
            admitted_record = self._ledger_record_for_message(authority_id, conv_id)
            if admitted_record is not None:
                self._attach_coalesced_turn_authority(admitted_record)
            if sk is not None:
                self._session_key_to_conv[sk] = conv_id
                turn_guard = self._agent_turn_guards.setdefault(sk, turn_guard)
            turn_token = _AGENT_TURN_LIFECYCLE.set(
                (
                    id(self),
                    conv_id,
                    self._lifecycle_generation,
                    self._chat_generation(conv_id),
                    turn_guard,
                )
            )
            try:
                await self.handle_message(event)
            except Exception:
                logger.exception("agent365 messageReaction turn failed action=%s", action)
            finally:
                _AGENT_TURN_LIFECYCLE.reset(turn_token)
            if sk is None:
                self._release_agent_turn_admission(admission_key)
                continue
            owner = getattr(self, "_session_tasks", {}).get(sk)
            if isinstance(owner, asyncio.Task):
                self._note_session_task_chat(sk)
                self._watch_agent_turn_owner(sk, turn_guard, owner)
            elif sk not in getattr(self, "_active_sessions", {}):
                self._agent_turn_guards.pop(sk, None)

    def _cached_user_activity_id(self, chat_id: str) -> str:
        """Activity id of the latest cached user inbound for ``chat_id``.

        This is the id Hermes replies to. A ``messageReaction`` id must not
        be substituted for it.
        """
        inbound = self._cached_inbound_for(chat_id)
        if not isinstance(inbound, dict):
            return ""
        raw = inbound.get("id")
        if isinstance(raw, str):
            return raw.strip()
        return ""

    # ── #73(c) feedback loop + #82 handoff (invoke children) ──────────────

    async def _handle_feedback_submit(self, ctx: invoke.InvokeContext) -> invoke.InvokeResponse:
        """#73(c): ``message/submitAction`` — the user pressed thumbs up/down on
        a reply (or submitted the feedback form). Teams stores nothing, so we
        record the reaction keyed by the replied message id (best-effort,
        in-memory). Always a 200 — a non-200 shows the user an error toast."""
        value = ctx.value
        action_name = str(value.get("actionName") or "")
        if action_name != "feedback":
            # Some other submitAction — ack without recording.
            return invoke.InvokeResponse(status=200, body={})
        action_value = value.get("actionValue")
        action_value = action_value if isinstance(action_value, dict) else {}
        reaction = action_value.get("reaction")
        if not isinstance(reaction, str) or reaction not in {"like", "dislike"}:
            return invoke.InvokeResponse(status=200, body={})
        feedback = action_value.get("feedback")
        if feedback is not None and not isinstance(feedback, str):
            return invoke.InvokeResponse(status=200, body={})
        if isinstance(feedback, str):
            encoded = feedback.encode("utf-8")
            if len(encoded) > _MAX_FEEDBACK_TEXT_BYTES:
                feedback = encoded[:_MAX_FEEDBACK_TEXT_BYTES].decode("utf-8", errors="ignore")
        # The reply the reaction targets: Teams sets replyToId on the invoke.
        # Merge into the existing #73/#80 row. Replacing the dict would drop
        # ``native_reactions`` recorded for the same bot reply.
        msg_id = str(ctx.activity.get("replyToId") or ctx.activity.get("id") or "")
        if msg_id:
            self._merge_thumbs_feedback(
                msg_id,
                reaction=reaction,
                feedback=feedback,
                conversation_id=str(ctx.conv.get("id") or ""),
                user_oid=str(ctx.user_oid or ""),
            )
        logger.info(
            "agent365 feedback reaction=%s msg=%s",
            reaction,
            msg_id[:16],
        )
        return invoke.InvokeResponse(status=200, body={})

    def _merge_thumbs_feedback(
        self,
        message_id: str,
        *,
        reaction: str,
        feedback: str | None,
        conversation_id: str,
        user_oid: str,
    ) -> None:
        """Write thumbs fields onto the feedback row for ``message_id``.

        ``native_reactions`` and any other keys already on the row stay.
        A row that already belongs to a different conversation is left
        untouched.
        """
        existing = self._feedback_by_message_id.get(message_id)
        if isinstance(existing, dict):
            existing_conv = str(existing.get("conversation_id") or "")
            if existing_conv and conversation_id and existing_conv != conversation_id:
                logger.warning(
                    "agent365 feedback ignored: conversation mismatch msg=%s",
                    message_id[:16],
                )
                return
            rec = existing
        else:
            rec = {}
            self._feedback_by_message_id[message_id] = rec
        rec["reaction"] = reaction
        rec["feedback"] = feedback
        if conversation_id:
            rec["conversation_id"] = conversation_id
        if user_oid:
            rec["user_oid"] = user_oid
        _bound_feedback_map(self._feedback_by_message_id)

    async def _handle_message_fetch_task(self, ctx: invoke.InvokeContext) -> invoke.InvokeResponse:
        """#73(c): ``message/fetchTask`` — Teams requests a custom feedback form.
        We use the built-in ``feedbackLoop type:"default"`` (no custom form), so
        there is nothing to render; ack with a benign empty task so Teams closes
        cleanly rather than erroring."""
        return invoke.InvokeResponse(status=200, body={})

    def _handoff_deep_link(self, token: str) -> str:
        """#82: the Copilot→Teams continuation deep link. Clicking it opens a
        Teams 1:1 with this bot and fires a ``handoff/action`` invoke carrying
        ``token``. ``28:<botId>`` must be the **Teams-routable messaging bot id**
        — the Path B / Bot Framework app that owns the Teams channel — NOT the
        Path A CEA blueprint. For the standard split identity these differ, and
        the #89 walk (2026-07-16) caught the blueprint variant opening the wrong
        bot in Teams. Fall back to the blueprint only when no BF app is set (the
        single-identity deployment where they coincide)."""
        bot_id = self.bf_app_id or self.blueprint_app_id or ""
        return f"https://teams.microsoft.com/l/chat/0/0?users=28:{bot_id}&continuation={token}"

    def _maybe_append_handoff_link(self, chat_id: str, content: str) -> str:
        """#82: append a "continue in Teams" deep link to a degraded non-personal
        reply, when enabled (A365_HANDOFF_LINK). No-op for personal chats, when
        disabled, or when the conversation can't be resolved — the original
        content is returned unchanged. NB: Copilot Chat and a genuine Teams group
        are indistinguishable from the stored ref (the discriminator is the
        per-turn path tag, absent here), so an enabled link also appears on real
        Teams-group degraded replies — acceptable as the feature is opt-in and
        walk-gated (#89)."""
        if not self._handoff_link_enabled:
            return content
        ref = self._conversations.get(chat_id)
        if ref is None or ref.chat_type == "personal":
            return content
        link = self._mint_handoff_link(chat_id, reason="cc_degraded")
        if not link:
            return content
        with_link = f"{content}\n\n[Continue in Teams]({link})"
        return with_link if len(with_link) <= self.MAX_MESSAGE_LENGTH else content

    def _handoff_user_aad(self, ref: ConversationRef) -> str:
        """Entra object id for the Copilot sender, or empty.

        ``from.id`` is a channel account and differs between Copilot
        (``19:…``) and a Teams 1:1 (``a:…`` / ``29:…``). Only
        ``aadObjectId`` can prove the click is the same person.
        """
        raw = ref.raw if isinstance(ref.raw, dict) else {}
        sender = raw.get("from") if isinstance(raw.get("from"), dict) else {}
        return _normalized_token(sender.get("aadObjectId"))

    def _handoff_tenant(self, ref: ConversationRef) -> str:
        """Origin tenant, or empty when it is missing or not this adapter's."""
        tenant = _normalized_token(ref.tenant_id)
        adapter_tenant = _normalized_token(self.tenant_id)
        if not tenant or not adapter_tenant or tenant != adapter_tenant:
            return ""
        return tenant

    def _open_handoff_session_db(self) -> Any | None:
        """SessionDB for origin resolution, or None when Hermes isn't there.

        Tests inject ``_handoff_session_db_opener``. Production uses
        ``hermes_state_registry.acquire`` — the same handle
        ``SessionDB.find_session_by_origin`` is called with. Import and
        acquire failures fail closed (no session id) rather than minting a
        pin we cannot re-check.
        """
        opener = getattr(self, "_handoff_session_db_opener", None)
        if opener is not None:
            try:
                return opener()
            except Exception:
                logger.warning("agent365 handoff session lookup failed", exc_info=True)
                return None
        try:
            from hermes_state_registry import acquire
        except ImportError:
            return None
        try:
            return acquire()
        except Exception:
            logger.warning("agent365 handoff session lookup failed", exc_info=True)
            return None

    def _close_handoff_session_db(self, db: Any) -> None:
        if db is None:
            return
        # An injected opener owns its handle. Do not pass that object to
        # Hermes' registry release.
        if getattr(self, "_handoff_session_db_opener", None) is not None:
            closer = getattr(self, "_handoff_session_db_closer", None)
            if closer is not None:
                try:
                    closer(db)
                except Exception:
                    logger.debug("agent365 handoff session db close failed", exc_info=True)
            return
        try:
            from hermes_state_registry import release_or_close
        except ImportError:
            return
        try:
            release_or_close(db)
        except Exception:
            logger.debug("agent365 handoff session db close failed", exc_info=True)

    def _origin_session_row_is_live(
        self,
        row: Any,
        *,
        conversation_id: str,
        user_id: str,
    ) -> bool:
        """True only for a live origin row this adapter may pin.

        ``ended_at`` or an explicit end reason refuses the row.
        ``switch_session`` would reopen it. The row's chat, platform, and
        user must be the Copilot origin — ``find_session_by_origin`` can
        return the only live row even when the user id does not match, and
        that fallthrough must not bind another person's session.
        """
        if not isinstance(row, dict):
            return False
        if row.get("ended_at") is not None:
            return False
        if str(row.get("end_reason") or "") in _HANDOFF_EXPLICIT_END_REASONS:
            return False
        if str(row.get("chat_id") or "") != conversation_id:
            return False
        platform = str(getattr(self.platform, "value", "") or "")
        source = str(row.get("source") or "")
        if not platform or source.lower() != platform.lower():
            return False
        if str(row.get("user_id") or "") != user_id:
            return False
        if not str(row.get("session_key") or ""):
            return False
        return bool(str(row.get("id") or ""))

    def _core_user_identity(self, user_id: str) -> str:
        """Use the configured alias only for a resolver-only object ID match."""
        upn = self._upn_resolver
        if upn is not None and not self._allow_all_users and user_id not in self._allowed_users:
            return upn.resolved_aliases().get(user_id, user_id)
        return user_id

    def _allowed_users_by_lower(self) -> dict[str, str]:
        configured: dict[str, str] = {
            value.strip().lower(): value.strip()
            for value in self._allowed_users
            if value.strip()
        }
        for entry in self._allowed_user_aliases:
            token = entry.strip()
            if token:
                configured[token.lower()] = token
        return configured

    def _listed_allowlist_user_identity(
        self,
        activity: dict[str, Any],
        *,
        sender_ids: tuple[str, ...] | None = None,
        aliases: dict[str, str] | None = None,
    ) -> str | None:
        """Return the configured allowlist entry the message route would pin.

        Direct allowlist hits restore the operator's configured spelling.
        Resolver hits keep the configured alias spelling. ``None`` when
        no allowlisted candidate matched.
        """
        if self._allow_all_users:
            return None
        bridge = _import_bridge()
        if sender_ids is None:
            sender_ids = bridge._activity_user_candidates(activity)
        allowed_by_lower = self._allowed_users_by_lower()
        listed = [sender_id for sender_id in sender_ids if sender_id in allowed_by_lower]
        if listed:
            return allowed_by_lower[listed[0]]
        if aliases is None and self._upn_resolver is not None:
            aliases = self._upn_resolver.resolved_aliases()
        if aliases:
            for sender_id in sender_ids:
                if sender_id in aliases:
                    return aliases[sender_id]
        return None

    def _origin_lookup_user_id(self, conversation_id: str, token_user_id: str) -> str:
        """Listed event identity for an origin chat, bound to ``token_user_id``."""
        token_user_id = _normalized_token(token_user_id)
        if not conversation_id or not token_user_id:
            return self._core_user_identity(token_user_id)
        ref = self._conversations.get(conversation_id)
        activity = ref.raw if ref is not None and isinstance(ref.raw, dict) else None
        if activity is None:
            return self._core_user_identity(token_user_id)
        sender = activity.get("from")
        sender = sender if isinstance(sender, dict) else {}
        activity_oid = _normalized_token(sender.get("aadObjectId"))
        if not activity_oid or activity_oid != token_user_id:
            return self._core_user_identity(token_user_id)
        listed = self._listed_allowlist_user_identity(activity)
        return listed if listed is not None else self._core_user_identity(token_user_id)

    def _lookup_live_origin_session(
        self,
        *,
        conversation_id: str,
        user_id: str,
        expected_session_id: str | None = None,
    ) -> str | None:
        """Live Hermes session id for this Copilot origin, or None.

        ``expected_session_id`` must be that same row. A missing db, a
        missing method, a different id, or a row that is not live fails
        closed. This method never calls ``switch_session`` or
        ``reopen_session``.
        """
        if not conversation_id or not user_id:
            return None
        user_id = self._origin_lookup_user_id(conversation_id, user_id)
        platform = str(getattr(self.platform, "value", "") or "")
        if not platform:
            return None
        db = self._open_handoff_session_db()
        if db is None:
            return None
        try:
            finder = getattr(db, "find_session_by_origin", None)
            getter = getattr(db, "get_session", None)
            if not callable(finder) or not callable(getter):
                return None
            try:
                found = finder(platform=platform, chat_id=conversation_id, user_id=user_id)
            except Exception:
                logger.warning("agent365 handoff origin lookup failed", exc_info=True)
                return None
            if not found:
                return None
            found = str(found)
            if expected_session_id is not None and found != expected_session_id:
                return None
            try:
                row = getter(found)
            except Exception:
                logger.warning("agent365 handoff session read failed", exc_info=True)
                return None
            if not self._origin_session_row_is_live(
                row, conversation_id=conversation_id, user_id=user_id
            ):
                return None
            return found
        finally:
            self._close_handoff_session_db(db)

    def _handoff_token_expired(self, record: dict[str, Any]) -> bool:
        minted = record.get("minted_at")
        if isinstance(minted, bool) or not isinstance(minted, (int, float)):
            return True
        return (time.time() - float(minted)) > _HANDOFF_TOKEN_TTL_SEC

    def _handoff_identity_matches(self, record: dict[str, Any], ctx: invoke.InvokeContext) -> bool:
        """Same tenant and same Entra user as the token, or refuse.

        Empty identity on either side fails closed. A claim and an activity
        field that name different tenants or users also fails closed — the
        activity body is not a second factor, but it must not contradict
        the identity the token was minted for.
        """
        token_tenant = _normalized_token(record.get("tenant_id"))
        invoke_tenant = _normalized_token(ctx.tenant_id)
        adapter_tenant = _normalized_token(self.tenant_id)
        token_user = _normalized_token(record.get("user_aad"))
        invoke_user = _normalized_token(ctx.token_user_oid)
        if not (token_tenant and invoke_tenant and adapter_tenant and token_user):
            return False
        if token_tenant != invoke_tenant or token_tenant != adapter_tenant:
            return False
        bridge = _import_bridge()
        if not bridge._is_m365_authenticated_channel(bridge._activity_channel_id(ctx.activity)):
            if not invoke_user or token_user != invoke_user:
                return False
        else:
            sender = ctx.activity.get("from")
            sender = sender if isinstance(sender, dict) else {}
            activity_user = _normalized_token(sender.get("aadObjectId"))
            if invoke_user:
                if token_user != invoke_user:
                    return False
            elif not activity_user or activity_user != token_user:
                return False
            if invoke_user and activity_user and activity_user != token_user:
                return False
        activity_tenant = _normalized_token(ctx.conv.get("tenantId"))
        return not activity_tenant or activity_tenant == token_tenant

    def _mint_handoff_link(self, chat_id: str, *, reason: str) -> str | None:
        """#82: mint a continuation token bound to ``chat_id`` and return the
        deep link, or None if we can't resolve the conversation. Used to append
        a "continue in Teams" affordance to a degraded Copilot Chat reply.

        The token stores the live Hermes session id for that Copilot origin
        when ``SessionDB.find_session_by_origin`` returns one that is still
        open for this tenant and Entra user. A miss still mints the link —
        the click acks and does not rebind.
        """
        ref = self._conversations.get(chat_id)
        if ref is None:
            return None
        tenant_id = self._handoff_tenant(ref)
        user_aad = self._handoff_user_aad(ref)
        if not tenant_id or not user_aad:
            return None
        session_id = ""
        if tenant_id and user_aad:
            session_id = (
                self._lookup_live_origin_session(conversation_id=chat_id, user_id=user_aad) or ""
            )
        token = uuid.uuid4().hex
        self._handoff_tokens[token] = {
            "conversation_id": chat_id,
            "chat_type": ref.chat_type,
            "tenant_id": tenant_id,
            "user_aad": user_aad,
            "hermes_session_id": session_id,
            "reason": reason,
            "minted_at": time.time(),
        }
        _bound_map(self._handoff_tokens)
        return self._handoff_deep_link(token)

    @staticmethod
    def _conversation_message_activity_id(ref: ConversationRef | None) -> str:
        """Activity id of a cached user ``message``, or empty.

        A ``handoff/action`` invoke is not a conversation message. Its id
        cannot be a ``replyToActivity`` or streaming-start target.
        """
        if ref is None or not isinstance(ref.raw, dict):
            return ""
        if str(ref.raw.get("type") or "") != "message":
            return ""
        activity_id = ref.raw.get("id")
        if not isinstance(activity_id, str) or not activity_id.strip():
            return ""
        return activity_id.strip()

    def _remember_handoff_destination(self, ctx: invoke.InvokeContext) -> str:
        """Cache the Teams 1:1 so the pinned turn can post, and return a reply id.

        The cache keeps serviceUrl, conversation, and the validated path.
        The invoke id is not stored as ``last_inbound_activity_id`` and this
        call does not add the chat to ``_seen_inbounds_this_lifetime``. A
        user ``message`` already cached for the chat stays the reply target.
        The returned id is that message when this lifetime can reply to it,
        otherwise empty so ``send`` posts with no ``replyToId``.
        """
        ref = ConversationRef.from_activity(ctx.activity)
        if ref is None:
            return ""
        if ctx.path_tag in {"A", "B"}:
            ref.validated_path = ctx.path_tag
        existing = self._conversations.get(ref.conversation_id)
        reply_id = self._conversation_message_activity_id(existing)
        if reply_id and existing is not None:
            ref.last_inbound_activity_id = reply_id
            ref.raw = existing.raw
        else:
            raw = dict(ref.raw) if isinstance(ref.raw, dict) else {}
            raw.pop("id", None)
            ref.raw = raw
            ref.last_inbound_activity_id = None
            reply_id = ""
        self._conversations.upsert(ref)
        if not reply_id:
            return ""
        turn_key = self._coalesced_reply_turn_key(ref.conversation_id, reply_id)
        if self._coalesced_turn_target(turn_key) is None:
            return ""
        return reply_id

    def _build_handoff_message_event(
        self,
        ctx: invoke.InvokeContext,
        record: dict[str, Any],
        *,
        reply_activity_id: str,
    ) -> MessageEvent:
        """Internal Teams event that pins the Copilot session onto this 1:1.

        The source is the Teams conversation, so Hermes' routing key for
        later messages in that chat is the key ``switch_session`` rewrites.
        ``metadata["gateway_session_id"]`` is the only pin field: strict
        and proven keys would keep the fresh Teams row instead of switching.
        ``message_id`` is a cached user message when one is replyable.
        The invoke activity id is never that field: Hermes passes it to
        ``send`` as ``reply_to``.
        """
        activity = ctx.activity
        chat_id = str(ctx.conv.get("id") or "")
        sender = activity.get("from")
        sender = sender if isinstance(sender, dict) else {}
        message_id = reply_activity_id or None
        if reply_activity_id:
            cached = self._cached_inbound_for(chat_id)
            raw_message: dict[str, Any] = (
                cached
                if isinstance(cached, dict) and str(cached.get("id") or "") == reply_activity_id
                else dict(activity)
            )
        else:
            raw_message = dict(activity)
            raw_message.pop("id", None)
        source = SessionSource(
            platform=self.platform,
            chat_id=chat_id,
            chat_name=chat_id,
            chat_type=_import_bridge()._activity_chat_type(activity),
            user_id=self._origin_lookup_user_id(
                str(record.get("conversation_id") or ""),
                _normalized_token(record.get("user_aad")),
            ),
            user_name=str(sender.get("name") or ""),
            message_id=reply_activity_id,
        )
        return MessageEvent(
            text=(
                "The user continued this Copilot conversation in Teams. "
                "The prior transcript is this session; continue from it."
            ),
            message_type=MessageType.TEXT,
            source=source,
            raw_message=raw_message,
            message_id=message_id,
            internal=True,
            metadata={"gateway_session_id": str(record.get("hermes_session_id") or "")},
            timestamp=datetime.now(),
        )

    def _schedule_handoff_dispatch(self, ctx: invoke.InvokeContext, record: dict[str, Any]) -> None:
        """Queue the pin to run after this invoke returns its 200.

        ``asyncio.sleep(0)`` inside the task yields once, so the HTTP
        acknowledgement is produced before ``handle_message`` starts the
        agent turn. The token is already consumed; a dispatch failure does
        not mint another pin.
        """
        reply_activity_id = self._remember_handoff_destination(ctx)
        event = self._build_handoff_message_event(ctx, record, reply_activity_id=reply_activity_id)
        task = asyncio.get_running_loop().create_task(self._dispatch_handoff_event(event))
        self._handoff_dispatch_tasks.add(task)
        task.add_done_callback(self._handoff_dispatch_tasks.discard)

    async def _dispatch_handoff_event(self, event: MessageEvent) -> None:
        try:
            await asyncio.sleep(0)
            await self._run_handoff_turn(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("agent365 handoff dispatch failed", exc_info=True)

    async def _run_handoff_turn(self, event: MessageEvent) -> None:
        """Run the pin through the inbound turn lifecycle.

        Admission, ``_session_key_to_conv``, and ``_AGENT_TURN_LIFECYCLE``
        match a user message and a ``messageReaction`` turn. Uninstall
        finds the session task from that mapping, and ``send`` sees a
        current token so a later reinstall can refuse the old turn.
        """
        source = getattr(event, "source", None)
        chat_id = str(getattr(source, "chat_id", "") or "")
        if not chat_id or self._disconnecting or chat_id in self._retiring_chats:
            logger.warning("agent365 handoff pin skipped: chat retiring")
            return
        sk = self._session_key_for(event)
        admission_key = sk or f"agent365:{chat_id}"
        if not self._reserve_agent_turn_admission(admission_key):
            logger.warning("agent365 handoff pin skipped: active turns full")
            return
        turn_guard = asyncio.Event()
        origin_key = sk if sk is not None else admission_key
        handoff_activity: dict[str, Any] = {}
        raw_message = getattr(event, "raw_message", None)
        if isinstance(raw_message, dict):
            handoff_activity = dict(raw_message)
        source = getattr(event, "source", None)
        if source is not None:
            if not isinstance(handoff_activity.get("conversation"), dict):
                handoff_activity["conversation"] = {"id": str(source.chat_id or "")}
            sender = handoff_activity.get("from")
            sender = dict(sender) if isinstance(sender, dict) else {}
            if source.user_id:
                sender.setdefault("aadObjectId", source.user_id)
                sender.setdefault("id", source.user_id)
            handoff_activity["from"] = sender
        if handoff_activity:
            # The pin has no user-message id when Teams has no cached inbound.
            # Keep that reply behaviour and use a separate internal ledger key.
            authority_id = f"handoff:{uuid.uuid4().hex}"
            event.metadata["_agent365_turn_authority_id"] = authority_id
            admitted = self.admit_turn_authority(
                handoff_activity,
                origin_key,
                message_id=authority_id,
                authorized_user_id=str(getattr(source, "user_id", "") or ""),
            )
        else:
            admitted = False
        if not admitted:
            self._release_agent_turn_admission(admission_key)
            logger.warning("agent365 handoff pin skipped: no turn authority")
            return
        handoff_record = self._ledger_record_for_message(authority_id, chat_id)
        if handoff_record is not None:
            self._attach_coalesced_turn_authority(handoff_record)
        if sk is not None:
            self._session_key_to_conv[sk] = chat_id
            turn_guard = self._agent_turn_guards.setdefault(sk, turn_guard)
        turn_token = _AGENT_TURN_LIFECYCLE.set(
            (
                id(self),
                chat_id,
                self._lifecycle_generation,
                self._chat_generation(chat_id),
                turn_guard,
            )
        )
        try:
            await self.handle_message(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("agent365 handoff dispatch failed", exc_info=True)
        finally:
            _AGENT_TURN_LIFECYCLE.reset(turn_token)
            self._finish_handoff_turn(sk, turn_guard, admission_key)

    def _finish_handoff_turn(
        self,
        session_key: str | None,
        turn_guard: asyncio.Event,
        admission_key: str,
    ) -> None:
        if session_key is None:
            self._release_agent_turn_admission(admission_key)
            return
        owner = getattr(self, "_session_tasks", {}).get(session_key)
        if isinstance(owner, asyncio.Task):
            self._note_session_task_chat(session_key)
            self._watch_agent_turn_owner(session_key, turn_guard, owner)
            return
        if session_key not in getattr(self, "_active_sessions", {}):
            self._agent_turn_guards.pop(session_key, None)

    async def _handle_handoff_action(self, ctx: invoke.InvokeContext) -> invoke.InvokeResponse:
        """#82: ``handoff/action`` — the user opened the continuation link.

        A recognized token is consumed once. The Teams turn is pinned to the
        Copilot Hermes session only when the token is unexpired, the tenant
        and Entra user match, and that session is still the live origin.
        Unknown, expired, cross-user, cross-tenant, missing, and ended
        sessions ack 200 and do not dispatch. Teams treats a non-200 as a
        failed handoff, so refusal stays on the 200 ack.
        """
        token = str(ctx.value.get("continuation") or "")
        if not token:
            return invoke.InvokeResponse(status=200, body={})
        record = self._handoff_tokens.get(token)
        if record is None:
            logger.warning("agent365 handoff/action unknown token=%s", token[:8])
            return invoke.InvokeResponse(status=200, body={})
        teams_chat = str(ctx.conv.get("id") or "")
        origin_chat = str(record.get("conversation_id") or "")
        session_id = str(record.get("hermes_session_id") or "")
        if self._handoff_token_expired(record):
            logger.warning("agent365 handoff/action expired token=%s", token[:8])
            return invoke.InvokeResponse(status=200, body={})
        if not self._handoff_identity_matches(record, ctx):
            logger.warning("agent365 handoff/action identity mismatch token=%s", token[:8])
            return invoke.InvokeResponse(status=200, body={})
        if not teams_chat or teams_chat == origin_chat or not session_id:
            logger.warning(
                "agent365 handoff/action refused token=%s reason=unbound",
                token[:8],
            )
            return invoke.InvokeResponse(status=200, body={})
        live = self._lookup_live_origin_session(
            conversation_id=origin_chat,
            user_id=_normalized_token(record.get("user_aad")),
            expected_session_id=session_id,
        )
        if live != session_id:
            logger.warning(
                "agent365 handoff/action source session not live token=%s",
                token[:8],
            )
            return invoke.InvokeResponse(status=200, body={})
        if self._handoff_tokens.pop(token, None) is None:
            return invoke.InvokeResponse(status=200, body={})
        try:
            self._schedule_handoff_dispatch(ctx, record)
        except Exception:
            logger.warning(
                "agent365 handoff/action dispatch schedule failed token=%s",
                token[:8],
                exc_info=True,
            )
            return invoke.InvokeResponse(status=200, body={})
        logger.info(
            "agent365 handoff pinned: origin=%s teams=%s session=%s",
            origin_chat,
            teams_chat,
            session_id[:8],
        )
        return invoke.InvokeResponse(status=200, body={})

    # ── #77 interactive-UI cards (approval / confirm / clarify) ────────────

    @staticmethod
    def _action_submit_card(text: str, actions: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
        """Build an Adaptive Card with a prompt TextBlock + one ``Action.Submit``
        button per (title, data) pair. The ``data`` dict is echoed verbatim in
        the inbound ``message.value`` when the button is pressed."""
        return {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.5",
            "body": [{"type": "TextBlock", "text": text, "wrap": True}],
            "actions": [
                {"type": "Action.Submit", "title": title, "data": data} for (title, data) in actions
            ],
        }

    async def _send_card(
        self,
        chat_id: str,
        card: dict[str, Any],
        *,
        log_context: str,
        session_key: str = "",
    ) -> SendResult:
        """Send an Adaptive Card as a reply (no AI-content label / feedback loop —
        these are system-interaction cards, not agent output). Returns
        ``success=False`` when there's no cached inbound or the adapter isn't
        connected, so the gateway falls back to its text prompt."""
        frame = self._resolve_turn_frame(session_key)
        if frame is _UNBOUND_TURN_FRAME:
            msg = f"agent365 {log_context}: unbound turn frame"
            logger.warning(msg)
            return SendResult(success=False, error=msg)
        if isinstance(frame, TurnAuthorityRecord):
            if str(chat_id) != str(frame.conversation_id or ""):
                msg = (
                    f"agent365 {log_context}: conversation mismatch "
                    f"chat_id={chat_id!r} frame={frame.conversation_id!r}"
                )
                logger.warning(msg)
                return SendResult(success=False, error=msg)
            inbound = copy.deepcopy(frame.reply_activity)
        else:
            inbound = self._cached_inbound_for(chat_id)
        if not inbound:
            msg = f"agent365 {log_context}: no cached inbound for {chat_id!r}"
            logger.warning(msg)
            return SendResult(success=False, error=msg)
        if self._http_client is None or self._bridge_cfg is None:
            msg = f"agent365 {log_context}: adapter not connected"
            logger.warning(msg)
            return SendResult(success=False, error=msg)
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        capability_nonces = {
            str((action.get("data") or {}).get("capability") or "")
            for action in card.get("actions", [])
            if isinstance(action, dict) and isinstance(action.get("data"), dict)
        }
        capability_nonces.discard("")
        if not self._agent_turn_lifecycle_is_current():
            for nonce in capability_nonces:
                self._card_capabilities.pop(nonce, None)
            return SendResult(
                success=False,
                error=f"agent365 {log_context}: agent turn lifecycle changed",
            )
        if not self._chat_lifecycle_is_current(chat_id, chat_generation):
            for nonce in capability_nonces:
                self._card_capabilities.pop(nonce, None)
            return SendResult(
                success=False,
                error=f"agent365 {log_context}: chat is disconnecting",
            )
        self._conversations.mark_used(chat_id)
        attachment = {
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": card,
        }
        reply = self._reply_with_attachment(inbound, attachment)
        try:
            response = await self._await_outbound(
                chat_id,
                _import_bridge().send_reply(
                    inbound=inbound,
                    reply=reply,
                    cfg=self._bridge_cfg,
                    client=client,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=self._validated_path_for_inbound(inbound),
                ),
            )
        except Exception as e:
            for nonce in capability_nonces:
                self._card_capabilities.pop(nonce, None)
            logger.error("agent365 %s card send failed: %s", log_context, e)
            return SendResult(success=False, error=str(e))
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            for nonce in capability_nonces:
                self._card_capabilities.pop(nonce, None)
            return SendResult(
                success=False,
                error=f"agent365 {log_context}: adapter lifecycle changed",
            )
        self._remember_bot_reply(_connector_activity_id(response), conversation_id=str(chat_id))
        return SendResult(success=True, message_id=str(inbound.get("id") or ""))

    async def send_exec_approval(
        self,
        chat_id: str,
        command: str,
        session_key: str,
        description: str = "dangerous command",
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """#77: dangerous-command Approve/Deny as an Adaptive Card. ``command`` is
        already credential-redacted gateway-side. On click the route resolves via
        ``tools.approval.resolve_gateway_approval`` with the bound request id."""
        try:
            pending = self._gw_list_approvals(session_key)
        except Exception as e:
            logger.info("agent365 exec_approval: pending approvals unavailable: %s", e)
            return SendResult(success=False, error="agent365 exec_approval: approvals unavailable")
        pending_ids = {entry.get("request_id") for entry in pending}
        for nonce, capability in list(self._card_capabilities.items()):
            if (
                capability.get("kind") == _CARD_KIND_EXEC_APPROVAL
                and capability["resolver"].get("session_key") == session_key
                and capability["resolver"].get("request_id") not in pending_ids
            ):
                self._card_capabilities.pop(nonce, None)
        now = time.monotonic()
        bound_ids = {
            capability["resolver"].get("request_id")
            for capability in self._card_capabilities.values()
            if capability.get("kind") == _CARD_KIND_EXEC_APPROVAL
            and capability["resolver"].get("session_key") == session_key
            and capability["resolver"].get("request_id")
            and now - float(capability.get("created_at", 0.0)) <= _CARD_CAPABILITY_TTL_SEC
            and self._lifecycle_is_current(capability.get("lifecycle_generation"))
            and self._chat_lifecycle_is_current(
                str(capability.get("conversation_id") or ""), capability.get("chat_generation")
            )
        }
        unbound = [entry for entry in pending if entry.get("request_id") not in bound_ids]
        if len(unbound) != 1 or not unbound[0].get("request_id"):
            return SendResult(
                success=False, error="agent365 exec_approval: no unique unbound approval request"
            )
        request_id = unbound[0]["request_id"]
        text = f"**Approval required** — {description}\n\n`{command}`"
        frame = self._resolve_turn_frame(session_key)
        inbound = (
            frame.reply_activity
            if isinstance(frame, TurnAuthorityRecord)
            else self._cached_inbound_for(chat_id) or {}
        )
        conv = inbound.get("conversation") if isinstance(inbound, dict) else {}
        conv_type = str(conv.get("conversationType") or "") if isinstance(conv, dict) else ""
        choices = [("Approve once", "once"), ("Deny", "deny")]
        if conv_type == "personal":
            choices[1:1] = [
                ("Approve for session", "session"),
                ("Always allow", "always"),
            ]
        actions = self._mint_card_capability_actions(
            chat_id,
            _CARD_KIND_EXEC_APPROVAL,
            choices,
            {"session_key": session_key, "request_id": request_id},
        )
        if not actions:
            return SendResult(
                success=False, error="agent365 exec_approval: card capability unavailable"
            )
        result = await self._send_card(
            chat_id,
            self._action_submit_card(text, actions),
            log_context="exec_approval",
            session_key=session_key,
        )
        if not result.success:
            # The request stays unbound when no card was confirmed as sent, so a later
            # card for the same request can still be offered.
            for _title, data in actions:
                self._card_capabilities.pop(str(data.get("capability") or ""), None)
        return result

    async def send_slash_confirm(
        self,
        chat_id: str,
        title: str,
        message: str,
        session_key: str,
        confirm_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """#77: Approve Once / Always / Cancel for an expensive command. On click
        the route resolves via
        ``tools.slash_confirm.resolve(session_key, confirm_id, choice)`` and posts
        any follow-up text the resolver returns."""
        text = f"**{title}**\n\n{message}"
        frame = self._resolve_turn_frame(session_key)
        inbound = (
            frame.reply_activity
            if isinstance(frame, TurnAuthorityRecord)
            else self._cached_inbound_for(chat_id) or {}
        )
        conv = inbound.get("conversation") if isinstance(inbound, dict) else {}
        conv_type = str(conv.get("conversationType") or "") if isinstance(conv, dict) else ""
        choices = [("Approve once", "once"), ("Cancel", "cancel")]
        if conv_type == "personal":
            choices.insert(1, ("Always", "always"))
        actions = self._mint_card_capability_actions(
            chat_id,
            _CARD_KIND_SLASH_CONFIRM,
            choices,
            {"session_key": session_key, "confirm_id": confirm_id},
        )
        if not actions:
            return SendResult(
                success=False,
                error="agent365 slash_confirm: card capability unavailable",
            )
        return await self._send_card(
            chat_id,
            self._action_submit_card(text, actions),
            log_context="slash_confirm",
            session_key=session_key,
        )

    async def send_clarify(
        self,
        chat_id: str,
        question: str,
        choices: list | None,
        clarify_id: str,
        session_key: str,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """#77: multiple-choice clarification as choice buttons + a
        "Something else" free-text escape. Open-ended (no choices) sends the
        question as text and arms the gateway's text-intercept. On a choice click
        the route resolves via
        ``tools.clarify_gateway.resolve_gateway_clarify(clarify_id, choice_text)``;
        "Something else" consumes the card, arms ``mark_awaiting_text``, and
        keeps the chat in ``_awaiting_text_chats`` for the card TTL."""
        if not choices:
            frame = self._resolve_turn_frame(session_key)
            if frame is _UNBOUND_TURN_FRAME or (
                isinstance(frame, TurnAuthorityRecord)
                and (frame.conversation_id != chat_id or frame.session_key != session_key)
            ):
                return SendResult(success=False, error="agent365 clarify: mismatched turn frame")
            inbound = (
                copy.deepcopy(frame.reply_activity)
                if isinstance(frame, TurnAuthorityRecord)
                else self._cached_inbound_for(chat_id)
            )
            if not inbound:
                msg = f"agent365 clarify: no cached inbound for {chat_id!r}"
                logger.warning(msg)
                return SendResult(success=False, error=msg)
            clarify_origin = frame if isinstance(frame, TurnAuthorityRecord) else None
            result = await self._send_reply_activity(
                inbound=inbound,
                content=question,
                log_context="clarify",
                reply_origin=clarify_origin,
            )
            if result.success:
                # #130: keep this chat in the registry until the typed answer
                # arrives, even if the Hermes turn is no longer in
                # ``_active_sessions``.
                self._awaiting_text_chats[str(chat_id)] = time.monotonic()
                # Arm the gateway text-intercept for the user's typed answer.
                try:
                    self._gw_mark_awaiting_text(clarify_id)
                except Exception as e:  # gateway tools absent (tests) / import race
                    logger.warning("agent365 clarify mark_awaiting_text failed: %s", e)
            return result
        card_choices = [(str(choice), str(choice)) for choice in choices]
        card_choices.append(("Something else", "__other__"))
        actions = self._mint_card_capability_actions(
            chat_id,
            _CARD_KIND_CLARIFY,
            card_choices,
            {"clarify_id": clarify_id, "session_key": session_key},
        )
        if not actions:
            return SendResult(
                success=False,
                error="agent365 clarify: card capability unavailable",
            )
        return await self._send_card(
            chat_id,
            self._action_submit_card(question, actions),
            log_context="clarify",
            session_key=session_key,
        )

    # ── #77 card-action routing (Action.Submit → gateway resolvers) ────────

    def _mint_card_capability_actions(
        self,
        chat_id: str,
        kind: str,
        choices: list[tuple[str, str]],
        resolver: dict[str, str],
    ) -> list[tuple[str, dict[str, Any]]]:
        session_key = str(resolver.get("session_key") or "")
        frame = self._resolve_turn_frame(session_key)
        if frame is _UNBOUND_TURN_FRAME:
            logger.warning("agent365 card capability mint rejected: unbound turn frame")
            return []
        if isinstance(frame, TurnAuthorityRecord):
            if frame.conversation_id != str(chat_id or "") or frame.session_key != session_key:
                logger.warning("agent365 card capability mint rejected: mismatched turn frame")
                return []
            inbound = frame.reply_activity
            user_id = frame.user_id
            tenant_id = frame.tenant_id
        else:
            inbound = self._cached_inbound_for(chat_id) or {}
            user_id = _import_bridge()._canonical_activity_user(inbound)
            tenant_id = self.tenant_id.lower()
        nonce = secrets.token_urlsafe(24)
        opaque_choices = {secrets.token_urlsafe(12): value for _, value in choices}
        self._card_capabilities[nonce] = {
            "kind": kind,
            "conversation_id": chat_id,
            "user_id": user_id,
            "requires_authorized_sender": isinstance(frame, TurnAuthorityRecord),
            "tenant_id": tenant_id,
            "lifecycle_generation": self._lifecycle_generation,
            "chat_generation": self._chat_generation(chat_id),
            "created_at": time.monotonic(),
            "resolver": dict(resolver),
            "choices": opaque_choices,
        }
        _bound_map(self._card_capabilities)
        return [
            (
                title,
                {
                    "hermes_kind": kind,
                    "capability": nonce,
                    "choice_id": opaque,
                },
            )
            for (title, _value), opaque in zip(choices, opaque_choices, strict=True)
        ]

    @staticmethod
    def _extract_card_action(activity: dict[str, Any]) -> dict[str, Any] | None:
        """Return the ``value`` dict of an inbound card ``Action.Submit`` if it is
        one of ours (tagged ``hermes_kind``), else None. Card submits arrive as a
        ``message`` activity carrying ``value`` and (usually) no ``text``."""
        if str(activity.get("type") or "") != "message":
            return None
        value = activity.get("value")
        if not isinstance(value, dict):
            return None
        if value.get("hermes_kind") in _CARD_ACTION_KINDS:
            return value
        return None

    # Gateway resolver seams — lazily import the gateway ``tools`` package (only
    # importable inside the gateway process at runtime; monkeypatched in tests).

    @staticmethod
    def _gw_list_approvals(session_key: str) -> list[dict[str, Any]]:
        from tools.approval import list_gateway_approvals

        return list_gateway_approvals(session_key)

    @staticmethod
    def _gw_resolve_approval(session_key: str, choice: str, *, request_id: str) -> int:
        from tools.approval import resolve_gateway_approval

        return resolve_gateway_approval(session_key, choice, request_id=request_id)

    @staticmethod
    async def _gw_resolve_slash_confirm(
        session_key: str, confirm_id: str, choice: str
    ) -> str | None:
        from tools.slash_confirm import resolve as _resolve

        return await _resolve(session_key, confirm_id, choice)

    @staticmethod
    def _gw_resolve_clarify(clarify_id: str, text: str) -> bool:
        from tools.clarify_gateway import resolve_gateway_clarify

        return resolve_gateway_clarify(clarify_id, text)

    @staticmethod
    def _gw_mark_awaiting_text(clarify_id: str) -> None:
        from tools.clarify_gateway import mark_awaiting_text

        mark_awaiting_text(clarify_id)

    async def _handle_card_action(
        self,
        activity: dict[str, Any],
        value: dict[str, Any],
        *,
        authorized_sender_id: str | None = None,
    ) -> Any:
        """Route a card ``Action.Submit`` back to the gateway's pending-approval
        resolver. Never dispatches to the agent loop; always acks 200 (the button
        press is a control signal, not a user turn). Resolver errors degrade to a
        logged ack so a wire surprise on the walk isn't an HTTP 500."""
        from fastapi.responses import JSONResponse

        kind = str(value.get("hermes_kind") or "")
        nonce = str(value.get("capability") or "")
        capability = self._card_capabilities.get(nonce) if nonce else None
        conv = activity.get("conversation")
        conv_id = str(conv.get("id") or "") if isinstance(conv, dict) else ""
        user_id = _import_bridge()._canonical_activity_user(activity)
        authorized_user_id = (authorized_sender_id or "").strip().lower()
        if (
            capability is None
            or time.monotonic() - float(capability.get("created_at", 0.0))
            > _CARD_CAPABILITY_TTL_SEC
            or capability.get("kind") != kind
            or capability.get("conversation_id") != conv_id
            or not (
                (authorized_user_id and capability.get("user_id") == authorized_user_id)
                or (
                    not capability.get("requires_authorized_sender")
                    and capability.get("user_id") == user_id
                )
            )
            or capability.get("tenant_id") != self.tenant_id.lower()
            or capability.get("lifecycle_generation") != self._lifecycle_generation
            or capability.get("chat_generation") != self._chat_generation(conv_id)
            or self._disconnecting
            or conv_id in self._retiring_chats
        ):
            logger.warning("agent365 card action rejected: invalid or mismatched capability")
            return JSONResponse({"status": "card_action_rejected"}, status_code=403)
        choice = capability["choices"].get(str(value.get("choice_id") or ""))
        if choice is None:
            logger.warning("agent365 card action rejected: invalid choice")
            return JSONResponse({"status": "card_action_rejected"}, status_code=403)
        if kind == _CARD_KIND_EXEC_APPROVAL and not capability["resolver"].get("request_id"):
            logger.warning("agent365 card action rejected: missing approval request binding")
            return JSONResponse({"status": "card_action_rejected"}, status_code=403)
        # Consume only after every binding and the opaque choice validate. A
        # mismatched user must not be able to invalidate the owner's card.
        if kind == _CARD_KIND_EXEC_APPROVAL:
            session_key = str(capability["resolver"].get("session_key") or "")
            list_ok = True
            try:
                pending_ids = {
                    entry.get("request_id") for entry in self._gw_list_approvals(session_key)
                }
            except Exception:
                list_ok = False
                pending_ids = set()
            if capability["resolver"]["request_id"] not in pending_ids:
                self._card_capabilities.pop(nonce, None)
                # Prune sibling cards only from a list that was actually read;
                # an unreadable list says nothing about the other requests.
                for other_nonce, other in list(self._card_capabilities.items()) if list_ok else []:
                    if (
                        other.get("kind") == _CARD_KIND_EXEC_APPROVAL
                        and other["resolver"].get("session_key") == session_key
                        and other["resolver"].get("request_id") not in pending_ids
                    ):
                        self._card_capabilities.pop(other_nonce, None)
                logger.info("agent365 exec_approval: request no longer pending")
                return JSONResponse({"status": "card_action", "kind": kind})
        self._card_capabilities.pop(nonce, None)
        resolver = capability["resolver"]
        action_generation = int(capability["lifecycle_generation"])
        action_chat_generation = int(capability["chat_generation"])
        action_task = asyncio.current_task()
        if action_task is not None:
            self._card_action_tasks_by_chat.setdefault(conv_id, set()).add(action_task)
        try:
            if kind == _CARD_KIND_EXEC_APPROVAL:
                resolved = self._gw_resolve_approval(
                    str(resolver.get("session_key") or ""),
                    choice,
                    request_id=str(resolver["request_id"]),
                )
                if resolved == 0:
                    logger.info("agent365 exec_approval: request no longer pending")
            elif kind == _CARD_KIND_SLASH_CONFIRM:
                follow = await self._gw_resolve_slash_confirm(
                    str(resolver.get("session_key") or ""),
                    str(resolver.get("confirm_id") or ""),
                    choice,
                )
                if (
                    follow
                    and self._lifecycle_is_current(action_generation)
                    and self._chat_lifecycle_is_current(conv_id, action_chat_generation)
                ):
                    # Post the follow-up after the HTTP ack so connector retries
                    # cannot hit a consumed capability while send_reply is slow.
                    follow_text = str(follow)
                    click_id = str(activity.get("id") or "").strip()
                    slash_session_key = str(resolver.get("session_key") or "")
                    slash_origin = self._ledger_record_for_message(click_id, conv_id)
                    if slash_origin is None or not self._is_own_turn_authority(slash_origin):
                        admission_key = slash_session_key or f"agent365:{conv_id}"
                        self.admit_turn_authority(
                            activity,
                            admission_key,
                            message_id=click_id,
                            authorized_user_id=authorized_user_id or user_id,
                        )
                        slash_origin = self._ledger_record_for_message(click_id, conv_id)
                        if slash_origin is None or not self._is_own_turn_authority(slash_origin):
                            slash_origin = None

                    async def _post_slash_confirm_follow() -> None:
                        await self._send_reply_activity(
                            inbound=activity,
                            content=follow_text,
                            log_context="slash_confirm",
                            reply_origin=slash_origin,
                        )

                    self._spawn_slash_confirm_followup(conv_id, _post_slash_confirm_follow())
            elif kind == _CARD_KIND_CLARIFY:
                clarify_id = str(resolver.get("clarify_id") or "")
                if choice == "__other__":
                    # The capability was consumed above. This free-text wait
                    # is the same human window as an open-ended clarify, so
                    # arm the TTL set before the gateway intercept. A mark
                    # failure must not leave the chat evictable.
                    if conv_id:
                        self._awaiting_text_chats[conv_id] = time.monotonic()
                    self._gw_mark_awaiting_text(clarify_id)
                else:
                    self._gw_resolve_clarify(clarify_id, choice)
        except Exception as e:
            logger.error("agent365 card action (%s) resolve failed: %s", kind, e)
        finally:
            if action_task is not None:
                tasks = self._card_action_tasks_by_chat.get(conv_id)
                if tasks is not None:
                    tasks.discard(action_task)
                    if not tasks:
                        self._card_action_tasks_by_chat.pop(conv_id, None)
        return JSONResponse({"status": "card_action", "kind": kind})

    # ── Slice 19s — BF streaming response protocol ────────────────────────

    @staticmethod
    def _metadata_requests_stream_final(
        metadata: dict[str, Any] | None,
    ) -> bool:
        """Whether this Hermes ``send`` is the completed personal reply.

        The stream consumer sets ``notify`` on a final send and
        ``expect_edits`` only when a later edit will grow the preview.
        A short reply is often that final send and nothing else (#161).
        Preview sends stay on the streaming-start path. Non-personal
        chats never consult this: they coalesce instead of streaming.
        """
        if not isinstance(metadata, dict):
            return False
        if metadata.get("expect_edits"):
            return False
        return metadata.get("notify") is True

    @staticmethod
    def _bf_error_parts(resp: Any) -> tuple[str, str]:
        """Return ``(error_code, error_body)`` from a connector response.

        ``error_body`` is the BF ``error`` object when present, otherwise
        a truncated response text. Empty when the response has neither.
        This is diagnostic only — a body is never treated as success.
        """
        code = ""
        body = ""
        parsed: Any = None
        try:
            raw = resp.json() if callable(getattr(resp, "json", None)) else None
        except Exception:
            raw = None
        if isinstance(raw, dict):
            parsed = raw
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                raw_code = err.get("code")
                if isinstance(raw_code, str):
                    code = raw_code
                message = err.get("message")
                if not isinstance(message, str):
                    message = ""
                body = json.dumps({"code": code, "message": message}, ensure_ascii=False)
            else:
                body = json.dumps(parsed, ensure_ascii=False)
        if not body:
            try:
                text = resp.text
            except Exception:
                text = ""
            if isinstance(text, str):
                body = text
        body = " ".join(body.split())[:500]
        return code, body

    def _log_personal_stream_edit_failure(
        self,
        *,
        phase: str,
        chat_id: str,
        message_id: str,
        finalize: bool,
        http_status: int | str,
        bf_error_code: str,
        bf_error_body: str,
        attempt: int,
    ) -> None:
        del chat_id, message_id, bf_error_body
        phase_out = (
            phase if phase in {"stream-start", "edit", "auto-finalize", "other"} else "other"
        )
        status_out = (
            http_status
            if isinstance(http_status, int) and 100 <= http_status <= 599
            else "none"
        )
        attempt_out = (
            attempt
            if isinstance(attempt, int) and 1 <= attempt <= _STREAM_EDIT_MAX_ATTEMPTS
            else 0
        )
        code_out = (
            bf_error_code
            if isinstance(bf_error_code, str) and bf_error_code in _PERSONAL_STREAM_BF_ERROR_CODES
            else "other"
        )
        logger.warning(
            "agent365 personal stream edit failed: phase=%s finalize=%s "
            "http_status=%s attempt=%s bf_error_code=%s",
            phase_out,
            bool(finalize),
            status_out,
            attempt_out,
            code_out,
        )

    def _stream_edit_should_retry(
        self,
        state: dict[str, Any],
        *,
        http_status: int | None,
        attempt: int,
    ) -> bool:
        """Retry only an open stream's transient edit (#83).

        No ``bf_stream_id`` means the opening POST. Retrying it can
        create a second stream. 403 and other 4xx are not retried:
        403 drops the stream, and a payload 4xx keeps it so a later
        final can still close the bubble.
        """
        if attempt >= _STREAM_EDIT_MAX_ATTEMPTS:
            return False
        if not state.get("bf_stream_id"):
            return False
        if http_status is None:
            return True
        return http_status in _STREAM_EDIT_RETRY_STATUSES

    async def _pause_before_stream_retry(
        self,
        chat_id: str,
        generation: int,
        chat_generation: int,
        client: Any,
        *,
        delay_sec: float | None = None,
    ) -> bool:
        """Wait out the streaming gap. False when the turn has moved on."""
        wait = _STREAMING_MIN_GAP_SEC if delay_sec is None else max(0.0, delay_sec)
        await asyncio.sleep(wait)
        return self._lifecycle_is_current(generation, client) and self._chat_lifecycle_is_current(
            chat_id, chat_generation
        )

    @staticmethod
    def _personal_stream_cap_remaining_sec(state: dict[str, Any], loop_now: float) -> float:
        opened_ts = state.get("opened_ts")
        age = loop_now - float(opened_ts) if isinstance(opened_ts, (int, float)) else 0.0
        return max(
            0.0,
            _TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC - _ANSWER_FINAL_STREAM_CAP_MARGIN_SEC - age,
        )

    def _stream_edit_retry_delay_sec(
        self,
        attempt: int,
        response: Any | None,
        state: dict[str, Any],
    ) -> float | None:
        """Delay before a stream-edit retry, or None when the cap forbids another POST."""
        from hermes_a365.outbound_retry import compute_backoff_delay_sec

        loop_now = asyncio.get_event_loop().time()
        remaining = self._personal_stream_cap_remaining_sec(state, loop_now)
        if remaining < _STREAMING_MIN_GAP_SEC:
            return None
        delay = compute_backoff_delay_sec(
            attempt,
            response,
            fallback_delay_sec=_STREAMING_MIN_GAP_SEC,
        )
        delay = max(delay, _STREAMING_MIN_GAP_SEC)
        capped = min(delay, remaining)
        if capped < _STREAMING_MIN_GAP_SEC:
            return None
        return capped

    @staticmethod
    def _personal_reply_anchor(reply_to: Any, inbound: dict[str, Any] | None) -> str:
        """Activity id this personal stream belongs to.

        A send carries ``reply_to``. An edit that opens the stream does
        not, so the cached inbound id is the turn. Stored on the stream
        so a later inbound upsert cannot retarget the guard.
        """
        if reply_to is not None and str(reply_to).strip():
            return str(reply_to).strip()
        if isinstance(inbound, dict):
            raw = inbound.get("id")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return ""

    def _remember_personal_final_anchor(self, chat_id: str, anchor: str) -> None:
        """Record that this reply anchor's final already landed."""
        token = str(anchor or "").strip()
        if not token:
            return
        key = str(chat_id)
        anchors = self._personal_final_landed.get(key)
        if anchors is None:
            anchors = set()
            self._personal_final_landed[key] = anchors
        anchors.add(token)

    def _personal_final_anchor_landed(self, chat_id: str, reply_to: Any) -> bool:
        """True when this reply_to already has an accepted final."""
        if reply_to is None:
            return False
        token = str(reply_to).strip()
        if not token:
            return False
        anchors = self._personal_final_landed.get(str(chat_id))
        return bool(anchors) and token in anchors

    def _nested_personal_hold(
        self, chat_id: str, *, record: TurnAuthorityRecord | None = None
    ) -> dict[str, Any]:
        """Return the buffered follow-up for this chat, creating it."""
        key = str(chat_id)
        hold = self._nested_personal_reply.get(key)
        if hold is None:
            self._nested_personal_seq += 1
            hold = {
                "id": f"nestedbuf:{self._nested_personal_seq}",
                "text": "",
                "posted": False,
            }
            if record is not None:
                hold["authority_record"] = record
            self._nested_personal_reply[key] = hold
        return hold

    async def _accept_nested_personal_send(
        self,
        *,
        chat_id: str,
        content: str,
        metadata: dict[str, Any] | None,
        inbound: dict[str, Any],
        validated_path: str | None,
    ) -> SendResult:
        """Hold a nested preview. Post one plain reply on the final.

        The outer 1:1 stream stays open. Tombstone the ids only after
        that final text has been sent, so a later edit is not stuck on
        the preview.
        """
        record = self._own_record_for_outbound(chat_id)
        if record is None:
            return SendResult(
                success=False,
                error=f"agent365 send: no turn authority for nested chat_id={chat_id!r}",
            )
        hold = self._nested_personal_hold(chat_id, record=record)
        hold["validated_path"] = validated_path or self._validated_path_for(chat_id)
        hold["text"] = _strip_streaming_cursor(content)
        if not self._metadata_requests_stream_final(metadata):
            return SendResult(success=True, message_id=str(hold["id"]))
        return await self._flush_nested_personal_reply(
            chat_id,
            hold,
            inbound=inbound,
            validated_path=validated_path,
            citations=(metadata or {}).get("citations"),
        )

    async def _edit_nested_personal_reply(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool,
    ) -> SendResult:
        """Update the held follow-up. Finalize posts it once."""
        hold = self._nested_personal_reply.get(str(chat_id))
        if hold is None or str(hold.get("id") or "") != str(message_id) or hold.get("posted"):
            return SendResult(success=True, message_id=str(message_id))
        hold["text"] = _strip_streaming_cursor(content)
        if not finalize:
            return SendResult(success=True, message_id=str(hold["id"]))
        inbound = self._inbound_for_record(hold.get("authority_record"), chat_id)
        if inbound is None:
            return SendResult(
                success=False,
                error=(f"agent365 edit_message: no turn authority for chat_id={chat_id!r}"),
            )
        validated_path = hold.get("validated_path")
        if not isinstance(validated_path, str):
            validated_path = self._validated_path_for(chat_id)
        return await self._flush_nested_personal_reply(
            chat_id,
            hold,
            inbound=inbound,
            validated_path=validated_path,
        )

    async def _flush_nested_personal_reply(
        self,
        chat_id: str,
        hold: dict[str, Any],
        *,
        inbound: dict[str, Any],
        validated_path: str | None,
        citations: Any = None,
    ) -> SendResult:
        """Post the held follow-up once, then tombstone its ids."""
        message_id = str(hold.get("id") or "")
        if hold.get("posted"):
            return SendResult(success=True, message_id=message_id)
        text = hold.get("text") if isinstance(hold.get("text"), str) else ""
        if not text:
            text = " "
        origin = hold.get("authority_record")
        reply_origin = origin if isinstance(origin, TurnAuthorityRecord) else None
        if reply_origin is None:
            return SendResult(
                success=False,
                error=f"agent365 send: nested hold has no authority for chat_id={chat_id!r}",
            )
        result = await self._send_reply_activity(
            inbound=inbound,
            content=text,
            log_context="send",
            citations=citations,
            validated_path=validated_path,
            reply_origin=reply_origin,
        )
        if not result.success:
            return result
        hold["posted"] = True
        self._record_recently_finalized(message_id, chat_id)
        if result.message_id:
            self._record_recently_finalized(result.message_id, chat_id)
        return SendResult(success=True, message_id=message_id)

    def _personal_outer_turn_still_open(self, chat_id: str) -> bool:
        """True while a nested personal turn is inside an outer one.

        Hermes runs an in-band follow-up, including its
        ``on_processing_complete``, before it cancels the outer stream
        consumer. Depth above 1 means that outer consumer is still live.
        """
        return self._personal_processing_depth.get(str(chat_id), 0) > 1

    def _release_personal_processing(self, chat_id: str) -> bool:
        """Drop one personal turn and report whether the outer one ended.

        A complete with no tracked start still finalizes. That keeps a
        turn-end close working when ``on_processing_start`` did not run.
        A nested complete leaves the outer stream open.
        """
        key = str(chat_id)
        depth = self._personal_processing_depth.get(key, 0)
        if depth <= 0:
            return True
        depth -= 1
        if depth <= 0:
            self._personal_processing_depth.pop(key, None)
            return True
        self._personal_processing_depth[key] = depth
        return False

    def _clear_personal_typing_suppression(self, chat_id: str) -> None:
        self._personal_stream_final_posted.discard(str(chat_id))

    @staticmethod
    def _personal_turn_ref_digest(conversation_id: str, message_id: str) -> str:
        def _len_prefixed(text: str) -> bytes:
            raw = text.encode("utf-8")
            return len(raw).to_bytes(4, "big") + raw

        payload = _len_prefixed(conversation_id) + _len_prefixed(message_id)
        return hashlib.sha256(payload).hexdigest()

    def _personal_conversation_type_for_chat(self, chat_id: str) -> str:
        inbound = self._cached_inbound_for(chat_id)
        conv = (inbound or {}).get("conversation") or {}
        return str(conv.get("conversationType") or "")

    def _enter_stream_overflow_limit(self, chat_id: str) -> Token:
        """Bind the stream-consumer overflow cap for this session task."""
        if self._personal_conversation_type_for_chat(chat_id) == "personal":
            limit: int | None = self._TEAMS_PERSONAL_STREAM_OVERFLOW_UTF16_LIMIT
        else:
            limit = None
        return _STREAM_OVERFLOW_LIMIT.set(limit)

    def _reset_stream_overflow_limit_for_task(self) -> None:
        token = _STREAM_OVERFLOW_RESET_TOKEN.get()
        if token is not None:
            try:
                _STREAM_OVERFLOW_LIMIT.reset(token)
            except ValueError:
                # Token was bound on another task (tests); clear this task's view.
                _STREAM_OVERFLOW_LIMIT.set(None)
            _STREAM_OVERFLOW_RESET_TOKEN.set(None)

    def _mark_personal_stream_final_posted(self, chat_id: str) -> None:
        """Record that a personal stream final landed for this turn (#185)."""
        key = str(chat_id)
        if key:
            self._personal_stream_final_posted.add(key)

    def _drop_stream_state_if_unopened(
        self,
        chat_id: str,
        message_id: str,
        state: dict[str, Any],
    ) -> None:
        """Drop a stream entry that never received a connector id.

        An opening POST that fails must not stay in ``_streams``. The
        next call would see ``is_first`` false, skip the 201 capture,
        and be unable to close the bubble Teams already opened (#161).
        """
        if state.get("bf_stream_id"):
            return
        # Disconnect and chat teardown tombstone whatever is still in
        # ``_streams``. Dropping an in-flight open first would let the
        # retry after reconnect post again.
        if (
            self._disconnecting
            or str(chat_id) in self._retiring_chats
            or str(chat_id) in self._registry_evicting_chats
        ):
            return
        current = self._streams.get((str(chat_id), str(message_id)))
        if current is not None and current is not state:
            return
        self._drop_stream_state(chat_id, message_id)

    async def _finalize_open_personal_stream(self, chat_id: str) -> None:
        """Post ``streamType=final`` for a personal stream still open.

        Called from ``on_processing_complete``, which runs after Hermes
        has cancelled the stream consumer. A missing final is what leaves
        the Teams Stop button up (#161). Non-personal chats deliver the
        merged turn-buffer body as ``streamType=final`` on one informative
        stream (#182).
        """
        message_id = self._active_stream_by_chat.get(str(chat_id))
        if not message_id:
            return
        inbound = self._cached_inbound_for(chat_id)
        conv = (inbound or {}).get("conversation") or {}
        if str(conv.get("conversationType") or "") != "personal":
            return
        state = self._streams.get((str(chat_id), str(message_id))) or {}
        content = state.get("last_content") or " "
        if not isinstance(content, str) or not content:
            content = " "
        result = await self.edit_message(str(chat_id), str(message_id), content, finalize=True)
        if not result.success:
            logger.warning(
                "agent365 personal stream turn-end finalize not accepted: "
                "chat_id=%s message_id=%s error=%s",
                chat_id,
                message_id,
                result.error,
            )

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
    ) -> SendResult:
        """Emit a Bot Framework streaming activity for this stream.

        Each call POSTs a *new* activity to the conversation's
        ``/activities`` endpoint — BF streaming activities are new
        POSTs, not PUTs against the original message. The first call
        for a given ``message_id`` starts a new stream
        (``streamSequence: 1``, no ``streamId``); the 201 response
        carries the BF-side ``streamId`` we use on every subsequent
        call. ``finalize=True`` swaps the activity ``type`` from
        ``typing`` to ``message``, sets ``streamType=final``, and
        omits ``streamSequence`` per the Microsoft spec. A finalize
        that does not yet have a ``streamId`` opens the stream first
        and then posts the final; success requires that final to be
        accepted (#161). Failures log bounded diagnostics (HTTP status and
        BF error code, not the raw body). Transient failures on an open stream
        are retried; other
        intermediate failures keep the stream (#83).

        Non-personal chats buffer locally and post one
        ``streamType=final`` on turn end (#182). Personal chats keep
        the ``streamType=streaming`` sequence above. Every streaming
        POST carries the AI-generated label; feedback ``channelData`` is
        final-only when enabled.

        Returns ``SendResult(success=False, ...)`` on missing inbound,
        disconnect, or rejected wire activities. A completed personal
        wire-final may return success without another post; plain-reply
        fallback after a failed stream open belongs to ``send()``. After
        a terminal 403 on an open stream, further edits and finals
        (``finalize=True``) on that message id are refused until the
        terminal-failure marker expires.

        Soft path (``202 ContentStreamSequenceOrderPreConditionFailed``):
        out-of-order requests get dropped server-side; we log and
        return success since the most recent sequence wins anyway.

        References:
        - https://learn.microsoft.com/en-us/microsoftteams/platform/bots/streaming-ux
        - https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/overview-custom-engine-agent
        """
        if not self._agent_turn_lifecycle_is_current():
            return SendResult(
                success=False,
                error="agent365 edit_message: agent turn lifecycle changed",
            )
        if self._disconnecting or str(chat_id) in self._retiring_chats:
            return SendResult(
                success=False,
                error="agent365 edit_message: adapter or chat is disconnecting",
            )
        if str(message_id).startswith("turnbuf:"):
            self._conversations.mark_used(chat_id)
            return self._replace_turn_buffer_segment(chat_id, message_id, content)
        if str(message_id).startswith("nestedbuf:"):
            self._conversations.mark_used(chat_id)
            return await self._edit_nested_personal_reply(
                str(chat_id), str(message_id), content, finalize=finalize
            )
        if str(message_id).startswith("progressoff:"):
            return SendResult(success=True, message_id=str(message_id))

        # Slice 19x-d (#4): streaming edits are clear outbound traffic;
        # mark the conversation as recently used so prune respects it.
        self._conversations.mark_used(chat_id)

        # Slice 19s-bis follow-up — drop a recently-finalized message_id
        # follow-up call as a successful no-op. See ``_recently_finalized``
        # docstring for the Hermes stream-consumer quirk this guards.
        loop_now = asyncio.get_event_loop().time()
        self._prune_recently_finalized(loop_now)
        recent = self._recently_finalized.get((str(chat_id), str(message_id)))
        if recent is not None:
            return SendResult(success=True, message_id="")

        if message_id.startswith("coalesced:"):
            state = self._coalesced_replies.get(message_id)
            if state is None:
                return SendResult(
                    success=False,
                    error="agent365 edit_message: unknown coalesced message id",
                )
            if str(state.get("chat_id") or "") != str(chat_id):
                return SendResult(
                    success=False,
                    error=("agent365 edit_message: coalesced message belongs to another chat"),
                )
            owner_inbound = state.get("inbound")
            if not isinstance(owner_inbound, dict):
                return SendResult(
                    success=False,
                    error="agent365 edit_message: invalid coalesced reply target",
                )
            return await self._edit_coalesced_reply(
                chat_id=chat_id,
                message_id=message_id,
                content=content,
                finalize=finalize,
                inbound=owner_inbound,
                loop_now=loop_now,
            )

        inbound = self._cached_inbound_for(chat_id)
        if not inbound:
            return SendResult(
                success=False,
                error=f"agent365 edit_message: no cached inbound for chat_id={chat_id!r}",
            )

        # DM-only: BF streaming-ux doc:
        # "Streaming bot message is available only for one-on-one chats."
        conv = inbound.get("conversation") or {}
        if str(conv.get("conversationType") or "") != "personal":
            return await self._edit_coalesced_reply(
                chat_id=chat_id,
                message_id=message_id,
                content=content,
                finalize=finalize,
                inbound=inbound,
                loop_now=loop_now,
            )

        if self._http_client is None or self._bridge_cfg is None:
            return SendResult(
                success=False,
                error="agent365 edit_message: adapter not connected",
            )
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client

        requested_message_id = str(message_id)
        requested_stream_key = (str(chat_id), requested_message_id)
        if (
            requested_stream_key not in self._streams
            and (str(chat_id), requested_message_id) in self._terminal_stream_failure_markers
        ):
            return SendResult(
                success=False,
                error="agent365 edit_message: stream retired after terminal failure",
            )
        if requested_stream_key not in self._streams and any(
            other_message_id == str(message_id)
            for other_chat_id, other_message_id in self._streams
            if other_chat_id != str(chat_id)
        ):
            return SendResult(
                success=False,
                error="agent365 edit_message: stream belongs to another chat",
            )

        active_msg_id = self._active_stream_by_chat.get(chat_id)
        if active_msg_id and (str(chat_id), active_msg_id) not in self._streams:
            self._active_stream_by_chat.pop(chat_id, None)
            active_msg_id = None
        if active_msg_id and active_msg_id != message_id:
            logger.info(
                "agent365 edit_message continuing active stream: "
                "chat_id=%s requested_message_id=%s active_message_id=%s "
                "finalize=%s",
                chat_id,
                message_id,
                active_msg_id,
                finalize,
            )
            message_id = active_msg_id

        stream_key = (str(chat_id), str(message_id))
        state = self._streams.get(stream_key)
        if state is None and any(
            other_message_id == str(message_id)
            for other_chat_id, other_message_id in self._streams
            if other_chat_id != str(chat_id)
        ):
            return SendResult(
                success=False,
                error="agent365 edit_message: stream belongs to another chat",
            )
        if state is not None and str(state.get("chat_id") or chat_id) != str(chat_id):
            return SendResult(
                success=False,
                error="agent365 edit_message: stream belongs to another chat",
            )
        if state is not None and (
            state.get("lifecycle_generation", generation) != generation
            or state.get("chat_generation", chat_generation) != chat_generation
        ):
            self._drop_stream_state(chat_id, message_id)
            return SendResult(
                success=False,
                error="agent365 edit_message: stream lifecycle expired",
            )
        if state is None:
            record = self._own_record_for_outbound(chat_id)
            inbound = self._inbound_for_record(record, chat_id)
            if inbound is None:
                return SendResult(
                    success=False,
                    error=f"agent365 edit_message: no turn authority for chat_id={chat_id!r}",
                )
            conv = inbound.get("conversation") or {}
            state = {
                "bf_stream_id": None,
                "sequence": 0,
                "last_emit_ts": 0.0,
                "opened_ts": loop_now,
                "finalize_failures": 0,
                "chat_id": str(chat_id),
                "lifecycle_generation": generation,
                "chat_generation": chat_generation,
                "reply_anchor": self._personal_reply_anchor(None, inbound),
                "authority_record": record,
                "validated_path": self._validated_path_for(chat_id),
            }
            self._streams[stream_key] = state
        auth_inbound = self._inbound_for_record(state.get("authority_record"), chat_id)
        if auth_inbound is not None:
            inbound = auth_inbound
            conv = inbound.get("conversation") or {}

        # Throttle — Microsoft recommends 1.5-2 s pacing even though the
        # hard limit is 1 req/s. Adapter-side rather than relying on the
        # stream consumer's per-tick edit interval.
        loop = asyncio.get_event_loop()
        now = loop.time()
        elapsed = now - state["last_emit_ts"]
        if elapsed < _STREAMING_MIN_GAP_SEC and state["last_emit_ts"] > 0.0:
            await asyncio.sleep(_STREAMING_MIN_GAP_SEC - elapsed)
        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            self._drop_stream_state_if_unopened(chat_id, message_id, state)
            return SendResult(
                success=False,
                error="agent365 edit_message: adapter lifecycle changed",
            )

        # #161: streamType=final without a streamId is 400 BadSyntax and
        # does not clear the Stop button. A first finalize opens the
        # stream, then posts the final once the 201 returns an id.
        wire_finalize = bool(finalize and state.get("bf_stream_id"))
        state["sequence"] += 1
        entity: dict[str, Any] = {"type": "streaminfo"}
        if state["bf_stream_id"]:
            entity["streamId"] = state["bf_stream_id"]
        if wire_finalize:
            entity["streamType"] = "final"
            # streamSequence MUST NOT be set on the final activity per
            # Microsoft's REST API spec.
        else:
            entity["streamType"] = "streaming"
            entity["streamSequence"] = state["sequence"]

        clean_content = _strip_streaming_cursor(content)
        # Track last-sent content for auto-finalize-stale-stream (slice
        # 19s-bis follow-up). BF requires non-empty text on the final
        # activity; if we end up auto-closing this stream because
        # Hermes never called finalize, we'll reuse this.
        state["last_content"] = clean_content
        activity: dict[str, Any] = {
            "type": "message" if wire_finalize else "typing",
            # Strip the streaming cursor — Hermes appends one for visual
            # feedback, but BF's prefix-match rule rejects activities
            # whose text doesn't start with the previously streamed
            # chunk. See _strip_streaming_cursor.
            "text": clean_content,
            "from": inbound.get("recipient") or {},
            "recipient": inbound.get("from") or {},
            "conversation": conv,
            "entities": [entity],
        }

        bridge = _import_bridge()
        activity["entities"].append(dict(bridge.AI_GENERATED_CONTENT_ENTITY))
        if wire_finalize and self._feedback_enabled:
            activity["channelData"] = dict(bridge.FEEDBACK_LOOP_CHANNEL_DATA)
        service_url = str(inbound.get("serviceUrl") or "").rstrip("/")
        conv_id = conv.get("id")
        if not service_url or not conv_id:
            self._drop_stream_state_if_unopened(chat_id, message_id, state)
            return SendResult(
                success=False,
                error="agent365 edit_message: serviceUrl or conversation.id missing",
            )
        url = _conversations_activities_url(service_url, conv_id)

        last_error = "agent365 edit_message failed"
        for attempt in range(1, _STREAM_EDIT_MAX_ATTEMPTS + 1):
            try:
                stream_path = state.get("validated_path")
                token_path = (
                    stream_path
                    if isinstance(stream_path, str)
                    else self._validated_path_for_inbound(inbound)
                )
                token, _path = await self._await_outbound(
                    chat_id,
                    bridge.acquire_reply_token(
                        client=client,
                        cfg=self._bridge_cfg,
                        activity=inbound,
                        fmi_cache=self._fmi_cache,
                        user_cache=self._user_cache,
                        bf_cache=self._bf_token_cache,
                        validated_path=token_path,  # L4 (#100)
                    ),
                )
                if not self._lifecycle_is_current(
                    generation, client
                ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                    self._drop_stream_state_if_unopened(chat_id, message_id, state)
                    return SendResult(
                        success=False,
                        error="agent365 edit_message: adapter lifecycle changed",
                    )
                resp = await self._await_outbound(
                    chat_id,
                    client.post(
                        url,
                        json=activity,
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=15.0,
                    ),
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last_error = str(e)
                self._log_personal_stream_edit_failure(
                    phase="edit",
                    chat_id=str(chat_id),
                    message_id=str(message_id),
                    finalize=finalize,
                    http_status="none",
                    bf_error_code="",
                    bf_error_body=last_error,
                    attempt=attempt,
                )
                if self._stream_edit_should_retry(state, http_status=None, attempt=attempt):
                    delay = self._stream_edit_retry_delay_sec(attempt, None, state)
                    if delay is None:
                        self._drop_stream_state_if_unopened(chat_id, message_id, state)
                        return SendResult(success=False, error=last_error)
                    logger.info(
                        "outbound send retry: call_site=adapter.edit_message "
                        "status=none attempt=%s/%s delay_sec=%.2f",
                        attempt,
                        _STREAM_EDIT_MAX_ATTEMPTS,
                        delay,
                    )
                    if not await self._pause_before_stream_retry(
                        chat_id,
                        generation,
                        chat_generation,
                        client,
                        delay_sec=delay,
                    ):
                        self._drop_stream_state_if_unopened(chat_id, message_id, state)
                        return SendResult(
                            success=False,
                            error="agent365 edit_message: adapter lifecycle changed",
                        )
                    continue
                self._drop_stream_state_if_unopened(chat_id, message_id, state)
                return SendResult(success=False, error=last_error)

            if (
                not self._lifecycle_is_current(generation, client)
                or not self._chat_lifecycle_is_current(chat_id, chat_generation)
                or self._streams.get(stream_key) is not state
            ):
                self._drop_stream_state_if_unopened(chat_id, message_id, state)
                return SendResult(
                    success=False,
                    error="agent365 edit_message: adapter lifecycle changed",
                )

            state["last_emit_ts"] = loop.time()

            # 201 with {"id": "<streamId>"} opens the stream. Capture it
            # even when an earlier failed open left this entry without an
            # id — otherwise the final cannot name the bubble (#161).
            if resp.status_code == 201 and not state.get("bf_stream_id"):
                try:
                    stream_id = (resp.json() or {}).get("id")
                except Exception:
                    stream_id = None
                if not stream_id:
                    code, body = self._bf_error_parts(resp)
                    self._log_personal_stream_edit_failure(
                        phase="edit",
                        chat_id=str(chat_id),
                        message_id=str(message_id),
                        finalize=finalize,
                        http_status=201,
                        bf_error_code=code,
                        bf_error_body=body or "201 without id",
                        attempt=attempt,
                    )
                    self._drop_stream_state(chat_id, message_id)
                    return SendResult(
                        success=False,
                        error="streaming start returned no id",
                    )
                state["bf_stream_id"] = str(stream_id)
                self._remember_bot_reply(str(stream_id), conversation_id=str(chat_id))
                self._active_stream_by_chat[chat_id] = message_id
                if finalize:
                    # The activity just sent was the open, not the final.
                    # Post streamType=final against the new id (#161).
                    return await self.edit_message(
                        chat_id, message_id, clean_content, finalize=True
                    )
                return SendResult(success=True, message_id=state["bf_stream_id"])

            if 200 <= resp.status_code < 300:
                # 202 is the happy path for subsequent calls. The body may
                # contain a ContentStreamSequenceOrderPreConditionFailed
                # signal (out-of-order); we log it and keep going since the
                # most-recent sequence wins server-side anyway.
                err_code = self._maybe_extract_error_code(resp)
                if err_code == "ContentStreamSequenceOrderPreConditionFailed":
                    logger.debug(
                        "agent365 edit_message: stream sequence %d arrived "
                        "out-of-order; server-side dedup retains the latest",
                        state["sequence"],
                    )
                if not state.get("bf_stream_id"):
                    # A 2xx that never named the stream cannot be closed.
                    # Drop the id-less entry so the next 201 is captured.
                    self._log_personal_stream_edit_failure(
                        phase="edit",
                        chat_id=str(chat_id),
                        message_id=str(message_id),
                        finalize=finalize,
                        http_status=resp.status_code,
                        bf_error_code="",
                        bf_error_body="2xx without a streamId; final not sent",
                        attempt=attempt,
                    )
                    self._drop_stream_state_if_unopened(chat_id, message_id, state)
                    return SendResult(
                        success=False,
                        error="streaming start returned no id",
                    )
                if wire_finalize:
                    self._drop_stream_state(chat_id, message_id)
                    self._record_recently_finalized(message_id, chat_id, loop_now)
                    self._mark_personal_stream_final_posted(chat_id)
                else:
                    state["last_accepted_content"] = clean_content
                return SendResult(success=True, message_id=state.get("bf_stream_id") or "")

            code, body = self._bf_error_parts(resp)
            self._log_personal_stream_edit_failure(
                phase="edit",
                chat_id=str(chat_id),
                message_id=str(message_id),
                finalize=finalize,
                http_status=resp.status_code,
                bf_error_code=code,
                bf_error_body=body,
                attempt=attempt,
            )

            if resp.status_code == 403:
                # Terminal — fall back. Drop stream state so the next call
                # starts cleanly. Map common Microsoft messages to short
                # error tags Hermes can surface to operators. The log line
                # above keeps the HTTP status and BF body (#83).
                err_msg = self._extract_error_message(resp)
                recovery_msg = ""
                try:
                    _err = (resp.json() or {}).get("error") or {}
                    if isinstance(_err, dict) and isinstance(_err.get("message"), str):
                        recovery_msg = _err.get("message")
                except Exception:
                    pass
                low = err_msg.lower()
                if (
                    wire_finalize
                    and code == "ContentStreamNotAllowed"
                    and state.get("bf_stream_id")
                    and "already completed" in low
                    and "canceled by user" not in low
                    and "cancelled by user" not in low
                ):
                    landed_id = str(state.get("bf_stream_id") or message_id)
                    anchor = str(state.get("reply_anchor") or "")
                    if not anchor:
                        anchor = self._personal_reply_anchor(None, inbound)
                    self._drop_stream_state(chat_id, message_id)
                    for tomb_id in {requested_message_id, str(message_id), landed_id}:
                        if tomb_id:
                            self._record_recently_finalized(tomb_id, chat_id, loop_now)
                    self._remember_personal_final_anchor(chat_id, anchor)
                    self._mark_personal_stream_final_posted(chat_id)
                    return SendResult(success=True, message_id=landed_id)
                if (
                    code == "ContentStreamNotAllowed"
                    and state.get("bf_stream_id")
                    and recovery_msg.strip()
                    and "already completed" not in low
                    and "exceeded streaming time" not in low
                    and "canceled by user" not in low
                    and "cancelled by user" not in low
                    and "message size too large" not in low
                ):
                    bf_stream_id = str(state["bf_stream_id"])
                    outcome = await self._auto_finalize_stale_stream(
                        chat_id=str(chat_id),
                        message_id=str(message_id),
                        inbound=inbound,
                        final_content=clean_content,
                        recovery_mode=True,
                    )
                    if outcome is True or (outcome == "already_completed" and wire_finalize):
                        if wire_finalize:
                            anchor = str(state.get("reply_anchor") or "") or (
                                self._personal_reply_anchor(None, inbound)
                            )
                            if outcome == "already_completed":
                                landed_id = str(state.get("bf_stream_id") or message_id)
                                for tomb_id in {requested_message_id, str(message_id), landed_id}:
                                    if tomb_id:
                                        self._record_recently_finalized(tomb_id, chat_id, loop_now)
                                self._remember_personal_final_anchor(chat_id, anchor)
                                self._mark_personal_stream_final_posted(chat_id)
                                return SendResult(success=True, message_id=landed_id)
                            self._remember_personal_final_anchor(chat_id, anchor)
                        else:
                            self._personal_stream_plain_fallback_pending[
                                str(chat_id)
                            ] = bf_stream_id
                        return SendResult(success=True, message_id=bf_stream_id)
                    if wire_finalize and _strip_streaming_cursor(
                        str(state.get("last_accepted_content") or "")
                    ) == _strip_streaming_cursor(clean_content):
                        self._personal_stream_plain_fallback_pending.pop(str(chat_id), None)
                        anchor = str(state.get("reply_anchor") or "") or (
                            self._personal_reply_anchor(None, inbound)
                        )
                        if anchor:
                            self._remember_personal_final_anchor(chat_id, anchor)
                            self._mark_personal_stream_final_posted(chat_id)
                    elif sid := str(state.get("bf_stream_id") or "").strip():
                        self._personal_stream_plain_fallback_pending[str(chat_id)] = sid
                if state.get("bf_stream_id"):
                    for raw in (
                        requested_message_id,
                        str(message_id),
                        str(state["bf_stream_id"]),
                    ):
                        token = str(raw or "").strip()
                        if token:
                            self._terminal_stream_failure_markers[(str(chat_id), token)] = loop_now
                    while len(self._terminal_stream_failure_markers) > _MAX_RECENTLY_FINALIZED:
                        self._terminal_stream_failure_markers.pop(
                            next(iter(self._terminal_stream_failure_markers))
                        )
                self._drop_stream_state(chat_id, message_id)
                short = err_msg
                if "exceeded streaming time" in low:
                    short = "streaming timeout"
                elif "canceled by user" in low or "cancelled by user" in low:
                    short = "streaming canceled by user"
                elif "message size too large" in low:
                    short = "streaming message too large"
                elif "already completed" in low:
                    short = "streaming already completed"
                if short == "streaming canceled by user":
                    cancel_key = str(chat_id)
                    if cancel_key:
                        self._personal_stream_cancelled.add(cancel_key)
                return SendResult(success=False, error=short)

            if resp.status_code == 429:
                last_error = "streaming rate limited"
            else:
                last_error = f"agent365 edit_message HTTP {resp.status_code}: {body}"
            # Transient failures on an open stream are retried. Anything
            # else keeps the stream (accept-and-continue) unless the 403
            # branch above already dropped it. Personal chats do not fall
            # over to the non-personal coalesce buffer: a second bubble
            # is the pre-#64 failure mode, and a plain send while this
            # stream is open is suppressed.
            if self._stream_edit_should_retry(state, http_status=resp.status_code, attempt=attempt):
                delay = self._stream_edit_retry_delay_sec(attempt, resp, state)
                if delay is None:
                    self._drop_stream_state_if_unopened(chat_id, message_id, state)
                    return SendResult(success=False, error=last_error)
                logger.info(
                    "outbound send retry: call_site=adapter.edit_message "
                    "status=%s attempt=%s/%s delay_sec=%.2f",
                    resp.status_code,
                    attempt,
                    _STREAM_EDIT_MAX_ATTEMPTS,
                    delay,
                )
                if not await self._pause_before_stream_retry(
                    chat_id,
                    generation,
                    chat_generation,
                    client,
                    delay_sec=delay,
                ):
                    self._drop_stream_state_if_unopened(chat_id, message_id, state)
                    return SendResult(
                        success=False,
                        error="agent365 edit_message: adapter lifecycle changed",
                    )
                continue
            self._drop_stream_state_if_unopened(chat_id, message_id, state)
            return SendResult(success=False, error=last_error)

        self._drop_stream_state_if_unopened(chat_id, message_id, state)
        return SendResult(success=False, error=last_error)

    async def _auto_finalize_stale_stream(
        self,
        *,
        chat_id: str,
        message_id: str,
        inbound: dict[str, Any],
        final_content: str | None = None,
        recovery_mode: bool = False,
    ) -> bool | str:
        """Emit a synthetic ``streamType=final`` POST to close a stream
        that Hermes' consumer abandoned without calling
        ``edit_message(finalize=True)``. Best-effort: any failure here
        leaves the stream in its prior state; the next ``send()`` /
        finalize will retry or BF will eventually time out at 2 min.

        Slice 19s-bis follow-up — observed when Hermes segments at
        ``interim_assistant_messages`` boundaries: the consumer flips to
        a new ``_message_id`` without firing finalize=True for the old
        one, leaving stream A as a stuck typing indicator while stream B
        opens beside it.
        """
        state = self._streams.get((str(chat_id), str(message_id)))
        if state is None or not state.get("bf_stream_id"):
            # Nothing to close, or never received a stream id from
            # Microsoft (stream-start failed). Just drop the slot.
            self._drop_stream_state(chat_id, message_id)
            return not recovery_mode
        auth_inbound = self._inbound_for_record(state.get("authority_record"), chat_id)
        if auth_inbound is not None:
            inbound = auth_inbound
        generation = self._lifecycle_generation
        chat_generation = self._chat_generation(chat_id)
        client = self._http_client
        if (
            client is None
            or not self._lifecycle_is_current(generation, client)
            or not self._chat_lifecycle_is_current(chat_id, chat_generation)
        ):
            return False

        bf_stream_id = state["bf_stream_id"]
        conv = inbound.get("conversation") or {}
        service_url = str(inbound.get("serviceUrl") or "").rstrip("/")
        conv_id = conv.get("id")
        if not service_url or not conv_id:
            self._drop_stream_state(chat_id, message_id)
            return not recovery_mode

        # BF rejects final activities with empty text (400 BadSyntax).
        # Use the last content we streamed for this stream; fall back to
        # a single space if nothing was tracked. The text content is
        # what becomes the visible bubble's final state, so this is
        # also what the user reads.
        final_text = (
            final_content if final_content is not None else (state.get("last_content") or " ")
        )
        bridge = _import_bridge()
        activity = {
            "type": "message",
            "text": final_text,
            "from": inbound.get("recipient") or {},
            "recipient": inbound.get("from") or {},
            "conversation": conv,
            "entities": [
                {
                    "type": "streaminfo",
                    "streamId": bf_stream_id,
                    "streamType": "final",
                },
                dict(bridge.AI_GENERATED_CONTENT_ENTITY),
            ],
        }
        url = _conversations_activities_url(service_url, conv_id)
        try:
            token, _path = await self._await_outbound(
                chat_id,
                bridge.acquire_reply_token(
                    client=client,
                    cfg=self._bridge_cfg,
                    activity=inbound,
                    fmi_cache=self._fmi_cache,
                    user_cache=self._user_cache,
                    bf_cache=self._bf_token_cache,
                    validated_path=self._validated_path_for_inbound(inbound),  # L4 (#100)
                ),
            )
            if not self._lifecycle_is_current(
                generation, client
            ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
                return False
            resp = await self._await_outbound(
                chat_id,
                client.post(
                    url,
                    json=activity,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=15.0,
                ),
            )
        except Exception as e:
            self._log_personal_stream_edit_failure(
                phase="auto-finalize",
                chat_id=chat_id,
                message_id=message_id,
                finalize=True,
                http_status="none",
                bf_error_code="",
                bf_error_body=str(e),
                attempt=1,
            )
            if recovery_mode:
                return False
            return self._record_stale_finalize_failure(
                chat_id=chat_id,
                message_id=message_id,
                state=state,
                reason=str(e),
            )

        if not self._lifecycle_is_current(
            generation, client
        ) or not self._chat_lifecycle_is_current(chat_id, chat_generation):
            return False

        if 200 <= resp.status_code < 300:
            if not recovery_mode:
                logger.info(
                    "agent365 auto-finalize stale stream %s: status=%s",
                    bf_stream_id,
                    resp.status_code,
                )
            self._drop_stream_state(chat_id, message_id)
            loop_now = asyncio.get_event_loop().time()
            self._record_recently_finalized(message_id, chat_id, loop_now)
            self._mark_personal_stream_final_posted(chat_id)
            return True

        code, body = self._bf_error_parts(resp)
        self._log_personal_stream_edit_failure(
            phase="auto-finalize",
            chat_id=chat_id,
            message_id=message_id,
            finalize=True,
            http_status=resp.status_code,
            bf_error_code=code,
            bf_error_body=body,
            attempt=1,
        )
        if recovery_mode:
            em = self._extract_error_message(resp).casefold()
            if (
                resp.status_code == 403
                and code == "ContentStreamNotAllowed"
                and "already completed" in em
                and "cancel" not in em
            ):
                self._drop_stream_state(chat_id, message_id)
                return "already_completed"
            return False
        return self._record_stale_finalize_failure(
            chat_id=chat_id,
            message_id=message_id,
            state=state,
            reason=f"HTTP {resp.status_code} {code} {body}".strip(),
        )

    def _record_stale_finalize_failure(
        self,
        *,
        chat_id: str,
        message_id: str,
        state: dict[str, Any],
        reason: str,
    ) -> bool:
        """Return True when the failed stale stream was force-dropped.

        One failed close blocks the replacement stream to avoid
        knowingly interleaving activities. Repeated failure or an
        already-expired stream id is treated as dead BF state; force-drop
        it so the chat cannot wedge forever.
        """
        loop_now = asyncio.get_event_loop().time()
        failures = int(state.get("finalize_failures") or 0) + 1
        state["finalize_failures"] = failures
        opened_ts = state.get("opened_ts")
        if not isinstance(opened_ts, (int, float)):
            opened_ts = loop_now
            state["opened_ts"] = opened_ts
        age = loop_now - float(opened_ts)
        if failures >= _STREAMING_FINALIZE_MAX_FAILURES or age >= _STREAMING_FORCE_DROP_AFTER_SEC:
            del reason
            logger.warning("agent365 stale stream force-dropped after finalize failure")
            self._drop_stream_state(chat_id, message_id)
            self._record_recently_finalized(message_id, chat_id, loop_now)
            return True
        return False

    def _record_recently_finalized(
        self,
        message_id: str,
        chat_id: str,
        now: float | None = None,
    ) -> None:
        finalized_at = asyncio.get_event_loop().time() if now is None else now
        self._prune_recently_finalized(finalized_at)
        self._recently_finalized[(str(chat_id), str(message_id))] = finalized_at
        while len(self._recently_finalized) > _MAX_RECENTLY_FINALIZED:
            self._recently_finalized.pop(next(iter(self._recently_finalized)))

    def _prune_recently_finalized(self, now: float) -> None:
        """Drop expired personal-stream tombstones and failure markers."""
        cutoff = now - self._recently_finalized_ttl_sec
        for store in (self._recently_finalized, self._terminal_stream_failure_markers):
            for key, marked_at in list(store.items()):
                if marked_at < cutoff:
                    store.pop(key, None)

    def _drop_stream_state(self, chat_id: str, message_id: str) -> None:
        """Clear ``self._streams[(chat_id, message_id)]`` and its chat slot.

        Called on finalize success and terminal errors so the next ``send()``
        for the same conversation starts a fresh stream cleanly.
        """
        self._streams.pop((str(chat_id), str(message_id)), None)
        # Only clear the chat-level slot if it points at the same id we're
        # cleaning up — protects against tool-progress streams clobbering
        # a content stream's slot (or vice versa).
        if self._active_stream_by_chat.get(chat_id) == message_id:
            self._active_stream_by_chat.pop(chat_id, None)

    def _uninstall_teardown_conversation_ids(
        self, activity: dict[str, Any], *, jwt_app_id: str = ""
    ) -> list[str]:
        """Every chat that must run uninstall teardown for this remove."""
        del jwt_app_id
        conv = activity.get("conversation")
        named = (
            str(conv.get("id")).strip()
            if isinstance(conv, dict) and isinstance(conv.get("id"), str)
            else ""
        )
        ordered: list[str] = []
        seen: set[str] = set()

        def add(chat_id: str) -> None:
            if chat_id and chat_id not in seen:
                seen.add(chat_id)
                ordered.append(chat_id)

        add(named)
        anchor = _parties_from_activity(activity)
        cached = self._conversations.get(named) if named else None
        if named and cached is not None and not anchor.absorb(_parties_from_ref(cached)):
            return ordered
        if not anchor.can_fan_out():
            return ordered
        for ref in self._conversations.items():
            if _same_uninstall_parties(anchor, _parties_from_ref(ref)):
                add(ref.conversation_id)
        if len(ordered) > 1:
            logger.info(
                "agent365 uninstall tearing down %d matched "
                "conversation(s) for the same user and bot",
                len(ordered),
            )
        return ordered

    def _uninstall_conversation_ids(
        self, activity: dict[str, Any], *, jwt_app_id: str = ""
    ) -> list[str]:
        """Registry rows to drop for ``installationUpdate`` remove (#358, #156)."""
        del jwt_app_id
        conv = activity.get("conversation")
        named = (
            str(conv.get("id")).strip()
            if isinstance(conv, dict) and isinstance(conv.get("id"), str)
            else ""
        )
        matched = self._uninstall_teardown_conversation_ids(activity)
        conv_type = (
            str(conv.get("conversationType") or "").strip().lower()
            if isinstance(conv, dict)
            else ""
        )
        if not conv_type and named:
            cached = self._conversations.get(named)
            if cached is not None:
                raw = cached.raw if isinstance(cached.raw, dict) else {}
                conv_raw = raw.get("conversation")
                if isinstance(conv_raw, dict):
                    conv_type = str(conv_raw.get("conversationType") or "").strip().lower()
        if named and conv_type == "personal":
            return [named]
        return matched

    def _retirement_not_adopted(self, chat_id: str) -> bool:
        """True when a pre-armed chat never entered teardown."""
        return (
            chat_id not in self._chat_teardown_tasks
            and chat_id not in self._registry_evicting_chats
            and not self._coalesced_reply_survivor_count_by_chat.get(chat_id, 0)
            and not self._lifecycle_owner_survivor_count_by_chat.get(chat_id, 0)
        )

    async def _release_unadopted_retirements(self, armed: list[str], committed: set[str]) -> None:
        for chat_id in armed:
            if not self._retirement_not_adopted(chat_id):
                continue
            if chat_id in committed:
                # The turn was already interrupted. Dropping the buffer
                # cancels a deferred retry that posts through
                # ``_send_reply_activity``, which does not consult
                # ``_retiring_chats``. Leave the Event set for the dying
                # turn's ContextVar, but drop it from the map so a later
                # turn is not stuck on it.
                await self._drop_turn_buffer(chat_id)
                for session_key in self._session_keys_for_chat(chat_id):
                    guard = self._agent_turn_guards.pop(session_key, None)
                    if guard is not None:
                        guard.set()
            else:
                # The turn is still alive. Clear a guard so it can finish,
                # and leave its buffer in place.
                for session_key in self._session_keys_for_chat(chat_id):
                    guard = self._agent_turn_guards.get(session_key)
                    if guard is not None:
                        guard.clear()
            self._retiring_chats.discard(chat_id)

    async def _signal_matched_agent_turns(
        self,
        chat_ids: list[str],
        committed: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Hard-interrupt and cancel every matched turn.

        Sibling turns are signalled together so one fence wait cannot
        serialise the rest. The interrupt runs off the loop. ``committed``
        records chats whose turn can no longer be rolled back: the fence
        wait is not undoable (#158).
        """
        pending: list[tuple[str, str, Any, Any]] = []
        seen: set[str] = set()
        current = asyncio.current_task()
        for chat_id in chat_ids:
            for session_key in self._session_keys_for_chat(chat_id):
                if session_key in seen:
                    continue
                seen.add(session_key)
                guard = self._agent_turn_guards.get(session_key)
                prior = (getattr(self, "_session_tasks", {}) or {}).get(session_key)
                pending.append((chat_id, session_key, guard, prior))

        async def signal_one(
            chat_id: str,
            session_key: str,
            guard: Any,
            prior: Any,
        ) -> dict[str, Any]:
            self._clear_session_pending_turn_state(session_key)
            if committed is not None:
                # The fence wait cannot be undone. Cancel the deferred retry
                # now so it cannot post through ``_send_reply_activity``
                # while this turn is being killed.
                committed.add(chat_id)
                await self._drop_turn_buffer(chat_id)
            interrupted = await self._hard_interrupt_session(session_key)
            if guard is not None:
                guard.set()
            if isinstance(prior, asyncio.Task) and not prior.done() and prior is not current:
                prior.cancel()
            return {
                "session_key": session_key,
                "prior": prior,
                "interrupted": interrupted,
            }

        if not pending:
            return []
        return list(await asyncio.gather(*(signal_one(*item) for item in pending)))

    async def _finish_matched_agent_turns(self, specs: list[dict[str, Any]]) -> None:
        """Await session-task cancellation concurrently and release settled mappings."""
        if not specs:
            return

        async def finish_one(spec: dict[str, Any]) -> None:
            session_key = str(spec["session_key"])
            try:
                await self.cancel_session_processing(session_key)
            except Exception:
                logger.warning(
                    "agent365 failed to cancel retired session %s",
                    session_key,
                    exc_info=True,
                )
                return
            # Let a just-cancelled asyncio task settle before deciding the
            # mapping. Do not wait out a cancellation-resistant body here;
            # Hermes' own cancel already bounds that wait at 5s.
            await asyncio.sleep(0)
            if not self._turn_mapping_releasable(
                session_key, spec.get("prior"), bool(spec.get("interrupted"))
            ):
                return
            self._session_key_to_conv.pop(session_key, None)
            self._agent_turn_guards.pop(session_key, None)

        await asyncio.gather(*(finish_one(spec) for spec in specs))

    async def _cancel_matched_agent_turns(self, chat_ids: list[str]) -> None:
        """Interrupt every matched Hermes turn, then wait for them together."""
        specs = await self._signal_matched_agent_turns(chat_ids)
        await self._finish_matched_agent_turns(specs)

    async def _commit_matched_agent_turns(self, chat_ids: list[str], committed: set[str]) -> None:
        """Interrupt matched turns, then wait for their session tasks.

        Irreversible. Call only after the cancellable uninstall phase has
        returned, and only from a shielded task so a cancel cannot observe
        a half-signalled sibling.
        """
        specs = await self._signal_matched_agent_turns(chat_ids, committed)
        await self._finish_matched_agent_turns(specs)

    async def _await_uninstall_commit(self, task: asyncio.Task[Any]) -> None:
        """Finish ``task`` even if this uninstall is cancelled more than once.

        Every wait is shielded, including the wait after the first cancel.
        A second cancel must not cancel the commit child mid-gather, or some
        matched turns would be interrupted and others left running. The
        caller still observes ``CancelledError`` after the child finishes.
        Same shape as ``_teardown_chat_state``.
        """
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        if task.cancelled():
            raise asyncio.CancelledError()
        exc = task.exception()
        if exc is not None:
            raise exc
        if cancelled:
            raise asyncio.CancelledError()

    async def _cancel_matched_outbound(self, chat_ids: list[str]) -> None:
        """Cancel in-flight outbound posts on every matched chat at once.

        Per-chat teardown also cancels these tasks, but it runs one chat
        after another and waits out the shutdown budget on each. Cancelling
        the whole set first stops a Copilot post while the personal chat is
        still tearing down. One wait covers every chat. Tasks that ignore
        cancellation are parked as survivors and removed from the outbound
        map so teardown does not spend a second shutdown budget on them.
        """
        current = asyncio.current_task()
        pending: dict[asyncio.Task[Any], str] = {}
        for chat_id in chat_ids:
            tasks = self._outbound_tasks_by_chat.get(chat_id)
            if not tasks:
                continue
            for task in list(tasks):
                if task is current:
                    continue
                if task.done():
                    self._consume_coalesced_reply_task_result(task)
                    continue
                pending[task] = chat_id
        if not pending:
            return
        for task in pending:
            task.cancel()
        _done, still_pending = await asyncio.wait(
            set(pending),
            timeout=_COALESCED_REPLY_SHUTDOWN_TIMEOUT_SEC,
        )
        for task in _done:
            self._consume_coalesced_reply_task_result(task)
        for task in still_pending:
            task.cancel()
            chat_id = pending[task]
            self._track_coalesced_reply_survivor(task, chat_id)
            tasks = self._outbound_tasks_by_chat.get(chat_id)
            if tasks is not None:
                tasks.discard(task)
                if not tasks:
                    self._outbound_tasks_by_chat.pop(chat_id, None)

    async def _teardown_conversation_without_registry(self, chat_id: str) -> bool:
        """Drop live chat state and bump generation without registry eviction."""
        chat_id = str(chat_id)
        current = asyncio.current_task()
        if current is not None:
            self._pre_auth_chat_task_done(chat_id, current)
        ok = await self._teardown_chat_state(chat_id)
        if ok and self._conversations.get(chat_id) is not None:
            self._retiring_chats.discard(chat_id)  # #358 proactive after teardown
        return ok

    async def _evict_armed_conversations(
        self,
        ordered: list[str],
        armed: list[str],
        finished: set[str],
        failed_holder: list[bool],
        committed: set[str],
        *,
        registry_evict_ids: set[str] | None = None,
    ) -> bool:
        """Evict ``ordered``, skipping chats already settled in this call."""
        for chat_id in ordered:
            if chat_id in finished:
                continue
            generation_before = self._chat_generation(chat_id)
            try:
                if registry_evict_ids is not None and chat_id not in registry_evict_ids:
                    adopted = await self._teardown_conversation_without_registry(chat_id)
                else:
                    adopted = await self._evict_conversation(chat_id)
            except asyncio.CancelledError:
                # ``_evict_conversation`` re-raises only after a shielded
                # eviction task has finished. A cancel during persist-owner
                # activation raises before teardown, and that chat must be
                # retried. Generation advances only once teardown starts.
                if self._chat_generation(chat_id) != generation_before:
                    finished.add(chat_id)
                raise
            finished.add(chat_id)
            if not adopted:
                failed_holder[0] = True
        if failed_holder[0]:
            await self._release_unadopted_retirements(armed, committed)
        return not failed_holder[0]

    async def _evict_armed_after_cancel(
        self,
        ordered: list[str],
        armed: list[str],
        finished: set[str],
        failed_holder: list[bool],
        committed: set[str],
        *,
        registry_evict_ids: set[str] | None = None,
    ) -> bool:
        """Finish armed teardowns after this uninstall task was cancelled.

        ``uncancel`` clears the count so the remaining awaits can run.
        The cancel is restored afterwards so the caller still sees
        ``CancelledError``. A second cancel rolls back chats that never
        entered teardown instead of leaving them in ``_retiring_chats``.
        """
        current = asyncio.current_task()
        if current is not None:
            while current.cancelling():
                current.uncancel()
        try:
            # Do not interrupt agent turns here. A second cancel rolls back
            # chats that never entered teardown; those turns must still be
            # able to finish. Turns are interrupted only after the
            # cancellable phase returns, or from per-chat teardown once
            # that chat is adopted (#156, #158).
            await self._cancel_matched_outbound(ordered)
            return await self._evict_armed_conversations(
                ordered,
                armed,
                finished,
                failed_holder,
                committed,
                registry_evict_ids=registry_evict_ids,
            )
        finally:
            if current is not None and current.cancelling() == 0:
                current.cancel()

    async def _evict_conversations(
        self,
        chat_ids: list[str],
        *,
        registry_evict_ids: set[str] | None = None,
    ) -> bool:
        """Retire each chat via the existing teardown + registry eviction.

        Optional ``registry_evict_ids`` limits which rows ``_conversations.evict``
        removes after teardown (#358). Every target is added to ``_retiring_chats``
        before the first await
        so a sibling turn cannot post while this chat's teardown is still
        starting. In-flight outbound posts on all of those chats are
        cancelled together before any model turn is interrupted. That
        outbound wait is the cancellable phase: a second cancel there rolls
        the sibling back with its turn still running. Only after that wait
        returns are matched turns hard-interrupted, still before personal
        teardown waits. If this task is cancelled after arming, teardown is
        finished (or, if a second cancel arrives, unadopted chats are
        dropped) so a sibling cannot stay stuck in ``_retiring_chats``.
        """
        ordered: list[str] = []
        seen: set[str] = set()
        for raw_id in chat_ids:
            chat_id = str(raw_id or "").strip()
            if chat_id and chat_id not in seen:
                seen.add(chat_id)
                ordered.append(chat_id)
        armed: list[str] = []
        for chat_id in ordered:
            if chat_id not in self._retiring_chats:
                self._retiring_chats.add(chat_id)
                armed.append(chat_id)
        finished: set[str] = set()
        failed_holder = [False]
        # Chats whose model turn has been interrupted. A later rollback
        # cannot revive that turn, so it must drop the deferred retry.
        committed: set[str] = set()
        outcome: bool | None = None
        try:
            await self._cancel_matched_outbound(ordered)
            commit = asyncio.create_task(
                self._commit_matched_agent_turns(ordered, committed),
                name="agent365-uninstall-turn-shutdown",
            )
            await self._await_uninstall_commit(commit)
            outcome = await self._evict_armed_conversations(
                ordered,
                armed,
                finished,
                failed_holder,
                committed,
                registry_evict_ids=registry_evict_ids,
            )
            return outcome
        except asyncio.CancelledError:
            try:
                outcome = await self._evict_armed_after_cancel(
                    ordered,
                    armed,
                    finished,
                    failed_holder,
                    committed,
                    registry_evict_ids=registry_evict_ids,
                )
            except asyncio.CancelledError:
                await self._release_unadopted_retirements(armed, committed)
                raise
            raise
        finally:
            if outcome is None:
                await self._release_unadopted_retirements(armed, committed)

    async def _evict_conversation(self, chat_id: str) -> bool:
        chat_id = str(chat_id)
        owner = await self._activate_persist_owner()
        current = asyncio.current_task()
        if current is not None:
            # The eviction request becomes the teardown owner. Its child must
            # cancel older pre-auth work for this chat without cancelling the
            # parent request that is awaiting the child.
            self._pre_auth_chat_task_done(chat_id, current)
        task = self._registry_eviction_tasks.get(chat_id)
        if task is None or task.done():
            if len(self._registry_eviction_tasks) >= _MAX_INBOUND_TASKS:
                return False
            state, mutation = _reserve_persist_mutation(self._conversations_path, owner)
            if mutation is None:
                return False
            reservation = (state, mutation, owner)
            self._registry_evicting_chats.add(chat_id)
            task = asyncio.create_task(self._evict_conversation_impl(chat_id, reservation))
            self._registry_eviction_tasks[chat_id] = task
            task.add_done_callback(
                lambda completed, owner=chat_id: self._registry_eviction_done(owner, completed)
            )

        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        completed = task.result()
        if cancelled:
            raise asyncio.CancelledError()
        return completed is not False

    async def _evict_conversation_impl(
        self,
        chat_id: str,
        reservation: tuple[dict[str, Any], int, int],
    ) -> bool:
        try:
            if not await self._teardown_chat_state(chat_id):
                _complete_persist_mutation(reservation[0], reservation[1])
                return False
            self._seen_inbounds_this_lifetime.discard(chat_id)
            evicted = self._conversations.evict(chat_id)
        except BaseException:
            _complete_persist_mutation(reservation[0], reservation[1])
            raise
        if evicted:
            await self._persist_conversations(reservation)
        else:
            _complete_persist_mutation(reservation[0], reservation[1])
        return True

    def _registry_eviction_done(self, chat_id: str, task: asyncio.Task[bool]) -> None:
        if self._registry_eviction_tasks.get(chat_id) is task:
            self._registry_eviction_tasks.pop(chat_id, None)
            self._registry_evicting_chats.discard(chat_id)
        self._consume_coalesced_reply_task_result(task)

    async def _teardown_chat_state(self, chat_id: str) -> bool:
        chat_id = str(chat_id)
        cleanup_task = self._chat_teardown_tasks.get(chat_id)
        if cleanup_task is None or cleanup_task.done():
            if self._advance_chat_generation(chat_id) is None:
                return False
            self._retiring_chats.add(chat_id)
            cleanup_task = asyncio.create_task(self._teardown_chat_state_impl(chat_id))
            self._chat_teardown_tasks[chat_id] = cleanup_task
            cleanup_task.add_done_callback(
                lambda task, owner=chat_id: self._chat_teardown_done(owner, task)
            )

        cancelled = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cancelled = True
        cleanup_task.result()
        if cancelled:
            raise asyncio.CancelledError()
        return True

    def _chat_teardown_done(self, chat_id: str, task: asyncio.Task[None]) -> None:
        if self._chat_teardown_tasks.get(chat_id) is task:
            self._chat_teardown_tasks.pop(chat_id, None)
            if not self._coalesced_reply_survivor_count_by_chat.get(chat_id, 0):
                self._retiring_chats.discard(chat_id)
        self._consume_coalesced_reply_task_result(task)

    async def _teardown_chat_state_impl(self, chat_id: str) -> None:
        """L3 (#105): drop every live stream / coalesced-reply / coalesced-status
        slot for ``chat_id`` and cancel their debounce watchdog tasks.

        Called on lifecycle **evict** (uninstall). Without this, the registry
        ref is dropped but the coalesced-reply / status watchdogs keep running
        and later fire a doomed POST into a conversation the tenant already
        removed the agent from. Pops are no-ops when a slot is absent, so it's
        safe to call unconditionally."""
        current = asyncio.current_task()

        for session_key in self._session_keys_for_chat(chat_id):
            self._clear_session_pending_turn_state(session_key)
        await self._retire_chat_agent_turns(chat_id)

        self._retire_turn_authorities(conversation_id=chat_id)
        for auth_key in list(self._coalesced_turn_authority):
            if auth_key[0] == chat_id:
                self._coalesced_turn_authority.pop(auth_key, None)

        task_chats: dict[asyncio.Task[Any], str] = {
            task: owner_chat_id
            for task, owner_chat_id in self._coalesced_reply_survivors.items()
            if owner_chat_id == chat_id
        }
        for task in self._card_action_tasks_by_chat.get(chat_id, set()):
            if task is not current:
                task_chats[task] = chat_id
        for task in self._slash_confirm_followup_tasks_by_chat.get(chat_id, set()):
            if task is not current:
                task_chats[task] = chat_id
        for key, task in self._coalesced_status_tasks.items():
            state = self._coalesced_status.get(key) or {}
            if str(state.get("chat_id") or "") == chat_id and task is not current:
                task_chats[task] = chat_id
        for task in self._outbound_tasks_by_chat.get(chat_id, set()):
            if task is not current:
                task_chats[task] = chat_id
        for task in self._inbound_tasks_by_chat.get(chat_id, set()):
            if task is not current:
                task_chats[task] = chat_id
        for task in self._pre_auth_tasks_by_chat.get(chat_id, set()):
            if task is not current:
                task_chats[task] = chat_id
        reply_ids = {
            mid
            for mid, state in self._coalesced_replies.items()
            if isinstance(state, dict) and state.get("chat_id") == chat_id
        }
        active_mid = self._active_coalesced_reply_by_chat.get(chat_id)
        if active_mid is not None:
            reply_ids.add(active_mid)
        for message_id in reply_ids:
            state = self._coalesced_replies.get(message_id) or {}
            watchdog = self._coalesced_reply_tasks.get(message_id)
            if isinstance(watchdog, asyncio.Task):
                task_chats[watchdog] = chat_id
            elif watchdog is not None:
                watchdog.cancel()
            for task in (
                state.get("finalize_task"),
                state.get("finalize_owner_task"),
            ):
                if isinstance(task, asyncio.Task) and task is not current:
                    task_chats[task] = chat_id
        for task in task_chats:
            task.cancel()

        # Streaming slot.
        self._active_stream_by_chat.pop(chat_id, None)
        for stream_key in list(self._streams):
            if stream_key[0] == chat_id:
                self._streams.pop(stream_key, None)
        self._retire_turn_authorities(conversation_id=chat_id)
        # Every coalesced-reply generation for this chat, including a detached
        # generation whose finalize POST is currently in flight.
        active_mid = self._active_coalesced_reply_by_chat.pop(chat_id, None)
        if active_mid is not None:
            reply_ids.add(active_mid)
        for mid in reply_ids:
            self._drop_coalesced_reply_state(
                mid,
                cancel_task=False,
                restore_turn_target=False,
            )
        if task_chats:
            done, pending = await asyncio.wait(
                task_chats,
                timeout=_COALESCED_REPLY_SHUTDOWN_TIMEOUT_SEC,
            )
            for task in done:
                self._consume_coalesced_reply_task_result(task)
            for task in pending:
                task.cancel()
                self._track_coalesced_reply_survivor(task, chat_id)
        turn_keys = {
            key
            for mapping in (
                self._active_coalesced_reply_by_turn,
                self._coalesced_delivery_tail_by_turn,
                self._coalesced_generation_count_by_turn,
                self._coalesced_turn_owners,
            )
            for key in mapping
            if key[0] == chat_id
        }
        for turn_key in turn_keys:
            self._active_coalesced_reply_by_turn.pop(turn_key, None)
            self._coalesced_delivery_tail_by_turn.pop(turn_key, None)
            self._coalesced_generation_count_by_turn.pop(turn_key, None)
            self._coalesced_turn_owners.pop(turn_key, None)
        self._active_coalesced_reply_ids_by_chat.pop(chat_id, None)
        self._coalesced_generation_count_by_chat.pop(chat_id, None)
        target_order = self._coalesced_turn_target_order_by_chat.pop(chat_id, {})
        for turn_key in target_order:
            self._drop_coalesced_turn_target(turn_key)
        self._coalesced_turn_target_count_by_chat.pop(chat_id, None)
        self._copilot_member_added_pending.pop(str(chat_id), None)
        self._copilot_member_added_claims.pop(str(chat_id), None)
        await self._drop_turn_buffer(chat_id)
        for store in (self._recently_finalized, self._terminal_stream_failure_markers):
            for key in list(store):
                if key[0] == chat_id:
                    store.pop(key, None)
        self._personal_processing_depth.pop(chat_id, None)
        self._personal_stream_final_posted.discard(chat_id)
        self._personal_stream_cancelled.discard(str(chat_id))
        self._reset_stream_overflow_limit_for_task()
        self._personal_final_landed.pop(chat_id, None)
        self._nested_personal_reply.pop(chat_id, None)
        for consent_id, pending in list(self._pending_file_uploads.items()):
            if str(pending.get("conversation_id") or "") == chat_id:
                self._pending_file_uploads.pop(consent_id, None)
        # #80 — a retired chat must not keep accepting reactions on its replies.
        for message_id, meta in list(self._bot_reply_ids.items()):
            if str(meta.get("conversation_id") or "") == chat_id:
                self._bot_reply_ids.pop(message_id, None)
        for nonce, capability in list(self._card_capabilities.items()):
            if str(capability.get("conversation_id") or "") == chat_id:
                self._card_capabilities.pop(nonce, None)
        self._awaiting_text_chats.pop(chat_id, None)
        # Coalesced-status slots (keyed ``status:{chat}:{status_key}``) + their
        # watchdogs. Match on the stored chat_id, not a key prefix, since a
        # Teams chat id itself contains ':'.
        status_keys = [
            k
            for k, st in self._coalesced_status.items()
            if isinstance(st, dict) and st.get("chat_id") == chat_id
        ]
        for k in status_keys:
            self._coalesced_status.pop(k, None)
            task = self._coalesced_status_tasks.pop(k, None)
            if task is not None and task not in task_chats:
                task.cancel()

    @staticmethod
    def _extract_error_message(resp: Any) -> str:
        """Best-effort extraction of Microsoft's error message text."""
        try:
            body = resp.json() or {}
            err = body.get("error") or {}
            if isinstance(err, dict):
                msg = err.get("message")
                if isinstance(msg, str):
                    return msg
            return str(body)[:200]
        except Exception:
            try:
                return resp.text[:200]
            except Exception:
                return ""

    @staticmethod
    def _maybe_extract_error_code(resp: Any) -> str | None:
        """Return Microsoft's error code from a 2xx response body, if any.

        202 responses can carry a ``ContentStreamSequenceOrderPreConditionFailed``
        soft-error code in the body. Pure 2xx ``{}`` returns ``None``.
        """
        try:
            body = resp.json() or {}
        except Exception:
            return None
        err = body.get("error") or {}
        if isinstance(err, dict):
            code = err.get("code")
            if isinstance(code, str):
                return code
        return None

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        """Return chat metadata sourced from the durable registry."""
        ref = self._conversations.get(chat_id)
        if ref is None:
            return {"name": chat_id, "type": "personal", "chat_id": chat_id}
        chat_type = (
            "personal"
            if ref.chat_type == "personal"
            else ("group" if ref.chat_type == "groupChat" else "channel")
        )
        return {
            "name": ref.chat_name or chat_id,
            "type": chat_type,
            "chat_id": chat_id,
        }


# ---------------------------------------------------------------------------
# Plugin entry points
# ---------------------------------------------------------------------------


def check_requirements() -> bool:
    """Probe for the bridge runtime extras (FastAPI, httpx, pyjwt[crypto], uvicorn)."""
    try:
        import fastapi  # noqa: F401
        import httpx  # noqa: F401
        import jwt  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError:
        return False
    return True


def validate_config(config: Any) -> bool:
    """Plugin loader pre-flight check. We accept any config that has
    `A365_TENANT_ID` + `A365_APP_ID` available either via env or
    ``extra`` — and, if a slug is explicitly configured, that it is
    path-safe."""
    try:
        _validate_profile_env_permissions(_active_hermes_home())
    except RuntimeError as e:
        logger.error("agent365 configuration rejected: %s", e)
        return False
    extra = getattr(config, "extra", {}) or {}
    tenant = _profile_env("A365_TENANT_ID") or extra.get("tenant_id")
    app = _profile_env("A365_APP_ID") or extra.get("app_id")
    if not (tenant and app):
        return False
    # Review P2: reject an explicitly configured non-path-safe slug at
    # pre-flight (mirrors __init__'s fail-closed guard) rather than let the
    # adapter route to the shared "default" profile state.
    slug_raw = str(extra.get("slug") or _profile_env("AGENT_IDENTITY") or "")
    if slug_raw:
        try:
            validate_slug(slug_raw)
        except ValueError:
            logger.warning("agent365 configured slug is not path-safe; refusing to load")
            return False
    return True


def is_connected(config: Any) -> bool:
    """Plugin-loader liveness probe.

    Signature is ``Callable[[Any], bool]`` per
    ``gateway/platform_registry.py:64`` — the registry passes the
    ``PlatformConfig`` so the probe can inspect operator config without
    holding an adapter instance. We treat "configured well enough to
    connect" as the connection signal here, mirroring IRC's pattern;
    actual liveness is observable via ``GET /healthz`` once
    ``connect()`` has run.
    """
    return validate_config(config)


# Well-known Entra app id of the operator-side "Agent 365 CLI" custom
# client app (Microsoft's convention; created by setup_blueprint and
# carried across walkthroughs). Used to reseed ``~/a365.config.json``
# when sweep-collateral leaves it with an empty clientAppId.
_AGENT365_CLI_APP_ID = "58bfafcb-cfd6-4b3f-ba3b-a9e5848ac061"


# Slice 19r-bis (#25): the GA `a365` CLI reads its generated config from
# the XDG-standard location ``~/.config/a365/a365.generated.config.json``
# and does NOT honour our ``A365_GENERATED_CONFIG_PATH`` env var. When
# the operator chooses a non-XDG path, we ensure the CLI can still find
# the config by maintaining a symlink at the XDG location. Surfaced
# during the 2026-05-12 walkthrough as a setup-wizard gap.


def _xdg_generated_config_path(home: Path | None = None) -> Path:
    """Return the GA CLI's expected XDG path for the generated config."""
    base = home if home is not None else Path.home()
    return base / ".config" / "a365" / "a365.generated.config.json"


def _ensure_xdg_generated_config_symlink(
    target: Path,
    *,
    home: Path | None = None,
) -> dict[str, Any]:
    """Ensure the GA CLI can find the generated config at the XDG path.

    Returns a status dict::

        {"status": "noop|created|repaired|skipped_real_file|error",
         "xdg_path": str,
         "target": str,
         "message": str}

    Idempotent. Never clobbers an operator-owned real file at the XDG
    path — if a non-symlink exists there, returns ``skipped_real_file``
    with a clear message.
    """
    xdg_path = _xdg_generated_config_path(home)
    target_abs = target.resolve() if target.exists() else target.absolute()
    out: dict[str, Any] = {
        "status": "error",
        "xdg_path": str(xdg_path),
        "target": str(target_abs),
        "message": "",
    }

    # If the operator already keeps the generated config at the XDG
    # path directly, nothing to do.
    if target_abs == xdg_path.absolute():
        out["status"] = "noop"
        out["message"] = f"Generated config already at XDG path {xdg_path}; no symlink needed."
        return out

    # Ensure parent dir exists.
    try:
        xdg_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        out["message"] = f"Couldn't create {xdg_path.parent}: {e}"
        return out

    if xdg_path.is_symlink():
        try:
            current = xdg_path.readlink()
        except OSError as e:
            out["message"] = f"Couldn't read existing symlink {xdg_path}: {e}"
            return out
        current_abs = current if current.is_absolute() else xdg_path.parent / current
        if current_abs.resolve() == target_abs:
            out["status"] = "noop"
            out["message"] = f"XDG symlink already points at {target_abs}; no change."
            return out
        # Wrong target — repair.
        try:
            xdg_path.unlink()
            xdg_path.symlink_to(target_abs)
        except OSError as e:
            out["message"] = f"Couldn't repair symlink {xdg_path}: {e}"
            return out
        out["status"] = "repaired"
        out["message"] = (
            f"Repaired XDG symlink {xdg_path} → {target_abs} (was pointing at {current_abs})."
        )
        return out

    if xdg_path.exists():
        # Non-symlink file or directory — don't clobber.
        out["status"] = "skipped_real_file"
        out["message"] = (
            f"{xdg_path} is a real file/dir, not a symlink — leaving alone. "
            "Manually remove or back it up if you want the wizard to link "
            f"to {target_abs}."
        )
        return out

    # Doesn't exist — create.
    try:
        xdg_path.symlink_to(target_abs)
    except OSError as e:
        out["message"] = f"Couldn't create symlink {xdg_path}: {e}"
        return out
    out["status"] = "created"
    out["message"] = (
        f"Created XDG symlink {xdg_path} → {target_abs} so the GA `a365` CLI can find it."
    )
    return out


def _detect_drift(
    *,
    home: Path | None = None,
    hermes_home: Path | None = None,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Scan operator config files for drift that accumulates across
    walkthroughs. Returns a list of dicts shaped::

        {"key": str, "message": str, "fixer": Callable[[], None] | None}

    Each ``key`` is stable for tests + ordering. Empty list means no
    drift detected. Fix functions, where present, are safe to call in
    any order — they each touch a single file with a narrow write.

    Read-only — never mutates anything just by being called.

    Args:
        home: Override for ``Path.home()``. Defaults to the real home
            dir. Tests pass a tmp_path to isolate the filesystem reads.
        hermes_home: Override for the active Hermes profile home. When absent,
            ``<home>/.hermes`` preserves the historical/default-profile path.
        config: Override for the parsed ``~/.hermes/config.yaml``.
            Defaults to ``hermes_cli.config.load_config()``. Tests
            pass a synthetic dict to exercise stanza-shape branches.
    """
    import json as _json
    from pathlib import Path as _Path

    drift: list[dict[str, Any]] = []
    home_dir = home if home is not None else _Path.home()
    profile_home = hermes_home if hermes_home is not None else home_dir / ".hermes"
    operator_env = profile_home / ".env"
    agents_dir = profile_home / "agents"
    a365_config = home_dir / "a365.config.json"

    # Helpers — kept inline so this function has no module-level deps
    # that could fail at gateway-load time.
    def _read_env(path: _Path) -> dict[str, str]:
        if not path.is_file():
            return {}
        out: dict[str, str] = {}
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
        return out

    def _load_yaml_config() -> dict[str, Any] | None:
        if config is not None:
            return config
        try:
            from hermes_cli.config import load_config

            cfg_ = load_config()
            return cfg_ if isinstance(cfg_, dict) else None
        except Exception:
            return None

    def _load_json(path: _Path) -> dict[str, Any] | None:
        try:
            with open(path) as f:
                obj = _json.load(f)
            return obj if isinstance(obj, dict) else None
        except (OSError, _json.JSONDecodeError):
            return None

    env_vars = _read_env(operator_env)
    cfg = _load_yaml_config() or {}
    stanza = (
        cfg.get("gateway", {}).get("platforms", {}).get("agent365", {})
        if isinstance(cfg.get("gateway"), dict)
        else {}
    )
    extra = stanza.get("extra", {}) if isinstance(stanza, dict) else {}

    # 1. Stale A365_APP_ID — operator .env vs the latest generated
    #    config's agentBlueprintId. Indicates a prior register's
    #    output never propagated into the bootstrap env, so the
    #    bridge would authenticate against the wrong app.
    generated_path_hint = (
        env_vars.get("A365_GENERATED_CONFIG_PATH")
        or extra.get("generated_config_path")
        or str(home_dir / "a365.generated.config.json")
    )
    generated = _load_json(_Path(generated_path_hint)) or {}
    env_app = env_vars.get("A365_APP_ID", "")
    gen_app = str(generated.get("agentBlueprintId") or "")
    if env_app and gen_app and env_app != gen_app:
        drift.append(
            {
                "key": "app_id_stale",
                "message": (
                    f"A365_APP_ID in ~/.hermes/.env is {env_app[:8]}… but "
                    f"{generated_path_hint} carries {gen_app[:8]}… — "
                    "operator .env is stale (a prior register's output didn't propagate)."
                ),
                # interactive_setup's regular flow re-reads the
                # generated config + saves, so no auto-fixer needed.
                "fixer": None,
            }
        )

    # 2. Slug mismatch — config.yaml stanza references a slug that
    #    isn't present under ~/.hermes/agents/. Indicates the platform
    #    block survived a tenant change.
    stanza_slug = extra.get("slug")
    agent_slugs = (
        sorted(d.name for d in agents_dir.iterdir() if d.is_dir()) if agents_dir.is_dir() else []
    )
    if stanza_slug and agent_slugs and stanza_slug not in agent_slugs:
        drift.append(
            {
                "key": "slug_orphan",
                "message": (
                    f"config.yaml stanza slug={stanza_slug!r} but ~/.hermes/agents/ has "
                    f"{agent_slugs!r}. Platform block points at a non-existent per-agent dir."
                ),
                "fixer": None,
            }
        )

    # 3. ~/a365.config.json sweep collateral — missing or empty
    #    tenantId / clientAppId. Causes `update-endpoint --apply`
    #    to exit early with config-validation errors.
    cfg_json = _load_json(a365_config) if a365_config.is_file() else None
    needs_reseed = False
    detected_tenant = ""
    if not a365_config.is_file():
        # Missing file is fine if the operator works from a different
        # cwd; only warn when the platform stanza explicitly references
        # a different path that DOES exist.
        pass
    elif cfg_json is not None and (not cfg_json.get("tenantId") or not cfg_json.get("clientAppId")):
        needs_reseed = True
        # Detect tenant from az for the reseed hint.
        import subprocess as _subprocess

        try:
            r = _subprocess.run(
                ["az", "account", "show", "--query", "tenantId", "-o", "tsv"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if r.returncode == 0:
                detected_tenant = r.stdout.strip()
        except (OSError, _subprocess.TimeoutExpired):
            pass

    if needs_reseed:
        target_tenant = detected_tenant or env_vars.get("A365_TENANT_ID", "")

        def _reseed() -> None:
            cur = _load_json(a365_config) or {}
            if not cur.get("tenantId") and target_tenant:
                cur["tenantId"] = target_tenant
            if not cur.get("clientAppId"):
                cur["clientAppId"] = _AGENT365_CLI_APP_ID
            with open(a365_config, "w") as f:
                _json.dump(cur, f, indent=2)
                f.write("\n")

        drift.append(
            {
                "key": "a365_config_empty",
                "message": (
                    f"{a365_config} exists with empty tenantId/clientAppId — "
                    "`hermes a365 activity-bridge update-endpoint --apply` will fail."
                ),
                "fixer": _reseed if (target_tenant and a365_config.is_file()) else None,
            }
        )

    # Slice 19r-bis (#25). 5. XDG symlink for the generated config.
    #    The GA `a365` CLI reads ~/.config/a365/a365.generated.config.json
    #    and does NOT honour A365_GENERATED_CONFIG_PATH. If our generated
    #    config lives elsewhere, the XDG path must symlink to it or
    #    `a365 publish` fails with "agentBlueprintId missing".
    target_path = _Path(generated_path_hint)
    xdg_path = _xdg_generated_config_path(home_dir)
    if target_path.is_file() and target_path.resolve() != xdg_path.absolute():

        def _fix_xdg() -> None:
            _ensure_xdg_generated_config_symlink(target_path, home=home_dir)

        if not xdg_path.exists() and not xdg_path.is_symlink():
            drift.append(
                {
                    "key": "xdg_symlink_missing",
                    "message": (
                        f"GA `a365` CLI expects {xdg_path} but it's missing; "
                        f"your generated config lives at {target_path}. "
                        "`a365 publish` will fail with 'agentBlueprintId missing'."
                    ),
                    "fixer": _fix_xdg,
                }
            )
        elif xdg_path.is_symlink():
            try:
                current = xdg_path.readlink()
                current_abs = current if current.is_absolute() else xdg_path.parent / current
                if current_abs.resolve() != target_path.resolve():
                    drift.append(
                        {
                            "key": "xdg_symlink_wrong_target",
                            "message": (
                                f"{xdg_path} symlinks to {current_abs} but your generated "
                                f"config lives at {target_path}. The GA CLI may read stale data."
                            ),
                            "fixer": _fix_xdg,
                        }
                    )
            except OSError:
                pass
        # If xdg_path is a real (non-symlink) file, we don't flag drift
        # — the operator may have deliberately seeded it. Surface in
        # doctor instead if needed.

    # 4. generated_config_path in config.yaml stanza is unreachable
    #    or has an empty blueprint id. Indicates the stanza was
    #    written before the file was emitted (or pointed at a
    #    superseded path).
    stanza_gpath = extra.get("generated_config_path")
    if stanza_gpath:
        gp = _Path(stanza_gpath)
        if not gp.is_file():
            drift.append(
                {
                    "key": "generated_config_missing",
                    "message": (
                        f"config.yaml generated_config_path={stanza_gpath} doesn't exist — "
                        "stanza points at a superseded path or register never wrote it."
                    ),
                    "fixer": None,
                }
            )
        else:
            gen_at_stanza = _load_json(gp) or {}
            if not gen_at_stanza.get("agentBlueprintId"):
                drift.append(
                    {
                        "key": "generated_config_blank",
                        "message": (
                            f"{stanza_gpath} exists but agentBlueprintId is empty — "
                            "register apply must have failed or this is a stale empty seed."
                        ),
                        "fixer": None,
                    }
                )

    return drift


def _gate_env_secret_write(
    env_path: Path,
    *,
    prompt_yes_no: Any,
    print_warning: Any,
) -> bool:
    """CS-002 (#110): may ``env_path`` receive the blueprint client secret?

    The parent hermes_cli ``save_env_value`` deliberately *preserves* a
    pre-existing ``.env``'s mode (it only hardens files it creates), so
    by the time the wizard writes ``A365_BLUEPRINT_CLIENT_SECRET`` an
    already-permissive file (e.g. 0644) would silently stay permissive.

    Gate: a group/world-readable ``.env`` is offered a chmod-600 repair;
    declining that requires an explicit second confirmation that names
    the current mode and the risk. Anything else — stat failure, both
    prompts declined — refuses the write (fail-closed). A missing file
    passes: ``save_env_value`` hardens fresh files on create.

    Prompt/print hooks are injected so tests don't need the hermes_cli
    harness. Returns True when the secret write may proceed.
    """
    try:
        mode = stat.S_IMODE(env_path.stat().st_mode)
    except FileNotFoundError:
        return True
    except OSError as e:
        print_warning(
            f"Could not check permissions on {env_path} ({e}); refusing to write the secret there."
        )
        return False
    if not (mode & 0o077):
        return True
    print_warning(
        f"{env_path} is group/world-readable (mode {mode:03o}) — the "
        "blueprint client secret would be readable by other local users."
    )
    if prompt_yes_no(f"chmod 600 {env_path} before saving the secret?", True):
        try:
            os.chmod(env_path, 0o600)
        except OSError as e:
            print_warning(f"chmod failed ({e}); refusing to write the secret.")
            return False
        return True
    return bool(
        prompt_yes_no(
            f"Save the secret into {env_path} at mode {mode:03o} ANYWAY? "
            "(any local reader of the file can recover it)",
            False,
        )
    )


def _probe_secret_at_rest(
    tenant: str,
    app_id: str,
    *,
    provider: Any = None,
) -> tuple[bool, bool, str]:
    """#19: what does the secrets provider know about this identity?

    The wizard's ``agentBlueprintClientSecret is null`` branch predates the
    provider tier and reads a null there as Microsoft#408. Once an operator
    has moved the secret to rest that null is the *expected* state, and the
    remedy the wizard prints — ``register --apply --auto-recover-secret`` —
    mints a fresh secret that then outranks the stored one.

    Returns ``(found, reachable, label)``; never the secret itself. The
    wizard only needs to know one exists, and #5d forbids the value reaching
    a console line — keeping it out of the return type makes that structural.
    ``reachable`` is what stops the fix from creating a worse bug than it
    solves: a locked keychain must not be reported as an empty one, or the
    operator is sent to re-mint over a credential they already have.

    Extracted as a module-level helper for the same reason as
    ``_gate_env_secret_write``: ``interactive_setup`` lazy-imports the
    ``hermes_cli`` harness, which is not importable under bare ``pytest``.
    """
    return _probe_provider(tenant, app_id, provider=provider)


def interactive_setup() -> None:
    """``hermes gateway setup --platform agent365`` wizard.

    Assumes ``hermes a365 register --apply --m365 --aiteammate`` has
    already been run (the blueprint Entra app + permissions are set
    up). This wizard wires the platform side: bootstraps env vars in
    ``~/.hermes/.env``, ensures ``agent365`` is in ``plugins.enabled``
    in ``~/.hermes/config.yaml``, and writes the
    ``gateway.platforms.agent365`` block.

    Idempotent — re-running detects existing values and prompts
    update-vs-keep. Slice 19r-b adds a drift-detection pass that runs
    first: if any drift is found, the wizard surfaces it as warnings,
    runs auto-fixers for items that have them, and falls through to
    the regular reconfigure flow without asking again.

    Lazy-imports the ``hermes_cli.setup`` / ``hermes_cli.plugins_cmd``
    helpers so the plugin module stays importable in non-CLI contexts
    (gateway runtime, ``pytest`` without the harness).
    """
    import json
    import subprocess
    from pathlib import Path

    from hermes_cli.setup import (
        get_env_path,
        get_env_value,
        print_header,
        print_info,
        print_success,
        print_warning,
        prompt,
        prompt_choice,
        prompt_yes_no,
        save_env_value,
    )

    print_header("Microsoft Agent 365")

    # Slice 19r-b: drift detection pass.
    active_hermes_home = _active_hermes_home()
    drift = _detect_drift(hermes_home=active_hermes_home)
    drift_force_reconfigure = False
    if drift:
        print_warning(f"Found {len(drift)} configuration drift item(s):")
        for item in drift:
            print_info(f"  • [{item['key']}] {item['message']}")
        print()
        if prompt_yes_no(
            "Fix drift now (auto-fixers + reconfigure)?",
            True,
        ):
            applied = 0
            for item in drift:
                fixer = item.get("fixer")
                if callable(fixer):
                    try:
                        fixer()
                        print_success(f"  ✓ auto-fixed [{item['key']}]")
                        applied += 1
                    except Exception as e:
                        print_warning(f"  ✗ auto-fixer for [{item['key']}] failed: {e}")
            if applied:
                print_info(f"Auto-fixed {applied} item(s). Continuing to wizard to fix the rest…")
            drift_force_reconfigure = True
            print()
        else:
            print_info("Skipping drift fixes. Re-run the wizard if you change your mind.")

    existing_tenant = get_env_value("A365_TENANT_ID")
    existing_app = get_env_value("A365_APP_ID")
    if existing_tenant and existing_app and not drift_force_reconfigure:
        print_info(
            f"agent365: already configured (tenant={existing_tenant[:8]}…, app={existing_app[:8]}…)"
        )
        if not prompt_yes_no("Reconfigure agent365?", False):
            return

    print_info(
        "Wires Agent 365 into Hermes. Assumes `hermes a365 register --apply` has "
        "already created the blueprint + minted the client secret."
    )
    print_info(
        "Tunnel exposing localhost:3978 to public HTTPS is operator-territory "
        "(cloudflared / devtunnels / etc.); set up before `hermes gateway run`."
    )
    print()

    # 1. Generated config — required, drives detected defaults below.
    default_generated = str(Path.home() / "a365.generated.config.json")
    generated_path = prompt(
        "Path to a365.generated.config.json (emitted by `hermes a365 register`)",
        default=get_env_value("A365_GENERATED_CONFIG_PATH") or default_generated,
    )
    if not generated_path or not Path(generated_path).is_file():
        print_warning(
            f"{generated_path or '(blank)'} not found — "
            "run `hermes a365 register --apply` first, then re-run this wizard."
        )
        return
    save_env_value("A365_GENERATED_CONFIG_PATH", generated_path)

    # Slice 19r-bis (#25): ensure the GA `a365` CLI can find the
    # generated config at its XDG-standard location.
    xdg_result = _ensure_xdg_generated_config_symlink(Path(generated_path))
    if xdg_result["status"] == "created":
        print_success(xdg_result["message"])
    elif xdg_result["status"] == "repaired":
        print_info(xdg_result["message"])
    elif xdg_result["status"] == "skipped_real_file":
        print_warning(xdg_result["message"])
    elif xdg_result["status"] == "error":
        print_warning(
            f"Couldn't ensure XDG symlink: {xdg_result['message']}. "
            f"`a365 publish` may fail unless you manually `ln -s "
            f"{generated_path} {xdg_result['xdg_path']}`."
        )
    # status == "noop" is silent — no action needed.

    try:
        with open(generated_path) as f:
            gen = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print_warning(f"Couldn't parse {generated_path}: {e}")
        return

    detected_app = str(gen.get("agentBlueprintId") or "")
    detected_secret = str(gen.get("agentBlueprintClientSecret") or "")
    detected_endpoint = str(gen.get("messagingEndpoint") or "")

    # 2. Tenant id — prefer az context.
    detected_tenant = ""
    try:
        result = subprocess.run(
            ["az", "account", "show", "--query", "tenantId", "-o", "tsv"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            detected_tenant = result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass

    tenant = prompt(
        "Tenant id (GUID)",
        default=existing_tenant or detected_tenant,
    )
    if not tenant:
        print_warning("Tenant id required — skipping.")
        return
    save_env_value("A365_TENANT_ID", tenant)

    # 3. Blueprint app id — drift-check against detected.
    app = prompt(
        "Blueprint Entra app id (GUID)",
        default=existing_app or detected_app,
    )
    if not app:
        print_warning("App id required — skipping.")
        return
    save_env_value("A365_APP_ID", app)
    if existing_app and detected_app and existing_app != detected_app and app == detected_app:
        print_info(
            f"⚠️  Refreshed A365_APP_ID: {existing_app[:8]}… → {detected_app[:8]}… "
            "(now matches the latest register output; previous value was stale)."
        )

    # 4. Slug — slice 19r-a-bis (#22):
    #    - 1 dir: default to it (existing behaviour).
    #    - >1 dirs without an existing AGENT_IDENTITY: present a
    #      prompt_choice to avoid silently dropping the slug if the
    #      operator hits Enter on a freeform prompt.
    #    - 0 dirs: prompt freeform but re-prompt on blank (up to 3
    #      tries) to avoid silently writing an empty stanza.
    agents_dir = active_hermes_home / "agents"
    slug_options = (
        sorted(d.name for d in agents_dir.iterdir() if d.is_dir()) if agents_dir.is_dir() else []
    )
    existing_slug = get_env_value("AGENT_IDENTITY")
    if slug_options:
        print_info(f"Existing per-agent dirs: {', '.join(slug_options)}")

    slug = ""
    if len(slug_options) > 1 and not existing_slug:
        default_idx = 0
        try:
            idx = prompt_choice(
                "Agent slug (per-agent dir under ~/.hermes/agents/)",
                slug_options,
                default=default_idx,
            )
            slug = slug_options[idx]
        except (IndexError, ValueError):
            slug = slug_options[0]
    elif len(slug_options) == 0 and not existing_slug:
        for _attempt in range(3):
            slug = prompt(
                "Agent slug (per-agent dir under ~/.hermes/agents/) — required",
                default="",
            )
            if slug:
                break
            print_warning(
                "Slug is required; an empty value would leave the gateway "
                "platform stanza without a slug, breaking conversation lookup."
            )
        if not slug:
            print_warning(
                "Skipping slug after 3 blank attempts. Re-run the wizard "
                "after creating a per-agent dir or setting AGENT_IDENTITY."
            )
            return
    else:
        slug = prompt(
            "Agent slug (per-agent dir under ~/.hermes/agents/)",
            default=existing_slug or (slug_options[0] if len(slug_options) == 1 else ""),
        )

    if slug:
        try:
            validate_slug(slug)
        except ValueError as e:
            # #103 / M9: AGENT_IDENTITY feeds every agents-dir path join.
            print_warning(
                f"Slug {slug!r} is not path-safe ({e}); not saving it. "
                "Re-run the wizard with a plain slug (letters/digits/hyphens)."
            )
            return
        save_env_value("AGENT_IDENTITY", slug)

    # 5. Bridge port.
    port_raw = prompt(
        "Bridge port",
        default=get_env_value("HERMES_BRIDGE_PORT") or "3978",
    )
    port = 3978
    if port_raw:
        try:
            port = int(port_raw)
            save_env_value("HERMES_BRIDGE_PORT", str(port))
        except ValueError:
            print_warning(f"Invalid port {port_raw!r} — keeping 3978")

    # 6. Blueprint client secret bootstrap.
    print()
    print_info("🔑 Blueprint client secret")
    if detected_secret:
        if prompt_yes_no(
            f"Use secret from {generated_path}? "
            "(writes plaintext to the active Hermes profile .env; choose No "
            "to keep provider-only storage)",
            True,
        ):
            # #110 / CS-002: never add the secret to a permissive .env.
            if _gate_env_secret_write(
                get_env_path(),
                prompt_yes_no=prompt_yes_no,
                print_warning=print_warning,
            ):
                save_env_value("A365_BLUEPRINT_CLIENT_SECRET", detected_secret)
                print_success("Secret bootstrap saved to ~/.hermes/.env")
            else:
                print_info(
                    "Secret NOT saved. Fix the .env permissions (chmod 600) "
                    "and re-run the wizard, or export "
                    "A365_BLUEPRINT_CLIENT_SECRET in the gateway shell."
                )
        else:
            print_info(
                "Skipped. Export A365_BLUEPRINT_CLIENT_SECRET in the gateway "
                "shell manually before `hermes gateway run`."
            )
    else:
        # #19: a null here used to mean exactly one thing — Microsoft#408 —
        # and the wizard said so. It can now also mean the operator moved the
        # secret to rest, where `--auto-recover-secret` would mint a fresh one
        # that outranks theirs. Consult the provider and report accordingly.
        #
        # The paste prompt remains available when the provider answers: it can
        # tell us a secret EXISTS, never that it is the right one. Suppress the
        # prompt when unreachable so plaintext cannot shadow an unknown item.
        found, reachable, label = _probe_secret_at_rest(tenant, app)
        if not reachable:
            # Do NOT print the #408 remedy here: the store may well hold the
            # secret and we simply could not read it. For the same reason, do
            # not offer a plaintext replacement that would shadow it.
            print_warning(
                f"agentBlueprintClientSecret is null, and the secrets provider "
                f"({label}) could not be consulted — an unavailable or locked "
                "keychain, not necessarily an empty one. Fix that first "
                "(`python -m hermes_a365.keychain get --tenant "
                f"{tenant} --app-id {app} --output-fd 3 3>/dev/null` should "
                "succeed) before assuming "
                "the secret needs re-minting."
            )
            print_info(
                "Manual secret replacement is disabled while the provider "
                "is unreachable. Restore access and re-run the wizard."
            )
            manual_secret = ""
        else:
            if found:
                print_success(
                    "agentBlueprintClientSecret is null in the generated config, "
                    f"but a secret for this tenant/app resolves from the secrets "
                    f"provider ({label}) — likely nothing to bootstrap. Its "
                    "validity was not checked; paste a replacement below only if "
                    "you know the stored one is stale."
                )
            else:
                print_warning(
                    f"agentBlueprintClientSecret is null and the secrets provider "
                    f"({label}) has nothing stored for this tenant/app — most "
                    "likely Microsoft#408 on this CLI release. Re-run "
                    "`hermes a365 register --apply --auto-recover-secret`."
                )
            manual_secret = prompt(
                "Or paste the 40-char client secret now (skipped if blank)",
                password=True,
            )
        if manual_secret:
            # #110 / CS-002: same gate on the manual-paste branch.
            if _gate_env_secret_write(
                get_env_path(),
                prompt_yes_no=prompt_yes_no,
                print_warning=print_warning,
            ):
                save_env_value("A365_BLUEPRINT_CLIENT_SECRET", manual_secret)
            else:
                print_info(
                    "Secret NOT saved. Fix the .env permissions (chmod 600) "
                    "and re-run the wizard, or export "
                    "A365_BLUEPRINT_CLIENT_SECRET in the gateway shell."
                )

    # 7. Allow-all toggle.
    print()
    print_info("🔒 Access control")
    print_info("Testing: A365_ALLOW_ALL_USERS=true accepts any signed-in tenant user.")
    print_info(
        "Production: set A365_ALLOWED_USERS to Entra object IDs (aadObjectId) for "
        "Path B senders. UPN/email entries resolve through Graph with User.ReadBasic.All "
        "(application, admin consent) on A365_BF_APP_ID when set, else the blueprint; "
        "without it they match no Path B sender."
    )
    allow_all = prompt_yes_no(
        "Allow all users (testing only)?",
        get_env_value("A365_ALLOW_ALL_USERS") == "true",
    )
    if allow_all:
        save_env_value("A365_ALLOW_ALL_USERS", "true")
        save_env_value("A365_ALLOWED_USERS", "")
        print_warning("⚠️  Open access — any signed-in tenant user can DM the bot.")
    else:
        save_env_value("A365_ALLOW_ALL_USERS", "false")
        allowed = prompt(
            "Allowed users (comma-separated Entra object IDs or UPN/email; "
            "blank = deny everyone)",
            default=get_env_value("A365_ALLOWED_USERS") or "",
        )
        save_env_value(
            "A365_ALLOWED_USERS",
            allowed.replace(" ", "") if allowed else "",
        )

    # 8. Patch ~/.hermes/config.yaml — plugins.enabled + platform stanza.
    #
    # We import the private helpers from ``hermes_cli.plugins_cmd`` because
    # ``hermes plugins enable agent365`` exits non-zero for entry-point-
    # discovered plugins (``_plugin_exists`` in v0.13.0 only checks bundled
    # + user dirs; entry-point check is the same gap as the
    # ``hermes plugins list`` filter). Going under the CLI here keeps the
    # wizard one-shot; once upstream Hermes folds entry-point discovery into
    # ``_plugin_exists``, we can switch to invoking the CLI cleanly.
    from hermes_cli.config import load_config, save_config
    from hermes_cli.plugins_cmd import _get_enabled_set, _save_enabled_set

    enabled = _get_enabled_set()
    if "agent365" not in enabled:
        enabled.add("agent365")
        _save_enabled_set(enabled)
        print_success("Added agent365 to plugins.enabled in ~/.hermes/config.yaml")

    # Slice 19r-a-bis (#22): only call save_config when the stanza
    # actually changes. hermes_cli.config.save_config expands every
    # implicit-default key on round-trip (~270-line diff per run);
    # skipping the write when nothing meaningful changed keeps
    # ~/.hermes/config.yaml git-reviewable.
    import copy as _copy

    config = load_config()
    pre_snapshot = _copy.deepcopy(config)
    gateway = config.setdefault("gateway", {})
    platforms = gateway.setdefault("platforms", {})
    block = platforms.setdefault("agent365", {})
    block["enabled"] = True
    extra = block.setdefault("extra", {})
    if slug:
        extra["slug"] = slug
    extra["port"] = port
    extra.setdefault("host", "127.0.0.1")
    extra["generated_config_path"] = generated_path
    if config != pre_snapshot:
        save_config(config)
        print_success("Wrote gateway.platforms.agent365 stanza")
    else:
        print_info("gateway.platforms.agent365 stanza unchanged — skipping config.yaml write.")

    print()
    print_success("Agent 365 configuration saved.")
    print_info("Next steps:")
    if detected_endpoint:
        print_info(
            f"  - Messaging endpoint already set: {detected_endpoint}. "
            "If your tunnel URL has changed, re-run "
            "`hermes a365 activity-bridge update-endpoint --url <new> --apply`."
        )
    else:
        print_info(
            "  - Start your tunnel (cloudflared / devtunnels / ngrok / etc.) "
            "and run `hermes a365 activity-bridge update-endpoint "
            "--agent-name '<display>' --url https://<tunnel>/api/messages --apply`."
        )
    print_info(
        "  - Source the per-agent .env into the gateway shell, export "
        "A365_BLUEPRINT_CLIENT_SECRET (unless it resolves from the generated "
        "config or the secrets provider), then `hermes gateway run`."
    )


def register(ctx: Any) -> None:
    """Plugin entry point — invoked by the Hermes plugin system at
    gateway startup."""
    _configure_plugin_logging()
    ctx.register_platform(
        name="agent365",
        label="Microsoft Agent 365",
        adapter_factory=lambda cfg: Agent365Adapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        setup_fn=interactive_setup,
        required_env=["A365_TENANT_ID", "A365_APP_ID"],
        install_hint="pip install 'hermes-a365[bridge]'",
        allowed_users_env="A365_ALLOWED_USERS",
        allow_all_env="A365_ALLOW_ALL_USERS",
        max_message_length=4000,
        emoji="🤝",
        pii_safe=True,
        allow_update_command=True,
        platform_hint=(
            "You are interacting via Microsoft Agent 365 (Teams 1:1, "
            "M365 Copilot Chat, or Outlook depending on the surface). "
            "Reply within ~10 seconds — longer reasoning needs the "
            "proactive reply pattern. Adaptive Cards render natively; "
            "plain text is fine for short responses. Avoid heavy "
            "markdown — Teams renders only a subset."
        ),
    )
