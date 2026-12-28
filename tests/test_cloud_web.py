"""Saved render, page provenance, and opt-in browser tests with no live account."""
import hashlib
import os
import time
import uuid

import pytest

from codex_exporter import cloud_web as web

THREAD = "11111111-2222-4333-8444-555555555555"
LOCAL = "https://chatgpt.com/local/" + THREAD
SHARE = "https://chatgpt.com/s/cx_" + "ab" * 16
USER = '<article data-turn="user"><h5>You said:</h5><div data-message-author-role="user" data-message-id="u1">Repeat me</div></article>'
ANSWER = '<section data-turn="assistant"><div data-message-author-role="assistant" data-message-id="a1">Reply</div></section>'


def save(tmp_path, html, *, url=None):
    path = tmp_path / "saved.html"
    path.write_bytes(html.encode())
    return web.read_html(path, url=url)


def test_inert_share_html_preserves_code_activity_and_independent_ids(tmp_path):
    page = f'''<!doctype html><html><head>
    <link rel="canonical" href="{SHARE}?foo=secret"><title>Visible &amp; safe</title>
    <script>const secret="do not export";</script></head>
    <body><aside>{USER}</aside><main>{USER}
    <article data-testid="tool-call" data-item-id="task"><time datetime="2026-10-01T16:00:00Z"></time>Executed test</article>
    <article data-turn="assistant"><h6>Codex said:</h6><div data-message-author-role="assistant" data-message-id="a1"><p>Result &lt; 4</p><pre><code class="language-python">    print('```')\n</code></pre><p>Done</p><button>Copy</button></div></article>
    <div hidden data-testid="assistant-message">Hidden</div>
    <form><div data-message-author-role="user">private draft</div></form>
    <article data-turn="user" data-message-id="u2">Repeat me</article></main></body></html>'''
    result = save(tmp_path, page)
    thread, capture = result["thread"], result["web"]
    assert thread["id"] == str(uuid.uuid5(uuid.NAMESPACE_URL, SHARE))
    assert thread["name"] == "Visible & safe"
    assert capture["scope"] == "visible_snapshot" and capture["complete"] is False
    assert capture["synthetic_thread_id"] and capture["synthetic_turn_ids"]
    assert capture["share_id"] == SHARE.split("/")[-1]
    assert capture["html_sha256"] == hashlib.sha256(page.encode()).hexdigest()
    assert capture["source_url"] == SHARE
    assert capture["item_count"] == 4 and capture["turn_count"] == 2
    assert "secret" not in str(result) and "draft" not in str(result)
    assert "Hidden" not in str(result) and "Copy" not in str(result)
    first, second = thread["turns"]
    assert [x["id"] for x in first["items"]] == ["u1", "task", "a1"]
    assert first["items"][0]["content"] == second["items"][0]["content"]
    assert first["items"][1]["type"] == "visibleActivity"
    assert first["items"][1]["startedAtMs"] == "2026-10-01T16:00:00Z"
    assert first["items"][2]["text"] == "Result < 4\n````python\n    print('```')\n````\nDone"


def test_saved_page_without_url_has_stable_synthetic_identity(tmp_path):
    sample = '<article><h5 class="sr-only">You said:</h5>A &amp; B</article><article><h6>ChatGPT said:</h6>Answer</article>'
    r = save(tmp_path, sample)
    assert r == save(tmp_path, sample)
    assert r["web"]["synthetic_thread_id"] and r["web"]["synthetic_item_count"] == 2
    assert r["thread"]["turns"][0]["items"][0]["content"][0]["text"] == "A & B"
    assert r["thread"]["id"] != save(tmp_path, sample + " ")["thread"]["id"]
    declared = save(tmp_path, sample, url=LOCAL)
    assert declared["thread"]["id"] == THREAD and declared["web"]["url_user_declared"]


def test_saved_page_metadata_conflicts_are_not_silently_associated(tmp_path):
    page = f'<!-- saved from url=(0063){LOCAL} --><main>{USER}</main>'
    r = save(tmp_path, page)
    assert r["thread"]["id"] == THREAD and not r["web"]["url_user_declared"]
    with pytest.raises(ValueError, match="Conflicting"):
        save(tmp_path, page, url=SHARE)
    with pytest.raises(ValueError, match="Conflicting"):
        save(tmp_path, f'<head><link rel=canonical href="{LOCAL}"><meta property="og:url" content="{SHARE}"></head>{USER}')


@pytest.mark.parametrize("html", [
    '<html><head><title>Shared chat</title></head><body>Log in to ChatGPT</body></html>',
    '<main><div data-testid="tool-call">Run test</div></main>',
    '<main><script type="application/json">{"role":"user","content":"decoy"}</script></main>',
    '<main><div style="display: none"><div data-testid="user-message">Hidden</div></div></main>',
    '<main><section data-turn="assistant"> </section></main>',
    '<main><article data-turn="user">Partial',
    USER + USER,
])
def test_refuse_unusable_or_ambiguous_pages(tmp_path, html):
    with pytest.raises(ValueError):
        save(tmp_path, html)


@pytest.mark.parametrize("url", [
    "http://chatgpt.com/local/" + THREAD, "https://chatgpt.com.attacker.invalid/local/" + THREAD,
    "https://chatgpt.com@attacker.invalid/local/" + THREAD, "https://chatgpt.com:444/local/" + THREAD,
    "file:///tmp/snapshot.html", SHARE + "/more", SHARE[:-1], LOCAL + "/../",
    "https://chatgpt.com/s/cx_1", "https://chatgpt.com/local/123", LOCAL + "\n",
])
def test_never_launch_for_untrusted_or_unsupported_urls(tmp_path, url):
    with pytest.raises(ValueError):
        web.read_web(url, profile=tmp_path / "profile")
    assert not (tmp_path / "profile").exists()


def test_profile_is_dedicated(tmp_path):
    (tmp_path / "other").write_text("personal profile")
    with pytest.raises(ValueError, match="dedicated"):
        web._profile_dir(tmp_path)
    profile = tmp_path / "isolated"
    assert web._profile_dir(profile) == web._profile_dir(profile)
    assert (tmp_path / "other").read_text() == "personal profile"


class FakePage:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.url = LOCAL
        self.moves = []

    def is_closed(self):
        return False

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, script, args):
        assert args["target"] == "/local/" + THREAD
        if args["move"]:
            self.moves.append(args["move"])
            return True
        html, top, bottom = next(self.steps)
        return {"html": html, "top": top, "bottom": bottom, "title": "test",
                "coversEnd": False, "height": 2100}


def test_browser_joins_overlapping_virtual_windows_without_duplicate_messages():
    top = USER + ANSWER
    bottom = ANSWER + USER.replace("u1", "u2")
    page = FakePage([(top, True, False)] * 3 + [(bottom, False, True)] * 3)
    progress = []
    result = web._collect(page, LOCAL, time.monotonic() + 5, lambda n, _: progress.append(n))
    assert page.moves == ["top", "down"]
    assert progress == [2, 3]
    assert result["web"]["flags"] == ["virtualized_windows"]
    assert result["web"]["complete"] is False
    assert [m["id"] for t in result["thread"]["turns"] for m in t["items"]] == ["u1", "a1", "u2"]


def test_browser_never_reads_different_chat_or_nonoverlapping_windows():
    page = FakePage([])
    page.url = SHARE
    with pytest.raises(ValueError, match="different chat"):
        web._collect(page, LOCAL, time.monotonic() + 1, None)
    page = FakePage([(USER, True, False)] * 3 + [(ANSWER, False, True)] * 3)
    with pytest.raises(ValueError, match="unambiguous overlap"):
        web._collect(page, LOCAL, time.monotonic() + 1, None)


def test_playwright_synthetic_display_only():
    """Optional real browser run. The page and all requests are fulfilled in memory."""
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as driver:
        try:
            browser = driver.chromium.launch(
                headless=True, executable_path=os.environ.get("CODEX_EXPORT_TEST_CHROMIUM")
            )
        except api.Error as error:
            if "Executable doesn't exist" in str(error) and not os.environ.get("CODEX_EXPORT_TEST_CHROMIUM"):
                pytest.skip("Chromium is not installed")
            raise
        try:
            page = browser.new_page()
            html = f'<main>{USER}{ANSWER}<div style="display:none">{USER}</div></main>'
            page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=html))
            page.goto(LOCAL)
            result = web._collect(page, LOCAL, time.monotonic() + 8, None)
            assert result["web"]["item_count"] == 2
            assert result["thread"]["id"] == THREAD
            # A fixed-height pane materializes only the currently visible
            # window. Independent message IDs preserve repeated prompt text.
            page.set_content("""<main><div id="box" style="height:200px;overflow:auto">
                <div style="height:700px"><div id="win" data-virtualized="true"></div></div>
                </div></main><script>
                const pane = document.getElementById('box');
                const win = document.getElementById('win');
                function update() {
                    const start = Math.floor(pane.scrollTop/100);
                    win.style.paddingTop = (100*start) + 'px';
                    win.replaceChildren();
                    for (let n = start; n < Math.min(start + 3, 7); n++) {
                        const row = document.createElement('article');
                        row.dataset.turn = n % 2 ? 'assistant' : 'user';
                        row.dataset.messageId = 'item-' + n;
                        row.style.height = '100px';
                        row.textContent = n % 2 ? 'Answer' : 'Prompt';
                        win.appendChild(row);
                    }
                }
                pane.addEventListener('scroll', update);
                update();
                </script>""")
            result = web._collect(page, LOCAL, time.monotonic() + 12, None)
            assert [row["id"] for turn in result["thread"]["turns"] for row in turn["items"]] == [
                f"item-{n}" for n in range(7)
            ]
            assert "virtualized_windows" in result["web"]["flags"]
        finally:
            browser.close()

def test_nested_activity_split_and_collapsed_text(tmp_path):
    body = (USER + '<article data-turn="assistant" data-message-id="m1">First.'
            '<div data-testid="tool-call" data-item-id="t1">Tool</div>'
            'Finally.<details><summary>Closed</summary><p>Not displayed</p></details></article>')
    r = save(tmp_path, body)
    items = r["thread"]["turns"][0]["items"]
    assert [i["type"] for i in items] == ["userMessage", "agentMessage", "visibleActivity", "agentMessage"]
    assert items[1]["id"] == "m1" and items[2]["id"] == "t1"
    assert items[3]["id"] != "m1" and "Finally." in items[3]["text"]
    assert "Closed" in str(items) and "Not displayed" not in str(items)
    assert "collapsed_content" in r["web"]["flags"]
    assert "nested_message_regions" in r["web"]["flags"]


def test_ambiguous_text_only_window_cannot_claim_an_alignment():
    first = {"id": None, "role": "user", "text": "One", "time": None}
    second = {"id": None, "role": "assistant", "text": "Two", "time": None}
    with pytest.raises(ValueError, match="reliable item IDs"):
        web._merge([first, second], [second])


def test_synthetic_ids_do_not_collide_with_real_displayed_ids(tmp_path):
    result = save(tmp_path, '<div data-turn="user">Q</div>' + ANSWER.replace('a1', 'web-item-1'))
    first, second = result["thread"]["turns"][0]["items"]
    assert second["id"] == "web-item-1" and first["id"] != second["id"]


def test_read_web_uses_dedicated_interactive_context_and_normalized_url(tmp_path, monkeypatch):
    api = pytest.importorskip("playwright.sync_api")
    from types import SimpleNamespace
    from contextlib import nullcontext
    captured = {}

    class Browser:
        def new_page(self):
            return self

        def goto(self, url, **kwargs):
            captured["url"] = url

        def close(self):
            captured["closed"] = True

    def launch(path, **kwargs):
        captured.update(path=path, **kwargs)
        return Browser()

    driver = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
    monkeypatch.setattr(api, "sync_playwright", lambda: nullcontext(driver))
    monkeypatch.setattr(web, "_collect", lambda page, url, deadline, progress: {"source": url})
    res = web.read_web(SHARE + "?tracking=must-not-navigate#fragment", profile=tmp_path / "account")
    assert captured["url"] == res["source"] == SHARE
    assert captured["path"] == tmp_path / "account"
    assert captured["headless"] is False and captured["accept_downloads"] is False
    assert captured["chromium_sandbox"] and captured["closed"]


def _shared_layout():
    return """<!doctype html><html><head><title>Shared chat</title></head>
    <body><header role="banner"><h1>Review the example</h1></header>
    <main><div data-testid="user-message">Unrelated preview</div>
    <div data-transcript-key="message-0">
      <article id="message-0" data-conversation-bubble="true"><div data-user-message-bubble="true"><span id="prompt">Review…</span>
      <button id="more" data-thread-find-skip="true" data-markdown-copy="exclude" aria-expanded="false">Show more</button>
      <button id="decoy" aria-expanded="false">Show more</button></div></article></div>
    <button id="worked" data-turn-disclosure-button aria-expanded="false" aria-controls="log">Worked for 2m</button>
    <div id="log" data-history-section="disclosure" inert aria-hidden="true">
      <div data-transcript-key="item-0-0"><article id="item-0-0"><button aria-expanded="false">Read example.txt</button></article></div>
      <div data-transcript-key="item-0-1"><article id="item-0-1"><p>Generated example</p></article></div>
    </div>
    <div data-transcript-key="message-1"><article id="message-1"><div>Reviewed.</div></article></div>
    <div data-transcript-key="message-2"><article id="message-2" data-conversation-bubble="true"><div data-user-message-bubble="true">Again</div></article></div>
    <div data-transcript-key="item-2-0"><article id="item-2-0"><button>Read manifest</button></article></div>
    <div data-transcript-key="message-3"><article id="message-3">Finished.<button data-thread-find-skip="true" data-markdown-copy="exclude" aria-expanded="false">Show more</button></article></div>
    <div data-transcript-key="message-5"><article id="message-6">Incorrect wrapper</article></div>
    <article id="message-7">Unrelated card</article>
    <button data-turn-disclosure-button aria-expanded="false">Submit changes</button>
    <a href="https://example.invalid/"><button data-turn-disclosure-button aria-expanded="false">Worked</button></a>
    </main></body></html>"""


def test_saved_codex_share_skips_unexpanded_regions_and_never_assumes_full_history(tmp_path):
    result = save(tmp_path, _shared_layout(), url=SHARE)
    meta = result["web"]
    assert meta["complete"] is False
    assert meta["displayed_roles"] == {"user": 2, "assistant": 2, "activity": 1}
    assert meta["display_controls"]["collapsed_prompt_controls"] == 1
    assert meta["display_controls"]["hidden_history_sections"] == 1
    assert meta["display_controls"]["hidden_articles"] == 2
    assert "collapsed_content" in meta["flags"]
    assert result["thread"]["name"] == "Review the example"
    rows = [row for turn in result["thread"]["turns"] for row in turn["items"]]
    assert [row["id"] for row in rows] == ["message-0", "message-1", "message-2", "item-2-0", "message-3"]
    assert "Read example.txt" not in str(rows) and "Read manifest" in str(rows)
    assert "Unrelated" not in str(rows) and "Incorrect wrapper" not in str(rows)


def test_live_codex_disclosures_are_scoped_to_history_and_prompt():
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as driver:
        try:
            browser = driver.chromium.launch(
                headless=True, executable_path=os.environ.get("CODEX_EXPORT_TEST_CHROMIUM")
            )
        except api.Error as error:
            if "Executable doesn't exist" in str(error) and not os.environ.get("CODEX_EXPORT_TEST_CHROMIUM"):
                pytest.skip("Chromium is not installed")
            raise
        try:
            page = browser.new_page()
            source = _shared_layout() + """<script>
                window.performed = [];
                for (const button of document.querySelectorAll("button")) {
                    button.addEventListener("click", event => {
                        event.preventDefault();
                        performed.push(button.id || button.innerText);
                        button.setAttribute("aria-expanded", "true");
                        if (button.id === "worked") {
                            document.getElementById("log").removeAttribute("inert");
                            document.getElementById("log").removeAttribute("aria-hidden");
                        }
                        if (button.id === "more") document.getElementById("prompt").textContent = "Review this fully";
                    });
                }
                </script>"""
            page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=source))
            page.goto(SHARE)
            result = web._collect(page, SHARE, time.monotonic() + 10, None)
            assert page.evaluate("window.performed") == ["more", "worked"]
            rows = [row for turn in result["thread"]["turns"] for row in turn["items"]]
            assert [row["id"] for row in rows] == [
                "message-0", "item-0-0", "item-0-1", "message-1", "message-2", "item-2-0", "message-3"
            ]
            assert rows[0]["content"][0]["text"].strip() == "Review this fully"
            assert rows[1]["text"] == "Read example.txt" and rows[2]["text"] == "Generated example"
            assert result["thread"]["name"] == "Review the example"
            web_meta = result["web"]
            assert web_meta["complete"] is False and web_meta["displayed_roles"] == {
                "user": 2, "assistant": 2, "activity": 3
            }
            assert web_meta["display_controls"]["history_expansions"] == 1
            assert web_meta["display_controls"]["prompt_expansions"] == 1
            assert web_meta["display_controls"]["hidden_articles"] == 0
        finally:
            browser.close()


@pytest.mark.parametrize("incoming", [["a", "c", "d"], ["a", "b", "d"], ["a", "b", "c", "d"]])
def test_sticky_header_and_delayed_interleaved_items_use_ordered_anchors(incoming):
    def row(key):
        return {"id": key, "role": "assistant", "text": "Same displayed text", "time": None}
    keys = ["a", "b", "c"] if incoming == ["a", "c", "d"] else ["a", "c", "d"]
    rows = [row(k) for k in keys]
    if incoming == ["a", "b", "d"]:
        # b and c each appear in only one window between the same anchors.
        with pytest.raises(ValueError, match="unambiguous"):
            web._merge(rows, [row(k) for k in incoming])
        assert [r["id"] for r in rows] == keys
    else:
        web._merge(rows, [row(k) for k in incoming])
        assert [r["id"] for r in rows] == ["a", "b", "c", "d"]


def test_sign_in_restarts_capture_without_stitching_across_accounts():
    class Redirect(FakePage):
        visited = []

        def evaluate(self, script, args):
            result = super().evaluate(script, args)
            if args["move"] == "down":
                self.url = "https://chatgpt.com/"
            return result

        def goto(self, url, **kwargs):
            self.visited.append(url)
            self.url = url

    page = Redirect([(USER, True, False)] * 3 + [(ANSWER, True, True)] * 3)
    result = web._collect(page, LOCAL, time.monotonic() + 5, None)
    assert page.visited == [LOCAL]
    assert "Repeat me" not in str(result)
    assert result["web"]["displayed_roles"] == {"assistant": 1}


def test_no_read_on_external_authentication_origin():
    class SignIn(FakePage):
        def wait_for_timeout(self, ms):
            self.url = LOCAL

        def evaluate(self, script, args):
            assert self.url == LOCAL
            return super().evaluate(script, args)

    page = SignIn([(USER, True, True)] * 3)
    page.url = "https://auth.example.invalid/"
    result = web._collect(page, LOCAL, time.monotonic() + 5, None)
    assert result["web"]["displayed_roles"] == {"user": 1}


def test_offline_chat_drafts_and_hidden_transcript_are_never_substituted(tmp_path):
    draft = ('<div data-testid="user-message" contenteditable="plaintext-only">Draft</div>'
             '<div role="textbox"><div data-message-author-role="user">Pending</div></div>')
    result = save(tmp_path, USER + draft + '<section aria-busy="true">' + ANSWER + '</section>')
    assert result["web"]["item_count"] == 2 and result["web"]["active"]
    assert "Draft" not in str(result) and "Pending" not in str(result)
    with pytest.raises(ValueError, match="No readable"):
        save(tmp_path, USER + '<div data-transcript-key="message-4" inert>'
             '<article id="message-4">Hidden</article></div>')


def test_unrelated_profile_marker_rejected(tmp_path):
    (tmp_path / ".codex-exporter-profile").write_text("Unrelated", encoding="utf-8")
    with pytest.raises(ValueError, match="dedicated"):
        web._profile_dir(tmp_path)
