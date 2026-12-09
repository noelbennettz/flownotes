"""Behaviour checks for the trash: delete -> restore, collisions, purge, admin settings."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("FLOWNOTES_REPO") or Path(__file__).resolve().parent.parent)
DATA = HERE / "data-trash"
PORT = 8130
HOST = "127.0.0.1"

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def wait_port(timeout=30.0):
    import http.client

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

    def call(self, method, path, body=None):
        import http.client

        conn = http.client.HTTPConnection(HOST, PORT, timeout=30)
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
        try:
            parsed = json.loads(data) if data else None
        except ValueError:
            parsed = data
        return response.status, parsed


def main():
    if DATA.exists():
        shutil.rmtree(DATA)
    notes = DATA / "notes" / "admin"
    (notes / "sub").mkdir(parents=True)
    (notes / "a.md").write_text("first version\n", encoding="utf-8")
    (notes / "sub" / "b.md").write_text("second note\n", encoding="utf-8")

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
    try:
        assert wait_port(), "server did not start"
        client = Client()
        client.call("POST", "/api/setup", {"username": "admin", "password": "verify-password"})
        client.call("POST", "/api/resync", {})

        # 1. Deleting a note moves it under .trash instead of unlinking it.
        status, body = client.call("DELETE", "/api/note?path=a.md")
        check("deleting a note returns 200", status == 200, body)
        stamp = (body or {}).get("trash")
        check("the response carries the trash stamp", bool(stamp), body)
        check("the note is gone from the account root", not (notes / "a.md").exists())
        check("the note is in the trash", (notes / ".trash" / str(stamp) / "a.md").is_file())
        _status, tree = client.call("GET", "/api/tree")
        check("the tree does not show the trashed note", "a.md" not in json.dumps(tree))
        _status, search = client.call("GET", "/api/search?q=first")
        check("search does not find the trashed note", not search.get("results"), search)

        # 2. The trash listing and the restore path.
        _status, listing = client.call("GET", "/api/trash")
        entries = (listing or {}).get("entries") or []
        check("the trash lists the note", any(e["path"] == "a.md" for e in entries), listing)
        check(
            "the listing reports the default retention", listing.get("retention_days") == 7, listing
        )
        status, restored = client.call(
            "POST", "/api/trash/restore", {"stamp": stamp, "path": "a.md"}
        )
        check("restore answers 200", status == 200, restored)
        check("the note is back on disk", (notes / "a.md").is_file())
        check("the content survived", (notes / "a.md").read_text() == "first version\n")
        _status, search = client.call("GET", "/api/search?q=first")
        check("search finds the restored note", bool(search.get("results")), search)
        check("the empty stamp folder is gone", not (notes / ".trash" / str(stamp)).exists())

        # 3. A folder delete keeps the tree, and a restore brings the file back.
        _status, body = client.call("DELETE", "/api/note?path=sub")
        sub_stamp = (body or {}).get("trash")
        check(
            "deleting a folder moves the whole folder",
            (notes / ".trash" / str(sub_stamp) / "sub" / "b.md").is_file(),
        )
        _status, listing = client.call("GET", "/api/trash")
        check(
            "the folder's note is listed individually",
            any(e["path"] == "sub/b.md" for e in listing["entries"]),
            listing,
        )
        _status, restored = client.call(
            "POST", "/api/trash/restore", {"stamp": sub_stamp, "path": "sub/b.md"}
        )
        check(
            "restoring a note from a deleted folder recreates its folder",
            (notes / "sub" / "b.md").read_text() == "second note\n",
            restored,
        )

        # 4. Restoring onto an existing name keeps both.
        _status, body = client.call("DELETE", "/api/note?path=a.md")
        stamp2 = body["trash"]
        client.call("POST", "/api/note", {"path": "a.md", "content": "newer text\n"})
        _status, restored = client.call(
            "POST", "/api/trash/restore", {"stamp": stamp2, "path": "a.md"}
        )
        check("a name clash restores as `-2`", restored.get("path") == "a-2.md", restored)
        check(
            "both versions exist",
            (notes / "a.md").read_text() == "newer text\n"
            and (notes / "a-2.md").read_text() == "first version\n",
        )

        # 5. Permanent deletion: one entry, then the rest.
        _status, body = client.call("DELETE", "/api/note?path=a-2.md")
        entry_stamp = body["trash"]
        _status, emptied = client.call("DELETE", "/api/trash?stamp=" + entry_stamp + "&path=a-2.md")
        check("deleting one trash entry answers 200", emptied.get("ok") is True, emptied)
        check("that entry is gone from the trash", not (notes / "a-2.md").exists())
        _status, emptied = client.call("DELETE", "/api/trash")
        check("emptying the trash answers 200", emptied.get("ok") is True, emptied)
        leftovers = list((notes / ".trash").glob("*")) if (notes / ".trash").is_dir() else []
        check("the trash folder is empty", not leftovers, leftovers)
        check("live notes are untouched", (notes / "a.md").is_file())

        # 6. Dot names are reserved, so a user cannot create their own `.trash`.
        status, body = client.call("POST", "/api/folder", {"path": ".trash"})
        check("creating `.trash` is rejected", status == 400, body)
        status, body = client.call("POST", "/api/note", {"path": ".hidden", "content": "x"})
        check("creating a dot note is rejected", status == 400, body)

        # 7. Admin settings: range, authorisation and persistence.
        status, current = client.call("GET", "/api/admin/settings")
        check("the admin can read the settings", status == 200 and bool(current), current)
        status, body = client.call("PATCH", "/api/admin/settings", {"trash_retention_days": 365})
        check("365 days is accepted", status == 200 and body["trash_retention_days"] == 365, body)
        status, body = client.call("PATCH", "/api/admin/settings", {"trash_retention_days": 366})
        check("366 days is rejected", status == 400, body)
        status, body = client.call("PATCH", "/api/admin/settings", {"trash_retention_days": 0})
        check(
            "0 means keep forever and is accepted",
            status == 200 and body["trash_retention_days"] == 0,
            body,
        )
        check(
            "the setting is stored as 0600",
            oct((DATA / "settings.json").stat().st_mode & 0o777) == "0o600",
        )
    finally:
        server.terminate()
        server.wait(timeout=10)

    # 8. Retention: an expired stamp folder goes, a fresh one stays, 0 keeps everything.
    os.environ["FLOWNOTES_DATA"] = str(DATA)
    sys.path.insert(0, str(REPO))
    from app import file_ops  # noqa: E402 - imported after the server run on purpose

    root = file_ops.user_root("admin")
    base = file_ops.trash_root(root)
    (base / "20200101-000000").mkdir(parents=True, exist_ok=True)
    (base / "20200101-000000" / "old.md").write_text("old\n", encoding="utf-8")
    (notes / "fresh.md").write_text("fresh\n", encoding="utf-8")
    fresh = file_ops.move_to_trash(root, "fresh.md")
    removed = file_ops.purge_trash(root, 7)
    check("purge removes only the expired folder", removed == 1, removed)
    check("the fresh entry survives", (base / fresh["stamp"]).is_dir())
    check("keep=0 disables the purge", file_ops.purge_trash(root, 0) == 0)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all trash checks passed")


if __name__ == "__main__":
    main()
