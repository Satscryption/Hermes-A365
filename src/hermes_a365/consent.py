"""hermes a365 consent — admin-consent URL rendering and grant polling.

Three steps:

1. Render the admin-consent URL from ``templates/consent-url.txt.j2`` using
   ``A365_TENANT_ID`` and ``A365_APP_ID`` (the blueprint Entra app id)
   from ``~/.hermes/.env``.
2. Open the URL in the default browser unless ``--no-open``.
3. Poll ``a365 query-entra blueprint-scopes --agent-name <name>`` every
   ``interval`` seconds until the scopes are reported as consented or
   the timeout (default 5 min) elapses.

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
import os
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote, urlencode

from ._common import TenantResolutionError, jinja_env, parse_env, tenant_ids_match
from .status import QuerySource, _classify_scopes_output, get_query_source

DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_TIMEOUT_SECONDS = 300.0
_HERMES_HOME_ENV = "HERMES_HOME"
_HERMES_HOME_DEFAULT = "~/.hermes"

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


# ---------------------------------------------------------------------------
# URL rendering
# ---------------------------------------------------------------------------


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

    sys.stdout.write(f"Admin consent URL:\n  {url}\n\n")

    if not args.no_open:
        try:
            webbrowser.open(url)
            sys.stdout.write("Opened in default browser.\n")
        except webbrowser.Error as e:
            print(f"WARN: could not launch browser: {e}", file=sys.stderr)

    qs = get_query_source()
    if not qs.available:
        print(
            "WARN: a365 CLI unavailable; cannot poll for consent automatically.\n"
            "      After granting consent, run `hermes a365 status` to confirm.",
            file=sys.stderr,
        )
        return 1

    sys.stdout.write(f"Polling for consent every {args.interval:g}s (up to {args.timeout:g}s)...\n")
    try:
        granted = poll_for_consent(
            qs,
            agent_name=args.agent_name,
            tenant_id=tenant,
            interval=args.interval,
            timeout=args.timeout,
        )
    except (RuntimeError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    if granted:
        sys.stdout.write("Consent granted.\n")
        return 0
    sys.stdout.write("Consent NOT granted within timeout. Re-run when ready.\n")
    return 1


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
