import os
from contextlib import contextmanager

import pytest

from arol_ai.session_postgres import PostgresSessionStore


class FakeCursor:
    def fetchone(self):
        return None


class FakeConnection:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append(" ".join(sql.split())[:40])
        return FakeCursor()


class FakePool:
    def __init__(self, dsn):
        self.dsn = dsn
        self.checkouts = 0
        self.log = []
        self.closed = False

    @contextmanager
    def connection(self):
        self.checkouts += 1
        yield FakeConnection(self.log)

    def close(self):
        self.closed = True


def test_every_operation_borrows_from_one_pool():
    pools = []

    def factory(dsn):
        pools.append(FakePool(dsn))
        return pools[-1]

    store = PostgresSessionStore("postgresql://sessions", ttl_seconds=60, pool_factory=factory)
    store.create_session(machine_id="MCH-0004", owner_subject="USR-1")
    store.create_session(machine_id="MCH-0004", owner_subject="USR-2")
    assert len(pools) == 1
    assert pools[0].checkouts == 3  # schema, then one per operation
    assert any(line.startswith("INSERT INTO arol_session_state") for line in pools[0].log)
    store.close()
    assert pools[0].closed


@pytest.mark.skipif(
    not os.environ.get("AROL_TEST_DATABASE_URL"), reason="AROL_TEST_DATABASE_URL is not set"
)
def test_sessions_survive_a_new_store_instance():
    url = os.environ["AROL_TEST_DATABASE_URL"]
    first = PostgresSessionStore(url, ttl_seconds=60)
    session = first.create_session(machine_id="MCH-0004", owner_subject="USR-1")
    first.close()
    second = PostgresSessionStore(url, ttl_seconds=60)
    try:
        restored = second.get_session(
            session.session_id, owner_subject="USR-1", machine_id="MCH-0004"
        )
        assert restored.metadata.session_id == session.session_id
    finally:
        second.close()
