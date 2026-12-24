"""Fail-closed merge_group verification for redundant main-push dedup."""

import json
import re
import urllib.request

WORKFLOW_PATH = ".github/workflows/test.yml"
REQUIRED_MAIN_PUSH_JOBS = (
    "test (ubuntu-latest, Python 3.11)",
    "test (ubuntu-latest, Python 3.14)",
    "wheel smoke (fresh install)",
)
MAX_PAGES = 5
MAX_CANDIDATE_RUNS = 5
REQUEST_TIMEOUT_S = 10
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REPO = re.compile(r"^[^/]+/[^/]+$")


def _get(url: str, token: str, fetch_json):
    if fetch_json is not None:
        out = fetch_json(url)
        return (out[0], out[1]) if isinstance(out, tuple) else (out, None)
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
        return json.loads(resp.read().decode()), resp.headers.get("Link")


def _pages(url: str, token: str, fetch_json, key: str):
    rows, cur = [], url
    for _ in range(MAX_PAGES):
        data, link = _get(cur, token, fetch_json)
        batch = data.get(key) if isinstance(data, dict) else None
        if not isinstance(batch, list):
            return [], True
        rows.extend(batch)
        nxt = None
        if link:
            for part in link.split(","):
                if 'rel="next"' in part and (m := re.search(r"<([^>]+)>", part)):
                    nxt = m.group(1)
                    break
        if not nxt:
            return rows, False
        cur = nxt
    return rows, True


def has_verified_merge_group_success(
    repo: str,
    head_sha: str,
    token: str,
    api_url: str = "https://api.github.com",
    *,
    fetch_json=None,
) -> bool:
    try:
        if not (
            repo
            and _REPO.match(repo)
            and head_sha
            and _SHA.match(head_sha)
            and token
            and api_url.startswith("https://")
        ):
            return False
        base = api_url.rstrip("/")
        runs_url = (
            f"{base}/repos/{repo}/actions/workflows/test.yml/runs"
            f"?event=merge_group&head_sha={head_sha}&per_page=100"
        )
        runs, _ = _pages(runs_url, token, fetch_json, "workflow_runs")

        def run_ok(run: dict) -> bool:
            path = run.get("path") or ""
            return (
                run.get("event") == "merge_group"
                and run.get("head_sha") == head_sha
                and run.get("status") == "completed"
                and run.get("conclusion") == "success"
                and (run.get("repository") or {}).get("full_name") == repo
                and (path == WORKFLOW_PATH or path.startswith(f"{WORKFLOW_PATH}@"))
                and isinstance(run.get("id"), int)
            )

        for run in [r for r in runs if run_ok(r)][:MAX_CANDIDATE_RUNS]:
            jobs, trunc = _pages(
                f"{base}/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100",
                token,
                fetch_json,
                "jobs",
            )
            names = {
                j["name"]
                for j in jobs
                if j.get("status") == "completed"
                and j.get("conclusion") == "success"
                and isinstance(j.get("name"), str)
            }
            if all(n in names for n in REQUIRED_MAIN_PUSH_JOBS):
                return True
            if trunc:
                break
        return False
    except Exception:
        return False
