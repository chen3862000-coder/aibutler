# AIButler MaaS Implementation Plan

## Purpose

This plan describes the staged target. M0-M7 now have a research implementation in this repository (M6 and M7 are partial); see [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md) for what has actually been verified. The order validates the inference path first, establishes KServe as the backend for self-hosted LLMs, then adds tenant lifecycle, authorization, metering, and cloud portability.

## Guiding Constraints

- MaaSGateway is a first-party platform service managed by KMaaS. Users consume its endpoint and declare tenant/model intent; they do not install or prepare Envoy or LiteLLM.
- Self-hosted LLM traffic follows `Client -> shared MaaSGateway (Envoy -> LiteLLM) -> KServe -> serving runtime`.
- For Mac-hosted vLLM-Metal or OMLX, KServe manages an in-cluster proxy and endpoint. It does not manage the Mac process.
- Non-LLM or incompatible custom APIs may follow `Client -> Envoy -> KServe/model adapter`.
- External model providers are separate LiteLLM routes and must be allowed by tenant policy.
- KMaaS and its Python Operator reconcile platform intent asynchronously. They are never synchronously queried for each inference request.
- Tenant identity must come from a trusted authentication chain, not a caller-controlled tenant header.
- Usage reports, estimates, and authoritative billing are distinct; early milestones must not claim billing-grade accuracy.

## Milestones

### M0: Contracts and Scope

**Goal:** Resolve interface and security assumptions before selecting implementation details.

**Deliverables:**

- Initial API contracts for inference, management, and model-catalog operations.
- Tenant and principal identity model.
- Initial system-level and tenant-level RBAC permission matrix.
- Model capability contract and initial model-catalog examples.
- Threat model, data-handling rules, and environment assumptions.
- Decision records for Envoy deployment/configuration, LiteLLM configuration, Python Operator framework, and supported KServe version.
- MaaSGateway tenancy decision: shared system-namespace deployment is the default; tenant-dedicated Gateway is an explicit high-isolation profile.
- Gateway configuration delivery decision: initial validated/versioned snapshot and controlled rollout, with xDS or other dynamic delivery as a later option.

**Acceptance criteria:**

- Every inference endpoint is classified as LLM-compatible, embedding, multimodal, or custom/non-LLM.
- The model contract specifies API version, request/response schema, streaming capability, modalities, input limits, model version, and usage source. Embedding entries also state vector dimensions and normalization behavior.
- All administrative operations have an identified principal, scope, and required permission.
- The system documents that local Mac processes and their model files are outside Kubernetes lifecycle management.
- External fallback behavior is defined per model/data policy; private routes have no unauthorized external fallback.
- Confirmed decisions are distinguished from experiments and open questions.
- The plan states that KMaaS owns the shared Gateway lifecycle and compiles tenant/model declarations into Envoy and LiteLLM configuration; no tenant independently prepares a gateway.

**Exit gate:** The initial API and tenant identity contracts are reviewable and testable.

### M1: Reproducible Local Foundation

**Goal:** Establish a working local Kubernetes development environment without prematurely implementing the full platform.

**Deliverables:**

- Version-pinned local deployment configuration for Docker Desktop Kubernetes.
- MaaSGateway (Envoy + LiteLLM), PostgreSQL, KMaaS, and observability deployment, installed by the platform bootstrap without tenant-provided gateway setup.
- Secret handling for local credentials.
- Health/readiness probes and a repeatable setup/teardown process.

**Acceptance criteria:**

- A developer can deploy the baseline from a clean local cluster by following repository instructions.
- Envoy is the only client-facing inference endpoint; LiteLLM and model endpoints are not exposed as client entry points.
- A clean install creates and reports readiness for the shared MaaSGateway in the system namespace. Users do not provide Envoy/LiteLLM manifests or model-routing files.
- Envoy routes a test LLM-compatible request to LiteLLM and returns a response.
- Secrets are not committed in plaintext or embedded in images.
- Health checks distinguish platform readiness from model-backend readiness.
- Deployment versions and required local prerequisites are documented.

**Exit gate:** A clean deployment and basic inference smoke test pass using documented steps.

### M2: MaaSGateway Data Plane and KMaaS Publication

**Goal:** Establish the common inference entry point and verify that the gateway layers have non-overlapping responsibilities.

**Deliverables:**

- Envoy listener and routing configuration for inference traffic.
- LiteLLM model configuration with logical names.
- Initial authentication and tenant-context propagation.
- Request IDs, basic metrics, access logs, and tracing context.
- Explicit ownership of timeout, retry, and circuit-breaker behavior.
- A KMaaS-owned, versioned gateway configuration source with schema/config validation and a controlled activation/rollback path.

**Acceptance criteria:**

- A client can call an inference model through Envoy using a logical model name.
- Invalid credentials and unauthorized model requests are rejected before reaching the model backend.
- Envoy strips or overwrites untrusted tenant identity headers and propagates only trusted tenant context.
- Streaming works end to end for a selected compatible model.
- Timeouts and backend failures return documented errors; retries do not unexpectedly duplicate non-idempotent operations.
- Logs and metrics include request ID, tenant, route, status, and latency without recording raw prompts by default.
- Gateway retry and limit behavior is documented so Envoy and LiteLLM do not silently conflict.
- Creating a test model declaration and tenant grant through KMaaS publishes the logical model through the managed gateway without editing Envoy/LiteLLM ConfigMaps by hand.
- An invalid route/config is rejected, reported in status, and does not replace the last-known-good gateway configuration.
- Revoking a tenant/model grant removes it from the generated LiteLLM model list and Envoy custom routes; unrelated tenant routes continue working.
- For OpenAI-compatible routes, authz derives the logical model from the request body and injects a trusted internal model context; arbitrary client-supplied tenant headers are ignored.
- Custom/non-LLM model grants produce per-model Envoy clusters/routes and do not create fake LiteLLM chat aliases.
- `GET /v1/models` through MaaSGateway exposes only model aliases both published in `MaaSGateway` and granted to the calling tenant.
- A custom model grant creates an exact `/custom/<logical-model>` route to its own KServe service cluster; it does not enter LiteLLM.
- External-provider metadata cannot activate a route unless the provider is explicitly enabled, tenant-authorized, and its referenced Secret exists. If that path is not yet implemented for the slice, external-provider entries are rejected/deferred rather than injected from stale static environment variables.

**Exit gate:** Automated integration tests cover allowed calls, denied calls, tenant-context propagation, streaming, timeout, and backend-unavailable cases.

### M3: KServe-Backed Self-Hosted LLMs

**Goal:** Make KServe the backend endpoint for every self-hosted LLM, including Mac-hosted runtimes.

**Deliverables:**

- KServe installation compatible with the selected local Kubernetes environment.
- Host-proxy `InferenceService` for Mac vLLM-Metal or OMLX.
- MaaSGateway catalog entry for the host proxy; LiteLLM configuration is generated by KMaaS from this catalog and points to the KServe Service, never directly to the host runtime.
- A separate KServe service for a model runtime deployed inside Kubernetes, if available local resources permit.
- Connectivity, readiness, concurrency, and streaming tests.

**Acceptance criteria:**

- The validated Mac-hosted request path is `Envoy -> LiteLLM -> KServe InferenceService -> proxy Pod -> Mac runtime`.
- LiteLLM configuration contains the KServe endpoint for self-hosted LLMs and no direct Mac-host endpoint.
- Proxy readiness fails when the host runtime is unavailable or unreachable, and KServe reports the service unhealthy accordingly.
- Pod-to-host connectivity is demonstrated from the actual Docker Desktop cluster; the chosen host address is documented rather than assumed.
- Host model failure produces a controlled error and does not trigger an unauthorized external-provider fallback.
- Concurrency limits or backpressure prevent the proxy from sending unbounded work to the host runtime.
- Streaming behavior and request-size limits are verified across the complete path.
- Documentation states that KServe does not start, stop, update, or scale the Mac process.
- For an in-cluster model, LiteLLM reaches it through its KServe endpoint and Kubernetes/KServe manages its runtime lifecycle.

**Exit gate:** The host model through a KServe proxy and a model served inside Kubernetes are distinguishable and tested. If local hardware cannot run an in-cluster model, defer that path to the cloud milestone.

### M4: General Model-Service Support

**Goal:** Prove that the platform supports more than chat LLMs.

**Deliverables:**

- At least one embedding service.
- At least one multimodal model experiment, such as the planned Gemma 4 8-bit model, subject to runtime/model compatibility.
- At least one non-LLM service, such as MobileNet classification.
- Model adapters or serving runtimes for API contracts not supported natively by KServe or LiteLLM.
- Capability contracts and focused compatibility tests.

**Acceptance criteria:**

- Embedding requests return the documented vector dimensions and normalization behavior.
- A multimodal request is tested for the specific supported modality and quantization; unsupported combinations are rejected clearly rather than implied to work.
- MobileNet or another non-LLM service is callable through Envoy and KServe using a typed request/response schema.
- Non-LLM API calls do not need to be disguised as chat completions.
- Each service is discoverable only by tenants authorized to use it.
- Model-specific preprocessing and postprocessing versions are recorded with the service definition.
- Usage is recorded in appropriate units; non-LLM usage is not forced into token units.

**Exit gate:** A working example exists for an LLM, embedding, multimodal capability, and non-LLM inference, with capability tests for each.

### M5: KMaaS Control Plane and Tenant Lifecycle

**Goal:** Manage tenant and model intent declaratively through the independent KMaaS control plane.

**Deliverables:**

- Python KMaaS management API.
- Python Kubernetes Operator with idempotent reconciliation and status reporting.
- Initial CRDs, recommended starting with `Tenant`, `ModelService`, `ModelAccessPolicy`, and `TenantQuota`.
- Tenant lifecycle operations and audit events.
- Automated creation of tenant namespaces and baseline Kubernetes controls.
- Platform-scoped `MaaSGateway` resource/status and automated shared Envoy/LiteLLM lifecycle in the system namespace.
- Tenant-scoped model catalog/access/quota reconciliation into versioned Envoy authorization/routes and LiteLLM logical-model configuration.
- Gateway config validation, activation, rollout health, last-known-good rollback, and tenant/model readiness conditions.
- Typed status conditions on each CRD: `Tenant` (`Ready`, `ResourcesReady`), `ModelService` (`Ready`), `MaaSGateway` (`ConfigValid`, `RolloutReady`, `Ready`), `ModelAccessPolicy` (`Ready`), and `TenantQuota` (`Ready`), with observed-generation tracking.
- Shared `MaaSGateway` reconciliation watches Tenant and ModelService changes, so route updates do not depend on users editing ConfigMaps or manually invoking a refresh.

**Acceptance criteria:**

- Creating a tenant through KMaaS results in the expected namespace, labels, baseline RBAC, quotas, and network policies.
- Updating tenant desired state reconciles changes without creating duplicate resources.
- Disabling a tenant removes its enabled grants from the compiled gateway catalog and quarantines its namespace; deletion revokes credentials/routes according to policy and handles resources through an auditable lifecycle.
- The Operator retries transient Kubernetes/API failures and reports progress or failure conditions through resource status.
- Operator permissions follow least privilege and are limited to the resources it must manage.
- Operator or KMaaS unavailability does not require synchronous calls from the inference request path.
- Management changes produce auditable events with actor, tenant scope, action, result, and timestamp.
- Reconciliation failures are observable and do not silently leave a tenant in a falsely ready state.
- Creating a Tenant alone does not grant model access. A grant is active only if it matches an enabled catalog model, matching ModelService reference, and ready KServe predictor, and the active MaaSGateway revision is available.
- Creating/updating a ModelService and ModelAccessPolicy through KMaaS publishes the appropriate logical model route without a user editing Envoy/LiteLLM resources.
- Disabling a tenant or revoking a model grant removes/denies its route; unrelated tenants continue to pass smoke tests.
- An invalid/missing ModelService or unready KServe predictor is not published as usable; malformed config or failed Deployment activation preserves the last-known-good revision and reports a failed condition.
- `MaaSGateway Ready=True` requires both Envoy and LiteLLM Deployment revisions to match the published revision and have available replicas.
- Shared Envoy and LiteLLM are deployed in the system namespace by default, not duplicated in tenant namespaces.
- A dedicated tenant Gateway is created only when an explicit supported isolation profile requests it.

**Exit gate:** Tenant create, grant, revoke, disable, and ModelService update flows publish/remove routes in tests; failed rollout restores the previous revision; dedicated tenant-admin/deletion workflows are covered before claiming self-service completeness.

### M6: Tenant Isolation, Identity, and RBAC

**Goal:** Prevent cross-tenant access across APIs, models, Kubernetes resources, and usage records.

**Deliverables:**

- OIDC or equivalent identity integration for users and service clients.
- System and tenant roles enforced in management APIs and inference authorization.
- Tenant-scoped model catalog grants and credentials.
- Tenant-scoped gateway policy publication and an API permission matrix for model grants, gateway overrides, and dedicated-gateway requests.
- Kubernetes RBAC, NetworkPolicy, quotas, and service identities.
- Security tests for tenant-boundary violations.

**Acceptance criteria:**

- A tenant cannot list, invoke, modify, or inspect another tenant's models, credentials, resources, or usage.
- A caller cannot change tenant scope by supplying or modifying a request header.
- Tenant administrators cannot grant themselves system-level roles.
- System operators do not receive tenant business-data access by default.
- Every request checks model access using trusted tenant identity and the logical model name.
- A tenant cannot change shared Gateway routes, LiteLLM provider settings, or dedicated-Gateway status unless its role explicitly grants that action.
- Kubernetes ServiceAccount/RBAC, platform API RBAC, and inference authorization are tested as separate layers.
- API credentials can be revoked and rotated without rebuilding or redeploying model images.
- Cross-tenant negative tests run in CI or an equivalent repeatable test environment.

**Exit gate:** Tenant-boundary tests pass for inference, management, model discovery, and usage reporting.

### M7: Quotas, Usage, and FinOps Foundation

**Goal:** Provide useful research metering and safe initial quota controls without claiming premature billing accuracy.

**Deliverables:**

- PostgreSQL storage for selected LiteLLM usage data.
- Normalized usage events for Envoy, LiteLLM, and non-LLM services.
- Tenant-aware usage reports.
- Usage events and gateway config revisions correlate to the same tenant, logical model/service, and backend mapping version.
- Initial request-rate, concurrency, token, resource, and budget policies.
- Optional Redis/shared quota service where cross-replica enforcement is required.

**Acceptance criteria:**

- Usage records include tenant ID, caller/app, logical model/service, backend, request ID, timestamp, units, and source.
- Provider-reported usage, LiteLLM-estimated usage, missing usage, and internal local-model estimates are distinguishable.
- Duplicate event ingestion is idempotent or is detected and corrected.
- Failed, retried, and partially completed requests have documented metering behavior.
- Non-LLM usage uses appropriate units such as invocation count, input size, or resource time.
- Tenant reports cannot expose another tenant's usage.
- RPM/concurrency, TPM, Kubernetes resource quota, and monetary budget are distinct controls with named enforcement layers.
- Multi-replica limit behavior is tested; process-local counters are not represented as global hard quotas.
- Reports explicitly state that research estimates are not authoritative billing until reconciliation and pricing controls exist.

**Exit gate:** Usage reports reconcile against test fixtures and clearly identify estimates and missing data.

### M8: Cloud Deployment and Portability

**Goal:** Deploy the same platform contracts to a cloud Kubernetes environment, initially Azure AKS.

**Deliverables:**

- Infrastructure-as-code and Kubernetes deployment configuration for AKS.
- Cloud GPU node-pool and KServe runtime experiment.
- Cloud model artifact storage, secrets, database, and ingress integrations.
- Environment-specific configuration separated from common API/model policy.
- Deployment and recovery runbooks.

**Acceptance criteria:**

- Documented deployment creates required cluster resources and platform components in a clean target environment.
- Self-hosted LLM calls still follow `Envoy -> LiteLLM -> KServe -> runtime`, with KServe managing the in-cluster/cloud runtime; KMaaS publishes the cloud/local catalog mapping and tenant grants without manual gateway configuration.
- No Apple Silicon-only runtime or host-filesystem assumption exists in the AKS deployment path.
- Model artifact download/access is authenticated and uses a documented storage path.
- Provider and database credentials use the target environment's secret-management mechanism.
- Tenant authorization and cross-tenant tests pass in the cloud deployment.
- KMaaS provisions the shared MaaSGateway without user-prepared Envoy/LiteLLM config, then reconciles tenant routes with rollback on invalid configuration.
- Cloud failure, restart, model rollout, and control-plane recovery procedures are tested or explicitly deferred.
- Configuration differences are documented; portability does not imply identical infrastructure or behavior.

**Exit gate:** A repeatable AKS deployment passes the same core inference, authorization, and tenant-isolation tests as the local deployment.

### M9: Operational Readiness and Scale Profiles

**Goal:** Define what “usable by different sizes of organizations” means operationally and provide graduated isolation.

**Deliverables:**

- Shared-cluster, dedicated-node-pool, and dedicated-cluster deployment profiles.
- Shared MaaSGateway and optional tenant-dedicated MaaSGateway profile, with documented isolation/resource/upgrade tradeoffs.
- Backup, restore, upgrade, rollback, and incident runbooks.
- Service-level indicators for Gateway, KMaaS, model services, and metering.
- Capacity and load tests for representative workloads.
- Data retention and deletion policies.

**Acceptance criteria:**

- Profiles state their isolation guarantees, resource-sharing model, operational ownership, and expected limitations.
- The default shared gateway and any dedicated gateway profile have independently tested upgrade, rollback, capacity, and tenant-boundary behavior.
- Representative load tests verify latency, queueing, concurrency behavior, and failure handling at declared target capacity.
- A platform upgrade and rollback are rehearsed in a non-production environment.
- PostgreSQL backup restoration is tested; recovery objectives are documented.
- Control-plane outage behavior is tested: the data plane uses its last validated configuration or follows the defined fail-closed policy.
- Logs, traces, and metrics follow documented tenant scope, cardinality, retention, and sensitive-data rules.
- Each profile has an explicit “not supported” list so users do not infer enterprise-grade isolation from a research deployment.

**Exit gate:** An operational-readiness review approves the selected deployment profile and its stated guarantees.


### M10: Observability and SLOs

**Goal:** Make the platform operable: measurable health, actionable alerts, and traceable failures.

**Deliverables:**

- Prometheus (or managed equivalent) scraping Envoy admin metrics, LiteLLM `/metrics`, KMaaS API metrics, KServe controller metrics, kube-state-metrics, and node-exporter.
- Grafana dashboards: gateway request rate/latency/error, auth decisions, quota denials, model readiness, KMaaS reconcile status and errors, PostgreSQL/Redis health.
- Structured JSON logs carrying request ID, tenant, principal, logical model, route and status — never raw prompts or payloads.
- Alert rules for gateway 5xx, ext_authz failures, model not ready, reconcile failures, quota-denial spikes, budget thresholds, and datastore outages.
- Documented SLIs/SLOs for inference availability and latency, and for control-plane reconciliation.

**Acceptance criteria:**

- Metrics for every platform service are scraped and visible on dashboards.
- A deliberately induced failure (stop LiteLLM, break a model backend) triggers the expected alert.
- Tenant/model dimensions are available without unbounded label cardinality.
- Logs contain no raw request/response content by default.
- On-call runbook links each alert to a diagnostic command.

**Exit gate:** An operator can detect, localize, and explain a failed inference and a failed reconcile using dashboards, logs, and alerts alone.

### M11: FinOps Maturity

**Goal:** Move from a research usage ledger to auditable showback and chargeback.

**Deliverables:**

- Currency budgets (`budgetUsdMonthly`) enforced with atomic reservation, alongside the existing token budget.
- Price management API with effective dating; price changes never rewrite historical events.
- Reconciliation workflow comparing provider invoices/statements with the ledger, including credits and adjustments.
- Tenant/team/model showback reports plus a machine-readable export for billing systems.
- Missing-usage handling: estimated vs provider-reported flags surfaced in reports and reconciled later.
- GPU node-hour pricing for dedicated capacity, distinct from token pricing.

**Acceptance criteria:**

- Monthly totals reconcile against fixture invoices within a documented tolerance.
- Adjustments are append-only and auditable; a price change leaves prior costs unchanged.
- Currency budget breach returns a documented error before the upstream call is made.
- Reports clearly separate provider-reported, estimated, and gateway-observed usage.
- Export is consumed by an external billing system in an end-to-end test.

**Exit gate:** Finance can issue a tenant chargeback from platform data and explain every line.

## Cross-Cutting Definition of Done

A milestone is complete when:

- Its acceptance criteria are demonstrated by repeatable tests or an auditable runbook.
- Configuration and versions are stored in the repository; secrets are not.
- Failure and authorization behavior are documented, not only the success path.
- Metrics and logs are tenant-safe and avoid raw payloads by default.
- `docs/ARCHITECTURE.md` and `AGENTS.md` reflect implemented behavior rather than aspirations.
- Changes preserve the rule that self-hosted LLM traffic goes through KServe and that KMaaS stays off the inference hot path.

## Suggested Initial Release Boundary

For a useful first research release, target M0-M6 plus the essential parts of M7:

- Envoy as the only client-facing inference gateway.
- LiteLLM for LLM, embedding, and compatible multimodal routes.
- KServe endpoints for all self-hosted LLMs, including a KServe-managed proxy to Mac runtimes.
- At least one KServe-managed in-cluster model when resources allow.
- KMaaS installs and maintains the shared MaaSGateway; tenants need only declare authorized model/service intent.
- KMaaS-managed tenant namespaces, quotas, baseline RBAC, and model access.
- Tenant-isolation tests and research-grade usage reports.

Defer billing-grade settlement, multi-cluster scheduling, strict global spend caps, and broad production-scale availability claims until their specific reliability and reconciliation requirements are implemented.
