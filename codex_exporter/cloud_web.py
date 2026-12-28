"""Read role-marked, rendered ChatGPT pages. Never infer full server history from HTML."""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
from collections import Counter
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlsplit
import uuid


# Only these exact page types can be navigated. A share key does not encode a thread UUID.
_PATH = re.compile(r"/(?:local/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})|s/(cx_[0-9a-f]{32}))/?", re.I)
_ROLES = {
    "user": "user", "usermessage": "user", "user-message": "user", "human": "user",
    "assistant": "assistant", "agent": "assistant", "assistant-message": "assistant",
    "agentmessage": "assistant", "agent-message": "assistant", "assistantmessage": "assistant",
    "tool": "activity", "tool-call": "activity", "commandexecution": "activity",
    "tool-result": "activity", "tool-message": "activity", "activity": "activity",
    "tool-output": "activity", "command-execution": "activity",
}
_LABELS = {"you said": "user", "chatgpt said": "assistant", "codex said": "assistant",
           "user message": "user", "assistant message": "assistant", "codex message": "assistant"}
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_SKIP = set("script style noscript template svg iframe object canvas nav aside form textarea select input".split())
_BLOCK = set("article section div p h1 h2 h3 h4 h5 h6 li ul ol pre blockquote tr summary".split())
_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:collapse|hidden))\s*(?:!important\s*)?(?:;|$)", re.I)
_NO_MESSAGES = ("No readable role-marked messages on this page. Sign in and open the requested "
                "chat, expand the transcript, then retry or supply a structured thread export. "
                "An empty page, sign-in screen or application shell cannot be exported.")


def _canonical(url: str) -> str:
    if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Expected a ChatGPT thread or share URL.")
    parts = urlsplit(url)
    match = _PATH.fullmatch(parts.path)
    if parts.scheme != "https" or parts.netloc.lower() != "chatgpt.com" or not match:
        raise ValueError("Expected https://chatgpt.com/local/<UUID> or https://chatgpt.com/s/cx_<32 hex digits>.")
    # Discard extraneous tracking fragments and query parameters before navigation or export.
    return "https://chatgpt.com" + parts.path.rstrip("/").lower()


def _label(value: str) -> str | None:
    return _LABELS.get(value.strip().rstrip(":").strip().casefold())


def _role(attrs: dict[str, str]) -> str | None:
    for key in ("data-message-author-role", "data-message-role", "data-turn", "data-item-type",
                "data-testid", "data-role"):
        role = _ROLES.get(attrs.get(key, "").casefold())
        if role:
            return role
    for cls in attrs.get("class", "").casefold().split():
        if cls in {"user-message", "assistant-message", "agent-message", "tool-call", "tool-result"}:
            return _ROLES[cls]
    return _label(attrs.get("aria-label", ""))


class _Page(HTMLParser):
    """Parse saved HTML as inert data. Track only explicit message regions."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[dict[str, Any]] = []
        self.urls: set[str] = set()
        self.flags: set[str] = set()
        self.title: list[str] = []
        self.stack: list[tuple[str, bool, dict | None]] = []
        self.in_title = False
        self.pre: list[str] | None = None
        self.language = ""
        self.heading: list[str] | None = None
        self.closed_details: set[int] = set()
        self.keys: dict[int, str] = {}
        self.banners: set[int] = set()
        self.banner_title = ""
        self.counts: Counter = Counter()

    def _url(self, url: str) -> None:
        try:
            self.urls.add(_canonical(url))
        except ValueError:
            pass

    def handle_comment(self, text: str) -> None:
        match = re.fullmatch(r"\s*saved from url=\(\d+\)(https://[^\s]+)\s*", text, re.I)
        if match and not self.stack:
            self._url(match.group(1))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        parent = self.stack[-1] if self.stack else None
        blocked = bool(parent and parent[1]) or (len(self.stack) in self.closed_details and tag != "summary")
        active = parent[2] if parent else None
        if len(self.stack) >= 1024:
            raise ValueError("Saved page has excessive HTML nesting.")
        if not blocked and not active:
            if tag == "link" and "canonical" in a.get("rel", "").lower().split():
                self._url(a.get("href", ""))
            if tag == "meta" and a.get("property", "").lower() == "og:url":
                self._url(a.get("content", ""))
            if tag == "title":
                self.in_title = True
        depth = len(self.stack) + 1
        if tag == "div" and "data-transcript-key" in a:
            self.keys[depth] = a["data-transcript-key"]
        article_id = a.get("id", "") if tag == "article" else ""
        keyed_article = bool(article_id and self.keys and article_id == next(reversed(self.keys.values())))
        is_message = keyed_article and bool(re.fullmatch(r"message-[0-9]+", article_id))
        is_activity = keyed_article and bool(re.fullmatch(r"item-[0-9]+-[0-9]+", article_id))
        if is_message:
            role = "user" if a.get("data-conversation-bubble") == "true" else "assistant"
        elif is_activity:
            role = "activity"
        elif active and active.get("codex"):
            # Descendant controls and Markdown are part of this transcript entry.
            role = None
        else:
            role = _role(a)
        if not blocked and tag == "button" and a.get("aria-expanded") == "false":
            if "data-turn-disclosure-button" in a:
                self.counts["collapsed_history_controls"] += 1
            if (active and active.get("codex") and active["role"] == "user"
                    and a.get("data-thread-find-skip") == "true" and a.get("data-markdown-copy") == "exclude"):
                self.counts["collapsed_prompt_controls"] += 1
        activity_label = (active and active.get("codex") and active["role"] == "activity"
                          and a.get("data-markdown-copy") != "exclude"
                          and not re.match(r"^(copy|share|more options)\b", a.get("aria-label", ""), re.I))
        classes = set(a.get("class", "").split())
        blocked = (blocked or tag in _SKIP or "hidden" in a or "inert" in a
                   or a.get("aria-hidden") == "true" or bool(_HIDDEN.search(a.get("style", "")))
                   or a.get("role") in ("toolbar", "menu", "navigation", "dialog", "textbox")
                   or ("contenteditable" in a and a["contenteditable"].lower() != "false")
                   or a.get("data-lexical-editor") == "true"
                   or (tag == "button" and role != "activity" and not activity_label)
                   or (bool({"sr-only", "visually-hidden"} & classes) and tag not in _BLOCK))
        if blocked and a.get("data-history-section") == "disclosure":
            self.counts["hidden_history_sections"] += 1
        if blocked and (is_message or is_activity):
            self.counts["hidden_articles"] += 1
        if not blocked:
            if tag == "header" or (a.get("role") == "banner" and tag not in _VOID):
                self.banners.add(depth)
            if active and active.get("codex") and active["role"] == "assistant" and a.get("data-user-message-bubble") == "true":
                active["role"] = "user"
            if "aria-setsize" in a or "data-virtual-index" in a or "data-virtualized" in a:
                self.flags.add("possible_virtualization")
            if tag == "details" and "open" not in a:
                self.flags.add("collapsed_content")
                self.closed_details.add(len(self.stack) + 1)
            if a.get("aria-expanded") == "false" and (active or role):
                self.flags.add("collapsed_content")
            if a.get("aria-busy") == "true" or a.get("data-is-streaming") == "true":
                self.flags.add("loading_or_streaming")
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6") and not self.in_title:
                self.heading = []
            if role and self.pre is None:
                if active and role != active["role"]:
                    self.flags.add("nested_message_regions")
                source_id = article_id if is_message or is_activity else a.get("data-message-id") or a.get("data-item-id")
                if not active or role != active["role"] or (source_id and active["id"] and source_id != active["id"]):
                    self._flush(active)
                    active = self._begin(role)
                if source_id:
                    active["id"] = source_id
                if is_message or is_activity:
                    active["codex"] = True
                    self.counts["recognized_articles"] += 1
            if active:
                if tag == "time" and a.get("datetime"):
                    active["time"] = a["datetime"]
                if tag == "pre":
                    self.pre, self.language = [], ""
                elif self.pre is not None and tag == "code":
                    for name in classes:
                        if re.fullmatch(r"language-[a-zA-Z0-9_+#.-]+", name):
                            self.language = name[9:]
                elif tag == "br":
                    self._text(active, "\n")
                elif self.pre is None and tag in _BLOCK:
                    self._break(active)
                    if tag == "li":
                        self._text(active, "- ")
                elif tag == "img":
                    self.flags.add("attachment_bytes_not_captured")
                    self._text(active, "[Image" + (": " + a["alt"] if a.get("alt") else "") + "]")
                elif tag in ("td", "th") and active["parts"]:
                    self._text(active, "\t")
        if tag not in _VOID:
            self.stack.append((tag, blocked, active))

    @staticmethod
    def _begin(role: str) -> dict:
        return {"role": role, "id": None, "parts": [], "time": None}

    def _text(self, active: dict, text: str) -> None:
        (self.pre if self.pre is not None else active["parts"]).append(text)

    @staticmethod
    def _break(active: dict) -> None:
        if active["parts"] and not active["parts"][-1].endswith("\n"):
            active["parts"].append("\n")

    def _flush(self, active: dict | None) -> None:
        if active is None:
            return
        text = "".join(active["parts"]).strip("\r\n")
        if text.strip():
            self.rows.append({"role": active["role"], "id": active["id"], "text": text,
                              "time": active["time"], "codex": bool(active.get("codex"))})
            # A nested activity can interrupt a single assistant region. Only the
            # first fragment can retain the original displayed message ID.
            active["id"] = None
        elif active.get("codex"):
            self.counts["empty_articles"] += 1
        active["parts"].clear()

    def handle_data(self, data: str) -> None:
        if not self.stack:
            return
        _, blocked, active = self.stack[-1]
        if blocked or len(self.stack) in self.closed_details:
            return
        if self.in_title:
            self.title.append(data)
        elif self.heading is not None:
            self.heading.append(data)
        elif active:
            self._text(active, data)

    def handle_endtag(self, tag: str) -> None:
        for n in range(len(self.stack) - 1, -1, -1):
            if self.stack[n][0] == tag:
                break
        else:
            return
        while len(self.stack) > n:
            self.closed_details.discard(len(self.stack))
            self.keys.pop(len(self.stack), None)
            self.banners.discard(len(self.stack))
            name, blocked, active = self.stack.pop()
            if blocked:
                continue
            if name == "title":
                self.in_title = False
            if self.heading is not None and name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                title = "".join(self.heading)
                self.heading = None
                if name == "h1" and self.banners and not active and not self.banner_title:
                    self.banner_title = title.strip()
                label = _label(title)
                if not label and active:
                    self._text(active, title)
                elif label and not active and self.stack and self.stack[-1][0] in ("article", "section"):
                    parent = self.stack[-1]
                    self.stack[-1] = (parent[0], parent[1], self._begin(label))
            if active:
                if name == "pre" and self.pre is not None:
                    code = "".join(self.pre)
                    self.pre = None
                    fence = "`" * max(3, 1 + max((len(m[0]) for m in re.finditer(r"`+", code)), default=0))
                    self._break(active)
                    self._text(active, fence + self.language + "\n" + code +
                               ("" if code.endswith("\n") else "\n") + fence)
                if name in _BLOCK and self.pre is None:
                    self._break(active)
                if not self.stack or self.stack[-1][2] is not active:
                    self._flush(active)

    def finish(self) -> None:
        self.close()
        if self.counts["recognized_articles"] or self.counts["hidden_articles"]:
            # A Codex page may also contain an unrelated app sidebar or chat preview.
            self.rows = [row for row in self.rows if row.get("codex")]
        if any(active for _, _, active in self.stack):
            raise ValueError("Saved HTML ends inside a message. Save a fully rendered page and retry.")


def _pack(rows: list[dict], *, url: str | None, title: str, flags: set[str],
          file_sha256: str | None = None, declared_url: bool = False, counts: Counter | None = None) -> dict:
    if not rows or not any(r["role"] in ("user", "assistant") for r in rows):
        raise ValueError(_NO_MESSAGES)
    is_thread = bool(url and "/local/" in url)
    sid = url.rsplit("/", 1)[-1] if is_thread else str(uuid.uuid5(uuid.NAMESPACE_URL, url or "urn:sha256:" + file_sha256))
    turns: list[dict] = []
    synthetic_items = 0
    seen: set[str] = set()
    supplied_ids = {r["id"] for r in rows if r["id"]}
    for number, row in enumerate(rows, 1):
        if row["role"] == "user" or not turns:
            turns.append({"id": f"web-turn-{len(turns)+1}", "items": []})
        source_id = row["id"]
        if source_id and source_id in seen:
            raise ValueError("Duplicate displayed message IDs make the captured order ambiguous.")
        if source_id:
            seen.add(source_id)
        else:
            synthetic_items += 1
        item_id = source_id or f"web-item-{number}"
        while not source_id and item_id in supplied_ids:
            item_id += "-generated"
        item = {"id": item_id}
        if row["role"] == "user":
            item.update(type="userMessage", content=[{"type": "text", "text": row["text"]}])
        else:
            item.update(type="agentMessage" if row["role"] == "assistant" else "visibleActivity",
                        text=row["text"])
        if row["time"]:
            item["startedAtMs"] = row["time"]
        turns[-1]["items"].append(item)
    if rows[0]["role"] != "user":
        flags.add("starts_without_user_message")
    counts = counts or Counter()
    if any(counts[k] for k in ("collapsed_history_controls", "collapsed_prompt_controls",
                                "hidden_history_sections", "hidden_articles")):
        flags.add("collapsed_content")
    if counts["empty_articles"]:
        flags.add("empty_displayed_articles")
    web = {"scope": "visible_snapshot", "complete": False,
           "active": "loading_or_streaming" in flags,
           "displayed_roles": dict(Counter(row["role"] for row in rows)),
           "display_controls": {key: counts[key] for key in (
               "history_expansions", "prompt_expansions", "collapsed_history_controls",
               "collapsed_prompt_controls", "hidden_history_sections", "hidden_articles", "empty_articles")},
           "display_count_scope": "Expansion attempts and maximum omitted counts per rendered window.",
           "item_id_scope": "DOM identifiers or generated display order, not server item IDs.",
           "capture": "saved_html" if file_sha256 else "interactive_browser",
           "source_url": url, "synthetic_thread_id": not is_thread,
           "synthetic_turn_ids": True, "synthetic_item_count": synthetic_items, "item_count": len(rows),
           "turn_count": len(turns), "flags": sorted(flags), "url_user_declared": declared_url,
           "limits": "Rendered message text only. Omitted, collapsed or unloaded history, raw events "
                     "and attachment bytes cannot be inferred from a page."}
    if url and "/s/" in url:
        web["share_id"] = url.rsplit("/", 1)[-1]
    if file_sha256:
        web["html_sha256"] = file_sha256
    return {"thread": {"id": sid, "name": title.strip() or "Visible chat snapshot", "turns": turns},
            "web": web}


def read_html(path: Path, *, url: str | None = None) -> dict:
    """Read an inert UTF-8 page, never loading its scripts, linked files, or images."""
    from codecs import getincrementaldecoder
    expected = _canonical(url) if url else None
    page, digest = _Page(), hashlib.sha256()
    decode = getincrementaldecoder("utf-8-sig")("strict")
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 18), b""):
            digest.update(chunk)
            page.feed(decode.decode(chunk))
    page.feed(decode.decode(b"", final=True))
    page.finish()
    if len(page.urls) > 1 or (expected and page.urls and expected not in page.urls):
        raise ValueError("Conflicting ChatGPT URL identities in saved page or requested thread.")
    return _pack(page.rows, url=expected or next(iter(page.urls), None),
                 title=page.banner_title or "".join(page.title), flags=page.flags, counts=page.counts,
                 file_sha256=digest.hexdigest(), declared_url=bool(expected and not page.urls))


# Collect only rendered transcript markup. Avoid page payloads, JavaScript state, links,
# text fields, browser storage, network interceptors, and unrelated application panels.
_READ_DOM = r"""({target, move, tried = []}) => {
  if (location.origin !== "https://chatgpt.com" ||
      location.pathname.replace(/\/$/, "").toLowerCase() !== target) return null;
  const root = document.querySelector("main, [role=main]") || document.body;
  if (!root) return null;
  const skip = "script,style,noscript,template,svg,iframe,object,canvas,form,textarea,input,select," +
      "aside,nav,[hidden],[inert],[aria-hidden=true],[role=dialog],[role=toolbar],[role=menu]," +
      "[role=navigation],[role=textbox],[contenteditable]:not([contenteditable=false]),[data-lexical-editor=true]";
  const selector = "[data-message-author-role],[data-message-role],[data-turn],[data-item-type]," +
      "[data-testid=user-message],[data-testid=assistant-message],[data-testid=agent-message]," +
      "[data-role=user],[data-role=assistant],.user-message,.assistant-message,.agent-message," +
      "article,section[aria-label]";
  const shown = node => !node.closest(skip) && getComputedStyle(node).visibility !== "hidden" &&
      (node.getClientRects().length || (getComputedStyle(node).display === "contents" &&
       Array.from(node.children).some(child => child.getClientRects().length)));
  // Never read the application through an authentication form or modal.
  if (Array.from(document.querySelectorAll('input[type="password"],[role=dialog] form'))
      .some(node => node.getClientRects().length && getComputedStyle(node).visibility !== "hidden")) return null;
  const keyed = article => article && /^(message-[0-9]+|item-[0-9]+-[0-9]+)$/.test(article.id) &&
      article.closest("div[data-transcript-key]")?.getAttribute("data-transcript-key") === article.id;
  const entries = Array.from(root.querySelectorAll("article[id]")).filter(keyed);
  const candidates = (entries.length ? entries : Array.from(root.querySelectorAll(selector))).filter(shown);
  if (!candidates.length) return null;
  let box = candidates[0].parentElement;
  while (box && !(box.scrollHeight > box.clientHeight + 2 &&
          /auto|scroll/.test(getComputedStyle(box).overflowY))) box = box.parentElement;
  box = box || document.scrollingElement;
  if (move === "top") box.scrollTop = 0;
  if (move === "down") box.scrollTop += Math.max(1, Math.floor(box.clientHeight * 0.7));
  if (move === "end") box.scrollTop = box.scrollHeight;
  if (move) return true;
  const counts = {};
  if (entries.length && root.matches("main,[role=main]")) {
    // Only first-party transcript disclosures and the prompt's own truncation
    // control are actionable. Never click arbitrary links, buttons or tools.
    const buttons = Array.from(root.querySelectorAll("button[data-turn-disclosure-button]," +
        "article button[data-thread-find-skip=true][data-markdown-copy=exclude]"));
    const attempted = new Set(tried), expanded = [];
    for (const [index, button] of buttons.entries()) {
      if (!button.isConnected || !shown(button) || button.getAttribute("aria-expanded") !== "false" ||
          button.matches(":disabled,[aria-disabled=true],[form],[formaction],[type=submit],[aria-haspopup],[download]") ||
          button.closest("a,form,[role=link],pre,code") || button.querySelector("a[href]")) continue;
      const article = button.closest("article");
      const label = (button.innerText.trim() || button.getAttribute("aria-label") || "").trim();
      const history = !keyed(article) && button.hasAttribute("data-turn-disclosure-button") && /^Worked(?:\s|$)/i.test(label);
      const prompt = keyed(article) && article.id.startsWith("message-") &&
          (article.matches("[data-conversation-bubble=true]") || article.querySelector("[data-user-message-bubble=true]")) &&
          button.matches("[data-thread-find-skip=true][data-markdown-copy=exclude]") && /^Show more$/i.test(label);
      if (!history && !prompt) continue;
      const id = (history ? "history:" : "prompt:") +
          (button.getAttribute("aria-controls") || article?.id ||
           button.closest("div[data-transcript-key]")?.getAttribute("data-transcript-key") || index);
      if (attempted.has(id)) continue;
      button.click();
      expanded.push(id);
      attempted.add(id);
    }
    if (expanded.length) return {expanded};
    counts.hidden_history_sections = Array.from(root.querySelectorAll("[data-history-section=disclosure]"))
        .filter(node => !shown(node)).length;
    counts.hidden_articles = entries.filter(node => !shown(node)).length;
  }
  const inert = document.implementation.createHTMLDocument("");
  const copy = node => {
    if (node.nodeType === Node.TEXT_NODE) return inert.createTextNode(node.nodeValue);
    if (node.nodeType !== Node.ELEMENT_NODE || node.matches(skip)) return null;
    const style = getComputedStyle(node);
    if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse") return null;
    const el = inert.createElement(node.localName);
    for (const key of ["class","aria-label","data-testid","data-turn","data-message-author-role",
       "data-message-role","data-role","data-item-type","data-message-id","data-item-id","alt",
       "datetime","aria-busy","aria-expanded","aria-setsize","data-is-streaming","open",
       "data-virtualized","data-virtual-index","id","data-transcript-key","data-history-section",
       "data-conversation-bubble","data-user-message-bubble","data-turn-disclosure-button",
       "data-thread-find-skip","data-markdown-copy"])
      if (node.hasAttribute(key)) el.setAttribute(key, node.getAttribute(key));
    for (const child of node.childNodes) {
      if (node.localName === "details" && !node.open && child.localName !== "summary") continue;
      const next = copy(child);
      if (next) el.appendChild(next);
    }
    return el;
  };
  const main = copy(root);
  if (!main) return null;
  const bounds = box === document.scrollingElement ? 0 : box.getBoundingClientRect().top;
  const last = candidates[candidates.length - 1].getBoundingClientRect().bottom - bounds + box.scrollTop;
  const heading = Array.from(document.querySelectorAll("header h1,[role=banner] h1")).find(shown);
  return {html: main.outerHTML, title: heading?.innerText.trim() || document.title, counts, top: box.scrollTop <= 1,
          bottom: box.scrollTop + box.clientHeight >= box.scrollHeight - 2,
          coversEnd: last >= box.scrollHeight - box.clientHeight, height: box.scrollHeight};
}"""


def _merge(rows: list[dict], incoming: list[dict]) -> bool:
    """Join overlapping, ordered windows only when their alignment is unambiguous."""
    if not rows:
        rows.extend(incoming)
        return False
    if rows == incoming:
        return False
    if len(incoming) >= len(rows) and rows == incoming[:len(rows)]:
        rows.extend(incoming[len(rows):])
        return False
    if len(incoming) <= len(rows) and rows[-len(incoming):] == incoming:
        if not any(row["id"] for row in incoming):
            raise ValueError("Displayed history has no reliable item IDs for overlapping windows.")
        return len(incoming) < len(rows)
    # Sticky headers, deferred rows and disjoint mounted regions can produce
    # non-contiguous overlap. IDs shared by the two windows must be stable
    # and ordered. A gap with distinct additions on *both* sides has no
    # uniquely determined ordering, even when the surrounding anchors agree.
    ambiguous = ("Displayed history changed or scrolled without an unambiguous overlap. "
                 "Wait for the chat to settle or use a structured thread export.")
    latest = {row["id"]: n for n, row in enumerate(incoming) if row["id"]}
    if len(latest) != sum(bool(row["id"]) for row in incoming):
        raise ValueError(ambiguous)
    pairs = [(n, latest[row["id"]]) for n, row in enumerate(rows) if row["id"] in latest]
    if not pairs:
        raise ValueError(ambiguous)
    merged = []
    left = right = 0
    for i, j in pairs + [(len(rows), len(incoming))]:
        if j < right or (i > left and j > right):
            raise ValueError(ambiguous)
        merged.extend(rows[left:i])
        merged.extend(incoming[right:j])
        if i < len(rows):
            if rows[i] != incoming[j]:
                raise ValueError(ambiguous)
            merged.append(rows[i])
        left, right = i + 1, j + 1
    rows[:] = merged
    return True


def _collect(page, url: str, deadline: float, progress) -> dict:
    path = urlsplit(url).path
    rows: list[dict] = []
    flags: set[str] = set()
    state, last_state, stable = "top", None, 0
    attempts: set[str] = set()
    counts: Counter = Counter()
    away = retried_home = False
    while time.monotonic() < deadline:
        if page.is_closed():
            raise RuntimeError("Browser closed before the visible transcript could be captured.")
        try:
            current = _canonical(page.url)
        except ValueError:
            current = None  # An interactive sign-in can redirect to another origin temporarily.
        if current is not None and current != url:
            raise ValueError("The browser is showing a different chat. Reopen the requested link.")
        if current is None:
            # Authentication sometimes lands on the ChatGPT homepage. Never
            # inspect that page, or merge a previous user's partial snapshot
            # with the page returned by a subsequent sign-in.
            if not away:
                rows.clear()
                flags.clear()
                attempts.clear()
                counts.clear()
                state, last_state, stable = "top", None, 0
                if progress:
                    progress(0, "Waiting for sign-in and the requested ChatGPT page")
            away = True
            landing = urlsplit(page.url)
            if (not retried_home and landing.scheme == "https" and landing.netloc.lower() == "chatgpt.com"
                    and landing.path in ("", "/") and not landing.query and not landing.fragment):
                retried_home = True
                page.goto(url, wait_until="domcontentloaded",
                          timeout=max(1, int((deadline - time.monotonic()) * 1000)))
            page.wait_for_timeout(300)
            continue
        away = False
        if state == "top":
            if page.evaluate(_READ_DOM, {"target": path, "move": "top"}):
                state = "loading"
            page.wait_for_timeout(350)
            continue
        snapshot = page.evaluate(_READ_DOM, {"target": path, "move": "", "tried": list(attempts)})
        if not snapshot:
            page.wait_for_timeout(300)
            continue
        if snapshot.get("expanded"):
            for key in snapshot["expanded"]:
                attempts.add(key)
                counts["history_expansions" if key.startswith("history:") else "prompt_expansions"] += 1
            if progress:
                progress(len(rows), f"Expanded {len(attempts)} transcript controls")
            last_state, stable = None, 0
            page.wait_for_timeout(350)
            continue
        parser = _Page()
        parser.feed(snapshot["html"])
        parser.finish()
        if not parser.rows:
            page.wait_for_timeout(300)
            continue
        if state == "loading" and not snapshot["top"]:
            state = "top"
            continue
        signature = (snapshot["height"], parser.rows)
        stable = stable + 1 if last_state == signature else 0
        last_state = signature
        if (state == "loading" or snapshot["bottom"]) and stable < 2:
            page.wait_for_timeout(350)
            continue
        flags.update(parser.flags)
        for counters in (parser.counts, snapshot.get("counts", {})):
            for key, value in counters.items():
                counts[key] = max(counts[key], value)
        if rows and "possible_virtualization" in flags and not any(r.get("id") for r in parser.rows):
            raise ValueError("A virtualized chat without reliable item IDs cannot be joined safely.")
        if _merge(rows, parser.rows):
            flags.add("virtualized_windows")
        if progress:
            progress(len(rows), "Read displayed chat items")
        if snapshot["bottom"]:
            return _pack(rows, url=url, title=snapshot["title"], flags=flags, counts=counts)
        # A fully mounted transcript only needs a final scroll to trigger lazy
        # loading. With windowed lists walk in overlapping viewport increments.
        move = "end" if snapshot["coversEnd"] and "possible_virtualization" not in flags else "down"
        state = "scrolling"
        page.evaluate(_READ_DOM, {"target": path, "move": move})
        page.wait_for_timeout(250)
    if rows:
        raise RuntimeError("Timed out before reaching a stable end of the displayed chat. "
                           "Allow more time or provide a structured thread export.")
    raise RuntimeError(_NO_MESSAGES)


def _profile_dir(profile: Path | None) -> Path:
    if profile is None:
        home = Path.home()
        if sys.platform == "win32":
            base = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        elif sys.platform == "darwin":
            base = home / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        profile = base / "codex-exporter" / "browser-profile"
    path = Path(profile).expanduser().absolute()
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    marker = path / ".codex-exporter-profile"
    expected = b"Codex Exporter dedicated browser profile"
    error = "Choose an empty, dedicated exporter browser profile directory."
    if path.is_symlink() or marker.is_symlink():
        raise ValueError(error)
    if not marker.is_file():
        if any(path.iterdir()):
            raise ValueError(error)
        with marker.open("xb") as stream:
            stream.write(expected + b"\n")
    elif marker.stat().st_size > 100 or marker.read_bytes().rstrip(b"\r\n") != expected:
        raise ValueError(error)
    if os.name == "posix":
        path.chmod(0o700)
    return path


def read_web(url: str, *, profile: Path | None = None, timeout: float = 180.0, progress=None) -> dict:
    """Interactive, opt-in capture. Only direct ChatGPT share/thread links are accepted."""
    target = _canonical(url)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Browser timeout must be finite and positive.")
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise RuntimeError("Browser capture needs Playwright. Install with python -m pip install playwright, "
                           "then python -m playwright install chromium.") from exc
    directory = _profile_dir(profile)
    deadline = time.monotonic() + timeout
    if progress:
        progress(0, "Opening the dedicated browser. Sign in there if needed and return to the requested chat.")
    try:
        with sync_playwright() as driver:
            browser = None
            for channel in ("chrome", "msedge", None):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    browser = driver.chromium.launch_persistent_context(
                        directory, channel=channel, headless=False, accept_downloads=False,
                        chromium_sandbox=True,
                        ignore_default_args=["--password-store=basic", "--use-mock-keychain"],
                        timeout=max(1, int(remaining * 1000)))
                    break
                except Error:
                    continue
            if browser is None:
                raise RuntimeError("Cannot start the dedicated browser. Close other captures using that profile, "
                                   "check desktop availability or run python -m playwright install chromium.")
            try:
                page = browser.new_page()
                page.goto(target, wait_until="domcontentloaded", timeout=max(1, int((deadline - time.monotonic()) * 1000)))
                while True:
                    try:
                        return _collect(page, target, deadline, progress)
                    except Error as exc:
                        # Sign-in can replace the document during the first read.
                        # Restart acquisition so two documents are never stitched.
                        if "Execution context was destroyed" not in str(exc) or time.monotonic() >= deadline:
                            raise
            finally:
                browser.close()
    except Error:
        # Browser errors can contain redirected URLs, auth state or local paths.
        raise RuntimeError("Browser capture was interrupted. Check access to the requested chat, "
                           "then retry or supply a saved rendered page.") from None
