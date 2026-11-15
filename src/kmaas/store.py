from __future__ import annotations

import copy
import os
from typing import Any, Protocol

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

GROUP = "kmaas.aibutler.dev"
VERSION = "v1alpha1"
PLURAL = "tenants"


class TenantStore(Protocol):
    def list(self) -> list[dict[str, Any]]: ...

    def get(self, name: str) -> dict[str, Any] | None: ...

    def create(self, resource: dict[str, Any]) -> dict[str, Any]: ...

    def replace(self, name: str, resource: dict[str, Any]) -> dict[str, Any] | None: ...

    def delete(self, name: str) -> bool: ...

    def list_model_services(self, namespace: str) -> list[dict[str, Any]]: ...

    def get_model_service(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    def create_model_service(self, namespace: str, resource: dict[str, Any]) -> dict[str, Any]: ...

    def replace_model_service(
        self, namespace: str, name: str, resource: dict[str, Any]
    ) -> dict[str, Any] | None: ...

    def delete_model_service(self, namespace: str, name: str) -> bool: ...


class MemoryTenantStore:
    """Test/local API store. Cluster deployments use KubernetesTenantStore."""

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self._model_services: dict[tuple[str, str], dict[str, Any]] = {}

    def list(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(self._items.values()))

    def get(self, name: str) -> dict[str, Any] | None:
        item = self._items.get(name)
        return copy.deepcopy(item) if item else None

    def create(self, resource: dict[str, Any]) -> dict[str, Any]:
        name = resource["metadata"]["name"]
        if name in self._items:
            raise FileExistsError(name)
        resource = copy.deepcopy(resource)
        resource["metadata"]["resourceVersion"] = "1"
        self._items[name] = resource
        return copy.deepcopy(resource)

    def replace(self, name: str, resource: dict[str, Any]) -> dict[str, Any] | None:
        if name not in self._items:
            return None
        current = int(self._items[name]["metadata"].get("resourceVersion", "1")) + 1
        resource = copy.deepcopy(resource)
        resource["metadata"]["resourceVersion"] = str(current)
        self._items[name] = resource
        return copy.deepcopy(resource)

    def delete(self, name: str) -> bool:
        return self._items.pop(name, None) is not None

    def list_model_services(self, namespace: str) -> list[dict[str, Any]]:
        return copy.deepcopy(
            [
                item
                for (item_namespace, _), item in self._model_services.items()
                if item_namespace == namespace
            ]
        )

    def get_model_service(self, namespace: str, name: str) -> dict[str, Any] | None:
        item = self._model_services.get((namespace, name))
        return copy.deepcopy(item) if item else None

    def create_model_service(self, namespace: str, resource: dict[str, Any]) -> dict[str, Any]:
        name = resource["metadata"]["name"]
        key = (namespace, name)
        if key in self._model_services:
            raise FileExistsError(name)
        resource = copy.deepcopy(resource)
        resource["metadata"]["resourceVersion"] = "1"
        self._model_services[key] = resource
        return copy.deepcopy(resource)

    def replace_model_service(
        self, namespace: str, name: str, resource: dict[str, Any]
    ) -> dict[str, Any] | None:
        key = (namespace, name)
        if key not in self._model_services:
            return None
        version = int(self._model_services[key]["metadata"].get("resourceVersion", "1")) + 1
        resource = copy.deepcopy(resource)
        resource["metadata"]["resourceVersion"] = str(version)
        self._model_services[key] = resource
        return copy.deepcopy(resource)

    def delete_model_service(self, namespace: str, name: str) -> bool:
        return self._model_services.pop((namespace, name), None) is not None


class KubernetesTenantStore:
    def __init__(self) -> None:
        if os.getenv("KUBERNETES_SERVICE_HOST"):
            config.load_incluster_config()
        else:
            config.load_kube_config()
        self.api = client.CustomObjectsApi()

    def list(self) -> list[dict[str, Any]]:
        result = self.api.list_cluster_custom_object(GROUP, VERSION, PLURAL)
        return result.get("items", [])

    def get(self, name: str) -> dict[str, Any] | None:
        try:
            return self.api.get_cluster_custom_object(GROUP, VERSION, PLURAL, name)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def create(self, resource: dict[str, Any]) -> dict[str, Any]:
        return self.api.create_cluster_custom_object(GROUP, VERSION, PLURAL, resource)

    def replace(self, name: str, resource: dict[str, Any]) -> dict[str, Any] | None:
        try:
            existing = self.get(name)
            if existing is None:
                return None
            resource["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
            return self.api.replace_cluster_custom_object(GROUP, VERSION, PLURAL, name, resource)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def delete(self, name: str) -> bool:
        try:
            self.api.delete_cluster_custom_object(GROUP, VERSION, PLURAL, name)
            return True
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise

    def list_model_services(self, namespace: str) -> list[dict[str, Any]]:
        result = self.api.list_namespaced_custom_object(GROUP, VERSION, namespace, "modelservices")
        return result.get("items", [])

    def get_model_service(self, namespace: str, name: str) -> dict[str, Any] | None:
        try:
            return self.api.get_namespaced_custom_object(
                GROUP, VERSION, namespace, "modelservices", name
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def create_model_service(self, namespace: str, resource: dict[str, Any]) -> dict[str, Any]:
        return self.api.create_namespaced_custom_object(
            GROUP, VERSION, namespace, "modelservices", resource
        )

    def replace_model_service(
        self, namespace: str, name: str, resource: dict[str, Any]
    ) -> dict[str, Any] | None:
        try:
            existing = self.get_model_service(namespace, name)
            if existing is None:
                return None
            resource["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
            return self.api.replace_namespaced_custom_object(
                GROUP, VERSION, namespace, "modelservices", name, resource
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def delete_model_service(self, namespace: str, name: str) -> bool:
        try:
            self.api.delete_namespaced_custom_object(
                GROUP, VERSION, namespace, "modelservices", name
            )
            return True
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise


def configured_store() -> TenantStore:
    if os.getenv("KMAAS_STORE", "kubernetes") == "memory":
        return MemoryTenantStore()
    return KubernetesTenantStore()
