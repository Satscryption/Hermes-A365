"""hermes a365 consent — admin-consent URL rendering and grant polling.

Three steps:

1. Render the admin-consent URL from ``templates/consent-url.txt.j2`` using
   ``A365_TENANT_ID`` and ``A365_APP_ID`` (the blueprint Entra app id)
   from ``~/.hermes/.env``.
2. Open the URL in the default browser unless ``--no-open``.
3. Poll until Microsoft Graph ``oauth2PermissionGrants`` on the blueprint service
   principal report the delegated scopes as granted (see
   ``entra_state.has_blueprint_graph_consent``), or the timeout elapses.

Full mode validates GUID pins, checks the ambient ``az`` tenant, and resolves
blueprint + Microsoft Graph service principals via allowlisted Graph reads before
launching a browser (failures are value-free; see
``references/live-tenant-test.md``, section 4). Polling still delegates to
``QuerySource.query_blueprint_scopes`` until Round 5b replaces the loop.

Polling is delegated to the ``QuerySource`` from ``status.py`` — slice
18k aligned this with the v0.2 protocol after the live walkthrough
caught the previous implementation calling a non-existent
``query_consent`` method (bug #8 in ``references/live-tenant-test.md``).
Tests substitute a stub and ``time.sleep`` is monkeypatched so the
suite stays hermetic and fast. Re-running this command after consent
is already granted is a no-op (returns ``True`` immediately).

In normal v0.2 usage admin consent is already granted by the second
device-code + browser flow that ``a365 setup blueprint`` triggers; this
command stays useful for re-granting after a revocation or for
verifying current state without re-running setup.

CLI use::

    hermes-a365 consent "<agent-name>"                  # full flow
    hermes-a365 consent "<agent-name>" --no-open        # don't launch browser
    hermes-a365 consent "<agent-name>" --print-url-only # just emit the URL
    hermes-a365 consent "<agent-name>" --timeout 60     # custom poll timeout
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from uuid import UUID

from ._common import TenantResolutionError, active_az_tenant, jinja_env, parse_env, tenant_ids_match
from .bot_service import BotServiceError, CommandResult, CommandRunner, SubprocessRunner
from .entra_state import (
    BlueprintConsentPrincipals,
    EntraStateError,
    _parse_strict_graph_json_object,
    assert_consent_read_url,
    blueprint_consent_grants_url,
    has_blueprint_graph_consent,
    resolve_blueprint_consent_principals,
    service_principals_by_app_id_url,
)
from .status import QuerySource, _classify_scopes_output

DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_TIMEOUT_SECONDS = 300.0
_HERMES_HOME_ENV = "HERMES_HOME"
_HERMES_HOME_DEFAULT = "~/.hermes"
_PREFLIGHT_CALL_TIMEOUT_SECONDS = 15.0
_MS_GRAPH_APP_ID = "00000003-0000-0000-c000-000000000000"
_RUNBOOK_CONSENT_READBACK = "references/live-tenant-test.md (section 4)"

_REASON_INVALID_INPUT = (
    "tenant id and blueprint app id must be canonical GUIDs; "
    "timeout and interval must be finite and greater than zero."
)
_REASON_AZ_UNAVAILABLE = (
    "Azure CLI is not available, not signed in, or the active session could not be verified."
)
_REASON_TENANT_MISMATCH = "the active Azure CLI tenant does not match the pinned tenant id."
_REASON_GRAPH_TIMEOUT = "a Microsoft Graph read timed out."
_REASON_SP_RESOLUTION = (
    "the blueprint or Microsoft Graph service principal could not be resolved."
)
_REASON_GRAPH_CONSENT_READ = "Microsoft Graph could not confirm blueprint admin consent."

BLUEPRINT_GRAPH_DELEGATED_SCOPES: tuple[str, ...] = (
    "Mail.ReadWrite",
    "Mail.Send",
    "Chat.ReadWrite",
    "User.Read.All",
    "Sites.Read.All",
    "Files.ReadWrite.All",
    "ChannelMessage.Read.All",
    "ChannelMessage.Send",
)


def render_consent_url(tenant: str, app_id: str) -> str:
    """Render the v2 admin-consent URL from ``templates/consent-url.txt.j2``."""
    tenant_value = tenant.strip()
    app_id_value = app_id.strip()
    if not tenant_value or not app_id_value:
        raise ValueError("tenant and app_id must both be non-empty")
    scope_param = " ".join(
        f"https://graph.microsoft.com/{name}" for name in BLUEPRINT_GRAPH_DELEGATED_SCOPES
    )
    query = urlencode(
        {
            "client_id": app_id_value,
            "scope": scope_param,
            "redirect_uri": "https://entra.microsoft.com/TokenAuthorize",
        },
        quote_via=quote,
    )
    env = jinja_env()
    template = env.get_template("consent-url.txt.j2")
    return template.render(
        tenant=quote(tenant_value, safe=""),
        query=query,
    ).strip()


# ---------------------------------------------------------------------------
# ~/.hermes/.env loading
# ---------------------------------------------------------------------------


def _resolve_hermes_home() -> Path:
    raw = os.environ.get(_HERMES_HOME_ENV) or _HERMES_HOME_DEFAULT
    return Path(os.path.expanduser(raw))


def load_tenant_and_app(hermes_home: Path | None = None) -> tuple[str, str]:
    """Read ``A365_TENANT_ID`` and ``A365_APP_ID`` from ``~/.hermes/.env``.

    Raises ``FileNotFoundError`` if the env file is missing (skill not yet
    bootstrapped) or ``KeyError`` if the required keys aren't set.
    """
    if hermes_home is None:
        hermes_home = _resolve_hermes_home()
    env_file = hermes_home / ".env"
    if not env_file.exists():
        raise FileNotFoundError(f"{env_file} does not exist; run `hermes a365 register` first")
    env = parse_env(env_file.read_text())
    tenant = env.get("A365_TENANT_ID", "")
    app_id = env.get("A365_APP_ID", "")
    if not tenant or not app_id:
        missing = [k for k, v in (("A365_TENANT_ID", tenant), ("A365_APP_ID", app_id)) if not v]
        raise KeyError(f"missing keys in {env_file}: {missing}")
    return tenant, app_id


def _consent_preflight_allowed_urls(blueprint_app_id: str) -> frozenset[str]:
    canon = str(UUID(blueprint_app_id))
    return frozenset(
        {
            service_principals_by_app_id_url(canon),
            service_principals_by_app_id_url(_MS_GRAPH_APP_ID),
        }
    )


def _consent_az_graph_get(
    url: str,
    *,
    allowed: frozenset[str],
    runner: CommandRunner,
    transport_reason: list[str],
    timeout: float = _PREFLIGHT_CALL_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    assert_consent_read_url(url, allowed=allowed)
    argv = ["az", "rest", "--method", "GET", "--url", url, "--output", "json", "--only-show-errors"]
    try:
        result = runner.run(argv, timeout=timeout)
    except BotServiceError as exc:
        if "timed out" in str(exc).lower():
            transport_reason.append(_REASON_GRAPH_TIMEOUT)
        return None
    if result.returncode != 0:
        return None
    return _parse_strict_graph_json_object(result.stdout or "")


def _consent_tenant_recheck(
    pinned_tenant_id: str,
    runner: CommandRunner,
    *,
    timeout: float,
) -> str | None:
    def run_fn(argv: list[str]) -> object:
        try:
            result = runner.run(argv, timeout=timeout)
        except BotServiceError:
            return CommandResult(argv=argv, returncode=1)
        if result.returncode != 0:
            return CommandResult(argv=argv, returncode=result.returncode, stdout="")
        return result

    active = active_az_tenant(run_fn)
    if active is None:
        return _REASON_AZ_UNAVAILABLE
    try:
        if not tenant_ids_match(active, pinned_tenant_id, source="profile A365_TENANT_ID"):
            return _REASON_TENANT_MISMATCH
    except TenantResolutionError:
        return _REASON_TENANT_MISMATCH
    return None


def _consent_preflight(
    pinned_tenant_id: str,
    blueprint_app_id: str,
    *,
    runner: CommandRunner | None = None,
) -> tuple[BlueprintConsentPrincipals | None, str | None]:
    az_runner = runner or SubprocessRunner()
    if (reason := _consent_tenant_recheck(
        pinned_tenant_id, az_runner, timeout=_PREFLIGHT_CALL_TIMEOUT_SECONDS
    )) is not None:
        return None, reason

    allowed = _consent_preflight_allowed_urls(blueprint_app_id)
    transport_reason: list[str] = []

    def graph_get(url: str) -> dict[str, Any] | None:
        return _consent_az_graph_get(
            url, allowed=allowed, runner=az_runner, transport_reason=transport_reason
        )

    try:
        principals = resolve_blueprint_consent_principals(graph_get, blueprint_app_id)
    except EntraStateError:
        return None, transport_reason[0] if transport_reason else _REASON_SP_RESOLUTION
    return principals, None


def _poll_for_graph_consent(
    pinned_tenant_id: str,
    principals: BlueprintConsentPrincipals,
    *,
    runner: CommandRunner,
    interval: float,
    timeout: float,
) -> int:
    deadline, per_call = time.monotonic() + timeout, _PREFLIGHT_CALL_TIMEOUT_SECONDS
    allowed = frozenset({blueprint_consent_grants_url(principals.blueprint_sp_id)})
    saw_pending = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if (reason := _consent_tenant_recheck(
            pinned_tenant_id, runner, timeout=min(per_call, remaining)
        )) is not None:
            return _fail_consent_verification(reason)
        transport_reason: list[str] = []

        def graph_get(url: str, *, _tr: list[str] = transport_reason) -> dict[str, Any] | None:
            budget = min(per_call, deadline - time.monotonic())
            if budget <= 0:
                _tr.append(_REASON_GRAPH_TIMEOUT)
                return None
            return _consent_az_graph_get(
                url, allowed=allowed, runner=runner, transport_reason=_tr, timeout=budget
            )

        try:
            granted = has_blueprint_graph_consent(
                graph_get,
                principals.blueprint_sp_id,
                principals.graph_sp_id,
                BLUEPRINT_GRAPH_DELEGATED_SCOPES,
            )
        except EntraStateError:
            return _fail_consent_verification(
                transport_reason[0] if transport_reason else _REASON_GRAPH_CONSENT_READ
            )
        if granted:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _fail_consent_verification(_REASON_AZ_UNAVAILABLE)
            if (reason := _consent_tenant_recheck(
                pinned_tenant_id, runner, timeout=min(per_call, remaining)
            )) is not None:
                return _fail_consent_verification(reason)
            sys.stdout.write("Consent granted.\n")
            return 0
        saw_pending = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    if saw_pending:
        sys.stdout.write("Consent NOT granted within timeout. Re-run when ready.\n")
        return 1
    return _fail_consent_verification(_REASON_GRAPH_TIMEOUT)


def _fail_consent_verification(reason: str) -> int:
    print("Consent could not be verified.", file=sys.stderr)
    print(f"Reason: {reason}", file=sys.stderr)
    print(f"For belt-and-braces Graph readback, see {_RUNBOOK_CONSENT_READBACK}.", file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------


def _is_granted(text: str | None) -> bool:
    """True iff ``text`` is non-empty and classifies as ``ok`` (scopes consented).

    Reuses the same heuristic as ``status.py`` so consent.py and status.py
    agree on what "granted" means for a given CLI output.
    """
    if text is None:
        return False
    state, _detail = _classify_scopes_output(text)
    return state == "ok"


def poll_for_consent(
    qs: QuerySource,
    *,
    agent_name: str,
    tenant_id: str | None = None,
    interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> bool:
    """Poll ``qs.query_blueprint_scopes`` until granted or timeout elapses.

    Returns True if consent is detected within the window, False otherwise.
    Raises ``RuntimeError`` if the query source isn't available — callers
    can't usefully wait on it, so we surface the condition immediately.
    """
    if not qs.available:
        raise RuntimeError(
            "a365 CLI unavailable; cannot poll for consent. Install the A365 CLI and re-run."
        )
    if interval <= 0:
        raise ValueError("interval must be > 0")
    if timeout <= 0:
        raise ValueError("timeout must be > 0")

    deadline = time.monotonic() + timeout
    while True:
        text = qs.query_blueprint_scopes(agent_name=agent_name, tenant_id=tenant_id)
        if _is_granted(text):
            return True
        if time.monotonic() + interval >= deadline:
            break
        time.sleep(interval)
    # Final check after the loop, in case the last sleep landed near the deadline.
    return _is_granted(qs.query_blueprint_scopes(agent_name=agent_name, tenant_id=tenant_id))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser(
            description=(
                "hermes a365 consent — render blueprint admin-consent URL and poll for grant. "
                "Tenant and blueprint app id come from the selected Hermes profile "
                "(~/.hermes/.env)."
            ),
        )
    parser.add_argument(
        "agent_name",
        nargs="?",
        help="agent base name (required for polling; optional with --print-url-only)",
    )
    parser.add_argument(
        "--tenant-id",
        help=(
            "tenant id for polling; must match the profile A365_TENANT_ID when set "
            "(default: profile tenant)"
        ),
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="skip launching the default browser",
    )
    parser.add_argument(
        "--print-url-only",
        action="store_true",
        help="emit only the URL to stdout; do not open or poll",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="poll timeout in seconds (default 300)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help="poll interval in seconds (default 5)",
    )
    return parser


def _resolve_profile_tenant(
    profile_tenant: str, explicit_tenant: str | None
) -> tuple[str | None, int | None]:
    """Validate optional ``--tenant-id`` against the profile tenant before side effects."""
    if explicit_tenant is None:
        return profile_tenant, None
    explicit = explicit_tenant.strip()
    if not explicit:
        print("ERROR: --tenant-id must not be empty", file=sys.stderr)
        return None, 2
    try:
        if not tenant_ids_match(explicit, profile_tenant, source="profile A365_TENANT_ID"):
            print(
                f"ERROR: --tenant-id {explicit!r} does not match profile "
                f"A365_TENANT_ID {profile_tenant!r}",
                file=sys.stderr,
            )
            return None, 2
    except TenantResolutionError:
        print(
            f"ERROR: --tenant-id {explicit!r} does not match profile "
            f"A365_TENANT_ID {profile_tenant!r}",
            file=sys.stderr,
        )
        return None, 2
    return profile_tenant, None


def run(args: argparse.Namespace) -> int:
    try:
        tenant, app_id = load_tenant_and_app()
    except (FileNotFoundError, KeyError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    tenant, tenant_err = _resolve_profile_tenant(tenant, args.tenant_id)
    if tenant_err is not None:
        return tenant_err

    try:
        url = render_consent_url(tenant, app_id)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    if args.print_url_only:
        sys.stdout.write(url + "\n")
        return 0

    if not args.agent_name:
        print(
            "ERROR: agent_name is required for polling. "
            "Pass it as the first positional argument, "
            "or use --print-url-only to emit the URL without polling.",
            file=sys.stderr,
        )
        return 2

    if not (
        math.isfinite(args.timeout)
        and math.isfinite(args.interval)
        and args.timeout > 0
        and args.interval > 0
    ):
        return _fail_consent_verification(_REASON_INVALID_INPUT)
    try:
        canon_tenant, canon_app = str(UUID(tenant.strip())), str(UUID(app_id.strip()))
    except ValueError:
        return _fail_consent_verification(_REASON_INVALID_INPUT)
    az_runner = SubprocessRunner()
    principals, preflight_reason = _consent_preflight(canon_tenant, canon_app, runner=az_runner)
    if preflight_reason is not None or principals is None:
        return _fail_consent_verification(preflight_reason or _REASON_SP_RESOLUTION)

    sys.stdout.write(f"Admin consent URL:\n  {url}\n\n")

    if not args.no_open:
        try:
            if webbrowser.open(url):
                sys.stdout.write("Opened in default browser.\n")
            else:
                print("WARN: could not launch browser (open returned False).", file=sys.stderr)
        except Exception as exc:
            print(f"WARN: could not launch browser: {exc}", file=sys.stderr)

    sys.stdout.write(f"Polling for consent every {args.interval:g}s (up to {args.timeout:g}s)...\n")
    return _poll_for_graph_consent(
        canon_tenant,
        principals,
        runner=az_runner,
        interval=args.interval,
        timeout=args.timeout,
    )


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())