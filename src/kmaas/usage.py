from __future__ import annotations

import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol

logger = logging.getLogger("aibutler.usage")

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS aibutler_usage_events (
    id BIGSERIAL PRIMARY KEY,
    event_id TEXT UNIQUE NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    logical_model TEXT NOT NULL,
    request_id TEXT,
    unit TEXT NOT NULL,
    source TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'authorized'
);
CREATE INDEX IF NOT EXISTS aibutler_usage_tenant_model_idx
    ON aibutler_usage_events (tenant_id, logical_model);
"""


@dataclass(frozen=True)
class UsageEvent:
    tenant_id: str
    principal_id: str
    logical_model: str
    request_id: str
    unit: str = "requests"
    source: str = "gateway-observed"
    outcome: str = "authorized"

    @property
    def event_id(self) -> str:
        return f"{self.tenant_id}:{self.request_id}:{self.logical_model}:{self.outcome}"


class UsageStore(Protocol):
    def record(self, event: UsageEvent) -> None: ...

    def summary(self, tenant_id: str) -> list[dict[str, Any]]: ...


class InMemoryUsageStore:
    def __init__(self) -> None:
        self._events: dict[str, UsageEvent] = {}
        self._lock = threading.Lock()

    def record(self, event: UsageEvent) -> None:
        with self._lock:
            self._events.setdefault(event.event_id, event)

    def summary(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            events = [event for event in self._events.values() if event.tenant_id == tenant_id]
        counts: dict[tuple[str, str, str], int] = {}
        for event in events:
            key = (event.logical_model, event.unit, event.source)
            counts[key] = counts.get(key, 0) + 1
        return [
            {"logicalModel": model, "unit": unit, "source": source, "count": count}
            for (model, unit, source), count in sorted(counts.items())
        ]


class PostgresUsageStore:
    """Research-grade ledger of gateway-observed attempts, not a billing ledger."""

    def __init__(self, database_url: str) -> None:
        import psycopg

        self._psycopg = psycopg
        self._database_url = database_url
        with psycopg.connect(database_url, connect_timeout=3) as connection:
            connection.execute(TABLE_SQL)

    def record(self, event: UsageEvent) -> None:
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            connection.execute(
                """
                INSERT INTO aibutler_usage_events
                    (event_id, tenant_id, principal_id, logical_model, request_id,
                     unit, source, outcome)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (event_id) DO NOTHING
                """,
                (
                    event.event_id,
                    event.tenant_id,
                    event.principal_id,
                    event.logical_model,
                    event.request_id,
                    event.unit,
                    event.source,
                    event.outcome,
                ),
            )

    def summary(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._psycopg.connect(self._database_url, connect_timeout=3) as connection:
            rows = connection.execute(
                """
                SELECT logical_model, unit, source, COUNT(*)::int
                FROM aibutler_usage_events
                WHERE tenant_id = %s
                GROUP BY logical_model, unit, source
                ORDER BY logical_model, unit, source
                """,
                (tenant_id,),
            ).fetchall()
        return [
            {"logicalModel": model, "unit": unit, "source": source, "count": count}
            for model, unit, source, count in rows
        ]


class BackgroundUsageRecorder:
    """Best-effort writer: metering failures must not block inference."""

    def __init__(self, store: UsageStore) -> None:
        self._store = store
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="usage")

    def record(self, event: UsageEvent) -> None:
        def write() -> None:
            try:
                self._store.record(event)
            except Exception:
                logger.exception("usage_record_failed")

        self._pool.submit(write)


def new_request_id() -> str:
    return uuid.uuid4().hex


def request_id_for(request: Any) -> str:
    return request.headers.get("x-request-id") or new_request_id()


_memory_store: InMemoryUsageStore | None = None


def configured_usage_store() -> UsageStore:
    """API-side store used for reports; memory when no database is configured."""
    global _memory_store
    database_url = os.getenv("USAGE_DATABASE_URL") or os.getenv("DATABASE_URL")
    if database_url:
        return PostgresUsageStore(database_url)
    if _memory_store is None:
        _memory_store = InMemoryUsageStore()
    return _memory_store
