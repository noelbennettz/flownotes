"""Headless-Chrome check of the notes UI after the performance work.

Verifies that the tree is not rebuilt when a note is opened or a folder is toggled, that the
rendering, search and autosave flows still work, and measures how much DOM work the rebuilt
tree used to cost next to the class toggling that replaced it. Chrome runs on its own profile
under tmp/ and is stopped by PID at the end.
"""

import http.client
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

import websocket

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("FLOWNOTES_REPO") or Path(__file__).resolve().parent.parent)
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome"
DATA = HERE / "data-ui"
HOST = "127.0.0.1"
PORT = 8113
DEBUG_PORT = 9333
NOTE_COUNT = 300

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def wait_port(port, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection(HOST, port, timeout=1)
            conn.request("GET", "/")
            conn.getresponse().read()
            conn.close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def require_chrome() -> bool:
    """Browser checks skip (not fail) on a machine without Chrome; CI images may differ."""
    if shutil.which("google-chrome"):
        return True
    print("SKIP: google-chrome is not installed; this check needs a browser.")
    return False


class Http:
    def __init__(self, port):
        self.port = port
        self.cookie = ""

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection(HOST, self.port, timeout=30)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = self.cookie
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        data = response.read()
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and "flownotes_session=" in value:
                self.cookie = value.split(";")[0]
        conn.close()
        return response.status, data


class CDP:
    def __init__(self, debug_port):
        self.id = 0
        deadline = time.time() + 30
        target = None
        while time.time() < deadline:
            try:
                conn = http.client.HTTPConnection(HOST, debug_port, timeout=1)
                conn.request("GET", "/json/list")
                targets = json.loads(conn.getresponse().read())
                conn.close()
                pages = [target for target in targets if target["type"] == "page"]
                if pages:
                    target = pages[0]
                    break
            except OSError:
                pass
            time.sleep(0.2)
        if target is None:
            raise SystemExit("no Chrome target")
        self.ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=30)

    def send(self, method, params=None):
        self.id += 1
        self.ws.send(json.dumps({"id": self.id, "method": method, "params": params or {}}))
        while True:
            reply = json.loads(self.ws.recv())
            if reply.get("id") == self.id:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply.get("result", {})

    def eval(self, expression, await_promise=False):
        result = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
        )
        if "exceptionDetails" in result:
            raise RuntimeError(str(result["exceptionDetails"])[:400])
        return result["result"].get("value")


def seed(notes_root: Path):
    body = "# Heading\n\n" + ("lorem ipsum dolor sit amet " * 20) + "\n"
    for index in range(NOTE_COUNT):
        folder = notes_root / f"folder-{index % 10:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"note-{index:03d}.md").write_text(f"{body}note {index}\n", encoding="utf-8")


def main():
    if not require_chrome():
        return
    if DATA.exists():
        shutil.rmtree(DATA)
    notes_root = DATA / "notes" / "admin"
    notes_root.mkdir(parents=True)
    seed(notes_root)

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
    cdp = None
    try:
        if not wait_port(PORT):
            raise SystemExit("server did not start")
        api = Http(PORT)
        status, _ = api.request(
            "POST", "/api/setup", {"username": "admin", "password": "verify-password"}
        )
        check("setup", status == 200, str(status))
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
        for domain in ("Page", "Runtime", "Log", "Network"):
            cdp.send(f"{domain}.enable")
        cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
        )
        cdp.send(
            "Network.setCookie",
            {
                "name": "flownotes_session",
                "value": api.cookie.split("=", 1)[1],
                "domain": HOST,
                "path": "/",
            },
        )
        cdp.send("Page.navigate", {"url": f"http://{HOST}:{PORT}/"})
        time.sleep(1.2)
        cdp.eval(
            "window.__consoleErrors = [];"
            "window.addEventListener('error', (event) => window.__consoleErrors.push(String(event.message)));"
            "window.addEventListener('unhandledrejection',"
            " (event) => window.__consoleErrors.push(String(event.reason)));"
            "'hooked'"
        )

        def wait_for(expression, timeout=10.0):
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    if cdp.eval(expression):
                        return True
                except RuntimeError:
                    pass
                time.sleep(0.1)
            return False

        check(
            "tree renders its top level",
            wait_for("document.querySelectorAll('.tree-row--folder').length === 10"),
            str(cdp.eval("document.querySelectorAll('.tree-row--folder').length")),
        )
        check(
            "collapsed folders keep their children out of the DOM",
            cdp.eval("document.querySelector('#tree').getElementsByTagName('*').length") < 1000,
            str(cdp.eval("document.querySelector('#tree').getElementsByTagName('*').length")),
        )
        check(
            "first note opens on load",
            wait_for("!!document.querySelector('.tiptap')"),
            str(cdp.eval("document.querySelector('#save-status').textContent")),
        )

        # The note that opened on load lives in folder-00, so that folder has rows already.
        check(
            "the folder holding the open note is expanded",
            bool(
                cdp.eval(
                    "[...document.querySelectorAll('.tree-node')]"
                    ".some((n) => n.dataset.path === 'folder-00' && n.classList.contains('is-open'))"
                )
            ),
            str(
                cdp.eval(
                    "JSON.stringify([...document.querySelectorAll('.tree-node.is-open')]"
                    ".map((n) => n.dataset.path))"
                )
            ),
        )

        # --- opening another note keeps the DOM it already has ----------------------
        cdp.eval("""
            window.__firstRow = document.querySelector('.tree-row--file');
            window.__otherRow = document.querySelectorAll('.tree-row--file')[5];
            window.__firstRow.__marker = 'kept';
            window.__otherRow.__marker = 'kept';
            window.__treeRef = document.querySelector('#tree');
            'ok'
            """)
        cdp.eval("document.querySelectorAll('.tree-row--file')[5].click(); 'clicked'")
        time.sleep(1.0)
        check(
            "rows are the same DOM nodes after opening another note",
            bool(
                cdp.eval("window.__firstRow.isConnected && window.__firstRow.__marker === 'kept'")
            ),
        )
        check(
            "the clicked note is the active one",
            cdp.eval("document.querySelector('.tree-row.is-active')?.dataset.path")
            == cdp.eval("window.__otherRow.dataset.path"),
            str(cdp.eval("document.querySelector('.tree-row.is-active')?.dataset.path")),
        )
        check(
            "tree container untouched",
            bool(cdp.eval("document.querySelector('#tree') === window.__treeRef")),
        )
        check(
            "editor shows the opened note",
            "note 5" in (cdp.eval("document.querySelector('.tiptap').innerText") or ""),
            (cdp.eval("document.querySelector('.tiptap').innerText") or "")[:60],
        )

        # --- folder toggle -----------------------------------------------------------
        cdp.eval("""
            window.__target = [...document.querySelectorAll('.tree-node')]
              .find((node) => node.dataset.path === 'folder-05');
            'found'
            """)
        check(
            "the target folder starts collapsed",
            bool(cdp.eval("!window.__target.classList.contains('is-open')")),
        )
        cdp.eval("window.__target.firstElementChild.click(); 'toggled'")
        time.sleep(0.2)
        check(
            "toggle opens the folder",
            bool(cdp.eval("window.__target.classList.contains('is-open')")),
        )
        check(
            "aria-expanded follows the toggle",
            cdp.eval("window.__target.firstElementChild.getAttribute('aria-expanded')") == "true",
        )
        check(
            "toggle keeps the same DOM nodes",
            bool(
                cdp.eval(
                    "window.__firstRow.isConnected && document.querySelector('#tree') === window.__treeRef"
                    " && window.__target.isConnected"
                )
            ),
        )
        check(
            "open folder's children are visible",
            bool(
                cdp.eval(
                    "getComputedStyle(window.__target.querySelector('.tree-children')).display !== 'none'"
                )
            ),
        )
        check(
            "the open folder is remembered on this device",
            "folder-05" in (cdp.eval("localStorage.getItem('flownotes:expanded:admin')") or ""),
            str(cdp.eval("localStorage.getItem('flownotes:expanded:admin')"))[:80],
        )
        cdp.eval("window.__target.firstElementChild.click(); 'toggled'")
        time.sleep(0.2)
        check(
            "toggle closes it again",
            bool(cdp.eval("!window.__target.classList.contains('is-open')")),
        )
        check(
            "the closed folder is forgotten",
            "folder-05" not in (cdp.eval("localStorage.getItem('flownotes:expanded:admin')") or ""),
            str(cdp.eval("localStorage.getItem('flownotes:expanded:admin')"))[:80],
        )
        check(
            "closed folder's children are hidden",
            bool(
                cdp.eval(
                    "getComputedStyle(window.__target.querySelector('.tree-children')).display === 'none'"
                )
            ),
        )

        # --- what a folder open costs now --------------------------------------------
        measurement = cdp.eval(
            (HERE / "measure_lazy.js").read_text(encoding="utf-8"), await_promise=True
        )
        numbers = json.loads(measurement)
        print(
            f"     tree: {numbers['elementsBefore']} elements, "
            f"{numbers['noteRows']} note rows rendered; "
            f"first open {numbers['firstOpen']:.2f} ms, reopen {numbers['reopen']:.2f} ms"
        )
        check(
            "a first open builds rows and a reopen does not",
            numbers["firstOpen"] > numbers["reopen"],
            f"first {numbers['firstOpen']} ms vs reopen {numbers['reopen']} ms",
        )
        check(
            "the tree stays small while folders are closed",
            numbers["elementsBefore"] < 1000,
            f"{numbers['elementsBefore']} elements",
        )

        # --- search ------------------------------------------------------------------
        cdp.eval(
            "document.querySelector('#btn-search').click();"
            "document.querySelector('#search-input').value = 'note 12';"
            "document.querySelector('#search-input').dispatchEvent(new Event('input', {bubbles: true}));"
            "'searched'"
        )
        check(
            "search returns hits", wait_for("document.querySelectorAll('.search-hit').length > 0")
        )
        cdp.eval(
            "document.querySelector('#search-input').dispatchEvent("
            "new KeyboardEvent('keydown', {key: 'Escape', bubbles: true})); 'closed'"
        )
        time.sleep(0.2)
        check("search closes", bool(cdp.eval("document.querySelector('#search-dialog').hidden")))

        # --- autosave ----------------------------------------------------------------
        active = cdp.eval("document.querySelector('.tree-row.is-active').dataset.path")
        before = cdp.eval("document.querySelector('.tiptap').innerText.length")
        cdp.eval("""
            const editor = document.querySelector('.tiptap');
            editor.focus();
            const selection = window.getSelection();
            selection.selectAllChildren(editor);
            selection.collapseToEnd();
            document.execCommand('insertText', false, ' typed-by-cdp');
            'typed'
            """)
        time.sleep(1.8)
        check(
            "save status reports saved",
            cdp.eval("document.querySelector('#save-status').dataset.state") == "saved",
            str(cdp.eval("document.querySelector('#save-status').dataset.state")),
        )
        status, body = api.request("GET", "/api/note?path=" + urllib.parse.quote(active or ""))
        check(
            "the typed text reached the file",
            b"typed-by-cdp" in body,
            body[:80].decode(errors="replace"),
        )
        check(
            "the editor kept the text",
            cdp.eval("document.querySelector('.tiptap').innerText.length") > before,
        )

        # --- the slash menu follows the keyboard -------------------------------------
        # The list holds more commands than fit in the box, so the arrows have to scroll the
        # menu itself; otherwise the selection walks out of sight.
        cdp.eval(
            "(() => { const ed = document.querySelector('.tiptap'); ed.focus();"
            " const s = window.getSelection(); s.selectAllChildren(ed); s.collapseToEnd();"
            " return 1; })()"
        )
        for kind in ("keyDown", "keyUp"):
            cdp.send(
                "Input.dispatchKeyEvent",
                {
                    "type": kind,
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                },
            )
        cdp.send("Input.insertText", {"text": "/"})
        wait_for(
            "!!document.querySelector('.slash-menu')"
            " && !document.querySelector('.slash-menu').hidden"
        )
        probe = (
            "(() => { const menu = document.querySelector('.slash-menu');"
            " const active = menu && menu.querySelector('.slash-menu__item.is-active');"
            " if (!active) return null;"
            " const box = menu.getBoundingClientRect(), item = active.getBoundingClientRect();"
            " return { index: Number(active.dataset.index),"
            " total: menu.querySelectorAll('.slash-menu__item').length,"
            " inside: item.top >= box.top - 1 && item.bottom <= box.bottom + 1,"
            " page: window.scrollY }; })()"
        )
        state = cdp.eval(probe)
        check("the slash menu opens", bool(state), str(state))
        baseline = state["page"] if state else None
        missed = []
        for _ in range((state or {}).get("total", 19) - 1):
            for kind in ("keyDown", "keyUp"):
                cdp.send(
                    "Input.dispatchKeyEvent",
                    {
                        "type": kind,
                        "key": "ArrowDown",
                        "code": "ArrowDown",
                        "windowsVirtualKeyCode": 40,
                        "nativeVirtualKeyCode": 40,
                    },
                )
            state = cdp.eval(probe)
            if not state or not state["inside"]:
                missed.append(state)
        check("the arrow keys keep the selected command in view", not missed, str(missed[:2]))
        check(
            "the menu scrolls instead of the page",
            bool(state) and state["page"] == baseline,
            f"window.scrollY {baseline} -> {state['page'] if state else '?'}",
        )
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

        # --- transfer sizes ----------------------------------------------------------
        resources = json.loads(cdp.eval("""
            JSON.stringify(performance.getEntriesByType('resource')
              .filter((entry) => entry.name.includes('/static/'))
              .map((entry) => ({
                name: entry.name.split('/static/')[1],
                encoded: entry.encodedBodySize,
                decoded: entry.decodedBodySize,
              })))
            """))
        print("     resource sizes:", resources)
        big = [entry for entry in resources if entry["decoded"] > 5000]
        check("a large asset was measured", bool(big), str(resources))
        for entry in big:
            check(
                f"{entry['name']} arrived compressed",
                entry["encoded"] < entry["decoded"] * 0.6,
                f"{entry['encoded']} / {entry['decoded']} bytes",
            )

        # --- console ----------------------------------------------------------------
        errors = cdp.eval("JSON.stringify(window.__consoleErrors || [])")
        check("no uncaught exceptions on the page", errors in (None, "[]"), str(errors))
    finally:
        if cdp is not None:
            try:
                cdp.ws.close()
            except Exception:  # noqa: BLE001
                pass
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
    print("all UI checks passed")


if __name__ == "__main__":
    main()
