#!/bin/sh
set -eu

credentials_file="${AIBUTLER_LOCAL_ENV_FILE:-deploy/local/.env}"
if [ -e "$credentials_file" ] && [ "${AIBUTLER_REGENERATE_LOCAL_CREDENTIALS:-false}" != "true" ]; then
  printf '%s\n' "Refusing to overwrite $credentials_file; set AIBUTLER_REGENERATE_LOCAL_CREDENTIALS=true to rotate local credentials." >&2
  exit 1
fi

umask 077
gateway_key="$(openssl rand -hex 32)"
master_key="sk-$(openssl rand -hex 32)"
postgres_password="$(openssl rand -hex 24)"
admin_token="$(openssl rand -hex 32)"
client_token="$(openssl rand -hex 32)"
omlx_api_key="$(openssl rand -hex 32)"
internal_token="$(openssl rand -hex 32)"
client_tokens="{\"${client_token}\":{\"tenant_id\":\"marketing\",\"principal_id\":\"local-dev\",\"allowed_models\":[\"chat-local\",\"chat-kserve-demo\",\"embedding-default\",\"embedding-minilm\",\"vision-standard\",\"mobilenet-classifier\"]}}"

mkdir -p "$(dirname "$credentials_file")"
{
  printf "AIBUTLER_GATEWAY_API_KEY='%s'\n" "$gateway_key"
  printf "LITELLM_MASTER_KEY='%s'\n" "$master_key"
  printf "POSTGRES_PASSWORD='%s'\n" "$postgres_password"
  printf "DATABASE_URL='postgresql://litellm:%s@postgres:5432/litellm'\n" "$postgres_password"
  printf "KMAAS_ADMIN_TOKEN='%s'\n" "$admin_token"
  printf "AIBUTLER_CLIENT_TOKENS='%s'\n" "$client_tokens"
  printf "AIBUTLER_CLIENT_TOKEN='%s'\n" "$client_token"
  printf "AIBUTLER_OMLX_API_KEY='%s'\n" "$omlx_api_key"
  printf "KMAAS_INTERNAL_TOKEN='%s'\n" "$internal_token"
  printf "DEEPSEEK_API_KEY='%s'\n" "${DEEPSEEK_API_KEY:-}"
} > "$credentials_file"
chmod 600 "$credentials_file"

set -a
. "$credentials_file"
set +a
scripts/create-local-secrets.sh

printf '%s\n' "Created local credentials in $credentials_file (mode 600). Keep this file private."
printf '%s\n' "Default tenant: marketing. Use AIBUTLER_CLIENT_TOKEN for local inference requests."
