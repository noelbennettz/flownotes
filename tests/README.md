# Checks

Every script here starts its own uvicorn against a throwaway data directory under
`tests/data-*/` (ignored by git) and, where it needs a browser, its own headless Chrome on a
temporary profile. Nothing touches `data/`, and no test needs a running instance.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt   # requirements.txt plus websocket-client and black

python tests/verify.py        # headers, compression, index sync, 304s, concurrent writes
python tests/merge_check.py   # three-way merge: line pass, character pass, conflict fallback
python tests/link_check.py    # Markdown round-trip: links, autolinks, footnotes, < >
python tests/trash_check.py   # delete -> trash -> restore -> collision -> purge -> settings
python tests/ops_check.py     # /healthz, read-only data dir, single-process lock, logs, schema
python tests/uploads.py       # per-account quota, gc-uploads keeping referenced images
python tests/security_check.py # CSP hashes, body caps, JSON content type, XFF throttle, LIKE isolation
python tests/paste_checks.py  # pasted tables, pasted HTML tables, highlighting
python tests/table_corpus.py  # 20 table cases, each edited and saved twice
```

The browser-heavy ones are slower and are meant for a local run (CI runs the fast set):

```bash
python tests/link_ui.py       # note links, red missing targets, hover hint, /link, shortcut
python tests/outline_ui.py    # outline toggle, heading jump, live updates, empty state, i18n
python tests/trash_ui.py      # sidebar entry, Undo snackbar, restore/delete, admin retention
python tests/search.py        # page size, Load more, a new query resetting the list
python tests/draft_ui.py      # a blocked save leaves a draft: restore, discard, clear on save
python tests/quota_ui.py      # admin sets a per-account storage limit from the users list
python tests/ui_check.py      # lazy tree rendering, search, autosave, no console exceptions
python tests/sync_ui.py       # foreground polling, merge application, caret and conflict UI
```

`google-chrome` must be on `PATH` for the browser tests. `FLOWNOTES_REPO` overrides the checkout
the scripts import from (default: the parent of this directory). `measure_lazy.js` is not a
test: it is the snippet `ui_check.py` evaluates to count DOM work when a folder is opened.
