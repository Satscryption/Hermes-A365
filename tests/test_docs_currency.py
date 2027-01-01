"""README currency guards for post-1.0 documentation sweep (issue #399, S1-S6)."""

from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
SKILL = ROOT / "SKILL.md"
REFERENCES_README = ROOT / "references" / "README.md"
PLUGIN_README = ROOT / "src" / "hermes_a365" / "plugin" / "README.md"
PROTOCOL_SHAPES = ROOT / "references" / "activity-protocol-shapes.md"
ERROR_CODES = ROOT / "references" / "error-codes.md"
SECURITY_MODEL = ROOT / "docs" / "security-model.md"
CLIENT_SECRET_ROTATION = ROOT / "references" / "client-secret-rotation.md"
PATH_A_QUICKSTART = ROOT / "docs" / "quickstart-path-a.md"
PATH_B_QUICKSTART = ROOT / "docs" / "quickstart-path-b.md"
LIVE_RUNBOOK = ROOT / "docs" / "live-tenant.md"

_PATH_A_MILESTONES = (
    "shared-registration",
    "instance-create",
    "gateway-sender-policy",
    "doctor-credential-check",
    "publish-aiteammate",
    "mac-upload-capacity",
    "gateway-tunnel-health",
    "activity-bridge-update-endpoint",
    "verify-teams-reply",
    "stop-cleanup-plan",
)
_PATH_B_MILESTONES = (
    "path-b-environment",
    "shared-registration-consent",
    "bf-app-identity",
    "instance-sender-doctor",
    "gateway-tunnel-before-bot",
    "bot-service-create",
    "arm-teams-reconciliation",
    "publish-copilot-chat",
    "mac-copilot-verify",
    "endpoint-rotate-cleanup",
)
_MILESTONE_IN_RUNBOOK = re.compile(r"^\d+\.\s+\*\*([a-z0-9-]+)\*\*", re.MULTILINE)
_ATX_HEADING = re.compile(r"^#{1,6}\s+.+$", re.MULTILINE)

_H2_SECTION = re.compile(r"^## (.+)$", re.MULTILINE)

_SYNTH_TENANT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_SYNTH_APP_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_SYNTH_OWNER_OID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
_SYNTH_SUBSCRIPTION = "dddddddd-dddd-dddd-dddd-dddddddddddd"
_SYNTH_ARM_BOT = (
    f"/subscriptions/{_SYNTH_SUBSCRIPTION}/resourceGroups/rg-test/providers/"
    "Microsoft.BotService/botServices/test-bot"
)
_INLINE_HERMES_A365 = re.compile(r"`(hermes a365 [^`]+)`")

_BASH_FENCE = re.compile(r"^[ \t]*```bash\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL)
_ANY_FENCE = re.compile(r"^[ \t]*```[\w-]*\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL)


def _section(text: str, heading: str, until: str | None = None) -> str:
    parts = text.split(heading, 1)
    assert len(parts) > 1, f"Missing README section heading: {heading!r}"
    body = parts[1]
    if until is not None:
        until_parts = body.split(until, 1)
        assert len(until_parts) > 1, (
            f"Missing README section end marker: {until!r} after {heading!r}"
        )
        body = until_parts[0]
    return body


def _security_paragraph(text: str, marker: str) -> str:
    parts = text.split(marker, 1)
    assert len(parts) > 1, f"Missing security-model marker: {marker!r}"
    body = parts[1].split("\n## ", 1)[0]
    return marker + body


def test_readme_status_section() -> None:
    text = README.read_text()
    status = _section(text, "## Status", "## What works today")

    assert "releases/latest" in status
    assert "CHANGELOG.md" in status
    pin_sentence = re.compile(
        r"(?:"
        r"v\d+\.\d+\.\d+[^.\n]*latest release"
        r"|"
        r"(?:latest (?:stable )?release|pinned)[^.\n]*v\d+\.\d+\.\d+"
        r")",
        flags=re.I,
    )
    for line in status.splitlines():
        assert pin_sentence.search(line) is None, (
            f"Status must not pin a latest-release version sentence: {line!r}"
        )
    assert "Recent releases" not in text


def test_readme_compatibility_floors_and_gateway_modes() -> None:
    text = README.read_text()
    compat = _section(text, "### Compatibility floors and gateway modes", "## What works today")

    for needle in (
        "v2026.6.19",
        "0.17.0",
        "v2026.9.7",
        "0.21.1",
    ):
        assert needle in compat, needle

    assert "multi-profile" in compat.lower()
    assert "single-profile" in compat.lower()
    assert "retired `false`" in compat
    assert "does **not**" in compat and "persist `true`" in compat
    assert "gateway.standalone: true" in compat
    assert "unsupported_multiplex" in compat

    assert "HERMES_BRIDGE_PORT" in compat
    assert "extra.port" in compat
    assert "3978" in compat
    assert "hermes gateway setup --platform agent365" in compat
    assert "does not move the listener" in compat


def _gateway_mode_multiplex_bullet(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("- **`gateway.multiplex_profiles: true`**"):
            return line
    raise AssertionError("missing gateway.multiplex_profiles: true bullet")


def _gateway_mode_intro_line(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("Hermes gateway reads `gateway.multiplex_profiles`"):
            return line
    raise AssertionError("missing gateway.multiplex_profiles intro line")


def _quickstart_prerequisites_line(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("Supported Python, OS"):
            return line
    raise AssertionError("missing Prerequisites gateway-floors line")


_LIVE_FLOOR_NEEDLES = (
    "v2026.6.19",
    "0.17.0",
    "hermes-runtime-compatibility.md",
    "v2026.4.30",
    "0.12.0",
)


def _assert_live_vs_v1_snapshot(block: str, *, historical_label: bool) -> None:
    for needle in _LIVE_FLOOR_NEEDLES:
        assert needle in block, f"missing {needle!r} in {block[:80]!r}..."
    if historical_label:
        assert "historical **v1.0**" in block and "snapshot" in block
    else:
        assert "**v1.0** snapshot" in block


def test_live_floor_docs_distinguish_matrix_snapshot() -> None:
    """Live gateway floors vs historical v1.0 matrix snapshot (README, quickstarts, SKILL)."""
    readme = README.read_text()
    install = _section(readme, "## Install", "From 1.0.0")
    assert "Live Hermes gateway plugin floors" in install
    for needle in (
        "v2026.6.19",
        "0.17.0",
        "hermes-runtime-compatibility.md",
        "historical snapshot",
        "v2026.4.30",
        "0.12.0",
        "v1.0",
    ):
        assert needle in install, f"README Install missing {needle!r}"

    install_gateway = _section(readme, "## Install", "## Quick start")
    older_idx = install_gateway.index("Older supported Hermes refs")
    older_para = install_gateway[older_idx : install_gateway.find("\n\n", older_idx)]
    assert "and the v1 matrix floors" not in older_para
    _assert_live_vs_v1_snapshot(older_para, historical_label=True)

    path_a = PATH_A_QUICKSTART.read_text()
    path_b = PATH_B_QUICKSTART.read_text()
    skill = SKILL.read_text()

    for label, doc in (("Path A", path_a), ("Path B", path_b)):
        _assert_live_vs_v1_snapshot(
            _quickstart_prerequisites_line(doc),
            historical_label=False,
        )
        _assert_live_vs_v1_snapshot(
            _gateway_mode_intro_line(doc),
            historical_label=True,
        )

        bullet = _gateway_mode_multiplex_bullet(doc)
        assert "v2026.6.19" in bullet
        assert "0.17.0" in bullet
        assert "hermes-runtime-compatibility.md" in bullet
        assert "historical **v1.0** snapshot" in bullet
        assert "plugin-only baseline" not in bullet.lower(), label
        assert "snapshot" in bullet

    prereq_line = next(
        line for line in skill.splitlines() if line.startswith("Live Hermes gateway floors")
    )
    assert "v2026.6.19" in prereq_line
    assert "0.17.0" in prereq_line
    assert "**v1.0** snapshot" in prereq_line
    assert "0.12.0" in prereq_line


def test_readme_what_works_file_consent() -> None:
    text = README.read_text()
    matrix = _section(text, "## What works today", "## Known limitations")
    file_row = next(line for line in matrix.splitlines() if "Teams file attachments" in line)

    assert "fileConsent/invoke" in file_row
    assert "Path A" in file_row
    assert "on Path B only in a personal Teams chat" in file_row
    assert "Copilot Chat / group / channel file sends fall back to text" in file_row
    assert "Path B (`fileConsent/invoke`) only" not in file_row
    assert "docs/SURFACE.md" not in file_row


def test_plugin_readme_pins_busy_session_four_field_phrase() -> None:
    text = PLUGIN_README.read_text(encoding="utf-8")
    busy = _section_by_heading(text, "### Busy-session caveat")
    assert "same sender, conversation, tenant, and session" in busy
    assert (
        "can continue queuing turns when a live owner is proven for that busy session"
        in busy
    )
    assert "every origin, including the same sender, gets" in busy
    assert "retryable HTTP 503 (`origin_busy`) until the session is idle" in busy


def test_readme_pins_busy_session_reaction_wording() -> None:
    text = README.read_text()
    limits = _section(text, "## Known limitations", "## Security model")
    assert "same sender, conversation, tenant, and session" in limits
    assert "every origin, including the same sender, gets" in limits
    assert "`origin_busy` until the session is idle" in limits
    assert "Other senders' reactions record without a turn (HTTP 200)" in limits
    reverted = limits.replace(
        " Other senders' reactions record without a turn (HTTP 200).",
        "",
    )

    def _assert_reaction_busy_wording(section: str) -> None:
        assert "Other senders' reactions record without a turn (HTTP 200)" in section

    _assert_reaction_busy_wording(limits)
    with pytest.raises(AssertionError):
        _assert_reaction_busy_wording(reverted)


def test_readme_known_limitations_invoke_and_busy() -> None:
    text = README.read_text()
    limits = _section(text, "## Known limitations", "## Security model")

    assert "#414" in limits
    assert (
        "queue another turn when a live owner is proven for that busy session"
        in limits
    )
    assert "origin_busy" in limits
    assert "retryable HTTP 503" in limits
    assert "docs/SURFACE.md" in limits
    assert "task/fetch" in limits
    assert "handoff/action" in limits
    assert "message/fetchTask" in limits
    assert "message/submitAction" in limits

    assert "fileConsent/invoke" in limits
    assert "not a `docs/SURFACE.md` registry name" in limits
    file_consent_bullet = re.search(
        r"- \*\*Invoke activities \(Path B\)\.\*\*.*?(?=\n- \*\*|\n## )",
        limits,
        flags=re.S,
    )
    assert file_consent_bullet is not None, (
        "fileConsent invoke bullet missing from Known limitations"
    )
    invoke_limits = file_consent_bullet.group(0)
    assert re.search(r"Path A\s*\(validated Teams 1:1\)", invoke_limits, flags=re.I)
    assert re.search(
        r"Path B only when that registration is used in a\s+personal Teams chat",
        invoke_limits,
        flags=re.I,
    )

    path_b_only_consent = re.search(
        r"fileConsent/invoke[^.\n]*Path B only",
        limits,
        flags=re.I,
    )
    assert path_b_only_consent is None, "fileConsent must not be documented as Path B only"

    intro_table = _section(text, "## Hermes-A365 vs sibling Hermes Teams plugins", "## Status")
    assert "1.27" in intro_table
    assert "1.21 manifest" not in text


def test_readme_open_work_invoke_ownership() -> None:
    text = README.read_text()
    open_work = _section(text, "## Open work", "## License")

    assert "[#21](../../issues/21)" in open_work
    assert "[#174](../../issues/174)" in open_work
    assert "[#81](../../issues/81)" in open_work

    stale_invokes = (
        "InvokeContext",
        "TokenFactory",
        "#18's `InvokeContext`",
        "Once #18's",
    )
    assert not any(s in open_work for s in stale_invokes), (
        "stale #18 prospective routing text in Open work"
    )


def _assert_readme_setup_wizard_symlink_wording(readme_text: str) -> None:
    norm = re.sub(r"\s+", " ", readme_text)
    assert (
        "The current setup wizard no longer creates, repairs or retargets that symlink."
        in norm
    )
    assert "Wizard now creates / repairs" not in norm


def _assert_readme_setup_wizard_no_generated_config_prompt(readme_text: str) -> None:
    norm = re.sub(r"\s+", " ", readme_text)
    assert "the generated-config path, tenant id" not in norm
    assert "The wizard does not read `a365.generated.config.json`." in norm


def test_readme_setup_wizard_does_not_prompt_generated_config_path() -> None:
    text = README.read_text()
    _assert_readme_setup_wizard_no_generated_config_prompt(text)

    reverted = text.replace(
        "19r-a-bis) prompts through tenant id,\n",
        "19r-a-bis) prompts through the generated-config path, tenant id,\n",
    ).replace(
        "\nThe wizard does not read `a365.generated.config.json`. Supply the\n"
        "blueprint app id (`agentBlueprintId`) at its prompt.\n\n",
        "\n",
    )
    with pytest.raises(AssertionError):
        _assert_readme_setup_wizard_no_generated_config_prompt(reverted)


def _assert_wizard_profile_only_doc_currency(
    *,
    readme_text: str | None = None,
    skill_text: str | None = None,
    path_a_text: str | None = None,
) -> None:
    readme = readme_text if readme_text is not None else README.read_text()
    skill = skill_text if skill_text is not None else SKILL.read_text()
    if path_a_text is not None:
        path_a = path_a_text
    else:
        path_a = PATH_A_QUICKSTART.read_text(encoding="utf-8")

    assert "auto-fixers where possible" not in readme
    assert ". ~/.hermes/agents/<slug>/.env" not in skill
    profile_hold = (
        "The started profile must hold A365_TENANT_ID, A365_APP_ID "
        "and A365_BLUEPRINT_CLIENT_SECRET"
    )
    assert profile_hold in skill
    assert "gateway reads that secret only from the active Hermes profile" in skill
    assert ". ~/.hermes/agents/<slug>/.env" not in path_a
    assert "gateway credential source is the active Hermes profile only" in path_a
    assert "The wizard reads no generated configuration and writes no secrets." in path_a


def test_wizard_profile_only_doc_currency() -> None:
    _assert_wizard_profile_only_doc_currency()


def test_wizard_profile_only_doc_currency_fails_on_base_readme() -> None:
    text = README.read_text()
    reverted = text.replace(
        "surfaces drift (orphan slugs). The",
        "surfaces drift (orphan slugs, missing `tenantId` / `clientAppId` in\n"
        "`~/a365.config.json`) with auto-fixers where possible. The",
    )
    with pytest.raises(AssertionError):
        _assert_wizard_profile_only_doc_currency(readme_text=reverted)


def test_readme_setup_wizard_no_xdg_symlink_repair() -> None:
    text = README.read_text()
    _assert_readme_setup_wizard_symlink_wording(text)

    reverted = text.replace(
        "in v0.4.0 (slice 19r-bis), which made the wizard create / repair a\n"
        "  symlink at `~/.config/a365/a365.generated.config.json`. The current\n"
        "  setup wizard no longer creates, repairs or retargets that symlink.",
        "in v0.4.0 (slice 19r-bis). Wizard now creates / repairs a\n"
        "  symlink at `~/.config/a365/a365.generated.config.json` pointing\n"
        "  at the operator's `A365_GENERATED_CONFIG_PATH`.",
    )
    with pytest.raises(AssertionError):
        _assert_readme_setup_wizard_symlink_wording(reverted)


def test_security_model_rejects_stale_inbound_and_cache_claims() -> None:
    text = SECURITY_MODEL.read_text()
    stale = (
        "Microsoft signs inbound connector traffic",
        "produce offline",
        "Capacity and TTL are operator-tunable",
        "one cached token serves all conversations on the process",
        "forwards each validated activity",
    )
    hits = [s for s in stale if s in text]
    assert not hits, f"stale security-model wording: {hits!r}"


def test_security_model_bearer_body_and_idempotency_wording() -> None:
    text = SECURITY_MODEL.read_text()
    assert "bearer JWT" in text
    assert "unsigned" in text and "activity JSON body" in text
    assert "resolve once under the operator" in text
    assert "az login" in text
    assert (
        "gateway plugin enforces sender allowlist policy only from the active hermes"
        in text.lower()
    )
    assert "does not read per-agent" in text.lower()
    assert "profile secret snapshot" in text.lower()

    allowlist_resolve = next(line for line in text.splitlines() if "allowlist resolve" in line)
    assert "display names" not in allowlist_resolve.lower()
    assert re.search(r"\bUPN\b", allowlist_resolve)
    assert "`mail`" in allowlist_resolve or "mail" in allowlist_resolve
    assert "Entra object IDs" in allowlist_resolve
    assert "az rest" in allowlist_resolve

    gateway = _security_paragraph(text, "**Gateway plugin**")
    assert "extra.idempotency_max_entries" in gateway
    assert "DEFAULT_IDEMPOTENCY_TTL_SECONDS" in gateway
    assert "3,600" in gateway or "3600" in gateway


def test_security_model_pins_busy_session_origin_admission() -> None:
    text = SECURITY_MODEL.read_text()
    busy = _security_paragraph(text, "**Busy-session origin admission.**")
    assert "While a Hermes session key is busy," in busy
    assert "new ordinary messages must present the same proven turn authority tuple" in busy
    assert (
        "as the work already holding that key when a live owner is proven for that key"
        in busy
    )
    assert "every origin, including the same sender, receives HTTP 503" in busy
    assert "until the session is idle" in busy
    assert "HTTP 503" in busy and "origin_busy" in busy
    assert "Other senders' reactions record without a turn (HTTP 200)" in busy
    reverted = text.replace(
        " Other senders' reactions record without a turn (HTTP 200).",
        "",
    )
    reverted_busy = _security_paragraph(reverted, "**Busy-session origin admission.**")

    def _assert_reaction_busy_wording(section: str) -> None:
        assert "Other senders' reactions record without a turn (HTTP 200)" in section

    _assert_reaction_busy_wording(busy)
    with pytest.raises(AssertionError):
        _assert_reaction_busy_wording(reverted_busy)


def test_readme_operator_paths_and_public_helpers() -> None:
    """S4: README quickstart, operator setup, CLI sketch, secrets-at-rest chain."""
    text = README.read_text()
    quick = _section(text, "## Quick start", "### Quick start — Path B")
    path_b = _section(
        text,
        "### Quick start — Path B (Custom Engine Agent / Copilot Chat)",
        "## Operator setup",
    )
    operator = _section(text, "## Operator setup", "## Upgrade and semver policy")
    subcmd = _section(text, "## Subcommand reference", "## Open work")
    secrets = _section(text, "### Secrets at rest", "### Inbound webhook accepted residuals")

    assert "docs/quickstart-path-a.md" in quick
    assert "docs/quickstart-path-b.md" in quick
    assert "dated supplementary" in quick
    assert "(not canonical)" in quick
    assert "canonical end-to-end walkthrough" not in quick

    assert "**Linux**" in quick and "count is 1" in quick
    assert "Windows is not supported" in quick
    assert "Linux / Windows" not in quick

    assert "test -f a365.config.json || cp" in quick
    assert "when absent" in quick

    assert "plan:" in quick.lower() or "without --apply" in quick.lower()
    assert "--m365 --apply" in quick
    assert "AADSTS90094" in quick
    assert "agentBlueprintClientSecret" in quick

    assert "Path A publish" in quick
    assert '--tenant-id "<tenant-guid>" --aiteammate --apply' in quick

    assert re.search(r"^hermes gateway run\b", quick, flags=re.M)
    assert "hermes gateway run --profile inbox-helper" not in quick
    assert "gateway.standalone" in quick
    assert "activity-bridge serve" in quick
    assert "HERMES_BRIDGE_WEBHOOK" in quick
    assert "debug / no Hermes harness" not in quick
    assert "alternative" in quick.lower()
    assert re.search(r"^hermes a365 activity-bridge serve", quick, flags=re.M) is None, (
        "activity-bridge serve must be commented alternative, not a sequential runnable step"
    )

    assert "confirm reachability" in quick.lower() or "/healthz" in quick
    assert quick.index("hermes gateway run") < quick.index("update-endpoint")

    path_a_bash = quick.split("```bash", 1)[1].split("```", 1)[0]
    assert "A365_TENANT_ID" in path_a_bash and "A365_APP_ID" in path_a_bash
    assert path_a_bash.index("A365_TENANT_ID") < path_a_bash.index("hermes a365 consent")
    assert path_a_bash.index("A365_APP_ID") < path_a_bash.index("hermes a365 instance create")
    assert "a365.generated.config.json" in path_a_bash
    assert "agentBlueprintId" in path_a_bash

    aad_resume = re.search(
        r"^#\s*hermes a365 consent\b.*register\b.*--m365 --apply",
        path_a_bash,
        flags=re.M,
    )
    assert aad_resume is not None, (
        "AADSTS90094 resume must be commented with consent before register --apply"
    )
    after_aad = path_a_bash[path_a_bash.index("AADSTS90094") :]
    assert after_aad.index("consent") < after_aad.index("--m365 --apply")
    assert re.search(r"^hermes a365 consent\b", path_a_bash, flags=re.M) is None, (
        "consent must not be an unconditional runnable step"
    )

    assert "--kinds instance,blueprint" in quick
    path_a_cleanup_lines = [
        line.strip()
        for line in path_a_bash.splitlines()
        if line.strip().startswith("hermes a365 cleanup")
    ]
    assert len(path_a_cleanup_lines) == 1
    cleanup_cmd = path_a_cleanup_lines[0].replace("\\", "").strip()
    assert "--kinds instance,blueprint" in cleanup_cmd
    assert "--apply" not in cleanup_cmd
    assert "--confirm-bot-target" not in cleanup_cmd
    assert "--confirm-legacy-binding" in quick

    assert "docs/quickstart-path-b.md" in path_b
    assert "```bash" not in path_b
    assert "bot-service create" in path_b
    assert "AADSTS90094" in path_b
    assert "hermes a365 consent` then re-run `register --apply`" in path_b
    assert "manifest.zip" not in path_b

    assert "bridge.pid" in operator
    assert "rendered client reply" in operator.lower()
    assert "operator-initiated" in operator.lower() or "your own `az login`" in operator
    assert "offline `allowlist resolve`" not in operator
    assert "active Hermes profile scope" in operator
    assert "read per-agent" in operator.lower() and "gateway does not" in operator.lower()
    assert "profile secret snapshot" in operator.lower()
    assert ". ~/.hermes/agents/<slug>/.env" not in operator
    assert ". ~/.hermes/agents/" not in text
    assert re.search(
        r"^\s*\.\s+~/.hermes/agents/[^\s]+\.env",
        text,
        flags=re.M,
    ) is None

    assert "hermes-a365 allowlist resolve" in subcmd
    for verb in ("create", "enable-channel", "update-endpoint", "cleanup", "verify"):
        assert f"bot-service {verb}" in subcmd, f"missing bot-service {verb} in CLI sketch"
    assert "--app-version" in subcmd
    assert "--confirm-legacy-binding" in subcmd
    assert "python -m hermes_a365.keychain" in subcmd
    assert "reference-only" in subcmd
    assert "internal helpers" not in subcmd.lower()

    assert "Gateway (compact chain):" in secrets
    assert "A365_BLUEPRINT_CLIENT_SECRET" in secrets
    assert "active Hermes profile only" in secrets


def test_readme_bot_service_cli_create_and_verify_flags() -> None:
    """README bot-service create/verify CLI sketch matches bot_service.build_parser()."""
    text = README.read_text()
    subcmd = _section(text, "## Subcommand reference", "## Open work")

    create_lines = [
        line.strip()
        for line in subcmd.splitlines()
        if line.strip().startswith("hermes a365 bot-service create")
    ]
    assert len(create_lines) == 1, create_lines
    create_line = create_lines[0]
    assert "--resource-group" in create_line
    assert "--endpoint" in create_line

    verify_lines = [
        line.strip()
        for line in subcmd.splitlines()
        if line.strip().startswith("hermes a365 bot-service verify")
    ]
    assert len(verify_lines) == 1, verify_lines
    assert "--human" not in verify_lines[0]
    assert "--directline-probe" in verify_lines[0]


def test_readme_security_model_section_s2() -> None:
    text = README.read_text()
    section = _section(
        text,
        "## Security model",
        "### Secrets at rest",
    )
    assert "SECURITY.md" in section
    assert "docs/security-model.md" in section
    assert "bearer JWT" in section
    assert "unsigned" in section
    assert "secret-inventory-and-storage" in section or "secret-storage procedure" in section
    assert "D24 credential handoff" in section
    assert "A365_BLUEPRINT_CLIENT_SECRET" in section

    residuals = _section(text, "### Inbound webhook accepted residuals (#86)", "## What is A365?")
    assert "per-delivery" in residuals.lower() or "per-sender" in residuals.lower()
    assert "3,600" in residuals or "3600" in residuals
    assert "genuine subsequent delivery" in residuals
    assert "dedupe scenario" in residuals or "that dedupe" in residuals
    assert "F7" in residuals
    assert "bypasses message dedupe for invoke" in residuals
    assert '{"status":"duplicate"}' in residuals
    assert "secondary `serve`" in residuals
    assert "empty invoke ack" in residuals
    blanket = re.search(
        r"unsigned.?body[^.\n]{0,80}guarantee",
        residuals,
        flags=re.I,
    )
    assert blanket is None or "not a blanket" in residuals.lower()


def test_readme_secrets_at_rest_s3() -> None:
    text = README.read_text()
    security = _section(
        text,
        "## Security model",
        "### Secrets at rest",
    )
    assert "auto-recover-secret" in security.lower()
    assert "microsoft#408" in security.lower()
    assert "provider" in security.lower()
    sec_lower = security.lower()
    assert "deliberate" in sec_lower and "provider" in sec_lower
    assert "provider store is also empty" in sec_lower

    section = _section(
        text,
        "### Secrets at rest",
        "### Inbound webhook accepted residuals (#86)",
    )
    assert "secret-inventory-and-storage" in section
    assert "references/client-secret-rotation.md" in section
    assert "0600" in section
    assert "HERMES_A365_ALLOW_INSECURE_MACOS_KEYCHAIN_CLI=1" in section
    assert "stale plaintext" in section.lower()
    assert "newer keychain" in section.lower()
    assert "restart" in section.lower() or "reconnect" in section.lower()
    assert "deprecated" in section.lower() and "extra" in section.lower()
    assert "A365_BF_CLIENT_SECRET" in section
    assert "activity-bridge serve" in section and "verify" in section
    assert "a365.generated.config.json" in section
    for line in section.splitlines():
        if "register --apply" in line.lower():
            assert "not via" in line.lower() or "not general" in line.lower(), line
    assert "| Runtime | Identity |" not in section, "precedence table belongs in security-model.md"


def test_security_model_secrets_storage_and_rotation_s3() -> None:
    text = SECURITY_MODEL.read_text()
    secrets = _security_paragraph(text, "## Secret inventory and storage")
    rotation = _security_paragraph(text, "## Rotation and reporting")

    for row in (
        "| Gateway plugin | Path A blueprint |",
        "| Gateway plugin | Path B BF |",
        "| `activity-bridge serve` / `verify` | Path A blueprint |",
        "| `activity-bridge serve` / `verify` | Path B BF |",
    ):
        assert row in secrets, row

    assert (
        "| Gateway plugin | Path A blueprint | Active Hermes profile "
        "`A365_BLUEPRINT_CLIENT_SECRET` only |"
    ) in secrets
    assert (
        "| Gateway plugin | Path B BF | Active Hermes profile "
        "`A365_BF_CLIENT_SECRET` only |"
    ) in secrets
    assert "a365.generated.config.json` only (not operator `.env`)" in secrets
    assert "Per-agent `~/.hermes/agents/<slug>/.env`" in secrets

    for needle in (
        "0600",
        "HERMES_A365_ALLOW_INSECURE_MACOS_KEYCHAIN_CLI=1",
        "stale plaintext overrides newer keychain",
        "instance create",
        "Microsoft#408",
        "config.yaml",
        "not on `gateway.extra`",
    ):
        assert needle in secrets, needle
    assert "instance create --apply` copies BF values" in secrets
    assert "not blueprint" in secrets.lower()

    msal_lines = [line for line in secrets.splitlines() if "MSAL token cache" in line]
    assert len(msal_lines) == 1
    assert "DPAPI" not in msal_lines[0]
    blueprint_lines = [
        line for line in secrets.splitlines() if line.startswith("| Blueprint client id + secret |")
    ]
    assert len(blueprint_lines) == 1
    assert "DPAPI" in blueprint_lines[0]
    assert "v1-compatibility-matrix.md" in blueprint_lines[0]

    assert "references/client-secret-rotation.md" in rotation

    assert "not general `register --apply`" in rotation.lower() or (
        "not general" in rotation and "register --apply" in rotation
    )


def _norm_gateway_doc_text(text: str) -> str:
    """Lowercase doc bodies for banned-phrase scans (strip comment/hash prefixes)."""
    chunks: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            stripped = stripped.lstrip("#").strip()
        chunks.append(stripped)
    return re.sub(r"\s+", " ", " ".join(chunks)).lower()


def _assert_plugin_readme_gateway_scoped_secrets(text: str) -> None:
    assert "Gateway secrets (separate from vendor setup; Hermes owns them per profile):" in text
    assert "A365_BLUEPRINT_CLIENT_SECRET` (required, Path A)" in text
    assert "A365_BF_CLIENT_SECRET` (optional, Path B; set together with `A365_BF_APP_ID`)" in text
    assert "masked Hermes credential settings" in text
    assert (
        "Generated configuration, YAML `extra` secrets and vendor keychain entries are not "
        "gateway sources."
    ) in text
    assert "Deprecated gateway `extra` credential keys" in text
    deprecated_line = next(
        line
        for line in text.splitlines()
        if line.startswith("`blueprint_client_secret`, `bf_client_secret`")
    )
    assert "`generated_config_path`" in deprecated_line
    required_env_list = text.split(
        "`register --apply` + `instance create --apply` flow):\n\n", 1
    )[1].split("\n\nGateway secrets (separate from vendor setup;", 1)[0]
    assert "A365_BLUEPRINT_CLIENT_SECRET" not in required_env_list
    assert "A365_BF_CLIENT_SECRET" not in required_env_list
    assert "populate them)" not in text


def test_plugin_readme_pins_gateway_scoped_secrets() -> None:
    """C3: plugin README documents scoped gateway secrets and deprecated extras."""
    text = PLUGIN_README.read_text(encoding="utf-8")
    _assert_plugin_readme_gateway_scoped_secrets(text)
    assert "Copilot-to-Teams continuations are refused" in text
    assert "Copilot-to-Teams continuations are refused, rather than merged, when either" in text
    assert "conversation is busy" in text
    assert "origin_busy" in text
    assert "Other senders' reactions record without a turn (HTTP 200)" in text
    assert "HTTP 200" in text

    reverted = text.replace(
        "Gateway secrets (separate from vendor setup; Hermes owns them per profile):\n"
        "- `A365_BLUEPRINT_CLIENT_SECRET` (required, Path A)\n"
        "- `A365_BF_CLIENT_SECRET` (optional, Path B; set together with `A365_BF_APP_ID`)\n"
        "Set them through the masked Hermes credential settings for the active profile.\n"
        "Generated configuration, YAML `extra` secrets and vendor keychain entries are not "
        "gateway sources.\n\n",
        "",
    )
    with pytest.raises(AssertionError):
        _assert_plugin_readme_gateway_scoped_secrets(reverted)


def test_gateway_credentials_scope_rejects_provider_fill_on_miss_docs() -> None:
    """C2: gateway docs must not claim keychain/provider fill-on-miss for the gateway."""
    security = SECURITY_MODEL.read_text()
    readme = README.read_text()
    rotation = CLIENT_SECRET_ROTATION.read_text()
    plugin_readme = PLUGIN_README.read_text(encoding="utf-8")
    keychain_py = (ROOT / "src" / "hermes_a365" / "keychain.py").read_text()
    activity_bridge_py = (ROOT / "src" / "hermes_a365" / "activity_bridge.py").read_text()
    render_env_py = (ROOT / "src" / "hermes_a365" / "render_instance_env.py").read_text()
    secrets = _security_paragraph(security, "## Secret inventory and storage")
    readme_security = _section(readme, "## Security model", "### Secrets at rest")
    secrets_at_rest = _section(
        readme,
        "### Secrets at rest",
        "### Inbound webhook accepted residuals (#86)",
    )

    banned = (
        "keychain on miss",
        "same fill-on-miss contract",
        "os secret store your gateway uses",
        "wired into both runtimes",
        'cfg["env / keychain / gateway extra"]',
        "the same two-tier resolution the runtimes do",
        "on the gateway that read happens inside the",
        "because the gateway needs that per-agent",
    )
    doc_corpus = {
        "security-model": _norm_gateway_doc_text(security),
        "rotation": _norm_gateway_doc_text(rotation),
        "readme": _norm_gateway_doc_text(readme),
        "plugin-readme": _norm_gateway_doc_text(plugin_readme),
        "keychain": _norm_gateway_doc_text(keychain_py),
        "activity-bridge": _norm_gateway_doc_text(activity_bridge_py),
        "render-instance-env": _norm_gateway_doc_text(render_env_py),
    }
    for phrase in banned:
        for label, body in doc_corpus.items():
            assert phrase not in body, f"{phrase!r} in {label}"

    keychain_norm = doc_corpus["keychain"]
    assert (
        "an un-timed `security`/`secret-tool` call that hangs"
        in keychain_norm
    )
    _timeout_comment = (
        "# credential read (the secrets provider). An un-timed "
        "`security`/`secret-tool` call that hangs\n"
    )
    reverted_keychain = keychain_py.replace(
        _timeout_comment,
        "# credential read (the secrets provider). An untimed "
        "security secret-tool call that hangs\n",
    )
    with pytest.raises(AssertionError):
        assert (
            "an un-timed `security`/`secret-tool` call that hangs"
            in _norm_gateway_doc_text(reverted_keychain)
        )

    readme_lower = readme.lower()
    assert "wired into both runtimes" not in readme_lower
    assert "keychain option for non-gateway" in readme_lower
    assert "for non-gateway runtimes, the two-tier read" in readme_lower
    assert "on non-gateway runtimes **stale plaintext beats" in secrets_at_rest
    assert "probe_provider" in readme_lower
    assert "gateway adapter does not use it" in readme_lower

    d24 = readme_security.split("**D24 credential handoff.**", 1)[-1]
    assert "or follow" not in d24.split("Deliberate inbound", 1)[0]

    assert "miss fails" in secrets.lower()
    assert "no provider lookup" in secrets.lower()
    assert "Gateway profile-scoped credentials (miss fails)" in secrets
    secret_inventory = _section(
        security, "## Secret inventory and storage", "**Gateway profile-scoped"
    )
    for line in secret_inventory.splitlines():
        if line.startswith("| Blueprint client") or line.startswith("| BF app id"):
            assert "`extra`" not in line
    assert (
        "profile-scoped `a365_blueprint_client_secret` and `a365_bf_client_secret` only"
        in security.lower()
    )
    assert "serve keychain or provider" in security.lower()
    assert "on non-gateway runtimes, provider-backed null" in security.lower()
    readme_sec_lower = readme_security.lower()
    assert "keychain-only storage" in readme_sec_lower
    assert "does not read" in readme_sec_lower and "keychain-only" in readme_sec_lower
    assert secrets_at_rest.strip().startswith("For `activity-bridge serve`")
    assert "Gateway (compact chain):" in secrets_at_rest
    rot_compact = re.sub(r"\s+", " ", rotation)
    assert "gateway reads only this scoped credential" in rot_compact
    assert "A365_BF_CLIENT_SECRET" in rotation

    assert (
        "profile-scoped `A365_BLUEPRINT_CLIENT_SECRET` and `A365_BF_CLIENT_SECRET` only"
        in security
    )
    assert "gateway adapter enforces `0600` on the active profile `.env`" in secrets.lower()
    assert "activity-bridge` enforces `0600` on generated config" in secrets.lower()

    assert "adapter does not consult the keychain" in keychain_py.lower()
    keychain_lower = keychain_py.lower()
    assert "deprecated migration" in keychain_lower and "leftover" in keychain_lower
    secrets_provider_py = (ROOT / "src" / "hermes_a365" / "secrets_provider.py").read_text()
    assert "does **not** call this provider" in secrets_provider_py
    render_env_py = (ROOT / "src" / "hermes_a365" / "render_instance_env.py").read_text()
    assert "standalone ``activity-bridge serve``" in render_env_py
    assert "not the gateway adapter" in render_env_py.lower()
    instance_create_py = (ROOT / "src" / "hermes_a365" / "instance_create.py").read_text()
    assert "non-gateway consumers" in instance_create_py
    assert "chiefly standalone ``activity-bridge serve``" in instance_create_py
    assert "The gateway adapter" in instance_create_py
    assert "never reads per-agent ``.env`` files" in instance_create_py
    doctor_py = (ROOT / "src" / "hermes_a365" / "doctor.py").read_text()
    assert "gateway credentials are present in the Hermes profile `.env`" in doctor_py
    assert "coverage is judged only from the profile `.env`" in doctor_py
    assert "load_generated_config" not in doctor_py
    assert "### Gateway (Hermes plugin)" in rotation
    assert "Standalone ``activity-bridge serve``" in rotation
    assert "judges gateway credential coverage" in rotation
    assert "using only secrets in the active Hermes profile" in rotation
    assert "Tenant, app and BF app IDs may still come from ``extra``" in rotation
    restart_step = "Restart ``activity-bridge serve`` or re-run ``verify``"
    cleanup = "remove superseded Entra password entries after traffic succeeds"
    blueprint_standalone = rotation.split(
        "## Blueprint (agent identity) client secret", 1
    )[1].split("## Path B Bot Framework client secret", 1)[0]
    path_b_standalone = rotation.split("## Path B Bot Framework client secret", 1)[1].split(
        "## Verification", 1
    )[0]
    serve_profile_banned = (
        "when that is your standalone anchor",
        "mirror the value in the profile",
    )
    for standalone in (blueprint_standalone, path_b_standalone):
        assert restart_step in standalone
        assert cleanup in standalone
        for phrase in serve_profile_banned:
            assert phrase not in standalone
    assert rotation.endswith("\n")
    assert not rotation.endswith("\n\n")
    activity_bridge_py = (ROOT / "src" / "hermes_a365" / "activity_bridge.py").read_text()
    assert "activity-bridge serve uses" in activity_bridge_py


def _skill_section(heading: str, *, until: str = "### ") -> str:
    text = SKILL.read_text(encoding="utf-8")
    parts = text.split(heading, 1)
    assert len(parts) > 1, f"Missing SKILL section {heading!r}"
    body = parts[1]
    if until in body:
        body = body.split(until, 1)[0]
    return body


def test_skill_s5_idempotency_and_doctor_inventory() -> None:
    """S5: SKILL doctor/idempotency wording matches doctor.run_all_probes()."""
    core = _skill_section("## Core procedures", until="### `hermes a365 license")
    doctor = _skill_section("### `hermes a365 doctor`", until="### `hermes a365 license")

    assert "Repeated invocation converges to the same state" not in core
    assert "operation-specific" in core.lower() or "permission-step markers" in core
    assert "--app-version" in core

    doctor_lower = doctor.lower()
    for needle in (
        ".net",
        "file-transfer",
        "bot service",
        "client-secret expiry",
        "--no-network",
        "agent-instance",
        "signed in",
    ):
        assert needle in doctor_lower, needle
    assert "network probe is omitted" in doctor_lower or "network probe" in doctor_lower
    assert "skipped; --no-network" in doctor
    assert "stop after local sidecar" in doctor_lower or "local sidecar" in doctor_lower


def test_skill_s5_publish_status_and_verification() -> None:
    """S5: publish/status/verification blocks match publish.py + status.collect_status()."""
    publish = _skill_section("### `hermes a365 publish", until="### `hermes a365 status")
    status = _skill_section("### `hermes a365 status", until="### `hermes a365 cleanup")
    verify = _skill_section("## Verification checklist", until="## One-shot recipes")

    for flag in ("--manifest-id", "--app-version", "copilot-chat-publish.json", ".zip"):
        assert flag in publish, flag
    publish_lower = publish.lower()
    assert "no matching local" in publish_lower or "no copilot chat publish record" in publish_lower
    assert "required" in publish_lower
    assert "auto-bump" in publish_lower or "auto-bumps" in publish_lower
    assert "strictly greater" in publish_lower
    assert "lastappversion" in publish_lower.replace("_", "") or "lastAppVersion" in publish
    assert "Four components only" not in status
    for row in (
        "bot_service",
        "client_secret_expiry",
        "short-circuit",
        "retrieval",
        "heuristic",
        "not Microsoft Graph delegated-grant proof",
    ):
        assert row.lower() in status.lower() or row in status, row

    assert "Adaptive Card from the agent" not in verify
    assert "visible rendered answer" in verify.lower()
    assert "all enabled probes are clear" in verify.lower() or "exits 0 when" in verify
    assert "blueprint_scopes ok" in verify


def test_skill_s5_bridge_bot_service_attachments_recipes() -> None:
    """S5: bridge auth, bot-service verbs, attachments, and operator recipes."""
    text = SKILL.read_text(encoding="utf-8")
    bridge = _skill_section("### `hermes a365 activity-bridge`", until="## Conflict resolution")
    recipes = _skill_section("## One-shot recipes", until="\n---\n")

    assert "Validates inbound activities as **AAD-v2**" not in bridge
    assert "validate_inbound_jwt_bf" in bridge or "BF connector issuer" in bridge
    assert "user-FIC" in bridge
    assert "hermes_responder" in bridge and "reference-only" in bridge
    assert "bot-service update-endpoint" in bridge
    assert "#140" in bridge
    assert "--dry-run" in bridge
    assert "does not" in bridge.lower() or "without cleanup" in bridge.lower()
    assert "delete/recreate" not in bridge.lower()
    assert "Falling back" not in bridge

    assert "enable-channel" in bridge
    assert "one non-streaming `send_reply`" not in bridge
    assert "informative-stream" in bridge
    assert "--directline-probe" in bridge

    assert "fileConsent/invoke" in text
    assert "Teams personal 1:1" in text
    assert "categorically excluded" not in text.lower()

    assert "--tenant-id" in recipes and "--m365" in recipes
    assert "AADSTS90094" in recipes
    assert "activity-bridge update-endpoint" in recipes
    assert "--profile" in recipes or "HERMES_PROFILE" in recipes
    assert "--purge-orphans" in recipes
    assert "--confirm-orphan" in recipes
    assert "re-uploads the zip" not in recipes.lower()
    assert "copilot-chat" in recipes.lower() or "--aiteammate" in recipes

    bootstrap = recipes.split("### Bootstrap a single agent on a clean tenant", 1)[1]
    bootstrap = bootstrap.split("### Re-target", 1)[0]
    bootstrap_block = bootstrap.split("```", 2)[1]
    assert "agentBlueprintId" in bootstrap_block
    assert "chmod 600" in bootstrap_block
    assert bootstrap_block.index("hermes gateway run") < bootstrap_block.index(
        "activity-bridge update-endpoint"
    )
    assert "Add instance" in bootstrap_block
    aad_resume = re.search(
        r"^#\s*.*consent.*register\b.*--m365 --apply",
        bootstrap_block,
        flags=re.M | re.I,
    )
    assert aad_resume is not None, (
        "AADSTS90094 resume must be a commented consent+register sequence"
    )
    assert re.search(r"^hermes a365 consent\b", bootstrap_block, flags=re.M) is None

    retarget = recipes.split("### Re-target an existing OpenClaw-on-A365 agent at Hermes", 1)[1]
    retarget = retarget.split("### Decommission", 1)[0]
    assert "gateway" in retarget.lower()
    assert "bot-service update-endpoint" in retarget
    assert "create --agent-name" in bridge
    assert "--resource-group" in bridge
    assert "without `--human`" in bridge


def _is_comment_only_line(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _parse_complete_commands(markdown: str) -> list[str]:
    commands: list[str] = []
    for match in _ANY_FENCE.finditer(markdown):
        block = match.group(1)
        current: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.rstrip()
            if _is_comment_only_line(line):
                if current:
                    commands.append(" ".join(current))
                    current = []
                continue
            stripped = line.strip()
            if stripped.endswith("\\"):
                current.append(stripped[:-1].strip())
            else:
                current.append(stripped)
                commands.append(" ".join(current))
                current = []
        if current:
            commands.append(" ".join(current))
    return commands


def _substitute_path_a_placeholders(command: str) -> str:
    return (
        command.replace("<display-name>", "Test Agent")
        .replace("<tenant-id>", _SYNTH_TENANT)
        .replace("<tenant-guid>", _SYNTH_TENANT)
        .replace("<subscription-id>", _SYNTH_SUBSCRIPTION)
        .replace("<slug>", "inbox-helper")
        .replace("<owner-email>", "owner@contoso.com")
        .replace("<owner-aad-id>", _SYNTH_OWNER_OID)
        .replace("<tunnel-host>", "tunnel.example.com")
        .replace("<new-tunnel>", "tunnel.example.com")
        .replace("<tunnel>", "tunnel.example.com")
        .replace("<rg>", "rg-test")
        .replace("<bf-app-id>", _SYNTH_APP_ID)
        .replace("<azure-bot-name>", "test-bot")
        .replace("<arm-resource-id>", _SYNTH_ARM_BOT)
        .replace("<X.Y.Z>", "1.0.0")
        .replace("<agentBlueprintId-from-generated-config>", _SYNTH_APP_ID)
        .replace("<n>", "3")
    )


def _extract_inline_hermes_a365_commands(text: str) -> list[str]:
    return _INLINE_HERMES_A365.findall(text)


def _assert_path_b_inline_command_flags(text: str) -> None:
    inline = _extract_inline_hermes_a365_commands(text)
    create_cmds = [c for c in inline if " bot-service create " in f" {c} "]
    assert len(create_cmds) == 1, create_cmds
    create = create_cmds[0]
    for flag in (
        "--agent-name",
        "--resource-group",
        "--endpoint",
        "--tenant-id",
        "--subscription-id",
        "--appid",
        "--bot-name",
        "--apply",
    ):
        assert flag in create, f"missing {flag!r} in backticked create command"

    enable_cmds = [c for c in inline if " bot-service enable-channel " in f" {c} "]
    assert len(enable_cmds) == 1, enable_cmds
    enable = enable_cmds[0]
    for flag in ("--agent-name", "--channel", "--confirm-bot-target", "--apply"):
        assert flag in enable, f"missing {flag!r} in backticked enable-channel command"

    publish_cmds = [c for c in inline if " publish " in f" {c} " and "--copilot-chat" in c]
    assert len(publish_cmds) == 1, publish_cmds
    publish = publish_cmds[0]
    for flag in (
        "--agent-name",
        "--bot-id",
        "--tenant-id",
        "--app-version",
        "--apply",
    ):
        assert flag in publish, f"missing {flag!r} in backticked copilot-chat publish command"


def _build_plugin_parent_parser() -> argparse.ArgumentParser:
    from hermes_a365.plugin import cli as plugin_cli

    parent = argparse.ArgumentParser(prog="hermes")
    subs = parent.add_subparsers(dest="cmd")
    a365_p = subs.add_parser("a365")
    plugin_cli.register_cli(a365_p)
    return parent


def _parse_hermes_a365_argv(command: str) -> argparse.Namespace:
    parts = shlex.split(_substitute_path_a_placeholders(command))
    assert parts[:2] == ["hermes", "a365"], command
    return _build_plugin_parent_parser().parse_args(parts[1:])


def test_path_a_reconciles_deferred_registration_before_publish() -> None:
    """S6: Path A quickstart matches register/consent/publish/cleanup contracts."""
    text = PATH_A_QUICKSTART.read_text(encoding="utf-8")
    lower = text.lower()

    assert "gateway.multiplex_profiles" in text
    assert "unset" in lower
    false_default_claims = (
        "`gateway.multiplex_profiles: false` is the single-agent default",
        "default (`false`)",
        "unset / `false`",
    )
    assert not any(claim in text for claim in false_default_claims)

    assert "test -f a365.config.json || cp" in text
    assert "when absent" in lower or "preserve" in lower
    assert "merges derived nonempty" in lower or ("merge" in lower and "a365.config.json" in text)
    assert "yes y |" not in text
    assert "a365 setup requirements" in text
    assert "interactively" in lower

    assert "Plan first" in text or "plan first" in lower
    assert "without `--apply`" in text or "no `--apply`" in lower
    register_section = text.split("## Register blueprint", 1)[1].split("## Create local", 1)[0]
    assert register_section.index("```bash") < register_section.rindex("--apply")

    assert "Before the MCP / Bot permission steps run" not in text
    assert "without an intervening pause" in lower or "no documented pause" in lower

    assert "~/.hermes/agents/<slug>/.env" in text
    assert "--update-permissions" in text
    assert "unowned" in lower and "stop" in lower

    env_block = next(
        block
        for block in _BASH_FENCE.findall(text)
        if "A365_TENANT_ID" in block and "chmod 600" in block
    )
    assert env_block.index("chmod 600") < env_block.index("A365_TENANT_ID")

    recovery_heading = "**Deferred admin consent (`AADSTS90094`).**"
    assert recovery_heading in register_section
    recovery_pos = register_section.index(recovery_heading)
    pre_recovery = register_section[:recovery_pos]
    parent_env_heading = "**Parent `~/.hermes/.env`"
    assert parent_env_heading in pre_recovery
    happy_path_slice = pre_recovery[pre_recovery.index(parent_env_heading) :]
    happy_consent_cmds = [
        c for c in _parse_complete_commands(happy_path_slice) if c.startswith("hermes a365 consent")
    ]
    assert happy_consent_cmds, (
        "expected fenced hermes a365 consent in happy-path C1.1 flow "
        "(after parent ~/.hermes/.env, before AADSTS90094 recovery)"
    )
    assert happy_path_slice.index("chmod 600") < happy_path_slice.index("hermes a365 consent")
    for command in happy_consent_cmds:
        _parse_hermes_a365_argv(command)

    assert "AADSTS90094" in text
    assert "re-run the same tenant-pinned" in lower or "same tenant-pinned" in lower
    recovery_section = register_section[recovery_pos:]
    assert "agentBlueprintId" in recovery_section and "stop" in recovery_section.lower()
    recovery_cmds = [
        c for c in _parse_complete_commands(recovery_section) if c.startswith("hermes a365")
    ]
    consent_cmds = [c for c in recovery_cmds if " consent " in f" {c} "]
    register_rerun_cmds = [c for c in recovery_cmds if c.startswith("hermes a365 register")]
    assert consent_cmds, "expected fenced hermes a365 consent in AADSTS90094 recovery"
    assert register_rerun_cmds, "expected fenced hermes a365 register rerun in recovery"
    for command in consent_cmds + register_rerun_cmds:
        _parse_hermes_a365_argv(command)
    assert all("--tenant-id" in c and "--apply" in c for c in register_rerun_cmds)

    assert "slugify(<display-name>)" in text
    d24_block = register_section.split("**Reconcile before publication**", 1)[0]
    assert "**Secrets at rest**" in d24_block
    assert "Security model" not in d24_block
    assert "only after" in d24_block.lower() and "apply completes" in d24_block.lower()

    assert "AA_INSTANCE_ID" in text
    assert "do not print secret" in lower or "without printing" in lower

    publish_cmds = [
        c for c in _parse_complete_commands(text) if c.startswith("hermes a365 publish")
    ]
    assert publish_cmds and all("--aiteammate" in c and "--tenant-id" in c for c in publish_cmds)

    assert "upload custom agent" in lower or "upload the zip" in lower
    assert "frontier" in lower and "add instance" in lower
    assert "A365_AGENT_IDENTITY_IDS" in text or "agent_identity_ids" in text

    assert "/healthz" in text and '"ok": true' in text
    assert "jwt" in lower and ("never bypass" in lower or "never disable" in lower)

    assert any("update-endpoint" in c and "--apply" in c for c in _parse_complete_commands(text))
    assert "credential source" in lower

    assert "receipt" in lower and "transport" in lower and "visible reply" in lower
    assert "follow-up" in lower and "restart" in lower
    assert "unverified" in lower

    assert "cleanup target" in lower or "each cleanup target" in lower
    assert "--confirm" in text
    assert "--confirm-orphan" in text
    assert "--confirm-orphan-user" in text
    assert "--purge-orphans" in text and "does not clear" in lower

    hermes_cmds = [c for c in _parse_complete_commands(text) if c.startswith("hermes a365")]
    assert hermes_cmds, "expected hermes a365 command blocks"
    for command in hermes_cmds:
        _parse_hermes_a365_argv(command)


def _markdown_outside_fences(text: str) -> str:
    parts: list[str] = []
    last = 0
    for match in _ANY_FENCE.finditer(text):
        parts.append(text[last : match.start()])
        last = match.end()
    parts.append(text[last:])
    return "".join(parts)


def _section_by_heading(text: str, heading_prefix: str) -> str:
    outside = _markdown_outside_fences(text)
    headings = list(_ATX_HEADING.finditer(outside))
    for idx, match in enumerate(headings):
        if not match.group(0).startswith(heading_prefix):
            continue
        start = match.end()
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(outside)
        return outside[start:end]
    raise AssertionError(f"Missing heading prefix {heading_prefix!r}")


def _milestones_from_live_path_section(text: str, heading: str) -> list[str]:
    body = _section_by_heading(text, heading)
    found = _MILESTONE_IN_RUNBOOK.findall(body)
    assert found, f"No milestones under {heading!r}"
    return found


def _h2_sections_in_order(text: str) -> list[tuple[str, str]]:
    matches = list(_H2_SECTION.finditer(text))
    sections: list[tuple[str, str]] = []
    for idx, match in enumerate(matches):
        title = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        sections.append((title, text[start:end]))
    return sections


def _append_section_markers(
    order: list[str],
    body: str,
    markers: tuple[tuple[str, str], ...],
    *,
    section: str,
) -> None:
    positions: list[tuple[int, str]] = []
    for needle, milestone in markers:
        pos = body.find(needle)
        assert pos >= 0, f"Section {section!r} missing {needle!r} for milestone {milestone!r}"
        positions.append((pos, milestone))
    positions.sort(key=lambda pair: pair[0])
    for _, milestone in positions:
        if milestone not in order:
            order.append(milestone)


def _milestones_from_quickstart_path_a(text: str) -> list[str]:
    order: list[str] = []
    for title, body in _h2_sections_in_order(text):
        if title.startswith("Register blueprint and grant consent"):
            order.append("shared-registration")
        elif title.startswith("Create local instance and configure runtime"):
            _append_section_markers(
                order,
                body,
                (
                    ("hermes a365 instance create", "instance-create"),
                    ("hermes gateway setup --platform agent365", "gateway-sender-policy"),
                    ("hermes a365 doctor --human", "doctor-credential-check"),
                ),
                section=title,
            )
        elif title.startswith("Publish AI Teammate package"):
            assert "hermes a365 publish" in body and "--aiteammate" in body
            order.append("publish-aiteammate")
            assert "Add instance" in body
            order.append("mac-upload-capacity")
        elif title.startswith("Start gateway, tunnel, and messaging endpoint"):
            assert "#140" in body or "already exists" in body.lower()
            assert "--endpoint-only" in body and "--dry-run" in body
            assert "does not delete" in body.lower() or "does not auto" in body.lower()
            _append_section_markers(
                order,
                body,
                (
                    ('"ok": true', "gateway-tunnel-health"),
                    (
                        "hermes a365 activity-bridge update-endpoint",
                        "activity-bridge-update-endpoint",
                    ),
                ),
                section=title,
            )
        elif title.startswith("Verify Teams 1:1 reply"):
            assert "follow-up" in body.lower() and "restart" in body.lower()
            order.append("verify-teams-reply")
        elif title.startswith("Stop, optional cleanup"):
            assert "hermes a365 cleanup" in body
            order.append("stop-cleanup-plan")
    return order


def _milestones_from_quickstart_path_b(text: str) -> list[str]:
    order: list[str] = []
    for title, body in _h2_sections_in_order(text):
        if title.startswith("Prerequisites and operator inputs"):
            assert "Contributor" in body
            assert "`Microsoft.BotService` resource provider registered" in body
            order.append("path-b-environment")
        elif title.startswith("Register shared blueprint and grant consent"):
            assert "AADSTS90094" in text
            order.append("shared-registration-consent")
        elif title.startswith("Register Path B Bot Framework identity"):
            assert "hermes a365 instance create" in body
            _append_section_markers(
                order,
                body,
                (
                    ("A365_BF_APP_ID=<bf-app-id>", "bf-app-identity"),
                    ("allowlist resolve", "instance-sender-doctor"),
                ),
                section=title,
            )
        elif title.startswith("Configure gateway and establish tunnel"):
            assert "Do **not** run `bot-service create` until" in body
            order.append("gateway-tunnel-before-bot")
        elif title.startswith("Provision Bot Service using the established endpoint"):
            assert "hermes a365 bot-service create" in body
            order.append("bot-service-create")
            assert "enableCalling: false" in body
            assert "PATCH" in body and "omitting `enableCalling`" in body
            order.append("arm-teams-reconciliation")
        elif title.startswith("Publish CEA package"):
            assert "--copilot-chat" in body
            order.append("publish-copilot-chat")
        elif title.startswith("Upload in MAC and verify Copilot Chat"):
            assert "visible assistant reply" in body.lower()
            order.append("mac-copilot-verify")
        elif title.startswith("Endpoint changes"):
            assert "hermes a365 bot-service update-endpoint" in body
            order.append("endpoint-rotate-cleanup")
    return order


def _shared_registration_section(text: str) -> str:
    start = text.index("## Shared registration and consent reconciliation")
    end = text.index("## Path A —")
    return text[start:end]


def _live_path_step_line(text: str, path_heading: str, step: int) -> str:
    body = _section_by_heading(text, path_heading)
    prefix = f"{step}. "
    for line in body.splitlines():
        if line.startswith(prefix):
            return line
    raise AssertionError(f"{path_heading} missing step {step!r}")


def _assert_unconditional_parent_env_in_shared(shared: str) -> None:
    lower = shared.lower()
    aad_pos = shared.index("AADSTS90094")
    pre_aad = shared[:aad_pos]
    for needle in ("A365_TENANT_ID", "A365_APP_ID", "agentBlueprintId"):
        assert needle in pre_aad, f"{needle!r} must appear before deferred-consent step"
    assert "0600" in pre_aad or "protected" in pre_aad.lower()
    assert "immediately" in lower or "completed immediately" in lower
    assert "hermes a365 consent" in pre_aad
    assert "even when" in lower and "succeeded immediately" in lower
    assert "instance create" in pre_aad.lower()
    deferred = shared[aad_pos:]
    assert "consent" in deferred and "register --apply" in deferred
    assert "populate" not in deferred.split("consent", 1)[0].lower() or (
        "per step 3" in deferred or "step 3" in deferred
    )


def _assert_live_runbook_invariants(text: str) -> None:
    lower = text.lower()
    assert "v1.0.0" in text and "path b" in lower and "path a" in lower
    assert "capacity" in lower or "licensing" in lower
    assert "fresh live run" in lower
    assert "../references/live-tenant-test.md" in text
    assert "microsoft#408" in lower
    assert "a365 setup requirements" in text
    assert "do **not** use `yes y |`" in text or "do not pipe unconditional" in lower
    assert "exit **0**" in text or "exit `0`" in text
    assert "never" in lower and "jwt" in lower
    assert "AADSTS90094" in text
    assert "stop" in lower and "ownership" in lower
    assert "agentBlueprintId" in text and "stop" in lower
    assert "A365_BLUEPRINT_CLIENT_SECRET" in text
    assert "do not print" in lower or "without printing" in lower
    assert "enableCalling: false" in text
    assert "PATCH" in text and "omitting" in lower
    assert "acceptedTerms" in text and "isEnabled" in text and "CommercialDeployment" in text
    assert "--confirm-bot-target" in text
    shared = _shared_registration_section(text)
    _assert_unconditional_parent_env_in_shared(shared)
    path_a_step_1 = _live_path_step_line(text, "## Path A —", 1)
    assert "consent" in path_a_step_1.lower()
    assert "deferred" in path_a_step_1.lower() or "aadsts" in path_a_step_1.lower()
    path_b_step_2 = _live_path_step_line(text, "## Path B —", 2)
    assert "consent" in path_b_step_2.lower()
    assert "deferred" in path_b_step_2.lower() or "happy-path" in path_b_step_2.lower()
    path_a_step_10 = _live_path_step_line(text, "## Path A —", 10)
    assert "--apply" in path_a_step_10
    assert "--kinds instance,blueprint" in path_a_step_10
    path_b_step_4 = _live_path_step_line(text, "## Path B —", 4)
    assert "hermes gateway setup --platform agent365" in path_b_step_4
    path_b_step_10 = _live_path_step_line(text, "## Path B —", 10)
    assert "--confirm-legacy-binding" in path_b_step_10
    assert "follow-up" in lower and "restart" in lower
    assert "visible reply" in lower or "visible rendered reply" in lower
    assert "add instance" in lower
    assert "hermes a365 cleanup" in text
    assert "--confirm-orphan" in text
    assert "--confirm-orphan-user" in text
    assert "hermes a365 bot-service update-endpoint" in text
    assert "activity-bridge verify" in text
    _assert_path_b_inline_command_flags(text)
    for command in _extract_inline_hermes_a365_commands(text):
        _parse_hermes_a365_argv(command)


def _assert_readme_and_skill_link_live_runbook(
    readme_text: str | None = None,
    skill_text: str | None = None,
) -> None:
    readme = readme_text if readme_text is not None else README.read_text()
    skill = skill_text if skill_text is not None else SKILL.read_text(encoding="utf-8")
    assert "docs/live-tenant.md" in readme
    assert "docs/live-tenant.md" in skill
    path_b_quickstart = readme.split("### Quick start — Path B", 1)
    assert len(path_b_quickstart) > 1, "README missing Path B quick start section"
    path_b_body = path_b_quickstart[1].split("\n### ", 1)[0]
    assert "docs/live-tenant.md" in path_b_body
    assert "references/live-tenant-test.md" in path_b_body
    lower_path_b = path_b_body.lower()
    assert "dated" in lower_path_b or "historical" in lower_path_b
    assert "§11" in path_b_body


def _assert_path_orders_match_live(
    text: str,
    *,
    path_a_quickstart: str | None = None,
    path_b_quickstart: str | None = None,
) -> None:
    path_a_live = _milestones_from_live_path_section(text, "## Path A —")
    path_b_live = _milestones_from_live_path_section(text, "## Path B —")
    path_a_qs = _milestones_from_quickstart_path_a(
        path_a_quickstart
        if path_a_quickstart is not None
        else PATH_A_QUICKSTART.read_text(encoding="utf-8")
    )
    path_b_qs = _milestones_from_quickstart_path_b(
        path_b_quickstart
        if path_b_quickstart is not None
        else PATH_B_QUICKSTART.read_text(encoding="utf-8")
    )
    assert path_a_live == list(_PATH_A_MILESTONES)
    assert path_b_live == list(_PATH_B_MILESTONES)
    assert path_a_qs == list(_PATH_A_MILESTONES)
    assert path_b_qs == list(_PATH_B_MILESTONES)
    assert path_a_live == path_a_qs
    assert path_b_live == path_b_qs


def test_live_runbook_matches_both_quickstart_orders() -> None:
    """S8: live runbook milestones align with Path A/B quickstart order and content guards."""
    text = LIVE_RUNBOOK.read_text(encoding="utf-8")
    _assert_live_runbook_invariants(text)
    _assert_readme_and_skill_link_live_runbook()
    _assert_path_orders_match_live(text)

    bad_b = text.replace(
        "5. **gateway-tunnel-before-bot**",
        "5. **bot-service-create**",
    ).replace(
        "6. **bot-service-create**",
        "6. **gateway-tunnel-before-bot**",
    )
    with pytest.raises(AssertionError):
        _assert_path_orders_match_live(bad_b)

    missing_arm = text.replace("enableCalling: false", "")
    with pytest.raises(AssertionError):
        _assert_live_runbook_invariants(missing_arm)

    reordered_a = text.replace(
        "2. **instance-create**",
        "2. **publish-aiteammate**",
    ).replace(
        "5. **publish-aiteammate**",
        "5. **instance-create**",
    )
    with pytest.raises(AssertionError):
        _assert_path_orders_match_live(reordered_a)

    missing_step_a = text.replace("\n2. **instance-create**", "", 1)
    with pytest.raises(AssertionError):
        _assert_path_orders_match_live(missing_step_a)

    no_add_instance = text.replace("**Add instance**", "**Upload only**")
    with pytest.raises(AssertionError):
        _assert_live_runbook_invariants(no_add_instance)

    gated_parent_only_on_aad = text.replace(
        "3. **Parent `~/.hermes/.env` (unconditional):** once `agentBlueprintId` is in "
        "`a365.generated.config.json` — whether `register --apply` completed immediately "
        "or paused on deferred consent — protect parent `~/.hermes/.env` (`0600`) with "
        "nonempty `A365_TENANT_ID` (same tenant pin) and `A365_APP_ID` (from "
        "`agentBlueprintId`, not a BF app id) **before** `consent` or `instance create`; "
        "`register --apply` does not write those parent keys.\n"
        "4. **Happy-path consent verification:** with parent env populated per step 3, run "
        '`hermes a365 consent "<display-name>"` (exit **0** and verify the **complete** '
        "Microsoft Graph delegated grant) **even when** `register --apply` succeeded "
        "immediately — before `instance create`.\n"
        "5. **`AADSTS90094` / exit 1 deferred admin consent (consent-resume):** with parent "
        "env populated per step 3 when a blueprint ID exists, run",
        "3. **`AADSTS90094` / exit 1 deferred admin consent:** populate protected (`0600`) "
        "parent `~/.hermes/.env` (`A365_TENANT_ID`, `A365_APP_ID` from `agentBlueprintId`), run",
    ).replace("6. Verify nonempty", "4. Verify nonempty")
    with pytest.raises(AssertionError):
        _assert_live_runbook_invariants(gated_parent_only_on_aad)

    no_happy_consent = text.replace(
        "4. **Happy-path consent verification:** with parent env populated per step 3, run "
        '`hermes a365 consent "<display-name>"` (exit **0** and verify the **complete** '
        "Microsoft Graph delegated grant) **even when** `register --apply` succeeded "
        "immediately — before `instance create`.\n",
        "",
    )
    with pytest.raises(AssertionError):
        _assert_live_runbook_invariants(no_happy_consent)

    no_cleanup_kinds = text.replace("--kinds instance,blueprint", "")
    with pytest.raises(AssertionError):
        _assert_live_runbook_invariants(no_cleanup_kinds)

    qs_a = PATH_A_QUICKSTART.read_text(encoding="utf-8")
    reordered_qs_a = (
        qs_a.replace(
            "## Publish AI Teammate package",
            "## TEMP publish",
        )
        .replace(
            "## Start gateway, tunnel, and messaging endpoint",
            "## Publish AI Teammate package",
        )
        .replace(
            "## TEMP publish",
            "## Start gateway, tunnel, and messaging endpoint",
        )
    )
    with pytest.raises(AssertionError):
        _assert_path_orders_match_live(text, path_a_quickstart=reordered_qs_a)

    readme_text = README.read_text()
    with pytest.raises(AssertionError):
        _assert_readme_and_skill_link_live_runbook(
            readme_text=readme_text.replace("docs/live-tenant.md", ""),
        )

    inline = _extract_inline_hermes_a365_commands(text)
    create_cmd = next(c for c in inline if " bot-service create " in f" {c} ")
    enable_cmd = next(c for c in inline if " bot-service enable-channel " in f" {c} ")
    publish_cmd = next(c for c in inline if " publish " in f" {c} " and "--copilot-chat" in c)

    def _strip_flag_from_backticked(doc: str, cmd: str, flag: str) -> str:
        replacements = {
            "--tenant-id": ' --tenant-id "<tenant-id>"',
            "--apply": " --apply",
            "--agent-name": ' --agent-name "<display-name>"',
            "--channel": " --channel msteams",
            "--confirm-bot-target": " --confirm-bot-target <arm-resource-id>",
        }
        token = replacements.get(flag, f" {flag}")
        stripped = cmd.replace(token, "", 1)
        return doc.replace(f"`{cmd}`", f"`{stripped}`", 1)

    for flag in ("--apply", "--tenant-id"):
        with pytest.raises(AssertionError):
            _assert_live_runbook_invariants(_strip_flag_from_backticked(text, create_cmd, flag))

    for flag in ("--agent-name", "--channel", "--confirm-bot-target", "--apply"):
        with pytest.raises(AssertionError):
            _assert_live_runbook_invariants(_strip_flag_from_backticked(text, enable_cmd, flag))

    for flag in ("--apply", "--tenant-id"):
        with pytest.raises(AssertionError):
            _assert_live_runbook_invariants(_strip_flag_from_backticked(text, publish_cmd, flag))

    path_b_readme = readme_text.split("### Quick start — Path B", 1)[1].split("\n### ", 1)[0]
    with pytest.raises(AssertionError):
        _assert_readme_and_skill_link_live_runbook(
            readme_text=readme_text.replace(path_b_readme, path_b_readme.replace("§11", "")),
        )


def _assert_cli_snapshot_errata_and_reference_navigation(
    refs_text: str,
    skill_text: str,
) -> None:
    """S9: references README errata section, index labels, and SKILL link order."""
    errata = _section(
        refs_text,
        "## Current CLI guidance and snapshot corrections",
        until=None,
    )
    for needle in (
        "1.1.181",
        "1.1.214",
        "Microsoft #408",
        "`--m365`",
        "setup requirements",
        "live-tenant-test.md",
        "query-entra blueprint-scopes",
        "hermes a365 consent",
        "produces a package zip",
        "Agent 365 CLI",
        "update-endpoint",
        "--endpoint-only",
        "does not pipe",
        "#140",
    ):
        assert needle in errata, needle
    assert "cleanup-then-recreate" not in errata.lower()
    assert "stdin_input" not in errata
    assert ":127" in errata and "134" in errata
    assert "171" in errata and "183" in errata
    assert "86" in errata and "90" in errata and "161" in errata

    assert "automatically read or cross-check every snapshot" in refs_text
    assert "cross-check the live surface against these snapshots" not in refs_text
    assert "is the operator runbook for end-to-end" not in refs_text
    assert "../docs/live-tenant.md" in refs_text
    assert "walk-v0.7.5.md" in refs_text

    index = _section(
        refs_text,
        "## Index",
        "## Current CLI guidance and snapshot corrections",
    )
    cli_row = next(line for line in index.splitlines() if "a365-cli-reference.md" in line)
    tenant_row = next(line for line in index.splitlines() if "live-tenant-test.md" in line)
    assert "**Historical**" in cli_row
    assert "**Historical**" in tenant_row
    manifest_row = next(
        line for line in index.splitlines() if "manifest-schema-currency.md" in line
    )
    assert "1.27" in manifest_row
    assert "1.21 CEA pin" not in manifest_row

    v1_row = next(line for line in index.splitlines() if "v1-compatibility-matrix.md" in line)
    assert "floor snapshot" in v1_row.lower()
    assert "hash-preserved" in v1_row

    assert skill_text.index(_CORRECTIONS_ANCHOR) < skill_text.index(_CLI_SNAPSHOT_LINK)
    skill_cli_blurb = skill_text[
        skill_text.index(_CORRECTIONS_ANCHOR) : skill_text.index(_CLI_SNAPSHOT_LINK)
        + len(_CLI_SNAPSHOT_LINK)
    ]
    assert "historical" in skill_cli_blurb.lower()


_CORRECTIONS_ANCHOR = "references/README.md#current-cli-guidance-and-snapshot-corrections"
_CLI_SNAPSHOT_LINK = "references/a365-cli-reference.md"


def _assert_protocol_transport_and_error_recovery(
    protocol_text: str,
    error_text: str,
) -> None:
    """S10: protocol + error reference claims match shipped bridge/consent code."""
    from hermes_a365.activity_bridge import DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES
    from hermes_a365.consent import BLUEPRINT_GRAPH_DELEGATED_SCOPES

    assert "POST /api/messages" in protocol_text
    assert "GET /healthz" in protocol_text
    assert "invoke.INVOKE_REGISTRY" in protocol_text or "invoke registry" in protocol_text.lower()
    assert "task/fetch" in protocol_text
    assert "handoff/action" in protocol_text
    assert "message/fetchTask" in protocol_text
    assert "message/submitAction" in protocol_text
    assert "fileConsent/invoke" in protocol_text
    assert "501" in protocol_text
    assert "Hermes" in protocol_text and "Request received." in protocol_text
    assert "empty_invoke_ack" in protocol_text or "JSON ``{}``" in protocol_text

    assert "FileConsentCard" in protocol_text
    assert "FileInfoCard" in protocol_text
    assert ", not Adaptive Cards" in protocol_text
    assert "send_image" in protocol_text
    assert "_action_submit_card" in protocol_text
    assert "emit_card.py` templates ship **1.6**." in protocol_text
    assert "Frozen `task/fetch` placeholder: **1.5**" in protocol_text
    assert "(`send_image`) at **1.6**" in protocol_text
    assert "(`_action_submit_card`) at **1.5**" in protocol_text
    assert "handoff/action" in protocol_text and "200" in protocol_text and "{}" in protocol_text
    assert "refused without changing conversation routing" in protocol_text
    assert "message the bot in Teams" in protocol_text
    assert "file-consent / handoff cards may use" not in protocol_text

    stale_protocol = (
        "ws_supported",
        "query-entra --instance-channel",
        "WebSocket",
        "long poll",
        "Conversation TTL of ~24 h",
        "re-resolves `conversation.id` on `NotFound`",
    )
    hits = [s for s in stale_protocol if s in protocol_text]
    assert not hits, f"stale protocol transport/TTL claims: {hits!r}"
    assert "~24 h" not in protocol_text

    assert "hermes_a365.mutator.AADSTSError" in error_text
    assert "hermes_a365.register::AADSTSError" not in error_text
    assert "AADSTS90094" in error_text
    assert "consent_deferred" in error_text or "hermes a365 consent" in error_text
    assert "re-run" in error_text.lower() or "re-runs" in error_text.lower()
    assert "exit 1" in error_text.lower() or "exits 1" in error_text
    assert "AADSTS82001" in error_text
    assert "AADSTS70043" in error_text
    assert "hermes_a365.activity_bridge.TokenAcquisitionError" in error_text
    assert "generic `AADSTSError` via `serve`" not in error_text
    assert "Conversation TTL of ~24 h" not in error_text
    assert "~24 h" not in error_text

    assert "a365 query-entra --scopes" not in error_text
    assert "hermes a365 status" in error_text
    for scope in BLUEPRINT_GRAPH_DELEGATED_SCOPES:
        assert scope in error_text, scope
    assert len(BLUEPRINT_GRAPH_DELEGATED_SCOPES) == 8

    assert "Application permissions are explicitly unsupported" not in error_text
    assert "401" in error_text and "403" in error_text
    assert "DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES" in error_text
    for suffix in DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES:
        assert suffix in error_text, suffix


def test_protocol_transport_and_error_recovery() -> None:
    """S10: lock protocol transport, invoke registry, and error-catalog corrections."""
    protocol = PROTOCOL_SHAPES.read_text(encoding="utf-8")
    errors = ERROR_CODES.read_text(encoding="utf-8")
    _assert_protocol_transport_and_error_recovery(protocol, errors)

    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol.replace("POST /api/messages", "POST /api/legacy"),
            errors,
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol + "\nws_supported: true\n",
            errors,
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol.replace(
                "emit_card.py` templates ship **1.6**.",
                "emit_card.py` templates ship **1.5**.",
            ),
            errors,
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol.replace("(`send_image`) at **1.6**", "(`send_image`) at **1.5**"),
            errors,
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol.replace(
                "(`_action_submit_card`) at **1.5**",
                "(`_action_submit_card`) at **1.6**",
            ),
            errors,
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol.replace(
                "Frozen `task/fetch` placeholder: **1.5**",
                "Frozen `task/fetch` placeholder: **1.6**",
            ),
            errors,
        )
    swapped_card_versions = protocol.replace(
        "(`send_image`) at **1.6**",
        "(`send_image`) at **1.5**",
    ).replace(
        "(`_action_submit_card`) at **1.5**",
        "(`_action_submit_card`) at **1.6**",
    )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(swapped_card_versions, errors)
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol + "\nOperator note: conversation idle ~24 h before purge.\n",
            errors,
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol,
            errors.replace("hermes_a365.mutator.AADSTSError", "hermes_a365.register::AADSTSError"),
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol,
            errors.replace("Mail.ReadWrite", ""),
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol,
            errors + "\nApplication permissions are explicitly unsupported.\n",
        )
    with pytest.raises(AssertionError):
        _assert_protocol_transport_and_error_recovery(
            protocol,
            errors.replace("DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES", "_TRUSTED"),
        )


def _assert_no_setup_probes_or_secret_bootstrap(readme_text: str, security_text: str) -> None:
    banned = ("setup probes", "secret bootstrap")
    for label, body in (("README.md", readme_text), ("docs/security-model.md", security_text)):
        lower = body.lower()
        for phrase in banned:
            assert phrase not in lower, f"{label} must not contain {phrase!r}"
        assert "check the provider store yourself" in lower, (
            f"{label} must contain 'check the provider store yourself'"
        )


def test_readme_and_security_model_provider_store_wording() -> None:
    readme = README.read_text()
    security = SECURITY_MODEL.read_text()
    _assert_no_setup_probes_or_secret_bootstrap(readme, security)

    reverted_readme = readme.replace(
        "(check the provider store yourself first)",
        "(setup probes the provider first)",
    ).replace("secret guidance", "secret bootstrap", 1)
    with pytest.raises(AssertionError):
        _assert_no_setup_probes_or_secret_bootstrap(reverted_readme, security)

    reverted_security = security.replace(
        "check the provider store yourself before blaming #408",
        "setup probes before blaming #408",
    )
    with pytest.raises(AssertionError):
        _assert_no_setup_probes_or_secret_bootstrap(readme, reverted_security)


def test_cli_snapshot_errata_and_reference_navigation() -> None:
    """S9: CLI snapshot errata in references README; SKILL points to corrections first."""
    refs = REFERENCES_README.read_text(encoding="utf-8")
    skill = SKILL.read_text(encoding="utf-8")
    _assert_cli_snapshot_errata_and_reference_navigation(refs, skill)

    with pytest.raises(AssertionError):
        _assert_cli_snapshot_errata_and_reference_navigation(
            refs.replace("## Current CLI guidance and snapshot corrections", ""),
            skill,
        )

    missing_erratum = refs.replace("hermes a365 consent", "")
    with pytest.raises(AssertionError):
        _assert_cli_snapshot_errata_and_reference_navigation(missing_erratum, skill)

    stale_doctor = refs.replace(
        "It does **not**\nautomatically read or cross-check every snapshot file in `references/`.",
        "cross-check the live surface against these snapshots and warn on drift.",
    )
    with pytest.raises(AssertionError):
        _assert_cli_snapshot_errata_and_reference_navigation(stale_doctor, skill)

    primary_runbook_claim = refs.replace(
        "is a dated historical\nreference snapshot (preserved unchanged).",
        "is the operator runbook for end-to-end validation.",
    )
    with pytest.raises(AssertionError):
        _assert_cli_snapshot_errata_and_reference_navigation(primary_runbook_claim, skill)

    corr_pos = skill.index(_CORRECTIONS_ANCHOR)
    cli_pos = skill.index(_CLI_SNAPSHOT_LINK)
    reordered_skill = (
        skill[:corr_pos]
        + skill[cli_pos : cli_pos + len(_CLI_SNAPSHOT_LINK)]
        + skill[corr_pos:cli_pos]
        + skill[cli_pos + len(_CLI_SNAPSHOT_LINK) :]
    )
    with pytest.raises(AssertionError):
        _assert_cli_snapshot_errata_and_reference_navigation(refs, reordered_skill)
