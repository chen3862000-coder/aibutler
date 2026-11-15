import json

from fastapi.testclient import TestClient

from kmaas.gateway_auth import create_app


def test_authz_rejects_missing_or_invalid_credentials(monkeypatch):
    monkeypatch.setenv("AIBUTLER_CLIENT_TOKENS", "{}")
    client = TestClient(create_app())
    response = client.post("/v1/authz/v1/chat/completions", json={"model": "chat-local"})
    assert response.status_code == 403


def test_authz_derives_tenant_and_replaces_client_key(monkeypatch):
    monkeypatch.setenv(
        "AIBUTLER_CLIENT_TOKENS",
        json.dumps(
            {
                "client-secret": {
                    "tenant_id": "team-a",
                    "principal_id": "app-1",
                    "allowed_models": ["chat-local"],
                }
            }
        ),
    )
    monkeypatch.setenv("LITELLM_MASTER_KEY", "internal-litellm-key")
    client = TestClient(create_app())
    response = client.post(
        "/v1/authz/v1/chat/completions",
        headers={"authorization": "Bearer client-secret", "x-aibutler-logical-model": "chat-local"},
        json={"model": "chat-local", "messages": []},
    )
    assert response.status_code == 200
    assert response.headers["x-aibutler-tenant-id"] == "team-a"
    assert response.headers["x-aibutler-principal-id"] == "app-1"
    assert response.headers["authorization"] == "Bearer internal-litellm-key"


def test_authz_does_not_trust_tenant_header(monkeypatch):
    monkeypatch.setenv(
        "AIBUTLER_CLIENT_TOKENS",
        json.dumps(
            {
                "client-secret": {
                    "tenant_id": "team-a",
                    "principal_id": "app-1",
                    "allowed_models": ["chat-local"],
                }
            }
        ),
    )
    monkeypatch.setenv("LITELLM_MASTER_KEY", "internal-litellm-key")
    client = TestClient(create_app())
    response = client.post(
        "/v1/authz/v1/chat/completions",
        headers={
            "authorization": "Bearer client-secret",
            "x-aibutler-tenant-id": "team-b",
            "x-aibutler-logical-model": "chat-local",
        },
        json={"model": "chat-local"},
    )
    assert response.headers["x-aibutler-tenant-id"] == "team-a"


def test_authz_denies_unassigned_model(monkeypatch):
    monkeypatch.setenv(
        "AIBUTLER_CLIENT_TOKENS",
        json.dumps(
            {
                "client-secret": {
                    "tenant_id": "team-a",
                    "principal_id": "app-1",
                    "allowed_models": ["chat-private"],
                }
            }
        ),
    )
    client = TestClient(create_app())
    response = client.post(
        "/v1/authz/v1/chat/completions",
        headers={
            "authorization": "Bearer client-secret",
            "x-aibutler-logical-model": "chat-online",
        },
        json={"model": "chat-online"},
    )
    assert response.status_code == 403


def test_authz_custom_route_checks_model_capability(monkeypatch):
    monkeypatch.setenv(
        "AIBUTLER_CLIENT_TOKENS",
        json.dumps(
            {
                "client-secret": {
                    "tenant_id": "team-a",
                    "principal_id": "app-1",
                    "allowed_models": ["mobilenet-classifier"],
                }
            }
        ),
    )
    client = TestClient(create_app())
    response = client.post(
        "/v1/authz/custom/mobilenet-classifier",
        headers={"authorization": "Bearer client-secret"},
        json={"image_base64": "AA=="},
    )
    assert response.status_code == 200
    assert "authorization" not in response.headers


def test_authz_ignores_spoofed_original_path_header(monkeypatch):
    monkeypatch.setenv(
        "AIBUTLER_CLIENT_TOKENS",
        json.dumps(
            {
                "client-secret": {
                    "tenant_id": "team-a",
                    "principal_id": "app-1",
                    "allowed_models": ["chat-local"],
                }
            }
        ),
    )
    client = TestClient(create_app())
    response = client.post(
        "/v1/authz/custom/mobilenet-classifier",
        headers={
            "authorization": "Bearer client-secret",
            "x-envoy-original-path": "/v1/chat/completions",
        },
        json={"image_base64": "AA=="},
    )
    assert response.status_code == 403
