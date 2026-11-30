# AIButler Operations Reference

Use these checks from the repository root. Examples use tenant `marketing`. Do not print secret values into logs.

## 1. Preflight

```sh
kubectl config current-context
kubectl get nodes
kubectl get ns aibutler-system aibutler-models tenant-marketing
kubectl -n aibutler-system get pods
kubectl -n aibutler-models get pods
```

If the stack is not installed, follow `docs/LOCAL_SETUP.md`; KServe is a separate cluster-wide installation described in `docs/KSERVE.md`.

Envoy is exposed locally by the `envoy-local` LoadBalancer Service on `127.0.0.1:8080`; only the KMaaS API needs a port-forward:

```sh
kubectl -n aibutler-system port-forward svc/kmaas 8081:8080 >/dev/null 2>&1 &
set -a; . deploy/local/.env; set +a
```

## 2. Gateway and data-plane health

```sh
kubectl -n aibutler-system get maasgateway shared
kubectl -n aibutler-system get maasgateway shared \
  -o jsonpath='ready={.status.ready} reason={.status.reason} revision={.status.activeRevision}{"\n"}'

kubectl -n aibutler-system get deploy envoy litellm \
  -o jsonpath='{range .items[*]}{.metadata.name}{" rev="}{.spec.template.metadata.annotations.aibutler\.dev/config-revision}{" desired="}{.spec.replicas}{" available="}{.status.availableReplicas}{"\n"}{end}'

kubectl -n aibutler-system get pods -l 'app in (envoy,litellm,gateway-auth)'
kubectl -n aibutler-system logs deploy/kmaas-operator --tail=200
```

Expected: `ready=true`; `activeRevision` equals both Deployment revision annotations; required replicas are available.

## 3. Tenants and namespaces

```sh
kubectl get tenants.kmaas.aibutler.dev
kubectl get tenant marketing -o yaml

kubectl get ns tenant-marketing --show-labels
kubectl -n tenant-marketing get resourcequota,networkpolicy,role,rolebinding
kubectl -n tenant-marketing get modelservice,modelaccesspolicy,tenantquota
```

Expected: the namespace exists; quota and baseline network policies exist; developer RBAC exists only when the tenant lists model-developer members.

Use the typed `status.conditions` entries as the authoritative reconciliation status. The
top-level `ready` and `reason` fields remain concise compatibility summaries:

```sh
kubectl get tenant marketing \
  -o jsonpath='{range .status.conditions[*]}{.type}={.status} ({.reason}){"\n"}{end}'
kubectl -n tenant-marketing get modelservice <name> \
  -o jsonpath='{range .status.conditions[*]}{.type}={.status} ({.reason}){"\n"}{end}'
```

## 4. Catalog and grants

```sh
kubectl -n aibutler-system get maasgateway shared \
  -o jsonpath='{range .spec.models[*]}{.name}{" -> "}{.serviceRef}{" enabled="}{.enabled}{"\n"}{end}'

kubectl get tenant marketing \
  -o jsonpath='{range .spec.modelGrants[*]}{.name}{" -> "}{.modelServiceRef}{" enabled="}{.enabled}{"\n"}{end}'

kubectl get tenant marketing \
  -o jsonpath='{range .spec.allowedPrincipals[*]}{.}{"\n"}{end}'
```

Checks:

- Names in `spec.modelGrants` must exist in `MaaSGateway.spec.models`.
- `modelServiceRef` must exactly equal the catalog `serviceRef`.
- The caller principal must be in `allowedPrincipals` or `members`.
- An existing `ModelAccessPolicy` can narrow access further.

## 5. KServe backends

```sh
kubectl get inferenceservice -A
kubectl -n aibutler-models get inferenceservice,deploy,svc
kubectl -n aibutler-models describe inferenceservice llm-host-proxy
kubectl -n aibutler-models describe inferenceservice embedding-minilm
```

The host proxy is ready only when the macOS runtime is reachable. Check the host process on the Mac:

```sh
lsof -nP -iTCP:8000 -sTCP:LISTEN
curl -fsS -H "Authorization: Bearer $AIBUTLER_OMLX_API_KEY" http://127.0.0.1:8000/v1/models
```

Use a different host port for each additional local LLM.

## 6. Credentials

Load local environment values without echoing them:

```sh
set -a; . deploy/local/.env; set +a
```

Static client token:

```sh
curl -s -H "Authorization: Bearer $AIBUTLER_CLIENT_TOKEN" \
  http://127.0.0.1:8080/v1/models
```

Dev OIDC tenant token:

```sh
TOKEN=$(curl -s -X POST http://127.0.0.1:8081/dev/oidc/token \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"subject":"owner-1","tenant_id":"marketing","roles":["tenant-owner"]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
```

The static token credential has an `allowed_models` list in `AIBUTLER_CLIENT_TOKENS`. After adding a model, either update that list and restart gateway-auth or validate with an OIDC token. OIDC tokens are not constrained by the static list.

Rotating credentials requires restarting consumers of the Secret, including `gateway-auth`, `litellm`, and `kmaas-api`.

## 7. Baseline smoke and tenant checks

```sh
scripts/smoke-local.sh
```

The script checks authenticated discovery, real chat, real embeddings, unknown-endpoint denial, unauthorized-model denial, and invalid-key denial. If it fails, use `references/troubleshooting.md` rather than weakening authorization.

End-to-end tenant verification:

```sh
kubectl get tenant marketing -o yaml
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/models
curl -s -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"chat-local","messages":[{"role":"user","content":"hi"}],"max_tokens":8}' \
  http://127.0.0.1:8080/v1/chat/completions
curl -s -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"embedding-minilm","input":["alpha","beta"]}' \
  http://127.0.0.1:8080/v1/embeddings
```

Cross-tenant and ungranted-model checks must return 403. Quota breaches must return 429 with `tenant_rpm_exceeded`, `tenant_tpm_exceeded`, `tenant_budget_exceeded`, or `tenant_budget_usd_exceeded`.

## 8. Tenant lifecycle

Disable a tenant to quarantine traffic:

```sh
kubectl patch tenant marketing --type merge -p '{"spec":{"enabled":false}}'
kubectl -n tenant-marketing get networkpolicy
```

Restore:

```sh
kubectl patch tenant marketing --type merge -p '{"spec":{"enabled":true}}'
```

Tenant deletion honors `spec.deletionPolicy`:

- `retain` marks the namespace orphaned and keeps it.
- `delete` deletes the `tenant-<name>` namespace.

Prefer changing the source Tenant manifest and applying it rather than performing one-off patches.

## 9. Policy and quota overrides

Optional examples live in `deploy/local/examples/marketing-policy.yaml`.

```sh
kubectl apply -f deploy/local/examples/marketing-policy.yaml
sleep 15
kubectl -n tenant-marketing get modelaccesspolicy,tenantquota
kubectl -n tenant-marketing get modelaccesspolicy marketing-chat-only \
  -o jsonpath='{range .status.conditions[*]}{.type}={.status} ({.reason}){"\n"}{end}'
```

If a policy exists, newly granted models are denied until added to `spec.modelNames`.

Quota fields are passed to the gateway; per-grant `maxRequestsPerMinute` takes precedence over the tenant-wide RPM limit.

## 10. Usage, pricing, and budgets

```sh
curl -s -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" http://127.0.0.1:8081/v1/pricing
curl -s -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" http://127.0.0.1:8081/v1/tenants/marketing/usage
curl -s -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" \
  http://127.0.0.1:8081/v1/tenants/marketing/usage/export -o marketing-usage.csv
```

Check the ledger:

```sh
kubectl -n aibutler-system exec statefulset/postgres -- \
  psql -U litellm -d litellm -c \
  "select tenant_id, logical_model, input_tokens, output_tokens, cost_usd
   from aibutler.usage_events order by observed_at desc limit 10;"
```

Provider-reported token rows are billing-grade inputs; gateway-observed request counts are separate and not billing-grade. Currency budgets are check-only and can briefly overshoot.

## 11. Observability

```sh
kubectl -n aibutler-system get pods -l app=prometheus
kubectl -n aibutler-system get pods -l app=grafana
kubectl -n aibutler-system port-forward svc/prometheus 9090:9090
kubectl -n aibutler-system port-forward svc/grafana 3000:3000
```

Useful queries:

```promql
sum(rate(aibutler_authz_decisions_total[5m])) by (outcome)
sum(rate(aibutler_gateway_publish_total[5m])) by (result)
sum(rate(aibutler_quota_denials_total[5m])) by (reason)
```

## 12. Safe change procedure

1. Read the current object and source manifest.
2. Make the smallest change.
3. Validate manifests and code:
   ```sh
   kubectl kustomize deploy >/dev/null
   uv run ruff check .
   uv run pytest
   ```
4. Apply the source manifest.
5. Watch reconcile and rollout:
   ```sh
   kubectl -n aibutler-system get maasgateway shared -w
   kubectl -n aibutler-system rollout status deploy/envoy
   kubectl -n aibutler-system rollout status deploy/litellm
   ```
6. Verify discovery, a real call, and a denied call.
7. If a rollback is needed, revert the grant/catalog change and reapply. Do not manually patch generated ConfigMaps.

## 13. Cleanup

```sh
pkill -f "port-forward svc/kmaas" 2>/dev/null || true
```

Do not delete namespaces or generated resources as a shortcut for a configuration error.
