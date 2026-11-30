# M0-M11 Implementation Status

Status is based on repository contents and live validation on the Docker Desktop Kubernetes cluster. “Implemented” does not imply production readiness.

| Milestone | Status | Verified scope | Remaining acceptance gaps |
| --- | --- | --- | --- |
| M0 Contracts and Scope | Implemented, research scope | Capability JSON Schema/catalog, RBAC matrix, routing and local-stack ADRs, secret/data policy | Formal threat-model review; version/API compatibility review for production |
| M1 Local Foundation | Implemented, live-tested | Docker Desktop baseline, PostgreSQL PVC, shared Envoy/LiteLLM in system namespace, KMaaS API/Operator, mode-600 ignored local credential bootstrap, locked Python image build | Production secret store, TLS, backups, SLOs and resource profile |
| M2 Envoy/LiteLLM | Implemented, live-tested | Envoy-only client entry, fail-closed ext_authz, trusted tenant context, KMaaS-generated versioned Envoy/LiteLLM config, tenant-grant-filtered catalog, per-Envoy replica local rate limit and connection cap, JSON telemetry, LiteLLM/PostgreSQL usage initialization | Distributed tenant rate limits, per-tenant policy emission, production identity provider, streaming contract suite, request-specific circuit-breaker policy and load tests |
| M3 KServe | Implemented, live-tested | KServe v0.21.0 Standard installed; six InferenceServices Ready; Pod-to-host networking validated; real Qwen 2.5 0.5B chat verified through Envoy -> LiteLLM -> KServe proxy -> host runtime | Cloud GPU runtime and serving other model families remain untested |
| M4 Model Examples | Partly implemented | Real `all-MiniLM-L6-v2` ONNX embeddings deployed (384-dim normalized, semantic ranking verified); deterministic embedding and multimodal fixtures remain for contract tests; MobileNet adapter present | Multimodal endpoint is still a protocol fixture, not Gemma/vision inference; MobileNet still requires the vision image plus ONNX artifact |
| M5 KMaaS | Implemented, live-tested for shared Gateway slice | Python FastAPI and Kopf Operator; Tenant, ModelService, and shared MaaSGateway CRs; namespace/quota/network/RBAC reconciliation; ModelAccessPolicy and TenantQuota validation plus gateway enforcement; versioned config publication with revision/readiness gate; periodic drift reconcile; tenant-scoped discovery; live real LLM, embedding, and custom routes | Typed status conditions are implemented and covered by unit tests/server-side dry run, but updated CRDs/operator condition transitions have not yet been applied and live-verified; dedicated per-tenant gateway profile is unimplemented; external-provider live verification pending the DeepSeek key; tenant deletion lifecycle lacks automated tests |
| M6 Tenant Isolation, Identity, RBAC | Implemented, live-tested (dev IdP) | OIDC/JWKS bearer validation with `aibutler_tenant` and `aibutler_roles` claims; delegated tenant-owner/admin/model-developer/billing-viewer authorization scoped to the caller's tenant; static dev tokens retained for local clients; spoofed path/tenant headers ignored; endpoint+method allowlist; deny-by-default membership; least-privilege split control plane; scoped NetworkPolicies | A production IdP (Keycloak/Entra) is not deployed — the in-cluster dev issuer is for local validation only; no full per-action permission matrix; credential rotation still requires a restart |
| M7 Quotas, Usage, FinOps | Implemented, live-tested (research scope) | Redis-backed distributed RPM/TPM and monthly token-budget circuit breaker shared across gateway replicas (429 on breach, denied requests do not consume quota); provider-reported usage from a LiteLLM callback into PostgreSQL with versioned pricing and computed cost; tenant-scoped usage API; Kubernetes ResourceQuota remains | Single pricing table per model (no per-currency/FX), no invoice/reconciliation workflow, budget is token-based rather than currency-based, and Redis is a single replica without persistence |
| M10 Observability and SLOs | Implemented, live-tested (research scope) | Prometheus scrapes Envoy admin, gateway-auth, KMaaS API, operator, and LiteLLM metrics; recording rules for request rate, 5xx ratio, and p95 latency; six alert rules; provisioned Grafana dashboard; JSON access logs with tenant/model fields | Metrics history is `emptyDir`; no Alertmanager delivery, no long-term retention, dashboards are starter-level, and host/node metrics are not collected |
| M11 FinOps Maturity | Implemented, live-tested (research scope) | Versioned pricing API with Redis snapshot; currency budget breaker (`tenant_budget_usd_exceeded`, check-only); GPU/capacity adjustments; net cost reporting; tenant-scoped CSV export | Budget is check-only (can briefly overshoot), single currency, no invoice reconciliation workflow, no FX, no price-approval flow, and GPU charges are manual adjustments rather than metered node-hours |

## Live Cluster Verified

- Local namespace baseline, CRDs, RBAC, PostgreSQL, Envoy, gateway-auth, LiteLLM, KMaaS, cert-manager, and KServe are installed.
- Envoy config validates with the pinned `envoyproxy/envoy:v1.36.7` image; both bootstrap and generated configs were validated.
- `MaaSGateway/shared` reconciles enabled tenant grants into versioned Envoy/LiteLLM ConfigMaps; both Deployments mount the active revision and must report available before the gateway reports Ready.
- Real inference is running end to end: `chat-local` (Qwen 2.5 0.5B 4-bit served by **vLLM-Metal** behind the KServe host proxy) and `embedding-minilm` (MiniLM ONNX inside KServe).
- `GET /v1/models` through Envoy returns only the caller's tenant-granted, published models.
- Real chat returned model `qwen2.5-0.5b-instruct-4bit` with non-zero token usage; real embeddings returned 384 normalized dimensions with related sentences scoring 0.83 vs -0.08 for unrelated text.
- `scripts/smoke-local.sh` passes discovery, real chat, real embeddings, unknown-endpoint denial, unauthorized-model denial, and invalid-key denial.
- Deny-by-default membership was verified live: emptying `allowedPrincipals` caused 403 and restoring membership restored 200.
- OIDC inference was verified end to end: a dev-issued JWT with `aibutler_tenant=marketing` returned 200 for discovery/chat/embeddings; cross-tenant reads returned 403; tenant-owner updates succeeded while a billing viewer was denied.
- Distributed quota breaker verified: the second 4000-token request in the same minute returned `429 tenant_tpm_exceeded`, with counters shared via Redis.
- Billing ledger verified: provider-reported tokens (101 chat + 3 embedding) were ingested by the LiteLLM callback and priced with the versioned rate table.
- Tenant disable sets empty ingress/egress NetworkPolicies and the Gateway denies the tenant; re-enabling restores desired policies.
- A tenant-specific alias (`chat-marketing`) routes to a ModelService in `tenant-marketing`, demonstrating tenant-owned physical model placement through the shared gateway.
- `ModelService` now supports predictor `nodeSelector`/`tolerations` and Tenant supports `maxGpu`, which renders `requests.nvidia.com/gpu` into the namespace quota. No GPU node pool exists on Docker Desktop, so scheduling is validated structurally, not on real accelerators.
- `ModelAccessPolicy` enforcement verified live: the granted model returned 200, an ungranted model and a non-member principal each returned 403.
- `TenantQuota` override verified live: lowering `tokensPerMinute` to 50 produced allow-then-429 (`tenant_tpm_exceeded`) with counters shared through Redis; deleting the quota restored normal limits.
- Gateway drift self-heal verified: after a plain `kubectl apply -k deploy` reset the workload templates, the MaaSGateway timer republished the active revision and removed the broken ReplicaSet.
- M10 verified: all five scrape targets report `up`; Prometheus returns live Envoy/authz/publish series; both SLO and alert rule groups load; Grafana is healthy and the provisioned `AIButler MaaS` dashboard is discoverable.
- M11 verified: lowering a currency budget produced `429 tenant_budget_usd_exceeded` with spend/budget in micro-USD; a $3.50 `gpu-capacity` adjustment appeared as `adjustmentsUsd` with `netCostUsd`; the CSV export returned the tenant's events; a new price version left prior recorded rates unchanged.

## Explicit Non-Claims

- `embedding-default` and the multimodal endpoint remain deterministic contract fixtures; only `embedding-minilm` is real semantic inference.
- `mobilenet-demo` has no ONNX weights mounted; inference returns 503 until the vision image and artifact are supplied.
- Usage has two layers: provider-reported token/cost rows (billing-grade) and gateway-observed request counts (not billing-grade). Token budgets are enforced; currency budgets are check-only and can briefly overshoot.
- Namespace separation is not a strong-isolation certification; verify CNI enforcement on the target cluster.
- Envoy's local rate limit is per replica, not a distributed tenant quota. Metrics Server is absent, so HPAs report unknown metrics.
- The OIDC issuer is a dev-only in-cluster issuer; production requires a real IdP and key rotation. Dedicated MaaSGateway profiles are still unimplemented.
- DeepSeek is wired into the catalog, but live verification is pending the API key being placed in the `aibutler-secrets` secret.
- vLLM-Metal is installed at `~/.venv-vllm-metal` (0.33.0). The exFAT model volume regenerates AppleDouble `._*` files, so vLLM runs from a clean APFS copy produced by `scripts/start-host-runtime.sh`; the canonical weights still live under `/Volumes/ORICO/Models`.
