# Local Setup

## Models

Downloaded artifacts live under `/Volumes/ORICO/Models` (host path):

- LLM: `omlx/qwen2.5-0.5b-instruct-4bit` — `mlx-community/Qwen2.5-0.5B-Instruct-4bit`, pinned revision `a5339a4131f135d0fdc6a5c8b5bbed2753bbe0f3` (Apache-2.0, ~278 MB). Served by vLLM-Metal (or OMLX) on `127.0.0.1:8000`.
- Embeddings: `all-MiniLM-L6-v2` — `sentence-transformers/all-MiniLM-L6-v2`, pinned revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` (Apache-2.0), qint8 ARM64 ONNX plus tokenizer.

```sh
hf download mlx-community/Qwen2.5-0.5B-Instruct-4bit \
  --revision a5339a4131f135d0fdc6a5c8b5bbed2753bbe0f3 \
  --local-dir /Volumes/ORICO/Models/omlx/qwen2.5-0.5b-instruct-4bit

hf download sentence-transformers/all-MiniLM-L6-v2 \
  --revision 1110a243fdf4706b3f48f1d95db1a4f5529b4d41 \
  --local-dir /Volumes/ORICO/Models/all-MiniLM-L6-v2 \
  --include "onnx/model_qint8_arm64.onnx" "tokenizer.json" "tokenizer_config.json" \
            "special_tokens_map.json" "config.json" "vocab.txt" "1_Pooling/config.json" "README.md"
```

Install the host LLM runtime (Apple Silicon):

```sh
# vLLM-Metal (primary)
UV_HTTP_TIMEOUT=600 bash -c 'curl -fsSL https://raw.githubusercontent.com/vllm-project/vllm-metal/main/install.sh | bash -s -- --stable'

# Alternative: OMLX (already available in this environment)
```

Start it with the helper (reads `AIBUTLER_OMLX_API_KEY` from `deploy/local/.env`):

```sh
set -a; . deploy/local/.env; set +a
scripts/start-host-runtime.sh          # vLLM-Metal, port 8000
# AIBUTLER_HOST_RUNTIME=omlx scripts/start-host-runtime.sh   # alternative
```

vLLM scans `*.safetensors` and fails on macOS AppleDouble `._*` files that the exFAT volume regenerates, so the script serves a clean APFS copy while the canonical weights stay under `/Volumes/ORICO/Models`.

To enable OpenAI-compatible tool calling for Qwen2.5, restart the runtime with auto tool choice and the model-compatible parser:

```sh
AIBUTLER_HOST_ENABLE_AUTO_TOOL_CHOICE=1 \
AIBUTLER_HOST_TOOL_CALL_PARSER=hermes \
scripts/start-host-runtime.sh
```

vLLM rejects `tool_choice: "auto"` unless `--enable-auto-tool-choice` and `--tool-call-parser` are set. Qwen2.5 emits Hermes-style `<tool_call>` JSON, so the `hermes` parser is compatible. Envoy and LiteLLM pass the tool request through unchanged; no gateway configuration change is required.

Stop the runtime with `pkill -f "vllm serve"` or `pkill -f "omlx serve"`.

Build the real embedding image. Weights stay outside git via a named build context:

```sh
mkdir -p /tmp/minilm-ctx/onnx
cp /Volumes/ORICO/Models/all-MiniLM-L6-v2/onnx/model_qint8_arm64.onnx /tmp/minilm-ctx/onnx/
cp /Volumes/ORICO/Models/all-MiniLM-L6-v2/tokenizer.json /tmp/minilm-ctx/
docker build -f Dockerfile.embedding --build-context models=/tmp/minilm-ctx \
  -t aibutler/minilm-embedding:dev .
```

The host proxy reaches OMLX via `host.docker.internal:8000`; this was validated from Pods. `/Volumes/ORICO/Models` itself is never mounted into Pods.

## Prerequisites

- macOS with Docker Desktop Kubernetes enabled and a working `kubectl` context.
- Python 3.12 and `uv` for local tests.
- Docker Desktop Kubernetes must have enough memory for Envoy, LiteLLM, PostgreSQL, KMaaS, and optional KServe. Model weights are not bundled.
- A host LLM runtime (OMLX or vLLM-Metal). Its OpenAI-compatible API must be reachable from Kubernetes Pods; `host.docker.internal:8000` was validated locally.

## Baseline

1. Run `scripts/bootstrap-local.sh`. It generates local credentials in the git-ignored `deploy/local/.env` with file mode 600 and creates/updates the Kubernetes Secret. To rotate credentials deliberately, remove the file or set `AIBUTLER_REGENERATE_LOCAL_CREDENTIALS=true`.
2. `deploy/kustomization.yaml` creates the `marketing` Tenant. For other tenants, use the KMaaS Tenant API or apply a Tenant CR.
3. Build the KMaaS image for the Docker Desktop node architecture and tag it as `aibutler/kmaas:dev`.
4. Apply the CRDs and baseline with `kubectl apply -k deploy`.
5. Verify the stable local Envoy endpoint: `kubectl -n aibutler-system get svc envoy-local`. Docker Desktop maps this LoadBalancer Service to `http://127.0.0.1:8080`, so no Envoy port-forward is required.
6. Port-forward KMaaS: `kubectl -n aibutler-system port-forward svc/kmaas 8081:8080`.
7. Verify `GET http://127.0.0.1:8081/healthz` and call inference using the credential in the local Secret.
8. Run `scripts/smoke-local.sh` for authenticated chat/embedding, denial, and tenant reconciliation checks.

The local overlay includes `envoy-local` (type `LoadBalancer`). Docker Desktop exposes it on `127.0.0.1:8080` and keeps the host port stable when the Envoy Pod is replaced. The in-cluster `envoy` ClusterIP Service remains the Kubernetes-facing endpoint. If the LoadBalancer mapping is unavailable on another cluster, fall back to `kubectl -n aibutler-system port-forward svc/envoy 8080:8080`.

KMaaS reconciles the `shared` MaaSGateway catalog with enabled Tenant model grants and ready KServe predictors. It generates versioned Envoy/LiteLLM ConfigMaps and updates both Deployments; it reports Ready only after both are available on the active revision. Check `MaaSGateway/shared` status and the `aibutler.dev/config-revision` Deployment annotations. `chat-kserve-demo` routes through the KServe mock predictor and returns a deterministic response, not an actual LLM. `chat-local` remains disabled until the host runtime and its KServe proxy are ready.

LiteLLM and KMaaS share PostgreSQL, but LiteLLM serving pods have `DISABLE_SCHEMA_UPDATE=true`; they never run automatic Prisma schema updates during restart. Run schema migrations as a separate, manually triggered Job using the target LiteLLM image before a planned LiteLLM upgrade. Review the migrations and back up PostgreSQL first: the current LiteLLM startup schema-push behavior previously warned that it could drop a non-empty table. LiteLLM uses a startup probe and a zero-unavailable rolling update so an unready replacement does not take down its serving replica. Prometheus alerts if LiteLLM's scrape target stays unavailable for one minute.

For a planned LiteLLM schema migration, review the target image's migrations and back up the database. The guarded runner creates the opt-in Job and blocks until it succeeds; continue with the deployment only after it exits successfully:

```sh
AIBUTLER_DB_BACKUP_CONFIRMED=true sh scripts/migrate-litellm.sh
kubectl apply -k deploy
```

The runner refuses to start unless you explicitly confirm the database backup. A failed Job prints its logs and exits nonzero; do not roll out the target gateway image until it succeeds. Do not run it for routine restarts; it deliberately enables LiteLLM's schema update path for that one run.

The baseline container does not install ONNX Runtime. The MobileNet adapter returns HTTP 503 until ONNX Runtime is installed and a compatible model is mounted at `/models/mobilenet-v2.onnx`. For actual MobileNet inference, build `docker build -f Dockerfile.vision -t aibutler/kmaas-vision:dev .`, provide that model through a tenant-scoped volume or artifact workflow, and update the MobileNet InferenceService image/mount. The multimodal endpoint is only a contract fixture and does not run Gemma or another vision model. `embedding-default` is also still a deterministic fixture; use `embedding-minilm` for real semantic embeddings.

## Local credentials

`scripts/bootstrap-local.sh` generates these with `openssl rand -hex 32` and writes
them to the git-ignored `deploy/local/.env` (mode 600), then syncs them into
Kubernetes Secrets.

| Variable | Purpose | Consumed by |
| --- | --- | --- |
| `AIBUTLER_CLIENT_TOKEN` | Client credential apps send as `Authorization: Bearer ...` to Envoy | It is the key of the `AIBUTLER_CLIENT_TOKENS` map in Secret `aibutler-secrets` |
| `AIBUTLER_OMLX_API_KEY` | Protects the host LLM runtime | `vllm serve --api-key`; the KServe host proxy reads it as `HOST_MODEL_API_KEY` from `model-host-credentials` |
| `KMAAS_ADMIN_TOKEN` | Platform-admin credential | KMaaS management API (`/v1/tenants`, `/v1/pricing`, dev OIDC) |
| `LITELLM_MASTER_KEY` | Internal gateway→LiteLLM key | Injected by gateway-auth; never used by clients |

Read them locally:

```sh
set -a; . deploy/local/.env; set +a
printf 'client token: %s\n' "$AIBUTLER_CLIENT_TOKEN"
printf 'omlx key:     %s\n' "$AIBUTLER_OMLX_API_KEY"
```

Read them from the cluster:

```sh
kubectl -n aibutler-system get secret aibutler-secrets \
  -o jsonpath='{.data.AIBUTLER_CLIENT_TOKENS}' | base64 -d \
  | python3 -c 'import json,sys; print(list(json.load(sys.stdin))[0])'
kubectl -n aibutler-system get secret aibutler-secrets \
  -o jsonpath='{.data.AIBUTLER_OMLX_API_KEY}' | base64 -d; echo
```

Never commit `deploy/local/.env`. Re-running the bootstrap with
`AIBUTLER_REGENERATE_LOCAL_CREDENTIALS=true` rotates every credential; restart
`gateway-auth`, `litellm`, `kmaas-api`, and the host runtime afterwards.

### Quick chat-local check

```sh
TOKEN="$AIBUTLER_CLIENT_TOKEN"
curl -sS -o /tmp/out.json -w 'status=%{http_code} bytes=%{size_download}\n' \
  http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"chat-local","messages":[{"role":"user","content":"hi"}],"max_tokens":16}'
cat /tmp/out.json
```

An empty response with `curl -s` usually means the request never reached Envoy:

| Symptom | Cause | Fix |
| --- | --- | --- |
| `curl: (7)` or empty body | Docker Desktop or its `envoy-local` LoadBalancer mapping is unavailable | check `kubectl -n aibutler-system get svc envoy-local`; restart Docker Desktop; fall back to `kubectl port-forward svc/envoy 8080:8080` |
| `token length: 0` | `.env` not sourced, or missing `AIBUTLER_CLIENT_TOKEN` | derive it from `AIBUTLER_CLIENT_TOKENS` |
| `403` | token not in the Secret, or model not granted | restart `gateway-auth`; check `modelGrants` |
| `429` | quota/budget breaker | wait for the minute window or inspect `TenantQuota` |
| `503` | host runtime or KServe proxy down | check `lsof -iTCP:8000` and the proxy Pod |

## Identity, quotas, and metering

A dev-only OIDC issuer is enabled locally (`KMAAS_DEV_OIDC_ENABLED=true`). It exposes discovery, JWKS, and a token endpoint; tokens carry `aibutler_tenant` and `aibutler_roles`:

```sh
kubectl -n aibutler-system port-forward svc/kmaas 8081:8080 &
curl -s -X POST http://127.0.0.1:8081/dev/oidc/token \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"subject":"owner-1","tenant_id":"marketing","roles":["tenant-owner"]}'
```

Use the returned `access_token` as the inference bearer. Roles: `tenant-owner`, `tenant-admin`, `model-developer`, `billing-viewer`, `tenant-viewer`, plus global `platform-admin`. To use a real IdP, set `OIDC_ISSUER`, `OIDC_AUDIENCE`, and `OIDC_JWKS_URL` on both `kmaas-api` and `gateway-auth`, and set `KMAAS_DEV_OIDC_ENABLED=false`.

Quotas are shared through Redis. Configure `tokensPerMinute`, `monthlyTokenBudget`, and per-grant `maxRequestsPerMinute` on the Tenant CR. The local `marketing` tenant allows 250,000 estimated tokens per minute for interactive agent work. Denials return HTTP 429 with `tenant_rpm_exceeded`, `tenant_tpm_exceeded`, or `tenant_budget_exceeded`.

Billing-grade usage stores provider-reported tokens priced by the versioned `aibutler.pricing` table:

```sh
curl -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" \
  http://127.0.0.1:8081/v1/tenants/marketing/usage
curl -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" http://127.0.0.1:8081/v1/pricing
```

## DeepSeek external provider

The catalog already publishes `deepseek-chat`. Add the key without committing it:

```sh
read -rs DEEPSEEK_API_KEY
python3 - "$DEEPSEEK_API_KEY" <<'INNER_EOF'
import sys, pathlib
p = pathlib.Path("deploy/local/.env")
lines = [l for l in p.read_text().splitlines() if not l.startswith("DEEPSEEK_API_KEY=")]
lines.append(f"DEEPSEEK_API_KEY='{sys.argv[1]}'")
p.write_text("\n".join(lines) + "\n")
INNER_EOF
chmod 600 deploy/local/.env
set -a; . deploy/local/.env; set +a
scripts/create-local-secrets.sh
kubectl rollout restart deployment/litellm -n aibutler-system
```

Then call `model: deepseek-chat` through Envoy. Traffic leaves the cluster only for tenants explicitly granted `externalProviderAllowed`.

## KServe

KServe is a separate cluster-wide installation. Review [`KSERVE.md`](KSERVE.md) and verify the target version/dependencies before applying. Confirm Docker Desktop Pod-to-Mac networking before enabling the host proxy. `/Volumes/ORICO/Models` is not mounted into Pods by this setup.

After installing KServe, apply the in-cluster examples with `kubectl apply -f deploy/kserve/model-examples.yaml -f deploy/kserve/mock-llm.yaml`. Once the Mac runtime is listening and Pod-to-host connectivity has been verified, apply `kubectl apply -f deploy/kserve/host-proxy.yaml`.

The `MaaSGateway/shared` CR in `deploy/local/examples/maasgateway.yaml` is the published catalog. Add/disable a model there, then grant/revoke it with `spec.modelGrants` on a Tenant. KMaaS resolves ready KServe InferenceServices, generates versioned Envoy/LiteLLM configuration, and rolls both Deployments. It reports Ready only after both are available on the target revision. Check the `ConfigValid`, `RolloutReady`, and aggregate `Ready` entries in `status.conditions`, `status.activeRevision`, and matching Deployment annotation `aibutler.dev/config-revision`. Do not edit generated `envoy-config-<revision>` or `litellm-config-<revision>` ConfigMaps manually.

The host-proxy manifest expects `omlx serve ... --host 0.0.0.0 --port 8000 --api-key "$AIBUTLER_OMLX_API_KEY"` (or an equivalent OpenAI-compatible runtime). Model weights must already exist and the host firewall/network must permit Pod access; do not launch a download until disk and memory capacity are understood.

The Tenant ModelService API exposes create/list/update/delete operations under `/v1/tenants/{tenant}/model-services`. Creating or updating a model service requires the logical model to be enabled in the Tenant CR; the Operator reconciles it to an InferenceService in the tenant namespace and publishes KServe readiness through `ModelService.status.conditions[type=Ready]` (`Unknown` while provisioning). Top-level `status.ready` / `status.reason` remain summary fields. These M0-M5 management mutations currently require the platform-admin token; tenant-owner/admin delegation is not implemented.

## Observability

Prometheus and Grafana run in `aibutler-system`:

```sh
kubectl -n aibutler-system port-forward svc/prometheus 9090:9090 &
kubectl -n aibutler-system port-forward svc/grafana 3000:3000 &
# Grafana: http://127.0.0.1:3000 (anonymous read-only viewer)
# Prometheus: http://127.0.0.1:9090
kubectl get pods -n aibutler-system -l app=prometheus
kubectl logs -n aibutler-system deployment/kmaas-operator | grep -i publish
```

Scrape targets: Envoy admin (`:9901`), gateway-auth, KMaaS API, operator (`:9100`), LiteLLM. Rules cover 5xx ratio, authz errors, gateway publish failures, quota-denial spikes, usage-ingest failures, and target-down. See [`RUNBOOK.md`](RUNBOOK.md).

## FinOps

```sh
# Pricing (platform admin)
curl -s -X POST http://127.0.0.1:8081/v1/pricing \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"logicalModel":"chat-marketing","inputPerMillion":0.5,"outputPerMillion":1.5,"rateVersion":"2026-11"}'

# Capacity charge / credit
curl -s -X POST http://127.0.0.1:8081/v1/tenants/marketing/adjustments \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"amountUsd":50,"reason":"Dedicated GPU pool","category":"gpu-capacity","reference":"PO-1"}'

# Showback + export
curl -s -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" \
  http://127.0.0.1:8081/v1/tenants/marketing/usage
curl -s -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" \
  http://127.0.0.1:8081/v1/tenants/marketing/usage/export -o marketing-usage.csv
```

Currency budget: set `budgetUsdMonthly` on the Tenant or TenantQuota. Enforcement returns `429 tenant_budget_usd_exceeded`; it is check-only and can briefly overshoot until ingest records the actual cost.

## Checks

End-to-end tenant verification steps live in [`VERIFY_TENANT_SETUP.md`](VERIFY_TENANT_SETUP.md).

```sh
uv sync --extra dev --extra vision
uv run pytest
uv run ruff check .
kubectl apply --dry-run=client -k deploy
```
