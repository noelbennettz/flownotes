"""SQLite index layer.

The .md files on disk are the only source of truth: notes_fts powers full-text
search and notes_state keeps (mtime, size) per note for incremental sync. Both
tables carry the owner name, and the whole index can be rebuilt at any time.
"""

from __future__ import annotations

import html
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import file_ops

DB_PATH = file_ops.DATA_DIR / "index.db"
MAX_RESULTS = 20
SNIPPET_TOKENS = 14

_lock = threading.RLock()
# One connection per worker thread, kept for the life of the process. Opening and closing a
# connection per query cost ~9 ms of a 2 KB save: closing a WAL database checkpoints it, so
# every save paid for a checkpoint. The app is one process with one write lock, so a
# thread-local connection keeps the same serialisation with none of the churn.
_local = threading.local()

# Monotonic time of the last successful disk walk per owner. The background loop uses it to
# skip an account that a request has just synced, and a search uses it to refuse to answer
# from an index older than the loop's own interval.
_last_sync: dict[str, float] = {}


def _chmod_private() -> None:
    """The index holds note text, so keep it as private as the notes (0600, WAL included)."""
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(f"{DB_PATH}{suffix}").chmod(0o600)
        except OSError:
            pass


def _connection() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        return conn
    DB_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    # A 1 MiB page cache is enough for a note index and keeps the transient allocation (and
    # the RSS high-water mark) small.
    conn.execute("PRAGMA cache_size=-1024")
    _local.conn = conn
    _local.chmodded = False
    _chmod_private()
    return conn


@contextmanager
def connect():
    conn = _connection()
    try:
        yield conn
        conn.commit()
        if not _local.chmodded:
            # -wal/-shm appear with the first write, so they can be missed at connect time.
            _chmod_private()
            _local.chmodded = True
    except BaseException:
        conn.rollback()
        raise


SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    owner UNINDEXED,
    path UNINDEXED,
    title,
    content,
    tokenize = 'unicode61'
);
CREATE TABLE IF NOT EXISTS notes_state (
    owner TEXT NOT NULL,
    path TEXT NOT NULL,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY (owner, path)
);
"""


SCHEMA_VERSION = 3


def schema_version() -> int:
    with _lock, connect() as conn:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def set_schema_version(version: int) -> None:
    """Stamp the file; the lifespan does this after snapshotting the accounts."""
    with _lock, connect() as conn:
        conn.execute(f"PRAGMA user_version = {int(version)}")


def _has_owner_column(conn: sqlite3.Connection) -> bool:
    try:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(notes_fts)")]
    except sqlite3.Error:
        return False
    return "owner" in columns


def init_db() -> None:
    """Create the index schema; an index from the single-user layout is dropped and rebuilt."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _lock, connect() as conn:
        if conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='notes_fts'"
        ).fetchone():
            if not _has_owner_column(conn):
                conn.executescript(
                    "DROP TABLE IF EXISTS notes_fts; DROP TABLE IF EXISTS notes_state;"
                )
        conn.executescript(SCHEMA)


def _derive_title(path: str, content: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading
        elif stripped:
            break
    name = Path(path).name
    return name[: -len(file_ops.NOTE_SUFFIX)] if name.endswith(file_ops.NOTE_SUFFIX) else name


def _like_prefix(prefix: str) -> str:
    """Escape a path prefix for LIKE: note names may contain `_` or `%` literally."""
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _delete_rows(conn: sqlite3.Connection, owner: str, path: str) -> None:
    rowids = [
        row[0]
        for row in conn.execute(
            "SELECT rowid FROM notes_fts WHERE owner = ? AND path = ?", (owner, path)
        )
    ]
    for rowid in rowids:
        conn.execute("DELETE FROM notes_fts WHERE rowid = ?", (rowid,))


def _store_state(conn: sqlite3.Connection, owner: str, path: str) -> None:
    root = file_ops.user_root(owner)
    try:
        stat = (root / path).stat()
    except OSError:
        conn.execute("DELETE FROM notes_state WHERE owner = ? AND path = ?", (owner, path))
        return
    conn.execute(
        """
        INSERT INTO notes_state (owner, path, mtime, size) VALUES (?, ?, ?, ?)
        ON CONFLICT(owner, path) DO UPDATE SET mtime = excluded.mtime, size = excluded.size
        """,
        (owner, path, stat.st_mtime, stat.st_size),
    )


def upsert_note_index(owner: str, path: str, title: str | None, content: str) -> None:
    resolved_title = (title or "").strip() or _derive_title(path, content)
    with _lock, connect() as conn:
        _delete_rows(conn, owner, path)
        conn.execute(
            "INSERT INTO notes_fts (owner, path, title, content) VALUES (?, ?, ?, ?)",
            (owner, path, resolved_title, content),
        )
        _store_state(conn, owner, path)


def delete_note_index(owner: str, path: str) -> None:
    """Delete index rows; when path is a folder, remove its children too."""
    prefix = f"{path.rstrip('/')}/"
    with _lock, connect() as conn:
        rows = conn.execute(
            "SELECT path FROM notes_fts WHERE owner = ? AND (path = ? OR path LIKE ? ESCAPE '\\')",
            (owner, path, _like_prefix(prefix)),
        ).fetchall()
        for row in rows:
            _delete_rows(conn, owner, row["path"])
        conn.execute(
            "DELETE FROM notes_state WHERE owner = ? AND (path = ? OR path LIKE ? ESCAPE '\\')",
            (owner, path, _like_prefix(prefix)),
        )


def delete_owner_index(owner: str) -> None:
    with _lock, connect() as conn:
        rowids = [
            row[0] for row in conn.execute("SELECT rowid FROM notes_fts WHERE owner = ?", (owner,))
        ]
        for rowid in rowids:
            conn.execute("DELETE FROM notes_fts WHERE rowid = ?", (rowid,))
        conn.execute("DELETE FROM notes_state WHERE owner = ?", (owner,))
    _last_sync.pop(owner, None)


def rename_path_index(owner: str, old_path: str, new_path: str) -> None:
    """Rename index rows; folder renames rewrite every child prefix."""
    old_prefix = f"{old_path.rstrip('/')}/"
    new_prefix = f"{new_path.rstrip('/')}/"
    if old_path == new_path:
        return
    with _lock, connect() as conn:
        rows = conn.execute(
            "SELECT rowid, path, title, content FROM notes_fts "
            "WHERE owner = ? AND (path = ? OR path LIKE ? ESCAPE '\\')",
            (owner, old_path, _like_prefix(old_prefix)),
        ).fetchall()
        if rows:
            conn.executemany(
                "DELETE FROM notes_fts WHERE rowid = ?", [(row["rowid"],) for row in rows]
            )
            conn.executemany(
                "INSERT INTO notes_fts (owner, path, title, content) VALUES (?, ?, ?, ?)",
                [
                    (
                        owner,
                        (
                            new_path + row["path"][len(old_path) :]
                            if row["path"] != old_path
                            else new_path
                        ),
                        row["title"],
                        row["content"],
                    )
                    for row in rows
                ],
            )
        conn.execute(
            "DELETE FROM notes_state WHERE owner = ? AND (path = ? OR path LIKE ? ESCAPE '\\')",
            (owner, old_path, _like_prefix(old_prefix)),
        )
        root = file_ops.user_root(owner)
        states = [
            (owner, rel, mtime, size)
            for rel, mtime, size in file_ops.iter_note_stats(root)
            if rel == new_path or rel.startswith(new_prefix)
        ]
        if states:
            conn.executemany(
                "INSERT INTO notes_state (owner, path, mtime, size) VALUES (?, ?, ?, ?)", states
            )


def sync_all_from_disk(owner: str, *, max_age: float | None = None) -> dict[str, int]:
    """Compare one user's disk with the index; returns updated/removed counts.

    Everything is done in bulk: one walk for the disk side, then batched deletes and inserts,
    with the FTS rowid scan only when something actually changed. A cold index of a few
    thousand notes used to spend its time on a per-note SELECT/DELETE pair and a second stat()
    of every file.

    ``max_age`` makes the walk conditional: when this owner was synced less than that many
    seconds ago, the caller is told nothing changed without a filesystem pass. That is what
    lets a search answer from a fresh index while the background loop confines its walking to
    accounts somebody is actually using — the two together keep the index at most ``max_age``
    stale without stat()ing every note of every open tab every two seconds.
    """
    if max_age is not None:
        last = _last_sync.get(owner)
        if last is not None and time.monotonic() - last <= max_age:
            return {"updated": 0, "removed": 0}

    root = file_ops.user_root(owner)
    disk: dict[str, tuple[float, int]] = {
        relative: (mtime, size) for relative, mtime, size in file_ops.iter_note_stats(root)
    }

    updated = 0
    removed = 0
    with _lock, connect() as conn:
        indexed = {
            row["path"]: (row["mtime"], row["size"])
            for row in conn.execute(
                "SELECT path, mtime, size FROM notes_state WHERE owner = ?", (owner,)
            )
        }
        gone = [path for path in indexed if path not in disk]
        changed = [path for path, meta in disk.items() if indexed.get(path) != meta]

        if gone or changed:
            # Scanning the account's FTS rows for rowids only happens when something changed;
            # the ordinary "nothing to do" sync never touches the full-text table.
            rowids = {
                row["path"]: row["rowid"]
                for row in conn.execute(
                    "SELECT rowid, path FROM notes_fts WHERE owner = ?", (owner,)
                )
            }
            stale = [rowids[path] for path in gone + changed if path in rowids]
            if stale:
                conn.executemany(
                    "DELETE FROM notes_fts WHERE rowid = ?", [(rowid,) for rowid in stale]
                )
        if gone:
            conn.executemany(
                "DELETE FROM notes_state WHERE owner = ? AND path = ?",
                [(owner, path) for path in gone],
            )
            removed = len(gone)

        rows: list[tuple[str, str, str, str]] = []
        states: list[tuple[str, str, float, int]] = []
        for path in changed:
            try:
                content = (root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rows.append((owner, path, _derive_title(path, content), content))
            mtime, size = disk[path]
            states.append((owner, path, mtime, size))
        if rows:
            conn.executemany(
                "INSERT INTO notes_fts (owner, path, title, content) VALUES (?, ?, ?, ?)", rows
            )
            conn.executemany(
                """
                INSERT INTO notes_state (owner, path, mtime, size) VALUES (?, ?, ?, ?)
                ON CONFLICT(owner, path) DO UPDATE SET mtime = excluded.mtime, size = excluded.size
                """,
                states,
            )
            updated = len(rows)
        _last_sync[owner] = time.monotonic()
    return {"updated": updated, "removed": removed}


def _fts_expression(query: str) -> str:
    """Turn user input into a safe FTS5 query: quote every token so * - : cannot break the syntax."""
    tokens = [token for token in re.split(r"\s+", query.replace('"', " ").strip()) if token]
    safe: list[str] = []
    for token in tokens:
        filtered = re.sub(r"[^\w\u4e00-\u9fff]+", "", token, flags=re.UNICODE)
        if filtered:
            safe.append(f'"{filtered}"')
    return " ".join(safe)


def search_notes(owner: str, query: str, *, offset: int = 0, limit: int = MAX_RESULTS) -> dict:
    """FTS5 MATCH + snippet(); returns {"results": [...], "has_more": bool}.

    unicode61 treats a run of CJK characters as one token, so “todo” never matches
    inside “todo list” unless it is a prefix. When FTS returns nothing we retry with
    a LIKE substring scan so CJK queries still work. One extra row is fetched to answer
    has_more without a second count query, which would be a full scan on the LIKE path.
    """
    term = (query or "").strip()
    expression = _fts_expression(term)
    if not expression:
        return {"results": [], "has_more": False}

    sql = """
        SELECT path, title,
               snippet(notes_fts, 3, '<mark>', '</mark>', '…', ?) AS snippet
        FROM notes_fts
        WHERE notes_fts MATCH ? AND owner = ?
        ORDER BY rank
        LIMIT ? OFFSET ?
    """
    with _lock, connect() as conn:
        try:
            rows = conn.execute(
                sql, (SNIPPET_TOKENS, expression, owner, limit + 1, offset)
            ).fetchall()
        except sqlite3.Error:
            rows = []
        has_more = len(rows) > limit
        results: list[dict] = []
        for row in rows[:limit]:
            snippet = html.escape(row["snippet"] or "", quote=False)
            snippet = snippet.replace("&lt;mark&gt;", "<mark>").replace("&lt;/mark&gt;", "</mark>")
            results.append({"path": row["path"], "title": row["title"], "snippet": snippet})
        if results:
            return {"results": results, "has_more": has_more}
        return _like_search(conn, owner, term, offset=offset, limit=limit)


def _like_search(
    conn: sqlite3.Connection, owner: str, term: str, *, offset: int = 0, limit: int = MAX_RESULTS
) -> dict:
    if not term:
        return {"results": [], "has_more": False}
    escaped_term = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped_term}%"
    rows = conn.execute(
        """
        SELECT path, title, content FROM notes_fts
        WHERE owner = ? AND (title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\')
        ORDER BY path
        LIMIT ? OFFSET ?
        """,
        (owner, pattern, pattern, limit + 1, offset),
    ).fetchall()
    has_more = len(rows) > limit
    return {
        "results": [
            {
                "path": row["path"],
                "title": row["title"],
                "snippet": _highlight(row["content"] or "", term),
            }
            for row in rows[:limit]
        ],
        "has_more": has_more,
    }


def _highlight(content: str, term: str, radius: int = 40) -> str:
    """Take a short excerpt around the term, escape HTML first, then add <mark>."""
    lowered = content.lower()
    needle = term.lower()
    index = lowered.find(needle)
    if index < 0:
        excerpt = content[: radius * 2]
    else:
        start = max(0, index - radius)
        end = min(len(content), index + len(term) + radius)
        excerpt = (
            ("…" if start > 0 else "") + content[start:end] + ("…" if end < len(content) else "")
        )

    escaped = html.escape(excerpt, quote=False)
    escaped_term = html.escape(term, quote=False)
    if not escaped_term:
        return escaped
    pattern = re.compile(re.escape(escaped_term), re.IGNORECASE)
    return pattern.sub(lambda match: f"<mark>{match.group(0)}</mark>", escaped)
