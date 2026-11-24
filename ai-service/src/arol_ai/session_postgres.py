"""Transactional storage for session state and idempotency leases."""

import os
from collections.abc import Callable
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from arol_ai.sessions import InMemorySessionStore, _idempotency_key


def _pool(dsn: str) -> ConnectionPool:
    # Every chat turn touches the store several times. Opening a connection per
    # call put a TCP and TLS handshake in front of each one and let a burst of
    # turns open as many connections as it liked.
    return ConnectionPool(
        dsn,
        min_size=int(os.environ.get("SESSION_DATABASE_POOL_MIN", "1")),
        max_size=int(os.environ.get("SESSION_DATABASE_POOL_MAX", "10")),
        timeout=float(os.environ.get("SESSION_DATABASE_POOL_TIMEOUT", "5")),
        kwargs={"connect_timeout": 5},
        open=True,
    )


class PostgresSessionStore:
    persistence_type = "postgresql"

    def __init__(
        self,
        dsn: str,
        *,
        ttl_seconds: int,
        pool_factory: Callable[[str], Any] = _pool,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.pool = pool_factory(dsn)
        with self.pool.connection() as database:
            database.execute("SELECT pg_advisory_xact_lock(hashtext('arol_session_schema_v1'))")
            database.execute("""
                CREATE TABLE IF NOT EXISTS arol_session_state (
                    key text PRIMARY KEY,
                    value jsonb NOT NULL,
                    expires_at timestamptz NOT NULL
                )
            """)
            database.execute("""
                CREATE INDEX IF NOT EXISTS arol_session_state_expiry
                ON arol_session_state (expires_at)
            """)

    def create_session(self, **kwargs):
        return self._apply(lambda store: store.create_session(**kwargs))

    def create_session_idempotent(self, *, scope, key, **kwargs):
        return self._apply_idempotent("create_session_idempotent", scope, key, kwargs)

    def get_session(self, session_id, **kwargs):
        return self._apply(lambda store: store.get_session(session_id, **kwargs), session_id=session_id)

    def append_message(self, session_id, **kwargs):
        return self._apply(
            lambda store: store.append_message(session_id, **kwargs), session_id=session_id
        )

    def update_diagnostic_state(self, session_id, **kwargs):
        return self._apply(
            lambda store: store.update_diagnostic_state(session_id, **kwargs), session_id=session_id
        )

    def begin_idempotent_operation(self, *, scope, key, **kwargs):
        return self._apply_idempotent("begin_idempotent_operation", scope, key, kwargs)

    def complete_idempotent_operation(self, *, scope, key, **kwargs):
        return self._apply_idempotent("complete_idempotent_operation", scope, key, kwargs)

    def abort_idempotent_operation(self, *, scope, key, **kwargs):
        return self._apply_idempotent("abort_idempotent_operation", scope, key, kwargs)

    def _apply_idempotent(self, method: str, scope: str, key: str, kwargs: dict):
        return self._apply(
            lambda store: getattr(store, method)(scope=scope, key=key, **kwargs),
            idempotency_key=_idempotency_key(scope, key),
        )

    def _apply(
        self,
        operation: Callable[[InMemorySessionStore], Any],
        *,
        session_id: str | None = None,
        idempotency_key: str | None = None,
    ):
        # A transaction takes ownership of one session or lease across all replicas.
        # Reuse the in-memory store's ownership, capacity, and lease semantics.
        store = InMemorySessionStore(ttl_seconds=self.ttl_seconds)
        session_key = f"session:{session_id}" if session_id else None
        lease_key = f"lease:{idempotency_key}" if idempotency_key else None
        with self.pool.connection() as database:
            data_key = session_key or lease_key
            if data_key:
                database.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (data_key,))
                row = database.execute(
                    "SELECT value FROM arol_session_state WHERE key = %s AND expires_at > now() "
                    "FOR UPDATE",
                    (data_key,),
                ).fetchone()
                if row and session_id:
                    store.sessions[session_id] = row[0]["metadata"]
                    store.messages[session_id] = row[0]["messages"]
                elif row and idempotency_key:
                    store.idempotency_records[idempotency_key] = row[0]

            result = operation(store)
            for sid, metadata in store.sessions.items():
                self._write(
                    database, f"session:{sid}",
                    {"metadata": metadata, "messages": store.messages[sid]},
                    metadata["expiresAt"],
                )
            if idempotency_key and lease_key:
                record = store.idempotency_records.get(idempotency_key)
                if record is None:
                    database.execute("DELETE FROM arol_session_state WHERE key = %s", (lease_key,))
                else:
                    self._write(database, lease_key, record, record["expiresAt"])
            if not data_key or result is None:
                database.execute("""
                    DELETE FROM arol_session_state
                    WHERE key IN (
                        SELECT key FROM arol_session_state
                        WHERE expires_at <= now()
                        ORDER BY expires_at LIMIT 50 FOR UPDATE SKIP LOCKED
                    )
                """)
            return result

    @staticmethod
    def _write(database, key: str, value: dict, expires_at: str) -> None:
        database.execute("""
            INSERT INTO arol_session_state (key, value, expires_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE
            SET value = excluded.value, expires_at = excluded.expires_at
        """, (key, Jsonb(value), expires_at))

    def close(self) -> None:
        self.pool.close()
