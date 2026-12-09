"""Paste paths: markdown text with a table, an HTML table with merged cells, and highlighting."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_check import CDP, Http, PROFILE, HERE, HOST, REPO, wait_port, require_chrome  # noqa: E402

DATA = HERE / "data-paste"
PORT = 8122
DEBUG_PORT = 9345

MARKDOWN_TABLE = "| feature | state |\n| --- | --- |\n| tables | yes |\n"
HTML_TABLE = (
    "<table><tbody>"
    '<tr><th colspan="2">merged header</th></tr>'
    "<tr><td>a</td><td>b</td></tr>"
    "</tbody></table>"
)

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def main():
    if not require_chrome():
        return
    if DATA.exists():
        shutil.rmtree(DATA)
    notes = DATA / "notes" / "admin"
    notes.mkdir(parents=True)
    (notes / "empty.md").write_text("start\n", encoding="utf-8")
    (notes / "html.md").write_text("start\n", encoding="utf-8")
    (notes / "code.md").write_text("```js\nconst x = 1;\n```\n", encoding="utf-8")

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
        assert wait_port(PORT)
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

        def open_note(name):
            cdp.send(
                "Page.navigate", {"url": f"http://{HOST}:{PORT}/?note={urllib.parse.quote(name)}"}
            )
            for _ in range(80):
                try:
                    if cdp.eval("!!document.querySelector('.tiptap')"):
                        break
                except RuntimeError:
                    pass
                time.sleep(0.1)
            time.sleep(0.8)

        def paste(kind, text):
            cdp.eval(f"""
                (() => {{
                  const editor = document.querySelector('.tiptap');
                  editor.focus();
                  const selection = window.getSelection();
                  selection.selectAllChildren(editor);
                  selection.collapseToEnd();
                  const data = new DataTransfer();
                  data.setData({json.dumps(kind)}, {json.dumps(text)});
                  editor.dispatchEvent(new ClipboardEvent('paste', {{
                    clipboardData: data, bubbles: true, cancelable: true,
                  }}));
                  return 'pasted';
                }})()
                """)
            time.sleep(1.8)

        def read(name):
            status, payload = api.request("GET", "/api/note?path=" + urllib.parse.quote(name))
            return json.loads(payload)["content"]

        open_note("empty.md")
        paste("text/plain", MARKDOWN_TABLE)
        saved = read("empty.md")
        check("a pasted Markdown table becomes a table", "| feature | state |" in saved, saved)
        check("the pasted table keeps its cells", "| tables | yes |" in saved, saved)
        check(
            "the DOM has a real table", bool(cdp.eval("!!document.querySelector('.tiptap table')"))
        )

        open_note("html.md")
        paste("text/html", HTML_TABLE)
        saved = read("html.md")
        check(
            "a pasted HTML table becomes a table", "|" in saved and "merged header" in saved, saved
        )
        check("merged cells are flattened (no colspan)", "colspan" not in saved.lower(), saved)
        check("both body cells survive", "a" in saved and "b" in saved, saved)

        open_note("code.md")
        spans = cdp.eval(
            "document.querySelectorAll('.tiptap pre .hljs-keyword,"
            " .tiptap pre .hljs-number, .tiptap pre .hljs-string').length"
        )
        check("a code block is highlighted", spans > 0, str(spans))
        saved = read("code.md")
        check("highlighting does not change the file", saved == "```js\nconst x = 1;\n```\n", saved)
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
    print("all paste checks passed")


if __name__ == "__main__":
    main()
