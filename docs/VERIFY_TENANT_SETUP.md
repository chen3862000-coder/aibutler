# Verify Tenant Setup

A read-only checklist for validating a tenant end to end in the local research profile. The examples use the `marketing` tenant; replace the name for other tenants.

Run commands from the repository root. Sections 1-8 are read-only; section 9 contains deliberate mutations.

## Prerequisites

- The local stack is deployed (`kubectl apply -k deploy`) and `scripts/smoke-local.sh` passes.
- `deploy/local/.env` exists with local credentials (it is git-ignored).
- The host LLM runtime is running if you want to exercise real chat inference.

Optional port-forwards used below:

```sh
kubectl -n aibutler-system port-forward svc/kmaas 8081:8080 >/dev/null 2>&1 &
kubectl -n aibutler-system port-forward svc/envoy 8080:8080 >/dev/null 2>&1 &
set -a; . deploy/local/.env; set +a
```

## 1. Tenant object and reconciliation

```sh
kubectl get tenants.kmaas.aibutler.dev
kubectl get tenant marketing -o yaml | sed -n '/^status:/,$p'
kubectl get tenant marketing \
  -o jsonpath='{.status.tenant_reconcile.ready} {.status.tenant_reconcile.namespace}{"\n"}'
```

Expected: `ready` is `true` and the namespace is `tenant-marketing`.

## 2. Namespace and baseline controls

```sh
kubectl get ns tenant-marketing --show-labels
kubectl get resourcequota,limitrange -n tenant-marketing
kubectl get resourcequota tenant-budget -n tenant-marketing \
  -o jsonpath='{.status.hard}{"\n"}'
kubectl get networkpolicy -n tenant-marketing
kubectl get role,rolebinding -n tenant-marketing
```

Expected:

- `tenant-budget` exists, including `requests.nvidia.com/gpu` when `maxGpu` is set.
- `tenant-ingress-baseline` and `tenant-egress-baseline` exist.
- The developer Role/RoleBinding exists only when the tenant lists members.

## 3. Tenant-owned model placement

```sh
kubectl get modelservices.kmaas.aibutler.dev -A
kubectl get modelservice chat-local -n tenant-marketing \
  -o jsonpath='ready={.status.ready} reason={.status.reason}{"\n"}'
kubectl get inferenceservices -n tenant-marketing
kubectl get pods -n tenant-marketing -o wide
kubectl get modelservice chat-local -n tenant-marketing -o yaml | grep -A3 nodeSelector
```

Expected: `status.ready` is `true`, the InferenceService is `READY`, and a scheduled ModelService shows its `nodeSelector`/`tolerations`.

## 4. Catalog grants and gateway revision

```sh
kubectl get maasgateway shared -n aibutler-system \
  -o jsonpath='{range .spec.models[*]}{.name}{" -> "}{.serviceRef}{"\n"}{end}'
kubectl get tenant marketing \
  -o jsonpath='{range .spec.modelGrants[*]}{.name}{" enabled="}{.enabled}{"\n"}{end}'
kubectl get maasgateway shared -n aibutler-system \
  -o jsonpath='revision={.status.activeRevision} ready={.status.conditions[0].status}{"\n"}'
kubectl get deploy envoy litellm -n aibutler-system \
  -o jsonpath='{range .items[*]}{.metadata.name}{" rev="}{.spec.template.metadata.annotations.aibutler\.dev/config-revision}{" avail="}{.status.availableReplicas}{"\n"}{end}'
```

Expected: `activeRevision` matches both Deployment revisions, and each has an available replica.

## 5. OIDC token for a tenant user

```sh
TOKEN=$(curl -s -X POST http://127.0.0.1:8081/dev/oidc/token \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"subject":"owner-1","tenant_id":"marketing","roles":["tenant-owner"]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')

curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8081/v1/tenants/marketing | head -c 300
```

Expected: HTTP 200 with the tenant spec and status.

## 6. Inference: discovery and tenant alias

```sh
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/models

curl -s -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"chat-marketing","messages":[{"role":"user","content":"hi"}],"max_tokens":8}' \
  http://127.0.0.1:8080/v1/chat/completions | head -c 300
```

Expected: discovery lists only published, granted models; `chat-marketing` returns a completion routed to the tenant's own InferenceService.

### Quick chat-local check

```sh
TOKEN="$AIBUTLER_CLIENT_TOKEN"
curl -sS -o /tmp/chat-local.json -w 'status=%{http_code} bytes=%{size_download}\n' \
  http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"chat-local","messages":[{"role":"user","content":"hi"}],"max_tokens":16}'
cat /tmp/chat-local.json
```

Expect `200` and `model: qwen2.5-0.5b-instruct-4bit`. If the body is empty, the
port-forward or the host runtime is down — see `docs/RUNBOOK.md#empty-response`.

## 7. Negative checks

```sh
OTHER=$(curl -s -X POST http://127.0.0.1:8081/dev/oidc/token \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"subject":"u2","tenant_id":"sales","roles":["tenant-owner"]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')

curl -s -o /dev/null -w 'cross-tenant=%{http_code}\n' -H "Authorization: Bearer $OTHER" \
  http://127.0.0.1:8081/v1/tenants/marketing

curl -s -o /dev/null -w 'ungranted-model=%{http_code}\n' -H "Authorization: Bearer $OTHER" \
  -H 'content-type: application/json' \
  -d '{"model":"chat-marketing","messages":[]}' http://127.0.0.1:8080/v1/chat/completions

curl -s -o /dev/null -w 'bad-key=%{http_code}\n' -H 'Authorization: Bearer nope' \
  http://127.0.0.1:8080/v1/models

curl -s -o /dev/null -w 'unknown-endpoint=%{http_code}\n' -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"model":"chat-marketing"}' \
  http://127.0.0.1:8080/v1/admin/keys
```

Expected: `403` for all four checks.

## 8. Quotas, usage, and metering

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8081/v1/tenants/marketing/usage | head -c 400
curl -s -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" http://127.0.0.1:8081/v1/pricing

kubectl exec -n aibutler-system deploy/redis -- \
  redis-cli --scan --pattern 'q:marketing:*' | head
kubectl exec -n aibutler-system statefulset/postgres -- \
  psql -U litellm -d litellm -c \
  "select tenant_id, logical_model, input_tokens, output_tokens, cost_usd
   from aibutler.usage_events order by observed_at desc limit 5;"
```

Expected: usage is tenant-scoped with provider-reported token counts; pricing shows versioned rates.

To exercise the breaker, set `tokensPerMinute` low, send two large requests, and confirm the second returns `429 tenant_tpm_exceeded`.

## 9. Optional mutations (lifecycle)

Disable and quarantine:

```sh
kubectl patch tenant marketing --type merge -p '{"spec":{"enabled":false}}'
kubectl get networkpolicy -n tenant-marketing -o yaml | grep -A3 'ingress: \[\]'
kubectl get tenant marketing -o jsonpath='{.status.tenant_reconcile.ready}{"\n"}'   # false
```

Restore:

```sh
kubectl patch tenant marketing --type merge -p '{"spec":{"enabled":true}}'
```

## 10. Policy and quota overrides

`ModelAccessPolicy` and `TenantQuota` narrow the tenant CR. They are optional and
not part of the default bundle.

```sh
kubectl apply -f deploy/local/examples/marketing-policy.yaml
sleep 15
kubectl get modelaccesspolicy marketing-chat-only -n tenant-marketing \
  -o jsonpath='ready={.status.ready} reason={.status.reason}{"\n"}'
kubectl get tenantquota marketing-default -n tenant-marketing \
  -o jsonpath='ready={.status.ready} reason={.status.reason}{"\n"}'
```

Enforcement (policy allows only `chat-marketing` for `local-dev`):

```sh
LOCAL_DEV=$(curl -s -X POST http://127.0.0.1:8081/dev/oidc/token \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"subject":"local-dev","tenant_id":"marketing","roles":["model-developer"]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
OUTSIDER=$(curl -s -X POST http://127.0.0.1:8081/dev/oidc/token \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"subject":"dev-user","tenant_id":"marketing","roles":["model-developer"]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')

chat() { curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer $1" \
  -H 'content-type: application/json' \
  -d "{\"model\":\"$2\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":5}" \
  http://127.0.0.1:8080/v1/chat/completions; }

chat "$LOCAL_DEV" chat-marketing   # 200 (granted and in policy)
chat "$LOCAL_DEV" chat-local       # 403 (policy narrows models)
chat "$OUTSIDER" chat-marketing    # 403 (principal not in policy)
```

Quota override:

```sh
kubectl patch tenantquota marketing-default -n tenant-marketing \
  --type merge -p '{"spec":{"tokensPerMinute":50}}'
sleep 15
chat "$LOCAL_DEV" chat-marketing   # 200
chat "$LOCAL_DEV" chat-marketing   # 429 tenant_tpm_exceeded
```

Cleanup:

```sh
kubectl delete -f deploy/local/examples/marketing-policy.yaml
```

## Cleanup

```sh
pkill -f "port-forward svc/kmaas" 2>/dev/null || true
pkill -f "port-forward svc/envoy" 2>/dev/null || true
```
