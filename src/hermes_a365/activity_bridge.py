"""hermes a365 activity-bridge — A365 / MCP-Platform webhook adapter daemon.

Three subcommands:

- ``verify`` (slice 19a): one-shot diagnostic. Validates the registered
  blueprint's client secret can acquire an OAuth token, that AAD +
  Graph are reachable, and that the per-agent config + generated-config
  files parse cleanly. Useful for CI gates and pre-deploy smoke.
- ``serve`` (slice 19b): long-running webhook adapter. FastAPI app on a
  local port that operators expose via ``cloudflared`` / reverse proxy.
  Receives A365 activities, forwards each one to
  ``HERMES_BRIDGE_WEBHOOK`` with our stable JSON envelope, renders the
  webhook's JSON response as an Adaptive Card or plain text, and
  replies via ``serviceUrl`` using the agentic three-stage user-FIC
  token chain.
- ``update-endpoint`` (slice 19b): thin wrapper around
  ``a365 setup blueprint --m365 --update-endpoint <url>`` so operators
  can pin the agent's messaging endpoint to a tunnel URL with one
  command. On the known duplicate-name error (Agent365-devTools issue
  #140) it stops without cleanup or retry; endpoint deletion needs a
  separate operator-confirmed vendor recovery step.

Per-agent state files (serve mode)::

    ~/.hermes/agents/<slug>/bridge.pid    # daemon PID, removed on shutdown
    ~/.hermes/agents/<slug>/bridge.log    # append-only operational log

Auth wiring (validated end-to-end against the satscryption tenant
2026-05-05, round-4 walkthrough):

- **Inbound JWT** (slice 19f, supersedes the pre-19f BF-issuer
  expectation): A365 / MCP Platform issues AAD v2.0 tokens directly
  to the bot endpoint. Validator pulls JWKS from the AAD v2.0 OIDC
  document for the configured tenant
  (``https://login.microsoftonline.com/<tid>/v2.0/.well-known/openid-configuration``),
  enforces ``iss == https://login.microsoftonline.com/<tid>/v2.0``,
  ``aud == <blueprint app id>``, RS256, 5-min skew. There is **no**
  ``serviceUrl`` claim on A365 tokens (it's BF-specific) — the
  pre-19f claim check is gone.
- **`azp` allowlist** (slice 19f, defense-in-depth): a valid AAD-v2
  token from a different sender SP must not be accepted just because
  it carries our ``aud``. ``BridgeConfig.inbound_azp_allowlist``
  defaults to ``(5a807f24-c9de-44ee-a3a7-329e88a00ffc,)`` — the
  Messaging Bot API SP, the same SP we already target for outbound.
- **Inbound idempotency** (slice 19i): TTL/capacity-keyed dedupe on
  ``(conversationId, activityId)`` short-circuits BF / A365 connector
  retries. Delivery keys are retained as fixed-size SHA-256 digests. Defaults
  are 1h and 10,000 entries via ``BridgeConfig``; capacity eviction can shorten
  the effective retry window under sustained high delivery volume.
  Activities with no usable ``(conversationId, activityId)`` pair bypass
  dedupe, and the call sites decide what that means (#105): channel-control
  flows ack early; invokes are still serviced (their response is the HTTP
  body of the same POST, and the plugin likewise routes invokes ahead of
  dedupe); anything else serve would forward-and-reply-to is acked WITHOUT
  forwarding, since it is both un-dedupable and un-repliable and would
  otherwise re-fire the operator webhook on every retry.
- **Inbound serviceUrl gate** (slice 19j, hardened by #100/M2): the
  inbound activity's ``serviceUrl`` must be HTTPS and its hostname must
  shape-match one of ``BridgeConfig.trusted_service_url_suffixes``
  before the bridge mints any outbound bearer. The shipped defaults
  (``DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES``) are
  ``smba.trafficmanager.net`` (an **exact host** — bare
  ``.trafficmanager.net`` is customer-registrable, so it is NOT a broad
  suffix), ``.botframework.com``, ``.botframework.us``, and
  ``.cloud.microsoft``. ``.azure.com`` is deliberately absent (also
  registrable + unattested by real traffic). Empty allowlist refuses
  all (treated as a config bug). See the constant's own comment for the
  full rationale.
- **Outbound auth** (slice 19e, supersedes the pre-19e BF
  ``client_credentials`` flow that AADSTS82001'd for A365 agentic
  apps — see issue #6 for the upstream defect): three-stage agentic
  user-FIC chain per
  https://learn.microsoft.com/en-us/entra/agent-id/agent-user-oauth-flow.
  T1 = blueprint impersonates the agent identity via FMI; T2 = agent
  identity asserts itself; final = user-context token at the
  Messaging Bot API resource (``5a807f24-…/.default``). Two-tier
  cache (T1/T2 shared across users; final per-user). Reply POSTs to
  ``{serviceUrl}/v3/conversations/{conv}/activities/{activity}``.
  The mint identity is the configured blueprint app id, or an Entra
  agentIdentity app id listed in ``A365_AGENT_IDENTITY_IDS``. Teams
  Create-instance agents use their own agentIdentity (``agenticAppId``
  differs from the blueprint; ``agenticAppBlueprintId`` names the
  blueprint). The guard stays deny-by-default and never takes the mint
  identity from the activity body alone.

CLI use::

    hermes-a365 activity-bridge verify --slug inbox-helper
    hermes-a365 activity-bridge serve  --slug inbox-helper --port 3978
    hermes-a365 activity-bridge update-endpoint --slug X --url https://...
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from ._common import (
    TenantResolutionError,
    active_az_tenant,
    parse_env,
    resolve_expected_tenant,
    tcp_reachable,
    tenant_ids_match,
    validate_slug,
)
from ._common import (
    quote_path_segment as _quote_path_segment_common,
)
from .invoke import empty_invoke_ack, jwt_delegated_user_oid

# #19: secrets-at-rest provider. Fills a MISS only — the plaintext
# generated-config / per-agent .env values still win.
from .secrets_provider import (
    probe_provider,
    provider_label,
    resolve_secret,
    resolve_secret_state,
)

# Slice 19b — `serve` mode dependencies. Optional extras: operators
# who only need `verify` can install without them. We bind the names
# to ``None`` if missing so the verify path imports cleanly; serve
# mode raises a helpful error at startup.
try:
    import httpx as _httpx
    import jwt as _jwt
    from fastapi import Body as _Body
    from fastapi import FastAPI as _FastAPI
    from fastapi import Header as _Header
    from fastapi import HTTPException as _HTTPException
    from fastapi.responses import JSONResponse as _JSONResponse
except ImportError:  # pragma: no cover — exercised by integration tests
    _httpx = None  # type: ignore[assignment]
    _jwt = None  # type: ignore[assignment]
    _Body = None  # type: ignore[assignment]
    _FastAPI = None  # type: ignore[assignment]
    _Header = None  # type: ignore[assignment]
    _HTTPException = None  # type: ignore[assignment]
    _JSONResponse = None  # type: ignore[assignment]

_HERMES_HOME_ENV = "HERMES_HOME"
_HERMES_HOME_DEFAULT = "~/.hermes"

# Token acquisition resources. ``acquire_token`` defaults to
# ``GRAPH_RESOURCE``, which ``probe_token_acquisition`` uses as the
# verify-mode secret smoke test. The Entra "Agentic application"
# completion marker (microsoft/Agent365-devTools#402) blocks
# ``client_credentials`` for blueprint apps on messaging-related
# resources; Graph remains valid for that check. ``OBSERVABILITY_RESOURCE_APPID``
# is kept as a named constant for tests and historical references only.
OBSERVABILITY_RESOURCE_APPID = "9b975845-388f-4429-889e-eab1ef63949c"
GRAPH_RESOURCE = "https://graph.microsoft.com"

# Hosts the bridge needs reachable at runtime.
_REACHABILITY_HOSTS: tuple[str, ...] = (
    "login.microsoftonline.com",
    "graph.microsoft.com",
)

ProbeState = Literal["ok", "warn", "error"]
_OK: ProbeState = "ok"
_WARN: ProbeState = "warn"
_ERROR: ProbeState = "error"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BridgeConfigError(RuntimeError):
    """Raised when the bridge can't load its config (missing files / keys)."""


class TokenAcquisitionError(RuntimeError):
    """Raised when the AAD token endpoint rejects our credentials."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class ProbeResult:
    name: str
    state: ProbeState
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class VerifyReport:
    slug: str
    probes: list[ProbeResult] = field(default_factory=list)

    @property
    def overall(self) -> ProbeState:
        if any(p.state == _ERROR for p in self.probes):
            return _ERROR
        if any(p.state == _WARN for p in self.probes):
            return _WARN
        return _OK


# ---------------------------------------------------------------------------
# Path / env helpers
# ---------------------------------------------------------------------------


def _resolve_hermes_home() -> Path:
    raw = os.environ.get(_HERMES_HOME_ENV) or _HERMES_HOME_DEFAULT
    return Path(os.path.expanduser(raw))


def _quote_path_segment(value: str) -> str:
    """Percent-encode a single URL path segment (#103 / M4).

    Thin wrapper over :func:`hermes_a365._common.quote_path_segment` (the
    single source of truth, shared with the plugin adapter and bot_service
    so all outbound-URL builders encode identically). Neutralises ``/``,
    ``?``, ``#`` and — unlike a bare ``quote(safe="")`` — a literal ``.``/
    ``..`` dot-segment. A Teams conv id like ``19:abc@thread.tacv2`` becomes
    ``19%3Aabc%40thread.tacv2``.
    """
    return _quote_path_segment_common(value)


def load_agent_env(hermes_home: Path, slug: str) -> dict[str, str]:
    """Read ``~/.hermes/agents/<slug>/.env`` into a dict.

    Raises :class:`BridgeConfigError` if the file is absent or unparseable.
    """
    # #103/M9: ``slug`` is joined into the agents path; reject traversal-shaped
    # values before the join so a hostile slug can't read outside the agents
    # root. ValueError is surfaced cleanly by the verify probe / serve CLI.
    validate_slug(slug)
    path = hermes_home / "agents" / slug / ".env"
    if not path.exists():
        raise BridgeConfigError(
            f"agent .env missing: {path}; run `hermes a365 instance create {slug} --apply`"
        )
    try:
        parsed = parse_env(path.read_text())
    except OSError as e:
        raise BridgeConfigError(f"agent .env unreadable: {e}") from e
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as e:
        raise BridgeConfigError(f"cannot verify permissions on {path}: {e}") from e
    if mode & 0o077:
        raise BridgeConfigError(
            f"agent .env is group/world-readable (mode 0{mode:o}): chmod 600 {path}"
        )
    return parsed


@dataclass(frozen=True)
class ProfileEnv:
    """``~/.hermes/.env`` as the bridge and gateway both see it.

    ``exists`` is false only when the file is absent. For the sender
    allowlist, an absent file and an empty file state the same policy
    (none). A present file is still permission-checked; an absent file
    is not.
    """

    exists: bool
    values: dict[str, str]


def load_profile_env(hermes_home: Path) -> ProfileEnv:
    """Read the Hermes profile ``.env`` from disk for ``activity-bridge serve`` policy checks.

    A missing file is an empty, non-existent profile (callers decide whether
    that is silent). A present file that is unreadable or group/world-readable
    fails closed — ignoring it could hide a tighter policy or let a looser
    per-agent file win.
    """
    path = hermes_home / ".env"
    if not path.exists():
        return ProfileEnv(exists=False, values={})
    try:
        parsed = parse_env(path.read_text())
    except OSError as e:
        raise BridgeConfigError(f"profile .env unreadable: {e}") from e
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as e:
        raise BridgeConfigError(f"cannot verify permissions on {path}: {e}") from e
    if mode & 0o077:
        raise BridgeConfigError(
            "profile .env is group/world-readable "
            f"(mode 0{mode:o}); refusing to start. Run: chmod 600 {path}"
        )
    return ProfileEnv(exists=True, values=parsed)


def load_generated_config(path: Path) -> dict[str, Any]:
    """Read ``a365.generated.config.json`` and return the parsed dict.

    Raises :class:`BridgeConfigError` on missing file or JSON error.
    """
    if not path.exists():
        raise BridgeConfigError(
            f"{path} missing; run `hermes a365 register --apply` to create the blueprint"
        )
    try:
        parsed = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise BridgeConfigError(f"{path} unreadable / not JSON: {e}") from e
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as e:
        raise BridgeConfigError(f"cannot verify permissions on {path}: {e}") from e
    if mode & 0o077:
        raise BridgeConfigError(
            f"generated config is group/world-readable (mode 0{mode:o}): chmod 600 {path}"
        )
    return parsed


# ---------------------------------------------------------------------------
# AAD token acquisition (client_credentials)
# ---------------------------------------------------------------------------


def acquire_token(
    *,
    tenant_id: str,
    client_id: str,
    client_secret: str,
    resource: str = GRAPH_RESOURCE,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Acquire an OAuth token via the client_credentials grant.

    ``resource`` is the resource appId (a GUID) or full resource URI
    (e.g. ``https://graph.microsoft.com``). The function suffixes
    ``/.default`` automatically.

    Returns the parsed JSON token response (with ``access_token``,
    ``token_type``, ``expires_in`` keys). Raises
    :class:`TokenAcquisitionError` on AAD-side failures with the
    surfaced ``AADSTS<code>`` for the operator to look up.
    """
    url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": f"{resource}/.default",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # AAD always returns JSON for errors; surface the code.
        body_text = e.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(body_text)
            code = err.get("error", "unknown_error")
            description = err.get("error_description", body_text)
        except json.JSONDecodeError:
            code = f"http_{e.code}"
            description = body_text
        # AADSTS code lives inside error_description as "AADSTS\d+:".
        aadsts = ""
        if "AADSTS" in description:
            for tok in description.split():
                if tok.startswith("AADSTS"):
                    aadsts = tok.rstrip(":,")
                    break
        raise TokenAcquisitionError(aadsts or code, description) from e
    except urllib.error.URLError as e:
        raise TokenAcquisitionError("network_error", str(e.reason)) from e
    return payload


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------


def probe_local_config(hermes_home: Path, slug: str) -> tuple[ProbeResult, dict[str, str]]:
    try:
        env = load_agent_env(hermes_home, slug)
    except (BridgeConfigError, ValueError) as e:
        # #103/M9: a traversal-shaped slug raises ValueError from validate_slug;
        # surface it as an error probe rather than crashing verify.
        return (
            ProbeResult("local_config", _ERROR, str(e)),
            {},
        )
    needed = ("A365_TENANT_ID", "A365_APP_ID", "AA_INSTANCE_ID")
    missing = [k for k in needed if not env.get(k)]
    if missing:
        return (
            ProbeResult(
                "local_config",
                _ERROR,
                f"~/.hermes/agents/{slug}/.env missing keys: {missing}",
                {"missing": missing},
            ),
            env,
        )
    return (
        ProbeResult(
            "local_config",
            _OK,
            f"slug={slug} | tenant={env['A365_TENANT_ID']} | app_id={env['A365_APP_ID'][:8]}…",
            {"slug": slug, "tenant_id": env["A365_TENANT_ID"]},
        ),
        env,
    )


def probe_generated_config(
    path: Path, *, tenant_id: str = ""
) -> tuple[ProbeResult, dict[str, Any]]:
    try:
        cfg = load_generated_config(path)
    except BridgeConfigError as e:
        return (ProbeResult("generated_config", _ERROR, str(e)), {})
    secret = cfg.get("agentBlueprintClientSecret")
    blueprint_id = cfg.get("agentBlueprintId")
    # The id gate moves AHEAD of the secret gate (#19): the provider is keyed
    # on (tenant, blueprint id), so we need the id resolved before we can ask.
    if not blueprint_id:
        return (
            ProbeResult(
                "generated_config",
                _ERROR,
                f"{path} has no agentBlueprintId",
            ),
            {},
        )
    # #19: verify must see the SAME two-tier resolution activity-bridge serve uses.
    # Without this, an operator who followed the documented keychain flow
    # (store the secret, delete the plaintext line) got a hard ERROR from
    # the bridge preflight on a perfectly healthy deployment — and the
    # remediation text sent them to `register --apply`, which writes the
    # plaintext secret back and shadows the keychain entry.
    secret_source = "generated config"
    provider_state = None
    if not secret:
        provider_state = resolve_secret_state(tenant_id, str(blueprint_id), existing="")
        secret = provider_state.value
        if secret:
            secret_source = f"provider: {provider_state.provider}"
    if not secret:
        # `resolve_secret` short-circuits on an empty tenant, so without one
        # the provider was never actually consulted — say which happened
        # rather than blaming a store that was never asked.
        if tenant_id:
            assert provider_state is not None
            if provider_state.reachable:
                provider_note = (
                    f"and the secrets provider ({provider_state.provider}) had none for "
                    f"(tenant, {str(blueprint_id)[:8]}…)"
                )
                remediation = (
                    "re-run `hermes a365 register --apply`, or store it with "
                    "`python -m hermes_a365.keychain store`"
                )
            else:
                provider_note = (
                    f"and the secrets provider ({provider_state.provider}) was unreachable for "
                    f"(tenant, {str(blueprint_id)[:8]}…)"
                )
                remediation = "restore provider access and retry verification"
        else:
            provider_note = (
                "and no tenant id was available, so the secrets provider "
                f"({provider_label()}) could not be consulted — set "
                "A365_TENANT_ID in the agent env"
            )
            remediation = "set the tenant id and retry verification"
        return (
            ProbeResult(
                "generated_config",
                _ERROR,
                f"{path} has no agentBlueprintClientSecret {provider_note}; {remediation}",
            ),
            {},
        )
    # Permission audit: the file should be 0600. Slice 18i / 18x policy.
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = -1
    extra: dict[str, Any] = {"blueprint_id": blueprint_id, "mode": f"0{mode:o}"}
    detail = f"appId={blueprint_id[:8]}… secret loaded from {secret_source} (mode=0{mode:o})"
    return (
        ProbeResult("generated_config", _OK, detail, extra),
        {"blueprint_id": blueprint_id, "client_secret": secret},
    )


def probe_bf_secret(agent_env: dict[str, str]) -> ProbeResult:
    """Report Path B credential source/reachability without returning it."""
    tenant_id = agent_env.get("A365_TENANT_ID", "")
    app_id = agent_env.get("A365_BF_APP_ID", "")
    plaintext = agent_env.get("A365_BF_CLIENT_SECRET", "")
    if not app_id and not plaintext:
        return ProbeResult("bf_secret", _OK, "Path B identity not configured")
    if not app_id:
        return ProbeResult(
            "bf_secret",
            _ERROR,
            "A365_BF_CLIENT_SECRET is set but A365_BF_APP_ID is missing",
        )
    if plaintext:
        return ProbeResult(
            "bf_secret",
            _OK,
            f"appId={app_id[:8]}… secret loaded from agent .env",
            {"app_id": app_id, "source": "agent_env"},
        )

    found, reachable, label = probe_provider(tenant_id, app_id)
    if found:
        return ProbeResult(
            "bf_secret",
            _OK,
            f"appId={app_id[:8]}… secret loaded from provider: {label}",
            {"app_id": app_id, "source": "provider", "provider": label},
        )
    if not reachable:
        detail = (
            f"Path B secrets provider ({label}) is unreachable for appId={app_id[:8]}…"
            if tenant_id
            else "A365_TENANT_ID is missing, so the Path B provider cannot be consulted"
        )
        return ProbeResult("bf_secret", _ERROR, detail)
    return ProbeResult(
        "bf_secret",
        _ERROR,
        f"A365_BF_APP_ID is set but no A365_BF_CLIENT_SECRET resolves from "
        f"the agent .env or provider ({label})",
    )


def probe_token_acquisition(*, tenant_id: str, client_id: str, client_secret: str) -> ProbeResult:
    """Probe ``client_credentials`` against Microsoft Graph.

    Slice 19e (issue #6) reframed this probe. Originally it targeted
    the Observability resource — but the GA Microsoft "Agentic
    application" policy now blocks ``client_credentials`` for
    blueprint apps on every messaging-related resource (returns
    ``AADSTS82001``). Graph still works, so it remains the single
    auth-validity smoke test verify mode runs. The full outbound
    chain (T1 / T2 / user_fic) is exercised by ``probe_fmi_exchange``.
    """
    try:
        token = acquire_token(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
            resource=GRAPH_RESOURCE,
        )
    except TokenAcquisitionError as e:
        if e.code in ("AADSTS7000215", "AADSTS7000222"):
            return ProbeResult(
                "token_acquisition",
                _ERROR,
                f"client secret rejected ({e.code}); re-run register --apply to rotate",
                {"aadsts": e.code},
            )
        return ProbeResult(
            "token_acquisition",
            _ERROR,
            f"token request failed: {e.code}: {e.message[:120]}",
            {"aadsts": e.code},
        )
    return ProbeResult(
        "token_acquisition",
        _OK,
        f"Graph token acquired (expires_in={token.get('expires_in', '?')}s)",
        {"token_type": token.get("token_type", "?")},
    )


def probe_fmi_exchange(
    *,
    tenant_id: str,
    blueprint_client_id: str,
    blueprint_client_secret: str,
    agent_app_instance_id: str,
) -> ProbeResult:
    """Probe step 1 of the agentic chain: blueprint impersonates the agent
    identity instance via FMI.

    On success the bridge can mint outbound tokens (modulo the
    user-context final stage, which can't be exercised without a real
    inbound activity). On failure, the blueprint→instance binding is
    likely misconfigured — the most common cause is `a365 publish`
    having clobbered the local secret (round-3 finding).
    """
    body = urllib.parse.urlencode(
        {
            "client_id": blueprint_client_id,
            "scope": FMI_TOKEN_SCOPE,
            "fmi_path": agent_app_instance_id,
            "grant_type": "client_credentials",
            "client_secret": blueprint_client_secret,
        }
    ).encode("utf-8")
    url = TENANT_TOKEN_URL_TEMPLATE.format(tenant_id=tenant_id)
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body_text = e.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(body_text)
            description = err.get("error_description", body_text)
        except json.JSONDecodeError:
            description = body_text
        aadsts = ""
        if "AADSTS" in description:
            for tok in description.split():
                if tok.startswith("AADSTS"):
                    aadsts = tok.rstrip(":,")
                    break
        return ProbeResult(
            "fmi_exchange",
            _ERROR,
            f"FMI step 1 failed: {aadsts or 'http_error'}: {description[:120]}",
            {"aadsts": aadsts},
        )
    except urllib.error.URLError as e:
        return ProbeResult("fmi_exchange", _ERROR, f"network error: {e.reason}")
    return ProbeResult(
        "fmi_exchange",
        _OK,
        (
            f"T1 acquired (expires_in={payload.get('expires_in', '?')}s); "
            "blueprint→instance binding live"
        ),
        {"token_type": payload.get("token_type", "?")},
    )


def probe_reachability(hosts: tuple[str, ...] = _REACHABILITY_HOSTS) -> ProbeResult:
    unreachable = [h for h in hosts if not tcp_reachable(h)]
    if unreachable:
        return ProbeResult(
            "reachability",
            _ERROR,
            f"unreachable: {unreachable}",
            {"unreachable": unreachable},
        )
    return ProbeResult("reachability", _OK, f"reachable: {list(hosts)}", {"hosts": list(hosts)})


# ---------------------------------------------------------------------------
# Verify orchestration
# ---------------------------------------------------------------------------


def run_verify(
    *,
    slug: str,
    hermes_home: Path | None = None,
    generated_config_path: Path | None = None,
) -> VerifyReport:
    if hermes_home is None:
        hermes_home = _resolve_hermes_home()
    if generated_config_path is None:
        generated_config_path = Path.cwd() / "a365.generated.config.json"

    report = VerifyReport(slug=slug)

    local_probe, agent_env = probe_local_config(hermes_home, slug)
    report.probes.append(local_probe)

    if local_probe.state == _ERROR:
        bf_probe = ProbeResult(
            "bf_secret",
            _WARN,
            "skipped — local_config probe failed",
        )
    else:
        bf_probe = probe_bf_secret(agent_env)
    report.probes.append(bf_probe)

    gen_probe, gen_data = probe_generated_config(
        generated_config_path,
        tenant_id=agent_env.get("A365_TENANT_ID", "") if agent_env else "",
    )
    report.probes.append(gen_probe)

    if local_probe.state == _ERROR or bf_probe.state == _ERROR or gen_probe.state == _ERROR:
        # Skip auth probes — we don't have what we need.
        for name in ("token_acquisition", "fmi_exchange"):
            report.probes.append(
                ProbeResult(
                    name,
                    _WARN,
                    "skipped — local_config or generated_config probe failed",
                )
            )
    else:
        report.probes.append(
            probe_token_acquisition(
                tenant_id=agent_env["A365_TENANT_ID"],
                client_id=agent_env["A365_APP_ID"],
                client_secret=gen_data["client_secret"],
            )
        )
        # Slice 19e (issue #6): FMI step-1 exchange. For A365 the blueprint
        # Entra app *is* the agent identity (round-3 confirmed
        # ``botMsaAppId == agentBlueprintId == botId``), so the agent
        # app instance id we pass as ``fmi_path`` is the same blueprint id.
        report.probes.append(
            probe_fmi_exchange(
                tenant_id=agent_env["A365_TENANT_ID"],
                blueprint_client_id=agent_env["A365_APP_ID"],
                blueprint_client_secret=gen_data["client_secret"],
                agent_app_instance_id=gen_data["blueprint_id"],
            )
        )

    report.probes.append(probe_reachability())

    return report


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


_STATE_BADGE = {_OK: "[ ok ]", _WARN: "[WARN]", _ERROR: "[ERR ]"}


def render_human(report: VerifyReport) -> str:
    lines = [f"hermes a365 activity-bridge verify — {report.slug}", "-" * 60]
    for p in report.probes:
        badge = _STATE_BADGE.get(p.state, f"[{p.state}]")
        lines.append(f"  {badge}  {p.name:<19}  {p.detail}")
    lines.append("")
    lines.append(f"overall: {report.overall}")
    if report.overall != _OK:
        lines.append("")
        lines.append("Re-run with --json for raw probe data.")
    return "\n".join(lines) + "\n"


def render_json(report: VerifyReport) -> str:
    return (
        json.dumps(
            {
                "slug": report.slug,
                "overall": report.overall,
                "probes": [asdict(p) for p in report.probes],
            },
            indent=2,
        )
        + "\n"
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _overall_to_exit_code(overall: ProbeState) -> int:
    return {_OK: 0, _WARN: 1, _ERROR: 2}[overall]


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser(
            description="hermes a365 activity-bridge — Bot Framework adapter daemon.",
        )
    sub = parser.add_subparsers(dest="cmd", required=True)

    verify = sub.add_parser(
        "verify",
        help="one-shot diagnostic: validate config + auth + reachability",
    )
    verify.add_argument(
        "--slug", required=True, help="agent slug (matches ~/.hermes/agents/<slug>/)"
    )
    verify.add_argument(
        "--generated-config",
        type=Path,
        help="path to a365.generated.config.json (default: ./a365.generated.config.json)",
    )
    verify.add_argument("--human", action="store_true", help="formatted output (default: JSON)")

    serve = sub.add_parser(
        "serve",
        help="long-running BF webhook adapter (slice 19b)",
    )
    serve.add_argument("--slug", required=True)
    serve.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=3978)
    serve.add_argument(
        "--webhook",
        help=(
            "operator's responder URL (default: HERMES_BRIDGE_WEBHOOK env var). "
            "Bridge POSTs each inbound activity to this URL and renders the "
            "response as a reply."
        ),
    )
    serve.add_argument(
        "--generated-config",
        type=Path,
        help="path to a365.generated.config.json (default: ./a365.generated.config.json)",
    )
    serve.add_argument(
        "--no-jwt-validation",
        action="store_true",
        help=(
            "DEV ONLY: skip Bot Framework JWT validation on inbound activities. "
            "Useful when testing locally without going through real BF infra. "
            "Never set this in production — incoming /api/messages will accept "
            "unauthenticated requests."
        ),
    )

    update_ep = sub.add_parser(
        "update-endpoint",
        help="re-point the agent's messaging endpoint at a tunnel URL",
    )
    update_ep.add_argument("--agent-name", required=True)
    update_ep.add_argument(
        "--url", required=True, help="HTTPS endpoint A365 should POST activities to"
    )
    update_ep.add_argument("--tenant-id")
    update_ep.add_argument(
        "--no-m365",
        action="store_true",
        help="omit --m365 (default behaviour passes --m365 so Teams routes through MCP)",
    )
    update_ep.add_argument("--apply", action="store_true")

    return parser


def run(args: argparse.Namespace) -> int:
    if args.cmd == "verify":
        try:
            report = run_verify(
                slug=args.slug,
                generated_config_path=args.generated_config,
            )
        except (BridgeConfigError, TokenAcquisitionError) as e:
            # These shouldn't escape run_verify (each probe catches them),
            # but defend against future regressions.
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        sys.stdout.write(render_human(report) if args.human else render_json(report))
        return _overall_to_exit_code(report.overall)

    if args.cmd == "serve":
        return cmd_serve(args)

    if args.cmd == "update-endpoint":
        return cmd_update_endpoint(args)

    print(f"ERROR: unknown command: {args.cmd}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


# ===========================================================================
# Slice 19b — serve mode
# ===========================================================================
#
# All serve-mode code is below this line. It depends on the optional
# `bridge` extras (fastapi, uvicorn, httpx, pyjwt[crypto]); imports are
# deferred so the verify path keeps working with no extras installed.

# A365 inbound auth — AAD v2.0 tokens (slice 19f, 2026-05-05).
# A365 / MCP Platform issues AAD-v2 tokens directly to the bot
# endpoint, not classic Bot Framework tokens. The pre-19f validator
# expected `iss = https://api.botframework.com` and a BF JWKS, which
# 403'd every real activity. Real captured token (round-3 walkthrough)
# carried:
#   iss = https://login.microsoftonline.com/<tid>/v2.0
#   aud = <blueprint app id>
#   azp = 5a807f24-c9de-44ee-a3a7-329e88a00ffc  (Messaging Bot API SP)
#   ver = 2.0
# Discovery / JWKS now come from the AAD v2.0 OIDC document for the
# bridge's configured tenant.
AAD_V2_OPENID_CONFIG_URL_TEMPLATE = (
    "https://login.microsoftonline.com/{tenant_id}/v2.0/.well-known/openid-configuration"
)
AAD_V2_ISSUER_TEMPLATE = "https://login.microsoftonline.com/{tenant_id}/v2.0"

# A365 outbound auth — three-stage `user_fic` chain. Discovered during the
# 2026-05-05 round-3 walkthrough (issue #6) when the standard BF
# `client_credentials` against api.botframework.com returned AADSTS82001
# ("Agentic application not permitted to request app-only tokens"). The
# correct flow is documented at
# https://learn.microsoft.com/en-us/entra/agent-id/agent-user-oauth-flow
# and implemented in
# microsoft-agents-authentication-msal:MsalAuth.get_agentic_user_token.
TENANT_TOKEN_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
FMI_TOKEN_SCOPE = "api://AzureADTokenExchange/.default"
APX_PRODUCTION_APP_ID = "5a807f24-c9de-44ee-a3a7-329e88a00ffc"  # Messaging Bot API SP
APX_PRODUCTION_SCOPE = f"{APX_PRODUCTION_APP_ID}/.default"

# Path B outbound auth — classic Bot Framework S2S (#33, slice 20e).
# Standard `client_credentials` grant against the bot's own tenant token
# endpoint (SingleTenant bot resources use the per-tenant URL per
# https://learn.microsoft.com/en-us/azure/bot-service/rest-api/bot-framework-rest-connector-authentication
# "Authenticate requests from your bot to the Bot Connector service" §single-tenant).
# Scope is the Bot Connector resource's `.default` — same audience the
# inbound Connector→Bot tokens claim, so we're talking back to the same
# service that called us.
BF_S2S_SCOPE = "https://api.botframework.com/.default"
# Default allowlist for inbound `azp` (slice 19f). Treat the same SP we
# get outbound tokens *for* as the only sender we accept inbound *from*.
# Other A365 services may join this list as we observe them.
DEFAULT_INBOUND_AZP_ALLOWLIST: tuple[str, ...] = (APX_PRODUCTION_APP_ID,)
USER_FIC_GRANT = "user_fic"
JWT_BEARER_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

logger = logging.getLogger(__name__)

# JWKS cache TTL per Microsoft's published guidance (refresh at least daily).
JWKS_CACHE_TTL_SECONDS = 24 * 3600
# After TTL, a failed refresh may still use last-known-good keys only within this
# grace window (#86 F1). Beyond TTL + grace the process fails closed.
JWKS_CACHE_GRACE_SECONDS = 300.0
# Per-unknown-``kid`` negative cache: do not refetch JWKS for the same ``kid`` within
# this window after a forced refresh attempt (#218 / #208 review).
JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS = 60.0
# LRU cap on negative ``kid`` entries (bounds memory and cycling attacks).
JWKS_FORCED_REFRESH_NEGATIVE_KID_MAX_ENTRIES = 128
# Minimum monotonic time between *any* two forced JWKS fetch attempts on one cache
# (success or failure). Distinct ``kid`` values can each attempt, but this floor
# caps the aggregate rate at roughly one attempt per second (~60/min) per cache.
JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS = 1.0
MAX_ACTIVITY_BODY_BYTES = 1024 * 1024
MAX_JWT_BYTES = 16 * 1024
MAX_ACTIVITY_JSON_DEPTH = 24
MAX_ACTIVITY_JSON_NODES = 10_000
JWKS_FAILURE_BACKOFF_MAX_SECONDS = 60.0
# Wall-clock cap on a single in-flight JWKS discovery + keys fetch (both HTTP hops).
JWKS_REFRESH_TOTAL_DEADLINE_SECONDS = 25.0


def _jwks_monotonic() -> float:
    """Monotonic clock for JWKS refresh floors (patchable in tests)."""
    import time as _time

    return _time.monotonic()


# Slice 19i: how long the bridge remembers a delivered (conversationId,
# activityId) pair to short-circuit BF / A365 retries. 1h matches the
# upper bound on Microsoft's connector retry window we've observed in
# the wild. Configurable via ``BridgeConfig.idempotency_ttl_seconds``.
DEFAULT_IDEMPOTENCY_TTL_SECONDS = 3600.0
# Bound the retry cache by count as well as time. Delivery ids are stored as
# fixed-size digests, so neither a burst of unique activities nor one oversized
# identity can retain unbounded caller-controlled strings for the full TTL.
#
# NOTE the inversion (#105 review): this is a *cap*, not a "0 means unlimited"
# knob — a NON-POSITIVE value DISABLES retention entirely, so nothing is
# remembered and every BF connector retry re-delivers (duplicate turns and
# duplicate user-visible replies). Both runtimes log a startup WARNING when
# that is in effect so it is never a silent setting.
DEFAULT_IDEMPOTENCY_MAX_ENTRIES = 10_000
# Sanity ceiling for an operator-supplied cap (#105 review). The dedupe check
# is amortized O(1), but each retained entry still costs memory; clamping keeps
# a fat-fingered value from silently committing the process to it.
MAX_IDEMPOTENCY_MAX_ENTRIES = 1_000_000

# Slice 19j / #100-M2: only POST outbound replies to ``serviceUrl`` hosts on
# this allowlist. The bridge mints a user-FIC bearer for the Messaging Bot API SP
# and ships it to whatever URL the inbound activity carries, and the inbound JWT
# is NOT bound to ``serviceUrl`` — so without a TIGHT allowlist a forged activity
# steers that bearer to an attacker endpoint (token exfil).
#
# Entries are matched by shape (see ``_is_trusted_service_url``): a leading-dot
# entry (``.botframework.com``) is a subdomain-SUFFIX match and must name a
# NON-registrable Microsoft zone; a bare entry (``smba.trafficmanager.net``) is an
# EXACT-host match. ``trafficmanager.net`` and ``azure.com`` are customer-
# registrable (any Azure tenant can stand up ``<label>.trafficmanager.net`` and
# receive our bearer), so they must NOT be broad suffixes. The round-3 walkthrough
# confirmed real Teams traffic lands on the single host ``smba.trafficmanager.net``
# (region is in the path), which we pin exactly; ``.azure.com`` is dropped as both
# registrable and unattested by real traffic. Operators needing another host add
# it via ``BridgeConfig.trusted_service_url_suffixes``.
DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES: tuple[str, ...] = (
    "smba.trafficmanager.net",  # exact host — .trafficmanager.net is registrable
    ".botframework.com",
    ".botframework.us",
    ".cloud.microsoft",
)

# Inbound activities are admitted only on Microsoft 365 / Teams surfaces by
# default. Bot Framework client channels (Direct Line, Web Chat, emulator)
# require an explicit operator opt-in — see ``A365_ALLOW_CLIENT_BF_CHANNELS``.
DEFAULT_M365_CHANNEL_IDS: frozenset[str] = frozenset(
    {"msteams", "agents", "m365copilot", "outlook"}
)
CLIENT_BF_CHANNEL_IDS: frozenset[str] = frozenset({"directline", "webchat", "emulator"})
ALLOW_CLIENT_BF_CHANNELS_ENV_KEY = "A365_ALLOW_CLIENT_BF_CHANNELS"

# Refresh outbound token 5 min before expiry to avoid mid-flight 401s.
TOKEN_REFRESH_SKEW_SECONDS = 300

# Webhook envelope schema version — bumped when we make a breaking change.
WEBHOOK_ENVELOPE_VERSION = "1"

# Default 10s budget on the operator webhook so a stuck responder
# doesn't tie up BF (which itself times out around 15s).
DEFAULT_WEBHOOK_TIMEOUT_SECONDS = 10.0


def _validate_webhook_url(url: str, *, development_mode: bool) -> None:
    """Require TLS, except explicit development mode on canonical loopback."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.username or parsed.password or not host:
            raise ValueError
    except ValueError as exc:
        raise BridgeConfigError("operator webhook URL is malformed") from exc
    if parsed.scheme == "https":
        return
    loopback = host in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme == "http" and development_mode and loopback:
        return
    raise BridgeConfigError(
        "operator webhook must use https; http is allowed only for canonical "
        "loopback hosts together with --skip-jwt-validation development mode"
    )


def _activity_channel_id(activity: dict[str, Any]) -> str:
    return str(activity.get("channelId") or "").strip().lower()


def _is_m365_authenticated_channel(channel_id: str) -> bool:
    return channel_id in DEFAULT_M365_CHANNEL_IDS


def parse_allow_client_bf_channels(env: Mapping[str, str]) -> bool:
    """Parse ``A365_ALLOW_CLIENT_BF_CHANNELS`` (default off when absent)."""
    if ALLOW_CLIENT_BF_CHANNELS_ENV_KEY not in env:
        return False
    raw = env[ALLOW_CLIENT_BF_CHANNELS_ENV_KEY]
    if not isinstance(raw, str):
        raise BridgeConfigError(
            f"{ALLOW_CLIENT_BF_CHANNELS_ENV_KEY} in env is not text; refusing to start"
        )
    token = raw.strip().lower()
    if token in {"0", "false", "no", "off", ""}:
        return False
    if token in {"1", "true", "yes", "on"}:
        return True
    raise BridgeConfigError(
        f"{ALLOW_CLIENT_BF_CHANNELS_ENV_KEY} is not a recognized on/off value; refusing to start"
    )


def resolve_allow_client_bf_channels(
    hermes_home: Path,
    *,
    process_env: Mapping[str, str],
) -> bool:
    profile_file = load_profile_env(hermes_home)
    merged = dict(profile_file.values)
    if ALLOW_CLIENT_BF_CHANNELS_ENV_KEY in process_env:
        merged[ALLOW_CLIENT_BF_CHANNELS_ENV_KEY] = process_env[ALLOW_CLIENT_BF_CHANNELS_ENV_KEY]
    return parse_allow_client_bf_channels(merged)


def _inbound_channel_admitted(activity: dict[str, Any], *, allow_client_bf_channels: bool) -> bool:
    channel_id = _activity_channel_id(activity)
    if _is_m365_authenticated_channel(channel_id):
        return True
    if channel_id in CLIENT_BF_CHANNEL_IDS:
        return allow_client_bf_channels
    return False


def _inbound_channel_rejection_reason(
    activity: dict[str, Any], *, allow_client_bf_channels: bool
) -> str | None:
    if _inbound_channel_admitted(activity, allow_client_bf_channels=allow_client_bf_channels):
        return None
    channel_id = _activity_channel_id(activity)
    if channel_id in CLIENT_BF_CHANNEL_IDS:
        return "client-channel-disabled"
    return "unsupported-channel"


def _jwt_end_user_oid(claims: dict[str, Any] | None) -> str:
    """Shared delegated-user oid extraction (see ``invoke.jwt_delegated_user_oid``)."""
    return jwt_delegated_user_oid(claims)


def _activity_user_candidates(
    activity: dict[str, Any],
    *,
    claims: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return stable sender identifiers in authorization preference order."""
    channel_id = _activity_channel_id(activity)
    candidates: list[str] = []
    jwt_oid = _jwt_end_user_oid(claims)
    if jwt_oid:
        candidates.append(jwt_oid)
    if not _is_m365_authenticated_channel(channel_id):
        # Client / unknown channels never treat body ``from`` fields as Entra
        # identities for allowlist matching — only a validated end-user JWT oid.
        return tuple(candidates)
    sender = activity.get("from")
    if not isinstance(sender, dict):
        return tuple(candidates)
    for key in ("aadObjectId", "id", "userPrincipalName", "email"):
        value = sender.get(key)
        if isinstance(value, str) and value.strip():
            normalized = value.strip().lower()
            if normalized not in candidates:
                candidates.append(normalized)
    return tuple(candidates)


def _activity_body_user_candidates(activity: dict[str, Any]) -> tuple[str, ...]:
    """Body-derived sender aliases for gateway pairing on M365 channels only."""
    if not _is_m365_authenticated_channel(_activity_channel_id(activity)):
        return ()
    sender = activity.get("from")
    if not isinstance(sender, dict):
        return ()
    candidates: list[str] = []
    for key in ("aadObjectId", "id", "userPrincipalName", "email"):
        value = sender.get(key)
        if isinstance(value, str) and value.strip():
            normalized = value.strip().lower()
            if normalized not in candidates:
                candidates.append(normalized)
    return tuple(candidates)


def _canonical_activity_user(
    activity: dict[str, Any],
    *,
    claims: dict[str, Any] | None = None,
) -> str:
    candidates = _activity_user_candidates(activity, claims=claims)
    return candidates[0] if candidates else ""


def _activity_chat_type(activity: dict[str, Any]) -> str:
    """Map Bot Framework conversation types to Hermes' auth vocabulary."""
    conversation = activity.get("conversation")
    if not isinstance(conversation, dict):
        return "dm"
    value = conversation.get("conversationType")
    if value is None:
        return "dm"
    raw = str(value).strip().lower()
    return {
        "personal": "dm",
        "dm": "dm",
        "groupchat": "group",
        "group": "group",
        "channel": "channel",
        # Unknown explicit values are treated as multi-user rather than
        # accidentally inheriting the less restrictive DM policy.
    }.get(raw, "group")


# Activity types ``activity-bridge serve`` forwards to the operator webhook.
# Must stay aligned with ``references/webhook-contract.md``.
WEBHOOK_FORWARD_ACTIVITY_TYPES: frozenset[str] = frozenset({"message", "invoke"})


def activity_forwards_to_webhook(activity: dict[str, Any]) -> bool:
    """Return whether ``serve`` should POST this activity to the operator webhook."""
    activity_type = str(activity.get("type") or "message")
    return activity_type in WEBHOOK_FORWARD_ACTIVITY_TYPES


def _activity_requires_end_user_auth(activity: dict[str, Any]) -> bool:
    """Return whether processing the activity represents an end-user action."""
    activity_type = str(activity.get("type") or "message")
    if activity_type in {
        "conversationUpdate",
        "typing",
        "endOfConversation",
        "installationUpdate",
    }:
        return False
    if str(activity.get("channelId") or "") != "agents":
        return True
    sender = activity.get("from")
    sender_id = str(sender.get("id") or "") if isinstance(sender, dict) else ""
    return not (
        activity_type == "event" or sender_id == "system" or sender_id.startswith("no-reply@")
    )


def _activity_user_authorized(
    activity: dict[str, Any],
    *,
    allowed_users: tuple[str, ...],
    allow_all: bool,
    claims: dict[str, Any] | None = None,
) -> bool:
    if allow_all:
        return True
    allowed = {value.strip().lower() for value in allowed_users if value.strip()}
    return any(
        candidate in allowed for candidate in _activity_user_candidates(activity, claims=claims)
    )


def _safe_log_field(value: Any, *, limit: int = 160) -> str:
    """Bound and escape body-derived fields before they reach text logs."""
    text = str(value or "")[:limit]
    return "".join(
        ch if ch.isprintable() and ch not in "\r\n\x1b" else f"\\x{ord(ch):02x}" for ch in text
    )


_TOKEN_CACHE_COLD_MARKER = "cold"


def _debug_token_cache_fill(
    *,
    cache_kind: str,
    key_material: str,
    previous_expiry: float | None,
    eligibility_at: float,
    replacement_expiry: float,
) -> None:
    if not logger.isEnabledFor(logging.DEBUG):
        return
    key_digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]
    prev_expiry = _TOKEN_CACHE_COLD_MARKER if previous_expiry is None else f"{previous_expiry:.3f}"
    logger.debug(
        "token_cache_fill cache_kind=%s key_digest=%s prev_expiry=%s "
        "eligibility_at=%.3f replacement_expiry=%.3f",
        cache_kind,
        key_digest,
        prev_expiry,
        eligibility_at,
        replacement_expiry,
    )


def _debug_jwt_validated(cache: _JwksCache, *, kid: str) -> None:
    if not logger.isEnabledFor(logging.DEBUG):
        return
    kid_digest = hashlib.sha256(str(kid).encode("utf-8")).hexdigest()[:12]
    logger.debug(
        "jwt_validated validator=bf jwks_fetched_at=%.3f jwks_keys=%d kid_digest=%s",
        cache.fetched_at,
        len(cache.keys_by_kid),
        kid_digest,
    )


def _safe_url_host(value: Any) -> str:
    try:
        return _safe_log_field(urlparse(str(value or "")).hostname or "invalid")
    except ValueError:
        return "invalid"


def parse_inbound_activity_payload(raw: bytes) -> dict[str, Any]:
    """Parse a POST body into an activity dict with structural bounds (#86 F3)."""
    import json as _json

    try:
        parsed = _json.loads(raw)
    except RecursionError as exc:
        raise ValueError("activity JSON exceeds structural limits") from exc
    except _json.JSONDecodeError as exc:
        raise _InboundActivityJsonError(str(exc)) from exc
    if not isinstance(parsed, dict):
        try:
            _validate_activity_structure({"v": parsed})
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        raise _InboundActivityJsonError("activity body must be a JSON object")
    _validate_activity_structure(parsed)
    return parsed


class _InboundActivityJsonError(TypeError):
    """Malformed activity JSON (422 — not a structural limit)."""


def _validate_activity_structure(value: Any) -> None:
    """Bound JSON depth/node count after the byte-bounded decode."""
    remaining = MAX_ACTIVITY_JSON_NODES
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        remaining -= 1
        if remaining < 0 or depth > MAX_ACTIVITY_JSON_DEPTH:
            raise ValueError("activity JSON exceeds structural limits")
        if isinstance(current, dict):
            stack.extend((item, depth + 1) for item in current.values())
        elif isinstance(current, list):
            stack.extend((item, depth + 1) for item in current)


class BoundedRequestBodyMiddleware:
    """Read an Activity body once, reject oversized streams, then replay it."""

    def __init__(self, app: Any, *, max_bytes: int = MAX_ACTIVITY_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                declared = int(raw_length)
            except (TypeError, ValueError):
                await self._reject(send, 400, b'{"detail":"invalid Content-Length"}')
                return
            if declared < 0 or declared > self.max_bytes:
                await self._reject(send, 413, b'{"detail":"request body too large"}')
                return
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            chunk = message.get("body", b"")
            body.extend(chunk)
            if len(body) > self.max_bytes:
                await self._reject(send, 413, b'{"detail":"request body too large"}')
                return
            more = bool(message.get("more_body", False))
        if scope.get("path") == "/api/messages":
            try:
                parse_inbound_activity_payload(bytes(body))
            except ValueError as exc:
                detail = json.dumps({"detail": str(exc)}).encode("utf-8")
                await self._reject(send, 400, detail)
                return
            except _InboundActivityJsonError as exc:
                detail = json.dumps({"detail": str(exc)}).encode("utf-8")
                await self._reject(send, 422, detail)
                return
        delivered = False

        async def replay() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send: Any, status: int, body: bytes) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class PreAuthBodyTimeout(Exception):
    """Raised when a POST body does not finish within the pre-auth deadline."""


MAX_PRE_AUTH_IN_FLIGHT_POSTS = 32
PRE_AUTH_BODY_TIMEOUT_SEC = 15.0


@dataclass
class _ServePreAuthState:
    _pre_auth_tasks: set[asyncio.Task[Any]] = field(default_factory=set)


class PreAuthAdmissionMiddleware:
    """Cap in-flight POSTs and bound body read time before JWT validation (#86 F2)."""

    def __init__(
        self,
        app: Any,
        *,
        semaphore: asyncio.Semaphore,
        owner: Any,
    ) -> None:
        self.app = app
        self.semaphore = semaphore
        self.owner = owner

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        if self.semaphore.locked():
            body = b'{"status":"unavailable","reason":"pre_auth_backlog_full"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.semaphore.acquire()
        task = asyncio.current_task()
        if task is not None:
            self.owner._pre_auth_tasks.add(task)
            task.add_done_callback(self.owner._pre_auth_tasks.discard)
        body_complete = False
        deadline = asyncio.get_running_loop().time() + PRE_AUTH_BODY_TIMEOUT_SEC

        async def receive_with_deadline() -> Any:
            nonlocal body_complete
            if body_complete:
                return await receive()
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                message = await asyncio.wait_for(receive(), timeout=max(0, remaining))
            except TimeoutError as exc:
                raise PreAuthBodyTimeout from exc
            if message.get("type") == "http.disconnect" or not message.get("more_body", False):
                body_complete = True
            return message

        try:
            await self.app(scope, receive_with_deadline, send)
        except PreAuthBodyTimeout:
            body = b'{"status":"unavailable","reason":"request_body_timeout"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 408,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        finally:
            if task is not None:
                self.owner._pre_auth_tasks.discard(task)
            self.semaphore.release()


# ---------------------------------------------------------------------------
# Bridge config (loaded once at serve start)
# ---------------------------------------------------------------------------


@dataclass
class BridgeConfig:
    """Runtime config the FastAPI handlers depend on.

    Threading this through DI rather than reaching into module-level
    globals keeps the test surface small.

    ``blueprint_client_id`` and ``blueprint_client_secret`` are the
    blueprint Entra app's id + secret — used as the *bootstrap*
    credential at the start of the three-stage agentic-user token
    chain. The agent app instance id (``recipient.agenticAppId`` on
    the inbound activity) is what the chain swaps in for steps 2-3,
    but only when it is the blueprint id or a member of
    ``agent_identity_ids``. That allowlist is operator config
    (``A365_AGENT_IDENTITY_IDS``); it is never filled from the
    activity body.

    ``bf_app_id`` / ``bf_client_secret`` (#36) are the optional
    separate non-agentic Entra app used as the Azure Bot Service
    identity for Path B. The blueprint app's Agentic-application
    policy class refuses ``client_credentials`` for BF resources
    (AADSTS82001), so Path B outbound and inbound both need a
    non-agentic identity when the operator configures Path B end-to-end.
    Leaving these empty means the wrapper falls back to the blueprint
    credentials for Path B, which fails AADSTS82001 at outbound mint
    — the gateway logs that explicitly pointing at #36's operator
    walk.
    """

    slug: str
    tenant_id: str
    blueprint_client_id: str
    blueprint_client_secret: str = field(repr=False)
    webhook_url: str
    log_path: Path
    pid_path: Path
    skip_jwt_validation: bool = False
    webhook_timeout_seconds: float = DEFAULT_WEBHOOK_TIMEOUT_SECONDS
    # Slice 19f: SPs allowed in the `azp` claim of inbound JWTs.
    inbound_azp_allowlist: tuple[str, ...] = DEFAULT_INBOUND_AZP_ALLOWLIST
    # Slice 19i: TTL for in-memory dedupe of inbound activities.
    idempotency_ttl_seconds: float = DEFAULT_IDEMPOTENCY_TTL_SECONDS
    # Slice 19i / #105: effective retention is TTL or capacity, whichever is
    # reached first; deployments can raise this hard memory bound (clamped to
    # ``MAX_IDEMPOTENCY_MAX_ENTRIES``). A NON-POSITIVE value DISABLES dedupe —
    # it does NOT mean "unlimited" — so every connector retry re-delivers;
    # that case is logged as a startup WARNING.
    idempotency_max_entries: int = DEFAULT_IDEMPOTENCY_MAX_ENTRIES
    # Slice 19j: DNS suffixes acceptable on the inbound `serviceUrl`.
    trusted_service_url_suffixes: tuple[str, ...] = DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES
    # #36: optional separate Path B identity (non-agentic). When set,
    # used as `expected_app_id` for inbound BF JWT validation AND as
    # the `client_id` / `client_secret` for outbound BF S2S mint.
    bf_app_id: str = ""
    bf_client_secret: str = field(default="", repr=False)
    # End-user sender policy shared with the gateway. The profile env
    # (``~/.hermes/.env``) is the source of truth; ``load_bridge_config``
    # refuses a per-agent policy that the profile does not also state.
    # ``sender_allowlist_configured`` is false when neither source sets
    # ``A365_ALLOWED_USERS`` or ``A365_ALLOW_ALL_USERS`` — that is deny-all,
    # not allow-all.
    allowed_users: tuple[str, ...] = ()
    allow_all_users: bool = False
    sender_allowlist_configured: bool = True
    # Direct Line / Web Chat / emulator traffic is off unless explicitly enabled.
    allow_client_bf_channels: bool = False
    # Teams Create-instance agents are a distinct Entra agentIdentity.
    # Their app id may be minted under only when the operator listed it.
    # Empty means "blueprint id only" (deny-by-default).
    agent_identity_ids: tuple[str, ...] = ()
    # Original UPN/email spelling for Hermes core authorization.
    allowed_user_aliases: tuple[str, ...] = field(default=(), repr=False)


def parse_agent_identity_ids(raw: Any) -> tuple[str, ...]:
    """Parse an operator allowlist of Entra agentIdentity app ids.

    ``A365_AGENT_IDENTITY_IDS`` is comma-separated. The gateway plugin
    key ``agent_identity_ids`` may be that same string or a list of
    ids. Blank input is an empty allowlist, so the mint guard accepts
    only the configured blueprint id. Entries are stripped,
    case-folded, and de-duplicated in first-seen order. A non-string
    scalar (``true``, ``5``, a mapping) is ignored rather than
    stringified into an accidental id.
    """
    parts: list[Any]
    if raw is None or isinstance(raw, str):
        parts = [] if raw is None else raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.extend(item.split(","))
    else:
        parts = []
    seen: set[str] = set()
    parsed: list[str] = []
    for part in parts:
        token = str(part).strip().lower()
        if not token or token in seen:
            continue
        seen.add(token)
        parsed.append(token)
    return tuple(parsed)


# Profile ``~/.hermes/.env`` is the sender allowlist both runtimes enforce.
# A silent process adopts that file. A process value may only repeat it.
# The per-agent env is not a second policy: it may repeat the profile and
# must not widen it.
SENDER_ALLOWLIST_ENV_KEYS = ("A365_ALLOWED_USERS", "A365_ALLOW_ALL_USERS")
_SENDER_ALLOW_TRUE = frozenset({"1", "true", "yes", "on"})
_SENDER_ALLOW_FALSE = frozenset({"0", "false", "no", "off", ""})


@dataclass(frozen=True)
class SenderAllowlist:
    """Resolved end-user policy shared by the gateway adapter and ``serve``.

    ``configured`` is false only when no source stated a policy. That case
    is deny-all (``allow_all_users`` false and ``allowed_users`` empty), never
    an implicit allow.
    """

    allowed_users: tuple[str, ...] = ()
    allow_all_users: bool = False
    configured: bool = False
    allowed_user_aliases: tuple[str, ...] = field(default=(), repr=False, compare=False)


def sender_allowlist_path_b_warning(policy: SenderAllowlist) -> str | None:
    """Describe Path B UPN/email resolution requirements without exposing values."""
    if policy.allow_all_users or not policy.allowed_users:
        return None
    alias_count = sum("@" in entry for entry in policy.allowed_users)
    if not alias_count:
        return None
    if alias_count == len(policy.allowed_users):
        prefix = "A365_ALLOWED_USERS contains only UPN/email entries"
    else:
        prefix = f"A365_ALLOWED_USERS contains {alias_count} UPN/email entries"
    return (
        f"{prefix}; Path B activities carry object IDs (aadObjectId). Recommended: replace "
        "them with the object IDs printed by `hermes-a365 allowlist resolve`. If kept, "
        "UPN/email entries are resolved through Microsoft Graph with User.Read.All "
        "(application) only when that permission has admin consent (the documented "
        "least-privileged permission for this lookup); otherwise they match nobody on Path B."
    )


UPN_OBJECT_ID_TTL_SECONDS = 3600
UPN_OBJECT_ID_GRACE_SECONDS = 15
# A failed lookup is retried sooner than a success is refreshed: 404 and other
# definite answers after 300 s, transient failures after 60 s (or Retry-After,
# up to the success TTL). Only an expired entry is ever replaced.
UPN_OBJECT_ID_NEGATIVE_TTL_SECONDS = 300
UPN_OBJECT_ID_RETRY_SECONDS = 60


class UpnObjectIdResolver:
    """Cache Graph aliases separately from the configured sender policy."""

    def __init__(self, cfg: BridgeConfig, *, fetch: Any = None, clock: Any = time.monotonic):
        self._cfg, self._fetch, self._clock = cfg, fetch or urllib.request.urlopen, clock
        self._cache = {entry: (None, 0.0) for entry in cfg.allowed_users if "@" in entry}
        self._refresh_task: asyncio.Task | None = None
        self._stale_until = 0.0
        self._lock = threading.Lock()  # one pass at a time; see refresh()
        # entry -> order of its last lookup attempt (a Graph call for encodable entries)
        self._attempts: dict[str, int] = {}

    @staticmethod
    def _log_error(exc: Exception) -> None:
        code = str(getattr(exc, "code", ""))
        safe_code = code if re.fullmatch(r"(?:[1-5][0-9]{2}|AADSTS[0-9]+)", code) else "unavailable"
        logger.warning("allowlist Graph resolution failed status=%s", safe_code)

    @staticmethod
    def _failure_ttl(exc: Exception) -> float:
        if not isinstance(exc, urllib.error.HTTPError):
            return UPN_OBJECT_ID_RETRY_SECONDS
        if exc.code in (400, 401, 403, 404):
            return UPN_OBJECT_ID_NEGATIVE_TTL_SECONDS
        wait = str((getattr(exc, "headers", None) or {}).get("Retry-After", "")).strip()
        if exc.code in (429, 503) and re.fullmatch(r"[0-9]{1,6}", wait):
            return min(max(int(wait), UPN_OBJECT_ID_RETRY_SECONDS), UPN_OBJECT_ID_TTL_SECONDS)
        return UPN_OBJECT_ID_RETRY_SECONDS

    def refresh(self) -> None:
        with self._lock:  # a concurrent pass must not overwrite a newly published id
            self._refresh_locked()

    def _refresh_locked(self) -> None:
        due = [entry for entry, (_, expiry) in self._cache.items() if expiry <= self._clock()]
        if not due:
            return
        # Least recently attempted first (never attempted first); skipped entries keep their rank.
        due.sort(key=lambda entry: self._attempts.get(entry, -1))
        token = None
        try:
            token = acquire_token(
                tenant_id=self._cfg.tenant_id,
                client_id=self._cfg.bf_app_id or self._cfg.blueprint_client_id,
                client_secret=self._cfg.bf_client_secret or self._cfg.blueprint_client_secret,
                resource=GRAPH_RESOURCE,
            )["access_token"]
        except Exception as exc:
            self._log_error(exc)
        updates = {}
        backoff: float | None = None  # one absolute deadline for a throttled pass
        for entry in due:
            if backoff is not None:
                updates[entry] = (None, backoff)
                continue
            oid, ttl = None, UPN_OBJECT_ID_RETRY_SECONDS
            if token:
                self._attempts[entry] = max(self._attempts.values(), default=-1) + 1
                try:
                    encoded = urllib.parse.quote(entry, safe="")
                    url = f"{GRAPH_RESOURCE}/v1.0/users/{encoded}?$select=id"
                    request = urllib.request.Request(
                        url, headers={"Authorization": f"Bearer {token}"}
                    )
                    with self._fetch(request, timeout=15) as response:
                        raw = json.loads(response.read())["id"]
                    if not isinstance(raw, str) or not re.fullmatch(
                        r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", raw.lower()
                    ):
                        raise ValueError("invalid object ID")
                    oid, ttl = raw.lower(), UPN_OBJECT_ID_TTL_SECONDS
                except Exception as exc:
                    self._log_error(exc)
                    ttl = self._failure_ttl(exc)
                    if getattr(exc, "code", None) in (429, 503):
                        backoff = self._clock() + ttl
            updates[entry] = (oid, backoff if backoff is not None else self._clock() + ttl)
        self._cache = {**self._cache, **updates}
        resolved = sum(
            oid is not None and expiry > self._clock() for oid, expiry in self._cache.values()
        )
        log = logger.info if resolved == len(self._cache) else logger.warning
        log(
            "resolved %d of %d UPN/email allowlist entries to object IDs; "
            "%d unresolved entries match no Path B sender "
            "(runtime resolution needs Graph User.Read.All application permission "
            "with admin consent; or use `hermes-a365 allowlist resolve`)",
            resolved,
            len(self._cache),
            len(self._cache) - resolved,
        )

    def _configured_entries(self) -> set[str]:
        return {entry.strip().lower() for entry in self._cfg.allowed_users}

    def _include_cached_oid(
        self, entry: str, oid: str | None, expiry: float, *, allow_stale: bool
    ) -> bool:
        if oid is None or entry.strip().lower() not in self._configured_entries():
            return False
        now = self._clock()
        if expiry > now:
            return True
        if not allow_stale:
            return False
        task = self._refresh_task
        until = min(self._stale_until, expiry + UPN_OBJECT_ID_GRACE_SECONDS)
        return task is not None and not task.done() and now < until

    def effective_allowed_users(self, *, allow_stale: bool = False) -> tuple[str, ...]:
        return self._cfg.allowed_users + tuple(
            oid
            for entry, (oid, expiry) in self._cache.items()
            if self._include_cached_oid(entry, oid, expiry, allow_stale=allow_stale)
        )

    def resolved_aliases(self, *, allow_stale: bool = False) -> dict[str, str]:
        """Map live resolved object IDs to the configured UPN/email spelling."""
        aliases = {entry.lower(): entry for entry in self._cfg.allowed_user_aliases}
        return {
            oid: aliases.get(entry.lower(), entry)
            for entry, (oid, expiry) in self._cache.items()
            if self._include_cached_oid(entry, oid, expiry, allow_stale=allow_stale)
        }

    def refresh_in_background(self) -> None:
        if (self._refresh_task is None or self._refresh_task.done()) and any(
            expiry <= self._clock() for _, expiry in self._cache.values()
        ):
            self._stale_until = self._clock() + UPN_OBJECT_ID_GRACE_SECONDS
            self._refresh_task = asyncio.create_task(asyncio.to_thread(self.refresh))


def _allowlist_env_view(env: Mapping[str, str]) -> dict[str, str]:
    return {key: env[key] for key in SENDER_ALLOWLIST_ENV_KEYS if key in env}


def _parse_allowed_user_list(raw: str) -> tuple[str, ...]:
    seen: set[str] = set()
    parsed: list[str] = []
    for part in raw.split(","):
        token = part.strip().lower()
        if not token or token in seen:
            continue
        seen.add(token)
        parsed.append(token)
    return tuple(parsed)


def _same_sender_policy(left: SenderAllowlist, right: SenderAllowlist) -> bool:
    return left.allow_all_users == right.allow_all_users and set(left.allowed_users) == set(
        right.allowed_users
    )


def parse_sender_allowlist(env: Mapping[str, str], *, source: str) -> SenderAllowlist | None:
    """Parse one env mapping. ``None`` means that source stated no policy.

    A present key is a policy even when the value is empty (explicit deny).
    An unrecognized ``A365_ALLOW_ALL_USERS`` token, a non-string value, or
    allow-all combined with a non-empty user list is ambiguous and fails
    closed. Values are not included in the error text.
    """
    has_users = "A365_ALLOWED_USERS" in env
    has_all = "A365_ALLOW_ALL_USERS" in env
    if not has_users and not has_all:
        return None
    users_raw = env.get("A365_ALLOWED_USERS", "")
    allow_raw = env.get("A365_ALLOW_ALL_USERS", "")
    users_are_text = not has_users or isinstance(users_raw, str)
    allow_is_text = not has_all or isinstance(allow_raw, str)
    if not users_are_text or not allow_is_text:
        raise BridgeConfigError(f"sender allowlist in {source} is not text; refusing to start")
    token = allow_raw.strip().lower()
    if has_all and token not in _SENDER_ALLOW_TRUE | _SENDER_ALLOW_FALSE:
        raise BridgeConfigError(
            f"A365_ALLOW_ALL_USERS in {source} is not a recognized on/off value; refusing to start"
        )
    allow_all = has_all and token in _SENDER_ALLOW_TRUE
    users = _parse_allowed_user_list(users_raw) if has_users else ()
    if allow_all and users:
        raise BridgeConfigError(
            "A365_ALLOW_ALL_USERS is enabled alongside a non-empty "
            f"A365_ALLOWED_USERS in {source}; refusing to guess which policy applies"
        )
    return SenderAllowlist(
        allowed_users=users,
        allow_all_users=allow_all,
        configured=True,
        allowed_user_aliases=tuple(part.strip() for part in users_raw.split(",") if "@" in part),
    )


def select_profile_sender_env(
    file_env: Mapping[str, str],
    scoped_env: Mapping[str, str],
    *,
    profile_file_exists: bool,
) -> dict[str, str]:
    """Compare Hermes' profile snapshot view with the scoped process view.

    ``activity-bridge serve`` builds the file view from ``load_profile_env``.
    The gateway adapter passes Hermes' ``build_profile_secret_scope`` keys
    for the same consistency rules: process-only policy and disagreement
    still refuse startup. Neither side stating a policy yields an empty
    mapping (later deny-all). Error text does not include allowlist values.
    """
    file_policy = (
        parse_sender_allowlist(file_env, source="the profile env file")
        if profile_file_exists
        else None
    )
    scoped_policy = parse_sender_allowlist(scoped_env, source="the process environment")
    if file_policy is None and scoped_policy is not None:
        raise BridgeConfigError(
            "profile .env does not state the process allowlist. "
            "Refusing to start: a policy that exists only in the process "
            "environment is not applied by the gateway or activity-bridge "
            "serve, whether or not the profile file exists. Put "
            "A365_ALLOWED_USERS or A365_ALLOW_ALL_USERS in ~/.hermes/.env "
            "and source that file."
        )
    if (
        file_policy is not None
        and scoped_policy is not None
        and not _same_sender_policy(file_policy, scoped_policy)
    ):
        raise BridgeConfigError(
            "profile .env and the process allowlist disagree. "
            "Refusing to start so the gateway and activity-bridge serve "
            "cannot authorize different end users."
        )
    if file_policy is not None:
        return _allowlist_env_view(file_env)
    return {}


def resolve_sender_allowlist(
    profile_env: Mapping[str, str],
    agent_env: Mapping[str, str],
) -> SenderAllowlist:
    """Resolve the one sender policy both runtimes enforce.

    The profile env wins when it is the only policy, or when the per-agent
    env repeats it. A per-agent policy with no profile policy, or two
    policies that are not equal, fails closed. Neither source configured is
    deny-all rather than allow-all.
    """
    profile = parse_sender_allowlist(profile_env, source="the profile env (~/.hermes/.env)")
    agent = parse_sender_allowlist(agent_env, source="the per-agent env")
    if agent is not None and profile is None:
        raise BridgeConfigError(
            "per-agent env sets a sender allowlist but the profile env does not. "
            "The gateway enforces ~/.hermes/.env. Refusing a bridge policy the "
            "gateway would not apply. Set the same A365_ALLOWED_USERS or "
            "A365_ALLOW_ALL_USERS in the profile env, or remove them from the "
            "per-agent env."
        )
    if profile is None:
        return SenderAllowlist()
    if agent is not None and not _same_sender_policy(profile, agent):
        raise BridgeConfigError(
            "profile env and per-agent env sender allowlists disagree. "
            "Refusing to start so the gateway and the bridge cannot authorize "
            "different end users. Make A365_ALLOWED_USERS and "
            "A365_ALLOW_ALL_USERS match, or remove them from the per-agent env."
        )
    return profile


def _agent_envs_for_sender_policy(hermes_home: Path, slug: str) -> list[dict[str, str]]:
    """Per-agent env files consulted by ``activity-bridge serve`` only.

    The gateway adapter does not read these files for sender policy. A slug
    checks that one agent, the file ``serve --slug`` reads via
    :func:`load_agent_env` (symlinks followed). An empty slug checks every
    agent directory the same way, so ``serve`` without ``--slug`` cannot skip a
    per-agent policy behind a symlink that ``serve --slug`` would refuse.
    Directories that resolve to the same path are checked once. A name that
    fails :func:`validate_slug` does not consume that path: a sibling symlink
    whose name contains a backslash must not hide the real directory.
    """
    if slug:
        path = hermes_home / "agents" / slug / ".env"
        if not path.exists():
            return []
        return [load_agent_env(hermes_home, slug)]
    root = hermes_home / "agents"
    if not root.is_dir():
        return []
    envs: list[dict[str, str]] = []
    seen: set[Path] = set()
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        try:
            if not child.is_dir() or not (child / ".env").exists():
                continue
            resolved = child.resolve()
        except OSError as exc:
            raise BridgeConfigError(
                f"cannot inspect agent directory {child.name}; refusing to start"
            ) from exc
        if resolved in seen:
            continue
        try:
            validate_slug(child.name)
        except ValueError:
            continue
        seen.add(resolved)
        envs.append(load_agent_env(hermes_home, child.name))
    return envs


def resolve_runtime_sender_allowlist(
    hermes_home: Path,
    *,
    process_env: Mapping[str, str],
    slug: str = "",
) -> SenderAllowlist:
    """Resolve sender policy for ``activity-bridge serve`` (file loaders).

    Profile file, process environment, and per-agent env share refusal rules.
    The gateway plugin enforces Hermes' active profile scope instead and
    uses :func:`select_profile_sender_env` only as a snapshot consistency check.
    """
    profile_file = load_profile_env(hermes_home)
    profile = select_profile_sender_env(
        profile_file.values,
        process_env,
        profile_file_exists=profile_file.exists,
    )
    policy = resolve_sender_allowlist(profile, {})
    for agent_env in _agent_envs_for_sender_policy(hermes_home, slug):
        policy = resolve_sender_allowlist(profile, agent_env)
    return policy


def load_bridge_config(
    *,
    slug: str,
    webhook_url: str | None,
    hermes_home: Path,
    generated_config_path: Path,
    skip_jwt_validation: bool = False,
) -> BridgeConfig:
    """Resolve all runtime inputs needed to start the serve loop.

    The blueprint client id + secret live in
    ``a365.generated.config.json``. ``a365 publish`` clobbers the
    secret in the local file (CLI quirk caught in round-3); operators
    may need to re-run ``register --apply`` or
    ``az ad app credential reset`` to get a working secret back.
    """
    # #103/M9: fail closed on a traversal-shaped slug before any path join
    # (``agent_dir``, log/pid writes below). ``load_agent_env`` re-checks, but
    # guarding here keeps the function safe when called directly.
    validate_slug(slug)
    agent_env = load_agent_env(hermes_home, slug)
    gen = load_generated_config(generated_config_path)

    blueprint_client_id = gen.get("agentBlueprintId") or ""
    blueprint_secret = gen.get("agentBlueprintClientSecret") or ""
    # #19: fill a MISS from the secrets-at-rest provider (OS keychain by
    # default). The generated-config value still wins, so a secret rotated
    # by `register --apply` can never be beaten by a stale keychain entry.
    blueprint_state = resolve_secret_state(
        agent_env.get("A365_TENANT_ID", ""),
        blueprint_client_id,
        existing=blueprint_secret,
    )
    blueprint_secret = blueprint_state.value
    if not blueprint_client_id:
        raise BridgeConfigError(
            f"{generated_config_path} has no agentBlueprintId; "
            "re-run `hermes a365 register --apply` first."
        )
    if not blueprint_secret:
        # `resolve_secret` short-circuits on an empty tenant, so with no
        # A365_TENANT_ID the provider was never actually consulted — do not
        # blame a store that was never asked (mirrors probe_generated_config).
        tenant_id = agent_env.get("A365_TENANT_ID", "")
        if tenant_id:
            if blueprint_state.reachable:
                provider_clause = (
                    f"and the secrets provider ({blueprint_state.provider}) supplied none either. "
                )
                remediation = (
                    "Common cause: `a365 publish` was run after `register` and "
                    "clobbered the local secret. Recover by either re-running "
                    "register --apply (with cleanup first) or `az ad app "
                    "credential reset --id <blueprint-app-id>` and patching the "
                    "new secret into the generated config — or store it at rest "
                    "with `python -m hermes_a365.keychain store`."
                )
            else:
                provider_clause = (
                    f"and the secrets provider ({blueprint_state.provider}) was unreachable. "
                )
                remediation = "Restore provider access and retry startup."
        else:
            provider_clause = (
                "and no A365_TENANT_ID was set, so the secrets provider could "
                "not be consulted (set it in the agent .env to enable the "
                "at-rest tier). "
            )
            remediation = "Set A365_TENANT_ID and retry startup."
        raise BridgeConfigError(
            f"{generated_config_path} has no agentBlueprintClientSecret, "
            f"{provider_clause}"
            f"{remediation}"
        )

    resolved_webhook = webhook_url or os.environ.get("HERMES_BRIDGE_WEBHOOK") or ""
    if not resolved_webhook:
        raise BridgeConfigError(
            "HERMES_BRIDGE_WEBHOOK is not set and --webhook was not given. "
            "Point this at the operator's responder URL "
            "(see references/webhook-contract.md)."
        )
    _validate_webhook_url(resolved_webhook, development_mode=skip_jwt_validation)

    agent_dir = hermes_home / "agents" / slug
    # #36: optional Path B identity. Empty defaults match Path A-only
    # operators; setting both fields enables the BF S2S mint against
    # a non-agentic Entra app.
    bf_app_id = agent_env.get("A365_BF_APP_ID", "")
    bf_client_secret = agent_env.get("A365_BF_CLIENT_SECRET", "")
    # #19: same fill-a-miss contract for the Path B identity. Path-A-only
    # operators have bf_app_id="" — the provider treats an empty key as a
    # miss rather than raising.
    bf_client_secret = resolve_secret(
        agent_env.get("A365_TENANT_ID", ""),
        bf_app_id,
        existing=bf_client_secret,
    )
    if bool(bf_app_id) != bool(bf_client_secret):
        missing = "A365_BF_CLIENT_SECRET" if bf_app_id else "A365_BF_APP_ID"
        raise BridgeConfigError(
            "Path B identity is only partially configured; "
            f"{missing} is required when its matching value is set"
        )
    # #160: ``serve`` sender policy from profile env, process env, and per-agent
    # env. The profile file is authoritative when present. Each tier may only
    # repeat it. Missing and ambiguous policies fail closed.
    sender_policy = resolve_runtime_sender_allowlist(
        hermes_home,
        process_env=os.environ,
        slug=slug,
    )
    if not sender_policy.configured:
        logger.warning(
            "sender allowlist is not configured; denying every end user. "
            "Set A365_ALLOWED_USERS or A365_ALLOW_ALL_USERS in ~/.hermes/.env"
        )
    if warning := sender_allowlist_path_b_warning(sender_policy):
        logger.warning(warning)
    allow_client_bf_channels = resolve_allow_client_bf_channels(
        hermes_home,
        process_env=os.environ,
    )
    return BridgeConfig(
        slug=slug,
        tenant_id=agent_env["A365_TENANT_ID"],
        blueprint_client_id=blueprint_client_id,
        blueprint_client_secret=blueprint_secret,
        webhook_url=resolved_webhook,
        log_path=agent_dir / "bridge.log",
        pid_path=agent_dir / "bridge.pid",
        skip_jwt_validation=skip_jwt_validation,
        bf_app_id=bf_app_id,
        bf_client_secret=bf_client_secret,
        allowed_users=sender_policy.allowed_users,
        allowed_user_aliases=sender_policy.allowed_user_aliases,
        allow_all_users=sender_policy.allow_all_users,
        sender_allowlist_configured=sender_policy.configured,
        allow_client_bf_channels=allow_client_bf_channels,
        agent_identity_ids=parse_agent_identity_ids(agent_env.get("A365_AGENT_IDENTITY_IDS")),
    )


# ---------------------------------------------------------------------------
# JWKS / JWT validation
# ---------------------------------------------------------------------------


@dataclass
class _JwksCache:
    """Tiny TTL cache for the BF OpenID JWKS document."""

    keys_by_kid: dict[str, Any] = field(default_factory=dict)
    fetched_at: float = 0.0
    ttl_seconds: float = JWKS_CACHE_TTL_SECONDS
    refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    failure_count: int = 0
    retry_after: float = 0.0
    last_forced_refresh_attempt_mono: float = -1.0
    last_forced_refresh_failed: bool = field(default=False, repr=False)
    refresh_generation: int = 0
    refresh_task: asyncio.Task[None] | None = field(default=None, repr=False)
    refresh_waiter: asyncio.Future[None] | None = field(default=None, repr=False)
    forced_refresh_negative_kids: OrderedDict[str, float] = field(
        default_factory=OrderedDict, repr=False
    )


def _validate_jwt_shape(token: str) -> None:
    """Reject malformed/oversized JWTs before any discovery request."""
    if not isinstance(token, str) or not token or len(token.encode("utf-8")) > MAX_JWT_BYTES:
        raise JwtValidationError("JWT is missing or exceeds the size limit")
    parts = token.split(".")
    if len(parts) != 3 or any(not part or len(part) > MAX_JWT_BYTES for part in parts):
        raise JwtValidationError("JWT has an invalid compact-serialization shape")


def _extract_bearer_token(authorization: str | None) -> str:
    """Extract and bound one compact JWT without parsing attacker-controlled data."""
    if not isinstance(authorization, str) or not authorization:
        raise JwtValidationError("missing bearer token")
    if len(authorization.encode("utf-8")) > MAX_JWT_BYTES + len("Bearer "):
        raise JwtValidationError("authorization header exceeds the size limit")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise JwtValidationError("authorization header is not a single bearer token")
    token = parts[1]
    _validate_jwt_shape(token)
    return token


def _jwks_last_known_good_allowed(cache: _JwksCache, now: float) -> bool:
    if not cache.keys_by_kid:
        return False
    age = now - cache.fetched_at
    return age < cache.ttl_seconds + JWKS_CACHE_GRACE_SECONDS


def _forced_refresh_negative_kid_blocks(cache: _JwksCache, kid: str, now: float) -> bool:
    attempted_at = cache.forced_refresh_negative_kids.get(kid)
    if attempted_at is None:
        return False
    if now - attempted_at >= JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS:
        del cache.forced_refresh_negative_kids[kid]
        return False
    cache.forced_refresh_negative_kids.move_to_end(kid)
    return True


def _note_forced_refresh_attempt_for_kid(cache: _JwksCache, kid: str, now: float) -> None:
    cache.forced_refresh_negative_kids[kid] = now
    cache.forced_refresh_negative_kids.move_to_end(kid)
    while len(cache.forced_refresh_negative_kids) > JWKS_FORCED_REFRESH_NEGATIVE_KID_MAX_ENTRIES:
        cache.forced_refresh_negative_kids.popitem(last=False)


def _forced_refresh_global_floor_blocks(cache: _JwksCache, lock_mono: float) -> bool:
    if cache.last_forced_refresh_attempt_mono < 0:
        return False
    return (
        lock_mono - cache.last_forced_refresh_attempt_mono
    ) < JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS


def _forced_refresh_shared_outcome(
    cache: _JwksCache,
    now: float,
    *,
    fetched_at_before_wait: float,
) -> dict[str, Any]:
    if cache.keys_by_kid and cache.fetched_at > fetched_at_before_wait:
        return cache.keys_by_kid
    if _jwks_last_known_good_allowed(cache, now):
        return cache.keys_by_kid
    raise JwtValidationError("JWKS refresh failed")


def _jwks_refresh_caller_result(
    cache: _JwksCache,
    *,
    now: float,
    force: bool,
    unknown_kid: str | None,
    fetched_at_before_wait: float,
) -> dict[str, Any]:
    if force and unknown_kid and unknown_kid not in cache.keys_by_kid:
        _note_forced_refresh_attempt_for_kid(cache, unknown_kid, now)
    if cache.keys_by_kid and cache.fetched_at > fetched_at_before_wait:
        return cache.keys_by_kid
    if force:
        return _forced_refresh_shared_outcome(
            cache, now, fetched_at_before_wait=fetched_at_before_wait
        )
    if _jwks_last_known_good_allowed(cache, now):
        return cache.keys_by_kid
    raise JwtValidationError("JWKS refresh failed")


async def shutdown_jwks_cache_refresh(cache: _JwksCache | None) -> None:
    """Cancel and drain an in-flight JWKS refresh task (shutdown / disconnect)."""
    if cache is None:
        return
    task = cache.refresh_task
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _jwks_refresh_task(
    cache: _JwksCache,
    fetch: Any,
    *,
    admitted_now: float,
    generation: int,
    force: bool,
) -> None:
    try:
        keys = await asyncio.wait_for(fetch(), timeout=JWKS_REFRESH_TOTAL_DEADLINE_SECONDS)
        if not keys:
            raise JwtValidationError("JWKS document contained no usable keys")
        async with cache.refresh_lock:
            if generation == cache.refresh_generation and admitted_now >= cache.fetched_at:
                cache.keys_by_kid = keys
                cache.fetched_at = admitted_now
                cache.failure_count = 0
                cache.retry_after = 0.0
                if force:
                    cache.last_forced_refresh_failed = False
    except asyncio.CancelledError:
        async with cache.refresh_lock:
            if force and not _jwks_last_known_good_allowed(cache, admitted_now):
                cache.last_forced_refresh_failed = True
        raise
    except Exception as exc:
        async with cache.refresh_lock:
            cache.failure_count += 1
            cache.retry_after = admitted_now + min(
                JWKS_FAILURE_BACKOFF_MAX_SECONDS,
                float(2 ** min(cache.failure_count, 6)),
            )
            lkg = _jwks_last_known_good_allowed(cache, admitted_now)
            if force:
                cache.last_forced_refresh_failed = not lkg
        if lkg:
            logger.warning("JWKS refresh failed; using last-known-good keys")
        elif not isinstance(exc, JwtValidationError):
            logger.debug("JWKS refresh task failed", exc_info=exc)
    finally:
        waiter = cache.refresh_waiter
        cache.refresh_waiter = None
        cache.refresh_task = None
        if waiter is not None and not waiter.done():
            waiter.set_result(None)


async def _refresh_jwks(
    cache: _JwksCache,
    fetch: Any,
    *,
    now: float,
    force: bool = False,
    unknown_kid: str | None = None,
) -> dict[str, Any]:
    """Single-flight JWKS refresh with failure backoff and bounded staleness."""
    fetched_at_before_wait = cache.fetched_at
    if not force and cache.keys_by_kid and (now - cache.fetched_at) < cache.ttl_seconds:
        return cache.keys_by_kid
    if not force and now < cache.retry_after:
        if _jwks_last_known_good_allowed(cache, now):
            return cache.keys_by_kid
        raise JwtValidationError("JWKS refresh temporarily unavailable")

    while True:
        task = cache.refresh_task
        if task is not None and not task.done():
            await asyncio.shield(task)
            return _jwks_refresh_caller_result(
                cache,
                now=now,
                force=force,
                unknown_kid=unknown_kid,
                fetched_at_before_wait=fetched_at_before_wait,
            )

        start_task = False
        async with cache.refresh_lock:
            lock_mono = _jwks_monotonic()
            if cache.keys_by_kid and cache.fetched_at > fetched_at_before_wait:
                return cache.keys_by_kid
            if not force and cache.keys_by_kid and (now - cache.fetched_at) < cache.ttl_seconds:
                return cache.keys_by_kid

            task = cache.refresh_task
            if task is not None and not task.done():
                continue

            if force:
                if unknown_kid and _forced_refresh_negative_kid_blocks(cache, unknown_kid, now):
                    return _forced_refresh_shared_outcome(
                        cache, now, fetched_at_before_wait=fetched_at_before_wait
                    )
                if cache.keys_by_kid and now < cache.fetched_at:
                    return _forced_refresh_shared_outcome(
                        cache, now, fetched_at_before_wait=fetched_at_before_wait
                    )
                if _forced_refresh_global_floor_blocks(cache, lock_mono):
                    return _forced_refresh_shared_outcome(
                        cache, now, fetched_at_before_wait=fetched_at_before_wait
                    )
                cache.last_forced_refresh_attempt_mono = lock_mono
                cache.last_forced_refresh_failed = False
                if unknown_kid:
                    _note_forced_refresh_attempt_for_kid(cache, unknown_kid, now)
            elif now < cache.retry_after:
                if _jwks_last_known_good_allowed(cache, now):
                    return cache.keys_by_kid
                raise JwtValidationError("JWKS refresh temporarily unavailable")
            elif cache.keys_by_kid and now < cache.fetched_at:
                if force:
                    return _forced_refresh_shared_outcome(
                        cache, now, fetched_at_before_wait=fetched_at_before_wait
                    )
                return cache.keys_by_kid

            cache.refresh_generation += 1
            generation = cache.refresh_generation
            cache.refresh_waiter = asyncio.get_running_loop().create_future()
            cache.refresh_task = asyncio.create_task(
                _jwks_refresh_task(
                    cache,
                    fetch,
                    admitted_now=now,
                    generation=generation,
                    force=force,
                )
            )
            start_task = True

        if start_task:
            task = cache.refresh_task
            assert task is not None
            await asyncio.shield(task)
            return _jwks_refresh_caller_result(
                cache,
                now=now,
                force=force,
                unknown_kid=unknown_kid,
                fetched_at_before_wait=fetched_at_before_wait,
            )


REPLY_PAYLOAD_MAX_BYTES = 256 * 1024
REPLY_PAYLOAD_TOTAL_MAX_BYTES = 1024 * 1024
REPLY_ATTEMPT_CAP = 3


@dataclass
class _DeliveryRecord:
    inserted_at: float
    activity_type: str = ""
    state: str = "received"
    reply: str = "none"
    hold_reason: str = ""
    attempts: int = 0
    result: dict[str, Any] | None = field(default=None, repr=False)
    result_bytes: int = 0

    def __post_init__(self) -> None:
        self.activity_type = self.activity_type[:64]


@dataclass
class _IdempotencyCache:
    """Process-local delivery records; payloads live and expire with their key.

    Capacity evicts completed tombstones and plugin-accepted keys. Serve work
    and retryable replies apply backpressure until completion or TTL expiry.
    ``is_duplicate`` retains the plugin's pre-dispatch ``forget`` contract.
    """

    seen: dict[str, _DeliveryRecord] = field(default_factory=dict)
    ttl_seconds: float = DEFAULT_IDEMPOTENCY_TTL_SECONDS
    max_entries: int = DEFAULT_IDEMPOTENCY_MAX_ENTRIES
    result_bytes: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.result_bytes = sum(record.result_bytes for record in self.seen.values())
        # #105 review: normalize + de-silence the operator-tunable cap here, in
        # the one place BOTH runtimes construct the cache, so neither can drift.
        # A non-integer cap can reach us from either config path (a malformed
        # `extra` value, or a config object whose attribute lookup always
        # succeeds); fall back rather than let it explode on first compare.
        # bool is an int subclass but `True` never means "cap of 1".
        if not isinstance(self.max_entries, int) or isinstance(self.max_entries, bool):
            logger.warning(
                "inbound idempotency cap %r is not an integer; using default %d",
                self.max_entries,
                DEFAULT_IDEMPOTENCY_MAX_ENTRIES,
            )
            self.max_entries = DEFAULT_IDEMPOTENCY_MAX_ENTRIES
        if self.max_entries > MAX_IDEMPOTENCY_MAX_ENTRIES:
            logger.warning(
                "inbound idempotency cap %d exceeds the supported ceiling; clamping to %d",
                self.max_entries,
                MAX_IDEMPOTENCY_MAX_ENTRIES,
            )
            self.max_entries = MAX_IDEMPOTENCY_MAX_ENTRIES
        elif self.max_entries <= 0:
            logger.warning(
                "inbound idempotency dedupe DISABLED (max_entries=%d). This is "
                "a cap, not an 'unlimited' setting: nothing is remembered, so "
                "every BF connector retry re-delivers and can produce duplicate "
                "replies. Set a positive value to re-enable.",
                self.max_entries,
            )

    @staticmethod
    def _key(delivery_id: str) -> str:
        return hashlib.sha256(delivery_id.encode("utf-8", errors="surrogatepass")).hexdigest()

    def record(self, delivery_id: str) -> _DeliveryRecord | None:
        return self.seen.get(self._key(delivery_id))

    def completed_delivery(self, delivery_id: str, *, now: float | None = None) -> bool:
        import time

        record = self.record(delivery_id)
        if record is None:
            return False
        cur = time.monotonic() if now is None else now
        if cur >= record.inserted_at + self.ttl_seconds:
            return False
        if record.state in {"received", "webhook_running"} or record.reply == "inflight":
            return False
        return record.state in {"done", "plugin_received"} or record.reply in {"sent", "held"}

    def finish_plugin_delivery(
        self, delivery_id: str, *, now: float | None = None, activity_type: str = ""
    ) -> None:
        record = self.record(delivery_id)
        if record is not None:
            self.complete(delivery_id, record, reason="done")
            return
        if self.claim(delivery_id, now=now, activity_type=activity_type) == "new":
            record = self.record(delivery_id)
            if record is not None:
                record.state = "plugin_received"

    def _release_result(self, record: _DeliveryRecord) -> None:
        self.result_bytes -= record.result_bytes
        record.result = None
        record.result_bytes = 0

    def _remove(self, key: str) -> None:
        self._release_result(self.seen.pop(key))

    def _log(
        self,
        event: str,
        key: str,
        record: _DeliveryRecord,
        reason: str = "",
        *,
        warning: bool = False,
    ) -> None:
        log = logger.warning if warning else logger.info
        log(
            "%s key=%s type=%s state=%s reply=%s reason=%s attempts=%d",
            event,
            key[:12],
            _safe_log_field(record.activity_type),
            record.state,
            record.reply,
            reason,
            record.attempts,
        )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "idempotency_size entries=%d cap=%d ttl_seconds=%.3f result_bytes=%d",
                len(self.seen),
                self.max_entries,
                self.ttl_seconds,
                self.result_bytes,
            )

    def claim(
        self, delivery_id: str, *, now: float | None = None, activity_type: str = ""
    ) -> Literal["new", "inflight", "done", "busy"]:
        import time

        cur = time.monotonic() if now is None else now
        key = self._key(delivery_id)
        while self.seen:
            oldest = next(iter(self.seen))
            if cur < self.seen[oldest].inserted_at + self.ttl_seconds:
                break
            self._remove(oldest)
        record = self.seen.get(key)
        if record is not None and cur >= record.inserted_at + self.ttl_seconds:
            self._remove(key)
            record = None
        if record is not None:
            if record.state in {"received", "webhook_running"} or record.reply == "inflight":
                self._log("delivery_inflight", key, record)
                return "inflight"
            return "done"
        if self.max_entries <= 0:
            return "new"
        if len(self.seen) >= self.max_entries:
            evictable = next(
                (
                    k
                    for k, r in self.seen.items()
                    if r.state in {"done", "plugin_received"} or r.reply in {"sent", "held"}
                ),
                None,
            )
            if evictable is None:
                self._log("delivery_cache_full", key, _DeliveryRecord(cur, activity_type))
                return "busy"
            self._remove(evictable)
        record = _DeliveryRecord(cur, activity_type)
        self.seen[key] = record
        self._log("delivery_claim", key, record)
        return "new"

    def is_duplicate(self, delivery_id: str, *, now: float | None = None) -> bool:
        claimed = self.claim(delivery_id, now=now)
        if claimed == "new":
            record = self.record(delivery_id)
            if record is not None:
                # The plugin has no completion callback. Its accepted keys are
                # evictable, while forget still releases pre-dispatch failures.
                record.state = "plugin_received"
        return claimed != "new"

    def complete(self, delivery_id: str, record: _DeliveryRecord, reason: str = "done") -> None:
        if self.record(delivery_id) is record:
            record.state = "done"
            record.reply = "held"
            record.hold_reason = reason
            self._release_result(record)
            ambiguous = reason == "reply_unconfirmed"
            self._log(
                "delivery_reply_ambiguous" if ambiguous else "delivery_webhook_once",
                self._key(delivery_id),
                record,
                reason,
                warning=ambiguous,
            )

    def release_if_received(self, delivery_id: str, record: _DeliveryRecord) -> None:
        key = self._key(delivery_id)
        if self.seen.get(key) is record and record.state in {"received", "plugin_received"}:
            self._remove(key)
            self._log("delivery_released", key, record, "before_webhook", warning=True)

    def forget(self, delivery_id: str) -> None:
        record = self.record(delivery_id)
        if record is not None:
            self.release_if_received(delivery_id, record)

    def enter_webhook(self, delivery_id: str, record: _DeliveryRecord) -> bool:
        if self.record(delivery_id) is not record or record.state != "received":
            return False
        record.state = "webhook_running"
        self._log("delivery_webhook_once", self._key(delivery_id), record)
        return True

    def store_result(
        self, delivery_id: str, record: _DeliveryRecord, result: dict[str, Any]
    ) -> None:
        if self.record(delivery_id) is not record or record.state != "webhook_running":
            return
        record.state = "webhook_done"
        record.reply = "ready"
        # Stop encoding as soon as the bounded payload exceeds its allowance.
        parts: list[bytes] = []
        size = 0
        try:
            for part in json.JSONEncoder(ensure_ascii=True).iterencode(result):
                encoded = part.encode("utf-8")
                size += len(encoded)
                if size > REPLY_PAYLOAD_MAX_BYTES:
                    raise ValueError("payload cap")
                parts.append(encoded)
            stored = json.loads(b"".join(parts))
        except (TypeError, ValueError, OverflowError, RecursionError):
            self._log(
                "delivery_payload_shed",
                self._key(delivery_id),
                record,
                "payload_unavailable",
                warning=True,
            )
            return
        for key, older in self.seen.items():
            if self.result_bytes + size <= REPLY_PAYLOAD_TOTAL_MAX_BYTES:
                break
            if older.result is not None and older.reply != "inflight":
                self._release_result(older)
                older.hold_reason = "reply_unconfirmed"
                if older.reply == "ready":
                    older.reply = "held"
                self._log("delivery_payload_shed", key, older, "byte_cap", warning=True)
        if self.result_bytes + size > REPLY_PAYLOAD_TOTAL_MAX_BYTES:
            # In-flight replies need their bodies if the send is definitely not accepted.
            # Leave this result unavailable, as for an oversized payload.
            self._log(
                "delivery_payload_shed", self._key(delivery_id), record, "byte_cap", warning=True
            )
            return
        record.result = stored
        record.result_bytes = size
        self.result_bytes += size
        self._log("delivery_webhook_once", self._key(delivery_id), record, "result_ready")

    def begin_reply(self, delivery_id: str, record: _DeliveryRecord) -> bool:
        if self.record(delivery_id) is not record or record.reply != "ready":
            return False
        record.reply = "inflight"
        record.attempts += 1
        self._log("delivery_reply_retry", self._key(delivery_id), record, "begin")
        return True

    def finish_reply(
        self, delivery_id: str, record: _DeliveryRecord, outcome: str, evidence: str = ""
    ) -> str:
        if self.record(delivery_id) is not record or record.reply != "inflight":
            return "reply_unconfirmed"
        if outcome == "sent":
            record.reply = "sent"
            status, event = "replied", "delivery_reply_retry"
        elif outcome == "not_sent" and record.attempts < REPLY_ATTEMPT_CAP:
            if record.result is not None:
                record.reply = "ready"
                self._log("delivery_reply_retry", self._key(delivery_id), record, evidence)
                return "reply_failed"
            record.reply = "held"
            status, event = "reply_unconfirmed", "delivery_reply_ambiguous"
        elif outcome == "rejected" or (
            outcome == "not_sent" and record.attempts >= REPLY_ATTEMPT_CAP
        ):
            record.reply = "held"
            status, event = "reply_rejected", "delivery_reply_rejected"
        else:
            record.reply = "held"
            status, event = "reply_unconfirmed", "delivery_reply_ambiguous"
        record.hold_reason = status if record.reply == "held" else ""
        self._release_result(record)
        self._log(
            event,
            self._key(delivery_id),
            record,
            evidence or status,
            warning=record.reply == "held",
        )
        return status


def _activity_delivery_id(
    activity: dict[str, Any], *, validated_path: str = "", tenant_id: str = ""
) -> str | None:
    """Compose the dedupe key from an inbound activity.

    Returns ``None`` when either id is missing or is not a string — some
    channel-control activities (``conversationUpdate``, ``typing``) legitimately
    lack ``id``. ``None`` means only "not dedupable"; it carries no delivery
    policy, because the two runtimes now differ on what to do about it (#105) —
    see the call sites in :func:`make_app` and the plugin adapter route.

    #103/L7: a plain ``f"{conv}:{activity_id}"`` join is ambiguous because
    Teams conversation ids contain literal ``:`` — ``("19:abc", "123")`` and
    ``("19", "abc:123")`` would both render ``"19:abc:123"`` and collide,
    letting one delivery suppress an unrelated one. Length-prefixing ``conv``
    (``f"{len(conv)}:{conv}:{activity_id}"``) makes the boundary unambiguous:
    the reader knows exactly how many chars ``conv`` occupies, so no two
    distinct pairs can produce the same key.
    """
    conv = (
        (activity.get("conversation") or {}).get("id")
        if isinstance(activity.get("conversation"), dict)
        else None
    )
    activity_id = activity.get("id")
    if not isinstance(conv, str) or not conv:
        return None
    if not isinstance(activity_id, str) or not activity_id:
        return None
    sender = _canonical_activity_user(activity)
    recipient = activity.get("recipient")
    recipient_id = ""
    if isinstance(recipient, dict) and isinstance(recipient.get("id"), str):
        recipient_id = recipient["id"]
    activity_type = str(activity.get("type") or "")
    parts = (tenant_id, validated_path, sender, recipient_id, conv, activity_id, activity_type)
    return "|".join(f"{len(part)}:{part}" for part in parts)


def _is_trusted_service_url(url: str, suffixes: tuple[str, ...]) -> bool:
    """Slice 19j / #100-M2: True iff ``url`` is https and its hostname is on the
    allowlist.

    Each allowlist entry is matched by SHAPE. A leading-dot entry
    (``.botframework.com``) is a case-insensitive subdomain-SUFFIX match and must
    name a non-registrable Microsoft zone. A bare entry
    (``smba.trafficmanager.net``) is an EXACT hostname match, used to pin a single
    Microsoft host inside an otherwise customer-registrable zone
    (``trafficmanager.net``): suffix-matching a registrable zone would let any
    tenant register ``<label>.trafficmanager.net`` and receive our outbound bearer
    (#100-M2), so registrable zones are pinned exactly, never by suffix.

    Empty or missing URL → False (caller dispatches the 4xx). Empty ``suffixes``
    is a config bug; caller checks for it separately so the failure mode is
    explicit ("refusing to ship outbound" rather than "silently accepted").
    """
    if not url or not suffixes:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        # Malformed URL (bad IPv6 / port) → fail closed; never ship the bearer.
        return False
    if parsed.scheme != "https":
        return False
    # Strip a trailing dot: "smba.trafficmanager.net." is the same host to DNS but
    # would miss an exact-host pin (#106 review).
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return False
    for entry in suffixes:
        if not entry:
            continue
        e = entry.lower()
        if e.startswith("."):
            if hostname.endswith(e):
                return True
        elif hostname == e:
            return True
    return False


async def _fetch_aad_v2_keys(client: Any, *, tenant_id: str) -> dict[str, Any]:
    """Fetch the AAD v2.0 tenant JWKS via OpenID discovery.

    Returns ``{kid: PyJWK}``. Pure function — caching is handled by the
    caller so tests can substitute a fixed JWKS without touching the
    cache structure.

    Slice 19f: replaced the pre-19f BF discovery URL after a real
    A365 / MCP Platform inbound token was captured (round-3
    walkthrough, 2026-05-05) and shown to be AAD-v2-issued, not
    BF-issued.
    """
    if _jwt is None:
        raise BridgeConfigError("pyjwt not installed; run `uv sync --extra bridge`")
    config_url = AAD_V2_OPENID_CONFIG_URL_TEMPLATE.format(tenant_id=tenant_id)
    config_resp = await client.get(config_url, timeout=10.0)
    config_resp.raise_for_status()
    jwks_uri = config_resp.json()["jwks_uri"]
    jwks_resp = await client.get(jwks_uri, timeout=10.0)
    jwks_resp.raise_for_status()
    keys: dict[str, Any] = {}
    for jwk in jwks_resp.json().get("keys", []):
        kid = jwk.get("kid")
        if not kid:
            continue
        keys[kid] = _jwt.PyJWK(jwk)
    return keys


async def _ensure_jwks_loaded(
    client: Any,
    cache: _JwksCache,
    *,
    tenant_id: str,
    now: float | None = None,
) -> dict[str, Any]:
    import time as _time

    cur = now if now is not None else _time.time()
    return await _refresh_jwks(
        cache,
        lambda: _fetch_aad_v2_keys(client, tenant_id=tenant_id),
        now=cur,
    )


class JwtValidationError(RuntimeError):
    pass


async def validate_inbound_jwt(
    *,
    token: str,
    tenant_id: str,
    expected_app_id: str,
    azp_allowlist: tuple[str, ...] = DEFAULT_INBOUND_AZP_ALLOWLIST,
    client: Any,
    cache: _JwksCache,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate an A365 / MCP-Platform inbound JWT and return its claims.

    Slice 19f rewrite. The A365 platform issues AAD-v2 tokens directly
    to the bot endpoint:

    - ``iss`` = ``https://login.microsoftonline.com/<tenant_id>/v2.0``
    - ``aud`` = the bot's blueprint Entra app id
    - ``azp`` = the calling Microsoft service principal (e.g.
      ``5a807f24-…`` for the Messaging Bot API)
    - ``ver`` = ``2.0``

    The pre-19f validator's ``serviceUrl`` claim check is gone — A365
    tokens don't carry that claim (it's BF-specific). In its place we
    validate ``azp`` against an allowlist so a stray AAD-v2 token from
    any other Microsoft service (or a different tenant SP that happens
    to be granted our scope) cannot impersonate the platform.

    Raises :class:`JwtValidationError` on any failure with a short reason.
    Caller dispatches HTTP 401/403 from there.
    """
    if _jwt is None:
        raise BridgeConfigError("pyjwt not installed; run `uv sync --extra bridge`")
    _validate_jwt_shape(token)
    import time as _time

    cur = now if now is not None else _time.time()
    keys = await _ensure_jwks_loaded(client, cache, tenant_id=tenant_id, now=cur)
    try:
        unverified_header = _jwt.get_unverified_header(token)
    except _jwt.PyJWTError as e:
        raise JwtValidationError(f"unverified header parse failed: {e}") from e
    kid = unverified_header.get("kid")
    if not kid:
        raise JwtValidationError(f"signing key (kid={kid!r}) not in JWKS")
    if kid not in keys:
        keys = await _refresh_jwks(
            cache,
            lambda: _fetch_aad_v2_keys(client, tenant_id=tenant_id),
            now=cur,
            force=True,
            unknown_kid=kid,
        )
    if kid not in keys:
        raise JwtValidationError(f"signing key (kid={kid!r}) not in JWKS")
    expected_issuer = AAD_V2_ISSUER_TEMPLATE.format(tenant_id=tenant_id)
    try:
        claims = _jwt.decode(
            token,
            key=keys[kid].key,
            algorithms=["RS256"],
            audience=expected_app_id,
            issuer=expected_issuer,
            leeway=300,
            options={"require": ["exp", "nbf"]},
        )
    except _jwt.PyJWTError as e:
        raise JwtValidationError(f"signature/aud/iss check failed: {e}") from e
    azp = claims.get("azp")
    if not azp_allowlist:
        raise JwtValidationError(
            "azp allowlist is empty — refusing to accept any inbound token. "
            "This is a config bug; populate inbound_azp_allowlist."
        )
    if azp not in azp_allowlist:
        raise JwtValidationError(f"azp {azp!r} not in allowlist {list(azp_allowlist)!r}")
    return claims


# ---------------------------------------------------------------------------
# Path B inbound auth — classic Bot Framework S2S tokens (#34, slice 20-pre)
# ---------------------------------------------------------------------------
#
# Microsoft's Bot Connector signs activities with classic BF S2S tokens. The
# validation rules are fixed and documented at
# https://learn.microsoft.com/en-us/azure/bot-service/rest-api/bot-framework-rest-connector-authentication
# (Connector-to-Bot section):
#
#   - iss = https://api.botframework.com  (pinned; not tenant-scoped)
#   - aud = bot's MSA App ID              (the blueprint app id for us)
#   - alg = RS256
#   - serviceUrl claim must match the activity's serviceUrl field
#   - JWKS via the BF OpenID Connect discovery URL below (static; cache 24h)
#
# Differences from the A365 path (slice 19f):
#   - issuer is BF's static `api.botframework.com`, not the AAD-v2 tenant URL
#   - JWKS lives at a different discovery URL (login.botframework.com)
#   - no `azp` check — issuer pin already proves Microsoft signed it; classic
#     BF tokens don't carry a meaningful `azp` for connector→bot direction
#   - `serviceUrl` claim match IS required (A365 tokens don't carry that
#     claim — slice 19f explicitly removed it on the A365 path).
#
# Phase 2 walk 2026-05-14 against Hermes-A365#28 confirmed Path B inbound
# fails A365-shape validation deterministically — Direct Line probe returns
# `BotError / Failed to send activity / 403` from BF service after our gateway
# rejects every token. This validator is the fix.
BF_OPENID_CONFIG_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
BF_ISSUER = "https://api.botframework.com"


@dataclass(frozen=True)
class _BfSigningKey:
    jwk: Any
    endorsements: list[str]


async def _fetch_bf_jwks_keys(client: Any) -> dict[str, _BfSigningKey]:
    """Fetch the Bot Framework Connector JWKS via OpenID discovery.

    Returns each signing key with its normalized channel endorsements.

    Unlike the A365 path, the BF discovery URL is static (not
    tenant-scoped) and the issuer is hard-coded
    (``https://api.botframework.com``). Microsoft documents this as
    safe to hardcode.
    """
    if _jwt is None:
        raise BridgeConfigError("pyjwt not installed; run `uv sync --extra bridge`")
    config_resp = await client.get(BF_OPENID_CONFIG_URL, timeout=10.0)
    config_resp.raise_for_status()
    jwks_uri = config_resp.json()["jwks_uri"]
    jwks_resp = await client.get(jwks_uri, timeout=10.0)
    jwks_resp.raise_for_status()
    keys: dict[str, _BfSigningKey] = {}
    for jwk in jwks_resp.json().get("keys", []):
        kid = jwk.get("kid")
        if not kid:
            continue
        raw_endorsements = jwk.get("endorsements")
        endorsements = (
            [entry.strip().casefold() for entry in raw_endorsements if isinstance(entry, str)]
            if isinstance(raw_endorsements, list)
            else []
        )
        keys[kid] = _BfSigningKey(_jwt.PyJWK(jwk), endorsements)
    return keys


async def _ensure_bf_jwks_loaded(
    client: Any,
    cache: _JwksCache,
    *,
    now: float | None = None,
) -> dict[str, _BfSigningKey]:
    """Mirror of ``_ensure_jwks_loaded`` for the BF JWKS. Separate cache
    instance because BF and AAD-v2 have different issuers + tenants and
    we don't want to merge two key sources behind one ``kid``-keyed
    dict (a kid collision across issuers is improbable but the kind of
    failure shape we'd rather not have).
    """
    import time as _time

    cur = now if now is not None else _time.time()
    return await _refresh_jwks(cache, lambda: _fetch_bf_jwks_keys(client), now=cur)


def peek_unverified_iss(token: str) -> str | None:
    """Read the JWT's ``iss`` claim without verifying the signature.

    Used by the route dispatcher to pick A365 vs BF validator without
    paying for two full JWKS fetches. Returns ``None`` for any
    parse failure (caller falls through to the A365 path, which will
    do a real signature check and reject malformed tokens itself —
    this peek is a routing hint, not a security gate).
    """
    if _jwt is None:
        return None
    try:
        claims = _jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_aud": False,
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iss": False,
            },
        )
    except Exception:
        # Any decode failure → no signal; caller falls through to A365 path.
        return None
    iss = claims.get("iss")
    if isinstance(iss, str):
        return iss
    return None


async def validate_inbound_jwt_bf(
    *,
    token: str,
    expected_app_id: str,
    expected_service_url: str,
    channel_id: str | None,
    client: Any,
    cache: _JwksCache,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate a classic Bot Framework Connector-to-Bot S2S token.

    Path B inbound (#34, slice 20-pre). Mirrors the shape of
    :func:`validate_inbound_jwt` (slice 19f) but against the BF
    issuer + BF JWKS + a `serviceUrl` claim match instead of an
    `azp` allowlist.

    Raises :class:`JwtValidationError` on any failure with a short
    reason. Caller dispatches HTTP 401/403 from there.
    """
    if _jwt is None:
        raise BridgeConfigError("pyjwt not installed; run `uv sync --extra bridge`")
    _validate_jwt_shape(token)
    import time as _time

    cur = now if now is not None else _time.time()
    keys = await _ensure_bf_jwks_loaded(client, cache, now=cur)
    try:
        unverified_header = _jwt.get_unverified_header(token)
    except _jwt.PyJWTError as e:
        raise JwtValidationError(f"unverified header parse failed: {e}") from e
    kid = unverified_header.get("kid")
    if not kid:
        raise JwtValidationError(f"signing key (kid={kid!r}) not in BF JWKS")
    if kid not in keys:
        keys = await _refresh_jwks(
            cache,
            lambda: _fetch_bf_jwks_keys(client),
            now=cur,
            force=True,
            unknown_kid=kid,
        )
    if kid not in keys:
        raise JwtValidationError(f"signing key (kid={kid!r}) not in BF JWKS")
    signing_key = keys[kid]
    try:
        claims = _jwt.decode(
            token,
            key=signing_key.jwk.key,
            algorithms=["RS256"],
            audience=expected_app_id,
            issuer=BF_ISSUER,
            leeway=300,
            options={"require": ["exp", "nbf"]},
        )
    except _jwt.PyJWTError as e:
        raise JwtValidationError(f"BF signature/aud/iss check failed: {e}") from e
    # Microsoft's BF docs (requirement 7 at
    # /azure/bot-service/rest-api/bot-framework-rest-connector-authentication)
    # say "the token contains a 'serviceUrl' claim with value that
    # matches the `serviceUrl` property at the root of the Activity
    # object", and the bot must 403 on mismatch. **Reality differs:**
    # the 2026-05-15 Phase 2 walk (#34) found that real
    # Connector→Bot tokens issued by Microsoft's BF service for
    # Direct Line traffic to a SingleTenant Bot Service registration
    # don't carry the `serviceUrl` claim at all — only `aud`, `iss`,
    # `exp`, `nbf`, signing-key-id, with no `serviceUrl` field.
    #
    # The defensible posture is: validate the claim IF it's present
    # (defend against forged-routing attacks where the claim *is*
    # set but doesn't match), but don't reject on absence (which
    # would block every real BF Connector inbound). The issuer pin
    # (`api.botframework.com`) + signature check already prove the
    # token came from Microsoft's BF service; if Microsoft tightens
    # the protocol later to require the claim, this validator picks
    # up the stricter shape automatically.
    token_service_url = claims.get("serviceUrl")
    if (
        isinstance(token_service_url, str)
        and token_service_url
        and token_service_url != expected_service_url
    ):
        raise JwtValidationError(
            f"BF token serviceUrl {token_service_url!r} does not match "
            f"activity serviceUrl {expected_service_url!r}"
        )
    # The verified signing key must endorse the activity's channelId.
    channel = channel_id.strip().casefold() if isinstance(channel_id, str) else ""
    if not channel or channel not in signing_key.endorsements:
        raise JwtValidationError("signing key not endorsed for channel")
    _debug_jwt_validated(cache, kid=kid)
    return claims


# ---------------------------------------------------------------------------
# Outbound auth — three-stage agentic-user-FIC chain
# ---------------------------------------------------------------------------
#
# Why we do this instead of standard `client_credentials` to api.botframework.com:
# the GA Microsoft "Agentic application" policy class (which A365 blueprint
# Entra apps land in) returns ``AADSTS82001`` for app-only tokens against any
# messaging-related resource. The canonical flow used by the
# `microsoft-agents-authentication-msal` SDK is a custom `user_fic` chain
# documented at
# https://learn.microsoft.com/en-us/entra/agent-id/agent-user-oauth-flow.
#
# Flow:
#   T1: blueprint impersonates the agent identity instance via FMI
#       (``client_credentials`` + ``fmi_path=<agent-app-instance-id>``);
#       audience ``api://AzureADTokenExchange``.
#   T2: agent identity uses T1 as its own client_assertion to mint another
#       FMI token (used as the federated-identity-credential in step 3).
#   Final: agent identity mints a user-context token at the messaging
#       resource via ``grant_type=user_fic``, with T1 as client_assertion,
#       T2 as user_federated_identity_credential, and ``user_id`` = the
#       opaque ``recipient.agentic_user_id`` from the inbound activity.
#
# Cache structure: T1/T2 are shared across users (keyed by
# ``(tenant_id, agent_app_instance_id)``); the final user-context token is
# per-user (keyed by ``(agentic_user_id, scope)``).


@dataclass
class _FmiCache:
    """Cache for the (T1, T2) pair, shared across users for one agent."""

    by_key: dict[tuple[str, str], tuple[str, str, float]] = field(default_factory=dict)
    """``{(tenant_id, agent_app_instance_id): (t1, t2, expires_at)}``"""


@dataclass
class _UserTokenCache:
    """Cache for the final per-user access token at the messaging resource."""

    by_key: dict[tuple[str, str, str, str], tuple[str, float]] = field(default_factory=dict)
    """``{(tenant_id, agent_app_instance_id, agentic_user_id, scope): (token, exp)}``

    #100-M1: keyed on the FULL identity tuple (matching ``_FmiCache``), not just
    ``(agentic_user_id, scope)`` — a narrower key would hand one caller a bearer
    minted under another agent identity if the two ever differed.
    """


@dataclass
class _BfTokenCache:
    """Cache for the Path B (classic Bot Framework S2S) outbound token (#33).

    Path B uses a simpler ``client_credentials`` flow than Path A's
    user-FIC chain — bot identity is shared across every conversation,
    so the cache key is just ``(tenant_id, scope)`` with no per-user
    dimension. Microsoft's BF Connector accepts the same bearer for
    every conversation the bot is registered for, so this cache is
    typically a single entry per process.
    """

    by_key: dict[tuple[str, str], tuple[str, float]] = field(default_factory=dict)
    """``{(tenant_id, scope): (access_token, expires_at)}``"""


def _agentic_ids_from_activity(activity: dict[str, Any]) -> tuple[str, str, str]:
    """Pull (tenant_id, agent_app_instance_id, agentic_user_id) from inbound.

    Microsoft's `microsoft-agents-activity` package treats these as
    fields on `recipient`; tenant_id can also live on `conversation`.
    Raise if any is missing — the bridge cannot mint an outbound token
    without all three.
    """
    recipient = activity.get("recipient") or {}
    conversation = activity.get("conversation") or {}
    # #100-M1 — coerce to str: agentic ids are attacker-influenced body fields,
    # and a non-str value would collide in the token cache key (bool True == int 1
    # and hash(True) == hash(1) in Python), cross-handing a cached bearer. str()
    # keeps distinct values distinct.
    tenant_id = str(recipient.get("tenantId") or conversation.get("tenantId") or "")
    agent_app_instance_id = str(recipient.get("agenticAppId") or "")
    agentic_user_id = str(recipient.get("agenticUserId") or "")
    missing = [
        name
        for name, val in (
            ("recipient.tenantId or conversation.tenantId", tenant_id),
            ("recipient.agenticAppId", agent_app_instance_id),
            ("recipient.agenticUserId", agentic_user_id),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"inbound activity missing agentic identifiers: {missing}. "
            "This activity wasn't routed via A365 — outbound replies "
            "require the agentic recipient fields."
        )
    return tenant_id, agent_app_instance_id, agentic_user_id


async def _post_token_request(
    client: Any,
    *,
    tenant_id: str,
    body: dict[str, str],
    deadline: float | None = None,
) -> dict[str, Any]:
    """POST a form-encoded token request and return the parsed JSON."""
    from hermes_a365.outbound_retry import (
        OUTBOUND_HTTP_TIMEOUT_DEFAULT_SEC,
        can_start_outbound_attempt,
        outbound_attempt_timeout_sec,
    )

    if not can_start_outbound_attempt(deadline):
        raise RuntimeError("outbound ack budget exhausted before token request")
    resp = await client.post(
        TENANT_TOKEN_URL_TEMPLATE.format(tenant_id=tenant_id),
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=outbound_attempt_timeout_sec(
            deadline,
            attempt_cap_sec=OUTBOUND_HTTP_TIMEOUT_DEFAULT_SEC,
        ),
    )
    resp.raise_for_status()
    return resp.json()


async def acquire_t1_token(
    *,
    client: Any,
    tenant_id: str,
    blueprint_client_id: str,
    blueprint_client_secret: str,
    agent_app_instance_id: str,
    deadline: float | None = None,
) -> tuple[str, float]:
    """T1: blueprint impersonates the agent identity (FMI exchange)."""
    payload = await _post_token_request(
        client,
        tenant_id=tenant_id,
        deadline=deadline,
        body={
            "client_id": blueprint_client_id,
            "scope": FMI_TOKEN_SCOPE,
            "fmi_path": agent_app_instance_id,
            "grant_type": "client_credentials",
            "client_secret": blueprint_client_secret,
        },
    )
    return payload["access_token"], float(payload.get("expires_in", 3600))


async def acquire_t2_token(
    *,
    client: Any,
    tenant_id: str,
    agent_app_instance_id: str,
    t1: str,
    deadline: float | None = None,
) -> tuple[str, float]:
    """T2: agent identity asserts itself using T1 as client_assertion."""
    payload = await _post_token_request(
        client,
        tenant_id=tenant_id,
        deadline=deadline,
        body={
            "client_id": agent_app_instance_id,
            "scope": FMI_TOKEN_SCOPE,
            "grant_type": "client_credentials",
            "client_assertion_type": JWT_BEARER_ASSERTION_TYPE,
            "client_assertion": t1,
        },
    )
    return payload["access_token"], float(payload.get("expires_in", 3600))


async def acquire_user_fic_token(
    *,
    client: Any,
    tenant_id: str,
    agent_app_instance_id: str,
    t1: str,
    t2: str,
    agentic_user_id: str,
    scope: str = APX_PRODUCTION_SCOPE,
    deadline: float | None = None,
) -> tuple[str, float]:
    """Final stage: user-context token via ``grant_type=user_fic``."""
    payload = await _post_token_request(
        client,
        tenant_id=tenant_id,
        deadline=deadline,
        body={
            "client_id": agent_app_instance_id,
            "scope": scope,
            "grant_type": USER_FIC_GRANT,
            "client_assertion_type": JWT_BEARER_ASSERTION_TYPE,
            "client_assertion": t1,
            "user_federated_identity_credential": t2,
            "user_id": agentic_user_id,
        },
    )
    return payload["access_token"], float(payload.get("expires_in", 3600))


def _recipient_agentic_app_blueprint_id(activity: dict[str, Any]) -> str:
    """Return ``recipient.agenticAppBlueprintId`` when the body carries one.

    Teams serializes this on the recipient ``ChannelAccount``, next to
    ``agenticAppId``. Blank and missing values are absent. The string is
    a claim to check, never the identity the chain mints under.
    """
    recipient = activity.get("recipient")
    if not isinstance(recipient, dict):
        return ""
    raw = recipient.get("agenticAppBlueprintId")
    if raw is None:
        return ""
    return str(raw).strip()


def _configured_agent_identity_ids(cfg: BridgeConfig) -> frozenset[str]:
    """Case-folded operator allowlist. Does not include the blueprint id."""
    return frozenset(
        item.strip().lower()
        for item in cfg.agent_identity_ids
        if isinstance(item, str) and item.strip()
    )


async def acquire_outbound_token(
    *,
    client: Any,
    cfg: BridgeConfig,
    activity: dict[str, Any],
    fmi_cache: _FmiCache,
    user_cache: _UserTokenCache,
    scope: str = APX_PRODUCTION_SCOPE,
    now: float | None = None,
    deadline: float | None = None,
) -> str:
    """Return a bearer token for replying to ``activity`` at ``scope``.

    Runs the three-stage chain, cached two-tier (T1/T2 shared across
    users for the same agent; final per-user). Single-flight is
    deliberately not implemented yet — at scale, swap in an asyncio
    Lock keyed on the cache key.
    """
    import time as _time

    cur = now if now is not None else _time.time()
    tenant_id, agent_app_instance_id, agentic_user_id = _agentic_ids_from_activity(activity)

    # H1 (#100, #123 walk) — recipient.agenticAppId is an UNAUTHENTICATED body
    # field, yet it names the identity every FMI stage mints under (fmi_path,
    # T2/user_fic client_id). A blueprint-only deployment still has
    # agenticAppId == blueprint_client_id. Teams "Create instance" agents are
    # a separate Entra agentIdentity: agenticAppId is that instance's app id
    # and recipient.agenticAppBlueprintId names the blueprint (Graph
    # servicePrincipals(appId=<instance>) returns #microsoft.graph.agentIdentity
    # with agentIdentityBlueprintId = blueprint). Accept the configured
    # blueprint id or an operator allowlist entry (A365_AGENT_IDENTITY_IDS).
    # Anything else is misrouted or an impersonation attempt.
    #
    # The allowlist is config, never the body. A body agenticAppBlueprintId
    # that is present and differs from the configured blueprint is refused
    # even when agenticAppId itself is allowlisted — that field must not
    # widen who we mint as, and we never copy it into fmi_path / client_id.
    # (Entra's FIC grant backstops this server-side; this is fail-fast local
    # defense-in-depth.)
    configured_blueprint = cfg.blueprint_client_id.strip().lower()
    body_blueprint = _recipient_agentic_app_blueprint_id(activity)
    if body_blueprint and body_blueprint.lower() != configured_blueprint:
        raise RuntimeError(
            "inbound recipient.agenticAppBlueprintId does not match the "
            "configured blueprint app id; refusing to mint an outbound token "
            "for an instance of a different blueprint"
        )
    accepted_instance = agent_app_instance_id.strip().lower()
    if (
        accepted_instance != configured_blueprint
        and accepted_instance not in _configured_agent_identity_ids(cfg)
    ):
        raise RuntimeError(
            "inbound recipient.agenticAppId is not the configured blueprint "
            "app id and is not an allowlisted agent identity; refusing to "
            "mint an outbound token under a body-supplied agent identity "
            "(possible impersonation)"
        )
    # H1/tenant (#100, #106 review) — tenant_id is likewise a body field
    # (recipient.tenantId / conversation.tenantId), yet it selects the token
    # endpoint the FMI chain POSTs to. The inbound JWT iss is pinned to
    # cfg.tenant_id, so a body tenant that differs is misrouted or forged. Assert
    # it rather than minting against a body-named tenant. (H1's own "never
    # body-derived" contract, extended to the tenant axis.)
    if tenant_id.lower() != cfg.tenant_id.lower():
        raise RuntimeError(
            "inbound tenantId does not match the configured tenant; refusing to "
            "mint an outbound token against a body-supplied tenant"
        )

    # #107 (agenticUserId axis) — the THIRD body-supplied identity field,
    # recipient.agenticUserId, is not asserted client-side here, unlike agenticAppId
    # (H1) and tenantId (H1/tenant) above. No currently validated inbound claim is
    # documented as the agentic-user identity. In particular, `sub` and `oid` may be
    # present on an app-only token but identify the authenticated caller/service
    # principal, not recipient.agenticUserId. Equating either claim with the body user
    # would therefore reject valid traffic without establishing the intended binding.
    #
    # The final Entra user-FIC exchange is expected to enforce whether this agent
    # identity may act for the requested user. Unit tests characterize the body-to-
    # user_id mapping and verify that a token-endpoint rejection fails closed; they do
    # not prove the server-side policy. #107 remains open until #123 records live
    # positive and negative user-FIC probes. If Microsoft documents an inbound claim
    # that identifies the agentic user, bind recipient.agenticUserId to it here.
    #
    # Tier-2: per-user access token at the target scope. Key on the full identity
    # tuple (matching _FmiCache) — a (user, scope)-only key would collide across
    # agent identities (#100-M1).
    user_key = (tenant_id, agent_app_instance_id, agentic_user_id, scope)
    cached = user_cache.by_key.get(user_key)
    if cached and (cur + TOKEN_REFRESH_SKEW_SECONDS) < cached[1]:
        return cached[0]

    # Tier-1: shared T1/T2.
    fmi_key = (tenant_id, agent_app_instance_id)
    fmi_cached = fmi_cache.by_key.get(fmi_key)
    if fmi_cached and (cur + TOKEN_REFRESH_SKEW_SECONDS) < fmi_cached[2]:
        t1, t2, _ = fmi_cached
    else:
        t1, t1_ttl = await acquire_t1_token(
            client=client,
            tenant_id=tenant_id,
            blueprint_client_id=cfg.blueprint_client_id,
            blueprint_client_secret=cfg.blueprint_client_secret,
            agent_app_instance_id=agent_app_instance_id,
            deadline=deadline,
        )
        t2, t2_ttl = await acquire_t2_token(
            client=client,
            tenant_id=tenant_id,
            agent_app_instance_id=agent_app_instance_id,
            t1=t1,
            deadline=deadline,
        )
        fmi_cache.by_key[fmi_key] = (t1, t2, cur + min(t1_ttl, t2_ttl))

    final, final_ttl = await acquire_user_fic_token(
        client=client,
        tenant_id=tenant_id,
        agent_app_instance_id=agent_app_instance_id,
        t1=t1,
        t2=t2,
        agentic_user_id=agentic_user_id,
        scope=scope,
        deadline=deadline,
    )
    user_cache.by_key[user_key] = (final, cur + final_ttl)
    return final


# ---------------------------------------------------------------------------
# Path B outbound — classic Bot Framework S2S `client_credentials` (#33)
# ---------------------------------------------------------------------------


async def acquire_bf_s2s_token(
    *,
    client: Any,
    tenant_id: str,
    blueprint_client_id: str,
    blueprint_client_secret: str,
    bf_cache: _BfTokenCache,
    scope: str = BF_S2S_SCOPE,
    now: float | None = None,
    deadline: float | None = None,
) -> str:
    """Mint a classic Bot Framework S2S bearer for Path B outbound.

    Standard ``client_credentials`` against the bot's tenant token
    endpoint (SingleTenant bot resources). Cached per
    ``(tenant_id, scope)``; refresh inside
    ``TOKEN_REFRESH_SKEW_SECONDS`` of expiry. No per-user dimension —
    Path B uses the bot's own identity for every conversation, so one
    cached entry serves the whole gateway process.

    ⚠️ **AADSTS82001 caveat (#33 walk, 2026-05-15).** If the Entra
    app you pass as ``blueprint_client_id`` is classified as an
    Agentic application by Microsoft's policy class (every blueprint
    app registered via Path A's ``setup blueprint`` flow falls into
    this category), Microsoft refuses to issue app-only tokens for
    any BF-family resource — `AADSTS82001: Agentic application is
    not permitted to request app-only tokens`. The token mint fails
    with HTTP 400. **Workaround**: register a SEPARATE non-agentic
    Entra app and pass that app's client id + secret here
    (``A365_BF_APP_ID`` / ``A365_BF_CLIENT_SECRET``). Outbound mint
    uses ``client_credentials`` against the tenant v2 token endpoint
    with scope ``https://api.botframework.com/.default``; no
    ``Bot.Connector`` application-permission admin consent is required
    for that mint. See ``references/live-tenant-test.md`` §11.2.5.

    Phase 2 walk 2026-05-15 (#33) confirmed the BF S2S mint argv is
    correct end-to-end against Microsoft's token endpoint — it just
    fails the Entra-side policy check on agentic apps.
    """
    import time as _time

    cur = now if now is not None else _time.time()
    cache_key = (tenant_id, scope)
    cached = bf_cache.by_key.get(cache_key)
    eligibility_at = cur
    if cached and (cur + TOKEN_REFRESH_SKEW_SECONDS) < cached[1]:
        return cached[0]
    previous_expiry = None if cached is None else cached[1]

    # Use the lower-level post + parse explicitly so we can detect
    # AADSTS82001 and re-raise with a clear pointer for operators.
    if _httpx is None:
        raise BridgeConfigError("httpx not installed; run `uv sync --extra bridge`")
    from hermes_a365.outbound_retry import (
        OUTBOUND_HTTP_TIMEOUT_DEFAULT_SEC,
        can_start_outbound_attempt,
        outbound_attempt_timeout_sec,
    )

    if not can_start_outbound_attempt(deadline):
        raise RuntimeError("outbound ack budget exhausted before BF S2S token request")
    resp = await client.post(
        TENANT_TOKEN_URL_TEMPLATE.format(tenant_id=tenant_id),
        data={
            "client_id": blueprint_client_id,
            "scope": scope,
            "grant_type": "client_credentials",
            "client_secret": blueprint_client_secret,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=outbound_attempt_timeout_sec(
            deadline,
            attempt_cap_sec=OUTBOUND_HTTP_TIMEOUT_DEFAULT_SEC,
        ),
    )
    if resp.status_code >= 400:
        # Try to surface AADSTS82001 specifically — it has a fix that
        # 'just a 400' doesn't.
        try:
            body = resp.json()
            aadsts = body.get("error_codes") or []
            desc = body.get("error_description") or ""
        except Exception:
            body = None
            aadsts = []
            desc = ""
        if 82001 in aadsts:
            raise TokenAcquisitionError(
                "AADSTS82001",
                f"BF S2S mint failed: app {blueprint_client_id!r} "
                "is classified as an Agentic application by Microsoft's "
                "policy and cannot mint app-only tokens for BF resources. "
                "Path B outbound needs a SEPARATE non-agentic Entra app — "
                "register one per #36 and set `A365_BF_APP_ID` + "
                "`A365_BF_CLIENT_SECRET` in your operator .env. "
                f"Microsoft response: {desc!r}",
            )
        resp.raise_for_status()
    payload = resp.json()
    token = payload["access_token"]
    ttl = float(payload.get("expires_in", 3600))
    replacement_expiry = cur + ttl
    bf_cache.by_key[cache_key] = (token, replacement_expiry)
    _debug_token_cache_fill(
        cache_kind="bf_s2s",
        key_material=f"{tenant_id}\x1e{scope}",
        previous_expiry=previous_expiry,
        eligibility_at=eligibility_at,
        replacement_expiry=replacement_expiry,
    )
    return token


def _inbound_path_tag(
    activity: dict[str, Any],
    *,
    trusted_bf_suffixes: tuple[str, ...] = (
        ".botframework.com",
        ".trafficmanager.net",
    ),
) -> str:
    """Classify an inbound activity as ``"A"``, ``"B"``, or ``"unknown"``.

    Path A: recipient carries both ``agenticAppId`` and ``agenticUserId``
    (Microsoft A365 agentic-user routing signal) + a tenantId is
    derivable. Anything that ``_agentic_ids_from_activity`` would accept.

    Path B: agentic ids absent AND ``serviceUrl`` host suffix matches a
    classic Bot Framework destination (``.botframework.com`` or
    ``.trafficmanager.net`` — the Direct Line, Test in Web Chat, and
    Teams channel serviceUrl shapes Microsoft uses today).

    ``"unknown"``: the safe fallback. Callers raise rather than guess.
    """
    recipient = activity.get("recipient") or {}
    conversation = activity.get("conversation") or {}
    has_agentic = bool(
        (recipient.get("tenantId") or conversation.get("tenantId"))
        and recipient.get("agenticAppId")
        and recipient.get("agenticUserId")
    )
    if has_agentic:
        return "A"
    service_url = activity.get("serviceUrl") or ""
    if isinstance(service_url, str) and service_url:
        parsed = urlparse(service_url)
        host = (parsed.hostname or "").lower()
        for suffix in trusted_bf_suffixes:
            if host.endswith(suffix.lower()):
                return "B"
    return "unknown"


async def acquire_reply_token(
    *,
    client: Any,
    cfg: BridgeConfig,
    activity: dict[str, Any],
    fmi_cache: _FmiCache,
    user_cache: _UserTokenCache,
    bf_cache: _BfTokenCache,
    scope_a: str = APX_PRODUCTION_SCOPE,
    scope_b: str = BF_S2S_SCOPE,
    now: float | None = None,
    validated_path: str | None,
    deadline: float | None = None,
) -> tuple[str, str]:
    """Dispatch outbound token mint by inbound path.

    Returns ``(bearer_token, path_tag)`` where ``path_tag`` is ``"A"``
    or ``"B"``. ``"unknown"`` raises — callers must not POST a reply
    with the wrong audience or BF will silently drop it.

    Path A → ``acquire_outbound_token`` (three-stage user-FIC chain
    against the Messaging Bot API SP).
    Path B → ``acquire_bf_s2s_token`` (``client_credentials`` against
    the Bot Connector resource).

    This is the single dispatch site for outbound token minting. All
    five caller surfaces — ``send_reply`` (serve mode),
    ``Agent365Adapter.send`` cached-inbound branch,
    ``_send_proactive``, ``_send_stream_start`` /
    ``_post_activity`` / ``edit_message`` — funnel through here so
    Path A vs Path B is decided in exactly one place.
    """
    # L4 (#100) — bind the mint path to the JWT-VALIDATED path; never re-derive it
    # from the (unauthenticated) activity body. ``validated_path`` is REQUIRED
    # (fail-closed): a caller states the validated path ("A"/"B") or explicitly
    # opts into body-derived routing with None / "DECOUPLED" (a legacy/lifecycle
    # ref with no validated context). Requiring it surfaces an un-plumbed mint site
    # as a TypeError at the call boundary instead of silently trusting the body —
    # the gap the #106 red-team caught. A BF-validated (Path B) inbound carrying
    # injected agentic ids can thus never be minted via the Path A user-FIC chain.
    path_tag = validated_path if validated_path in ("A", "B") else _inbound_path_tag(activity)
    if path_tag == "A":
        token = await acquire_outbound_token(
            client=client,
            cfg=cfg,
            activity=activity,
            fmi_cache=fmi_cache,
            user_cache=user_cache,
            scope=scope_a,
            now=now,
            deadline=deadline,
        )
        return token, "A"
    if path_tag == "B":
        # #36: use the separate non-agentic identity when set,
        # else fall back to the (agentic) blueprint creds — which
        # then fail AADSTS82001 with an operator-actionable error
        # pointing at #36's identity-registration walk.
        if cfg.bf_app_id and cfg.bf_client_secret:
            bf_client_id = cfg.bf_app_id
            bf_secret = cfg.bf_client_secret
        else:
            bf_client_id = cfg.blueprint_client_id
            bf_secret = cfg.blueprint_client_secret
        token = await acquire_bf_s2s_token(
            client=client,
            tenant_id=cfg.tenant_id,
            blueprint_client_id=bf_client_id,
            blueprint_client_secret=bf_secret,
            bf_cache=bf_cache,
            scope=scope_b,
            now=now,
            deadline=deadline,
        )
        return token, "B"
    raise RuntimeError(
        "cannot classify inbound activity as Path A or Path B: "
        f"recipient={activity.get('recipient')!r} "
        f"serviceUrl={activity.get('serviceUrl')!r}. "
        "Path A requires recipient.agenticAppId + recipient.agenticUserId; "
        "Path B requires a classic-BF serviceUrl host suffix "
        "(.botframework.com or .trafficmanager.net)."
    )


# ---------------------------------------------------------------------------
# TokenFactory — slice 19w-b (#18)
# ---------------------------------------------------------------------------


class TokenFactory:
    """Mint OUTBOUND TOOL tokens (Graph / another app) a per-invoke-name
    handler needs — distinct from the reply/serviceUrl token
    ``acquire_reply_token`` mints.

    ``for_graph`` binds Path A vs Path B to the JWT-validated ``validated_path``
    (fail-closed when it is not ``A``/``B``). In v0.8.0 no shipped invoke handler
    needs a tool token
    (``task/fetch`` is a pure card echo), so this is the landed *foundation
    seam* that v0.8.1 tool-backed names (``signin/tokenExchange``,
    ``fileConsent/invoke``, a Graph-backed ``search``) plug into without
    re-plumbing. ``for_graph`` is implemented — Graph is the one resource that
    works on both paths (it is exempt from the AADSTS82001 app-only limit);
    ``for_app`` and ``for_workiq`` are hooks their consuming slices implement.
    """

    def __init__(
        self,
        *,
        client: Any,
        cfg: BridgeConfig,
        fmi_cache: _FmiCache,
        user_cache: _UserTokenCache,
        bf_cache: _BfTokenCache,
    ) -> None:
        self._client = client
        self._cfg = cfg
        self._fmi_cache = fmi_cache
        self._user_cache = user_cache
        self._bf_cache = bf_cache

    async def for_graph(
        self,
        activity: dict[str, Any],
        *,
        validated_path: str | None,
        now: float | None = None,
    ) -> str:
        """Mint a Microsoft Graph bearer for the inbound activity's identity.

        Path A → the three-stage user-FIC chain (delegated, user-context) at
        the Graph scope. Path B → an app-only ``client_credentials`` token
        (Graph is exempt from AADSTS82001, so the Path B identity mints it
        directly). Raises when ``validated_path`` is missing or not ``A``/``B``
        rather than inferring from the activity body.
        """
        path_tag = validated_path if validated_path in ("A", "B") else "unknown"
        if path_tag == "A":
            return await acquire_outbound_token(
                client=self._client,
                cfg=self._cfg,
                activity=activity,
                fmi_cache=self._fmi_cache,
                user_cache=self._user_cache,
                scope=f"{GRAPH_RESOURCE}/.default",
                now=now,
            )
        if path_tag == "B":
            payload = acquire_token(
                tenant_id=self._cfg.tenant_id,
                client_id=self._cfg.bf_app_id or self._cfg.blueprint_client_id,
                client_secret=(self._cfg.bf_client_secret or self._cfg.blueprint_client_secret),
                resource=GRAPH_RESOURCE,
            )
            return str(payload["access_token"])
        raise RuntimeError(
            "validated_path must be A or B for a Graph token; "
            f"got validated_path={validated_path!r}"
        )

    async def for_app(
        self,
        activity: dict[str, Any],
        target_resource: str,
        *,
        now: float | None = None,
    ) -> str:
        """Mint a token for an arbitrary tool app — lands with the v0.8.1
        tool-backed invoke names (signin/tokenExchange, fileConsent) that need
        it. A Path B non-Graph resource hits AADSTS82001 on the agentic app,
        which that slice surfaces as an operator-actionable error."""
        raise NotImplementedError(
            "TokenFactory.for_app lands with the v0.8.1 tool-backed invoke names"
        )

    async def for_workiq(self, server: Any) -> str:
        """Work IQ V2 token bootstrap — a #21 hook, not implemented in v0.8.0."""
        raise NotImplementedError("TokenFactory.for_workiq (Work IQ V2 token bootstrap) is #21")


# ---------------------------------------------------------------------------
# Webhook forwarding
# ---------------------------------------------------------------------------


def build_webhook_envelope(activity: dict[str, Any], cfg: BridgeConfig) -> dict[str, Any]:
    """Wrap an inbound activity in our stable JSON envelope.

    Schema is pinned at ``references/webhook-contract.md``. We pass the
    activity through whole rather than picking fields — operators can
    rely on getting whatever the BF protocol gives us.
    """
    return {
        "version": WEBHOOK_ENVELOPE_VERSION,
        "agent": {
            "slug": cfg.slug,
            "tenant_id": cfg.tenant_id,
            "blueprint_client_id": cfg.blueprint_client_id,
        },
        "activity": activity,
    }


async def forward_to_webhook(
    *,
    envelope: dict[str, Any],
    cfg: BridgeConfig,
    client: Any,
    deadline: float | None = None,
) -> dict[str, Any]:
    """POST the envelope to the operator's responder. Returns the parsed
    response. Raises ``RuntimeError`` on non-2xx so the caller can render
    a fallback Adaptive Card."""
    from hermes_a365.outbound_retry import (
        OUTBOUND_DEFAULT_MAX_ATTEMPTS,
        request_with_outbound_retry,
    )

    async def send_once(timeout_sec: float) -> Any:
        return await client.post(
            cfg.webhook_url,
            json=envelope,
            timeout=min(cfg.webhook_timeout_seconds, timeout_sec),
        )

    resp = await request_with_outbound_retry(
        send_once,
        call_site="activity_bridge.forward_to_webhook",
        max_attempts=OUTBOUND_DEFAULT_MAX_ATTEMPTS,
        deadline=deadline,
    )
    if resp is None:
        logger.warning(
            "activity_bridge.forward_to_webhook: outbound ack budget exhausted "
            "before operator webhook completed"
        )
        raise RuntimeError("operator webhook ack budget exhausted")
    resp.raise_for_status()
    if not resp.content:
        return {}
    return resp.json()


# ---------------------------------------------------------------------------
# Reply rendering
# ---------------------------------------------------------------------------


# #73(a): the BF/Teams "AI generated" content label. Attached to every
# outbound *message* activity this adapter emits (replies, coalesced
# Copilot-Chat flush, cards, personal content-stream activities,
# streaming-final, proactive). It is inert on channels that don't render it,
# and the inbound is shape-indistinguishable between Teams group chat and
# Copilot Chat, so it is always-on rather than channel-gated.
# Append a fresh ``dict(...)`` copy per activity to avoid shared-mutable
# aliasing across sends.
AI_GENERATED_CONTENT_ENTITY: dict[str, Any] = {
    "type": "https://schema.org/Message",
    "@type": "Message",
    "@context": "https://schema.org",
    "additionalType": ["AIGeneratedContent"],
}

# #73(c) — Teams/CC feedback-loop opt-in. Attached as ``channelData`` (NOT an
# entity) on an agent message; renders the thumbs-up/down affordance. Results
# arrive as ``message/submitAction`` invokes (handled by the plugin's per-name
# registry). CC known-issue: the reaction may not be surfaced to the developer
# there — the Teams 1:1 surface still delivers it. Walk-validated at #89.
FEEDBACK_LOOP_CHANNEL_DATA: dict[str, Any] = {"feedbackLoop": {"type": "default"}}

# #73(b) — Teams caps rendered citations at 20.
_MAX_CITATIONS = 20


def build_ai_message_entity(citations: Any = None) -> dict[str, Any]:
    """The root ``https://schema.org/Message`` entity that carries the #73(a)
    AI-generated label and, when supplied, a #73(b) ``citation`` array.

    ``citations`` is an optional list of Hermes-side source dicts
    ``{"title"|"name", "url"?, "abstract"?, "keywords"?}``; each maps to a
    ``Claim`` whose 1-based ``position`` matches the in-text ``[N]`` marker the
    agent already wrote (the adapter does NOT invent markers). Capped at 20
    (Teams limit); malformed entries are skipped, never raised."""
    entity = dict(AI_GENERATED_CONTENT_ENTITY)
    claims = []
    if isinstance(citations, list):
        for i, src in enumerate(citations[:_MAX_CITATIONS], start=1):
            if not isinstance(src, dict):
                continue
            name = str(src.get("title") or src.get("name") or f"Source {i}")
            appearance: dict[str, Any] = {"@type": "DigitalDocument", "name": name}
            url = src.get("url")
            if isinstance(url, str) and url:
                appearance["url"] = url
            abstract = src.get("abstract")
            if isinstance(abstract, str) and abstract:
                appearance["abstract"] = abstract
            keywords = src.get("keywords")
            if isinstance(keywords, list) and keywords:
                appearance["keywords"] = [str(k) for k in keywords]
            claims.append({"@type": "Claim", "position": i, "appearance": appearance})
    if claims:
        entity["citation"] = claims
    return entity


def render_reply_activity(
    inbound: dict[str, Any], webhook_response: dict[str, Any]
) -> dict[str, Any]:
    """Build a BF reply Activity from the operator's webhook response.

    Webhook response contract (see ``references/webhook-contract.md``):

        { "text": "<plain text>", "card": { ... }, "metadata": { ... },
          "citations": [ { "title", "url"?, ... } ], "feedback": <bool> }

    Either ``text`` or ``card`` must be present (or both). For replies
    the bridge stamps ``type=message``, mirrors the conversation /
    recipient / from triple per BF reply convention, and forwards
    optional attachments.

    #73(b): ``citations`` (if a non-empty list) renders as a ``citation`` array
    on the AI-content entity. #73(c): ``feedback`` truthy attaches the
    feedback-loop ``channelData`` (opt-in — the plugin gates it on
    ``A365_FEEDBACK_LOOP``; existing serve callers are unaffected unless they
    set it).
    """
    reply_text = webhook_response.get("text", "")
    card = webhook_response.get("card")
    attachments = []
    if card:
        attachments.append(
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": card,
            }
        )
    reply: dict[str, Any] = {
        "type": "message",
        "from": inbound.get("recipient", {}),
        "recipient": inbound.get("from", {}),
        "conversation": inbound.get("conversation", {}),
        "replyToId": inbound.get("id"),
    }
    if reply_text:
        reply["text"] = reply_text
    if attachments:
        reply["attachments"] = attachments
    # #73(a) label + #73(b) citations on the one root Message entity.
    reply["entities"] = [build_ai_message_entity(webhook_response.get("citations"))]
    # #73(c) feedback loop — opt-in channelData.
    if webhook_response.get("feedback"):
        reply["channelData"] = dict(FEEDBACK_LOOP_CHANNEL_DATA)
    return reply


def render_error_card(message: str) -> dict[str, Any]:
    """Adaptive Card we send when the operator's webhook errors out."""
    return {
        "type": "AdaptiveCard",
        "version": "1.6",
        "body": [
            {
                "type": "TextBlock",
                "text": "The agent backend returned an error.",
                "weight": "Bolder",
                "color": "Attention",
            },
            {"type": "TextBlock", "text": message, "wrap": True},
        ],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
    }


# ---------------------------------------------------------------------------
# Send the reply via BF connector
# ---------------------------------------------------------------------------


class ReplyPostError(RuntimeError):
    """Reply delivery failure, with optional HTTP status and legacy attributes."""

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        url: str = "",
        body_excerpt: str = "",
    ) -> None:
        self.status_code = status_code
        self.url = url
        self.body_excerpt = body_excerpt
        # Keep the legacy constructor contract for existing plugin callers.
        # send_reply's typed failures never supply a URL or connector excerpt.
        if message is None:
            message = "reply POST failed"
            if status_code is not None:
                message += f": HTTP {status_code}"
            if url:
                message += f" from {url}"
            if body_excerpt:
                message += f"; response body: {body_excerpt}"
        super().__init__(message)


class ReplyNotSent(ReplyPostError):
    """Positive evidence that the reply was not accepted; redelivery may retry."""


class ReplyAmbiguous(ReplyPostError):
    """The POST may have landed; never resend this delivery."""


class ReplyRejected(ReplyPostError):
    """A terminal connector rejection; never resend this delivery."""


class _ReplyNotSentCancelled(asyncio.CancelledError):
    """Cancellation before a POST or after a definite connector non-send."""


def _reply_status_outcome(status: int | None) -> str:
    if status is not None and 200 <= status < 300:
        return "sent"
    if status in {401, 429}:
        return "not_sent"
    if status is not None and 400 <= status < 500 and status != 408:
        return "rejected"
    return "ambiguous"


def _reply_outcome(error: Exception) -> str:
    if isinstance(error, ReplyNotSent):
        return "not_sent"
    if isinstance(error, ReplyRejected):
        return "rejected"
    if isinstance(error, ReplyAmbiguous):
        return "ambiguous"
    if isinstance(error, ReplyPostError):
        return _reply_status_outcome(error.status_code)
    if isinstance(error, (_httpx.ConnectTimeout, _httpx.PoolTimeout, _httpx.ConnectError)):
        return "not_sent"
    # Only token acquisition can expose raw read/write timeouts: send_reply
    # wraps those from the connector POST and preserves the plugin marker.
    if isinstance(error, (_httpx.TimeoutException, TokenAcquisitionError)):
        return "not_sent"
    return "ambiguous"


async def send_reply(
    *,
    inbound: dict[str, Any],
    reply: dict[str, Any],
    cfg: BridgeConfig,
    client: Any,
    fmi_cache: _FmiCache,
    user_cache: _UserTokenCache,
    bf_cache: _BfTokenCache | None = None,
    validated_path: str | None,
    deadline: float | None = None,
    retry_total_budget_sec: float | None = None,
    sleep: Any | None = None,
) -> Any:
    """POST a reply Activity to the inbound's serviceUrl.

    ``validated_path`` is REQUIRED (fail-closed, #106 review) — the caller states
    the JWT-validated path ("A"/"B") or explicitly opts into body-derived routing
    (None / "DECOUPLED"). It is forwarded to ``acquire_reply_token``.

    Auth: dispatched via ``acquire_reply_token`` — Path A (agentic
    user-FIC chain) or Path B (BF S2S ``client_credentials``)
    depending on the inbound shape. The reply path itself is the
    standard Bot Framework REST shape; only the bearer changes.

    ``bf_cache`` is optional for backwards-compatibility with existing
    serve-mode callers that don't yet pass it; a fresh cache is
    constructed when None (#33).
    """
    service_url = inbound.get("serviceUrl", "").rstrip("/")
    conv_id = inbound.get("conversation", {}).get("id", "")
    activity_id = inbound.get("id", "")
    if not service_url or not conv_id or not activity_id:
        raise ReplyNotSent("reply target incomplete")
    # #103/M4: conv_id / activity_id come straight from the inbound webhook
    # body — percent-encode each path segment so a hostile id can't break out
    # of the path (``/``), append a query/fragment (``?`` / ``#``), or traverse
    # (``..``) the outbound Bot Framework REST URL. ``service_url`` is the
    # trusted, allowlist-checked base and is NOT a single segment, so it is
    # left intact.
    url = (
        f"{service_url}/v3/conversations/{_quote_path_segment(conv_id)}"
        f"/activities/{_quote_path_segment(activity_id)}"
    )
    if bf_cache is None:
        bf_cache = _BfTokenCache()
    try:
        token, _path = await acquire_reply_token(
            client=client,
            cfg=cfg,
            activity=inbound,
            fmi_cache=fmi_cache,
            user_cache=user_cache,
            bf_cache=bf_cache,
            validated_path=validated_path,
            deadline=deadline,
        )
    except asyncio.CancelledError as exc:
        raise _ReplyNotSentCancelled() from exc
    except _httpx.TimeoutException:
        # Preserve real token-mint timeouts for the plugin's retry contract.
        raise
    except Exception as exc:
        raise ReplyNotSent("reply token acquisition failed") from exc
    from hermes_a365.outbound_retry import (
        OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC,
        OUTBOUND_DEFAULT_MAX_ATTEMPTS,
        OutboundBudgetExhausted,
        http_status_code,
        request_with_outbound_retry,
    )

    retry_kwargs: dict[str, Any] = {}
    if deadline is not None:
        retry_kwargs["deadline"] = deadline
    else:
        retry_kwargs["total_budget_sec"] = (
            retry_total_budget_sec
            if retry_total_budget_sec is not None
            else OUTBOUND_BF_REPLY_TOTAL_BUDGET_SEC
        )

    post_may_have_sent = False

    async def _post_once(timeout_sec: float) -> Any:
        nonlocal post_may_have_sent
        post_may_have_sent = True
        response = await client.post(
            url,
            json=reply,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout_sec,
        )
        if http_status_code(response) == 429:
            post_may_have_sent = False
        return response

    try:
        response = await request_with_outbound_retry(
            _post_once,
            call_site="activity_bridge.send_reply",
            max_attempts=OUTBOUND_DEFAULT_MAX_ATTEMPTS,
            sleep=sleep,
            **retry_kwargs,
        )
    except asyncio.CancelledError as exc:
        if not post_may_have_sent:
            raise _ReplyNotSentCancelled() from exc
        raise
    except OutboundBudgetExhausted as exc:
        raise ReplyNotSent("reply budget exhausted before send") from exc
    except (_httpx.ConnectTimeout, _httpx.PoolTimeout, _httpx.ConnectError) as exc:
        raise ReplyNotSent("reply connection failed before send") from exc
    except (_httpx.ReadTimeout, _httpx.WriteTimeout) as exc:
        raise ReplyAmbiguous("timeout after the request was sent") from exc
    except Exception as exc:
        raise ReplyAmbiguous("reply POST outcome unknown") from exc
    status_code = http_status_code(response)
    outcome = _reply_status_outcome(status_code)
    if outcome != "sent":
        error_type = {
            "not_sent": ReplyNotSent,
            "rejected": ReplyRejected,
            "ambiguous": ReplyAmbiguous,
        }[outcome]
        raise error_type(status_code=status_code)
    return response


def _empty_invoke_ack_response() -> Any:
    """Serialize ``empty_invoke_ack`` (#132): HTTP 200, JSON ``{}`` body."""
    ack = empty_invoke_ack()
    return _JSONResponse(ack.body, status_code=ack.status)


# ---------------------------------------------------------------------------
# FastAPI app factory
# ---------------------------------------------------------------------------


def make_app(
    cfg: BridgeConfig,
    *,
    http_client: Any | None = None,
    jwks_cache: _JwksCache | None = None,
    bf_jwks_cache: _JwksCache | None = None,
    fmi_cache: _FmiCache | None = None,
    user_cache: _UserTokenCache | None = None,
    bf_cache: _BfTokenCache | None = None,
    idempotency_cache: _IdempotencyCache | None = None,
) -> Any:
    """Build the FastAPI app for the serve loop.

    Dependencies are passed in for testability — callers (tests) inject
    fakes; production passes ``None`` and we construct real ones.
    """
    if _FastAPI is None or _httpx is None:
        raise BridgeConfigError("serve mode requires the bridge extras: `uv sync --extra bridge`")

    if http_client is None:
        http_client = _httpx.AsyncClient()
    if jwks_cache is None:
        jwks_cache = _JwksCache()
    if bf_jwks_cache is None:
        bf_jwks_cache = _JwksCache()
    if fmi_cache is None:
        fmi_cache = _FmiCache()
    if user_cache is None:
        user_cache = _UserTokenCache()
    if bf_cache is None:
        bf_cache = _BfTokenCache()
    if idempotency_cache is None:
        idempotency_cache = _IdempotencyCache(
            ttl_seconds=cfg.idempotency_ttl_seconds,
            max_entries=cfg.idempotency_max_entries,
        )

    upn_resolver = None

    @asynccontextmanager
    async def _serve_lifespan(_app: Any):
        nonlocal upn_resolver
        if not cfg.allow_all_users and any("@" in entry for entry in cfg.allowed_users):
            upn_resolver = UpnObjectIdResolver(cfg)
            await asyncio.to_thread(upn_resolver.refresh)
        try:
            yield
        finally:
            await shutdown_jwks_cache_refresh(jwks_cache)
            await shutdown_jwks_cache_refresh(bf_jwks_cache)
            await http_client.aclose()

    _validate_webhook_url(cfg.webhook_url, development_mode=cfg.skip_jwt_validation)
    app = _FastAPI(
        title=f"hermes a365 activity-bridge — {cfg.slug}",
        lifespan=_serve_lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    pre_auth_state = _ServePreAuthState()
    app.add_middleware(
        BoundedRequestBodyMiddleware,
        max_bytes=MAX_ACTIVITY_BODY_BYTES,
    )
    app.add_middleware(
        PreAuthAdmissionMiddleware,
        semaphore=asyncio.Semaphore(MAX_PRE_AUTH_IN_FLIGHT_POSTS),
        owner=pre_auth_state,
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True}

    @app.post("/api/messages")
    async def messages(
        activity: dict[str, Any] = _Body(...),  # noqa: B008 — FastAPI idiom
        authorization: str | None = _Header(default=None),
    ) -> Any:
        from hermes_a365.outbound_retry import new_webhook_ack_deadline

        ack_deadline = new_webhook_ack_deadline()
        try:
            _validate_activity_structure(activity)
        except ValueError as exc:
            raise _HTTPException(status_code=400, detail=str(exc)) from exc

        # Slice 19j: refuse to act on an activity whose `serviceUrl`
        # isn't on the trusted-host suffix allowlist. Without this a
        # forged activity could redirect our outbound user-FIC bearer
        # to an attacker-controlled URL. Empty allowlist is a config
        # bug — refuse all rather than silently accept.
        service_url = activity.get("serviceUrl") or ""
        if not cfg.trusted_service_url_suffixes:
            raise _HTTPException(
                status_code=403,
                detail=(
                    "trusted_service_url_suffixes is empty — refusing to "
                    "process inbound activity. This is a config bug."
                ),
            )
        if not _is_trusted_service_url(service_url, cfg.trusted_service_url_suffixes):
            raise _HTTPException(
                status_code=403,
                detail="untrusted serviceUrl",
            )

        # JWT validation — the inbound `Authorization: Bearer <token>` header.
        # Slice 19f: AAD-v2 issuer + JWKS for the bridge's tenant; azp
        # allowlist replaces the BF-specific serviceUrl claim check.
        # L4 (#100): the validator that passes also decides the outbound mint
        # path — bind it here rather than letting acquire_reply_token re-derive
        # Path A/B from the (unauthenticated) activity body. None when validation
        # is skipped (dev only) → falls back to the body-derived tag.
        validated_path: str | None = None
        inbound_claims: dict[str, Any] = {}
        if not cfg.skip_jwt_validation:
            try:
                token = _extract_bearer_token(authorization)
            except JwtValidationError as exc:
                detail = "missing bearer token" if not authorization else "invalid bearer token"
                raise _HTTPException(status_code=401, detail=detail) from exc
            # Slice 19w-a (#18, review finding 3): dual inbound-JWT dispatch,
            # matching the plugin adapter. Previously serve validated ONLY the
            # AAD-v2 shape and would reject legitimate Path B BF Connector
            # tokens (Direct Line / Teams via Bot Service / Copilot fabric).
            # Peek the unverified issuer to pick the validator; BF-issuer tokens
            # go through validate_inbound_jwt_bf, A365/AAD-v2 through
            # validate_inbound_jwt. Both do full signature checks, so a
            # malformed token is rejected either way; default to AAD-v2 on peek
            # failure to preserve pre-fix behaviour.
            iss = peek_unverified_iss(token)
            validated_path = "B" if iss == BF_ISSUER else "A"
            try:
                if iss == BF_ISSUER:
                    inbound_claims = await validate_inbound_jwt_bf(
                        token=token,
                        expected_app_id=cfg.bf_app_id or cfg.blueprint_client_id,
                        expected_service_url=service_url,
                        channel_id=activity.get("channelId"),
                        client=http_client,
                        cache=bf_jwks_cache,
                    )
                else:
                    inbound_claims = await validate_inbound_jwt(
                        token=token,
                        tenant_id=cfg.tenant_id,
                        expected_app_id=cfg.blueprint_client_id,
                        azp_allowlist=cfg.inbound_azp_allowlist,
                        client=http_client,
                        cache=jwks_cache,
                    )
            except JwtValidationError as e:
                logger.warning(
                    "inbound 403 path=%s reason=%s",
                    validated_path,
                    _safe_log_field(e),
                )
                raise _HTTPException(status_code=403, detail="invalid bearer token") from e

        channel_reject = _inbound_channel_rejection_reason(
            activity, allow_client_bf_channels=cfg.allow_client_bf_channels
        )
        if channel_reject is not None:
            logger.warning("inbound 403 reason=%s", _safe_log_field(channel_reject))
            raise _HTTPException(status_code=403, detail="end user is not authorized")

        # Standalone serve has no GatewayRunner layer. Authorize the represented
        # end user before dedupe, persistence, forwarding, or any reply-token
        # side effect. JWT-authenticated platform lifecycle/control activities do
        # not carry an end-user principal and are acknowledged separately.
        if _activity_requires_end_user_auth(activity):
            allowed_users = cfg.allowed_users
            if upn_resolver is not None:
                upn_resolver.refresh_in_background()
                allowed_users = upn_resolver.effective_allowed_users(
                    allow_stale=validated_path == "B"
                )
            if not _activity_user_authorized(
                activity,
                allowed_users=allowed_users,
                allow_all=cfg.allow_all_users,
                claims=inbound_claims,
            ):
                raise _HTTPException(status_code=403, detail="end user is not authorized")
        else:
            return _JSONResponse({"status": "acked"})

        # Slice 19i: dedupe by (conversationId, activityId) so connector
        # retries don't double-fire the operator webhook. Channel-control
        # activities that lack `id` skip dedupe — better to always-deliver
        # them than to drop legitimate traffic on a missing id.
        delivery_id = _activity_delivery_id(
            activity, validated_path=validated_path or "dev", tenant_id=cfg.tenant_id
        )
        activity_type = str(activity.get("type") or "message")
        # Id-less invokes and explicitly disabled dedupe still use the same
        # per-request transitions, but retain nothing after the request.
        cache = idempotency_cache
        if delivery_id is None or cache.max_entries <= 0:
            cache = _IdempotencyCache(max_entries=1)
        key = delivery_id or ""
        claimed = cache.claim(key, activity_type=activity_type)
        if claimed == "busy":
            return _JSONResponse({"status": "delivery_busy"}, status_code=503)
        if claimed == "inflight":
            return _JSONResponse({"status": "delivery_in_progress"}, status_code=503)
        record = cache.record(key)
        assert record is not None
        if claimed == "done" and record.reply != "ready":
            if activity_type == "invoke":
                return _empty_invoke_ack_response()
            return _JSONResponse({"status": "duplicate"})

        try:
            webhook_error = False
            if claimed == "new":
                if activity_type in ("conversationUpdate", "typing", "endOfConversation"):
                    cache.complete(key, record)
                    return _JSONResponse({"status": "acked"})
                if not activity_forwards_to_webhook(activity):
                    cache.complete(key, record)
                    return _JSONResponse({"status": "acked", "reason": "unhandled_type"})
                if delivery_id is None and activity_type != "invoke":
                    cache.complete(key, record)
                    return _JSONResponse({"status": "acked", "reason": "unroutable"})

                envelope = build_webhook_envelope(activity, cfg)
                cache.enter_webhook(key, record)
                try:
                    webhook_resp = await forward_to_webhook(
                        envelope=envelope,
                        cfg=cfg,
                        client=http_client,
                        deadline=ack_deadline,
                    )
                except Exception as exc:
                    logger.warning("operator webhook error: %s", type(exc).__name__)
                    if activity_type == "invoke":
                        cache.complete(key, record, "invoke_error")
                        return _empty_invoke_ack_response()
                    webhook_error = True
                    webhook_resp = {
                        "card": render_error_card("The agent backend could not be reached."),
                    }

                if activity_type == "invoke":
                    # Invoke bodies are used only on the original request.
                    cache.complete(key, record, "invoke_done")
                    if not isinstance(webhook_resp, dict):
                        return _empty_invoke_ack_response()
                    invoke_response = webhook_resp.get("invokeResponse") or {
                        "status": 200,
                        "body": webhook_resp,
                    }
                    if not isinstance(invoke_response, dict):
                        return _empty_invoke_ack_response()
                    try:
                        status_code = int(invoke_response.get("status", 200) or 200)
                    except (TypeError, ValueError, OverflowError):
                        status_code = 200
                    return _JSONResponse(invoke_response.get("body"), status_code=status_code)

                if not isinstance(webhook_resp, dict) or not (
                    webhook_resp.get("text") or webhook_resp.get("card")
                ):
                    cache.complete(key, record, "no_reply")
                    return _JSONResponse({"status": "no_reply"})
                cache.store_result(key, record, webhook_resp)
            else:
                webhook_resp = record.result
                if webhook_resp is None:
                    cache.complete(key, record, "reply_unconfirmed")
                    return _JSONResponse({"status": "reply_unconfirmed"})

            # Render from THIS inbound: a redelivery's serviceUrl is validated
            # again above and is deliberately absent from the delivery key.
            reply = render_reply_activity(activity, webhook_resp)
            if not cache.begin_reply(key, record):
                return _JSONResponse({"status": "delivery_in_progress"}, status_code=503)
            try:
                await send_reply(
                    inbound=activity,
                    reply=reply,
                    cfg=cfg,
                    client=http_client,
                    fmi_cache=fmi_cache,
                    user_cache=user_cache,
                    bf_cache=bf_cache,
                    validated_path=validated_path,
                    deadline=ack_deadline,
                )
            except _ReplyNotSentCancelled:
                cache.finish_reply(key, record, "not_sent", "cancelled_before_post")
                raise
            except Exception as exc:
                evidence = type(exc).__name__
                if isinstance(exc, ReplyPostError) and exc.status_code is not None:
                    evidence += f":{exc.status_code}"
                status = cache.finish_reply(key, record, _reply_outcome(exc), evidence)
                return _JSONResponse(
                    {"status": status},
                    status_code=502 if status == "reply_failed" else 200,
                )
            status = cache.finish_reply(key, record, "sent")
            return _JSONResponse({"status": "webhook_error" if webhook_error else status})
        finally:
            # CancelledError is a BaseException. A cancellation after entry must
            # keep the tombstone; only a cancellation before entry releases it.
            # Don't alter a newer record if this request outlived its TTL.
            if cache.record(key) is record:
                if record.state == "received":
                    cache.release_if_received(key, record)
                elif record.state == "webhook_running":
                    cache.complete(key, record, "reply_unconfirmed")
                elif record.reply == "inflight":
                    cache.finish_reply(key, record, "ambiguous", "cancelled_or_interrupted")

    return app


# ---------------------------------------------------------------------------
# PID file lifecycle
# ---------------------------------------------------------------------------


def write_pid_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()))
    os.chmod(path, 0o600)


def remove_pid_file(path: Path) -> None:
    import contextlib

    with contextlib.suppress(FileNotFoundError):
        path.unlink()


# ---------------------------------------------------------------------------
# `serve` and `update-endpoint` CLI handlers
# ---------------------------------------------------------------------------


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        cfg = load_bridge_config(
            slug=args.slug,
            webhook_url=args.webhook,
            hermes_home=_resolve_hermes_home(),
            generated_config_path=(
                args.generated_config or Path.cwd() / "a365.generated.config.json"
            ),
            skip_jwt_validation=bool(args.no_jwt_validation),
        )
    except (BridgeConfigError, ValueError) as e:
        # #103/M9: ValueError comes from validate_slug refusing a traversal slug.
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    import uvicorn  # type: ignore[import-not-found]

    write_pid_file(cfg.pid_path)
    if cfg.allow_all_users:
        allowlist_line = "allow-all (testing)"
    elif cfg.allowed_users:
        allowlist_line = f"{len(cfg.allowed_users)} entries"
    else:
        allowlist_line = "deny-all"
    sys.stdout.write(
        f"hermes a365 activity-bridge serving {cfg.slug} "
        f"on http://{args.host}:{args.port}\n"
        f"  webhook: {cfg.webhook_url}\n"
        f"  pid:     {cfg.pid_path}\n"
        f"  log:     {cfg.log_path}\n"
        f"  jwt:     {'DISABLED — DEV ONLY' if cfg.skip_jwt_validation else 'enabled'}\n"
        f"  allowlist: {allowlist_line}\n"
        f"  outbound auth: agentic user-FIC (3-stage chain) → "
        f"{APX_PRODUCTION_SCOPE.split('/')[0][:8]}…\n"
    )
    sys.stdout.flush()

    app = make_app(cfg)
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    finally:
        remove_pid_file(cfg.pid_path)
    return 0


def _duplicate_endpoint_recovery_stderr(
    agent_name: str,
    tenant_id: str,
    *,
    no_m365: bool,
) -> str:
    """Operator guidance when ``setup blueprint --update-endpoint`` hits #140."""
    dry_run = [
        "a365",
        "cleanup",
        "blueprint",
        "--agent-name",
        agent_name,
        "--tenant-id",
        tenant_id,
        "--endpoint-only",
    ]
    if not no_m365:
        dry_run.append("--m365")
    dry_run.append("--dry-run")
    dry_run_line = shlex.join(dry_run)
    return (
        "ERROR: Endpoint update failed because an endpoint already exists "
        "(Agent365-devTools issue #140). No cleanup or retry was attempted.\n"
        "Deleting an endpoint interrupts message delivery and requires a "
        "separate operator-confirmed recovery action.\n"
        "Verify the agent name, tenant, and any partial state or credentials "
        "left by the failed update attempt.\n"
        f"Review the vendor dry-run: `{dry_run_line}`\n"
        "Then run the same command without `--dry-run`, answer the vendor "
        "confirmation prompt yourself, and rerun "
        "`hermes a365 activity-bridge update-endpoint ... --apply`.\n"
    )


def cmd_update_endpoint(args: argparse.Namespace) -> int:
    """Wrap ``a365 setup blueprint --m365 --update-endpoint <url>``."""
    if not args.url.startswith("https://"):
        print(
            f"ERROR: --url must be HTTPS (got {args.url!r}); BF requires TLS",
            file=sys.stderr,
        )
        return 2

    argv = ["a365", "setup", "blueprint", "--agent-name", args.agent_name]
    if not args.no_m365:
        argv.append("--m365")
    argv.extend(["--update-endpoint", args.url])
    if args.tenant_id:
        argv.extend(["--tenant-id", args.tenant_id])

    sys.stdout.write(f"[plan] $ {' '.join(argv)}\n")
    if not args.apply:
        sys.stdout.write("\nNo mutations. Re-run with --apply to execute.\n")
        return 0

    # Lazy import — keeps the verify path mutator-free.
    from .mutator import AADSTSError, CliInvocationError, get_mutator

    mutator = get_mutator()
    if not mutator.available:
        print("ERROR: a365 CLI not on PATH", file=sys.stderr)
        return 2
    try:
        expected_tenant, _source = resolve_expected_tenant(_resolve_hermes_home(), args.tenant_id)
    except TenantResolutionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if expected_tenant is None:
        print(
            "ERROR: no canonical tenant pin was resolved; pass --tenant-id or "
            "set A365_TENANT_ID before updating the endpoint",
            file=sys.stderr,
        )
        return 2
    if not args.tenant_id:
        argv.extend(["--tenant-id", expected_tenant])
    active_tenant = active_az_tenant(lambda command: mutator.run(command))
    try:
        tenant_ok = bool(active_tenant) and tenant_ids_match(
            str(active_tenant), expected_tenant, source="update-endpoint tenant pin"
        )
    except TenantResolutionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if not tenant_ok:
        print(
            "ERROR: active Azure tenant does not match the update-endpoint tenant pin",
            file=sys.stderr,
        )
        return 2
    try:
        mutator.run(argv)
    except AADSTSError as e:
        print(f"ERROR {e.code}: {e.message}", file=sys.stderr)
        return 2
    except CliInvocationError as e:
        if "already exists" in (e.output or "").lower():
            print(
                _duplicate_endpoint_recovery_stderr(
                    args.agent_name,
                    expected_tenant,
                    no_m365=bool(args.no_m365),
                ),
                file=sys.stderr,
                end="",
            )
            return 2
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    sys.stdout.write("done.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
