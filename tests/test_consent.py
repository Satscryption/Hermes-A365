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
    BlueprintConsentPrincipals,
    EntraStateError,
    blueprint_consent_grants_url,
    service_principals_by_app_id_url,
)

_PROFILE_TENANT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_PROFILE_APP = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_SP_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
_GRAPH_SP_ID = "33333333-3333-3333-3333-333333333333"
_MS_GRAPH_APP_ID = "00000003-0000-0000-c000-000000000000"
_OTHER_RESOURCE_SP = "66666666-6666-6666-6666-666666666666"
_SENSITIVE_MARKER = "walk-fake-bearer-TOKEN-leak-marker"
CAPTURED_GRAPH_ADMIN_SCOPE = (
    "Mail.ReadWrite Mail.Send Chat.ReadWrite User.Read.All "
    "Sites.Read.All Files.ReadWrite.All ChannelMessage.Read.All ChannelMessage.Send"
)
_PREFLIGHT_PRINCIPALS = BlueprintConsentPrincipals(
    blueprint_sp_id=_SP_ID,
    graph_sp_id=_GRAPH_SP_ID,
)


def _tenant_az(tenant_id: str = _PROFILE_TENANT) -> CommandResult:
    return CommandResult(
        argv=[],
        returncode=0,
        stdout=json.dumps({"tenantId": tenant_id}),
    )


def _sp_az(*, sp_id: str, app_id: str) -> CommandResult:
    body = json.dumps({"value": [{"id": sp_id, "appId": app_id}]})
    return CommandResult(argv=[], returncode=0, stdout=body)


def _grants_az(value: list[dict[str, object]]) -> CommandResult:
    return CommandResult(argv=[], returncode=0, stdout=json.dumps({"value": value}))


def _graph_all_principals_row(
    *,
    scope: str = CAPTURED_GRAPH_ADMIN_SCOPE,
    resource_id: str = _GRAPH_SP_ID,
    client_id: str = _SP_ID,
) -> dict[str, object]:
    return {
        "clientId": client_id,
        "resourceId": resource_id,
        "consentType": "AllPrincipals",
        "principalId": None,
        "scope": scope,
    }


def _preflight_az_responses() -> list[CommandResult]:
    return [
        _tenant_az(),
        _sp_az(sp_id=_SP_ID, app_id=_PROFILE_APP),
        _sp_az(sp_id=_GRAPH_SP_ID, app_id=_MS_GRAPH_APP_ID),
    ]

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
        self.timeouts: list[float] = []

    def run(self, argv: list[str], *, timeout: float = 120.0) -> CommandResult:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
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
        _, reason = _consent_preflight(_PROFILE_TENANT, _PROFILE_APP, runner=runner)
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
        monkeypatch.setattr(
            consent_mod,
            "_consent_preflight",
            lambda *a, **k: (_PREFLIGHT_PRINCIPALS, None),
        )

    def _patch_time(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        ticks: list[float] | None = None,
    ) -> list[float]:
        sleep_calls: list[float] = []
        clock = {"now": 0.0}

        def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            clock["now"] += seconds

        def fake_monotonic() -> float:
            if ticks is not None:
                return ticks.pop(0)
            return clock["now"]

        monkeypatch.setattr(consent_mod.time, "sleep", fake_sleep)
        monkeypatch.setattr(consent_mod.time, "monotonic", fake_monotonic)
        return sleep_calls

    def _install_az_runner(
        self, monkeypatch: pytest.MonkeyPatch, responses: list[CommandResult | Exception]
    ) -> _StubCommandRunner:
        runner = _StubCommandRunner(responses)
        monkeypatch.setattr(consent_mod, "SubprocessRunner", lambda: runner)
        return runner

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
        runner = self._install_az_runner(monkeypatch, [])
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
        assert runner.calls == []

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
        runner = self._install_az_runner(monkeypatch, [])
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
        assert runner.calls == []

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
        runner = self._install_az_runner(monkeypatch, [])
        rc = main(["--print-url-only", "--tenant-id", "   "])
        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "must not be empty" in captured.err
        browser.open.assert_not_called()
        assert runner.calls == []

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
        runner = self._install_az_runner(monkeypatch, [])
        rc = main(["--print-url-only", "--tenant-id", "not-a-uuid"])
        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "does not match" in captured.err
        assert "az account show" not in captured.err
        browser.open.assert_not_called()
        assert runner.calls == []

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
        runner = self._install_az_runner(monkeypatch, [])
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
        assert runner.calls == []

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

    def test_no_open_az_unavailable_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        self._install_az_runner(
            monkeypatch,
            [CommandResult(argv=[], returncode=1, stdout="", stderr="not logged in")],
        )
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        captured = capsys.readouterr()
        assert "Consent could not be verified" in captured.err

    def test_full_flow_grants_immediately(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        grant = _graph_all_principals_row()
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([grant]),
            _tenant_az(),
        ]
        runner = self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "Consent granted." in out
        assert all(call[0] == "az" for call in runner.calls)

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

        def _boom(*_a: object, **_k: object) -> tuple[BlueprintConsentPrincipals | None, None]:
            nonlocal preflight_called
            preflight_called = True
            return None, None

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
        monkeypatch.setattr(
            consent_mod,
            "_consent_preflight",
            lambda *a, **k: (_PREFLIGHT_PRINCIPALS, None),
        )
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
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        captured = capsys.readouterr()
        assert "Consent granted." not in captured.out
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

    def test_cli_does_not_accept_inheritable_scopes_without_graph_grant(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        sleep_calls = self._patch_time(monkeypatch)
        monkeypatch.setattr(consent_mod, "poll_for_consent", lambda *a, **k: True, raising=False)
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([]),
            _tenant_az(),
            _grants_az([]),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open", "--timeout", "5", "--interval", "5"])
        assert rc == 1
        captured = capsys.readouterr()
        assert "Consent granted." not in captured.out
        assert sleep_calls == [5]

    def test_cli_accepts_exact_graph_grant_with_non_graph_all_principals(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        rows = [
            _graph_all_principals_row(scope=CAPTURED_GRAPH_ADMIN_SCOPE),
            _graph_all_principals_row(
                resource_id=_OTHER_RESOURCE_SP,
                scope="Resource.Scope",
            ),
        ]
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az(rows),
            _tenant_az(),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open"])
        assert rc == 0
        assert "Consent granted." in capsys.readouterr().out

    def test_graph_pending_subset_exits_1_on_deadline(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        self._patch_time(monkeypatch)
        partial = CAPTURED_GRAPH_ADMIN_SCOPE.split()[:3]
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([_graph_all_principals_row(scope=" ".join(partial))]),
            _tenant_az(),
            _grants_az([_graph_all_principals_row(scope=" ".join(partial))]),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open", "--timeout", "5", "--interval", "5"])
        assert rc == 1
        assert "Consent granted." not in capsys.readouterr().out

    def test_graph_principal_only_pending_exits_1(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        self._patch_time(monkeypatch)
        row = {
            "clientId": _SP_ID,
            "resourceId": _GRAPH_SP_ID,
            "consentType": "Principal",
            "principalId": "55555555-5555-5555-5555-555555555555",
            "scope": "Mail.ReadWrite",
        }
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([row]),
            _tenant_az(),
            _grants_az([row]),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open", "--timeout", "5", "--interval", "5"])
        assert rc == 1

    def test_graph_denied_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        denied = json.dumps(
            {"error": {"code": "Authorization_RequestDenied", "message": _SENSITIVE_MARKER}}
        )
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            CommandResult(argv=[], returncode=0, stdout=denied),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open"])
        err = capsys.readouterr().err
        assert rc == 2
        assert "Consent could not be verified" in err
        assert _SENSITIVE_MARKER not in err

    def test_graph_incomplete_page_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        body = json.dumps(
            {
                "value": [_graph_all_principals_row()],
                "@odata.nextLink": blueprint_consent_grants_url(_SP_ID) + "&$skiptoken=x",
            }
        )
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            CommandResult(argv=[], returncode=0, stdout=body),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open"])
        assert rc == 2

    def test_tenant_change_during_poll_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        other = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        responses = [
            *_preflight_az_responses(),
            _tenant_az(other),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        assert "does not match" in capsys.readouterr().err.lower()

    def test_final_tenant_recheck_mismatch_never_exits_0(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        other = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([_graph_all_principals_row()]),
            _tenant_az(other),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open"])
        assert rc == 2
        captured = capsys.readouterr()
        assert "Consent granted." not in captured.out

    def test_graph_read_timeout_exits_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from hermes_a365.bot_service import BotServiceError

        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            BotServiceError("az rest timed out after 15s"),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open"])
        err = capsys.readouterr().err
        assert rc == 2
        assert "timed out" in err.lower()

    def test_browser_open_false_still_verifies(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        browser = MagicMock(return_value=False)
        monkeypatch.setattr(consent_mod.webbrowser, "open", browser)
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([_graph_all_principals_row()]),
            _tenant_az(),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "Admin consent URL" in captured.out
        assert "Consent granted." in captured.out
        assert "could not launch browser" in captured.err.lower()

    def test_browser_open_exception_still_verifies(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))

        def _boom(_url: str) -> None:
            raise RuntimeError("no desktop")

        monkeypatch.setattr(consent_mod.webbrowser, "open", _boom)
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([_graph_all_principals_row()]),
            _tenant_az(),
        ]
        self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha"])
        captured = capsys.readouterr()
        assert rc == 0
        assert "Consent granted." in captured.out
        assert "could not launch browser" in captured.err.lower()

    def test_poll_subprocess_timeout_bounded_by_deadline(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._bootstrap_env_guids(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        self._patch_time(monkeypatch)
        responses = [
            *_preflight_az_responses(),
            _tenant_az(),
            _grants_az([]),
            _tenant_az(),
            _grants_az([]),
        ]
        runner = self._install_az_runner(monkeypatch, responses)
        rc = main(["alpha", "--no-open", "--timeout", "10", "--interval", "5"])
        assert rc == 1
        grant_timeouts = [
            t
            for call, t in zip(runner.calls, runner.timeouts, strict=False)
            if "oauth2PermissionGrants" in " ".join(call)
        ]
        assert grant_timeouts
        assert max(grant_timeouts) <= 10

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
