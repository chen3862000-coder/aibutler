# AIButler

AIButler is a multi-tenant MaaS platform research project. The current implementation focuses on a local Kubernetes vertical slice: Envoy is the client-facing inference gateway, LiteLLM handles OpenAI-compatible requests, KServe provides endpoints for self-hosted LLMs, and KMaaS manages tenant intent through a Python API and Operator.

## Implemented Scope

- M0-M2: capability/RBAC contracts and live-tested local MaaSGateway (Envoy/LiteLLM), PostgreSQL, and KMaaS baseline. KMaaS publishes tenant-granted models into versioned gateway config.
- M3: KServe Standard is installed. Real Qwen 2.5 0.5B chat runs on the Mac host via vLLM-Metal behind a KServe host proxy; Pod-to-host networking is verified.
- M4: real `all-MiniLM-L6-v2` embeddings run inside KServe. The `embedding-default` and multimodal endpoints remain deterministic contract fixtures; MobileNet needs the vision image and ONNX weights.
- M5: Tenant, ModelService, and shared MaaSGateway CRs; Python Operator; tenant-scoped discovery and versioned Gateway reconciliation.
- M6: OIDC/JWKS authentication with tenant and role claims, delegated tenant-owner/admin authorization, trusted-path enforcement, endpoint allowlist, and split least-privilege control-plane identities.
- M7: Redis-backed distributed RPM/TPM quotas and monthly token-budget circuit breaker, plus provider-reported usage ingestion with versioned pricing and tenant-scoped cost reports.
- M10: Prometheus metrics and recording/alert rules, a provisioned Grafana dashboard, and an operational runbook.
- M11: versioned pricing API, currency budget breaker, capacity adjustments, net-cost reporting, and CSV export for chargeback.

This is research software, not a production-ready security or billing product. See `ARCHITECTURE.md`, `IMPLEMENTATION_PLAN.md`, and `docs/IMPLEMENTATION_STATUS.md` for design, plan, and verified scope.

## Local Development

Requires Python 3.12, `uv`, Docker Desktop Kubernetes, `kubectl`, and downloaded model artifacts under `/Volumes/ORICO/Models` (see `docs/LOCAL_SETUP.md`). KServe installation is a separate, explicit step because it installs cluster-wide CRDs and controllers.

```sh
uv sync --extra dev --extra embedding --extra vision
uv run pytest
uv run ruff check .
uv run uvicorn kmaas.api:app --app-dir src --reload
```

Build the local control-plane image and install the baseline:

```sh
scripts/bootstrap-local.sh
docker build -t aibutler/kmaas:dev .
kubectl apply -k deploy
scripts/smoke-local.sh
```

KMaaS installs and configures the shared `MaaSGateway` from `MaaSGateway/shared` and Tenant `modelGrants`; users do not prepare Envoy/LiteLLM route config. See `docs/LOCAL_SETUP.md` for catalog updates and status checks.

See `deploy/kserve/README.md` to install KServe and deploy the in-cluster examples. Start a Mac-hosted OpenAI-compatible runtime before applying the KServe host-proxy InferenceService. KMaaS tenant model-service endpoints are documented in `docs/LOCAL_SETUP.md`.

The baseline image omits ONNX Runtime and is suitable for the KMaaS, proxy, embedding fixture, and multimodal contract-fixture services. The embedding endpoint emits deterministic test vectors, not semantic embeddings. To run actual MobileNet ONNX inference, build `Dockerfile.vision` and update only the `mobilenet-demo` InferenceService image; provide a compatible ONNX model file at `/models/mobilenet-v2.onnx` using a tenant-scoped volume or model artifact mechanism. No real Gemma/multimodal inference is included yet.

Secrets are supplied as environment variables for local development. Do not commit credentials. Deployment examples and credentials are documented in `docs/LOCAL_SETUP.md`.

## Repository Layout

- `contracts/`: model capability schema and example catalog.
- `deploy/local/`: local Kubernetes gateway and service manifests.
- `deploy/kserve/`: version-pinned KServe install and model-service samples.
- `deploy/crds/`: KMaaS custom resource definitions.
- `src/kmaas/`: management API, auth helpers, and Operator handlers.
- `src/model_services/`: host proxy, embedding, multimodal contract, and MobileNet APIs.
- `docs/`: decisions, RBAC matrix, setup, tenant verification, and isolation-options notes.
- `diagrams/`: architecture PNGs and their Swift renderer.
