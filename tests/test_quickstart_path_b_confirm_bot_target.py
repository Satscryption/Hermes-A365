"""Regression checks for Path B quickstart --confirm-bot-target examples (#309 S01)."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
from test_bot_service import TEAMS_CHANNEL_URL, FakeRunner, _write_sidecar

from hermes_a365.bot_service import build_parser
from hermes_a365.bot_service import run as run_bot_service

REPO_ROOT = Path(__file__).resolve().parents[1]
QUICKSTART_PATH = REPO_ROOT / "docs" / "quickstart-path-b.md"
LIVE_TENANT_PATH = REPO_ROOT / "references" / "live-tenant-test.md"
BOT_ARM_PLACEHOLDER = (
    "/subscriptions/<subscription-id>/resourceGroups/<resource-group>/providers/"
    "Microsoft.BotService/botServices/<bot-name>"
)

ALLOWED_CHANGESET_PATHS = frozenset(
    {
        "docs/quickstart-path-b.md",
        "tests/test_quickstart_path_b_confirm_bot_target.py",
    }
)

PINNED_ACTIVITY_BRIDGE_COMMAND = (
    "hermes a365 activity-bridge update-endpoint \\\n"
    '  --agent-name "<display-name>" \\\n'
    '  --url "<new-tunnel-url>/api/messages" \\\n'
    "  --apply"
)

FENCE_PATTERN = re.compile(
    r"^[ \t]*```[\w-]*\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL
)
BASH_FENCE_PATTERN = re.compile(
    r"^[ \t]*```bash\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL
)


def read_quickstart() -> str:
    return QUICKSTART_PATH.read_text(encoding="utf-8")


def _is_comment_only_line(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def parse_complete_commands(markdown: str) -> list[str]:
    commands: list[str] = []
    for match in FENCE_PATTERN.finditer(markdown):
        block = match.group(1)
        current_parts: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.rstrip()
            if _is_comment_only_line(line):
                if current_parts:
                    commands.append(" ".join(current_parts))
                    current_parts = []
                continue
            stripped = line.strip()
            if stripped.endswith("\\"):
                current_parts.append(stripped[:-1].strip())
            else:
                current_parts.append(stripped)
                commands.append(" ".join(current_parts))
                current_parts = []
        if current_parts:
            commands.append(" ".join(current_parts))
    return commands


def find_apply_command(commands: list[str], *tokens: str) -> str | None:
    token_set = set(tokens)
    for command in commands:
        if "--apply" not in command:
            continue
        parts = shlex.split(command)
        if token_set.issubset(parts):
            return command
    return None


def option_values(command: str) -> dict[str, list[str]]:
    parts = shlex.split(command)
    values: dict[str, list[str]] = {}
    i = 0
    while i < len(parts):
        token = parts[i]
        if token.startswith("--") and "=" in token:
            name, value = token.split("=", 1)
            values.setdefault(name, []).append(value)
            i += 1
            continue
        if token.startswith("--"):
            if i + 1 < len(parts) and not parts[i + 1].startswith("--"):
                values.setdefault(token, []).append(parts[i + 1])
                i += 2
                continue
            values.setdefault(token, []).append("")
            i += 1
            continue
        i += 1
    return values


def _section_endpoint_changes(markdown: str) -> str:
    marker = "## Endpoint changes; stop or clean up (C2.2)"
    start = markdown.find(marker)
    assert start != -1, "Endpoint changes section missing"
    return markdown[start:]


def _assert_bot_service_apply_commands(markdown: str) -> tuple[str, str]:
    commands = parse_complete_commands(markdown)
    update_cmd = find_apply_command(
        commands, "hermes", "a365", "bot-service", "update-endpoint"
    )
    cleanup_cmd = find_apply_command(
        commands, "hermes", "a365", "bot-service", "cleanup"
    )
    assert update_cmd is not None, "apply-mode bot-service update-endpoint command missing"
    assert cleanup_cmd is not None, "apply-mode bot-service cleanup command missing"

    update_opts = option_values(update_cmd)
    cleanup_opts = option_values(cleanup_cmd)

    assert update_opts.get("--confirm-bot-target") == ["<arm-resource-id>"]
    assert cleanup_opts.get("--confirm-bot-target") == ["<arm-resource-id>"]
    assert cleanup_opts.get("--confirm") == ["<display-name>"]

    assert "--confirm-legacy-binding" not in update_cmd
    assert "--confirm-legacy-binding" not in cleanup_cmd

    activity_cmd = find_apply_command(
        commands, "hermes", "a365", "activity-bridge", "update-endpoint"
    )
    if activity_cmd:
        assert "--confirm-bot-target" not in activity_cmd

    return update_cmd, cleanup_cmd


def test_t001_bot_service_apply_commands_have_exact_target_flag() -> None:
    _assert_bot_service_apply_commands(read_quickstart())


def test_t001_fails_if_target_flag_removed_from_update_endpoint() -> None:
    md = read_quickstart()
    mutated = md.replace(
        "  --confirm-bot-target <arm-resource-id> \\\n  --apply\n\n# Optional",
        "  --apply\n\n# Optional",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_bot_service_apply_commands(mutated)


def test_t001_fails_if_target_flag_removed_from_cleanup() -> None:
    md = read_quickstart()
    mutated = md.replace(
        '  --confirm "<display-name>" \\\n  --confirm-bot-target <arm-resource-id>',
        '  --confirm "<display-name>"',
        1,
    )
    with pytest.raises(AssertionError):
        _assert_bot_service_apply_commands(mutated)


def test_t001_fails_if_expected_apply_command_removed() -> None:
    md = read_quickstart()
    mutated = re.sub(
        r"hermes a365 bot-service cleanup \\\n.*?\n```",
        "```",
        md,
        count=1,
        flags=re.DOTALL,
    )
    with pytest.raises(AssertionError):
        _assert_bot_service_apply_commands(mutated)


def test_t001_fails_if_target_flag_moved_onto_activity_bridge() -> None:
    md = read_quickstart()
    mutated = md.replace(
        "  --confirm-bot-target <arm-resource-id> \\\n  --apply\n\n# Optional",
        "  --apply\n\n# Optional",
        1,
    )
    mutated = mutated.replace(
        "hermes a365 activity-bridge update-endpoint \\\n"
        '  --agent-name "<display-name>" \\\n'
        '  --url "<new-tunnel-url>/api/messages" \\\n'
        "  --apply",
        "hermes a365 activity-bridge update-endpoint \\\n"
        '  --agent-name "<display-name>" \\\n'
        '  --url "<new-tunnel-url>/api/messages" \\\n'
        "  --confirm-bot-target <arm-resource-id> \\\n"
        "  --apply",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_bot_service_apply_commands(mutated)


def test_t002_placeholder_table_defines_arm_resource_id() -> None:
    md = read_quickstart()
    assert "<arm-resource-id>" in md
    assert "Microsoft.BotService/botServices" in md


def test_t003_adjacent_prose_covers_match_dry_run_and_non_substitution() -> None:
    section = _section_endpoint_changes(read_quickstart())
    prose = section.split("```", 1)[0]
    lower = prose.lower()
    assert "exactly match" in lower
    assert "--confirm-bot-target" in prose
    assert "without" in lower and "--apply" in prose
    assert "re-run with" in lower
    assert "does not replace" in lower or "does not substitute" in lower
    assert '--confirm "<display-name>"' in prose or "--confirm" in prose


def test_t004_activity_bridge_command_unchanged_and_without_target_flag() -> None:
    commands = parse_complete_commands(read_quickstart())
    activity_cmd = find_apply_command(
        commands, "hermes", "a365", "activity-bridge", "update-endpoint"
    )
    assert activity_cmd is not None
    assert "--confirm-bot-target" not in activity_cmd
    pinned_single_line = re.sub(r"\\\s*\n\s*", " ", PINNED_ACTIVITY_BRIDGE_COMMAND)
    assert shlex.split(activity_cmd) == shlex.split(pinned_single_line)


def _union_changeset_paths(base: str) -> set[str]:
    paths: set[str] = set()
    for args in (
        ["git", "diff", "--name-only", base, "HEAD"],
        ["git", "diff", "--name-only", base],
    ):
        proc = subprocess.run(
            args,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        for line in proc.stdout.splitlines():
            if line.strip():
                paths.add(line.strip())
    proc = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    for line in proc.stdout.splitlines():
        if line.strip():
            paths.add(line.strip())
    return paths


def _assert_changeset_allowlist(paths: set[str]) -> None:
    disallowed = sorted(p for p in paths if p not in ALLOWED_CHANGESET_PATHS)
    assert not disallowed, f"Disallowed paths in change set: {disallowed}"


def test_t005_changeset_touches_only_allowed_paths() -> None:
    base = os.environ.get("HERMES_A365_CHANGESET_BASE")
    if not base:
        pytest.skip(
            "HERMES_A365_CHANGESET_BASE is unset; set it to the implementation "
            "starting commit SHA to run the change-set allowlist gate."
        )
    paths = _union_changeset_paths(base)
    _assert_changeset_allowlist(paths)

    # Negative: untracked disallowed path must fail the same check.
    rogue = REPO_ROOT / "src" / "_t005_rogue_untracked_marker.py"
    rogue.write_text("# temporary\n", encoding="utf-8")
    try:
        paths_with_rogue = _union_changeset_paths(base)
        assert str(rogue.relative_to(REPO_ROOT)).replace("\\", "/") in paths_with_rogue
        with pytest.raises(AssertionError):
            _assert_changeset_allowlist(paths_with_rogue)
    finally:
        rogue.unlink(missing_ok=True)

    # Allowed new test module is accepted even when untracked (already tracked here).
    assert "tests/test_quickstart_path_b_confirm_bot_target.py" in ALLOWED_CHANGESET_PATHS


def _section_11_4(markdown: str) -> str:
    start = markdown.find("### 11.4 — Enable the Microsoft Teams channel")
    assert start != -1
    end = markdown.find("### 11.5 —", start)
    assert end != -1
    return markdown[start:end]


def _bash_fences(markdown: str) -> list[str]:
    return [match.group(1) for match in BASH_FENCE_PATTERN.finditer(markdown)]


def _az_rest_methods_in_fence(fence: str) -> set[str]:
    methods: set[str] = set()
    for line in fence.splitlines():
        if "az rest" not in line:
            continue
        lower = line.lower()
        if "--method put" in lower:
            methods.add("put")
        if "--method patch" in lower:
            methods.add("patch")
    return methods


def _assert_section_11_4_arm_fences_separated(section: str) -> None:
    arm_fences = [fence for fence in _bash_fences(section) if _az_rest_methods_in_fence(fence)]
    assert arm_fences, "§11.4 must document separate PUT and PATCH az rest examples"
    for fence in arm_fences:
        methods = _az_rest_methods_in_fence(fence)
        assert len(methods) == 1, (
            "each §11.4 ARM repair fence must run a single HTTP method; "
            f"found {methods!r} in one block"
        )
    methods_seen = {frozenset(_az_rest_methods_in_fence(f)) for f in arm_fences}
    assert frozenset({"put"}) in methods_seen and frozenset({"patch"}) in methods_seen


def _assert_quickstart_manual_arm_parenthetical(quickstart: str) -> None:
    marker = "Manual ARM repair"
    start = quickstart.find(marker)
    assert start != -1
    end = quickstart.find("\n\n", start)
    assert end != -1
    paragraph = quickstart[start:end]
    lower = paragraph.lower()
    assert "enablecalling: false" in lower
    assert "omitting `enablecalling`" in lower or "omitting enablecalling" in lower
    put_pos = lower.find("**put**")
    patch_pos = lower.find("**patch**")
    enable_pos = lower.find("enablecalling: false")
    omit_pos = lower.find("omitting")
    assert put_pos != -1 and patch_pos != -1 and enable_pos != -1 and omit_pos != -1
    assert put_pos < patch_pos
    assert enable_pos < patch_pos
    assert omit_pos > patch_pos


def _teams_repair_docs_text() -> str:
    quickstart = read_quickstart()
    repair_start = quickstart.find("**Teams channel repair:**")
    assert repair_start != -1
    return quickstart[repair_start:] + _section_11_4(LIVE_TENANT_PATH.read_text(encoding="utf-8"))


def _enable_channel_apply_argv_from_docs() -> list[str]:
    docs = _teams_repair_docs_text()
    command = find_apply_command(
        parse_complete_commands(docs),
        "bot-service",
        "enable-channel",
    )
    assert command is not None
    parts = shlex.split(command)
    while parts and parts[0] in {"hermes", "hermes-a365", "a365", "bot-service"}:
        parts.pop(0)
    assert parts[0] == "enable-channel"
    normalized = " ".join(parts)
    for placeholder in ("<bot-arm-resource-id>", "<arm-resource-id>"):
        normalized = normalized.replace(placeholder, BOT_ARM_PLACEHOLDER)
    return shlex.split(normalized)


def test_teams_repair_docs_require_bound_target_and_commercial_arm_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_a365 import bot_service as bot_service_module

    repair_docs = _teams_repair_docs_text()
    lower = repair_docs.lower()
    assert "create --apply" in lower.replace("`", "")
    assert "commercialdeployment" in lower
    assert "deploymentenvironment" in lower
    assert "acceptedterms" in lower
    assert "isenabled" in lower
    assert "--confirm-bot-target" in repair_docs
    assert "put" in lower and "patch" in lower
    assert "--subscription-id" in repair_docs
    assert "--bot-name" in repair_docs
    assert "<agent-slug>-bot" in repair_docs
    assert "fails closed" in lower
    section_11_4 = _section_11_4(LIVE_TENANT_PATH.read_text(encoding="utf-8"))
    _assert_section_11_4_arm_fences_separated(section_11_4)
    _assert_quickstart_manual_arm_parenthetical(read_quickstart())
    section_lower = section_11_4.lower()
    put_line = patch_line = ""
    for line in section_11_4.splitlines():
        if line.startswith("PUT_BODY="):
            put_line = line
        if line.startswith("PATCH_BODY="):
            patch_line = line
    assert put_line and patch_line
    assert "enableCalling" in put_line
    assert "enableCalling" not in patch_line
    assert "run `az bot msteams create` when appropriate" not in section_11_4
    assert "az bot msteams show" in section_lower

    argv = _enable_channel_apply_argv_from_docs()
    assert "--confirm-bot-target" in argv
    confirm_index = argv.index("--confirm-bot-target")
    sidecar_path = _write_sidecar(tmp_path)
    arm_id = json.loads(sidecar_path.read_text())["armResourceId"]
    argv[confirm_index + 1] = arm_id
    for index, token in enumerate(argv):
        if token == "<display-name>":
            argv[index] = "Hermes Inbox Helper"
    if "--sidecar" not in argv:
        argv.extend(["--sidecar", str(sidecar_path)])

    runner = FakeRunner(
        bot=FakeRunner._bot(),
        teams=None,
        forbid_msteams_create=True,
    )
    monkeypatch.setattr(bot_service_module, "SubprocessRunner", lambda: runner)

    assert run_bot_service(build_parser().parse_args(argv)) == 0
    put_calls = [c for c in runner.calls if c[:3] == ["az", "rest", "--method"] and c[3] == "PUT"]
    assert len(put_calls) == 1
    assert FakeRunner._arg(put_calls[0], "--url") == TEAMS_CHANNEL_URL

    legacy_argv = [
        token
        for i, token in enumerate(argv)
        if i not in {confirm_index, confirm_index + 1}
    ]
    runner.calls.clear()
    assert run_bot_service(build_parser().parse_args(legacy_argv)) == 1
    assert runner.calls == []


_ATX_HEADING = re.compile(r"^(#{2,6})\s+(.+)$", re.MULTILINE)


def _position_inside_fence(markdown: str, position: int) -> bool:
    for match in FENCE_PATTERN.finditer(markdown):
        if match.start() <= position < match.end():
            return True
    return False


def _atx_sections(markdown: str) -> list[tuple[str, int, int]]:
    headings: list[tuple[int, int, str]] = []
    for match in _ATX_HEADING.finditer(markdown):
        if _position_inside_fence(markdown, match.start()):
            continue
        level = len(match.group(1))
        title = match.group(2).strip()
        headings.append((level, match.start(), title))
    sections: list[tuple[str, int, int]] = []
    for index, (level, start, title) in enumerate(headings):
        if level != 2:
            continue
        end = len(markdown)
        for next_level, next_start, _ in headings[index + 1 :]:
            if next_level <= level:
                end = next_start
                break
        sections.append((title, start, end))
    return sections


def _section_titled(sections: list[tuple[str, int, int]], needle: str) -> tuple[str, int, int]:
    for title, start, end in sections:
        if needle in title:
            return title, start, end
    raise AssertionError(f"Missing ## section containing {needle!r}")


def _assert_path_b_quickstart_currency(markdown: str) -> None:
    assert "../README.md#security-model" in markdown
    assert "README.md:228" not in markdown

    lower = markdown.lower()
    assert "aadsts90094" in lower
    assert "deferred admin consent" in lower
    commands = parse_complete_commands(markdown)
    consent_cmds = [
        c
        for c in commands
        if shlex.split(c)[:3] == ["hermes", "a365", "consent"]
    ]
    assert consent_cmds, "consent command missing in fenced bash"
    assert any("--no-open" in c for c in consent_cmds) or "--no-open" in markdown
    register_reruns = [
        c
        for c in commands
        if "--apply" in c
        and shlex.split(c)[:2] == ["hermes", "a365"]
        and "register" in shlex.split(c)
    ]
    assert len(register_reruns) >= 2, (
        "register --apply must appear for initial apply and post-consent rerun"
    )
    assert any("--auto-recover-secret" in c for c in register_reruns)

    deferred_start = lower.find("aadsts90094")
    assert deferred_start != -1
    consent_pos = markdown.find("hermes a365 consent", deferred_start)
    post_consent_register_pos = markdown.find(
        "Rerun **`register --apply`**", deferred_start
    )
    assert consent_pos != -1 and post_consent_register_pos != -1
    assert consent_pos < post_consent_register_pos, (
        "consent command must appear before post-consent register --apply rerun"
    )
    post_rerun_prose = markdown[post_consent_register_pos : markdown.find(
        "**Checkpoint:**", post_consent_register_pos
    )]
    post_rerun_lower = post_rerun_prose.lower()
    assert "copy or confirm" in post_rerun_lower
    assert "a365_blueprint_client_secret" in post_rerun_lower
    assert "does **not** write `a365_blueprint_client_secret`" in post_rerun_lower
    assert "profile env receives the blueprint secret" not in post_rerun_lower
    assert "does **not** write" in post_rerun_lower
    for line in post_rerun_prose.splitlines():
        ll = line.lower()
        if "register" not in ll:
            continue
        if "not write" in ll:
            continue
        assert not re.search(
            r"(writes|populates|receives).{0,80}blueprint", ll
        ), "post-rerun prose must not claim register writes the blueprint secret"

    allowlist_idx = lower.find("allowlist resolve")
    assert allowlist_idx != -1
    allowlist_ctx = markdown[max(0, allowlist_idx - 200) : allowlist_idx + 400]
    assert "az login" in allowlist_ctx
    assert "offline `allowlist resolve`" not in markdown

    for fence in _bash_fences(markdown):
        for line in fence.splitlines():
            stripped = line.strip()
            if "echo" in stripped.lower() and "A365_BF_CLIENT_SECRET=" in stripped:
                raise AssertionError(
                    "BF client secret must not be written via echo with a literal value"
                )
    assert "chmod 600" in markdown or "0600" in markdown
    assert "umask 077" in markdown or "umask" in markdown
    assert "read -r -s" in markdown or "protected editor" in markdown.lower()

    assert "offline `allowlist resolve`" not in markdown
    assert "use the offline" not in lower

    assert "For 1.0.0" not in markdown
    assert "#409" not in markdown
    assert "gateway.multiplex_profiles" in markdown and "unset" in lower
    assert "hermes gateway run --profile" in markdown

    sections = _atx_sections(markdown)
    _, bf_start, bf_end = _section_titled(sections, "Register Path B Bot Framework identity")
    _, tunnel_start, tunnel_end = _section_titled(
        sections, "Configure gateway and establish tunnel"
    )
    _, bot_start, _ = _section_titled(sections, "Provision Bot Service")
    assert bf_start < tunnel_start < bot_start
    assert "instance create" in markdown[bf_start:bf_end]
    tunnel_body = markdown[tunnel_start:tunnel_end]
    assert "Do **not** run `bot-service create` until" in tunnel_body
    assert tunnel_end <= bot_start

    create_cmd = find_apply_command(commands, "hermes", "a365", "bot-service", "create")
    publish_cmd = find_apply_command(commands, "hermes", "a365", "publish")
    assert create_cmd is not None and publish_cmd is not None
    assert option_values(create_cmd).get("--appid") == ["<bf-app-id>"]
    assert option_values(publish_cmd).get("--bot-id") == ["<bf-app-id>"]
    assert "--app-version" in markdown and "<X.Y.Z>" in markdown
    assert "visible assistant reply" in lower or "visible rendered" in lower

    assert ". ~/.hermes/agents/<slug>/.env" not in markdown
    assert "start the gateway from the configured profile" in markdown
    assert "gateway reads both BF values only from this profile" in markdown


def test_path_b_reconciles_identity_before_tunnel_and_publish() -> None:
    _assert_path_b_quickstart_currency(read_quickstart())


def test_path_b_currency_fails_on_stale_readme_line_number() -> None:
    md = read_quickstart()
    mutated = md.replace("../README.md#security-model", "README.md:228-236", 1)
    with pytest.raises(AssertionError):
        _assert_path_b_quickstart_currency(mutated)


def test_path_b_currency_fails_without_register_rerun_after_consent() -> None:
    md = read_quickstart()
    mutated = re.sub(
        r"Rerun \*\*`register --apply`\*\*.*?```\n\n\*\*Checkpoint:\*\*",
        "**Checkpoint:**",
        md,
        count=1,
        flags=re.DOTALL,
    )
    with pytest.raises(AssertionError):
        _assert_path_b_quickstart_currency(mutated)


def test_path_b_currency_fails_on_echo_bf_secret() -> None:
    md = read_quickstart()
    mutated = md.replace(
        '   echo "A365_BF_APP_ID=<bf-app-id>" >> ~/.hermes/.env\n',
        '   echo "A365_BF_APP_ID=<bf-app-id>" >> ~/.hermes/.env\n'
        '   echo "A365_BF_CLIENT_SECRET=leak" >> ~/.hermes/.env\n',
        1,
    )
    with pytest.raises(AssertionError):
        _assert_path_b_quickstart_currency(mutated)


def test_path_b_currency_fails_on_offline_allowlist_wording() -> None:
    md = read_quickstart()
    mutated = md.replace(
        "operator-side `allowlist resolve`",
        "offline `allowlist resolve`",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_path_b_quickstart_currency(mutated)


def test_path_b_currency_fails_on_sourcing_per_agent_env_for_gateway() -> None:
    md = read_quickstart()
    sourced_gateway = (
        "   set -a\n"
        "   . ~/.hermes/.env\n"
        "   . ~/.hermes/agents/<slug>/.env\n"
        "   set +a\n"
        "   hermes gateway run\n"
    )
    mutated = md.replace("   hermes gateway run\n", sourced_gateway, 1)
    with pytest.raises(AssertionError):
        _assert_path_b_quickstart_currency(mutated)


def test_path_b_currency_fails_on_stale_409_dispatch_caveat() -> None:
    md = read_quickstart()
    mutated = md.replace(
        "Hermes multiplex limits ([#414]",
        "dispatch caveats ([#409]",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_path_b_quickstart_currency(mutated)
