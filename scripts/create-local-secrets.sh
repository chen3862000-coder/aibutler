#!/bin/sh
set -eu

: "${POSTGRES_PASSWORD:?Set a local PostgreSQL password}"
: "${DATABASE_URL:?Set the PostgreSQL URL; URL-encode special password characters}"
: "${LITELLM_MASTER_KEY:?Set a local LiteLLM master key}"
: "${AIBUTLER_GATEWAY_API_KEY:?Set a client gateway key}"
: "${KMAAS_ADMIN_TOKEN:?Set a KMaaS admin token}"
: "${AIBUTLER_CLIENT_TOKENS:?Set a JSON map of client token credentials}"
: "${AIBUTLER_OMLX_API_KEY:?Set an API key for the host LLM runtime}"
: "${KMAAS_INTERNAL_TOKEN:?Set an internal service token}"

if kubectl -n aibutler-system get secret aibutler-secrets >/dev/null 2>&1 \
  && kubectl -n aibutler-system get pod postgres-0 >/dev/null 2>&1; then
  printf "ALTER USER litellm WITH PASSWORD '%s';\n" "$POSTGRES_PASSWORD" \
    | kubectl -n aibutler-system exec -i postgres-0 -- psql -U litellm -d litellm
fi

kubectl create namespace aibutler-system --dry-run=client -o yaml | kubectl apply -f -
kubectl -n aibutler-system create secret generic aibutler-secrets \
  --from-literal=POSTGRES_PASSWORD="$POSTGRES_PASSWORD" \
  --from-literal=DATABASE_URL="$DATABASE_URL" \
  --from-literal=LITELLM_MASTER_KEY="$LITELLM_MASTER_KEY" \
  --from-literal=AIBUTLER_GATEWAY_API_KEY="$AIBUTLER_GATEWAY_API_KEY" \
  --from-literal=KMAAS_ADMIN_TOKEN="$KMAAS_ADMIN_TOKEN" \
  --from-literal=AIBUTLER_CLIENT_TOKENS="$AIBUTLER_CLIENT_TOKENS" \
  --from-literal=AIBUTLER_OMLX_API_KEY="$AIBUTLER_OMLX_API_KEY" \
  --from-literal=KMAAS_INTERNAL_TOKEN="$KMAAS_INTERNAL_TOKEN" \
  --from-literal=DEEPSEEK_API_KEY="${DEEPSEEK_API_KEY:-}" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace aibutler-models --dry-run=client -o yaml | kubectl apply -f -
kubectl -n aibutler-models create secret generic model-host-credentials \
  --from-literal=HOST_MODEL_API_KEY="$AIBUTLER_OMLX_API_KEY" \
  --dry-run=client -o yaml | kubectl apply -f -
