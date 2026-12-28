"""No network access, live threads, auth files, or Codex installation required."""

import json
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest

from codex_exporter import cloud_rpc as rpc


def _item(key="m", **extra):
    return {"id": key, "type": "agentMessage", "text": "hello", **extra}


def _turn(key="t", **extra):
    return {"id": key, "status": "completed", "itemsView": "full",
            "items": [_item(key + "-m")], **extra}


def _page(*data, cursor=None):
    return {"data": list(data), "nextCursor": cursor}


def _thread(**extra):
    return {"thread": {"id": "thr", "sessionId": "root", "historyMode": "paginated",
                       "updatedAt": 1, "turns": [], **extra}}


@pytest.fixture
def mock_server(monkeypatch):
    def provide(*queue):
        calls = []

        class Client:
            stdio = False

            def call(self, method, params):
                calls.append((method, params.copy()))
                expected, response = queue[len(calls) - 1]
                assert method == expected
                if isinstance(response, Exception):
                    raise response
                return response

        @contextmanager
        def session(*_):
            yield Client()

        monkeypatch.setattr(rpc, "_connection", session)
        return calls

    return provide


def test_paginated_read_hydrates_nonfull_items_without_losing_lifecycle_or_extra_fields(mock_server):
    started = {"turnId": "b", "item": _item("b1", x=23), "startedAtMs": 123}
    finished = {"turnId": "b", "item": _item("b2"), "completedAtMs": 456}
    calls = mock_server(
        ("thread/read", _thread(custom={"source": "persisted"})),
        ("thread/turns/list", _page(_turn("a"), cursor="opaque +/=☃")),
        ("thread/turns/list", _page(_turn("b", items=[_item("b1")], itemsView="summary",
                                          status="inProgress", itemCount=2))),
        ("thread/items/list", _page(started, cursor="next item")),
        ("thread/items/list", _page(finished)),
        ("thread/read", _thread(updatedAt=2)),
    )
    progress = []
    result = rpc.read_thread("thr", progress=lambda *args: progress.append(args))
    thread = result["thread"]
    assert thread["sessionId"] == "root"
    assert thread["custom"] == {"source": "persisted"}
    assert [turn["id"] for turn in thread["turns"]] == ["a", "b"]
    assert thread["turns"][1]["itemsView"] == "full"
    assert thread["turns"][1]["items"] == [_item("b1", x=23, startedAtMs=123),
                                           _item("b2", completedAtMs=456)]
    assert calls[0][1] == {"threadId": "thr", "includeTurns": False}
    assert calls[1][1]["itemsView"] == "full"
    assert calls[1][1]["sortDirection"] == calls[3][1]["sortDirection"] == "asc"
    assert calls[2][1]["cursor"] == "opaque +/=☃"
    assert calls[3][1]["turnId"] == "b"
    assert calls[4][1]["cursor"] == "next item"
    stats = result["rpc"]
    assert stats["turn_pages"] == stats["item_pages"] == 2
    assert stats["active"] and stats["updated_at_changed"] and not stats["atomic_snapshot"]
    assert stats["pagination_exhausted"] and stats["item_count"] == 3
    assert progress[-1][0] == 2


def test_read_deferred_item_and_verify_exact_identity(mock_server):
    deferred = {"turnId": "t", "item": _item(), "outputDeferred": True}
    hydrated = {"turnId": "t", "item": _item(text="retained")}
    calls = mock_server(
        ("thread/read", _thread()),
        ("thread/turns/list", _page(_turn(itemsView="notLoaded", items=[]))),
        ("thread/items/list", _page(deferred)),
        ("thread/items/read", {"data": [hydrated]}),
        ("thread/read", _thread()),
    )
    result = rpc.read_thread("thr")
    assert result["thread"]["turns"][0]["items"] == [_item(text="retained")]
    assert result["rpc"]["deferred_items_read"] == 1
    assert calls[3][1] == {"turnId": "t", "threadId": "thr", "itemIds": ["m"]}


@pytest.mark.parametrize("bad_page", [
    {"data": [_turn()]}, {"nextCursor": None}, _page(_turn(), cursor=True),
    _page(_turn(), cursor=""), _page(_turn(), _turn()), _page(_turn(id="")),
    _page(_turn(items=[_item(), _item()])), _page(_turn(threadId="unrelated")),
    _page(_turn(itemCount=9)), _page(_turn(itemsView="unknown")),
    _page(_turn(items=[{"type": "userMessage"}])), _page(_turn(items=[{"id": "x"}])),
])
def test_refuse_invalid_turn_pages(mock_server, bad_page):
    mock_server(("thread/read", _thread()), ("thread/turns/list", bad_page))
    with pytest.raises(rpc.CloudRPCError):
        rpc.read_thread("thr")


@pytest.mark.parametrize("bad_page", [
    _page({"turnId": "wrong", "item": _item("one")}),
    _page({"turnId": "t", "item": _item("one")}, {"turnId": "t", "item": _item("one")}),
    _page({"turnId": "t", "item": _item("unexpected")}),
    _page(),
])
def test_refuse_missing_or_cross_turn_items(mock_server, bad_page):
    mock_server(("thread/read", _thread()),
                ("thread/turns/list", _page(_turn(itemsView="summary", items=[_item("one")]))),
                ("thread/items/list", bad_page))
    with pytest.raises(rpc.CloudRPCError):
        rpc.read_thread("thr")


def test_no_empty_or_foreign_thread_success(mock_server):
    mock_server(("thread/read", _thread(id="other")))
    with pytest.raises(rpc.CloudRPCError, match="different thread"):
        rpc.read_thread("thr")
    mock_server(("thread/read", _thread()), ("thread/turns/list", _page()),
                ("thread/read", _thread()))
    with pytest.raises(rpc.CloudRPCError, match="No persisted items"):
        rpc.read_thread("thr")


def test_cycle_fails_even_on_empty_page(mock_server):
    mock_server(("thread/read", _thread()),
                ("thread/turns/list", _page(_turn(), cursor="A")),
                ("thread/turns/list", _page(cursor="B")),
                ("thread/turns/list", _page(cursor="A")))
    with pytest.raises(rpc.CloudRPCError, match="cursor"):
        rpc.read_thread("thr")


@pytest.mark.parametrize("history,code", [("legacy", -32600), ("paginated", -32601)])
def test_no_fallback_on_access_error_or_paginated_store(mock_server, history, code):
    mock_server(("thread/read", _thread(historyMode=history)),
                ("thread/turns/list", rpc._ServerError("thread/turns/list", code)))
    with pytest.raises(rpc.CloudRPCError, match=str(code)):
        rpc.read_thread("thr")


def test_legacy_read_only_fallback(mock_server):
    old_turn = _turn()
    del old_turn["itemsView"]
    calls = mock_server(("thread/read", _thread(historyMode="legacy")),
                        ("thread/turns/list", rpc._ServerError("thread/turns/list", -32601)),
                        ("thread/read", _thread(historyMode="legacy", turns=[old_turn])))
    result = rpc.read_thread("thr")
    assert result["rpc"]["legacy_include_turns"]
    assert not result["rpc"]["pagination_exhausted"]
    assert result["thread"]["turns"][0]["items"][0]["text"] == "hello"
    assert calls[-1][1]["includeTurns"]


def test_discovery_for_all_source_kinds_exhausts_pages_or_honors_limit(mock_server):
    pages = [("thread/list", _page({"id": "a"}, cursor="cursor-2")),
             ("thread/list", _page({"id": "b"}))]
    calls = mock_server(*pages)
    assert [x["id"] for x in rpc.list_threads(archived=True)] == ["a", "b"]
    assert calls[0][1]["archived"] and calls[0][1]["modelProviders"] == []
    assert "appServer" in calls[0][1]["sourceKinds"]
    assert calls[1][1]["cursor"] == "cursor-2"
    calls = mock_server(*pages)
    assert rpc.list_threads(limit=1) == [{"id": "a"}]
    assert len(calls) == 1
    with pytest.raises(rpc.CloudRPCError):
        rpc.list_threads(limit=0)


@pytest.mark.parametrize("endpoint,env", [
    ("https://example.invalid", None), ("ws://example.invalid", "NAMED_TOKEN"),
    ("wss://example.invalid", None), ("wss://secret@example.invalid", "NAMED_TOKEN"),
    ("ws://127.0.0.1:1234?auth=secret", "NAMED_TOKEN"), ("ws://[::1]#x", None),
    ("ws://127.0.0.1:0", None), ("ws://127.0.0.1:65536", None),
    ("ws://localhost", "bad token field"), ("ws://127.0.0.1", "EMPTY_TOKEN"),
    ("ws://127.0.0.1\n", None), ("ws://127.0.0.1", "MULTILINE_TOKEN"),
    ("stdio", "NAMED_TOKEN"),
])
def test_reject_unsafe_endpoint_and_credential_forms(monkeypatch, endpoint, env):
    monkeypatch.setenv("NAMED_TOKEN", "secret")
    monkeypatch.setenv("EMPTY_TOKEN", "")
    monkeypatch.setenv("MULTILINE_TOKEN", "secret\r\nHeader: bogus")
    with pytest.raises(rpc.CloudRPCError) as caught:
        rpc.list_threads(endpoint=endpoint, token_env=env)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("timeout", [-1, 0, float("nan"), float("inf"), True])
def test_invalid_timeout_cannot_start_server(timeout):
    with pytest.raises(rpc.CloudRPCError, match="timeout"):
        rpc.list_threads(timeout=timeout)


class Socket:
    def __init__(self, *messages):
        self.messages = iter(messages)
        self.sent = []

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self, timeout):
        return next(self.messages)

    def close(self):
        pass


@pytest.mark.parametrize("response", [
    '[]', '{}', 'not json', '{"id":1,"result":{"n":NaN}}',
    '{"id":1,"result":{"n":1,"n":2}}', '{"id":true,"result":{}}',
    '{"id":2,"result":{}}', '{"id":1,"method":"approval/request"}',
    '{"id":1,"error":{"message":"secret","code":-32600}}',
    '{"id":1,"result":{},"error":{"code":-32600}}',
])
def test_envelope_validation_and_error_privacy(response):
    socket = Socket(response)
    with pytest.raises(rpc.CloudRPCError) as caught:
        rpc._Client(socket, 2, False).call("thread/list", {})
    assert "secret" not in str(caught.value)
    assert len(socket.sent) == 1


def test_busy_retry_notification_interleaving_handshake_and_read_only(monkeypatch):
    monkeypatch.setattr(rpc.time, "sleep", lambda _: None)
    socket = Socket('{"id":1,"result":{}}', '{"method":"status/changed"}',
                    '{"id":2,"error":{"code":-32001}}', '{"id":3,"result":{"data":[]}}')
    client = rpc._Client(socket, 2, False)
    client.call("initialize", {})
    assert client.call("thread/list", {}) == {"data": []}
    with pytest.raises(rpc.CloudRPCError):
        client.call("thread/resume", {})
    assert [packet["method"] for packet in socket.sent] == [
        "initialize", "initialized", "thread/list", "thread/list",
    ]


def test_silent_or_stuck_transport_cannot_block_a_read():
    stop = threading.Event()

    class Silent(Socket):
        def recv(self, timeout):
            stop.wait(2)

    try:
        with pytest.raises(rpc.CloudRPCError, match="Timed out"):
            rpc._Client(Silent(), 0.05, False).call("thread/list", {})
    finally:
        stop.set()


def test_real_stdio_framing_and_process_cleanup(monkeypatch, tmp_path):
    script = tmp_path / "server.py"
    script.write_text(
        'import json,sys\n'
        'for line in sys.stdin:\n'
        '    req=json.loads(line)\n'
        '    if req["method"]=="initialized": continue\n'
        '    print(json.dumps({"method":"remoteControl/status/changed"}),flush=True)\n'
        '    result={} if req["method"]=="initialize" else {"data":[{"id":"abc"}],"nextCursor":None}\n'
        '    print(json.dumps({"id":req["id"],"result":result}),flush=True)\n',
        encoding="utf-8",
    )
    popen = subprocess.Popen
    children = []

    def launch(argv, **kwargs):
        assert argv[1:] == ["app-server", "--listen", "stdio://"]
        children.append(popen([sys.executable, str(script)], **kwargs))
        return children[-1]

    monkeypatch.setattr(shutil, "which", lambda _: sys.executable)
    monkeypatch.setattr(subprocess, "Popen", launch)
    assert rpc.list_threads(endpoint="stdio://", timeout=5) == [{"id": "abc"}]
    assert children[0].poll() is not None


def test_websocket_token_only_in_handshake(monkeypatch):
    mod = pytest.importorskip("websockets.sync.client")
    socket = Socket('{"id":1,"result":{}}', '{"id":2,"result":{"data":[],"nextCursor":null}}')
    received = {}

    def connect(target, **kwargs):
        received.update(kwargs)
        return socket

    monkeypatch.setenv("CLOUD_TEST_TOKEN", "synthetic-secret")
    monkeypatch.setattr(mod, "connect", connect)
    assert rpc.list_threads(endpoint="wss://rpc.example.invalid", token_env="CLOUD_TEST_TOKEN") == []
    assert received["additional_headers"] == {"Authorization": "Bearer synthetic-secret"}
    assert received["logger"].disabled and received["proxy"] is None
    assert "synthetic-secret" not in json.dumps(socket.sent)


@pytest.mark.parametrize("response", [
    {"nextCursor": None, "hasMore": True, "data": []},
    {"nextCursor": None, "truncated": True, "data": []},
    {"nextCursor": "oops", "hasMore": False, "data": []},
])
def test_contradictory_pagination_cannot_report_completion(mock_server, response):
    mock_server(("thread/list", response))
    with pytest.raises(rpc.CloudRPCError, match="pagination"):
        rpc.list_threads()


def test_changing_turn_count_cannot_report_completion(mock_server):
    mock_server(("thread/read", _thread(turnCount=1)),
                ("thread/turns/list", _page(_turn())),
                ("thread/read", _thread(turnCount=2)))
    with pytest.raises(rpc.CloudRPCError, match="turn count"):
        rpc.read_thread("thr")


def test_real_authenticated_websocket_handshake_rejects_redirect(monkeypatch):
    server = pytest.importorskip("websockets.sync.server")
    seen = []

    def redirect(conn, request):
        seen.append((request.path, request.headers.get("Authorization")))
        response = conn.respond(302, "Moved")
        response.headers["Location"] = "/elsewhere"
        return response

    def no_exchange(_):
        raise AssertionError("A redirect must not produce a WebSocket connection")

    monkeypatch.setenv("RPC_TEST_BEARER", "synthetic-token")
    with server.serve(no_exchange, "127.0.0.1", 0, process_request=redirect) as service:
        pump = threading.Thread(target=service.serve_forever, daemon=True)
        pump.start()
        try:
            url = f"ws://127.0.0.1:{service.socket.getsockname()[1]}/original"
            with pytest.raises(rpc.CloudRPCError, match="Could not connect") as caught:
                rpc.list_threads(endpoint=url, token_env="RPC_TEST_BEARER", timeout=3)
            assert "synthetic-token" not in str(caught.value)
            assert seen == [("/original", "Bearer synthetic-token")]
        finally:
            service.shutdown()
            pump.join(timeout=2)
