"""Behaviour checks for the performance work: headers, compression, paths, index sync.

Runs a server against a throwaway data directory and exercises the HTTP surface the browser
uses, then compares the new directory walkers against the old implementations on a tree with
hidden entries, symlinks, unicode names and deep nesting.
"""

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("FLOWNOTES_REPO") or Path(__file__).resolve().parent.parent)
DATA = HERE / "data-verify"
PORT = 8112
HOST = "127.0.0.1"

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def wait_for(port, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        conn = http.client.HTTPConnection(HOST, port, timeout=1)
        try:
            conn.request("GET", "/login")
            conn.getresponse().read()
            conn.close()
            return
        except OSError:
            time.sleep(0.1)
    raise SystemExit("server did not start")


class Client:
    def __init__(self, port):
        self.port = port
        self.cookie = ""

    def raw(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(HOST, self.port, timeout=30)
        head = dict(headers or {})
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
            head.setdefault("Content-Type", "application/json")
        if self.cookie:
            head["Cookie"] = self.cookie
        conn.request(method, path, body=body, headers=head)
        response = conn.getresponse()
        payload = response.read()
        response_headers = {k.lower(): v for k, v in response.getheaders()}
        conn.close()
        for header, value in response.getheaders():
            if header.lower() == "set-cookie" and "flownotes_session=" in value:
                self.cookie = value.split(";")[0]
        return response.status, payload, response_headers

    def json(self, method, path, body=None, **kwargs):
        status, payload, headers = self.raw(method, path, body, **kwargs)
        return status, (json.loads(payload) if payload else None), headers


def old_list_note_paths(root: Path) -> list[str]:
    """The implementation this change replaced, kept here as the reference."""
    paths = []
    for path in root.rglob("*.md"):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if any(
            part.startswith(".") or any(ord(c) < 32 or ord(c) == 127 for c in part)
            for part in relative.parts
        ):
            continue
        paths.append(relative.as_posix())
    return sorted(paths)


def old_get_tree(root: Path) -> list[dict]:
    """Recursive scan with the per-entry Path.resolve()/relative_to() the new code avoids."""

    def rel(path, root):
        return str(Path(path).relative_to(root.resolve())).replace(os.sep, "/")

    def scan(folder, root):
        dirs, files = [], []
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return []
        for entry in entries:
            if entry.name.startswith(".") or any(ord(c) < 32 or ord(c) == 127 for c in entry.name):
                continue
            if entry.is_symlink():
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    dirs.append(
                        {
                            "name": entry.name,
                            "path": rel(entry.path, root),
                            "type": "folder",
                            "children": scan(Path(entry.path), root),
                        }
                    )
                elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".md"):
                    files.append(
                        {
                            "name": entry.name,
                            "path": rel(entry.path, root),
                            "type": "file",
                        }
                    )
            except OSError:
                continue
        dirs.sort(key=lambda node: node["name"].lower())
        files.sort(key=lambda node: node["name"].lower())
        return dirs + files

    return scan(root, root)


def build_awkward_tree(root: Path) -> None:
    (root / "a" / "b" / "c").mkdir(parents=True)
    (root / "a" / "b" / "c" / "deep.md").write_text("# deep\n", encoding="utf-8")
    (root / "a" / "Upper.md").write_text("# upper\n", encoding="utf-8")
    (root / "a" / "lower.md").write_text("# lower\n", encoding="utf-8")
    (root / "a" / "notes.txt").write_text("not a note\n", encoding="utf-8")
    (root / "a" / ".hidden.md").write_text("# hidden\n", encoding="utf-8")
    (root / ".hiddendir").mkdir()
    (root / ".hiddendir" / "x.md").write_text("# x\n", encoding="utf-8")
    (root / "日本語").mkdir()
    (root / "日本語" / "ノート.md").write_text("# 日本語\n", encoding="utf-8")
    (root / "odd\tname.md").write_text("# tab name\n", encoding="utf-8")
    target = root / "a" / "target.md"
    target.write_text("# target\n", encoding="utf-8")
    try:
        (root / "link.md").symlink_to(target)
        (root / "linkdir").symlink_to(root / "a")
    except OSError:
        pass


def compare_walkers():
    sys.path.insert(0, str(REPO))
    os.environ["FLOWNOTES_DATA"] = str(DATA)
    from app import file_ops

    # A standalone directory: this must not feed the app's notes root, or the legacy-migration
    # step at startup would move it into the administrator's folder.
    root = HERE / "walker-tree"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    build_awkward_tree(root)

    check(
        "list_note_paths matches the old rglob implementation",
        file_ops.list_note_paths(root) == old_list_note_paths(root),
        f"{file_ops.list_note_paths(root)}",
    )
    check(
        "get_tree matches the old resolve()/relative_to() implementation",
        file_ops.get_tree(root) == old_get_tree(root),
    )
    stats = {rel: (mtime, size) for rel, mtime, size in file_ops.iter_note_stats(root)}
    expected = {}
    for rel in file_ops.list_note_paths(root):
        stat = (root / rel).stat()
        expected[rel] = (stat.st_mtime, stat.st_size)
    check("iter_note_stats agrees with a direct stat()", stats == expected)


def check_sync_max_age():
    """A fresh index is reused instead of re-walked, and a stale one is walked.

    This runs in its own process and data directory: the connection and the per-owner sync
    times live per process, so the two halves of the contract have to be observed away from
    the running server. It is the mechanism that lets a search stay fresh while the
    background loop confines its walking to accounts somebody is using.
    """
    data = HERE / "sync-data"
    if data.exists():
        shutil.rmtree(data)
    script = """
import os
import sys
from pathlib import Path

os.environ["FLOWNOTES_DATA"] = sys.argv[1]
from app import database, file_ops  # noqa: E402

root = Path(sys.argv[1]) / "notes" / "admin"
root.mkdir(parents=True, exist_ok=True)
(root / "a.md").write_text("# A\\n\\nfirstword\\n", encoding="utf-8")
file_ops.ensure_dirs()
database.init_db()
database.sync_all_from_disk("admin")

# Written after the walk: a fresh index must not notice it, a stale one must.
(root / "b.md").write_text("# B\\n\\nsecondword\\n", encoding="utf-8")
skipped = database.sync_all_from_disk("admin", max_age=60)
hits = database.search_notes("admin", "secondword")["results"]
print("fresh-skip-ok" if skipped == {"updated": 0, "removed": 0} and not hits else "fresh-skip-FAIL")

# What api_search does: pretend the last walk is older than its interval, then sync with that
# interval as the ceiling. The note written meanwhile has to be found.
database._last_sync["admin"] -= 5
database.sync_all_from_disk("admin", max_age=2.0)
hits = database.search_notes("admin", "secondword")["results"]
print("stale-walk-ok" if hits else "stale-walk-FAIL")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(data)],
        cwd=str(REPO),
        env=dict(os.environ, PYTHONPATH=str(REPO)),
        capture_output=True,
        text=True,
    )
    check(
        "a fresh index is reused instead of re-walked",
        "fresh-skip-ok" in result.stdout,
        (result.stdout + result.stderr)[-300:],
    )
    check(
        "a stale index is walked before the search reads it",
        "stale-walk-ok" in result.stdout,
        (result.stdout + result.stderr)[-300:],
    )


def check_i18n_keys():
    """Every message the UI asks for exists in every locale, so none falls back to its key."""
    i18n = (REPO / "static" / "i18n.js").read_text(encoding="utf-8")
    html = (REPO / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r'data-i18n(?:-placeholder|-aria-label|-title)?="([^"]+)"', html))
    for path in sorted((REPO / "static").glob("*.js")):
        used.update(re.findall(r'\bt\("([^"]+)"', path.read_text(encoding="utf-8")))

    blocks = list(re.finditer(r'^  "?([\w-]+)"?: \{$', i18n, re.M))
    for match in blocks:
        end = i18n.index("\n  },", match.end())
        defined = set(re.findall(r'^    "([^"]+)":', i18n[match.end() : end], re.M))
        missing = sorted(used - defined)
        check(f"i18n {match.group(1)} defines every message the UI uses", not missing, missing[:8])


def main():
    if DATA.exists():
        shutil.rmtree(DATA)
    (DATA / "notes" / "admin" / "proj" / "sub").mkdir(parents=True)
    for index in range(30):
        (DATA / "notes" / "admin" / "proj" / "sub" / f"n{index:02d}.md").write_text(
            f"# Note {index}\n\nbody {index}\n", encoding="utf-8"
        )

    compare_walkers()
    check_sync_max_age()
    check_i18n_keys()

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
        wait_for(PORT)
        client = Client(PORT)
        status, data, _ = client.json(
            "POST", "/api/setup", {"username": "admin", "password": "verify-password"}
        )
        check("setup succeeds", status == 200, str(status))
        client.json("POST", "/api/resync", {})

        # --- headers and compression -------------------------------------------------
        status, body, headers = client.raw("GET", "/", headers={"Accept-Encoding": "gzip"})
        check(
            "page shell is gzipped",
            headers.get("content-encoding") == "gzip",
            str(headers.get("content-encoding")),
        )
        check("CSP still set", "default-src 'self'" in headers.get("content-security-policy", ""))
        check("nosniff still set", headers.get("x-content-type-options") == "nosniff")
        check("frame options still set", headers.get("x-frame-options") == "DENY")
        check("Vary: Accept-Encoding present", "accept-encoding" in headers.get("vary", "").lower())

        status, body, headers = client.raw("GET", "/", headers={"Accept-Encoding": "identity"})
        check("no gzip when the client does not accept it", "content-encoding" not in headers)
        check("identity body is the full shell", b'data-view="notes"' in body)

        status, body, headers = client.raw(
            "GET", "/static/app.js", headers={"Accept-Encoding": "gzip"}
        )
        check("static js is gzipped", headers.get("content-encoding") == "gzip")
        check("static keeps no-cache", headers.get("cache-control") == "no-cache")
        etag = headers.get("etag") or ""
        status, body, headers = client.raw("GET", "/static/app.js", headers={"If-None-Match": etag})
        check("static revalidation still answers 304", status == 304, str(status))
        check(
            "304 keeps the CSP", "default-src 'self'" in headers.get("content-security-policy", "")
        )

        status, body, headers = client.raw("GET", "/api/me", headers={"Accept-Encoding": "gzip"})
        check("small JSON is left alone", "content-encoding" not in headers or len(body) > 500)

        png = bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000a49444154789c6360000002000154a24f5f0000000049454e44ae426082"
        )
        boundary = "----verifyboundary"
        form = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="p.png"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode()
            + png
            + f"\r\n--{boundary}--\r\n".encode()
        )
        status, body, _ = client.raw(
            "POST",
            "/api/upload",
            form,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        uploaded = json.loads(body) if status == 200 else {}
        check("upload works", status == 200, f"{status} {body[:120]}")
        if uploaded.get("url"):
            status, body, headers = client.raw(
                "GET", uploaded["url"], headers={"Accept-Encoding": "gzip"}
            )
            check("uploads are served uncompressed", "content-encoding" not in headers)
            check("upload body is intact", body == png, f"{len(body)} vs {len(png)}")

        # --- tree and notes ---------------------------------------------------------
        status, data, _ = client.json("GET", "/api/tree")
        tree = data["tree"]
        check(
            "tree lists the folder first", bool(tree) and tree[0]["type"] == "folder", str(tree[:1])
        )
        paths = []

        def walk(nodes):
            for node in nodes:
                paths.append(node["path"])
                walk(node.get("children", []))

        def all_nodes(nodes, out=None):
            out = [] if out is None else out
            for node in nodes:
                out.append(node)
                all_nodes(node.get("children", []), out)
            return out

        walk(tree)
        on_disk = sorted(
            path.relative_to(DATA / "notes" / "admin").as_posix()
            for path in (DATA / "notes" / "admin").rglob("*.md")
            if path.is_file() and not path.is_symlink()
        )
        check(
            "tree lists exactly the notes on disk",
            sorted(p for p in paths if p.endswith(".md")) == on_disk,
            f"{len(paths)} nodes, {len(on_disk)} notes",
        )
        check(
            "tree nodes carry no mtime any more",
            all("mtime" not in node for node in all_nodes(tree)),
            "mtime present",
        )

        # --- ETag / 304 ---------------------------------------------------------------
        status, body, headers = client.raw("GET", "/api/tree")
        etag = headers.get("etag") or ""
        check("tree answers with an ETag", etag.startswith('"'), str(etag))
        status, body, headers = client.raw("GET", "/api/tree", headers={"If-None-Match": etag})
        check("unchanged tree answers 304", status == 304, str(status))
        check("304 carries no body", body == b"", repr(body[:40]))

        status, data, _ = client.json(
            "POST", "/api/note", {"path": "proj/etag-note", "content": "# Etag\n"}
        )
        status, body, headers = client.raw("GET", "/api/tree")
        new_etag = headers.get("etag") or ""
        check("a new note changes the ETag", new_etag and new_etag != etag, f"{etag} -> {new_etag}")
        check("the new note is in the tree immediately", b"etag-note.md" in body)

        version = json.loads(
            client.raw("GET", "/api/note?path=" + urllib.parse.quote("proj/etag-note.md"))[1]
        )["version"]
        client.json(
            "PUT",
            "/api/note",
            {"path": "proj/etag-note.md", "content": "# Etag\nmore\n", "base_version": version},
        )
        status, _, _ = client.raw("GET", "/api/tree", headers={"If-None-Match": new_etag})
        check("editing a note keeps the tree ETag", status == 304, str(status))

        status, data, _ = client.json(
            "DELETE", "/api/note?path=" + urllib.parse.quote("proj/etag-note.md")
        )
        status, body, headers = client.raw("GET", "/api/tree")
        check(
            "deleting a note changes the ETag again",
            headers.get("etag") not in (None, new_etag),
            str(headers.get("etag")),
        )

        status, data, _ = client.json(
            "POST", "/api/note", {"path": "proj/new-note", "content": "# New\n"}
        )
        check(
            "note create returns a .md path",
            status == 200 and data["path"] == "proj/new-note.md",
            str(data),
        )
        version = data["version"]
        status, data, _ = client.json(
            "PUT",
            "/api/note",
            {"path": "proj/new-note.md", "content": "# New\nedited\n", "base_version": version},
        )
        check(
            "save with base_version succeeds",
            status == 200 and data["version"] != version,
            str(status),
        )
        status, data, _ = client.json(
            "GET", "/api/note?path=" + urllib.parse.quote("proj/new-note.md")
        )
        check("saved text reads back", data["content"] == "# New\nedited\n", repr(data["content"]))

        # Two devices editing different sentences of one paragraph: the API merges both.
        base_text = "# Shared\n\nFirst sentence. Second sentence.\n"
        status, data, _ = client.json(
            "POST", "/api/note", {"path": "proj/shared.md", "content": base_text}
        )
        base_version = data["version"]
        status, data, _ = client.json(
            "PUT",
            "/api/note",
            {
                "path": "proj/shared.md",
                "content": "# Shared\n\nOne sentence. Second sentence.\n",
                "base_version": base_version,
                "base_content": base_text,
            },
        )
        check("device A saves its sentence in the shared paragraph", status == 200, str(data))
        status, data, _ = client.json(
            "PUT",
            "/api/note",
            {
                "path": "proj/shared.md",
                "content": "# Shared\n\nFirst sentence. Two sentence.\n",
                "base_version": base_version,
                "base_content": base_text,
            },
        )
        check(
            "device B's same-paragraph edit merges instead of copying",
            status == 200
            and data.get("merged") is True
            and data.get("content") == "# Shared\n\nOne sentence. Two sentence.\n",
            str(data),
        )
        status, merged_note, _ = client.json(
            "GET", "/api/note?path=" + urllib.parse.quote("proj/shared.md")
        )
        check(
            "both sentence edits are in the file",
            merged_note["content"] == "# Shared\n\nOne sentence. Two sentence.\n",
            repr(merged_note["content"]),
        )
        # True same-character overlap still keeps both copies.
        base_version = merged_note["version"]
        base_text = merged_note["content"]
        status, first_save, _ = client.json(
            "PUT",
            "/api/note",
            {
                "path": "proj/shared.md",
                "content": "# Shared\n\nOne sentence. Two sentence!\n",
                "base_version": base_version,
                "base_content": base_text,
            },
        )
        check("the first overlapping save lands", status == 200, str(first_save))
        status, data, _ = client.json(
            "PUT",
            "/api/note",
            {
                "path": "proj/shared.md",
                "content": "# Shared\n\nOne sentence. Two sentence?\n",
                "base_version": base_version,
                "base_content": base_text,
            },
        )
        check(
            "an overlapping same-character edit keeps a conflict copy",
            status == 200 and data.get("conflict_copy", "").startswith("proj/shared (conflict"),
            str(data),
        )
        check(
            "a conflict response carries the server text for the original",
            status == 200
            and data.get("content") == "# Shared\n\nOne sentence. Two sentence!\n"
            and data.get("version") == first_save.get("version"),
            str(data),
        )

        status, data, _ = client.json("GET", "/api/search?q=edited")
        check(
            "search finds the new text",
            any(hit["path"] == "proj/new-note.md" for hit in data["results"]),
            str(data["results"])[:160],
        )

        external = DATA / "notes" / "admin" / "proj" / "external.md"
        external.write_text("# External\n\nfrom ssh\n", encoding="utf-8")
        time.sleep(2.1)
        status, data, _ = client.json("GET", "/api/tree")
        paths = []
        walk(data["tree"])
        check("external note appears in the tree", "proj/external.md" in paths)
        status, data, _ = client.json("GET", "/api/search?q=ssh")
        check(
            "external note is indexed",
            any(hit["path"] == "proj/external.md" for hit in data["results"]),
        )
        external.unlink()
        time.sleep(2.1)
        client.json("GET", "/api/tree")
        status, data, _ = client.json("GET", "/api/search?q=ssh")
        check(
            "deleted external note leaves the index",
            not any(hit["path"] == "proj/external.md" for hit in data["results"]),
        )

        # The background loop only walks accounts somebody is using, so a search whose index
        # has gone older than two seconds walks the disk itself before it answers. This is the
        # call api_search makes; the loop would normally have covered it while the test was
        # busy, which is why the contract itself is checked in check_sync_max_age().
        external.write_text("# External\n\nfrom ssh again\n", encoding="utf-8")
        time.sleep(2.1)
        status, data, _ = client.json("GET", "/api/search?q=ssh+again")
        check(
            "an external edit is searchable within two seconds",
            any(hit["path"] == "proj/external.md" for hit in data["results"]),
            str(data["results"])[:160],
        )
        external.unlink()

        status, data, _ = client.json("POST", "/api/folder", {"path": "moved"})
        check("folder create works", status == 200)
        status, data, _ = client.json(
            "POST", "/api/rename", {"old_path": "proj", "new_path": "moved/proj"}
        )
        check("folder rename works", status == 200 and data["new_path"] == "moved/proj", str(data))
        status, data, _ = client.json("GET", "/api/search?q=edited")
        check(
            "renamed folder reindexes its notes",
            any(hit["path"] == "moved/proj/new-note.md" for hit in data["results"]),
            str(data["results"])[:160],
        )
        status, data, _ = client.json(
            "DELETE", "/api/note?path=" + urllib.parse.quote("moved/proj/new-note.md")
        )
        check("delete works", status == 200)
        status, data, _ = client.json("GET", "/api/search?q=edited")
        check(
            "deleted note leaves the index",
            not any(hit["path"] == "moved/proj/new-note.md" for hit in data["results"]),
        )

        status, body, headers = client.raw("GET", "/api/export")
        check("export returns a zip", status == 200 and body[:2] == b"PK", str(status))
        check("export is not gzipped", "content-encoding" not in headers)

        # --- concurrency ------------------------------------------------------------
        errors = []

        def hammer(worker):
            local = Client(PORT)
            local.cookie = client.cookie
            for index in range(15):
                try:
                    status, payload, _ = local.raw(
                        "PUT",
                        "/api/note",
                        {
                            "path": "moved/proj/sub/n00.md",
                            "content": f"# Note 0\n\nworker {worker} {index}\n",
                        },
                    )
                    if status != 200:
                        errors.append((worker, index, status, payload[:80]))
                    for path in ("/api/tree", "/api/search?q=worker", "/api/me"):
                        status, _payload, _ = local.raw("GET", path)
                        if status != 200:
                            errors.append((worker, index, status, path))
                except Exception as exc:  # noqa: BLE001
                    errors.append((worker, index, type(exc).__name__, str(exc)[:120]))

        threads = [threading.Thread(target=hammer, args=(worker,)) for worker in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        check("concurrent saves, tree reads and searches all succeed", not errors, str(errors[:4]))

        status, data, _ = client.json(
            "GET", "/api/note?path=" + urllib.parse.quote("moved/proj/sub/n00.md")
        )
        check(
            "note file survived concurrent writes",
            "worker" in data["content"],
            data["content"][:40],
        )

        server.terminate()
        server.wait(timeout=10)
        index = DATA / "index.db"
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{index}{suffix}")
            if path.exists():
                check(
                    f"index.db{suffix} is 0600",
                    oct(path.stat().st_mode & 0o777) == "0o600",
                    oct(path.stat().st_mode),
                )
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=10)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all checks passed")


if __name__ == "__main__":
    main()
