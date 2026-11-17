# Model Onboarding Reference

This reference covers adding a new model backend, publishing it in the platform catalog, and granting it to one tenant.

Examples:

```sh
TENANT=marketing
LLM=chat-qwen-local
LLM_ISVC=llm-qwen-local
EMB=embedding-bge-small
EMB_ISVC=embedding-bge-small
```

Names must match `^[a-z][a-z0-9-]*$`. The logical name is what clients send as `model`.

## 1. Contract and planning

Before changing the cluster, confirm:

- Logical model name for the tenant.
- Backend namespace and `InferenceService` name.
- Backend protocol and model ID (`providerModel`).
- Whether the backend is shared in `aibutler-models` or tenant-owned in `tenant-<tenant>`.
- Embedding dimensions and normalization behavior.
- Whether the tenant uses a static local token or OIDC.
- Whether the tenant has a `ModelAccessPolicy`.

Grant invariant:

```text
Tenant grant.name            == MaaSGateway model.name
Tenant grant.modelServiceRef == MaaSGateway model.serviceRef
MaaSGateway model.serviceRef == "<namespace>/<InferenceService name>"
```

## 2. Add a local LLM backend

### 2.1 Start the host runtime

Each local LLM needs its own host runtime process and port. Reuse `AIBUTLER_OMLX_API_KEY` for the existing host secret, or create a separate Secret and update the proxy reference.

```sh
set -a; . deploy/local/.env; set +a

AIBUTLER_HOST_PORT=8001 \
AIBUTLER_HOST_MODEL_NAME=qwen2.5-1.5b-instruct-4bit \
AIBUTLER_LLM_MODEL_DIR=/Volumes/ORICO/Models/<new-model-path> \
AIBUTLER_LLM_CLEAN_DIR="$HOME/Models/qwen2.5-1.5b-instruct-4bit" \
scripts/start-host-runtime.sh
```

Check the runtime from the Mac:

```sh
curl -fsS -H "Authorization: Bearer $AIBUTLER_OMLX_API_KEY" \
  http://127.0.0.1:8001/v1/models
```

Do not mount `/Volumes/ORICO/Models` into a Pod. The runtime stays on the Mac.

### 2.2 Create the KServe host proxy

Copy `deploy/kserve/host-proxy.yaml` and change the name and upstream URL:

```yaml
apiVersion: serving.kserve.io/v1beta1
kind: InferenceService
metadata:
  name: llm-qwen-local
  namespace: aibutler-models
  annotations:
    serving.kserve.io/deploymentMode: Standard
spec:
  predictor:
    serviceAccountName: model-host-proxy
    minReplicas: 1
    maxReplicas: 1
    containers:
      - name: kserve-container
        image: aibutler/kmaas:dev
        imagePullPolicy: IfNotPresent
        command: ["uvicorn", "model_services.host_proxy:app", "--host", "0.0.0.0", "--port", "8080"]
        ports:
          - containerPort: 8080
            protocol: TCP
        env:
          - name: HOST_MODEL_URL
            value: http://host.docker.internal:8001
          - name: HOST_MODEL_API_KEY
            valueFrom:
              secretKeyRef:
                name: model-host-credentials
                key: HOST_MODEL_API_KEY
          - name: MAX_CONCURRENCY
            value: "2"
        readinessProbe:
          httpGet: { path: /readyz, port: 8080 }
          initialDelaySeconds: 3
          periodSeconds: 5
          failureThreshold: 2
```

Use `host.docker.internal:<port>` inside the Pod; `127.0.0.1` would point at the proxy container itself. The proxy's readiness checks the upstream `/v1/models` endpoint.

```sh
kubectl apply -f <path-to-llm-isvc.yaml>
kubectl -n aibutler-models rollout status deploy/llm-qwen-local-predictor --timeout=180s
kubectl -n aibutler-models get inferenceservice llm-qwen-local
```

### 2.3 Tenant-owned LLM option

If the model must live in the tenant namespace, create a `ModelService` instead of editing shared KServe manifests. The operator creates and owns the `InferenceService`.

The tenant API requires the logical model name to be granted before creating the model service. Publish the catalog entry and grant first; the route is omitted until the backend is Ready.

```yaml
apiVersion: kmaas.aibutler.dev/v1alpha1
kind: ModelService
metadata:
  name: chat-qwen-local
  namespace: tenant-marketing
spec:
  modelName: chat-qwen-local
  version: "1"
  runtime: openai-compatible
  protocol: openai-v1
  image: aibutler/kmaas:dev
  port: 8080
  command: ["uvicorn", "model_services.host_proxy:app", "--host", "0.0.0.0", "--port", "8080"]
  env:
    - name: HOST_MODEL_URL
      value: http://host.docker.internal:8001
    - name: MAX_CONCURRENCY
      value: "2"
  resources:
    requests: { cpu: 100m, memory: 128Mi }
    limits: { cpu: 500m, memory: 384Mi }
  replicas: 1
  maxReplicas: 1
  enabled: true
```

Caveats:

- `ModelService` does not support arbitrary volumes; bake runtime dependencies into the image or use a standalone KServe `InferenceService`.
- The tenant namespace egress policy currently allows same-namespace traffic, DNS, and Envoy. A host proxy in a tenant namespace needs an explicit egress rule for `host.docker.internal:<port>`; shared `aibutler-models` is the simpler path.
- A tenant-owned model uses `serviceRef: tenant-marketing/chat-qwen-local` in the catalog.

## 3. Add an embedding backend

Build and push an image that implements:

- `POST /v1/embeddings`
- `GET /v1/models`
- `GET /readyz`

The existing implementation in `src/model_services/embedding.py` uses `EMBEDDING_MODEL_PATH`, `EMBEDDING_TOKENIZER_PATH`, and `EMBEDDING_MODEL_ID`. The `Dockerfile.embedding` build is described in `docs/LOCAL_SETUP.md`.

Example shared `InferenceService`:

```yaml
apiVersion: serving.kserve.io/v1beta1
kind: InferenceService
metadata:
  name: embedding-bge-small
  namespace: aibutler-models
  annotations:
    serving.kserve.io/deploymentMode: Standard
spec:
  predictor:
    minReplicas: 1
    maxReplicas: 1
    containers:
      - name: kserve-container
        image: registry.example/aibutler/embedding-bge-small:1.0
        imagePullPolicy: IfNotPresent
        ports:
          - containerPort: 8080
            protocol: TCP
        env:
          - name: EMBEDDING_MODEL_ID
            value: BAAI/bge-small-en-v1.5
          - name: EMBEDDING_MODEL_PATH
            value: /models/model.onnx
          - name: EMBEDDING_TOKENIZER_PATH
            value: /models/tokenizer.json
        readinessProbe:
          httpGet: { path: /readyz, port: 8080 }
          initialDelaySeconds: 10
          periodSeconds: 10
        resources:
          requests: { cpu: 200m, memory: 512Mi }
          limits: { cpu: "1", memory: 1536Mi }
```

If reusing `aibutler/minilm-embedding:dev`, keep the provider model `sentence-transformers/all-MiniLM-L6-v2` and document 384 normalized dimensions. Do not claim BGE dimensions or semantics for the MiniLM artifact.

```sh
kubectl apply -f <path-to-embedding-isvc.yaml>
kubectl -n aibutler-models rollout status deploy/embedding-bge-small-predictor --timeout=180s
kubectl -n aibutler-models get inferenceservice embedding-bge-small
```

The backend must also be reachable from LiteLLM in `aibutler-system`. The existing `model-services-ingress` policy allows ingress only from Envoy and LiteLLM Pods in `aibutler-system`.

## 4. Publish in the MaaSGateway catalog

Update the source manifest `deploy/local/examples/maasgateway.yaml` and apply it. Do not rely only on a live `kubectl edit`, because `kubectl apply -k deploy` will overwrite it.

Add entries under `spec.models`:

```yaml
    - name: chat-qwen-local
      kind: llm
      protocol: openai-v1
      enabled: true
      serviceRef: aibutler-models/llm-qwen-local
      providerModel: qwen2.5-1.5b-instruct-4bit
      streaming: true
      maxInputBytes: 8388608

    - name: embedding-bge-small
      kind: embedding
      protocol: openai-v1
      enabled: true
      serviceRef: aibutler-models/embedding-bge-small
      providerModel: BAAI/bge-small-en-v1.5
```

Rules:

- `serviceRef` points to the `InferenceService`, not the generated `-predictor` Service.
- `providerModel` is sent upstream through LiteLLM. For the host LLM it must match vLLM `--served-model-name`.
- LLM entries use `streaming: true`; embeddings do not.
- `maxInputBytes` is optional; the CRD default is 1 MiB.
- Duplicate logical names are rejected by the config compiler.
- A model whose ISVC is missing or not Ready is omitted from the generated route even if it is in the catalog.

Apply:

```sh
kubectl apply -f deploy/local/examples/maasgateway.yaml
```

Add the same capability metadata to `contracts/model-catalog.yaml`. For embeddings include `embedding: { dimensions: <N>, normalized: true|false }`.

## 5. Grant the models to the tenant

Update the source Tenant manifest, then apply. For the default local setup this is `deploy/local/examples/marketing-tenant.yaml`.

```yaml
apiVersion: kmaas.aibutler.dev/v1alpha1
kind: Tenant
metadata:
  name: marketing
spec:
  modelGrants:
    - name: chat-qwen-local
      modelServiceRef: aibutler-models/llm-qwen-local
      enabled: true
    - name: embedding-bge-small
      modelServiceRef: aibutler-models/embedding-bge-small
      enabled: true
```

`spec.allowedModels` is a legacy fallback used only when there are no grants for the model-service API. The runtime gateway uses `modelGrants`.

Apply:

```sh
kubectl apply -f deploy/local/examples/marketing-tenant.yaml
```

If the tenant has a `ModelAccessPolicy`, add the new names to `spec.modelNames`. The policy narrows grants; otherwise valid calls receive 403.

```sh
kubectl -n tenant-marketing get modelaccesspolicy -o yaml
```

## 6. Credentials for the new logical names

OIDC tokens derive access from the tenant grant. No static allowlist update is required.

The local static `AIBUTLER_CLIENT_TOKEN` also carries `allowed_models` inside `AIBUTLER_CLIENT_TOKENS`. For static-token tests:

1. Add both new logical names to the JSON `allowed_models` list in `AIBUTLER_CLIENT_TOKENS`.
2. Recreate the Secret and restart gateway-auth:

```sh
set -a; . deploy/local/.env; set +a
scripts/create-local-secrets.sh
kubectl -n aibutler-system rollout restart deploy/gateway-auth
```

Without this step, OIDC calls may work while the static token receives 403.

## 7. Verify publication and rollout

```sh
kubectl get maasgateway shared -n aibutler-system \
  -o jsonpath='ready={.status.ready} reason={.status.reason} revision={.status.activeRevision}{"\n"}'

kubectl get deploy envoy litellm -n aibutler-system \
  -o jsonpath='{range .items[*]}{.metadata.name}{" rev="}{.spec.template.metadata.annotations.aibutler\.dev/config-revision}{" available="}{.status.availableReplicas}{"\n"}{end}'

kubectl get tenant marketing \
  -o jsonpath='{range .spec.modelGrants[*]}{.name}={.modelServiceRef}{" enabled="}{.enabled}{"\n"}{end}'

kubectl get inferenceservice -n aibutler-models
```

Expected: gateway Ready; active revision matches both Deployments; grants match the catalog; both ISVCs are Ready.

If the gateway reports `ValidationFailed` or stays not ready:

```sh
kubectl -n aibutler-system describe maasgateway shared
kubectl -n aibutler-system logs deploy/kmaas-operator --tail=200 | grep -iE 'publish|error|failed'
```

Do not edit generated `envoy-config-<revision>` or `litellm-config-<revision>` ConfigMaps.

## 8. Test inference

Create an OIDC token:

```sh
TOKEN=$(curl -s -X POST http://127.0.0.1:8081/dev/oidc/token \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"subject":"owner-1","tenant_id":"marketing","roles":["tenant-owner"]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
```

Discovery:

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8080/v1/models | python3 -m json.tool
```

Chat:

```sh
curl -sS -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  http://127.0.0.1:8080/v1/chat/completions \
  -d '{"model":"chat-qwen-local","messages":[{"role":"user","content":"ping"}],"max_tokens":16}'
```

Embeddings:

```sh
curl -sS -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  http://127.0.0.1:8080/v1/embeddings \
  -d '{"model":"embedding-bge-small","input":["alpha","beta"]}'
```

Check the embedding vector length and normalization values. Discovery is not backend readiness; always make a real call.

Denied-call checks:

```sh
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer nope" \
  http://127.0.0.1:8080/v1/models
```

Also verify an ungranted model and a different tenant receive 403, not 200.

## 9. Pricing and metering

Add a versioned price for each new logical model:

```sh
curl -s -X POST http://127.0.0.1:8081/v1/pricing \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"logicalModel":"chat-qwen-local","inputPerMillion":0,"outputPerMillion":0,"rateVersion":"local-2026-11"}'

curl -s -X POST http://127.0.0.1:8081/v1/pricing \
  -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"logicalModel":"embedding-bge-small","inputPerMillion":0,"outputPerMillion":0,"rateVersion":"local-2026-11"}'
```

Verify:

```sh
curl -s -H "Authorization: Bearer $KMAAS_ADMIN_TOKEN" \
  http://127.0.0.1:8081/v1/tenants/marketing/usage
```

Price changes do not rewrite historical usage events.

## 10. Rollback

Remove access before removing the backend:

1. Remove both grants from the Tenant and apply.
2. Remove both model entries from `MaaSGateway` and apply.
3. If a `ModelAccessPolicy` references the names, update it.
4. Delete tenant-owned `ModelService` resources and let the operator remove the ISVC.
5. Delete shared `InferenceService` resources.
6. Stop the extra host runtime.

```sh
kubectl -n aibutler-models delete inferenceservice llm-qwen-local embedding-bge-small
lsof -nP -iTCP:8001 -sTCP:LISTEN
```

`MaaSGateway` deletion restores the bootstrap gateway configuration and deletes generated revision ConfigMaps through its finalizer. Tenant and ModelService finalizers clean up their owned resources.

## 11. Completion checklist

- [ ] Backend ISVC Ready and real direct checks pass.
- [ ] Catalog entry has unique logical name and exact `serviceRef`.
- [ ] `providerModel` matches the backend model ID.
- [ ] Tenant grant matches catalog name and serviceRef.
- [ ] Any `ModelAccessPolicy` includes the new names.
- [ ] Static token `allowed_models` updated, or OIDC used.
- [ ] Gateway Ready and both Deployments on the active revision.
- [ ] Discovery lists the model.
- [ ] Real chat and embedding calls return 200.
- [ ] Denied cross-tenant/ungranted calls return 403.
- [ ] Pricing row exists for each logical model.
- [ ] Capability contract updated.
