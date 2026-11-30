from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from kubernetes.client.exceptions import ApiException

from kmaas.operator import (
    build_envoy_routes,
    build_gateway_bundle,
    build_gateway_configs,
    delete_gateway_configmaps,
    delete_tenant_namespace,
    desired_tenant_resources,
    gateway_config_status_error,
    gateway_revision_is_active,
    model_service_readiness,
    model_service_status,
    namespace_for_tenant,
    patch_policy_status,
    publish_gateway_config,
    reconcile_model_service,
    reconcile_tenant,
    resolve_gateway_services,
    restore_gateway_deployment,
    tenant_status_refresh,
    update_conditions,
    wait_for_gateway_rollout,
)


def test_desired_resources_are_tenant_scoped_and_have_quotas():
    desired = desired_tenant_resources(
        "team-a",
        {
            "resources": {"requests_cpu": "3", "requests_memory": "6Gi"},
            "maxGpu": 2,
            "members": [{"principalId": "user-1", "role": "model-developer"}],
        },
    )
    assert desired["namespace"]["metadata"]["name"] == "tenant-team-a"
    assert desired["quota"]["spec"]["hard"]["requests.cpu"] == "3"
    assert desired["quota"]["spec"]["hard"]["requests.memory"] == "6Gi"
    assert desired["quota"]["spec"]["hard"]["requests.nvidia.com/gpu"] == "2"
    assert desired["model_developer_binding"]["subjects"][0]["name"] == "user-1"
    assert desired["ingress_policy"]["spec"]["podSelector"] == {}
    assert desired["egress_policy"]["spec"]["egress"][-1]["ports"] == [
        {"protocol": "TCP", "port": 8080}
    ]


def test_reconcile_creates_resources_and_is_repeatable():
    core = Mock()
    networking = Mock()
    rbac = Mock()
    core.read_namespace.side_effect = ApiException(status=404)
    core.read_namespaced_resource_quota.side_effect = ApiException(status=404)
    networking.read_namespaced_network_policy.side_effect = ApiException(status=404)
    rbac.read_namespaced_role.side_effect = ApiException(status=404)
    rbac.read_namespaced_role_binding.side_effect = ApiException(status=404)

    namespace = reconcile_tenant("team-a", {"resources": {}, "members": []}, core, networking, rbac)
    assert namespace == namespace_for_tenant("team-a")
    core.create_namespace.assert_called_once()
    core.create_namespaced_resource_quota.assert_called_once()
    assert networking.create_namespaced_network_policy.call_count == 2
    rbac.create_namespaced_role.assert_not_called()
    rbac.create_namespaced_role_binding.assert_not_called()
    rbac.delete_namespaced_role.assert_called_once_with("tenant-model-developer", "tenant-team-a")


def test_delete_missing_namespace_is_idempotent():
    core = Mock()
    core.delete_namespace.side_effect = ApiException(status=404)
    assert delete_tenant_namespace("missing", core) is False


def test_delete_gateway_configmaps_only_removes_managed_revisions():
    core = Mock()
    authored = Mock()
    authored.metadata.name = "envoy-config-abc123"
    authored.metadata.labels = {"aibutler.dev/gateway": "shared"}
    litellm = Mock()
    litellm.metadata.name = "litellm-config-abc123"
    litellm.metadata.labels = {"aibutler.dev/gateway": "shared"}
    another_gateway = Mock()
    another_gateway.metadata.name = "envoy-config-other"
    another_gateway.metadata.labels = {"aibutler.dev/gateway": "other"}
    bootstrap = Mock()
    bootstrap.metadata.name = "envoy-config"
    bootstrap.metadata.labels = {}
    core.list_namespaced_config_map.return_value = Mock(
        items=[authored, litellm, another_gateway, bootstrap]
    )

    deleted = delete_gateway_configmaps(core, "aibutler-system", "shared")

    assert deleted == ["envoy-config-abc123", "litellm-config-abc123"]
    assert [call.args[0] for call in core.delete_namespaced_config_map.call_args_list] == deleted


def test_restore_gateway_deployment_uses_bootstrap_config():
    apps = Mock()
    deployment = Mock()
    deployment.spec.template.metadata.annotations = {"aibutler.dev/config-revision": "abc123"}
    container = Mock()
    container.volume_mounts = []
    provider_env = Mock()
    provider_env.name = "AIBUTLER_PROVIDER_OPENAI_KEY"
    regular_env = Mock()
    regular_env.name = "HOME"
    container.env = [provider_env, regular_env]
    deployment.spec.template.spec.containers = [container]
    deployment.spec.template.spec.volumes = []
    apps.read_namespaced_deployment.return_value = deployment

    assert restore_gateway_deployment(apps, "litellm", "aibutler-system") is True

    replaced = apps.replace_namespaced_deployment.call_args.args[2]
    assert replaced.spec.template.metadata.annotations is None
    assert replaced.spec.template.spec.containers[0].env == [regular_env]
    assert replaced.spec.template.spec.volumes[-1].config_map.name == "litellm-config"


def test_reconcile_propagates_non_not_found_errors():
    core = Mock()
    core.read_namespace.side_effect = ApiException(status=403)
    with pytest.raises(ApiException):
        reconcile_tenant("team-a", {}, core, Mock(), Mock())


def test_model_service_creates_kserve_inferenceservice():
    api = Mock()
    api.get_namespaced_custom_object.side_effect = ApiException(status=404)
    operation = reconcile_model_service(
        "mobilenet",
        "tenant-team-a",
        {
            "image": "aibutler/kmaas:dev",
            "port": 8080,
            "command": ["uvicorn"],
            "resources": {"requests": {"cpu": "100m"}},
            "nodeSelector": {"dedicated": "marketing"},
            "tolerations": [
                {
                    "key": "dedicated",
                    "operator": "Equal",
                    "value": "marketing",
                    "effect": "NoSchedule",
                }
            ],
        },
        api,
    )
    assert operation == "created"
    body = api.create_namespaced_custom_object.call_args.args[-1]
    assert body["kind"] == "InferenceService"
    assert body["metadata"]["namespace"] == "tenant-team-a"
    assert body["spec"]["predictor"]["containers"][0]["command"] == ["uvicorn"]
    assert body["spec"]["predictor"]["nodeSelector"] == {"dedicated": "marketing"}
    assert body["spec"]["predictor"]["tolerations"] == [
        {"key": "dedicated", "operator": "Equal", "value": "marketing", "effect": "NoSchedule"}
    ]


def test_model_service_update_uses_resource_version():
    api = Mock()
    api.get_namespaced_custom_object.return_value = {"metadata": {"resourceVersion": "17"}}
    operation = reconcile_model_service(
        "mobilenet", "tenant-team-a", {"image": "image:v2", "port": 8080}, api
    )
    assert operation == "updated"
    body = api.replace_namespaced_custom_object.call_args.args[-1]
    assert body["metadata"]["resourceVersion"] == "17"


def test_disabled_model_service_deletes_inferenceservice():
    api = Mock()
    api.delete_namespaced_custom_object.side_effect = ApiException(status=404)
    assert reconcile_model_service("model", "tenant-a", {"enabled": False}, api) == "disabled"


def test_model_service_readiness_follows_kserve_condition():
    api = Mock()
    api.get_namespaced_custom_object.return_value = {
        "status": {"conditions": [{"type": "Ready", "status": "True"}]}
    }
    assert model_service_readiness("model", "tenant-a", api) == {
        "ready": True,
        "inferenceService": "model",
        "reason": "Ready",
        "message": "The KServe InferenceService is ready.",
        "conditionStatus": "True",
    }


def test_model_service_status_maps_provisioning_and_disabled_states_to_conditions():
    api = Mock()
    api.get_namespaced_custom_object.return_value = {"status": {"conditions": []}}

    provisioning = model_service_status("model", "tenant-a", {}, api, 3)
    assert provisioning["ready"] is False
    assert provisioning["conditions"][0]["type"] == "Ready"
    assert provisioning["conditions"][0]["status"] == "Unknown"
    assert provisioning["conditions"][0]["reason"] == "Provisioning"
    assert provisioning["conditions"][0]["observedGeneration"] == 3

    disabled = model_service_status("model", "tenant-a", {"enabled": False}, api, 4)
    assert disabled["conditions"][0]["status"] == "False"
    assert disabled["conditions"][0]["reason"] == "Disabled"
    api.get_namespaced_custom_object.assert_called_once()


def test_condition_updates_preserve_transition_time_and_update_observed_generation():
    first = update_conditions(None, [("Ready", "False", "Pending", "Starting", 1)])
    repeated = update_conditions(first, [("Ready", "False", "Pending", "Still starting", 2)])
    assert repeated[0]["lastTransitionTime"] == first[0]["lastTransitionTime"]
    assert repeated[0]["observedGeneration"] == 2
    transitioned = update_conditions(repeated, [("Ready", "True", "Ready", "Serving", 2)])
    assert transitioned[0]["lastTransitionTime"] != repeated[0]["lastTransitionTime"]


def test_policy_status_publishes_stable_condition_reason_and_diagnostic_message():
    api = Mock()
    patch_policy_status(
        api,
        "modelaccesspolicies",
        "tenant-team-a",
        "policy",
        False,
        "models not granted to tenant: private-model",
        7,
    )
    status = api.patch_namespaced_custom_object_status.call_args.args[-1]["status"]
    assert status["reason"] == "models not granted to tenant: private-model"
    assert status["conditions"][0]["reason"] == "ValidationFailed"
    assert status["conditions"][0]["message"] == status["reason"]
    assert status["conditions"][0]["observedGeneration"] == 7


def test_tenant_status_refresh_mirrors_conditions_without_overwriting_gateway(monkeypatch):
    import kmaas.operator as operator

    api = Mock()
    monkeypatch.setattr(operator.client, "CustomObjectsApi", lambda: api)
    conditions = [{"type": "Ready", "status": "True"}]
    body = {
        "status": {
            "gateway": {"ready": True, "activeRevision": "rev-1"},
            "tenant_reconcile": {
                "ready": True,
                "reason": "Ready",
                "namespace": "tenant-team-a",
                "observedGeneration": 2,
                "conditions": conditions,
            },
        }
    }
    result = tenant_status_refresh("team-a", body)
    assert result["conditions"] == conditions
    patch = api.patch_cluster_custom_object_status.call_args.args[-1]
    assert patch["status"]["conditions"] == conditions
    assert "gateway" not in patch["status"]


def test_gateway_error_status_separates_validation_from_rollout():
    api = Mock()
    api.get_namespaced_custom_object.return_value = {
        "status": {"lastGoodRevision": "previous", "conditions": []}
    }
    gateway = {
        "metadata": {"name": "shared", "namespace": "aibutler-system", "generation": 5}
    }
    gateway_config_status_error(gateway, ValueError("bad provider reference"), api)
    status = api.patch_namespaced_custom_object_status.call_args.args[-1]["status"]
    conditions = {condition["type"]: condition for condition in status["conditions"]}
    assert status["lastGoodRevision"] == "previous"
    assert conditions["ConfigValid"]["status"] == "False"
    assert conditions["RolloutReady"]["status"] == "Unknown"
    assert conditions["Ready"]["status"] == "False"


def test_all_crds_define_conditions_as_a_type_keyed_list_map():
    crd_dir = Path(__file__).parents[1] / "deploy" / "crds"
    crds = list(crd_dir.glob("*.yaml"))
    assert len(crds) == 5
    for path in crds:
        crd = yaml.safe_load(path.read_text())
        version = crd["spec"]["versions"][0]
        assert version["subresources"].get("status") == {}, path.name
        schema = version["schema"]["openAPIV3Schema"]["properties"]["status"]
        conditions = schema["properties"]["conditions"]
        assert conditions["x-kubernetes-list-type"] == "map", path.name
        assert conditions["x-kubernetes-list-map-keys"] == ["type"], path.name
        item = conditions["items"]
        assert item["properties"]["status"]["enum"] == ["True", "False", "Unknown"]
        assert "lastTransitionTime" in item["required"]


def test_gateway_config_includes_only_tenant_granted_published_models():
    gateway = {
        "metadata": {"name": "shared", "namespace": "aibutler-system"},
        "spec": {
            "models": [
                {
                    "name": "chat-alpha",
                    "kind": "llm",
                    "protocol": "openai-v1",
                    "serviceRef": "models/mock-chat",
                    "providerModel": "mock-chat",
                },
                {
                    "name": "chat-beta",
                    "kind": "llm",
                    "protocol": "openai-v1",
                    "serviceRef": "models/other-chat",
                    "providerModel": "other-chat",
                },
            ]
        },
    }
    tenants = [
        {
            "metadata": {"name": "tenant-a"},
            "spec": {
                "enabled": True,
                "modelGrants": [
                    {"name": "chat-alpha", "modelServiceRef": "models/mock-chat", "enabled": True}
                ],
            },
        },
        {
            "metadata": {"name": "tenant-b"},
            "spec": {
                "enabled": False,
                "modelGrants": [
                    {"name": "chat-beta", "modelServiceRef": "models/other-chat", "enabled": True}
                ],
            },
        },
    ]
    _, litellm_text, revision = build_gateway_configs(
        gateway,
        tenants,
        {"chat-alpha": "http://mock-chat-predictor.models.svc.cluster.local/v1"},
    )
    config = yaml.safe_load(litellm_text)
    assert [entry["model_name"] for entry in config["model_list"]] == ["chat-alpha"]
    assert config["general_settings"]["disable_spend_logs"] is False
    assert config["general_settings"]["database_url"] == "os.environ/DATABASE_URL"
    assert revision


def test_terminating_tenant_is_not_published():
    gateway = {
        "metadata": {"name": "shared", "namespace": "aibutler-system"},
        "spec": {
            "models": [
                {
                    "name": "chat-alpha",
                    "kind": "llm",
                    "protocol": "openai-v1",
                    "serviceRef": "models/mock-chat",
                    "providerModel": "mock-chat",
                }
            ]
        },
    }
    tenants = [
        {
            "metadata": {"name": "tenant-a", "deletionTimestamp": "2026-01-01T00:00:00Z"},
            "spec": {
                "enabled": True,
                "modelGrants": [
                    {"name": "chat-alpha", "modelServiceRef": "models/mock-chat", "enabled": True}
                ],
            },
        }
    ]
    _, litellm_text, _ = build_gateway_configs(
        gateway,
        tenants,
        {"chat-alpha": "http://mock-chat.models.svc.cluster.local/v1"},
    )
    assert yaml.safe_load(litellm_text)["model_list"] == []


def test_gateway_rejects_grant_that_does_not_match_published_model_service():
    gateway = {
        "metadata": {"name": "shared", "namespace": "aibutler-system"},
        "spec": {
            "models": [
                {
                    "name": "chat-alpha",
                    "kind": "llm",
                    "protocol": "openai-v1",
                    "serviceRef": "models/mock-chat",
                }
            ]
        },
    }
    tenants = [
        {
            "metadata": {"name": "tenant-a"},
            "spec": {
                "enabled": True,
                "modelGrants": [
                    {"name": "chat-alpha", "modelServiceRef": "models/other-chat", "enabled": True}
                ],
            },
        }
    ]
    with pytest.raises(ValueError, match="reference does not match"):
        build_gateway_configs(gateway, tenants, {"chat-alpha": "http://mock:80/v1"})


def test_exact_gateway_routes_put_discovery_before_llm_prefix():
    routes = build_envoy_routes({"chat-alpha": {"kind": "llm", "protocol": "openai-v1"}})
    assert routes[0]["match"]["path"] == "/v1/models"
    assert routes[0]["route"]["cluster"] == "gateway_auth"
    assert routes[1]["match"]["prefix"] == "/v1/"
    assert routes[1]["route"]["cluster"] == "litellm"


def test_gateway_bundle_routes_custom_service_to_its_own_cluster():
    gateway = {
        "metadata": {"name": "shared", "namespace": "aibutler-system"},
        "spec": {
            "models": [
                {
                    "name": "mobilenet-classifier",
                    "kind": "custom",
                    "protocol": "http-json-v1",
                    "serviceRef": "models/mobilenet",
                    "customPath": "/v1/predict",
                }
            ]
        },
    }
    tenants = [
        {
            "metadata": {"name": "team-a"},
            "spec": {
                "enabled": True,
                "modelGrants": [
                    {
                        "name": "mobilenet-classifier",
                        "modelServiceRef": "models/mobilenet",
                        "enabled": True,
                    }
                ],
            },
        }
    ]
    envoy, litellm, revision = build_gateway_bundle(
        gateway,
        tenants,
        {"mobilenet-classifier": "http://mobilenet.models.svc.cluster.local:8080"},
        {},
    )
    routes = envoy["static_resources"]["listeners"][0]["filter_chains"][0]["filters"][0][
        "typed_config"
    ]["route_config"]["virtual_hosts"][0]["routes"]
    assert routes[0]["match"]["prefix"] == "/custom/mobilenet-classifier"
    assert routes[0]["route"]["cluster"] == "custom_mobilenet_classifier"
    clusters = envoy["static_resources"]["clusters"]
    custom_cluster = next(
        cluster for cluster in clusters if cluster["name"] == "custom_mobilenet_classifier"
    )
    assert (
        custom_cluster["load_assignment"]["endpoints"][0]["lb_endpoints"][0]["endpoint"]["address"][
            "socket_address"
        ]["port_value"]
        == 8080
    )
    assert litellm["model_list"] == []
    assert revision


def test_gateway_config_revision_is_stable_and_changes_with_grants():
    gateway = {
        "metadata": {"name": "shared", "namespace": "aibutler-system"},
        "spec": {
            "models": [
                {
                    "name": "chat-alpha",
                    "kind": "llm",
                    "protocol": "openai-v1",
                    "serviceRef": "models/mock-chat",
                    "providerModel": "mock-chat",
                }
            ]
        },
    }
    base_tenant = {
        "metadata": {"name": "team-a"},
        "spec": {
            "enabled": True,
            "modelGrants": [
                {"name": "chat-alpha", "modelServiceRef": "models/mock-chat", "enabled": True}
            ],
        },
    }
    args = (
        gateway,
        [base_tenant],
        {"chat-alpha": "http://mock-chat.models.svc.cluster.local:80/v1"},
        {},
    )
    _, _, first = build_gateway_bundle(*args)
    _, _, stable = build_gateway_bundle(*args)
    revoked = {**base_tenant, "spec": {"enabled": True, "modelGrants": []}}
    _, config, second = build_gateway_bundle(gateway, [revoked], args[2], args[3])
    assert first == stable
    assert first != second
    assert config["model_list"] == []


def test_invalid_provider_reference_is_rejected_without_config_output():
    gateway = {
        "metadata": {"name": "shared", "namespace": "aibutler-system"},
        "spec": {
            "models": [
                {"name": "online", "kind": "llm", "protocol": "openai-v1", "providerRef": "missing"}
            ]
        },
    }
    tenants = [
        {
            "metadata": {"name": "team-a"},
            "spec": {
                "enabled": True,
                "modelGrants": [{"name": "online", "externalProviderAllowed": True}],
            },
        }
    ]
    with pytest.raises(ValueError, match="unknown provider"):
        build_gateway_bundle(gateway, tenants, {}, {})


def test_model_service_not_found_reports_not_ready():
    api = Mock()
    api.get_namespaced_custom_object.side_effect = ApiException(status=404)
    assert model_service_readiness("model", "tenant-a", api) == {
        "ready": False,
        "inferenceService": "model",
        "reason": "InferenceServiceNotFound",
        "message": "The managed KServe InferenceService is missing.",
        "conditionStatus": "False",
    }


def test_model_service_readiness_propagates_kserve_failure_reason_and_message():
    api = Mock()
    api.get_namespaced_custom_object.return_value = {
        "status": {
            "conditions": [
                {
                    "type": "Ready",
                    "status": "False",
                    "reason": "RevisionFailed",
                    "message": "Predictor did not become ready",
                }
            ]
        }
    }
    result = model_service_readiness("model", "tenant-a", api)
    assert result["ready"] is False
    assert result["reason"] == "RevisionFailed"
    assert result["message"] == "Predictor did not become ready"
    assert result["conditionStatus"] == "False"


def test_gateway_resolver_skips_disabled_catalog_model_and_unready_service():
    gateway = {
        "spec": {
            "models": [
                {
                    "name": "chat-local",
                    "enabled": False,
                    "protocol": "openai-v1",
                    "serviceRef": "models/local",
                },
                {
                    "name": "chat-not-ready",
                    "enabled": True,
                    "protocol": "openai-v1",
                    "serviceRef": "models/pending",
                },
            ]
        }
    }
    custom_api = Mock()
    custom_api.list_namespaced_custom_object.return_value = {
        "items": [
            {"metadata": {"name": "pending"}, "spec": {"enabled": True, "protocol": "openai-v1"}}
        ]
    }
    custom_api.get_namespaced_custom_object.return_value = {
        "status": {"conditions": [{"type": "Ready", "status": "False"}]}
    }
    assert resolve_gateway_services(gateway, custom_api) == {}
    custom_api.get_namespaced_custom_object.assert_called_once()


def test_gateway_resolver_skips_terminating_inferenceservice():
    gateway = {
        "spec": {
            "models": [
                {
                    "name": "chat-local",
                    "enabled": True,
                    "protocol": "openai-v1",
                    "serviceRef": "models/local",
                }
            ]
        }
    }
    custom_api = Mock()
    custom_api.get_namespaced_custom_object.return_value = {
        "metadata": {"deletionTimestamp": "2026-01-01T00:00:00Z"},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }
    assert resolve_gateway_services(gateway, custom_api) == {}


def test_model_service_creates_role_only_for_authorized_members():
    desired = desired_tenant_resources(
        "team-a",
        {"members": [{"principalId": "dev-1", "role": "model-developer"}]},
    )
    assert desired["model_developer_binding"]["subjects"] == [
        {"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "dev-1"}
    ]


def test_publish_gateway_config_writes_versioned_config_before_rollout(monkeypatch):
    import kmaas.operator as operator

    monkeypatch.setattr(operator, "wait_for_gateway_rollout", lambda *args, **kwargs: None)
    core = Mock()
    core.read_namespaced_config_map.side_effect = ApiException(status=404)
    apps = Mock()
    deployment = Mock()
    deployment.spec.template.metadata.annotations = {}
    deployment.spec.template.spec.volumes = []
    deployment.spec.template.spec.containers = [Mock(volume_mounts=[], env=[])]
    apps.read_namespaced_deployment.return_value = deployment
    publish_gateway_config(
        "aibutler-system", "envoy: {}", "model_list: []", "abc123", core, apps, {"spec": {}}
    )
    assert [call.args[0] for call in core.create_namespaced_config_map.call_args_list] == [
        "aibutler-system",
        "aibutler-system",
    ]
    names = [
        call.args[1]["metadata"]["name"]
        for call in core.create_namespaced_config_map.call_args_list
    ]
    assert names == ["envoy-config-abc123", "litellm-config-abc123"]
    assert apps.patch_namespaced_deployment.call_count == 2
    assert [
        env.name
        for env in apps.patch_namespaced_deployment.call_args_list[1]
        .args[2]
        .spec.template.spec.containers[0]
        .env
        if env.name.startswith("AIBUTLER_PROVIDER_")
    ] == []
    litellm_env = (
        apps.patch_namespaced_deployment.call_args_list[1]
        .args[2]
        .spec.template.spec.containers[0]
        .env
    )
    assert next(env.value for env in litellm_env if env.name == "DISABLE_SCHEMA_UPDATE") == "true"
    assert all(
        "aibutler.dev/config-revision" in call.args[2].spec.template.metadata.annotations
        for call in apps.patch_namespaced_deployment.call_args_list
    )


def test_publish_gateway_config_rolls_back_first_deployment_if_second_patch_fails(monkeypatch):
    import kmaas.operator as operator

    monkeypatch.setattr(
        operator,
        "wait_for_gateway_rollout",
        lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("activation timeout")),
    )
    core = Mock()
    core.read_namespaced_config_map.side_effect = ApiException(status=404)
    apps = Mock()
    original = []
    for _ in range(2):
        deployment = Mock()
        deployment.metadata.resource_version = "1"
        deployment.spec.template.metadata.annotations = {}
        deployment.spec.template.spec.volumes = []
        deployment.spec.template.spec.containers = [Mock(volume_mounts=[], env=[])]
        original.append(deployment)
    current = Mock()
    current.metadata.resource_version = "2"
    apps.read_namespaced_deployment.side_effect = [*original, *original, current]
    apps.patch_namespaced_deployment.side_effect = [None, None]
    apps.read_namespaced_deployment.side_effect = [*original, *original, current, current]
    with pytest.raises(TimeoutError, match="activation timeout"):
        publish_gateway_config(
            "aibutler-system", "envoy: {}", "model_list: []", "abc123", core, apps, {"spec": {}}
        )
    assert apps.replace_namespaced_deployment.call_count >= 1


def test_gateway_rollout_waits_for_both_deployments():
    apps = Mock()
    deployments = []
    for _ in range(2):
        deployment = Mock()
        deployment.spec.template.metadata.annotations = {"aibutler.dev/config-revision": "r1"}
        deployment.spec.replicas = 1
        deployment.status.updated_replicas = 1
        deployment.status.available_replicas = 1
        deployments.append(deployment)
    apps.read_namespaced_deployment.side_effect = deployments
    wait_for_gateway_rollout(apps, "aibutler-system", "r1", timeout_seconds=1)
    assert apps.read_namespaced_deployment.call_count == 2


def test_gateway_rollout_times_out_if_one_deployment_is_not_ready():
    apps = Mock()
    ready = Mock()
    ready.spec.template.metadata.annotations = {"aibutler.dev/config-revision": "r1"}
    ready.spec.replicas = 1
    ready.status.updated_replicas = 1
    ready.status.available_replicas = 1
    pending = Mock()
    pending.spec.template.metadata.annotations = {"aibutler.dev/config-revision": "r1"}
    pending.spec.replicas = 1
    pending.status.updated_replicas = 0
    pending.status.available_replicas = 0
    apps.read_namespaced_deployment.side_effect = [ready, pending]
    with pytest.raises(TimeoutError):
        wait_for_gateway_rollout(apps, "aibutler-system", "r1", timeout_seconds=0)


def test_gateway_revision_active_rejects_old_ready_replica():
    apps = Mock()
    old_ready = Mock()
    old_ready.spec.template.metadata.annotations = {"aibutler.dev/config-revision": "old"}
    old_ready.spec.replicas = 1
    old_ready.status.updated_replicas = 0
    old_ready.status.available_replicas = 1
    new_ready = Mock()
    new_ready.spec.template.metadata.annotations = {"aibutler.dev/config-revision": "new"}
    new_ready.spec.replicas = 1
    new_ready.status.updated_replicas = 1
    new_ready.status.available_replicas = 1
    apps.read_namespaced_deployment.side_effect = [old_ready, new_ready]
    assert gateway_revision_is_active(apps, "aibutler-system", "new") is False


def test_gateway_revision_active_requires_both_gateway_deployments():
    apps = Mock()
    ready_deployments = []
    for _ in range(2):
        deployment = Mock()
        deployment.spec.template.metadata.annotations = {"aibutler.dev/config-revision": "r1"}
        deployment.spec.replicas = 1
        deployment.status.updated_replicas = 1
        deployment.status.available_replicas = 1
        ready_deployments.append(deployment)
    apps.read_namespaced_deployment.side_effect = ready_deployments
    assert gateway_revision_is_active(apps, "aibutler-system", "r1") is True

    ready_deployments[1].spec.template.metadata.annotations = {
        "aibutler.dev/config-revision": "old"
    }
    apps.read_namespaced_deployment.side_effect = ready_deployments
    assert gateway_revision_is_active(apps, "aibutler-system", "r1") is False
