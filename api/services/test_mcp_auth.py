"""Unit tests for Kiln MCP Cloudflare Access JWT verification & transport security."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import SimpleTestCase, override_settings
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from api.services.mcp_auth import (
    CloudflareAccessAuthError,
    CloudflareAccessMCPMiddleware,
    CloudflareAccessVerifier,
    build_transport_security_settings,
)


def _generate_rsa_pair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key, private_key.public_key()


class _StubJWKSClient:
    def __init__(self, public_key):
        self._public_key = public_key

    def get_signing_key_from_jwt(self, token: str):
        return SimpleNamespace(key=self._public_key)


class CloudflareAccessVerifierTests(SimpleTestCase):
    def setUp(self) -> None:
        self.private_key, self.public_key = _generate_rsa_pair()
        self.verifier = CloudflareAccessVerifier(
            team_domain="https://example-team.cloudflareaccess.com/",
            audience="test-aud-tag",
            jwks_client=_StubJWKSClient(self.public_key),
        )

    def _mint(self, **overrides) -> str:
        now = int(time.time())
        payload = {
            "aud": ["test-aud-tag"],
            "iss": "https://example-team.cloudflareaccess.com",
            "sub": "user-123",
            "email": "cook@example.com",
            "iat": now - 10,
            "exp": now + 300,
        }
        payload.update(overrides)
        return jwt.encode(payload, self.private_key, algorithm="RS256")

    def test_valid_jwt_returns_claims(self) -> None:
        token = self._mint()
        claims = self.verifier.verify(token)
        self.assertEqual(claims["email"], "cook@example.com")
        self.assertEqual(self.verifier.team_domain, "example-team.cloudflareaccess.com")
        self.assertEqual(
            self.verifier.certs_url,
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/certs",
        )

    def test_rejects_wrong_audience(self) -> None:
        token = self._mint(aud=["other-aud"])
        with self.assertRaises(CloudflareAccessAuthError):
            self.verifier.verify(token)

    def test_rejects_wrong_issuer(self) -> None:
        token = self._mint(iss="https://evil.cloudflareaccess.com")
        with self.assertRaises(CloudflareAccessAuthError):
            self.verifier.verify(token)

    def test_rejects_expired_token(self) -> None:
        token = self._mint(exp=int(time.time()) - 120)
        with self.assertRaises(CloudflareAccessAuthError):
            self.verifier.verify(token)

    def test_rejects_wrong_signature(self) -> None:
        other_priv, _ = _generate_rsa_pair()
        now = int(time.time())
        token = jwt.encode(
            {
                "aud": ["test-aud-tag"],
                "iss": "https://example-team.cloudflareaccess.com",
                "exp": now + 300,
            },
            other_priv,
            algorithm="RS256",
        )
        with self.assertRaises(CloudflareAccessAuthError):
            self.verifier.verify(token)


class CloudflareAccessMCPMiddlewareTests(SimpleTestCase):
    def setUp(self) -> None:
        self.private_key, self.public_key = _generate_rsa_pair()
        self.verifier = CloudflareAccessVerifier(
            team_domain="example-team.cloudflareaccess.com",
            audience="test-aud-tag",
            jwks_client=_StubJWKSClient(self.public_key),
        )

        async def _echo_app(scope, receive, send):
            claims = (scope.get("state") or {}).get("cf_access_claims") or {}
            resp = JSONResponse({"ok": True, "email": claims.get("email")})
            await resp(scope, receive, send)

        self.echo_app = _echo_app

    def _mint(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {
                "aud": ["test-aud-tag"],
                "iss": "https://example-team.cloudflareaccess.com",
                "email": "cook@example.com",
                "exp": now + 300,
            },
            self.private_key,
            algorithm="RS256",
        )

    def test_rejects_missing_header_when_verifier_active(self) -> None:
        app = CloudflareAccessMCPMiddleware(self.echo_app, verifier=self.verifier)
        client = TestClient(app)
        resp = client.post("/mcp")
        self.assertEqual(resp.status_code, 401)
        self.assertIn("Cf-Access-Jwt-Assertion", resp.json()["error"])

    def test_rejects_invalid_token(self) -> None:
        app = CloudflareAccessMCPMiddleware(self.echo_app, verifier=self.verifier)
        client = TestClient(app)
        resp = client.post("/mcp", headers={"Cf-Access-Jwt-Assertion": "not-a-jwt"})
        self.assertEqual(resp.status_code, 401)

    def test_allows_valid_token_and_attaches_claims(self) -> None:
        app = CloudflareAccessMCPMiddleware(self.echo_app, verifier=self.verifier)
        client = TestClient(app)
        resp = client.post("/mcp", headers={"Cf-Access-Jwt-Assertion": self._mint()})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True, "email": "cook@example.com"})

    @override_settings(MCP_CF_ACCESS_TEAM_DOMAIN="", MCP_CF_ACCESS_AUD="")
    def test_passes_through_when_unconfigured(self) -> None:
        app = CloudflareAccessMCPMiddleware(self.echo_app)
        client = TestClient(app)
        resp = client.post("/mcp")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True, "email": None})

    @override_settings(
        MCP_CF_ACCESS_TEAM_DOMAIN="example-team.cloudflareaccess.com",
        MCP_CF_ACCESS_AUD="",
    )
    def test_fails_closed_when_partially_configured(self) -> None:
        app = CloudflareAccessMCPMiddleware(self.echo_app)
        client = TestClient(app)
        with patch("api.services.mcp_auth.logger.error"):
            resp = client.post("/mcp")
        self.assertEqual(resp.status_code, 503)


class TransportSecuritySettingsTests(SimpleTestCase):
    def test_builds_host_allowlist_from_config(self) -> None:
        sec = build_transport_security_settings(
            ["kiln-mcp.example.com", "https://kiln.example.com/"]
        )
        self.assertTrue(sec.enable_dns_rebinding_protection)
        self.assertTrue(sec.validate_host)
        self.assertFalse(sec.validate_origin)
        self.assertIn("kiln-mcp.example.com", sec.allowed_hosts)
        self.assertIn("kiln-mcp.example.com:*", sec.allowed_hosts)
        self.assertIn("kiln.example.com", sec.allowed_hosts)
        self.assertIn("localhost:*", sec.allowed_hosts)
