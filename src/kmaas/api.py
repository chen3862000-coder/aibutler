from __future__ import annotations

import csv
import hmac
import io
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from kubernetes.client.exceptions import ApiException
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import BaseModel

from kmaas.auth import (
    current_principal,
    require_platform_admin,
    require_tenant_manage,
    require_tenant_models,
    require_tenant_read,
)
from kmaas.billing import configured_billing_store
from kmaas.dev_oidc import router as dev_oidc_router
from kmaas.models import ModelServiceSpec, TenantCreate, TenantSpec, TenantUpdate
from kmaas.store import TenantStore, configured_store
from kmaas.usage import configured_usage_store

logger = logging.getLogger("kmaas.audit")

USAGE_INGEST = Counter(
    "aibutler_usage_ingest_total", "Usage ingest results", ["result"]
)

API_REQUESTS = Counter(
    "aibutler_api_requests_total",
    "KMaaS API requests",
    ["method", "path", "status"],
)


class PricingIn(BaseModel):
    logicalModel: str
    inputPerMillion: float
    outputPerMillion: float
    rateVersion: str
    currency: str = "USD"


class AdjustmentIn(BaseModel):
    amountUsd: float
    reason: str
    category: str = "manual"
    reference: str | None = None


def spend_redis():
    """Redis client used for the currency breaker (spend + pricing snapshot)."""
    url = os.getenv("SPEND_REDIS_URL")
    if not url:
        return None
    import redis

    return redis.from_url(url, decode_responses=True)


def publish_pricing(client) -> None:
    """Snapshot pricing into Redis so the gateway can price estimates without a DB call."""
    for item in configured_billing_store().list_pricing():
        client.hset(
            f"aibutler:pricing:{item['logicalModel']}",
            mapping={
                "input": round(float(item["inputPerMillion"]) * 1_000_000),
                "output": round(float(item["outputPerMillion"]) * 1_000_000),
            },
        )


class UsageEventIn(BaseModel):
    event_id: str
    tenant_id: str
    principal_id: str
    logical_model: str
    backend: str | None = None
    request_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    usage_source: str = "provider-reported"
    outcome: str = "success"


def resource_for_tenant(
    name: str,
    spec: TenantSpec,
    existing_grants: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload = spec.model_dump(mode="json", by_alias=True, exclude={"name"})
    if spec.model_grants is None:
        payload["modelGrants"] = existing_grants or []
    return {
        "apiVersion": "kmaas.aibutler.dev/v1alpha1",
        "kind": "Tenant",
        "metadata": {"name": name},
        "spec": payload,
    }


def granted_models(tenant: dict[str, Any]) -> set[str]:
    spec = tenant.get("spec", {})
    grants = {grant["name"] for grant in spec.get("modelGrants", []) if grant.get("enabled", True)}
    if grants:
        return grants
    return set(spec.get("allowedModels", []))


def create_app(store: TenantStore | None = None) -> FastAPI:
    selected_store = store

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        nonlocal selected_store
        if selected_store is None:
            selected_store = configured_store()
        client = spend_redis()
        if client is not None:
            try:
                publish_pricing(client)
            except Exception:
                logger.exception("pricing_publish_failed")
        yield

    app = FastAPI(title="AIButler KMaaS", version="0.1.0", lifespan=lifespan)
    app.include_router(dev_oidc_router(require_platform_admin))

    @app.middleware("http")
    async def record_request(request: Request, call_next):
        response = await call_next(request)
        route = request.scope.get("route")
        template = getattr(route, "path", request.url.path)
        if template == "/metrics":
            return response
        API_REQUESTS.labels(
            method=request.method, path=template, status=str(response.status_code)
        ).inc()
        return response

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    def get_store() -> TenantStore:
        nonlocal selected_store
        if selected_store is None:
            selected_store = configured_store()
        return selected_store

    @app.post("/internal/usage")
    async def ingest_usage(events: list[UsageEventIn], request: Request) -> dict[str, Any]:
        expected = os.getenv("KMAAS_INTERNAL_TOKEN", "")
        supplied = request.headers.get("x-internal-token", "")
        if not expected or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=403, detail="Internal token required")
        try:
            inserted = configured_billing_store().ingest(
                [event.model_dump() for event in events]
            )
        except Exception as exc:
            USAGE_INGEST.labels(result="failure").inc()
            raise HTTPException(status_code=503, detail="Billing store is unavailable") from exc
        USAGE_INGEST.labels(result="success").inc()
        client = spend_redis()
        if client is not None and inserted:
            month = __import__("time").strftime("%Y-%m")
            for tenant_id, micro_usd in inserted:
                if micro_usd:
                    client.incrby(f"spend:{tenant_id}:{month}", micro_usd)
        return {"accepted": len(events), "inserted": len(inserted)}

    @app.post("/v1/pricing", dependencies=[Depends(require_platform_admin)])
    async def upsert_pricing(pricing: PricingIn) -> dict[str, Any]:
        """Add a versioned price. Existing events keep their recorded rate/cost."""
        try:
            created = configured_billing_store().add_pricing(pricing.model_dump())
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Billing store is unavailable") from exc
        client = spend_redis()
        if client is not None:
            client.hset(
                f"aibutler:pricing:{created['logicalModel']}",
                mapping={
                    "input": round(float(created["inputPerMillion"]) * 1_000_000),
                    "output": round(float(created["outputPerMillion"]) * 1_000_000),
                },
            )
        return created

    @app.post("/v1/tenants/{tenant_name}/adjustments")
    async def add_adjustment(
        tenant_name: str, adjustment: AdjustmentIn, request: Request
    ) -> dict[str, Any]:
        await require_tenant_manage(request, tenant_name)
        tenant = get_store().get(tenant_name)
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        try:
            return configured_billing_store().add_adjustment(
                tenant_name, adjustment.model_dump()
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Billing store is unavailable") from exc

    @app.get("/v1/tenants/{tenant_name}/usage/export")
    async def export_usage(tenant_name: str, request: Request) -> Response:
        """CSV export of tenant usage events for billing/showback systems."""
        await require_tenant_read(request, tenant_name)
        tenant = get_store().get(tenant_name)
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        try:
            rows = configured_billing_store().list_events(tenant_name)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Billing store is unavailable") from exc
        buffer = io.StringIO()
        fields = [
            "eventId",
            "observedAt",
            "logicalModel",
            "backend",
            "requestId",
            "inputTokens",
            "outputTokens",
            "totalTokens",
            "usageSource",
            "rateVersion",
            "costUsd",
            "currency",
            "outcome",
        ]
        writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        return Response(
            content=buffer.getvalue(),
            media_type="text/csv",
            headers={
                "content-disposition": f'attachment; filename="{tenant_name}-usage.csv"'
            },
        )

    @app.get("/v1/pricing", dependencies=[Depends(require_platform_admin)])
    async def list_pricing() -> dict[str, Any]:
        try:
            items = configured_billing_store().list_pricing()
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Billing store is unavailable") from exc
        return {"items": items}

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> dict[str, str]:
        try:
            get_store().list()
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Tenant store is unavailable") from exc
        return {"status": "ready"}

    @app.get("/v1/tenants", dependencies=[Depends(require_platform_admin)])
    async def list_tenants(request: Request) -> dict[str, Any]:
        return {"items": get_store().list()}

    @app.post("/v1/tenants", status_code=status.HTTP_201_CREATED)
    async def create_tenant(
        tenant: TenantCreate,
        request: Request,
        _: str = Depends(require_platform_admin),
    ) -> dict[str, Any]:
        resource = resource_for_tenant(tenant.name, tenant)
        try:
            created = get_store().create(resource)
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail="Tenant already exists") from exc
        except ApiException as exc:
            if exc.status == 409:
                raise HTTPException(status_code=409, detail="Tenant already exists") from exc
            raise HTTPException(status_code=503, detail="Tenant store is unavailable") from exc
        logger.info(
            "tenant.create",
            extra={
                "audit": {"actor": "platform-admin", "tenant": tenant.name, "result": "success"}
            },
        )
        return created

    @app.get("/v1/tenants/{name}")
    async def get_tenant(name: str, request: Request) -> dict[str, Any]:
        principal = await current_principal(request)
        if principal is None:
            await require_platform_admin(request)
        elif not principal.may_read_tenant(name):
            raise HTTPException(status_code=403, detail="Tenant read role required")
        item = get_store().get(name)
        if item is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        return item

    @app.put("/v1/tenants/{name}")
    async def update_tenant(
        name: str,
        tenant: TenantUpdate,
        request: Request,
    ) -> dict[str, Any]:
        principal = await current_principal(request)
        if principal is None:
            await require_platform_admin(request)
        elif not principal.may_manage_tenant(name):
            raise HTTPException(status_code=403, detail="Tenant management role required")
        existing = get_store().get(name)
        if existing is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        existing_grants = existing.get("spec", {}).get("modelGrants", [])
        updated = get_store().replace(name, resource_for_tenant(name, tenant, existing_grants))
        if updated is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        logger.info(
            "tenant.update",
            extra={"audit": {"actor": "platform-admin", "tenant": name, "result": "success"}},
        )
        return updated

    @app.delete("/v1/tenants/{name}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_tenant(name: str, _: str = Depends(require_platform_admin)) -> Response:
        deleted = get_store().delete(name)
        if not deleted:
            raise HTTPException(status_code=404, detail="Tenant not found")
        logger.info(
            "tenant.delete",
            extra={"audit": {"actor": "platform-admin", "tenant": name, "result": "accepted"}},
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/v1/tenants/{tenant_name}/usage")
    async def tenant_usage(
        tenant_name: str,
        request: Request,
    ) -> dict[str, Any]:
        await require_tenant_read(request, tenant_name)
        tenant = get_store().get(tenant_name)
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        try:
            billing = configured_billing_store().summary(tenant_name)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Billing store is unavailable") from exc
        try:
            gateway_observed = configured_usage_store().summary(tenant_name)
        except Exception:
            gateway_observed = []
        return {
            **billing,
            "note": (
                "Provider-reported tokens priced with versioned rates. "
                "Gateway-observed request counts are separate and not billing-grade."
            ),
            "gatewayObserved": gateway_observed,
        }

    @app.get("/v1/tenants/{tenant_name}/model-services")
    async def list_model_services(
        tenant_name: str,
        request: Request,
    ) -> dict[str, Any]:
        await require_tenant_read(request, tenant_name)
        tenant = get_store().get(tenant_name)
        if tenant is None or not tenant.get("spec", {}).get("enabled", True):
            raise HTTPException(status_code=404, detail="Tenant not found or disabled")
        namespace = f"tenant-{tenant_name}"
        return {"items": get_store().list_model_services(namespace)}

    @app.post("/v1/tenants/{tenant_name}/model-services", status_code=status.HTTP_201_CREATED)
    async def create_model_service(
        tenant_name: str,
        model_service: ModelServiceSpec,
        request: Request,
    ) -> dict[str, Any]:
        await require_tenant_models(request, tenant_name)
        tenant = get_store().get(tenant_name)
        if tenant is None or not tenant.get("spec", {}).get("enabled", True):
            raise HTTPException(status_code=404, detail="Tenant not found or disabled")
        if model_service.model_name not in granted_models(tenant):
            raise HTTPException(status_code=403, detail="Model is not enabled for this tenant")
        namespace = f"tenant-{tenant_name}"
        resource = {
            "apiVersion": "kmaas.aibutler.dev/v1alpha1",
            "kind": "ModelService",
            "metadata": {"name": model_service.model_name, "namespace": namespace},
            "spec": model_service.model_dump(mode="json", by_alias=True),
        }
        try:
            created = get_store().create_model_service(namespace, resource)
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail="Model service already exists") from exc
        except ApiException as exc:
            if exc.status == 409:
                raise HTTPException(status_code=409, detail="Model service already exists") from exc
            raise HTTPException(
                status_code=503, detail="Kubernetes model service store is unavailable"
            ) from exc
        logger.info(
            "model_service.create",
            extra={
                "audit": {
                    "actor": "platform-admin",
                    "tenant": tenant_name,
                    "model": model_service.model_name,
                }
            },
        )
        return created

    @app.put("/v1/tenants/{tenant_name}/model-services/{model_name}")
    async def update_model_service(
        tenant_name: str,
        model_name: str,
        model_service: ModelServiceSpec,
        request: Request,
    ) -> dict[str, Any]:
        await require_tenant_models(request, tenant_name)
        if model_name != model_service.model_name:
            raise HTTPException(status_code=422, detail="Path and body model names must match")
        tenant = get_store().get(tenant_name)
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        if model_name not in granted_models(tenant):
            raise HTTPException(status_code=403, detail="Model is not enabled for this tenant")
        namespace = f"tenant-{tenant_name}"
        if get_store().get_model_service(namespace, model_name) is None:
            raise HTTPException(status_code=404, detail="Model service not found")
        resource = {
            "apiVersion": "kmaas.aibutler.dev/v1alpha1",
            "kind": "ModelService",
            "metadata": {"name": model_name, "namespace": namespace},
            "spec": model_service.model_dump(mode="json", by_alias=True),
        }
        updated = get_store().replace_model_service(namespace, model_name, resource)
        if updated is None:
            raise HTTPException(status_code=404, detail="Model service not found")
        return updated

    @app.delete(
        "/v1/tenants/{tenant_name}/model-services/{model_name}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def delete_model_service(
        tenant_name: str,
        model_name: str,
        request: Request,
    ) -> Response:
        await require_tenant_models(request, tenant_name)
        if not get_store().delete_model_service(f"tenant-{tenant_name}", model_name):
            raise HTTPException(status_code=404, detail="Model service not found")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return app


app = create_app()
