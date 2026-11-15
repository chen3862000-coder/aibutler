from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from typing import Any

import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from tokenizers import Tokenizer

MODEL_PATH = os.getenv("EMBEDDING_MODEL_PATH", "/models/model_qint8_arm64.onnx")
TOKENIZER_PATH = os.getenv("EMBEDDING_TOKENIZER_PATH", "/models/tokenizer.json")
MODEL_ID = os.getenv("EMBEDDING_MODEL_ID", "sentence-transformers/all-MiniLM-L6-v2")
MAX_LENGTH = int(os.getenv("EMBEDDING_MAX_LENGTH", "256"))
MAX_BATCH = int(os.getenv("EMBEDDING_MAX_BATCH", "32"))
DIMENSIONS = 384

@asynccontextmanager
async def lifespan(_: FastAPI):
    load_model()
    yield


app = FastAPI(title="AIButler MiniLM Embedding Service", lifespan=lifespan)

_lock = threading.Lock()
_session: ort.InferenceSession | None = None
_tokenizer: Tokenizer | None = None
_load_error: str | None = None


class EmbeddingRequest(BaseModel):
    input: str | list[str]
    model: str = MODEL_ID


def _pad_id(tokenizer: Tokenizer) -> int:
    for token in ("[PAD]", "<pad>"):
        index = tokenizer.token_to_id(token)
        if index is not None:
            return index
    return 0


def load_model() -> None:
    """Load the tokenizer and ONNX session and record any load error for readiness."""
    global _session, _tokenizer, _load_error
    model_path = os.getenv("EMBEDDING_MODEL_PATH", MODEL_PATH)
    tokenizer_path = os.getenv("EMBEDDING_TOKENIZER_PATH", TOKENIZER_PATH)
    try:
        # Read in Python and parse from memory: the Rust loader's direct file
        # open is not reliable for external volumes / worker threads.
        with open(tokenizer_path, "rb") as handle:
            tokenizer = Tokenizer.from_str(handle.read().decode("utf-8"))
        tokenizer.enable_truncation(max_length=MAX_LENGTH)
        tokenizer.enable_padding(pad_id=_pad_id(tokenizer), pad_token="[PAD]")
        session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        with _lock:
            _tokenizer = tokenizer
            _session = session
            _load_error = None
    except Exception as exc:  # pragma: no cover - startup path
        with _lock:
            _load_error = str(exc)
        raise


def is_ready() -> bool:
    with _lock:
        return _session is not None and _tokenizer is not None


def mean_pool_and_normalize(hidden: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Masked mean pooling followed by L2 normalization.

    Matches sentence-transformers pooling: padding tokens are excluded from the
    average, and vectors are unit length for cosine similarity.
    """
    mask_f = mask.astype(np.float32)[..., None]
    summed = (hidden * mask_f).sum(axis=1)
    counts = np.clip(mask_f.sum(axis=1), 1e-9, None)
    pooled = summed / counts
    norms = np.linalg.norm(pooled, axis=1, keepdims=True)
    return pooled / np.clip(norms, 1e-12, None)


def embed_texts(texts: list[str]) -> tuple[list[list[float]], int]:
    """Run tokenization and ONNX inference, returning vectors and the token count used for billing.
    """
    with _lock:
        session = _session
        tokenizer = _tokenizer
    if session is None or tokenizer is None:
        raise RuntimeError("embedding model is not loaded")
    encodings = tokenizer.encode_batch(texts)
    input_ids = np.array([item.ids for item in encodings], dtype=np.int64)
    attention_mask = np.array([item.attention_mask for item in encodings], dtype=np.int64)
    feeds: dict[str, np.ndarray] = {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
    }
    input_names = {item.name for item in session.get_inputs()}
    if "token_type_ids" in input_names:
        feeds["token_type_ids"] = np.zeros_like(input_ids)
    outputs = session.run(None, feeds)
    hidden = np.asarray(outputs[0])
    vectors = mean_pool_and_normalize(hidden, attention_mask)
    return vectors.astype(np.float32).tolist(), int(attention_mask.sum())


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, str]:
    if not is_ready():
        raise HTTPException(status_code=503, detail=_load_error or "embedding model is not loaded")
    return {"status": "ready"}


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": MODEL_ID, "object": "model"}]}


@app.post("/v1/embeddings")
def embeddings(payload: EmbeddingRequest) -> dict[str, Any]:
    texts = payload.input if isinstance(payload.input, list) else [payload.input]
    if not texts or any(not isinstance(item, str) or not item.strip() for item in texts):
        raise HTTPException(status_code=422, detail="input must contain non-empty text")
    if len(texts) > MAX_BATCH:
        raise HTTPException(status_code=413, detail=f"input exceeds max batch of {MAX_BATCH}")
    try:
        vectors, token_count = embed_texts(texts)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    data = [
        {"object": "embedding", "index": index, "embedding": vector}
        for index, vector in enumerate(vectors)
    ]
    return {
        "object": "list",
        "data": data,
        "model": MODEL_ID,
        "usage": {
            "prompt_tokens": token_count,
            "total_tokens": token_count,
            "source": "model-reported",
        },
    }
