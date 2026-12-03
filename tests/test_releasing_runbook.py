"""Behavioural checks for the operator releasing runbook."""

from __future__ import annotations

import re
from pathlib import Path

_RUNBOOK = Path(__file__).parents[1] / "references" / "releasing.md"


def _runbook_text() -> str:
    return _RUNBOOK.read_text(encoding="utf-8")


def test_stable_release_mints_as_latest_with_approved_preflight_text() -> None:
    text = _runbook_text()

    assert "sha256" in text and "notes.md" in text
    assert re.search(
        r"release owner approves.*notes\.md",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    ), "runbook must require notes approval before minting the tag"
    assert "metadata.json" in text and "`title`" in text

    assert re.search(
        r"stable.*pre-release.*unchecked.*latest release.*checked",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    ) or (
        "pre-release** unchecked" in text
        and "latest release**" in text
        and "stable" in text
    )

    assert "placeholders" not in text.lower()
    assert "Title and description:" not in text


def test_readback_uses_gh_and_pypi_digests() -> None:
    text = _runbook_text()

    assert "Read back after release" in text
    assert "gh release view" in text
    assert "--json body,isLatest,isPrerelease,name" in text
    assert "SHA256SUMS" in text
    assert "pypi" in text.lower()