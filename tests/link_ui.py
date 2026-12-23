"""App-level acceptance for links: clicking a note link, /link and Ctrl+Shift+K.

Runs a real uvicorn against a throwaway data directory and drives headless Chrome over CDP,
so the checks cover the click handler, the dialog and the autosave round-trip, not just the
serialiser.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_check import CDP, HERE, HOST, REPO, Http, wait_port, require_chrome  # noqa: E402

DATA = HERE / "data-linkui"
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome-link"
PORT = 8125
DEBUG_PORT = 9348

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def wait_until(predicate, timeout=8.0, interval=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001 - a reloading page can throw mid-poll
            pass
        time.sleep(interval)
    return False


def main():
    if not require_chrome():
        return
    if DATA.exists():
        shutil.rmtree(DATA)
    notes = DATA / "notes" / "admin"
    (notes / "sub").mkdir(parents=True)
    (notes / "links.md").write_text(
        "# A\n\n[to b](sub/b.md) and [gone](sub/missing.md) and [web](https://example.com).\n",
        encoding="utf-8",
    )
    (notes / "sub" / "b.md").write_text("# B\n\nsecond note.\n", encoding="utf-8")

    env = dict(os.environ, FLOWNOTES_DATA=str(DATA), PYTHONPATH=str(REPO))
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            HOST,
            "--port",
            str(PORT),
            "--log-level",
            "warning",
        ],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    chrome = None
    try:
        assert wait_port(PORT), "server did not start"
        api = Http(PORT)
        api.request("POST", "/api/setup", {"username": "admin", "password": "verify-password"})
        api.request("POST", "/api/resync", {})

        if PROFILE.exists():
            shutil.rmtree(PROFILE)
        PROFILE.mkdir(parents=True)
        chrome = subprocess.Popen(
            [
                "google-chrome",
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                f"--user-data-dir={PROFILE}",
                f"--remote-debugging-port={DEBUG_PORT}",
                "--window-size=1280,800",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp = CDP(DEBUG_PORT)
        for domain in ("Page", "Runtime", "Network"):
            cdp.send(f"{domain}.enable")
        cdp.send(
            "Network.setCookie",
            {
                "name": "flownotes_session",
                "value": api.cookie.split("=", 1)[1],
                "domain": HOST,
                "path": "/",
            },
        )
        # Collect page-side errors so a silent exception in a handler is visible.
        cdp.send(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": (
                    "window.__errs = [];"
                    "addEventListener('error', (e) => __errs.push(String(e.message)));"
                    "addEventListener('unhandledrejection',"
                    " (e) => __errs.push(String((e.reason && e.reason.message) || e.reason)));"
                )
            },
        )

        def click_element(selector):
            rect = cdp.eval(
                "(() => { const el = document.querySelector(%s); if (!el) return null;"
                " const r = el.getBoundingClientRect();"
                " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()"
                % json.dumps(selector)
            )
            if not rect:
                return False
            for kind in ("mousePressed", "mouseReleased"):
                cdp.send(
                    "Input.dispatchMouseEvent",
                    {
                        "type": kind,
                        "x": rect["x"],
                        "y": rect["y"],
                        "button": "left",
                        "clickCount": 1,
                    },
                )
            return True

        def diagnostics():
            return cdp.eval(
                "JSON.stringify({ menuHidden: document.querySelector('.slash-menu').hidden,"
                " menuText: document.querySelector('.slash-menu').innerText,"
                " dialogHidden: document.getElementById('link-dialog').hidden,"
                " tail: document.querySelector('.tiptap').innerHTML.slice(-320),"
                " errs: window.__errs || [] })"
            )

        def open_note(name):
            cdp.send(
                "Page.navigate", {"url": f"http://{HOST}:{PORT}/?note={urllib.parse.quote(name)}"}
            )
            assert wait_until(lambda: cdp.eval("!!document.querySelector('.tiptap')"), 15)
            time.sleep(0.8)

        def read(name):
            _status, payload = api.request("GET", "/api/note?path=" + urllib.parse.quote(name))
            return json.loads(payload)["content"]

        def focus_end():
            cdp.eval(
                "(() => { const ed = document.querySelector('.tiptap'); ed.focus();"
                " const s = window.getSelection(); s.selectAllChildren(ed); s.collapseToEnd();"
                " return 1; })()"
            )

        def key(key_name, code, vk, modifiers=0):
            for kind in ("keyDown", "keyUp"):
                cdp.send(
                    "Input.dispatchKeyEvent",
                    {
                        "type": kind,
                        "modifiers": modifiers,
                        "key": key_name,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "nativeVirtualKeyCode": vk,
                    },
                )

        def fill_link_dialog(text, href):
            cdp.eval(
                "(() => {"
                f"document.getElementById('link-text').value = {json.dumps(text)};"
                f"document.getElementById('link-href').value = {json.dumps(href)};"
                "document.getElementById('link-confirm').click(); return 1; })()"
            )

        # 1. A link to another note opens it in the app instead of navigating away.
        open_note("links.md")
        check(
            "the note link is rendered as an anchor",
            bool(cdp.eval("!!document.querySelector('.tiptap a[href=\"sub/b.md\"]')")),
        )
        check(
            "a web link opens in a new tab",
            cdp.eval(
                "(() => { const a = document.querySelector('.tiptap a[href=\"https://example.com\"]');"
                " return !!a && a.getAttribute('target') === '_blank'"
                " && (a.getAttribute('rel') || '').includes('noopener'); })()"
            ),
        )
        link_states = json.loads(
            cdp.eval(
                "JSON.stringify((() => {"
                " const ok = document.querySelector('.tiptap a[href=\"sub/b.md\"]');"
                " const missing = document.querySelector('.tiptap a[href=\"sub/missing.md\"]');"
                " const read = (a) => { const s = getComputedStyle(a);"
                "  const mark = a.querySelector('.note-link');"
                "  return { color: s.color, decoration: s.textDecorationLine,"
                "    state: mark && mark.dataset.linkState, title: (mark && mark.title) || '' }; };"
                " return { ok: read(ok), missing: read(missing) };"
                "})())"
            )
        )

        def rgb(value):
            return [
                int(part) for part in value[value.index("(") + 1 : value.index(")")].split(",")[:3]
            ]

        ok_rgb = rgb(link_states["ok"]["color"])
        missing_rgb = rgb(link_states["missing"]["color"])
        check(
            "an existing note link is blue and underlined",
            ok_rgb[2] > ok_rgb[0]
            and ok_rgb[2] > ok_rgb[1]
            and "underline" in link_states["ok"]["decoration"]
            and link_states["ok"]["state"] == "ok",
            str(link_states["ok"]),
        )
        check(
            "a missing note link is red and still underlined",
            missing_rgb[0] > missing_rgb[1]
            and missing_rgb[0] > missing_rgb[2]
            and "underline" in link_states["missing"]["decoration"]
            and link_states["missing"]["state"] == "missing",
            str(link_states["missing"]),
        )
        check(
            "note link hover hints name the destination",
            "sub/b.md" in link_states["ok"]["title"]
            and "sub/missing.md" in link_states["missing"]["title"],
            str(link_states),
        )

        # Hovering the missing link shows the tooltip and leaving hides it.
        missing_rect = json.loads(
            cdp.eval(
                "JSON.stringify((() => {"
                " const r = document.querySelector('.tiptap a[href=\"sub/missing.md\"]')"
                "   .getBoundingClientRect();"
                " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })())"
            )
        )
        cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": missing_rect["x"], "y": missing_rect["y"]},
        )
        check(
            "hovering a missing note link shows its tooltip",
            wait_until(
                lambda: not cdp.eval("document.getElementById('link-tooltip').hidden")
                and "sub/missing.md"
                in cdp.eval("document.getElementById('link-tooltip').textContent"),
                4,
            ),
            cdp.eval(
                "JSON.stringify({ hidden: document.getElementById('link-tooltip').hidden,"
                " text: document.getElementById('link-tooltip').textContent })"
            ),
        )
        cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 8, "y": 8})
        check(
            "leaving the link hides its tooltip",
            wait_until(lambda: cdp.eval("document.getElementById('link-tooltip').hidden"), 4),
        )

        # Clicking a missing note link must stay put and explain why.
        click_element('.tiptap a[href="sub/missing.md"]')
        time.sleep(0.3)
        check(
            "clicking a missing note link does not navigate away",
            "note=links.md" in cdp.eval("location.search"),
            cdp.eval("location.search"),
        )
        check(
            "clicking a missing note link shows a notice",
            not cdp.eval("document.getElementById('snackbar').hidden")
            and "sub/missing.md" in cdp.eval("document.getElementById('snackbar').textContent"),
        )
        click_element('.tiptap a[href="sub/b.md"]')
        ok = wait_until(lambda: "note=sub%2Fb.md" in cdp.eval("location.search"), 8)
        check("clicking a note link switches the open note", ok, cdp.eval("location.search"))
        check(
            "the linked note is loaded",
            "second note." in cdp.eval("document.querySelector('.tiptap').innerText"),
        )
        check("a note link stays in the same document", bool(cdp.eval("location.pathname === '/'")))

        # 2. Ctrl/Cmd+Shift+K inserts a link at the caret.
        open_note("links.md")
        focus_end()
        key("K", "KeyK", 75, modifiers=10)  # Ctrl + Shift
        check(
            "the shortcut opens the link dialog",
            wait_until(lambda: not cdp.eval("document.getElementById('link-dialog').hidden"), 5),
        )
        fill_link_dialog("crit", "https://example.com/crit")
        time.sleep(1.8)
        saved = read("links.md")
        check(
            "the shortcut writes `[text](url)`", "[crit](https://example.com/crit)" in saved, saved
        )

        # Typing after the inserted link must not silently extend it.
        cdp.send("Input.insertText", {"text": "Z"})
        time.sleep(1.6)
        saved = read("links.md")
        check(
            "typing after an inserted link is plain text",
            "[crit](https://example.com/crit)Z" in saved,
            saved,
        )

        # 3. /link does the same from the slash menu. A real Enter starts the paragraph; typing
        # the command one character at a time keeps the final "k" from landing after Enter.
        focus_end()
        key("Enter", "Enter", 13)
        for character in ("/", "l", "i", "n", "k"):
            cdp.send("Input.insertText", {"text": character})
            time.sleep(0.05)
        check(
            "the slash menu offers Link",
            wait_until(lambda: not cdp.eval("document.querySelector('.slash-menu').hidden"), 5),
            diagnostics(),
        )
        key("Enter", "Enter", 13)
        opened = wait_until(
            lambda: not cdp.eval("document.getElementById('link-dialog').hidden"), 5
        )
        check("choosing /link opens the dialog", opened, diagnostics())
        fill_link_dialog("b note", "sub/b.md")
        time.sleep(1.8)
        saved = read("links.md")
        check("`/link` writes a note link", "[b note](sub/b.md)" in saved, saved)
        check(
            "the earlier links are still intact",
            "[to b](sub/b.md)" in saved and "[crit](https://example.com/crit)" in saved,
            saved,
        )

        # 4. An empty destination must not write a broken link.
        focus_end()
        key("K", "KeyK", 75, modifiers=10)
        wait_until(lambda: not cdp.eval("document.getElementById('link-dialog').hidden"), 5)
        fill_link_dialog("nothing", "")
        time.sleep(0.5)
        check("an empty destination writes nothing", "nothing" not in read("links.md"))

        # 5. Creating the missing target turns the red link blue without reopening the note.
        open_note("links.md")
        api.request("POST", "/api/note", {"path": "sub/missing.md", "content": "# Now here\n"})
        check(
            "a created target refreshes an existing link's state",
            wait_until(
                lambda: cdp.eval(
                    "document.querySelector('.tiptap a[href=\"sub/missing.md\"] .note-link')"
                    "?.dataset.linkState === 'ok'"
                ),
                10,
            ),
            cdp.eval(
                "document.querySelector('.tiptap a[href=\"sub/missing.md\"] .note-link')"
                "?.className || 'no link'"
            ),
        )
    finally:
        if chrome is not None:
            chrome.send_signal(signal.SIGTERM)
            try:
                chrome.wait(timeout=10)
            except subprocess.TimeoutExpired:
                chrome.kill()
                chrome.wait(timeout=5)
        server.terminate()
        server.wait(timeout=10)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all link UI checks passed")


if __name__ == "__main__":
    main()
