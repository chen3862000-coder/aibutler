from __future__ import annotations

import hmac
import json
import os
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from kmaas.oidc import Principal, principal_from_bearer


@dataclass(frozen=True)
class ClientCredential:
    tenant_id: str
    principal_id: str
    allowed_models: frozenset[str]


def load_client_credentials() -> dict[str, ClientCredential]:
    raw = os.getenv("AIBUTLER_CLIENT_TOKENS", "")
    if not raw:
        return {}
    try:
        values: dict[str, Any] = json.loads(raw)
        return {
            token: ClientCredential(
                tenant_id=value["tenant_id"],
                principal_id=value["principal_id"],
                allowed_models=frozenset(value["allowed_models"]),
            )
            for token, value in values.items()
            if token and isinstance(value, dict)
        }
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("AIBUTLER_CLIENT_TOKENS must be a valid credential mapping") from exc


def resolve_client_credential(authorization: str | None) -> ClientCredential | None:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    supplied = authorization.removeprefix("Bearer ").strip()
    if not supplied:
        return None
    for token, credential in load_client_credentials().items():
        if hmac.compare_digest(supplied, token):
            return credential
    return None


def _bearer(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    return authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""


def oidc_available() -> bool:
    return bool(
        os.getenv("OIDC_ISSUER") and os.getenv("OIDC_JWKS_URL") and os.getenv("OIDC_AUDIENCE")
    )


async def current_principal(request: Request) -> Principal | None:
    if not oidc_available():
        return None
    try:
        return await principal_from_bearer(request.headers.get("authorization", ""))
    except HTTPException:
        return None


async def require_platform_admin(request: Request) -> str:
    """Accept either the static platform-admin token or an OIDC platform-admin role.

    Static tokens exist for local/bootstrap operations; OIDC is the production
    path.
    """
    supplied = _bearer(request)
    expected = os.getenv("KMAAS_ADMIN_TOKEN", "")
    if expected and supplied and hmac.compare_digest(supplied, expected):
        return "platform-admin"
    principal = await current_principal(request)
    if principal is not None and principal.is_platform_admin():
        return principal.subject
    raise HTTPException(status_code=403, detail="Platform administrator authorization required")


def _is_static_admin(request: Request) -> bool:
    supplied = _bearer(request)
    expected = os.getenv("KMAAS_ADMIN_TOKEN", "")
    return bool(expected and supplied and hmac.compare_digest(supplied, expected))


async def require_tenant_manage(request: Request, tenant_name: str) -> Principal | None:
    """Authorize tenant settings changes for the caller's tenant only.
    """
    if _is_static_admin(request):
        return None
    principal = await current_principal(request)
    if principal is None or not principal.may_manage_tenant(tenant_name):
        raise HTTPException(status_code=403, detail="Tenant management role required")
    return principal


async def require_tenant_models(request: Request, tenant_name: str) -> Principal | None:
    """Authorize model-service changes for the caller's tenant only.
    """
    if _is_static_admin(request):
        return None
    principal = await current_principal(request)
    if principal is None or not principal.may_manage_models(tenant_name):
        raise HTTPException(status_code=403, detail="Model management role required")
    return principal


async def require_tenant_read(request: Request, tenant_name: str) -> Principal | None:
    """Authorize tenant-scoped reads (usage/settings) for the caller's tenant only.
    """
    if _is_static_admin(request):
        return None
    principal = await current_principal(request)
    if principal is None or not principal.may_read_tenant(tenant_name):
        raise HTTPException(status_code=403, detail="Tenant read role required")
    return principal


def model_from_request(path: str, body: bytes) -> str | None:
    if path.startswith("/v1/models/"):
        return path.removeprefix("/v1/models/").split("/", 1)[0]
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    model = payload.get("model") if isinstance(payload, dict) else None
    return model if isinstance(model, str) else None


def authorize_inference(
    authorization: str | None,
    path: str,
    body: bytes,
) -> ClientCredential:
    credential = resolve_client_credential(authorization)
    if credential is None:
        raise HTTPException(status_code=403, detail="Invalid inference credential")
    model = model_from_request(path, body)
    if model is not None and model not in credential.allowed_models:
        raise HTTPException(status_code=403, detail="Model is not enabled for this client")
    return credential
