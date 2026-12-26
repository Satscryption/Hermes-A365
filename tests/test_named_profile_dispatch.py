"""Regression tests for named-profile dispatch under multiplexed gateways (#409)."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import test_agent365_plugin as plugin_tests
from gateway.session import build_session_key
from test_agent365_plugin import (
    _make_adapter,
    _make_inbound,
    _StubBasePlatformAdapter,
    adapter_mod,
)

_CARDS = plugin_tests.TestInteractiveCards


def _inbound_for_surface(surface: str, **kwargs: Any) -> dict[str, Any]:
    if surface == "teams":
        return _make_inbound(**kwargs)
    conv_id = kwargs.pop("conv_id", "19:copilot@thread.v2")
    activity_id = kwargs.pop("activity_id", "act-copilot")
    inbound = _make_inbound(path="B", conv_id=conv_id, activity_id=activity_id, **kwargs)
    inbound["conversation"]["conversationType"] = "groupChat"
    return inbound


def _install_multiplex(monkeypatch: pytest.MonkeyPatch, *, active: bool) -> None:
    secret_scope = types.ModuleType("agent.secret_scope")
    secret_scope.is_multiplex_active = lambda: active
    secret_scope.build_profile_secret_scope = lambda _home: {}
    agent_pkg = types.ModuleType("agent")
    agent_pkg.__path__ = []  # type: ignore[attr-defined]
    agent_pkg.secret_scope = secret_scope
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_scope)


def _install_profiled_session_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    def _event_session_key(self: Any, event: Any) -> str:
        profile = str(getattr(self, "_owner_profile", "") or "default")
        extra = getattr(self.config, "extra", {}) or {}
        base = build_session_key(
            event.source,
            group_sessions_per_user=extra.get("group_sessions_per_user", True),
            thread_sessions_per_user=extra.get("thread_sessions_per_user", False),
        )
        return f"{base}:profile:{profile}"

    def _session_key_profile(self: Any, _source: Any) -> str:
        return str(getattr(self, "_owner_profile", "") or "default")

    monkeypatch.setattr(
        _StubBasePlatformAdapter, "_event_session_key", _event_session_key, raising=False
    )
    monkeypatch.setattr(
        _StubBasePlatformAdapter, "_session_key_profile", _session_key_profile, raising=False
    )


def _wire_connected(a: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _CARDS()._connect(a)
    bridge = adapter_mod._import_bridge()
    monkeypatch.setattr(bridge, "validate_inbound_jwt", AsyncMock(return_value={"aud": "x"}))


async def _post_dispatch(a: Any, inbound: dict[str, Any]) -> dict[str, Any]:
    transport = httpx.ASGITransport(app=a.build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/messages", json=inbound, headers={"Authorization": "Bearer a.b.c"}
        )
    assert response.status_code == 200, response.text
    return response.json()


class TestNamedProfileTurnAuthoritySurvivesScheduling:
    @pytest.mark.parametrize("surface", ["teams", "copilot"])
    @pytest.mark.parametrize("multiplex", [True, False])
    @pytest.mark.asyncio
    async def test_named_profile_turn_authority_survives_scheduling(
        self,
        monkeypatch: pytest.MonkeyPatch,
        surface: str,
        multiplex: bool,
    ) -> None:
        _install_multiplex(monkeypatch, active=multiplex)
        if multiplex:
            _install_profiled_session_hosts(monkeypatch)
        a = _make_adapter(monkeypatch, slug="named-a", group_sessions_per_user=False)
        if multiplex:
            a._owner_profile = "named-a"
        _wire_connected(a, monkeypatch)

        worker_at_authority = asyncio.Event()
        release_worker = asyncio.Event()
        handler_calls: list[tuple[Any, str]] = []

        async def gated_process(_base: Any, event: Any, session_key: str) -> None:
            worker_at_authority.set()
            await release_worker.wait()
            handler_calls.append((event, session_key))

        async def schedule_like_host(base: Any, event: Any) -> None:
            session_key = base._event_session_key(event) if multiplex else a._session_key_for(event)
            assert session_key

            async def deferred() -> None:
                worker_at_authority.set()
                await release_worker.wait()
                await a._process_message_background(event, session_key)

            base._session_tasks[session_key] = asyncio.create_task(deferred())
            base._handled_events.append(event)

        monkeypatch.setattr(_StubBasePlatformAdapter, "handle_message", schedule_like_host)
        monkeypatch.setattr(
            _StubBasePlatformAdapter,
            "_process_message_background",
            gated_process,
            raising=False,
        )

        inbound = _inbound_for_surface(surface, text="profile turn")
        body = await _post_dispatch(a, inbound)
        assert body["status"] == "dispatched"
        assert len(a._handled_events) == 1
        event = a._handled_events[0]
        record = a._event_turn_authority(event)
        assert record is not None

        if multiplex:
            admission_key = a._session_key_for(event)
            scheduled_key = _StubBasePlatformAdapter._event_session_key(a, event)
        else:
            admission_key = a._session_key_for(event)
            scheduled_key = admission_key
        worker_key = next(iter(a._session_tasks))
        assert admission_key == scheduled_key == worker_key == record.session_key
        assert record in a._turn_authority_ledger.values()
        assert a._turn_authority_owners.get((record.conversation_id, record.message_id)) is not None

        await asyncio.wait_for(worker_at_authority.wait(), timeout=1)
        release_worker.set()
        task = a._session_tasks[worker_key]
        await asyncio.wait_for(task, timeout=1)

        assert len(handler_calls) == 1
        assert handler_calls[0][1] == worker_key
        assert a._turn_authority_ledger == {}
        assert a._turn_authority_owners == {}


class TestMultiplexProfileIsolationAndRestart:
    @pytest.mark.parametrize("surface", ["teams", "copilot"])
    @pytest.mark.asyncio
    async def test_multiplex_profile_isolation_and_restart(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        surface: str,
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        shared_conv = "conv-shared-profile"
        replies: dict[str, list[str]] = {"alpha": [], "beta": []}

        async def process(adapter_self: Any, event: Any, _session_key: str) -> None:
            profile = str(getattr(adapter_self, "_owner_profile", "") or "")
            replies.setdefault(profile, []).append(event.text)

        monkeypatch.setattr(
            _StubBasePlatformAdapter, "_process_message_background", process, raising=False
        )

        async def host_dispatch(adapter_self: Any, event: Any) -> None:
            session_key = adapter_self._session_key_for(event)
            assert session_key
            adapter_self._session_tasks[session_key] = asyncio.current_task()
            adapter_self._handled_events.append(event)
            await adapter_self._process_message_background(event, session_key)

        monkeypatch.setattr(_StubBasePlatformAdapter, "handle_message", host_dispatch)

        def make_profile_adapter(name: str, port: int) -> Any:
            conv_path = tmp_path / name / "conversations.json"
            adapter = _make_adapter(
                monkeypatch,
                slug=name,
                port=port,
                conversations_path=str(conv_path),
                group_sessions_per_user=False,
            )
            adapter._owner_profile = name
            _wire_connected(adapter, monkeypatch)
            return adapter

        alpha = make_profile_adapter("alpha", 4101)
        beta = make_profile_adapter("beta", 4102)

        for adapter, name, text in (
            (alpha, "alpha", "reply-alpha"),
            (beta, "beta", "reply-beta"),
        ):
            inbound = _inbound_for_surface(
                surface, conv_id=shared_conv, activity_id=f"act-{name}", text=text
            )
            assert (await _post_dispatch(adapter, inbound))["status"] == "dispatched"

        assert replies == {"alpha": ["reply-alpha"], "beta": ["reply-beta"]}
        assert shared_conv in alpha._conversations
        assert shared_conv in beta._conversations
        assert alpha._conversations.get(shared_conv) is not beta._conversations.get(shared_conv)

        alpha_restarted = make_profile_adapter("alpha", 4103)
        beta_restarted = make_profile_adapter("beta", 4104)
        alpha_restarted._conversations = type(alpha._conversations).load(alpha._conversations_path)
        beta_restarted._conversations = type(beta._conversations).load(beta._conversations_path)

        for adapter, name, text in (
            (alpha_restarted, "alpha", "reply-alpha-2"),
            (beta_restarted, "beta", "reply-beta-2"),
        ):
            inbound = _inbound_for_surface(
                surface, conv_id=shared_conv, activity_id=f"act-{name}-2", text=text
            )
            assert (await _post_dispatch(adapter, inbound))["status"] == "dispatched"

        assert replies["alpha"] == ["reply-alpha", "reply-alpha-2"]
        assert replies["beta"] == ["reply-beta", "reply-beta-2"]
        assert "reply-alpha" not in replies["beta"]
        assert "reply-beta" not in replies["alpha"]


class TestUnsupportedMultiplexFailsWithStandaloneGuidance:
    @pytest.mark.asyncio
    async def test_connect_fails_without_profiled_session_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        a = _make_adapter(monkeypatch)
        a._owner_profile = "orphan"
        assert await a._connect() is False
        assert a._fatal is not None
        assert a._fatal[0] == "unsupported_multiplex"
        assert "gateway.standalone: true" in a._fatal[1]

    @pytest.mark.asyncio
    async def test_mismatched_admission_and_scheduling_keys_fail_loudly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        a = _make_adapter(monkeypatch, group_sessions_per_user=False)
        a._owner_profile = "named-z"
        inbound = _make_inbound(activity_id="mismatch")
        wrong_key = "agent365:dm:conv-1:unprofiled"
        scheduled_key = a._session_key_for(a._activity_to_event(inbound))
        assert wrong_key != scheduled_key
        assert a.admit_turn_authority(inbound, wrong_key, message_id="mismatch")
        event = a._activity_to_event(inbound)
        assert a._event_turn_authority(event) is not None
        media_leases: set[Path] = set()
        a._media_leases_by_session[scheduled_key] = set(media_leases)
        with pytest.raises(RuntimeError, match=r"gateway\.standalone: true"):
            a._start_session_processing(event, scheduled_key)
        assert a._media_leases_by_session.get(scheduled_key) == set()

    @pytest.mark.asyncio
    async def test_legacy_standalone_without_host_helper_still_dispatches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=False)
        a = _make_adapter(monkeypatch, group_sessions_per_user=False)
        _wire_connected(a, monkeypatch)
        invoked: list[Any] = []

        async def process(_base: Any, event: Any, session_key: str) -> None:
            invoked.append((event, session_key))

        async def host_dispatch(base: Any, event: Any) -> None:
            session_key = a._session_key_for(event)
            assert session_key
            base._session_tasks[session_key] = asyncio.current_task()
            base._handled_events.append(event)
            await a._process_message_background(event, session_key)

        monkeypatch.setattr(
            _StubBasePlatformAdapter, "_process_message_background", process, raising=False
        )
        monkeypatch.setattr(_StubBasePlatformAdapter, "handle_message", host_dispatch)

        body = await _post_dispatch(a, _make_inbound(text="standalone ok"))
        assert body["status"] == "dispatched"
        assert len(invoked) == 1
        assert invoked[0][1] == a._session_key_for(invoked[0][0])
