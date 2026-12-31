"""Regression tests for named-profile dispatch under multiplexed gateways (#409)."""

from __future__ import annotations

import asyncio
import os
import sys
import types
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock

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
HostKeying = Literal["event_session_key", "session_key_profile", "unprofiled_floor"]


def _inbound_for_surface(surface: str, **kwargs: Any) -> dict[str, Any]:
    if surface == "teams":
        return _make_inbound(**kwargs)
    conv_id = kwargs.pop("conv_id", "19:copilot@thread.v2")
    activity_id = kwargs.pop("activity_id", "act-copilot")
    inbound = _make_inbound(path="B", conv_id=conv_id, activity_id=activity_id, **kwargs)
    inbound["conversation"]["conversationType"] = "groupChat"
    return inbound


def _build_profile_secret_scope(home):  # type: ignore[no-untyped-def]
    from hermes_a365._common import parse_env

    path = Path(home) / ".env"
    if not path.exists():
        return {}
    return parse_env(path.read_text())


def _install_multiplex(monkeypatch: pytest.MonkeyPatch, *, active: bool) -> None:
    class UnscopedSecretError(RuntimeError):
        pass

    secret_scope = types.ModuleType("agent.secret_scope")
    secret_scope.UnscopedSecretError = UnscopedSecretError
    secret_scope.get_secret = lambda name, default=None: os.environ.get(name, default)
    secret_scope.is_multiplex_active = lambda: active
    secret_scope.build_profile_secret_scope = _build_profile_secret_scope
    agent_pkg = types.ModuleType("agent")
    agent_pkg.__path__ = []  # type: ignore[attr-defined]
    agent_pkg.secret_scope = secret_scope
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_scope)


def _event_session_key_host(self: Any, event: Any) -> str:
    profile = str(getattr(self, "_owner_profile", "") or "default")
    extra = getattr(self.config, "extra", {}) or {}
    base = build_session_key(
        event.source,
        group_sessions_per_user=extra.get("group_sessions_per_user", True),
        thread_sessions_per_user=extra.get("thread_sessions_per_user", False),
    )
    return f"{base}:profile:{profile}"


def _session_key_profile_host(self: Any, _source: Any) -> str:
    return str(getattr(self, "_owner_profile", "") or "default")


def _install_host_keying(
    monkeypatch: pytest.MonkeyPatch, mode: HostKeying, *, clear: bool = True
) -> None:
    if clear:
        for attr in ("_event_session_key", "_session_key_profile"):
            if attr in _StubBasePlatformAdapter.__dict__:
                monkeypatch.delattr(_StubBasePlatformAdapter, attr, raising=False)
    if mode == "event_session_key":
        monkeypatch.setattr(
            _StubBasePlatformAdapter,
            "_event_session_key",
            _event_session_key_host,
            raising=False,
        )
    elif mode == "session_key_profile":
        monkeypatch.setattr(
            _StubBasePlatformAdapter,
            "_session_key_profile",
            _session_key_profile_host,
            raising=False,
        )


def _install_profiled_session_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_host_keying(monkeypatch, "event_session_key")
    monkeypatch.setattr(
        _StubBasePlatformAdapter,
        "_session_key_profile",
        _session_key_profile_host,
        raising=False,
    )


def _host_schedule_session_key(adapter: Any, event: Any) -> str:
    host_key = getattr(adapter, "_event_session_key", None)
    if callable(host_key):
        key = host_key(event)
        assert isinstance(key, str) and key.strip()
        return key
    extra = getattr(adapter.config, "extra", {}) or {}
    key_kwargs = {
        "group_sessions_per_user": extra.get("group_sessions_per_user", True),
        "thread_sessions_per_user": extra.get("thread_sessions_per_user", False),
    }
    profile_fn = getattr(adapter, "_session_key_profile", None)
    if callable(profile_fn):
        return build_session_key(event.source, profile=profile_fn(event.source), **key_kwargs)
    key = build_session_key(event.source, **key_kwargs)
    assert key
    return key


def _wire_connected(a: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _CARDS()._connect(a)
    bridge = adapter_mod._import_bridge()
    monkeypatch.setattr(bridge, "validate_inbound_jwt", AsyncMock(return_value={"aud": "x"}))


async def _post_dispatch(
    a: Any,
    inbound: dict[str, Any],
    *,
    raise_app_exceptions: bool = True,
) -> httpx.Response:
    transport = httpx.ASGITransport(app=a.build_app(), raise_app_exceptions=raise_app_exceptions)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post(
            "/api/messages", json=inbound, headers={"Authorization": "Bearer a.b.c"}
        )


def _install_fake_uvicorn_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeServer:
        def __init__(self, _config: Any) -> None:
            self.started = True
            self.should_exit = False

        async def serve(self) -> None:
            while not self.should_exit:
                await asyncio.sleep(0)

    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        types.SimpleNamespace(Config=lambda *_args, **_kwargs: object(), Server=FakeServer),
    )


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
            session_key = _host_schedule_session_key(base, event)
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
        response = await _post_dispatch(a, inbound)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "dispatched"
        assert len(a._handled_events) == 1
        event = a._handled_events[0]
        record = a._event_turn_authority(event)
        assert record is not None

        admission_key = a._session_key_for(event)
        scheduled_key = _host_schedule_session_key(a, event)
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


class TestMultiplexHostKeyingMatrix:
    @pytest.mark.parametrize(
        "host_mode",
        ["event_session_key", "session_key_profile", "unprofiled_floor"],
    )
    @pytest.mark.asyncio
    async def test_multiplex_connect_and_session_key_per_host_shape(
        self,
        monkeypatch: pytest.MonkeyPatch,
        host_mode: HostKeying,
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_host_keying(monkeypatch, host_mode)
        a = _make_adapter(monkeypatch, group_sessions_per_user=False)
        if host_mode != "unprofiled_floor":
            a._owner_profile = "matrix-profile"
        inbound = _make_inbound(activity_id="matrix-key")
        event = a._activity_to_event(inbound)
        admission_key = a._session_key_for(event)
        scheduled_key = _host_schedule_session_key(a, event)
        assert admission_key == scheduled_key

    @pytest.mark.asyncio
    async def test_unprofiled_multiplex_floor_connects_without_profile_helpers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_host_keying(monkeypatch, "unprofiled_floor")
        _install_fake_uvicorn_connect(monkeypatch)
        a = _make_adapter(monkeypatch, group_sessions_per_user=False)
        monkeypatch.setattr(a, "_make_bridge_config", MagicMock(return_value=MagicMock()))
        monkeypatch.setattr(a, "_activate_persist_owner", AsyncMock(return_value=1))
        assert await a._connect() is True
        assert a._fatal is None
        await a.disconnect()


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
            session_key = _host_schedule_session_key(adapter_self, event)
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
            response = await _post_dispatch(adapter, inbound)
            assert response.status_code == 200
            assert response.json()["status"] == "dispatched"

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
            response = await _post_dispatch(adapter, inbound)
            assert response.status_code == 200
            assert response.json()["status"] == "dispatched"

        assert replies["alpha"] == ["reply-alpha", "reply-alpha-2"]
        assert replies["beta"] == ["reply-beta", "reply-beta-2"]
        assert "reply-alpha" not in replies["beta"]
        assert "reply-beta" not in replies["alpha"]

    @pytest.mark.asyncio
    async def test_multiplex_reconnect_preserves_profiled_keys_and_clears_ledgers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        a = _make_adapter(monkeypatch, slug="reconnect-a", group_sessions_per_user=False)
        a._owner_profile = "reconnect-a"
        _wire_connected(a, monkeypatch)

        completed: list[str] = []

        async def finish(_base: Any, event: Any, session_key: str) -> None:
            completed.append(session_key)

        async def host_dispatch(adapter_self: Any, event: Any) -> None:
            session_key = _host_schedule_session_key(adapter_self, event)
            adapter_self._session_tasks[session_key] = asyncio.create_task(
                a._process_message_background(event, session_key)
            )
            adapter_self._handled_events.append(event)

        monkeypatch.setattr(
            _StubBasePlatformAdapter, "_process_message_background", finish, raising=False
        )
        monkeypatch.setattr(_StubBasePlatformAdapter, "handle_message", host_dispatch)

        inbound = _make_inbound(activity_id="reconnect-1", text="before")
        assert (await _post_dispatch(a, inbound)).json()["status"] == "dispatched"
        event = a._handled_events[-1]
        key_before = a._session_key_for(event)
        tasks = list(a._session_tasks.values())
        await asyncio.gather(*tasks)
        assert completed == [key_before]
        assert a._turn_authority_ledger == {}
        a._release_agent_turn_admission(key_before)
        assert not a._agent_turn_admissions

        _install_fake_uvicorn_connect(monkeypatch)
        monkeypatch.setattr(a, "_make_bridge_config", MagicMock(return_value=MagicMock()))
        monkeypatch.setattr(a, "_activate_persist_owner", AsyncMock(return_value=1))
        assert await a.connect(is_reconnect=True) is True
        assert a._turn_authority_ledger == {}
        assert a._turn_authority_owners == {}

        inbound2 = _make_inbound(activity_id="reconnect-2", text="after")
        assert (await _post_dispatch(a, inbound2)).json()["status"] == "dispatched"
        event2 = a._handled_events[-1]
        key_after = a._session_key_for(event2)
        assert key_before == key_after
        await asyncio.gather(*list(a._session_tasks.values()))
        assert a._turn_authority_ledger == {}

    @pytest.mark.asyncio
    async def test_reconnect_keeps_admission_busy_origin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        a = _make_adapter(monkeypatch, slug="reconnect-busy", group_sessions_per_user=False)
        a._owner_profile = "reconnect-busy"
        _wire_connected(a, monkeypatch)
        session_key = "agent365:dm:conv-reconnect-busy:profile:reconnect-busy"
        monkeypatch.setattr(a, "_session_key_for", lambda _event: session_key)
        hold = asyncio.create_task(asyncio.Event().wait())
        a._agent_turn_admissions[session_key] = hold
        import threading

        persist_state = {
            "next": 0,
            "written": 0,
            "owner_next": 0,
            "current_owner": 1,
            "handoff_owner": 0,
            "handoff_cutoff": 0,
            "pending": set(),
            "mutation_next": 1,
            "mutations": {1},
            "retired_owners": {},
            "lock": threading.Lock(),
        }
        monkeypatch.setattr(
            a,
            "_reserve_registry_mutation",
            AsyncMock(return_value=(persist_state, 1, 1)),
        )
        _install_fake_uvicorn_connect(monkeypatch)
        monkeypatch.setattr(a, "_make_bridge_config", MagicMock(return_value=MagicMock()))
        monkeypatch.setattr(a, "_activate_persist_owner", AsyncMock(return_value=1))
        assert await a.connect(is_reconnect=True) is True
        inbound_b = _make_inbound(conv_id="conv-reconnect-busy", activity_id="cross-origin")
        inbound_b["from"]["id"] = "user-b"
        inbound_b["conversation"]["conversationType"] = "groupChat"
        response = await _post_dispatch(a, inbound_b)
        assert response.status_code == 503
        assert response.json()["reason"] == "origin_busy"
        hold.cancel()
        await asyncio.gather(hold, return_exceptions=True)


class TestUnsupportedMultiplexFailsWithStandaloneGuidance:
    @pytest.mark.asyncio
    async def test_connect_fails_without_profiled_session_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_host_keying(monkeypatch, "unprofiled_floor")
        a = _make_adapter(monkeypatch)
        a._owner_profile = "orphan"
        assert await a._connect() is False
        assert a._fatal is not None
        assert a._fatal[0] == "unsupported_multiplex"
        assert "gateway.standalone: true" in a._fatal[1]

    @pytest.mark.asyncio
    async def test_mismatched_admission_and_scheduling_keys_fail_loudly(
        self,
        monkeypatch: pytest.MonkeyPatch,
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
        with pytest.raises(RuntimeError, match=r"gateway\.standalone: true"):
            a._start_session_processing(event, scheduled_key)

    @pytest.mark.asyncio
    async def test_webhook_dispatch_key_mismatch_releases_media_and_ledger(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        a = _make_adapter(monkeypatch, group_sessions_per_user=False)
        a._owner_profile = "media-z"
        _wire_connected(a, monkeypatch)
        lease_file = tmp_path / "leased.bin"
        lease_file.write_bytes(b"lease")

        async def lease_media(
            _activity: dict[str, Any],
            *,
            validated_path: str,
            lease_paths: set[Path] | None = None,
        ) -> tuple[list[str], list[Any], Any]:
            if lease_paths is not None:
                lease_paths.add(lease_file)
            return (
                [str(lease_file)],
                [adapter_mod._TEAMS_FILE_DOWNLOAD_INFO],
                adapter_mod.MessageType.DOCUMENT,
            )

        async def bad_host_dispatch(_base: Any, event: Any) -> None:
            good = a._session_key_for(event)
            bad = good + ":skew"
            a._start_session_processing(event, bad)

        monkeypatch.setattr(a, "_extract_inbound_media", lease_media)
        monkeypatch.setattr(_StubBasePlatformAdapter, "handle_message", bad_host_dispatch)

        inbound = _make_inbound(activity_id="media-mismatch")
        response = await _post_dispatch(a, inbound, raise_app_exceptions=False)
        assert response.status_code == 500
        sk = a._session_key_for(a._activity_to_event(inbound))
        assert a._media_leases_by_session.get(sk) in (None, set())
        assert a._turn_authority_ledger == {}

    @pytest.mark.asyncio
    async def test_spawn_drain_task_key_drift_fails_loudly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        a = _make_adapter(monkeypatch, group_sessions_per_user=False)
        a._owner_profile = "drain-z"
        inbound = _make_inbound(activity_id="drain-mismatch")
        event = a._activity_to_event(inbound)
        good_key = a._session_key_for(event)
        bad_key = good_key + ":skew"
        a.admit_turn_authority(inbound, good_key, message_id="drain-mismatch")
        assert a._event_turn_authority(event) is not None
        with pytest.raises(RuntimeError, match=r"gateway\.standalone: true"):
            a._spawn_drain_task(event, bad_key)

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
            session_key = _host_schedule_session_key(base, event)
            base._session_tasks[session_key] = asyncio.current_task()
            base._handled_events.append(event)
            await a._process_message_background(event, session_key)

        monkeypatch.setattr(
            _StubBasePlatformAdapter, "_process_message_background", process, raising=False
        )
        monkeypatch.setattr(_StubBasePlatformAdapter, "handle_message", host_dispatch)

        response = await _post_dispatch(a, _make_inbound(text="standalone ok"))
        assert response.status_code == 200
        assert response.json()["status"] == "dispatched"
        assert len(invoked) == 1
        assert invoked[0][1] == a._session_key_for(invoked[0][0])


class TestMultiplexTeamsMediaSourceReuse:
    @pytest.mark.asyncio
    async def test_inbound_media_dispatch_reuses_admission_source(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        a = _make_adapter(monkeypatch, slug="media-a", group_sessions_per_user=False)
        a._owner_profile = "media-a"
        _wire_connected(a, monkeypatch)
        media_path = tmp_path / "inbound.png"
        media_path.write_bytes(b"png")
        captured: list[Any] = []
        admission_sources: list[Any] = []
        real_activity_to_event = a._activity_to_event

        def track_admission_source(activity: dict[str, Any], **kwargs: Any) -> Any:
            event = real_activity_to_event(activity, **kwargs)
            media = kwargs.get("media")
            if (
                isinstance(media, tuple)
                and len(media) == 3
                and not media[0]
                and not media[1]
                and media[2] == adapter_mod.MessageType.TEXT
            ):
                admission_sources.append(event.source)
            return event

        async def fake_media(
            _activity: dict[str, Any],
            *,
            validated_path: str,
            lease_paths: set[Path] | None = None,
        ) -> tuple[list[str], list[Any], Any]:
            if lease_paths is not None:
                lease_paths.add(media_path)
            return ([str(media_path)], ["image/png"], adapter_mod.MessageType.PHOTO)

        async def host_dispatch(adapter_self: Any, event: Any) -> None:
            assert admission_sources
            assert event.source is admission_sources[0]
            session_key = _host_schedule_session_key(adapter_self, event)
            assert session_key == a._session_key_for(event)
            captured.append((event, session_key))
            adapter_self._handled_events.append(event)
            adapter_self._session_tasks[session_key] = asyncio.current_task()

        monkeypatch.setattr(a, "_activity_to_event", track_admission_source)
        monkeypatch.setattr(a, "_extract_inbound_media", fake_media)
        monkeypatch.setattr(_StubBasePlatformAdapter, "handle_message", host_dispatch)

        inbound = _make_inbound(activity_id="media-turn", text="see image")
        response = await _post_dispatch(a, inbound)
        assert response.status_code == 200
        assert response.json()["status"] == "dispatched"
        assert len(captured) == 1
        assert captured[0][1] == a._session_key_for(captured[0][0])


class TestHandoffProfileBusyIsolation:
    @pytest.mark.asyncio
    async def test_busy_destination_profile_key_refuses_handoff(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from test_agent365_plugin import (
            _bind_origin_db,
            _dest_handoff_session_key,
            _FakeOriginDb,
            _handoff_ctx,
            _handoff_mint,
            _live_origin_row,
            _seed_copilot_origin,
            _settle_handoff,
        )

        _install_profiled_session_hosts(monkeypatch)
        adapter = _make_adapter(monkeypatch, group_sessions_per_user=False)
        adapter._owner_profile = "handoff-dest"
        adapter._handoff_external_pin_supported = types.MethodType(lambda _s: True, adapter)
        _seed_copilot_origin(adapter)
        _bind_origin_db(adapter, _FakeOriginDb({_live_origin_row()["id"]: _live_origin_row()}))
        dest_key = _dest_handoff_session_key(adapter)
        hold = asyncio.Event()
        task = asyncio.create_task(hold.wait())
        adapter._session_tasks[dest_key] = task
        adapter._session_key_to_conv[dest_key] = "conv-teams"
        link = _handoff_mint(adapter, "conv-cc")
        assert link is not None
        token = link.split("continuation=")[1]
        handle = AsyncMock()
        adapter.handle_message = handle
        try:
            response = await adapter._handle_handoff_action(_handoff_ctx(token))
            assert response.status == 200
            assert token not in adapter._handoff_tokens
            await _settle_handoff(adapter)
            handle.assert_not_called()
        finally:
            hold.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_busy_unrelated_profile_chat_does_not_block_handoff(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from test_agent365_plugin import (
            _bind_origin_db,
            _FakeOriginDb,
            _handoff_ctx,
            _handoff_mint,
            _live_origin_row,
            _seed_copilot_origin,
            _settle_handoff,
        )

        _install_profiled_session_hosts(monkeypatch)
        adapter = _make_adapter(monkeypatch, group_sessions_per_user=False)
        adapter._owner_profile = "handoff-dest"
        adapter._handoff_external_pin_supported = types.MethodType(lambda _s: True, adapter)
        _seed_copilot_origin(adapter)
        _bind_origin_db(adapter, _FakeOriginDb({_live_origin_row()["id"]: _live_origin_row()}))
        other_key = (
            "agent:main:agent365:dm:conv-other:profile:other-profile"
        )
        hold = asyncio.Event()
        task = asyncio.create_task(hold.wait())
        adapter._session_tasks[other_key] = task
        task._agent365_chat_id = "conv-other"  # type: ignore[attr-defined]
        link = _handoff_mint(adapter, "conv-cc")
        assert link is not None
        token = link.split("continuation=")[1]
        handled: list[Any] = []

        async def capture(event: Any) -> None:
            handled.append(event)

        adapter.handle_message = capture
        try:
            response = await adapter._handle_handoff_action(_handoff_ctx(token))
            assert response.status == 200
            await _settle_handoff(adapter)
            assert len(handled) == 1
        finally:
            hold.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class TestBusySessionOriginProfileIsolation:
    @pytest.mark.asyncio
    async def test_busy_profile_does_not_block_other_profile_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)
        shared_conv = "conv-profile-busy"

        async def hold_forever() -> None:
            await asyncio.Event().wait()

        alpha = _make_adapter(monkeypatch, slug="busy-alpha", group_sessions_per_user=False)
        beta = _make_adapter(monkeypatch, slug="busy-beta", group_sessions_per_user=False)
        alpha._owner_profile = "busy-alpha"
        beta._owner_profile = "busy-beta"
        _wire_connected(alpha, monkeypatch)
        _wire_connected(beta, monkeypatch)

        inbound_a = _inbound_for_surface(
            "teams", conv_id=shared_conv, activity_id="busy-hold", text="hold"
        )
        inbound_a["from"]["id"] = "user-a"
        event_a = alpha._activity_to_event(inbound_a)
        alpha_key = _host_schedule_session_key(alpha, event_a)
        beta_inbound_probe = _inbound_for_surface(
            "teams", conv_id=shared_conv, activity_id="probe-key", text="probe"
        )
        beta_key = _host_schedule_session_key(beta, beta._activity_to_event(beta_inbound_probe))
        assert alpha_key != beta_key
        owner = asyncio.create_task(hold_forever())
        alpha._session_tasks[alpha_key] = owner
        assert alpha.admit_turn_authority(
            inbound_a, alpha_key, message_id="busy-hold", authorized_user_id="user-a"
        )
        alpha._own_turn_authority(
            alpha._ledger_record_for_message("busy-hold", shared_conv), owner
        )

        inbound_b = _inbound_for_surface(
            "teams", conv_id=shared_conv, activity_id="other-profile", text="free"
        )
        inbound_b["from"]["id"] = "user-b"
        response = await _post_dispatch(beta, inbound_b)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "dispatched"

        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_busy_profile_refuses_cross_user_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_multiplex(monkeypatch, active=True)
        _install_profiled_session_hosts(monkeypatch)

        async def hold_forever() -> None:
            await asyncio.Event().wait()

        adapter = _make_adapter(monkeypatch, slug="busy-only", group_sessions_per_user=False)
        adapter._owner_profile = "busy-only"
        _wire_connected(adapter, monkeypatch)
        conv_id = "conv-profile-cross"
        inbound_a = _inbound_for_surface(
            "teams", conv_id=conv_id, activity_id="owner-turn", text="hold"
        )
        inbound_a["from"]["id"] = "user-a"
        event_a = adapter._activity_to_event(inbound_a)
        session_key = _host_schedule_session_key(adapter, event_a)
        owner = asyncio.create_task(hold_forever())
        adapter._session_tasks[session_key] = owner
        assert adapter.admit_turn_authority(
            inbound_a, session_key, message_id="owner-turn", authorized_user_id="user-a"
        )
        record = adapter._ledger_record_for_message("owner-turn", conv_id)
        assert record is not None
        adapter._own_turn_authority(record, owner)

        inbound_b = _inbound_for_surface(
            "teams", conv_id=conv_id, activity_id="blocked-turn", text="blocked"
        )
        inbound_b["from"]["id"] = "user-b"
        response = await _post_dispatch(adapter, inbound_b)
        assert response.status_code == 503
        assert response.json() == {"status": "unavailable", "reason": "origin_busy"}

        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
