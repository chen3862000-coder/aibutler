#!/bin/sh
set -eu

# Start the Apple Silicon LLM runtime that the KServe host proxy calls.
#
#   AIBUTLER_HOST_RUNTIME=vllm-metal  (default) uses ~/.venv-vllm-metal
#   AIBUTLER_HOST_RUNTIME=omlx        uses the `omlx` CLI
#
# Model is read from AIBUTLER_LLM_MODEL_DIR (default: the downloaded Qwen 2.5
# 0.5B MLX checkpoint). Canonical weights live under /Volumes/ORICO/Models, but
# vLLM scans `*.safetensors` and trips over macOS AppleDouble `._*` files that
# exFAT regenerates, so it serves a clean APFS copy.

MODEL_SRC="${AIBUTLER_LLM_MODEL_DIR:-/Volumes/ORICO/Models/omlx/qwen2.5-0.5b-instruct-4bit}"
MODEL_CLEAN="${AIBUTLER_LLM_CLEAN_DIR:-$HOME/Models/qwen2.5-0.5b-instruct-4bit}"
RUNTIME="${AIBUTLER_HOST_RUNTIME:-vllm-metal}"
HOST="${AIBUTLER_HOST_BIND:-127.0.0.1}"
PORT="${AIBUTLER_HOST_PORT:-8000}"
SERVED_NAME="${AIBUTLER_HOST_MODEL_NAME:-qwen2.5-0.5b-instruct-4bit}"
MAX_LEN="${AIBUTLER_HOST_MAX_MODEL_LEN:-4096}"
# Qwen2.5 emits Hermes-style <tool_call> JSON, so `hermes` is the compatible
# vLLM parser. Set the parser explicitly when enabling tool use for another
# model family.
ENABLE_AUTO_TOOL_CHOICE="${AIBUTLER_HOST_ENABLE_AUTO_TOOL_CHOICE:-0}"
TOOL_PARSER="${AIBUTLER_HOST_TOOL_CALL_PARSER:-hermes}"

if [ -z "${AIBUTLER_OMLX_API_KEY:-}" ]; then
  printf '%s\n' "AIBUTLER_OMLX_API_KEY must be set (it is the host runtime API key)." >&2
  exit 1
fi

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  printf '%s\n' "Port $PORT is already in use; stop the existing runtime first." >&2
  exit 1
fi

case "$RUNTIME" in
  vllm-metal)
    if [ ! -x "$HOME/.venv-vllm-metal/bin/vllm" ]; then
      printf '%s\n' "vllm-metal is not installed at ~/.venv-vllm-metal; run the official installer first." >&2
      exit 1
    fi
    mkdir -p "$MODEL_CLEAN"
    rsync -a --exclude '._*' --exclude '.cache' "$MODEL_SRC/" "$MODEL_CLEAN/"
    set -- serve "$MODEL_CLEAN" \
      --served-model-name "$SERVED_NAME" \
      --host "$HOST" --port "$PORT" \
      --api-key "$AIBUTLER_OMLX_API_KEY" \
      --max-model-len "$MAX_LEN"
    if [ "$ENABLE_AUTO_TOOL_CHOICE" = "1" ]; then
      if [ -z "$TOOL_PARSER" ]; then
        printf '%s\n' "AIBUTLER_HOST_TOOL_CALL_PARSER must be set when tool use is enabled." >&2
        exit 1
      fi
      set -- "$@" --enable-auto-tool-choice --tool-call-parser "$TOOL_PARSER"
    fi
    exec "$HOME/.venv-vllm-metal/bin/vllm" "$@"
    ;;
  omlx)
    exec omlx serve --model-dir "$(dirname "$MODEL_SRC")" \
      --host "$HOST" --port "$PORT" --api-key "$AIBUTLER_OMLX_API_KEY"
    ;;
  *)
    printf '%s\n' "Unsupported AIBUTLER_HOST_RUNTIME=$RUNTIME (use vllm-metal or omlx)" >&2
    exit 1
    ;;
esac
