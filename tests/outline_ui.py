"""App-level acceptance for the document outline panel.

Runs a real uvicorn against a throwaway data directory and drives headless Chrome over CDP:
the button left of the note name, the closed-by-default panel, heading hierarchy, jumping to
headings, live updates while editing, the empty state and the localized labels.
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

DATA = HERE / "data-outlineui"
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome-outline"
PORT = 8126
DEBUG_PORT = 9349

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
    notes.mkdir(parents=True)
    filler = " ".join(["Long paragraph content for scrolling the editor canvas."] * 12)
    headings = ["# First Section", "## Details", "### Deep Dive"]
    content = (
        headings[0]
        + "\n\n"
        + filler
        + "\n\n"
        + headings[1]
        + "\n\n"
        + filler
        + "\n\n"
        + headings[2]
        + "\n\n"
        + (filler + "\n\n") * 6
    )
    (notes / "outline.md").write_text(content, encoding="utf-8")
    (notes / "plain.md").write_text("just body text\n\nno headings here\n", encoding="utf-8")
    (notes / "sub").mkdir()
    (notes / "sub" / "child.md").write_text("# Child\n", encoding="utf-8")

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

        def click_selector(selector, index=0):
            point = cdp.eval(
                "(() => { const el = document.querySelectorAll(%s)[%d]; if (!el) return null;"
                " const r = el.getBoundingClientRect();"
                " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()"
                % (json.dumps(selector), index)
            )
            if not point:
                return False
            for kind in ("mousePressed", "mouseReleased"):
                cdp.send(
                    "Input.dispatchMouseEvent",
                    {
                        "type": kind,
                        "x": point["x"],
                        "y": point["y"],
                        "button": "left",
                        "clickCount": 1,
                    },
                )
            return True

        def click_button(element_id):
            return click_selector(f"#{element_id}")

        def open_note(name):
            cdp.send(
                "Page.navigate", {"url": f"http://{HOST}:{PORT}/?note={urllib.parse.quote(name)}"}
            )
            assert wait_until(lambda: cdp.eval("!!document.querySelector('.tiptap')"), 15)
            time.sleep(0.8)

        # 1. The toggle sits to the left of the note name and the panel starts closed.
        open_note("outline.md")
        positions = json.loads(
            cdp.eval(
                "JSON.stringify((() => {"
                " const btn = document.getElementById('btn-outline').getBoundingClientRect();"
                " const items = document.querySelectorAll('#breadcrumb .breadcrumb__item');"
                " const name = items[items.length - 1].getBoundingClientRect();"
                " return { btnRight: btn.right, nameLeft: name.left,"
                "   hidden: document.getElementById('outline-panel').hidden,"
                "   expanded: document.getElementById('btn-outline').getAttribute('aria-expanded') };"
                "})())"
            )
        )
        check("outline button exists in the top bar", positions["btnRight"] > 0, positions)
        check(
            "outline button is to the left of the note name",
            positions["btnRight"] <= positions["nameLeft"],
            positions,
        )
        check(
            "outline panel is closed by default",
            positions["hidden"] is True and positions["expanded"] == "false",
            positions,
        )
        check(
            "the outline items stay hidden until the panel opens",
            cdp.eval(
                "(() => { const item = document.querySelector('.outline__item');"
                " return !item || item.getClientRects().length === 0; })()"
            ),
        )

        # 2. Opening shows the heading hierarchy in document order.
        click_button("btn-outline")
        opened = wait_until(
            lambda: not cdp.eval("document.getElementById('outline-panel').hidden"), 4
        )
        check("clicking the outline button opens the panel", opened)
        outline = json.loads(
            cdp.eval(
                "JSON.stringify({"
                " expanded: document.getElementById('btn-outline').getAttribute('aria-expanded'),"
                " items: [...document.querySelectorAll('.outline__item')].map((item) => ({"
                "   text: item.textContent, level: item.dataset.level,"
                "   pad: parseFloat(item.style.paddingInlineStart),"
                "   active: item.classList.contains('is-active') })) })"
            )
        )
        check(
            "outline lists every heading with its text",
            [item["text"] for item in outline["items"]]
            == ["First Section", "Details", "Deep Dive"],
            outline["items"],
        )
        check(
            "heading levels are kept and nested levels are indented",
            [item["level"] for item in outline["items"]] == ["1", "2", "3"]
            and outline["items"][0]["pad"]
            < outline["items"][1]["pad"]
            < outline["items"][2]["pad"],
            outline["items"],
        )
        check(
            "the first heading is active at the top",
            outline["items"][0]["active"],
            outline["items"],
        )

        # 3. Clicking a heading scrolls the canvas and marks that row active.
        scroll_before = cdp.eval("document.getElementById('canvas').scrollTop")
        click_selector(".outline__item", 1)
        time.sleep(0.3)
        jumped = json.loads(
            cdp.eval(
                "JSON.stringify({ scrollTop: document.getElementById('canvas').scrollTop,"
                " h2Top: document.querySelector('.tiptap h2').getBoundingClientRect().top,"
                " canvasTop: document.getElementById('canvas').getBoundingClientRect().top,"
                " active: [...document.querySelectorAll('.outline__item')].findIndex((item) =>"
                "   item.classList.contains('is-active')) })"
            )
        )
        check(
            "clicking an outline row scrolls the canvas",
            jumped["scrollTop"] > scroll_before,
            jumped,
        )
        check(
            "the chosen heading is brought into view",
            jumped["canvasTop"] <= jumped["h2Top"] <= jumped["canvasTop"] + 120,
            jumped,
        )
        check("clicking an outline row marks it active", jumped["active"] == 1, jumped)

        click_selector(".outline__item", 2)
        time.sleep(0.3)
        jumped_third = json.loads(
            cdp.eval(
                "JSON.stringify({ scrollTop: document.getElementById('canvas').scrollTop,"
                " active: [...document.querySelectorAll('.outline__item')].findIndex((item) =>"
                "   item.classList.contains('is-active')) })"
            )
        )
        check(
            "jumping to a deeper heading scrolls further and updates the active row",
            jumped_third["scrollTop"] > jumped["scrollTop"] and jumped_third["active"] == 2,
            jumped_third,
        )

        # 4. Editing a heading updates the outline live.
        cdp.eval(
            "(() => { const h1 = document.querySelector('.tiptap h1');"
            " const range = document.createRange(); range.selectNodeContents(h1);"
            " range.collapse(false); const sel = getSelection();"
            " sel.removeAllRanges(); sel.addRange(range); document.querySelector('.tiptap').focus();"
            " return 1; })()"
        )
        cdp.send("Input.insertText", {"text": "X"})
        check(
            "editing a heading updates its outline label",
            wait_until(
                lambda: cdp.eval(
                    "document.querySelector('.outline__item')?.textContent === 'First SectionX'"
                ),
                5,
            ),
            cdp.eval("document.querySelector('.outline__item')?.textContent || ''"),
        )

        # 5. Close button, toggle and Escape all close the panel.
        click_button("btn-outline-close")
        check(
            "the close button hides the panel",
            wait_until(lambda: cdp.eval("document.getElementById('outline-panel').hidden"), 4),
        )
        click_button("btn-outline")
        wait_until(lambda: not cdp.eval("document.getElementById('outline-panel').hidden"), 4)
        click_button("btn-outline")
        check(
            "clicking the toggle again hides the panel",
            wait_until(lambda: cdp.eval("document.getElementById('outline-panel').hidden"), 4),
        )
        click_button("btn-outline")
        wait_until(lambda: not cdp.eval("document.getElementById('outline-panel').hidden"), 4)
        for kind in ("keyDown", "keyUp"):
            cdp.send(
                "Input.dispatchKeyEvent",
                {
                    "type": kind,
                    "key": "Escape",
                    "code": "Escape",
                    "windowsVirtualKeyCode": 27,
                    "nativeVirtualKeyCode": 27,
                },
            )
        check(
            "Escape closes the outline panel",
            wait_until(lambda: cdp.eval("document.getElementById('outline-panel').hidden"), 4),
        )

        # 6. A note without headings shows the empty state.
        open_note("plain.md")
        check(
            "the panel is closed again after opening another note directly",
            cdp.eval("document.getElementById('outline-panel').hidden") is True,
        )
        click_button("btn-outline")
        wait_until(lambda: not cdp.eval("document.getElementById('outline-panel').hidden"), 4)
        empty_state = json.loads(
            cdp.eval(
                "JSON.stringify({"
                " emptyHidden: document.getElementById('outline-empty').hidden,"
                " emptyText: document.getElementById('outline-empty').textContent.trim(),"
                " listHidden: document.getElementById('outline-list').hidden })"
            )
        )
        check(
            "a note with no headings shows the outline empty state",
            empty_state["emptyHidden"] is False
            and empty_state["listHidden"] is True
            and empty_state["emptyText"] == "No headings in this note",
            empty_state,
        )

        # 7. The new strings follow the interface language.
        click_button("btn-language")
        wait_until(lambda: cdp.eval("!!document.querySelector('.m3-menu')"), 4)
        clicked_locale = cdp.eval(
            "(() => { const item = [...document.querySelectorAll('.m3-menu__item')]"
            ".find((el) => el.textContent.includes('繁體中文')); if (!item) return false;"
            " item.click(); return true; })()"
        )
        check("the language menu opens", clicked_locale is True)
        localized = wait_until(
            lambda: cdp.eval("document.getElementById('btn-outline').title") == "大綱"
            and cdp.eval("document.getElementById('outline-empty').textContent.trim()")
            == "這篇筆記沒有標題",
            4,
        )
        check(
            "Traditional Chinese labels are applied to the outline",
            localized,
            cdp.eval(
                "JSON.stringify({ title: document.getElementById('btn-outline').title,"
                " empty: document.getElementById('outline-empty').textContent.trim() })"
            ),
        )
        check(
            "no uncaught page errors",
            json.loads(cdp.eval("JSON.stringify(window.__errs || [])")) == [],
            cdp.eval("JSON.stringify(window.__errs || [])"),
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
    print("all outline UI checks passed")


if __name__ == "__main__":
    main()
