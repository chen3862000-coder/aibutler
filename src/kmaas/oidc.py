from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import HTTPException

PLATFORM_ADMIN = "platform-admin"
TENANT_OWNER = "tenant-owner"
TENANT_ADMIN = "tenant-admin"
MODEL_DEVELOPER = "model-developer"
BILLING_VIEWER = "billing-viewer"
TENANT_VIEWER = "tenant-viewer"

TENANT_ADMIN_ROLES = frozenset({TENANT_OWNER, TENANT_ADMIN})
TENANT_MANAGE_ROLES = frozenset({TENANT_OWNER, TENANT_ADMIN})
TENANT_MODEL_ROLES = frozenset({TENANT_OWNER, TENANT_ADMIN, MODEL_DEVELOPER})
TENANT_READ_ROLES = frozenset(
    {TENANT_OWNER, TENANT_ADMIN, MODEL_DEVELOPER, BILLING_VIEWER, TENANT_VIEWER}
)


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity with tenant and role claims.

    Authorization helpers encode the delegation model: platform admins are global,
    while tenant roles only apply to the caller's own tenant.
    """
    subject: str
    tenant_id: str | None
    roles: frozenset[str]
    auth_method: str

    def is_platform_admin(self) -> bool:
        return PLATFORM_ADMIN in self.roles

    def owns(self, tenant_id: str) -> bool:
        return self.tenant_id == tenant_id

    def may_manage_tenant(self, tenant_id: str) -> bool:
        return self.is_platform_admin() or (
            self.owns(tenant_id) and bool(self.roles & TENANT_MANAGE_ROLES)
        )

    def may_manage_models(self, tenant_id: str) -> bool:
        return self.is_platform_admin() or (
            self.owns(tenant_id) and bool(self.roles & TENANT_MODEL_ROLES)
        )

    def may_read_tenant(self, tenant_id: str) -> bool:
        return self.is_platform_admin() or (
            self.owns(tenant_id) and bool(self.roles & TENANT_READ_ROLES)
        )


def oidc_config() -> dict[str, str] | None:
    issuer = os.getenv("OIDC_ISSUER", "").strip()
    jwks_url = os.getenv("OIDC_JWKS_URL", "").strip()
    audience = os.getenv("OIDC_AUDIENCE", "").strip()
    if not issuer or not jwks_url or not audience:
        return None
    return {"issuer": issuer, "jwks_url": jwks_url, "audience": audience}


class _JwksCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key = ""
        self._jwks: dict[str, Any] | None = None
        self._fetched_at = 0.0

    async def aget(self, url: str, max_age: float = 300) -> dict[str, Any]:
        import httpx

        with self._lock:
            fresh = self._jwks is not None and time.monotonic() - self._fetched_at < max_age
            if fresh and self._key == url:
                return self._jwks  # type: ignore[return-value]
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
        with self._lock:
            self._jwks = payload
            self._key = url
            self._fetched_at = time.monotonic()
        return payload


_jwks_cache = _JwksCache()


async def _signing_key(token: str, jwks_url: str) -> Any:
    header = jwt.get_unverified_header(token)
    kid = header.get("kid")
    jwks = await _jwks_cache.aget(jwks_url)
    keys = jwks.get("keys", [])
    for entry in keys:
        if kid is None or entry.get("kid") == kid:
            return jwt.PyJWK(entry).key
    raise HTTPException(status_code=401, detail="Unknown signing key")


async def verify_oidc_token(token: str) -> Principal:
    """Validate a JWT against the configured issuer/audience/JWKS and map claims.

    Requires exp/iss/aud/sub. `aibutler_tenant` and `aibutler_roles` drive all
    tenant authorization decisions.
    """
    config = oidc_config()
    if config is None:
        raise HTTPException(status_code=503, detail="OIDC is not configured")
    try:
        key = await _signing_key(token, config["jwks_url"])
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256", "ES256"],
            audience=config["audience"],
            issuer=config["issuer"],
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except HTTPException:
        raise
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid token: {exc}") from exc

    tenant_id = claims.get("aibutler_tenant")
    raw_roles = claims.get("aibutler_roles", [])
    if isinstance(raw_roles, str):
        raw_roles = [raw_roles]
    if not isinstance(raw_roles, list):
        raise HTTPException(status_code=401, detail="aibutler_roles must be a list")
    return Principal(
        subject=str(claims["sub"]),
        tenant_id=str(tenant_id) if tenant_id else None,
        roles=frozenset(str(role) for role in raw_roles),
        auth_method="oidc",
    )


async def prewarm() -> None:
    """Fetch JWKS during startup so the first inference request is not charged the
    cache-miss latency (Envoy's ext_authz timeout is small).
    """
    config = oidc_config()
    if config is None:
        return
    try:
        await _jwks_cache.aget(config["jwks_url"])
    except Exception:
        import logging

        logging.getLogger("aibutler.oidc").exception("jwks_prewarm_failed")


async def principal_from_bearer(authorization: str) -> Principal | None:
    if not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        return None
    if oidc_config() is None:
        return None
    # A JWT has three dot-separated segments; opaque dev tokens do not.
    if token.count(".") != 2:
        return None
    return await verify_oidc_token(token)
