from __future__ import annotations

import copy
import hashlib
import logging
import os
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import kopf
import yaml
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from prometheus_client import Counter, start_http_server

logger = logging.getLogger("kmaas.operator")

RECONCILE_TOTAL = Counter(
    "aibutler_reconcile_total", "Operator reconciliations", ["kind", "result"]
)
GATEWAY_PUBLISH = Counter(
    "aibutler_gateway_publish_total", "MaaSGateway publication attempts", ["result"]
)

MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
GATEWAY_LABEL = "aibutler.dev/gateway"
CONFIG_REVISION_ANNOTATION = "aibutler.dev/config-revision"
BOOTSTRAP_GATEWAY_CONFIGS = {
    "envoy": ("envoy-config", "/etc/envoy", "envoy.yaml"),
    "litellm": ("litellm-config", "/etc/litellm", "config.yaml"),
}


def load_kube_config() -> None:
    if os.getenv("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
    else:
        config.load_kube_config()


def namespace_for_tenant(name: str) -> str:
    """Return the deterministic namespace that hosts a tenant's workloads."""
    return f"tenant-{name}"


def is_terminating(resource: dict[str, Any]) -> bool:
    return bool(resource.get("metadata", {}).get("deletionTimestamp"))


def update_conditions(
    existing: list[dict[str, Any]] | None,
    updates: list[tuple[str, str, str, str, Any]],
) -> list[dict[str, Any]]:
    """Return Kubernetes-style conditions, preserving transition times and peers.

    Each update is (type, status, reason, message, observed_generation). A
    lastTransitionTime changes only when the condition's status changes.
    """
    conditions = copy.deepcopy(existing or [])
    for condition_type, status, reason, message, generation in updates:
        previous = next((item for item in conditions if item.get("type") == condition_type), {})
        transition_time = previous.get("lastTransitionTime")
        if not transition_time or previous.get("status") != status:
            transition_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        condition = {
            **previous,
            "type": condition_type,
            "status": status,
            "reason": reason[:256],
            "message": message[:32768],
            "lastTransitionTime": transition_time,
        }
        if generation is not None:
            condition["observedGeneration"] = generation
        conditions = [item for item in conditions if item.get("type") != condition_type]
        conditions.append(condition)
    return conditions


def ready_condition(
    ready: bool,
    reason: str,
    message: str,
    generation: Any,
    previous: list[dict[str, Any]] | None = None,
    *,
    condition_type: str = "Ready",
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Build a single Ready-style condition, optionally using Unknown status."""
    return update_conditions(
        previous,
        [(condition_type, status or ("True" if ready else "False"), reason, message, generation)],
    )


def desired_tenant_resources(name: str, spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build the desired baseline Kubernetes objects for a tenant.

    Returns a dict of namespace, ResourceQuota, ingress/egress NetworkPolicies,
    tenant developer Role and RoleBinding. The function is pure so it can be
    unit-tested; `reconcile_tenant` applies the result server-side.
    """
    namespace = namespace_for_tenant(name)
    labels = {"app.kubernetes.io/managed-by": "kmaas", "aibutler.dev/tenant": name}
    raw_resources = spec.get("resources", {})
    resources = {
        "requests_cpu": raw_resources.get("requestsCpu", raw_resources.get("requests_cpu", "2")),
        "requests_memory": raw_resources.get(
            "requestsMemory", raw_resources.get("requests_memory", "4Gi")
        ),
        "limits_cpu": raw_resources.get("limitsCpu", raw_resources.get("limits_cpu", "4")),
        "limits_memory": raw_resources.get(
            "limitsMemory", raw_resources.get("limits_memory", "8Gi")
        ),
        "requests_storage": raw_resources.get(
            "requestsStorage", raw_resources.get("requests_storage", "20Gi")
        ),
    }
    ingress = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "tenant-ingress-baseline", "namespace": namespace},
        "spec": {
            "podSelector": {},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [
                        {"podSelector": {}},
                        {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": "aibutler-system"}
                            }
                        },
                    ]
                }
            ],
        },
    }
    egress = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "tenant-egress-baseline", "namespace": namespace},
        "spec": {
            "podSelector": {},
            "policyTypes": ["Egress"],
            "egress": [
                {"to": [{"podSelector": {}}]},
                {
                    "to": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                            },
                            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                        }
                    ],
                    "ports": [
                        {"protocol": "UDP", "port": 53},
                        {"protocol": "TCP", "port": 53},
                    ],
                },
                {
                    "to": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": "aibutler-system"}
                            },
                            "podSelector": {"matchLabels": {"app": "envoy"}},
                        }
                    ],
                    "ports": [{"protocol": "TCP", "port": 8080}],
                },
            ],
        },
    }
    quota = {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {"name": "tenant-budget", "namespace": namespace},
        "spec": {
            "hard": {
                "requests.cpu": resources.get("requests_cpu", "2"),
                "requests.memory": resources.get("requests_memory", "4Gi"),
                "limits.cpu": resources.get("limits_cpu", "4"),
                "limits.memory": resources.get("limits_memory", "8Gi"),
                "requests.storage": resources.get("requests_storage", "20Gi"),
                "pods": str(spec.get("maxPods", spec.get("max_pods", 20))),
                "services": str(spec.get("maxServices", spec.get("max_services", 20))),
                "persistentvolumeclaims": str(spec.get("maxPvcs", spec.get("max_pvcs", 10))),
                "requests.nvidia.com/gpu": str(spec.get("maxGpu", 0)),
            }
        },
    }
    role = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": "tenant-model-developer", "namespace": namespace},
        "rules": [
            {
                "apiGroups": ["serving.kserve.io"],
                "resources": ["inferenceservices"],
                "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
            },
            {
                "apiGroups": [""],
                "resources": ["pods", "services", "persistentvolumeclaims"],
                "verbs": ["get", "list", "watch"],
            },
        ],
    }
    developer_members = [
        {"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": member["principalId"]}
        for member in spec.get("members", [])
        if member.get("role") == "model-developer"
    ]
    role_binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "tenant-model-developers", "namespace": namespace},
        "subjects": developer_members,
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "tenant-model-developer",
        },
    }
    return {
        "namespace": {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": namespace, "labels": labels},
        },
        "quota": quota,
        "ingress_policy": ingress,
        "egress_policy": egress,
        "model_developer_role": role,
        "model_developer_binding": role_binding,
    }


def _apply_namespaced(core: client.CoreV1Api, namespace: str) -> None:
    try:
        core.read_namespace(namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=namespace)))


def _apply_quota(core: client.CoreV1Api, body: dict[str, Any]) -> None:
    namespace = body["metadata"]["namespace"]
    name = body["metadata"]["name"]
    try:
        existing = core.read_namespaced_resource_quota(name, namespace)
        body["metadata"]["resourceVersion"] = existing.metadata.resource_version
        core.replace_namespaced_resource_quota(name, namespace, body)
    except ApiException as exc:
        if exc.status != 404:
            raise
        core.create_namespaced_resource_quota(namespace, body)


def _apply_network_policy(networking: client.NetworkingV1Api, body: dict[str, Any]) -> None:
    namespace = body["metadata"]["namespace"]
    name = body["metadata"]["name"]
    try:
        existing = networking.read_namespaced_network_policy(name, namespace)
        body["metadata"]["resourceVersion"] = existing.metadata.resource_version
        networking.replace_namespaced_network_policy(name, namespace, body)
    except ApiException as exc:
        if exc.status != 404:
            raise
        networking.create_namespaced_network_policy(namespace, body)


def _apply_role(rbac: client.RbacAuthorizationV1Api, body: dict[str, Any]) -> None:
    namespace = body["metadata"]["namespace"]
    name = body["metadata"]["name"]
    try:
        existing = rbac.read_namespaced_role(name, namespace)
        body["metadata"]["resourceVersion"] = existing.metadata.resource_version
        rbac.replace_namespaced_role(name, namespace, body)
    except ApiException as exc:
        if exc.status != 404:
            raise
        rbac.create_namespaced_role(namespace, body)


def _apply_role_binding(rbac: client.RbacAuthorizationV1Api, body: dict[str, Any]) -> None:
    namespace = body["metadata"]["namespace"]
    name = body["metadata"]["name"]
    try:
        existing = rbac.read_namespaced_role_binding(name, namespace)
        body["metadata"]["resourceVersion"] = existing.metadata.resource_version
        rbac.replace_namespaced_role_binding(name, namespace, body)
    except ApiException as exc:
        if exc.status != 404:
            raise
        rbac.create_namespaced_role_binding(namespace, body)


def _delete_role_binding(rbac: client.RbacAuthorizationV1Api, namespace: str, name: str) -> None:
    try:
        rbac.delete_namespaced_role_binding(name, namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise


def _delete_role(rbac: client.RbacAuthorizationV1Api, namespace: str, name: str) -> None:
    try:
        rbac.delete_namespaced_role(name, namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise


def _disable_tenant(
    namespace: str,
    networking: client.NetworkingV1Api,
    rbac: client.RbacAuthorizationV1Api,
) -> None:
    for direction in ("ingress", "egress"):
        policy_type = direction.capitalize()
        body = {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": f"tenant-{direction}-baseline", "namespace": namespace},
            "spec": {"podSelector": {}, "policyTypes": [policy_type], direction: []},
        }
        _apply_network_policy(networking, body)

    _delete_role_binding(rbac, namespace, "tenant-model-developers")
    _delete_role(rbac, namespace, "tenant-model-developer")


def reconcile_tenant(
    name: str,
    spec: dict[str, Any],
    core: client.CoreV1Api,
    networking: client.NetworkingV1Api,
    rbac: client.RbacAuthorizationV1Api,
) -> str:
    """Idempotently converge a tenant namespace and its baseline controls.

    Creates the namespace if missing, applies quota/network/RBAC, and removes
    developer grants when a tenant has no members. Raises ApiException for
    non-404 errors so Kopf can retry with backoff.
    """
    namespace = namespace_for_tenant(name)
    desired = desired_tenant_resources(name, spec)
    _apply_namespaced(core, namespace)
    core.patch_namespace(
        namespace,
        {"metadata": {"labels": desired["namespace"]["metadata"]["labels"]}},
    )
    _apply_quota(core, desired["quota"])
    _apply_network_policy(networking, desired["ingress_policy"])
    _apply_network_policy(networking, desired["egress_policy"])
    if spec.get("members"):
        _apply_role(rbac, desired["model_developer_role"])
        _apply_role_binding(rbac, desired["model_developer_binding"])
    else:
        _delete_role_binding(rbac, namespace, "tenant-model-developers")
        _delete_role(rbac, namespace, "tenant-model-developer")
    return namespace


def delete_tenant_namespace(name: str, core: client.CoreV1Api) -> bool:
    """Delete a tenant namespace, treating an already-absent namespace as success.

    Returns True when a deletion was issued and False when it was already gone,
    so delete handlers stay idempotent.
    """
    namespace = namespace_for_tenant(name)
    try:
        core.delete_namespace(namespace)
        return True
    except ApiException as exc:
        if exc.status == 404:
            return False
        raise


def reconcile_model_service(
    name: str,
    namespace: str,
    spec: dict[str, Any],
    custom_api: client.CustomObjectsApi,
) -> str:
    """Compile a ModelService CR into a KServe InferenceService.

    Creates or replaces the InferenceService with a stable container spec,
    including command/args/env/resources when provided. Returns 'created',
    'updated', or 'disabled'. This is the only place the operator writes KServe
    workloads.
    """
    if not spec.get("enabled", True):
        try:
            custom_api.delete_namespaced_custom_object(
                "serving.kserve.io", "v1beta1", namespace, "inferenceservices", name
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
        return "disabled"

    service_spec: dict[str, Any] = {
        "apiVersion": "serving.kserve.io/v1beta1",
        "kind": "InferenceService",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"aibutler.dev/model-service": name},
        },
        "spec": {
            "predictor": {
                "minReplicas": spec.get("replicas", 1),
                "maxReplicas": spec.get("maxReplicas", 1),
                "containers": [
                    {
                        "name": "kserve-container",
                        "image": spec["image"],
                        "imagePullPolicy": "IfNotPresent",
                        "ports": [{"containerPort": spec["port"], "protocol": "TCP"}],
                    }
                ],
            }
        },
    }
    container = service_spec["spec"]["predictor"]["containers"][0]
    for field in ("command", "args", "env", "resources"):
        if field in spec:
            container[field] = spec[field]
    # Scheduling controls live on the predictor, not the container, so a tenant
    # ModelService can be pinned to a dedicated (tainted) GPU node pool.
    if spec.get("nodeSelector"):
        service_spec["spec"]["predictor"]["nodeSelector"] = spec["nodeSelector"]
    if spec.get("tolerations"):
        service_spec["spec"]["predictor"]["tolerations"] = spec["tolerations"]

    try:
        existing = custom_api.get_namespaced_custom_object(
            "serving.kserve.io", "v1beta1", namespace, "inferenceservices", name
        )
    except ApiException as exc:
        if exc.status != 404:
            raise
        custom_api.create_namespaced_custom_object(
            "serving.kserve.io", "v1beta1", namespace, "inferenceservices", service_spec
        )
        return "created"

    service_spec["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
    custom_api.replace_namespaced_custom_object(
        "serving.kserve.io", "v1beta1", namespace, "inferenceservices", name, service_spec
    )
    return "updated"


def model_service_readiness(
    name: str, namespace: str, custom_api: client.CustomObjectsApi
) -> dict[str, Any]:
    """Read the referenced InferenceService and derive ModelService readiness.

    Ready follows the KServe `Ready` condition; a missing InferenceService is
    reported as InferenceServiceNotFound rather than an exception.
    """
    try:
        isvc = custom_api.get_namespaced_custom_object(
            "serving.kserve.io", "v1beta1", namespace, "inferenceservices", name
        )
    except ApiException as exc:
        if exc.status == 404:
            return {
                "ready": False,
                "inferenceService": name,
                "reason": "InferenceServiceNotFound",
                "message": "The managed KServe InferenceService is missing.",
                "conditionStatus": "False",
            }
        raise
    ready_condition_value = next(
        (
            condition
            for condition in isvc.get("status", {}).get("conditions", [])
            if condition.get("type") == "Ready"
        ),
        None,
    )
    kserve_status = (ready_condition_value or {}).get("status")
    ready = kserve_status == "True"
    reason = "Ready" if ready else (ready_condition_value or {}).get("reason")
    if not reason:
        reason = "Provisioning"
    message = (ready_condition_value or {}).get("message") or (
        "The KServe InferenceService is ready."
        if ready
        else "The KServe InferenceService is not ready yet."
    )
    return {
        "ready": ready,
        "inferenceService": name,
        "reason": reason,
        "message": message,
        "conditionStatus": kserve_status
        if kserve_status in {"True", "False", "Unknown"}
        else "Unknown",
    }


def model_service_status(
    name: str,
    namespace: str,
    spec: dict[str, Any],
    custom_api: client.CustomObjectsApi,
    generation: Any,
    previous_conditions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the ModelService summary and Ready condition from its intent/state."""
    if not spec.get("enabled", True):
        result = {
            "ready": False,
            "inferenceService": name,
            "reason": "Disabled",
            "message": "The ModelService is disabled.",
            "conditionStatus": "False",
        }
    else:
        result = model_service_readiness(name, namespace, custom_api)
    condition_status = result.pop("conditionStatus")
    result["observedGeneration"] = generation
    result["conditions"] = ready_condition(
        bool(result["ready"]),
        str(result["reason"]),
        str(result["message"]),
        generation,
        previous_conditions,
        status=condition_status,
    )
    return result


def reconcile_all_gateways(custom_api: client.CustomObjectsApi) -> list[dict[str, Any]]:
    """Reconcile every MaaSGateway using the current tenant grants.

    Flow: resolve ready serving backends -> validate provider Secrets -> build
    the Envoy/LiteLLM bundle -> publish versioned ConfigMaps -> patch workload
    revisions -> verify both Deployments serve the revision. Failures are
    reported on MaaSGateway status and the previous revision stays active.
    """
    gateway_list = custom_api.list_namespaced_custom_object(
        "kmaas.aibutler.dev", "v1alpha1", "aibutler-system", "maasgateways"
    )
    tenants = custom_api.list_cluster_custom_object(
        "kmaas.aibutler.dev", "v1alpha1", "tenants"
    ).get("items", [])
    results = []
    for gateway in gateway_list.get("items", []):
        if is_terminating(gateway):
            continue
        spec = gateway.get("spec", {})
        namespace = gateway["metadata"].get("namespace", "aibutler-system")
        try:
            resolved_services = resolve_gateway_services(gateway, custom_api)
            validate_provider_secrets(gateway, tenants, client.CoreV1Api(), namespace)
            providers = resolve_gateway_providers(gateway)
            envoy_config, litellm_config, revision = build_gateway_bundle(
                gateway, tenants, resolved_services, providers
            )
            publish_gateway_config(
                namespace,
                yaml.safe_dump(envoy_config, sort_keys=False),
                yaml.safe_dump(litellm_config, sort_keys=False),
                revision,
                client.CoreV1Api(),
                client.AppsV1Api(),
                gateway,
            )
            if not gateway_revision_is_active(client.AppsV1Api(), namespace, revision):
                raise TimeoutError("Gateway Deployments do not report the active revision")
            GATEWAY_PUBLISH.labels(result="success").inc()
            status = {
                "observedGeneration": gateway.get("metadata", {}).get("generation"),
                "activeRevision": revision,
                "lastGoodRevision": revision,
                "ready": True,
                "reason": "Published",
                "modelCount": len(spec.get("models", [])),
                "message": "",
                "conditions": update_conditions(
                    gateway.get("status", {}).get("conditions"),
                    [
                        (
                            "ConfigValid",
                            "True",
                            "Validated",
                            "Gateway configuration and referenced provider credentials are valid.",
                            gateway.get("metadata", {}).get("generation"),
                        ),
                        (
                            "RolloutReady",
                            "True",
                            "Published",
                            "Envoy and LiteLLM use this configuration revision.",
                            gateway.get("metadata", {}).get("generation"),
                        ),
                        (
                            "Ready",
                            "True",
                            "Published",
                            "Envoy and LiteLLM use this configuration revision.",
                            gateway.get("metadata", {}).get("generation"),
                        ),
                    ],
                ),
            }
        except Exception as exc:
            GATEWAY_PUBLISH.labels(result="failure").inc()
            gateway_config_status_error(gateway, exc, custom_api)
            results.append(
                {
                    "name": gateway["metadata"]["name"],
                    "namespace": namespace,
                    "ready": False,
                    "reason": str(exc)[:256],
                }
            )
            continue
        custom_api.patch_namespaced_custom_object_status(
            "kmaas.aibutler.dev",
            "v1alpha1",
            namespace,
            "maasgateways",
            gateway["metadata"]["name"],
            {"status": status},
        )
        tenant_status = {
            "gateway": gateway["metadata"]["name"],
            "activeRevision": revision,
            "ready": True,
            "reason": "GatewayConfigActive",
        }
        for tenant in tenants:
            if is_terminating(tenant):
                continue
            custom_api.patch_cluster_custom_object_status(
                "kmaas.aibutler.dev",
                "v1alpha1",
                "tenants",
                tenant["metadata"]["name"],
                {"status": {"gateway": tenant_status}},
            )
        results.append(
            {
                "name": gateway["metadata"]["name"],
                "namespace": namespace,
                "revision": revision,
                "modelCount": len(spec.get("models", [])),
                "ready": True,
            }
        )
    return results


def resolve_gateway_services(
    gateway: dict[str, Any], custom_api: client.CustomObjectsApi
) -> dict[str, str]:
    """Resolve published catalog entries to reachable in-cluster endpoints.

    Skips disabled models, requires a Ready KServe InferenceService, and builds
    the predictor Service DNS name. Provider-backed models are resolved
    separately and never produce an in-cluster endpoint.
    """
    resolved: dict[str, str] = {}
    core = client.CoreV1Api()
    for model in gateway.get("spec", {}).get("models", []):
        if not model.get("enabled", True):
            continue
        if model.get("providerRef"):
            continue
        namespace, service_name = model["serviceRef"].split("/", 1)
        try:
            isvc = custom_api.get_namespaced_custom_object(
                "serving.kserve.io", "v1beta1", namespace, "inferenceservices", service_name
            )
        except ApiException as exc:
            if exc.status == 404:
                continue
            raise
        if is_terminating(isvc):
            continue
        ready = any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in isvc.get("status", {}).get("conditions", [])
        )
        if not ready:
            continue
        port = 80
        if model.get("protocol") == "http-json-v1":
            try:
                service = core.read_namespaced_service(f"{service_name}-predictor", namespace)
                port = service.spec.ports[0].port
            except ApiException as exc:
                if exc.status != 404:
                    raise
        suffix = "/v1" if model.get("protocol") == "openai-v1" else ""
        resolved[model["name"]] = (
            f"http://{service_name}-predictor.{namespace}.svc.cluster.local:{port}{suffix}"
        )
    return resolved


def resolve_gateway_providers(gateway: dict[str, Any]) -> dict[str, dict[str, Any]]:
    providers = {}
    for provider in gateway.get("spec", {}).get("externalProviders", []):
        api_base = provider["apiBase"]
        if not api_base.startswith("https://"):
            raise ValueError("External provider API bases must use HTTPS")
        providers[provider["name"]] = provider
    return providers


def build_gateway_bundle(
    gateway: dict[str, Any],
    tenants: list[dict[str, Any]],
    resolved_services: dict[str, str],
    providers: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Compile tenant grants into immutable Envoy and LiteLLM configuration.

    Only the intersection of enabled catalog models, matching/ready backends and
    enabled tenant grants is published, so a tenant CR alone cannot expose a
    model. The revision hash covers both configs plus the LiteLLM usage callback,
    so any behavioural change rolls the Deployments.
    """
    envoy_text, litellm_text, _ = build_gateway_configs(
        gateway, tenants, resolved_services, providers
    )
    envoy = yaml.safe_load(envoy_text)
    litellm = yaml.safe_load(litellm_text)
    revision = hashlib.sha256(
        (
            yaml.safe_dump(envoy, sort_keys=True)
            + "\0"
            + yaml.safe_dump(litellm, sort_keys=True)
            + "\0"
            + callback_source()
        ).encode()
    ).hexdigest()[:16]
    return envoy, litellm, revision


def gateway_config_status_error(
    gateway: dict[str, Any], error: Exception, custom_api: client.CustomObjectsApi
) -> None:
    namespace = gateway.get("metadata", {}).get("namespace", "aibutler-system")
    current = custom_api.get_namespaced_custom_object(
        "kmaas.aibutler.dev",
        "v1alpha1",
        namespace,
        "maasgateways",
        gateway["metadata"]["name"],
    )
    last_good = current.get("status", {}).get("lastGoodRevision")
    status = {
        "observedGeneration": gateway.get("metadata", {}).get("generation"),
        "ready": False,
        "reason": ("ValidationFailed" if isinstance(error, ValueError) else "ReconcileFailed"),
        "lastGoodRevision": last_good,
        "message": str(error)[:512],
        "conditions": update_conditions(
            current.get("status", {}).get("conditions"),
            [
                (
                    "ConfigValid",
                    "False"
                    if isinstance(error, ValueError)
                    else "True"
                    if isinstance(error, TimeoutError)
                    else "Unknown",
                    "ValidationFailed"
                    if isinstance(error, ValueError)
                    else "Validated"
                    if isinstance(error, TimeoutError)
                    else "ReconcileFailed",
                    str(error)[:512],
                    gateway.get("metadata", {}).get("generation"),
                ),
                (
                    "RolloutReady",
                    "False" if isinstance(error, TimeoutError) else "Unknown",
                    "RolloutFailed" if isinstance(error, TimeoutError) else "ReconcileFailed",
                    str(error)[:512],
                    gateway.get("metadata", {}).get("generation"),
                ),
                (
                    "Ready",
                    "False",
                    "ValidationFailed" if isinstance(error, ValueError) else "ReconcileFailed",
                    str(error)[:512],
                    gateway.get("metadata", {}).get("generation"),
                ),
            ],
        ),
    }
    custom_api.patch_namespaced_custom_object_status(
        "kmaas.aibutler.dev",
        "v1alpha1",
        namespace,
        "maasgateways",
        gateway["metadata"]["name"],
        {"status": status},
    )


def validate_provider_secrets(
    gateway: dict[str, Any],
    tenants: list[dict[str, Any]],
    core: client.CoreV1Api,
    namespace: str,
) -> None:
    """Ensure Secrets referenced by granted external-provider models exist.

    Only validates keys actually reachable from an enabled tenant grant, so an
    unused provider entry cannot block the shared gateway.
    """
    granted_models = {
        grant["name"]
        for tenant in tenants
        if not is_terminating(tenant) and tenant.get("spec", {}).get("enabled", True)
        for grant in tenant.get("spec", {}).get("modelGrants", [])
        if grant.get("enabled", True)
    }
    refs = []
    for model in gateway.get("spec", {}).get("models", []):
        if (
            model.get("name") in granted_models
            and model.get("enabled", True)
            and model.get("apiKeySecretRef")
        ):
            refs.append(model["apiKeySecretRef"])
    for provider in gateway.get("spec", {}).get("externalProviders", []):
        provider_models = [
            model
            for model in gateway.get("spec", {}).get("models", [])
            if model.get("providerRef") == provider["name"]
        ]
        provider_is_granted = any(
            model["name"] in granted_models and model.get("enabled", True)
            for model in provider_models
        )
        if not provider_is_granted:
            continue
        provider_ref = dict(provider["apiKeySecretRef"])
        provider_ref.setdefault("namespace", namespace)
        refs.append(provider_ref)
    for ref in refs:
        secret_namespace = ref.get("namespace", namespace)
        secret = core.read_namespaced_secret(ref["name"], secret_namespace)
        if ref["key"] not in (secret.data or {}):
            raise ValueError(f"Gateway Secret {ref['name']} is missing key {ref['key']}")


def build_gateway_configs(
    gateway: dict[str, Any],
    tenants: list[dict[str, Any]],
    resolved_services: dict[str, str] | None = None,
    providers: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, str, str]:
    gateway_spec = gateway.get("spec", {})
    models = gateway_spec.get("models", [])
    model_by_name = {model["name"]: model for model in models}
    if len(model_by_name) != len(models):
        raise ValueError("Gateway model names must be unique")
    published_models = {model["name"] for model in models if model.get("enabled", True)}

    resolved_services = resolved_services or {}
    providers = providers or {}
    enabled_models: dict[str, dict[str, Any]] = {}
    for tenant in tenants:
        if is_terminating(tenant):
            continue
        tenant_spec = tenant.get("spec", {})
        if not tenant_spec.get("enabled", True):
            continue
        for grant in tenant_spec.get("modelGrants", []):
            logical_name = grant["name"]
            model = model_by_name.get(logical_name)
            if model is None:
                continue
            if not grant.get("enabled", True) or logical_name not in published_models:
                continue
            if model.get("providerRef"):
                provider = providers.get(model["providerRef"])
                if provider is None:
                    raise ValueError(
                        f"Tenant grant references unknown provider {model['providerRef']}"
                    )
                if not grant.get("externalProviderAllowed", False):
                    continue
                if not provider.get("apiKeySecretRef"):
                    raise ValueError(
                        f"External provider {model['providerRef']} requires a Secret reference"
                    )
                enabled_models[logical_name] = {
                    **model,
                    "resolvedProvider": {
                        **provider,
                        "apiKeySecretRef": provider["apiKeySecretRef"],
                    },
                }
                continue
            if grant.get("modelServiceRef") != model.get("serviceRef"):
                raise ValueError(
                    f"Tenant {tenant['metadata']['name']} model reference does not match catalog"
                )
            if logical_name not in resolved_services:
                continue
            model = {**model, "resolvedEndpoint": resolved_services[logical_name]}
            previous = enabled_models.setdefault(logical_name, model)
            if previous != model:
                raise ValueError(f"Conflicting model definition for {logical_name}")

    litellm_models = []
    envoy_routes = []
    custom_models = []
    for logical_name, model in sorted(enabled_models.items()):
        if model["protocol"] == "http-json-v1":
            custom_models.append(model)
            continue
        provider = model.get("resolvedProvider")
        endpoint = (
            provider["apiBase"].rstrip("/") if provider else model["resolvedEndpoint"].rstrip("/")
        )
        provider_model = model.get("providerModel", logical_name)
        provider_secret = provider.get("apiKeySecretRef") if provider else None
        provider_key = "dummy"
        if provider_secret:
            provider_key = (
                f"os.environ/{secret_env_name(provider_secret['name'], provider_secret['key'])}"
            )
        params: dict[str, Any] = {
            "model": f"openai/{provider_model}",
            "api_base": endpoint,
            "api_key": provider_key,
        }
        litellm_models.append({"model_name": logical_name, "litellm_params": params})
        if model["kind"] not in {"embedding", "llm", "multimodal"}:
            raise ValueError(f"Unsupported LiteLLM model kind: {model['kind']}")
    envoy_routes = build_envoy_routes(enabled_models)

    litellm_config = {
        "model_list": litellm_models,
        "litellm_settings": {
            "drop_params": True,
            "set_verbose": False,
            "callbacks": ["aibutler_usage.handler", "prometheus"],
        },
        "general_settings": {
            "master_key": "os.environ/LITELLM_MASTER_KEY",
            "database_url": "os.environ/DATABASE_URL",
            "disable_spend_logs": False,
        },
    }
    envoy_config = build_envoy_config(envoy_routes, custom_models, resolved_services)
    litellm_text = yaml.safe_dump(litellm_config, sort_keys=False)
    envoy_text = yaml.safe_dump(envoy_config, sort_keys=False)
    revision = hashlib.sha256(
        (litellm_text + "\0" + envoy_text + "\0" + callback_source()).encode()
    ).hexdigest()[:16]
    return envoy_text, litellm_text, revision


def secret_env_name(secret_name: str, secret_key: str) -> str:
    raw = f"{secret_name}_{secret_key}".upper()
    return "AIBUTLER_PROVIDER_" + re.sub(r"[^A-Z0-9_]", "_", raw)


LLM_PATHS = ("/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/rerank")


def build_envoy_routes(enabled_models: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Build ordered Envoy routes for the granted model set.

    Model discovery is routed to the auth adapter (tenant-scoped), `/v1/*` goes
    to LiteLLM, and each custom model gets its own prefix and cluster.
    """
    routes: list[dict[str, Any]] = []
    if any(model["protocol"] == "openai-v1" for model in enabled_models.values()):
        # Model discovery is served by the authorization adapter so it can return
        # only the caller's tenant-granted models instead of the global catalog.
        # Ordered: specific discovery path first, then the LLM prefix. The
        # authorization adapter enforces the HTTP method allowlist.
        routes.append(
            {
                "match": {"path": "/v1/models"},
                "route": {
                    "cluster": "gateway_auth",
                    "prefix_rewrite": "/v1/models",
                    "timeout": "10s",
                },
            }
        )
        routes.append(
            {
                "match": {"prefix": "/v1/"},
                "route": {"cluster": "litellm", "timeout": "120s"},
            }
        )
    for name, model in sorted(enabled_models.items()):
        if model["protocol"] == "http-json-v1":
            custom_path = model.get("customPath", "/v1/predict")
            routes.append(
                {
                    "match": {"prefix": f"/custom/{name}"},
                    "route": {
                        "cluster": f"custom_{name.replace('-', '_')}",
                        "prefix_rewrite": custom_path,
                        "timeout": "30s",
                    },
                    "request_headers_to_add": [
                        {
                            "header": {"key": "x-aibutler-logical-model", "value": name},
                            "append": False,
                        }
                    ],
                }
            )
    return routes


def build_envoy_config(
    llm_routes: list[dict[str, Any]],
    custom_models: list[dict[str, Any]],
    resolved_services: dict[str, str],
) -> dict[str, Any]:
    safe_routes = llm_routes + [{"match": {"prefix": "/"}, "direct_response": {"status": 404}}]
    custom_clusters = []
    for model in custom_models:
        resolved = urlsplit(resolved_services.get(model["name"], ""))
        if not resolved.hostname or not resolved.port:
            raise ValueError(f"Custom model {model['name']} has no resolved service endpoint")
        cluster_name = f"custom_{model['name'].replace('-', '_')}"
        custom_clusters.append(
            {
                "name": cluster_name,
                "type": "STRICT_DNS",
                "connect_timeout": "2s",
                "lb_policy": "ROUND_ROBIN",
                "load_assignment": {
                    "cluster_name": cluster_name,
                    "endpoints": [
                        {
                            "lb_endpoints": [
                                {
                                    "endpoint": {
                                        "address": {
                                            "socket_address": {
                                                "address": resolved.hostname,
                                                "port_value": resolved.port,
                                            }
                                        }
                                    }
                                }
                            ]
                        }
                    ],
                },
            }
        )

    ext_authz = {
        "name": "envoy.filters.http.ext_authz",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthz",
            "transport_api_version": "V3",
            "failure_mode_allow": False,
            "clear_route_cache": True,
            "with_request_body": {
                "max_request_bytes": 8388608,
                "allow_partial_message": False,
                "pack_as_bytes": True,
            },
            "status_on_error": {"code": "ServiceUnavailable"},
            "http_service": {
                "server_uri": {
                    "uri": "http://gateway-auth.aibutler-system.svc.cluster.local:8080",
                    "cluster": "gateway_auth",
                    "timeout": "5s",
                },
                "path_prefix": "/v1/authz",
                "authorization_request": {
                    "allowed_headers": {
                        "patterns": [
                            {"exact": "x-aibutler-client-auth"},
                            {"exact": "content-type"},
                        ]
                    }
                },
                "authorization_response": {
                    "allowed_upstream_headers": {
                        "patterns": [
                            {"exact": "x-aibutler-tenant-id"},
                            {"exact": "x-aibutler-principal-id"},
                            {"exact": "x-aibutler-logical-model"},
                            {"exact": "x-aibutler-internal"},
                            {"exact": "authorization"},
                        ]
                    }
                },
            },
        },
    }
    local_rate_limit = {
        "name": "envoy.filters.http.local_ratelimit",
        "typed_config": {
            "@type": (
                "type.googleapis.com/envoy.extensions.filters.http.local_ratelimit.v3.LocalRateLimit"
            ),
            "stat_prefix": "aibutler_local",
            "token_bucket": {"max_tokens": 30, "tokens_per_fill": 10, "fill_interval": "1s"},
            "filter_enabled": {
                "runtime_key": "aibutler_local_rate_limit_enabled",
                "default_value": {"numerator": 100, "denominator": "HUNDRED"},
            },
            "filter_enforced": {
                "runtime_key": "aibutler_local_rate_limit_enforced",
                "default_value": {"numerator": 100, "denominator": "HUNDRED"},
            },
        },
    }
    client_auth_mux = {
        "name": "envoy.filters.http.lua",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.filters.http.lua.v3.Lua",
            "default_source_code": {
                "inline_string": (
                    "function envoy_on_request(handle)\n"
                    "  local auth = handle:headers():get('authorization')\n"
                    "  if auth then\n"
                    "    handle:headers():add('x-aibutler-client-auth', auth)\n"
                    "    handle:headers():remove('authorization')\n"
                    "  end\n"
                    "end\n"
                )
            },
        },
    }
    router = {
        "name": "envoy.filters.http.router",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"
        },
    }
    return {
        "static_resources": {
            "listeners": [
                {
                    "name": "inference_listener",
                    "address": {"socket_address": {"address": "0.0.0.0", "port_value": 8080}},
                    "filter_chains": [
                        {
                            "filters": [
                                {
                                    "name": "envoy.filters.network.http_connection_manager",
                                    "typed_config": {
                                        "@type": (
                                            "type.googleapis.com/envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager"
                                        ),
                                        "stat_prefix": "aibutler_ingress",
                                        "codec_type": "AUTO",
                                        "use_remote_address": True,
                                        "normalize_path": True,
                                        "request_timeout": "120s",
                                        "stream_idle_timeout": "300s",
                                        "access_log": [
                                            {
                                                "name": "envoy.access_loggers.stdout",
                                                "typed_config": {
                                                    "@type": (
                                                        "type.googleapis.com/envoy.extensions.access_loggers.stream.v3.StdoutAccessLog"
                                                    ),
                                                    "log_format": {
                                                        "json_format": {
                                                            "request_id": "%REQ(X-REQUEST-ID)%",
                                                            "method": "%REQ(:METHOD)%",
                                                            "path": (
                                                                "%REQ(X-ENVOY-ORIGINAL-PATH?:PATH)%"
                                                            ),
                                                            "response_code": "%RESPONSE_CODE%",
                                                            "duration_ms": "%DURATION%",
                                                            "upstream": "%UPSTREAM_CLUSTER%",
                                                            "tenant": "%REQ(X-AIBUTLER-TENANT-ID)%",
                                                            "principal": (
                                                                "%REQ(X-AIBUTLER-PRINCIPAL-ID)%"
                                                            ),
                                                            "logical_model": (
                                                                "%REQ(X-AIBUTLER-LOGICAL-MODEL)%"
                                                            ),
                                                        }
                                                    },
                                                },
                                            }
                                        ],
                                        "route_config": {
                                            "name": "inference_routes",
                                            "virtual_hosts": [
                                                {
                                                    "name": "aibutler",
                                                    "domains": ["*"],
                                                    "routes": safe_routes,
                                                }
                                            ],
                                        },
                                        "http_filters": [
                                            client_auth_mux,
                                            ext_authz,
                                            local_rate_limit,
                                            router,
                                        ],
                                    },
                                }
                            ]
                        }
                    ],
                }
            ],
            "clusters": [
                {
                    "name": "litellm",
                    "type": "STRICT_DNS",
                    "connect_timeout": "2s",
                    "lb_policy": "ROUND_ROBIN",
                    "load_assignment": {
                        "cluster_name": "litellm",
                        "endpoints": [
                            {
                                "lb_endpoints": [
                                    {
                                        "endpoint": {
                                            "address": {
                                                "socket_address": {
                                                    "address": (
                                                        "litellm.aibutler-system.svc.cluster.local"
                                                    ),
                                                    "port_value": 4000,
                                                }
                                            }
                                        }
                                    }
                                ]
                            }
                        ],
                    },
                },
                {
                    "name": "gateway_auth",
                    "type": "STRICT_DNS",
                    "connect_timeout": "1s",
                    "lb_policy": "ROUND_ROBIN",
                    "load_assignment": {
                        "cluster_name": "gateway_auth",
                        "endpoints": [
                            {
                                "lb_endpoints": [
                                    {
                                        "endpoint": {
                                            "address": {
                                                "socket_address": {
                                                    "address": (
                                                        "gateway-auth.aibutler-system.svc.cluster.local"
                                                    ),
                                                    "port_value": 8080,
                                                }
                                            }
                                        }
                                    }
                                ]
                            }
                        ],
                    },
                },
                *custom_clusters,
            ],
        },
        "overload_manager": {
            "refresh_interval": "0.25s",
            "resource_monitors": [
                {
                    "name": "envoy.resource_monitors.global_downstream_max_connections",
                    "typed_config": {
                        "@type": (
                            "type.googleapis.com/envoy.extensions.resource_monitors.downstream_connections.v3.DownstreamConnectionsConfig"
                        ),
                        "max_active_downstream_connections": 1000,
                    },
                }
            ],
        },
        "admin": {"address": {"socket_address": {"address": "0.0.0.0", "port_value": 9901}}},
    }


def callback_source() -> str:
    import importlib.util
    import pathlib

    spec = importlib.util.find_spec("litellm_callbacks.aibutler_usage")
    if spec is None or not spec.origin:
        raise RuntimeError("litellm callback module is not installed")
    return pathlib.Path(spec.origin).read_text()


def publish_gateway_config(
    namespace: str,
    envoy_text: str,
    litellm_text: str,
    revision: str,
    core: client.CoreV1Api,
    apps: client.AppsV1Api,
    gateway: dict[str, Any] | None = None,
) -> None:
    """Write versioned ConfigMaps then activate them on the gateway Deployments.

    ConfigMaps are written first; Deployment volume references and revision
    annotations are patched afterwards. If activation or rollout fails, previous
    Deployment specs and ConfigMaps are restored so the last good revision keeps
    serving.
    """
    envoy_config_name = f"envoy-config-{revision}"
    litellm_config_name = f"litellm-config-{revision}"
    configmaps = {
        envoy_config_name: {"envoy.yaml": envoy_text},
        litellm_config_name: {
            "config.yaml": litellm_text,
            # LiteLLM resolves `callbacks: [module.attr]` as a file inside the
            # config directory, so ship the callback alongside config.yaml.
            "aibutler_usage.py": callback_source(),
        },
    }
    previous_configmaps: dict[str, dict[str, Any] | None] = {}
    gateway_name = (gateway or {}).get("metadata", {}).get("name")
    labels = {MANAGED_BY_LABEL: "kmaas"}
    if gateway_name:
        labels[GATEWAY_LABEL] = gateway_name
    for name, data in configmaps.items():
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": labels,
                "annotations": {CONFIG_REVISION_ANNOTATION: revision},
            },
            "data": data,
        }
        try:
            existing = core.read_namespaced_config_map(name, namespace)
            previous_configmaps[name] = {
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "resourceVersion": existing.metadata.resource_version,
                    "annotations": dict(existing.metadata.annotations or {}),
                    "labels": dict(existing.metadata.labels or {}),
                },
                "data": existing.data or {},
            }
            body["metadata"]["resourceVersion"] = existing.metadata.resource_version
            core.replace_namespaced_config_map(name, namespace, body)
        except ApiException as exc:
            if exc.status != 404:
                raise
            previous_configmaps[name] = None
            core.create_namespaced_config_map(namespace, body)

    deployment_configs = (
        ("envoy", envoy_config_name, "/etc/envoy", "envoy.yaml"),
        ("litellm", litellm_config_name, "/etc/litellm", "config.yaml"),
    )
    previous_deployments = {}
    desired_deployments = {}
    active_litellm = yaml.safe_load(litellm_text)
    external_providers = {
        provider["name"]: provider
        for provider in gateway.get("spec", {}).get("externalProviders", [])
    }
    active_provider_secrets = {}
    active_logical_models = {entry["model_name"] for entry in active_litellm.get("model_list", [])}
    for model in gateway.get("spec", {}).get("models", []):
        if not model.get("enabled", True) or model["name"] not in active_logical_models:
            continue
        provider = external_providers.get(model.get("providerRef"))
        ref = provider.get("apiKeySecretRef") if provider else None
        if ref:
            env_name = secret_env_name(ref["name"], ref["key"])
            active_provider_secrets[env_name] = ref
    for deployment_name in ("envoy", "litellm"):
        deployment = apps.read_namespaced_deployment(deployment_name, namespace)
        previous_deployments[deployment_name] = copy.deepcopy(deployment)
    for deployment_name, config_name, mount_path, filename in deployment_configs:
        deployment = copy.deepcopy(previous_deployments[deployment_name])
        container = deployment.spec.template.spec.containers[0]
        container.volume_mounts = [
            mount for mount in (container.volume_mounts or []) if mount.name != "config"
        ] + [client.V1VolumeMount(name="config", mount_path=mount_path)]
        volumes = deployment.spec.template.spec.volumes or []
        deployment.spec.template.spec.volumes = [
            volume for volume in volumes if volume.name != "config"
        ] + [
            client.V1Volume(
                name="config",
                config_map=client.V1ConfigMapVolumeSource(
                    name=config_name,
                    items=(
                        [
                            client.V1KeyToPath(key="config.yaml", path="config.yaml"),
                            client.V1KeyToPath(key="aibutler_usage.py", path="aibutler_usage.py"),
                        ]
                        if deployment_name == "litellm"
                        else [client.V1KeyToPath(key=filename, path=filename)]
                    ),
                ),
            )
        ]
        if deployment_name == "litellm":
            base_env = [
                item
                for item in (container.env or [])
                if not item.name.startswith("AIBUTLER_PROVIDER_")
                and item.name != "DISABLE_SCHEMA_UPDATE"
            ]
            base_env.append(client.V1EnvVar(name="DISABLE_SCHEMA_UPDATE", value="true"))
            for env_name, secret_ref in active_provider_secrets.items():
                base_env.append(
                    client.V1EnvVar(
                        name=env_name,
                        value_from=client.V1EnvVarSource(
                            secret_key_ref=client.V1SecretKeySelector(
                                name=secret_ref["name"], key=secret_ref["key"]
                            )
                        ),
                    )
                )
            container.env = base_env
        annotations = deployment.spec.template.metadata.annotations or {}
        annotations[CONFIG_REVISION_ANNOTATION] = revision
        deployment.spec.template.metadata.annotations = annotations
        desired_deployments[deployment_name] = deployment

    try:
        for deployment_name in ("envoy", "litellm"):
            deployment = desired_deployments[deployment_name]
            apps.patch_namespaced_deployment(deployment_name, namespace, deployment)
        wait_for_gateway_rollout(apps, namespace, revision, timeout_seconds=180)
    except Exception:
        for deployment_name, previous in previous_deployments.items():
            try:
                current = apps.read_namespaced_deployment(deployment_name, namespace)
                previous.metadata.resource_version = current.metadata.resource_version
                apps.replace_namespaced_deployment(deployment_name, namespace, previous)
            except Exception:
                logger.exception(
                    "gateway_rollout_rollback_failed", extra={"deployment": deployment_name}
                )
        for config_name, previous in previous_configmaps.items():
            try:
                if previous is None:
                    core.delete_namespaced_config_map(config_name, namespace)
                else:
                    current_config = core.read_namespaced_config_map(config_name, namespace)
                    previous["metadata"]["resourceVersion"] = (
                        current_config.metadata.resource_version
                    )
                    core.replace_namespaced_config_map(config_name, namespace, previous)
            except Exception:
                logger.exception("gateway_config_rollback_failed", extra={"configmap": config_name})
        raise


def restore_gateway_deployment(
    apps: client.AppsV1Api, deployment_name: str, namespace: str
) -> bool:
    config_name, mount_path, _ = BOOTSTRAP_GATEWAY_CONFIGS[deployment_name]
    try:
        deployment = apps.read_namespaced_deployment(deployment_name, namespace)
    except ApiException as exc:
        if exc.status == 404:
            return False
        raise
    container = deployment.spec.template.spec.containers[0]
    container.volume_mounts = [
        mount for mount in (container.volume_mounts or []) if mount.name != "config"
    ] + [client.V1VolumeMount(name="config", mount_path=mount_path)]
    volumes = deployment.spec.template.spec.volumes or []
    deployment.spec.template.spec.volumes = [
        volume for volume in volumes if volume.name != "config"
    ] + [
        client.V1Volume(
            name="config",
            config_map=client.V1ConfigMapVolumeSource(name=config_name),
        )
    ]
    if deployment_name == "litellm":
        container.env = [
            item for item in (container.env or []) if not item.name.startswith("AIBUTLER_PROVIDER_")
        ]
    annotations = dict(deployment.spec.template.metadata.annotations or {})
    annotations.pop(CONFIG_REVISION_ANNOTATION, None)
    deployment.spec.template.metadata.annotations = annotations or None
    apps.replace_namespaced_deployment(deployment_name, namespace, deployment)
    return True


def delete_gateway_configmaps(
    core: client.CoreV1Api, namespace: str, gateway_name: str
) -> list[str]:
    try:
        configmaps = core.list_namespaced_config_map(
            namespace, label_selector=f"{MANAGED_BY_LABEL}=kmaas"
        )
    except ApiException as exc:
        if exc.status == 404:
            return []
        raise
    deleted = []
    for configmap in configmaps.items or []:
        name = configmap.metadata.name
        if not name.startswith(("envoy-config-", "litellm-config-")):
            continue
        labels = configmap.metadata.labels or {}
        owner = labels.get(GATEWAY_LABEL)
        if owner is not None and owner != gateway_name:
            continue
        try:
            core.delete_namespaced_config_map(name, namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
            continue
        deleted.append(name)
    return deleted


def cleanup_gateway_resources(
    namespace: str,
    gateway_name: str,
    core: client.CoreV1Api,
    apps: client.AppsV1Api,
) -> dict[str, Any]:
    restored = [
        name
        for name in BOOTSTRAP_GATEWAY_CONFIGS
        if restore_gateway_deployment(apps, name, namespace)
    ]
    deleted = delete_gateway_configmaps(core, namespace, gateway_name)
    return {"restoredDeployments": restored, "deletedConfigMaps": deleted}


def wait_for_gateway_rollout(
    apps: client.AppsV1Api, namespace: str, revision: str, timeout_seconds: int
) -> None:
    """Block until Envoy and LiteLLM expose the requested revision.

    Requires updated and available replicas to match the desired count; raises
    TimeoutError so the publisher can roll back.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        ready = True
        for name in ("envoy", "litellm"):
            deployment = apps.read_namespaced_deployment(name, namespace)
            annotations = deployment.spec.template.metadata.annotations or {}
            desired = deployment.spec.replicas or 1
            status = deployment.status
            if (
                annotations.get(CONFIG_REVISION_ANNOTATION) != revision
                or (status.updated_replicas or 0) < desired
                or (status.available_replicas or 0) < desired
            ):
                ready = False
                break
        if ready:
            return
        time.sleep(2)
    raise TimeoutError(f"MaaSGateway revision {revision} did not become ready")


def wait_for_gateway_rollout_status(
    apps: client.AppsV1Api, namespace: str, revision: str, timeout_seconds: int
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        ready = True
        for name in ("envoy", "litellm"):
            deployment = apps.read_namespaced_deployment(name, namespace)
            annotations = deployment.spec.template.metadata.annotations or {}
            desired = deployment.spec.replicas or 1
            status = deployment.status
            if (
                annotations.get(CONFIG_REVISION_ANNOTATION) != revision
                or (status.updated_replicas or 0) < desired
                or (status.available_replicas or 0) < desired
            ):
                ready = False
                break
        if ready:
            return
        time.sleep(2)
    raise TimeoutError(f"MaaSGateway revision {revision} did not become ready")


def gateway_revision_is_active(apps: client.AppsV1Api, namespace: str, revision: str) -> bool:
    """Return True only when both gateway Deployments run the active revision.

    Used before setting MaaSGateway Ready so status never claims a revision that
    is not actually serving.
    """
    for name in ("envoy", "litellm"):
        deployment = apps.read_namespaced_deployment(name, namespace)
        annotations = deployment.spec.template.metadata.annotations or {}
        if annotations.get(CONFIG_REVISION_ANNOTATION) != revision:
            return False
        desired = deployment.spec.replicas or 1
        status = deployment.status
        if (status.updated_replicas or 0) < desired or (status.available_replicas or 0) < desired:
            return False
    return True


def reconcile_gateway(
    gateway: dict[str, Any],
    tenants: list[dict[str, Any]],
    core: client.CoreV1Api,
    apps: client.AppsV1Api,
) -> dict[str, Any]:
    namespace = gateway.get("metadata", {}).get("namespace", "aibutler-system")
    resolved = resolve_gateway_services(gateway, client.CustomObjectsApi())
    providers = resolve_gateway_providers(gateway)
    envoy_text, litellm_text, revision = build_gateway_configs(
        gateway, tenants, resolved, providers
    )
    publish_gateway_config(namespace, envoy_text, litellm_text, revision, core, apps, gateway)
    return {
        "ready": True,
        "revision": revision,
        "modelCount": len(yaml.safe_load(litellm_text)["model_list"]),
    }


@kopf.on.startup()
def startup(**_: Any) -> None:
    load_kube_config()
    # Kopf runs no HTTP server of its own; expose operator metrics for Prometheus.
    start_http_server(int(os.getenv("OPERATOR_METRICS_PORT", "9100")))


def tenant_for_namespace(
    custom_api: client.CustomObjectsApi, namespace: str
) -> dict[str, Any] | None:
    """Resolve the Tenant CR that owns a `tenant-<name>` namespace."""
    if not namespace.startswith("tenant-"):
        return None
    try:
        return custom_api.get_cluster_custom_object(
            "kmaas.aibutler.dev", "v1alpha1", "tenants", namespace.removeprefix("tenant-")
        )
    except ApiException as exc:
        if exc.status == 404:
            return None
        raise


def validate_model_access_policy(spec: dict[str, Any], tenant: dict[str, Any]) -> str | None:
    """Return an error message when a policy exceeds the owning tenant's grants."""
    models = spec.get("modelNames") or []
    if not models:
        return "modelNames must list at least one model"
    tenant_spec = tenant.get("spec", {})
    granted = {
        grant["name"] for grant in tenant_spec.get("modelGrants", []) if grant.get("enabled", True)
    }
    unknown = sorted(set(models) - granted)
    if unknown:
        return f"models not granted to tenant: {', '.join(unknown)}"
    principals = set(spec.get("allowedPrincipals") or [])
    if principals:
        allowed = set(tenant_spec.get("allowedPrincipals") or []) | {
            member["principalId"] for member in tenant_spec.get("members", [])
        }
        extra = sorted(principals - allowed)
        if extra:
            return f"principals are not tenant members: {', '.join(extra)}"
    return None


def validate_tenant_quota(spec: dict[str, Any]) -> str | None:
    """Validate that a TenantQuota provides at least one non-negative limit."""
    fields = ("tokensPerMinute", "monthlyTokenBudget", "maxRequestsPerMinute", "budgetUsdMonthly")
    seen = False
    for field in fields:
        value = spec.get(field)
        if value is None:
            continue
        if not isinstance(value, (int, float)) or value < 0:
            return f"{field} must be a non-negative number"
        if value > 0:
            seen = True
    if not seen:
        return "TenantQuota must set at least one positive limit"
    return None


def patch_policy_status(
    custom_api: client.CustomObjectsApi,
    plural: str,
    namespace: str,
    name: str,
    ready: bool,
    reason: str,
    generation: Any = None,
    previous_conditions: list[dict[str, Any]] | None = None,
) -> None:
    """Publish a summary and standard Ready condition for policy CRs."""
    condition_reason = (
        "Enforced"
        if ready
        else "TenantNotFound"
        if reason == "Owning tenant not found"
        else "ValidationFailed"
    )
    custom_api.patch_namespaced_custom_object_status(
        "kmaas.aibutler.dev",
        "v1alpha1",
        namespace,
        plural,
        name,
        {
            "status": {
                "ready": ready,
                "reason": reason,
                "observedGeneration": generation,
                "conditions": ready_condition(
                    ready,
                    condition_reason,
                    reason if not ready else "Policy validation passed and the policy is enforced.",
                    generation,
                    previous_conditions,
                ),
            }
        },
    )


def reconcile_model_access_policy(
    name: str,
    namespace: str,
    spec: dict[str, Any],
    custom_api: client.CustomObjectsApi,
) -> dict[str, Any]:
    """Validate a ModelAccessPolicy against the owning tenant's grants."""
    tenant = tenant_for_namespace(custom_api, namespace)
    if tenant is None:
        return {"ready": False, "reason": "Owning tenant not found"}
    error = validate_model_access_policy(spec, tenant)
    if error:
        return {"ready": False, "reason": error}
    return {
        "ready": True,
        "reason": "Enforced",
        "modelCount": len(spec.get("modelNames", [])),
        "principalCount": len(spec.get("allowedPrincipals", [])),
    }


def reconcile_tenant_quota(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate a TenantQuota; the gateway enforces it on the request path."""
    error = validate_tenant_quota(spec)
    if error:
        return {"ready": False, "reason": error}
    return {
        "ready": True,
        "reason": "Enforced",
        "tokensPerMinute": spec.get("tokensPerMinute"),
        "monthlyTokenBudget": spec.get("monthlyTokenBudget"),
    }


@kopf.on.create("kmaas.aibutler.dev", "v1alpha1", "tenants")
@kopf.on.update("kmaas.aibutler.dev", "v1alpha1", "tenants")
def tenant_reconcile(spec: dict[str, Any], name: str, **_: Any) -> dict[str, Any]:
    """Kopf create/update handler for Tenant resources.

    Disabled tenants are quarantined with deny-all policies instead of deleting
    data; enabled tenants converge baseline resources and report readiness.
    """
    body = _.get("body", {})
    generation = body.get("metadata", {}).get("generation")
    previous_conditions = body.get("status", {}).get("conditions", [])
    namespace = namespace_for_tenant(name)
    try:
        if not spec.get("enabled", True):
            _apply_namespaced(client.CoreV1Api(), namespace)
            _disable_tenant(namespace, client.NetworkingV1Api(), client.RbacAuthorizationV1Api())
            ready = False
            reason = "TenantDisabled"
            resources_reason = "Quarantined"
            resources_message = "Tenant resources are present and deny-all controls are applied."
        else:
            namespace = reconcile_tenant(
                name,
                spec,
                client.CoreV1Api(),
                client.NetworkingV1Api(),
                client.RbacAuthorizationV1Api(),
            )
            ready = True
            reason = "Ready"
            resources_reason = "Reconciled"
            resources_message = (
                "Tenant namespace, quota, network policies, and RBAC are reconciled."
            )
    except Exception as exc:
        failure_conditions = update_conditions(
            previous_conditions,
            [
                ("ResourcesReady", "False", "ReconcileFailed", str(exc)[:512], generation),
                ("Ready", "False", "ReconcileFailed", str(exc)[:512], generation),
            ],
        )
        try:
            client.CustomObjectsApi().patch_cluster_custom_object_status(
                "kmaas.aibutler.dev",
                "v1alpha1",
                "tenants",
                name,
                {
                    "status": {
                        "ready": False,
                        "reason": "ReconcileFailed",
                        "namespace": namespace,
                        "observedGeneration": generation,
                        "conditions": failure_conditions,
                    }
                },
            )
        except Exception:
            logger.exception("tenant_status_update_failed", extra={"tenant": name})
        raise
    return {
        "ready": ready,
        "reason": reason,
        "namespace": namespace,
        "observedGeneration": generation,
        "conditions": update_conditions(
            previous_conditions,
            [
                (
                    "ResourcesReady",
                    "True",
                    resources_reason,
                    resources_message,
                    generation,
                ),
                (
                    "Ready",
                    "True" if ready else "False",
                    reason,
                    "Tenant is enabled and reconciled."
                    if ready
                    else "Tenant is disabled and quarantined.",
                    generation,
                ),
            ],
        ),
    }


@kopf.on.delete("kmaas.aibutler.dev", "v1alpha1", "tenants", optional=False)
def tenant_delete(name: str, spec: dict[str, Any], **_: Any) -> dict[str, Any]:
    if spec.get("deletionPolicy", "retain") != "delete":
        namespace = namespace_for_tenant(name)
        try:
            client.CoreV1Api().patch_namespace(
                namespace, {"metadata": {"labels": {"aibutler.dev/orphaned": "true"}}}
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
        result = {"namespaceDeleted": False, "namespaceRetained": True}
    else:
        deleted = delete_tenant_namespace(name, client.CoreV1Api())
        result = {"namespaceDeleted": deleted, "namespaceRetained": False}
    result["gateway"] = refresh_gateway_after_intent_change()
    return result


@kopf.on.create("kmaas.aibutler.dev", "v1alpha1", "modelservices")
@kopf.on.update("kmaas.aibutler.dev", "v1alpha1", "modelservices")
def model_service_reconcile(
    name: str, namespace: str, spec: dict[str, Any], body: dict[str, Any], **_: Any
) -> dict[str, Any]:
    """Kopf create/update handler that reconciles a ModelService to KServe.

    Reconciles the InferenceService and records readiness; a timer refreshes the
    status so KServe rollout progress is reflected without spec changes.
    """
    api = client.CustomObjectsApi()
    try:
        result = reconcile_model_service(name, namespace, spec, api)
    except Exception as exc:
        generation = body.get("metadata", {}).get("generation")
        conditions = update_conditions(
            body.get("status", {}).get("conditions", []),
            [("Ready", "False", "ReconcileFailed", str(exc)[:512], generation)],
        )
        try:
            api.patch_namespaced_custom_object_status(
                "kmaas.aibutler.dev",
                "v1alpha1",
                namespace,
                "modelservices",
                name,
                {
                    "status": {
                        "ready": False,
                        "reason": "ReconcileFailed",
                        "inferenceService": name,
                        "message": str(exc)[:512],
                        "observedGeneration": generation,
                        "conditions": conditions,
                    }
                },
            )
        except Exception:
            logger.exception("model_service_status_update_failed", extra={"model_service": name})
        raise
    response = model_service_status(
        name,
        namespace,
        spec,
        api,
        body.get("metadata", {}).get("generation"),
        body.get("status", {}).get("conditions", []),
    )
    response["operation"] = result
    return response


@kopf.on.create("kmaas.aibutler.dev", "v1alpha1", "maasgateways")
@kopf.on.update("kmaas.aibutler.dev", "v1alpha1", "maasgateways")
def maasgateway_reconcile(body: dict[str, Any], **_: Any) -> dict[str, Any]:
    """Kopf handler for MaaSGateway create/update.

    Reconciles all shared gateways and surfaces validation/rollout errors on the
    resource status while preserving the last good revision.
    """
    custom_api = client.CustomObjectsApi()
    try:
        results = reconcile_all_gateways(custom_api)
    except Exception as exc:
        gateway_config_status_error(body, exc, custom_api)
        raise
    ready = bool(results) and all(result.get("ready", False) for result in results)
    return {
        "ready": ready,
        "reason": "Published" if ready else "ReconcileFailed",
        "gateways": results,
    }


@kopf.on.delete("kmaas.aibutler.dev", "v1alpha1", "maasgateways", optional=False)
def maasgateway_delete(name: str, namespace: str, **_: Any) -> dict[str, Any]:
    return cleanup_gateway_resources(
        namespace or "aibutler-system",
        name,
        client.CoreV1Api(),
        client.AppsV1Api(),
    )


@kopf.on.create("kmaas.aibutler.dev", "v1alpha1", "tenants")
@kopf.on.update("kmaas.aibutler.dev", "v1alpha1", "tenants")
@kopf.on.create("kmaas.aibutler.dev", "v1alpha1", "modelservices")
@kopf.on.update("kmaas.aibutler.dev", "v1alpha1", "modelservices")
def refresh_gateway_after_intent_change(**_: Any) -> dict[str, Any]:
    custom_api = client.CustomObjectsApi()
    try:
        return {"gateways": reconcile_all_gateways(custom_api)}
    except Exception:
        logger.exception("gateway_config_reconcile_after_intent_failed")
        return {"ready": False, "reason": "GatewayConfigReconcileFailed"}


@kopf.timer("kmaas.aibutler.dev", "v1alpha1", "modelservices", interval=10, sharp=True)
def model_service_readiness_refresh(name: str, namespace: str, **_: Any) -> dict[str, Any]:
    """Refresh ModelService readiness and publish one authoritative status view.

    Kopf keeps per-handler status subkeys, so users should read the top-level
    `status.ready` / `status.reason` fields written here instead of the
    per-handler diagnostics.
    """
    api = client.CustomObjectsApi()
    body = _.get("body", {})
    result = model_service_status(
        name,
        namespace,
        _.get("spec", {}),
        api,
        body.get("metadata", {}).get("generation"),
        body.get("status", {}).get("conditions", []),
    )
    api.patch_namespaced_custom_object_status(
        "kmaas.aibutler.dev",
        "v1alpha1",
        namespace,
        "modelservices",
        name,
        {
            "status": {
                "ready": result["ready"],
                "reason": result["reason"],
                "observedGeneration": body.get("metadata", {}).get("generation"),
                "inferenceService": result["inferenceService"],
                "message": result["message"],
                "conditions": result["conditions"],
            }
        },
    )
    return result


@kopf.timer("kmaas.aibutler.dev", "v1alpha1", "tenants", interval=30, initial_delay=10)
def tenant_status_refresh(name: str, body: dict[str, Any], **_: Any) -> dict[str, Any]:
    """Publish the Tenant handler result at the standard top-level status path.

    Kopf stores handler return values under per-handler status keys. This timer
    mirrors the reconciliation result to `status.conditions` and summary fields,
    without rerunning resource reconciliation or replacing the gateway summary.
    """
    handler_status = body.get("status", {}).get("tenant_reconcile", {})
    if not handler_status:
        return {}
    status = {
        key: handler_status[key]
        for key in ("ready", "reason", "namespace", "observedGeneration", "conditions")
        if key in handler_status
    }
    client.CustomObjectsApi().patch_cluster_custom_object_status(
        "kmaas.aibutler.dev",
        "v1alpha1",
        "tenants",
        name,
        {"status": status},
    )
    return status


@kopf.on.delete("kmaas.aibutler.dev", "v1alpha1", "modelservices", optional=False)
def model_service_delete(name: str, namespace: str, **_: Any) -> dict[str, Any]:
    try:
        client.CustomObjectsApi().delete_namespaced_custom_object(
            "serving.kserve.io", "v1beta1", namespace, "inferenceservices", name
        )
    except ApiException as exc:
        if exc.status != 404:
            raise
    return {"gateway": refresh_gateway_after_intent_change()}


if __name__ == "__main__":
    kopf.run()


@kopf.on.create("kmaas.aibutler.dev", "v1alpha1", "modelaccesspolicies")
@kopf.on.update("kmaas.aibutler.dev", "v1alpha1", "modelaccesspolicies")
def model_access_policy_reconcile(
    name: str, namespace: str, spec: dict[str, Any], body: dict[str, Any], **_: Any
) -> dict[str, Any]:
    """Validate ModelAccessPolicy on create/update.

    Readiness is published by the timer below because Kopf rewrites `status`
    after a handler returns and would drop a patch made inside the handler.
    """
    api = client.CustomObjectsApi()
    result = reconcile_model_access_policy(name, namespace, spec, api)
    result["conditions"] = ready_condition(
        bool(result["ready"]),
        "Enforced"
        if result["ready"]
        else "TenantNotFound"
        if result["reason"] == "Owning tenant not found"
        else "ValidationFailed",
        str(result["reason"]),
        body.get("metadata", {}).get("generation"),
        body.get("status", {}).get("conditions", []),
    )
    result["observedGeneration"] = body.get("metadata", {}).get("generation")
    return result


@kopf.on.create("kmaas.aibutler.dev", "v1alpha1", "tenantquotas")
@kopf.on.update("kmaas.aibutler.dev", "v1alpha1", "tenantquotas")
def tenant_quota_reconcile(
    name: str, namespace: str, spec: dict[str, Any], body: dict[str, Any], **_: Any
) -> dict[str, Any]:
    """Validate TenantQuota on create/update; the gateway enforces it."""
    result = reconcile_tenant_quota(spec)
    result["conditions"] = ready_condition(
        bool(result["ready"]),
        "Enforced" if result["ready"] else "ValidationFailed",
        str(result["reason"]),
        body.get("metadata", {}).get("generation"),
        body.get("status", {}).get("conditions", []),
    )
    result["observedGeneration"] = body.get("metadata", {}).get("generation")
    return result


@kopf.timer("kmaas.aibutler.dev", "v1alpha1", "modelaccesspolicies", interval=30, initial_delay=10)
def model_access_policy_status_refresh(
    name: str, namespace: str, spec: dict[str, Any], body: dict[str, Any], **_: Any
) -> dict[str, Any]:
    """Publish ModelAccessPolicy readiness to the top-level status fields."""
    api = client.CustomObjectsApi()
    result = reconcile_model_access_policy(name, namespace, spec, api)
    patch_policy_status(
        api,
        "modelaccesspolicies",
        namespace,
        name,
        bool(result["ready"]),
        str(result["reason"]),
        body.get("metadata", {}).get("generation"),
        body.get("status", {}).get("conditions", []),
    )
    return result


@kopf.timer("kmaas.aibutler.dev", "v1alpha1", "tenantquotas", interval=30, initial_delay=10)
def tenant_quota_status_refresh(
    name: str, namespace: str, spec: dict[str, Any], body: dict[str, Any], **_: Any
) -> dict[str, Any]:
    """Publish TenantQuota readiness to the top-level status fields."""
    api = client.CustomObjectsApi()
    result = reconcile_tenant_quota(spec)
    patch_policy_status(
        api,
        "tenantquotas",
        namespace,
        name,
        bool(result["ready"]),
        str(result["reason"]),
        body.get("metadata", {}).get("generation"),
        body.get("status", {}).get("conditions", []),
    )
    return result


@kopf.timer("kmaas.aibutler.dev", "v1alpha1", "maasgateways", interval=60, initial_delay=20)
def maasgateway_drift_reconcile(**_: Any) -> dict[str, Any]:
    """Periodically re-publish the gateway to heal drift.

    A plain `kubectl apply -k deploy` resets the Envoy/LiteLLM pod templates to the
    bootstrap ConfigMap, which does not contain the generated revision. Reconciling
    on a timer restores the active revision without requiring a manual call.
    """
    try:
        return {"gateways": reconcile_all_gateways(client.CustomObjectsApi())}
    except Exception:
        logger.exception("gateway_drift_reconcile_failed")
        return {"ready": False, "reason": "ReconcileFailed"}
