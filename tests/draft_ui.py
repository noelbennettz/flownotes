"""Draft checks: a save that never lands leaves recoverable text; restore, discard, clear on save."""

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

DATA = HERE / "data-draft"
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome-draft"
PORT = 8136
DEBUG_PORT = 9354

BLOCK_SAVE = """
(() => {
  const real = window.fetch;
  window.fetch = (url, init) => {
    if (init && init.method === "PUT" && String(url).includes("/api/note")) {
      return new Promise(() => {});
    }
    return real(url, init);
  };
  window.__unblockSave = () => { window.fetch = real; };
})();
"""

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def wait_until(predicate, timeout=10.0, interval=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001 - the page reloads under the poll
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
    (notes / "a.md").write_text("server text\n", encoding="utf-8")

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
                "--window-size=1280,900",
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

        def open_note():
            cdp.send(
                "Page.navigate",
                {
                    "url": f"http://{HOST}:{PORT}/?note=" + urllib.parse.quote("a.md"),
                },
            )
            assert wait_until(lambda: cdp.eval("!!document.querySelector('.tiptap')"), 15)
            time.sleep(0.6)

        def server_text():
            _status, payload = api.request("GET", "/api/note?path=a.md")
            return json.loads(payload)["content"]

        def draft_keys():
            return cdp.eval(
                "JSON.stringify(Object.keys(localStorage).filter((k) => k.includes(':draft:')))"
            )

        def focus_end():
            cdp.eval(
                "(() => { const ed = document.querySelector('.tiptap'); ed.focus();"
                " const s = window.getSelection(); s.selectAllChildren(ed); s.collapseToEnd();"
                " return 1; })()"
            )

        # 1. A save that never completes leaves a draft; reloading offers it back.
        script_id = cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": BLOCK_SAVE})[
            "identifier"
        ]
        open_note()
        focus_end()
        cdp.send("Input.insertText", {"text": " typed but not saved"})
        time.sleep(0.8)
        check("the failed save left a draft", draft_keys() != "[]", draft_keys())
        cdp.send("Page.reload", {})
        time.sleep(1.0)
        check(
            "the draft prompt appears after a reload",
            wait_until(
                lambda: not cdp.eval("document.getElementById('confirm-dialog').hidden"), 10
            ),
        )
        check(
            "the prompt names the note",
            "a.md" in cdp.eval("document.getElementById('confirm-body').textContent"),
        )
        cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": script_id})
        cdp.eval("window.__unblockSave && window.__unblockSave()")
        cdp.eval("document.getElementById('confirm-ok').click()")
        check(
            "restored text reaches the editor",
            wait_until(
                lambda: "typed but not saved"
                in cdp.eval("document.querySelector('.tiptap').innerText"),
                10,
            ),
        )
        check(
            "the restored text is saved",
            wait_until(lambda: "typed but not saved" in server_text(), 10),
            server_text(),
        )
        check("the draft is cleared after the save", wait_until(lambda: draft_keys() == "[]", 10))

        # 2. Discarding keeps the server text and drops the draft.
        cdp.eval(
            "localStorage.setItem('flownotes:draft:a.md:admin',"
            " JSON.stringify({ content: 'discard me\\n', at: Date.now() }))"
        )
        cdp.send("Page.reload", {})
        time.sleep(1.0)
        assert wait_until(
            lambda: not cdp.eval("document.getElementById('confirm-dialog').hidden"), 10
        )
        cdp.eval("document.getElementById('confirm-cancel').click()")
        time.sleep(0.5)
        editor_text = cdp.eval("document.querySelector('.tiptap').innerText")
        check(
            "discarding keeps the server text",
            "typed but not saved" in editor_text and "discard me" not in editor_text,
            editor_text,
        )
        check("the discarded draft is gone", draft_keys() == "[]", draft_keys())

        # 3. A normal autosave leaves no draft behind.
        focus_end()
        cdp.send("Input.insertText", {"text": " saved"})
        check(
            "the autosave stores the text",
            wait_until(lambda: "saved" in server_text(), 10),
            server_text(),
        )
        check("no draft survives a successful save", draft_keys() == "[]", draft_keys())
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
    print("all draft checks passed")


if __name__ == "__main__":
    main()
