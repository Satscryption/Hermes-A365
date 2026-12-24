"""Public-surface freeze gate (#193 slice 1)."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import shlex
import subprocess
import textwrap
from argparse import Namespace
from pathlib import Path
from urllib.parse import unquote

import pytest
from test_register import EXPECTED_REGISTER_AITEAMMATE_REMOVED

from hermes_a365 import surface as surface_mod
from hermes_a365.instance_create import _DEPRECATED_OTLP_ENV_KEY, _MANAGED_AGENT_ENV_KEYS
from hermes_a365.plugin.conversations import ConversationRegistry
from hermes_a365.register import REGISTER_AITEAMMATE_REMOVED
from hermes_a365.surface_collect import (
    _module_has_main_guard,
    collect_adapter_public_members,
    collect_cli_trees,
    collect_gateway_extra_keys_from_adapter,
    collect_invoke_adapter_handler_names,
    collect_keychain_cli_surface,
    collect_main_guard_modules,
    collect_plugin_requires_env,
    collect_product_http_routes,
    collect_python_module_surface,
    collect_sidecar_inventory_from_code,
    collect_task_fetch_card_from_invoke,
    scan_env_literals,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = REPO_ROOT / "docs" / "surface" / "public-surface.json"


@pytest.fixture(scope="module")
def snapshot() -> dict:
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def test_snapshot_matches_renderer() -> None:
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "render_surface.py"), "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_owner_decisions_accepted(snapshot: dict) -> None:
    od = snapshot["owner_decisions"]
    assert od["status"] == surface_mod.OWNER_DECISIONS_STATUS == "accepted"
    assert od["accepted"] == surface_mod.ACCEPTED_OWNER_DECISIONS
    assert "267" in od["accepted"]["D5"]


def test_cli_standalone_matches_plugin() -> None:
    trees = collect_cli_trees()
    assert trees["standalone"] == trees["plugin"]


def test_cli_parser_parity(snapshot: dict) -> None:
    live = collect_cli_trees()
    assert live["standalone"] == snapshot["cli"]["standalone"]
    assert live["plugin"] == snapshot["cli"]["plugin"]


def test_cli_subparsers_required_flags() -> None:
    tree = collect_cli_trees()["standalone"]
    assert tree["subparsers"]["activity-bridge"]["subparsers_required"] is True
    assert tree["subparsers"]["bot-service"]["subparsers_required"] is False


def test_env_literal_classification_closure(snapshot: dict) -> None:
    scanned = scan_env_literals()
    assert scanned == set(snapshot["env_literals_scanned"])
    classified = set(surface_mod.ENV_CLASSIFICATION)
    assert scanned == classified
    for name, kind in surface_mod.ENV_CLASSIFICATION.items():
        assert kind in ("public", "internal")
        assert snapshot["env_classification"][name] == kind
    assert surface_mod.ENV_CLASSIFICATION["HERMES_OTLP_ENDPOINT"] == "internal"


def test_stale_env_classification_name_would_break_closure() -> None:
    scanned = scan_env_literals()
    with_stale = {**surface_mod.ENV_CLASSIFICATION, "HERMES_STALE_SURFACE_STUB": "internal"}
    assert set(with_stale) != scanned


def test_main_guard_requires_ast_not_string_literal(tmp_path: Path) -> None:
    fake = tmp_path / "fake_main_string.py"
    fake.write_text(
        textwrap.dedent(
            '''
            """Doc."""
            NEEDLE = 'if __name__ == "__main__"'
            '''
        ),
        encoding="utf-8",
    )
    tree = ast.parse(fake.read_text(encoding="utf-8"))
    assert _module_has_main_guard(tree) is False
    assert "hermes_a365.surface_collect" not in collect_main_guard_modules()


def test_instance_env_keys_match_instance_create() -> None:
    expected = sorted(_MANAGED_AGENT_ENV_KEYS - {_DEPRECATED_OTLP_ENV_KEY})
    assert list(surface_mod.INSTANCE_ENV_PUBLIC_KEYS) == expected
    assert "HERMES_OTLP_ENDPOINT" not in surface_mod.INSTANCE_ENV_PUBLIC_KEYS


def test_adapter_public_members(snapshot: dict) -> None:
    live = collect_adapter_public_members()
    frozen = set(snapshot["adapter_public_members"])
    assert live == frozen
    assert frozen == surface_mod.ADAPTER_PUBLIC_MEMBERS


def test_product_http_routes(snapshot: dict) -> None:
    live = collect_product_http_routes()
    frozen = snapshot["product_http_routes_frozen"]
    assert live == frozen
    assert {tuple(r.items()) for r in live} == {
        tuple(r.items()) for r in snapshot["http_routes_live"]
    }


def _action_has_aiteammate(action: dict) -> bool:
    return "--aiteammate" in action.get("option_strings", [])


def test_register_aiteammate_refusal_text(snapshot: dict) -> None:
    assert REGISTER_AITEAMMATE_REMOVED == EXPECTED_REGISTER_AITEAMMATE_REMOVED
    assert snapshot["register_aiteammate_refusal"] == EXPECTED_REGISTER_AITEAMMATE_REMOVED
    assert snapshot["exit_codes"]["register_aiteammate"] == 2
    for tree_key in ("plugin", "standalone"):
        register_actions = snapshot["cli"][tree_key]["subparsers"]["register"]["actions"]
        publish_actions = snapshot["cli"][tree_key]["subparsers"]["publish"]["actions"]
        assert not any(_action_has_aiteammate(a) for a in register_actions)
        assert any(_action_has_aiteammate(a) for a in publish_actions)


def test_publish_default_scopes_match_d2() -> None:
    from hermes_a365.publish import _COPILOT_CHAT_DEFAULT_SCOPES

    assert tuple(_COPILOT_CHAT_DEFAULT_SCOPES) == surface_mod.D2_CEA_SCOPES


def test_invoke_registry_and_task_fetch_card(snapshot: dict) -> None:
    from hermes_a365 import invoke as invoke_mod

    assert sorted(invoke_mod.INVOKE_REGISTRY) == snapshot["invoke"]["registry"]
    live_card = asyncio.run(collect_task_fetch_card_from_invoke())
    assert live_card == dict(surface_mod.TASK_FETCH_CARD)
    assert live_card == snapshot["invoke"]["task_fetch_card"]
    assert surface_mod.D3_TASK_FETCH_CARD_FROZEN is True


def test_invoke_adapter_handlers_match_code(snapshot: dict) -> None:
    live = collect_invoke_adapter_handler_names()
    assert live == surface_mod.INVOKE_ADAPTER_PUBLIC
    assert list(live) == snapshot["invoke"]["adapter_handlers"]


def test_gateway_extra_keys_match_adapter() -> None:
    assert (
        collect_gateway_extra_keys_from_adapter(surface_mod.GATEWAY_EXTRA_KEYS)
        == surface_mod.GATEWAY_EXTRA_KEYS
    )


def test_plugin_requires_env_matches_yaml() -> None:
    assert collect_plugin_requires_env() == surface_mod.PLUGIN_REQUIRES_ENV


def test_keychain_cli_matches_parser(snapshot: dict) -> None:
    live = collect_keychain_cli_surface()
    assert set(live["subcommands"]) == set(surface_mod.KEYCHAIN_CLI_SUBCOMMANDS)
    assert live["subcommands"] == list(surface_mod.KEYCHAIN_CLI_SUBCOMMANDS)
    assert live["options"] == list(surface_mod.KEYCHAIN_CLI_OPTIONS)
    assert live == snapshot["keychain_cli"]


def test_keychain_collect_rejects_subcommand_set_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(surface_mod, "KEYCHAIN_CLI_SUBCOMMANDS", ("store", "get"))
    with pytest.raises(ValueError, match="keychain subcommands"):
        collect_keychain_cli_surface()


def test_python_modules_internal_from_main_guards(snapshot: dict) -> None:
    live = collect_python_module_surface()
    assert live == snapshot["python_modules"]
    assert "hermes_a365.keychain" in live["public_cli"]
    assert "hermes_a365.cli" in live["internal"]
    assert "hermes_a365.surface_collect" not in live["internal"]


def test_sidecar_inventory_matches_code(snapshot: dict) -> None:
    live = tuple(collect_sidecar_inventory_from_code())
    assert live == tuple(surface_mod.HERMES_OWNED_SIDECARS)


def test_exit_codes_match_doctor_status_and_bridge_verify() -> None:
    from hermes_a365 import activity_bridge as activity_bridge_mod
    from hermes_a365 import doctor as doctor_mod
    from hermes_a365 import status as status_mod

    doctor_map = surface_mod.EXIT_CODES["doctor"]
    for state in ("ok", "warn", "error"):
        assert doctor_map[state] == doctor_mod.overall_to_exit_code(state)

    status_map = surface_mod.EXIT_CODES["status"]
    for state in ("ok", "partial", "broken", "uninitialized"):
        assert status_map[state] == status_mod.overall_to_exit_code(state)

    bridge_map = surface_mod.EXIT_CODES["activity_bridge_verify"]
    for state in ("ok", "warn", "error"):
        assert bridge_map[state] == activity_bridge_mod._overall_to_exit_code(state)


def test_bot_service_verify_exit_codes_and_run_verify(tmp_path: Path) -> None:
    from hermes_a365.bot_service import BotServiceVerifyReport, ProbeResult, _run_verify

    codes = surface_mod.EXIT_CODES["bot_service_verify"]
    assert codes == (0, 1, 2)
    ok_report = BotServiceVerifyReport(
        sidecar_path=tmp_path / "x.json",
        results=[ProbeResult("probe", "OK", "fine")],
    )
    bad_report = BotServiceVerifyReport(
        sidecar_path=tmp_path / "x.json",
        results=[ProbeResult("probe", "ERROR", "broken")],
    )
    assert codes[0] == (0 if ok_report.ok else 1)
    assert codes[1] == (0 if bad_report.ok else 1)
    args = Namespace(
        sidecar=tmp_path / "missing-sidecar.json",
        directline_probe=False,
        generated_config=None,
    )
    assert _run_verify(args) == codes[2]


def test_sidecar_migration_today_matches_conversations_payload(snapshot: dict) -> None:
    payload = ConversationRegistry().to_payload()
    assert "schema" in payload
    assert payload["schemaVersion"] == payload["schema"]
    assert snapshot["sidecar_migration_today"] == surface_mod.SIDECAR_MIGRATION_TODAY
    assert snapshot["sidecar_migration_policy"] == surface_mod.SIDECAR_MIGRATION_POLICY


def test_security_md_documents_d4_window() -> None:
    text = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert surface_mod.SECURITY_SUPPORT_AFTER_V1 in text
    assert "reviewed at v1.0" not in text


_PAIRING = re.compile(
    r"(?i)register.{0,80}--aiteammate|--aiteammate.{0,80}register"
)


def _tracked_text_files() -> list[Path]:
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    paths: list[Path] = []
    for line in proc.stdout.splitlines():
        path = REPO_ROOT / line
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw[:8192]:
            continue
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        paths.append(path)
    return paths


def _source_spans(text: str) -> list[tuple[str, int, int]]:
    physical = text.splitlines()
    spans: list[tuple[str, int, int]] = []
    i = 0
    while i < len(physical):
        start = i + 1
        parts = [physical[i].rstrip("\\").rstrip()]
        group_indices = [i]
        while physical[i].rstrip().endswith("\\") and i + 1 < len(physical):
            i += 1
            parts.append(physical[i].rstrip("\\").rstrip())
            group_indices.append(i)
        end = i + 1
        for idx in group_indices:
            n = idx + 1
            spans.append((physical[idx].rstrip("\\").rstrip(), n, n))
        if len(group_indices) >= 2:
            spans.append((" ".join(parts), start, end))
        i += 1
    return spans


_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ ](.*))?$")


def _atx_level(line: str) -> int | None:
    match = _ATX_HEADING.match(line)
    if not match:
        return None
    return len(match.group(1))


def _stray_aiteammate_lines(text: str, const_range: tuple[int, int]) -> list[int]:
    start_const, end_const = const_range
    stray: list[int] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if "--aiteammate" not in line:
            continue
        if start_const <= line_no <= end_const:
            continue
        if (
            '== "--aiteammate"' in line
            or 'startswith("--aiteammate=")' in line
        ) and "register" not in line.lower():
            continue
        stray.append(line_no)
    return stray


def _register_constant_line_range(register_py: Path) -> tuple[int, int]:
    tree = ast.parse(register_py.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "REGISTER_AITEAMMATE_REMOVED":
                    assert hasattr(node, "lineno") and hasattr(node, "end_lineno")
                    return (node.lineno, node.end_lineno or node.lineno)
    raise AssertionError("REGISTER_AITEAMMATE_REMOVED assignment missing")


def test_no_current_register_aiteammate_reference() -> None:
    register_py = REPO_ROOT / "src" / "hermes_a365" / "register.py"
    const_range = _register_constant_line_range(register_py)
    allowlist_ranges = {register_py: {const_range}}
    json_path = REPO_ROOT / "docs" / "surface" / "public-surface.json"
    json_payload = json.loads(json_path.read_text(encoding="utf-8"))
    refusal = json_payload["register_aiteammate_refusal"]

    for path in _tracked_text_files():
        if path == REPO_ROOT / "CHANGELOG.md":
            continue
        if path in (
            REPO_ROOT / "tests" / "test_register.py",
            REPO_ROOT / "tests" / "test_public_surface.py",
            REPO_ROOT / "tests" / "test_release_integrity.py",
        ):
            continue
        text = path.read_text(encoding="utf-8")
        if path == json_path:
            assert refusal.count("register") and refusal.count("--aiteammate")
        for span_text, span_start, span_end in _source_spans(text):
            if not _PAIRING.search(span_text):
                continue
            if path == json_path and "register_aiteammate_refusal" in span_text:
                continue
            allowed = allowlist_ranges.get(path, set())
            if any(
                start <= span_start and span_end <= end for start, end in allowed
            ):
                continue
            raise AssertionError(
                f"pairing hit at {path.relative_to(REPO_ROOT)}:"
                f"{span_start}-{span_end}: {span_text!r}"
            )

    text = register_py.read_text(encoding="utf-8")
    predicate_lines = [
        line
        for line in text.splitlines()
        if "--aiteammate" in line
        and "register" not in line.lower()
        and (
            '== "--aiteammate"' in line
            or 'startswith("--aiteammate=")' in line
        )
    ]
    assert len(predicate_lines) <= 2
    assert 'add_argument("--aiteammate"' not in text
    assert _stray_aiteammate_lines(text, const_range) == []

    def _span_coords(sample: str) -> set[tuple[int, int]]:
        return {(start, end) for _, start, end in _source_spans(sample)}

    def _pairing_outside_allow(
        sample: str, allow_start: int, allow_end: int
    ) -> set[tuple[int, int]]:
        outside: set[tuple[int, int]] = set()
        for span_text, span_start, span_end in _source_spans(sample):
            if not _PAIRING.search(span_text):
                continue
            if allow_start <= span_start and span_end <= allow_end:
                continue
            outside.add((span_start, span_end))
        return outside

    def _pairing_inside_allow(
        sample: str, allow_start: int, allow_end: int
    ) -> set[tuple[int, int]]:
        inside: set[tuple[int, int]] = set()
        for span_text, span_start, span_end in _source_spans(sample):
            if not _PAIRING.search(span_text):
                continue
            if allow_start <= span_start and span_end <= allow_end:
                inside.add((span_start, span_end))
        return inside

    fixture_a = "\n".join(
        [
            "note \\",
            "kept",
            'TOKEN = "register --aiteammate"',
            "register --aiteammate",
        ]
    )
    assert {(1, 1), (2, 2), (1, 2), (3, 3), (4, 4)} <= _span_coords(fixture_a)
    assert _pairing_outside_allow(fixture_a, 3, 3) == {(4, 4)}
    assert (3, 3) in _pairing_inside_allow(fixture_a, 3, 3)

    fixture_b = "\n".join(
        [
            "register \\",
            "--aiteammate",
            "safe",
        ]
    )
    assert {(1, 1), (2, 2), (1, 2), (3, 3)} <= _span_coords(fixture_b)
    assert _pairing_outside_allow(fixture_b, 3, 3) == {(1, 2)}
    for coord in ((1, 1), (2, 2)):
        line_text = next(
            t for t, s, e in _source_spans(fixture_b) if (s, e) == coord
        )
        assert not _PAIRING.search(line_text)

    stray_fixture = "\n".join(
        [
            'REGISTER_AITEAMMATE_REMOVED = "--aiteammate"',
            'return token == "--aiteammate" or token.startswith("--aiteammate=")',
            'OTHER = "--aiteammate"',
        ]
    )
    assert _stray_aiteammate_lines(stray_fixture, (1, 1)) == [3]


def test_changelog_records_register_aiteammate_removal() -> None:
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased_start = changelog.index("## [Unreleased]")
    release_101_start = changelog.index("## [1.0.1]", unreleased_start)
    unreleased_lines = changelog[unreleased_start:release_101_start].splitlines()
    assert all(
        _atx_level(line) is None or line.startswith("## [Unreleased]")
        for line in unreleased_lines
    )
    release_start = changelog.index("## [1.0.0]", release_101_start)
    next_section = changelog.index("## [0.9.9]", release_start)
    release_lines = changelog[release_start:next_section].splitlines()
    assert release_lines.count("### Removed") == 1
    removed_idx = release_lines.index("### Removed")
    section_end_idx = len(release_lines)
    for i in range(removed_idx + 1, len(release_lines)):
        level = _atx_level(release_lines[i])
        if level is not None and 3 <= level <= 6:
            section_end_idx = i
            break
    removed_section = "\n".join(release_lines[removed_idx:section_end_idx])
    bullets = [line for line in removed_section.splitlines() if line.strip().startswith("- ")]
    assert len(bullets) == 1
    for needle in (
        "#342",
        "#85",
        "`register --aiteammate`",
        "exits 2",
        "--help",
        "does not build or apply a plan",
        "`publish --aiteammate` is unchanged",
    ):
        assert needle in removed_section
    start_073 = changelog.index("## [0.7.3]")
    rest_073 = changelog[start_073:]
    end_073 = rest_073.find("\n## [", len("## [0.7.3]"))
    section_073 = rest_073 if end_073 < 0 else rest_073[:end_073]
    assert "unsupported/deprecated" in section_073
    assert "`hermes a365 register --aiteammate`" in section_073


@pytest.mark.parametrize(
    "relative_path",
    ["README.md", "docs/quickstart-path-b.md", "src/hermes_a365/plugin/adapter.py"],
)
def test_path_b_allowlist_documents_graph_application_permission(relative_path: str) -> None:
    text = (REPO_ROOT / relative_path).read_text()
    assert "User.Read.All" in text
    assert "application, admin consent" in text
    assert "A365_BF_APP_ID" in text
    assert "else the blueprint" in text
    assert "match no Path B sender by object ID" in text
    assert "hermes-a365 allowlist resolve" in text


@pytest.mark.parametrize(
    "relative_path", ["README.md", "docs/quickstart-path-b.md", "docs/security-model.md"]
)
def test_path_b_allowlist_documents_cache_contract(relative_path: str) -> None:
    text = (REPO_ROOT / relative_path).read_text()
    text = " ".join(text.replace("> ", " ").split())
    for needle in (
        "3600 s",
        "at most 15 s",
        "reassign",
        "restart",
        "UPN only",
        "can still match",
        "resolved object ID of a renamed or deleted user",
    ):
        assert needle in text, needle
    assert "added to the configured list" not in text


def _acquire_bf_s2s_token_docstring() -> str:
    source = (REPO_ROOT / "src/hermes_a365/activity_bridge.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "acquire_bf_s2s_token":
            return ast.get_docstring(node) or ""
    pytest.fail("acquire_bf_s2s_token docstring not found")


def _path_b_operator_doc_passages() -> dict[str, str]:
    quickstart = (REPO_ROOT / "docs/quickstart-path-b.md").read_text(encoding="utf-8")
    path_b_section = quickstart.split("## Register Path B Bot Framework identity", 1)[1]
    step3_match = re.search(r"^3\. \*\*Outbound token mint\*\*[^\n]*", path_b_section, re.MULTILINE)
    assert step3_match is not None
    c21_match = re.search(r"\*\*C2\.1 exit criteria:\*\*[^\n]*", path_b_section)
    assert c21_match is not None

    live = (REPO_ROOT / "references/live-tenant-test.md").read_text(encoding="utf-8")
    lt_step3 = re.search(
        r"3\. \*\*Configure outbound client credentials\.\*\*.*?(?=\n4\. )",
        live,
        re.DOTALL,
    )
    assert lt_step3 is not None
    lt_verify = re.search(
        r"5\. \*\*Restart the Hermes gateway\*\*.*?(?=\n⚠️)",
        live,
        re.DOTALL,
    )
    assert lt_verify is not None

    entra = (REPO_ROOT / "references/entra-blueprint-properties.md").read_text(encoding="utf-8")
    entra_block = re.search(r"(> \*\*Path B needs.*?\(#36, shipped v0\.6\.0\)\.)", entra, re.DOTALL)
    assert entra_block is not None

    docstring = _acquire_bf_s2s_token_docstring()
    caveat_start = docstring.index("⚠️ **AADSTS82001 caveat")
    caveat_passage = docstring[caveat_start:]

    return {
        "quickstart_step3": step3_match.group(0),
        "quickstart_c21": c21_match.group(0),
        "live_step3": lt_step3.group(0),
        "live_verify": lt_verify.group(0),
        "entra_excerpt": entra_block.group(1),
        "bf_s2s_docstring_caveat": caveat_passage,
    }


_PATH_B_OUTBOUND_SCOPE = "https://api.botframework.com/.default"
_PATH_B_NEGATIVE_NEEDLES = (
    "AADSTS65001",
    "runtime-blocked",
    "grant it admin consent for ``Bot.Connector``",
    "Grant `Bot.Connector` admin consent",
    "grant **application** permission **`Bot.Connector`**",
    "BF app registered with `Bot.Connector` consent",
)


def test_path_b_operator_guides_document_connector_scope_without_permission_prerequisite() -> None:
    passages = _path_b_operator_doc_passages()
    scope_required = {
        key
        for key in passages
        if key not in {"live_verify", "quickstart_c21"}
    }
    for name in scope_required:
        assert _PATH_B_OUTBOUND_SCOPE in passages[name], name
    for name, text in passages.items():
        if name == "live_verify":
            continue
        assert "non-agentic" in text or "SEPARATE non-agentic" in text, name
    assert "rendered outbound reply" in passages["quickstart_c21"]
    assert "rendered outbound reply" in passages["live_verify"]
    assert "authenticated Path B turn" in passages["live_verify"]

    for name, text in passages.items():
        for forbidden in _PATH_B_NEGATIVE_NEEDLES:
            assert forbidden not in text, f"{name} must not prescribe {forbidden!r}"


_PLACEHOLDER_TENANT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_PLACEHOLDER_BLUEPRINT_APP = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_PLACEHOLDER_BLUEPRINT_SP = "cccccccc-cccc-cccc-cccc-cccccccccccc"
_PLACEHOLDER_GRAPH_SP = "dddddddd-dddd-dddd-dddd-dddddddddddd"
_MS_GRAPH_APP_ID = "00000003-0000-0000-c000-000000000000"
_WALK_FILENAME_RE = re.compile(r"(?i)walk[-_][\w.-]+\.(md|json|yaml)")
_PRIVATE_GUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_ALLOWED_PUBLIC_GUIDS = frozenset(
    {
        _MS_GRAPH_APP_ID.lower(),
        "5a807f24-c9de-44ee-a3a7-329e88a00ffc",
        "8578e004-a5c6-46e7-913e-12f58912df43",
    }
)
def _section_az_rest_commands(section: str) -> list[str]:
    blocks = re.findall(r"```bash\n(.*?)```", section, re.DOTALL)
    commands: list[str] = []
    for block in blocks:
        if "az rest" not in block:
            continue
        for part in re.split(r"(?=az rest\b)", block):
            part = part.strip()
            if part.startswith("az rest"):
                commands.append(part)
    return commands


def _numbered_section(text: str, heading_prefix: str) -> str:
    pattern = re.compile(rf"^## {re.escape(heading_prefix)}.*$", re.MULTILINE)
    match = pattern.search(text)
    if match is None:
        return ""
    start = match.end()
    next_heading = re.search(r"^## ", text[start:], re.MULTILINE)
    end = start + next_heading.start() if next_heading else len(text)
    return text[start:end]


def _substitute_runbook_placeholders(command: str) -> str:
    return (
        command.replace("<BLUEPRINT_APP_ID>", _PLACEHOLDER_BLUEPRINT_APP)
        .replace("<BLUEPRINT_SP_OBJECT_ID>", _PLACEHOLDER_BLUEPRINT_SP)
        .replace("<GRAPH_SP_OBJECT_ID>", _PLACEHOLDER_GRAPH_SP)
        .replace("\\$", "$")
    )


def _az_rest_argv(block: str) -> list[str]:
    lines = [line.rstrip("\\").strip() for line in block.strip().splitlines()]
    merged = " ".join(lines)
    assert merged.startswith("az rest ")
    return shlex.split(merged)


def test_consent_operator_docs_require_complete_pinned_graph_readback() -> None:
    from hermes_a365.consent import BLUEPRINT_GRAPH_DELEGATED_SCOPES
    from hermes_a365.entra_state import (
        EntraStateError,
        blueprint_consent_grants_url,
        has_blueprint_graph_consent,
        resolve_blueprint_consent_principals,
        service_principals_by_app_id_url,
    )

    skill = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
    cli_ref = (REPO_ROOT / "references" / "a365-cli-reference.md").read_text(
        encoding="utf-8"
    )
    runbook = (REPO_ROOT / "references" / "live-tenant-test.md").read_text(
        encoding="utf-8"
    )
    section4 = _numbered_section(runbook, "4. consent")
    consent_skill = skill.split("### `hermes a365 consent`")[1].split(
        "### `hermes a365 instance create"
    )[0]

    assert "grant set does not match" not in consent_skill
    assert "proper subset of the eight scopes" in consent_skill
    assert "missing `AllPrincipals` row" in consent_skill
    assert "expected eight-scope set" in consent_skill
    assert "scopes outside the" in consent_skill
    assert "--print-url-only" in consent_skill
    assert "without Azure or Graph" in consent_skill
    assert "does not prove a grant" in consent_skill
    assert "a no-op" not in consent_skill
    assert "first successful Graph read" in consent_skill
    assert "proper subset of the eight scopes" in section4
    assert "does not prove a grant" in section4
    wrapper_row8 = runbook.split("| 8 | `consent.py` |")[1].split("|\n")[0]
    assert "oauth2PermissionGrants" in wrapper_row8
    assert "polling now uses `query_blueprint_scopes`" not in wrapper_row8
    assert "not `query_blueprint_scopes`" in wrapper_row8

    assert "oauth2PermissionGrants" in skill
    assert "00000003-0000-0000-c000-000000000000" in skill
    assert "query-entra blueprint-scopes" not in skill.split("### `hermes a365 consent`")[1].split(
        "### `hermes a365 instance create"
    )[0]
    status_chunk = skill.split("### `hermes a365 status")[1].split("### ")[0]
    assert "retrieval" in status_chunk and "heuristic" in status_chunk
    assert "not Microsoft Graph delegated-grant proof" in status_chunk
    assert "Blueprint client secret on disk in plaintext" in skill
    assert "--auto-recover-secret" in skill
    assert "`hermes a365 doctor` exits 0" in skill
    assert "blueprint_scopes ok" in skill

    assert "| `query-entra blueprint-scopes` |" in cli_ref
    assert "| `query-entra instance-scopes` |" in cli_ref

    assert "az ad sp list --display-name" not in section4
    assert "display-name-first" in section4.lower()
    assert "MCP/bot permission" in section4
    assert "@odata.nextLink" in section4
    assert "--query value" in section4
    for scope in BLUEPRINT_GRAPH_DELEGATED_SCOPES:
        assert scope in section4
    for field in (
        "clientId",
        "resourceId",
        "consentType",
        "principalId",
        "scope",
    ):
        assert field in section4

    for path, text in (
        (REPO_ROOT / "SKILL.md", skill),
        (REPO_ROOT / "references" / "live-tenant-test.md", section4),
        (REPO_ROOT / "references" / "a365-cli-reference.md", cli_ref),
    ):
        assert not _WALK_FILENAME_RE.search(text), path.name
        for found in _PRIVATE_GUID_RE.findall(text):
            assert found.lower() in _ALLOWED_PUBLIC_GUIDS, f"unexpected GUID in {path.name}"

    rest_blocks = _section_az_rest_commands(section4)
    assert len(rest_blocks) == 3
    argv_calls = [_az_rest_argv(_substitute_runbook_placeholders(b)) for b in rest_blocks]

    bp_lookup = service_principals_by_app_id_url(_PLACEHOLDER_BLUEPRINT_APP)
    graph_lookup = service_principals_by_app_id_url(_MS_GRAPH_APP_ID)
    grants_url = blueprint_consent_grants_url(_PLACEHOLDER_BLUEPRINT_SP)
    for call, expected_url in zip(argv_calls, (bp_lookup, graph_lookup, grants_url), strict=True):
        assert call[:5] == ["az", "rest", "--method", "GET", "--url"]
        assert unquote(call[5]) == unquote(expected_url)
        assert call[6:] == ["--output", "json", "--only-show-errors"]

    full_scope = " ".join(BLUEPRINT_GRAPH_DELEGATED_SCOPES)
    responses: dict[str, object] = {
        bp_lookup: {
            "value": [{"id": _PLACEHOLDER_BLUEPRINT_SP, "appId": _PLACEHOLDER_BLUEPRINT_APP}]
        },
        graph_lookup: {"value": [{"id": _PLACEHOLDER_GRAPH_SP, "appId": _MS_GRAPH_APP_ID}]},
        grants_url: {
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/next",
            "value": [
                {
                    "clientId": _PLACEHOLDER_BLUEPRINT_SP,
                    "resourceId": _PLACEHOLDER_GRAPH_SP,
                    "consentType": "AllPrincipals",
                    "principalId": None,
                    "scope": full_scope,
                }
            ],
        },
    }

    def graph_get(url: str) -> dict[str, object] | None:
        payload = responses.get(url)
        return payload if isinstance(payload, dict) else None

    principals = resolve_blueprint_consent_principals(
        graph_get, _PLACEHOLDER_BLUEPRINT_APP
    )
    assert principals.blueprint_sp_id == _PLACEHOLDER_BLUEPRINT_SP
    assert principals.graph_sp_id == _PLACEHOLDER_GRAPH_SP

    with pytest.raises(EntraStateError, match="paged"):
        has_blueprint_graph_consent(
            graph_get,
            principals.blueprint_sp_id,
            principals.graph_sp_id,
            BLUEPRINT_GRAPH_DELEGATED_SCOPES,
        )

    responses[grants_url] = {
        "value": [
            {
                "clientId": _PLACEHOLDER_BLUEPRINT_SP,
                "resourceId": _PLACEHOLDER_GRAPH_SP,
                "consentType": "AllPrincipals",
                "principalId": None,
                "scope": full_scope,
            }
        ]
    }
    assert has_blueprint_graph_consent(
        graph_get,
        principals.blueprint_sp_id,
        principals.graph_sp_id,
        BLUEPRINT_GRAPH_DELEGATED_SCOPES,
    )
