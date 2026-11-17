# KServe Installation and Samples

KServe installation adds cluster-wide CRDs/controllers. Review and apply this separately from `deploy/local/base`.

The Docker Desktop cluster in the current development environment is Kubernetes 1.36.1. KServe Standard installation guidance for the pinned release states Kubernetes 1.32+; this is not a certification of this exact Docker Desktop combination. Validate dependencies and controller readiness before deploying samples.

## Install KServe Standard

The pinned research version is KServe v0.21.0. Its Standard-mode dependency guidance lists cert-manager v1.17.0. Review the release notes and manifests before applying:

```sh
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/download/v1.17.0/cert-manager.yaml
kubectl wait --for=condition=Available deployment --all -n cert-manager --timeout=180s
kubectl apply --server-side -f https://github.com/kserve/kserve/releases/download/v0.21.0/kserve.yaml
kubectl patch configmap/inferenceservice-config -n kserve --type merge \
  -p '{"data":{"deploy":"{\"defaultDeploymentMode\":\"Standard\"}","ingress":"{\"ingressGateway\":\"knative-serving/knative-ingress-gateway\",\"disableIstioVirtualHost\":true,\"disableIngressCreation\":true}","resource":"{\"cpuLimit\":\"1\",\"memoryLimit\":\"2Gi\",\"cpuRequest\":\"100m\",\"memoryRequest\":\"256Mi\"}"}}'
kubectl wait --for=condition=Available deployment --all -n kserve --timeout=300s
```

The cluster-resource runtime manifest is not needed for the custom-container examples here. RawDeployment still requires a valid `ingressGateway` value in the configuration even when Istio virtual hosts and KServe ingress creation are disabled. The sample gateway reference is retained for configuration validation; these examples are reached through in-cluster predictor Services. Confirm the patch preserves version-specific defaults before using it in an existing KServe installation.

## Deploy samples

Build the local image and ensure it is available to the Docker Desktop Kubernetes node:

```sh
docker build -t aibutler/kmaas:dev .
kubectl apply -k deploy
kubectl apply -f deploy/kserve/mock-llm.yaml
kubectl apply -f deploy/kserve/model-examples.yaml
```

`host-proxy.yaml` defaults to `host.docker.internal:8000` and uses the `model-host-proxy` ServiceAccount in `aibutler-models`. It reads its upstream API key from the `model-host-credentials` Secret, created by `scripts/bootstrap-local.sh`. Verify reachability from a Pod on this cluster first. The host runtime must listen on an address reachable from Docker Desktop, and host firewall policy must allow it. KServe readiness reflects proxy reachability, not host-process lifecycle control. Apply this InferenceService only after the host runtime is running.

For OMLX, serve only a model whose weights are already present, for example `omlx serve <local-model-id> --host 0.0.0.0 --port 8000 --api-key "$AIBUTLER_OMLX_API_KEY"`. Validate the API locally and Pod-to-host reachability before applying `host-proxy.yaml`; it can otherwise trigger unnecessary image downloads or leave an unready predictor.

The mock model returns a deterministic response for API routing tests; it is not an LLM. No model weights are downloaded by these manifests.

For an InferenceService named `mock-llm` in namespace `aibutler-models`, the predictor Service is expected to be `mock-llm-predictor.aibutler-models.svc.cluster.local:80`. Confirm the generated Service in the installed KServe version before wiring it into LiteLLM.
