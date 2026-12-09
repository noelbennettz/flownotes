"""Admin sets a per-account storage limit: row action, dialog, server value, authorisation."""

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

DATA = HERE / "data-quota"
PROFILE = Path(tempfile.gettempdir()) / "flownotes-chrome-quota"
PORT = 8138
DEBUG_PORT = 9355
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
    (notes / "a.md").write_text("hello\n", encoding="utf-8")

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
        api.request(
            "POST",
            "/api/admin/users",
            {"username": "bob", "password": "verify-password", "is_admin": False},
        )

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
        cdp.send("Page.navigate", {"url": f"http://{HOST}:{PORT}/settings"})
        assert wait_until(lambda: cdp.eval("!!document.querySelector('.user-row')"), 15)
        time.sleep(0.6)

        def bob_row():
            return cdp.eval(
                "(() => { const rows = [...document.querySelectorAll('.user-row')];"
                " return rows.findIndex((r) => r.innerText.includes('bob')); })()"
            )

        def click_in_bob(selector):
            index = bob_row()
            return cdp.eval(
                "(() => { const rows = [...document.querySelectorAll('.user-row')];"
                f" const row = rows[{index}]; if (!row) return false;"
                f" const el = row.querySelector({json.dumps(selector)}); if (!el) return false;"
                " el.click(); return true; })()"
            )

        index = bob_row()
        check("the users list shows the second account", index >= 0, index)
        # Actions per row: 0 password, 1 storage, 2 admin, 3 disable, 4 delete.
        check(
            "each row offers a storage action",
            cdp.eval(
                f"[...document.querySelectorAll('.user-row')][{index}]"
                ".querySelectorAll('.user-row__actions .icon-btn').length"
            )
            == 5,
        )
        click_in_bob(".user-row__actions .icon-btn:nth-child(2)")
        check(
            "the storage dialog opens",
            wait_until(lambda: not cdp.eval("document.getElementById('input-dialog').hidden"), 5),
        )
        cdp.eval(
            "(() => { const input = document.getElementById('input-field');"
            " input.value = '5'; return 1; })()"
        )
        cdp.eval("document.getElementById('input-confirm').click()")
        time.sleep(1.0)
        _status, payload = api.request("GET", "/api/admin/users")
        bob = next(u for u in json.loads(payload)["users"] if u["username"] == "bob")
        check("the limit is stored", bob["quota_mb"] == 5, bob)
        check(
            "the row shows usage against the limit",
            wait_until(
                lambda: "5 MB"
                in cdp.eval(
                    "[...document.querySelectorAll('.user-row')][%d].innerText" % bob_row()
                ),
                8,
            ),
        )

        # The server refuses an over-large value even when the dialog is bypassed.
        status, body = api.request("PATCH", "/api/admin/users/bob", {"quota_mb": 20000})
        check("an over-large limit is a 400", status == 400, body)

        # A normal account cannot change it.
        bob_api = Http(PORT)
        bob_api.request("POST", "/api/login", {"username": "bob", "password": "verify-password"})
        status, body = bob_api.request("PATCH", "/api/admin/users/bob", {"quota_mb": 100})
        check("a normal account cannot set limits", status == 403, body)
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
    print("all quota checks passed")


if __name__ == "__main__":
    main()
