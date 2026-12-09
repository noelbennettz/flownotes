"""Markdown round-trip check for the constructs the editor has to keep intact.

Serves the repo's static files, loads `createEditor` from editor.js in headless Chrome,
feeds it a Markdown source, makes one edit (which is what triggers a full re-serialisation
and, in the app, the 600 ms autosave), and prints the Markdown that would be written back.
No server, no session, no websocket: `--dump-dom` is enough.
"""

import functools
import html
import http.server
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

REPO = Path(os.environ.get("FLOWNOTES_REPO") or Path(__file__).resolve().parent.parent)
HARNESS = REPO / ".harness-link.html"
PORT = 8132

SOURCE = (
    'A [Cline](https://cline.bot "home") link.\n'
    "An autolink <https://example.com>.\n"
    "A bare URL https://example.org/page.\n"
    "A reference [ref][1] link.\n"
    "\n"
    "[1]: https://example.net/ref\n"
    "A footnote reference[^1].\n"
    "A dangerous [x](javascript:alert(1)) link.\n"
    "A note link [other](notes/other.md) stays inside the app.\n"
    "a < b and vector<int>.\n"
)

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>pending</title></head><body>
<div id="host"></div>
<script type="module">
  import { createEditor } from "/static/editor.js";
  const src = %s;
  let out = null;
  const ed = createEditor({ element: document.getElementById("host"), onChange: (md) => (out = md) });
  ed.setMarkdown(src);
  setTimeout(() => {
    // A real DOM edit is what a keystroke looks like to ProseMirror; it re-serialises the doc.
    document.querySelector(".tiptap").focus();
    document.execCommand("insertText", false, "x");
    setTimeout(() => {
      const hrefs = [...document.querySelectorAll(".tiptap a[href]")].map((a) => a.getAttribute("href"));
      document.title = JSON.stringify({ markdown: out, hrefs });
    }, 300);
  }, 200);
</script></body></html>
""" % json.dumps(SOURCE)

failures = []


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def main():
    HARNESS.write_text(PAGE, encoding="utf-8")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(REPO))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        dom = subprocess.run(
            [
                "google-chrome",
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--dump-dom",
                "--virtual-time-budget=6000",
                f"http://127.0.0.1:{PORT}/{HARNESS.name}",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout
    finally:
        server.shutdown()
        HARNESS.unlink(missing_ok=True)

    match = re.search(r"<title>(.*?)</title>", dom, re.S)
    if not match:
        print("no title element; the harness did not run")
        sys.exit(1)
    # The DOM serialiser HTML-escapes the title's text content, so undo that before parsing.
    payload = json.loads(html.unescape(match.group(1)))
    saved = payload["markdown"] or ""
    hrefs = payload["hrefs"] or []
    print("serialised:", json.dumps(saved))
    print("hrefs:", hrefs)

    check("an inline link keeps its destination", "https://cline.bot" in saved, saved)
    check("an inline link keeps its title", 'https://cline.bot "home"' in saved, saved)
    check("an autolink is written back as `<url>`", "<https://example.com>" in saved, saved)
    check("a bare URL is left as plain text", "https://example.org/page" in saved, saved)
    check(
        "a reference link is canonicalised to inline form",
        "[ref](https://example.net/ref)" in saved,
        saved,
    )
    check("a `.md` note link is left as written", "[other](notes/other.md)" in saved, saved)
    check("`javascript:` never becomes an href", not any("javascript:" in h for h in hrefs), hrefs)
    check("a `javascript:` link stays inert text", "\\[x\\](javascript:alert(1))" in saved, saved)
    check("footnotes stay escaped (documented as unsupported)", "\\[^1\\]" in saved, saved)
    check("`<` and `>` in text are untouched", "a < b and vector<int>." in saved, saved)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("all link checks passed")


if __name__ == "__main__":
    main()
