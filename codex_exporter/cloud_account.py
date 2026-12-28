"""Read supplied offline history records without unzipping an account to disk.

Recognize Thread objects and thread/read envelopes, arrays, named thread
collections and JSON Lines. These are structural matches, not a promise about
the layout, delivery or completeness of any account export. An ordinary
ChatGPT conversation graph is considered only for an exact requested ID.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import zipfile

from .cloud_records import _summary
from .cloud_sources import _ID, _UUID, _invalid_number, _strict_pairs

_SMALL = 32 * 1024 * 1024
_SUFFIXES = {".json", ".jsonl", ".ndjson"}
_HISTORIES = re.compile(r"(?:^|[_. -])(?:codex|threads?|sessions?)(?:[_. -]|$)", re.I)
_CONVERSATIONS = re.compile(r"conversations?(?:[-_]\d+)?", re.I)
_WRAPPERS = {"thread", "threads", "result", "codex", "codex_threads", "codexThreads", "conversations"}


def _candidate(name, allow_graphs):
    parts = PurePosixPath(name.replace("\\", "/"))
    if parts.suffix.casefold() not in _SUFFIXES:
        return False
    if any(part.startswith(".") or part == "__MACOSX" for part in parts.parts if part != ".."):
        return False
    if _CONVERSATIONS.fullmatch(parts.stem) and not any("codex" in p.lower() for p in parts.parts[:-1]):
        return allow_graphs
    return (any(_HISTORIES.search(part) for part in parts.parts)
            or bool(_UUID.fullmatch(parts.stem)) or parts.stem.casefold() == "export")


def _sources(path, allow_graphs):
    """Yield member streams with no text/path interpolation or archive extraction."""
    if path.is_file() and path.suffix.casefold() == ".zip":
        with zipfile.ZipFile(path) as archive:
            seen = set()
            for info in archive.infolist():
                if info.is_dir() or not _candidate(info.filename, allow_graphs):
                    continue
                name = info.filename.replace("\\", "/")
                parts = name.split("/")
                kind = stat.S_IFMT(info.external_attr >> 16)
                if (any(part in ("", ".", "..") or ":" in part for part in parts)
                        or kind not in (0, stat.S_IFREG) or info.flag_bits & 1):
                    raise ValueError("Unsafe, encrypted or nonregular account history member.")
                if name.casefold() in seen:
                    raise ValueError("Duplicate account history member name.")
                seen.add(name.casefold())
                with archive.open(info) as stream:
                    yield name, info.file_size, stream
    elif path.is_dir():
        root = path.resolve()
        for current, dirs, files in os.walk(root, onerror=_raise):
            here = Path(current)
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not _linked(here / d))
            for file in sorted(files):
                member = here / file
                name = member.relative_to(root).as_posix()
                if not _candidate(name, allow_graphs):
                    continue
                if _linked(member) or not member.is_file() or not member.resolve().is_relative_to(root):
                    raise ValueError("Account history member is not an ordinary file inside the selected directory.")
                with member.open("rb") as stream:
                    yield name, os.fstat(stream.fileno()).st_size, stream
    elif path.is_file() and path.suffix.casefold() in _SUFFIXES:
        with path.open("rb") as stream:
            yield path.name, os.fstat(stream.fileno()).st_size, stream
    else:
        raise ValueError("Expected an account export ZIP, directory, JSON or JSON Lines file.")


def _linked(path):
    info = path.lstat()
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _raise(exc):
    raise exc


def _check(record):
    if "mapping" in record and "turns" in record:
        raise ValueError("Mixed conversation graph and Codex thread identities.")
    for page in (record, record.get("pagination"), record.get("pageInfo")):
        if not isinstance(page, dict):
            continue
        if (page.get("error") is not None or page.get("errors")
                or any(page.get(k) for k in ("hasMore", "has_more", "hasNextPage", "hasMoreTurns",
                                            "has_more_turns", "turnsTruncated", "turns_truncated", "truncated"))
                or any(page.get(k) is not None for k in ("nextCursor", "next_cursor",
                                                          "turnsNextCursor", "turns_next_cursor"))):
            raise ValueError("Account history contains an error or outstanding pages.")


def _unpack(value, depth=0, *, required=False):
    if depth > 12:
        raise ValueError("Account history containers are too deeply nested.")
    if isinstance(value, list):
        for item in value:
            yield from _unpack(item, depth + 1, required=required)
    elif isinstance(value, dict):
        _check(value)
        if "turns" in value or "mapping" in value:
            yield value
            return
        fields = _WRAPPERS.intersection(value)
        if len(fields) > 1:
            raise ValueError("Ambiguous account history containers in one object.")
        if fields:
            child = value[fields.pop()]
            if not isinstance(child, (dict, list)):
                raise ValueError("Malformed account history container.")
            yield from _unpack(child, depth + 1, required=True)
            return
        if required:
            raise ValueError("A history collection contains a record without a complete thread or graph.")
    elif required:
        raise ValueError("A history collection contains a non-object entry.")


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        return _invalid_number(value)
    return number


def _load(data):
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_strict_pairs,
                      parse_float=_finite, parse_constant=_invalid_number)


def _stream(stream):
    """Stream large arrays and wrapper collections one complete history at a time."""
    try:
        import ijson
    except ImportError as exc:
        raise RuntimeError("For large account JSON install the streaming reader with python -m pip install ijson.") from exc
    prefix = stream.read(3)
    if prefix != b"\xef\xbb\xbf":
        stream.seek(0)
    events = iter(ijson.basic_parse(stream))

    def read_one(token):
        event, value = token
        if event == "start_map":
            obj = {}
            for kind, key in events:
                if kind == "end_map":
                    return obj
                if kind != "map_key" or key in obj:
                    raise ValueError("Invalid or duplicate object key in account JSON.")
                obj[key] = read_one(next(events))
        elif event == "start_array":
            seq = []
            for token in events:
                if token[0] == "end_array":
                    return seq
                seq.append(read_one(token))
        elif event == "number":
            return value if isinstance(value, int) else _finite(value)
        elif event in {"string", "boolean", "null"}:
            return value
        raise ValueError("Incomplete account JSON value.")

    def walk(token, depth=0, *, required=False):
        if depth > 12:
            raise ValueError("Account history containers are too deeply nested.")
        if token[0] == "start_array":
            for child in events:
                if child[0] == "end_array":
                    return
                yield from walk(child, depth + 1, required=required)
        elif token[0] == "start_map":
            obj, envelope = {}, False
            for kind, key in events:
                if kind == "end_map":
                    _check(obj)
                    if envelope and ("turns" in obj or "mapping" in obj):
                        raise ValueError("Mixed account history record and collection.")
                    if not envelope:
                        yield from _unpack(obj, depth, required=required)
                    return
                if kind != "map_key" or key in obj:
                    raise ValueError("Invalid or duplicate object key in account JSON.")
                child = next(events)
                if key in _WRAPPERS and child[0] in ("start_array", "start_map") and "turns" not in obj and "mapping" not in obj:
                    if envelope:
                        raise ValueError("Ambiguous account history containers in one object.")
                    envelope = True
                    obj[key] = None
                    yield from walk(child, depth + 1, required=True)
                else:
                    obj[key] = read_one(child)
        else:
            if required:
                raise ValueError("A history collection contains a non-object entry.")
            read_one(token)

    try:
        yield from walk(next(events))
        if next(events, None) is not None:
            raise ValueError("Trailing data in account history JSON.")
    except (ijson.JSONError, StopIteration, RecursionError, OverflowError):
        raise ValueError("Invalid, truncated or excessively nested account history JSON.") from None


def _records(name, size, stream):
    if Path(name).suffix.casefold() in {".jsonl", ".ndjson"}:
        for line in stream:
            if line.strip():
                yield from _unpack(_load(line))
    elif size <= _SMALL:
        yield from _unpack(_load(stream.read()))
    else:
        yield from _stream(stream)


def _branch(graph, sid):
    """Project only the explicitly requested conversation's current parent chain."""
    from .chatgpt_archive import _extract_text
    nodes, key = graph.get("mapping"), graph.get("current_node")
    if not isinstance(nodes, dict) or not isinstance(key, str) or not key:
        raise ValueError("The requested conversation has no usable current branch.")
    chain, seen = [], set()
    while key is not None:
        if not isinstance(key, str) or key in seen or not isinstance(nodes.get(key), dict):
            raise ValueError("Broken or cyclic parent chain in the requested conversation.")
        seen.add(key)
        node = nodes[key]
        if node.get("id") is not None and node["id"] != key:
            raise ValueError("Inconsistent node identity in the requested conversation.")
        chain.append((key, node))
        key = node.get("parent")
    turns = []
    hidden = 0
    for key, node in reversed(chain):
        msg = node.get("message")
        if not msg:
            continue
        if not isinstance(msg, dict):
            raise ValueError("Malformed message in the requested conversation.")
        metadata, content = msg.get("metadata"), msg.get("content")
        if ((isinstance(metadata, dict) and metadata.get("is_visually_hidden_from_conversation"))
                or (isinstance(content, dict) and content.get("content_type") in
                    ("model_editable_context", "user_editable_context"))):
            hidden += 1
            continue
        author = msg.get("author")
        role = author.get("role") if isinstance(author, dict) else msg.get("role")
        if role not in {"user", "assistant", "tool"}:
            continue
        if not turns or role == "user":
            turns.append({"id": "account-turn-" + str(len(turns) + 1), "items": []})
        body = "\n\n".join(_extract_text(msg.get("content")))
        item = {"id": key}
        if msg.get("create_time") is not None:
            item["createdAt"] = msg["create_time"]
        if role == "user":
            item.update(type="userMessage", content=[{"type": "text", "text": body}])
        else:
            item.update(type="agentMessage" if role == "assistant" else "visibleActivity", text=body)
        turns[-1]["items"].append(item)
    return ({"id": sid, "name": graph.get("title"), "turns": turns, "accountConversation": graph},
            {"scope": "chatgpt_mapping_current_branch", "codex_origin_verified": False,
             "synthetic_turn_ids": True, "mapping_nodes": len(nodes), "current_branch_nodes": len(chain),
             "hidden_messages_skipped": hidden,
             "projection": "Only current-branch user, assistant and tool messages rendered, excluding "
                           "explicitly hidden messages and editable context. "
                           "The complete supplied graph remains in the unfiltered source copy."})


def iter_threads(path: Path, *, wanted: set[str] | None = None):
    """Read eligible records independently. Exhaust the iterator before publishing results."""
    seen = set()
    for name, size, stream in _sources(Path(path), bool(wanted)):
        for index, obj in enumerate(_records(name, size, stream), 1):
            graph = "mapping" in obj and "turns" not in obj
            if graph and not wanted:
                continue
            sid = obj.get("id") or (obj.get("conversation_id") if graph else None)
            if not isinstance(sid, str) or not _ID.fullmatch(sid):
                if graph:
                    continue
                raise ValueError("Missing or invalid Codex thread identity in the supplied export.")
            if wanted is not None and sid not in wanted:
                continue
            if graph and obj.get("conversation_id") and obj["conversation_id"] != sid:
                raise ValueError("Conflicting ID fields in the requested conversation.")
            identity = sid.lower() if _UUID.fullmatch(sid) else sid
            if identity in seen:
                raise ValueError("Duplicate thread ID in the supplied account export. Select one snapshot.")
            seen.add(identity)
            info = {"capture": "account_export", "scope": "provided_thread",
                    "source_member": name, "source_member_bytes": size, "record_index": index,
                    "server_completeness_verified": False}
            if graph:
                obj, extra = _branch(obj, sid)
                info.update(extra)
            _summary(obj, info)  # Listings and exports share the same history validation.
            yield obj, info
