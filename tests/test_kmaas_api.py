from fastapi.testclient import TestClient

from kmaas.api import create_app
from kmaas.store import MemoryTenantStore


def test_admin_api_requires_token(monkeypatch):
    monkeypatch.setenv("KMAAS_ADMIN_TOKEN", "admin-secret")
    client = TestClient(create_app(MemoryTenantStore()))
    response = client.post("/v1/tenants", json={"name": "research", "display_name": "Research"})
    assert response.status_code == 403


def test_tenant_create_update_list_delete(monkeypatch):
    monkeypatch.setenv("KMAAS_ADMIN_TOKEN", "admin-secret")
    client = TestClient(create_app(MemoryTenantStore()))
    headers = {"authorization": "Bearer admin-secret"}
    created = client.post(
        "/v1/tenants",
        headers=headers,
        json={"name": "research", "display_name": "Research", "allowed_models": ["chat-local"]},
    )
    assert created.status_code == 201
    assert created.json()["metadata"]["name"] == "research"
    assert created.json()["spec"]["displayName"] == "Research"
    assert created.json()["spec"]["allowedModels"] == ["chat-local"]

    listed = client.get("/v1/tenants", headers=headers)
    assert len(listed.json()["items"]) == 1

    updated = client.put(
        "/v1/tenants/research",
        headers=headers,
        json={"display_name": "Research Updated", "enabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["spec"]["displayName"] == "Research Updated"
    assert updated.json()["metadata"]["resourceVersion"] == "2"

    deleted = client.delete("/v1/tenants/research", headers=headers)
    assert deleted.status_code == 204
    assert client.get("/v1/tenants/research", headers=headers).status_code == 404


def test_duplicate_tenant_returns_conflict(monkeypatch):
    monkeypatch.setenv("KMAAS_ADMIN_TOKEN", "admin-secret")
    client = TestClient(create_app(MemoryTenantStore()))
    headers = {"authorization": "Bearer admin-secret"}
    payload = {"name": "research", "display_name": "Research"}
    assert client.post("/v1/tenants", headers=headers, json=payload).status_code == 201
    assert client.post("/v1/tenants", headers=headers, json=payload).status_code == 409


def test_model_service_api_is_tenant_scoped_and_checks_model_authorization(monkeypatch):
    monkeypatch.setenv("KMAAS_ADMIN_TOKEN", "admin-secret")
    store = MemoryTenantStore()
    client = TestClient(create_app(store))
    headers = {"authorization": "Bearer admin-secret"}
    client.post(
        "/v1/tenants",
        headers=headers,
        json={"name": "research", "display_name": "Research", "allowed_models": ["chat-local"]},
    )
    forbidden = client.post(
        "/v1/tenants/research/model-services",
        headers=headers,
        json={
            "model_name": "unapproved",
            "runtime": "custom",
            "protocol": "http-json-v1",
            "image": "example/model:1",
            "port": 8080,
        },
    )
    assert forbidden.status_code == 403

    payload = {
        "model_name": "chat-local",
        "runtime": "custom",
        "protocol": "openai-v1",
        "image": "aibutler/kmaas:dev",
        "port": 8080,
        "command": ["uvicorn", "model:app"],
    }
    created = client.post("/v1/tenants/research/model-services", headers=headers, json=payload)
    assert created.status_code == 201
    assert created.json()["metadata"]["namespace"] == "tenant-research"
    listed = client.get("/v1/tenants/research/model-services", headers=headers)
    assert len(listed.json()["items"]) == 1
    updated = client.put(
        "/v1/tenants/research/model-services/chat-local",
        headers=headers,
        json={**payload, "version": "2"},
    )
    assert updated.status_code == 200
    assert updated.json()["spec"]["version"] == "2"
    assert (
        client.delete("/v1/tenants/research/model-services/chat-local", headers=headers).status_code
        == 204
    )


def test_pricing_requires_admin_and_is_versioned(monkeypatch):
    monkeypatch.setenv("KMAAS_ADMIN_TOKEN", "admin-secret")
    monkeypatch.delenv("SPEND_REDIS_URL", raising=False)
    client = TestClient(create_app(MemoryTenantStore()))
    payload = {
        "logicalModel": "chat-marketing",
        "inputPerMillion": 1.5,
        "outputPerMillion": 2.5,
        "rateVersion": "test-v1",
    }
    assert client.post("/v1/pricing", json=payload).status_code == 403
    created = client.post(
        "/v1/pricing", json=payload, headers={"authorization": "Bearer admin-secret"}
    )
    assert created.status_code == 200
    assert created.json()["rateVersion"] == "test-v1"


def test_adjustment_and_export_are_tenant_scoped(monkeypatch):
    monkeypatch.setenv("KMAAS_ADMIN_TOKEN", "admin-secret")
    monkeypatch.delenv("SPEND_REDIS_URL", raising=False)
    client = TestClient(create_app(MemoryTenantStore()))
    headers = {"authorization": "Bearer admin-secret"}
    client.post(
        "/v1/tenants", headers=headers, json={"name": "marketing", "display_name": "Marketing"}
    )
    adjustment = client.post(
        "/v1/tenants/marketing/adjustments",
        headers=headers,
        json={"amountUsd": 12.5, "reason": "GPU pool charge", "category": "gpu-capacity"},
    )
    assert adjustment.status_code == 200
    assert adjustment.json()["tenantId"] == "marketing"

    usage = client.get("/v1/tenants/marketing/usage", headers=headers)
    assert usage.json()["adjustmentsUsd"] == 12.5

    export = client.get("/v1/tenants/marketing/usage/export", headers=headers)
    assert export.status_code == 200
    assert export.headers["content-type"].startswith("text/csv")
    assert "eventId" in export.text
