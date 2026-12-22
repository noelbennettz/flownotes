"""Unit checks for three-way note merging (`file_ops.merge_notes`).

The line pass keeps block edits whole; a conflicting block is retried character by character
so two people editing different sentences of one paragraph merge instead of producing a
conflict copy. True overlaps must still return None.
"""

import hashlib
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("FLOWNOTES_REPO") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(REPO))
os.environ.setdefault("FLOWNOTES_DATA", str(HERE / "data-merge"))

from app import file_ops  # noqa: E402

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def merged(base, mine, theirs, expected):
    result = file_ops.merge_notes(base, mine, theirs)
    reverse = file_ops.merge_notes(base, theirs, mine)
    check(
        "merge: " + repr(mine) + " + " + repr(theirs),
        result == expected and reverse == expected,
        f"{result!r} / reverse {reverse!r}",
    )


def conflicted(base, mine, theirs):
    result = file_ops.merge_notes(base, mine, theirs)
    reverse = file_ops.merge_notes(base, theirs, mine)
    check(
        "conflict: " + repr(mine) + " vs " + repr(theirs),
        result is None and reverse is None,
        f"{result!r} / reverse {reverse!r}",
    )


def check_note_meta_cache():
    root = HERE / "data-merge" / "meta-root"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    path = root / "note.md"
    path.write_text("abcd\n", encoding="utf-8")
    first = file_ops.note_meta(root, "note.md")
    check("note meta hashes the file", first["version"] == hashlib.sha256(b"abcd\n").hexdigest())
    same = file_ops.note_meta(root, "note.md")
    check("an unchanged file reuses the cached version", same == first, f"{first} vs {same}")

    # Same length, different bytes; mtime/ctime move so the cache has to miss.
    path.write_text("abce\n", encoding="utf-8")
    changed = file_ops.note_meta(root, "note.md")
    check(
        "a same-size edit changes the version",
        changed["version"] == hashlib.sha256(b"abce\n").hexdigest() != first["version"],
        str(changed),
    )

    # Atomic replace (what write_note does) changes the inode; restore the old bytes.
    temp = root / ".tmp-note.md"
    temp.write_text("abcd\n", encoding="utf-8")
    os.replace(temp, path)
    replaced = file_ops.note_meta(root, "note.md")
    check(
        "an atomic replace is not mistaken for the cached file",
        replaced["version"] == first["version"] != changed["version"],
        str(replaced),
    )
    path.unlink()
    try:
        file_ops.note_meta(root, "note.md")
        missing = False
    except FileNotFoundError:
        missing = True
    check("a deleted note is missing from meta", missing)
    shutil.rmtree(HERE / "data-merge")


def main():
    merged("a\nb\nc\n", "A\nb\nc\n", "a\nb\nC\n", "A\nb\nC\n")
    merged("a\nb\nc\n", "a\nb\nc\n", "a\nB\nc\n", "a\nB\nc\n")
    merged("a\nb\n", "a\nb\n", "a\nb\n", "a\nb\n")
    merged("same\n", "same!\n", "same!\n", "same!\n")
    merged("a\nb\n", "a\nb\nx\n", "x\na\nb\n", "x\na\nb\nx\n")

    # The couple scenario: one paragraph, two people editing different sentences.
    base = "# Plan\n\nWe leave on Friday and return on Sunday.\n"
    merged(
        base,
        "# Plan\n\nWe leave on Thursday and return on Sunday.\n",
        "# Plan\n\nWe leave on Friday and return on Monday.\n",
        "# Plan\n\nWe leave on Thursday and return on Monday.\n",
    )
    merged(
        "Hello world. How are you?\n",
        "Hi world. How are you?\n",
        "Hello world. What are you?\n",
        "Hi world. What are you?\n",
    )
    merged("abc def ghi\n", "abc XXX ghi\n", "abc def YYY\n", "abc XXX YYY\n")
    merged("abcdef\n", "ABcdef\n", "abCDef\n", "ABCDef\n")
    merged(
        "你好世界。今天如何？\n",
        "您好世界。今天如何？\n",
        "你好世界。今日如何？\n",
        "您好世界。今日如何？\n",
    )
    merged("emoji 😀 here\n", "emoji 😎 here\n", "emoji 😀 there\n", "emoji 😎 there\n")

    # Line-level structure and endings survive the character pass.
    merged("line1\r\nline2\r\n", "LINE1\r\nline2\r\n", "line1\r\nLINE2\r\n", "LINE1\r\nLINE2\r\n")
    merged("abc\n", "abc\n", "abc", "abc")
    merged(
        "\ufeff# T\n\none two\n",
        "\ufeff# T\n\nONE two\n",
        "\ufeff# T\n\none TWO\n",
        "\ufeff# T\n\nONE TWO\n",
    )
    merged(
        "one\ntwo\nthree\n",
        "one\ntwo\nthree\nfour\n",
        "zero\none\ntwo\nthree\n",
        "zero\none\ntwo\nthree\nfour\n",
    )

    # Conflict blocks can span several lines and still refine inside each line.
    base = "a\nleft one right\nmiddle\nleft two right\nz\n"
    merged(
        base,
        "a\nLEFT ONE right\nmiddle\nLEFT TWO right\nz\n",
        "a\nleft one RIGHT\nmiddle\nleft two RIGHT\nz\n",
        "a\nLEFT ONE RIGHT\nmiddle\nLEFT TWO RIGHT\nz\n",
    )

    # True overlaps and ambiguous same-spot insertions keep the conflict copy path.
    conflicted("Hello world.\n", "Hello there.\n", "Hello earth.\n")
    conflicted("Hello\n", "Hello mine\n", "Hello theirs\n")
    conflicted("aXb\n", "a1b\n", "a2b\n")
    conflicted("same start\n", "mine same\n", "theirs same\n")
    conflicted("keep\n", "keep\nA\n", "keep\nB\n")
    conflicted("line\n", "", "LINE\n")
    merged("line\n", "line\n", "line\nAB\n", "line\nAB\n")

    # Adjacent edits inside one word merge; same-character replacement does not.
    merged("abcd\n", "Xbcd\n", "aYcd\n", "XYcd\n")
    conflicted("abcd\n", "Xbcd\n", "Zbcd\n")

    # Oversized conflict blocks fall back instead of running a quadratic comparison.
    saved = file_ops.MERGE_CONFLICT_CHAR_LIMIT
    try:
        file_ops.MERGE_CONFLICT_CHAR_LIMIT = 5
        conflicted("one two three\n", "ONE two three\n", "one two THREE\n")
    finally:
        file_ops.MERGE_CONFLICT_CHAR_LIMIT = saved

    check_note_meta_cache()

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all checks passed")


if __name__ == "__main__":
    main()
