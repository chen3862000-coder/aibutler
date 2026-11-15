# Tenant Isolation and Dedicated GPU Pools

Status: Option 1 is implemented in the local research profile. Options 2 and 3 are documented for future evolution and are **not** implemented.

## The constraint that shapes every option

LiteLLM's `model_list` is a single, process-wide mapping from logical model name to backend. In the current shared MaaSGateway a logical name therefore resolves to exactly one physical backend for **all** tenants. Any design that gives a tenant a different physical backend under the same logical name must add a per-tenant routing layer or a separate gateway.

Second constraint: the gateway catalog is platform-scoped. A `MaaSGateway` entry names one `serviceRef` (`namespace/inferenceservice`), and a tenant grant must match that value. So "tenant A's `chat-local` is their own Pod while tenant B's `chat-local` is the shared Pod" is not expressible today.

## Option 1 — Tenant-unique logical alias + dedicated node pool (implemented)

Each tenant gets its own logical alias (for example `chat-marketing`) published in the shared catalog, pointing at an InferenceService in the tenant namespace. The InferenceService is scheduled onto a dedicated GPU node pool using node selectors and tolerations.

```yaml
# MaaSGateway
models:
  - name: chat-marketing
    kind: llm
    protocol: openai-v1
    serviceRef: tenant-marketing/chat-local
# Tenant
spec:
  maxGpu: 1
  modelGrants:
    - name: chat-marketing
      modelServiceRef: tenant-marketing/chat-local
```

Scheduling is expressed on the ModelService and rendered onto the KServe predictor:

```yaml
kind: ModelService
spec:
  nodeSelector:
    dedicated: marketing
  tolerations:
    - key: dedicated
      operator: Equal
      value: marketing
      effect: NoSchedule
  resources:
    limits:
      nvidia.com/gpu: "1"
```

**Pros**

- Works with the current compiler, authorization, quota, and metering paths unchanged.
- Tenant workloads are physically separated by namespace, quota, network policy, and node pool.
- Simple mental model: alias identifies the deployment tier and owner.
- No shared-state routing changes; the shared gateway stays a single deployment.

**Cons**

- Logical names leak tenancy/placement (`chat-marketing`), so clients are less portable.
- Catalog grows with each tenant-specific deployment.
- A shared alias cannot be "upgraded" per tenant without renaming.
- Still one shared gateway: a gateway-wide outage affects everyone.
- GPU quotas are namespace-scoped; enforcement relies on ResourceQuota plus scheduler admission, not on the gateway.

**Best for:** small and medium organizations, research groups, and any tenant whose requirement is "our own capacity" rather than "our own control plane".

## Option 2 — Shared logical alias with per-tenant backend mapping (future)

Tenants keep calling `chat-local`; the backend is resolved from the tenant grant at routing time.

Minimum changes required:

1. `modelGrants` carry the physical backend (`modelServiceRef`), and the compiler builds a per-tenant route set instead of one global `model_list`.
2. Routing must become tenant-aware. Two implementable variants:
   - **Per-tenant LiteLLM virtual key**: create a key per tenant with a tenant-specific model alias mapping, so the same public name resolves differently behind each key.
   - **Envoy-side rewrite**: Envoy selects a per-tenant LiteLLM route (or per-tenant upstream cluster) based on the trusted tenant header set by ext_authz.
3. Discovery already returns tenant-scoped names, so `GET /v1/models` needs no change.
4. Usage attribution stays keyed by tenant; no change to the billing ledger.

**Pros**

- Stable client contract: every tenant uses the same logical names.
- Per-tenant backend changes (self-hosted, dedicated pool, external provider) are invisible to applications.
- Enables gradual migration per tenant without renaming models.

**Cons**

- Significantly more control-plane complexity: tenant-aware route generation, per-tenant key lifecycle, and more failure combinations.
- Per-tenant virtual keys require LiteLLM database-backed key management and rotation.
- Debugging routing issues becomes harder (same name, different backend per caller).
- Envoy rewrite approach couples the data plane to tenant policy in a way that needs careful testing.
- Risk of confusing authorization failures with routing failures.

**Best for:** larger organizations that need a stable model contract and mixed placement per tenant.

## Option 3 — Dedicated gateway per tenant or isolation tier (future)

Each tenant (or tier) gets its own Envoy + LiteLLM pair, optionally in its own namespace or cluster.

Required shape:

```yaml
kind: MaaSGateway
metadata: { name: marketing }
spec:
  profile: dedicated
  tenantRef: marketing
  envoyImage: ...
  litellmImage: ...
  models: [...]
```

The operator would provision the pair, its Service/Ingress, quotas, secrets, and its own config revisions. Public logical names can then be identical across tenants because each tenant has its own gateway endpoint.

**Pros**

- Strongest isolation available short of a dedicated cluster: separate data plane, separate credentials, separate quotas.
- Independent upgrades, scaling, and failure domains per tenant.
- Natural home for tenant-supplied provider credentials.
- Logical names can be identical everywhere; no catalog growth per tenant.

**Cons**

- Highest operational cost: N gateways to patch, monitor, back up, and secure.
- Resource overhead per tenant (Envoy + LiteLLM + database connections).
- More complex onboarding and offboarding; more places to leak configuration.
- Metering must aggregate across gateways; FinOps reporting becomes federated.
- Requires per-gateway TLS/ingress and a routing story for tenant endpoint discovery.

**Best for:** regulated tenants, tenants with their own provider contracts, and tenants that need independent SLAs or upgrade windows.

## Decision matrix

| Requirement | Option 1 | Option 2 | Option 3 |
| --- | --- | --- | --- |
| Tenant-specific GPU capacity | Yes | Yes | Yes |
| Stable logical names across tenants | No | Yes | Yes |
| Tenant-supplied provider keys | Limited | Limited | Yes |
| Independent gateway upgrades | No | No | Yes |
| Implementation effort | Low | High | High |
| Operational overhead | Low | Medium | High |
| Failure isolation | Model-level | Model-level | Gateway-level |

## Recommended evolution

1. Ship Option 1 now: tenant aliases, `maxGpu`, and predictor `nodeSelector`/`tolerations` (implemented).
2. Add per-tenant GPU node pools and node-hour cost attribution before considering Option 2.
3. Adopt Option 2 only when a stable alias contract becomes a real product requirement; prototype the Envoy rewrite variant first because it avoids LiteLLM key lifecycle work.
4. Adopt Option 3 when a tenant's contract requires a separate data plane, separate credentials, or independent SLAs.

## Non-goals for the current profile

- Strong multi-tenant security certification: namespaces and network policies are isolation layers, not a formal boundary.
- Cross-cluster scheduling and multi-cluster control plane.
- Automatic GPU capacity discovery or bin-packing across tenants.
