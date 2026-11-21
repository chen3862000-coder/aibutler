#!/bin/sh
set -eu

if [ "${AIBUTLER_DB_BACKUP_CONFIRMED:-false}" != "true" ]; then
  printf '%s\n' "Back up PostgreSQL first, then set AIBUTLER_DB_BACKUP_CONFIRMED=true." >&2
  exit 1
fi

job_name=$(kubectl create -f deploy/local/examples/litellm-migration-job.yaml \
  -o jsonpath='{.metadata.name}')
printf 'Waiting for LiteLLM schema migration Job %s...\n' "$job_name"

if ! kubectl -n aibutler-system wait --for=condition=complete "job/$job_name" --timeout=30m; then
  kubectl -n aibutler-system logs "job/$job_name" || true
  kubectl -n aibutler-system describe "job/$job_name" || true
  exit 1
fi

kubectl -n aibutler-system logs "job/$job_name"
printf '%s\n' "LiteLLM migration completed. It is safe to continue the deployment."
