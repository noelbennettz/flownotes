"""Headless-Chrome checks for foreground sync, merge application and conflict handling.

One browser acts as device A; HTTP calls on the same account act as device B. The page is
never focused or reloaded by the test while waiting: the visible-tab poll has to bring in the
other device's note and tree changes on its own.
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
from ui_check import CDP, HERE, HOST, REPO, Http, require_chrome, wait_port  # noqa: E402

DATA = HERE / "data-sync"
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome-sync"
PORT = 8139
DEBUG_PORT = 9356

HOLD_SAVES = """
(() => {
  const real = window.fetch;
  window.__heldSaves = [];
  window.fetch = (url, init) => {
    if (init && init.method === "PUT" && String(url).includes("/api/note")) {
      return new Promise((resolve, reject) => {
        window.__heldSaves.push(() => real(url, init).then(resolve, reject));
      });
    }
    return real(url, init);
  };
  window.__releaseSaves = () => {
    const held = window.__heldSaves.splice(0);
    for (const send of held) send();
  };
  return "patched";
})();
"""

CARET_CONTEXT = """
(() => {
  const editor = document.querySelector('.tiptap');
  const selection = window.getSelection();
  if (!editor || !selection.rangeCount) return null;
  const range = selection.getRangeAt(0);
  const beforeRange = document.createRange();
  beforeRange.selectNodeContents(editor);
  beforeRange.setEnd(range.startContainer, range.startOffset);
  const afterRange = document.createRange();
  afterRange.setStart(range.endContainer, range.endOffset);
  afterRange.setEnd(editor, editor.childNodes.length);
  return {
    before: beforeRange.toString().trimEnd(),
    after: afterRange.toString().trim(),
    focused: document.activeElement === editor,
  };
})()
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
        except Exception:  # noqa: BLE001 - the page may be mid-render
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
    (notes / "poll.md").write_text("# Poll\n\nOriginal text.\n", encoding="utf-8")
    (notes / "caret.md").write_text("# Caret\n\nAlpha beta gamma.\n", encoding="utf-8")
    (notes / "shared.md").write_text("# Shared\n\nHello world.\n", encoding="utf-8")
    (notes / "merge.md").write_text("# Merge\n\nFirst line.\n\nSecond line.\n", encoding="utf-8")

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

        def open_note(name, expected):
            cdp.send(
                "Page.navigate",
                {"url": f"http://{HOST}:{PORT}/?note=" + urllib.parse.quote(name)},
            )
            assert wait_until(
                lambda: expected in cdp.eval("document.querySelector('.tiptap')?.innerText || ''"),
                15,
            )
            time.sleep(0.4)
            cdp.eval(
                "window.__consoleErrors = [];"
                "window.addEventListener('error', (event) => window.__consoleErrors.push(String(event.message)));"
                "window.addEventListener('unhandledrejection',"
                " (event) => window.__consoleErrors.push(String(event.reason)));"
                "'hooked'"
            )

        def editor_text():
            return cdp.eval("document.querySelector('.tiptap')?.innerText || ''")

        def server_note(path):
            _status, payload = api.request("GET", "/api/note?path=" + urllib.parse.quote(path))
            return json.loads(payload)

        def api_save(path, content):
            current = server_note(path)
            status, body = api.request(
                "PUT",
                "/api/note",
                {
                    "path": path,
                    "content": content,
                    "base_version": current["version"],
                    "base_content": current["content"],
                },
            )
            return status, json.loads(body)

        def focus_end():
            cdp.eval(
                "(() => { const ed = document.querySelector('.tiptap'); ed.focus();"
                " const s = window.getSelection(); s.selectAllChildren(ed); s.collapseToEnd();"
                " return 1; })()"
            )

        # 1. Another device edits the open note: the visible tab picks it up without focus.
        open_note("poll.md", "Original text.")
        status, saved = api_save("poll.md", "# Poll\n\nUpdated by other.\n")
        check("device B save succeeds", status == 200 and saved.get("ok"), str(saved))
        check(
            "the open note refreshes from polling alone",
            wait_until(lambda: "Updated by other." in editor_text(), 8),
            editor_text(),
        )
        check(
            "a remote reload leaves the status saved",
            cdp.eval("document.getElementById('save-status').dataset.state") == "saved",
            cdp.eval("document.getElementById('save-status').dataset.state"),
        )

        # 2. The tree follows a note created on the other device.
        status, _payload = api.request(
            "POST", "/api/note", {"path": "from-other.md", "content": "# From other\n"}
        )
        check("device B creates a note", status == 200, str(status))
        check(
            "the sidebar tree refreshes from polling alone",
            wait_until(
                lambda: "from-other" in cdp.eval("document.getElementById('tree').innerText || ''"),
                8,
            ),
            cdp.eval(
                "JSON.stringify([...document.querySelectorAll('.tree-row')].map((row) => row.dataset.path))"
            ),
        )

        # 3. A remote edit inserted before the caret must keep the caret on its words.
        open_note("caret.md", "Alpha beta gamma.")
        focus_end()
        time.sleep(0.15)
        before_context = cdp.eval(CARET_CONTEXT)
        check(
            "caret starts at the end of the note",
            before_context
            and before_context["before"].endswith("gamma.")
            and not before_context["after"],
            str(before_context),
        )
        status, saved = api_save("caret.md", "# Caret\n\nRemote line.\n\nAlpha beta gamma.\n")
        check("prepending a remote paragraph succeeds", status == 200, str(saved))
        check(
            "the prefixed remote text appears",
            wait_until(lambda: "Remote line." in editor_text(), 8),
            editor_text(),
        )
        after_context = cdp.eval(CARET_CONTEXT)
        check(
            "the caret stays at the end after a remote insertion before it",
            after_context
            and after_context["before"].endswith("gamma.")
            and not after_context["after"],
            str(after_context),
        )
        cdp.send("Input.insertText", {"text": "!"})
        check(
            "typing after the remote update lands at the restored caret",
            wait_until(lambda: server_note("caret.md")["content"].endswith("gamma.!\n"), 8),
            repr(server_note("caret.md")["content"]),
        )

        # 4. Dirty local edits survive a remote edit through the server-side merge.
        open_note("merge.md", "Second line.")
        cdp.eval(HOLD_SAVES)
        focus_end()
        cdp.send("Input.insertText", {"text": " A"})
        check(
            "local typing is held in the in-flight save",
            wait_until(lambda: cdp.eval("window.__heldSaves.length >= 1"), 5),
            str(cdp.eval("window.__heldSaves.length")),
        )
        status, saved = api_save("merge.md", "# Merge\n\nFirst line B.\n\nSecond line.\n")
        check("device B edits another line", status == 200, str(saved))
        cdp.eval("window.__releaseSaves()")
        check(
            "both devices' edits reach the server",
            wait_until(
                lambda: "First line B." in server_note("merge.md")["content"]
                and "Second line. A" in server_note("merge.md")["content"],
                8,
            ),
            repr(server_note("merge.md")["content"]),
        )
        check(
            "the editor shows the merged text",
            wait_until(
                lambda: "First line B." in editor_text() and "Second line. A" in editor_text(), 8
            ),
            editor_text(),
        )
        check(
            "the merge stays in the original note",
            "merge.md" in urllib.parse.unquote(cdp.eval("location.search")),
            cdp.eval("location.search"),
        )
        check(
            "no conflict copy was made for the clean merge",
            not list(notes.glob("merge (conflict*.md")),
            str(list(notes.glob("merge*"))),
        )

        # 5. A true same-character conflict keeps this window on the original and offers the copy.
        open_note("shared.md", "Hello world.")
        cdp.eval(HOLD_SAVES)
        focus_end()
        cdp.send("Input.insertText", {"text": " mine"})
        check(
            "the conflicting local save is waiting",
            wait_until(lambda: cdp.eval("window.__heldSaves.length >= 1"), 5),
        )
        status, saved = api_save("shared.md", "# Shared\n\nHello world. theirs\n")
        check("device B writes the overlapping text", status == 200, str(saved))
        cdp.eval("window.__releaseSaves()")
        check(
            "the conflict snackbar appears",
            wait_until(
                lambda: "conflict"
                in (cdp.eval("document.getElementById('snackbar')?.textContent || ''"))
                and not cdp.eval("document.getElementById('snackbar').hidden"),
                8,
            ),
            cdp.eval("document.getElementById('snackbar')?.textContent || ''"),
        )
        check(
            "the window stays on the original note",
            "shared.md" in urllib.parse.unquote(cdp.eval("location.search")),
            cdp.eval("location.search"),
        )
        check(
            "the editor shows the server's version of the original",
            "theirs" in editor_text() and "mine" not in editor_text(),
            editor_text(),
        )
        check(
            "the server's original keeps the other device's text",
            "theirs" in server_note("shared.md")["content"],
            repr(server_note("shared.md")["content"]),
        )
        copies = list(notes.glob("shared (conflict*.md"))
        check(
            "this device's text is kept as a conflict copy",
            bool(copies) and "mine" in copies[0].read_text(encoding="utf-8"),
            str(copies),
        )
        action_label = cdp.eval(
            "document.querySelector('#snackbar .snackbar__action')?.textContent || ''"
        )
        check(
            "the snackbar offers opening this device's copy",
            action_label == "Open yours",
            action_label,
        )
        check(
            "the copy appears in the sidebar",
            wait_until(
                lambda: "conflict" in (cdp.eval("document.getElementById('tree').innerText || ''")),
                8,
            ),
            cdp.eval("document.getElementById('tree').innerText || ''")[:120],
        )
        cdp.eval("document.querySelector('#snackbar .snackbar__action')?.click()")
        check(
            "the action opens the copy holding this device's text",
            wait_until(
                lambda: "mine" in editor_text()
                and "conflict" in urllib.parse.unquote(cdp.eval("location.search")),
                8,
            ),
            cdp.eval("location.search") + " / " + editor_text(),
        )

        errors = cdp.eval("JSON.stringify(window.__consoleErrors || [])")
        check("no console errors", errors in ("[]", None), errors or "")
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
    print("all sync checks passed")


if __name__ == "__main__":
    main()
