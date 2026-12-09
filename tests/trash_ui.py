"""UI acceptance for the trash: sidebar entry, undo snackbar, dialog actions, admin retention."""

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

DATA = HERE / "data-trashui"
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome-trash"
PORT = 8131
DEBUG_PORT = 9352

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
    for name in ("a.md", "b.md", "c.md"):
        (notes / name).write_text(f"{name} body\n", encoding="utf-8")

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
        cdp.send("Page.navigate", {"url": f"http://{HOST}:{PORT}/"})
        assert wait_until(lambda: cdp.eval("!!document.querySelector('.tree-row')"), 15)
        time.sleep(0.8)

        def click(selector):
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

        def api_note(name):
            status, payload = api.request("GET", "/api/note?path=" + urllib.parse.quote(name))
            return json.loads(payload) if status == 200 else None

        # 1. The sidebar entry opens the dialog, even with nothing in it.
        click("#btn-trash")
        check(
            "the sidebar button opens the trash",
            wait_until(lambda: not cdp.eval("document.getElementById('trash-dialog').hidden"), 5),
        )
        check(
            "an empty trash says so",
            wait_until(
                lambda: "Nothing has been deleted."
                in cdp.eval("document.getElementById('trash-list').innerText"),
                5,
            ),
        )
        check(
            "Empty trash is disabled with nothing in it",
            cdp.eval("document.getElementById('trash-empty').disabled") is True,
        )
        check(
            "the empty-trash button is translated, not a raw key",
            "trash." not in cdp.eval("document.getElementById('trash-empty').innerText"),
            cdp.eval("document.getElementById('trash-empty').innerText"),
        )
        click("#trash-close")
        check(
            "the dialog closes",
            wait_until(lambda: cdp.eval("document.getElementById('trash-dialog').hidden"), 5),
        )

        # 2. Delete a note in the UI and take it back with the snackbar action.
        click('.tree-row[data-path="a.md"] .tree-action[data-action="delete"]')
        assert wait_until(
            lambda: not cdp.eval("document.getElementById('confirm-dialog').hidden"), 5
        )
        click("#confirm-ok")
        check(
            "the note disappears from the tree",
            wait_until(
                lambda: not cdp.eval("!!document.querySelector('.tree-row[data-path=\"a.md\"]')"), 8
            ),
        )
        check(
            "the snackbar offers Undo",
            wait_until(
                lambda: "Undo" in cdp.eval("document.getElementById('snackbar').innerText"), 5
            ),
        )
        click(".snackbar__action")
        check(
            "Undo brings the note back into the tree",
            wait_until(
                lambda: cdp.eval("!!document.querySelector('.tree-row[data-path=\"a.md\"]')"), 8
            ),
        )
        check("Undo puts the file back", api_note("a.md") is not None)

        # 3. Restore from the dialog after an API delete.
        api.request("DELETE", "/api/note?path=b.md")
        click("#btn-trash")
        assert wait_until(
            lambda: cdp.eval("document.getElementById('trash-list').innerText.includes('b.md')"), 8
        )
        check("the dialog lists the deleted note", True)
        check(
            "the hint mentions the retention",
            "7" in cdp.eval("document.getElementById('trash-hint').innerText"),
        )
        click("#trash-list .user-row:first-child .m3-btn--text")
        check(
            "Restore removes the row",
            wait_until(
                lambda: "b.md" not in cdp.eval("document.getElementById('trash-list').innerText"), 8
            ),
        )
        check("Restore brings the file back", api_note("b.md") is not None)
        check(
            "Restore puts the row back in the tree",
            wait_until(
                lambda: cdp.eval("!!document.querySelector('.tree-row[data-path=\"b.md\"]')"), 8
            ),
        )

        # 4. Permanent delete from the dialog.
        api.request("DELETE", "/api/note?path=c.md")
        click("#trash-close")
        click("#btn-trash")
        assert wait_until(
            lambda: cdp.eval("document.getElementById('trash-list').innerText.includes('c.md')"), 8
        )
        click("#trash-list .user-row:first-child .user-row__actions .m3-btn--text:last-child")
        assert wait_until(
            lambda: not cdp.eval("document.getElementById('confirm-dialog').hidden"), 5
        )
        click("#confirm-ok")
        check(
            "permanent delete empties the row",
            wait_until(
                lambda: "c.md" not in cdp.eval("document.getElementById('trash-list').innerText"), 8
            ),
        )
        status, _payload = api.request("GET", "/api/trash")
        check("the trash is empty on the server", json.loads(_payload)["entries"] == [])
        check("the note is not on disk", not (notes / "c.md").exists())
        check("the trash folder is gone", not (notes / ".trash" / "c.md").exists())

        # 5. The admin retention card saves a value and the server keeps it.
        click("#trash-close")
        click("#btn-settings")
        assert wait_until(
            lambda: not cdp.eval("document.getElementById('storage-card').hidden"), 10
        )
        check("the storage card is visible to the administrator", True)
        check(
            "the card shows the current value",
            cdp.eval("document.getElementById('trash-retention').value") == "7",
        )
        check(
            "the save button is translated, not a raw key",
            cdp.eval("document.getElementById('btn-save-trash').innerText") == "Save",
            cdp.eval("document.getElementById('btn-save-trash').innerText"),
        )
        # The notched label is drawn 8px above the field border and used to sit on the hint.
        check(
            "the retention label does not overlap the hint above it",
            cdp.eval(
                "(() => {const card = document.getElementById('storage-card');"
                " const hint = card.querySelector('p.m3-body-medium').getBoundingClientRect();"
                " const label = card.querySelector('.m3-field__label').getBoundingClientRect();"
                " return label.top >= hint.bottom;})()"
            ),
        )
        cdp.eval("document.getElementById('trash-retention').value = '30'")
        # The card can be below the fold, so click the button itself rather than its coordinates.
        cdp.eval("document.getElementById('btn-save-trash').click()")
        time.sleep(1.0)
        status, payload = api.request("GET", "/api/admin/settings")
        check(
            "the retention is stored",
            json.loads(payload)["trash_retention_days"] == 30,
            payload.decode(),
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
    print("all trash UI checks passed")


if __name__ == "__main__":
    main()
