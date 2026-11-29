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
