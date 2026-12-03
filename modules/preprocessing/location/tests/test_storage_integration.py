"""Location integration: real HTTP and isolated PostgreSQL with synthetic GPS."""

import os

import pytest
from ear_storage import bootstrap, migrate
from ear_storage.auth import AuthOperator
from ear_storage.service import StorageService
from ear_storage_client import PermissionDenied, Query
from ear_storage_client.remote import RemoteStorageClient

from modules.core.storage.tests.conftest import pg_dsn as pg_dsn
from modules.core.storage.tests.conftest import postgres_server as postgres_server
from modules.core.storage.tests.test_http_postgres import live_server

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("EAR_RUN_POSTGRES_TESTS") != "1",
        reason="requires EAR_RUN_POSTGRES_TESTS=1 (isolated Docker)",
    ),
]


def test_geo_raw_reference_query_restart_and_permissions(pg_dsn, tmp_path):
    import httpx
    from geo_adapter.providers import NominatimProvider
    from geo_adapter.runtime import PENDING, Cache, Runner

    from .test_geo import ok, point

    migrate(pg_dsn)
    bootstrap(pg_dsn)
    operator = AuthOperator(pg_dsn)
    adapter = operator.issue_principal("adapter", read_types=["gps_point", "gps_geocode"])
    denied = operator.issue_principal("adapter", read_types=["gps_point"])
    cache = Cache(tmp_path)
    with (
        live_server(StorageService(pg_dsn)) as url,
        httpx.Client(transport=httpx.MockTransport(ok)) as http,
    ):
        provider = NominatimProvider(http, "https://map.invalid")
        with RemoteStorageClient(adapter.token, url) as remote:
            p = point(remote)
            assert remote.count(PENDING) == 1
            with remote.snapshot() as snapshot:
                assert snapshot.count(PENDING) == 1
            assert Runner(remote, [provider], cache).run_once()["written"] == 1
            assert remote.count(PENDING) == 0
            assert remote.query(PENDING).items == ()
            with remote.snapshot() as snapshot:
                assert snapshot.count(PENDING) == 0
            assert remote.query(Query("gps_geocode")).items[0].payload["gps_point_id"] == p.id
        with RemoteStorageClient(adapter.token, url) as restarted:
            assert Runner(restarted, [provider], cache).run_once()["written"] == 0
        with RemoteStorageClient(denied.token, url) as restricted:
            with pytest.raises(PermissionDenied):
                restricted.count(PENDING)
            with pytest.raises(PermissionDenied):
                Runner(restricted, [provider], cache).run_once()
    cache.close()
