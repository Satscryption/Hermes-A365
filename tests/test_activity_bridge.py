"""Tests for hermes_a365.activity_bridge — slice 19a (verify mode).

Covers config loading, the AAD token request shape (mocked), the
probes individually, and the verify orchestration end-to-end.
``serve`` mode lands in slice 19b after Microsoft's BF subscription
contract is validated against documentation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time as _time
import urllib.error
import urllib.parse
from collections.abc import Callable
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt as _jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from hermes_a365.activity_bridge import (
    APX_PRODUCTION_SCOPE,
    BF_ISSUER,
    BF_OPENID_CONFIG_URL,
    BF_S2S_SCOPE,
    DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES,
    FMI_TOKEN_SCOPE,
    GRAPH_RESOURCE,
    MAX_JWT_BYTES,
    OBSERVABILITY_RESOURCE_APPID,
    TENANT_TOKEN_URL_TEMPLATE,
    WEBHOOK_FORWARD_ACTIVITY_TYPES,
    BridgeConfig,
    BridgeConfigError,
    JwtValidationError,
    TokenAcquisitionError,
    VerifyReport,
    _activity_chat_type,
    _activity_delivery_id,
    _activity_user_authorized,
    _agentic_ids_from_activity,
    _BfSigningKey,
    _BfTokenCache,
    _ensure_bf_jwks_loaded,
    _FmiCache,
    _IdempotencyCache,
    _inbound_path_tag,
    _is_trusted_service_url,
    _JwksCache,
    _UserTokenCache,
    acquire_bf_s2s_token,
    acquire_outbound_token,
    acquire_reply_token,
    acquire_t1_token,
    acquire_t2_token,
    acquire_token,
    acquire_user_fic_token,
    activity_forwards_to_webhook,
    build_ai_message_entity,
    build_webhook_envelope,
    load_agent_env,
    load_bridge_config,
    load_generated_config,
    main,
    make_app,
    parse_agent_identity_ids,
    peek_unverified_iss,
    probe_bf_secret,
    probe_generated_config,
    probe_local_config,
    probe_token_acquisition,
    render_error_card,
    render_human,
    render_json,
    render_reply_activity,
    resolve_runtime_sender_allowlist,
    resolve_sender_allowlist,
    run_verify,
    select_profile_sender_env,
    validate_inbound_jwt,
    validate_inbound_jwt_bf,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_agent_env(home: Path, slug: str = "inbox-helper", **overrides: str) -> Path:
    base: dict[str, str] = {
        "AGENT_IDENTITY": slug,
        "OWNER": "sadiq@contoso.com",
        "OWNER_AAD_ID": "00000000-0000-0000-0000-000000000001",
        "A365_APP_ID": "8b563a20-2fac-4210-8210-df139c61e8b7",
        "A365_TENANT_ID": "2699fca3-dac6-40a2-bcea-62ce05e2ee9b",
        "AA_INSTANCE_ID": "550e8400-e29b-41d4-a716-446655440000",
    }
    base.update(overrides)
    agent_dir = home / "agents" / slug
    agent_dir.mkdir(parents=True, exist_ok=True)
    env_path = agent_dir / ".env"
    env_path.write_text("".join(f"{k}={v}\n" for k, v in base.items()))
    os.chmod(env_path, 0o600)
    return env_path


def _seed_generated_config(
    cwd: Path,
    *,
    secret: str = "test-client-secret-redacted",
    blueprint_id: str = "8b563a20-2fac-4210-8210-df139c61e8b7",
    mode: int = 0o600,
) -> Path:
    path = cwd / "a365.generated.config.json"
    path.write_text(
        json.dumps(
            {
                "agentBlueprintId": blueprint_id,
                "agentBlueprintClientSecret": secret,
                "agentBlueprintObjectId": "obj-id",
                "agentBlueprintServicePrincipalObjectId": "sp-id",
            }
        )
    )
    os.chmod(path, mode)
    return path


def _aad_http_error(status: int, body: dict[str, Any]) -> urllib.error.HTTPError:
    """Build a stub HTTPError that behaves like one returned by AAD."""
    return urllib.error.HTTPError(
        url="https://login.microsoftonline.com/x/oauth2/v2.0/token",
        code=status,
        msg="error",
        hdrs=None,  # type: ignore[arg-type]
        fp=BytesIO(json.dumps(body).encode("utf-8")),
    )


# ---------------------------------------------------------------------------
# load_agent_env
# ---------------------------------------------------------------------------


class TestLoadAgentEnv:
    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(BridgeConfigError, match="instance create"):
            load_agent_env(tmp_path, "ghost")

    def test_happy_path(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        env = load_agent_env(tmp_path, "inbox-helper")
        assert env["A365_APP_ID"] == "8b563a20-2fac-4210-8210-df139c61e8b7"
        assert env["AA_INSTANCE_ID"] == "550e8400-e29b-41d4-a716-446655440000"

    @pytest.mark.parametrize("slug", ["../../tmp/x", "/etc", "..", "a/b", "x\x00y"])
    def test_traversal_slug_refused(self, slug: str, tmp_path: Path) -> None:
        # #103/M9: a traversal-shaped slug is refused (ValueError) before the
        # agents-path join, so nothing outside the agents root is read. Plant a
        # secret where a "../.." would land and confirm it's never returned.
        victim = tmp_path.parent / "victim.env"
        victim.write_text("SECRET=leak\n")
        try:
            with pytest.raises(ValueError):
                load_agent_env(tmp_path, slug)
        finally:
            victim.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# load_generated_config
# ---------------------------------------------------------------------------


class TestLoadGeneratedConfig:
    def test_missing_raises(self, tmp_path: Path) -> None:
        with pytest.raises(BridgeConfigError, match="register --apply"):
            load_generated_config(tmp_path / "a365.generated.config.json")

    def test_invalid_json_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "a365.generated.config.json"
        path.write_text("not json {{")
        with pytest.raises(BridgeConfigError, match="not JSON"):
            load_generated_config(path)

    def test_happy_path(self, tmp_path: Path) -> None:
        path = _seed_generated_config(tmp_path)
        cfg = load_generated_config(path)
        assert cfg["agentBlueprintClientSecret"]
        assert cfg["agentBlueprintId"]


# ---------------------------------------------------------------------------
# acquire_token
# ---------------------------------------------------------------------------


class TestAcquireToken:
    def test_success_returns_payload(self) -> None:
        sample = {
            "token_type": "Bearer",
            "expires_in": 3599,
            "access_token": "eyJ0eXAi…",
        }
        # Stub urlopen to return our payload.
        with patch("hermes_a365.activity_bridge.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(
                sample
            ).encode("utf-8")
            out = acquire_token(tenant_id="t", client_id="c", client_secret="s")
        assert out["access_token"] == "eyJ0eXAi…"
        assert out["expires_in"] == 3599

    def test_request_body_shape(self) -> None:
        captured: dict[str, Any] = {}

        def fake_urlopen(req: Any, timeout: float = 0) -> Any:
            captured["url"] = req.full_url
            captured["body"] = req.data.decode("utf-8")
            captured["method"] = req.get_method()
            captured["content_type"] = req.headers.get("Content-type")

            class _Ctx:
                def __enter__(self_inner) -> Any:
                    return _Ctx()

                def __exit__(self_inner, *_: Any) -> None:
                    pass

                def read(self_inner) -> bytes:
                    return json.dumps({"access_token": "x", "expires_in": 60}).encode("utf-8")

            return _Ctx()

        with patch("hermes_a365.activity_bridge.urllib.request.urlopen", side_effect=fake_urlopen):
            acquire_token(
                tenant_id="t-123",
                client_id="appid-abc",
                client_secret="sek/ret with+chars",
                resource=GRAPH_RESOURCE,
            )
        assert captured["url"] == "https://login.microsoftonline.com/t-123/oauth2/v2.0/token"
        assert captured["method"] == "POST"
        assert captured["content_type"] == "application/x-www-form-urlencoded"
        # Body should be form-urlencoded with proper quoting.
        body = captured["body"]
        assert "grant_type=client_credentials" in body
        assert "client_id=appid-abc" in body
        # Spaces and `+` and `/` get percent-encoded; `+` becomes `%2B`.
        assert "client_secret=sek%2Fret+with%2Bchars" in body
        # urlencode percent-encodes `:` and `/` in the value too.
        assert "scope=https%3A%2F%2Fgraph.microsoft.com%2F.default" in body

    def test_aadsts_code_extracted_from_error(self) -> None:
        body = {
            "error": "invalid_client",
            "error_description": (
                "AADSTS7000222: The provided client secret keys for app are expired"
            ),
        }
        with (
            patch(
                "hermes_a365.activity_bridge.urllib.request.urlopen",
                side_effect=_aad_http_error(401, body),
            ),
            pytest.raises(TokenAcquisitionError) as excinfo,
        ):
            acquire_token(tenant_id="t", client_id="c", client_secret="s")
        assert excinfo.value.code == "AADSTS7000222"
        assert "expired" in excinfo.value.message

    def test_non_aadsts_error_falls_back_to_error_field(self) -> None:
        with (
            patch(
                "hermes_a365.activity_bridge.urllib.request.urlopen",
                side_effect=_aad_http_error(
                    400, {"error": "bad_request", "error_description": "bad"}
                ),
            ),
            pytest.raises(TokenAcquisitionError) as excinfo,
        ):
            acquire_token(tenant_id="t", client_id="c", client_secret="s")
        assert excinfo.value.code == "bad_request"

    def test_url_error_surfaces_as_network_error(self) -> None:
        with (
            patch(
                "hermes_a365.activity_bridge.urllib.request.urlopen",
                side_effect=urllib.error.URLError("name resolution failed"),
            ),
            pytest.raises(TokenAcquisitionError) as excinfo,
        ):
            acquire_token(tenant_id="t", client_id="c", client_secret="s")
        assert excinfo.value.code == "network_error"


# ---------------------------------------------------------------------------
# Individual probes
# ---------------------------------------------------------------------------


class TestProbeLocalConfig:
    def test_missing_env_yields_error(self, tmp_path: Path) -> None:
        probe, env = probe_local_config(tmp_path, "ghost")
        assert probe.state == "error"
        assert env == {}

    def test_missing_required_keys_yields_error(self, tmp_path: Path) -> None:
        # AGENT_IDENTITY is fine but A365_APP_ID is required.
        agent_dir = tmp_path / "agents" / "ghost"
        agent_dir.mkdir(parents=True)
        env_path = agent_dir / ".env"
        env_path.write_text("AGENT_IDENTITY=ghost\n")
        env_path.chmod(0o600)
        probe, _env = probe_local_config(tmp_path, "ghost")
        assert probe.state == "error"
        assert "missing keys" in probe.detail

    def test_happy_path(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        probe, env = probe_local_config(tmp_path, "inbox-helper")
        assert probe.state == "ok"
        assert env["A365_APP_ID"]


class TestProbeGeneratedConfig:
    def test_missing_yields_error(self, tmp_path: Path) -> None:
        probe, data = probe_generated_config(tmp_path / "a365.generated.config.json")
        assert probe.state == "error"
        assert data == {}

    def test_rejects_world_readable_perms(self, tmp_path: Path) -> None:
        # Slice 18x policy: secret-bearing files must be 0600. Verify
        # the bridge fails closed if the operator's filesystem
        # left them looser.
        path = _seed_generated_config(tmp_path, mode=0o644)
        probe, data = probe_generated_config(path)
        assert probe.state == "error"
        assert "chmod 600" in probe.detail
        assert data == {}


class TestProbeBfSecret:
    def test_path_a_only_is_ok(self) -> None:
        probe = probe_bf_secret({"A365_TENANT_ID": "tenant"})
        assert probe.state == "ok"
        assert "not configured" in probe.detail

    def test_half_configured_path_b_fails(self) -> None:
        probe = probe_bf_secret({"A365_TENANT_ID": "tenant", "A365_BF_APP_ID": "bf-app"})
        assert probe.state == "error"
        assert "no A365_BF_CLIENT_SECRET" in probe.detail

    def test_provider_source_is_reported_without_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret = "must-not-be-rendered"
        monkeypatch.setattr(
            "hermes_a365.activity_bridge.probe_provider",
            lambda *_args, **_kwargs: (True, True, "fake-store"),
        )
        probe = probe_bf_secret({"A365_TENANT_ID": "tenant", "A365_BF_APP_ID": "bf-app"})
        assert probe.state == "ok"
        assert "fake-store" in probe.detail
        assert secret not in repr(probe)

    def test_happy_path_at_0600(self, tmp_path: Path) -> None:
        path = _seed_generated_config(tmp_path, mode=0o600)
        probe, data = probe_generated_config(path)
        assert probe.state == "ok"
        assert data["blueprint_id"]
        assert data["client_secret"]


class TestProbeTokenAcquisition:
    def test_ok_on_successful_token(self) -> None:
        with patch(
            "hermes_a365.activity_bridge.acquire_token",
            return_value={"token_type": "Bearer", "expires_in": 3599, "access_token": "x"},
        ):
            r = probe_token_acquisition(tenant_id="t", client_id="c", client_secret="s")
        assert r.state == "ok"
        assert "expires_in=3599" in r.detail

    def test_invalid_secret_yields_error(self) -> None:
        with patch(
            "hermes_a365.activity_bridge.acquire_token",
            side_effect=TokenAcquisitionError("AADSTS7000215", "invalid secret"),
        ):
            r = probe_token_acquisition(tenant_id="t", client_id="c", client_secret="s")
        assert r.state == "error"
        assert "rotate" in r.detail

    def test_other_aadsts_yields_error_with_code(self) -> None:
        # Slice 19e: this probe now targets Graph (which works for
        # blueprint apps). Anything other than the secret-rejection
        # codes is reported as a generic error so operators can look
        # the AADSTS code up.
        with patch(
            "hermes_a365.activity_bridge.acquire_token",
            side_effect=TokenAcquisitionError("AADSTS90002", "tenant not found"),
        ):
            r = probe_token_acquisition(tenant_id="t", client_id="c", client_secret="s")
        assert r.state == "error"
        assert "AADSTS90002" in r.detail


class TestRunVerifyNoOtlpProbe:
    def test_skips_token_when_local_config_missing(self, tmp_path: Path) -> None:
        report = run_verify(slug="ghost", hermes_home=tmp_path)
        token_probes = [p for p in report.probes if p.name == "token_acquisition"]
        assert len(token_probes) == 1
        assert token_probes[0].state == "warn"
        assert "skipped" in token_probes[0].detail

    def test_verify_probe_list_excludes_otlp(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        gen_path = _seed_generated_config(tmp_path)
        ok_body = b'{"access_token": "T1", "token_type": "Bearer", "expires_in": 3599}'
        urlopen_ctx = patch("hermes_a365.activity_bridge.urllib.request.urlopen").start()
        urlopen_ctx.return_value.__enter__.return_value.read.return_value = ok_body
        try:
            with (
                patch(
                    "hermes_a365.activity_bridge.acquire_token",
                    return_value={
                        "token_type": "Bearer",
                        "expires_in": 3599,
                        "access_token": "x",
                    },
                ),
                patch("hermes_a365.activity_bridge.tcp_reachable", return_value=True),
            ):
                report = run_verify(
                    slug="inbox-helper",
                    hermes_home=tmp_path,
                    generated_config_path=gen_path,
                )
        finally:
            patch.stopall()
        names = [p.name for p in report.probes]
        assert "otlp_endpoint" not in names
        assert names == [
            "local_config",
            "bf_secret",
            "generated_config",
            "token_acquisition",
            "fmi_exchange",
            "reachability",
        ]


# ---------------------------------------------------------------------------
# Rendering + CLI
# ---------------------------------------------------------------------------


class TestRender:
    def _green_report(self) -> VerifyReport:
        from hermes_a365.activity_bridge import ProbeResult

        return VerifyReport(
            slug="x",
            probes=[
                ProbeResult("local_config", "ok", "ok"),
                ProbeResult("token_acquisition", "ok", "ok"),
            ],
        )

    def test_human_includes_slug_and_overall(self) -> None:
        text = render_human(self._green_report())
        assert "verify — x" in text
        assert "overall: ok" in text

    def test_json_is_parseable(self) -> None:
        out = render_json(self._green_report())
        parsed = json.loads(out)
        assert parsed["slug"] == "x"
        assert parsed["overall"] == "ok"
        assert len(parsed["probes"]) == 2


class TestCli:
    def test_verify_exit_codes_track_overall(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _seed_agent_env(tmp_path)
        gen_path = _seed_generated_config(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        # Slice 19e: mock the urlopen call probe_fmi_exchange uses too.
        ok_body = b'{"access_token": "T1", "token_type": "Bearer", "expires_in": 3599}'
        urlopen_p = patch("hermes_a365.activity_bridge.urllib.request.urlopen").start()
        urlopen_p.return_value.__enter__.return_value.read.return_value = ok_body
        try:
            with (
                patch(
                    "hermes_a365.activity_bridge.acquire_token",
                    return_value={
                        "token_type": "Bearer",
                        "expires_in": 3599,
                        "access_token": "x",
                    },
                ),
                patch("hermes_a365.activity_bridge.tcp_reachable", return_value=True),
            ):
                rc = main(
                    [
                        "verify",
                        "--slug",
                        "inbox-helper",
                        "--generated-config",
                        str(gen_path),
                        "--human",
                    ]
                )
        finally:
            patch.stopall()
        assert rc == 0
        out = capsys.readouterr().out
        assert "overall: ok" in out

    def test_verify_returns_2_when_secret_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_agent_env(tmp_path)
        # No generated-config file → probe error → overall=error → exit 2.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        rc = main(
            [
                "verify",
                "--slug",
                "inbox-helper",
                "--generated-config",
                str(tmp_path / "missing.json"),
            ]
        )
        assert rc == 2


# ---------------------------------------------------------------------------
# Pinned constants
# ---------------------------------------------------------------------------


def test_observability_resource_pinned() -> None:
    # Verified in the 2026-05-05 round-2 walkthrough as the
    # `Agent365Observability` resource appId. Pin so a future
    # refactor surfaces the change here first.
    assert OBSERVABILITY_RESOURCE_APPID == "9b975845-388f-4429-889e-eab1ef63949c"


# ===========================================================================
# Slice 19b — serve mode
# ===========================================================================
#
# Tests below cover the FastAPI app via TestClient with mocked HTTP
# (httpx.MockTransport) for both inbound JWKS and outbound BF connector
# / webhook calls. JWT validation is exercised against an ephemeral
# RSA keypair we publish via a fake JWKS document.


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def rsa_keypair() -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    """An ephemeral 2048-bit RSA key + matching JWKS entry."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_numbers = priv.public_key().public_numbers()
    import base64

    def _b64u(n: int) -> str:
        b = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": "test-kid-1",
        "n": _b64u(pub_numbers.n),
        "e": _b64u(pub_numbers.e),
    }
    return priv, jwk


# Slice 19f: tokens are AAD-v2 (issuer = login.microsoftonline.com/<tid>/v2.0,
# `azp` claim names the calling Microsoft SP, no `serviceUrl` claim).
TEST_TENANT_ID = "11111111-1111-1111-1111-111111111111"
TEST_AAD_ISSUER = f"https://login.microsoftonline.com/{TEST_TENANT_ID}/v2.0"
TEST_APX_AZP = "5a807f24-c9de-44ee-a3a7-329e88a00ffc"  # Messaging Bot API SP


def _make_token(
    priv: rsa.RSAPrivateKey,
    *,
    aud: str,
    iss: str = TEST_AAD_ISSUER,
    azp: str = TEST_APX_AZP,
    exp_offset: int = 600,
    extra: dict[str, Any] | None = None,
) -> str:
    payload = {
        "aud": aud,
        "iss": iss,
        "azp": azp,
        "azpacr": "2",
        "tid": TEST_TENANT_ID,
        "ver": "2.0",
        "iat": int(_time.time()),
        "nbf": int(_time.time()),
        "exp": int(_time.time()) + exp_offset,
    }
    if extra:
        payload.update(extra)
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return _jwt.encode(payload, pem, algorithm="RS256", headers={"kid": "test-kid-1"})


def _jwks_transport(jwk: dict[str, Any]) -> httpx.MockTransport:
    """httpx transport that serves a fixed JWKS at the AAD-v2 discovery URLs."""
    config = {
        "issuer": TEST_AAD_ISSUER,
        "jwks_uri": (f"https://login.microsoftonline.com/{TEST_TENANT_ID}/discovery/v2.0/keys"),
    }
    keys = {"keys": [jwk]}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=config)
        if request.url.path.endswith("/keys"):
            return httpx.Response(200, json=keys)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# JWT validation
# ---------------------------------------------------------------------------


@pytest.fixture
def jwks_mono_clock(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, float], Any]:
    mono = {"t": 0.0}
    monkeypatch.setattr(
        "hermes_a365.activity_bridge._jwks_monotonic",
        lambda: mono["t"],
    )

    def advance(seconds: float) -> None:
        mono["t"] += seconds

    return mono, advance


class TestValidateInboundJwt:
    async def test_valid_token_returns_claims(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id")
        async with httpx.AsyncClient(transport=_jwks_transport(jwk)) as client:
            claims = await validate_inbound_jwt(
                token=token,
                tenant_id=TEST_TENANT_ID,
                expected_app_id="bot-app-id",
                client=client,
                cache=_JwksCache(),
            )
        assert claims["aud"] == "bot-app-id"
        assert claims["azp"] == TEST_APX_AZP
        assert claims["iss"] == TEST_AAD_ISSUER

    async def test_wrong_audience_rejected(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, jwk = rsa_keypair
        token = _make_token(priv, aud="other-app")
        async with httpx.AsyncClient(transport=_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_wrong_tenant_in_issuer_rejected(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        """A token whose `iss` names a different tenant than the bridge
        is configured for must 403, even if the signing key happens to
        be reachable. Slice 19f."""
        priv, jwk = rsa_keypair
        # Token claims it was issued by *our* tenant…
        token = _make_token(priv, aud="bot-app-id")
        # …but the bridge is configured for a different one.
        async with httpx.AsyncClient(transport=_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id="22222222-2222-2222-2222-222222222222",
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_azp_not_in_allowlist_rejected(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        """A valid AAD-v2 token issued by a different Microsoft SP than
        we accept (`azp` mismatch) must 403. Replaces the pre-19f
        serviceUrl claim check. Slice 19f."""
        priv, jwk = rsa_keypair
        # Some other tenant SP that happens to know our app id.
        token = _make_token(priv, aud="bot-app-id", azp="cafebabe-dead-beef-cafe-babecafebabe")
        async with httpx.AsyncClient(transport=_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError, match="azp"):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_empty_azp_allowlist_refuses_all(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        """An empty allowlist is a config bug — the validator must not
        silently accept every otherwise-valid token. Slice 19f."""
        priv, jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id")
        async with httpx.AsyncClient(transport=_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError, match="azp allowlist is empty"):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    azp_allowlist=(),
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_unknown_kid_rejected(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, _good_jwk = rsa_keypair
        # Publish a different jwk so the kid in the token is unknown.
        bad_jwk = {**_good_jwk, "kid": "different-kid"}
        token = _make_token(priv, aud="bot-app-id")
        async with httpx.AsyncClient(transport=_jwks_transport(bad_jwk)) as client:
            with pytest.raises(JwtValidationError, match="not in JWKS"):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_jwks_cache_hits_on_second_call(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id")
        request_count = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            request_count["n"] += 1
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(
                    200,
                    json={
                        "issuer": TEST_AAD_ISSUER,
                        "jwks_uri": (
                            f"https://login.microsoftonline.com/"
                            f"{TEST_TENANT_ID}/discovery/v2.0/keys"
                        ),
                    },
                )
            return httpx.Response(200, json={"keys": [jwk]})

        cache = _JwksCache()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(3):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=cache,
                )
        # First call hits both URLs (2 requests). Subsequent calls use the cache (0 each).
        assert request_count["n"] == 2

    async def test_jwks_refresh_fails_closed_past_ttl_and_grace(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        from hermes_a365.activity_bridge import (
            JWKS_CACHE_GRACE_SECONDS,
            JWKS_CACHE_TTL_SECONDS,
            _refresh_jwks,
        )

        priv, jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id")
        cache = _JwksCache()
        cache.keys_by_kid = {"test-kid-1": _jwt.PyJWK(jwk)}
        now = 1_000_000.0
        cache.fetched_at = now - JWKS_CACHE_TTL_SECONDS - JWKS_CACHE_GRACE_SECONDS - 1.0

        async def fail_fetch() -> dict[str, Any]:
            raise RuntimeError("jwks outage")

        with pytest.raises(JwtValidationError, match="JWKS refresh failed"):
            await _refresh_jwks(cache, fail_fetch, now=now)

        async with httpx.AsyncClient(transport=_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=cache,
                    now=now,
                )

    async def test_jwks_unknown_kid_triggers_refresh(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, good_jwk = rsa_keypair
        stale_jwk = {**good_jwk, "kid": "stale-kid"}
        token = _make_token(priv, aud="bot-app-id")
        cache = _JwksCache()
        cache.keys_by_kid = {"stale-kid": _jwt.PyJWK(stale_jwk)}
        cache.fetched_at = _time.time()

        async with httpx.AsyncClient(transport=_jwks_transport(good_jwk)) as client:
            claims = await validate_inbound_jwt(
                token=token,
                tenant_id=TEST_TENANT_ID,
                expected_app_id="bot-app-id",
                client=client,
                cache=cache,
            )
        assert claims["aud"] == "bot-app-id"

    async def test_jwks_grace_allows_last_known_good_at_ttl_boundary(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        from hermes_a365.activity_bridge import JWKS_CACHE_TTL_SECONDS, _refresh_jwks

        _, jwk = rsa_keypair
        cache = _JwksCache()
        cache.keys_by_kid = {"test-kid-1": _jwt.PyJWK(jwk)}
        now = 2_000_000.0
        cache.fetched_at = now - JWKS_CACHE_TTL_SECONDS

        async def fail_fetch() -> dict[str, Any]:
            raise RuntimeError("jwks outage")

        keys = await _refresh_jwks(cache, fail_fetch, now=now)
        assert keys == cache.keys_by_kid

    async def test_jwks_grace_allows_last_known_good_just_before_grace_end(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        from hermes_a365.activity_bridge import (
            JWKS_CACHE_GRACE_SECONDS,
            JWKS_CACHE_TTL_SECONDS,
            _refresh_jwks,
        )

        _, jwk = rsa_keypair
        cache = _JwksCache()
        cache.keys_by_kid = {"test-kid-1": _jwt.PyJWK(jwk)}
        now = 3_000_000.0
        cache.fetched_at = now - JWKS_CACHE_TTL_SECONDS - JWKS_CACHE_GRACE_SECONDS + 1.0

        async def fail_fetch() -> dict[str, Any]:
            raise RuntimeError("jwks outage")

        keys = await _refresh_jwks(cache, fail_fetch, now=now)
        assert keys == cache.keys_by_kid

    async def test_forced_refresh_throttled_within_min_interval(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        from hermes_a365.activity_bridge import (
            JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS,
            _refresh_jwks,
        )

        _, advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"stale": object()}
        fetch_count = {"n": 0}

        async def fetch() -> dict[str, Any]:
            fetch_count["n"] += 1
            return {"fresh": object()}

        start = 10_000.0
        await _refresh_jwks(cache, fetch, now=start, force=True, unknown_kid="kid-a")
        assert fetch_count["n"] == 1
        advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS + 0.001)
        await _refresh_jwks(
            cache,
            fetch,
            now=start + JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS - 1.0,
            force=True,
            unknown_kid="kid-a",
        )
        assert fetch_count["n"] == 1
        await _refresh_jwks(
            cache,
            fetch,
            now=start + JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS,
            force=True,
            unknown_kid="kid-a",
        )
        assert fetch_count["n"] == 2
        advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS)
        await _refresh_jwks(
            cache,
            fetch,
            now=start
            + JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS
            + JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            force=True,
            unknown_kid="kid-b",
        )
        assert fetch_count["n"] == 3

    async def test_distinct_kids_during_slow_failing_fetch_respect_global_floor(self) -> None:
        import asyncio

        from hermes_a365.activity_bridge import _refresh_jwks

        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        cache.fetched_at = 900.0
        attempts = {"n": 0}
        gate = asyncio.Event()
        base_now = 1_000.0

        async def slow_fail() -> dict[str, Any]:
            attempts["n"] += 1
            await gate.wait()
            raise RuntimeError("boom")

        leader = asyncio.create_task(
            _refresh_jwks(cache, slow_fail, now=base_now, force=True, unknown_kid="kid-a")
        )
        await asyncio.sleep(0.05)
        follower_b = asyncio.create_task(
            _refresh_jwks(
                cache,
                slow_fail,
                now=base_now + 2.103,
                force=True,
                unknown_kid="kid-b",
            )
        )
        follower_c = asyncio.create_task(
            _refresh_jwks(
                cache,
                slow_fail,
                now=base_now + 2.103,
                force=True,
                unknown_kid="kid-c",
            )
        )
        gate.set()
        results = await asyncio.gather(leader, follower_b, follower_c)
        assert attempts["n"] == 1
        assert all(result is cache.keys_by_kid for result in results)

    async def test_forced_refresh_spaced_timestamps_after_failure_share_one_fetch(
        self,
        jwks_mono_clock: tuple[dict[str, float], Any],
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import (
            JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            _refresh_jwks,
        )

        _, advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        cache.fetched_at = 900.0
        attempts = {"n": 0}
        gate = asyncio.Event()
        base_now = 1_000.0

        async def slow_fail() -> dict[str, Any]:
            attempts["n"] += 1
            await gate.wait()
            raise RuntimeError("boom")

        leader = asyncio.create_task(
            _refresh_jwks(cache, slow_fail, now=base_now, force=True, unknown_kid="kid-a")
        )
        await asyncio.sleep(0.05)
        follower = asyncio.create_task(
            _refresh_jwks(
                cache,
                slow_fail,
                now=base_now + 2.103,
                force=True,
                unknown_kid="kid-b",
            )
        )
        gate.set()
        await asyncio.gather(leader, follower)
        assert attempts["n"] == 1

        advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS + 0.05)

        async def fetch_ok() -> dict[str, Any]:
            attempts["n"] += 1
            return {"fresh": object()}

        await _refresh_jwks(cache, fetch_ok, now=5_000.0, force=True, unknown_kid="kid-c")
        assert attempts["n"] == 2

    async def test_concurrent_unknown_kid_coalesces_to_one_fetch(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        import asyncio

        priv, good_jwk = rsa_keypair
        stale_jwk = {**good_jwk, "kid": "stale-kid"}
        token = _make_token(priv, aud="bot-app-id")
        cache = _JwksCache()
        cache.keys_by_kid = {"stale-kid": _jwt.PyJWK(stale_jwk)}
        cache.fetched_at = _time.time()
        request_count = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            request_count["n"] += 1
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(
                    200,
                    json={
                        "issuer": TEST_AAD_ISSUER,
                        "jwks_uri": (
                            f"https://login.microsoftonline.com/"
                            f"{TEST_TENANT_ID}/discovery/v2.0/keys"
                        ),
                    },
                )
            return httpx.Response(200, json={"keys": [good_jwk]})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await asyncio.gather(
                *[
                    validate_inbound_jwt(
                        token=token,
                        tenant_id=TEST_TENANT_ID,
                        expected_app_id="bot-app-id",
                        client=client,
                        cache=cache,
                    )
                    for _ in range(8)
                ]
            )
        assert request_count["n"] == 2

    async def test_unknown_kid_within_forced_interval_fails_without_extra_fetch(
        self,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
        jwks_mono_clock: tuple[dict[str, float], Any],
    ) -> None:
        from hermes_a365.activity_bridge import (
            JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS,
        )

        _, advance = jwks_mono_clock
        priv, good_jwk = rsa_keypair
        stale_jwk = {**good_jwk, "kid": "stale-kid"}
        token = _make_token(priv, aud="bot-app-id")
        cache = _JwksCache()
        cache.keys_by_kid = {"stale-kid": _jwt.PyJWK(stale_jwk)}
        fixed_now = 5_000_000.0
        cache.fetched_at = fixed_now
        request_count = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            request_count["n"] += 1
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(
                    200,
                    json={
                        "issuer": TEST_AAD_ISSUER,
                        "jwks_uri": (
                            f"https://login.microsoftonline.com/"
                            f"{TEST_TENANT_ID}/discovery/v2.0/keys"
                        ),
                    },
                )
            return httpx.Response(200, json={"keys": [good_jwk]})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await validate_inbound_jwt(
                token=token,
                tenant_id=TEST_TENANT_ID,
                expected_app_id="bot-app-id",
                client=client,
                cache=cache,
                now=fixed_now,
            )
            assert request_count["n"] == 2
            cache.keys_by_kid = {"stale-kid": _jwt.PyJWK(stale_jwk)}
            with pytest.raises(JwtValidationError, match="not in JWKS"):
                await validate_inbound_jwt(
                    token=token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=cache,
                    now=fixed_now + 1.0,
                )
            assert request_count["n"] == 2
            advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS)
            await validate_inbound_jwt(
                token=token,
                tenant_id=TEST_TENANT_ID,
                expected_app_id="bot-app-id",
                client=client,
                cache=cache,
                now=fixed_now + JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS + 1.0,
            )
            assert request_count["n"] == 4

    async def test_garbage_kid_does_not_block_different_unknown_kid(
        self,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
        jwks_mono_clock: tuple[dict[str, float], Any],
    ) -> None:
        from hermes_a365.activity_bridge import (
            JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS,
        )

        _, advance = jwks_mono_clock
        priv, good_jwk = rsa_keypair
        pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        garbage_token = _jwt.encode(
            {
                "aud": "bot-app-id",
                "iss": TEST_AAD_ISSUER,
                "azp": TEST_APX_AZP,
                "azpacr": "2",
                "tid": TEST_TENANT_ID,
                "ver": "2.0",
                "exp": int(_time.time()) + 600,
            },
            pem,
            algorithm="RS256",
            headers={"kid": "garbage-kid"},
        )
        good_token = _make_token(priv, aud="bot-app-id")
        cache = _JwksCache()
        cache.keys_by_kid = {"stale-kid": _jwt.PyJWK({**good_jwk, "kid": "stale-kid"})}
        fixed_now = 6_000_000.0
        cache.fetched_at = fixed_now
        request_count = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            request_count["n"] += 1
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(
                    200,
                    json={
                        "issuer": TEST_AAD_ISSUER,
                        "jwks_uri": (
                            f"https://login.microsoftonline.com/"
                            f"{TEST_TENANT_ID}/discovery/v2.0/keys"
                        ),
                    },
                )
            return httpx.Response(200, json={"keys": [good_jwk]})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(JwtValidationError, match="not in JWKS"):
                await validate_inbound_jwt(
                    token=garbage_token,
                    tenant_id=TEST_TENANT_ID,
                    expected_app_id="bot-app-id",
                    client=client,
                    cache=cache,
                    now=fixed_now,
                )
            assert request_count["n"] == 2
            cache.keys_by_kid = {"stale-kid": _jwt.PyJWK({**good_jwk, "kid": "stale-kid"})}
            advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS)
            await validate_inbound_jwt(
                token=good_token,
                tenant_id=TEST_TENANT_ID,
                expected_app_id="bot-app-id",
                client=client,
                cache=cache,
                now=fixed_now + 1.0,
            )
            assert request_count["n"] == 4
            assert fixed_now + 1.0 < fixed_now + JWKS_FORCED_REFRESH_MIN_INTERVAL_SECONDS

    async def test_concurrent_forced_refresh_coalesces_when_fetch_raises(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import (
            JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            _refresh_jwks,
        )

        _, advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        cache.fetched_at = 900.0
        attempts = {"n": 0}

        async def fail_fetch() -> dict[str, Any]:
            attempts["n"] += 1
            raise RuntimeError("boom")

        results = await asyncio.gather(
            _refresh_jwks(cache, fail_fetch, now=1_000.0, force=True, unknown_kid="k"),
            _refresh_jwks(cache, fail_fetch, now=1_000.0, force=True, unknown_kid="k"),
        )
        assert attempts["n"] == 1
        assert results[0] is cache.keys_by_kid
        assert results[1] is cache.keys_by_kid

        async def fetch_again() -> dict[str, Any]:
            attempts["n"] += 1
            return cache.keys_by_kid

        advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS + 0.05)
        await _refresh_jwks(
            cache,
            fetch_again,
            now=5_000.0,
            force=True,
            unknown_kid="k2",
        )
        assert attempts["n"] == 2

    async def test_concurrent_forced_refresh_honours_prefetch_stamp_when_fetch_hangs(
        self,
        jwks_mono_clock: tuple[dict[str, float], Any],
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import (
            JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            _refresh_jwks,
        )

        _, advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        started = asyncio.Event()
        release = asyncio.Event()
        attempts = {"n": 0}

        async def slow_fetch() -> dict[str, Any]:
            attempts["n"] += 1
            started.set()
            await release.wait()
            return {"new": object()}

        leader = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=2_000.0, force=True, unknown_kid="k")
        )
        await started.wait()
        assert cache.refresh_task is not None
        assert cache.last_forced_refresh_attempt_mono >= 0.0

        follower = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=2_000.0, force=True, unknown_kid="k")
        )
        await asyncio.sleep(0.01)
        release.set()
        await leader
        await follower
        assert attempts["n"] == 1

        advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS + 0.05)

        async def fetch_again() -> dict[str, Any]:
            attempts["n"] += 1
            return cache.keys_by_kid

        await _refresh_jwks(
            cache,
            fetch_again,
            now=2_000.0,
            force=True,
            unknown_kid="k2",
        )
        assert attempts["n"] == 2


class TestJwksRefreshTaskCoordination:
    async def test_cancelled_leader_after_fetch_started_follower_gets_keys(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import (
            JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS,
            _refresh_jwks,
        )

        _, advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        cache.fetched_at = 100.0
        started = asyncio.Event()
        release = asyncio.Event()
        attempts = {"n": 0}

        async def slow_fetch() -> dict[str, Any]:
            attempts["n"] += 1
            started.set()
            await release.wait()
            fresh = object()
            return {"fresh": fresh}

        leader = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=200.0, force=True, unknown_kid="kid-a")
        )
        await started.wait()
        follower = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=2_103.0, force=True, unknown_kid="kid-b")
        )
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        release.set()
        result = await follower
        assert attempts["n"] == 1
        assert result is cache.keys_by_kid
        assert "fresh" in cache.keys_by_kid

        async def fetch_again() -> dict[str, Any]:
            attempts["n"] += 1
            return {"blocked": object()}

        await _refresh_jwks(cache, fetch_again, now=300.0, force=True, unknown_kid="kid-c")
        assert attempts["n"] == 1
        advance(JWKS_FORCED_REFRESH_GLOBAL_MIN_INTERVAL_SECONDS + 0.001)
        await _refresh_jwks(cache, fetch_again, now=400.0, force=True, unknown_kid="kid-c")
        assert attempts["n"] == 2

    async def test_cancelling_one_waiter_does_not_affect_others(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import _refresh_jwks

        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        gate = asyncio.Event()
        shared = object()

        async def slow_fetch() -> dict[str, Any]:
            await gate.wait()
            return {"shared": shared}

        first = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=1_000.0, force=True, unknown_kid="k1")
        )
        second = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=1_000.0, force=True, unknown_kid="k2")
        )
        await asyncio.sleep(0.01)
        gate.set()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        result = await second
        assert result is cache.keys_by_kid
        assert result["shared"] is shared

    async def test_forced_and_ttl_refresh_share_one_inflight_fetch(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import JWKS_CACHE_TTL_SECONDS, _refresh_jwks

        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        now = 1_000_000.0
        cache.fetched_at = now - JWKS_CACHE_TTL_SECONDS
        attempts = {"n": 0}
        gate = asyncio.Event()
        ttl_obj = object()

        async def slow_fetch() -> dict[str, Any]:
            attempts["n"] += 1
            await gate.wait()
            return {"ttl": ttl_obj}

        forced = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=now, force=True, unknown_kid="kid-x")
        )
        ttl = asyncio.create_task(_refresh_jwks(cache, slow_fetch, now=now))
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.gather(forced, ttl)
        assert attempts["n"] == 1
        assert cache.fetched_at == now
        assert cache.keys_by_kid["ttl"] is ttl_obj

        stale_now = now - 1.0
        cache.fetched_at = now

        async def stale_fetch() -> dict[str, Any]:
            attempts["n"] += 1
            return {"stale": object()}

        await _refresh_jwks(cache, stale_fetch, now=stale_now, force=True, unknown_kid="kid-y")
        assert attempts["n"] == 1
        assert cache.fetched_at == now
        assert cache.keys_by_kid["ttl"] is ttl_obj

    async def test_generation_guard_rejects_stale_fetch_result(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        from hermes_a365.activity_bridge import _refresh_jwks

        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        original = {"keep": object()}
        cache.keys_by_kid = dict(original)
        admitted = 5_000.0
        cache.fetched_at = admitted
        newer = 5_001.0

        async def racing_fetch() -> dict[str, Any]:
            cache.fetched_at = newer
            return {"lost": object()}

        await _refresh_jwks(cache, racing_fetch, now=admitted, force=True, unknown_kid="kid-x")
        assert cache.keys_by_kid == original
        assert cache.fetched_at == newer
        assert cache.refresh_task is None

    async def test_hung_jwks_fetch_hits_total_deadline(
        self, jwks_mono_clock: tuple[dict[str, float], Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import _refresh_jwks

        monkeypatch.setattr(
            "hermes_a365.activity_bridge.JWKS_REFRESH_TOTAL_DEADLINE_SECONDS",
            0.05,
        )
        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {}

        async def hang_forever() -> dict[str, Any]:
            await asyncio.Event().wait()
            return {"never": object()}

        with pytest.raises(JwtValidationError, match="JWKS refresh failed"):
            await _refresh_jwks(
                cache,
                hang_forever,
                now=1_000.0,
                force=True,
                unknown_kid="kid-hung",
            )
        assert cache.last_forced_refresh_failed is True
        assert cache.refresh_task is None
        assert "kid-hung" in cache.forced_refresh_negative_kids

    async def test_coalesced_unknown_kids_enter_negative_cache(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import _refresh_jwks

        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {"old": object()}
        cache.fetched_at = 900.0
        base_now = 1_000.0
        gate = asyncio.Event()
        attempts = {"n": 0}

        async def slow_empty() -> dict[str, Any]:
            attempts["n"] += 1
            await gate.wait()
            return {"present": object()}

        leader = asyncio.create_task(
            _refresh_jwks(cache, slow_empty, now=base_now, force=True, unknown_kid="kid-a")
        )
        await asyncio.sleep(0.02)
        follower = asyncio.create_task(
            _refresh_jwks(
                cache,
                slow_empty,
                now=base_now + 0.5,
                force=True,
                unknown_kid="kid-b",
            )
        )
        gate.set()
        await asyncio.gather(leader, follower)
        assert attempts["n"] == 1
        assert "kid-a" in cache.forced_refresh_negative_kids
        assert "kid-b" in cache.forced_refresh_negative_kids

    async def test_per_kid_negative_cache_hit_raises_after_failed_forced_refresh(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        from hermes_a365.activity_bridge import _refresh_jwks

        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        cache.keys_by_kid = {}

        async def fail_fetch() -> dict[str, Any]:
            raise RuntimeError("outage")

        with pytest.raises(JwtValidationError, match="JWKS refresh failed"):
            await _refresh_jwks(cache, fail_fetch, now=1_000.0, force=True, unknown_kid="kid-same")
        with pytest.raises(JwtValidationError, match="JWKS refresh failed"):
            await _refresh_jwks(cache, fail_fetch, now=1_001.0, force=True, unknown_kid="kid-same")

    async def test_forced_caller_on_failing_non_force_fetch_raises(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import _refresh_jwks

        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        gate = asyncio.Event()
        attempts = {"n": 0}

        async def fail_fetch() -> dict[str, Any]:
            attempts["n"] += 1
            await gate.wait()
            raise RuntimeError("outage")

        ttl_task = asyncio.create_task(_refresh_jwks(cache, fail_fetch, now=2_000.0))
        await asyncio.sleep(0.02)
        forced_task = asyncio.create_task(
            _refresh_jwks(
                cache,
                fail_fetch,
                now=2_000.0,
                force=True,
                unknown_kid="kid-x",
            )
        )
        gate.set()

        async def await_both() -> None:
            with pytest.raises(JwtValidationError, match="JWKS refresh failed"):
                await ttl_task
            with pytest.raises(JwtValidationError, match="JWKS refresh failed"):
                await forced_task

        await asyncio.wait_for(await_both(), timeout=2.0)
        assert attempts["n"] == 1

    async def test_shutdown_jwks_cache_refresh_cancels_in_flight(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        from hermes_a365.activity_bridge import _refresh_jwks, shutdown_jwks_cache_refresh

        _, _advance = jwks_mono_clock
        cache = _JwksCache()
        started = asyncio.Event()

        async def slow_fetch() -> dict[str, Any]:
            started.set()
            await asyncio.Event().wait()
            return {"fresh": object()}

        refresh = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=100.0, force=True, unknown_kid="kid-a")
        )
        await started.wait()
        await shutdown_jwks_cache_refresh(cache)
        with pytest.raises(asyncio.CancelledError):
            await refresh
        assert cache.refresh_task is None
        assert cache.last_forced_refresh_failed is True

    async def test_forced_refresh_after_shutdown_cancel_fails_closed(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio
        import contextlib

        from hermes_a365.activity_bridge import _refresh_jwks, shutdown_jwks_cache_refresh

        _, advance = jwks_mono_clock
        cache = _JwksCache()
        started = asyncio.Event()

        async def slow_fetch() -> dict[str, Any]:
            started.set()
            await asyncio.Event().wait()
            return {"fresh": object()}

        refresh = asyncio.create_task(
            _refresh_jwks(cache, slow_fetch, now=100.0, force=True, unknown_kid="kid-a")
        )
        await started.wait()
        await shutdown_jwks_cache_refresh(cache)
        with contextlib.suppress(asyncio.CancelledError):
            await refresh
        with pytest.raises(JwtValidationError, match="JWKS refresh failed"):
            await _refresh_jwks(
                cache,
                slow_fetch,
                now=101.0,
                force=True,
                unknown_kid="kid-b",
            )
        advance(1.001)

    async def test_make_app_lifespan_shutdown_cancels_both_jwks_caches(
        self, jwks_mono_clock: tuple[dict[str, float], Any]
    ) -> None:
        import asyncio

        import httpx

        from hermes_a365.activity_bridge import _refresh_jwks, make_app

        _, _advance = jwks_mono_clock
        cfg = _cfg()
        jwks_cache = _JwksCache()
        bf_cache = _JwksCache()
        started: list[str] = []

        async def hang_a() -> dict[str, Any]:
            started.append("a")
            await asyncio.Event().wait()
            return {"a": object()}

        async def hang_b() -> dict[str, Any]:
            started.append("b")
            await asyncio.Event().wait()
            return {"b": object()}

        http_client = httpx.AsyncClient()
        app = make_app(cfg, http_client=http_client, jwks_cache=jwks_cache, bf_jwks_cache=bf_cache)
        async with app.router.lifespan_context(app):
            _ = asyncio.create_task(
                _refresh_jwks(jwks_cache, hang_a, now=1.0, force=True, unknown_kid="ka")
            )
            _ = asyncio.create_task(
                _refresh_jwks(bf_cache, hang_b, now=1.0, force=True, unknown_kid="kb")
            )
            for _ in range(50):
                if len(started) == 2:
                    break
                await asyncio.sleep(0.01)
        assert jwks_cache.refresh_task is None
        assert bf_cache.refresh_task is None


# ---------------------------------------------------------------------------
# #34 — Path B (classic Bot Framework) JWT validation
# ---------------------------------------------------------------------------


BF_TEST_SERVICE_URL = "https://smba.trafficmanager.net/emea/"

_SOAK_DIAG_SENTINELS = (
    "SENTINEL_TENANT_84",
    "SENTINEL_CLIENT_84",
    "SENTINEL_KID_84",
    "SENTINEL_DELIVERY_84",
    "sek",
    "BF-S2S",
)


def _token_cache_fill_line(
    *,
    tenant_id: str,
    scope: str,
    previous_expiry: float | None,
    eligibility_at: float,
    replacement_expiry: float,
) -> str:
    import hashlib

    key_material = f"{tenant_id}\x1e{scope}"
    key_digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]
    prev = "cold" if previous_expiry is None else f"{previous_expiry:.3f}"
    return (
        f"token_cache_fill cache_kind=bf_s2s key_digest={key_digest} "
        f"prev_expiry={prev} eligibility_at={eligibility_at:.3f} "
        f"replacement_expiry={replacement_expiry:.3f}"
    )


def _jwt_validated_line(*, fetched_at: float, jwks_keys: int, kid: str) -> str:
    import hashlib

    kid_digest = hashlib.sha256(str(kid).encode("utf-8")).hexdigest()[:12]
    return (
        f"jwt_validated validator=bf jwks_fetched_at={fetched_at:.3f} "
        f"jwks_keys={jwks_keys} kid_digest={kid_digest}"
    )


def _idempotency_size_line(cache: _IdempotencyCache) -> str:
    return (
        f"idempotency_size entries={len(cache.seen)} cap={cache.max_entries} "
        f"ttl_seconds={cache.ttl_seconds:.3f} result_bytes={cache.result_bytes}"
    )


def _assert_soak_diagnostic_record(record: logging.LogRecord, *, expected: str) -> None:
    assert record.getMessage() == expected
    for needle in _SOAK_DIAG_SENTINELS:
        assert needle not in record.getMessage()


def _bf_jwks_transport(jwk: dict[str, Any]) -> httpx.MockTransport:
    """httpx transport that serves a fixed JWKS at the BF discovery URLs.

    Microsoft documents these as static (not tenant-scoped); we hit the
    discovery URL first, then follow ``jwks_uri`` to the keys document.
    """
    config = {
        "issuer": BF_ISSUER,
        "jwks_uri": "https://login.botframework.com/v1/.well-known/keys",
        "id_token_signing_alg_values_supported": ["RS256"],
    }
    keys = {"keys": [jwk]}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == BF_OPENID_CONFIG_URL:
            return httpx.Response(200, json=config)
        if request.url.path.endswith("/keys"):
            return httpx.Response(200, json=keys)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class TestValidateInboundJwtBf:
    """Path B (#34): classic Bot Framework Connector-to-Bot S2S tokens.

    Mirrors the slice 19f ``TestValidateInboundJwt`` shape so failures
    pin to the divergence between A365 and BF validation rules:
    - issuer is ``https://api.botframework.com`` (static, not tenant)
    - JWKS via BF discovery URL (not AAD-v2)
    - ``serviceUrl`` claim must match activity.serviceUrl
    - the signing key must endorse activity.channelId
    - no ``azp`` allowlist (issuer pin is the strong identity signal)
    """

    @pytest.mark.parametrize("channel_id", ["msteams", " MSTeams "])
    async def test_valid_token_returns_claims(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]], channel_id: str
    ) -> None:
        priv, jwk = bf_rsa_keypair
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
            claims = await validate_inbound_jwt_bf(
                token=token,
                expected_app_id="bot-app-id",
                expected_service_url=BF_TEST_SERVICE_URL,
                channel_id=channel_id,
                client=client,
                cache=_JwksCache(),
            )
        assert claims["aud"] == "bot-app-id"
        assert claims["iss"] == BF_ISSUER
        assert claims["serviceUrl"] == BF_TEST_SERVICE_URL

    async def test_jwt_validated_debug_record(
        self,
        caplog: pytest.LogCaptureFixture,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
    ) -> None:
        priv, jwk = rsa_keypair
        jwk = {**jwk, "endorsements": ["msteams"]}
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        cache = _JwksCache()
        cache.keys_by_kid = {
            jwk["kid"]: _BfSigningKey(_jwt.PyJWK(jwk), ["msteams"]),
        }
        cache.fetched_at = 1234.5
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=cache,
                    now=2000.0,
                )
        validated = [r for r in caplog.records if r.getMessage().startswith("jwt_validated")]
        assert len(validated) == 1
        _assert_soak_diagnostic_record(
            validated[0],
            expected=_jwt_validated_line(
                fetched_at=1234.5,
                jwks_keys=1,
                kid=jwk["kid"],
            ),
        )
        assert "test-kid-1" not in validated[0].getMessage()

    async def test_jwt_validated_two_keys_distinct_digests(
        self,
        caplog: pytest.LogCaptureFixture,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
    ) -> None:
        priv, jwk_a = rsa_keypair
        jwk_a = {**jwk_a, "endorsements": ["msteams"]}
        jwk_b = {**jwk_a, "kid": "SENTINEL_KID_84"}
        pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        token_a = _jwt.encode(
            {
                "aud": "bot-app-id",
                "iss": BF_ISSUER,
                "nbf": int(_time.time()),
                "exp": int(_time.time()) + 600,
            },
            pem,
            algorithm="RS256",
            headers={"kid": jwk_a["kid"]},
        )
        token_b = _jwt.encode(
            {
                "aud": "bot-app-id",
                "iss": BF_ISSUER,
                "nbf": int(_time.time()),
                "exp": int(_time.time()) + 600,
            },
            pem,
            algorithm="RS256",
            headers={"kid": jwk_b["kid"]},
        )
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk_a)) as client:
                await validate_inbound_jwt_bf(
                    token=token_a,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=_JwksCache(),
                )
            async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk_b)) as client:
                await validate_inbound_jwt_bf(
                    token=token_b,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=_JwksCache(),
                )
        validated = [r for r in caplog.records if r.getMessage().startswith("jwt_validated")]
        assert len(validated) == 2
        digests = {r.getMessage().split("kid_digest=")[-1] for r in validated}
        assert len(digests) == 2
        for record in validated:
            assert "SENTINEL_KID_84" not in record.getMessage()

    async def test_jwt_validated_fetched_at_advances_after_unknown_kid_refresh(
        self,
        caplog: pytest.LogCaptureFixture,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
    ) -> None:
        priv, good_jwk = rsa_keypair
        good_jwk = {**good_jwk, "endorsements": ["msteams"]}
        stale_jwk = {**good_jwk, "kid": "stale-kid"}
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        cache = _JwksCache()
        cache.keys_by_kid = {
            "stale-kid": _BfSigningKey(_jwt.PyJWK(stale_jwk), []),
        }
        before = 500.0
        cache.fetched_at = before
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(transport=_bf_jwks_transport(good_jwk)) as client:
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=cache,
                    now=900.0,
                )
        assert cache.fetched_at > before
        validated = [r for r in caplog.records if r.getMessage().startswith("jwt_validated")]
        assert len(validated) == 1
        assert f"jwks_fetched_at={cache.fetched_at:.3f}" in validated[0].getMessage()

    async def test_jwt_validated_fetched_at_stable_on_cache_hit(
        self,
        caplog: pytest.LogCaptureFixture,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
    ) -> None:
        priv, jwk = rsa_keypair
        jwk = {**jwk, "endorsements": ["msteams"]}
        token = _make_token(priv, aud="bot-app-id", iss=BF_ISSUER)
        cache = _JwksCache()
        cache.keys_by_kid = {
            jwk["kid"]: _BfSigningKey(_jwt.PyJWK(jwk), ["msteams"]),
        }
        cache.fetched_at = 2222.0
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
                for _ in range(2):
                    await validate_inbound_jwt_bf(
                        token=token,
                        expected_app_id="bot-app-id",
                        expected_service_url=BF_TEST_SERVICE_URL,
                        channel_id="msteams",
                        client=client,
                        cache=cache,
                        now=3000.0,
                    )
        validated = [r for r in caplog.records if r.getMessage().startswith("jwt_validated")]
        assert len(validated) == 2
        assert validated[0].getMessage() == validated[1].getMessage()
        assert cache.fetched_at == 2222.0

    async def test_jwt_validated_absent_on_rejection(
        self,
        caplog: pytest.LogCaptureFixture,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
    ) -> None:
        priv, jwk = rsa_keypair
        jwk = {**jwk, "endorsements": ["msteams"]}
        token = _make_token(
            priv,
            aud="other-app",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
                with pytest.raises(JwtValidationError, match="BF signature/aud/iss"):
                    await validate_inbound_jwt_bf(
                        token=token,
                        expected_app_id="bot-app-id",
                        expected_service_url=BF_TEST_SERVICE_URL,
                        channel_id="msteams",
                        client=client,
                        cache=_JwksCache(),
                    )
        assert not any(r.getMessage().startswith("jwt_validated") for r in caplog.records)

    async def test_jwt_validated_omitted_when_debug_disabled(
        self,
        caplog: pytest.LogCaptureFixture,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
    ) -> None:
        priv, jwk = rsa_keypair
        jwk = {**jwk, "endorsements": ["msteams"]}
        token = _make_token(priv, aud="bot-app-id", iss=BF_ISSUER)
        with caplog.at_level(logging.WARNING):
            async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
                claims = await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=_JwksCache(),
                )
        assert claims["aud"] == "bot-app-id"
        assert not any("jwt_validated" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        ("key_fields", "channel_id"),
        [
            pytest.param({"endorsements": ["directline"]}, "msteams", id="other-channel"),
            pytest.param({}, "msteams", id="missing-endorsements"),
            pytest.param({"endorsements": []}, "msteams", id="empty-endorsements"),
            pytest.param({"endorsements": "msteams"}, "msteams", id="non-list-endorsements"),
            pytest.param({"endorsements": ["msteams", ""]}, " \t", id="blank-channel"),
            pytest.param({"endorsements": ["msteams"]}, None, id="missing-channel"),
        ],
    )
    async def test_missing_channel_endorsement_rejected(
        self,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
        key_fields: dict[str, Any],
        channel_id: str | None,
    ) -> None:
        priv, jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id", iss=BF_ISSUER)
        transport = _bf_jwks_transport({**jwk, **key_fields})
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(JwtValidationError, match="signing key not endorsed for channel"):
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id=channel_id,
                    client=client,
                    cache=_JwksCache(),
                )

    @pytest.mark.parametrize(
        ("endorsement", "outcome"),
        [
            ("msteams", nullcontext()),
            ("directline", pytest.raises(JwtValidationError, match="not endorsed for channel")),
        ],
    )
    async def test_last_known_good_keys_keep_endorsements(
        self,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
        endorsement: str,
        outcome: Any,
    ) -> None:
        priv, jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id", iss=BF_ISSUER)
        cache = _JwksCache()
        now = 1000.0
        transport = _bf_jwks_transport({**jwk, "endorsements": [endorsement]})
        async with httpx.AsyncClient(transport=transport) as client:
            await _ensure_bf_jwks_loaded(client, cache, now=now)

        unavailable = httpx.MockTransport(lambda _: httpx.Response(503))
        async with httpx.AsyncClient(transport=unavailable) as client:
            with outcome:
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=cache,
                    now=now + cache.ttl_seconds + 1,
                )
        assert cache.failure_count == 1
        assert cache.fetched_at == now

    async def test_wrong_audience_rejected(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, jwk = bf_rsa_keypair
        token = _make_token(
            priv,
            aud="other-app",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError, match="BF signature/aud/iss"):
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_wrong_issuer_rejected(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        """A token issued by an AAD tenant (Path A shape) must NOT
        pass the BF validator — even if the signature happens to be
        verifiable. The dispatcher in adapter.py routes by issuer so
        this branch shouldn't normally fire, but the validator must
        still defence-in-depth check."""
        priv, jwk = bf_rsa_keypair
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=TEST_AAD_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError, match="BF signature/aud/iss"):
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_missing_service_url_claim_accepted(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        """Microsoft's BF docs say the token MUST carry a serviceUrl
        claim, but real Connector→Bot tokens issued for Direct Line +
        Test in Web Chat against a SingleTenant Bot Service
        registration don't include it (Phase 2 walk 2026-05-15, #34).
        The validator accepts tokens missing the claim — issuer pin
        (api.botframework.com) + signing-key check already prove
        Microsoft signed it. If Microsoft tightens the protocol
        later, ``test_mismatched_service_url_rejected`` still pins
        the defence-in-depth path."""
        priv, jwk = bf_rsa_keypair
        token = _make_token(priv, aud="bot-app-id", iss=BF_ISSUER)  # no serviceUrl extra
        async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
            claims = await validate_inbound_jwt_bf(
                token=token,
                expected_app_id="bot-app-id",
                expected_service_url=BF_TEST_SERVICE_URL,
                channel_id="msteams",
                client=client,
                cache=_JwksCache(),
            )
        assert claims["aud"] == "bot-app-id"
        assert claims["iss"] == BF_ISSUER
        assert "serviceUrl" not in claims

    async def test_mismatched_service_url_rejected(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        """When the serviceUrl claim IS present but doesn't match the
        activity's serviceUrl, that's a replay against a different
        bot — 403 (defence-in-depth even though real BF tokens
        observed 2026-05-15 don't carry the claim)."""
        priv, jwk = bf_rsa_keypair
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=BF_ISSUER,
            extra={"serviceUrl": "https://attacker.example/"},
        )
        async with httpx.AsyncClient(transport=_bf_jwks_transport(jwk)) as client:
            with pytest.raises(JwtValidationError, match="does not match"):
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_unknown_kid_rejected(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, good_jwk = bf_rsa_keypair
        bad_jwk = {**good_jwk, "kid": "different-kid"}
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        async with httpx.AsyncClient(transport=_bf_jwks_transport(bad_jwk)) as client:
            with pytest.raises(JwtValidationError, match="not in BF JWKS"):
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=_JwksCache(),
                )

    async def test_unknown_kid_triggers_refresh_from_warm_cache(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, good_jwk = bf_rsa_keypair
        stale_jwk = {**good_jwk, "kid": "stale-kid"}
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        cache = _JwksCache()
        async with httpx.AsyncClient(transport=_bf_jwks_transport(stale_jwk)) as stale_client:
            await _ensure_bf_jwks_loaded(stale_client, cache)
        async with httpx.AsyncClient(transport=_bf_jwks_transport(good_jwk)) as client:
            claims = await validate_inbound_jwt_bf(
                token=token,
                expected_app_id="bot-app-id",
                expected_service_url=BF_TEST_SERVICE_URL,
                channel_id="msteams",
                client=client,
                cache=cache,
            )
        assert claims["aud"] == "bot-app-id"

    async def test_jwks_cache_hits_on_second_call(
        self, bf_rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, jwk = bf_rsa_keypair
        token = _make_token(
            priv,
            aud="bot-app-id",
            iss=BF_ISSUER,
            extra={"serviceUrl": BF_TEST_SERVICE_URL},
        )
        request_count = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            request_count["n"] += 1
            if str(request.url) == BF_OPENID_CONFIG_URL:
                return httpx.Response(
                    200,
                    json={
                        "issuer": BF_ISSUER,
                        "jwks_uri": "https://login.botframework.com/v1/.well-known/keys",
                        "id_token_signing_alg_values_supported": ["RS256"],
                    },
                )
            return httpx.Response(200, json={"keys": [jwk]})

        cache = _JwksCache()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(3):
                await validate_inbound_jwt_bf(
                    token=token,
                    expected_app_id="bot-app-id",
                    expected_service_url=BF_TEST_SERVICE_URL,
                    channel_id="msteams",
                    client=client,
                    cache=cache,
                )
        # First call hits discovery + keys (2 requests). Subsequent calls hit the cache.
        assert request_count["n"] == 2


class TestPeekUnverifiedIss:
    """The dispatcher peeks the JWT's ``iss`` claim without verifying
    the signature to pick between Path A and Path B validators. Peek
    is a routing hint — the actual validator does the real signature
    check, so peek must be tolerant of malformed input (return None;
    caller defaults to A365 path)."""

    def test_returns_bf_issuer(self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]) -> None:
        priv, _jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id", iss=BF_ISSUER)
        assert peek_unverified_iss(token) == BF_ISSUER

    def test_returns_aad_issuer(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, _jwk = rsa_keypair
        token = _make_token(priv, aud="bot-app-id")  # defaults to TEST_AAD_ISSUER
        assert peek_unverified_iss(token) == TEST_AAD_ISSUER

    def test_returns_none_on_garbage(self) -> None:
        # Not a JWT at all — caller falls through to A365 path (which
        # will reject the token in its own real validation step).
        assert peek_unverified_iss("not-a-token") is None
        assert peek_unverified_iss("") is None


# ---------------------------------------------------------------------------
# Outbound auth — three-stage agentic-user-FIC chain (slice 19e)
# ---------------------------------------------------------------------------


def _agentic_token_handler(
    *,
    capture: list[dict[str, Any]] | None = None,
    allowed_user_id: str | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Build an httpx mock handler that fakes all three stages of the
    A365 agentic chain. Each request appends a small dict to
    ``capture`` documenting (url, scope, grant_type) so tests can
    assert the right things were posted in the right order.
    """
    if capture is None:
        capture = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = req.content.decode()
        params: dict[str, str] = {}
        for kv in body.split("&"):
            k, _, v = kv.partition("=")
            params[k] = urllib.parse.unquote_plus(v)
        capture.append(
            {
                "url": str(req.url),
                "grant_type": params.get("grant_type"),
                "client_id": params.get("client_id"),
                "scope": params.get("scope"),
                "fmi_path": params.get("fmi_path"),
                "user_id": params.get("user_id"),
            }
        )
        # Each stage returns its own opaque "token". The next stage
        # echoes it back as `client_assertion` / `user_federated_identity_credential`,
        # so we can't tell the three apart from the response alone —
        # the order of arrival is what tests assert on.
        if params.get("fmi_path") and params.get("grant_type") == "client_credentials":
            return httpx.Response(200, json={"access_token": "T1", "expires_in": 3600})
        if params.get("grant_type") == "client_credentials" and params.get("client_assertion"):
            return httpx.Response(200, json={"access_token": "T2", "expires_in": 3600})
        if params.get("grant_type") == "user_fic":
            if allowed_user_id is not None and params.get("user_id") != allowed_user_id:
                return httpx.Response(
                    401,
                    json={"error": "unauthorized_client", "error_description": "denied"},
                )
            return httpx.Response(200, json={"access_token": "FINAL", "expires_in": 3600})
        return httpx.Response(400, json={"error": "test_unhandled_token_request"})

    return handler


class TestAgenticIdsFromActivity:
    def test_extracts_all_three(self) -> None:
        tenant, instance, user = _agentic_ids_from_activity(_inbound_message_activity())
        assert tenant == "tenant-1"
        assert instance == "blueprint-app-id"
        assert user == "agentic-user-1"

    def test_falls_back_to_conversation_tenant(self) -> None:
        a = _inbound_message_activity()
        a["recipient"].pop("tenantId")
        # conversation.tenantId is the secondary source.
        tenant, _, _ = _agentic_ids_from_activity(a)
        assert tenant == "tenant-1"

    def test_missing_fields_raise(self) -> None:
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        with pytest.raises(RuntimeError, match="agentic identifiers"):
            _agentic_ids_from_activity(a)


class TestAcquireOutboundToken:
    async def test_three_stage_chain_runs_in_order(self) -> None:
        """First call exercises all three stages in order: T1 (FMI) →
        T2 (instance assertion) → final (user_fic)."""
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            tok = await acquire_outbound_token(
                client=client,
                cfg=_cfg(),
                activity=_inbound_message_activity(),
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
            )
        assert tok == "FINAL"
        # Three POSTs in the right order, each at the tenant token endpoint.
        assert [c["grant_type"] for c in capture] == [
            "client_credentials",  # T1: blueprint impersonates instance via fmi_path
            "client_credentials",  # T2: instance asserts itself via client_assertion
            "user_fic",  # Final: user-context token at messaging scope
        ]
        # First request is FMI step — fmi_path present.
        assert capture[0]["fmi_path"] == "blueprint-app-id"
        assert capture[0]["scope"] == FMI_TOKEN_SCOPE
        # Final request carries the agentic_user_id.
        assert capture[2]["user_id"] == "agentic-user-1"
        assert capture[2]["scope"] == APX_PRODUCTION_SCOPE
        # All three POSTs hit the tenant-specific endpoint, not the BF one.
        for c in capture:
            assert c["url"] == TENANT_TOKEN_URL_TEMPLATE.format(tenant_id="tenant-1")

    async def test_caches_final_token_per_user(self) -> None:
        """Same user, two calls — only one round of three POSTs."""
        capture: list[dict[str, Any]] = []
        fmi = _FmiCache()
        user = _UserTokenCache()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            await acquire_outbound_token(
                client=client,
                cfg=_cfg(),
                activity=_inbound_message_activity(),
                fmi_cache=fmi,
                user_cache=user,
            )
            await acquire_outbound_token(
                client=client,
                cfg=_cfg(),
                activity=_inbound_message_activity(),
                fmi_cache=fmi,
                user_cache=user,
            )
        assert len(capture) == 3  # not 6

    async def test_distinct_users_share_t1_t2_but_mint_separate_finals(self) -> None:
        """Two activities → same tenant + agent → shared FMI; per-user
        final tokens. Should result in 3 + 1 POSTs (not 6, not 4)."""
        capture: list[dict[str, Any]] = []
        fmi = _FmiCache()
        user = _UserTokenCache()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            await acquire_outbound_token(
                client=client,
                cfg=_cfg(),
                activity=_inbound_message_activity(agentic_user_id="user-A"),
                fmi_cache=fmi,
                user_cache=user,
            )
            await acquire_outbound_token(
                client=client,
                cfg=_cfg(),
                activity=_inbound_message_activity(agentic_user_id="user-B"),
                fmi_cache=fmi,
                user_cache=user,
            )
        # 3 stages for user-A, just the final stage for user-B.
        assert len(capture) == 4
        assert capture[3]["grant_type"] == "user_fic"
        assert capture[3]["user_id"] == "user-B"

    async def test_individual_stages(self) -> None:
        """Smoke: each stage helper drives a single POST with the right body."""
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            t1, _ = await acquire_t1_token(
                client=client,
                tenant_id="t",
                blueprint_client_id="bp",
                blueprint_client_secret="sek",
                agent_app_instance_id="agent-1",
            )
            t2, _ = await acquire_t2_token(
                client=client, tenant_id="t", agent_app_instance_id="agent-1", t1=t1
            )
            final, _ = await acquire_user_fic_token(
                client=client,
                tenant_id="t",
                agent_app_instance_id="agent-1",
                t1=t1,
                t2=t2,
                agentic_user_id="user-1",
                scope=APX_PRODUCTION_SCOPE,
            )
        assert (t1, t2, final) == ("T1", "T2", "FINAL")
        assert len(capture) == 3

    async def test_h1_rejects_foreign_agent_app_id(self) -> None:
        # H1 (#100) — recipient.agenticAppId is an unauthenticated body field.
        # With an empty A365_AGENT_IDENTITY_IDS allowlist, a value other than
        # the configured blueprint is refused BEFORE any FMI mint. The body
        # must not name the identity we mint under.
        a = _inbound_message_activity()
        a["recipient"]["agenticAppId"] = "some-other-tenant-app"
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            with pytest.raises(RuntimeError, match="not an allowlisted agent identity"):
                await acquire_outbound_token(
                    client=client,
                    cfg=_cfg(),
                    activity=a,
                    fmi_cache=_FmiCache(),
                    user_cache=_UserTokenCache(),
                )
        # Refused before any token POST — no partial mint.
        assert capture == []

    async def test_allowlisted_instance_mints_under_that_identity(self) -> None:
        # Teams Create-instance agents: agenticAppId is the instance
        # agentIdentity, agenticAppBlueprintId is the configured blueprint.
        # T1 still authenticates as the blueprint and sets fmi_path to the
        # allowlisted instance. T2 and user_fic use that instance as client_id.
        a = _inbound_message_activity()
        a["recipient"]["agenticAppId"] = "INSTANCE-APP-ID"
        a["recipient"]["agenticAppBlueprintId"] = "Blueprint-App-Id"
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            token = await acquire_outbound_token(
                client=client,
                cfg=_cfg(agent_identity_ids=("instance-app-id",)),
                activity=a,
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
            )
        assert token == "FINAL"
        assert [c["grant_type"] for c in capture] == [
            "client_credentials",
            "client_credentials",
            "user_fic",
        ]
        assert capture[0]["client_id"] == "blueprint-app-id"
        assert capture[0]["fmi_path"] == "INSTANCE-APP-ID"
        assert capture[1]["client_id"] == "INSTANCE-APP-ID"
        assert capture[2]["client_id"] == "INSTANCE-APP-ID"
        assert capture[2]["user_id"] == "agentic-user-1"

    async def test_matching_body_blueprint_does_not_authorize_unlisted_instance(
        self,
    ) -> None:
        # The body blueprint id is a check, not a credential. A matching
        # agenticAppBlueprintId must not admit an instance that is absent
        # from the operator allowlist.
        a = _inbound_message_activity()
        a["recipient"]["agenticAppId"] = "unlisted-instance"
        a["recipient"]["agenticAppBlueprintId"] = "blueprint-app-id"
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            with pytest.raises(RuntimeError, match="not an allowlisted agent identity"):
                await acquire_outbound_token(
                    client=client,
                    cfg=_cfg(agent_identity_ids=("some-other-instance",)),
                    activity=a,
                    fmi_cache=_FmiCache(),
                    user_cache=_UserTokenCache(),
                )
        assert capture == []

    async def test_allowlisted_instance_with_foreign_blueprint_refused(self) -> None:
        a = _inbound_message_activity()
        a["recipient"]["agenticAppId"] = "instance-app-id"
        a["recipient"]["agenticAppBlueprintId"] = "other-blueprint"
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            with pytest.raises(RuntimeError, match="agenticAppBlueprintId does not match"):
                await acquire_outbound_token(
                    client=client,
                    cfg=_cfg(agent_identity_ids=("instance-app-id",)),
                    activity=a,
                    fmi_cache=_FmiCache(),
                    user_cache=_UserTokenCache(),
                )
        assert capture == []

    async def test_h1_rejects_foreign_tenant(self) -> None:
        # H1/tenant (#100, #106 review) — tenant_id is a body field
        # (recipient.tenantId / conversation.tenantId); a value != the configured
        # tenant must be refused before minting against a foreign token endpoint.
        a = _inbound_message_activity()
        a["recipient"]["tenantId"] = "other-tenant"
        a["conversation"]["tenantId"] = "other-tenant"
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            with pytest.raises(RuntimeError, match="does not match the configured tenant"):
                await acquire_outbound_token(
                    client=client,
                    cfg=_cfg(),
                    activity=a,
                    fmi_cache=_FmiCache(),
                    user_cache=_UserTokenCache(),
                )
        assert capture == []

    async def test_m1_user_cache_key_is_full_identity_tuple(self) -> None:
        # M1 (#100) — the per-user cache key is (tenant, agent_app_instance, user,
        # scope), matching _FmiCache, so a (user, scope)-only collision cannot hand
        # one caller a bearer minted under another agent identity.
        user = _UserTokenCache()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler())
        ) as client:
            await acquire_outbound_token(
                client=client,
                cfg=_cfg(),
                activity=_inbound_message_activity(agentic_user_id="user-A"),
                fmi_cache=_FmiCache(),
                user_cache=user,
            )
        (key,) = user.by_key
        assert key == ("tenant-1", "blueprint-app-id", "user-A", APX_PRODUCTION_SCOPE)

    async def test_107_mint_maps_body_user_to_user_fic_request(self) -> None:
        # Client-side characterization only: no documented validated claim maps
        # to agenticUserId, so the mint sends the body value to Entra as user_id.
        # The live positive/negative authorization proof remains in #107/#123.
        a = _inbound_message_activity(agentic_user_id="body-supplied-user-x")
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            token = await acquire_outbound_token(
                client=client,
                cfg=_cfg(),
                activity=a,
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
            )
        user_fic = [c for c in capture if c["grant_type"] == "user_fic"]
        assert len(user_fic) == 1
        assert user_fic[0]["user_id"] == "body-supplied-user-x"
        assert all(c["user_id"] is None for c in capture if c not in user_fic)
        assert token == "FINAL"

    async def test_107_user_fic_rejection_propagates_fail_closed(self) -> None:
        # This mock does not prove Entra's policy; it verifies the local half of
        # the boundary: a denied user_fic exchange never yields a bearer token.
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                _agentic_token_handler(capture=capture, allowed_user_id="configured-agentic-user")
            )
        ) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await acquire_outbound_token(
                    client=client,
                    cfg=_cfg(),
                    activity=_inbound_message_activity(agentic_user_id="unauthorized-agentic-user"),
                    fmi_cache=_FmiCache(),
                    user_cache=_UserTokenCache(),
                )
        user_fic = [c for c in capture if c["grant_type"] == "user_fic"]
        assert len(user_fic) == 1
        assert user_fic[0]["user_id"] == "unauthorized-agentic-user"


# ---------------------------------------------------------------------------
# #33 — Path B outbound: BF S2S client_credentials + dispatcher
# ---------------------------------------------------------------------------


def _bf_s2s_token_handler(
    *,
    capture: list[dict[str, Any]] | None = None,
    access_token: str = "BF-S2S",
    expires_in: int = 3600,
) -> Callable[[httpx.Request], httpx.Response]:
    """Mock the BF S2S ``client_credentials`` POST. Captures the
    posted form fields so tests can assert audience / grant / scope
    are correct. Anything that's NOT a ``client_credentials`` with
    the BF scope returns 400 so we surface unexpected callers."""
    if capture is None:
        capture = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = req.content.decode()
        params: dict[str, str] = {}
        for kv in body.split("&"):
            k, _, v = kv.partition("=")
            params[k] = urllib.parse.unquote_plus(v)
        capture.append(
            {
                "url": str(req.url),
                "grant_type": params.get("grant_type"),
                "scope": params.get("scope"),
                "client_id": params.get("client_id"),
                "client_secret": params.get("client_secret"),
            }
        )
        if params.get("grant_type") == "client_credentials" and params.get("scope") == BF_S2S_SCOPE:
            return httpx.Response(
                200, json={"access_token": access_token, "expires_in": expires_in}
            )
        return httpx.Response(400, json={"error": "test_unhandled_token_request"})

    return handler


class TestAcquireBfS2sToken:
    """Path B outbound (#33): simple ``client_credentials`` against the
    tenant token endpoint with BF audience scope."""

    async def test_mints_token_with_bf_scope(self) -> None:
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            tok = await acquire_bf_s2s_token(
                client=client,
                tenant_id="tenant-1",
                blueprint_client_id="blueprint-app-id",
                blueprint_client_secret="sek",
                bf_cache=_BfTokenCache(),
            )
        assert tok == "BF-S2S"
        assert len(capture) == 1
        req = capture[0]
        assert req["grant_type"] == "client_credentials"
        assert req["scope"] == BF_S2S_SCOPE
        assert req["client_id"] == "blueprint-app-id"
        assert req["client_secret"] == "sek"
        # POSTs against the tenant-scoped endpoint (SingleTenant bot).
        assert req["url"] == TENANT_TOKEN_URL_TEMPLATE.format(tenant_id="tenant-1")

    async def test_token_cache_fill_cold_fill_record(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        tenant = "SENTINEL_TENANT_84"
        capture: list[dict[str, Any]] = []
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
            ) as client:
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id=tenant,
                    blueprint_client_id="SENTINEL_CLIENT_84",
                    blueprint_client_secret="sek",
                    bf_cache=_BfTokenCache(),
                    now=1000.0,
                )
        fills = [r for r in caplog.records if r.getMessage().startswith("token_cache_fill")]
        assert len(fills) == 1
        _assert_soak_diagnostic_record(
            fills[0],
            expected=_token_cache_fill_line(
                tenant_id=tenant,
                scope=BF_S2S_SCOPE,
                previous_expiry=None,
                eligibility_at=1000.0,
                replacement_expiry=4600.0,
            ),
        )

    async def test_token_cache_fill_debug_matches_info_behavior(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        tenant = "SENTINEL_TENANT_84"
        scenarios = (
            (1000.0, 3600, None, 4600.0),
            (2000.0, 3600, 2100.0, 5600.0),
        )
        for eligibility_at, expires_in, prev, replacement in scenarios:
            cache_debug = _BfTokenCache()
            cache_info = _BfTokenCache()
            if prev is not None:
                cache_debug.by_key[(tenant, BF_S2S_SCOPE)] = ("cached", prev)
                cache_info.by_key[(tenant, BF_S2S_SCOPE)] = ("cached", prev)
            cap_dbg: list[dict[str, Any]] = []
            cap_inf: list[dict[str, Any]] = []
            with caplog.at_level(logging.DEBUG):
                caplog.clear()
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        _bf_s2s_token_handler(capture=cap_dbg, expires_in=expires_in)
                    )
                ) as client:
                    tok_debug = await acquire_bf_s2s_token(
                        client=client,
                        tenant_id=tenant,
                        blueprint_client_id="SENTINEL_CLIENT_84",
                        blueprint_client_secret="sek",
                        bf_cache=cache_debug,
                        now=eligibility_at,
                    )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _bf_s2s_token_handler(capture=cap_inf, expires_in=expires_in)
                )
            ) as client:
                tok_info = await acquire_bf_s2s_token(
                    client=client,
                    tenant_id=tenant,
                    blueprint_client_id="SENTINEL_CLIENT_84",
                    blueprint_client_secret="sek",
                    bf_cache=cache_info,
                    now=eligibility_at,
                )
            assert tok_debug == tok_info == "BF-S2S"
            assert len(cap_dbg) == len(cap_inf) == 1
            assert cache_debug.by_key == cache_info.by_key
            fills = [r for r in caplog.records if r.getMessage().startswith("token_cache_fill")]
            assert len(fills) == 1
            _assert_soak_diagnostic_record(
                fills[0],
                expected=_token_cache_fill_line(
                    tenant_id=tenant,
                    scope=BF_S2S_SCOPE,
                    previous_expiry=prev,
                    eligibility_at=eligibility_at,
                    replacement_expiry=replacement,
                ),
            )

    async def test_token_cache_fill_omitted_on_cache_hit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        capture: list[dict[str, Any]] = []
        cache = _BfTokenCache()
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
            ) as client:
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id="tenant-1",
                    blueprint_client_id="blueprint-app-id",
                    blueprint_client_secret="sek",
                    bf_cache=cache,
                    now=1000.0,
                )
                caplog.clear()
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id="tenant-1",
                    blueprint_client_id="blueprint-app-id",
                    blueprint_client_secret="sek",
                    bf_cache=cache,
                    now=1001.0,
                )
        assert not any("token_cache_fill" in r.getMessage() for r in caplog.records)

    async def test_token_cache_fill_omitted_when_debug_disabled(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        capture: list[dict[str, Any]] = []
        with caplog.at_level(logging.INFO):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
            ) as client:
                tok = await acquire_bf_s2s_token(
                    client=client,
                    tenant_id="tenant-1",
                    blueprint_client_id="blueprint-app-id",
                    blueprint_client_secret="sek",
                    bf_cache=_BfTokenCache(),
                )
        assert tok == "BF-S2S"
        assert not any("token_cache_fill" in r.getMessage() for r in caplog.records)

    async def test_caches_token_per_tenant_and_scope(self) -> None:
        """One POST then one cache hit — second call doesn't re-mint."""
        capture: list[dict[str, Any]] = []
        cache = _BfTokenCache()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            for _ in range(3):
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id="tenant-1",
                    blueprint_client_id="blueprint-app-id",
                    blueprint_client_secret="sek",
                    bf_cache=cache,
                )
        assert len(capture) == 1

    async def test_refreshes_when_within_skew_of_expiry(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """If the cached entry is within ``TOKEN_REFRESH_SKEW_SECONDS``
        of expiry, we re-mint rather than serve a stale token."""
        from hermes_a365.activity_bridge import TOKEN_REFRESH_SKEW_SECONDS

        tenant = "SENTINEL_TENANT_84"
        capture: list[dict[str, Any]] = []
        cache = _BfTokenCache()
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture, expires_in=1))
            ) as client:
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id=tenant,
                    blueprint_client_id="SENTINEL_CLIENT_84",
                    blueprint_client_secret="sek",
                    bf_cache=cache,
                    now=0.0,
                )
                caplog.clear()
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id=tenant,
                    blueprint_client_id="SENTINEL_CLIENT_84",
                    blueprint_client_secret="sek",
                    bf_cache=cache,
                    now=0.0,
                )
        assert len(capture) == 2
        fills = [r for r in caplog.records if r.getMessage().startswith("token_cache_fill")]
        assert len(fills) == 1
        _assert_soak_diagnostic_record(
            fills[0],
            expected=_token_cache_fill_line(
                tenant_id=tenant,
                scope=BF_S2S_SCOPE,
                previous_expiry=1.0,
                eligibility_at=0.0,
                replacement_expiry=1.0,
            ),
        )
        _ = TOKEN_REFRESH_SKEW_SECONDS  # silence unused-import lint

    async def test_aadsts82001_re_raises_with_operator_hint(self) -> None:
        """When Microsoft returns AADSTS82001 (the agentic-app policy
        denial), we re-raise with a clear pointer to the separate-identity
        follow-up rather than passing through the bare 400."""

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "error": "unauthorized_client",
                    "error_description": (
                        "AADSTS82001: Agentic application 'app-id' is "
                        "not permitted to request app-only tokens for "
                        "resource '8d2d3342-cf29-4959-9577-0e0eafbd16bc'."
                    ),
                    "error_codes": [82001],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(TokenAcquisitionError) as exc_info:
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id="tenant-1",
                    blueprint_client_id="blueprint-app-id",
                    blueprint_client_secret="sek",
                    bf_cache=_BfTokenCache(),
                )
        msg = str(exc_info.value)
        assert "Agentic application" in msg
        # #36: error references the env vars operators set to fix it.
        assert "A365_BF_APP_ID" in msg
        assert "A365_BF_CLIENT_SECRET" in msg
        assert "#36" in msg

    async def test_other_400_re_raises_as_http_error(self) -> None:
        """A non-82001 4xx surfaces as the regular httpx HTTPStatusError —
        we only special-case the AADSTS82001 path."""

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "invalid_request", "error_codes": [70002]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await acquire_bf_s2s_token(
                    client=client,
                    tenant_id="tenant-1",
                    blueprint_client_id="blueprint-app-id",
                    blueprint_client_secret="sek",
                    bf_cache=_BfTokenCache(),
                )

    async def test_distinct_tenants_get_separate_cache_entries(self) -> None:
        capture: list[dict[str, Any]] = []
        cache = _BfTokenCache()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            await acquire_bf_s2s_token(
                client=client,
                tenant_id="tenant-A",
                blueprint_client_id="bp",
                blueprint_client_secret="s",
                bf_cache=cache,
            )
            await acquire_bf_s2s_token(
                client=client,
                tenant_id="tenant-B",
                blueprint_client_id="bp",
                blueprint_client_secret="s",
                bf_cache=cache,
            )
        # Different tenants → different cache keys → both minted.
        assert len(capture) == 2


class TestInboundPathTag:
    """The dispatcher's path classifier (#33). Pure function over the
    inbound activity shape."""

    def test_path_a_when_agentic_ids_present(self) -> None:
        assert _inbound_path_tag(_inbound_message_activity()) == "A"

    def test_path_a_when_tenant_falls_back_to_conversation(self) -> None:
        a = _inbound_message_activity()
        a["recipient"].pop("tenantId")
        # conversation.tenantId still set
        assert _inbound_path_tag(a) == "A"

    def test_path_b_when_no_agentic_but_bf_service_url(self) -> None:
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["serviceUrl"] = "https://smba.trafficmanager.net/teams/"
        assert _inbound_path_tag(a) == "B"

    def test_path_b_via_botframework_com_suffix(self) -> None:
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["serviceUrl"] = "https://directline.botframework.com/"
        assert _inbound_path_tag(a) == "B"

    def test_unknown_when_no_agentic_and_non_bf_service_url(self) -> None:
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["serviceUrl"] = "https://attacker.example/"
        assert _inbound_path_tag(a) == "unknown"

    def test_unknown_when_only_agentic_app_id_present(self) -> None:
        """One of the two agentic fields isn't enough — defence in
        depth against partial/forged shapes."""
        a = _inbound_message_activity()
        a["recipient"].pop("agenticUserId")
        a["serviceUrl"] = "https://attacker.example/"
        assert _inbound_path_tag(a) == "unknown"

    def test_unknown_when_no_service_url(self) -> None:
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["serviceUrl"] = ""
        assert _inbound_path_tag(a) == "unknown"


class TestAcquireReplyTokenDispatcher:
    """The single dispatch site for outbound token mints (#33).
    Routes Path A → user-FIC chain, Path B → BF S2S, raises on
    unknown."""

    async def test_path_a_routes_to_user_fic_chain(self) -> None:
        capture: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_agentic_token_handler(capture=capture))
        ) as client:
            token, path = await acquire_reply_token(
                client=client,
                cfg=_cfg(),
                activity=_inbound_message_activity(),
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
                bf_cache=_BfTokenCache(),
                validated_path=None,
            )
        assert (token, path) == ("FINAL", "A")
        # Three POSTs (T1, T2, user_fic) — the full Path A chain.
        assert [c["grant_type"] for c in capture] == [
            "client_credentials",
            "client_credentials",
            "user_fic",
        ]

    async def test_l4_validated_path_b_overrides_body_agentic_ids(self) -> None:
        # L4 (#100) — a BF-validated (Path B) inbound carrying INJECTED agentic ids
        # must NOT mint via the Path A user-FIC chain. validated_path="B" is
        # authoritative over the body-derived tag, so no user-context bearer is
        # minted from a body the JWT never bound.
        capture: list[dict[str, Any]] = []
        # Body LOOKS like Path A (agentic ids present) — but the JWT validated B.
        a = _inbound_message_activity()
        a["serviceUrl"] = "https://smba.trafficmanager.net/emea/"
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            token, path = await acquire_reply_token(
                client=client,
                cfg=_cfg(),
                activity=a,
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
                bf_cache=_BfTokenCache(),
                validated_path="B",
            )
        assert (token, path) == ("BF-S2S", "B")
        # Single BF S2S client_credentials POST — NOT the Path A user-FIC chain.
        assert len(capture) == 1
        assert capture[0]["grant_type"] == "client_credentials"
        assert capture[0]["scope"] == BF_S2S_SCOPE

    async def test_path_b_routes_to_bf_s2s_mint(self) -> None:
        capture: list[dict[str, Any]] = []
        # Build a Path B inbound (no agentic ids, BF serviceUrl).
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["recipient"].pop("tenantId")
        a["conversation"].pop("tenantId")
        a["serviceUrl"] = "https://smba.trafficmanager.net/emea/"
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            token, path = await acquire_reply_token(
                client=client,
                cfg=_cfg(),
                activity=a,
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
                bf_cache=_BfTokenCache(),
                validated_path=None,
            )
        assert (token, path) == ("BF-S2S", "B")
        # One POST: client_credentials with BF audience.
        assert len(capture) == 1
        assert capture[0]["grant_type"] == "client_credentials"
        assert capture[0]["scope"] == BF_S2S_SCOPE

    async def test_path_b_uses_bf_app_id_when_set(self) -> None:
        """#36: when ``cfg.bf_app_id`` and ``cfg.bf_client_secret`` are
        set, the dispatcher mints against the separate non-agentic
        identity instead of the blueprint creds (which would 401 with
        AADSTS82001 in production)."""
        capture: list[dict[str, Any]] = []
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["recipient"].pop("tenantId")
        a["conversation"].pop("tenantId")
        a["serviceUrl"] = "https://smba.trafficmanager.net/emea/"

        cfg = BridgeConfig(
            slug="inbox-helper",
            tenant_id="tenant-1",
            blueprint_client_id="blueprint-app-id",
            blueprint_client_secret="blueprint-sek",
            webhook_url="https://hook.test/responder",
            log_path=Path("/tmp/x.log"),
            pid_path=Path("/tmp/x.pid"),
            bf_app_id="bf-app-id",
            bf_client_secret="bf-sek",
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            token, path = await acquire_reply_token(
                client=client,
                cfg=cfg,
                activity=a,
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
                bf_cache=_BfTokenCache(),
                validated_path=None,
            )
        assert (token, path) == ("BF-S2S", "B")
        # Critical: the form-encoded body uses the BF (not blueprint) creds.
        assert capture[0]["client_id"] == "bf-app-id"
        assert capture[0]["client_secret"] == "bf-sek"

    async def test_path_b_falls_back_to_blueprint_when_bf_unset(self) -> None:
        """#36: when ``bf_app_id`` is empty (default — Path A-only
        operators), the dispatcher falls back to blueprint creds.
        Production would then 401 AADSTS82001 with the operator-actionable
        error pointing at #36; the test just confirms the credential
        plumbing (which creds get posted)."""
        capture: list[dict[str, Any]] = []
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["recipient"].pop("tenantId")
        a["conversation"].pop("tenantId")
        a["serviceUrl"] = "https://smba.trafficmanager.net/emea/"

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            token, path = await acquire_reply_token(
                client=client,
                cfg=_cfg(),  # bf_app_id / bf_client_secret default to ""
                activity=a,
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
                bf_cache=_BfTokenCache(),
                validated_path=None,
            )
        assert (token, path) == ("BF-S2S", "B")
        # Falls back to blueprint creds.
        assert capture[0]["client_id"] == "blueprint-app-id"
        assert capture[0]["client_secret"] == "sek"

    async def test_path_b_falls_back_when_only_one_bf_field_set(self) -> None:
        """Defence-in-depth: both ``bf_app_id`` AND ``bf_client_secret``
        must be set; a half-configured operator state falls back to
        blueprint (which fails with AADSTS82001 + the actionable error)
        rather than minting against a half-shape that would 401 with a
        confusing 'invalid_client' instead."""
        capture: list[dict[str, Any]] = []
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["recipient"].pop("tenantId")
        a["conversation"].pop("tenantId")
        a["serviceUrl"] = "https://smba.trafficmanager.net/emea/"

        cfg = BridgeConfig(
            slug="inbox-helper",
            tenant_id="tenant-1",
            blueprint_client_id="blueprint-app-id",
            blueprint_client_secret="blueprint-sek",
            webhook_url="https://hook.test/responder",
            log_path=Path("/tmp/x.log"),
            pid_path=Path("/tmp/x.pid"),
            bf_app_id="bf-app-id",
            bf_client_secret="",  # half-configured
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_bf_s2s_token_handler(capture=capture))
        ) as client:
            await acquire_reply_token(
                client=client,
                cfg=cfg,
                activity=a,
                fmi_cache=_FmiCache(),
                user_cache=_UserTokenCache(),
                bf_cache=_BfTokenCache(),
                validated_path=None,
            )
        # Half-config falls back to blueprint creds.
        assert capture[0]["client_id"] == "blueprint-app-id"
        assert capture[0]["client_secret"] == "blueprint-sek"

    async def test_unknown_path_raises(self) -> None:
        """An inbound that's neither Path A nor Path B must raise —
        no guessing at audience. The dispatcher refuses to mint
        rather than POST a bearer for the wrong resource."""
        a = _inbound_message_activity()
        a["recipient"].pop("agenticAppId")
        a["recipient"].pop("agenticUserId")
        a["serviceUrl"] = "https://attacker.example/"
        async with httpx.AsyncClient() as client:
            with pytest.raises(RuntimeError, match="cannot classify"):
                await acquire_reply_token(
                    client=client,
                    cfg=_cfg(),
                    activity=a,
                    fmi_cache=_FmiCache(),
                    user_cache=_UserTokenCache(),
                    bf_cache=_BfTokenCache(),
                    validated_path=None,
                )


# ---------------------------------------------------------------------------
# Webhook envelope + reply rendering
# ---------------------------------------------------------------------------


def _cfg(
    webhook_url: str = "https://hook.test/responder",
    *,
    agent_identity_ids: tuple[str, ...] = (),
) -> BridgeConfig:
    return BridgeConfig(
        slug="inbox-helper",
        tenant_id="tenant-1",
        blueprint_client_id="blueprint-app-id",
        blueprint_client_secret="sek",
        webhook_url=webhook_url,
        log_path=Path("/tmp/x.log"),
        pid_path=Path("/tmp/x.pid"),
        allow_all_users=True,
        agent_identity_ids=agent_identity_ids,
    )


def _inbound_message_activity(
    *, conv_id: str = "conv-1", agentic_user_id: str = "agentic-user-1"
) -> dict[str, Any]:
    """Inbound BF activity with the agentic recipient fields the bridge
    needs to mint outbound tokens (slice 19e).

    For A365 the blueprint Entra app *is* the agent identity, so
    ``agenticAppId`` here matches the blueprint client id used in
    ``_cfg``.
    """
    return {
        "type": "message",
        "id": "1234",
        "channelId": "msteams",
        "serviceUrl": "https://smba.trafficmanager.net/teams/",
        "conversation": {"id": conv_id, "tenantId": "tenant-1"},
        "from": {"id": "user-1", "name": "Sadiq"},
        "recipient": {
            "id": "bot-1",
            "name": "Inbox Helper",
            "tenantId": "tenant-1",
            "agenticAppId": "blueprint-app-id",
            "agenticUserId": agentic_user_id,
        },
        "text": "hi",
    }


class TestEnvelope:
    def test_includes_agent_metadata(self) -> None:
        env = build_webhook_envelope(_inbound_message_activity(), _cfg())
        assert env["version"] == "1"
        assert env["agent"]["slug"] == "inbox-helper"
        assert env["agent"]["blueprint_client_id"] == "blueprint-app-id"
        # Activity passed through verbatim — includes serviceUrl, channelId, etc.
        assert env["activity"]["serviceUrl"].startswith("https://smba")
        assert env["activity"]["text"] == "hi"


class TestRenderReply:
    def test_text_only_response(self) -> None:
        reply = render_reply_activity(_inbound_message_activity(), {"text": "hello back"})
        assert reply["type"] == "message"
        assert reply["text"] == "hello back"
        # from/recipient must swap per BF reply convention.
        assert reply["from"]["id"] == "bot-1"
        assert reply["recipient"]["id"] == "user-1"
        assert reply["replyToId"] == "1234"
        assert "attachments" not in reply

    def test_card_attached_with_correct_content_type(self) -> None:
        card = {"type": "AdaptiveCard", "version": "1.6", "body": []}
        reply = render_reply_activity(
            _inbound_message_activity(), {"text": "see card", "card": card}
        )
        assert reply["attachments"][0] == {
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": card,
        }

    def test_reply_carries_ai_generated_content_label(self) -> None:
        # #73(a): every outbound reply is labelled AI-generated content.
        reply = render_reply_activity(_inbound_message_activity(), {"text": "hello back"})
        assert reply["entities"] == [
            {
                "type": "https://schema.org/Message",
                "@type": "Message",
                "@context": "https://schema.org",
                "additionalType": ["AIGeneratedContent"],
            }
        ]

    def test_card_reply_carries_ai_label_alongside_attachment(self) -> None:
        card = {"type": "AdaptiveCard", "version": "1.6", "body": []}
        reply = render_reply_activity(
            _inbound_message_activity(), {"text": "see card", "card": card}
        )
        # Entity and attachment coexist on the same activity.
        assert "attachments" in reply
        assert reply["entities"][0]["additionalType"] == ["AIGeneratedContent"]

    # ── #73(b) citations ──────────────────────────────────────────────────

    def test_no_citations_leaves_bare_ai_entity(self) -> None:
        reply = render_reply_activity(_inbound_message_activity(), {"text": "hi"})
        assert "citation" not in reply["entities"][0]

    def test_citations_render_on_message_entity(self) -> None:
        reply = render_reply_activity(
            _inbound_message_activity(),
            {
                "text": "See [1] and [2].",
                "citations": [
                    {"title": "Doc A", "url": "https://a", "abstract": "aa"},
                    {"name": "Doc B", "keywords": ["k1", "k2"]},
                ],
            },
        )
        cits = reply["entities"][0]["citation"]
        assert [c["position"] for c in cits] == [1, 2]
        assert cits[0]["@type"] == "Claim"
        assert cits[0]["appearance"] == {
            "@type": "DigitalDocument",
            "name": "Doc A",
            "url": "https://a",
            "abstract": "aa",
        }
        assert cits[1]["appearance"]["name"] == "Doc B"
        assert cits[1]["appearance"]["keywords"] == ["k1", "k2"]

    def test_citations_capped_at_20_and_skip_non_dict(self) -> None:
        entity = build_ai_message_entity(
            [{"title": f"S{i}"} for i in range(25)] + ["bad"]  # type: ignore[list-item]
        )
        assert len(entity["citation"]) == 20
        assert entity["additionalType"] == ["AIGeneratedContent"]

    # ── #73(c) feedback loop ──────────────────────────────────────────────

    def test_feedback_opt_in_adds_channel_data(self) -> None:
        reply = render_reply_activity(_inbound_message_activity(), {"text": "hi", "feedback": True})
        assert reply["channelData"] == {"feedbackLoop": {"type": "default"}}

    def test_feedback_absent_by_default(self) -> None:
        reply = render_reply_activity(_inbound_message_activity(), {"text": "hi"})
        assert "channelData" not in reply

    def test_error_card_shape(self) -> None:
        card = render_error_card("oops")
        assert card["type"] == "AdaptiveCard"
        assert card["version"] == "1.6"
        # Error message included verbatim.
        assert any("oops" in (b.get("text") or "") for b in card["body"])


# ---------------------------------------------------------------------------
# load_bridge_config
# ---------------------------------------------------------------------------


class TestSenderAllowlistPathBWarning:
    @pytest.mark.parametrize(
        ("users", "allow_all", "expected_prefix"),
        [
            (("one@example.test", "two@example.test"), False, "contains only UPN/email entries"),
            (
                ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "one@example.test", "two@example.test"),
                False,
                "contains 2 UPN/email entries",
            ),
            (("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",), False, None),
            ((), False, None),
            ((), True, None),
            (("one@example.test",), True, None),
        ],
        ids=["all-upn", "mixed", "oid-only", "empty", "allow-all", "allow-all-with-upn"],
    )
    def test_classification(
        self, users: tuple[str, ...], allow_all: bool, expected_prefix: str | None
    ) -> None:
        from hermes_a365.activity_bridge import SenderAllowlist, sender_allowlist_path_b_warning

        policy = SenderAllowlist(users, allow_all, configured=True)
        warning = sender_allowlist_path_b_warning(policy)
        if expected_prefix is None:
            assert warning is None
        else:
            assert warning is not None
            assert expected_prefix in warning
            assert (
                "are resolved through Microsoft Graph with User.Read.All (application)"
                in warning
            )
            assert "activities carry object IDs (aadObjectId)" in warning
            assert "otherwise they match nobody on Path B" in warning
            assert "hermes-a365 allowlist resolve" in warning
            assert all(entry not in warning for entry in users)


class TestLoadBridgeConfig:
    def test_missing_secret_errors_with_actionable_hint(self, tmp_path: Path) -> None:
        """Slice 19e: secret missing usually means `a365 publish`
        clobbered the local config. Error should point at the fix."""
        _seed_agent_env(tmp_path)
        path = tmp_path / "a365.generated.config.json"
        path.write_text(
            json.dumps(
                {
                    "agentBlueprintId": "bp-id",
                    "agentBlueprintClientSecret": None,
                }
            )
        )
        path.chmod(0o600)
        with pytest.raises(BridgeConfigError, match="supplied none either"):
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )

    def test_missing_secret_without_tenant_does_not_blame_the_provider(
        self, tmp_path: Path
    ) -> None:
        # Round-6 finding: resolve_secret short-circuits on an empty tenant, so
        # with no A365_TENANT_ID the provider is never consulted — the error
        # must not claim it "supplied none", which sends the operator to
        # re-mint / keychain-store a secret over a real config problem.
        _seed_agent_env(tmp_path, A365_TENANT_ID="")
        path = tmp_path / "a365.generated.config.json"
        path.write_text(
            json.dumps({"agentBlueprintId": "bp-id", "agentBlueprintClientSecret": None})
        )
        path.chmod(0o600)
        with pytest.raises(BridgeConfigError, match="no A365_TENANT_ID was set"):
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )

    @pytest.mark.parametrize("slug", ["../../tmp/x", "/etc", "..", "a/b", "x\x00y"])
    def test_traversal_slug_refused(self, slug: str, tmp_path: Path) -> None:
        # #103/M9: refuse a traversal slug before any path join (agent_dir /
        # bridge.log / bridge.pid). No pid/log file is created anywhere.
        with pytest.raises(ValueError):
            load_bridge_config(
                slug=slug,
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=tmp_path / "a365.generated.config.json",
            )
        assert not list(tmp_path.rglob("bridge.pid"))
        assert not list(tmp_path.rglob("bridge.log"))

    def test_happy_path(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        path = tmp_path / "a365.generated.config.json"
        path.write_text(
            json.dumps(
                {
                    "agentBlueprintId": "blueprint-app-id",
                    "agentBlueprintClientSecret": "sek",
                }
            )
        )
        os.chmod(path, 0o600)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.blueprint_client_id == "blueprint-app-id"
        assert cfg.blueprint_client_secret == "sek"
        assert cfg.webhook_url == "https://hook"
        # #36 defaults — empty when not set in agent .env.
        assert cfg.bf_app_id == ""
        assert cfg.bf_client_secret == ""
        assert cfg.agent_identity_ids == ()

    def test_path_b_identity_loaded_from_agent_env(self, tmp_path: Path) -> None:
        """#36: ``A365_BF_APP_ID`` and ``A365_BF_CLIENT_SECRET`` in the
        per-agent .env populate the Path B identity fields. Empty/unset
        defaults to "" (Path A-only operators unaffected)."""
        _seed_agent_env(
            tmp_path,
            A365_BF_APP_ID="bf-app-id",
            A365_BF_CLIENT_SECRET="bf-secret",
        )
        path = tmp_path / "a365.generated.config.json"
        path.write_text(
            json.dumps(
                {
                    "agentBlueprintId": "blueprint-app-id",
                    "agentBlueprintClientSecret": "sek",
                }
            )
        )
        os.chmod(path, 0o600)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.bf_app_id == "bf-app-id"
        assert cfg.bf_client_secret == "bf-secret"
        # Blueprint creds untouched — both identities coexist.
        assert cfg.blueprint_client_id == "blueprint-app-id"
        assert cfg.blueprint_client_secret == "sek"

    def test_agent_identity_allowlist_loaded_from_agent_env(self, tmp_path: Path) -> None:
        _seed_agent_env(
            tmp_path,
            A365_AGENT_IDENTITY_IDS="Inst-1, inst-1, inst-2",
        )
        path = _seed_generated_config(tmp_path)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.agent_identity_ids == ("inst-1", "inst-2")

    def test_falls_back_to_env_var_when_no_webhook_arg(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_agent_env(tmp_path)
        path = tmp_path / "a365.generated.config.json"
        path.write_text(
            json.dumps(
                {
                    "agentBlueprintId": "bp-id",
                    "agentBlueprintClientSecret": "sek",
                }
            )
        )
        os.chmod(path, 0o600)
        monkeypatch.setenv("HERMES_BRIDGE_WEBHOOK", "https://from-env")
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url=None,
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.webhook_url == "https://from-env"

    def test_secret_bearing_generated_config_must_be_private(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        path = _seed_generated_config(tmp_path, secret="sek", mode=0o644)
        with pytest.raises(BridgeConfigError, match="chmod 600"):
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )

    def test_secret_bearing_agent_env_must_be_private(self, tmp_path: Path) -> None:
        env_path = _seed_agent_env(
            tmp_path,
            A365_BF_APP_ID="bf-app",
            A365_BF_CLIENT_SECRET="bf-secret",
        )
        os.chmod(env_path, 0o644)
        path = _seed_generated_config(tmp_path)
        with pytest.raises(BridgeConfigError, match=r"agent \.env"):
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )

    def test_half_configured_path_b_is_rejected(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path, A365_BF_APP_ID="bf-app")
        path = _seed_generated_config(tmp_path)
        with pytest.raises(BridgeConfigError, match="A365_BF_CLIENT_SECRET"):
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )

    def test_bridge_config_repr_redacts_both_secrets(self, tmp_path: Path) -> None:
        _seed_agent_env(
            tmp_path,
            A365_BF_APP_ID="bf-app",
            A365_BF_CLIENT_SECRET="bf-secret",
        )
        path = _seed_generated_config(tmp_path, secret="blueprint-secret")
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        rendered = repr(cfg)
        assert "blueprint-secret" not in rendered
        assert "bf-secret" not in rendered

    def test_duplicate_env_key_cannot_hide_secret_in_loose_file(self, tmp_path: Path) -> None:
        env_path = _seed_agent_env(tmp_path)
        with env_path.open("a") as stream:
            stream.write("A365_BF_CLIENT_SECRET=left-on-disk\n")
            stream.write("A365_BF_CLIENT_SECRET=\n")
        os.chmod(env_path, 0o644)

        with pytest.raises(BridgeConfigError, match=r"agent \.env"):
            load_agent_env(tmp_path, "inbox-helper")

    def test_duplicate_json_key_cannot_hide_secret_in_loose_file(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        path = tmp_path / "a365.generated.config.json"
        path.write_text(
            '{"agentBlueprintId":"app","agentBlueprintClientSecret":"left-on-disk",'
            '"agentBlueprintClientSecret":null}'
        )
        os.chmod(path, 0o644)

        with pytest.raises(BridgeConfigError, match="generated config"):
            load_generated_config(path)


def _write_profile_env(home: Path, **entries: str) -> Path:
    path = home / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{key}={value}\n" for key, value in entries.items()))
    os.chmod(path, 0o600)
    return path


class TestSenderAllowlist:
    """#160: gateway and bridge share the profile env, and fail closed."""

    @pytest.fixture(autouse=True)
    def _clear_sender_process_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("A365_ALLOWED_USERS", raising=False)
        monkeypatch.delenv("A365_ALLOW_ALL_USERS", raising=False)

    def test_missing_policy_denies_everyone(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        path = _seed_generated_config(tmp_path)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.sender_allowlist_configured is False
        assert cfg.allow_all_users is False
        assert cfg.allowed_users == ()
        activity = _inbound_message_activity()
        assert (
            _activity_user_authorized(
                activity, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
            )
            is False
        )

    def test_profile_list_applies_when_per_agent_env_is_silent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Walk #123 row 3d: the list lived in ~/.hermes/.env and the per-agent
        # file did not mention it. serve enforces that list when the process
        # environment repeats it.
        _seed_agent_env(tmp_path)
        _write_profile_env(tmp_path, A365_ALLOWED_USERS="User-A, user-b")
        monkeypatch.setenv("A365_ALLOWED_USERS", "user-a,user-b")
        path = _seed_generated_config(tmp_path)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.sender_allowlist_configured is True
        assert cfg.allow_all_users is False
        assert cfg.allowed_users == ("user-a", "user-b")
        listed = _inbound_message_activity()
        listed["from"] = {"id": "USER-A"}
        outsider = _inbound_message_activity()
        outsider["from"] = {"id": "someone-else"}
        assert (
            _activity_user_authorized(
                listed, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
            )
            is True
        )
        assert (
            _activity_user_authorized(
                outsider, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
            )
            is False
        )

    def test_matching_per_agent_policy_is_accepted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_agent_env(tmp_path, A365_ALLOWED_USERS="user-b, USER-A")
        _write_profile_env(tmp_path, A365_ALLOWED_USERS="user-a,user-b")
        monkeypatch.setenv("A365_ALLOWED_USERS", "user-a,user-b")
        path = _seed_generated_config(tmp_path)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.allowed_users == ("user-a", "user-b")

    def test_per_agent_only_policy_is_refused(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path, A365_ALLOW_ALL_USERS="true")
        path = _seed_generated_config(tmp_path)
        with pytest.raises(BridgeConfigError, match="per-agent env sets a sender allowlist"):
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )

    def test_disagreement_is_refused_without_echoing_entries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        listed = "hidden-user@contoso.example"
        _seed_agent_env(tmp_path, A365_ALLOWED_USERS=listed)
        _write_profile_env(tmp_path, A365_ALLOWED_USERS="other-user")
        monkeypatch.setenv("A365_ALLOWED_USERS", "other-user")
        path = _seed_generated_config(tmp_path)
        with pytest.raises(BridgeConfigError, match="sender allowlists disagree") as raised:
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )
        assert listed not in str(raised.value)

    def test_allow_all_plus_user_list_is_ambiguous(self) -> None:
        with pytest.raises(BridgeConfigError, match="alongside a non-empty"):
            resolve_sender_allowlist(
                {"A365_ALLOW_ALL_USERS": "true", "A365_ALLOWED_USERS": "user-a"},
                {},
            )

    def test_unrecognized_allow_all_token_fails_closed(self) -> None:
        with pytest.raises(BridgeConfigError, match="not a recognized on/off value"):
            resolve_sender_allowlist({"A365_ALLOW_ALL_USERS": "maybe"}, {})

    def test_explicit_empty_profile_list_is_deny_all_not_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_agent_env(tmp_path)
        _write_profile_env(tmp_path, A365_ALLOWED_USERS="", A365_ALLOW_ALL_USERS="false")
        monkeypatch.setenv("A365_ALLOWED_USERS", "")
        monkeypatch.setenv("A365_ALLOW_ALL_USERS", "false")
        path = _seed_generated_config(tmp_path)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.sender_allowlist_configured is True
        assert cfg.allow_all_users is False
        assert cfg.allowed_users == ()

    def test_invalid_slug_symlink_does_not_hide_the_real_agent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A sibling whose name contains ``\`` sorts first. Recording its
        # resolved path before the slug check used to skip the real directory.
        monkeypatch.setenv("A365_ALLOWED_USERS", "user-a")
        _write_profile_env(tmp_path, A365_ALLOWED_USERS="user-a")
        _seed_agent_env(tmp_path, A365_ALLOWED_USERS="user-b")
        real = tmp_path / "agents" / "inbox-helper"
        decoy = tmp_path / "agents" / "\\inbox-helper"
        decoy.symlink_to(real, target_is_directory=True)
        generated = _seed_generated_config(tmp_path)

        with pytest.raises(BridgeConfigError, match="sender allowlists disagree") as unscoped:
            resolve_runtime_sender_allowlist(tmp_path, process_env=os.environ, slug="")
        with pytest.raises(BridgeConfigError, match="sender allowlists disagree") as scoped:
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=generated,
            )
        assert str(unscoped.value) == str(scoped.value)
        assert "user-a" not in str(unscoped.value)
        assert "user-b" not in str(unscoped.value)

    def test_loose_profile_env_is_refused(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        path = _write_profile_env(tmp_path, A365_ALLOWED_USERS="user-a")
        os.chmod(path, 0o644)
        generated = _seed_generated_config(tmp_path)
        with pytest.raises(BridgeConfigError, match=r"chmod 600") as raised:
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=generated,
            )
        message = str(raised.value)
        assert "profile .env" in message
        assert "user-a" not in message
        assert "chmod 600" in message

    def test_process_allowlist_absent_from_existing_profile_file_is_refused(self) -> None:
        with pytest.raises(BridgeConfigError, match="does not state the process allowlist"):
            select_profile_sender_env(
                {"A365_TENANT_ID": "tenant"},
                {"A365_ALLOWED_USERS": "user-a"},
                profile_file_exists=True,
            )

    def test_profile_file_and_process_disagreement_is_refused(self) -> None:
        with pytest.raises(BridgeConfigError, match="process allowlist disagree"):
            select_profile_sender_env(
                {"A365_ALLOWED_USERS": "file-user"},
                {"A365_ALLOW_ALL_USERS": "true"},
                profile_file_exists=True,
            )

    def test_absent_and_empty_profile_file_both_refuse_process_only_policy(self) -> None:
        process = {"A365_ALLOW_ALL_USERS": "true"}
        match = "does not state the process allowlist"
        with pytest.raises(BridgeConfigError, match=match) as absent:
            select_profile_sender_env({}, process, profile_file_exists=False)
        with pytest.raises(BridgeConfigError, match=match) as empty:
            select_profile_sender_env({}, process, profile_file_exists=True)
        assert str(absent.value) == str(empty.value)
        assert "true" not in str(absent.value)

    def test_file_present_and_process_absent_uses_the_file(self, tmp_path: Path) -> None:
        # #160 serve: the list lives in ~/.hermes/.env and the process is silent.
        _seed_agent_env(tmp_path)
        _write_profile_env(tmp_path, A365_ALLOWED_USERS="User-A")
        path = _seed_generated_config(tmp_path)
        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=path,
        )
        assert cfg.sender_allowlist_configured is True
        assert cfg.allow_all_users is False
        assert cfg.allowed_users == ("user-a",)
        listed = _inbound_message_activity()
        listed["from"] = {"id": "USER-A"}
        outsider = _inbound_message_activity()
        outsider["from"] = {"id": "someone-else"}
        assert (
            _activity_user_authorized(
                listed, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
            )
            is True
        )
        assert (
            _activity_user_authorized(
                outsider, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
            )
            is False
        )

    def test_file_and_process_disagreement_refuses_serve(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_agent_env(tmp_path)
        _write_profile_env(tmp_path, A365_ALLOW_ALL_USERS="true")
        monkeypatch.setenv("A365_ALLOWED_USERS", "user-a")
        path = _seed_generated_config(tmp_path)
        with pytest.raises(BridgeConfigError, match="process allowlist disagree") as raised:
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=path,
            )
        assert "user-a" not in str(raised.value)


class TestParseAgentIdentityIds:
    def test_blank_is_empty(self) -> None:
        assert parse_agent_identity_ids(None) == ()
        assert parse_agent_identity_ids("") == ()
        assert parse_agent_identity_ids("  ,  , ") == ()

    def test_splits_strips_dedupes_and_casefolds(self) -> None:
        assert parse_agent_identity_ids(" AbC , def,abc ") == ("abc", "def")

    def test_list_form_splits_embedded_commas(self) -> None:
        assert parse_agent_identity_ids(["One", "two, one"]) == ("one", "two")

    def test_scalar_misconfig_is_empty(self) -> None:
        assert parse_agent_identity_ids(True) == ()
        assert parse_agent_identity_ids(5) == ()
        assert parse_agent_identity_ids({"app": "x"}) == ()


# ---------------------------------------------------------------------------
# FastAPI app via TestClient
# ---------------------------------------------------------------------------


def _serve_handler_factory(
    *,
    webhook_response: dict[str, Any] | None = None,
    webhook_status: int = 200,
    reply_status: int = 200,
    reply_body: str = "",
    capture: dict[str, Any] | None = None,
    jwk: dict[str, Any] | None = None,
) -> httpx.MockTransport:
    """Build a transport that handles ALL outbound HTTP the bridge makes:
    - operator's webhook (POST https://hook.test/responder)
    - BF outbound calls (POST {serviceUrl}/v3/conversations/.../activities/...)
    - AAD token endpoint
    - AAD-v2 JWKS discovery + keys (when jwk is provided, for JWT-validation tests)
    """

    if capture is None:
        capture = {"webhook": [], "reply": [], "token": []}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        # Slice 19e: outbound auth is now the 3-stage agentic chain
        # at the tenant token endpoint. We answer all stages
        # generically — tests assert on capture["token"] for the
        # request bodies.
        if "/oauth2/v2.0/token" in url:
            body = req.content.decode()
            params: dict[str, str] = {}
            for kv in body.split("&"):
                k, _, v = kv.partition("=")
                params[k] = urllib.parse.unquote_plus(v)
            capture["token"].append(params)
            grant = params.get("grant_type", "")
            if params.get("fmi_path"):
                return httpx.Response(200, json={"access_token": "T1", "expires_in": 3600})
            if grant == "user_fic":
                return httpx.Response(200, json={"access_token": "FINAL", "expires_in": 3600})
            return httpx.Response(200, json={"access_token": "T2", "expires_in": 3600})
        if url.startswith("https://hook.test/responder"):
            capture["webhook"].append(json.loads(req.content))
            if webhook_status != 200:
                return httpx.Response(webhook_status, json={"error": "boom"})
            return httpx.Response(200, json=webhook_response or {})
        if "/v3/conversations/" in url:
            capture["reply"].append({"url": url, "body": json.loads(req.content)})
            if reply_status == 200:
                return httpx.Response(200, json={})
            return httpx.Response(reply_status, text=reply_body)
        # AAD-v2 JWKS discovery + keys (slice 19f).
        if url.endswith("openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": TEST_AAD_ISSUER,
                    "jwks_uri": (
                        f"https://login.microsoftonline.com/{TEST_TENANT_ID}/discovery/v2.0/keys"
                    ),
                },
            )
        if url.endswith("/discovery/v2.0/keys"):
            keys = [jwk] if jwk else []
            return httpx.Response(200, json={"keys": keys})
        return httpx.Response(404, text=f"unhandled {url}")

    return httpx.MockTransport(handler)


def _client_for(
    cfg: BridgeConfig,
    *,
    capture: dict[str, Any],
    webhook_response: dict[str, Any] | None = None,
    webhook_status: int = 200,
    reply_status: int = 200,
    reply_body: str = "",
    jwk: dict[str, Any] | None = None,
) -> TestClient:
    transport = _serve_handler_factory(
        webhook_response=webhook_response,
        webhook_status=webhook_status,
        reply_status=reply_status,
        reply_body=reply_body,
        capture=capture,
        jwk=jwk,
    )
    http_client = httpx.AsyncClient(transport=transport)
    app = make_app(cfg, http_client=http_client)
    return TestClient(app)


class TestServeApp:
    def test_healthz(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture) as client:
            r = client.get("/healthz")
        assert r.status_code == 200
        assert r.json() == {"ok": True}

    def test_message_forwards_to_webhook_and_replies(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True  # JWT path tested separately
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"text": "hi back"},
        ) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())
        assert r.status_code == 200
        assert r.json()["status"] == "replied"
        # Webhook was called with the envelope.
        assert capture["webhook"][0]["agent"]["slug"] == "inbox-helper"
        assert capture["webhook"][0]["activity"]["text"] == "hi"
        # Reply was POSTed to the right URL with the right body.
        assert len(capture["reply"]) == 1
        reply_url = capture["reply"][0]["url"]
        assert "/v3/conversations/conv-1/activities/1234" in reply_url
        assert capture["reply"][0]["body"]["text"] == "hi back"

    def test_serve_webhook_ack_deadline_on_slow_429(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import time

        import hermes_a365.outbound_retry as outbound_retry

        capture: dict[str, Any] = {
            "webhook": [],
            "reply": [],
            "token": [],
            "reply_timeouts": [],
        }
        clock = 1000.0
        deadline = clock + outbound_retry.OUTBOUND_WEBHOOK_ACK_DEADLINE_SEC

        def monotonic() -> float:
            return clock

        monkeypatch.setattr(outbound_retry.time, "monotonic", monotonic)
        monkeypatch.setattr(
            outbound_retry,
            "new_webhook_ack_deadline",
            lambda: deadline,
        )

        real_timeout = outbound_retry.outbound_attempt_timeout_sec

        def recording_timeout(
            eff_deadline: float | None,
            *,
            attempt_cap_sec: float = outbound_retry.OUTBOUND_HTTP_TIMEOUT_DEFAULT_SEC,
        ) -> float:
            timeout = real_timeout(
                eff_deadline,
                attempt_cap_sec=attempt_cap_sec,
            )
            capture.setdefault("attempt_timeouts", []).append(timeout)
            return timeout

        monkeypatch.setattr(
            outbound_retry,
            "outbound_attempt_timeout_sec",
            recording_timeout,
        )

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal clock
            url = str(req.url)
            if "/oauth2/v2.0/token" in url:
                clock += 2.0
                body = req.content.decode()
                params: dict[str, str] = {}
                for kv in body.split("&"):
                    k, _, v = kv.partition("=")
                    params[k] = urllib.parse.unquote_plus(v)
                capture["token"].append(params)
                grant = params.get("grant_type", "")
                if params.get("fmi_path"):
                    return httpx.Response(200, json={"access_token": "T1", "expires_in": 3600})
                if grant == "user_fic":
                    return httpx.Response(200, json={"access_token": "FINAL", "expires_in": 3600})
                return httpx.Response(200, json={"access_token": "T2", "expires_in": 3600})
            if url.startswith("https://hook.test/responder"):
                clock += 2.0
                capture["webhook"].append(clock)
                return httpx.Response(
                    429,
                    headers={"Retry-After": "3600"},
                    text="throttled",
                )
            if "/v3/conversations/" in url:
                capture["reply"].append({"url": url, "body": json.loads(req.content)})
                return httpx.Response(200, json={})
            return httpx.Response(404, text=f"unhandled {url}")

        cfg = _cfg()
        cfg.skip_jwt_validation = True
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = make_app(cfg, http_client=http_client)
        wall_start = time.monotonic()
        with TestClient(app) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())
        wall_elapsed = time.monotonic() - wall_start
        assert r.status_code == 200
        assert wall_elapsed <= 15.0
        assert capture["webhook"]
        assert capture["token"]
        assert len(capture["reply"]) == 1
        reply_timeout = capture["attempt_timeouts"][-1]
        assert reply_timeout <= outbound_retry.remaining_until_deadline(deadline) + 0.01
        assert reply_timeout < outbound_retry.OUTBOUND_HTTP_TIMEOUT_DEFAULT_SEC

    def test_reply_url_percent_encodes_inbound_ids(self) -> None:
        # #103/M4: conv id / activity id come from the inbound webhook body and
        # are interpolated into the outbound BF URL. A Teams-shaped conv id and
        # a hostile activity id must be percent-encoded so they can't inject
        # path structure, a query, or a fragment.
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        activity = _inbound_message_activity(conv_id="19:abc@thread.tacv2")
        activity["id"] = "../x?y#z"
        with _client_for(cfg, capture=capture, webhook_response={"text": "hi back"}) as client:
            r = client.post("/api/messages", json=activity)
        assert r.status_code == 200
        assert len(capture["reply"]) == 1
        reply_url = capture["reply"][0]["url"]
        # Encoded forms present for both segments.
        assert "19%3Aabc%40thread.tacv2" in reply_url
        assert "..%2Fx%3Fy%23z" in reply_url
        # No raw path/query/fragment injection after the conversations/ segment.
        after = reply_url.split("/v3/conversations/", 1)[1]
        assert "../" not in after
        assert "?" not in after
        assert "#" not in after

    @pytest.mark.parametrize(
        ("reply_status", "expected_code", "expected_status"),
        [(401, 502, "reply_failed"), (500, 200, "reply_unconfirmed")],
    )
    def test_message_reply_post_failure_does_not_report_replied(
        self, reply_status: int, expected_code: int, expected_status: str
    ) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        body = "microsoft rejected the reply"
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"text": "hi back"},
            reply_status=reply_status,
            reply_body=body,
        ) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())

        assert r.status_code == expected_code
        payload = r.json()
        assert payload == {"status": expected_status}
        assert f"HTTP {reply_status}" not in r.text
        assert body not in r.text
        assert len(capture["reply"]) == 1

    def test_message_reply_post_failure_does_not_expose_response_excerpt(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        long_body = "x" * 600
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"text": "hi back"},
            reply_status=500,
            reply_body=long_body,
        ) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())

        assert r.status_code == 200
        assert r.json() == {"status": "reply_unconfirmed"}
        assert "x" not in r.text

    def test_message_with_card_response(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        card = {"type": "AdaptiveCard", "version": "1.6", "body": []}
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"text": "see card", "card": card},
        ) as client:
            client.post("/api/messages", json=_inbound_message_activity())
        body = capture["reply"][0]["body"]
        assert body["attachments"][0]["content"] == card

    def test_invoke_returns_inline_response(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        invoke = {**_inbound_message_activity(), "type": "invoke", "name": "adaptiveCard/action"}
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"invokeResponse": {"status": 200, "body": {"text": "thanks"}}},
        ) as client:
            r = client.post("/api/messages", json=invoke)
        assert r.status_code == 200
        # BF wire: HTTP body is the invokeResponse BODY (unwrapped), and the
        # HTTP status is the invoke status. (v0.8.0 walk fix — Teams rejects
        # the {status,body} wrapper as "Unable to reach app".)
        assert r.json() == {"text": "thanks"}
        # No serviceUrl reply for invoke.
        assert capture["reply"] == []

    def test_invoke_non_numeric_status_coerces_to_200(self) -> None:
        # #97 — a non-numeric operator-webhook status must degrade to 200, not
        # raise a ValueError that becomes an unhandled HTTP 500.
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        invoke = {
            **_inbound_message_activity(),
            "type": "invoke",
            "name": "adaptiveCard/action",
        }
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"invokeResponse": {"status": "not-a-number", "body": {"ok": True}}},
        ) as client:
            r = client.post("/api/messages", json=invoke)
        assert r.status_code == 200
        assert r.json() == {"ok": True}

    @pytest.mark.parametrize(
        "invoke_response",
        [
            ["not", "a", "dict"],  # non-dict envelope -> AttributeError on .get()
            "a-string-envelope",  # non-dict envelope
            {"status": float("inf"), "body": {}},  # int(inf) -> OverflowError
            {"status": float("-inf"), "body": {}},  # int(-inf) -> OverflowError
            {"status": float("nan"), "body": {}},  # int(nan) -> ValueError
            {"status": [500], "body": {}},  # int([500]) -> TypeError
        ],
    )
    def test_invoke_malformed_operator_response_degrades_to_200(self, invoke_response: Any) -> None:
        # #97 (red-team) — the operator webhook response is arbitrary operator-
        # controlled JSON. A non-dict invokeResponse envelope, or a status that
        # is Infinity / NaN / wrong-type, must degrade to a 200 ack — never an
        # unhandled HTTP 500 (AttributeError / OverflowError / TypeError / ...).
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        invoke = {
            **_inbound_message_activity(),
            "type": "invoke",
            "name": "adaptiveCard/action",
        }
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"invokeResponse": invoke_response},
        ) as client:
            r = client.post("/api/messages", json=invoke)
        assert r.status_code == 200

    def test_conversation_update_acked_no_webhook(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        update = {**_inbound_message_activity(), "type": "conversationUpdate"}
        with _client_for(cfg, capture=capture) as client:
            r = client.post("/api/messages", json=update)
        assert r.status_code == 200
        assert r.json()["status"] == "acked"
        assert capture["webhook"] == []

    def test_webhook_error_surfaces_error_card(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture, webhook_status=500) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())
        assert r.status_code == 200
        assert r.json()["status"] == "webhook_error"
        # An error card was sent back to the user via serviceUrl reply.
        assert len(capture["reply"]) == 1
        attachments = capture["reply"][0]["body"]["attachments"]
        card = attachments[0]["content"]
        assert card["type"] == "AdaptiveCard"
        assert card["body"][1]["text"] == "The agent backend could not be reached."
        assert "hook.test" not in str(card)

    def test_jwt_missing_returns_401(self) -> None:
        cfg = _cfg()  # JWT validation enabled
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())
        assert r.status_code == 401

    def test_structurally_invalid_jwt_returns_401_before_validation(self) -> None:
        cfg = _cfg()  # JWT validation enabled
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture) as client:
            r = client.post(
                "/api/messages",
                json=_inbound_message_activity(),
                headers={"Authorization": "Bearer not-a-valid-jwt"},
            )
        assert r.status_code == 401
        assert r.json()["detail"] == "invalid bearer token"


# ---------------------------------------------------------------------------
# Slice 19i — inbound idempotency
# ---------------------------------------------------------------------------


class TestActivityDeliveryId:
    def test_extracts_conv_and_activity_id(self) -> None:
        a = _inbound_message_activity()
        # #103/L7: key is length-prefixed on conv ("conv-1" is 6 chars).
        assert _activity_delivery_id(a) == ("0:|0:|6:user-1|5:bot-1|6:conv-1|4:1234|7:message")

    def test_missing_conversation_returns_none(self) -> None:
        a = _inbound_message_activity()
        a.pop("conversation")
        assert _activity_delivery_id(a) is None

    def test_missing_activity_id_returns_none(self) -> None:
        a = _inbound_message_activity()
        a.pop("id")
        assert _activity_delivery_id(a) is None

    @pytest.mark.parametrize(
        ("field", "value"),
        [("conversation", {"id": 123}), ("id", 123)],
    )
    def test_non_string_identity_returns_none(self, field: str, value: Any) -> None:
        a = _inbound_message_activity()
        a[field] = value
        assert _activity_delivery_id(a) is None

    def test_non_dict_conversation_returns_none(self) -> None:
        a = _inbound_message_activity()
        a["conversation"] = "not-a-dict"
        assert _activity_delivery_id(a) is None

    def test_colon_in_conv_id_does_not_collide(self) -> None:
        # #103/L7: Teams conv ids carry literal ':'. Without length-prefixing,
        # ("19:abc","123") and ("19","abc:123") would both key "19:abc:123".
        a1 = {"conversation": {"id": "19:abc"}, "id": "123"}
        a2 = {"conversation": {"id": "19"}, "id": "abc:123"}
        k1 = _activity_delivery_id(a1)
        k2 = _activity_delivery_id(a2)
        assert k1 == "0:|0:|0:|0:|6:19:abc|3:123|0:"
        assert k2 == "0:|0:|0:|0:|2:19|7:abc:123|0:"
        assert k1 != k2


class TestIdempotencyCache:
    def test_forget_allows_retry(self) -> None:
        cache = _IdempotencyCache()
        assert cache.is_duplicate("retryable", now=100.0) is False
        assert cache.is_duplicate("retryable", now=101.0) is True

        cache.forget("retryable")

        assert cache.is_duplicate("retryable", now=102.0) is False

    def test_first_call_records_and_returns_false(self) -> None:
        cache = _IdempotencyCache()
        assert cache.is_duplicate("conv-1:abc", now=100.0) is False
        assert "conv-1:abc" not in cache.seen
        assert len(cache.seen) == 1
        assert len(next(iter(cache.seen))) == 64

    def test_idempotency_size_debug_record(self, caplog: pytest.LogCaptureFixture) -> None:
        cache = _IdempotencyCache(max_entries=5)
        with caplog.at_level(logging.DEBUG):
            cache.claim("SENTINEL_DELIVERY_84", now=100.0, activity_type="message")
        sizes = [r for r in caplog.records if r.getMessage().startswith("idempotency_size")]
        assert len(sizes) == 1
        _assert_soak_diagnostic_record(sizes[0], expected=_idempotency_size_line(cache))
        assert any("delivery_claim" in r.getMessage() for r in caplog.records)
        assert "SENTINEL_DELIVERY_84" not in sizes[0].getMessage()

    def test_idempotency_size_on_ttl_prune(self, caplog: pytest.LogCaptureFixture) -> None:
        cache = _IdempotencyCache(ttl_seconds=60.0)
        cache.is_duplicate("old", now=100.0)
        cache.is_duplicate("fresh", now=190.0)
        with caplog.at_level(logging.DEBUG):
            caplog.clear()
            cache.is_duplicate("probe", now=200.0)
        size_logs = [r for r in caplog.records if r.getMessage().startswith("idempotency_size")]
        assert size_logs
        _assert_soak_diagnostic_record(size_logs[-1], expected=_idempotency_size_line(cache))
        assert len(cache.seen) == 2

    def test_idempotency_size_on_cap_eviction_with_retained_bytes(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _IdempotencyCache(ttl_seconds=60.0, max_entries=2)
        assert cache.is_duplicate("a", now=100.0) is False
        rec_a = cache.record("a")
        assert rec_a is not None
        rec_a.result_bytes = 42
        cache.result_bytes = 42
        with caplog.at_level(logging.DEBUG):
            caplog.clear()
            assert cache.is_duplicate("b", now=101.0) is False
        size_logs = [r for r in caplog.records if r.getMessage().startswith("idempotency_size")]
        assert size_logs
        _assert_soak_diagnostic_record(size_logs[-1], expected=_idempotency_size_line(cache))
        assert cache.result_bytes == 42
        assert cache.is_duplicate("c", now=102.0) is False
        assert len(cache.seen) == 2

    def test_idempotency_claim_unchanged_when_debug_disabled(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache_on = _IdempotencyCache(ttl_seconds=60.0, max_entries=2)
        cache_off = _IdempotencyCache(ttl_seconds=60.0, max_entries=2)
        for cache, level in ((cache_on, logging.DEBUG), (cache_off, logging.INFO)):
            with caplog.at_level(level):
                caplog.clear()
                assert cache.is_duplicate("a", now=100.0) is False
                assert cache.is_duplicate("a", now=101.0) is True
                assert cache.is_duplicate("b", now=102.0) is False
                assert cache.is_duplicate("c", now=103.0) is False
        assert set(cache_on.seen.keys()) == set(cache_off.seen.keys())
        assert cache_on.result_bytes == cache_off.result_bytes
        assert not any(r.getMessage().startswith("idempotency_size") for r in caplog.records)

    def test_idempotency_size_omitted_when_debug_disabled(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _IdempotencyCache()
        with caplog.at_level(logging.INFO):
            cache.claim("k", now=100.0)
        assert not any("idempotency_size" in r.getMessage() for r in caplog.records)
        assert any("delivery_claim" in r.getMessage() for r in caplog.records)

    def test_completed_delivery_read_only_without_prune(self) -> None:
        cache = _IdempotencyCache(ttl_seconds=60.0)
        cache.claim("stale", now=100.0, activity_type="message")
        cache.claim("fresh", now=150.0, activity_type="message")
        before = list(cache.seen)
        assert len(before) == 2
        assert cache.completed_delivery("missing", now=200.0) is False
        assert list(cache.seen) == before
        assert cache.completed_delivery("stale", now=200.0) is False
        assert list(cache.seen) == before
        record = cache.record("fresh")
        assert record is not None
        record.state = "plugin_received"
        assert cache.completed_delivery("fresh", now=200.0)
        assert list(cache.seen) == before

    def test_finish_plugin_delivery_marks_evictable_completion(self) -> None:
        cache = _IdempotencyCache(ttl_seconds=60.0)
        cache.claim("done", now=100.0, activity_type="invoke")
        record = cache.record("done")
        assert record is not None
        cache.finish_plugin_delivery("done", now=101.0, activity_type="invoke")
        finished = cache.record("done")
        assert finished is not None
        assert finished.state == "done"
        assert finished.activity_type == "invoke"

    def test_second_call_within_ttl_returns_true(self) -> None:
        cache = _IdempotencyCache(ttl_seconds=60.0)
        cache.is_duplicate("k", now=100.0)
        assert cache.is_duplicate("k", now=130.0) is True

    def test_call_after_ttl_returns_false(self) -> None:
        cache = _IdempotencyCache(ttl_seconds=60.0)
        cache.is_duplicate("k", now=100.0)
        # 60s exactly is the boundary; pyjwt-style strict-less-than means
        # ttl must elapse, not just match.
        assert cache.is_duplicate("k", now=160.0) is False

    def test_prune_drops_expired_entries_on_check(self) -> None:
        import hashlib

        cache = _IdempotencyCache(ttl_seconds=60.0)
        cache.is_duplicate("old", now=100.0)
        cache.is_duplicate("fresh", now=190.0)
        # Time has moved well past the old entry's TTL by the third call.
        cache.is_duplicate("probe", now=200.0)
        assert hashlib.sha256(b"old").hexdigest() not in cache.seen
        assert len(cache.seen) == 2

    def test_oversized_delivery_id_is_stored_as_fixed_size_digest(self) -> None:
        cache = _IdempotencyCache()
        raw = "conv:" + "x" * 40_000
        assert cache.is_duplicate(raw, now=100.0) is False
        stored = next(iter(cache.seen))
        assert stored != raw
        assert len(stored) == 64
        assert cache.is_duplicate(raw, now=101.0) is True

    def test_entry_cap_evicts_oldest_digest(self) -> None:
        cache = _IdempotencyCache(ttl_seconds=60.0, max_entries=2)
        assert cache.is_duplicate("a", now=100.0) is False
        assert cache.is_duplicate("b", now=101.0) is False
        # The plugin only calls is_duplicate and forget; successful dispatch
        # has no completion callback. It must still admit new keys at capacity.
        assert cache.is_duplicate("a", now=101.5) is True
        assert cache.is_duplicate("c", now=102.0) is False
        assert len(cache.seen) == 2
        cache.forget("c")
        assert cache.is_duplicate("c", now=102.5) is False
        assert cache.is_duplicate("b", now=102.6) is True
        # The oldest entry was evicted, so it is admitted as new.
        assert cache.is_duplicate("a", now=103.0) is False
        assert len(cache.seen) == 2

    def test_retained_activity_type_is_bounded(self) -> None:
        cache = _IdempotencyCache()
        activity_type = "caller-controlled-" + "\U0001f600" * 40_000
        assert cache.claim("large", now=100.0, activity_type=activity_type) == "new"
        record = cache.record("large")
        assert record is not None
        assert record.activity_type == activity_type[:64]
        assert cache.claim("message", now=100.0, activity_type="message") == "new"
        assert cache.record("message").activity_type == "message"

    def test_is_duplicate_mutates_in_place_without_rebuilding(self) -> None:
        # #105 review: the check runs on the inbound request coroutine in both
        # runtimes, so it must not rebuild/scan the whole cache per call (the
        # prior prune-on-check comprehension reassigned self.seen every time,
        # making a full cache fill quadratic). Dict identity is a deterministic
        # proxy for "mutated in place, never re-created".
        cache = _IdempotencyCache(ttl_seconds=60.0)
        original = cache.seen
        for i in range(50):
            cache.is_duplicate(f"k{i}", now=100.0 + i)
        assert cache.seen is original

    def test_filling_to_capacity_is_not_quadratic(self) -> None:
        # #105 review perf guard: the prior O(n)-per-call prune + O(n) min()
        # eviction made filling 20k entries take ~10s. The amortized-O(1) path
        # is milliseconds; a generous ceiling catches a quadratic regression
        # without being timing-flaky.
        import time as _time

        cache = _IdempotencyCache(ttl_seconds=3600.0, max_entries=20_000)
        started = _time.monotonic()
        for i in range(20_000):
            cache.is_duplicate(f"k{i}", now=1000.0 + i * 0.001)
        assert _time.monotonic() - started < 5.0
        assert len(cache.seen) == 20_000

    def test_implicit_clock_is_monotonic_across_wall_clock_rollback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Front-only expiry requires insertion order to match timestamp order.
        # Wall time can roll backwards; make any wall-clock access fail so this
        # regression proves the production path depends only on monotonic time.
        import time as _time

        def _wall_clock_must_not_be_used() -> float:
            raise AssertionError("idempotency cache used wall time")

        monkeypatch.setattr(_time, "time", _wall_clock_must_not_be_used)
        cache = _IdempotencyCache(ttl_seconds=60.0, max_entries=2)

        assert cache.is_duplicate("a") is False
        assert cache.is_duplicate("a") is True

    def test_non_positive_cap_disables_dedupe_loudly(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # #105 review: max_entries<=0 DISABLES dedupe (it is a cap, not an
        # "unlimited" knob). Behaviour is retained but must never be silent.
        caplog.set_level("WARNING")
        cache = _IdempotencyCache(ttl_seconds=60.0, max_entries=0)
        assert "DISABLED" in caplog.text
        # Nothing is retained, so a genuine retry re-delivers.
        assert cache.is_duplicate("k", now=100.0) is False
        assert cache.is_duplicate("k", now=101.0) is False
        assert len(cache.seen) == 0

    def test_oversized_cap_is_clamped_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        # #105 review: a fat-fingered operator cap is clamped in the one place
        # both runtimes construct the cache, and the clamp is logged.
        from hermes_a365.activity_bridge import MAX_IDEMPOTENCY_MAX_ENTRIES

        caplog.set_level("WARNING")
        cache = _IdempotencyCache(max_entries=MAX_IDEMPOTENCY_MAX_ENTRIES + 1)
        assert cache.max_entries == MAX_IDEMPOTENCY_MAX_ENTRIES
        assert "clamping" in caplog.text

    def test_non_integer_cap_falls_back_to_default(self, caplog: pytest.LogCaptureFixture) -> None:
        # #105 review: a non-int cap can arrive from either config path (a
        # malformed `extra` value, or a config object whose attribute lookup
        # always succeeds). Fall back instead of raising on first comparison.
        from hermes_a365.activity_bridge import DEFAULT_IDEMPOTENCY_MAX_ENTRIES

        caplog.set_level("WARNING")
        cache = _IdempotencyCache(max_entries="lots")  # type: ignore[arg-type]
        assert cache.max_entries == DEFAULT_IDEMPOTENCY_MAX_ENTRIES
        assert "not an integer" in caplog.text
        # Still functions as a normal bounded cache.
        assert cache.is_duplicate("k", now=100.0) is False
        assert cache.is_duplicate("k", now=101.0) is True

    def test_bool_cap_is_not_treated_as_one(self) -> None:
        # bool is an int subclass; True must not silently mean "cap of 1".
        from hermes_a365.activity_bridge import DEFAULT_IDEMPOTENCY_MAX_ENTRIES

        cache = _IdempotencyCache(max_entries=True)  # type: ignore[arg-type]
        assert cache.max_entries == DEFAULT_IDEMPOTENCY_MAX_ENTRIES


class TestServeAppUnroutable:
    """#105 review — serve must not fail open on an un-dedupable activity.

    ``_activity_delivery_id`` returns None for a missing/non-string
    conversation or activity id, which SKIPS dedupe. The plugin route got a
    compensating ``unroutable`` ack; without the same guard here every BF
    connector retry would re-fire the (non-idempotent) operator webhook.
    """

    def test_non_string_activity_id_acked_without_forwarding(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        activity = _inbound_message_activity()
        activity["id"] = {"nested": "not-a-string"}
        with _client_for(cfg, capture=capture, webhook_response={"text": "hi back"}) as client:
            r1 = client.post("/api/messages", json=activity)
            r2 = client.post("/api/messages", json=activity)
        assert r1.status_code == 200
        assert r1.json() == {"status": "acked", "reason": "unroutable"}
        assert r2.json() == {"status": "acked", "reason": "unroutable"}
        # Never forwarded — so a retry storm can't re-fire the webhook.
        assert capture["webhook"] == []
        assert capture["reply"] == []

    def test_invoke_is_exempt_from_the_unroutable_guard(self) -> None:
        # #105 review: an invoke's response is the HTTP body of this same POST,
        # so it needs neither a delivery key nor a replyToActivity target. The
        # exemption is a deliberate trade-off in serve: the arbitrary operator
        # webhook may be non-idempotent, but blank-acking here would break the
        # interaction outright. The plugin also services invokes ahead of its
        # guard, though its local registry is idempotent. An id-less invoke must
        # still return the real invokeResponse body, not a blank ack.
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        activity = _inbound_message_activity()
        activity["type"] = "invoke"
        activity.pop("id", None)
        with _client_for(cfg, capture=capture, webhook_response={"text": "hi back"}) as client:
            r = client.post("/api/messages", json=activity)
        assert r.status_code == 200
        assert len(capture["webhook"]) == 1  # forwarded, not dropped
        assert r.json() is not None

    def test_invoke_webhook_error_degrades_to_benign_ack(self) -> None:
        # #105 review: an invoke's reply is the HTTP body of THIS request, so
        # the out-of-band error card is wrong for it — send_reply hard-requires
        # serviceUrl/conversation.id/id and raised for an id-less invoke,
        # returning 502 (which Teams reads as "unable to reach app") with the
        # serviceUrl echoed in the body. Degrade to the benign empty ack.
        # (Pre-dates this branch; the invoke exemption makes it load-bearing.)
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        activity = _inbound_message_activity()
        activity["type"] = "invoke"
        activity.pop("id", None)
        with _client_for(cfg, capture=capture, webhook_status=500) as client:
            r = client.post("/api/messages", json=activity)
        assert r.status_code == 200
        assert r.json() == {}
        # No unsolicited error card posted into the conversation.
        assert capture["reply"] == []

    def test_invoke_with_ids_webhook_error_posts_no_card_and_no_marker(self) -> None:
        # The same handler previously POSTed an unsolicited error card AND
        # returned the {"status": "webhook_error"} wrapper as the invokeResponse
        # body — the exact shape the dedupe branch exists to avoid (#96/#97).
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        activity = _inbound_message_activity()
        activity["type"] = "invoke"
        with _client_for(cfg, capture=capture, webhook_status=500) as client:
            r = client.post("/api/messages", json=activity)
        assert r.status_code == 200
        assert r.json() == {}
        assert capture["reply"] == []

    def test_routable_activity_still_forwards(self) -> None:
        # Guard against over-blocking: a normal activity is unaffected.
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture, webhook_response={"text": "hi back"}) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())
        assert r.json()["status"] == "replied"
        assert len(capture["webhook"]) == 1


class TestServeAppDedupe:
    def test_duplicate_delivery_short_circuits_webhook(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture, webhook_response={"text": "hi back"}) as client:
            r1 = client.post("/api/messages", json=_inbound_message_activity())
            r2 = client.post("/api/messages", json=_inbound_message_activity())
        assert r1.status_code == 200
        assert r1.json()["status"] == "replied"
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate"
        # Webhook + reply only fired once across both POSTs.
        assert len(capture["webhook"]) == 1
        assert len(capture["reply"]) == 1

    def test_distinct_activity_types_do_not_share_dedupe_key(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        # Different activity types / senders must not share a delivery key even
        # when the activity id is reused (this is not the M3 same-body case).
        priv, jwk = rsa_keypair
        cfg = _cfg()
        cfg.tenant_id = TEST_TENANT_ID
        cfg.blueprint_client_id = "bot-app-id"
        preseed_token = _make_token(
            priv, aud=cfg.blueprint_client_id, extra={"jti": "preseed-token"}
        )
        victim_token = _make_token(priv, aud=cfg.blueprint_client_id, extra={"jti": "victim-token"})

        preseed = _inbound_message_activity(conv_id="conv-victim")
        victim = _inbound_message_activity(
            conv_id="conv-victim", agentic_user_id="victim-agentic-user"
        )
        for activity in (preseed, victim):
            activity["id"] = "predicted-activity-id"
            activity["conversation"]["tenantId"] = TEST_TENANT_ID
            activity["recipient"]["tenantId"] = TEST_TENANT_ID
            activity["recipient"]["agenticAppId"] = cfg.blueprint_client_id
        preseed["type"] = "conversationUpdate"
        preseed["from"] = {"id": "preseed-caller"}
        victim["from"] = {"id": "victim-caller"}
        victim["text"] = "legitimate delivery"

        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture, jwk=jwk) as client:
            unauthenticated = client.post("/api/messages", json=preseed)
            first = client.post(
                "/api/messages",
                json=preseed,
                headers={"Authorization": f"Bearer {preseed_token}"},
            )
            second = client.post(
                "/api/messages",
                json=victim,
                headers={"Authorization": f"Bearer {victim_token}"},
            )

        assert unauthenticated.status_code == 401
        assert first.status_code == 200
        assert first.json()["status"] == "acked"
        assert second.status_code == 200
        assert second.json()["status"] == "no_reply"
        assert len(capture["webhook"]) == 1

    def test_same_body_different_jti_preseed_characterization(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        # M3 (#86 F5): accepted residual — same unsigned body + two valid
        # tokens that differ only in jti still collides on the body-derived key.
        priv, jwk = rsa_keypair
        cfg = _cfg()
        cfg.tenant_id = TEST_TENANT_ID
        cfg.blueprint_client_id = "bot-app-id"
        preseed_token = _make_token(priv, aud=cfg.blueprint_client_id, extra={"jti": "preseed-jti"})
        victim_token = _make_token(priv, aud=cfg.blueprint_client_id, extra={"jti": "victim-jti"})
        activity = _inbound_message_activity(conv_id="conv-m3")
        activity["id"] = "shared-activity-id"
        activity["conversation"]["tenantId"] = TEST_TENANT_ID
        activity["recipient"]["tenantId"] = TEST_TENANT_ID
        activity["recipient"]["agenticAppId"] = cfg.blueprint_client_id
        activity["text"] = "legitimate delivery"

        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(
            cfg, capture=capture, jwk=jwk, webhook_response={"text": "hi back"}
        ) as client:
            first = client.post(
                "/api/messages",
                json=activity,
                headers={"Authorization": f"Bearer {preseed_token}"},
            )
            second = client.post(
                "/api/messages",
                json=activity,
                headers={"Authorization": f"Bearer {victim_token}"},
            )

        assert first.status_code == 200
        assert first.json()["status"] == "replied"
        assert second.status_code == 200
        assert second.json()["status"] == "duplicate"
        assert len(capture["webhook"]) == 1

    def test_deduped_invoke_returns_benign_ack_not_marker(self) -> None:
        # #96 — a deduped *invoke* must not return the {status:duplicate} marker
        # as its body (Teams reads an invoke's HTTP body as the invokeResponse
        # body). Serve does NOT re-forward — the webhook may be non-idempotent —
        # so it returns a benign empty 200 ack; the webhook still fires once.
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        invoke = {
            **_inbound_message_activity(),
            "type": "invoke",
            "name": "adaptiveCard/action",
        }
        with _client_for(
            cfg,
            capture=capture,
            webhook_response={"invokeResponse": {"status": 200, "body": {"text": "ok"}}},
        ) as client:
            r1 = client.post("/api/messages", json=invoke)
            r2 = client.post("/api/messages", json=invoke)
        # First turn: the real unwrapped invokeResponse body.
        assert r1.status_code == 200
        assert r1.json() == {"text": "ok"}
        # Retry: benign empty ack ({}), NOT the {status:duplicate} marker.
        # JSON null is rejected by Teams ("Payload cannot be null").
        assert r2.status_code == 200
        assert r2.json() == {}
        # Webhook fired once — the retry did not re-forward.
        assert len(capture["webhook"]) == 1

    def test_distinct_activities_both_processed(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        a1 = _inbound_message_activity()
        a2 = {**_inbound_message_activity(), "id": "5678"}
        with _client_for(cfg, capture=capture, webhook_response={"text": "echo"}) as client:
            client.post("/api/messages", json=a1)
            client.post("/api/messages", json=a2)
        assert len(capture["webhook"]) == 2

    def test_activity_without_id_is_not_deduped(self) -> None:
        """Channel-control activities can lack an `id` — better to over-
        deliver them than silently drop the second one."""
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        a = {**_inbound_message_activity(), "type": "conversationUpdate"}
        a.pop("id")
        with _client_for(cfg, capture=capture) as client:
            r1 = client.post("/api/messages", json=a)
            r2 = client.post("/api/messages", json=a)
        # Both ack — neither short-circuits as a duplicate.
        assert r1.json()["status"] == "acked"
        assert r2.json()["status"] == "acked"


# ---------------------------------------------------------------------------
# Slice 19j — serviceUrl host suffix allowlist
# ---------------------------------------------------------------------------


class TestIsTrustedServiceUrl:
    def test_real_teams_service_url_accepted(self) -> None:
        # The exact shape captured during the round-3 walkthrough.
        url = "https://smba.trafficmanager.net/amer/2699fca3.../"
        assert _is_trusted_service_url(url, DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES)

    def test_arbitrary_host_rejected(self) -> None:
        assert not _is_trusted_service_url(
            "https://attacker.example/", DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES
        )

    def test_http_rejected_even_on_trusted_host(self) -> None:
        # Plain HTTP must never be accepted — bearer would ride
        # unencrypted.
        assert not _is_trusted_service_url(
            "http://smba.trafficmanager.net/teams/",
            DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES,
        )

    def test_empty_url_rejected(self) -> None:
        assert not _is_trusted_service_url("", DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES)

    def test_empty_suffix_list_rejected(self) -> None:
        assert not _is_trusted_service_url("https://smba.trafficmanager.net/teams/", ())

    def test_suffix_match_is_dns_boundary_not_substring(self) -> None:
        # `evil-trafficmanager.net` must not slip through a naive
        # endswith on `trafficmanager.net`. The `.` prefix on each
        # suffix is the load-bearing detail.
        assert not _is_trusted_service_url(
            "https://evil-trafficmanager.net/", (".trafficmanager.net",)
        )

    def test_m2_registrable_trafficmanager_subdomain_rejected(self) -> None:
        # M2 (#100) — .trafficmanager.net is customer-registrable (any tenant can
        # stand up <label>.trafficmanager.net and receive our outbound bearer), so
        # a registrable subdomain must NOT pass the default allowlist even though
        # it sits under trafficmanager.net. .azure.com is dropped for the same
        # reason.
        assert not _is_trusted_service_url(
            "https://attacker.trafficmanager.net/x/",
            DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES,
        )
        assert not _is_trusted_service_url(
            "https://evil.azure.com/x/", DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES
        )

    def test_m2_exact_host_pin_vs_suffix_semantics(self) -> None:
        # A bare allowlist entry is an EXACT host match (used to pin one Microsoft
        # host inside a registrable zone); a leading-dot entry is a subdomain-
        # suffix match on a non-registrable Microsoft zone.
        suffixes = ("smba.trafficmanager.net", ".botframework.com")
        assert _is_trusted_service_url("https://smba.trafficmanager.net/amer/", suffixes)
        assert _is_trusted_service_url("https://x.botframework.com/", suffixes)
        # The exact-host pin must not admit a registrable sibling or a suffix-
        # spoof host that merely ends with the pinned string.
        assert not _is_trusted_service_url("https://evilsmba.trafficmanager.net/", suffixes)
        assert not _is_trusted_service_url("https://smba.trafficmanager.net.evil.com/", suffixes)

    def test_m2_trailing_dot_fqdn_accepted(self) -> None:
        # #106 review — "smba.trafficmanager.net." (absolute/trailing-dot FQDN) is
        # the same host to DNS; the exact-host pin must not miss it.
        assert _is_trusted_service_url(
            "https://smba.trafficmanager.net./amer/",
            DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES,
        )

    def test_m2_malformed_url_fails_closed(self) -> None:
        # #106 review — a urlparse ValueError (bad IPv6) must fail closed (False),
        # never propagate as an unhandled 500.
        assert not _is_trusted_service_url(
            "https://[::1/x", DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES
        )


class TestServeAppServiceUrlGate:
    def test_untrusted_service_url_returns_403(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        a = {**_inbound_message_activity(), "serviceUrl": "https://attacker.example/"}
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture) as client:
            r = client.post("/api/messages", json=a)
        assert r.status_code == 403
        assert "untrusted serviceUrl" in r.json()["detail"]
        # Webhook never fired — the gate sits before any forwarding.
        assert capture["webhook"] == []

    def test_empty_suffix_list_returns_403_config_bug(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        cfg.trusted_service_url_suffixes = ()
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())
        assert r.status_code == 403
        assert "config bug" in r.json()["detail"]

    def test_trusted_service_url_proceeds_normally(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        with _client_for(cfg, capture=capture, webhook_response={"text": "echo"}) as client:
            r = client.post("/api/messages", json=_inbound_message_activity())
        assert r.status_code == 200
        assert r.json()["status"] == "replied"


# ---------------------------------------------------------------------------
# update-endpoint
# ---------------------------------------------------------------------------


class TestUpdateEndpointCli:
    def test_dry_run_renders_argv_with_m365(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "Hermes Inbox Helper",
                "--url",
                "https://example.trycloudflare.com/api/messages",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "--m365" in out
        assert "--update-endpoint https://example.trycloudflare.com/api/messages" in out

    def test_no_m365_omits_flag(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "X",
                "--url",
                "https://x.example/api/messages",
                "--no-m365",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "--m365" not in out

    def test_non_https_url_rejected(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "X",
                "--url",
                "http://insecure.example/api/messages",
            ]
        )
        assert rc == 2
        assert "must be HTTPS" in capsys.readouterr().err

    def _update_endpoint_mutator(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        tenant: str,
        setup_error: str | None = "already exists",
        hermes_home: Path | None = None,
    ) -> Any:
        from hermes_a365.mutator import CliInvocationError, RunResult

        class Mutator:
            available = True

            def __init__(self) -> None:
                self.calls: list[list[str]] = []
                self.stdin_inputs: list[str | None] = []
                self.setup_attempts = 0

            def run(
                self,
                argv: list[str],
                *,
                timeout: float = 60.0,
                stdin_input: str | None = None,
            ) -> RunResult:
                self.calls.append(list(argv))
                self.stdin_inputs.append(stdin_input)
                if argv[:3] == ["az", "account", "show"]:
                    return RunResult(argv, 0, json.dumps({"tenantId": tenant}), "")
                if argv[:3] == ["a365", "setup", "blueprint"]:
                    self.setup_attempts += 1
                    if setup_error is not None and self.setup_attempts == 1:
                        raise CliInvocationError(argv, 1, setup_error)
                return RunResult(argv, 0, "", "")

        mutator = Mutator()
        monkeypatch.setattr("hermes_a365.mutator.get_mutator", lambda: mutator)
        if hermes_home is not None:
            monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        return mutator

    def test_duplicate_apply_stops_without_cleanup_or_retry(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tenant = "aaaaaaaa-0000-0000-0000-000000000001"
        mutator = self._update_endpoint_mutator(monkeypatch, tenant=tenant)

        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "Hermes Inbox Helper",
                "--url",
                "https://example.trycloudflare.com/api/messages",
                "--tenant-id",
                tenant,
                "--apply",
            ]
        )

        assert rc == 2
        assert mutator.setup_attempts == 1
        assert not any(call[:2] == ["a365", "cleanup"] for call in mutator.calls)
        assert all(stdin is None for stdin in mutator.stdin_inputs)
        err = capsys.readouterr().err
        assert "No cleanup or retry was attempted" in err
        assert tenant in err
        assert "--endpoint-only --m365 --dry-run" in err
        assert "#140" in err or "issue #140" in err.lower()
        assert "'Hermes Inbox Helper'" in err

    @pytest.mark.parametrize("setup_error", ["already exists", "Already Exists"])
    def test_duplicate_apply_vendor_message_case_insensitive(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        setup_error: str,
    ) -> None:
        tenant = "aaaaaaaa-0000-0000-0000-000000000002"
        mutator = self._update_endpoint_mutator(
            monkeypatch, tenant=tenant, setup_error=setup_error
        )

        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "Agent",
                "--url",
                "https://example.trycloudflare.com/api/messages",
                "--tenant-id",
                tenant,
                "--apply",
            ]
        )

        assert rc == 2
        assert mutator.setup_attempts == 1
        assert not any(call[:2] == ["a365", "cleanup"] for call in mutator.calls)
        err = capsys.readouterr().err
        assert "No cleanup or retry was attempted" in err

    def test_duplicate_apply_implicit_tenant_pin(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tenant = "bbbbbbbb-1111-2222-3333-444444444444"
        home = tmp_path / "hermes"
        home.mkdir()
        (home / ".env").write_text(f"A365_TENANT_ID={tenant}\n")
        mutator = self._update_endpoint_mutator(monkeypatch, tenant=tenant, hermes_home=home)

        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "Agent",
                "--url",
                "https://example.trycloudflare.com/api/messages",
                "--apply",
            ]
        )

        assert rc == 2
        assert mutator.setup_attempts == 1
        setup = next(c for c in mutator.calls if c[:3] == ["a365", "setup", "blueprint"])
        assert setup[setup.index("--tenant-id") + 1] == tenant
        assert tenant in capsys.readouterr().err

    def test_duplicate_apply_no_m365_omits_m365_in_guidance(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tenant = "cccccccc-2222-3333-4444-555555555555"
        self._update_endpoint_mutator(monkeypatch, tenant=tenant)

        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "X",
                "--url",
                "https://x.example/api/messages",
                "--tenant-id",
                tenant,
                "--no-m365",
                "--apply",
            ]
        )

        assert rc == 2
        err = capsys.readouterr().err
        assert "--endpoint-only --dry-run" in err
        assert "--endpoint-only --m365" not in err

    def test_unrelated_cli_error_returns_2_without_cleanup(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tenant = "dddddddd-3333-4444-5555-666666666666"
        mutator = self._update_endpoint_mutator(
            monkeypatch, tenant=tenant, setup_error="upstream CLI exploded"
        )

        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "X",
                "--url",
                "https://x.example/api/messages",
                "--tenant-id",
                tenant,
                "--apply",
            ]
        )

        assert rc == 2
        assert mutator.setup_attempts == 1
        assert not any(call[:2] == ["a365", "cleanup"] for call in mutator.calls)
        err = capsys.readouterr().err
        assert "upstream CLI exploded" in err
        assert "#140" not in err
        assert "No cleanup or retry was attempted" not in err

    def test_apply_success_invokes_setup_once(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tenant = "eeeeeeee-4444-5555-6666-777777777777"
        mutator = self._update_endpoint_mutator(monkeypatch, tenant=tenant, setup_error=None)

        rc = main(
            [
                "update-endpoint",
                "--agent-name",
                "X",
                "--url",
                "https://x.example/api/messages",
                "--tenant-id",
                tenant,
                "--apply",
            ]
        )

        assert rc == 0
        assert mutator.setup_attempts == 1
        assert "done." in capsys.readouterr().out


def _unverifiable_token(iss: str) -> str:
    """A JWT parseable enough for peek_unverified_iss; signature is fake (the
    real validators are monkeypatched so it never matters)."""
    import base64
    import json

    def _seg(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    header = _seg({"alg": "RS256", "typ": "JWT", "kid": "fake"})
    payload = _seg({"iss": iss, "aud": "x", "exp": 9999999999})
    return f"{header}.{payload}.AAAA"


class TestServeDualJwtDispatch:
    """#18 finding 3 — serve now dispatches BF-issuer tokens to
    validate_inbound_jwt_bf, not only the A365/AAD-v2 validator."""

    def _run(self, monkeypatch: pytest.MonkeyPatch, iss: str) -> tuple[AsyncMock, AsyncMock, Any]:
        import hermes_a365.activity_bridge as ab

        cfg = _cfg()
        cfg.skip_jwt_validation = False
        a365 = AsyncMock(return_value={"iss": "aad"})
        bf = AsyncMock(return_value={"iss": ab.BF_ISSUER})
        monkeypatch.setattr(ab, "validate_inbound_jwt", a365)
        monkeypatch.setattr(ab, "validate_inbound_jwt_bf", bf)
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        # conversationUpdate acks right after the JWT gate — no webhook needed.
        activity = {**_inbound_message_activity(), "type": "conversationUpdate"}
        with _client_for(cfg, capture=capture) as client:
            r = client.post(
                "/api/messages",
                json=activity,
                headers={"Authorization": f"Bearer {_unverifiable_token(iss)}"},
            )
        assert r.status_code == 200, r.text
        return a365, bf, activity, cfg

    def test_bf_issuer_routes_to_bf_validator(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import hermes_a365.activity_bridge as ab

        a365, bf, activity, cfg = self._run(monkeypatch, ab.BF_ISSUER)
        bf.assert_awaited_once()
        a365.assert_not_awaited()
        assert bf.await_args.kwargs["expected_service_url"] == activity["serviceUrl"]
        assert bf.await_args.kwargs["channel_id"] == activity["channelId"]
        # Parity with the plugin adapter: expected_app_id falls back to the
        # blueprint id when bf_app_id is unset.
        assert bf.await_args.kwargs["expected_app_id"] == (cfg.bf_app_id or cfg.blueprint_client_id)

    def test_aad_issuer_routes_to_aad_validator(self, monkeypatch: pytest.MonkeyPatch) -> None:
        a365, bf, _, _ = self._run(monkeypatch, "https://login.microsoftonline.com/tid/v2.0")
        a365.assert_awaited_once()
        bf.assert_not_awaited()

    def test_serve_rejects_unendorsed_channel(
        self, rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]]
    ) -> None:
        priv, jwk = rsa_keypair
        cfg = _cfg()
        activity = {**_inbound_message_activity(), "type": "conversationUpdate"}
        token = _make_token(priv, aud=cfg.blueprint_client_id, iss=BF_ISSUER)
        http_client = httpx.AsyncClient(
            transport=_bf_jwks_transport({**jwk, "endorsements": ["directline"]})
        )
        with TestClient(make_app(cfg, http_client=http_client)) as client:
            response = client.post(
                "/api/messages",
                json=activity,
                headers={"Authorization": f"Bearer {token}"},
            )
        assert response.status_code == 403
        assert response.json()["detail"] == "invalid bearer token"


class TestTokenFactory:
    """#18 / 19w-b — TokenFactory mints tool tokens via the existing
    Path-A/Path-B dispatch, without re-deriving the chain."""

    def _factory(self) -> Any:
        import hermes_a365.activity_bridge as ab

        return ab.TokenFactory(
            client=MagicMock(),
            cfg=_cfg(),
            fmi_cache=MagicMock(),
            user_cache=MagicMock(),
            bf_cache=MagicMock(),
        )

    @pytest.mark.asyncio
    async def test_for_graph_path_a_uses_user_fic_at_graph_scope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import hermes_a365.activity_bridge as ab

        mint = AsyncMock(return_value="tokenA")
        monkeypatch.setattr(ab, "acquire_outbound_token", mint)
        activity = {
            "recipient": {"agenticAppId": "aa", "agenticUserId": "au", "tenantId": "t"},
            "conversation": {"tenantId": "t"},
        }
        assert await self._factory().for_graph(activity, validated_path="A") == "tokenA"
        assert mint.await_args.kwargs["scope"] == f"{ab.GRAPH_RESOURCE}/.default"

    @pytest.mark.asyncio
    async def test_for_graph_path_b_uses_client_credentials(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import hermes_a365.activity_bridge as ab

        mint = MagicMock(return_value={"access_token": "tokenB"})
        monkeypatch.setattr(ab, "acquire_token", mint)
        activity = {
            "serviceUrl": "https://smba.trafficmanager.net/amer/x/",
            "recipient": {},
            "conversation": {},
        }
        assert await self._factory().for_graph(activity, validated_path="B") == "tokenB"
        assert mint.call_args.kwargs["resource"] == ab.GRAPH_RESOURCE

    @pytest.mark.asyncio
    async def test_for_graph_binds_validated_path_not_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import hermes_a365.activity_bridge as ab

        mint = MagicMock(return_value={"access_token": "tokenB"})
        monkeypatch.setattr(ab, "acquire_token", mint)
        activity = {
            "recipient": {"agenticAppId": "aa", "agenticUserId": "au", "tenantId": "t"},
            "conversation": {"tenantId": "t"},
            "serviceUrl": "https://smba.trafficmanager.net/amer/x/",
        }
        assert await self._factory().for_graph(activity, validated_path="B") == "tokenB"
        mint.assert_called_once()

    @pytest.mark.asyncio
    async def test_for_graph_unknown_path_raises(self) -> None:
        with pytest.raises(RuntimeError, match="got validated_path=None"):
            await self._factory().for_graph(
                {"recipient": {}, "conversation": {}, "serviceUrl": "https://x.example/y"},
                validated_path=None,
            )

    @pytest.mark.asyncio
    async def test_for_graph_fail_closed_without_validated_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import hermes_a365.activity_bridge as ab

        path_a_mint = AsyncMock(return_value="tokenA")
        path_b_mint = MagicMock(return_value={"access_token": "tokenB"})
        monkeypatch.setattr(ab, "acquire_outbound_token", path_a_mint)
        monkeypatch.setattr(ab, "acquire_token", path_b_mint)
        path_a_activity = {
            "recipient": {"agenticAppId": "aa", "agenticUserId": "au", "tenantId": "t"},
            "conversation": {"tenantId": "t"},
        }
        path_b_activity = {
            "serviceUrl": "https://smba.trafficmanager.net/amer/x/",
            "recipient": {},
            "conversation": {},
        }
        for activity in (path_a_activity, path_b_activity):
            with pytest.raises(RuntimeError, match="got validated_path=None"):
                await self._factory().for_graph(activity, validated_path=None)
        path_a_mint.assert_not_called()
        path_b_mint.assert_not_called()

    @pytest.mark.asyncio
    async def test_for_graph_fail_closed_on_non_ab_validated_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import hermes_a365.activity_bridge as ab

        mint = AsyncMock(return_value="tokenA")
        monkeypatch.setattr(ab, "acquire_outbound_token", mint)
        activity = {
            "recipient": {"agenticAppId": "aa", "agenticUserId": "au", "tenantId": "t"},
            "conversation": {"tenantId": "t"},
        }
        with pytest.raises(RuntimeError, match="got validated_path='unknown'"):
            await self._factory().for_graph(activity, validated_path="unknown")
        mint.assert_not_called()

    @pytest.mark.asyncio
    async def test_for_app_and_for_workiq_not_implemented(self) -> None:
        tf = self._factory()
        with pytest.raises(NotImplementedError):
            await tf.for_app({"recipient": {}}, "some-resource")
        with pytest.raises(NotImplementedError):
            await tf.for_workiq(object())


# ---------------------------------------------------------------------------
# #19 — secrets-at-rest provider wiring on the `serve` runtime
# ---------------------------------------------------------------------------


class TestServeSecretsProviderWiring:
    """The provider must actually be CONSULTED by load_bridge_config.

    Unit-testing the provider in isolation proves nothing if the runtime
    seams never call it — these drive the real loader.
    """

    _TENANT = "2699fca3-dac6-40a2-bcea-62ce05e2ee9b"  # matches _seed_agent_env

    @staticmethod
    def _provider(items: dict[tuple[str, str], str]):
        from hermes_a365.secrets_provider import set_default_provider

        class Fake:
            name = "fake-store"

            def __init__(self) -> None:
                self.asked: list[tuple[str, str]] = []

            def resolve(self, tenant: str, app_id: str) -> str | None:
                self.asked.append((tenant, app_id))
                return items.get((tenant, app_id))

        fake = Fake()
        set_default_provider(fake)
        return fake

    @pytest.fixture(autouse=True)
    def _restore_provider(self):
        from hermes_a365.secrets_provider import default_provider, set_default_provider

        original = default_provider()
        yield
        set_default_provider(original)

    def _gen(self, tmp_path: Path, *, secret: str) -> Path:
        path = tmp_path / "a365.generated.config.json"
        path.write_text(
            json.dumps(
                {
                    "agentBlueprintId": "blueprint-app-id",
                    "agentBlueprintClientSecret": secret,
                }
            )
        )
        os.chmod(path, 0o600)
        return path

    def test_blueprint_secret_filled_from_provider_when_config_empty(self, tmp_path: Path) -> None:
        # #19 walk §5b: the generated config no longer carries the secret;
        # the provider (keychain in production) supplies it after a restart.
        _seed_agent_env(tmp_path)
        self._provider({(self._TENANT, "blueprint-app-id"): "from-keychain"})

        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=self._gen(tmp_path, secret=""),
        )

        assert cfg.blueprint_client_secret == "from-keychain"

    def test_generated_config_secret_still_wins(self, tmp_path: Path) -> None:
        # Rotation safety: a stale keychain entry must not beat the value
        # `register --apply` just wrote into the generated config.
        _seed_agent_env(tmp_path)
        fake = self._provider({(self._TENANT, "blueprint-app-id"): "STALE"})

        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=self._gen(tmp_path, secret="FRESH"),
        )

        assert cfg.blueprint_client_secret == "FRESH"
        assert (self._TENANT, "blueprint-app-id") not in fake.asked

    def test_bf_secret_filled_from_provider_when_env_empty(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path, A365_BF_APP_ID="bf-app-id")  # no BF secret
        self._provider({(self._TENANT, "bf-app-id"): "bf-from-keychain"})

        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=self._gen(tmp_path, secret="sek"),
        )

        assert cfg.bf_client_secret == "bf-from-keychain"

    def test_agent_env_bf_secret_still_wins(self, tmp_path: Path) -> None:
        # #19 walk §5c: the documented .env fallback, deliberately selected.
        _seed_agent_env(tmp_path, A365_BF_APP_ID="bf-app-id", A365_BF_CLIENT_SECRET="from-env")
        self._provider({(self._TENANT, "bf-app-id"): "from-keychain"})

        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=self._gen(tmp_path, secret="sek"),
        )

        assert cfg.bf_client_secret == "from-env"

    def test_path_a_only_operator_is_unaffected(self, tmp_path: Path) -> None:
        # bf_app_id="" makes the (tenant, app) key unusable — must be a miss,
        # not a crash, and must not change the Path A result.
        _seed_agent_env(tmp_path)  # no BF identity at all
        self._provider({})

        cfg = load_bridge_config(
            slug="inbox-helper",
            webhook_url="https://hook",
            hermes_home=tmp_path,
            generated_config_path=self._gen(tmp_path, secret="sek"),
        )

        assert cfg.bf_app_id == ""
        assert cfg.bf_client_secret == ""
        assert cfg.blueprint_client_secret == "sek"

    def test_verify_probe_accepts_a_provider_supplied_secret(self, tmp_path: Path) -> None:
        # Round-1 HIGH finding: `activity-bridge verify` is the docs-designated
        # bridge preflight / CI gate, but it read the secret straight from the
        # generated config. An operator who followed the README's keychain flow
        # (store the secret, delete the plaintext line) got a hard ERROR on a
        # healthy deployment — and the remediation text sent them to
        # `register --apply`, which writes the plaintext secret back and
        # shadows the keychain entry.
        _seed_agent_env(tmp_path)
        self._provider({(self._TENANT, "blueprint-app-id"): "from-keychain"})

        probe, data = probe_generated_config(self._gen(tmp_path, secret=""), tenant_id=self._TENANT)

        assert probe.state != "error"
        assert data["client_secret"] == "from-keychain"
        assert "provider" in probe.detail

    def test_verify_probe_distinguishes_unreachable_provider(self, tmp_path: Path) -> None:
        from hermes_a365.secrets_provider import set_default_provider

        class Unreachable:
            name = "locked-store"

            def resolve(self, tenant: str, app_id: str) -> str | None:
                raise RuntimeError("locked")

        _seed_agent_env(tmp_path)
        set_default_provider(Unreachable())

        probe, _data = probe_generated_config(
            self._gen(tmp_path, secret=""), tenant_id=self._TENANT
        )

        assert probe.state == "error"
        assert "unreachable" in probe.detail
        assert "had none" not in probe.detail
        assert "register --apply" not in probe.detail
        assert "keychain store" not in probe.detail

    def test_serve_startup_distinguishes_unreachable_provider(self, tmp_path: Path) -> None:
        from hermes_a365.secrets_provider import set_default_provider

        class Unreachable:
            name = "locked-store"

            def resolve(self, tenant: str, app_id: str) -> str | None:
                raise RuntimeError("locked")

        _seed_agent_env(tmp_path)
        set_default_provider(Unreachable())

        with pytest.raises(BridgeConfigError, match="was unreachable") as exc_info:
            load_bridge_config(
                slug="inbox-helper",
                webhook_url="https://hook",
                hermes_home=tmp_path,
                generated_config_path=self._gen(tmp_path, secret=""),
            )
        detail = str(exc_info.value)
        assert "register --apply" not in detail
        assert "credential reset" not in detail
        assert "keychain store" not in detail

    def test_verify_uses_one_atomic_provider_result(self, tmp_path: Path) -> None:
        from hermes_a365.secrets_provider import set_default_provider

        class Recovering:
            name = "recovering-store"

            def __init__(self) -> None:
                self.calls = 0

            def resolve(self, tenant: str, app_id: str) -> str | None:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("temporarily locked")
                return "recovered-secret"

        provider = Recovering()
        _seed_agent_env(tmp_path)
        set_default_provider(provider)

        probe, data = probe_generated_config(self._gen(tmp_path, secret=""), tenant_id=self._TENANT)

        assert probe.state == "error"
        assert data == {}
        assert "unreachable" in probe.detail
        assert provider.calls == 1

    def test_verify_probe_still_errors_when_neither_tier_has_it(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        self._provider({})

        probe, data = probe_generated_config(self._gen(tmp_path, secret=""), tenant_id=self._TENANT)

        assert probe.state == "error"
        assert data == {}
        # The message must name both tiers so the operator knows the provider
        # was consulted, not bypassed.
        assert "provider" in probe.detail

    def test_verify_probe_reports_the_generated_config_tier(self, tmp_path: Path) -> None:
        _seed_agent_env(tmp_path)
        fake = self._provider({(self._TENANT, "blueprint-app-id"): "STALE"})

        probe, data = probe_generated_config(
            self._gen(tmp_path, secret="FRESH"), tenant_id=self._TENANT
        )

        assert data["client_secret"] == "FRESH"
        assert "generated config" in probe.detail
        assert fake.asked == []  # provider not consulted when plaintext present

    @pytest.mark.parametrize("has_secret", [True, False])
    def test_verify_survives_a_provider_written_to_the_documented_interface(
        self, tmp_path: Path, has_secret: bool
    ) -> None:
        # Round-3 finding: both probe branches interpolated
        # `default_provider().name` unguarded, so a provider implementing only
        # the `resolve(tenant, app_id)` contract the README documented took
        # down the bridge preflight with AttributeError — on exactly the
        # keychain-only deployment this seam exists to support. run_verify
        # does not wrap the probe, so it escaped as a raw traceback.
        from hermes_a365.secrets_provider import set_default_provider

        class ReadmeProvider:  # no `name` attribute at all
            def resolve(self, tenant: str, app_id: str) -> str | None:
                return "from-vault" if has_secret else None

        _seed_agent_env(tmp_path)
        set_default_provider(ReadmeProvider())

        probe, data = probe_generated_config(self._gen(tmp_path, secret=""), tenant_id=self._TENANT)

        # Either branch must produce a probe result, never an exception.
        assert "ReadmeProvider" in probe.detail
        if has_secret:
            assert probe.state != "error"
            assert data["client_secret"] == "from-vault"
        else:
            assert probe.state == "error"


class TestSecurityRequestBoundary:
    def test_deeply_nested_json_returns_400_not_500(self) -> None:
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        body = b"[" * 2000 + b"]" * 2000
        with _client_for(cfg, capture=capture) as client:
            response = client.post(
                "/api/messages",
                content=body,
                headers={"Content-Type": "application/json"},
            )

        assert response.status_code == 400
        assert capture["webhook"] == []

    @pytest.mark.asyncio
    async def test_pre_auth_admission_rejects_excess_inflight_posts(
        self,
        rsa_keypair: tuple[rsa.RSAPrivateKey, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import asyncio

        import hermes_a365.activity_bridge as ab

        priv, jwk = rsa_keypair
        cfg = _cfg()
        cfg.blueprint_client_id = "bot-app-id"
        jwt_started = asyncio.Event()
        release_jwt = asyncio.Event()

        async def blocked_jwt(**_kwargs: Any) -> dict[str, str]:
            jwt_started.set()
            await release_jwt.wait()
            return {"aud": "bot-app-id", "iss": TEST_AAD_ISSUER, "azp": TEST_APX_AZP}

        monkeypatch.setattr(ab, "validate_inbound_jwt", blocked_jwt)
        monkeypatch.setattr(ab, "MAX_PRE_AUTH_IN_FLIGHT_POSTS", 1)
        token = _make_token(priv, aud=cfg.blueprint_client_id)
        capture: dict[str, Any] = {"webhook": [], "reply": [], "token": []}
        http_client = httpx.AsyncClient(transport=_serve_handler_factory(capture=capture, jwk=jwk))
        app = make_app(cfg, http_client=http_client)
        asgi = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=asgi, base_url="http://testserver") as client:
            admitted = asyncio.create_task(
                client.post(
                    "/api/messages",
                    json=_inbound_message_activity(),
                    headers={"Authorization": f"Bearer {token}"},
                )
            )
            await jwt_started.wait()
            rejected = await client.post(
                "/api/messages",
                json=_inbound_message_activity(conv_id="conv-two"),
                headers={"Authorization": f"Bearer {token}"},
            )
            release_jwt.set()
            accepted = await admitted

        assert rejected.status_code == 503
        assert rejected.json()["reason"] == "pre_auth_backlog_full"
        assert accepted.status_code == 200

    def test_oversized_body_is_rejected_before_json_or_auth(self) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        client = _client_for(_cfg(), capture=capture)

        response = client.post(
            "/api/messages",
            content=b"x" * (1024 * 1024 + 1),
            headers={"Content-Type": "application/json"},
        )

        assert response.status_code == 413
        assert capture["webhook"] == []

    def test_standalone_end_user_auth_precedes_webhook(self) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        cfg.allow_all_users = False
        cfg.allowed_users = ("user-allowed",)
        client = _client_for(cfg, capture=capture)

        response = client.post("/api/messages", json=_inbound_message_activity())

        assert response.status_code == 403
        assert capture["webhook"] == []

    @pytest.mark.parametrize(
        "activity_type",
        ["installationUpdate", "conversationUpdate", "typing", "endOfConversation"],
    )
    def test_platform_control_activity_acks_under_restrictive_user_allowlist(
        self, activity_type: str
    ) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        cfg.allow_all_users = False
        cfg.allowed_users = ("user-allowed",)
        activity = _inbound_message_activity()
        activity["type"] = activity_type
        activity["from"] = {"id": "system"}
        client = _client_for(cfg, capture=capture)

        response = client.post("/api/messages", json=activity)

        assert response.status_code == 200
        assert response.json() == {"status": "acked"}
        assert capture["webhook"] == []

    @pytest.mark.parametrize(
        "activity_type",
        [
            "messageReaction",
            "messageUpdate",
            "messageDelete",
            "event",
            "fooBar",
        ],
    )
    def test_serve_does_not_forward_non_webhook_contract_types(self, activity_type: str) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        activity = _inbound_message_activity()
        activity["type"] = activity_type
        if activity_type == "messageUpdate":
            activity["channelData"] = {"eventType": "undeleteMessage"}
        client = _client_for(cfg, capture=capture)

        response = client.post("/api/messages", json=activity)

        assert response.status_code == 200
        assert response.json() == {"status": "acked", "reason": "unhandled_type"}
        assert capture["webhook"] == []

    @pytest.mark.parametrize("activity_type", sorted(WEBHOOK_FORWARD_ACTIVITY_TYPES))
    def test_webhook_contract_forwarded_types(self, activity_type: str) -> None:
        activity = _inbound_message_activity()
        activity["type"] = activity_type
        if activity_type == "invoke":
            activity["name"] = "task/fetch"
        assert activity_forwards_to_webhook(activity) is True

    def test_authorization_accepts_any_normalized_activity_user_alias(self) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        cfg = _cfg()
        cfg.skip_jwt_validation = True
        cfg.allow_all_users = False
        cfg.allowed_users = ("opaque-channel-user",)
        activity = _inbound_message_activity()
        activity["from"] = {
            "aadObjectId": "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA",
            "id": "OPAQUE-CHANNEL-USER",
        }
        client = _client_for(cfg, capture=capture)

        response = client.post("/api/messages", json=activity)

        assert response.status_code == 200
        assert len(capture["webhook"]) == 1

    @pytest.mark.parametrize(
        ("conversation_type", "expected"),
        [
            (None, "dm"),
            ("personal", "dm"),
            ("groupChat", "group"),
            ("channel", "channel"),
            ("   ", "group"),
            ("futureSurface", "group"),
        ],
    )
    def test_chat_type_normalization_is_stable_and_fail_closed(
        self, conversation_type: str | None, expected: str
    ) -> None:
        activity = _inbound_message_activity()
        if conversation_type is None:
            activity["conversation"].pop("conversationType", None)
        else:
            activity["conversation"]["conversationType"] = conversation_type

        assert _activity_chat_type(activity) == expected

    @pytest.mark.parametrize("header", ["Bearer", "Bearer malformed", "Basic abc"])
    def test_malformed_authorization_never_reaches_unverified_jwt_peek(self, header: str) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        client = _client_for(_cfg(), capture=capture)

        with patch("hermes_a365.activity_bridge.peek_unverified_iss") as peek:
            response = client.post(
                "/api/messages",
                json=_inbound_message_activity(),
                headers={"Authorization": header},
            )

        assert response.status_code == 401
        assert response.json()["detail"] == "invalid bearer token"
        peek.assert_not_called()

    def test_oversized_authorization_never_reaches_unverified_jwt_peek(self) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        client = _client_for(_cfg(), capture=capture)
        token = f"a.{('x' * MAX_JWT_BYTES)}.c"

        with patch("hermes_a365.activity_bridge.peek_unverified_iss") as peek:
            response = client.post(
                "/api/messages",
                json=_inbound_message_activity(),
                headers={"Authorization": f"Bearer {token}"},
            )

        assert response.status_code == 401
        assert response.json()["detail"] == "invalid bearer token"
        peek.assert_not_called()

    def test_jwt_validation_detail_is_not_returned_to_caller(self) -> None:
        capture: dict[str, list[Any]] = {"webhook": [], "reply": [], "token": []}
        client = _client_for(_cfg(), capture=capture)
        failure = "attacker-kid and configured-policy-detail"

        with (
            patch("hermes_a365.activity_bridge.peek_unverified_iss", return_value=None),
            patch(
                "hermes_a365.activity_bridge.validate_inbound_jwt",
                new=AsyncMock(side_effect=JwtValidationError(failure)),
            ),
        ):
            response = client.post(
                "/api/messages",
                json=_inbound_message_activity(),
                headers={"Authorization": "Bearer a.b.c"},
            )

        assert response.status_code == 403
        assert response.json()["detail"] == "invalid bearer token"
        assert failure not in response.text

    def test_plain_http_webhook_requires_loopback_development_mode(self) -> None:
        with pytest.raises(BridgeConfigError, match="must use https"):
            make_app(_cfg("http://hook.test/responder"))

        cfg = _cfg("http://127.0.0.1:9999/responder")
        cfg.skip_jwt_validation = True
        app = make_app(cfg, http_client=MagicMock())
        assert app is not None


class TestUpnObjectIdResolver:
    UPN = "private+tag/alias#x@example.test"
    OID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    @pytest.mark.parametrize("state", ["resolved", "expired", "unresolved"])
    def test_resolved_alias_mapping_preserves_configured_spelling(self, monkeypatch, state):
        from hermes_a365 import activity_bridge as bridge

        configured = self.UPN.upper()
        policy = bridge.parse_sender_allowlist(
            {"A365_ALLOWED_USERS": configured}, source="test env"
        )
        cfg = _cfg()
        cfg.allowed_users = policy.allowed_users
        cfg.allowed_user_aliases = getattr(policy, "allowed_user_aliases", ())
        clock = [10.0]
        monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})
        resolver = bridge.UpnObjectIdResolver(
            cfg,
            fetch=lambda *_a, **_kw: BytesIO(json.dumps({"id": self.OID}).encode()),
            clock=lambda: clock[0],
        )
        if state != "unresolved":
            resolver.refresh()
        if state == "expired":
            clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS
        expected = {self.OID: configured} if state == "resolved" else {}
        assert resolver.resolved_aliases() == expected
        # Callers receive a snapshot and cannot mutate the cache through it.
        resolver.resolved_aliases().clear()
        assert resolver.resolved_aliases() == expected

    def test_partial_resolution_caches_each_entry_and_preserves_literals(self, monkeypatch, caplog):
        import logging

        from hermes_a365 import activity_bridge as bridge

        cfg = _cfg()
        cfg.allowed_users = bridge._parse_allowed_user_list(
            f"{self.UPN.upper()},missing@example.test,opaque-id"
        )
        cfg.allow_all_users = False
        clock = [10.0]
        calls = []
        token = MagicMock(return_value={"access_token": "sensitive-token"})
        monkeypatch.setattr(bridge, "acquire_token", token)

        def fetch(req, *, timeout):
            calls.append(req.full_url)
            assert timeout == 15
            if "missing%40" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, self.UPN, {}, None)
            assert (
                req.full_url
                == "https://graph.microsoft.com/v1.0/users/private%2Btag%2Falias%23x%40example.test?$select=id"
            )
            return BytesIO(json.dumps({"id": self.OID.upper()}).encode())

        resolver = bridge.UpnObjectIdResolver(cfg, fetch=fetch, clock=lambda: clock[0])
        with caplog.at_level(logging.INFO):
            resolver.refresh()
            resolver.refresh()
        assert len(calls) == 2
        token.assert_called_once()
        assert resolver.effective_allowed_users() == (*cfg.allowed_users, self.OID)
        assert cfg.allowed_users == (self.UPN, "missing@example.test", "opaque-id")
        assert "resolved 1 of 2 UPN/email allowlist entries to object IDs" in caplog.text
        assert "1 unresolved entries match no Path B sender" in caplog.text
        activity = _inbound_message_activity()
        activity["from"] = {"id": "opaque", "email": "missing@example.test"}
        assert bridge._activity_user_authorized(
            activity, allowed_users=resolver.effective_allowed_users(), allow_all=False
        )
        clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS
        assert resolver.effective_allowed_users() == cfg.allowed_users
        with caplog.at_level(logging.INFO):
            resolver.refresh()
        assert len(calls) == 4
        assert token.call_count == 2
        for record in caplog.records:
            assert self.UPN not in repr(record.__dict__)
            assert "missing@example.test" not in repr(record.__dict__)
            assert "sensitive-token" not in repr(record.__dict__)

    def test_removed_upn_object_id_dropped_immediately(self, monkeypatch):
        from hermes_a365 import activity_bridge as bridge

        cfg = _cfg()
        cfg.allowed_users = (self.UPN,)
        clock = [10.0]
        monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})
        resolver = bridge.UpnObjectIdResolver(
            cfg,
            fetch=lambda *_a, **_kw: BytesIO(json.dumps({"id": self.OID}).encode()),
            clock=lambda: clock[0],
        )
        resolver.refresh()
        cfg.allowed_users = ("other@example.test",)
        assert resolver.effective_allowed_users() == ("other@example.test",)
        assert resolver.resolved_aliases() == {}
        task = MagicMock(done=MagicMock(return_value=False))
        resolver._refresh_task = task
        resolver._stale_until = clock[0] + bridge.UPN_OBJECT_ID_GRACE_SECONDS
        assert resolver.effective_allowed_users(allow_stale=True) == ("other@example.test",)
        assert resolver.resolved_aliases(allow_stale=True) == {}

    def test_graph_miss_or_different_object_id_drops_previous(self, monkeypatch):
        import urllib.error

        from hermes_a365 import activity_bridge as bridge

        other = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        cfg = _cfg()
        cfg.allowed_users = (self.UPN,)
        clock = [10.0]
        monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})

        def hit(*_a, **_kw):
            return BytesIO(json.dumps({"id": self.OID}).encode())

        resolver = bridge.UpnObjectIdResolver(cfg, fetch=hit, clock=lambda: clock[0])
        resolver.refresh()
        clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS

        def miss(req, *, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, "x", {}, None)

        resolver._fetch = miss
        resolver._refresh_task = MagicMock(done=MagicMock(return_value=False))
        resolver._stale_until = clock[0] + bridge.UPN_OBJECT_ID_GRACE_SECONDS
        resolver.refresh()
        assert resolver.effective_allowed_users(allow_stale=True) == (self.UPN,)
        assert resolver.resolved_aliases(allow_stale=True) == {}

        resolver = bridge.UpnObjectIdResolver(cfg, fetch=hit, clock=lambda: clock[0])
        resolver.refresh()
        clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS
        resolver._fetch = lambda *_a, **_kw: BytesIO(json.dumps({"id": other}).encode())
        resolver._refresh_task = MagicMock(done=MagicMock(return_value=False))
        resolver._stale_until = clock[0] + bridge.UPN_OBJECT_ID_GRACE_SECONDS
        resolver.refresh()
        assert self.OID not in resolver.effective_allowed_users(allow_stale=True)
        assert self.OID not in resolver.resolved_aliases(allow_stale=True)

    def test_serve_path_b_grace_and_path_a_strict(self, monkeypatch):
        import threading
        import urllib.error
        from io import BytesIO

        from hermes_a365 import activity_bridge as bridge

        cfg = _cfg()
        cfg.allowed_users = (self.UPN,)
        cfg.allow_all_users = False
        clock = [100.0]
        entered, release = threading.Event(), threading.Event()
        created = []
        warmups = [0]

        def fetch(req, *, timeout):
            if warmups[0] == 0:
                warmups[0] += 1
                return BytesIO(json.dumps({"id": self.OID}).encode())
            entered.set()
            assert release.wait(5)
            raise urllib.error.HTTPError(req.full_url, 503, "x", {}, None)

        resolver_cls = bridge.UpnObjectIdResolver

        def factory(conf):
            result = resolver_cls(conf, fetch=fetch, clock=lambda: clock[0])
            created.append(result)
            return result

        monkeypatch.setattr(bridge, "UpnObjectIdResolver", factory)
        monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})
        monkeypatch.setattr(bridge.urllib.request, "urlopen", fetch)
        monkeypatch.setattr(bridge, "validate_inbound_jwt_bf", AsyncMock(return_value={"aud": "x"}))
        monkeypatch.setattr(bridge, "validate_inbound_jwt", AsyncMock(return_value={"aud": "x"}))
        reply = AsyncMock()
        monkeypatch.setattr(bridge, "forward_to_webhook", reply)
        activity = _inbound_message_activity()
        activity["from"] = {"id": "29:opaque", "aadObjectId": self.OID}
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))
        )
        issuers = iter([bridge.BF_ISSUER, "https://sts.windows.net/tenant"])

        def peek(_token):
            return next(issuers, bridge.BF_ISSUER)

        monkeypatch.setattr(bridge, "peek_unverified_iss", peek)
        with TestClient(bridge.make_app(cfg, http_client=client)) as tc:
            clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS
            assert (
                tc.post(
                    "/api/messages", json=activity, headers={"Authorization": "Bearer a.b.c"}
                ).status_code
                == 200
            )

            async def wait_for_graph():
                await asyncio.to_thread(entered.wait, 5)

            tc.portal.call(wait_for_graph)
            resolver = created[-1]
            assert resolver.effective_allowed_users() == (self.UPN,)
            assert resolver.resolved_aliases() == {}
            assert (
                tc.post(
                    "/api/messages",
                    json={**activity, "id": "path-a"},
                    headers={"Authorization": "Bearer a.b.c"},
                ).status_code
                == 403
            )
        release.set()

    @pytest.mark.parametrize(
        "raw",
        [None, 123, {}, [], "", "not-an-id", "a" * 32, "{aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa}"],
    )
    def test_rejects_malformed_guid(self, monkeypatch, raw):
        from hermes_a365 import activity_bridge as bridge

        cfg = _cfg()
        cfg.allowed_users = (self.UPN,)
        cfg.allow_all_users = False
        token = MagicMock(return_value={"access_token": "sensitive-token"})
        monkeypatch.setattr(bridge, "acquire_token", token)
        resolver = bridge.UpnObjectIdResolver(
            cfg, fetch=lambda *_a, **_kw: BytesIO(json.dumps({"id": raw}).encode())
        )
        resolver.refresh()
        assert resolver.effective_allowed_users() == (self.UPN,)
        assert cfg.allow_all_users is False

    @staticmethod
    def _http_error(code, retry_after=None):
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        return urllib.error.HTTPError("https://graph.invalid/x", code, "x", headers, None)

    def _failing_resolver(self, monkeypatch, entries, outcomes, clock):
        from hermes_a365 import activity_bridge as bridge

        cfg = _cfg()
        cfg.allowed_users = entries
        calls = []

        def fetch(req, *, timeout):
            calls.append(req.full_url)
            outcome = outcomes(len(calls), req.full_url)
            if isinstance(outcome, Exception):
                raise outcome
            return BytesIO(json.dumps({"id": outcome}).encode())

        monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})
        return bridge.UpnObjectIdResolver(cfg, fetch=fetch, clock=lambda: clock[0]), calls

    @pytest.mark.parametrize(
        ("failure", "wait"),
        [
            (lambda self: self._http_error(404), 300),
            (lambda self: self._http_error(403), 300),
            (lambda self: self._http_error(400), 300),
            (lambda self: self._http_error(401), 300),
            (lambda self: self._http_error(503), 60),
            (lambda self: self._http_error(500), 60),
            (lambda self: urllib.error.URLError("down"), 60),
            (lambda self: TimeoutError("slow"), 60),
        ],
        ids=["404", "403", "400", "401", "503", "500", "network", "timeout"],
    )
    def test_failed_lookup_is_retried_sooner_than_success_and_fails_closed(
        self, monkeypatch, failure, wait
    ):
        clock = [10.0]
        state = {"fail": True}
        resolver, calls = self._failing_resolver(
            monkeypatch,
            (self.UPN,),
            lambda _n, _u: failure(self) if state["fail"] else self.OID,
            clock,
        )
        resolver.refresh()
        assert len(calls) == 1
        assert resolver.effective_allowed_users() == (self.UPN,)
        state["fail"] = False
        clock[0] += wait - 1
        resolver.refresh()
        assert len(calls) == 1
        assert resolver.effective_allowed_users() == (self.UPN,)
        clock[0] += 1
        resolver.refresh()
        assert len(calls) == 2
        assert resolver.effective_allowed_users() == (self.UPN, self.OID)
        # A success is still cached for the full TTL.
        clock[0] += 3599
        resolver.refresh()
        assert len(calls) == 2

    def test_token_failure_retries_after_short_interval_and_fails_closed(self, monkeypatch):
        from hermes_a365 import activity_bridge as bridge

        cfg = _cfg()
        cfg.allowed_users = (self.UPN,)
        clock = [10.0]
        token = MagicMock(side_effect=[RuntimeError("down"), {"access_token": "t"}])
        monkeypatch.setattr(bridge, "acquire_token", token)
        resolver = bridge.UpnObjectIdResolver(
            cfg,
            fetch=lambda *_a, **_kw: BytesIO(json.dumps({"id": self.OID}).encode()),
            clock=lambda: clock[0],
        )
        resolver.refresh()
        assert resolver.effective_allowed_users() == (self.UPN,)
        clock[0] += 59
        resolver.refresh()
        assert token.call_count == 1
        clock[0] += 1
        resolver.refresh()
        assert token.call_count == 2
        assert resolver.effective_allowed_users() == (self.UPN, self.OID)

    def test_retry_only_replaces_expired_entries_and_restart_starts_fresh(self, monkeypatch):
        from hermes_a365 import activity_bridge as bridge

        other = "other@example.test"
        clock = [10.0]
        state = {"other": self._http_error(503)}

        def outcome(_n, url):
            return self.OID if "private" in url else state["other"]

        resolver, calls = self._failing_resolver(monkeypatch, (self.UPN, other), outcome, clock)
        resolver.refresh()
        assert len(calls) == 2
        state["other"] = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        clock[0] += 60
        resolver.refresh()
        # Only the failed entry is looked up again; the live id is untouched.
        assert len(calls) == 3 and "private" not in calls[-1]
        assert resolver.effective_allowed_users() == (
            self.UPN,
            other,
            self.OID,
            "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        )
        # Nothing is persisted: a new resolver looks every entry up again at once.
        fresh = bridge.UpnObjectIdResolver(resolver._cfg, fetch=resolver._fetch, clock=lambda: 0)
        fresh.refresh()
        assert len(calls) == 5

    def test_transient_failure_does_not_extend_an_expired_object_id(self, monkeypatch):
        from hermes_a365 import activity_bridge as bridge

        clock = [10.0]
        state = {"fail": False}
        resolver, _calls = self._failing_resolver(
            monkeypatch,
            (self.UPN,),
            lambda _n, _u: self._http_error(503) if state["fail"] else self.OID,
            clock,
        )
        resolver.refresh()
        clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS
        state["fail"] = True
        resolver._refresh_task = MagicMock(done=MagicMock(return_value=False))
        resolver._stale_until = clock[0] + bridge.UPN_OBJECT_ID_GRACE_SECONDS
        resolver.refresh()
        assert resolver.effective_allowed_users(allow_stale=True) == (self.UPN,)
        assert resolver.resolved_aliases(allow_stale=True) == {}
        clock[0] += 60
        state["fail"] = False
        resolver.refresh()
        assert resolver.effective_allowed_users() == (self.UPN, self.OID)

    @pytest.mark.parametrize(
        ("code", "header", "wait"),
        [
            (429, "120", 120),
            (503, "300", 300),
            (429, "5", 60),
            (429, "999999", 3600),
            (429, "1000000", 60),
            (429, "Wed, 21 Oct 2026 07:28:00 GMT", 60),
            (429, "-1", 60),
            (429, None, 60),
            (500, "300", 60),
        ],
    )
    def test_throttle_retry_after_is_honoured_and_stops_the_pass(
        self, monkeypatch, caplog, code, header, wait
    ):
        clock = [10.0]
        other = "other@example.test"
        other_oid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        state = {"fail": True}

        def outcome(_n, url):
            if state["fail"]:
                return self._http_error(code, header)
            return self.OID if "private" in url else other_oid

        resolver, calls = self._failing_resolver(monkeypatch, (self.UPN, other), outcome, clock)
        with caplog.at_level(logging.INFO):
            resolver.refresh()
        throttled = code in (429, 503)
        assert len(calls) == (1 if throttled else 2)
        clock[0] += wait - 1
        resolver.refresh()
        assert len(calls) == (1 if throttled else 2)
        state["fail"] = False
        clock[0] += 1
        resolver.refresh()
        # At the one shared deadline both due entries are looked up and resolved.
        assert len(calls) == (3 if throttled else 4)
        assert resolver.effective_allowed_users() == (self.UPN, other, other_oid, self.OID) or (
            resolver.effective_allowed_users() == (self.UPN, other, self.OID, other_oid)
        )
        for record in caplog.records:
            assert self.UPN not in repr(record.__dict__) and other not in repr(record.__dict__)
            assert "Retry-After" not in record.getMessage() and "GMT" not in record.getMessage()

    def test_repeated_throttle_on_first_entry_does_not_starve_later_entries(self, monkeypatch):
        clock = [10.0]
        second, third = "second@example.test", "third@example.test"
        oids = {
            "second": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "third": "cccccccc-cccc-cccc-cccc-cccccccccccc",
        }

        def outcome(_n, url):
            clock[0] += 2  # each Graph call takes time
            if "private" in url:
                return self._http_error(503)
            return oids["second"] if "second" in url else oids["third"]

        resolver, calls = self._failing_resolver(
            monkeypatch, (self.UPN, second, third), outcome, clock
        )
        resolver.refresh()
        assert len(calls) == 1
        deadlines = {expiry for _, expiry in resolver._cache.values()}
        assert len(deadlines) == 1  # one absolute backoff deadline for the whole pass
        for _ in range(3):
            clock[0] = max(clock[0], max(deadlines) + 1)
            resolver.refresh()
            deadlines = {expiry for _, expiry in resolver._cache.values()}
        effective = resolver.effective_allowed_users()
        assert oids["second"] in effective and oids["third"] in effective
        assert self.OID not in effective

    def test_throttled_pass_uses_one_deadline_for_throttled_and_skipped_entries(self, monkeypatch):
        clock = [10.0]
        names = ("second", "third", "fourth")
        entries = (self.UPN, *(f"{name}@example.test" for name in names))

        raised_at = []

        def outcome(n, url):
            if "second" in url or n == 2:  # the second lookup of the first pass throttles
                clock[0] += 13  # a slow throttled response
                raised_at.append(clock[0])
                return self._http_error(429, "120")
            return self.OID

        resolver, calls = self._failing_resolver(monkeypatch, entries, outcome, clock)

        def tick():  # every clock read advances time
            clock[0] += 1
            return clock[0]

        resolver._clock = tick
        resolver.refresh()
        assert len(calls) == 2
        cached = list(resolver._cache.values())
        assert cached[0][0] == self.OID and cached[0][1] > clock[0] + 3000
        assert cached[1][0] is None and cached[2][0] is None and cached[3][0] is None
        # The throttled entry and both skipped entries share one absolute deadline,
        # sampled when the throttled response arrives.
        assert cached[1][1] == cached[2][1] == cached[3][1]
        assert raised_at[0] + 120 < cached[1][1] <= raised_at[0] + 123
        clock[0] = cached[1][1]
        resolver.refresh()
        # Skipped entries (never attempted) go first; the resolved first entry is not due.
        assert [c.split("/users/")[1].split("%40")[0] for c in calls[2:]] == [
            "third",
            "fourth",
            "second",
        ]

    def test_skipped_due_entry_loses_its_expired_object_id_and_grace_admission(self, monkeypatch):
        from hermes_a365 import activity_bridge as bridge

        clock = [10.0]
        first, second = "first@example.test", "second@example.test"
        first_oid, second_oid = self.OID, "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        state = {"throttle": False}

        def outcome(_n, url):
            if state["throttle"]:
                return self._http_error(429, "120")
            return first_oid if "first" in url else second_oid

        resolver, calls = self._failing_resolver(monkeypatch, (first, second), outcome, clock)
        resolver.refresh()
        assert resolver.effective_allowed_users() == (first, second, first_oid, second_oid)
        clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS
        state["throttle"] = True
        resolver.refresh()
        # The earlier entry is throttled; the later one is skipped, not looked up.
        assert len(calls) == 3
        assert resolver._cache[first][0] is None and resolver._cache[second][0] is None
        assert resolver._cache[first][1] == resolver._cache[second][1] > clock[0]
        # Neither the live nor the Path B grace view admits the old object IDs.
        resolver._refresh_task = MagicMock(done=MagicMock(return_value=False))
        resolver._stale_until = clock[0] + bridge.UPN_OBJECT_ID_GRACE_SECONDS
        for stale in (False, True):
            assert resolver.effective_allowed_users(allow_stale=stale) == (first, second)
            assert resolver.resolved_aliases(allow_stale=stale) == {}
            activity = _inbound_message_activity()
            activity["from"] = {"id": "29:opaque", "aadObjectId": second_oid}
            assert not bridge._activity_user_authorized(
                activity,
                allowed_users=resolver.effective_allowed_users(allow_stale=stale),
                allow_all=False,
            )

    def test_staggered_throttles_do_not_starve_a_healthy_entry(self, monkeypatch):
        clock = [0.0]
        target_oid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        entries = ("b@example.test", "a@example.test", "target@example.test")
        seen = {"b": 0}

        def outcome(_n, url):
            if "target" in url:
                return target_oid
            if "/b%40" in url:
                seen["b"] += 1
                return self._http_error(500) if seen["b"] == 1 else self._http_error(503, "120")
            return self._http_error(503, "120")

        resolver, calls = self._failing_resolver(monkeypatch, entries, outcome, clock)
        due_passes = 0
        while clock[0] <= 1200 and not any("target" in c for c in calls):
            if resolver._cache[entries[2]][1] <= clock[0]:
                due_passes += 1
            resolver.refresh()
            clock[0] += 1
        # Bound: a due entry is attempted within N passes in which it is due (N = 3 entries).
        assert any("target" in c for c in calls)
        assert 1 <= due_passes <= len(entries)
        effective = resolver.effective_allowed_users()
        assert target_oid in effective and len(effective) == len(entries) + 1

    def test_tied_entries_keep_cache_order_not_domain_or_name_order(self, monkeypatch):
        clock = [10.0]
        entries = ("mid@zulu.test", "zed@alpha.test", "amy@beta.test")
        state = {"throttle": True}

        def outcome(_n, url):
            if "/mid%40" in url and state["throttle"]:
                return self._http_error(429, "120")
            return self.OID

        resolver, calls = self._failing_resolver(monkeypatch, entries, outcome, clock)

        def names():
            return [c.split("/users/")[1].split("%40")[0] for c in calls]

        resolver.refresh()
        assert names() == ["mid"]  # never-attempted ties keep cache order
        clock[0] += 120
        state["throttle"] = False
        resolver.refresh()
        assert names() == ["mid", "zed", "amy", "mid"]

    def test_concurrent_refresh_waits_then_serves_newly_due_entries(self, monkeypatch):
        import threading

        from hermes_a365 import activity_bridge as bridge

        first, second = "first@example.test", "second@example.test"
        second_oid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        cfg = _cfg()
        cfg.allowed_users = (first, second)
        monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})
        clock = [10.0]
        in_graph, release = threading.Event(), threading.Event()
        calls = []

        def fetch(req, *, timeout):
            calls.append(req.full_url)
            if "second%40" in req.full_url:
                return BytesIO(json.dumps({"id": second_oid}).encode())
            if len(calls) == 1:
                in_graph.set()
                assert release.wait(5)
                return BytesIO(json.dumps({"id": self.OID}).encode())
            raise urllib.error.HTTPError(req.full_url, 503, "x", {}, None)

        class SpyLock:  # signals when a second caller reaches the lock
            def __init__(self):
                self.inner, self.calls, self.waiting = threading.Lock(), 0, threading.Event()

            def acquire(self, blocking=True, timeout=-1):
                self.calls += 1
                if self.calls == 2:
                    self.waiting.set()
                return self.inner.acquire(blocking, timeout)

            def release(self):
                self.inner.release()

            def __enter__(self):
                return self.acquire()

            def __exit__(self, *_exc):
                self.release()

        resolver = bridge.UpnObjectIdResolver(cfg, fetch=fetch, clock=lambda: clock[0])
        resolver._lock = spy = SpyLock()
        resolver._cache[second] = (None, 20.0)  # not due when the first pass starts
        worker = threading.Thread(target=resolver.refresh)
        worker.start()
        assert in_graph.wait(5)
        clock[0] = 30.0  # the second entry becomes due while the first pass holds the lock
        waiter = threading.Thread(target=resolver.refresh)
        waiter.start()
        assert spy.waiting.wait(5)
        release.set()
        worker.join(5)
        waiter.join(5)
        assert not worker.is_alive() and not waiter.is_alive()
        # The waiter ran after the first pass, skipped the newly live id and served the new entry.
        assert [c.split("/users/")[1].split("%40")[0] for c in calls] == ["first", "second"]
        assert resolver.effective_allowed_users() == (first, second, self.OID, second_oid)

    @pytest.mark.parametrize("allow_all", [False, True], ids=["resolve", "allow-all"])
    def test_serve_lifespan_uses_resolution_without_changing_policy(self, monkeypatch, allow_all):
        from hermes_a365 import activity_bridge as bridge

        cfg = _cfg()
        cfg.allowed_users = (self.UPN,) if not allow_all else ()
        cfg.allow_all_users = allow_all
        token = MagicMock(return_value={"access_token": "sensitive-token"})
        fetch = MagicMock(
            side_effect=lambda *_a, **_kw: BytesIO(json.dumps({"id": self.OID}).encode())
        )
        monkeypatch.setattr(bridge, "acquire_token", token)
        monkeypatch.setattr(bridge.urllib.request, "urlopen", fetch)
        monkeypatch.setattr(bridge, "peek_unverified_iss", lambda _: bridge.BF_ISSUER)
        monkeypatch.setattr(bridge, "validate_inbound_jwt_bf", AsyncMock(return_value={"aud": "x"}))
        reply = AsyncMock()
        monkeypatch.setattr(bridge, "forward_to_webhook", reply)
        activity = _inbound_message_activity()
        activity["from"] = {"id": "29:opaque", "aadObjectId": self.OID}
        activity["recipient"] = {"id": "bot"}
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))
        )
        with TestClient(bridge.make_app(cfg, http_client=client)) as tc:
            response = tc.post(
                "/api/messages", json=activity, headers={"Authorization": "Bearer a.b.c"}
            )
            assert response.status_code == 200
            reply.assert_awaited_once()
            assert cfg.allowed_users == ((self.UPN,) if not allow_all else ())
            assert cfg.allow_all_users is allow_all
            if allow_all:
                token.assert_not_called()
                fetch.assert_not_called()
            else:
                token.assert_called_once()
                fetch.assert_called_once()


def test_upn_entry_never_admits_sender_with_different_aad_object_id(monkeypatch):
    from io import BytesIO

    from hermes_a365 import activity_bridge as bridge

    upn = TestUpnObjectIdResolver.UPN
    oid_x = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    oid_y = "ffffffff-1111-2222-3333-444444444444"
    cfg = _cfg()
    cfg.allowed_users = (upn,)
    cfg.allow_all_users = False
    monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})
    resolver = bridge.UpnObjectIdResolver(
        cfg,
        fetch=lambda *_a, **_kw: BytesIO(json.dumps({"id": oid_x}).encode()),
    )
    resolver.refresh()
    allowed = resolver.effective_allowed_users()
    hit = _inbound_message_activity()
    hit["from"] = {"id": "29:opaque", "aadObjectId": oid_x}
    miss = _inbound_message_activity()
    miss["from"] = {"id": "29:other", "aadObjectId": oid_y}
    assert _activity_user_authorized(hit, allowed_users=allowed, allow_all=False)
    assert not _activity_user_authorized(miss, allowed_users=allowed, allow_all=False)

    import urllib.error

    def denied(*_a, **_kw):
        raise urllib.error.HTTPError("https://x", 403, "x", {}, None)

    resolver2 = bridge.UpnObjectIdResolver(cfg, fetch=denied)
    resolver2.refresh()
    denied_users = resolver2.effective_allowed_users()
    assert not _activity_user_authorized(hit, allowed_users=denied_users, allow_all=False)


def test_path_b_sender_admitted_only_by_listed_object_id():
    oid_x = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    oid_y = "ffffffff-1111-2222-3333-444444444444"
    cfg = _cfg()
    cfg.allowed_users = (oid_x.upper(),)
    cfg.allow_all_users = False
    hit = _inbound_message_activity()
    hit["from"] = {"id": "29:opaque", "aadObjectId": oid_x}
    miss = _inbound_message_activity()
    miss["from"] = {"id": "29:other", "aadObjectId": oid_y}
    upn_only = _inbound_message_activity()
    upn_only["from"] = {"userPrincipalName": TestUpnObjectIdResolver.UPN}
    assert _activity_user_authorized(
        hit, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
    )
    assert not _activity_user_authorized(
        miss, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
    )
    assert not _activity_user_authorized(
        upn_only, allowed_users=cfg.allowed_users, allow_all=cfg.allow_all_users
    )


# ---- #325 v1.0.0: grace cap and resolver pins --------------------------------


def _resolved_resolver(monkeypatch, fetch_oid):
    from hermes_a365 import activity_bridge as bridge

    cfg = _cfg()
    cfg.allowed_users = (TestUpnObjectIdResolver.UPN,)
    clock = [10.0]
    monkeypatch.setattr(bridge, "acquire_token", lambda **_kw: {"access_token": "token"})
    state = {"oid": fetch_oid}
    resolver = bridge.UpnObjectIdResolver(
        cfg,
        fetch=lambda *_a, **_kw: BytesIO(json.dumps({"id": state["oid"]}).encode()),
        clock=lambda: clock[0],
    )
    resolver.refresh()
    return bridge, resolver, clock, state


def test_path_b_grace_never_revives_long_expired_object_id(monkeypatch):
    oid = TestUpnObjectIdResolver.OID
    bridge, resolver, clock, _ = _resolved_resolver(monkeypatch, oid)
    assert bridge.UPN_OBJECT_ID_TTL_SECONDS == 3600
    assert bridge.UPN_OBJECT_ID_GRACE_SECONDS == 15
    expiry = clock[0] + bridge.UPN_OBJECT_ID_TTL_SECONDS
    resolver._refresh_task = MagicMock(done=MagicMock(return_value=False))
    # Refresh started 5 s after expiry: still inside the 15 s window.
    clock[0] = expiry + 5
    resolver._stale_until = clock[0] + bridge.UPN_OBJECT_ID_GRACE_SECONDS
    assert oid in resolver.effective_allowed_users(allow_stale=True)
    assert resolver.resolved_aliases(allow_stale=True) == {oid: TestUpnObjectIdResolver.UPN}
    # Boundary: expiry + 15 s is already outside.
    clock[0] = expiry + bridge.UPN_OBJECT_ID_GRACE_SECONDS
    assert oid not in resolver.effective_allowed_users(allow_stale=True)
    # Idle for a day, then a request starts a refresh: the old id stays denied.
    clock[0] = expiry + 86400
    resolver._stale_until = clock[0] + bridge.UPN_OBJECT_ID_GRACE_SECONDS
    assert oid not in resolver.effective_allowed_users(allow_stale=True)
    assert resolver.resolved_aliases(allow_stale=True) == {}


def test_reassigned_upn_admits_new_object_id_after_refresh(monkeypatch):
    oid, other = TestUpnObjectIdResolver.OID, "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    bridge, resolver, clock, state = _resolved_resolver(monkeypatch, oid)
    assert oid in resolver.effective_allowed_users()
    clock[0] += bridge.UPN_OBJECT_ID_TTL_SECONDS
    state["oid"] = other
    resolver.refresh()
    assert oid not in resolver.effective_allowed_users()
    assert other in resolver.effective_allowed_users()
    assert resolver.resolved_aliases() == {other: TestUpnObjectIdResolver.UPN}
    hit = _inbound_message_activity()
    hit["from"] = {"id": "29:opaque", "aadObjectId": other}
    assert bridge._activity_user_authorized(
        hit, allowed_users=resolver.effective_allowed_users(), allow_all=False
    )

