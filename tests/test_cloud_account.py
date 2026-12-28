"""Account import uses independently complete records and no live account."""
import json
import stat
import zipfile

import pytest

from codex_exporter import cloud_account as account
from codex_exporter.cloud_records import restore_thread, write_thread


def thread(sid):
    return {"id": sid, "name": "Synthetic", "turns": [{"id": "turn", "items": [
        {"id": "a", "type": "userMessage", "content": [{"type": "text", "text": "Read me"}]},
        {"id": "b", "type": "agentMessage", "text": "Done"},
    ]}]}


def save(p, value):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value), encoding="utf-8")
    return p


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("style", ["object", "rpc", "array", "nested"])
def test_single_and_collection_shapes(tmp_path, monkeypatch, stream, style):
    if stream:
        pytest.importorskip("ijson")
        monkeypatch.setattr(account, "_SMALL", 1)
    one = thread("one")
    one["largeInteger"] = 2 ** 100
    two = thread("two")
    payload = {"object": one, "rpc": {"result": {"thread": one}},
               "array": [one, {"thread": two}], "nested": {"result": {"threads": [one, two]}}}[style]
    file = save(tmp_path / "explicit.json", payload)
    records = list(account.iter_threads(file))
    assert [x[0] for x in records] == ([one] if style in ("object", "rpc") else [one, two])
    assert records[0][1]["server_completeness_verified"] is False
    assert records[0][1]["source_member_bytes"] == file.stat().st_size
    assert [x[0] for x in account.iter_threads(file, wanted={"one"})] == [one]


@pytest.mark.parametrize("mode", ["dir", "zip"])
def test_discovery_selects_histories_only(tmp_path, mode):
    root = tmp_path / "input"
    records = {"deeper/codex/part-000.json": json.dumps([thread("a")]),
               "deeper/threads.ndjson": "\n".join(json.dumps(thread(s)) for s in ("b","c")),
               "huge-irrelevant-data.json": "INVALID", "unrelated.dat": "INVALID",
               "other/secrets.json": "INVALID"}
    if mode == "dir":
        for name, text in records.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    else:
        root = tmp_path / "account.zip"
        with zipfile.ZipFile(root, "w") as z:
            for name, text in records.items():
                z.writestr(name, text)
    assert sorted(obj["id"] for obj, _ in account.iter_threads(root)) == ["a", "b", "c"]
    assert [obj["id"] for obj, _ in account.iter_threads(root, wanted={"b"})] == ["b"]
    assert not (tmp_path / "deeper").exists()


def test_mapping_requires_exact_request_and_keeps_graph_in_full_source(tmp_path):
    def node(parent, role, text):
        return {"parent": parent, "message": {"author": {"role": role},
                                              "content": {"parts": [text]}}}
    graph = {"id": "x", "current_node": "b", "mapping": {
        "a": node(None, "user", "Question"), "b": node("a", "assistant", "Answer"),
        "other": node("a", "assistant", "Alternate")}}
    f = save(tmp_path / "conversations-000.json", [graph])
    assert list(account.iter_threads(tmp_path)) == list(account.iter_threads(f)) == []
    assert list(account.iter_threads(tmp_path, wanted={"y"})) == []
    [(result, meta)] = list(account.iter_threads(tmp_path, wanted={"x"}))
    assert meta["scope"] == "chatgpt_mapping_current_branch" and meta["codex_origin_verified"] is False
    assert meta["mapping_nodes"] == 3 and meta["current_branch_nodes"] == 2
    assert "Answer" in str(result["turns"]) and "Alternate" not in str(result["turns"])
    out = tmp_path / "result.jsonl"
    write_thread(result, out, provenance=meta)
    assert restore_thread(out)["accountConversation"] == graph
    graph["mapping"]["a"]["parent"] = "b"
    save(f, [graph])
    with pytest.raises(ValueError, match="cyclic"):
        list(account.iter_threads(f, wanted={"x"}))


@pytest.mark.parametrize("payload", [
    {"threads": [thread("a"), thread("a")]},
    {"result": {"thread": thread("a"), "nextCursor": "more"}},
    {"threads": [thread("a")], "hasMore": True},
    {"thread": thread("a"), "error": "access denied"},
    {"id": "a", "turns": [{"id": "t", "items": [], "itemsView": "summary"}]},
    {"result": {"thread": {**thread("a"), "turnsTruncated": True}}},
])
@pytest.mark.parametrize("stream", [False, True])
def test_partial_and_duplicate_inputs_fail(tmp_path, monkeypatch, payload, stream):
    if stream:
        pytest.importorskip("ijson")
        monkeypatch.setattr(account, "_SMALL", 1)
    with pytest.raises(ValueError):
        list(account.iter_threads(save(tmp_path / "input.json", payload)))


@pytest.mark.parametrize("name", ["../threads.json", "/threads.json", "C:/codex.json", "codex/link.json"])
def test_unsafe_member_never_extracted(tmp_path, name):
    f = tmp_path / "export.zip"
    with zipfile.ZipFile(f, "w") as z:
        info = zipfile.ZipInfo(name)
        if "link" in name:
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, json.dumps(thread("x")))
    with pytest.raises(ValueError, match="Unsafe"):
        list(account.iter_threads(f))
    assert list(tmp_path.iterdir()) == [f]


def test_duplicate_members_refused(tmp_path):
    f = tmp_path / "export.zip"
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("threads.json", json.dumps(thread("a")))
        z.writestr("THREADS.JSON", json.dumps(thread("b")))
    with pytest.raises(ValueError, match="Duplicate"):
        list(account.iter_threads(f))


@pytest.mark.parametrize("stream", [False, True])
def test_duplicate_json_fields_refused(tmp_path, monkeypatch, stream):
    if stream:
        pytest.importorskip("ijson")
        monkeypatch.setattr(account, "_SMALL", 1)
    f = tmp_path / "export.json"
    f.write_text('{"threads":[{"id":"x","id":"y","turns":[]}]}', encoding="utf-8")
    with pytest.raises(ValueError, match="uplicate"):
        list(account.iter_threads(f))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("payload", [
    {"threads": [thread("a")], "pagination": {"has_more": True}},
    {"result": {"thread": thread("a")}, "pageInfo": {"hasNextPage": True}},
    {"threads": [thread("a"), {"id": "metadata-only"}]},
    {"threads": [thread("a"), None]},
    {**thread("a"), "mapping": {}},
])
def test_partial_or_ambiguous_history_collections(tmp_path, monkeypatch, stream, payload):
    if stream:
        pytest.importorskip("ijson")
        monkeypatch.setattr(account, "_SMALL", 1)
    with pytest.raises(ValueError):
        list(account.iter_threads(save(tmp_path / "history.json", payload)))


def test_hidden_context_is_only_retained_in_original_graph(tmp_path):
    graph = {"id": "chat", "current_node": "c", "mapping": {
        "a": {"parent": None, "message": {"author": {"role": "user"},
              "content": {"content_type": "user_editable_context", "parts": ["Private setup"]}}},
        "b": {"parent": "a", "message": {"author": {"role": "user"},
              "content": {"parts": ["Visible prompt"]}}},
        "c": {"parent": "b", "message": {"author": {"role": "assistant"},
              "metadata": {"is_visually_hidden_from_conversation": True},
              "content": {"parts": ["Unshown context"]}}}}}
    src = save(tmp_path / "conversations.json", [graph])
    [(result, info)] = list(account.iter_threads(src, wanted={"chat"}))
    assert info["hidden_messages_skipped"] == 2
    assert "Visible prompt" in str(result["turns"])
    assert "Private setup" not in str(result["turns"]) and "Unshown context" not in str(result["turns"])
    assert result["accountConversation"] == graph
