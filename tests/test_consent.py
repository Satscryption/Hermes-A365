"""Tests for hermes_a365.consent.

Polling tests monkeypatch ``time.sleep``/``time.monotonic`` so the suite
remains hermetic and fast. URL rendering uses the real Jinja env against
``templates/consent-url.txt.j2``.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

import hermes_a365.consent as consent_mod
from hermes_a365.bot_service import CommandResult
from hermes_a365.consent import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    _consent_az_graph_get,
    _consent_preflight,
    _consent_preflight_allowed_urls,
    load_tenant_and_app,
    main,
    poll_for_consent,
    render_consent_url,
)
from hermes_a365.entra_state import (
    EntraStateError,
    blueprint_consent_grants_url,
    service_principals_by_app_id_url,
)

_PROFILE_TENANT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_PROFILE_APP = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_SP_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
_SENSITIVE_MARKER = "walk-fake-bearer-TOKEN-leak-marker"

# ---------------------------------------------------------------------------
# Test double for QuerySource
# ---------------------------------------------------------------------------

# Output strings the v0.2 status._classify_scopes_output classifier reads
# as ``ok`` / ``warn``. Pinned here so changes to the heuristic surface
# as a test failure rather than silent drift.
_OK_OUTPUT = "Blueprint scopes: all consented (granted)"
_PENDING_OUTPUT = "Blueprint scopes: not consented yet"


class _StubQuerySource:
    """Minimal QuerySource — only ``query_blueprint_scopes`` is used.

    ``responses`` is a list whose first len(responses)-1 elements are returned
    in order; the last element is repeated forever. Each element is the raw
    text the CLI would print (or ``None`` for "still awaiting auth").
    """

    def __init__(
        self,
        responses: list[str | None],
        *,
        available: bool = True,
    ) -> None:
        self.responses = list(responses)
        self.available = available
        self.calls = 0

    def query_blueprint_scopes(
        self, *, agent_name: str, tenant_id: str | None = None
    ) -> str | None:
        self.calls += 1
        idx = min(self.calls - 1, len(self.responses) - 1)
        return self.responses[idx]

    def query_instance_scopes(
        self, *, agent_name: str, tenant_id: str | None = None
    ) -> str | None:
        # Not exercised by consent.py; satisfies the protocol.
        return None


# ---------------------------------------------------------------------------
# URL rendering
# ---------------------------------------------------------------------------


class TestRenderConsentUrl:
    def test_basic(self) -> None:
        tenant = "contoso.onmicrosoft.com"
        app_id = "9e2d1f73-3c5b-49a1-bf2d-77a812f5c4e0"
        url = render_consent_url(tenant, app_id)
        parsed = urlparse(url)
        assert parsed.scheme == "https"
        assert parsed.hostname == "login.microsoftonline.com"
        assert parsed.path == f"/{tenant}/v2.0/adminconsent"
        params = parse_qs(parsed.query, keep_blank_values=True)
        assert params["client_id"] == [app_id]
        assert params["redirect_uri"] == ["https://entra.microsoft.com/TokenAuthorize"]
        assert "scope" in params

    def test_render_consent_url_requests_exact_blueprint_graph_scopes(self) -> None:
        tenant = "fabrikam.onmicrosoft.com"
        app_id = "11111111-1111-1111-1111-111111111111"
        url = render_consent_url(tenant, app_id)
        parsed = urlparse(url)
        assert parsed.scheme == "https"
        assert parsed.hostname == "login.microsoftonline.com"
        assert parsed.path == f"/{tenant}/v2.0/adminconsent"
        params = parse_qs(parsed.query, keep_blank_values=True)
        assert set(params.keys()) == {"client_id", "scope", "redirect_uri"}
        assert params["client_id"] == [app_id]
        assert params["redirect_uri"] == ["https://entra.microsoft.com/TokenAuthorize"]

        expected_scope_names = (
            "Mail.ReadWrite",
            "Mail.Send",
            "Chat.ReadWrite",
            "User.Read.All",
            "Sites.Read.All",
            "Files.ReadWrite.All",
            "ChannelMessage.Read.All",
            "ChannelMessage.Send",
        )
        scope_tokens = params["scope"][0].split()
        assert len(scope_tokens) == 8
        for name in expected_scope_names:
            assert f"https://graph.microsoft.com/{name}" in scope_tokens
        joined = params["scope"][0]
        assert "/.default" not in joined
        assert "offline_access" not in joined

    def test_no_trailing_newline(self) -> None:
        url = render_consent_url("t", "a")
        assert not url.endswith("\n")

    @pytest.mark.parametrize("tenant,app_id", [("", "x"), ("x", ""), ("", "")])
    def test_empty_inputs_rejected(self, tenant: str, app_id: str) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            render_consent_url(tenant, app_id)


# ---------------------------------------------------------------------------
# load_tenant_and_app
# ---------------------------------------------------------------------------


class TestLoadTenantAndApp:
    def test_missing_env_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="register"):
            load_tenant_and_app(tmp_path)

    def test_missing_keys_raises(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A365_TENANT_ID=t\n")  # no app id
        with pytest.raises(KeyError, match="A365_APP_ID"):
            load_tenant_and_app(tmp_path)

    def test_happy_path(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A365_TENANT_ID=contoso\nA365_APP_ID=appid-123\n")
        tenant, app_id = load_tenant_and_app(tmp_path)
        assert tenant == "contoso"
        assert app_id == "appid-123"


# ---------------------------------------------------------------------------
# poll_for_consent
# ---------------------------------------------------------------------------


class TestPollForConsent:
    def _patch_time(
        self, monkeypatch: pytest.MonkeyPatch, *, ticks: list[float] | None = None
    ) -> list[float]:
        """Monkeypatch ``time.sleep`` to advance a virtual clock instead of waiting."""
        sleep_calls: list[float] = []
        clock = {"now": 0.0}

        def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            clock["now"] += seconds

        def fake_monotonic() -> float:
            if ticks:
                return ticks.pop(0)
            return clock["now"]

        monkeypatch.setattr(consent_mod.time, "sleep", fake_sleep)
        monkeypatch.setattr(consent_mod.time, "monotonic", fake_monotonic)
        return sleep_calls

    def test_unavailable_raises_runtime(self) -> None:
        qs = _StubQuerySource([], available=False)
        with pytest.raises(RuntimeError, match="unavailable"):
            poll_for_consent(qs, agent_name="alpha")

    def test_invalid_interval(self) -> None:
        qs = _StubQuerySource([_OK_OUTPUT])
        with pytest.raises(ValueError, match="interval"):
            poll_for_consent(qs, agent_name="alpha", interval=0)

    def test_invalid_timeout(self) -> None:
        qs = _StubQuerySource([_OK_OUTPUT])
        with pytest.raises(ValueError, match="timeout"):
            poll_for_consent(qs, agent_name="alpha", timeout=0)

    def test_granted_on_first_call_returns_true_no_sleep(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sleeps = self._patch_time(monkeypatch)
        qs = _StubQuerySource([_OK_OUTPUT])
        assert poll_for_consent(qs, agent_name="alpha") is True
        assert qs.calls == 1
        assert sleeps == []  # never slept

    def test_granted_on_third_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sleeps = self._patch_time(monkeypatch)
        qs = _StubQuerySource([_PENDING_OUTPUT, _PENDING_OUTPUT, _OK_OUTPUT])
        assert (
            poll_for_consent(qs, agent_name="alpha", interval=5, timeout=300) is True
        )
        assert qs.calls == 3
        assert sleeps == [5, 5]  # slept twice between three queries

    def test_timeout_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch_time(monkeypatch)
        qs = _StubQuerySource([_PENDING_OUTPUT])  # always pending
        # Tight timeout: 5 seconds, interval 5 → at most one query and a final check.
        assert poll_for_consent(qs, agent_name="alpha", interval=5, timeout=5) is False
        # At least one call to query_blueprint_scopes
        assert qs.calls >= 1

    def test_none_response_treated_as_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_time(monkeypatch)
        qs = _StubQuerySource([None, None, _OK_OUTPUT])
        assert (
            poll_for_consent(qs, agent_name="alpha", interval=1, timeout=100) is True
        )

    def test_tenant_id_threaded_through_to_query(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """tenant_id from the CLI flag should reach query_blueprint_scopes."""
        self._patch_time(monkeypatch)

        captured: list[str | None] = []

        class _Capturing(_StubQuerySource):
            def query_blueprint_scopes(
                self, *, agent_name: str, tenant_id: str | None = None
            ) -> str | None:
                captured.append(tenant_id)
                return super().query_blueprint_scopes(
                    agent_name=agent_name, tenant_id=tenant_id
                )

        qs = _Capturing([_OK_OUTPUT])
        poll_for_consent(qs, agent_name="alpha", tenant_id="t-123")
        assert captured == ["t-123"]

    def test_default_interval_and_timeout_constants(self) -> None:
        # Sanity: spec says 5s / 5min defaults.
        assert DEFAULT_POLL_INTERVAL_SECONDS == 5.0
        assert DEFAULT_TIMEOUT_SECONDS == 300.0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class _StubCommandRunner:
    def __init__(self, responses: list[CommandResult | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[list[str]] = []

    def run(self, argv: list[str], *, timeout: float = 120.0) -> CommandResult:
        self.calls.append(list(argv))
        if not self._responses:
            raise AssertionError("no more stub responses")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TestConsentAzGraphTransport:
    def test_allowed_preflight_url_invokes_runner(self) -> None:
        app_id = _PROFILE_APP
        allowed = _consent_preflight_allowed_urls(app_id)
        url = service_principals_by_app_id_url(app_id)
        body = json.dumps({"value": [{"id": _SP_ID, "appId": app_id}]})
        runner = _StubCommandRunner([CommandResult(argv=[], returncode=0, stdout=body)])
        payload = _consent_az_graph_get(
            url, allowed=allowed, runner=runner, transport_reason=[]
        )
        assert payload is not None
        assert runner.calls and runner.calls[0][0] == "az"

    def test_disallowed_url_never_calls_runner(self) -> None:
        allowed = frozenset({blueprint_consent_grants_url(_SP_ID)})
        url = service_principals_by_app_id_url(_PROFILE_APP)
        runner = _StubCommandRunner([])
        with pytest.raises(EntraStateError):
            _consent_az_graph_get(
                url, allowed=allowed, runner=runner, transport_reason=[]
            )
        assert runner.calls == []

    def test_nonzero_exit_returns_none_without_using_stdout(self) -> None:
        allowed = _consent_preflight_allowed_urls(_PROFILE_APP)
        url = service_principals_by_app_id_url(_PROFILE_APP)
        stdout = json.dumps({"value": [{"id": _SP_ID}]})
        runner = _StubCommandRunner(
            [CommandResult(argv=[], returncode=1, stdout=stdout, stderr="denied")]
        )
        assert (
            _consent_az_graph_get(
                url, allowed=allowed, runner=runner, transport_reason=[]
            )
            is None
        )

    def test_malformed_json_returns_none(self) -> None:
        allowed = _consent_preflight_allowed_urls(_PROFILE_APP)
        url = service_principals_by_app_id_url(_PROFILE_APP)
        runner = _StubCommandRunner([CommandResult(argv=[], returncode=0, stdout="[")])
        assert (
            _consent_az_graph_get(
                url, allowed=allowed, runner=runner, transport_reason=[]
            )
            is None
        )

    def test_poll_grants_url_allowed(self) -> None:
        sp = _SP_ID
        allowed = frozenset({blueprint_consent_grants_url(sp)})
        url = blueprint_consent_grants_url(sp)
        runner = _StubCommandRunner([CommandResult(argv=[], returncode=0, stdout='{"value":[]}')])
        assert _consent_az_graph_get(
            url, allowed=allowed, runner=runner, transport_reason=[]
        ) == {"value": []}

    def test_transport_os_error_returns_none(self) -> None:
        from hermes_a365.bot_service import BotServiceError

        allowed = _consent_preflight_allowed_urls(_PROFILE_APP)
        url = service_principals_by_app_id_url(_PROFILE_APP)
        runner = _StubCommandRunner([BotServiceError("failed to run 'az': not found")])
        assert (
            _consent_az_graph_get(
                url, allowed=allowed, runner=runner, transport_reason=[]
            )
            is None
        )

    def test_preflight_transport_timeout_safe_reason(self) -> None:
        from hermes_a365.bot_service import BotServiceError

        tenant_json = json.dumps({"tenantId": _PROFILE_TENANT})
        runner = _StubCommandRunner(
            [
                CommandResult(argv=[], returncode=0, stdout=tenant_json),
                BotServiceError("az rest timed out after 15s"),
            ]
        )
        reason = _consent_preflight(_PROFILE_TENANT, _PROFILE_APP, runner=runner)
        assert reason is not None
        assert "timed out" in reason.lower()


class TestCli:
    def _bootstrap_env(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A365_TENANT_ID=contoso\nA365_APP_ID=APPID\n")

    def _bootstrap_env_guids(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text(
            f"A365_TENANT_ID={_PROFILE_TENANT}\nA365_APP_ID={_PROFILE_APP}\n"
        )

    def _patch_preflight_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(consent_mod, "_consent_preflight", lambda *a, **k: None)

    def test_print_url_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        qs = _StubQuerySource([], available=False)
        monkeypatch.setattr(consent_mod, "get_query_source", lambda: qs)
        rc = main(["--print-url-only"])
        assert rc == 0
        out = capsys.readouterr().out.strip()
        assert out.count("\n") == 0
        parsed = urlparse(out)
        assert parsed.path.endswith("/v2.0/adminconsent")
        assert "contoso" in parsed.path
        params = parse_qs(parsed.query, keep_blank_values=True)
        assert params["client_id"] == ["APPID"]
        browser.open.assert_not_called()
        assert qs.calls == 0

    def test_explicit_tenant_id_mismatch_exits_2_before_url(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        profile_tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        (tmp_path / ".env").write_text(
            f"A365_TENANT_ID={profile_tenant}\nA365_APP_ID=APPID\n"
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        qs = _StubQuerySource([], available=False)
        monkeypatch.setattr(consent_mod, "get_query_source", lambda: qs)
        rc = main(
            [
                "--print-url-only",
                "--tenant-id",
                "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            ]
        )
        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "does not match" in captured.err
        browser.open.assert_not_called()
        assert qs.calls == 0

    def test_explicit_tenant_id_whitespace_exits_2_before_url(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        profile_tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        (tmp_path / ".env").write_text(
            f"A365_TENANT_ID={profile_tenant}\nA365_APP_ID=APPID\n"
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        qs = _StubQuerySource([], available=False)
        monkeypatch.setattr(consent_mod, "get_query_source", lambda: qs)
        rc = main(["--print-url-only", "--tenant-id", "   "])
        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "must not be empty" in captured.err
        browser.open.assert_not_called()
        assert qs.calls == 0

    def test_explicit_tenant_id_non_uuid_exits_2_stderr_no_az_hint(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        profile_tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        (tmp_path / ".env").write_text(
            f"A365_TENANT_ID={profile_tenant}\nA365_APP_ID=APPID\n"
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        qs = _StubQuerySource([], available=False)
        monkeypatch.setattr(consent_mod, "get_query_source", lambda: qs)
        rc = main(["--print-url-only", "--tenant-id", "not-a-uuid"])
        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "does not match" in captured.err
        assert "az account show" not in captured.err
        browser.open.assert_not_called()
        assert qs.calls == 0

    def test_explicit_tenant_id_domain_mismatch_exits_2_stderr_no_az_hint(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        (tmp_path / ".env").write_text(
            "A365_TENANT_ID=contoso.onmicrosoft.com\nA365_APP_ID=APPID\n"
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        qs = _StubQuerySource([], available=False)
        monkeypatch.setattr(consent_mod, "get_query_source", lambda: qs)
        rc = main(
            [
                "--print-url-only",
                "--tenant-id",
                "fabrikam.onmicrosoft.com",
            ]
        )
        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "does not match" in captured.err
        assert "az account show" not in captured.err
        browser.open.assert_not_called()
        assert qs.calls == 0

    def test_explicit_tenant_id_uuid_variant_succeeds_print_url_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        profile_tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        (tmp_path / ".env").write_text(
            f"A365_TENANT_ID={profile_tenant}\nA365_APP_ID=APPID\n"
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        variant = "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"
        rc = main(["--print-url-only", "--tenant-id", variant])
        assert rc == 0
        out = capsys.readouterr().out.strip()
        assert urlparse(out).path.endswith("/v2.0/adminconsent")

    def test_no_env_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # tmp_path has no .env
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        rc = main(["--print-url-only"])
        assert rc == 2
        assert "register" in capsys.readouterr().err

    def test_no_open_no_a365_warns_and_returns_1(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        self._patch_preflight_ok(monkeypatch)
        # Force unavailable QuerySource
        monkeypatch.setattr(
            consent_mod,
            "get_query_source",
            lambda: _StubQuerySource([], available=False),
        )
        rc = main(["alpha", "--no-open"])
        assert rc == 1
        captured = capsys.readouterr()
        assert "Admin consent URL" in captured.out
        assert "unavailable" in captured.err

    def test_full_flow_grants_immediately(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        self._patch_preflight_ok(monkeypatch)
        monkeypatch.setattr(
            consent_mod,
            "get_query_source",
            lambda: _StubQuerySource([_OK_OUTPUT], available=True),
        )
        # Disable browser launch to avoid env-dependent flakiness.
        rc = main(["alpha", "--no-open"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "Consent granted" in out

    def test_full_mode_invalid_app_guid_exits_2_before_az(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        (tmp_path / ".env").write_text(
            f"A365_TENANT_ID={_PROFILE_TENANT}\nA365_APP_ID=not-a-guid\n"
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        preflight_called = False

        def _boom(*_a: object, **_k: object) -> None:
            nonlocal preflight_called
            preflight_called = True
            return None

        monkeypatch.setattr(consent_mod, "_consent_preflight", _boom)
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        captured = capsys.readouterr()
        assert "Consent could not be verified" in captured.err
        assert preflight_called is False
        browser.open.assert_not_called()

    @pytest.mark.parametrize("timeout,interval", [(0, 5), (5, 0), (math.nan, 5), (5, math.inf)])
    def test_full_mode_invalid_timing_exits_2(
        self,
        timeout: float,
        interval: float,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(consent_mod, "_consent_preflight", lambda *a, **k: None)
        rc = main(["alpha", "--no-open", "--timeout", str(timeout), "--interval", str(interval)])
        assert rc == 2
        assert "Consent could not be verified" in capsys.readouterr().err

    def test_full_mode_tenant_mismatch_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        tenant_json = json.dumps({"tenantId": "dddddddd-dddd-dddd-dddd-dddddddddddd"})
        runner = _StubCommandRunner(
            [CommandResult(argv=[], returncode=0, stdout=tenant_json)]
        )
        monkeypatch.setattr(consent_mod, "SubprocessRunner", lambda: runner)
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        err = capsys.readouterr().err
        assert "Consent could not be verified" in err
        assert "does not match" in err.lower()
        browser.open.assert_not_called()

    def test_consent_cli_unreadable_preflight_exits_2_without_opening_browser(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        tenant_json = json.dumps({"tenantId": _PROFILE_TENANT})
        leak_stdout = json.dumps(
            {
                "error": {
                    "code": "Authorization_RequestDenied",
                    "message": _SENSITIVE_MARKER,
                }
            }
        )
        runner = _StubCommandRunner(
            [
                CommandResult(
                    argv=["az", "account", "show"],
                    returncode=0,
                    stdout=tenant_json,
                ),
                CommandResult(
                    argv=["az", "rest"],
                    returncode=1,
                    stdout=leak_stdout,
                    stderr=f"ERROR: access denied {_SENSITIVE_MARKER}",
                ),
            ]
        )
        monkeypatch.setattr(consent_mod, "SubprocessRunner", lambda: runner)
        browser = MagicMock()
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        monkeypatch.setattr(
            consent_mod,
            "get_query_source",
            lambda: _StubQuerySource([_OK_OUTPUT], available=True),
        )
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        captured = capsys.readouterr()
        assert "Consent granted" not in captured.out
        assert "Consent could not be verified" in captured.err
        assert "live-tenant-test.md" in captured.err
        assert _SENSITIVE_MARKER not in captured.err
        assert _SENSITIVE_MARKER not in captured.out
        browser.open.assert_not_called()

    def test_preflight_az_unavailable_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        runner = _StubCommandRunner(
            [CommandResult(argv=[], returncode=1, stdout="", stderr="not logged in")]
        )
        monkeypatch.setattr(consent_mod, "SubprocessRunner", lambda: runner)
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        assert "Consent could not be verified" in capsys.readouterr().err

    def test_missing_agent_name_for_polling_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Polling requires an agent_name; --print-url-only is the workaround."""
        self._bootstrap_env(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        rc = main(["--no-open"])
        assert rc == 2
        assert "agent_name is required" in capsys.readouterr().err
