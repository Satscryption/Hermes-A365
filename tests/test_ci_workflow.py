"""Tests for same-SHA main-push CI deduplication after merge-group runs."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
TEST_WORKFLOW = ROOT / ".github" / "workflows" / "test.yml"

sys.path.insert(0, str(SCRIPTS))
import ci_merge_group_dedup as dedup  # noqa: E402

REPO = "Satscryption/Hermes-A365"
SHA = "c215bce2b11b94412b38cf97c544b429440b57d7"


def _workflow() -> dict:
    return yaml.load(TEST_WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def _plan_script() -> str:
    run = _workflow()["jobs"]["plan"]["steps"][-1]["run"]
    match = re.search(r"python3 - <<'PY'\n(.*)\n\s*PY", run, re.DOTALL)
    assert match, "plan inline script not found"
    return match.group(1)


def _run_record(
    *,
    sha: str = SHA,
    event: str = "merge_group",
    conclusion: str = "success",
    path: str = dedup.WORKFLOW_PATH,
    run_id: int = 1,
) -> dict:
    return {
        "id": run_id,
        "event": event,
        "head_sha": sha,
        "status": "completed",
        "conclusion": conclusion,
        "path": path,
        "repository": {"full_name": REPO},
    }


def _job(name: str, *, conclusion: str = "success") -> dict:
    return {"name": name, "status": "completed", "conclusion": conclusion}


def _all_jobs() -> list[dict]:
    return [_job(n) for n in dedup.REQUIRED_MAIN_PUSH_JOBS]


def _fetch_factory(
    runs: list[dict] | None = None,
    jobs_by_run: dict[int, list[dict]] | None = None,
    runs_pages: list[tuple[list[dict], str | None]] | None = None,
) -> Any:
    jobs_by_run = jobs_by_run or {}

    def fetch(url: str):
        if "/jobs?" in url:
            run_id = int(re.search(r"/runs/(\d+)/jobs", url).group(1))
            jobs = jobs_by_run.get(run_id, [])
            return {"jobs": jobs}, None
        if runs_pages:
            if not hasattr(fetch, "_page"):
                fetch._page = 0  # type: ignore[attr-defined]
            page = fetch._page  # type: ignore[attr-defined]
            fetch._page += 1  # type: ignore[attr-defined]
            batch, link = runs_pages[min(page, len(runs_pages) - 1)]
            return {"workflow_runs": batch}, link
        return {"workflow_runs": runs or []}, None

    return fetch


def test_ac1_verified_merge_group_success_true() -> None:
    runs = [_run_record(path=f"{dedup.WORKFLOW_PATH}@refs/heads/main")]
    jobs = {1: _all_jobs()}
    assert (
        dedup.has_verified_merge_group_success(
            REPO, SHA, "tok", fetch_json=_fetch_factory(runs=runs, jobs_by_run=jobs)
        )
        is True
    )


def test_ac1_pagination_page_two_match() -> None:
    good = _run_record(run_id=99)
    pages = [
        ([], '<https://api.github.com/next>; rel="next"'),
        ([good], None),
    ]
    jobs = {99: _all_jobs()}
    assert (
        dedup.has_verified_merge_group_success(
            REPO,
            SHA,
            "tok",
            fetch_json=_fetch_factory(runs_pages=pages, jobs_by_run=jobs),
        )
        is True
    )


def test_ac2_docs_only_merge_group_jobs_skipped() -> None:
    runs = [_run_record()]
    jobs = {
        1: [
            _job("test (ubuntu-latest, Python 3.11)", conclusion="skipped"),
            _job("test (ubuntu-latest, Python 3.14)", conclusion="skipped"),
            _job("wheel smoke (fresh install)", conclusion="skipped"),
        ]
    }
    assert (
        dedup.has_verified_merge_group_success(
            REPO, SHA, "tok", fetch_json=_fetch_factory(runs=runs, jobs_by_run=jobs)
        )
        is False
    )


def test_ac2_partial_job_success() -> None:
    runs = [_run_record()]
    jobs = {
        1: [
            _job("test (ubuntu-latest, Python 3.11)"),
            _job("test (ubuntu-latest, Python 3.14)"),
            _job("wheel smoke (fresh install)", conclusion="skipped"),
        ]
    }
    assert (
        dedup.has_verified_merge_group_success(
            REPO, SHA, "tok", fetch_json=_fetch_factory(runs=runs, jobs_by_run=jobs)
        )
        is False
    )


def test_ac2_negative_controls() -> None:
    token = "tok"
    all_ok = _fetch_factory(runs=[_run_record()], jobs_by_run={1: _all_jobs()})

    def bad_run(**kw: Any) -> bool:
        runs = [_run_record(**kw)]
        return dedup.has_verified_merge_group_success(
            REPO, SHA, token, fetch_json=_fetch_factory(runs=runs, jobs_by_run={1: _all_jobs()})
        )

    assert dedup.has_verified_merge_group_success(REPO, SHA, "", fetch_json=all_ok) is False
    assert (
        dedup.has_verified_merge_group_success(
            REPO, SHA, token, "http://127.0.0.1", fetch_json=all_ok
        )
        is False
    )
    assert bad_run(sha="z" * 40) is False
    assert bad_run(event="push") is False
    assert bad_run(conclusion="failure") is False
    assert bad_run(path="other.yml") is False
    assert (
        dedup.has_verified_merge_group_success(
            "other/repo",
            SHA,
            token,
            fetch_json=_fetch_factory(
                runs=[_run_record()],
                jobs_by_run={1: _all_jobs()},
            ),
        )
        is False
    )

    def boom(_url: str):
        raise OSError("network down")

    assert dedup.has_verified_merge_group_success(REPO, SHA, token, fetch_json=boom) is False


def test_ac2_truncated_jobs_pagination_fails_closed() -> None:
    runs = [_run_record()]
    link = '<https://api.github.com/more-jobs>; rel="next"'

    def fetch(url: str):
        if "/jobs?" in url:
            return ({"jobs": [_job("test (ubuntu-latest, Python 3.11)")]}, link)
        return {"workflow_runs": runs}, None

    assert dedup.has_verified_merge_group_success(REPO, SHA, "tok", fetch_json=fetch) is False


def test_ac3_plan_script_import_only_on_main_push_branch() -> None:
    script = _plan_script()
    assert "ci_merge_group_dedup" in script
    assert script.index("if main_push and not docs_only:") < script.index("ci_merge_group_dedup")


def test_ac4_job_names_and_plan_contracts() -> None:
    wf = _workflow()
    plan = wf["jobs"]["plan"]
    assert plan["permissions"] == {"contents": "read", "actions": "read"}
    checkout = plan["steps"][0]
    assert checkout["if"] == (
        "inputs.full-suite != true && (github.event_name == 'pull_request' || "
        "github.event_name == 'merge_group' || "
        "(github.event_name == 'push' && github.ref == 'refs/heads/main'))"
    )
    assert checkout["with"]["fetch-depth"] in (0, "0")
    unit_name = wf["jobs"]["unit"]["name"]
    expected = (
        unit_name.replace("${{ matrix.os }}", "ubuntu-latest").replace(
            "${{ matrix.python-version }}", "3.11"
        ),
        unit_name.replace("${{ matrix.os }}", "ubuntu-latest").replace(
            "${{ matrix.python-version }}", "3.14"
        ),
        wf["jobs"]["wheel-smoke"]["name"],
    )
    assert expected == dedup.REQUIRED_MAIN_PUSH_JOBS
    run = plan["steps"][-1]["run"]
    for ver in ("3.11", "3.12", "3.13", "3.14"):
        assert f'"{ver}"' in run
    text = TEST_WORKFLOW.read_text()
    assert "permissions:\n  contents: read\n" in text
    assert "dedup_skip" in plan["outputs"]


def _run_plan_subprocess(
    tmp_path: Path,
    *,
    fixture: str,
    touch_code: bool = True,
) -> dict[str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    path = repo / "src" / "hermes_a365"
    path.mkdir(parents=True)
    (path / "foo.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    if touch_code:
        (path / "foo.py").write_text("x = 2\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "code"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    before = subprocess.check_output(["git", "rev-parse", "HEAD~1"], cwd=repo, text=True).strip()

    if fixture == "verified":
        api_map = _api_fixture_verified(head)
    else:
        api_map = _api_fixture_docs_only_merge_group(head)

    site = tmp_path / "sitecustomize.py"
    site.write_text(
        textwrap.dedent(
            f"""
            import json
            import urllib.error
            import urllib.request

            _MAP = json.loads({json.dumps(json.dumps(api_map))})

            class _Resp:
                def __init__(self, body, headers=None):
                    self._body = body
                    self.headers = headers or {{}}

                def read(self):
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            _real = urllib.request.urlopen

            def urlopen(req, *args, **kwargs):
                url = req.full_url if hasattr(req, "full_url") else req
                if isinstance(url, str) and url.startswith("https://api.github.com/"):
                    key = url.split("api.github.com", 1)[1]
                    if key not in _MAP:
                        raise urllib.error.HTTPError(url, 404, "missing", None, None)
                    body, link = _MAP[key]
                    hdr = {{"Link": link}} if link else {{}}
                    return _Resp(json.dumps(body).encode(), hdr)
                return _real(req, *args, **kwargs)

            urllib.request.urlopen = urlopen
            """
        )
    )

    event = {
        "before": before,
        "after": head,
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event))

    out_path = tmp_path / "out.txt"
    env = os.environ.copy()
    env.update(
        {
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_OUTPUT": str(out_path),
            "GITHUB_SHA": head,
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_TOKEN": "test-token",
            "GITHUB_API_URL": "https://api.github.com",
            "FORCE_FULL": "false",
            "PYTHONPATH": str(tmp_path) + os.pathsep + str(SCRIPTS),
        }
    )
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "ci_merge_group_dedup.py").write_text(
        (SCRIPTS / "ci_merge_group_dedup.py").read_text()
    )
    proc = subprocess.run(
        [sys.executable, "-c", _plan_script()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    outputs: dict[str, str] = {}
    for line in out_path.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            outputs[k] = v
    outputs["_stdout"] = proc.stdout
    return outputs


def _api_fixture_verified(head: str) -> dict[str, tuple[dict, str | None]]:
    run = _run_record(sha=head, run_id=42)
    jobs = {n: _job(n) for n in dedup.REQUIRED_MAIN_PUSH_JOBS}
    return {
        f"/repos/{REPO}/actions/workflows/test.yml/runs"
        f"?event=merge_group&head_sha={head}&per_page=100": (
            {"workflow_runs": [run]},
            None,
        ),
        f"/repos/{REPO}/actions/runs/42/jobs?per_page=100": (
            {"jobs": list(jobs.values())},
            None,
        ),
    }


def _api_fixture_docs_only_merge_group(head: str) -> dict[str, tuple[dict, str | None]]:
    run = _run_record(sha=head, run_id=7)
    skipped = [
        _job("test (ubuntu-latest, Python 3.11)", conclusion="skipped"),
        _job("test (ubuntu-latest, Python 3.14)", conclusion="skipped"),
        _job("wheel smoke (fresh install)", conclusion="skipped"),
    ]
    return {
        f"/repos/{REPO}/actions/workflows/test.yml/runs"
        f"?event=merge_group&head_sha={head}&per_page=100": (
            {"workflow_runs": [run]},
            None,
        ),
        f"/repos/{REPO}/actions/runs/7/jobs?per_page=100": ({"jobs": skipped}, None),
    }


def test_ac5_subprocess_verified_merge_group_dedup_skip(tmp_path: Path) -> None:
    outputs = _run_plan_subprocess(tmp_path, fixture="verified")
    assert outputs["unit"] == "false"
    assert outputs["full"] == "false"
    assert outputs["wheel"] == "false"
    assert outputs["dedup_skip"] == "true"
    matrix = json.loads(outputs["matrix"])
    assert matrix["include"] == [
        {"os": "ubuntu-latest", "python-version": "3.11"},
        {"os": "ubuntu-latest", "python-version": "3.14"},
    ]


def test_ac5_subprocess_docs_only_merge_group_runs_main_push(tmp_path: Path) -> None:
    outputs = _run_plan_subprocess(tmp_path, fixture="docs_only")
    assert outputs["unit"] == "true"
    assert outputs["wheel"] == "true"
    assert outputs["dedup_skip"] == "false"
