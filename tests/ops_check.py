"""Ops checks: /healthz, the read-only data dir, the single-process lock and the log lines."""

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("FLOWNOTES_REPO") or Path(__file__).resolve().parent.parent)
DATA = HERE / "data-ops"
HOST = "127.0.0.1"
PORT = 8135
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
            conn.request("GET", "/login")
            conn.getresponse().read()
            conn.close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def call(port, method, path, body=None, cookie=""):
    conn = http.client.HTTPConnection(HOST, port, timeout=10)
    headers = {}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, body=payload, headers=headers)
    response = conn.getresponse()
    data = response.read()
    new_cookie = ""
    for name, value in response.getheaders():
        if name.lower() == "set-cookie" and "flownotes_session=" in value:
            new_cookie = value.split(";")[0]
    conn.close()
    return response.status, data, new_cookie


def start(port, log_path):
    log = open(log_path, "wb")
    env = dict(os.environ, FLOWNOTES_DATA=str(DATA), PYTHONPATH=str(REPO))
    return (
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                HOST,
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(REPO),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=log,
        ),
        log,
    )


def main():
    if DATA.exists():
        shutil.rmtree(DATA)
    first_log = Path(tempfile.mkstemp(suffix=".log")[1])
    second_log = Path(tempfile.mkstemp(suffix=".log")[1])
    server, handle = start(PORT, first_log)
    second = None
    try:
        assert wait_port(PORT), "server did not start"
        status, body, _ = call(PORT, "GET", "/healthz")
        check("healthz answers 200 when the instance is healthy", status == 200, body)
        check("healthz says ok", json.loads(body) == {"ok": True}, body)

        notes = DATA / "notes"
        mode = notes.stat().st_mode
        notes.chmod(0o500)
        try:
            status, body, _ = call(PORT, "GET", "/healthz")
            check("healthz answers 503 when notes cannot be written", status == 503, body)
        finally:
            notes.chmod(mode)

        # A second process on the same data directory must refuse to start.
        second, second_handle = start(PORT + 1, second_log)
        for _ in range(50):
            if second.poll() is not None:
                break
            time.sleep(0.1)
        check("a second process exits instead of running", second.poll() is not None, second.poll())
        text = second_log.read_text(errors="replace")
        check("the error names the single-process rule", "one process" in text, text[-300:])

        # Log lines: failed sign-in, successful sign-in, deletion.
        call(PORT, "POST", "/api/setup", {"username": "admin", "password": "verify-password"})
        call(PORT, "POST", "/api/login", {"username": "admin", "password": "wrong-pass"})
        status, _body, cookie = call(
            PORT, "POST", "/api/login", {"username": "admin", "password": "verify-password"}
        )
        check("sign-in works", status == 200 and bool(cookie), status)
        call(PORT, "POST", "/api/note", {"path": "gone.md", "content": "bye\n"}, cookie=cookie)
        call(PORT, "DELETE", "/api/note?path=gone.md", cookie=cookie)
        time.sleep(0.5)
        log_text = first_log.read_text(errors="replace")
        check("a failed sign-in is logged", "sign-in failed" in log_text)
        check("a successful sign-in is logged", "signed in admin" in log_text)
        check(
            "a deletion is logged with its path",
            "moved to trash" in log_text and "gone.md" in log_text,
        )
        check(
            "no password ever reaches the log",
            "wrong-pass" not in log_text and "verify-password" not in log_text,
        )
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        if second is not None and second.poll() is None:
            second.terminate()
        handle.close()
        if second_handle is not None:
            second_handle.close()
        for path in (first_log, second_log):
            path.unlink(missing_ok=True)

    # 2. A schema bump stamps the file and snapshots the accounts first.
    import sqlite3

    db = DATA / "index.db"
    with sqlite3.connect(db) as conn:
        check(
            "the schema version is stamped on start",
            conn.execute("PRAGMA user_version").fetchone()[0] == 3,
        )
        # Recreate the pre-quota layout so the restart has to run the ALTER branch.
        conn.execute("ALTER TABLE users DROP COLUMN quota_mb")
        conn.execute("PRAGMA user_version = 1")
        before = [row[1] for row in conn.execute("PRAGMA table_info(users)")]
        check("the simulated old table has no quota column", "quota_mb" not in before, before)
    upgrade_log = Path(tempfile.mkstemp(suffix=".log")[1])
    upgraded, upgraded_handle = start(PORT + 2, upgrade_log)
    try:
        assert wait_port(PORT + 2), "the upgraded server did not start"
        with sqlite3.connect(db) as conn:
            check(
                "the upgrade stamps the current version",
                conn.execute("PRAGMA user_version").fetchone()[0] == 3,
            )
            columns = [row[1] for row in conn.execute("PRAGMA table_info(users)")]
            check("the upgrade adds the quota column", "quota_mb" in columns, columns)
        backup = DATA / "accounts-backup.json"
        check("the upgrade writes an accounts backup", backup.is_file())
        check("the backup is 0600", oct(backup.stat().st_mode & 0o777) == "0o600")
        payload = json.loads(backup.read_text())
        check(
            "the backup holds the administrator",
            [row["username"] for row in payload["accounts"]] == ["admin"],
            payload,
        )
        check(
            "the backup keeps the password hash",
            payload["accounts"][0]["password_hash"].startswith("scrypt$"),
            payload,
        )
    finally:
        upgraded.terminate()
        try:
            upgraded.wait(timeout=10)
        except subprocess.TimeoutExpired:
            upgraded.kill()
        upgraded_handle.close()
        upgrade_log.unlink(missing_ok=True)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all ops checks passed")


if __name__ == "__main__":
    main()
