# AIButler

AIButler is an MIT-licensed, open-source **Model-as-a-Service (MaaS) platform for Kubernetes**. It gives applications a single governed inference endpoint for LLMs, embeddings, multimodal models, and custom non-LLM services, while providing an independent control plane for tenants, model access, quotas, usage, and gateway configuration.

AIButler is designed for individuals, research teams, and organizations that need to serve heterogeneous models without rebuilding identity, authorization, routing, metering, and tenant isolation for every runtime.

> **Project status:** AIButler is research software. The current implementation is validated on a local Docker Desktop Kubernetes cluster and is not a production-ready security, billing, or compliance product. See [Implementation Status](docs/IMPLEMENTATION_STATUS.md) for verified scope and explicit non-claims.

## Why AIButler

Serving multiple models usually means juggling separate endpoints, credentials, runtimes, and per-model access rules. AIButler centralizes that surface while keeping model serving decoupled from platform governance.

- **One inference entry point.** The shared **MaaSGateway** data plane uses Envoy for ingress, `gateway-auth` for authentication and policy, and LiteLLM for protocol adaptation. OpenAI-compatible LLM and embedding traffic follows a common path; non-LLM or incompatible APIs can be routed directly to KServe or a model adapter.
- **Tenant isolation by default.** Identity, model grants, quotas, usage records, Kubernetes resources, and management APIs are tenant-scoped. Caller-supplied tenant headers are never trusted.
- **Declarative operations.** `Tenant`, `ModelService`, `MaaSGateway`, `ModelAccessPolicy`, and `TenantQuota` resources describe desired state. A Python Kubernetes Operator reconciles namespaces, quotas, network policies, RBAC, KServe `InferenceService`s, and versioned gateway configuration.
- **Control plane outside the request path.** KMaaS publishes validated gateway configuration asynchronously. Each inference request is authorized and routed by the data plane; a KMaaS outage does not require a synchronous control-plane lookup.
- **Portable by design.** The platform describes capabilities and policy independently from a specific cluster, accelerator, model format, or runtime. Local, Kubernetes-hosted, cloud-hosted, and explicitly authorized external backends can share the same contracts.
- **Observable and accountable.** Prometheus metrics, recording and alert rules, a Grafana dashboard, tenant-scoped usage reporting, versioned pricing, and CSV export support operations and chargeback research.
- **Open source.** AIButler is released under the MIT License and is intended to be extended, audited, and adapted.

## Architecture

![AIButler MaaS system architecture](docs/diagrams/aibutler-architecture.png)

| Layer | Components | Responsibility |
| --- | --- | --- |
| Inference gateway | Envoy, gateway-auth, LiteLLM | Client-facing ingress, OIDC/static authentication and policy enforcement, routing, local rate and connection limits, protocol adaptation, usage signals |
| Control plane | KMaaS API, KMaaS Operator | Tenant and model intent, policy validation, resource reconciliation, gateway publication, usage and pricing APIs |
| Model serving | KServe, vLLM-Metal, model adapters | Deploy and expose self-hosted LLMs, embeddings, multimodal, and custom models |
| State and observability | PostgreSQL, Redis, Prometheus, Grafana | Metadata and usage records, distributed quota counters, metrics, dashboards, and alerts |

Primary request paths:

- **OpenAI-compatible models:** `Client -> Envoy -> LiteLLM -> KServe InferenceService -> runtime`
- **Custom or non-LLM APIs:** `Client -> Envoy -> KServe predictor/service`
- **Mac-hosted development runtime:** LiteLLM targets a KServe proxy Service, which forwards to an Apple Silicon host process. KServe manages the proxy Pod, not the host runtime or model files.

See [Architecture](docs/ARCHITECTURE.md) for the full design, data flows, tenancy model, and deployment profiles.

## Current Verified Scope

The local research implementation has been exercised end to end for:

- A shared KMaaS-managed MaaSGateway with versioned Envoy and LiteLLM configuration, readiness gating, rollback, and drift self-healing.
- Tenant lifecycle reconciliation: namespaces, ResourceQuota, LimitRange defaults, NetworkPolicies, and tenant developer RBAC.
- Tenant-scoped discovery and authorization using OIDC/JWKS bearer tokens with tenant and role claims, plus a deny-by-default membership model.
- Distributed Redis-backed RPM/TPM quotas and a monthly token-budget circuit breaker shared across gateway replicas.
- Real inference for `chat-local` (Qwen 2.5 0.5B through vLLM-Metal behind a KServe host proxy) and `embedding-minilm` (MiniLM ONNX inside KServe).
- Provider-reported token usage ingestion, versioned pricing, tenant-scoped cost reports, currency budget checks, and CSV export.
- Prometheus metrics, recording and alert rules, a provisioned Grafana dashboard, and an operational runbook.

Some catalog entries remain contract fixtures rather than real inference: `embedding-default`, the multimodal endpoint, and `mobilenet-demo` until the vision image and ONNX artifact are supplied. The in-cluster OIDC issuer is development-only. These distinctions are maintained in [Implementation Status](docs/IMPLEMENTATION_STATUS.md).

## Quick Start

Prerequisites: Python 3.12, [`uv`](https://docs.astral.sh/uv/), Docker Desktop Kubernetes, and `kubectl`. The local reference environment uses downloaded model artifacts under `/Volumes/ORICO/Models` and an Apple Silicon host runtime. Adjust paths and runtime choices for other environments.

```sh
uv sync --extra dev --extra embedding --extra vision
uv run pytest
uv run ruff check .
```

Install the local control-plane baseline:

```sh
scripts/bootstrap-local.sh
docker build -t aibutler/kmaas:dev .
kubectl apply -k deploy
scripts/smoke-local.sh
```

KMaaS installs and configures the shared `MaaSGateway`; tenants declare model services and grants rather than authoring Envoy or LiteLLM configuration. Start a Mac-hosted OpenAI-compatible runtime before applying the KServe host-proxy `InferenceService`.

Full instructions, model downloads, credential setup, and troubleshooting are in [Local Setup](docs/LOCAL_SETUP.md) and the [Runbook](docs/RUNBOOK.md). KServe is installed separately because it adds cluster-wide CRDs and controllers; see [KServe Installation](docs/KSERVE.md).

## Repository Layout

- `contracts/`: model capability schema and example catalog.
- `deploy/`: local Kubernetes baseline, KServe samples, and KMaaS custom resource definitions.
- `docs/`: all project documentation, decision records, and architecture diagrams.
- `scripts/`: local bootstrap, credential, host-runtime, and smoke-test helpers.
- `src/kmaas/`: management API, authentication, authorization, metering, and Operator handlers.
- `src/model_services/`: host proxy, embedding, multimodal contract, and MobileNet services.
- `tests/`: unit and integration tests.

## Documentation

The documentation index is [docs/README.md](docs/README.md). Key entry points:

- [Architecture](docs/ARCHITECTURE.md)
- [Implementation Plan](docs/IMPLEMENTATION_PLAN.md)
- [Implementation Status](docs/IMPLEMENTATION_STATUS.md)
- [Local Setup](docs/LOCAL_SETUP.md)
- [KServe Installation](docs/KSERVE.md)
- [Runbook](docs/RUNBOOK.md)
- [RBAC](docs/RBAC.md)
- [Tenant Isolation Options](docs/TENANT_ISOLATION_OPTIONS.md)

## Security and Operational Limitations

AIButler is not certified for production security, isolation, or billing. In particular:

- Namespace separation is one isolation layer, not a strong-isolation guarantee; verify CNI enforcement on the target cluster.
- The included OIDC issuer is for local development. Production deployments require a real identity provider, key rotation, and a reviewed permission matrix.
- Usage has two distinct layers: provider-reported token and cost rows, and gateway-observed request counts that are not billing-grade. Currency budgets are check-only and can briefly overshoot.
- Private or regulated data must not fail over to external providers without explicit authorization.
- Runtime, model-format, accelerator, and KServe compatibility must be validated in the target environment.
- Raw prompts, images, audio, and model outputs are not logged by default; deployments must define their own retention, redaction, and access policy.

## License

AIButler is free and open-source software licensed under the [MIT License](LICENSE).

Copyright (c) 2026 AIButler contributors.

The software is provided **"AS IS"**, without warranty of any kind, express or implied, including but not limited to the warranties of merchantability, fitness for a particular purpose, and noninfringement. See the [LICENSE](LICENSE) file for the complete terms.

Contributions, issues, and pull requests are welcome.
