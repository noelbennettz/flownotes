"""Table and code-block corpus: does a note survive opening + one keystroke + autosave?

Every case is written to disk by the API (so the source is exactly what a person or another
tool produced), opened in the real editor, edited by one character at the end, and then read
back. The saved text is compared against the source with an independent cell splitter, so a
shifted column or a swallowed pipe shows up even when the formatting is legitimately
normalised (GFM allows rows without the outer pipes; the editor always writes them).
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_check import CDP, Http, PROFILE, HERE, HOST, REPO, wait_port, require_chrome  # noqa: E402

DATA = HERE / "data-corpus"
PORT = 8121
DEBUG_PORT = 9344

CASES = {
    "pipes in cells": "| expr | shell |\n| --- | --- |\n| a \\|\\| b | ls \\| grep x |",
    "code span with pipe": "| code | note |\n| --- | --- |\n| `a\\|b` | bitwise or |",
    "comparison operators": "| check | value |\n| --- | --- |\n| x < y | a > b |\n| a && b | 100% |",
    "backticks and dollars": "| cmd | out |\n| --- | --- |\n| `echo $PATH` | `/usr/bin` |",
    "alignment": "| left | centre | right |\n| :--- | :---: | ---: |\n| a | b | c |",
    "ten columns": "| "
    + " | ".join(f"c{i}" for i in range(10))
    + " |\n| "
    + " | ".join("---" for _ in range(10))
    + " |\n| "
    + " | ".join(str(i) for i in range(10))
    + " |",
    "inline markdown": "| a | b |\n| --- | --- |\n| **bold** | *italic* |\n| ~~gone~~ | `code` |",
    "money and emoji": "| item | cost |\n| --- | --- |\n| coffee ☕ | $3.50 |\n| lunch | 12 € |",
    "empty cells": "| a | b | c |\n| --- | --- | --- |\n|  | 2 |  |",
    "header only": "| name | value |\n| --- | --- |",
    "wide text": "| note | detail |\n| --- | --- |\n| " + "long " * 20 + "| 中文內容與標點，。 |",
    "mixed document": "# Report\n\nintro\n\n- one\n- two\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n\n"
    "```python\nprint('x')\n```",
    "rows without outer pipes": "a | b\n--- | ---\n1 | 2",
    "spaced delimiters": "|a|b|\n|:--|--:|\n|1|2|",
    "angle brackets in text": "a < b and c > d\n\nvector<int> and <div>x</div>",
    "ampersands": "Tom & Jerry\n\nR&D and AT&T",
    "angle brackets in a cell": "| expr | note |\n| --- | --- |\n| a < b | vector<int> |",
}

CODE_CASES = {
    "js fence": "```js\nconst answer = 42;\nfunction greet(name) {\n  return `hi ${name}`;\n}\n```",
    "unknown language": "```nosuchlang\nsome text | with pipes\n```",
    "plain fence": "```\nno language here\n```",
}


def split_row(line):
    """Cells of one pipe-table row, honouring `\\|` and code spans."""
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    cells, current, fence = [], "", False
    index = 0
    while index < len(row):
        char = row[index]
        if char == "\\" and index + 1 < len(row) and row[index + 1] == "|":
            current += "|"
            index += 2
            continue
        if char == "`":
            fence = not fence
        if char == "|" and not fence:
            cells.append(current.strip())
            current = ""
            index += 1
            continue
        current += char
        index += 1
    cells.append(current.strip())
    return cells


def text_outside_tables(markdown):
    """Everything that is not a pipe-table line, minus the marker the test types."""
    lines = [line for line in markdown.splitlines() if "|" not in line]
    return "\n".join(line.rstrip("!") for line in lines).strip()


def tables(markdown):
    """Cell matrices for every contiguous pipe table in the text."""
    found, block = [], []
    for line in markdown.splitlines():
        if "|" in line:
            block.append(line)
        elif block:
            found.append(block)
            block = []
    if block:
        found.append(block)
    out = []
    for block in found:
        rows = [split_row(line) for line in block]
        rows = [
            row
            for row in rows
            if not all(cell.replace(":", "").strip("-") == "" and cell for cell in row)
        ]
        out.append(rows)
    return out


def main():
    if not require_chrome():
        return
    if DATA.exists():
        shutil.rmtree(DATA)
    notes = DATA / "notes" / "admin"
    notes.mkdir(parents=True)
    all_cases = {**CASES, **CODE_CASES}
    for index, (_, body) in enumerate(all_cases.items(), start=1):
        (notes / f"case-{index:02d}.md").write_text(f"{body}\n\nend\n", encoding="utf-8")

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
    failures = []
    try:
        assert wait_port(PORT)
        api = Http(PORT)
        api.request("POST", "/api/setup", {"username": "admin", "password": "verify-password"})
        api.request("POST", "/api/resync", {})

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
                "--window-size=1280,800",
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

        for index, (name, body) in enumerate(all_cases.items(), start=1):
            path = f"case-{index:02d}.md"
            cdp.send(
                "Page.navigate", {"url": f"http://{HOST}:{PORT}/?note={urllib.parse.quote(path)}"}
            )
            for _ in range(80):
                try:
                    if cdp.eval("!!document.querySelector('.tiptap')"):
                        break
                except RuntimeError:
                    pass
                time.sleep(0.1)
            time.sleep(0.6)
            cdp.eval("""
                (() => {
                  const editor = document.querySelector('.tiptap');
                  editor.focus();
                  const selection = window.getSelection();
                  selection.selectAllChildren(editor);
                  selection.collapseToEnd();
                  document.execCommand('insertText', false, '!');
                  return 'typed';
                })()
                """)
            time.sleep(1.7)
            status, payload = api.request("GET", "/api/note?path=" + urllib.parse.quote(path))
            saved = json.loads(payload)["content"]
            expected = tables(f"{body}\n\nend\n")
            actual = tables(saved)
            ok = actual == expected and text_outside_tables(
                f"{body}\n\nend"
            ) == text_outside_tables(saved)
            print(("PASS " if ok else "FAIL ") + name)
            # Open the saved note again and type once more: a second save must not move
            # anything, which is what "stable round trip" means for a file on disk.
            cdp.send(
                "Page.navigate", {"url": f"http://{HOST}:{PORT}/?note={urllib.parse.quote(path)}"}
            )
            time.sleep(1.4)
            cdp.eval("""
                (() => {
                  const editor = document.querySelector('.tiptap');
                  editor.focus();
                  const selection = window.getSelection();
                  selection.selectAllChildren(editor);
                  selection.collapseToEnd();
                  document.execCommand('insertText', false, '!');
                  return 'typed';
                })()
                """)
            time.sleep(1.7)
            status, payload = api.request("GET", "/api/note?path=" + urllib.parse.quote(path))
            again = json.loads(payload)["content"]
            if again != saved.replace("end!\n", "end!!\n"):
                ok = False
                failures.append(f"{name} (second save)")
                print(f"  second save changed the file: {json.dumps(again)}")
            if not ok:
                failures.append(name)
                print("  expected:", json.dumps(expected))
                print("  actual  :", json.dumps(actual))
                print("  saved   :", json.dumps(saved))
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
    print("all corpus cases survived")


if __name__ == "__main__":
    main()
