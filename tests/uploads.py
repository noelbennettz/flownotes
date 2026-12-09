"""Upload quota and orphan cleanup: the per-account cap and `gc-uploads`."""

import http.client
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("FLOWNOTES_REPO") or HERE.parent)
DATA = HERE / "data-uploads"
PORT = 8137
HOST = "127.0.0.1"
PNG = b"\x89PNG\r\n\x1a\n"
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
            conn.request("GET", "/login")
            conn.getresponse().read()
            conn.close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


class Client:
    def __init__(self):
        self.cookie = ""

    def call(self, method, path, body=None, raw=None, content_type=None):
        conn = http.client.HTTPConnection(HOST, PORT, timeout=30)
        headers = {}
        payload = None
        if raw is not None:
            payload = raw
            headers["Content-Type"] = content_type
        elif body is not None:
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
        try:
            parsed = json.loads(data) if data else None
        except ValueError:
            parsed = data
        return response.status, parsed

    def upload(self, data, filename="shot.png"):
        boundary = "----flownotes-test"
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        return self.call(
            "POST",
            "/api/upload",
            raw=head + data + tail,
            content_type=f"multipart/form-data; boundary={boundary}",
        )


def main():
    if DATA.exists():
        shutil.rmtree(DATA)
    notes = DATA / "notes" / "admin"
    notes.mkdir(parents=True)
    (notes / "note.md").write_text("start\n", encoding="utf-8")

    env = dict(
        os.environ,
        FLOWNOTES_DATA=str(DATA),
        PYTHONPATH=str(REPO),
        FLOWNOTES_UPLOAD_QUOTA_MB="1",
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
        client = Client()
        client.call("POST", "/api/setup", {"username": "admin", "password": "verify-password"})
        client.call("POST", "/api/resync", {})

        status, first = client.upload(PNG + b"0" * (600 * 1024))
        check("an upload under the quota is accepted", status == 200, first)
        status, body = client.upload(PNG + b"0" * (600 * 1024))
        check("a second upload over the quota is refused", status == 413, body)
        check(
            "the refusal names the quota", "quota" in (body or {}).get("detail", "").lower(), body
        )
        uploaded = [p.name for p in (DATA / "uploads" / "admin").iterdir()]
        check("the refused upload left no file", len(uploaded) == 1, uploaded)

        # One note points at the kept image; the other file becomes garbage.
        client.call(
            "POST",
            "/api/note",
            {"path": "with-image.md", "content": f"![shot](/uploads/admin/{first['filename']})\n"},
        )
        status, second = client.upload(PNG + b"1" * 1024)
        check("a small upload still fits", status == 200, second)

        # A per-user limit overrides the environment default.
        status, listing = client.call("GET", "/api/admin/users")
        row = listing["users"][0]
        check("the listing reports usage", row["usage_bytes"] > 0, row)
        check(
            "the listing reports the environment default", listing["default_quota_mb"] == 1, listing
        )
        status, body = client.call("PATCH", "/api/admin/users/admin", {"quota_mb": 0})
        check("0 lifts the limit", status == 200 and body["user"]["quota_mb"] == 0, body)
        status, big = client.upload(PNG + b"2" * (2 * 1024 * 1024))
        check("an unlimited account passes the environment default", status == 200, big)
        status, body = client.call("PATCH", "/api/admin/users/admin", {"quota_mb": 1})
        check("a per-user limit is stored", status == 200 and body["user"]["quota_mb"] == 1, body)
        status, refused = client.upload(PNG + b"3" * (600 * 1024))
        check("the per-user limit is enforced", status == 413, refused)
        status, body = client.call("PATCH", "/api/admin/users/admin", {"quota_mb": 10241})
        check("an absurd limit is refused", status == 400, body)
        client.call("PATCH", "/api/admin/users/admin", {"quota_mb": 0})
    finally:
        server.terminate()
        server.wait(timeout=10)

    # In-process: the CLI's gc logic, without a second server.
    os.environ["FLOWNOTES_DATA"] = str(DATA)
    sys.path.insert(0, str(REPO))
    from app import file_ops  # noqa: E402 - imported after the server run on purpose

    dry = file_ops.gc_uploads("admin", dry_run=True)
    expected = {second["filename"], big["filename"]}
    check("gc lists every unreferenced upload", set(dry["removed"]) == expected, dry)
    check("gc keeps the referenced one", first["filename"] not in dry["removed"], dry)
    check("gc with dry_run deletes nothing", len(list((DATA / "uploads" / "admin").iterdir())) == 3)
    applied = file_ops.gc_uploads("admin", dry_run=False)
    check("gc --apply removes exactly those files", set(applied["removed"]) == expected, applied)
    remaining = [p.name for p in (DATA / "uploads" / "admin").iterdir()]
    check("the referenced image survives", remaining == [first["filename"]], remaining)
    check(
        "uploads_bytes counts what is left",
        file_ops.uploads_bytes("admin")
        == (DATA / "uploads" / "admin" / first["filename"]).stat().st_size,
    )

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all upload checks passed")


if __name__ == "__main__":
    main()
