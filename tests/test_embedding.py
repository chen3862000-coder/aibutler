import numpy as np
import pytest

from model_services.embedding import mean_pool_and_normalize


def test_mean_pool_ignores_padding_and_normalizes():
    hidden = np.array(
        [
            [[1.0, 0.0], [3.0, 0.0], [100.0, 0.0]],
            [[0.0, 2.0], [0.0, 0.0], [0.0, 0.0]],
        ],
        dtype=np.float32,
    )
    mask = np.array([[1, 1, 0], [1, 0, 0]], dtype=np.int64)
    vectors = mean_pool_and_normalize(hidden, mask)
    assert vectors.shape == (2, 2)
    assert np.allclose(vectors[0], [1.0, 0.0])
    assert np.allclose(vectors[1], [0.0, 1.0])
    assert np.allclose(np.linalg.norm(vectors, axis=1), [1.0, 1.0])


def test_mean_pool_handles_empty_mask_without_dividing_by_zero():
    hidden = np.zeros((1, 2, 3), dtype=np.float32)
    mask = np.zeros((1, 2), dtype=np.int64)
    vectors = mean_pool_and_normalize(hidden, mask)
    assert np.all(np.isfinite(vectors))


@pytest.mark.integration
def test_real_model_semantic_ranking(tmp_path, monkeypatch):
    """Opt-in check against downloaded weights (set AIBUTLER_EMBEDDING_MODEL_DIR)."""
    import os

    model_dir = os.getenv("AIBUTLER_EMBEDDING_MODEL_DIR")
    if not model_dir:
        pytest.skip("AIBUTLER_EMBEDDING_MODEL_DIR not set")
    monkeypatch.setenv("EMBEDDING_MODEL_PATH", f"{model_dir}/onnx/model_qint8_arm64.onnx")
    monkeypatch.setenv("EMBEDDING_TOKENIZER_PATH", f"{model_dir}/tokenizer.json")

    from fastapi.testclient import TestClient

    from model_services.embedding import app

    with TestClient(app) as client:
        response = client.post(
            "/v1/embeddings",
            json={
                "input": [
                    "A man is playing a guitar.",
                    "A person plays the guitar.",
                    "The stock market fell sharply today.",
                ]
            },
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["usage"]["prompt_tokens"] > 0
    vectors = [np.array(item["embedding"]) for item in payload["data"]]
    assert len(vectors[0]) == 384
    assert np.isclose(np.linalg.norm(vectors[0]), 1.0, atol=1e-4)
    assert float(vectors[0] @ vectors[1]) > float(vectors[0] @ vectors[2])
