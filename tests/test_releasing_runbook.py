"""Behavioural checks for the operator releasing runbook."""

from __future__ import annotations

import re
from pathlib import Path

_RUNBOOK = Path(__file__).parents[1] / "references" / "releasing.md"


def _runbook_text() -> str:
    return _RUNBOOK.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    pattern = re.compile(
        rf"^## {re.escape(heading)}\s*$",
        flags=re.MULTILINE,
    )
    match = pattern.search(text)
    if match is None:
        return ""
    start = match.end()
    next_heading = re.search(r"^## ", text[start:], flags=re.MULTILINE)
    end = start + next_heading.start() if next_heading else len(text)
    return text[start:end]


def _before_mint_step_five(text: str) -> str:
    section = _section(text, "Before you mint the tag")
    step = re.search(
        r"^5\. The release owner.*?(?=^## |\Z)",
        section,
        flags=re.MULTILINE | re.DOTALL,
    )
    return step.group(0) if step else ""


def test_mint_stable_and_prerelease_ui_flags() -> None:
    mint = _section(_runbook_text(), "Mint the tag")

    stable_start = mint.index("For a stable `X.Y.Z`")
    stable_end = mint.index("For a semver prerelease")
    stable_block = mint[stable_start:stable_end]
    assert "pre-release** unchecked" in stable_block
    assert "check **Set as the latest release**" in stable_block

    prerelease_start = mint.index("For a semver prerelease")
    prerelease_end = mint.index("- Publish the release")
    prerelease_block = mint[prerelease_start:prerelease_end]
    assert "check **Set as a pre-release**" in prerelease_block
    assert "pre-release** unchecked" not in prerelease_block
    assert "latest release** unchecked" in prerelease_block


def test_notes_approved_by_sha256_before_tag() -> None:
    step_five = _before_mint_step_five(_runbook_text())

    assert "release owner approves" in step_five
    assert "notes.md" in step_five
    assert "sha256" in step_five
    assert "before the tag" in step_five


def test_readback_uses_gh_and_pypi_digests() -> None:
    readback = _section(_runbook_text(), "Read back after release")

    assert "gh release view" in readback
    view_match = re.search(r"gh release view[^\n]*--json ([^\n]+)", readback)
    assert view_match is not None
    assert "isLatest" not in view_match.group(1)
    assert "body,isPrerelease,name" in view_match.group(1)
    assert "gh release list" in readback
    assert "tagName,isLatest,isPrerelease" in readback

    pypi_start = readback.index("PyPI version page")
    pypi_end = readback.index("SHA256SUMS", pypi_start)
    pypi_bullet = readback[pypi_start:pypi_end]
    assert "pypi.org/project/hermes-a365/X.Y.Z/" in pypi_bullet
    assert "`X.Y.Z`" in pypi_bullet
    assert "sha256sum --check SHA256SUMS" in readback
    assert "`name` equals the approved title exactly" in readback
    assert (
        "release `body` equals the sha256 recorded for the approved `notes.md`"
        in readback
    )
    assert "trailing newline" in readback
    assert "semver prerelease is not Latest" in readback
    assert "no other stable release is newer or equal" in readback
    list_row_start = readback.index("In the list output")
    list_row = readback[list_row_start : readback.index("- The [PyPI version page]")]
    list_row_collapsed = re.sub(r"\s+", " ", list_row)
    assert "isLatest` true only when" in list_row_collapsed
    assert "newer or equal" in list_row_collapsed
    assert (
        "`isLatest` true and `isPrerelease` false for a stable release"
        not in readback
    )
