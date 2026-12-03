"""Synthetic local PostgreSQL comparison; only the isolated test fixture is used.

Run: EAR_RUN_POSTGRES_TESTS=1 uv run python modules/core/storage/scripts/benchmark_gate.py
The exclusive baseline replaces only read admission with the original writer gate.
"""

import json
import runpy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

from ear_contracts import new_id
from ear_storage import AuthOperator, StorageService, bootstrap, migrate
from ear_storage.schema import connection, one, writer
from ear_storage_client import Context, Create, Query


def measure(dsn, shared, seconds=10):
    migrate(dsn)
    bootstrap(dsn)
    issued = AuthOperator(dsn).issue_principal("extraction", read_types=["activity"])
    client = StorageService(dsn).client(issued.token)
    client.write(
        [Create("activity", new_id(), {"synthetic": i}) for i in range(100)], Context.system()
    ).check()
    barrier = threading.Barrier(9)

    def worker(write):
        samples = []
        barrier.wait()
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            start = time.perf_counter()
            if write:
                client.write(
                    [Create("activity", new_id(), {"synthetic": True})], Context.system()
                ).check()
            else:
                client.query(Query("activity", limit=100))
            samples.append((time.perf_counter() - start) * 1000)
        return samples

    with nullcontext() if shared else patch("ear_storage.service.read_gate", writer):
        start = time.perf_counter()
        with ThreadPoolExecutor(9) as pool:
            readers = [pool.submit(worker, False) for _ in range(8)]
            writes = pool.submit(worker, True)
            read_samples = [x for f in readers for x in f.result()]
            write_samples = writes.result()
        elapsed = time.perf_counter() - start

    def stats(samples):
        ordered = sorted(samples)
        return dict(
            count=len(samples),
            p50_ms=round(ordered[len(ordered) // 2], 2),
            p99_ms=round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))], 2),
            max_ms=round(max(samples), 2),
        )

    return dict(
        mode="shared" if shared else "exclusive",
        seconds=round(elapsed, 2),
        reads_per_second=round(len(read_samples) / elapsed, 2),
        read=stats(read_samples),
        write=stats(write_samples),
    )


def main():
    fixture = runpy.run_path(str(Path(__file__).parents[1] / "tests/conftest.py"))
    with closing(fixture["postgres_server"].__wrapped__()) as servers:
        server = next(servers)
        with connection(server) as conn:
            print(
                json.dumps(
                    dict(
                        postgres=one(conn, "SHOW server_version")[0],
                        readers=8,
                        writers=1,
                        seed_rows=100,
                        query_limit=100,
                        seconds_per_round=10,
                    )
                ),
                flush=True,
            )
        for shared in (False, True, True, False):
            with closing(fixture["pg_dsn"].__wrapped__(server)) as databases:
                print(json.dumps(measure(next(databases), shared)), flush=True)


if __name__ == "__main__":
    main()
