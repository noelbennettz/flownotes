"""Search pagination: the API returns has_more and the dialog appends the next page."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_check import CDP, HERE, HOST, REPO, Http, wait_port, require_chrome  # noqa: E402

DATA = HERE / "data-search"
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome-search"
PORT = 8132
DEBUG_PORT = 9353
NOTE_COUNT = 30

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
        except Exception:  # noqa: BLE001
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
    for index in range(NOTE_COUNT):
        (notes / f"note-{index:02d}.md").write_text(
            f"# Note {index}\n\ncommon body text\n", encoding="utf-8"
        )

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

        def search(offset=0, q="common"):
            status, payload = api.request("GET", f"/api/search?q={q}&offset={offset}")
            return json.loads(payload)

        first = search()
        check(
            "the first page returns 20 results", len(first["results"]) == 20, len(first["results"])
        )
        check("the first page says there is more", first["has_more"] is True, first["has_more"])
        second = search(20)
        check(
            "the second page returns the rest", len(second["results"]) == 10, len(second["results"])
        )
        check(
            "the second page says there is no more", second["has_more"] is False, second["has_more"]
        )
        paths = {row["path"] for row in first["results"]} | {
            row["path"] for row in second["results"]
        }
        check(
            "the two pages do not overlap and cover every note",
            len(paths) == NOTE_COUNT,
            len(paths),
        )
        beyond = search(1000)
        check("an offset past the end is empty", beyond["results"] == [], beyond)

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
        cdp.eval("document.getElementById('btn-search').click()")
        cdp.eval(
            "(() => { const input = document.getElementById('search-input');"
            " input.value = 'common';"
            " input.dispatchEvent(new Event('input', { bubbles: true })); return 1; })()"
        )
        assert wait_until(
            lambda: cdp.eval("document.querySelectorAll('.search-hit').length") == 20, 10
        )
        check("the dialog shows the first page", True)
        check(
            "a Load more button is offered",
            cdp.eval("!!document.getElementById('search-more')") is True,
        )
        cdp.eval("document.getElementById('search-more').click()")
        check(
            "Load more appends the second page",
            wait_until(
                lambda: cdp.eval("document.querySelectorAll('.search-hit').length") == 30, 10
            ),
        )
        check(
            "the button disappears when nothing is left",
            cdp.eval("!!document.getElementById('search-more')") is False,
        )
        cdp.eval(
            "(() => { const input = document.getElementById('search-input');"
            " input.value = 'Note 7';"
            " input.dispatchEvent(new Event('input', { bubbles: true })); return 1; })()"
        )
        check(
            "a new query resets the list",
            wait_until(
                lambda: cdp.eval("document.querySelectorAll('.search-hit').length") == 1, 10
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
    print("all search checks passed")


if __name__ == "__main__":
    main()
