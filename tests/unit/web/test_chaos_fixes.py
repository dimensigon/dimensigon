"""Regression tests for bugs uncovered in the Conf42 chaos lab (v3.0.1)."""
import asyncio
import datetime as dt
import ipaddress
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock, patch

import pytest
import requests
from flask import Flask, g, Response
from flask_restful import Api, Resource

from dimensigon import defaults
from dimensigon.use_cases.catalog import CatalogManager
from dimensigon.use_cases.routing import check_gates, async_check_gates
from dimensigon.web import load_global_data_into_context
from dimensigon.web.decorators import forward_or_dispatch, _proxy_request


class TestHealthcheckContextLoading:
    """/healthcheck must NOT be skipped by load_global_data_into_context()."""

    def test_health_skipped_but_healthcheck_loaded(self):
        app = Flask(__name__)
        fake_server = SimpleNamespace(id="srv-1", name="dm-master", deleted=False)
        fake_dim = SimpleNamespace(id="dim-1")

        with patch("dimensigon.web.decorators.set_source") as mock_set_source, \
             patch("dimensigon.web._get_current_server_cached", return_value=fake_server), \
             patch("dimensigon.domain.entities.Dimension.get_current", return_value=fake_dim):

            # /health and /health/ and /metrics should still skip
            for path in ("/health", "/health/", "/health/live", "/metrics", "/dm-webmanager/"):
                with app.test_request_context(path):
                    load_global_data_into_context()
                    assert not hasattr(g, "server"), f"{path} should skip context setup"

            assert mock_set_source.call_count == 0

            # /healthcheck MUST load g.server, g.dimension, and call set_source()
            with app.test_request_context("/healthcheck", method="POST"):
                load_global_data_into_context()
                assert g.server is fake_server
                assert g.dimension is fake_dim
                assert mock_set_source.call_count == 1


class TestForwardOrDispatchFixes:
    """Fixes for Flask-RESTful bytes serialization, null routes, and proxy timeout."""

    def _make_restful_app(self):
        app = Flask(__name__)
        api = Api(app)

        class DummyServers(Resource):
            @forward_or_dispatch()
            def get(self):
                return [{"name": "local"}], 200

        api.add_resource(DummyServers, "/api/v1.0/servers")
        return app

    def test_forwarded_restful_get_returns_bytes_as_response(self):
        app = self._make_restful_app()
        local_srv = SimpleNamespace(id="local-id", name="dm-master")
        dest_srv = SimpleNamespace(
            id="dest-id",
            name="dm-web2",
            route=SimpleNamespace(proxy_server=None, gate=SimpleNamespace(ip="10.42.55.12", port=20194)),
        )
        upstream_resp = requests.Response()
        upstream_resp.status_code = 200
        upstream_resp._content = b'[{"name": "dm-web2"}]'
        upstream_resp.headers["Content-Type"] = "application/json"
        upstream_resp.headers["Transfer-Encoding"] = "chunked"

        with app.test_request_context("/api/v1.0/servers", method="GET",
                                      headers={"D-Destination": "dest-id"}):
            g.server = local_srv
            with patch("dimensigon.web.decorators.db.session.get", return_value=dest_srv), \
                 patch("dimensigon.web.decorators._proxy_request", return_value=upstream_resp):
                resp = app.full_dispatch_request()
                assert isinstance(resp, Response)
                assert resp.status_code == 200
                assert resp.get_json() == [{"name": "dm-web2"}]
                assert "Transfer-Encoding" not in resp.headers

    def test_forward_with_null_route_returns_503_not_500(self):
        app = self._make_restful_app()
        local_srv = SimpleNamespace(id="local-id", name="dm-web2")
        dest_srv = SimpleNamespace(id="dest-id", name="dm-master", route=None)

        with app.test_request_context("/api/v1.0/servers", method="GET",
                                      headers={"D-Destination": "dest-id"}):
            g.server = local_srv
            with patch("dimensigon.web.decorators.db.session.get", return_value=dest_srv):
                resp = app.full_dispatch_request()
                assert resp.status_code == 503
                body = resp.get_json()
                assert body["error"]["type"] == "UnreachableDestination"

    def test_proxy_request_sets_timeout_and_strips_content_length(self):
        app = Flask(__name__)
        local_srv = SimpleNamespace(id="local-id", name="dm-master")
        dest_srv = MagicMock()
        dest_srv.url.return_value = "https://10.42.55.12:20194"

        with app.test_request_context(
            "/ping",
            method="POST",
            json={},
            headers={"Host": "127.0.0.1:21194", "Content-Length": "2"},
        ):
            g.server = local_srv
            with patch("dimensigon.web.decorators.requests.request") as mock_req:
                from flask import request as flask_request
                _proxy_request(flask_request, dest_srv)
                mock_req.assert_called_once()
                _, kwargs = mock_req.call_args
                assert kwargs["timeout"] == (5, defaults.TIMEOUT_REQUEST)
                assert "host" not in kwargs["headers"]
                assert "content-length" not in kwargs["headers"]


class TestRoutingNullRouteGateDiscovery:
    """check_gates and async_check_gates must inspect gates when server.route is None."""

    def test_check_gates_when_route_is_none(self):
        gate = SimpleNamespace(ip=ipaddress.ip_address("10.42.55.12"), dns=None, port=20194)
        srv = SimpleNamespace(route=None, gates=[gate])
        with patch("dimensigon.use_cases.routing.check_host", return_value=True):
            rc = check_gates(srv, timeout=1, retries=1, delay=0)
            assert rc is not None
            assert rc.gate is gate
            assert rc.cost == 0

    def test_async_check_gates_when_route_is_none(self):
        gate = SimpleNamespace(ip=ipaddress.ip_address("10.42.55.12"), dns=None, port=20194)
        srv = SimpleNamespace(route=None, gates=[gate])
        with patch("dimensigon.use_cases.routing.async_check_host", new=AsyncMock(return_value=True)):
            rc = asyncio.run(async_check_gates(srv, timeout=1, retries=1, delay=0))
            assert rc is not None
            assert rc.gate is gate
            assert rc.cost == 0


class _FakeServer:
    def __init__(self, id=None, name="node"):
        self.id = id
        self.name = name


class TestCatalogManagerResilience:
    """CatalogManager must survive a single peer timing out and pick the newest catalog."""

    def test_async_get_neighbour_healthcheck_ignores_peer_exception(self):
        cm = CatalogManager.__new__(CatalogManager)
        cm.dm = SimpleNamespace(server_id="master-id")
        cm.logger = MagicMock()

        srv_ok = _FakeServer(id="web1-id", name="dm-web1")
        srv_timeout = _FakeServer(id="web2-id", name="dm-web2")
        ok_resp = SimpleNamespace(
            ok=True,
            msg={"server": {"id": "web1-id", "name": "dm-web1"}, "catalog_version": "20261129.131405.000000+0000"},
        )

        async def fake_async_post(server, *args, **kwargs):
            if server is srv_timeout:
                raise asyncio.TimeoutError("peer timed out")
            return ok_resp

        with patch("dimensigon.use_cases.catalog.Server.get_neighbours", return_value=[srv_ok, srv_timeout]), \
             patch("dimensigon.use_cases.catalog.get_root_auth", return_value=None), \
             patch("dimensigon.use_cases.catalog.ntwrk.async_post", side_effect=fake_async_post):
            result = asyncio.run(cm._async_get_neighbour_healthcheck())
            assert srv_ok in result
            assert srv_timeout not in result

    def test_catalog_update_picks_newest_peer_and_skips_none(self):
        cm = CatalogManager.__new__(CatalogManager)
        cm.logger = MagicMock()
        cm._update_catalog_from_server = MagicMock()

        base = dt.datetime(2026, 11, 29, 13, 0, 0, tzinfo=dt.timezone.utc)
        older = dt.datetime(2026, 11, 29, 13, 5, 0, tzinfo=dt.timezone.utc)
        newest = dt.datetime(2026, 11, 29, 13, 10, 0, tzinfo=dt.timezone.utc)

        srv_none = _FakeServer(name="dm-anon")
        srv_newest = _FakeServer(name="dm-web2")
        srv_older = _FakeServer(name="dm-web1")

        data = {
            srv_none: {"catalog_version": None},
            srv_newest: {"catalog_version": newest.strftime(defaults.DATEMARK_FORMAT)},
            srv_older: {"catalog_version": older.strftime(defaults.DATEMARK_FORMAT)},
        }

        with patch.object(CatalogManager, "catalog_ver", new=property(lambda self: base)):
            cm.catalog_update(data)
            cm._update_catalog_from_server.assert_called_once_with(srv_newest)


class TestV302Fixes:
    """Regression tests for bugs uncovered during v3.0.1 verification (v3.0.2)."""

    def test_set_route_persists_route_in_sqlalchemy2_session(self):
        from sqlalchemy import create_engine, select
        from sqlalchemy.orm import sessionmaker
        from dimensigon.domain.entities import Server, Gate, Route
        from dimensigon.domain.entities.route import RouteContainer
        from dimensigon.web import db

        engine = create_engine("sqlite:///:memory:")
        db.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, autoflush=False)

        # Insert a server + gate WITHOUT a Route row (matching worker join catalog import)
        s = Session()
        srv = Server(name="dm-master", id="11111111-1111-1111-1111-111111111111", me=False)
        srv.route = None
        gate = Gate(server=srv, ip="10.42.55.10", port=20194)
        s.add_all([srv, gate])
        s.commit()
        gate_id = gate.id
        s.close()

        # Simulate RouteManager discovering dm-master in a fresh autoflush=False session
        rm_sess = Session()
        loaded = rm_sess.get(Server, "11111111-1111-1111-1111-111111111111")
        assert loaded.route is None
        loaded_gate = rm_sess.get(Gate, gate_id)
        loaded.set_route(RouteContainer(None, loaded_gate, 0))
        rm_sess.commit()
        rm_sess.close()

        # Verify in a brand-new session that L_route actually persisted the row
        verify_sess = Session()
        routes = verify_sess.execute(select(Route)).scalars().all()
        assert len(routes) == 1
        assert routes[0].destination_id == "11111111-1111-1111-1111-111111111111"
        assert routes[0].gate_id == gate_id
        assert routes[0].cost == 0
        verify_sess.close()

    def test_lock_unlock_falls_back_to_root_identity_without_jwt_context(self):
        from dimensigon.domain.entities.locker import Scope
        from dimensigon.use_cases.lock import lock_unlock

        fake_srv = _FakeServer(id="srv-1", name="dm-master")
        ok_resp = SimpleNamespace(code=200)

        with patch("dimensigon.use_cases.lock.get_jwt_identity",
                   side_effect=RuntimeError("You must call @jwt_required()")), \
             patch("dimensigon.use_cases.lock.create_access_token", return_value="fake-tok") as mock_tok, \
             patch("dimensigon.use_cases.lock.run", return_value=[ok_resp]):
            lock_unlock("U", Scope.UPGRADE, [fake_srv])
            mock_tok.assert_called_once_with("00000000-0000-0000-0000-000000000001")

    def test_catalog_update_from_server_passes_root_identity_to_lock_scope(self):
        cm = CatalogManager.__new__(CatalogManager)
        cm._server = _FakeServer(id="master-id", name="dm-master")
        cm.logger = MagicMock()
        cm.db_update_catalog = MagicMock()
        peer = _FakeServer(id="web2-id", name="dm-web2")
        fake_resp = SimpleNamespace(code=200, msg={"Vault": []})
        now = dt.datetime(2026, 11, 29, 18, 0, 0, tzinfo=dt.timezone.utc)

        with patch("dimensigon.use_cases.catalog.lock_scope") as mock_lock, \
             patch("dimensigon.use_cases.catalog.ntwrk.get", return_value=fake_resp), \
             patch("dimensigon.use_cases.catalog.get_root_auth", return_value=None), \
             patch.object(CatalogManager, "catalog_ver", new=property(lambda self: now)):
            mock_lock.return_value.__enter__.return_value = None
            cm._update_catalog_from_server(peer)
            mock_lock.assert_called_once()
            _, kwargs = mock_lock.call_args
            assert kwargs.get("identity") == "00000000-0000-0000-0000-000000000001"

    def test_public_get_healthcheck_not_encrypted_by_securizer(self):
        from dimensigon.web.decorators import securizer

        app = Flask(__name__)
        app.config["SECURIZER"] = True
        app.config["SECURIZER_MODE"] = "auto"

        @app.route("/api/v1.0/join", endpoint="api_1_0.join")
        def _join():
            return {}

        @app.route("/healthcheck", methods=["GET"])
        @securizer
        def _hc():
            return {"status": "ok", "cluster": {"alive": ["dm-master"]}}

        with app.test_request_context("/healthcheck", method="GET"):
            g.source = "10.42.55.1"
            with patch("dimensigon.domain.entities.dimension.Dimension.is_same_dimension", return_value=False):
                resp = app.full_dispatch_request()
                data = resp.get_json()
                assert data == {"status": "ok", "cluster": {"alive": ["dm-master"]}}
                assert "enveloped_data" not in data


class TestV303Fixes:
    """Regression tests for v3.0.3 quorum lock, fast minority failure, contention retry, and proxy timeout."""

    def test_majority_quorum_3_of_5_succeeds_fast_when_2_blackholed(self):
        import time as _time
        from dimensigon.domain.entities.locker import Scope
        from dimensigon.use_cases.lock import lock_scope
        from dimensigon.web.network import Response as NetResponse

        peers = [_FakeServer(id=f"srv-{i}", name=f"node-{i}") for i in range(5)]
        peers[0]._me = True
        for p in peers[1:]:
            p._me = False
        blackholed = {peers[3], peers[4]}
        locked_calls = []
        unlocked_calls = []

        async def fake_async_post(server, endpoint, **kwargs):
            if endpoint == "api_1_0.locker_prevent":
                if server in blackholed:
                    await asyncio.sleep(10)  # simulate nft drop blackhole
                    return NetResponse(exception=TimeoutError("dropped"), server=server)
                await asyncio.sleep(0.01)
                return NetResponse(msg={"CATALOG": "PREVENTING"}, code=200, server=server)
            elif endpoint == "api_1_0.locker_lock":
                locked_calls.append(server)
                return NetResponse(msg={"CATALOG": "LOCKED"}, code=200, server=server)
            elif endpoint == "api_1_0.locker_unlock":
                unlocked_calls.append(server)
                return NetResponse(msg={"CATALOG": "UNLOCKED"}, code=200, server=server)

        with patch("dimensigon.use_cases.lock.locker_scope_enabled", return_value=True), \
             patch("dimensigon.use_cases.lock.get_servers_from_scope", return_value=peers), \
             patch("dimensigon.use_cases.lock.Catalog.max_catalog", return_value="20261129.200000.000000+0000"), \
             patch("dimensigon.use_cases.lock._make_auth", return_value=None), \
             patch("dimensigon.use_cases.lock.async_post", side_effect=fake_async_post), \
             patch.dict("os.environ", {"DM_LOCK_GRACE_TIMEOUT": "0.05", "DM_LOCK_TIMEOUT": "0.5"}):
            t0 = _time.monotonic()
            with lock_scope(Scope.CATALOG) as applicant:
                assert len(applicant) == 5
            elapsed = _time.monotonic() - t0

        # Majority write completes well under 2 seconds (never waits 10s for blackholed nodes)
        assert elapsed < 1.0, f"Majority lock took {elapsed:.2f}s (expected < 1.0s)"
        assert set(locked_calls) == {peers[0], peers[1], peers[2]}
        assert set(unlocked_calls) == {peers[0], peers[1], peers[2]}

    def test_minority_quorum_2_of_5_fails_fast_with_503_quorum_not_reached(self):
        import time as _time
        from dimensigon.domain.entities.locker import Scope
        from dimensigon.use_cases.lock import lock_scope
        from dimensigon.web import errors
        from dimensigon.web.network import Response as NetResponse

        peers = [_FakeServer(id=f"srv-{i}", name=f"node-{i}") for i in range(5)]
        majority_partition = {peers[2], peers[3], peers[4]}
        unlocked_calls = []

        async def fake_async_post(server, endpoint, **kwargs):
            if endpoint == "api_1_0.locker_prevent":
                if server in majority_partition:
                    await asyncio.sleep(0.15)
                    return NetResponse(exception=TimeoutError("dropped"), server=server)
                return NetResponse(msg={"CATALOG": "PREVENTING"}, code=200, server=server)
            elif endpoint == "api_1_0.locker_unlock":
                unlocked_calls.append(server)
                return NetResponse(msg={"CATALOG": "UNLOCKED"}, code=200, server=server)

        with patch("dimensigon.use_cases.lock.locker_scope_enabled", return_value=True), \
             patch("dimensigon.use_cases.lock.get_servers_from_scope", return_value=peers), \
             patch("dimensigon.use_cases.lock.Catalog.max_catalog", return_value="20261129.200000.000000+0000"), \
             patch("dimensigon.use_cases.lock._make_auth", return_value=None), \
             patch("dimensigon.use_cases.lock.async_post", side_effect=fake_async_post), \
             patch.dict("os.environ", {"DM_LOCK_TIMEOUT": "0.2"}):
            t0 = _time.monotonic()
            with pytest.raises(errors.QuorumNotReached) as exc_info:
                with lock_scope(Scope.CATALOG):
                    pass
            elapsed = _time.monotonic() - t0

        err = exc_info.value
        assert err.status_code == 503
        assert err.granted == 2
        assert err.required == 3
        assert err.total == 5
        assert elapsed < 1.0
        # Local 2 peers must be cleanly unlocked immediately (no retries on unreachable quorum)
        assert set(unlocked_calls) == {peers[0], peers[1]}

    def test_contention_409_retries_and_succeeds(self):
        from dimensigon.domain.entities.locker import Scope
        from dimensigon.use_cases.lock import lock_scope
        from dimensigon.web.network import Response as NetResponse

        peers = [_FakeServer(id=f"srv-{i}", name=f"node-{i}") for i in range(3)]
        for p in peers:
            p._me = False
        attempt_counter = {"n": 0}

        async def fake_async_post(server, endpoint, **kwargs):
            if endpoint == "api_1_0.locker_prevent":
                if server is peers[1] and attempt_counter["n"] == 0:
                    attempt_counter["n"] += 1
                    return NetResponse(msg={"error": {"type": "StatusLockerError"}}, code=409, server=server)
                if server is peers[2] and attempt_counter["n"] <= 1:
                    return NetResponse(msg={"error": {"type": "StatusLockerError"}}, code=409, server=server)
                return NetResponse(msg={"CATALOG": "PREVENTING"}, code=200, server=server)
            elif endpoint in ("api_1_0.locker_lock", "api_1_0.locker_unlock"):
                return NetResponse(msg={"CATALOG": "OK"}, code=200, server=server)

        with patch("dimensigon.use_cases.lock.locker_scope_enabled", return_value=True), \
             patch("dimensigon.use_cases.lock.get_servers_from_scope", return_value=peers), \
             patch("dimensigon.use_cases.lock.Catalog.max_catalog", return_value="20261129.200000.000000+0000"), \
             patch("dimensigon.use_cases.lock._make_auth", return_value=None), \
             patch("dimensigon.use_cases.lock.async_post", side_effect=fake_async_post), \
             patch("dimensigon.use_cases.lock.time.sleep"):
            with lock_scope(Scope.CATALOG) as applicant:
                assert len(applicant) == 3

        assert attempt_counter["n"] == 1

    def test_dm_proxy_connect_timeout_env_override(self):
        app = Flask(__name__)
        local_srv = SimpleNamespace(id="local-id", name="dm-master")
        dest_srv = MagicMock()
        dest_srv.url.return_value = "https://10.42.55.12:20194"

        with app.test_request_context("/ping", method="POST", json={}):
            g.server = local_srv
            with patch.dict("os.environ", {"DM_PROXY_CONNECT_TIMEOUT": "2.5"}), \
                 patch("dimensigon.web.decorators.requests.request") as mock_req:
                from flask import request as flask_request
                _proxy_request(flask_request, dest_srv)
                _, kwargs = mock_req.call_args
                assert kwargs["timeout"] == (2.5, defaults.TIMEOUT_REQUEST)
