"""Real PostgreSQL admission, queue fairness and post-admission authorization."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from ear_contracts import new_id
from ear_storage import AuthOperator, StorageService, bootstrap, migrate
from ear_storage.auth import AuthenticationError
from ear_storage.reader import ConnectionBoundReader
from ear_storage.schema import connection, reader, writer
from ear_storage.snapshots import SnapshotUnavailable
from ear_storage_client import Context, Create, PermissionDenied, Query

pytestmark = pytest.mark.postgres


def setup(dsn):
    migrate(dsn)
    bootstrap(dsn)
    auth = AuthOperator(dsn)
    issued = auth.issue_principal("extraction", read_types=["activity"])
    client = StorageService(dsn).client(issued.token)
    client.write([Create("activity", new_id(), {"synthetic": True})], Context.system()).check()
    return auth, issued, client


def waiting(dsn, count):
    deadline = time.monotonic() + 3
    with connection(dsn) as conn:
        while time.monotonic() < deadline:
            row = conn.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted "
                "AND database=(SELECT oid FROM pg_database WHERE datname=current_database())"
            ).fetchone()
            assert row is not None
            actual = row[0]
            if actual >= count:
                return
            time.sleep(0.01)
    pytest.fail("expected advisory waiters were not observed")


@pytest.mark.parametrize("snapshot", [False, True])
def test_service_readers_overlap(pg_dsn, monkeypatch, snapshot):
    _, _, client = setup(pg_dsn)
    entered, release = threading.Event(), threading.Event()
    from ear_storage.snapshots import MaterializedReader

    reader_type = ConnectionBoundReader
    if snapshot:
        lease = client.create_snapshot()
        client = client.read_snapshot(lease.snapshot_id)
        reader_type = MaterializedReader
    original = reader_type.count

    def paused(self, query):
        if threading.current_thread().name.startswith("held"):
            entered.set()
            assert release.wait(4)
        return original(self, query)

    monkeypatch.setattr(reader_type, "count", paused)
    with ThreadPoolExecutor(1, thread_name_prefix="held") as held, ThreadPoolExecutor(1) as other:
        first = held.submit(client.count, Query("activity"))
        try:
            assert entered.wait(3)
            assert other.submit(client.count, Query("activity")).result(2) == 1
        finally:
            release.set()
        assert first.result(2) == 1


def test_queued_writer_precedes_continuous_new_readers(pg_dsn):
    setup(pg_dsn)
    order = []
    stop = threading.Event()

    def write():
        with connection(pg_dsn) as conn, writer(conn):
            order.append("writer")
            conn.execute("UPDATE storage.meta SET commit_seq=commit_seq+1 WHERE singleton")

    def read_loop():
        while not stop.is_set():
            with connection(pg_dsn) as conn, reader(conn):
                order.append("reader")

    with ThreadPoolExecutor(9) as pool:
        reads = []
        try:
            with connection(pg_dsn) as conn, reader(conn):
                before = conn.execute("SELECT commit_seq FROM storage.meta").fetchone()
                pending = pool.submit(write)
                waiting(pg_dsn, 1)
                reads = [pool.submit(read_loop) for _ in range(8)]
                waiting(pg_dsn, 9)
                assert not pending.done()
                assert conn.execute("SELECT commit_seq FROM storage.meta").fetchone() == before
            # Deadline is measured while readers keep submitting, not after stopping them.
            pending.result(3)
            assert order[0] == "writer"
        finally:
            stop.set()
        for future in reads:
            future.result(3)


@pytest.mark.parametrize("change", ["revoke", "rotate", "grants"])
def test_waiting_reads_reauthenticate_after_auth_commit(pg_dsn, change):
    auth, issued, client = setup(pg_dsn)
    lease = client.create_snapshot()
    snapshot = client.read_snapshot(lease.snapshot_id)
    with ThreadPoolExecutor(3) as pool:
        with connection(pg_dsn) as conn, reader(conn):
            action = (
                (lambda: auth.set_grants(issued.principal_id))
                if change == "grants"
                else lambda: getattr(auth, change)(issued.principal_id)
            )
            mutation = pool.submit(action)
            waiting(pg_dsn, 1)
            live = pool.submit(client.count, Query("activity"))
            frozen = pool.submit(snapshot.count, Query("activity"))
            waiting(pg_dsn, 3)
        mutation.result(3)
        for future, error in (
            (live, PermissionDenied if change == "grants" else AuthenticationError),
            (frozen, PermissionDenied if change == "grants" else SnapshotUnavailable),
        ):
            with pytest.raises(error):
                future.result(3)
        with pytest.raises(PermissionDenied if change == "grants" else AuthenticationError):
            client.count(Query("activity"))
        with pytest.raises(PermissionDenied if change == "grants" else SnapshotUnavailable):
            snapshot.count(Query("activity"))


def test_concurrent_snapshot_creation_preserves_principal_cap(pg_dsn):
    from ear_storage import ProjectionLimit

    _, _, client = setup(pg_dsn)
    barrier = threading.Barrier(8)

    def create():
        barrier.wait()
        try:
            return client.create_snapshot()
        except ProjectionLimit:
            return None

    with ThreadPoolExecutor(8) as pool:
        leases = [lease for lease in pool.map(lambda _: create(), range(8)) if lease is not None]
        assert len(leases) == 4
        results = list(
            pool.map(
                lambda lease: client.read_snapshot(lease.snapshot_id).count(Query("activity")),
                leases,
            )
        )
    assert results == [1] * 4
    assert len({lease.snapshot_id for lease in leases}) == 4
