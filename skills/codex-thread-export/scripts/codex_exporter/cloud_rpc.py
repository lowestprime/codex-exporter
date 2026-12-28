"""Read persisted thread history through the Codex app-server protocol.

Only an app-server with access to the selected store can supply its history.
No browser profile, ChatGPT cookie, or local auth file is inspected here.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager, suppress
from typing import Any, Callable
from urllib.parse import urlsplit

Progress = Callable[[int, str], None]
_DEFAULT_TIMEOUT = 60.0
_MAX_MESSAGE = 128 * 1024 * 1024
_MAX_PAGES = 100_000
# The default server filter excludes appServer, exec and subagent histories.
_SOURCES = ["cli", "vscode", "exec", "appServer", "subAgent", "subAgentReview",
            "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]
_READ_METHODS = {"initialize", "thread/read", "thread/list", "thread/turns/list",
                 "thread/items/list", "thread/items/read"}


class CloudRPCError(ValueError):
    """An app-server read failed or its returned history could not be verified."""


class _ServerError(CloudRPCError):
    def __init__(self, method: str, code: int):
        self.code = code
        hint = {
            -32601: "this store or server version does not support the requested history method",
            -32600: "check the thread ID, selected host, and account access",
            -32602: "the app-server rejected these parameters; check its protocol version",
            -32001: "the app-server is overloaded; retry later",
        }.get(code, "check the selected host, account access, and app-server version")
        # Error details from a remote app-server may include sensitive data.
        super().__init__(f"Codex {method} failed (RPC {code}): {hint}.")


def _timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (
        math.isfinite(value) and 0 < value <= threading.TIMEOUT_MAX
    ):
        raise CloudRPCError("The app-server timeout must be a finite positive number of seconds.")
    return float(value)


def _identity(obj: Any, kind: str) -> str:
    value = obj.get("id") if isinstance(obj, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise CloudRPCError(f"Missing or invalid {kind} ID in app-server history.")
    return value


def _unique(obj: Any, seen: set[str], kind: str) -> str:
    key = _identity(obj, kind)
    if key in seen:
        raise CloudRPCError(f"Duplicate {kind} ID in app-server history; retry a stable capture.")
    seen.add(key)
    return key


def _websocket(endpoint: str, token_env: str | None, timeout: float):
    try:
        uri = urlsplit(endpoint)
        if (not uri.hostname or uri.scheme not in ("ws", "wss") or uri.username is not None
                or uri.password is not None or "?" in endpoint or "#" in endpoint
                or "\\" in endpoint or any(ord(c) < 33 or ord(c) == 127 for c in endpoint)
                or uri.port == 0):
            raise ValueError
    except ValueError:
        raise CloudRPCError("Use a ws:// or wss:// app-server endpoint without embedded "
                            "credentials, query strings or fragments.") from None
    try:
        loopback = ipaddress.ip_address(uri.hostname).is_loopback
    except ValueError:
        loopback = uri.hostname == "localhost"
    if not loopback and (uri.scheme != "wss" or not token_env):
        raise CloudRPCError("A remote app-server requires wss:// and a bearer token environment "
                            "variable. For an SSH tunnel, connect to a loopback listener.")
    headers = {}
    if token_env is not None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
            raise CloudRPCError("Specify the name of the app-server token environment variable.")
        token = os.environ.get(token_env, "")
        if not re.fullmatch(r"[!-~]+", token):
            raise CloudRPCError("The named app-server token variable is empty or invalid.")
        headers["Authorization"] = f"Bearer {token}"
    try:
        from websockets.sync.client import connect
    except ImportError:
        raise CloudRPCError("Install the 'codex-exporter[cloud]' extra for WebSocket access.") from None
    # The sync client (websockets 15-16) performs one handshake and rejects 3xx.
    # Do not let a configured proxy, debug logger or redirect receive auth headers.
    logger = logging.Logger("codex_exporter.cloud_rpc")
    logger.disabled = True
    try:
        return connect(endpoint, additional_headers=headers, proxy=None, logger=logger,
                       open_timeout=timeout, close_timeout=min(timeout, 2.0),
                       max_size=_MAX_MESSAGE, max_queue=2)
    except Exception:
        raise CloudRPCError("Could not connect to the Codex app-server. Check the endpoint, "
                            "TLS certificate, bearer token and WebSocket support.") from None


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response key")
        result[key] = value
    return result


def _finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite JSON number")
    return number


class _Client:
    """One in-flight JSON-RPC call, with an absolute deadline across notifications."""

    def __init__(self, transport, timeout, stdio):
        self.transport = transport
        self.timeout = timeout
        self.stdio = stdio
        self.sequence = 0

    def _send(self, packet):
        text = json.dumps(packet, separators=(",", ":"), allow_nan=False)
        if self.stdio:
            self.transport.stdin.write(text.encode("utf-8") + b"\n")
            self.transport.stdin.flush()
        else:
            self.transport.send(text)

    def _exchange(self, method, params, deadline):
        self.sequence += 1
        number = self.sequence
        self._send({"id": number, "method": method, "params": params})
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if self.stdio:
                data = self.transport.stdout.readline(_MAX_MESSAGE + 1)
                if not data or not data.endswith(b"\n"):
                    raise CloudRPCError("Codex app-server closed its stream or returned an "
                                        "incomplete or oversized JSON line.")
                data = data.decode("utf-8")
            else:
                data = self.transport.recv(timeout=remaining)
            if not isinstance(data, str) or len(data) > _MAX_MESSAGE:
                raise CloudRPCError("Expected a bounded text message from Codex app-server.")
            try:
                packet = json.loads(data, object_pairs_hook=_strict_object,
                                    parse_float=_finite_number, parse_constant=_finite_number)
            except (ValueError, RecursionError):
                raise CloudRPCError("Codex app-server returned malformed JSON.") from None
            if not isinstance(packet, dict):
                raise CloudRPCError("Invalid Codex response envelope.")
            if "method" in packet:
                if "id" in packet or "result" in packet or "error" in packet:
                    raise CloudRPCError("Unexpected server request during a read-only export.")
                continue
            if type(packet.get("id")) is not int or packet["id"] != number:
                raise CloudRPCError("Unexpected Codex response ID.")
            if "error" in packet:
                err = packet["error"]
                if "result" in packet or not isinstance(err, dict) or type(err.get("code")) is not int:
                    raise CloudRPCError("Malformed Codex error response.")
                raise _ServerError(method, err["code"])
            if not isinstance(packet.get("result"), dict):
                raise CloudRPCError("Missing Codex app-server result object.")
            if method == "initialize":
                self._send({"method": "initialized"})
            return packet["result"]

    def call(self, method, params):
        if method not in _READ_METHODS:
            raise CloudRPCError("This client supports only read-only Codex history requests.")
        deadline = time.monotonic() + self.timeout
        for attempt in range(4):
            # A pipe read, write or WebSocket send can block independently of recv.
            # Bound the whole exchange on all platforms, including Windows pipes.
            outcome = []

            def run():
                try:
                    outcome.append(self._exchange(method, params, deadline))
                except CloudRPCError as exc:
                    outcome.append(exc)
                except TimeoutError:
                    outcome.append(CloudRPCError(f"Timed out waiting for Codex {method}."))
                except Exception:
                    outcome.append(CloudRPCError(f"Codex transport failed while reading {method}."))

            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(max(0, deadline - time.monotonic()))
            if worker.is_alive() or not outcome:
                raise CloudRPCError(f"Timed out waiting for Codex {method}.")
            result = outcome[0]
            if isinstance(result, _ServerError) and result.code == -32001 and attempt < 3:
                delay = random.uniform(0.1, 0.2) * 2 ** attempt
                if time.monotonic() + delay < deadline:
                    time.sleep(delay)
                    continue
            if isinstance(result, Exception):
                raise result
            return result


@contextmanager
def _connection(endpoint, token_env, timeout, executable):
    from . import __version__

    timeout = _timeout(timeout)
    stdio = endpoint in ("stdio", "stdio://")
    if stdio:
        if token_env is not None:
            raise CloudRPCError("A bearer token environment variable requires a WebSocket endpoint.")
        try:
            # Resolve the npm .cmd shim on Windows. No untrusted link or ID is
            # passed to a shell or included in the app-server command line.
            program = shutil.which(executable)
            if not program:
                raise FileNotFoundError
            channel = subprocess.Popen([program, "app-server", "--listen", "stdio://"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
        except (OSError, ValueError):
            raise CloudRPCError("Unable to start Codex app-server. Install Codex CLI, check "
                                "the executable path, or configure a reachable app-server.") from None
    else:
        channel = _websocket(endpoint, token_env, timeout)
    try:
        client = _Client(channel, timeout, stdio)
        client.call("initialize", {
            "clientInfo": {"name": "codex_exporter", "title": "Codex Exporter", "version": __version__},
            "capabilities": {},
        })
        yield client
    finally:
        if stdio:
            _close_stdio(channel)
        else:
            with suppress(OSError):
                channel.close()


def _close_stdio(channel):
    # EOF gives Codex (including a child of a Windows npm shim) time to exit.
    # In a timeout path a worker may still hold a buffered pipe lock. Closing
    # such a pipe on the main thread could hang despite the request deadline.
    def finish():
        with suppress(OSError):
            channel.stdin.close()
        with suppress(OSError):
            channel.stdout.close()

    closer = threading.Thread(target=finish, daemon=True)
    closer.start()
    try:
        channel.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            channel.terminate()
        try:
            channel.wait(timeout=1)
        except subprocess.TimeoutExpired:
            with suppress(OSError):
                channel.kill()
            channel.wait(timeout=2)
    closer.join(timeout=0.25)


def _pages(client, method, params):
    seen = set()
    query = dict(params)
    for _ in range(_MAX_PAGES):
        page = client.call(method, query)
        if not isinstance(page.get("data"), list) or "nextCursor" not in page:
            raise CloudRPCError(f"Incomplete {method} response: expected data and nextCursor.")
        cursor = page["nextCursor"]
        if ((cursor is None and (page.get("hasMore") or page.get("truncated")))
                or (cursor is not None and page.get("hasMore") is False)):
            raise CloudRPCError(f"Contradictory {method} pagination metadata.")
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
                raise CloudRPCError(f"Invalid or repeated {method} cursor; export would be incomplete.")
            seen.add(cursor)
        yield page["data"]
        if cursor is None:
            return
        query = {**params, "cursor": cursor}
    raise CloudRPCError(f"Excessive {method} pagination; no confirmed end of history.")


def _metadata(client, thread_id, include=False):
    result = client.call("thread/read", {"threadId": thread_id, "includeTurns": include})
    thread = result.get("thread")
    if _identity(thread, "thread") != thread_id:
        raise CloudRPCError("Codex returned a different thread than the requested ID.")
    return thread


def _items_for_turn(client, thread_id, turn_id, stats, progress):
    items = []
    seen = set()
    params = {"threadId": thread_id, "turnId": turn_id, "limit": 50, "sortDirection": "asc"}
    for page in _pages(client, "thread/items/list", params):
        stats["item_pages"] += 1
        for entry in page:
            if not isinstance(entry, dict) or entry.get("turnId") != turn_id:
                raise CloudRPCError("An item page did not match its requested turn.")
            raw = entry.get("item")
            iid = _unique(raw, seen, "item")
            if entry.get("outputDeferred") or raw.get("outputDeferred"):
                hydrated = client.call("thread/items/read", {
                    "threadId": thread_id, "turnId": turn_id, "itemIds": [iid],
                }).get("data")
                if (not isinstance(hydrated, list) or len(hydrated) != 1
                        or not isinstance(hydrated[0], dict) or hydrated[0].get("turnId") != turn_id
                        or _identity(hydrated[0].get("item"), "item") != iid
                        or hydrated[0].get("outputDeferred") or hydrated[0]["item"].get("outputDeferred")):
                    raise CloudRPCError("Could not hydrate a deferred app-server item.")
                entry = {**entry, **hydrated[0]}
                raw = entry["item"]
                stats["deferred_items_read"] += 1
            item = dict(raw)
            for field in ("startedAtMs", "completedAtMs"):
                if item.get(field) is None and entry.get(field) is not None:
                    item[field] = entry[field]
            items.append(item)
        if progress:
            progress(stats["turn_count"], f"Read {len(items):,} items for the current turn")
    return items


def _turn(client, thread_id, turn, seen, stats, legacy, progress):
    tid = _unique(turn, seen, "turn")
    if turn.get("threadId", thread_id) != thread_id:
        raise CloudRPCError("A turn did not match its requested thread.")
    view = turn.get("itemsView")
    items = turn.get("items")
    if view not in ("notLoaded", "summary", "full", None):
        raise CloudRPCError("Unrecognized Codex turn itemsView; cannot verify full history.")
    if items is not None and not isinstance(items, list):
        raise CloudRPCError("Invalid items array in Codex app-server history.")
    hydrate = (view in ("notLoaded", "summary") or not isinstance(items, list)
               or (view is None and not legacy)
               or any(isinstance(item, dict) and item.get("outputDeferred") for item in items)
               or turn.get("itemsNextCursor") is not None or turn.get("hasMoreItems") is True
               or turn.get("itemsTruncated") is True)
    if hydrate:
        previous = items if isinstance(items, list) else []
        items = _items_for_turn(client, thread_id, tid, stats, progress)
        known = {_identity(item, "item") for item in previous}
        if len(known) != len(previous):
            raise CloudRPCError("Duplicate item ID in app-server summary.")
        if not known.issubset({_identity(item, "item") for item in items}):
            raise CloudRPCError("Hydrated item pages omit a previously reported item.")
        stats["hydrated_turns"] += 1
    count = turn.get("itemCount")
    if count is not None and (type(count) is not int or count != len(items)):
        raise CloudRPCError("Codex turn item count disagrees with its retrieved history.")
    seen_items = set()
    for item in items:
        _unique(item, seen_items, "item")
        if not isinstance(item.get("type"), str) or not item["type"] or item.get("outputDeferred"):
            raise CloudRPCError("Incomplete item in Codex app-server history.")
    if not items:
        stats["empty_turns"] += 1
    if turn.get("status") == "inProgress":
        stats["active"] = True
    stats["turn_count"] += 1
    stats["item_count"] += len(items)
    output = {**turn, "items": items, "itemsView": "full"}
    if hydrate:
        for field in ("itemsNextCursor", "hasMoreItems", "itemsTruncated"):
            output.pop(field, None)
    return output


def _active(thread):
    status = thread.get("status")
    return (status.get("type") if isinstance(status, dict) else status) == "active"


def read_thread(thread_id: str, *, endpoint: str = "stdio", token_env: str | None = None,
                timeout: float = _DEFAULT_TIMEOUT, executable: str = "codex",
                progress: Progress | None = None) -> dict[str, Any]:
    """Read the thread visible to this server. No resume, mutation or model turn."""
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise CloudRPCError("A Codex thread ID is required.")
    with _connection(endpoint, token_env, timeout, executable) as client:
        thread = _metadata(client, thread_id)
        stats = {"scope": "app_server_persisted_history", "active": _active(thread),
                 "transport": "stdio" if client.stdio else "websocket", "turn_count": 0,
                 "item_count": 0, "turn_pages": 0, "item_pages": 0, "empty_turns": 0,
                 "hydrated_turns": 0, "deferred_items_read": 0, "legacy_include_turns": False,
                 "atomic_snapshot": False, "updated_at_changed": False}
        turns = []
        seen = set()
        params = {"threadId": thread_id, "sortDirection": "asc", "itemsView": "full", "limit": 20}
        pages = _pages(client, "thread/turns/list", params)
        try:
            first = next(pages)
        except _ServerError as exc:
            if exc.code != -32601 or thread.get("historyMode") == "paginated":
                raise
            # Only old servers lacking turn pagination may use includeTurns.
            thread = _metadata(client, thread_id, include=True)
            if (thread.get("historyMode") == "paginated" or not isinstance(thread.get("turns"), list)
                    or thread.get("nextCursor") is not None or thread.get("hasMore") is True
                    or thread.get("turnsNextCursor") is not None or thread.get("hasMoreTurns")
                    or thread.get("truncated") or thread.get("turnsTruncated")):
                raise CloudRPCError("Legacy thread/read did not supply complete history.")
            first = thread["turns"]
            stats["legacy_include_turns"] = True
            stats["active"] |= _active(thread)
        legacy = stats["legacy_include_turns"] or thread.get("historyMode") == "legacy"
        page = first
        while page is not None:
            if not stats["legacy_include_turns"]:
                stats["turn_pages"] += 1
            for turn in page:
                turns.append(_turn(client, thread_id, turn, seen, stats, legacy, progress))
            if progress:
                progress(len(turns), f"Read {len(turns):,} turns and {stats['item_count']:,} items")
            page = next(pages, None)
        end = thread
        if not stats["legacy_include_turns"]:
            end = _metadata(client, thread_id)
            stats["active"] |= _active(end)
            stats["updated_at_changed"] = end.get("updatedAt") != thread.get("updatedAt")
            stats["updated_at_after_read"] = end.get("updatedAt")
            for key in ("sessionId", "historyMode"):
                if key in thread and key in end and thread[key] != end[key]:
                    raise CloudRPCError("Thread identity or history format changed during export.")
        for metadata in (thread, end):
            count = metadata.get("turnCount")
            if count is not None and (type(count) is not int or count != len(turns)):
                raise CloudRPCError("Codex thread turn count disagrees with its retrieved history.")
        if not stats["item_count"]:
            raise CloudRPCError("No persisted items were returned for this thread. Check the "
                                "selected host, account access and thread history.")
        stats["pagination_exhausted"] = not stats["legacy_include_turns"]
        return {"thread": {**thread, "turns": turns}, "rpc": stats}


def list_threads(*, endpoint: str = "stdio", token_env: str | None = None,
                 timeout: float = _DEFAULT_TIMEOUT, executable: str = "codex",
                 archived: bool = False, limit: int | None = None,
                 progress: Progress | None = None) -> list[dict[str, Any]]:
    """List all source kinds visible in one archive state, newest update first."""
    if limit is not None and (type(limit) is not int or limit < 1):
        raise CloudRPCError("The app-server thread limit must be positive.")
    params = {"modelProviders": [], "sourceKinds": _SOURCES, "archived": archived,
              "limit": min(100, limit or 100), "sortKey": "updated_at", "sortDirection": "desc"}
    with _connection(endpoint, token_env, timeout, executable) as client:
        seen = set()
        rows = []
        for data in _pages(client, "thread/list", params):
            for thread in data:
                _unique(thread, seen, "thread")
                rows.append(thread)
                if limit and len(rows) >= limit:
                    break
            if progress:
                progress(len(rows), f"Found {len(rows):,} threads")
            if limit and len(rows) >= limit:
                break
        return rows
