from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass
from typing import Any, Protocol

# Atomic check-and-increment. Returns 1 when the request fits, 0 when a limit
# would be exceeded. Multi-key increments are rolled back on rejection so a
# denied request does not consume quota.
_ALLOW_SCRIPT = """
local rpm = tonumber(redis.call('GET', KEYS[1]) or '0')
local tpm = tonumber(redis.call('GET', KEYS[2]) or '0')
local budget = tonumber(redis.call('GET', KEYS[3]) or '0')
local rpm_limit = tonumber(ARGV[1])
local tpm_limit = tonumber(ARGV[2])
local budget_limit = tonumber(ARGV[3])
local tokens = tonumber(ARGV[4])
if rpm_limit > 0 and rpm + 1 > rpm_limit then return 0 end
if tpm_limit > 0 and tpm + tokens > tpm_limit then return 0 end
if budget_limit > 0 and budget + tokens > budget_limit then return 0 end
redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], 120)
redis.call('INCRBY', KEYS[2], tokens)
redis.call('EXPIRE', KEYS[2], 120)
redis.call('INCRBY', KEYS[3], tokens)
redis.call('EXPIRE', KEYS[3], 3456000)
return 1
"""


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    reason: str = "ok"
    rpm: int = 0
    tpm: int = 0
    budget_tokens: int = 0


class QuotaBackend(Protocol):
    def check_and_reserve(
        self,
        tenant_id: str,
        model: str,
        *,
        rpm_limit: int,
        tpm_limit: int,
        monthly_token_budget: int,
        estimated_tokens: int,
    ) -> QuotaDecision: ...

    def counters(self, tenant_id: str, model: str) -> dict[str, int]: ...

    def currency_ok(
        self,
        tenant_id: str,
        model: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        budget_micro_usd: int,
    ) -> tuple[bool, int]: ...


class InMemoryQuotaBackend:
    """Single-process test backend; not a distributed quota."""

    def __init__(self) -> None:
        self._state: dict[tuple[str, str], dict[str, Any]] = {}

    def _bucket(self, tenant_id: str, model: str, now: float) -> dict[str, Any]:
        key = (tenant_id, model)
        state = self._state.setdefault(
            key,
            {
                "minute": int(now // 60),
                "month": time.strftime("%Y-%m"),
                "rpm": 0,
                "tpm": 0,
                "budget": 0,
            },
        )
        if state["minute"] != int(now // 60):
            state["minute"] = int(now // 60)
            state["rpm"] = 0
            state["tpm"] = 0
        if state["month"] != time.strftime("%Y-%m"):
            state["month"] = time.strftime("%Y-%m")
            state["budget"] = 0
        return state

    def check_and_reserve(
        self,
        tenant_id: str,
        model: str,
        *,
        rpm_limit: int,
        tpm_limit: int,
        monthly_token_budget: int,
        estimated_tokens: int,
    ) -> QuotaDecision:
        state = self._bucket(tenant_id, model, time.time())
        if rpm_limit and state["rpm"] + 1 > rpm_limit:
            return QuotaDecision(
                False, "tenant_rpm_exceeded", state["rpm"], state["tpm"], state["budget"]
            )
        if tpm_limit and state["tpm"] + estimated_tokens > tpm_limit:
            return QuotaDecision(
                False, "tenant_tpm_exceeded", state["rpm"], state["tpm"], state["budget"]
            )
        if monthly_token_budget and state["budget"] + estimated_tokens > monthly_token_budget:
            return QuotaDecision(
                False, "tenant_budget_exceeded", state["rpm"], state["tpm"], state["budget"]
            )
        state["rpm"] += 1
        state["tpm"] += estimated_tokens
        state["budget"] += estimated_tokens
        return QuotaDecision(True, "ok", state["rpm"], state["tpm"], state["budget"])

    def counters(self, tenant_id: str, model: str) -> dict[str, int]:
        state = self._bucket(tenant_id, model, time.time())
        return {"rpm": state["rpm"], "tpm": state["tpm"], "budgetTokens": state["budget"]}

    def currency_ok(
        self,
        tenant_id: str,
        model: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        budget_micro_usd: int,
    ) -> tuple[bool, int]:
        # No pricing in the in-memory backend: currency enforcement is a Redis-only
        # capability in this slice, so allow the request.
        return True, 0


class RedisQuotaBackend:
    """Distributed fixed-window quota shared by all gateway replicas."""

    def __init__(self, url: str) -> None:
        import redis

        self._redis = redis.from_url(url, decode_responses=True)
        self._script = self._redis.register_script(_ALLOW_SCRIPT)

    def _keys(self, tenant_id: str, model: str) -> list[str]:
        minute = int(time.time() // 60)
        month = time.strftime("%Y-%m")
        return [
            f"q:{tenant_id}:{model}:rpm:{minute}",
            f"q:{tenant_id}:{model}:tpm:{minute}",
            f"q:{tenant_id}:{model}:budget:{month}",
        ]

    def check_and_reserve(
        self,
        tenant_id: str,
        model: str,
        *,
        rpm_limit: int,
        tpm_limit: int,
        monthly_token_budget: int,
        estimated_tokens: int,
    ) -> QuotaDecision:
        allowed = self._script(
            keys=self._keys(tenant_id, model),
            args=[rpm_limit, tpm_limit, monthly_token_budget, estimated_tokens],
        )
        counters = self.counters(tenant_id, model)
        if int(allowed) == 1:
            return QuotaDecision(
                True, "ok", counters["rpm"], counters["tpm"], counters["budgetTokens"]
            )
        if rpm_limit and counters["rpm"] + 1 > rpm_limit:
            reason = "tenant_rpm_exceeded"
        elif tpm_limit and counters["tpm"] + estimated_tokens > tpm_limit:
            reason = "tenant_tpm_exceeded"
        else:
            reason = "tenant_budget_exceeded"
        return QuotaDecision(
            False, reason, counters["rpm"], counters["tpm"], counters["budgetTokens"]
        )

    def currency_ok(
        self,
        tenant_id: str,
        model: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        budget_micro_usd: int,
    ) -> tuple[bool, int]:
        """Check month-to-date spend plus the estimated request cost.

        Check-only by design: actual cost is added by usage ingest, so concurrent
        requests can overshoot slightly. Documented as a research-grade breaker.
        """
        rates = self._redis.hgetall(f"aibutler:pricing:{model}")
        if not rates:
            return True, 0
        spend = int(self._redis.get(f"spend:{tenant_id}:{time.strftime('%Y-%m')}") or 0)
        estimated = (
            prompt_tokens * int(rates.get("input", 0))
            + completion_tokens * int(rates.get("output", 0))
        ) // 1_000_000
        return spend + estimated <= budget_micro_usd, spend

    def counters(self, tenant_id: str, model: str) -> dict[str, int]:
        rpm_key, tpm_key, budget_key = self._keys(tenant_id, model)
        values = self._redis.mget([rpm_key, tpm_key, budget_key])
        return {
            "rpm": int(values[0] or 0),
            "tpm": int(values[1] or 0),
            "budgetTokens": int(values[2] or 0),
        }


def estimate_token_parts(body: bytes) -> tuple[int, int]:
    """Return (prompt_tokens, completion_tokens) estimates for a request body."""
    import json

    prompt = max(1, math.ceil(len(body) / 4))
    completion = 256
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}
    if isinstance(payload, dict):
        declared = payload.get("max_tokens") or payload.get("max_completion_tokens")
        if isinstance(declared, int) and declared > 0:
            completion = declared
    return prompt, completion


def estimate_tokens(body: bytes) -> int:
    """Conservative pre-request estimate: declared max_tokens plus ~4 bytes/token."""
    import json

    prompt_estimate = max(1, math.ceil(len(body) / 4))
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}
    max_tokens = 256
    if isinstance(payload, dict):
        declared = payload.get("max_tokens") or payload.get("max_completion_tokens")
        if isinstance(declared, int) and declared > 0:
            max_tokens = declared
    return prompt_estimate + max_tokens


_redis_backend: RedisQuotaBackend | None = None


def configured_quota_backend() -> QuotaBackend | None:
    global _redis_backend
    url = os.getenv("QUOTA_REDIS_URL")
    if not url:
        return None
    if _redis_backend is None:
        _redis_backend = RedisQuotaBackend(url)
    return _redis_backend
