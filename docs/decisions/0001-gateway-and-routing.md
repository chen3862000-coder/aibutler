# ADR 0001: Gateway and Self-Hosted LLM Routing

- Status: Accepted for the M0-M5 research slice
- Date: 2026-11-12

## Decision

Envoy is the only client-facing inference gateway. It provides generic authentication context, tenant policy enforcement, request limits, routing, and telemetry. LLM, embedding, and compatible multimodal traffic routes from Envoy to LiteLLM. LiteLLM routes self-hosted LLMs to KServe InferenceService endpoints and routes explicitly authorized external providers separately. Non-LLM or incompatible custom APIs may route from Envoy directly to a KServe service/adapter.

Envoy and LiteLLM together are MaaSGateway, a first-party platform service. KMaaS installs/manages a shared instance in the system namespace by default and compiles tenant/model declarations into its validated configuration. Tenants do not prepare gateway manifests or edit shared routes. A tenant-dedicated Gateway is an explicit higher-isolation profile, not the default.

For host-based local runtimes, KServe manages a proxy Pod and endpoint. It does not manage the Mac process or model files.

## Consequences

- LiteLLM configuration must not point directly at self-hosted Mac endpoints.
- Host proxy readiness must depend on host-runtime reachability.
- External fallback is an explicit tenant/model policy, never an implicit availability feature.
- Envoy and LiteLLM retry/limit ownership must be documented to avoid duplicate behavior.
- Tenant/model route changes are versioned, validated before activation, and the previous Deployment templates are restored if rollout fails. `MaaSGateway Ready` requires both Envoy and LiteLLM to expose the active revision with available replicas.
- Gateway configuration is not generated directly from arbitrary tenant-supplied endpoints or credentials; only published and validated model-service references may be routed.
- The implemented local slice supports self-hosted KServe-backed logical models and custom HTTP model routes. External-provider activation remains disabled until its Secret injection and route behavior have integration tests.
- The initial delivery mechanism may use generated configuration plus controlled rollout; Envoy xDS is a later option after the operational need is demonstrated.

## Validation

Test the complete request path, tenant context, unauthorized route rejection, host-runtime outage, streaming, and configured backpressure.
