"""``POST /v1/systemone``: passthrough, request log, cost and upstream failure."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from loom.config import LoomConfig, SystemOneConfig, SystemOneUpstream
from loom.gateway.auth import check_request_auth

REQUEST = {
    "model": "jev-1.14.0",
    "state": "a short text",
    "questions": {
        "a": {"type": "noul", "question": "private question"},
        "b": {"type": "noul", "question": "another"},
        "c": {"type": "choice", "question": "pick", "choices": ["x", "y"]},
    },
}
ANSWER = (b'{"model": "jev-1.14.0-build7",  "answers": {"a": 0.9},'
          b' "usage": {"input_tokens": 1000000, "output_tokens": 12}}')


class _Audit:
    def __init__(self):
        self.requests = []

    def log_request(self, **kwargs):
        self.requests.append(kwargs)

    def log_metrics(self, **kwargs):
        pass


@pytest.fixture
def gateway():
    from loom.gateway.app import app

    gw = app.state.gateway
    saved = (gw.config, gw.storage, gw.audit, gw.systemone_client)
    gw.config, gw.storage, gw.audit = LoomConfig(), None, _Audit()
    seen = []

    def use(handler):
        def wrapped(request):
            seen.append(request)
            return handler(request)
        gw.systemone_client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))

    try:
        yield app, gw, use, seen
    finally:
        gw.config, gw.storage, gw.audit, gw.systemone_client = saved


def _post(app, body=REQUEST, headers=None):
    return TestClient(app).post(
        "/v1/systemone", json=body,
        headers=headers or {"Authorization": "Bearer provider-key"},
    )


def test_passthrough_log_and_cost(gateway):
    app, gw, use, seen = gateway
    use(lambda r: httpx.Response(200, content=ANSWER,
                                 headers={"content-type": "application/json"}))
    resp = _post(app)
    assert (resp.status_code, resp.content) == (200, ANSWER)
    assert str(seen[0].url) == "https://api.typesafe.ai/v1/systemone"
    assert seen[0].headers["authorization"] == "Bearer provider-key"
    assert json.loads(seen[0].content) == REQUEST
    row = gw.audit.requests[-1]
    assert row["provider"] == "typesafe"
    assert row["model"] == "jev-1.14.0-build7"
    assert row["requested_model"] == "jev-1.14.0"
    assert (row["tokens_in"], row["tokens_out"], row["status_code"]) == (1000000, 12, 200)
    assert row["cost_estimate"] == pytest.approx(0.042)
    assert row["tags"] == {"questions": "3", "question_types": "choice=1,noul=2"}
    assert "private question" not in json.dumps(row, default=str)


@pytest.mark.parametrize("gateway_header", ["x-loom-gateway-key", "x-api-key"])
def test_gateway_key_is_not_forwarded(gateway, gateway_header):
    app, gw, use, seen = gateway
    use(lambda r: httpx.Response(200, content=ANSWER))
    _post(app, headers={gateway_header: "gk", "Authorization": "Bearer provider-key"})
    assert seen[0].headers["authorization"] == "Bearer provider-key"
    assert "gk" not in seen[0].headers.values()


def test_local_upstream_without_key_and_anthropic_token_dropped(gateway):
    app, gw, use, seen = gateway
    gw.config.systemone = SystemOneConfig(upstreams=[SystemOneUpstream(
        name="local", api_base="http://10.0.0.5:8000/v1", models=["local-*"])])
    use(lambda r: httpx.Response(200, content=ANSWER))
    resp = _post(app, {**REQUEST, "model": "local-a"},
                 headers={"Authorization": "Bearer sk-ant-oat-abc"})
    assert resp.status_code == 200
    assert str(seen[0].url) == "http://10.0.0.5:8000/v1/systemone"
    assert "authorization" not in seen[0].headers
    assert gw.audit.requests[-1]["cost_estimate"] == 0


def test_upstream_error_is_returned_unchanged_and_logged(gateway):
    app, gw, use, _ = gateway
    use(lambda r: httpx.Response(429, content=b'{"error": "slow down"}',
                                 headers={"retry-after": "3"}))
    resp = _post(app)
    assert (resp.status_code, resp.content) == (429, b'{"error": "slow down"}')
    assert resp.headers["retry-after"] == "3"
    assert gw.audit.requests[-1]["status_code"] == 429


def _raise(exc):
    def handler(request):
        raise exc("boom", request=request)
    return handler


@pytest.mark.parametrize("handler,status", [
    (_raise(httpx.ReadTimeout), 504),
    (_raise(httpx.ConnectError), 502),
    (lambda r: httpx.Response(200, content=b""), 502),
])
def test_upstream_failure_is_an_error(gateway, handler, status):
    app, gw, use, _ = gateway
    use(handler)
    resp = _post(app)
    assert resp.status_code == status
    assert "answers" not in resp.json() and resp.json()["error"]
    assert gw.audit.requests[-1]["status_code"] == status


def test_unknown_model_is_rejected(gateway):
    app, gw, use, seen = gateway
    use(lambda r: httpx.Response(200, content=ANSWER))
    assert _post(app, {**REQUEST, "model": "other"}).status_code == 400
    assert not seen


def test_oauth_token_does_not_replace_the_gateway_key():
    class _Storage:
        def list_gateway_keys(self):
            return [1]

        def validate_gateway_key(self, key):
            return False

    class _Gw:
        storage = _Storage()

    assert check_request_auth("/v1/systemone", "sk-ant-oat-x", "sk-ant-oat-x", _Gw(), True)
    assert check_request_auth("/v1/messages", "sk-ant-oat-x", "sk-ant-oat-x", _Gw(), True) is None


def test_upstreams_api_revisions_and_audit_filters(gateway, tmp_path):
    from loom.gateway.app import _load_systemone_upstreams
    from loom.storage.sqlite import LoomStorage

    app, gw, use, seen = gateway
    storage = LoomStorage(str(tmp_path / "loom.db"))
    storage.connect()
    storage.migrate()
    gw.storage = storage
    saved_keys = gw._gateway_keys_exist
    gw._gateway_keys_exist = False
    try:
        _load_systemone_upstreams(gw, storage)
        client = TestClient(app)
        assert client.get("/api/v1/systemone/upstreams").json()["revision"] == 1

        bad = client.put("/api/v1/systemone/upstreams", json={"upstreams": [
            {"name": "m", "api_base": "http://169.254.169.254", "models": ["*"]}]})
        assert bad.status_code == 422

        new = {"name": "local", "api_base": "http://127.0.0.1:9", "models": ["jev-*"]}
        put = client.put("/api/v1/systemone/upstreams", json={"upstreams": [new]})
        assert (put.status_code, put.json()["revision"]) == (200, 2)

        use(lambda r: httpx.Response(200, content=ANSWER))
        assert _post(app).status_code == 200
        assert str(seen[-1].url) == "http://127.0.0.1:9/v1/systemone"

        # A restart reads the saved revision, not the config default.
        gw.config = LoomConfig()
        _load_systemone_upstreams(gw, storage)
        assert gw.config.systemone.upstreams[0].name == "local"

        assert client.get("/api/audit/facets").json() == {
            "providers": ["local"], "models": ["jev-1.14.0-build7"]}
        hit = client.get("/api/audit?provider=local&model=jev-1.14.0-build7").json()
        assert hit["total"] == 1 and hit["entries"][0]["provider"] == "local"
        assert client.get("/api/audit?provider=typesafe").json()["total"] == 0
    finally:
        gw._gateway_keys_exist = saved_keys
        storage.close()
