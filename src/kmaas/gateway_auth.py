from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from kubernetes import client as kube_client
from kubernetes import config as kube_config
from kubernetes.watch import Watch
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from kmaas.oidc import Principal, principal_from_bearer
from kmaas.oidc import prewarm as prewarm_oidc
from kmaas.quota import (
    QuotaDecision,
    configured_quota_backend,
    estimate_token_parts,
    estimate_tokens,
)
from kmaas.usage import BackgroundUsageRecorder, PostgresUsageStore, UsageEvent, new_request_id

logger = logging.getLogger("aibutler.gateway_auth")
TENANT_GROUP = "kmaas.aibutler.dev"
TENANT_VERSION = "v1alpha1"
DISCOVERY_PATH = "/v1/models"
LLM_PATHS = frozenset({"/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/rerank"})


def _cache_max_age() -> float:
    return float(os.getenv("TENANT_POLICY_MAX_AGE_SECONDS", "30"))


def _cache_enabled() -> bool:
    return os.getenv("TENANT_POLICY_CACHE_ENABLED", "false").lower() == "true"


def _membership_required() -> bool:
    return os.getenv("TENANT_PRINCIPAL_ALLOWLIST_ENABLED", "true").lower() == "true"


def _namespace_scoped_by_tenant(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index namespaced policy CRs by tenant name (namespace `tenant-<name>`)."""
    indexed: dict[str, dict[str, Any]] = {}
    for item in items:
        metadata = item.get("metadata", {})
        namespace = metadata.get("namespace", "")
        if metadata.get("deletionTimestamp") or not namespace.startswith("tenant-"):
            continue
        indexed[namespace.removeprefix("tenant-")] = item
    return indexed


class TenantPolicyCache:
    """Background-refreshed policy snapshot; inference checks never query Kubernetes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grants: dict[str, dict[str, dict[str, Any]]] = {}
        self._principals: dict[str, set[str]] = {}
        self._published: dict[str, dict[str, Any]] = {}
        self._limits: dict[str, dict[str, int]] = {}
        self._policies: dict[str, dict[str, Any]] = {}
        self._last_refresh = 0.0
        self._started = False

    def replace(
        self,
        grants: dict[str, dict[str, dict[str, Any]]],
        principals: dict[str, set[str]],
        published: dict[str, dict[str, Any]],
        limits: dict[str, dict[str, int]] | None = None,
        policies: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Atomically swap the authorization snapshot used by the request path.

        Each entry is pre-filtered per tenant (grant name, matching serviceRef or
        provider permission) so the hot path never re-derives policy.
        """
        with self._lock:
            self._grants = grants
            self._principals = principals
            self._published = published
            self._limits = limits or {}
            self._policies = policies or {}
            self._last_refresh = time.monotonic()

    def _fresh_locked(self) -> bool:
        age = time.monotonic() - self._last_refresh
        return self._last_refresh > 0 and age <= _cache_max_age()

    def grant(self, tenant_id: str, model: str) -> dict[str, Any] | None:
        with self._lock:
            if not self._fresh_locked():
                return None
            return self._grants.get(tenant_id, {}).get(model)

    def allows(self, tenant_id: str, model: str) -> bool:
        with self._lock:
            if not self._fresh_locked():
                return False
            return model in self._grants.get(tenant_id, {})

    def principal_allowed(self, tenant_id: str, principal_id: str) -> bool:
        with self._lock:
            if not self._fresh_locked():
                return False
            allowed = self._principals.get(tenant_id)
            # Deny by default: an absent or empty membership list authorizes nobody.
            return bool(allowed) and principal_id in allowed

    def is_initialized(self) -> bool:
        with self._lock:
            return self._fresh_locked()

    def is_published(self, model: str) -> bool:
        with self._lock:
            return self._fresh_locked() and model in self._published

    def limits(self, tenant_id: str) -> dict[str, int]:
        with self._lock:
            if not self._fresh_locked():
                return {}
            return dict(self._limits.get(tenant_id, {}))

    def policy_allows(self, tenant_id: str, model: str, principal_id: str) -> bool:
        """Apply an optional ModelAccessPolicy on top of tenant grants.

        A policy narrows access: if it lists models, only those are callable; if it
        lists principals, only those may call. Absent/disabled policy means no extra
        restriction (tenant grants still apply).
        """
        with self._lock:
            if not self._fresh_locked():
                return False
            policy = self._policies.get(tenant_id)
            if not policy:
                return True
            models = policy.get("modelNames")
            if models and model not in models:
                return False
            principals = policy.get("allowedPrincipals")
            if principals and principal_id not in principals:
                return False
            return True

    def tenant_models(self, tenant_id: str) -> list[str]:
        with self._lock:
            if not self._fresh_locked():
                return []
            return sorted(self._grants.get(tenant_id, {}))

    def start(self) -> None:
        if self._started:
            return
        self._started = True

        def watch_tenants() -> None:
            """Continuously refresh tenant policy from the Kubernetes watch.

            Any tenant event triggers a full refresh because grants, limits and the
            published catalog interact; failures fail closed until a snapshot succeeds.
            """
            try:
                if os.getenv("KUBERNETES_SERVICE_HOST"):
                    kube_config.load_incluster_config()
                else:
                    kube_config.load_kube_config()
                api = kube_client.CustomObjectsApi()
                watcher = Watch()
                while True:
                    try:
                        snapshot = api.list_cluster_custom_object(
                            TENANT_GROUP, TENANT_VERSION, "tenants"
                        )
                        self.refresh(api, snapshot.get("items", []))
                        resource_version = snapshot.get("metadata", {}).get("resourceVersion")
                        for _event in watcher.stream(
                            api.list_cluster_custom_object,
                            TENANT_GROUP,
                            TENANT_VERSION,
                            "tenants",
                            resource_version=resource_version,
                            timeout_seconds=10,
                        ):
                            try:
                                tenants = api.list_cluster_custom_object(
                                    TENANT_GROUP, TENANT_VERSION, "tenants"
                                ).get("items", [])
                                self.refresh(api, tenants)
                            except Exception:
                                logger.exception("tenant_policy_refresh_failed")
                    except Exception:
                        logger.exception("tenant_policy_watch_failed")
                        time.sleep(2)
            except Exception:
                logger.exception("tenant_policy_watch_start_failed")

        threading.Thread(target=watch_tenants, name="tenant-policy-watch", daemon=True).start()

    def refresh(self, api: kube_client.CustomObjectsApi, tenants: list[dict[str, Any]]) -> None:
        """Rebuild the policy snapshot from the shared MaaSGateway and tenant CRs.

        Only enabled, non-deleting tenants with matching grants are admitted, and the
        snapshot is rejected unless the gateway reports Ready.
        """
        gateways = api.list_namespaced_custom_object(
            TENANT_GROUP, TENANT_VERSION, "aibutler-system", "maasgateways"
        )
        gateway = next(
            (
                item
                for item in gateways.get("items", [])
                if item.get("metadata", {}).get("name") == "shared"
            ),
            None,
        )
        if gateway is None or not gateway.get("status", {}).get("ready"):
            raise RuntimeError("Shared MaaSGateway is not ready")
        catalog = gateway.get("spec", {}).get("models", [])
        published = {model["name"]: model for model in catalog if model.get("enabled", True)}
        provider_names = {
            provider["name"] for provider in gateway.get("spec", {}).get("externalProviders", [])
        }

        quota_by_tenant = _namespace_scoped_by_tenant(
            api.list_cluster_custom_object(TENANT_GROUP, TENANT_VERSION, "tenantquotas").get(
                "items", []
            )
        )
        policy_by_tenant = _namespace_scoped_by_tenant(
            api.list_cluster_custom_object(
                TENANT_GROUP, TENANT_VERSION, "modelaccesspolicies"
            ).get("items", [])
        )

        grants: dict[str, dict[str, dict[str, Any]]] = {}
        principals: dict[str, set[str]] = {}
        limits: dict[str, dict[str, int]] = {}
        policies: dict[str, dict[str, Any]] = {}
        for tenant in tenants:
            metadata = tenant.get("metadata", {})
            name = metadata.get("name")
            # A tenant being deleted must stop authorizing immediately.
            if not name or metadata.get("deletionTimestamp"):
                continue
            spec = tenant.get("spec", {})
            if not spec.get("enabled", True):
                continue
            tenant_grants: dict[str, dict[str, Any]] = {}
            for grant in spec.get("modelGrants", []):
                if not grant.get("enabled", True):
                    continue
                model = published.get(grant.get("name", ""))
                if model is None:
                    continue
                if model.get("providerRef"):
                    if not grant.get("externalProviderAllowed", False):
                        continue
                    if model["providerRef"] not in provider_names:
                        continue
                elif grant.get("modelServiceRef") != model.get("serviceRef"):
                    continue
                tenant_grants[model["name"]] = grant
            grants[name] = tenant_grants
            principals[name] = set(spec.get("allowedPrincipals", []))
            quota = quota_by_tenant.get(name, {}).get("spec", {})
            limits[name] = {
                "tokensPerMinute": int(
                    quota.get("tokensPerMinute", spec.get("tokensPerMinute", 0)) or 0
                ),
                "monthlyTokenBudget": int(
                    quota.get("monthlyTokenBudget", spec.get("monthlyTokenBudget", 0)) or 0
                ),
                "maxRequestsPerMinute": int(quota.get("maxRequestsPerMinute", 0) or 0),
                "budgetUsdMonthly": float(
                    quota.get("budgetUsdMonthly", spec.get("budgetUsdMonthly", 0)) or 0
                ),
            }
            policy = policy_by_tenant.get(name)
            if policy and policy.get("spec", {}).get("enabled", True) is not False:
                policy_spec = policy.get("spec", {})
                policies[name] = {
                    "modelNames": set(policy_spec.get("modelNames", [])),
                    "allowedPrincipals": set(policy_spec.get("allowedPrincipals", [])),
                }
        self.replace(grants, principals, published, limits, policies)


tenant_policy_cache = TenantPolicyCache()

AUTHZ_DECISIONS = Counter(
    "aibutler_authz_decisions_total", "Inference authorization decisions", ["outcome"]
)
QUOTA_DENIALS = Counter(
    "aibutler_quota_denials_total", "Quota denials by reason", ["reason"]
)
AUTHZ_LATENCY = Histogram(
    "aibutler_authz_duration_seconds", "ext_authz decision latency"
)
USAGE_RECORDS = Counter(
    "aibutler_usage_records_total", "Gateway usage events written", ["result"]
)

_usage_lock = threading.Lock()
_usage_recorder: BackgroundUsageRecorder | None = None


def usage_recorder() -> BackgroundUsageRecorder | None:
    """Lazily create a best-effort usage writer; metering must never block inference."""
    global _usage_recorder
    database_url = os.getenv("USAGE_DATABASE_URL")
    if not database_url:
        return None
    with _usage_lock:
        if _usage_recorder is None:
            try:
                _usage_recorder = BackgroundUsageRecorder(PostgresUsageStore(database_url))
            except Exception:
                logger.exception("usage_store_init_failed")
                return None
    return _usage_recorder


def oidc_configured() -> bool:
    return bool(
        os.getenv("OIDC_ISSUER") and os.getenv("OIDC_JWKS_URL") and os.getenv("OIDC_AUDIENCE")
    )


def enforce_quota(
    tenant_id: str, model: str, body: bytes, is_custom_route: bool
) -> JSONResponse | None:
    """Reserve RPM/TPM/budget units atomically; return a 429 on breach.

    Reservation happens before the upstream call so concurrent gateway replicas
    cannot all pass at the edge of a limit. Denied requests do not consume quota.
    """
    backend = configured_quota_backend()
    if backend is None:
        return None
    limits = tenant_policy_cache.limits(tenant_id)
    grant = tenant_policy_cache.grant(tenant_id, model)
    rpm_limit = int((grant or {}).get("maxRequestsPerMinute", 0) or 0)
    if not rpm_limit:
        rpm_limit = int(limits.get("maxRequestsPerMinute", 0) or 0)
    estimated = 1 if is_custom_route else estimate_tokens(body)
    decision: QuotaDecision = backend.check_and_reserve(
        tenant_id,
        model,
        rpm_limit=rpm_limit,
        tpm_limit=int(limits.get("tokensPerMinute", 0)),
        monthly_token_budget=int(limits.get("monthlyTokenBudget", 0)),
        estimated_tokens=estimated,
    )
    if decision.allowed:
        budget_micro = round(float(limits.get("budgetUsdMonthly", 0) or 0) * 1_000_000)
        if budget_micro > 0 and not is_custom_route:
            prompt_tokens, completion_tokens = estimate_token_parts(body)
            allowed, spend_micro = backend.currency_ok(
                tenant_id,
                model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                budget_micro_usd=budget_micro,
            )
            if not allowed:
                QUOTA_DENIALS.labels(reason="tenant_budget_usd_exceeded").inc()
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": "Tenant quota exceeded",
                        "reason": "tenant_budget_usd_exceeded",
                        "spendMicroUsd": spend_micro,
                        "budgetMicroUsd": budget_micro,
                    },
                )
        return None
    QUOTA_DENIALS.labels(reason=decision.reason).inc()
    logger.warning(
        "quota_denied", extra={"tenant": tenant_id, "model": model, "reason": decision.reason}
    )
    return JSONResponse(
        status_code=429,
        content={
            "error": "Tenant quota exceeded",
            "reason": decision.reason,
            "rpm": decision.rpm,
            "tpm": decision.tpm,
            "budgetTokens": decision.budget_tokens,
        },
    )


def record_usage(request: Request, tenant_id: str, principal_id: str, model: str) -> None:
    recorder = usage_recorder()
    if recorder is None:
        return
    recorder.record(
        UsageEvent(
            tenant_id=tenant_id,
            principal_id=principal_id,
            logical_model=model,
            request_id=request.headers.get("x-request-id") or new_request_id(),
        )
    )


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
        credentials: dict[str, ClientCredential] = {}
        for token, value in values.items():
            if not token or not isinstance(value, dict):
                continue
            allowed = value.get("allowed_models", [])
            if not isinstance(allowed, list):
                raise TypeError("allowed_models must be a list")
            credentials[token] = ClientCredential(
                tenant_id=str(value["tenant_id"]),
                principal_id=str(value["principal_id"]),
                allowed_models=frozenset(str(item) for item in allowed),
            )
        return credentials
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("AIBUTLER_CLIENT_TOKENS must be a valid credential mapping") from exc


def model_from_request(body: bytes) -> str | None:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    model = payload.get("model") if isinstance(payload, dict) else None
    return model if isinstance(model, str) else None


def create_app() -> FastAPI:
    """Build the ext_authz service.

    The service performs authentication, tenant/model authorization, endpoint
    allowlisting, quota reservation and usage attribution, then returns trusted
    headers for Envoy plus the internal LiteLLM key for LLM routes.
    """

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await prewarm_oidc()
        if _cache_enabled():
            tenant_policy_cache.start()
        yield

    app = FastAPI(title="AIButler Inference Authorization", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.api_route(
        "/v1/authz/{original_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def authorize(request: Request) -> Response:
        with AUTHZ_LATENCY.time():
            response = await _authorize(request)
        AUTHZ_DECISIONS.labels(outcome=str(response.status_code)).inc()
        return response

    async def _authorize(request: Request) -> Response:
        # Envoy moves the client credential into x-aibutler-client-auth and
        # clears Authorization so the injected upstream key cannot be shadowed.
        authorization = request.headers.get(
            "x-aibutler-client-auth", request.headers.get("authorization", "")
        )
        supplied = (
            authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
        )

        principal: Principal | None = None
        if oidc_configured():
            try:
                principal = await principal_from_bearer(authorization)
            except HTTPException as exc:
                return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})

        credential = None
        if principal is None:
            for token, candidate in load_client_credentials().items():
                if supplied and hmac.compare_digest(supplied, token):
                    credential = candidate
                    break
        if principal is None and credential is None:
            logger.warning("inference_authorization_denied")
            return JSONResponse(status_code=403, content={"error": "Invalid inference credential"})

        tenant_id = principal.tenant_id if principal else credential.tenant_id
        principal_id = principal.subject if principal else credential.principal_id
        static_models = credential.allowed_models if credential else None
        if not tenant_id:
            return JSONResponse(status_code=403, content={"error": "Tenant claim is required"})

        if static_models is not None and _cache_enabled() and _membership_required():
            if not tenant_policy_cache.principal_allowed(tenant_id, principal_id):
                logger.warning("principal_not_authorized")
                return JSONResponse(
                    status_code=403,
                    content={"error": "Principal is not enabled for tenant"},
                )

        # The authorization target comes from the path Envoy used to reach this
        # service. Never trust client-supplied path or tenant headers.
        path = request.url.path.removeprefix("/v1/authz") or "/"
        method = request.method.upper()

        if path == DISCOVERY_PATH:
            if method != "GET":
                return JSONResponse(status_code=405, content={"error": "Method not allowed"})
            return Response(
                status_code=200,
                headers={
                    "x-aibutler-tenant-id": tenant_id,
                    "x-aibutler-principal-id": principal_id,
                    "x-aibutler-internal": "1",
                },
            )

        is_custom_route = path.startswith("/custom/")
        body = b""
        if is_custom_route:
            if method not in {"GET", "POST"}:
                return JSONResponse(status_code=405, content={"error": "Method not allowed"})
            model = path.removeprefix("/custom/").split("/", 1)[0]
        elif path in LLM_PATHS and method == "POST":
            body = await request.body()
            model = model_from_request(body)
        else:
            # Deny unknown endpoints before injecting any upstream credential.
            return JSONResponse(status_code=403, content={"error": "Endpoint is not authorized"})

        if not model:
            logger.warning("inference_authorization_denied")
            return JSONResponse(
                status_code=403, content={"error": "Inference request is not authorized"}
            )
        if static_models is not None and model not in static_models:
            logger.warning("inference_authorization_denied")
            return JSONResponse(
                status_code=403, content={"error": "Inference request is not authorized"}
            )

        if _cache_enabled():
            if not tenant_policy_cache.is_initialized():
                logger.warning("tenant_policy_cache_not_initialized")
                return JSONResponse(
                    status_code=503,
                    content={"error": "Tenant policy cache is not initialized"},
                )
            if not tenant_policy_cache.allows(tenant_id, model):
                logger.warning("tenant_policy_denied_or_stale")
                return JSONResponse(
                    status_code=403,
                    content={"error": "Tenant is disabled or model is not authorized"},
                )
            if not tenant_policy_cache.is_published(model):
                return JSONResponse(status_code=403, content={"error": "Model is not published"})
            if not tenant_policy_cache.policy_allows(tenant_id, model, principal_id):
                logger.warning("access_policy_denied")
                return JSONResponse(
                    status_code=403,
                    content={"error": "ModelAccessPolicy denies this request"},
                )

        denied = enforce_quota(tenant_id, model, body, is_custom_route)
        if denied is not None:
            return denied

        record_usage(request, tenant_id, principal_id, model)
        headers = {
            "x-aibutler-tenant-id": tenant_id,
            "x-aibutler-principal-id": principal_id,
            "x-aibutler-logical-model": model,
            "x-aibutler-internal": "1",
        }
        if is_custom_route:
            return Response(status_code=200, headers=headers)
        litellm_key = os.getenv("LITELLM_MASTER_KEY", "")
        if not litellm_key:
            logger.error("litellm_master_key_unconfigured")
            return JSONResponse(
                status_code=503, content={"error": "Inference gateway is not configured"}
            )
        headers["authorization"] = f"Bearer {litellm_key}"
        return Response(status_code=200, headers=headers)

    @app.get(DISCOVERY_PATH)
    async def list_models(request: Request) -> Response:
        if request.headers.get("x-aibutler-internal") != "1":
            return JSONResponse(status_code=403, content={"error": "Not authorized"})
        tenant_id = request.headers.get("x-aibutler-tenant-id", "")
        models = tenant_policy_cache.tenant_models(tenant_id)
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": name, "object": "model", "owned_by": "aibutler"} for name in models
                ],
            }
        )

    return app


app = create_app()
