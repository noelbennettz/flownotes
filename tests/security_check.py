"""Security regressions: CSP, body limits, content types, proxies, isolation.

Runs its own uvicorn against tests/data-security with the loopback peer listed as a trusted
proxy, so X-Forwarded-For handling is exercised the way a reverse proxy deployment uses it.
"""

import http.client
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("FLOWNOTES_REPO") or HERE.parent)
DATA = HERE / "data-security"
PORT = 8140
HOST = "127.0.0.1"
failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def wait_port(timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection(HOST, PORT, timeout=1)
            conn.request("GET", "/api/setup/status")
            conn.getresponse().read()
            conn.close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


class Client:
    def __init__(self):
        self.cookie = ""

    def request(self, method, path, *, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection(HOST, PORT, timeout=30)
        head = dict(headers or {})
        payload = raw
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            head.setdefault("Content-Type", "application/json")
        if self.cookie:
            head["Cookie"] = self.cookie
        conn.request(method, path, body=payload, headers=head)
        response = conn.getresponse()
        data = response.read()
        response_headers = {k.lower(): v for k, v in response.getheaders()}
        conn.close()
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and "flownotes_session=" in value:
                self.cookie = value.split(";")[0]
        try:
            parsed = json.loads(data) if data else None
        except ValueError:
            parsed = data
        return response.status, parsed, response_headers


def script_src(csp: str) -> str:
    for directive in csp.split(";"):
        directive = directive.strip()
        if directive.startswith("script-src "):
            return directive
    return ""


def main():
    if DATA.exists():
        shutil.rmtree(DATA)
    (DATA / "notes" / "admin").mkdir(parents=True)
    (DATA / "notes" / "admin" / "seed.md").write_text("seed\n", encoding="utf-8")

    env = dict(
        os.environ,
        FLOWNOTES_DATA=str(DATA),
        PYTHONPATH=str(REPO),
        FLOWNOTES_TRUSTED_PROXIES="127.0.0.1",
    )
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
    try:
        assert wait_port(), "server did not start"
        anon = Client()

        # A cross-site simple request (text/plain) must not reach the JSON setup handler.
        status, _, _ = anon.request(
            "POST",
            "/api/setup",
            raw=b'{"username":"attacker","password":"attacker-pass"}',
            headers={"Content-Type": "text/plain"},
        )
        check("text/plain setup is refused", status == 415, status)
        status, state, _ = anon.request("GET", "/api/setup/status")
        check("setup is still uninitialized", status == 200 and state["needs_setup"], state)

        admin = Client()
        status, created, _ = admin.request(
            "POST", "/api/setup", body={"username": "admin", "password": "verify-password"}
        )
        check(
            "JSON setup succeeds", status == 200 and created["user"]["username"] == "admin", created
        )

        # Every rendered page carries the hashed script policy and no inline-script escape hatch.
        for path in ("/login", "/", "/settings"):
            client = anon if path == "/login" else admin
            status, _, headers = client.request("GET", path)
            csp = headers.get("content-security-policy", "")
            directive = script_src(csp)
            check(f"{path} has a CSP", status in (200, 303) and bool(csp), status)
            check(
                f"{path} script-src has no unsafe-inline",
                "'unsafe-inline'" not in directive,
                directive,
            )
            check(f"{path} script-src uses hashes", directive.count("'sha256-") >= 2, directive)

        # Ordinary JSON endpoints take 64 KiB, not arbitrarily large bodies.
        status, _, _ = anon.request(
            "POST",
            "/api/login",
            body={"username": "admin", "password": "wrong"},
            headers={"Content-Type": "text/plain"},
        )
        check("text/plain login is refused", status == 415, status)
        big = b"{" + b'"x":"' + b"a" * (70 * 1024) + b'"}'
        status, _, _ = anon.request(
            "POST", "/api/login", raw=big, headers={"Content-Type": "application/json"}
        )
        check("oversized JSON is refused", status == 413, status)

        # Uploads must be multipart with a declared length under the cap.
        status, _, _ = admin.request(
            "POST", "/api/upload", raw=b"abc", headers={"Content-Type": "application/json"}
        )
        check("non-multipart upload is refused", status == 415, status)
        conn = http.client.HTTPConnection(HOST, PORT, timeout=10)
        conn.putrequest("POST", "/api/upload")
        conn.putheader("Cookie", admin.cookie)
        conn.putheader("Content-Type", "multipart/form-data; boundary=x")
        conn.endheaders()
        response = conn.getresponse()
        response.read()
        missing_length_status = response.status
        conn.close()
        check(
            "upload without Content-Length is refused",
            missing_length_status == 411,
            missing_length_status,
        )
        conn = http.client.HTTPConnection(HOST, PORT, timeout=10)
        conn.putrequest("POST", "/api/upload")
        conn.putheader("Cookie", admin.cookie)
        conn.putheader("Content-Type", "multipart/form-data; boundary=x")
        conn.putheader("Content-Length", str(30 * 1024 * 1024))
        conn.endheaders()
        try:
            response = conn.getresponse()
            response.read()
            oversized_status = response.status
        except OSError as exc:
            oversized_status = repr(exc)
        conn.close()
        check(
            "oversized upload is refused before reading", oversized_status == 413, oversized_status
        )

        boundary = "----flownotes-security"
        fake = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="fake.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
            "<html><script>alert(1)</script></html>\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        status, _, _ = admin.request(
            "POST",
            "/api/upload",
            raw=fake,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        check("a PNG declaration with HTML bytes is refused", status == 415, status)
        uploaded_names = sorted(p.name for p in (DATA / "uploads" / "admin").glob("*"))
        check("the refused fake image left no file", uploaded_names == [], uploaded_names)

        # A trusted proxy's XFF is read right to left: varying the client-supplied left entry
        # must not reset the per-(client, account) counter.
        statuses = []
        for attempt in range(11):
            status, body, _ = anon.request(
                "POST",
                "/api/login",
                body={"username": "admin", "password": "not-the-password"},
                headers={"X-Forwarded-For": f"10.0.0.{attempt + 1}, 203.0.113.50"},
            )
            statuses.append(status)
        check("ten failures are answered 401", statuses[:10] == [401] * 10, statuses)
        check(
            "the eleventh fails with 429 despite spoofed leading entries",
            statuses[10] == 429,
            statuses,
        )

        # Legacy root uploads belong to the administrator, not to every signed-in account.
        legacy = DATA / "uploads" / "legacy.png"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_bytes(b"\x89PNG\r\n\x1a\nlegacy")
        status, _, _ = admin.request(
            "POST", "/api/admin/users", body={"username": "bob", "password": "bob-password"}
        )
        check("admin creates bob", status == 200, status)
        bob = Client()
        bob.request("POST", "/api/login", body={"username": "bob", "password": "bob-password"})
        status, _, _ = admin.request("GET", "/uploads/legacy.png")
        check("admin can read the legacy upload", status == 200, status)
        status, _, _ = bob.request("GET", "/uploads/legacy.png")
        check("a normal account cannot read the legacy upload", status == 403, status)

        # Folder names with LIKE wildcards must not touch sibling index rows.
        for path, body in (
            ("a_b/x.md", "first"),
            ("axb/y.md", "second"),
            ("u_v/w.md", "third"),
            ("uv/z.md", "fourth"),
        ):
            status, _, _ = admin.request("POST", "/api/note", body={"path": path, "content": body})
            check(f"note {path} created", status == 200, status)
        status, _, _ = admin.request("POST", "/api/resync", body={})
        check("resync succeeds", status == 200, status)
        status, _, _ = admin.request("DELETE", "/api/note?path=a_b")
        check("delete folder a_b succeeds", status == 200, status)
        status, _, _ = admin.request(
            "POST", "/api/rename", body={"old_path": "u_v", "new_path": "u_v2"}
        )
        check("rename folder u_v succeeds", status == 200, status)
    finally:
        server.terminate()
        server.wait(timeout=10)

    with sqlite3.connect(DATA / "index.db") as conn:
        paths = sorted(
            row[0] for row in conn.execute("SELECT path FROM notes_fts WHERE owner = 'admin'")
        )
        states = sorted(
            row[0] for row in conn.execute("SELECT path FROM notes_state WHERE owner = 'admin'")
        )
    expected = {"axb/y.md", "seed.md", "u_v2/w.md", "uv/z.md"}
    check("LIKE-escaped delete leaves the sibling folder indexed", "axb/y.md" in paths, paths)
    check("LIKE-escaped rename leaves the sibling folder indexed", "uv/z.md" in paths, paths)
    check("the renamed folder is indexed at its new path", "u_v2/w.md" in paths, paths)
    check("the wildcard folders are gone from the index", set(paths) == expected, paths)
    check("notes_state matches the surviving notes", set(states) == expected, states)
    shutil.rmtree(DATA, ignore_errors=True)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all security checks passed")


if __name__ == "__main__":
    main()
