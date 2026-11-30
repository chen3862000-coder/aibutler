# AIButler Local Runbook

Diagnostics for the research profile. Grafana: `kubectl -n aibutler-system port-forward svc/grafana 3000:3000` (anonymous viewer). Prometheus: `kubectl -n aibutler-system port-forward svc/prometheus 9090:9090`.

## Inference errors {#inference-errors}

Symptom: `InferenceHighErrorRate` — 5xx ratio above 5% for 5 minutes.

```sh
kubectl get maasgateway shared -n aibutler-system \
  -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason} {.message}{"\n"}{end}'
kubectl get deploy envoy litellm -n aibutler-system \
  -o jsonpath='{range .items[*]}{.metadata.name}{" ready="}{.status.readyReplicas}{"/"}{.spec.replicas}{"\n"}{end}'
kubectl logs -n aibutler-system deployment/envoy --tail=50
kubectl logs -n aibutler-system deployment/litellm --tail=50
```

Check the model backend too: `kubectl get inferenceservices -A` and the tenant predictor pods.

## Empty or refused inference response {#empty-response}

Symptom: `curl -s` prints nothing, or `curl: (7) Failed to connect`.

```sh
lsof -nP -iTCP:8080 -sTCP:LISTEN      # is the Envoy port-forward alive?
set -a; . deploy/local/.env; set +a
echo "${#AIBUTLER_CLIENT_TOKEN}"      # 64 expected; 0 means env not loaded
lsof -nP -iTCP:8000 -sTCP:LISTEN      # host runtime (vLLM-Metal / OMLX)
kubectl get pods -n aibutler-models -l serving.kserve.io/inferenceservice=llm-host-proxy
kubectl get maasgateway shared -n aibutler-system \
  -o jsonpath='{.status.activeRevision}{" "}{range .status.conditions[?(@.type=="Ready")]}{.status}{"\n"}{end}'
```

Re-run the call without `-s` (`-sS`) and with `-w '%{http_code} %{size_download}'`
to distinguish "nothing listening" from an empty upstream response. A live
`chat-local` call returns `200` with `model: qwen2.5-0.5b-instruct-4bit`.

## Auth failures {#auth-failures}

Symptom: `AuthzDecisionErrors` — gateway-auth returning 5xx decisions.

```sh
kubectl logs -n aibutler-system deployment/gateway-auth --tail=80
kubectl exec -n aibutler-system deploy/redis -- redis-cli ping
kubectl get --raw /api/v1/namespaces/aibutler-system/services/https:gateway-auth:8080/proxy/healthz 2>/dev/null || true
```

Common causes: Redis unreachable (quota path), stale tenant policy cache (503 `tenant_policy_cache_not_initialized`), or OIDC JWKS fetch failing.

## Gateway publish {#gateway-publish}

Symptom: `GatewayPublishFailing` — `aibutler_gateway_publish_total{result="failure"}` increasing.

```sh
kubectl get maasgateway shared -n aibutler-system -o jsonpath='{.status.message}{"\n"}'
kubectl logs -n aibutler-system deployment/kmaas-operator --tail=80
kubectl get configmaps -n aibutler-system
```

Likely causes: an unready InferenceService referenced by the catalog, missing provider Secret, invalid generated Envoy config, or a rollout that exceeded the deadline. The previous revision remains active; fix the cause and let the 60s drift timer republish.

## Quota denials {#quota-denials}

Symptom: `QuotaDenialSpike` — more than 50 denials in 10 minutes.

```sh
kubectl get tenant marketing -o jsonpath='{.spec.tokensPerMinute} {.spec.monthlyTokenBudget}{"\n"}'
kubectl get tenantquota -n tenant-marketing -o yaml | grep -E 'tokensPerMinute|monthlyTokenBudget|budgetUsdMonthly'
kubectl exec -n aibutler-system deploy/redis -- redis-cli --scan --pattern 'q:marketing:*' | head
kubectl exec -n aibutler-system deploy/redis -- redis-cli GET "spend:marketing:$(date +%Y-%m)"
```

Remember: RPM/TPM are per-minute windows; monthly budget is token-based, and currency budget is check-only.

## Usage ingest {#usage-ingest}

Symptom: `UsageIngestFailing` — provider usage not reaching the ledger.

```sh
kubectl logs -n aibutler-system deployment/litellm --tail=80 | grep -i usage
kubectl logs -n aibutler-system deployment/kmaas-api --tail=80
kubectl exec -n aibutler-system statefulset/postgres -- \
  psql -U litellm -d litellm -c "select count(*) from aibutler.usage_events;"
```

Check `KMAAS_INTERNAL_TOKEN` matches between LiteLLM and the API, and that the API can reach PostgreSQL.

## Target down {#target-down}

Symptom: `ScrapeTargetDown`.

```sh
kubectl get pods -n aibutler-system
kubectl get svc -n aibutler-system envoy litellm gateway-auth kmaas kmaas-operator-metrics
kubectl get networkpolicy -n aibutler-system allow-prometheus-scrape -o yaml
```

Envoy metrics come from the admin listener on `:9901`; the `envoy` Service must expose that port and the NetworkPolicy must allow only Prometheus.

## Known limitations

- Prometheus stores metrics in `emptyDir`, so history is lost on pod restart.
- No Alertmanager is deployed: alert rules evaluate in Prometheus, but delivery (email/Slack) is not wired.
- Grafana runs as an anonymous viewer with read-only provisioning; there is no auth for dashboards.
- Currency budgets are check-only and can briefly overshoot before ingest records actual cost.
