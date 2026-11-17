---
name: AIButler Cluster Operations
description: Operate the AIButler local Kubernetes MaaS stack. Use for AIButler, KMaaS, MaaSGateway, Tenant, ModelService, chat-local, embedding-minilm, model onboarding, tenant grants, gateway revisions, KServe host proxies, credentials, metering, or debugging 403/429/503 responses.
---

# AIButler Cluster Operations

Use this skill whenever the task is to inspect, change, validate, or troubleshoot the AIButler research cluster in this repository.

Work from the repository root. Treat `docs/ARCHITECTURE.md`, `docs/IMPLEMENTATION_STATUS.md`, and executable manifests as authoritative. Do not describe fixtures as real inference.

## Read First

- For health checks, tenancy, credentials, metering, and safe change procedure, read `references/operations.md`.
- Before onboarding or granting a model, read `references/model-onboarding.md`.
- When inference or reconciliation fails, read `references/troubleshooting.md`.
- For live setup details, also consult `docs/LOCAL_SETUP.md`, `docs/VERIFY_TENANT_SETUP.md`, and `docs/RUNBOOK.md`.

Paths in this skill are relative to this skill directory unless stated otherwise.

## Non-Negotiable Rules

- Clients enter only through Envoy. Never expose LiteLLM, KServe predictors, or host runtimes as client endpoints.
- Tenant identity must come from the authenticated token chain. Never trust caller-supplied tenant headers.
- KMaaS and its operator are control-plane only. They must not sit in the inference request path.
- Do not configure private-model fallback to external providers without explicit tenant authorization.
- Do not mount `/Volumes/ORICO/Models` into Pods. The host model weights stay on macOS; the KServe host proxy reaches the runtime via `host.docker.internal`.
- Do not edit generated `envoy-config-<revision>` or `litellm-config-<revision>` ConfigMaps. KMaaS owns them.
- Prefer changing source manifests under `deploy/` and applying them. A live `kubectl edit` alone will be reverted by `kubectl apply -k deploy`.
- Ask before destructive actions such as deleting a Tenant namespace, deleting a `MaaSGateway`, or removing model artifacts.
- Never print or commit secrets from `deploy/local/.env`, Kubernetes Secrets, or provider keys.

## Data Plane Map

```text
client
  -> Envoy :8080 (aibutler-system)
  -> gateway-auth ext_authz (tenant/model authorization, quotas)
  -> LiteLLM :4000 (LLM/embedding OpenAI-compatible routes)
  -> KServe predictor service
  -> in-cluster runtime or host-runtime proxy
```

Custom non-LLM routes use `Envoy -> KServe/model adapter` directly and do not enter LiteLLM.

## Key Objects

| Object | Scope | Purpose |
| --- | --- | --- |
| `MaaSGateway/shared` | `aibutler-system` | Platform catalog of publishable logical models |
| `Tenant` | cluster | Tenant intent, grants, quotas, principal membership |
| `tenant-<name>` namespace | per tenant | Tenant workloads and baseline controls |
| `ModelService` | `tenant-<name>` | Declares a KServe `InferenceService` for a tenant-owned model |
| `InferenceService` | `aibutler-models` or tenant | KServe backend; readiness source |
| `ModelAccessPolicy` | `tenant-<name>` | Optional narrowing of granted models/principals |
| `TenantQuota` | `tenant-<name>` | Optional quota override |
| `Envoy`/`LiteLLM` Deployments | `aibutler-system` | Data plane; must run the same active revision |

The grant contract is exact:

```text
Tenant grant.name            == MaaSGateway model.name
Tenant grant.modelServiceRef == MaaSGateway model.serviceRef
```

A mismatch makes the model appear granted in some tooling but silently omitted from the generated gateway config.

## Default Workflow

1. Read current status before changing anything:
   ```sh
   git status --short
   kubectl config current-context
   kubectl -n aibutler-system get maasgateway shared
   kubectl get tenants.kmaas.aibutler.dev
   kubectl get inferenceservice -A
   ```
2. Run the baseline checks in `references/operations.md`.
3. Make changes in versioned manifests or through the documented API. Keep the runtime CR and its source manifest aligned.
4. Apply, then wait for reconciliation and verify status, discovery, and an actual inference request.
5. Record any remaining fixture, readiness, or isolation limitation instead of claiming production behavior.

## Model Onboarding

Use this sequence for a new local LLM and/or embedding model:

1. Deploy the backend as a ready KServe `InferenceService`.
2. Add one enabled entry per logical model to `MaaSGateway/shared`:
   - `name`: tenant-facing logical name
   - `kind`: `llm` or `embedding`
   - `protocol`: `openai-v1`
   - `serviceRef`: `<namespace>/<InferenceService name>`
   - `providerModel`: upstream model ID accepted by the backend
3. Add matching entries to the tenant's `spec.modelGrants`.
4. If a `ModelAccessPolicy` exists, add the new logical names or calls will receive 403.
5. If using the static local client token, add the names to `allowed_models`; OIDC tokens do not need this.
6. Wait for `MaaSGateway` Ready and matching Envoy/LiteLLM revisions.
7. Verify discovery, chat or embeddings, usage, and negative authorization.

The full commands and manifests are in `references/model-onboarding.md`.

## Verification Standard

A model is available only when all of these pass:

```sh
kubectl -n aibutler-models get inferenceservice <name>
kubectl -n aibutler-system get maasgateway shared \
  -o jsonpath='{.status.ready} {.status.reason} {.status.activeRevision}{"\n"}'
kubectl -n aibutler-system get deploy envoy litellm \
  -o jsonpath='{range .items[*]}{.metadata.name}{" rev="}{.spec.template.metadata.annotations.aibutler\.dev/config-revision}{" avail="}{.status.availableReplicas}{"\n"}{end}'
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/models
```

Then call the model itself. Discovery alone is not proof that the backend is ready.

## Credentials

- `AIBUTLER_CLIENT_TOKEN`: static local client credential; it also contains an `allowed_models` allowlist.
- Dev OIDC: short-lived tenant JWT from `/dev/oidc/token`; useful for tenant scoping tests.
- `KMAAS_ADMIN_TOKEN`: platform-admin API credential.
- Never reuse `LITELLM_MASTER_KEY` as a client credential; gateway-auth injects it internally.

## Finalizer and Deletion Behavior

- `Tenant` and `ModelService` have finalizers.
- `ModelService` deletion removes the KServe `InferenceService`, then republishes the gateway.
- `MaaSGateway` deletion restores the gateway Deployments to bootstrap ConfigMaps and removes generated revision ConfigMaps.
- `ModelAccessPolicy` and `TenantQuota` have no finalizers because they own no external resources; gateway-auth reads them live.
- Terminating Tenants, MaaSGateways, and InferenceServices are excluded from gateway publication. Do not re-enable a terminating object by editing it.

## Change Hygiene

- Update `contracts/model-catalog.yaml` when adding a model so capability documentation stays aligned with the runtime catalog.
- Add versioned pricing for each new logical model; otherwise cost may be absent from usage.
- Keep generated names, ports, and model IDs consistent across the ISVC, gateway catalog, grant, and pricing.
- Run repository checks after code changes:
  ```sh
  uv run ruff check .
  uv run pytest
  kubectl kustomize deploy >/dev/null
  ```
