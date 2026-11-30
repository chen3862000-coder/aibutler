# AIButler MaaS Platform Architecture

## 1. Product Goal and Scope

AIButler aims to be a Model as a Service (MaaS) platform that can run across different infrastructure environments and serve individuals, research teams, and organizations of varying sizes. It provides unified inference APIs, an independent management control plane, and multi-tenant governance. Deployments can range from a local research cluster to organizational Kubernetes clusters and cloud environments.

The platform is not limited to chat LLMs. It is intended to manage and serve:

- LLM chat and text generation.
- Embedding, reranking, and other retrieval models.
- Multimodal models for image, audio, or video inputs and outputs. Specific models and quantization formats, such as the planned Gemma 4 8-bit experiment, must be validated against the selected runtime.
- Non-LLM deep-learning inference, including MobileNet classification, transfer-learning models, object detection, and custom models.
- Local, Kubernetes-hosted, cloud-hosted, and explicitly authorized external model services.

Applications use stable inference entry points, while operators and tenant administrators use separate management APIs. Application API compatibility is designed independently from infrastructure portability: client contracts should remain as consistent as practical, while deployment details may vary by Kubernetes distribution, cloud, accelerator, model format, and runtime.

## 2. Architecture Principles

1. **Unified data-plane entry point:** All external inference traffic enters through the Envoy Unified API Gateway for common ingress policy and routing.
2. **Protocol follows capability:** LiteLLM handles OpenAI-compatible LLM, embedding, and compatible multimodal requests. Non-compatible or non-LLM inference is routed by Envoy to a model adapter or serving API.
3. **Separate control and data planes:** KMaaS manages tenants, policies, platform services, and Kubernetes resources; it is not in the synchronous path of each inference request.
4. **Tenant isolation by default:** Identity, authorization, model visibility, resources, quotas, usage, and audit are tenant-scoped. Cross-tenant access requires explicit authorization.
5. **Declarative portability without assuming identical infrastructure:** Platform APIs and CRDs describe desired state, while clusters may use different storage, GPUs, networking, and inference runtimes.
6. **Explicit security and failure policy:** Private data must not be sent to an unauthorized provider during failover. Use least privilege, minimize exposure, and avoid unnecessary raw-content logging.
7. **Separate metering from settlement:** Telemetry, provider-reported usage, platform estimates, and final bills are different data. Research reports are not automatically authoritative billing records.

## 3. System Architecture

![AIButler MaaS system architecture](diagrams/aibutler-architecture.png)

The architecture and data-flow PNGs can be regenerated on macOS from the repository root with `swift docs/diagrams/render-diagrams.swift docs/diagrams`.

## 4. Inference and Management Data Flow

![AIButler MaaS inference and control-plane data flow](diagrams/aibutler-data-flow.png)

### MaaSGateway Ownership

Envoy and LiteLLM together form **MaaSGateway**, a first-party AIButler platform service. KMaaS owns and installs the shared gateway in the system namespace by default. Users and tenants do not install Envoy/LiteLLM or hand-author routing ConfigMaps; they declare model services and access grants through KMaaS resources. KMaaS publishes the validated intersection of the shared model catalog, ready serving backends, and enabled tenant grants.

The current shared profile compiles self-hosted KServe catalog entries into versioned LiteLLM model configuration and Envoy custom routes. Gateway configuration is staged in revisioned ConfigMaps, mounted by the Deployments, and activated with revision annotations. `MaaSGateway` reports Ready only after Envoy and LiteLLM have available replicas on the active revision. If activation or rollout fails, KMaaS restores the last Deployment templates. Tenant revocation removes the grant from the next configuration revision; the gateway auth layer also checks tenant policy before routing.

The local implementation supports self-hosted KServe catalog backends and custom HTTP model routes. External providers are wired through the same catalog grant model (DeepSeek is published with an `externalProviderAllowed` tenant grant; live verification requires the API key). Tenant-dedicated MaaSGateway instances are not implemented; shared system-scope is the only verified profile.

### Request Paths

- **Self-hosted OpenAI-compatible model:** `Client -> Envoy -> LiteLLM -> KServe InferenceService -> runtime`.
- **Non-LLM or custom API:** `Client -> Envoy -> KServe predictor/service` using an exact logical-model route.
- **Mac-hosted runtime:** LiteLLM targets the KServe proxy Service; the proxy forwards to the host process. KServe manages the proxy Pod, not the Mac runtime or model files.
- **Tenant authorization:** Envoy calls `gateway-auth` through ext_authz. That service derives tenant/principal from the client credential, reads the published MaaSGateway catalog, tenant grants, and access policies from a bounded background cache, reserves Redis quotas, and injects trusted tenant/logical-model headers. It does not synchronously call KMaaS on the inference path.

## 5. Reconciliation, Authorization, and Metering Flows

### Operator runtime model

The KMaaS Operator is a Kopf-based Python process that runs as `kmaas-operator` with its own ServiceAccount. Its reconciliation triggers are:

- **Watches** on `Tenant`, `ModelService`, `MaaSGateway`, `ModelAccessPolicy`, and `TenantQuota` for create/update events.
- **Timers** on each `ModelService` (10s) to refresh KServe readiness, on `Tenant` / policy / quota resources (30s) to publish authoritative top-level status, and on `MaaSGateway` (60s) to heal configuration drift.
- **Manual invocation** during development via `reconcile_all_gateways()`.

Every handler is idempotent: it reads current state, computes desired objects, applies them, and writes conditions back. Kopf persists its progress as annotations on the watched object, which is why the operator needs `update`/`patch` on the platform CRs in addition to `/status`.

### CR status and condition contract

Each CRD exposes the Kubernetes `status` subresource and a typed `status.conditions` list-map keyed by condition `type`. Conditions use `type`, `status` (`True`, `False`, or `Unknown`), `reason`, `message`, `lastTransitionTime`, and `observedGeneration`. The operator preserves a condition's transition timestamp while its status is unchanged and updates `observedGeneration` as it processes new spec generations. Top-level fields such as `ready`, `reason`, revisions, and resource references remain concise compatibility summaries; conditions are the detailed status contract. Kopf's per-handler diagnostics are not a substitute for these top-level conditions.

The condition types are resource-specific:

| Resource | Conditions | Meaning |
| --- | --- | --- |
| `Tenant` | `Ready`, `ResourcesReady` | `Ready` is false when the tenant is disabled; `ResourcesReady` can still be true when quarantine controls were applied successfully. |
| `ModelService` | `Ready` | Mirrors the managed KServe `InferenceService`: true when ready, unknown while pending, false when missing, disabled, or failed. KServe reason/message are surfaced when present. |
| `MaaSGateway` | `ConfigValid`, `RolloutReady`, `Ready` | Separates configuration validation from Envoy/LiteLLM activation; aggregate `Ready` is true only when both Deployments serve the active revision. |
| `ModelAccessPolicy` | `Ready` | Reports whether the policy references models/principals valid for the owning tenant and is enforced. |
| `TenantQuota` | `Ready` | Reports whether the quota specification is valid and available to gateway enforcement. |

For live inspection commands and transition interpretation, see [`VERIFY_TENANT_SETUP.md`](VERIFY_TENANT_SETUP.md).

### Tenant and ModelService reconciliation

![KMaaS operator reconciliation sequence](diagrams/aibutler-operator-sequence.png)

1. A platform admin or delegated tenant owner calls the KMaaS API with an OIDC JWT (or the local admin token).
2. The API authorizes the action, then creates or updates the `Tenant` CR.
3. The operator receives the watch event and validates the desired state.
4. For a tenant it converges the namespace, `ResourceQuota`, ingress/egress `NetworkPolicy`, and the tenant developer `Role`/`RoleBinding`. Disabled tenants are quarantined with empty policies instead of deleting data.
5. For a `ModelService` it creates or replaces the KServe `InferenceService` in the tenant namespace.
6. It publishes resource-specific conditions plus summary fields (`ready`, `reason`, `observedGeneration`) so the API and users can see progress and failure stage.
7. Tenant and ModelService changes also trigger a gateway refresh.

### Gateway publication and rollback

1. The operator lists the shared `MaaSGateway`, all tenants, and the enabled catalog.
2. `resolve_gateway_services` validates that each non-provider catalog entry references a **Ready** KServe `InferenceService` and derives the predictor Service DNS name. Disabled or unready backends are skipped.
3. `validate_provider_secrets` checks only Secrets reachable from enabled tenant grants, so unused provider entries cannot block the gateway.
4. `build_gateway_bundle` intersects enabled catalog models, matching `serviceRef`/`providerRef` values, and enabled tenant grants. It compiles:
   - an Envoy config with a Lua credential mux, ext_authz, a tenant-scoped discovery route, `/v1/*` LLM route, and one cluster per granted custom model;
   - a LiteLLM config with only the granted logical models;
   - the LiteLLM usage callback source.
5. A revision hash covers the Envoy config, LiteLLM config, and callback, so any behavioural change rolls the workloads.
6. Versioned ConfigMaps (`envoy-config-<rev>`, `litellm-config-<rev>`) are written **before** the Deployments are patched.
7. Both Deployments are patched to project/mount that revision, then the operator waits for updated and available replicas to match.
8. Only then does `MaaSGateway` report `ConfigValid=True`, `RolloutReady=True`, and `Ready=True` with `activeRevision` and `lastGoodRevision`.
9. If validation or rollout fails, conditions distinguish the failed stage, the previous Deployment templates are restored, and the last good revision keeps serving.

### Inference authorization

![Inference authorization, quota, and metering sequence](diagrams/aibutler-inference-sequence.png)

1. The client sends an OpenAI-compatible request with a Bearer credential to Envoy.
2. A Lua filter moves the credential to `x-aibutler-client-auth` and removes `authorization`, so the key injected later cannot be shadowed by the client value.
3. Envoy calls gateway-auth via ext_authz with the trusted method, path, and body.
4. gateway-auth authenticates: an OIDC JWT validated against cached JWKS, or a static local token. Tenant and roles come only from the credential/claims.
5. It enforces the endpoint allowlist (`/v1/models`, `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/rerank`, `/custom/<model>`), the tenant grant, and the published model.
6. It atomically reserves RPM, TPM, and monthly token budget in Redis. A breach returns 429 with a reason and **does not** consume units.
7. On success it returns trusted headers plus an internal LiteLLM key; on failure it returns 401/403/405/429 and no upstream credential.
8. Envoy forwards to LiteLLM (or a custom KServe cluster) with the injected credential.

### Metering

- LiteLLM invokes `aibutler_usage.handler` on success/failure. The callback reads tenant/principal/model from injected headers and posts provider-reported token counts to `POST /internal/usage`.
- KMaaS API prices the event from `aibutler.pricing` (versioned rate row) and inserts idempotently by `event_id`.
- Gateway-observed request counts are stored separately and are explicitly not billing-grade.
- Metering failures are logged and never block or fail the inference response.

## 6. Current Implementation Status

See [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md) for the verified local scope and non-claims. Current facts:

- The Docker Desktop baseline and KServe v0.21.0 Standard controllers are installed and exercised on the local cluster; this does not certify compatibility across Kubernetes environments.
- The shared `MaaSGateway/shared` resource is reconciled by KMaaS. The live revision is validated against both Envoy and LiteLLM Deployment revisions.
- The active local catalog publishes tenant-granted routes. Real inference runs for `chat-local` (Qwen 2.5 0.5B served by vLLM-Metal behind the KServe host proxy) and `embedding-minilm` (MiniLM ONNX inside KServe). The `embedding-default` and multimodal endpoints remain contract fixtures, and MobileNet lacks ONNX weights.
- Pod-to-host networking was validated: the KServe proxy reaches `host.docker.internal:8000`, where the host runtime serves the downloaded checkpoint.
- Authorization derives the target from the trusted request path, rejects unknown endpoints/methods, filters model discovery by tenant grant, and enforces deny-by-default tenant membership. The control plane runs as separate least-privilege `kmaas-api` and `kmaas-operator` identities, and NetworkPolicy limits gateway-auth and model-backend access to the intended workloads.
- Authentication supports OIDC/JWKS bearer tokens carrying tenant and role claims, with delegated tenant-owner/admin/model-developer/billing-viewer authorization. A dev-only in-cluster issuer is used for local validation; a production IdP is still required.
- Distributed RPM/TPM and monthly token-budget circuit breakers use Redis shared across gateway replicas. Currency budgets are check-only and can briefly overshoot.
- Usage combines provider-reported token/cost rows ingested by the LiteLLM callback with gateway-observed request attempts. It is not a finalized invoice, independent FinOps ledger, or hard spend control.

## 7. Component Responsibilities

| Component | Primary responsibilities | Should not be responsible for |
| --- | --- | --- |
| Envoy Unified API Gateway | Unified ingress; credential mux and ext_authz integration; route selection; generic local rate limit and connection cap; timeouts; circuit breaking; load balancing; metrics and access logs | Loading models, model lifecycle, authenticating requests itself, or authoritative token billing |
| gateway-auth (ext_authz service) | OIDC/JWKS and local static-token authentication; endpoint allowlist; tenant grant, published-model, and ModelAccessPolicy enforcement; Redis RPM/TPM/budget reservation; usage attribution; trusted-header and internal LiteLLM-key injection | Serving models, publishing gateway configuration, or owning the billing ledger |
| LiteLLM Proxy | LLM, embedding, and compatible multimodal protocol adaptation; KMaaS-generated logical-model/backend mapping; self-hosted LLM routing through KServe; external-provider routes; token-usage and model-cost signals | Bypassing KServe for self-hosted LLM runtimes; acting as the universal inference protocol for every non-LLM model or replacing the Kubernetes control plane |
| MaaSGateway (Envoy + LiteLLM) | First-party, KMaaS-managed inference data-plane product; one shared default installation and tenant-aware routes/policies; optional dedicated installation for an explicit high-isolation profile | Requiring tenants to deploy or configure gateway components; owning tenant desired state independently from KMaaS |
| KMaaS API / Control Plane | Management APIs, tenant and model-catalog management, policy validation, MaaSGateway lifecycle/config publication, asynchronous operations, and audit | Synchronous decisions in the inference request hot path |
| KMaaS Operator | Python Kubernetes Operator that watches platform CRDs and reconciles system MaaSGateway, namespaces, quotas, RBAC, network policies, model services, and versioned gateway configuration | Proxying inference traffic or implementing inference runtimes |
| KServe | Deployment, discovery, health, and lifecycle management for Kubernetes InferenceServices; standardized model-serving experiments | Managing macOS host processes outside Kubernetes |
| Model adapter / serving runtime | Exposing a runtime through a supported platform protocol; model-specific preprocessing, postprocessing, and health checks | Bypassing the Gateway's tenant authentication and policy entry point |
| PostgreSQL | Platform metadata and configuration; selected LiteLLM usage storage; persistent audit/FinOps data | Serving as the tenant-authorization boundary merely through database connectivity |
| Redis | Shared RPM/TPM and spend-budget state across gateway replicas, plus short-lived atomic counters | Acting as the only copy of a non-reconstructible ledger |
| Prometheus / Grafana / logs | Metrics, dashboards, alerts, and structured access logs for platform services, gateways, control plane, and inference services; distributed tracing remains target work | Persistently collecting sensitive raw prompts, images, or files by default |
| Cloudflare (optional) | Edge DNS, WAF, Access, Tunnel, and other ingress functions; optionally an authorized model provider | Running arbitrary KServe clusters or general GPU/vLLM workloads |

## 8. Gateway Boundaries and Inference Protocols

### Envoy Unified API Gateway

All client inference traffic enters through Envoy. Envoy provides ingress governance that is as independent of model-specific protocols as practical:

- TLS termination or trusted upstream identity validation, client-authentication integration, and tenant-context propagation.
- General concurrency and request-rate controls, request-body limits, connection/response timeouts, and overload protection.
- Traffic splitting, circuit breaking, bounded retries, and load balancing based on tenant, model, route, and service health.
- Routing LLM requests to LiteLLM and non-LLM or specialized APIs to the appropriate KServe/model-service endpoint.
- A consistent request ID and access metrics, logs, and distributed-tracing context that do not contain sensitive request content.

If Envoy rate limiting must be shared across replicas or tenants, use an explicit shared rate-limit service or store. Process-local limits are not global quotas. Model-level token budgets generally require LiteLLM usage signals or a dedicated usage/quota service; generic request-count limits alone cannot enforce them.

### LiteLLM and General Model APIs

LiteLLM handles LLMs, embeddings, and multimodal capabilities that have been verified to work through an OpenAI-compatible API. Self-hosted LLM backends are exposed to LiteLLM through KServe InferenceService endpoints, whether the runtime is inside Kubernetes or on a Mac host behind a KServe proxy. External providers can be configured as LiteLLM routes subject to tenant policy. Envoy should manage a distinct upstream cluster and health/circuit-breaking policy for LiteLLM. Avoid overlapping retries, limits, and failover behavior across both layers unless precedence and ownership are explicit.

Non-LLM models do not need to be disguised as chat APIs. The platform may expose capability-specific APIs such as classification, object detection, reranking, or embeddings, routed by Envoy to a KServe InferenceService or model adapter. The platform can define stable common request/response contracts while allowing model-specific extension fields and versioning incompatible capabilities explicitly.

Each model service published to the shared MaaSGateway catalog declares a capability contract: API/protocol version, input/output schema, streaming support, modalities, input limits, resource requirements, model version, compatibility, embedding dimensions/normalization where applicable, usage source, and data-handling policy. A Tenant grants access by logical name and matching `modelServiceRef`; KMaaS publishes only the intersection of enabled catalog entries, ready KServe backends, and enabled tenant grants. Contract-test the capabilities actually promised; “OpenAI-compatible” does not guarantee identical behavior.

## 9. Multi-Tenancy

### Tenant and Isolation Goals

A tenant may represent an individual, research group, business team, or organization. Each tenant has explicit identity, membership, namespace, resource budget, available model services, usage budget, and audit scope. Tenant boundaries apply at minimum to:

- **Identity and data plane:** Map authenticated principals to tenant identities. Clients must not impersonate another tenant by setting their own headers. A trusted Gateway/authentication layer establishes and propagates tenant context.
- **Kubernetes resources:** Create or map namespaces according to the tenant and deployment profile; configure ResourceQuota, LimitRange, RBAC, and NetworkPolicy. Do not treat namespace isolation alone as a complete security boundary.
- **Model authorization:** Tenants may call only enabled logical models and versions. External providers, data regions, and private-model policies can be controlled per tenant.
- **Quotas and usage:** Define configurable concurrency, request-rate, token/resource-usage, and budget policies. Metering records include at least a stable tenant ID, caller, logical model, backend, request ID, and usage source.
- **Data and audit:** Tenant-scope management APIs, configuration, and billing queries. Restrict cross-tenant access to logs, model artifacts, caches, object storage, and database records.

Not every MaaS user needs a dedicated namespace or cluster. Support isolation profiles such as namespace-level logical isolation in a shared cluster, tenant-specific node/resource pools, and dedicated clusters or data services for high-isolation tenants. The appropriate profile depends on the threat model, compliance requirements, and cost; a namespace alone is not equivalent to a strong security boundary.

### Implemented tenant controls (local profile)

| Control | Where it lives | What it enforces now | Current limitation |
| --- | --- | --- | --- |
| Identity and tenant scope | OIDC `aibutler_tenant` claim (or static dev token) | Every request maps to exactly one tenant; caller headers are ignored | Static tokens are for local use; a real IdP is required in production |
| Model visibility | `MaaSGateway` catalog + Tenant `modelGrants` | `/v1/models` and routing expose only granted, published models | Catalog is currently platform-wide; per-tenant catalog entries are not implemented |
| Invocation authorization | Envoy ext_authz → gateway-auth | Denies ungranted models, unknown endpoints/methods, disabled or deleting tenants | Enforcement is at the gateway; direct backend access must stay network-blocked |
| Quotas and budget | Redis counters + Tenant `tokensPerMinute` / `monthlyTokenBudget` / grant `maxRequestsPerMinute` | Distributed RPM/TPM/monthly token breaker across gateway replicas | Token budget, not currency; Redis is a single replica |
| Kubernetes resources | Operator-managed `tenant-<name>` namespace | ResourceQuota, LimitRange defaults, ingress/egress NetworkPolicies, tenant developer Role/RoleBinding | Namespace is one layer, not a strong isolation boundary |
| Tenant model workloads | `ModelService` CR in the tenant namespace | Operator creates a namespaced KServe `InferenceService`; KServe schedules the Pod | Shared platform models (`aibutler-models`) are not per-tenant isolated |
| Usage and cost | PostgreSQL `aibutler.usage_events` keyed by `tenant_id` | Per-tenant token and cost reporting | Gateway-observed counts are separate from billing-grade rows |

Tenants that need their own GPU capacity use a tenant-unique logical alias plus a dedicated node pool: a `ModelService` in `tenant-<name>` carries `nodeSelector`/`tolerations` and a GPU `resources` limit, and the Tenant sets `maxGpu` so the namespace quota caps accelerator requests. The catalog publishes e.g. `chat-marketing` pointing at that tenant's InferenceService, and only that tenant is granted it. See [`TENANT_ISOLATION_OPTIONS.md`](TENANT_ISOLATION_OPTIONS.md) for the documented evolution paths (shared alias with per-tenant backends, and dedicated gateways) with their trade-offs.

**Shared backend caveat:** the current catalog points at shared predictor Services in `aibutler-models`. Tenants are isolated logically (authorization, quota, usage, RBAC, network policy), but a shared predictor Pod serves every authorized tenant. Per-tenant model pods require a `ModelService` in `tenant-<name>` and, for strict isolation, a dedicated gateway/node-pool profile.

### Tenant Lifecycle

The intended management flow is: create/update tenant -> bind identities and roles -> assign namespace and isolation profile -> apply resource/network quotas -> authorize the model catalog -> publish Gateway/LiteLLM routes -> begin usage collection. When disabling a tenant, revoke credentials and routes while retaining audit and billing records according to policy. Resource deletion and data cleanup require an auditable lifecycle policy.

The MaaSGateway itself is a **system-level shared service by default**, deployed in a platform namespace such as `aibutler-system` (or a future dedicated `aibutler-gateway` namespace). Tenants declare access to logical models and their ModelServices; they do not own shared Envoy/LiteLLM Deployments, Services, provider configuration, or gateway credentials. KMaaS compiles these tenant-scoped declarations into shared gateway configuration while enforcing tenant identity and policy on every request.

An optional **dedicated gateway isolation profile** may provision tenant-specific Envoy/LiteLLM instances for explicit requirements such as independent scaling, separate provider credentials, network boundary, or operational ownership. This is not the default: it increases resource use and upgrade/configuration overhead. The MaaS service catalog must state whether a profile uses shared or dedicated gateway resources and its isolation guarantees.

## 10. Independent KMaaS Control Plane

KMaaS (Kubernetes MaaS Control Plane) is an independent management plane composed of a Python API/service and a Python Kubernetes Operator. The Operator expresses desired state through Kubernetes CRDs and creates, updates, or deletes target resources through reconciliation. Operations should be idempotent, retryable, and observable; status is reported through Kubernetes status fields and management APIs.

Introduce CRDs incrementally rather than over-abstracting early:

- `Tenant`: identity references, isolation profile, resource ceilings, model authorization, and lifecycle state.
- `MaaSGateway`: platform-level desired state for the shared Envoy/LiteLLM deployment, published model catalog, config revision, and rollout status. For the default profile, KMaaS manages one installation in the system namespace.
- `ModelService`: tenant-scoped reference to an inference service/runtime with protocol and capability metadata. The current gateway compiler resolves its namespaced KServe `InferenceService` predictor; it does not accept arbitrary tenant endpoint URLs.
- `ModelAccessPolicy` / `TenantQuota`: which logical models/services a tenant may call and the rate/concurrency/budget policies and scope.
- `ModelCatalogEntry` (or equivalent platform resource): published logical model, capability contract, one or more validated backend references, and data/provider policy without exposing provider credentials.

Finalize CRD names and fields only after validating the target KServe version, Operator SDK, Envoy configuration-delivery mechanism, LiteLLM config/API support, and multi-cluster requirements. KMaaS should use a least-privilege Kubernetes identity and must not store provider secrets in plaintext. Resource creation, quota changes, role grants, model publication, gateway config activation/rollback, and tenant deletion should produce audit events.

Gateway configuration reconciliation is explicit and staged: validate catalog/grant references and ready KServe predictors; render immutable revisioned Envoy/LiteLLM ConfigMaps; publish and update Deployment references; wait for both workloads to report the active revision; then mark `MaaSGateway` Ready. On validation or rollout failure, restore previous Deployment templates and retain/report the last good revision. The repository defines typed conditions for all five CRDs; the new condition contract and schema have unit and server-side dry-run coverage, while applying the updated CRDs/operator and inspecting live condition transitions remain local operational verification. A rehearsed failure/rollback drill also remains acceptance work. ConfigMap generation plus controlled Deployment rollout is the implemented local delivery mechanism; Envoy xDS and an external LiteLLM management API are not implemented.

To support different deployment sizes and locations, avoid tightly coupling the control plane to one cloud provider's APIs. Initially, one KMaaS deployment can manage one cluster; multi-cluster registration, scheduling, and failure domains can be added later. If the control plane is unavailable, published data-plane routes should continue with the last validated configuration or fail closed according to policy; inference requests must not depend on a live KMaaS query.

## 11. Identity and RBAC

RBAC has separate system-level and tenant-level scopes, and is distinct from authentication (establishing identity). Prefer principals, roles, and tenant claims that can map to OIDC/external identity providers; the specific identity provider can vary by deployment.

### System Roles

| Role | Permission boundary |
| --- | --- |
| Platform Administrator | Manage platform configuration, cluster registration, system policies, and system roles; sensitive actions are audited and preferably time-bound |
| Platform Operator | Operate platform services, cluster health, and explicitly authorized maintenance; no default access to tenant business data |
| Model Publisher | Register, validate, publish, or withdraw global catalog entries and model versions; cannot manage tenant membership or view tenant billing details |
| Security Auditor | Read system audit, identity grants, and security policies; no default access to raw inference content |

### Tenant Roles

| Role | Permission boundary |
| --- | --- |
| Tenant Owner | Manage tenant members, roles, enabled models, budgets, and tenant settings; cannot affect other tenants or system configuration |
| Tenant Admin | Manage tenant model access, API credentials, and resource settings within tenant limits; cannot grant system-admin privileges |
| Model Developer | Deploy/update model services within tenant authorization and view tenant model health and non-sensitive operational metrics |
| Application Developer | Create/manage approved application credentials, call authorized models, and view their own request usage |
| Billing Viewer | Read tenant usage, budget, and cost reports; cannot access model artifacts or manage credentials |
| Tenant Viewer | Read only the tenant catalog and service status explicitly authorized to them |

These are suggested starting roles. Before production, define a resource/action permission matrix for every API operation and enforce deny-by-default, least privilege, tenant-scope checks, credential rotation, and privileged-action auditing. Kubernetes ServiceAccount/RBAC, platform API RBAC, and model-call authorization are separate layers and must be configured independently.

## 12. Model Services and Inference Lifecycle

### Model and Runtime Abstraction

Decouple model artifacts from inference runtimes. A service definition should include model/code version, image or artifact source, integrity information, hardware/memory requirements, protocol adapter, scaling policy, and health checks. Different models may use different serving runtimes; model formats, quantization, accelerators, and vLLM/KServe compatibility must be validated in the target environment.

- **LLMs:** Self-hosted vLLM, `vllm-metal`, OMLX, and other compatible runtimes are exposed to LiteLLM through KServe. On Apple Silicon, a KServe InferenceService can run a proxy Pod to a host runtime; in Kubernetes/cloud, KServe can manage the model-serving runtime directly. Linux/Kubernetes cloud deployments can evaluate vLLM or another runtime compatible with the model.
- **Embeddings/rerankers:** Use an appropriate lightweight serving runtime; define dimensions, batching, and vector compatibility.
- **Multimodal models:** These may require specific tokenizers, vision/audio preprocessing, substantial GPU memory, or a specialized runtime. Do not assume a model in the Gemma family supports the target backend, 8-bit quantization, and multimodal API without validation.
- **Non-LLM deep learning:** Models such as MobileNet or transfer-learning models can use a KServe runtime or custom serving image with a typed prediction API and versioned schema/preprocessing/postprocessing.

### KServe Learning and Environment Paths

- Use the local Docker Desktop cluster to learn KServe installation, InferenceService, ServingRuntime, health checks, storage, and lifecycle behavior.
- The local self-hosted LLM route is Envoy -> LiteLLM -> KServe InferenceService -> host proxy -> Mac vLLM-Metal, OMLX, or another compatible runtime. LiteLLM addresses the KServe service, not the Mac runtime directly.
- The proxy InferenceService manages only its Kubernetes Pod and endpoint. It cannot start, stop, update, or scale the host model process; manage that process and its model files with host-side tooling.
- Separately attempt a model that actually runs inside Kubernetes, such as a small model that fits local resources, or a larger model later on Azure/another cloud GPU environment.
- `/Volumes/ORICO/Models` on Apple Silicon is a host path and is not automatically visible inside Pods. Validate Pod-to-host networking, Docker Desktop file sharing, and volume mounts.
- KServe installation mode, CRDs, runtimes, storage, and GPU configuration depend on versions and cluster environment; use executable deployment configuration and target-version documentation as the source of truth.

## 13. Data, Metering, Quotas, and Billing

Usage data may be produced at multiple layers, but its semantics must remain distinct:

- Envoy records request-level events, latency, status, route, and traffic dimensions; it does not infer token costs.
- LiteLLM can provide usage and cost signals for supported LLM providers. Preserve whether usage is provider-reported, estimated by LiteLLM, or missing.
- Non-LLM services record platform-defined units such as invocation count, input size, duration, resource consumption, or model-specific usage; do not force these into token units.
- Local/self-hosted model costs can use internal estimated rates by tenant, model, and hardware/resource time, with the rate version and estimation method recorded.
- An independent FinOps data model should use tenant ID, principal/app ID, model/service ID, request ID, backend, usage type, value, unit, source, rate version, and timestamp as key dimensions; support idempotent writes, corrections, and reconciliation.

LiteLLM storage may use PostgreSQL, but its internal schema is not the long-term platform ledger API. Platform metadata, LiteLLM data, and the FinOps ledger need explicit schema/access boundaries and backup policies. During research, start with LiteLLM LLM usage records and build tenant reports through event-based or scheduled aggregation.

Distinguish request RPM/concurrency protection, token TPM, Kubernetes resource quotas, and monetary budgets. Different controls may be enforced by Envoy, LiteLLM, the Operator/Kubernetes, or a quota service. Hard limits across Gateway replicas need shared state or atomic budget reservation; asynchronous metering can allow overspend windows. Define soft/hard thresholds, warning levels, concurrency semantics, upstream-failure behavior, and manual recovery for budget circuit breakers.

## 14. Deployment Profiles

| Environment | Typical use | Key implementation differences |
| --- | --- | --- |
| Single-node/local Kubernetes | Individual research, development, KServe learning | KMaaS installs shared Envoy/LiteLLM in the system namespace; KServe proxy can expose Mac-hosted vLLM-Metal/OMLX to LiteLLM; host process remains outside the cluster; constrained local models and resources |
| Shared organizational cluster | Research teams and small/medium organizations | One shared KMaaS-managed MaaSGateway plus KServe; tenant namespaces, policy, quotas and routes are provisioned from declarations; shared PostgreSQL/Redis services |
| Dedicated or cloud cluster | Large organizations, stronger isolation, or GPU workloads | AKS or other Kubernetes; system-scoped MaaSGateway by default, optionally dedicated gateway/data plane per isolation profile; GPU node pools, cloud storage, managed databases, identity/secrets |
| Hybrid deployment | Local development with cloud or edge inference | Controlled network between data plane and model services; explicit connectivity-failure, data-residency, latency, and provider-routing policies |

Cloudflare can provide edge DNS/WAF/Access/Tunnel or, when authorized, Workers AI. It cannot run arbitrary Kubernetes Operators, KServe, or GPU Pods. Cloudflare AI Gateway may overlap with Envoy and LiteLLM; if introduced, explicitly define which layer owns authoritative authentication, rate limiting, logging, and metering to prevent conflicting policies.

## 15. Security, Privacy, and Reliability

- Route all external inference traffic through Envoy; prevent applications from bypassing it to reach internal LiteLLM, KServe, or provider endpoints.
- Establish client identity and tenant ID through a trusted authentication chain. Strip or overwrite externally supplied tenant headers to prevent spoofing.
- Use restricted networking and service identities between Envoy, LiteLLM, and model services; use TLS/mTLS according to the environment. Expose and authorize admin APIs separately from inference APIs.
- Apply Kubernetes RBAC, NetworkPolicy, Pod Security, secret management, image provenance, and artifact access according to tenant threat levels. A namespace is one isolation control, not a complete strong-isolation guarantee.
- Do not give provider credentials to tenant applications or put them in images or ordinary logs. Tenant-supplied credentials require a dedicated secret-storage and access workflow.
- Explicitly configure routing, region, and retention for private/regulated data. Failover must not broaden data authorization.
- Keep raw prompts, images, audio, video, and prediction inputs/outputs out of logs by default. Apply tenant scope, access controls, retention limits, and redaction to logs, metrics, traces, and audit.
- Define backup, upgrade/rollback, and disaster-recovery policies for the control plane. If it is temporarily unavailable, the data plane should use the last validated configuration or follow an explicit fail-closed policy.

## 16. Observability

Use a consistent request/correlation ID and, where appropriate, controlled dimensions such as tenant, principal, logical model/service, backend, model version, and outcome. Separate platform-service SLOs from model-service metrics, including availability, latency, queueing, rejection, rate limiting, circuit breaking, resource consumption, and model-load status. Avoid high-cardinality user data or sensitive input in Prometheus labels.

## 17. Implementation Roadmap

1. Define the minimum platform API contract, tenant-identity propagation rules, threat model, and initial RBAC permission matrix.
2. Deploy Envoy, LiteLLM, and PostgreSQL on local Kubernetes; validate Envoy-to-LiteLLM routing, identity context, rate limits, and observability.
3. Install KServe and configure LiteLLM to call a KServe InferenceService that proxies to Mac-hosted vLLM-Metal or OMLX. Validate health/readiness propagation, host networking, concurrency limits, streaming, and failure behavior.
4. Separately deploy a model runtime inside Kubernetes using KServe, and configure LiteLLM to reach it through the KServe endpoint.
5. Add a platform `MaaSGateway` resource and have KMaaS own the shared Envoy/LiteLLM lifecycle in the system namespace; tenants must not prepare gateway deployments or configuration.
6. Reconcile tenant/model declarations into validated, versioned Envoy authorization/routes and LiteLLM logical-model/backend configuration. Verify create/update/revoke/rollback behavior and that failures preserve last-known-good routes.
7. Build tenant namespaces, ResourceQuota, baseline RBAC, and NetworkPolicies from Tenant intent; publish gateway access only after the referenced service and policy are ready.
8. Add tenant-scoped model catalogs and access policies; verify tenants cannot discover, invoke, or read usage belonging to another tenant.
9. Add embedding, multimodal, and non-LLM examples (such as MobileNet) to validate capability/protocol contracts beyond the LLM path.
10. Add shared rate-limit/budget state, idempotent usage events, and FinOps aggregation; define soft-limit and hard-circuit-breaker semantics.
11. Deploy the control plane and data plane to AKS or another target Kubernetes environment; validate cloud GPUs, model storage, managed services, and recovery procedures.
12. Add tenant-dedicated MaaSGateway, dedicated node pools, dedicated clusters, multi-cluster management, and edge ingress only as tenant scale and isolation needs require.
13. Add observability: scrape Envoy/LiteLLM/KMaaS/KServe metrics, publish dashboards and SLIs/SLOs, and wire alerts for gateway, quota, model, and reconcile failures.
14. Mature FinOps: currency budgets, price management with effective dating, invoice reconciliation, and showback/chargeback exports including GPU node-hour pricing.

## 18. Repository Status

This document combines the target architecture with the current local research implementation. Treat intended cloud/production capabilities separately from the verified scope summarized in [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md). Executable configuration, pinned versions, and automated tests are the source of truth as the repository evolves.
