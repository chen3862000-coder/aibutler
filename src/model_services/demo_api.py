from __future__ import annotations

import base64
import hashlib
import io
import os
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

try:
    import numpy as np
    import onnxruntime as ort
    from PIL import Image
except ImportError:  # Optional until the vision extra is installed.
    np = None
    ort = None
    Image = None

app = FastAPI(title="AIButler Model Capability Examples")
EMBEDDING_DIMENSIONS = 384
MOBILENET_MODEL_PATH = os.getenv("MOBILENET_MODEL_PATH", "/models/mobilenet-v2.onnx")
_onnx_session = None


class EmbeddingRequest(BaseModel):
    input: str | list[str] | list[int] | list[list[int]]
    model: str = "embedding-default"


class ChatRequest(BaseModel):
    model: str = "vision-standard"
    messages: list[dict[str, Any]] = Field(min_length=1)
    max_tokens: int = Field(default=128, ge=1, le=2048)


class ClassificationRequest(BaseModel):
    model: str = "mobilenet-classifier"
    image_base64: str


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, str]:
    return {"status": "ready", "mode": "demo"}


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {"id": "chat-kserve-demo", "object": "model", "owned_by": "aibutler"},
            {"id": "embedding-default", "object": "model", "owned_by": "aibutler"},
            {"id": "vision-standard", "object": "model", "owned_by": "aibutler"},
        ],
    }


def _demo_embedding(text: str) -> list[float]:
    """Deterministic normalized test vector, not a semantic embedding model."""
    values = []
    seed = text.encode("utf-8")
    for index in range(EMBEDDING_DIMENSIONS):
        digest = hashlib.sha256(seed + index.to_bytes(4, "big")).digest()
        values.append((int.from_bytes(digest[:4], "big") / 2**31) - 1)
    norm = sum(value * value for value in values) ** 0.5 or 1
    return [value / norm for value in values]


@app.post("/v1/embeddings")
async def embeddings(payload: EmbeddingRequest) -> dict[str, Any]:
    inputs = payload.input if isinstance(payload.input, list) else [payload.input]
    if not inputs or any(not isinstance(item, str) or not item.strip() for item in inputs):
        raise HTTPException(status_code=422, detail="input must contain non-empty text")
    data = [
        {"object": "embedding", "index": index, "embedding": _demo_embedding(text)}
        for index, text in enumerate(inputs)
    ]
    return {
        "object": "list",
        "data": data,
        "model": payload.model,
        "usage": {"prompt_tokens": 0, "total_tokens": 0, "source": "not-available"},
    }


@app.post("/v1/chat/completions")
@app.post("/v1/completions")
async def multimodal_contract(payload: ChatRequest) -> dict[str, Any]:
    """Contract fixture only; it does not perform vision inference."""
    return {
        "id": "chatcmpl-aibutler-demo",
        "object": "chat.completion",
        "model": payload.model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Multimodal contract fixture; no model inference was performed.",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _load_onnx_session():
    global _onnx_session
    if ort is None:
        raise HTTPException(status_code=503, detail="Install the optional vision dependencies")
    if not os.path.isfile(MOBILENET_MODEL_PATH):
        raise HTTPException(status_code=503, detail="MobileNet ONNX model file is not installed")
    if _onnx_session is None:
        _onnx_session = ort.InferenceSession(
            MOBILENET_MODEL_PATH, providers=["CPUExecutionProvider"]
        )
    return _onnx_session


def preprocess_image(image_base64: str):
    if Image is None or np is None:
        raise HTTPException(status_code=503, detail="Install the optional vision dependencies")
    try:
        raw = base64.b64decode(image_base64, validate=True)
        image = Image.open(io.BytesIO(raw)).convert("RGB").resize((224, 224))
    except Exception as exc:
        raise HTTPException(
            status_code=422, detail="image_base64 must contain a valid image"
        ) from exc
    array = np.asarray(image, dtype=np.float32) / 255.0
    array = (array - 0.5) / 0.5
    return np.expand_dims(np.transpose(array, (2, 0, 1)), axis=0)


@app.post("/v1/predict")
async def classify(payload: ClassificationRequest) -> dict[str, Any]:
    session = _load_onnx_session()
    tensor = preprocess_image(payload.image_base64)
    outputs = session.run(None, {session.get_inputs()[0].name: tensor})
    scores = np.asarray(outputs[0]).reshape(-1)
    best = int(scores.argmax())
    return {
        "class_id": best,
        "score": float(scores[best]),
        "usage": {"unit": "requests", "count": 1, "source": "model-reported"},
    }
