#!/bin/sh
set -eu

namespace="${AIBUTLER_SYSTEM_NAMESPACE:-aibutler-system}"

kubectl rollout status deployment/envoy -n "$namespace" --timeout=120s
kubectl rollout status deployment/gateway-auth -n "$namespace" --timeout=120s
kubectl rollout status deployment/kmaas-api -n "$namespace" --timeout=120s
kubectl rollout status deployment/kmaas-operator -n "$namespace" --timeout=120s
kubectl rollout status deployment/litellm -n "$namespace" --timeout=240s
kubectl rollout status statefulset/postgres -n "$namespace" --timeout=120s
kubectl rollout status deployment/llm-host-proxy-predictor -n aibutler-models --timeout=180s
kubectl rollout status deployment/embedding-minilm-predictor -n aibutler-models --timeout=180s

kubectl exec -i -n "$namespace" deployment/gateway-auth -- python - <<'PY'
import json
import os
import urllib.error
import urllib.request

credentials = json.loads(os.environ["AIBUTLER_CLIENT_TOKENS"])
token, _ = next(iter(credentials.items()))
base = "http://envoy:8080"


def call(path, payload=None, bearer=token, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        headers={"authorization": f"Bearer {bearer}", "content-type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


status, discovery = call("/v1/models", method="GET")
assert status == 200, (status, discovery)
ids = {item["id"] for item in discovery["data"]}
assert {"chat-local", "embedding-minilm"} <= ids, ids

status, chat = call(
    "/v1/chat/completions",
    {
        "model": "chat-local",
        "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
        "max_tokens": 8,
        "temperature": 0,
    },
)
assert status == 200, (status, chat)
assert chat["usage"]["total_tokens"] > 0

status, embeddings = call(
    "/v1/embeddings",
    {
        "model": "embedding-minilm",
        "input": ["A man is playing a guitar.", "A person plays the guitar.", "Stocks fell."],
    },
)
assert status == 200, (status, embeddings)
vectors = [item["embedding"] for item in embeddings["data"]]
assert len(vectors[0]) == 384
dot = lambda a, b: sum(x * y for x, y in zip(a, b))
assert dot(vectors[0], vectors[1]) > dot(vectors[0], vectors[2]) + 0.2
assert embeddings["usage"]["prompt_tokens"] > 0

status, _ = call("/v1/admin/keys", {"model": "chat-local"})
assert status == 403, status

status, _ = call("/v1/chat/completions", {"model": "not-enabled", "messages": []})
assert status == 403, status

status, _ = call("/v1/chat/completions", {"model": "chat-local", "messages": []}, "invalid")
assert status == 403, status

print("PASS: discovery, real Qwen chat, real MiniLM embeddings, endpoint/model/key denials")
PY

kubectl get tenant marketing >/dev/null
kubectl get resourcequota tenant-budget -n tenant-marketing >/dev/null
kubectl get networkpolicy tenant-ingress-baseline tenant-egress-baseline -n tenant-marketing >/dev/null
printf '%s\n' "PASS: tenant CR and baseline namespace controls"
