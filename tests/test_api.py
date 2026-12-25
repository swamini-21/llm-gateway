import fakeredis
import pytest
from fastapi.testclient import TestClient

from gateway import admin
from gateway.main import create_app
from gateway.providers import Kind
from gateway.shared import SharedRedis
from gateway.store import Store

from .helpers import OK, FakeProvider, fail, make_config

BODY = {"messages": [{"role": "user", "content": "my secret question"}]}


@pytest.fixture
def gateway(tmp_path):
    """Starts a gateway with scripted providers. Returns (post function, store)."""
    open_clients = []

    def start(main=(OK,), backup=(OK,), rpm=100, budget=1.0):
        store = Store(str(tmp_path / "gateway.db"))
        key = store.create_app("test-app", rpm, budget)
        config = make_config(retry={"max_attempts": 2, "backoff_base_s": 0, "deadline_s": 60})
        app = create_app(config, {"anthropic": FakeProvider(*main), "ollama": FakeProvider(*backup)},
                         store, SharedRedis(fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())))
        client = TestClient(app)
        client.__enter__()
        open_clients.append(client)

        def post(body=BODY, key=key):
            return client.post("/v1/chat/completions", json=body, headers={"authorization": f"Bearer {key}"})
        post.client = client
        return post, store

    yield start
    for client in open_clients:
        client.__exit__(None, None, None)


def test_answer_cost_and_log(gateway):
    post, store = gateway()
    r = post()
    body = r.json()
    assert r.status_code == 200
    assert body["choices"][0]["message"]["content"] == "hello"
    assert body["model"] == "claude-haiku-5-5"
    assert body["gateway"]["cost_usd"] == pytest.approx((10 * 0.10 + 5 * 0.50) / 1e6)
    row, = store.query("SELECT * FROM requests")
    assert row["request_id"] == r.headers["x-request-id"]
    assert (row["app"], row["status"], row["served_by"], row["used_fallback"]) == ("test-app", 200, "main", 0)


def test_fallback_is_visible_to_the_app(gateway):
    post, store = gateway(main=[fail()])
    info = post().json()["gateway"]
    assert info["served_by"] == "backup" and info["used_fallback"] is True
    assert [a["outcome"] for a in store.query("SELECT outcome FROM attempts ORDER BY position")] == \
        ["server_error", "server_error", "ok"]


def test_all_down_returns_503_and_charges_nothing(gateway):
    post, store = gateway(main=[fail()], backup=[fail(Kind.CONNECTION)])
    r = post()
    assert r.status_code == 503 and int(r.headers["retry-after"]) >= 1
    row, = store.query("SELECT * FROM requests")
    assert (row["status"], row["served_by"], row["cost_usd"]) == (503, None, 0)


def test_bad_key(gateway):
    post, _ = gateway()
    assert post(key="gw_wrong").status_code == 401
    assert post.client.post("/v1/chat/completions", json=BODY).status_code == 401


def test_rate_limit(gateway):
    post, _ = gateway(rpm=2)
    assert [post().status_code for _ in range(3)] == [200, 200, 429]
    assert post().json()["error"]["code"] == "rate_limited"


def test_budget(gateway):
    post, _ = gateway(budget=0.0005)  # one reservation is about $0.00104, more than the budget
    r = post()
    assert (r.status_code, r.json()["error"]["code"]) == (429, "budget_exceeded")
    assert post(BODY | {"max_tokens": 100}).status_code == 200


@pytest.mark.parametrize("change", [
    {"stream": True}, {"temperature": 0.5}, {"messages": []}, {"max_tokens": 0},
    {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "prefill"}]},
    {"messages": [{"role": "user", "content": "x" * 300_001}]}])
def test_unsupported_requests_are_refused_clearly(gateway, change):
    post, _ = gateway()
    r = post(BODY | change)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_request")


def test_unknown_route(gateway):
    post, _ = gateway()
    assert post(BODY | {"model": "gpt-4"}).status_code == 404


def test_prompts_and_keys_are_never_stored(gateway, tmp_path):
    post, store = gateway()
    post()
    dump = str([store.query(f"SELECT * FROM {t}") for t in ("apps", "requests", "attempts", "spend")])
    assert "secret question" not in dump and "hello" not in dump and "gw_" not in dump


def test_health(gateway):
    post, _ = gateway()
    assert post.client.get("/health").json() == {
        "status": "ok", "redis": "ok", "circuits": {"main": "closed", "backup": "closed"}}


def test_admin_commands(monkeypatch, tmp_path, capsys, gateway):
    post, _ = gateway(main=[fail()])
    post()
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "gateway.db"))
    admin.main(["create-app", "rag", "--rpm", "5"])
    assert "gw_" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        admin.main(["create-app", "rag"])
    admin.main(["report"])
    out = capsys.readouterr().out
    assert "test-app" in out and "server_error" in out
    admin.main(["delete-app", "rag"])
    admin.main(["list-apps"])
    out = capsys.readouterr().out
    assert "Deleted" in out and "5 requests/min" not in out
