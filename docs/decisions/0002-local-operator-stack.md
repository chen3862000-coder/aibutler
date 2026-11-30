# ADR 0002: Local Kubernetes and Python Operator Stack

- Status: Accepted for the M0-M5 research slice
- Date: 2026-11-12

## Decision

- Target Python 3.12 for application and Operator code.
- Use FastAPI for the KMaaS management API and Kopf for the initial Python Kubernetes Operator.
- Use `kmaas.aibutler.dev/v1alpha1` CRDs: cluster-scoped `Tenant` and namespaced `ModelService`, `ModelAccessPolicy`, and `TenantQuota`, plus the system-scoped shared `MaaSGateway`.
- MaaSGateway is system-scoped and shared by default; KMaaS owns the Envoy/LiteLLM deployment and publishes tenant-specific routing/authorization policy. Dedicated per-tenant gateways require an explicit isolation profile and are not implemented in the local slice.
- The shared Gateway compiles tenant grants against enabled catalog models and ready KServe predictors. Tenant model grants do not contain arbitrary URLs; routes are derived from catalog service references.
- Versioned ConfigMaps are written before Gateway Deployment refs change. Both Envoy and LiteLLM must report the target revision available before MaaSGateway is Ready; rollout failure restores previous Deployment templates and preserves the last-good revision.
- All five CRDs use a typed, type-keyed `status.conditions` list-map with standard `True`/`False`/`Unknown` states, `reason`, `message`, `observedGeneration`, and `lastTransitionTime`. Keep concise top-level summaries for compatibility; use conditions to report resource-specific readiness and failure stage.
- Condition types are resource-specific: Tenant (`Ready`, `ResourcesReady`); ModelService (`Ready`, derived from KServe); MaaSGateway (`ConfigValid`, `RolloutReady`, aggregate `Ready`); ModelAccessPolicy (`Ready`); TenantQuota (`Ready`). `Tenant Ready=False` for disabled tenants is intentional even if quarantine resources are ready.
- Use KServe Standard/RawDeployment as the target model-service mode; pin the KServe release and install it separately from the baseline because it adds cluster-wide CRDs/controllers.
- Use Docker Desktop Kubernetes for the local research profile and keep host runtime/model files outside Kubernetes.
- Store LiteLLM's development PostgreSQL URL and credentials in the ignored local Secret. When rotating the PostgreSQL password, update the database role and the Secret together.
- Keep LiteLLM at one local replica for this slice. Prisma's local schema initialization and API-key/spend state have not been validated for multi-replica operation here.
- Run the image as a named non-root UID and pin Python dependencies with `uv.lock`; create the passwd/home entry required by Kopf and keep runtime caches writable for the selected UID.

## Consequences

- The first Operator is single-cluster and intentionally does not implement placement across clusters.
- Shared-cluster namespace isolation is a research baseline, not a strong-isolation certification.
- Conditions are asynchronous observations of the reconciled generation, not admission-time guarantees; clients should compare `status.observedGeneration` / each condition's `observedGeneration` with `metadata.generation` and treat stale or `Unknown` conditions as still reconciling.
- KServe ingress and custom-container behavior must be validated against the pinned KServe release.
