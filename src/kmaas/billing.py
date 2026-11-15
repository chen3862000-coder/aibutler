from __future__ import annotations

import os
from typing import Any, Protocol

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS aibutler;
CREATE TABLE IF NOT EXISTS aibutler.pricing (
    id BIGSERIAL PRIMARY KEY,
    logical_model TEXT NOT NULL,
    input_per_million NUMERIC(14,6) NOT NULL,
    output_per_million NUMERIC(14,6) NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    rate_version TEXT NOT NULL,
    effective_from TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (logical_model, rate_version)
);
CREATE TABLE IF NOT EXISTS aibutler.usage_events (
    event_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    logical_model TEXT NOT NULL,
    backend TEXT,
    request_id TEXT,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens BIGINT NOT NULL DEFAULT 0,
    usage_source TEXT NOT NULL,
    rate_version TEXT,
    cost_usd NUMERIC(18,8),
    currency TEXT,
    outcome TEXT NOT NULL DEFAULT 'success',
    observed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS usage_tenant_model_idx
    ON aibutler.usage_events (tenant_id, logical_model, observed_at);
CREATE TABLE IF NOT EXISTS aibutler.adjustments (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    amount_usd NUMERIC(18,6) NOT NULL,
    category TEXT NOT NULL DEFAULT 'manual',
    reason TEXT NOT NULL,
    reference TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


DEFAULT_PRICING = [
    # (logical_model, input_per_million, output_per_million, currency, rate_version)
    ("deepseek-chat", 0.27, 1.10, "USD", "deepseek-2026-01"),
    ("chat-local", 0.0, 0.0, "USD", "self-hosted-v1"),
    ("embedding-minilm", 0.0, 0.0, "USD", "self-hosted-v1"),
]


class BillingStore(Protocol):
    """Storage contract for ingest, reporting, pricing, and adjustments."""

    def ingest(self, events: list[dict[str, Any]]) -> list[tuple[str, int]]: ...

    def summary(self, tenant_id: str) -> dict[str, Any]: ...

    def list_pricing(self) -> list[dict[str, Any]]: ...

    def add_pricing(self, pricing: dict[str, Any]) -> dict[str, Any]: ...

    def add_adjustment(self, tenant_id: str, adjustment: dict[str, Any]) -> dict[str, Any]: ...

    def list_events(self, tenant_id: str, limit: int = 1000) -> list[dict[str, Any]]: ...


class InMemoryBillingStore:
    def __init__(self) -> None:
        self._events: dict[str, dict[str, Any]] = {}
        self._adjustments: list[dict[str, Any]] = []
        self._pricing = {
            model: {
                "logicalModel": model,
                "inputPerMillion": input_rate,
                "outputPerMillion": output_rate,
                "currency": currency,
                "rateVersion": version,
            }
            for model, input_rate, output_rate, currency, version in DEFAULT_PRICING
        }

    def ingest(self, events: list[dict[str, Any]]) -> list[tuple[str, int]]:
        inserted: list[tuple[str, int]] = []
        for event in events:
            if event["event_id"] in self._events:
                continue
            pricing = self._pricing.get(event["logical_model"])
            cost = 0.0
            if pricing:
                cost = (
                    event.get("input_tokens", 0) * pricing["inputPerMillion"]
                    + event.get("output_tokens", 0) * pricing["outputPerMillion"]
                ) / 1_000_000
                event = {
                    **event,
                    "rate_version": pricing["rateVersion"],
                    "currency": pricing["currency"],
                    "cost_usd": round(cost, 8),
                }
            self._events[event["event_id"]] = event
            inserted.append((event["tenant_id"], round(cost * 1_000_000)))
        return inserted

    def summary(self, tenant_id: str) -> dict[str, Any]:
        rows = [event for event in self._events.values() if event["tenant_id"] == tenant_id]
        by_model: dict[str, dict[str, Any]] = {}
        for event in rows:
            entry = by_model.setdefault(
                event["logical_model"],
                {
                    "logicalModel": event["logical_model"],
                    "requests": 0,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "totalTokens": 0,
                    "costUsd": 0.0,
                    "currency": event.get("currency") or "USD",
                    "usageSources": set(),
                },
            )
            entry["requests"] += 1
            entry["inputTokens"] += event.get("input_tokens", 0)
            entry["outputTokens"] += event.get("output_tokens", 0)
            entry["totalTokens"] += event.get("total_tokens", 0)
            entry["costUsd"] = round(entry["costUsd"] + float(event.get("cost_usd") or 0), 8)
            entry["usageSources"].add(event["usage_source"])
        items = [
            {**entry, "usageSources": sorted(entry["usageSources"])} for entry in by_model.values()
        ]
        adjustments = [a for a in self._adjustments if a["tenantId"] == tenant_id]
        adjustment_total = round(sum(float(a["amountUsd"]) for a in adjustments), 8)
        usage_total = round(sum(item["costUsd"] for item in items), 8)
        return _summary_payload(tenant_id, items, len(rows), usage_total, adjustment_total)

    def list_pricing(self) -> list[dict[str, Any]]:
        return list(self._pricing.values())

    def add_pricing(self, pricing: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "logicalModel": pricing["logicalModel"],
            "inputPerMillion": float(pricing["inputPerMillion"]),
            "outputPerMillion": float(pricing["outputPerMillion"]),
            "currency": pricing.get("currency", "USD"),
            "rateVersion": pricing["rateVersion"],
            "effectiveFrom": pricing.get("effectiveFrom"),
        }
        self._pricing[entry["logicalModel"]] = entry
        return entry

    def add_adjustment(self, tenant_id: str, adjustment: dict[str, Any]) -> dict[str, Any]:
        entry = {"tenantId": tenant_id, **adjustment}
        self._adjustments.append(entry)
        return entry

    def list_events(self, tenant_id: str, limit: int = 1000) -> list[dict[str, Any]]:
        rows = [event for event in self._events.values() if event["tenant_id"] == tenant_id]
        return rows[-limit:]


class PostgresBillingStore:
    """Billing-grade usage ledger with versioned pricing and adjustments.

    Provider-reported tokens are priced at ingest time from the newest pricing row
    for the logical model; `rate_version` and `cost_usd` are stored per event so a
    later price change never rewrites history.
    """

    def __init__(self, database_url: str) -> None:
        import psycopg

        self._psycopg = psycopg
        self._database_url = database_url
        with psycopg.connect(database_url, connect_timeout=3) as connection:
            connection.execute(SCHEMA_SQL)
            for model, input_rate, output_rate, currency, version in DEFAULT_PRICING:
                connection.execute(
                    """
                    INSERT INTO aibutler.pricing
                        (logical_model, input_per_million, output_per_million,
                         currency, rate_version)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (logical_model, rate_version) DO NOTHING
                    """,
                    (model, input_rate, output_rate, currency, version),
                )

    def _active_pricing(self, connection: Any, model: str) -> Any:
        return connection.execute(
            """
            SELECT input_per_million, output_per_million, currency, rate_version
            FROM aibutler.pricing
            WHERE logical_model = %s
            ORDER BY effective_from DESC
            LIMIT 1
            """,
            (model,),
        ).fetchone()

    def ingest(self, events: list[dict[str, Any]]) -> list[tuple[str, int]]:
        inserted: list[tuple[str, int]] = []
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            for event in events:
                pricing = self._active_pricing(connection, event["logical_model"])
                cost = None
                rate_version = None
                currency = None
                if pricing:
                    input_rate, output_rate, currency, rate_version = pricing
                    cost = (
                        event.get("input_tokens", 0) * float(input_rate)
                        + event.get("output_tokens", 0) * float(output_rate)
                    ) / 1_000_000
                cursor = connection.execute(
                    """
                    INSERT INTO aibutler.usage_events
                        (event_id, tenant_id, principal_id, logical_model, backend, request_id,
                         input_tokens, output_tokens, total_tokens, usage_source,
                         rate_version, cost_usd, currency, outcome)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (event_id) DO NOTHING
                    """,
                    (
                        event["event_id"],
                        event["tenant_id"],
                        event["principal_id"],
                        event["logical_model"],
                        event.get("backend"),
                        event.get("request_id"),
                        event.get("input_tokens", 0),
                        event.get("output_tokens", 0),
                        event.get("total_tokens", 0),
                        event["usage_source"],
                        rate_version,
                        None if cost is None else round(cost, 8),
                        currency,
                        event.get("outcome", "success"),
                    ),
                )
                if cursor.rowcount:
                    inserted.append((event["tenant_id"], round((cost or 0) * 1_000_000)))
        return inserted

    def summary(self, tenant_id: str) -> dict[str, Any]:
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            rows = connection.execute(
                """
                SELECT logical_model,
                       COUNT(*)::bigint,
                       COALESCE(SUM(input_tokens), 0)::bigint,
                       COALESCE(SUM(output_tokens), 0)::bigint,
                       COALESCE(SUM(total_tokens), 0)::bigint,
                       COALESCE(SUM(cost_usd), 0),
                       COALESCE(MAX(currency), 'USD'),
                       ARRAY_AGG(DISTINCT usage_source)
                FROM aibutler.usage_events
                WHERE tenant_id = %s
                GROUP BY logical_model
                ORDER BY logical_model
                """,
                (tenant_id,),
            ).fetchall()
            adjustments = connection.execute(
                """
                SELECT COALESCE(SUM(amount_usd), 0)
                FROM aibutler.adjustments
                WHERE tenant_id = %s
                """,
                (tenant_id,),
            ).fetchone()[0]
        items = []
        for model, requests, input_tokens, output_tokens, total, cost, currency, sources in rows:
            items.append(
                {
                    "logicalModel": model,
                    "requests": int(requests),
                    "inputTokens": int(input_tokens),
                    "outputTokens": int(output_tokens),
                    "totalTokens": int(total),
                    "costUsd": round(float(cost), 8),
                    "currency": currency,
                    "usageSources": sorted(sources or []),
                }
            )
        usage_total = round(sum(item["costUsd"] for item in items), 8)
        adjustment_total = round(float(adjustments), 8)
        return _summary_payload(
            tenant_id,
            items,
            sum(item["requests"] for item in items),
            usage_total,
            adjustment_total,
        )

    def list_pricing(self) -> list[dict[str, Any]]:
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            rows = connection.execute(
                """
                SELECT logical_model, input_per_million, output_per_million, currency, rate_version
                FROM aibutler.pricing
                ORDER BY logical_model, effective_from DESC
                """
            ).fetchall()
        return [
            {
                "logicalModel": model,
                "inputPerMillion": float(input_rate),
                "outputPerMillion": float(output_rate),
                "currency": currency,
                "rateVersion": version,
            }
            for model, input_rate, output_rate, currency, version in rows
        ]

    def add_pricing(self, pricing: dict[str, Any]) -> dict[str, Any]:
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            connection.execute(
                """
                INSERT INTO aibutler.pricing
                    (logical_model, input_per_million, output_per_million, currency, rate_version)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (logical_model, rate_version) DO UPDATE
                SET input_per_million = EXCLUDED.input_per_million,
                    output_per_million = EXCLUDED.output_per_million,
                    currency = EXCLUDED.currency,
                    effective_from = now()
                """,
                (
                    pricing["logicalModel"],
                    pricing["inputPerMillion"],
                    pricing["outputPerMillion"],
                    pricing.get("currency", "USD"),
                    pricing["rateVersion"],
                ),
            )
        return {**pricing, "currency": pricing.get("currency", "USD")}

    def add_adjustment(self, tenant_id: str, adjustment: dict[str, Any]) -> dict[str, Any]:
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            row = connection.execute(
                """
                INSERT INTO aibutler.adjustments
                    (tenant_id, amount_usd, category, reason, reference)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id, created_at
                """,
                (
                    tenant_id,
                    adjustment["amountUsd"],
                    adjustment.get("category", "manual"),
                    adjustment["reason"],
                    adjustment.get("reference"),
                ),
            ).fetchone()
        return {
            "id": row[0],
            "tenantId": tenant_id,
            "createdAt": row[1].isoformat(),
            **adjustment,
        }

    def list_events(self, tenant_id: str, limit: int = 1000) -> list[dict[str, Any]]:
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            rows = connection.execute(
                """
                SELECT event_id, observed_at, logical_model, backend, request_id,
                       input_tokens, output_tokens, total_tokens, usage_source,
                       rate_version, cost_usd, currency, outcome
                FROM aibutler.usage_events
                WHERE tenant_id = %s
                ORDER BY observed_at DESC
                LIMIT %s
                """,
                (tenant_id, limit),
            ).fetchall()
        keys = (
            "eventId",
            "observedAt",
            "logicalModel",
            "backend",
            "requestId",
            "inputTokens",
            "outputTokens",
            "totalTokens",
            "usageSource",
            "rateVersion",
            "costUsd",
            "currency",
            "outcome",
        )
        return [
            {
                key: (value.isoformat() if hasattr(value, "isoformat") else value)
                for key, value in zip(keys, row, strict=False)
            }
            for row in rows
        ]


def _summary_payload(
    tenant_id: str,
    items: list[dict[str, Any]],
    requests: int,
    usage_total: float,
    adjustment_total: float,
) -> dict[str, Any]:
    return {
        "tenant": tenant_id,
        "currency": "USD",
        "requests": requests,
        "totalTokens": sum(item["totalTokens"] for item in items),
        "totalCostUsd": usage_total,
        "adjustmentsUsd": adjustment_total,
        "netCostUsd": round(usage_total + adjustment_total, 8),
        "items": sorted(items, key=lambda item: item["logicalModel"]),
    }


_store: BillingStore | None = None


def configured_billing_store() -> BillingStore:
    global _store
    if _store is not None:
        return _store
    database_url = os.getenv("BILLING_DATABASE_URL") or os.getenv("USAGE_DATABASE_URL")
    _store = PostgresBillingStore(database_url) if database_url else InMemoryBillingStore()
    return _store
