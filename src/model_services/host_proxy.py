from __future__ import annotations

import asyncio
import os

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

HOST_MODEL_URL = os.getenv("HOST_MODEL_URL", "http://host.docker.internal:8000")
TIMEOUT_SECONDS = float(os.getenv("HOST_MODEL_TIMEOUT_SECONDS", "120"))
MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", str(8 * 1024 * 1024)))
MAX_CONCURRENCY = int(os.getenv("MAX_CONCURRENCY", "2"))
PROXY_QUEUE_TIMEOUT_SECONDS = float(os.getenv("PROXY_QUEUE_TIMEOUT_SECONDS", "1"))
_inference_slots = asyncio.Semaphore(MAX_CONCURRENCY)

app = FastAPI(title="AIButler KServe Host Runtime Proxy")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


def _host_auth_headers() -> dict[str, str]:
    host_api_key = os.getenv("HOST_MODEL_API_KEY", "")
    return {"authorization": f"Bearer {host_api_key}"} if host_api_key else {}


@app.get("/readyz")
async def readyz() -> dict[str, str]:
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            response = await client.get(f"{HOST_MODEL_URL}/v1/models", headers=_host_auth_headers())
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Host model runtime is not reachable") from exc
    return {"status": "ready"}


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def proxy(path: str, request: Request) -> Response:
    """Proxy an OpenAI-compatible request to the host runtime.

    Preserves streaming, enforces body-size and concurrency limits, replaces the
    client credential with the host API key, and maps host failures to 503.
    """
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Request body exceeds proxy limit")
    try:
        await asyncio.wait_for(_inference_slots.acquire(), timeout=PROXY_QUEUE_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise HTTPException(status_code=429, detail="Host model concurrency limit reached") from exc
    url = f"{HOST_MODEL_URL.rstrip('/')}/{path}"
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower()
        not in {"host", "connection", "content-length", "transfer-encoding", "authorization"}
    }
    host_api_key = os.getenv("HOST_MODEL_API_KEY", "")
    if host_api_key:
        headers["authorization"] = f"Bearer {host_api_key}"
    timeout = httpx.Timeout(TIMEOUT_SECONDS, connect=3)
    http_client = httpx.AsyncClient(timeout=timeout)
    try:
        upstream = await http_client.send(
            http_client.build_request(
                request.method,
                url,
                params=request.query_params,
                headers=headers,
                content=body,
            ),
            stream=True,
        )
    except httpx.HTTPError as exc:
        await http_client.aclose()
        _inference_slots.release()
        raise HTTPException(status_code=503, detail="Host model runtime unavailable") from exc

    response_headers = {
        key: value
        for key, value in upstream.headers.items()
        if key.lower() not in {"content-length", "transfer-encoding", "connection"}
    }
    if "text/event-stream" in upstream.headers.get("content-type", ""):

        async def chunks():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                await http_client.aclose()
                _inference_slots.release()

        return StreamingResponse(
            chunks(),
            status_code=upstream.status_code,
            headers=response_headers,
            media_type="text/event-stream",
        )
    try:
        content = await upstream.aread()
    finally:
        await upstream.aclose()
        await http_client.aclose()
        _inference_slots.release()
    return Response(
        content=content,
        status_code=upstream.status_code,
        headers=response_headers,
    )
