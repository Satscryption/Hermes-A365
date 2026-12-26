"""#220: Hermes Agent v1.1.1 FastAPI / bridge install matrix (offline + opt-in live)."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.specifiers import SpecifierSet
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
NOTE = ROOT / "references" / "hermes-runtime-compatibility.md"
PYPROJECT = ROOT / "pyproject.toml"
OVERRIDES = ROOT / "overrides.txt"
PLUGIN_YAML = ROOT / "src" / "hermes_a365" / "plugin" / "plugin.yaml"

HERMES_COMMIT = "4f19896848cf7d09d934ec99c12f1c2e6c7de6ec"
MATRIX_SECTION = "## Hermes Agent v1.1.1 install matrix (empirical, #220)"
LIVE_GATE = "HERMES_RUN_ISSUE220_MATRIX"
DOC_EXTRA_ALLOWLIST = frozenset({"web", "all"})


def _matrix_section_text() -> str:
    text = NOTE.read_text()
    start = text.index(MATRIX_SECTION)
    end = text.index("\n## `overrides.txt`", start)
    return text[start:end]


def _bash_uv_commands(section: str) -> list[str]:
    commands: list[str] = []
    in_fence = False
    for line in section.splitlines():
        if line.strip() == "```bash":
            in_fence = True
            continue
        if in_fence and line.strip() == "```":
            in_fence = False
            continue
        if in_fence and line.strip().startswith("uv pip install"):
            commands.append(line.strip())
    return commands


def test_plugin_yaml_omits_bridge_extra() -> None:
    manifest = yaml.safe_load(PLUGIN_YAML.read_text())
    deps = manifest.get("python_dependencies") or []
    joined = " ".join(str(d) for d in deps).lower()
    assert "[bridge]" not in joined
    assert "hermes-a365==1.0.1" in joined


def test_pyproject_and_overrides_fastapi_floors() -> None:
    project = tomllib.loads(PYPROJECT.read_text())["project"]
    bridge = project["optional-dependencies"]["bridge"]
    fastapi_bridge = next(r for r in bridge if r.lower().startswith("fastapi>="))
    assert fastapi_bridge == "fastapi>=0.141.1"
    override_lines = OVERRIDES.read_text().strip().splitlines()
    assert "fastapi>=0.143" in override_lines


def test_documented_joint_uv_commands_match_contract() -> None:
    section = _matrix_section_text()
    assert HERMES_COMMIT in section
    assert "4f198968" in section
    commands = _bash_uv_commands(section)
    assert len(commands) >= 4
    joint = [c for c in commands if "hermes-a365[bridge]" in c and "--override overrides.txt" in c]
    assert len(joint) == 2
    for cmd in joint:
        assert "-e" in cmd
        assert "hermes-agent-checkout" in cmd
        extra_hit = False
        for extra in DOC_EXTRA_ALLOWLIST:
            if f"[{extra}]" in cmd:
                extra_hit = True
        assert extra_hit, cmd
    core = [c for c in commands if "hermes-a365[bridge]" in c and "--override" not in c]
    assert len(core) == 1
    catalog = [c for c in commands if "hermes-a365==1.0.1" in c and "[bridge]" not in c]
    assert len(catalog) == 1


def test_matrix_records_verified_versions_and_negatives() -> None:
    section = _matrix_section_text()
    for needle in (
        "fastapi==0.168.5",
        "starlette==1.11.2",
        "fastapi==0.133.1",
        "starlette==1.10.0",
        "PyJWT==2.15.1",
        "cryptography==50.0.2",
        "ResolutionImpossible",
        "RuntimeError: Building wheels or sdists for hermes-agent is not supported.",
        "fastapi>=0.143,<1",
    ):
        assert needle in section, needle


@pytest.fixture(scope="module")
def hermes_checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if os.environ.get(LIVE_GATE) != "1":
        pytest.skip(f"set {LIVE_GATE}=1 for live resolver tests")
    preset = os.environ.get("HERMES_AGENT_CHECKOUT")
    if preset:
        path = Path(preset)
        if path.is_dir():
            head = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            assert head == HERMES_COMMIT
            return path
    dest = tmp_path_factory.mktemp("hermes-agent")
    subprocess.run(
        ["git", "init", "-q", str(dest)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(dest),
            "fetch",
            "-q",
            "--depth",
            "1",
            "https://github.com/NousResearch/hermes-agent",
            HERMES_COMMIT,
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(dest), "checkout", "-q", "--detach", "FETCH_HEAD"],
        check=True,
        capture_output=True,
    )
    head = subprocess.run(
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head == HERMES_COMMIT
    return dest


def _venv_python(tmp_path: Path) -> Path:
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", str(venv), "--python", "3.14", "--seed"], check=True)
    return venv / "bin" / "python"


def _uv_pip(python: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    cmd = ["uv", "pip", "install", "--python", str(python), *args]
    return subprocess.run(
        cmd,
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _pip_show_version(python: Path, package: str) -> str:
    proc = subprocess.run(
        [str(python), "-m", "pip", "show", package],
        capture_output=True,
        text=True,
        check=True,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("Version:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"no version for {package}")


def _checks_clean(python: Path) -> None:
    pip_check = subprocess.run(
        [str(python), "-m", "pip", "check"],
        capture_output=True,
        text=True,
    )
    assert pip_check.returncode == 0, pip_check.stdout + pip_check.stderr
    uv_check = subprocess.run(
        ["uv", "pip", "check", "--python", str(python)],
        capture_output=True,
        text=True,
    )
    assert uv_check.returncode == 0, uv_check.stdout + uv_check.stderr


@pytest.mark.parametrize(
    "extra",
    ["web", "all"],
    ids=lambda e: f"override-{e}",
)
class TestIssue220LiveOverrideMatrix:
    def test_joint_install_resolves(
        self, hermes_checkout: Path, tmp_path: Path, extra: str
    ) -> None:
        python = _venv_python(tmp_path)
        checkout_arg = f"{hermes_checkout}[{extra}]"
        proc = _uv_pip(
            python,
            "--override",
            "overrides.txt",
            "-e",
            checkout_arg,
            "hermes-a365[bridge]==1.0.1",
        )
        assert proc.returncode == 0, proc.stderr
        _checks_clean(python)

    def test_without_override_fails(
        self, hermes_checkout: Path, tmp_path: Path, extra: str
    ) -> None:
        python = _venv_python(tmp_path)
        proc = _uv_pip(
            python,
            "-e",
            f"{hermes_checkout}[{extra}]",
            "hermes-a365[bridge]==1.0.1",
        )
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        lower = combined.lower()
        assert "fastapi" in lower
        assert (
            "0.133.1" in combined
            or "0.141.1" in combined
            or "incompatible" in lower
            or ">=0.141" in combined
        )


def test_issue220_live_pip_requirements_override_fails(
    hermes_checkout: Path, tmp_path: Path
) -> None:
    python = _venv_python(tmp_path)
    proc = subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "-r",
            str(OVERRIDES),
            "-e",
            f"{hermes_checkout}[web]",
            "hermes-a365[bridge]==1.0.1",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "ResolutionImpossible" in proc.stdout + proc.stderr


@pytest.mark.parametrize("extra", ["web", "all"], ids=lambda e: f"dashboard-{e}")
def test_documented_uv_dashboard_bridge_install(
    hermes_checkout: Path, tmp_path: Path, extra: str
) -> None:
    """Revert-failing: installed versions must match the documented override row."""
    python = _venv_python(tmp_path)
    proc = _uv_pip(
        python,
        "--override",
        "overrides.txt",
        "-e",
        f"{hermes_checkout}[{extra}]",
        "hermes-a365[bridge]==1.0.1",
    )
    assert proc.returncode == 0, proc.stderr
    fastapi_v = Version(_pip_show_version(python, "fastapi"))
    assert fastapi_v in SpecifierSet(">=0.143,<1")
    assert Version(_pip_show_version(python, "starlette")) == Version("1.10.0")
    assert Version(_pip_show_version(python, "uvicorn")) == Version("0.54.0")
    assert Version(_pip_show_version(python, "python-multipart")) == Version("0.0.34")
    assert Version(_pip_show_version(python, "PyJWT")) == Version("2.15.1")
    assert Version(_pip_show_version(python, "cryptography")) == Version("50.0.2")
    _checks_clean(python)
    if os.environ.get("GITHUB_ACTIONS") == "true" and extra == "web":
        evidence_dir = ROOT / "issue-220-evidence"
        evidence_dir.mkdir(exist_ok=True)
        (evidence_dir / "fastapi.txt").write_text(str(fastapi_v))
        (evidence_dir / "starlette.txt").write_text(_pip_show_version(python, "starlette"))


def test_issue220_live_core_plus_bridge_install(hermes_checkout: Path, tmp_path: Path) -> None:
    python = _venv_python(tmp_path)
    proc = _uv_pip(python, "-e", str(hermes_checkout), "hermes-a365[bridge]==1.0.1")
    assert proc.returncode == 0, proc.stderr
    assert Version(_pip_show_version(python, "fastapi")) in SpecifierSet(">=0.141.1,<1")
    assert Version(_pip_show_version(python, "starlette")) >= Version("1.3.1")
    assert Version(_pip_show_version(python, "uvicorn")) >= Version("0.31.0")
    assert Version(_pip_show_version(python, "python-multipart")) >= Version("0.0.9")
    assert Version(_pip_show_version(python, "PyJWT")) == Version("2.15.1")
    assert Version(_pip_show_version(python, "cryptography")) == Version("50.0.2")
    _checks_clean(python)


def test_issue220_live_catalog_all_without_bridge(hermes_checkout: Path, tmp_path: Path) -> None:
    python = _venv_python(tmp_path)
    proc = _uv_pip(
        python,
        "-e",
        f"{hermes_checkout}[all]",
        "hermes-a365==1.0.1",
    )
    assert proc.returncode == 0, proc.stderr
    assert Version(_pip_show_version(python, "fastapi")) == Version("0.133.1")
    assert Version(_pip_show_version(python, "starlette")) == Version("1.10.0")
    assert Version(_pip_show_version(python, "PyJWT")) == Version("2.15.1")
    assert Version(_pip_show_version(python, "cryptography")) == Version("50.0.2")
    _checks_clean(python)
