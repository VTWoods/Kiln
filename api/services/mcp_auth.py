"""Authentication & transport security helpers for Kiln's embedded MCP server."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlparse

import anyio
import jwt
from django.conf import settings
from mcp.server.transport_security import TransportSecuritySettings

logger = logging.getLogger(__name__)


class CloudflareAccessAuthError(Exception):
    """Raised when a Cloudflare Access JWT is missing, malformed, or invalid."""


class CloudflareAccessVerifier:
    """Verifies RS256 Cloudflare Access JWTs (Cf-Access-Jwt-Assertion) via JWKS."""

    def __init__(
        self,
        team_domain: str,
        audience: str,
        *,
        jwks_client: Any | None = None,
        leeway_seconds: int = 30,
    ) -> None:
        cleaned_domain = (
            (team_domain or "")
            .strip()
            .removeprefix("https://")
            .removeprefix("http://")
            .rstrip("/")
        )
        cleaned_aud = (audience or "").strip()
        if not cleaned_domain or not cleaned_aud:
            raise ValueError(
                "Both team_domain and audience are required for CloudflareAccessVerifier"
            )

        self.team_domain = cleaned_domain
        self.audience = cleaned_aud
        self.issuer = f"https://{cleaned_domain}"
        self.certs_url = f"{self.issuer}/cdn-cgi/access/certs"
        self.leeway_seconds = leeway_seconds
        self._jwks_client = jwks_client or jwt.PyJWKClient(
            self.certs_url,
            cache_keys=True,
            lifespan=3600,
        )

    def verify(self, token: str) -> dict[str, Any]:
        raw = (token or "").strip()
        if not raw:
            raise CloudflareAccessAuthError("missing Cloudflare Access JWT")

        try:
            signing_key = self._jwks_client.get_signing_key_from_jwt(raw)
            claims = jwt.decode(
                raw,
                signing_key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={"require": ["exp", "aud", "iss"]},
            )
        except jwt.PyJWTError as exc:
            raise CloudflareAccessAuthError(f"invalid Cloudflare Access JWT: {exc}") from exc
        except Exception as exc:
            raise CloudflareAccessAuthError(f"failed to verify Cloudflare Access JWT: {exc}") from exc

        if not isinstance(claims, dict):
            raise CloudflareAccessAuthError("unexpected JWT payload")
        return claims


def build_transport_security_settings(
    allowed_hosts: list[str] | None = None,
) -> TransportSecuritySettings:
    """Build MCP DNS-rebinding protection settings allowing localhost + configured hosts."""
    hosts: list[str] = [
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "[::1]",
        "[::1]:*",
    ]

    configured = (
        allowed_hosts
        if allowed_hosts is not None
        else list(getattr(settings, "MCP_ALLOWED_HOSTS", []))
    )
    for raw in configured:
        cleaned = (raw or "").strip()
        if not cleaned:
            continue
        if "://" in cleaned:
            parsed = urlparse(cleaned)
            cleaned = parsed.netloc or parsed.path
        cleaned = cleaned.rstrip("/")
        if not cleaned:
            continue
        if cleaned not in hosts:
            hosts.append(cleaned)
        if ":" not in cleaned and f"{cleaned}:*" not in hosts:
            hosts.append(f"{cleaned}:*")

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        validate_host=True,
        # Cloud MCP clients (such as Gemini) authenticate via Cloudflare Access OAuth/JWT
        # rather than same-origin browser cookies, and may omit or vary Origin headers.
        validate_origin=False,
    )


def _get_header(scope: dict[str, Any], name: bytes) -> str:
    target = name.lower()
    for raw_key, raw_val in scope.get("headers") or ():
        if raw_key.lower() == target:
            return raw_val.decode("latin-1").strip()
    return ""


async def _send_json_error(send: Any, status: int, message: str) -> None:
    body = json.dumps({"error": message}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class CloudflareAccessMCPMiddleware:
    """ASGI middleware enforcing Cloudflare Access JWT verification on /mcp when configured."""

    def __init__(
        self,
        app: Any,
        *,
        verifier: CloudflareAccessVerifier | None = None,
        team_domain: str | None = None,
        audience: str | None = None,
    ) -> None:
        self.app = app
        self._explicit_verifier = verifier
        self._team_domain_override = team_domain
        self._audience_override = audience
        self._cached_verifier_key: tuple[str, str] | None = None
        self._cached_verifier: CloudflareAccessVerifier | None = None

    def _resolve_verifier(self) -> tuple[CloudflareAccessVerifier | None, str | None]:
        if self._explicit_verifier is not None:
            return self._explicit_verifier, None

        team_domain = (
            self._team_domain_override
            if self._team_domain_override is not None
            else str(getattr(settings, "MCP_CF_ACCESS_TEAM_DOMAIN", "") or "")
        ).strip()
        audience = (
            self._audience_override
            if self._audience_override is not None
            else str(getattr(settings, "MCP_CF_ACCESS_AUD", "") or "")
        ).strip()

        if not team_domain and not audience:
            return None, None
        if not team_domain or not audience:
            return (
                None,
                "MCP Cloudflare Access auth is misconfigured (set both MCP_CF_ACCESS_TEAM_DOMAIN and MCP_CF_ACCESS_AUD)",
            )

        key = (team_domain, audience)
        if self._cached_verifier is None or self._cached_verifier_key != key:
            self._cached_verifier = CloudflareAccessVerifier(team_domain, audience)
            self._cached_verifier_key = key
        return self._cached_verifier, None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        verifier, config_error = self._resolve_verifier()
        if config_error:
            logger.error(config_error)
            await _send_json_error(send, 503, "MCP authentication is misconfigured")
            return

        if verifier is not None:
            token = _get_header(scope, b"cf-access-jwt-assertion")
            if not token:
                await _send_json_error(
                    send, 401, "Missing Cf-Access-Jwt-Assertion header"
                )
                return
            try:
                claims = await anyio.to_thread.run_sync(verifier.verify, token)
            except CloudflareAccessAuthError as exc:
                logger.warning("Rejected MCP request: %s", exc)
                await _send_json_error(send, 401, "Unauthorized")
                return

            scope = dict(scope)
            state = dict(scope.get("state") or {})
            state["cf_access_claims"] = claims
            scope["state"] = state

        await self.app(scope, receive, send)
