"""LiteLLM callback that forwards provider-reported usage to the AIButler ledger.

Mounted into the LiteLLM pod and referenced from config as
`aibutler_usage.handler`. Metering is best effort: failures are logged and never
affect the inference response.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx
from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("aibutler.litellm_callback")

INGEST_URL = os.getenv("AIBUTLER_USAGE_INGEST_URL", "")
INTERNAL_TOKEN = os.getenv("KMAAS_INTERNAL_TOKEN", "")


def _headers(kwargs: dict[str, Any]) -> dict[str, str]:
    proxy_request = (kwargs.get("litellm_params") or {}).get("proxy_server_request") or {}
    raw = proxy_request.get("headers") or {}
    if not raw:
        raw = kwargs.get("proxy_server_request", {}).get("headers") or {}
    return {str(key).lower(): str(value) for key, value in raw.items()}


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _usage_numbers(response_obj: Any) -> tuple[int, int, int]:
    usage = getattr(response_obj, "usage", None)
    if usage is None and isinstance(response_obj, dict):
        usage = response_obj.get("usage")
    if usage is None:
        return 0, 0, 0
    get = (
        usage.get
        if isinstance(usage, dict)
        else lambda key, default=0: getattr(usage, key, default)
    )
    input_tokens = _int(get("prompt_tokens", 0))
    output_tokens = _int(get("completion_tokens", 0))
    total_tokens = _int(get("total_tokens", 0)) or input_tokens + output_tokens
    return input_tokens, output_tokens, total_tokens


class AIButlerUsageLogger(CustomLogger):
    def _record(
        self,
        kwargs: dict[str, Any],
        response_obj: Any,
        outcome: str,
    ) -> None:
        if not INGEST_URL or not INTERNAL_TOKEN:
            return
        headers = _headers(kwargs)
        tenant_id = headers.get("x-aibutler-tenant-id", "")
        if not tenant_id:
            return
        principal_id = headers.get("x-aibutler-principal-id", "unknown")
        logical_model = headers.get("x-aibutler-logical-model", "") or str(kwargs.get("model", ""))
        if not logical_model:
            return
        request_id = (
            headers.get("x-request-id")
            or kwargs.get("litellm_call_id")
            or kwargs.get("id")
            or "unknown"
        )
        input_tokens, output_tokens, total_tokens = _usage_numbers(response_obj)
        event = {
            "event_id": f"{tenant_id}:{request_id}:{logical_model}:{outcome}",
            "tenant_id": tenant_id,
            "principal_id": principal_id,
            "logical_model": logical_model,
            "backend": str(kwargs.get("model", "")),
            "request_id": request_id,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "usage_source": "provider-reported" if total_tokens else "not-available",
            "outcome": outcome,
        }
        try:
            response = httpx.post(
                INGEST_URL,
                json=[event],
                headers={"x-internal-token": INTERNAL_TOKEN},
                timeout=3,
            )
            response.raise_for_status()
        except Exception:
            logger.exception("usage_ingest_failed")

    def log_success_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001
        self._record(kwargs, response_obj, "success")

    def log_failure_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001
        self._record(kwargs, response_obj, "failure")

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001
        self._record(kwargs, response_obj, "success")

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ANN001
        self._record(kwargs, response_obj, "failure")


handler = AIButlerUsageLogger()
custom_handler_instance = handler
