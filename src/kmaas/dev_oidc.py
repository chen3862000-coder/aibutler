from __future__ import annotations

import os
import time
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

DEV_ENABLED = os.getenv("KMAAS_DEV_OIDC_ENABLED", "false").lower() == "true"
ISSUER = os.getenv("OIDC_ISSUER", "")
AUDIENCE = os.getenv("OIDC_AUDIENCE", "aibutler")
TOKEN_TTL_SECONDS = int(os.getenv("KMAAS_DEV_OIDC_TOKEN_TTL", "3600"))

_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_private_pem = _key.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
)
_public_numbers = _key.public_key().public_numbers()
_kid = "aibutler-dev-1"


def _b64(value: int) -> str:
    import base64

    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def jwks() -> dict[str, Any]:
    return {
        "keys": [
            {
                "kty": "RSA",
                "kid": _kid,
                "use": "sig",
                "alg": "RS256",
                "n": _b64(_public_numbers.n),
                "e": _b64(_public_numbers.e),
            }
        ]
    }


class TokenRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    tenant_id: str | None = Field(default=None, max_length=63)
    roles: list[str] = Field(default_factory=list, max_length=20)


def issue_token(request: TokenRequest) -> dict[str, Any]:
    if not DEV_ENABLED:
        raise HTTPException(status_code=404, detail="Dev OIDC issuer is disabled")
    if not ISSUER:
        raise HTTPException(status_code=503, detail="OIDC_ISSUER is not configured")
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": request.subject,
        "iat": now,
        "exp": now + TOKEN_TTL_SECONDS,
        "aibutler_roles": request.roles,
    }
    if request.tenant_id:
        claims["aibutler_tenant"] = request.tenant_id
    token = jwt.encode(claims, _private_pem, algorithm="RS256", headers={"kid": _kid})
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": TOKEN_TTL_SECONDS,
        "issuer": ISSUER,
        "audience": AUDIENCE,
    }


def router(require_admin: Any) -> APIRouter:
    """Dev-only OIDC issuer used to exercise JWKS validation locally."""
    api = APIRouter()

    @api.get("/.well-known/openid-configuration")
    async def discovery() -> dict[str, Any]:
        if not DEV_ENABLED:
            raise HTTPException(status_code=404, detail="Dev OIDC issuer is disabled")
        return {
            "issuer": ISSUER,
            "jwks_uri": f"{ISSUER}/dev/oidc/jwks",
            "response_types_supported": ["id_token"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
        }

    @api.get("/dev/oidc/jwks")
    async def dev_jwks() -> dict[str, Any]:
        if not DEV_ENABLED:
            raise HTTPException(status_code=404, detail="Dev OIDC issuer is disabled")
        return jwks()

    @api.post("/dev/oidc/token")
    async def dev_token(request: TokenRequest, _: str = require_admin) -> dict[str, Any]:
        return issue_token(request)

    return api
