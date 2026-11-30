# AIButler Troubleshooting Reference

Start with the request path:

```text
client -> Envoy -> gateway-auth -> LiteLLM -> KServe predictor -> runtime
```

Identify where the failure occurs before changing configuration. Never weaken authorization as a diagnostic shortcut.

## 1. Empty response or connection failure

Symptoms: `curl: (7)`, empty body, `bytes=0`.

Check:

```sh
kubectl -n aibutler-system get pods -l app=envoy
kubectl -n aibutler-system get svc envoy-local
```

Causes and fixes:

| Cause | Fix |
| --- | --- |
| LoadBalancer endpoint unavailable | Verify `envoy-local`; restart Docker Desktop; fall back to `kubectl port-forward svc/envoy 8080:8080` |
| Envoy Pod not running | Inspect `kubectl -n aibutler-system describe pod -l app=envoy` |
| Client hitting the wrong host/port | Use `http://127.0.0.1:8080` |
| Empty token variable | Source `deploy/local/.env` and check non-empty |

## 2. HTTP 403

The request reached gateway-auth and was denied.

Check the token source:

```sh
set -a; . deploy/local/.env; set +a
printf '%s\n' "${AIBUTLER_CLIENT_TOKEN:+static token present}"
```

Check static credential allowlist:

```sh
kubectl -n aibutler-system get secret aibutler-secrets \
  -o jsonpath='{.data.AIBUTLER_CLIENT_TOKENS}' | base64 -d | python3 -m json.tool
```

Check tenant grants and catalog:

```sh
kubectl get tenant marketing -o yaml
kubectl -n aibutler-system get maasgateway shared -o yaml
kubectl -n tenant-marketing get modelaccesspolicy -o yaml
```

Common causes:

| Cause | Fix |
| --- | --- |
| Model not in static token `allowed_models` | Add it to `AIBUTLER_CLIENT_TOKENS`, recreate Secret, restart gateway-auth |
| Model not granted in Tenant | Add matching `spec.modelGrants` entry |
| `name` or `modelServiceRef` mismatch | Make both exactly equal catalog fields |
| Tenant disabled | Set `spec.enabled: true` |
| Principal not in `allowedPrincipals` | Add the principal or member |
| `ModelAccessPolicy` excludes model/principal | Update `modelNames` / `allowedPrincipals` |
| Gateway policy cache stale | Check gateway Ready; wait for watch refresh or restart gateway-auth |
| Unknown endpoint | Use only `/v1/models`, `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/rerank`, or a published `/custom/...` route |

Cross-tenant requests must return 403. Do not "fix" that.

## 3. HTTP 429

Quota or budget breaker denied the request.

| Reason | Meaning |
| --- | --- |
| `tenant_rpm_exceeded` | Request-rate limit |
| `tenant_tpm_exceeded` | Tokens-per-minute limit |
| `tenant_budget_exceeded` | Token budget |
| `tenant_budget_usd_exceeded` | Currency budget check |

Check:

```sh
kubectl get tenant marketing -o jsonpath='{.spec.tokensPerMinute} {.spec.monthlyTokenBudget} {.spec.budgetUsdMonthly}{"\n"}'
kubectl -n tenant-marketing get tenantquota -o yaml
kubectl -n aibutler-system exec deploy/redis -- redis-cli --scan --pattern 'q:marketing:*'
```

TenantQuota values override Tenant values. Per-grant `maxRequestsPerMinute` overrides the tenant-wide RPM limit. Wait for the minute window or update the intended limit. Do not disable quota enforcement to make a test pass.

## 4. HTTP 503

The gateway is unavailable, a backend is unavailable, or the host runtime is unreachable.

Check:

```sh
kubectl -n aibutler-system get pods
kubectl -n aibutler-system logs deploy/envoy --tail=100
kubectl -n aibutler-system logs deploy/gateway-auth --tail=100
kubectl -n aibutler-system logs deploy/litellm --tail=100
kubectl -n aibutler-models get pods
kubectl -n aibutler-models get inferenceservice
```

For `chat-local`:

```sh
lsof -nP -iTCP:8000 -sTCP:LISTEN
curl -fsS -H "Authorization: Bearer $AIBUTLER_OMLX_API_KEY" http://127.0.0.1:8000/v1/models
kubectl -n aibutler-models describe inferenceservice llm-host-proxy
kubectl -n aibutler-models logs deploy/llm-host-proxy-predictor --tail=100
```

The host proxy readiness checks the host runtime. Restart the runtime with:

```sh
set -a; . deploy/local/.env; set +a
scripts/start-host-runtime.sh
```

If the runtime is running but the proxy still fails, confirm the Pod reaches `host.docker.internal` and that the host firewall permits the port. Do not use `127.0.0.1` inside the Pod.

## 5. Gateway is not Ready

```sh
kubectl -n aibutler-system get maasgateway shared -o yaml
kubectl -n aibutler-system logs deploy/kmaas-operator --tail=300
kubectl -n aibutler-system get configmap | grep -E 'envoy-config-|litellm-config-'
kubectl -n aibutler-system get deploy envoy litellm -o yaml
```

Look for:

- `ValidationFailed`: duplicate model names, malformed model entry, unknown provider, missing provider Secret, grant/serviceRef mismatch.
- `ReconcileFailed`: rollout did not complete, deployment unavailable, API error.
- `lastGoodRevision` differs from `activeRevision`: a failed change preserved the previous config. Fix the invalid input and reapply.

Check the operator's generated LiteLLM model list without editing it:

```sh
kubectl -n aibutler-system get configmap litellm-config-<revision> -o jsonpath='{.data.config\.yaml}' | grep -E 'model_name|model:'
```

Do not hand-edit generated ConfigMaps.

## 6. Model missing from `/v1/models`

Discovery is generated by gateway-auth from the tenant policy snapshot and catalog. Check:

```sh
kubectl get tenant marketing -o jsonpath='{range .spec.modelGrants[*]}{.name}{" "}{.modelServiceRef}{"\n"}{end}'
kubectl -n aibutler-system get maasgateway shared -o jsonpath='{range .spec.models[*]}{.name}{" "}{.enabled}{" "}{.serviceRef}{"\n"}{end}'
kubectl -n aibutler-system get maasgateway shared -o jsonpath='{.status.ready}{"\n"}'
```

Causes:

- Grant missing or disabled.
- Catalog entry missing or disabled.
- Grant `name` does not equal catalog `name`.
- Grant `modelServiceRef` does not equal catalog `serviceRef`.
- Tenant disabled or terminating.
- Static token path: model not in `allowed_models`.
- Gateway not Ready; gateway-auth fails closed when the snapshot is unavailable.

Remember that discovery can list a granted model before its backend is Ready. Verify the ISVC and make a real call.

## 7. Inference reaches LiteLLM but fails at the backend

Symptoms: gateway returns an upstream error, 404, 503, or model-not-found.

Check:

```sh
kubectl -n aibutler-system logs deploy/litellm --tail=200
kubectl -n aibutler-models get svc,inferenceservice
kubectl -n aibutler-models describe inferenceservice <name>
```

Common causes:

| Cause | Fix |
| --- | --- |
| `providerModel` wrong | Set it to the backend's served model ID |
| Backend path wrong | OpenAI-compatible backends must serve `/v1/...` |
| Predictor Service not ready | Wait for KServe readiness and Pods |
| NetworkPolicy blocks LiteLLM | Allow ingress from `aibutler-system` LiteLLM Pod |
| Host proxy points at wrong port | Update `HOST_MODEL_URL` to the actual runtime port |
| Host runtime API key mismatch | Fix the Secret or restart the runtime with the same key |

## 8. Embedding-specific checks

```sh
curl -s -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"embedding-minilm","input":["alpha","beta"]}' \
  http://127.0.0.1:8080/v1/embeddings | python3 -m json.tool
```

Check:

- `data[*].embedding` length matches the documented dimension.
- Vectors are normalized if the contract says normalized.
- `usage.prompt_tokens` is present when the backend reports usage.
- The backend `EMBEDDING_MODEL_ID` matches the catalog `providerModel`.
- The image actually contains the tokenizer and ONNX artifact; mount or bake them in.

`embedding-default` is a deterministic fixture. `embedding-minilm` is the real semantic example.

## 9. Static token works for old models but not new ones

The static local credential is an allowlist as well as an identity. Update `allowed_models` in `AIBUTLER_CLIENT_TOKENS`, recreate the Secret, and restart gateway-auth. Or validate with a dev OIDC token, which is constrained by tenant grants rather than the static allowlist.

## 10. Deletion is stuck

Check finalizers:

```sh
kubectl get tenant marketing -o jsonpath='{.metadata.finalizers}{"\n"}'
kubectl -n tenant-marketing get modelservice <name> -o jsonpath='{.metadata.finalizers}{"\n"}'
kubectl -n aibutler-system get maasgateway shared -o jsonpath='{.metadata.finalizers}{"\n"}'
```

Finalizer behavior:

- Tenant deletion cleans up or orphans the namespace according to `deletionPolicy`.
- ModelService deletion removes the KServe ISVC and republishes the gateway.
- MaaSGateway deletion restores bootstrap gateway config and deletes generated ConfigMaps.
- ModelAccessPolicy and TenantQuota own no external resources and have no finalizer.

If a finalizer is stuck, inspect operator logs first. Do not remove finalizers manually unless the owning resource is already gone and an operator bug is confirmed.

## 11. Useful status snapshot

```sh
kubectl -n aibutler-system get maasgateway shared \
  -o jsonpath='ready={.status.ready} reason={.status.reason} active={.status.activeRevision} lastGood={.status.lastGoodRevision}{"\n"}'

kubectl -n aibutler-system get deploy envoy litellm \
  -o jsonpath='{range .items[*]}{.metadata.name}{" rev="}{.spec.template.metadata.annotations.aibutler\.dev/config-revision}{" available="}{.status.availableReplicas}{"\n"}{end}'

kubectl get tenant marketing \
  -o jsonpath='enabled={.spec.enabled} ready={.status.ready} reason={.status.reason}{"\n"}'

kubectl get inferenceservice -A
kubectl -n aibutler-system get pods
```
