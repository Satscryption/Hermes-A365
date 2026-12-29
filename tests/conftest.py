"""Pytest configuration and shared fixtures.

Tests import from the installed ``hermes_a365`` package — run
``pip install -e .[dev]`` (or ``uv sync --all-extras``) before
invoking pytest. Wires up ``--update-golden`` for regenerating
golden fixtures.
"""

from __future__ import annotations

import logging
import os
import sys
import types

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa


@pytest.fixture(autouse=True)
def _reset_hermes_a365_logger_level() -> None:
    """Keep ``register()`` from pinning ``hermes_a365`` across shuffled tests."""
    pkg = logging.getLogger("hermes_a365")
    pkg.setLevel(logging.NOTSET)
    yield
    pkg.setLevel(logging.NOTSET)


def pytest_addoption(parser):  # type: ignore[no-untyped-def]
    parser.addoption(
        "--update-golden",
        action="store_true",
        default=False,
        help="rewrite golden fixtures from current rendering output",
    )


@pytest.fixture(autouse=True)
def _isolate_hermes_home(tmp_path_factory, monkeypatch):  # type: ignore[no-untyped-def]
    """Give every test a fresh ``$HOME`` / ``$HERMES_HOME`` and cwd (#118).

    Many adapter tests build ``Agent365Adapter`` with the *default*
    conversations path, which resolves to
    ``Path.home()/.hermes/agents/<slug>/conversations.json``. Without
    isolation those tests read and write the developer's real
    ``~/.hermes`` and leak registry state across tests — so a shuffled
    run (``pytest-randomly``) makes registry-count assertions like
    ``TestPruneConversations`` order-dependent and flaky. A per-test tmp
    home makes every test hermetic and stops the suite touching the real
    home dir, including the operator's ``~/.hermes/.env``.

    The working directory is isolated for the same reason. Status, doctor,
    verify, and the adapter's generated-config default read
    ``./a365.bot-service.config.json`` and ``./a365.generated.config.json``.
    A checkout that contains those files (a live-walk machine) would
    otherwise change ``tests/test_status.py::test_agent_scope_adds_activity_bridge``
    from skipped Path B to a real sidecar probe. Tests that set
    ``HOME``/``HERMES_HOME`` or ``chdir`` themselves still win (autouse
    runs first).
    """
    home = tmp_path_factory.mktemp("home")
    work = tmp_path_factory.mktemp("cwd")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.chdir(work)


def _host_credential_env_keys() -> list[str]:
    keys: list[str] = []
    for key in os.environ:
        if key.startswith("A365_") or key in (
            "HERMES_BRIDGE_PORT",
            "AGENT_IDENTITY",
            "AA_INSTANCE_ID",
        ):
            keys.append(key)
    return keys


@pytest.fixture(autouse=True)
def _install_agent_secret_scope(monkeypatch):  # type: ignore[no-untyped-def]
    """Hermetic ``agent.secret_scope`` stand-in; never reads the operator host env.

    Tests that need scoped values install their own ``agent.secret_scope`` module
    via ``monkeypatch.setitem(sys.modules, ...)``, which wins over this fixture.
    """
    stashed = {k: os.environ.pop(k) for k in _host_credential_env_keys()}

    class UnscopedSecretError(RuntimeError):
        pass

    def _build_profile_secret_scope(home):  # type: ignore[no-untyped-def]
        from pathlib import Path

        from hermes_a365._common import parse_env

        path = Path(home) / ".env"
        if not path.exists():
            return {}
        return parse_env(path.read_text())

    secret_scope = types.ModuleType("agent.secret_scope")
    secret_scope.UnscopedSecretError = UnscopedSecretError
    secret_scope.get_secret = lambda name, default=None: os.environ.get(name, default)
    secret_scope.is_multiplex_active = lambda: False
    secret_scope.build_profile_secret_scope = _build_profile_secret_scope
    agent_pkg = types.ModuleType("agent")
    agent_pkg.__path__ = []  # type: ignore[attr-defined]
    agent_pkg.secret_scope = secret_scope
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_scope)
    try:
        yield secret_scope
    finally:
        for key, value in stashed.items():
            os.environ[key] = value


@pytest.fixture(autouse=True)
def _isolate_secrets_provider():  # type: ignore[no-untyped-def]
    """Pin a null secrets provider for every test (#19).

    ``secrets_provider`` installs a live OS-keychain provider at import
    time, so any test that exercises a wired secret read would otherwise
    shell out to the *developer's real keychain* (``security`` /
    ``secret-tool``) — non-hermetic, slow, and able to make a passing
    suite depend on whatever happens to be stored on that machine. Same
    motivation as ``_isolate_hermes_home`` above.

    Tests that want provider behaviour pass ``provider=`` explicitly or
    call ``set_default_provider`` themselves; this fixture restores the
    original afterwards either way, including on exceptions.
    """
    from hermes_a365.secrets_provider import default_provider, set_default_provider

    class _NullProvider:
        name = "null-test-provider"

        def resolve(self, tenant: str, app_id: str) -> str | None:
            return None

    original = default_provider()
    set_default_provider(_NullProvider())
    try:
        # Yielding the captured value lets a test assert what the SHIPPED
        # import-time default is, which this fixture would otherwise hide.
        yield original
    finally:
        set_default_provider(original)


@pytest.fixture
def rsa_keypair() -> tuple[rsa.RSAPrivateKey, dict]:
    """Ephemeral RSA key + JWKS entry (shared by bridge JWT tests)."""
    import base64
    from typing import Any

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_numbers = priv.public_key().public_numbers()

    def _b64u(n: int) -> str:
        b = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

    jwk: dict[str, Any] = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": "test-kid-1",
        "n": _b64u(pub_numbers.n),
        "e": _b64u(pub_numbers.e),
    }
    return priv, jwk


@pytest.fixture
def bf_rsa_keypair(rsa_keypair: tuple[rsa.RSAPrivateKey, dict]) -> tuple[rsa.RSAPrivateKey, dict]:
    priv, jwk = rsa_keypair
    return priv, {**jwk, "endorsements": ["msteams"]}
