"""README currency guards for post-1.0 documentation sweep (issue #399, slice S1)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"


def test_readme_status_and_supported_modes() -> None:
    text = README.read_text()

    status = text.split("## Status", 1)[1].split("## What works today", 1)[0]

    assert "releases/latest" in status
    assert "CHANGELOG.md" in status
    assert "v0.9.9" not in status or "latest release" not in status.lower()
    assert "Recent releases" not in text

    for needle in (
        "v2026.4.30",
        "0.12.0",
        "v2026.6.19",
        "0.17.0",
        "v2026.9.7",
        "0.21.1",
        "gateway.standalone: true",
        "unsupported_multiplex",
        "HERMES_BRIDGE_PORT",
        "extra.port",
        "3978",
    ):
        assert needle in text, needle

    assert "#414" in text
    assert "1.27" in text
    assert "1.21 manifest" not in text

    assert "[#21]" in text or "(#21)" in text or "/issues/21)" in text
    assert "[#174]" in text or "/issues/174)" in text
    assert "[#81]" in text or "/issues/81)" in text

    stale_invokes = (
        "InvokeContext",
        "TokenFactory",
        "#18's `InvokeContext`",
        "Once #18's",
    )
    assert not any(s in text for s in stale_invokes), "stale #18 prospective routing text"
