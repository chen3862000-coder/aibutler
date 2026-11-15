import base64
import io

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from model_services.demo_api import app, preprocess_image


def test_embedding_endpoint_returns_normalized_fixed_dimension_vectors():
    client = TestClient(app)
    response = client.post("/v1/embeddings", json={"input": ["first", "second"]})
    assert response.status_code == 200
    items = response.json()["data"]
    assert len(items) == 2
    assert len(items[0]["embedding"]) == 384
    assert sum(value * value for value in items[0]["embedding"]) == pytest.approx(1.0)
    assert items[0]["embedding"] != items[1]["embedding"]


def test_empty_embedding_input_is_rejected():
    response = TestClient(app).post("/v1/embeddings", json={"input": "   "})
    assert response.status_code == 422


def test_multimodal_route_is_explicitly_a_contract_fixture():
    response = TestClient(app).post(
        "/v1/chat/completions",
        json={"model": "vision-standard", "messages": [{"role": "user", "content": "test"}]},
    )
    assert response.status_code == 200
    assert "no model inference" in response.json()["choices"][0]["message"]["content"]


def test_mobilenet_preprocessing_produces_nchw_tensor():
    image = Image.new("RGB", (40, 20), color=(255, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    tensor = preprocess_image(base64.b64encode(buffer.getvalue()).decode("ascii"))
    assert tensor.shape == (1, 3, 224, 224)
    assert tensor.dtype.name == "float32"


def test_invalid_image_is_rejected():
    with pytest.raises(HTTPException):
        preprocess_image("not-base64!")
