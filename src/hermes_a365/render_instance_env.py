"""Render the per-agent ``.env`` file for ``hermes a365 instance create``.

The output is the file written to ``~/.hermes/agents/<slug>/.env`` for
non-gateway consumers (standalone ``activity-bridge serve``); the gateway
adapter does not read this per-agent file.
Note that the blueprint client secret is **never** written to this
file; standalone ``activity-bridge serve`` reads it from
``a365.generated.config.json`` (per slice 18i's gitignore), falling back
to the #19 secrets provider — the OS keychain by default — only when that
file has no value. Path B's optional Bot Framework client secret **is**
written here when configured for per-agent Path B on ``activity-bridge
serve`` (not the gateway adapter). A value here wins over anything stored at rest.

Programmatic use::

    from hermes_a365.render_instance_env import InstanceEnvInputs, render_instance_env
    text = render_instance_env(InstanceEnvInputs(
        agent_identity="inbox-helper",
        owner="sadiq@contoso.com",
        owner_aad_id="00000000-0000-0000-0000-000000000001",
        a365_app_id="00000000-0000-0000-0000-00000000aaa1",
        a365_tenant_id="contoso.onmicrosoft.com",
        aa_instance_id="550e8400-e29b-41d4-a716-446655440000",
    ))

CLI use::

    python -m hermes_a365.render_instance_env \\
        --agent-identity inbox-helper \\
        --owner sadiq@contoso.com \\
        --owner-aad-id <oid> \\
        --a365-app-id <appId> \\
        --a365-tenant-id contoso.onmicrosoft.com
"""

from __future__ import annotations

import argparse
import re
import shlex
import sys
import uuid
from dataclasses import dataclass

from ._common import OTLP_DEPRECATED_MESSAGE, jinja_env

_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _shell_env_value(value: object) -> str:
    text = str(value)
    if any(ch in text for ch in ("\x00", "\r", "\n")):
        raise ValueError("environment values must not contain NUL/CR/LF")
    return shlex.quote(text)


@dataclass
class InstanceEnvInputs:
    agent_identity: str
    owner: str
    owner_aad_id: str
    a365_app_id: str
    a365_tenant_id: str
    aa_instance_id: str | None = None  # generated if None
    hermes_otlp_endpoint: str | None = None  # deprecated; never rendered
    business_hours_tz: str | None = None
    business_hours_start: str | None = None
    business_hours_end: str | None = None
    a365_bf_app_id: str | None = None
    a365_bf_client_secret: str | None = None
    preserved_env: dict[str, str] | None = None

    def __post_init__(self) -> None:
        if self.aa_instance_id is None:
            self.aa_instance_id = str(uuid.uuid4())
        if self.preserved_env is None:
            self.preserved_env = {}


def render_instance_env(inputs: InstanceEnvInputs) -> str:
    """Render the per-agent .env content as a string (with trailing newline)."""
    if inputs.hermes_otlp_endpoint and str(inputs.hermes_otlp_endpoint).strip():
        print(OTLP_DEPRECATED_MESSAGE, file=sys.stderr)
    preserved: dict[str, str] = {}
    for key, value in (inputs.preserved_env or {}).items():
        if not _ENV_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid preserved environment key: {key!r}")
        preserved[key] = _shell_env_value(value)
    env = jinja_env()
    template = env.get_template("instance.env.j2")
    return template.render(
        agent_identity=_shell_env_value(inputs.agent_identity),
        owner=_shell_env_value(inputs.owner),
        owner_aad_id=_shell_env_value(inputs.owner_aad_id),
        a365_app_id=_shell_env_value(inputs.a365_app_id),
        a365_tenant_id=_shell_env_value(inputs.a365_tenant_id),
        aa_instance_id=_shell_env_value(inputs.aa_instance_id),
        business_hours_tz=(
            _shell_env_value(inputs.business_hours_tz) if inputs.business_hours_tz else None
        ),
        business_hours_start=(
            _shell_env_value(inputs.business_hours_start) if inputs.business_hours_start else None
        ),
        business_hours_end=(
            _shell_env_value(inputs.business_hours_end) if inputs.business_hours_end else None
        ),
        a365_bf_app_id=(_shell_env_value(inputs.a365_bf_app_id) if inputs.a365_bf_app_id else None),
        a365_bf_client_secret=(
            _shell_env_value(inputs.a365_bf_client_secret) if inputs.a365_bf_client_secret else None
        ),
        preserved_env=preserved,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render the per-agent A365 instance .env file to stdout."
    )
    parser.add_argument("--agent-identity", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--owner-aad-id", required=True)
    parser.add_argument("--a365-app-id", required=True)
    parser.add_argument("--a365-tenant-id", required=True)
    parser.add_argument("--hermes-otlp-endpoint", help=argparse.SUPPRESS)
    parser.add_argument("--aa-instance-id", help="UUID; generated if omitted")
    parser.add_argument("--business-hours-tz")
    parser.add_argument("--business-hours-start")
    parser.add_argument("--business-hours-end")
    parser.add_argument("--a365-bf-app-id")
    args = parser.parse_args(argv)

    inputs = InstanceEnvInputs(
        agent_identity=args.agent_identity,
        owner=args.owner,
        owner_aad_id=args.owner_aad_id,
        a365_app_id=args.a365_app_id,
        a365_tenant_id=args.a365_tenant_id,
        hermes_otlp_endpoint=args.hermes_otlp_endpoint,
        aa_instance_id=args.aa_instance_id,
        business_hours_tz=args.business_hours_tz,
        business_hours_start=args.business_hours_start,
        business_hours_end=args.business_hours_end,
        a365_bf_app_id=args.a365_bf_app_id,
    )
    sys.stdout.write(render_instance_env(inputs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
