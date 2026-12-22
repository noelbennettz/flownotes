"""Note file operations.

Each user owns a root directory (`data/notes/<username>/`) and every public path is
relative to that root. Absolute paths, `..`, control characters, over-long names and
symlinks pointing outside the root are rejected here: resolve_safe_path is the only
place that turns user input into a filesystem path.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import suppress
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

DATA_DIR = Path(
    os.environ.get("FLOWNOTES_DATA") or Path(__file__).resolve().parent.parent / "data"
).resolve()
NOTES_ROOT = DATA_DIR / "notes"
UPLOADS_ROOT = DATA_DIR / "uploads"

NOTE_SUFFIX = ".md"
MAX_NAME_BYTES = 255
MAX_PATH_CHARS = 1024

# Automatic merging starts line-based. A conflicting block of lines is retried character by
# character, so two people editing different sentences of one paragraph still merge. Both
# SequenceMatcher passes can be quadratic in the worst case, and the request runs in a worker
# thread, so very large notes or conflict blocks fall back to keeping both versions.
MERGE_BYTE_LIMIT = 2 * 1024 * 1024
MERGE_LINE_LIMIT = 20000
MERGE_CONFLICT_CHAR_LIMIT = 100000

# The sync poll asks for a note's version every couple of seconds. Hashing the whole file on
# every poll made a large note pay for its full size even when nothing changed, so the last
# stat fingerprint and hash are kept per path; an atomic replace or an external write changes
# inode, size, mtime_ns or ctime_ns and misses the cache. Bounded because accounts come and go.
META_CACHE_MAX = 1024
_meta_cache: dict[str, tuple[tuple[int, int, int, int, int], str]] = {}

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")


class PathError(ValueError):
    """Invalid path or user name."""


class NoteConflict(ValueError):
    """The file changed after the client read it; carries the version now on disk."""

    def __init__(self, current_version: str):
        super().__init__("This note changed on another device")
        self.current_version = current_version


# Compare-then-replace has to be atomic, or two writers can both pass the check.
# The app runs as a single process (uvicorn without workers), so a process lock is enough.
_WRITE_LOCK = threading.RLock()


def ensure_dirs() -> None:
    for path in (NOTES_ROOT, UPLOADS_ROOT):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)


def sanitize_username(value: str) -> str:
    """The user name doubles as a directory name, so keep it to a safe character set."""
    username = (value or "").strip().lower()
    if not _USERNAME.match(username):
        raise PathError(
            "User names must be 2-32 lowercase letters, digits, '.', '_' or '-', starting with a letter or digit"
        )
    return username


def user_root(username: str) -> Path:
    username = sanitize_username(username)
    root = (NOTES_ROOT / username).resolve()
    if NOTES_ROOT.resolve() not in root.parents:
        raise PathError("User directory escapes the notes root")
    return root


def user_uploads(username: str) -> Path:
    username = sanitize_username(username)
    root = (UPLOADS_ROOT / username).resolve()
    if UPLOADS_ROOT.resolve() not in root.parents:
        raise PathError("Upload directory escapes the root")
    return root


def _check_component(part: str) -> None:
    if part in ("", ".", ".."):
        raise PathError("Invalid file name")
    if _CONTROL_CHARS.search(part):
        raise PathError("File names must not contain newlines or control characters")
    if len(part.encode("utf-8")) > MAX_NAME_BYTES:
        raise PathError("File or folder name too long (255 bytes max)")


def _reject_hidden(candidate: str) -> None:
    """Dot names are reserved: `.trash/`, `.welcome-seeded` and `.session-secret` live there."""
    if any(part.startswith(".") for part in candidate.split("/")):
        raise PathError("Names starting with a dot are reserved")


def resolve_safe_path(
    rel_path: str, *, root: Path, must_exist: bool = False, allow_root: bool = False
) -> Path:
    raw = "" if rel_path is None else str(rel_path)
    if "\x00" in raw:
        raise PathError("Path contains invalid characters")
    raw = raw.strip().replace("\\", "/")
    if len(raw) > MAX_PATH_CHARS:
        raise PathError("Path too long")
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise PathError("Absolute paths are not allowed")

    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise PathError("Directory traversal is not allowed")
    if not parts and not allow_root:
        raise PathError("Path must not be empty")
    for part in parts:
        _check_component(part)

    base = root.resolve()
    target = base.joinpath(*parts).resolve()
    if target != base and base not in target.parents:
        raise PathError("Path escapes the notes directory")
    if must_exist and not target.exists():
        raise FileNotFoundError(f"Not found: {raw}")
    return target


def _rel_of(path: Path, root: Path) -> str:
    return path.relative_to(root.resolve()).as_posix()


def _is_note_name(name: str) -> bool:
    return name.endswith(NOTE_SUFFIX) and not name.startswith(".")


def is_displayable_name(name: str) -> bool:
    """Names with control characters cannot be opened from the UI (and are rejected on create), so treat them as absent."""
    return not _CONTROL_CHARS.search(name)


def _scan(folder: Path, prefix: str) -> list[dict]:
    """Walk one folder level; ``prefix`` is the folder's path relative to the user root.

    The relative path is assembled from the parent's instead of being recomputed with
    Path.resolve()/relative_to() per entry: those two calls were 80% of the time a
    folder with a few hundred notes took to render. Only the type is needed, and scandir
    answers that from the directory entry, so nothing is stat()ed here.
    """
    dirs: list[dict] = []
    files: list[dict] = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return []

    for entry in entries:
        # Skip hidden files and symlinks: a symlink may point at someone else's directory.
        if entry.name.startswith(".") or not is_displayable_name(entry.name) or entry.is_symlink():
            continue
        relative = f"{prefix}/{entry.name}" if prefix else entry.name
        try:
            if entry.is_dir(follow_symlinks=False):
                dirs.append(
                    {
                        "name": entry.name,
                        "path": relative,
                        "type": "folder",
                        "children": _scan(Path(entry.path), relative),
                    }
                )
            elif entry.is_file(follow_symlinks=False) and _is_note_name(entry.name):
                files.append({"name": entry.name, "path": relative, "type": "file"})
        except OSError:
            continue

    dirs.sort(key=lambda node: node["name"].lower())
    files.sort(key=lambda node: node["name"].lower())
    return dirs + files


def get_tree(root: Path) -> list[dict]:
    """Recursive tree: folders first, siblings sorted by name."""
    if not root.exists():
        return []
    return _scan(root, "")


def tree_stamp(root: Path) -> str:
    """Fingerprint of the tree's shape, without touching a single note.

    A folder's mtime changes whenever an entry inside it is created, renamed or deleted, and
    the note/dir counts catch the case where two changes land inside the same mtime tick. Two
    equal stamps mean the tree a caller cached earlier is still the tree on disk; a note that
    is only edited (same name, same place) is correctly not a difference here.
    """
    digest = hashlib.sha256()
    stack: list[tuple[Path, str]] = [(root, "")]
    parts: list[str] = []
    while stack:
        folder, prefix = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        dirs = notes = 0
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            if not is_displayable_name(entry.name):
                continue
            if entry.is_dir(follow_symlinks=False):
                dirs += 1
                relative = f"{prefix}/{entry.name}" if prefix else entry.name
                stack.append((Path(entry.path), relative))
            elif _is_note_name(entry.name):
                notes += 1
        try:
            mtime = folder.stat().st_mtime_ns
        except OSError:
            mtime = 0
        parts.append(f"{prefix}\0{mtime}\0{dirs}\0{notes}")
    for part in sorted(parts):
        digest.update(part.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def list_note_paths(root: Path) -> list[str]:
    """Relative paths of every .md file; skips hidden entries and symlinks, matching get_tree."""
    return sorted(relative for relative, _mtime, _size in iter_note_stats(root))


def iter_note_stats(root: Path) -> list[tuple[str, float, int]]:
    """(relative path, mtime, size) for every note, in one scandir walk.

    The index sync used to call Path.rglob() and then build and resolve a Path per hit;
    the directory listing from scandir already carries the type and stat, so one walk
    covers what rglob plus per-file stat did in three separate passes.
    """
    if not root.exists():
        return []
    found: list[tuple[str, float, int]] = []
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        folder, prefix = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            if not is_displayable_name(entry.name):
                continue
            relative = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append((Path(entry.path), relative))
                elif entry.is_file(follow_symlinks=False) and _is_note_name(entry.name):
                    stat = entry.stat(follow_symlinks=False)
                    found.append((relative, stat.st_mtime, stat.st_size))
            except OSError:
                continue
    return found


def normalize_note_path(rel_path: str) -> str:
    candidate = (rel_path or "").strip().replace("\\", "/").strip("/")
    if not candidate:
        raise PathError("Note path must not be empty")
    _reject_hidden(candidate)
    if not candidate.endswith(NOTE_SUFFIX):
        candidate = f"{candidate}{NOTE_SUFFIX}"
    return candidate


def normalize_folder_path(rel_path: str) -> str:
    candidate = (rel_path or "").strip().replace("\\", "/").strip("/")
    if not candidate:
        raise PathError("Folder path must not be empty")
    _reject_hidden(candidate)
    return candidate


def _note_version(path: Path) -> str:
    """Content hash used as the optimistic-concurrency token."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_note(root: Path, rel_path: str) -> tuple[str, str]:
    """Return (content, version); the version is what a later save must quote."""
    path = resolve_safe_path(rel_path, root=root, must_exist=True)
    if not path.is_file():
        raise PathError("Not a file")
    data = path.read_bytes()
    return data.decode("utf-8", errors="replace"), hashlib.sha256(data).hexdigest()


def _stat_signature(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)


def note_meta(root: Path, rel_path: str) -> dict:
    """Cheap check for “did this note change elsewhere?” without sending the content."""
    path = resolve_safe_path(rel_path, root=root, must_exist=True)
    if not path.is_file():
        raise PathError("Not a note file")
    stat = path.stat()
    key = str(path)
    signature = _stat_signature(stat)
    cached = _meta_cache.get(key)
    if cached is not None and cached[0] == signature:
        version = cached[1]
    else:
        # One open handle gives a consistent (bytes, stat) pair even if a writer replaces
        # the path while this read is in progress.
        with open(path, "rb") as handle:
            handle_stat = os.fstat(handle.fileno())
            data = handle.read()
        signature = _stat_signature(handle_stat)
        version = hashlib.sha256(data).hexdigest()
        if key not in _meta_cache and len(_meta_cache) >= META_CACHE_MAX:
            _meta_cache.pop(next(iter(_meta_cache)))
        _meta_cache[key] = (signature, version)
        stat = handle_stat
    return {
        "version": version,
        "mtime": int(stat.st_mtime),
        "size": stat.st_size,
    }


def _write_temp(path: Path, data: bytes) -> str:
    handle, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=NOTE_SUFFIX)
    try:
        with os.fdopen(handle, "wb") as tmp_file:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return tmp_name


def write_note(
    root: Path,
    rel_path: str,
    content: str,
    *,
    base_version: str | None = None,
    create_only: bool = False,
    must_exist: bool = False,
) -> tuple[str, str]:
    """Create or replace a note and return (normalized path, new version).

    ``base_version`` turns the write into an optimistic-concurrency update: the write is
    refused with NoteConflict when the file no longer has that version. ``create_only``
    fails if the note already exists, and ``must_exist`` refuses to create a new one.
    The compare, the atomic replace and the version all happen under one lock.
    """
    normalized = normalize_note_path(rel_path)
    path = resolve_safe_path(normalized, root=root)
    data = content.encode("utf-8")
    version = hashlib.sha256(data).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    with _WRITE_LOCK:
        existing = path.is_file()
        if create_only and path.exists():
            raise FileExistsError(f"{normalized} already exists")
        if must_exist and not existing:
            raise FileNotFoundError(f"Not found: {normalized}")
        if base_version is not None:
            if not existing:
                raise FileNotFoundError(f"Not found: {normalized}")
            current = _note_version(path)
            if current != base_version:
                raise NoteConflict(current)

        tmp_name = _write_temp(path, data)
        try:
            if create_only:
                # link() fails atomically if another writer created the file meanwhile.
                try:
                    os.link(tmp_name, path)
                except FileExistsError:
                    raise
                except OSError:
                    # Filesystems without hard links: fall back to an exclusive create.
                    with open(path, "xb") as target:
                        target.write(data)
            else:
                os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return normalized, version


def _changes(base: list[str], other: list[str]) -> list[tuple[int, int, list[str]]]:
    """Edits that turn *base* into *other*: (start, end, text); insertions have start == end."""
    changes: list[tuple[int, int, list[str]]] = []
    matcher = SequenceMatcher(None, base, other, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        changes.append((i1, i2, other[j1:j2]))
    return changes


def _apply_changes(base: list[str], start: int, end: int, changes: list[tuple]) -> str:
    """Apply one side's changes inside base[start:end] and return the resulting text."""
    out: list[str] = []
    pos = start
    for change_start, change_end, text in changes:
        out.extend(base[pos:change_start])
        out.extend(text)
        pos = change_end
    out.extend(base[pos:end])
    return "".join(out)


def _merge_chars(base: str, mine: str, theirs: str) -> str | None:
    """Character-level three-way merge for one conflicting line block; None means overlap."""
    if max(len(base), len(mine), len(theirs)) > MERGE_CONFLICT_CHAR_LIMIT:
        return None
    merged = _merge_sequences(list(base), list(mine), list(theirs), None)
    return None if merged is None else "".join(merged)


def _merge_sequences(
    base: list[str],
    mine: list[str],
    theirs: list[str],
    refine: Callable[[str, str, str], str | None] | None,
) -> list[str] | None:
    """Three-way merge of token lists; *refine* retries one conflicting block at finer grain."""
    mine_changes = _changes(base, mine)
    theirs_changes = _changes(base, theirs)
    merged: list[str] = []
    pos = mi = ti = 0
    total = len(base)

    while pos <= total:
        m_next = mine_changes[mi] if mi < len(mine_changes) else None
        t_next = theirs_changes[ti] if ti < len(theirs_changes) else None

        starts = [change[0] for change in (m_next, t_next) if change is not None]
        if starts and pos < min(starts):
            # Copy the base tokens both sides left alone.
            stop = min(starts)
            merged.extend(base[pos:stop])
            pos = stop
            continue

        if m_next is not None and t_next is not None:
            m_start, m_end, m_text = m_next
            t_start, t_end, t_text = t_next
            if m_start == t_start:
                if m_text == t_text:
                    merged.extend(m_text)
                    pos = max(m_end, t_end)
                    mi += 1
                    ti += 1
                    continue
            else:
                if m_start < t_start:
                    if m_end <= t_start:
                        merged.extend(m_text)
                        pos = m_end
                        mi += 1
                        continue
                elif t_end <= m_start:
                    merged.extend(t_text)
                    pos = t_end
                    ti += 1
                    continue

            # The two changes overlap in this block. A finer-grained refine pass can still
            # place both edits; without one (or when it also conflicts) give up.
            if refine is None:
                return None
            start = min(m_start, t_start)
            end = max(m_end, t_end)
            if start < end:
                # Pull in every later change that touches the block until the bounds settle.
                m_stop, t_stop = mi, ti
                changed = True
                while changed:
                    changed = False
                    while m_stop < len(mine_changes) and mine_changes[m_stop][0] < end:
                        if mine_changes[m_stop][1] > end:
                            end = mine_changes[m_stop][1]
                            changed = True
                        m_stop += 1
                    while t_stop < len(theirs_changes) and theirs_changes[t_stop][0] < end:
                        if theirs_changes[t_stop][1] > end:
                            end = theirs_changes[t_stop][1]
                            changed = True
                        t_stop += 1
            else:
                # Two insertions at the same token: refine the empty base with both texts.
                m_stop, t_stop = mi + 1, ti + 1
            base_text = "".join(base[start:end])
            mine_text = _apply_changes(base, start, end, mine_changes[mi:m_stop])
            theirs_text = _apply_changes(base, start, end, theirs_changes[ti:t_stop])
            resolved = refine(base_text, mine_text, theirs_text)
            if resolved is None:
                return None
            merged.append(resolved)
            pos = end
            mi, ti = m_stop, t_stop
            continue

        if m_next is not None:
            merged.extend(m_next[2])
            pos = m_next[1]
            mi += 1
            continue
        if t_next is not None:
            merged.extend(t_next[2])
            pos = t_next[1]
            ti += 1
            continue

        merged.extend(base[pos:])
        break

    return merged


def merge_notes(base: str, mine: str, theirs: str) -> str | None:
    """Three-way merge; None means both sides changed the same characters differently.

    Lines are merged first, so block-level edits stay whole and cheap. When both sides changed
    the same lines, only that conflicting block is retried character by character, which keeps
    edits to different sentences of one paragraph together. Identical edits and deletions merge
    cleanly; two devices inserting different text at the same spot still conflict. Line endings,
    BOMs and a missing final newline are preserved by the line pass.
    """
    if max(len(base), len(mine), len(theirs)) > MERGE_BYTE_LIMIT:
        return None
    base_lines = base.splitlines(keepends=True)
    mine_lines = mine.splitlines(keepends=True)
    theirs_lines = theirs.splitlines(keepends=True)
    if max(len(base_lines), len(mine_lines), len(theirs_lines)) > MERGE_LINE_LIMIT:
        return None
    merged = _merge_sequences(base_lines, mine_lines, theirs_lines, _merge_chars)
    return None if merged is None else "".join(merged)


def _conflict_name(name: str, stamp: str, counter: int) -> str:
    """Sibling name for a kept copy, kept inside the 255-byte component limit."""
    stem = name[: -len(NOTE_SUFFIX)] if name.endswith(NOTE_SUFFIX) else name
    suffix = f" (conflict {stamp})" + (f"-{counter}" if counter > 1 else "")
    budget = MAX_NAME_BYTES - len(f"{suffix}{NOTE_SUFFIX}".encode("utf-8"))
    stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
    return f"{stem}{suffix}{NOTE_SUFFIX}"


def _write_conflict_copy(root: Path, normalized: str, content: str) -> tuple[str, str]:
    """Store one side of a concurrent edit as a sibling note; never replaces an existing file."""
    parent, _, name = normalized.rpartition("/")
    stamp = f"{datetime.now():%Y-%m-%d %H-%M-%S}"
    last_error: Exception | None = None
    for counter in range(1, 101):
        candidate = _conflict_name(name, stamp, counter)
        if parent:
            candidate = f"{parent}/{candidate}"
        try:
            return write_note(root, candidate, content, create_only=True)
        except FileExistsError as exc:
            last_error = exc
    raise FileExistsError("Could not find a free name for the conflict copy") from last_error


def _replace_atomically(path: Path, data: bytes) -> None:
    tmp_name = _write_temp(path, data)
    try:
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def merge_save(
    root: Path,
    rel_path: str,
    content: str,
    *,
    base_version: str,
    base_content: str,
) -> dict:
    """Save with automatic three-way merge when the file moved on since the client read it.

    ``base_content`` is the text the client last read. When it hashes to ``base_version`` the
    server can merge safely; when it does not (a stale or lossy copy, e.g. a file that is not
    valid UTF-8) merging would be a guess, so both versions are kept instead of overwriting.
    Everything happens under the write lock, so no third writer can slip between the compare
    and the replace.

    Returns the note's new state. When both sides touched the same lines, the caller's text is
    kept as a sibling “(conflict …)” note instead of being discarded, and the note itself keeps
    the version that was already on disk. ``missing`` means the note was renamed or deleted
    before this save landed; the text is kept as a copy so nothing is lost.
    """
    normalized = normalize_note_path(rel_path)
    path = resolve_safe_path(normalized, root=root)
    mine = content.encode("utf-8")
    # The base text is only trusted for merging when it hashes to the version the client quotes.
    base_is_verified = hashlib.sha256(base_content.encode("utf-8")).hexdigest() == base_version

    with _WRITE_LOCK:
        if not path.is_file():
            copy_rel, copy_version = _write_conflict_copy(root, normalized, content)
            return {
                "path": normalized,
                "version": None,
                "content": content,
                "merged": False,
                "missing": True,
                "conflict_copy": copy_rel,
                "conflict_copy_version": copy_version,
            }

        current = path.read_bytes()
        current_version = hashlib.sha256(current).hexdigest()
        if current_version == base_version:
            # Nobody else wrote in the meantime; keep the plain save path.
            _replace_atomically(path, mine)
            return {
                "path": normalized,
                "version": hashlib.sha256(mine).hexdigest(),
                "content": content,
                "merged": False,
                "missing": False,
            }

        try:
            theirs = current.decode("utf-8")
        except UnicodeDecodeError:
            # Never rewrite a file we cannot round-trip; keep both versions instead.
            theirs = None

        merged_text = (
            merge_notes(base_content, content, theirs)
            if base_is_verified and theirs is not None
            else None
        )
        if merged_text is None:
            copy_rel, copy_version = _write_conflict_copy(root, normalized, content)
            return {
                "path": normalized,
                "version": current_version,
                "content": (
                    theirs if theirs is not None else current.decode("utf-8", errors="replace")
                ),
                "merged": False,
                "missing": False,
                "conflict_copy": copy_rel,
                "conflict_copy_version": copy_version,
            }

        merged_bytes = merged_text.encode("utf-8")
        merged_version = hashlib.sha256(merged_bytes).hexdigest()
        if merged_version != current_version:
            # Identical edits on both devices already produced this text; skip the write so the
            # file (and its mtime, which drives the index) does not churn for nothing.
            _replace_atomically(path, merged_bytes)
        return {
            "path": normalized,
            "version": merged_version,
            "content": merged_text,
            "merged": True,
            "missing": False,
        }


def create_folder(root: Path, rel_path: str) -> str:
    normalized = normalize_folder_path(rel_path)
    path = resolve_safe_path(normalized, root=root)
    if path.exists():
        raise FileExistsError(f"{normalized} already exists")
    path.mkdir(parents=True, exist_ok=False, mode=0o700)
    return normalized


def rename_path(root: Path, old_path: str, new_path: str) -> tuple[str, str]:
    """Rename or move; the same path (or a case-only change) succeeds as a no-op."""
    source = resolve_safe_path(old_path, root=root, must_exist=True)
    target_rel = (
        normalize_note_path(new_path) if source.is_file() else normalize_folder_path(new_path)
    )
    target = resolve_safe_path(target_rel, root=root)
    old_rel = _rel_of(source, root)
    if source == target:
        return old_rel, old_rel
    if target.exists():
        raise FileExistsError(f"{target_rel} already exists")
    if source.is_dir() and source in target.parents:
        raise PathError("Cannot move a folder into itself")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.rename(source, target)
    return old_rel, _rel_of(target, root)


TRASH_NAME = ".trash"
TRASH_STAMP_FORMAT = "%Y%m%d-%H%M%S"
_STAMP_RE = re.compile(r"^\d{8}-\d{6}(?:-\d+)?$")


def trash_root(root: Path) -> Path:
    return root / TRASH_NAME


def _stamp_time(name: str) -> float | None:
    """Deletion time from the folder name; the name is written once and never touched again."""
    try:
        return time.mktime(time.strptime(name[:15], TRASH_STAMP_FORMAT))
    except (ValueError, OverflowError):
        return None


def _numeric_suffix(parent: Path, name: str) -> Path:
    """First unused `name`, `name-2`, `name-3` … in `parent`."""
    candidate = parent / name
    index = 2
    while candidate.exists():
        candidate = parent / f"{name}-{index}"
        index += 1
    return candidate


def _prune_empty_dirs(folder: Path, stop: Path) -> None:
    """Remove the now-empty directories between a removed file and the stamp root."""
    while folder != stop and stop in folder.parents:
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def move_to_trash(root: Path, rel_path: str) -> dict[str, str]:
    """Move a note or a whole folder under `.trash/<stamp>/` and say where it went.

    A rename on the same filesystem, so deleting a folder with a thousand notes is instant and
    costs no extra space. `.trash` is a dot directory, which the tree, the index walk and the
    ZIP export all skip by design.
    """
    path = resolve_safe_path(rel_path, root=root, must_exist=True)
    relative = _rel_of(path, root)
    base = trash_root(root)
    base.mkdir(mode=0o700, exist_ok=True)
    stamp_dir = _numeric_suffix(base, time.strftime(TRASH_STAMP_FORMAT))
    stamp_dir.mkdir(mode=0o700)
    target = stamp_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.rename(path, target)
    return {"stamp": stamp_dir.name, "path": relative}


def list_trash(root: Path) -> list[dict]:
    """Every note currently in the trash, newest deletion first."""
    base = trash_root(root)
    if not base.is_dir():
        return []
    entries: list[dict] = []
    for stamp_dir in base.iterdir():
        if not stamp_dir.is_dir() or not _STAMP_RE.match(stamp_dir.name):
            continue
        deleted_at = _stamp_time(stamp_dir.name)
        if deleted_at is None:
            try:
                deleted_at = stamp_dir.stat().st_mtime
            except OSError:
                continue
        for item in stamp_dir.rglob("*"):
            if not item.is_file():
                continue
            try:
                size = item.stat().st_size
            except OSError:
                continue
            entries.append(
                {
                    "stamp": stamp_dir.name,
                    "path": item.relative_to(stamp_dir).as_posix(),
                    "deleted_at": int(deleted_at),
                    "size": size,
                }
            )
    entries.sort(key=lambda entry: (entry["deleted_at"], entry["path"]), reverse=True)
    return entries


def _stamp_dir(root: Path, stamp: str) -> Path:
    if not _STAMP_RE.match(stamp or ""):
        raise PathError("Invalid trash entry")
    return trash_root(root) / stamp


def restore_from_trash(root: Path, stamp: str, rel_path: str) -> str:
    """Put one trashed note back; a name that has been taken again gets a `-2` suffix."""
    stamp_dir = _stamp_dir(root, stamp)
    source = resolve_safe_path(
        f"{TRASH_NAME}/{stamp_dir.name}/{rel_path}", root=root, must_exist=True
    )
    if not source.is_file():
        raise PathError("Not a note")
    relative = source.relative_to(stamp_dir.resolve()).as_posix()
    preferred = resolve_safe_path(relative, root=root)
    target = preferred
    index = 2
    while target.exists():
        target = preferred.with_name(f"{preferred.stem}-{index}{preferred.suffix}")
        index += 1
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.rename(source, target)
    _prune_empty_dirs(source.parent, stamp_dir)
    with suppress(OSError):
        stamp_dir.rmdir()
    return _rel_of(target, root)


def delete_trash_entry(root: Path, stamp: str, rel_path: str | None = None) -> None:
    """Delete one entry for good, or the whole stamp folder when `rel_path` is empty."""
    stamp_dir = _stamp_dir(root, stamp)
    if not stamp_dir.is_dir():
        raise FileNotFoundError(f"Not found: {stamp}")
    if rel_path:
        target = resolve_safe_path(
            f"{TRASH_NAME}/{stamp_dir.name}/{rel_path}", root=root, must_exist=True
        )
        target.unlink()
        _prune_empty_dirs(target.parent, stamp_dir)
        with suppress(OSError):
            stamp_dir.rmdir()
        return
    shutil.rmtree(stamp_dir)


def empty_trash(root: Path) -> int:
    """Delete every trash folder for this account; returns how many folders went."""
    base = trash_root(root)
    if not base.is_dir():
        return 0
    removed = 0
    for stamp_dir in list(base.iterdir()):
        if stamp_dir.is_dir() and _STAMP_RE.match(stamp_dir.name):
            shutil.rmtree(stamp_dir, ignore_errors=True)
            removed += 1
    return removed


def expired_trash_folders(root: Path, keep_days: int, now: float | None = None) -> list[Path]:
    """Trash folders past the retention period; empty when retention is off."""
    if keep_days <= 0:
        return []
    base = trash_root(root)
    if not base.is_dir():
        return []
    cutoff = (now if now is not None else time.time()) - keep_days * 86400
    expired: list[Path] = []
    for stamp_dir in base.iterdir():
        if not stamp_dir.is_dir() or not _STAMP_RE.match(stamp_dir.name):
            continue
        deleted_at = _stamp_time(stamp_dir.name)
        if deleted_at is None:
            try:
                deleted_at = stamp_dir.stat().st_mtime
            except OSError:
                continue
        if deleted_at < cutoff:
            expired.append(stamp_dir)
    return expired


def purge_trash(root: Path, keep_days: int, now: float | None = None) -> int:
    """Delete trash folders older than `keep_days`; 0 (or less) keeps them forever."""
    expired = expired_trash_folders(root, keep_days, now)
    for stamp_dir in expired:
        shutil.rmtree(stamp_dir, ignore_errors=True)
    return len(expired)


def uploads_bytes(username: str) -> int:
    """Total size of an account's uploads; only read when a quota is configured."""
    folder = user_uploads(username)
    if not folder.is_dir():
        return 0
    total = 0
    try:
        for entry in os.scandir(folder):
            if entry.is_file(follow_symlinks=False):
                total += entry.stat().st_size
    except OSError:
        return total
    return total


# `/uploads/<account>/<name>` and the legacy `/uploads/<name>` both end in the file name.
_UPLOAD_REFERENCE = re.compile(r"/uploads/(?:[a-z0-9][a-z0-9._-]{1,31}/)?([A-Za-z0-9._-]+)")


def referenced_uploads(username: str) -> set[str]:
    """File names that some note still points at; a note deleted with the trash can drop one."""
    root = user_root(username)
    names: set[str] = set()
    for relative, _mtime, _size in iter_note_stats(root):
        try:
            content = resolve_safe_path(relative, root=root, must_exist=True).read_text(
                encoding="utf-8", errors="ignore"
            )
        except (OSError, PathError):
            continue
        names.update(_UPLOAD_REFERENCE.findall(content))
    return names


def gc_uploads(username: str, *, dry_run: bool = True) -> dict:
    """Find uploads no note references any more; deleting them is what fills the disk back up.

    Matching is by file name, which is unique (a timestamp plus random suffix), so an image
    shared by two notes is kept as long as either still mentions it.
    """
    folder = user_uploads(username)
    result = {"removed": [], "freed": 0, "referenced": 0}
    if not folder.is_dir():
        return result
    referenced = referenced_uploads(username)
    result["referenced"] = len(referenced)
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return result
    for entry in entries:
        if not entry.is_file(follow_symlinks=False) or entry.name.startswith("."):
            continue
        if entry.name in referenced:
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            continue
        result["removed"].append(entry.name)
        result["freed"] += size
        if not dry_run:
            with suppress(OSError):
                os.unlink(entry.path)
    return result


def delete_path(root: Path, rel_path: str) -> dict[str, str]:
    """Delete through the trash, so an accidental click is recoverable."""
    return move_to_trash(root, rel_path)
