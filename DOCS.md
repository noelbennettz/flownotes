# Flow Notes documentation

> This document describes the project as it stands today. There are no numbered releases; the
> published image is built from the default branch.

This file is the reference: installation, data layout, internals, the API, operations and
troubleshooting. The [README](README.md) is the short version.

## What it is

A single Python process that serves a Markdown editor over HTTP. Notes are `.md` files under
`data/notes/<account>/`, the folder tree on disk is the tree in the sidebar, and SQLite holds the
accounts plus a full-text index that can be dropped and rebuilt from the files. The editor bundle
is committed to the repository, so the client makes no outbound requests.

## Requirements

- Docker with Compose, or Python 3.11 or newer.
- A directory for `data/`, writable by the user the process runs as.
- A TLS-terminating reverse proxy if the port is reachable from outside your network.

The service runs one worker on a bounded thread pool and keeps its throttle, tree cache and sync
state in memory. Uploads are streamed to disk and note bodies are capped, so memory use follows
the size of one request rather than the size of the deployment.

## Install

### Docker Compose

```bash
mkdir -p data
docker compose up -d --build
```

The shipped `docker-compose.yml` mounts `./data`, publishes port 8000 and sets
`restart: unless-stopped`. The entrypoint starts as root, gives `./data` to `FLOWNOTES_UID` and
`FLOWNOTES_GID` (default `1000:1000`), then drops to that user before uvicorn starts. A directory
Docker created as root therefore ends up writable, and the Markdown files belong to the ids you
set. Do not add `user:` to the service: that skips the chown.

Setting both ids to `0` skips the chown and the drop. This is the correct value on rootless
Docker, where container uid 0 maps to the account that started the container.

[docker-compose.example.yml](docker-compose.example.yml) documents every key in place;
[docker-compose.ghcr.yml](docker-compose.ghcr.yml) runs the published image instead of building
one.

| Key | Meaning |
| --- | --- |
| `build.context` / `build.dockerfile` | Build from this directory with the repository's `Dockerfile`. Replace both with `image:` to pull instead of build. |
| `image` | Tag for the local build, or the published image. The ghcr variant uses `pull_policy: always` so a restart fetches the newest build. |
| `container_name` | Fixed name, which is what makes `docker compose exec flownotes …` in the commands below work. |
| `ports` | `host:container`, both 8000. Prefix the host side with `127.0.0.1:` when a proxy sits in front. |
| `volumes` | `./data:/app/data`, a bind mount holding every piece of state (see [Data layout](#data-layout)). Compose never deletes it. |
| `restart` | `unless-stopped`: start with the host, stay down after a manual stop. |
| `environment.FLOWNOTES_SETUP_TOKEN` | Value `/setup` demands before it creates the first administrator; empty means no token. |
| `environment.FLOWNOTES_SECRET_KEY` | Cookie signing key. Empty writes a random one to `data/.session-secret`; changing it signs everybody out. |
| `environment.FLOWNOTES_DATA` | Data directory inside the container, which must match the volume. The example file sets it; `docker-compose.yml` uses the built-in default. |
| `environment.FLOWNOTES_UID` / `FLOWNOTES_GID` | Owner of `./data`. The entrypoint chowns the mount to it, then drops to it. `0:0` on rootless Docker. |
| `environment.FLOWNOTES_TRUSTED_PROXIES` | IPs or CIDRs allowed to state the client address in `X-Forwarded-For` (read right to left, skipping trusted hops); empty ignores the header. Example file only. |
| `environment.FLOWNOTES_UPLOAD_QUOTA_MB` | Cap on each account's upload directory in MB; `0` is unlimited. Example file only. |
| `healthcheck.test` | Calls `/healthz` from inside the container with `python -c`, because the image has no `curl`. |
| `healthcheck.interval` / `timeout` / `retries` / `start_period` | `30s` / `5s` / `3` / `10s`: `docker compose ps` reports `healthy` shortly after start and `unhealthy` after three failures in a row. |
| `user:` | Leave it out. It skips the entrypoint's chown and brings back `Permission denied` on `./data`. |

### Published image

```bash
docker pull ghcr.io/noelbennettz/flownotes
docker run -d --name flownotes -e FLOWNOTES_UID="$(id -u)" -e FLOWNOTES_GID="$(id -g)" \
  -p 8000:8000 -v "$PWD/data:/app/data" ghcr.io/noelbennettz/flownotes
```

The image is public and ships `linux/amd64` and `linux/arm64`, so `docker pull` needs no login and
the command above is the whole deployment. The entrypoint applies the same ownership rule as
Compose. `--user` disables the chown and only works if `./data` is already writable by that user.

### Manual

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
FLOWNOTES_DATA="$PWD/data" uvicorn app.main:app --host 0.0.0.0 --port 8000
```

`FLOWNOTES_DATA` defaults to `./data` next to the code. A manual install needs no Node: the
editor bundle is committed.

## First run

With no accounts, `/`, `/login` and `/settings` redirect to `/setup`. Creating the first
administrator there also claims single-user data left directly under `data/notes/`: those entries
move into `data/notes/<account>/` and the old images into `data/uploads/<account>/`.

Set `FLOWNOTES_SETUP_TOKEN` if `/setup` may be reachable by others before you finish. The page then
asks for that value, and the endpoint accepts one successful call; afterwards it answers `409`.

Accounts are created in **Settings → Users**. Names are 2–32 lowercase letters, digits, `.`, `_`
or `-`, must start with a letter or digit, and double as the folder name, so they cannot be
renamed. The last active administrator cannot be demoted, disabled or deleted, and nobody can
disable or delete their own account: the buttons are disabled in the UI with the reason as a
tooltip, and the API answers `400`.

A new account gets one seed note on its first sign-in, in the language the sign-in page was
showing: `Welcome.md`, `歡迎使用.md`, `欢迎使用.md`, `مرحبا.md`, `Bienvenue.md`,
`Добро-пожаловать.md` or `Bienvenido.md`. Without a language the browser's `Accept-Language`
decides, and anything unrecognised falls back to English. The note is an ordinary file afterwards:
rename or delete it as you like, nothing brings it back, because a hidden `.welcome-seeded` marker
in the account folder records that it was offered.

## Data layout

```
data/
├── notes/<account>/…                 # Markdown; folders are the tree
├── notes/<account>/.welcome-seeded   # marker: the seed note was offered
├── notes/<account>/.trash/<stamp>/…  # deleted notes, newest stamp first
├── uploads/<account>/…               # pasted or uploaded images
├── settings.json                     # server settings, mode 0600
├── accounts-backup.json              # accounts snapshot before a schema bump, mode 0600
├── index.db                          # users, notes_fts, notes_state
├── .session-secret                   # cookie signing key, mode 0600
├── .lock                             # single-process guard (flock)
└── trash/<account>-<stamp>/          # notes and images of a deleted account
```

Note and image folders are created mode `0700`. `index.db`, `settings.json` and `.session-secret`
are `0600`, so other local users cannot read them; `index.db` holds note text.

To back up, stop the container and copy `data/`. `data/notes/` can also be copied while the
service runs, because every write goes through a temporary file and `os.replace`, so a `.md` file
is never half-written. An upload is streamed into its final name, so a copy taken during an upload
can contain that one partial image.

`index.db` is derived data with one exception: it holds the accounts. Deleting it rebuilds the
search index and loses the accounts, so export the notes first.

## Deleting and the trash

- Deleting a note or a folder renames it into `data/notes/<account>/.trash/<stamp>/` on the same
  filesystem: instant, no extra disk. Because `.trash` is a dot directory, the tree, the search
  index and the ZIP export skip it without a special case.
- `GET /api/trash` lists the entries, `POST /api/trash/restore` puts one back (a name that has been
  taken again becomes `name-2.md`), and `DELETE /api/trash` removes one entry or empties the whole
  trash. The UI offers the same three actions from the trash button in the sidebar footer, and a
  delete in the tree offers *Undo* in the snackbar.
- Retention lives in `settings.json` (`trash_retention_days`): 7 by default, 0–365, where 0 keeps
  entries forever. The administrator sets it in Settings. A background sweep runs at startup and
  then hourly, removing stamp folders past the retention period;
  `python -m app.cli prune-trash [--days N] [--dry-run]` does the same on demand, for every
  account.
- Stamp folders are named after the deletion time (`YYYYMMDD-HHMMSS`), so the age of an entry does
  not change when files inside it are added or removed.

## How the index works

`notes_fts` is an FTS5 table with `unicode61` tokenisation and the columns
`owner, path, title, content`; `notes_state` stores `(owner, path, mtime, size)`.

- A background task walks the folders of accounts that have been used in the last minute, once
  every two seconds. Editing files over SSH therefore shows up without a restart, and no
  request pays for the walk while a tab is in use.
- Once an account has been quiet for that minute the background task leaves it alone, and
  `GET /api/search` compares the disk with the index itself whenever the last walk is more than
  two seconds old. A search never answers from an index older than that, so an edit made over
  SSH is in the results on the next search even if the tab had been open and untouched for
  hours. A search that arrives while the index is fresh costs no filesystem work.
- `POST /api/resync` forces a full comparison and reports how many notes were updated or removed.
  It is the endpoint to call after restoring files by hand.
- `init_db()` drops and recreates both tables when it finds an older schema without `owner`. The
  index is derived data except for the accounts: see [Data layout](#data-layout) before deleting
  `index.db`.
- Search uses `MATCH` with quoted tokens and `snippet()` for the `<mark>` excerpt. `unicode61`
  treats a run of CJK characters as one token, so a query that is not a prefix of that run finds
  nothing through FTS; when FTS returns no rows the code falls back to a `LIKE` substring scan and
  builds the excerpt in Python. A page holds at most 20 results and reports `has_more`.

## Editor and Markdown

- Tiptap 2 with `tiptap-markdown`; a note is stored as Markdown, never HTML. Headings 1–6,
  bullet/ordered/task lists, code blocks, tables, blockquotes, horizontal rules, bold, italic,
  strikethrough, inline code, links and images round-trip.
- A single newline stays a newline (`breaks: true`, and the serialiser's line-continuation
  backslash is removed again outside fenced code), so saving does not reflow a hand-written file.
- Tables are GFM pipe tables, written by the app rather than the library: a `|` inside a cell is
  stored as `\|`, `:---`/`:---:`/`---:` alignment is kept, and rows pasted from a browser are
  flattened into a plain grid because GFM has no merged cells. A table without a header row gets
  one when it is saved, because GFM requires a delimiter row.
- Code blocks are highlighted with highlight.js grammars bundled at build time (bash, C, C++,
  C#, CSS, diff, Go, Java, JavaScript, JSON, Kotlin, Markdown, PHP, Python, Ruby, Rust, SQL,
  TypeScript, XML, YAML); an unknown language is left plain. Blocks over 6000 characters are not
  highlighted, and highlighting runs once typing pauses instead of on every key.
- Input rules convert `# `, `- `, `1. `, `> `, `---` and a fence (` ``` ` + space) as you type.
  `/` opens the command menu, which also takes arrows, Enter and Esc; `/image` opens a file picker
  and uploads the picture.
- Links are a mark of their own, so `[text](url)` and `<url>` survive a save unchanged and a bare
  URL stays plain text. Three ways to make one: `/link`, `Ctrl/Cmd+Shift+K`, or selecting words and
  pasting a URL or a note path over them. A link to a `.md` file in the same account opens that
  note in the app (relative to the open note, `/` from the account root);
  `http(s):` and `mailto:` open in a new tab; `javascript:`, `data:` and protocol-relative
  destinations are dropped. Existing note links render blue and underlined; a missing target turns
  red, and hovering either shows a hint with the resolved path. Clicking a missing note link keeps
  the current note open and shows a notice instead of navigating to a 404.
  Reference-style links are rewritten as inline links on the first save: same link, different
  spelling, so nothing is lost.
- Footnotes are not supported: markdown-it resolves the definition away, so a `[^1]` reference is
  written back as `\[^1\]`. Everything else is left alone, in particular `<`, `>`, `&` and `[` in
  ordinary text.
- Pasting an image uploads it to `data/uploads/<account>/` and inserts
  `![](/uploads/<account>/<file>)`.
- Autosave runs 600 ms after the last keystroke; switching notes flushes first, and
  `pagehide`/`visibilitychange` send the pending content with `keepalive`. If a save cannot land
  (offline, a `500`, a tab closed mid-request), the text is also kept in `localStorage` under
  `flownotes:draft:<path>:<account>`; opening that note again offers it back, and the copy is
  dropped as soon as the server holds the same text. It never leaves the browser.
- The contenteditable carries `dir="auto"` and `unicode-bidi: plaintext`, so an English note stays
  left-to-right even when the interface is Arabic, and an Arabic note is right-to-left.

## Interface

The button to the left of the note name opens a document outline built from the Markdown
headings, similar to a cloud document's table of contents. It starts closed on every page load;
opening it lists headings in order, indented by level, marks the heading at the current scroll
position, and clicking a row scrolls the editor to that heading. Editing headings updates the
list live, and a note without headings shows an empty hint.

The note on screen is part of the URL: opening a note puts it in the address bar as
`/?note=folder/note.md`, so reloading, bookmarking or pasting the link elsewhere opens the same
note. `localStorage` (`flownotes:last-note:<account>`) only backs up a bare `/`, and folder state
is per browser too (`flownotes:expanded:<account>`). A note that has been renamed or deleted since
the link was made falls back to the first note in the tree.

The sidebar builds only the rows of folders that are open, so a workspace with thousands of notes
keeps a few hundred elements in the page; a folder is filled in the first time it is opened.
Folders that were open last time are open again, and the tree request is revalidated with an
`ETag`, so an unchanged tree costs no payload and no rendering.

Seven interface languages: English, Traditional Chinese, Simplified Chinese, Arabic, French,
Russian and Spanish. The choice is stored in `localStorage` (`flownotes:lang`) and applies to the
login and setup pages too. Themes (`flownotes:theme`: light, dark, system) and accent tones
(`flownotes:tone`: neutral, blue, pink, red, yellow, cyan) are per browser as well.

Layout uses logical CSS properties, so `dir="rtl"` mirrors the drawer, tree indentation, the
breadcrumb and the floating controls. Below 900 px the drawer becomes an overlay with a scrim. On
pointers without hover (`@media (hover: none)`, i.e. touch) the tree actions are always visible and
rows grow to 44 px, whatever the window width.

## API

All `/api/*` routes except `/api/login`, `/api/logout`, `/api/setup` and `/api/setup/status`
require the session cookie. Payloads are JSON and every non-empty JSON body must declare
`Content-Type: application/json` (uploads use `multipart/form-data`); errors are `{"detail": "…"}`
with a matching status code. `docs/openapi.json` is generated from the app by
`scripts/dump-openapi.py` and CI fails when it is stale; the interactive docs are disabled at
runtime.

| Method | Path | Body / query | Notes |
| --- | --- | --- | --- |
| GET | `/api/setup/status` | — | `{needs_setup, requires_token}` |
| POST | `/api/setup` | `{username, password, token, lang}` | Creates the first administrator; succeeds once |
| POST | `/api/login` | `{username, password, lang}` | Sets the cookie; `429` after 10 failures for one address and account, or 30 for one address, in five minutes |
| POST | `/api/logout` | — | Clears the cookie |
| GET | `/api/me` | — | Current account |
| POST | `/api/me/password` | `{current_password, new_password}` | Bumps `token_version` and re-issues the cookie |
| POST | `/api/me/logout-all` | — | Bumps `token_version`: every session ends, including the caller's |
| GET | `/api/tree` | — | Nested `{name, path, type, children}`; `ETag`, answers `304` while the tree is unchanged |
| GET | `/api/note` | `?path=` | `{path, content, version}` |
| GET | `/api/note/meta` | `?path=` | `{path, version, mtime, size}`; no body |
| POST | `/api/note` | `{path, content}` | Creates; `409` if it exists, `413` above 8 MB |
| PUT | `/api/note` | `{path, content, base_version?, base_content?}` | Updates; merges when `base_version` is stale, `409` without `base_content`, `404` if missing, `413` above 8 MB |
| DELETE | `/api/note` | `?path=` | File or folder, recursive; moves it to the trash and returns the stamp |
| GET | `/api/trash` | — | `{entries: [{stamp, path, deleted_at, size}], retention_days}` |
| POST | `/api/trash/restore` | `{stamp, path}` | Puts one note back; a taken name becomes `name-2.md` |
| DELETE | `/api/trash` | `?stamp=&path=` | One entry, or the whole trash when both are omitted |
| POST | `/api/folder` | `{path}` | Creates nested folders |
| POST | `/api/rename` | `{old_path, new_path}` | Rename and/or move; `409` on collision |
| POST | `/api/upload` | multipart `file` | PNG/JPEG/GIF/WebP/AVIF content matching its magic bytes, 20 MB; `{url, filename}` |
| GET | `/api/search` | `?q=&offset=` | 20 `{path, title, snippet}` per page plus `has_more`; `offset` pages through the rest |
| POST | `/api/resync` | — | `{updated, removed}` |
| GET | `/api/export` | — | ZIP of the account's notes; images are not included |
| GET | `/api/admin/users` | — | Administrators only; each row carries `quota_mb`, `usage_bytes` and `effective_quota_mb` |
| POST | `/api/admin/users` | `{username, password, is_admin}` | Administrators only |
| PATCH | `/api/admin/users/{name}` | `{password?, is_admin?, disabled?, quota_mb?}` | Administrators only; `quota_mb` is MB, 0 = unlimited, `null` = inherit the environment default |
| DELETE | `/api/admin/users/{name}` | — | Moves the account's files to `data/trash/` |
| GET | `/api/admin/settings` | — | `{trash_retention_days}`; administrators only |
| PATCH | `/api/admin/settings` | `{trash_retention_days}` | 0–365, `400` outside that range; 0 keeps deleted notes forever |

Uploads are served from `/uploads/<account>/<file>` and require a session; only the owner or an
administrator may read them. Legacy `/uploads/<file>` links from the single-user layout have no
owner on disk, so only administrators can read them. Move those files into an account folder and
rewrite the links if that matters for your deployment.

### Saving and concurrent edits

Several devices can keep one note open at the same time. While the page is visible it polls
`GET /api/note/meta` about every 2.5 seconds and `GET /api/tree` about every 5 seconds; hidden
tabs stop polling, and coming back to the tab checks once more. The meta route caches the last
version per stat fingerprint, so an unchanged large note costs one stat instead of a full read
and hash. An unchanged tree answers `304`, so a quiet poll costs only the directory check. When
another device saved the open note, a clean editor loads the new text and keeps the caret on the
same words; a dirty editor keeps typing and lets its next save merge. There is no live typing,
presence or cursor sharing: changes appear on the next save and poll.

`GET /api/note` returns a content-hash `version`. The browser sends it back as `base_version`
together with the text it last saw as `base_content`; the server hashes `base_content` to verify
the base and writes under the write lock. If the file changed in the meantime — another device,
another tab, an SSH edit the index picked up, or a note that was renamed or deleted — the server
merges base, stored text and incoming text. Different lines merge first; when both sides changed
the same lines, that block is merged character by character, so two people editing different
sentences of one paragraph still combine into one text. The merged text is written and the next
save on either side continues from it. A true overlap on the same characters cannot be merged, so
the original keeps the text that was on disk and the incoming text is saved next to it as
`Name (conflict YYYY-MM-DD HH-MM-SS).md`. Both notes appear in the tree, search and export; the
browser stays in the original note with the other device's text and offers the copy in a snackbar.
The same copy is made when the note was renamed or deleted before the save landed, or when the
base cannot be verified, because merging on an unverified base would be a guess.

A save without `base_content` — older clients, API calls, and the tab-close keepalive, whose 64 KiB
body limit cannot carry a second copy of the text — gets `409` with the current version in
`X-Note-Version`. Returning to the tab then adopts the stored text as the merge base and saves on
top of it. The response also carries `sent_version`, the hash of the submitted text, so a client
that kept typing while the save was in flight uses it as the next `base_version` and those
keystrokes are merged instead of overwriting. Omitting `base_version` forces the write; the browser
no longer does that. A note that was renamed or deleted elsewhere is cleared instead of being saved
into nothing — unless there were unsaved edits, which become a conflict copy.

**Sign out everywhere** in Settings calls `/api/me/logout-all`, which bumps `token_version` and ends
every session of the account.

## Operations

### Health and logs

`GET /healthz` answers `{"ok": true}` when the index responds and the notes root is writable, and
`503` with the reason when either is not. It needs no session, which is why the compose healthcheck
uses it. The app logs to stderr (`FLOWNOTES_LOG_LEVEL`, default `INFO`): failed and throttled
sign-ins, account and password changes, note deletions and restores, and index rebuilds. Note
contents and passwords are never logged.

One process only: the login throttle, tree cache and sync loop live in memory, so the app takes an
`flock` on `data/.lock` and a second process exits with an explanation instead of corrupting that
state. `FLOWNOTES_ALLOW_MULTI=1` disables the guard for development.

### Reset a password

```bash
docker compose exec -it flownotes python -m app.cli list
docker compose exec -it flownotes python -m app.cli passwd admin
```

The CLI writes `data/index.db` directly, so the change applies immediately and invalidates that
account's sessions. `create <account>` works only while there are no accounts.

### Empty the trash on demand

The hourly sweep uses the retention setting; an administrator can run it now:

```bash
docker compose exec -it flownotes python -m app.cli prune-trash --dry-run
docker compose exec -it flownotes python -m app.cli prune-trash
docker compose exec -it flownotes python -m app.cli prune-trash --days 0   # keep everything
```

### Uploads: quota and cleanup

Deleting a note does not delete its images, because another note may still show them. What does
pile up is the image whose last referencing note is gone. `gc-uploads` lists those files and, with
`--apply`, removes them:

```bash
docker compose exec -it flownotes python -m app.cli gc-uploads
docker compose exec -it flownotes python -m app.cli gc-uploads --apply
```

`FLOWNOTES_UPLOAD_QUOTA_MB` caps every account's upload directory; 0, the default, is unlimited. An
upload that would cross the cap is answered with `413` and leaves nothing behind. An administrator
can override the cap per account in **Settings → Users**, where the storage button on a row shows
the account's usage against its limit, or from the CLI:

```bash
docker compose exec -it flownotes python -m app.cli quota alice 500   # 500 MB
docker compose exec -it flownotes python -m app.cli quota alice 0     # unlimited
docker compose exec -it flownotes python -m app.cli quota alice default  # inherit the env default
```

The cap covers uploads, not notes: a save is never refused for quota reasons, so an account at its
limit can still write.

### Upgrade

```bash
docker compose pull        # with docker-compose.ghcr.yml, or:
docker compose up -d --build
```

Notes and uploads are untouched. The index carries a `PRAGMA user_version`: when a build changes
its schema, the lifespan writes `data/accounts-backup.json` (accounts and password hashes, mode
0600), stamps the new version and rebuilds the derived tables from disk. Back up `data/` as well
before an upgrade if you care about the accounts: that file covers the accounts only, it is not a
backup of the notes.

Static assets answer `Cache-Control: no-cache` with an `ETag`, so an open tab picks up a new
`app.css` or bundle on the next reload.

### Delete an account

**Settings → Users → Delete** moves `notes/<name>/` and `uploads/<name>/` into
`data/trash/<name>-<timestamp>/` and drops the account. Nothing in `trash/` is served; delete the
directory when you are sure.

### Move the deployment

Stop the container, copy `data/` (including `.session-secret` to keep sessions), and start it on
the new host with the same contents. Nothing else is stored outside the image.

## Removing it

`./data` is a bind mount, not a named volume, so Compose never deletes it. What each command
removes:

| Command | Removes | Keeps |
| --- | --- | --- |
| `docker compose stop` | the running container | the stopped container, `./data`, the image |
| `docker compose down` | the container and the compose network | `./data`, the image, the compose file |
| `docker compose down -v` | the above and any named volumes the file declares | `./data`, because it is a bind mount |
| `docker compose down --rmi all` | the container, the network and the image | `./data` |
| `rm -rf data/` | every note, every upload, the index, the trash and the session secret | the image, the compose file |

`rm -rf data/` cannot be undone: the `.md` files are the only copy of the notes, and `index.db` is
an index over them, not a backup. Copy `data/` with the service stopped first (see
[Data layout](#data-layout)).

Deleting an account is a different operation: **Settings → Users → Delete** moves its files into
`data/trash/` and leaves them there until you delete that directory.

Nothing else is written: no cron job, no systemd unit, no file outside `./data` and the container,
and the published port carries no firewall rules of its own. A reverse proxy in front is a
separate configuration to remove.

## Security notes

- Sessions: `flownotes_session`, signed with `FLOWNOTES_SECRET_KEY` or the generated
  `data/.session-secret`, `HttpOnly`, `SameSite=Lax`, `Path=/`, seven days. `Secure` is off on
  purpose so a LAN address over plain HTTP can sign in; terminate TLS in front.
- `token_version` per account invalidates cookies when a password changes, an account is disabled,
  or someone signs out everywhere.
- Passwords are `scrypt` (N=2^14, r=8, p=1) with a random salt. Unknown accounts still pay for one
  hash, so response time does not reveal whether a name exists.
- Every filesystem path is resolved by `resolve_safe_path`: it rejects absolute paths, `..`, control
  characters, components over 255 bytes, paths over 1024 characters, and anything whose `resolve()`
  lands outside the account root, symlinks included.
- The CSP sent with every response is same-origin: `default-src 'self'`, `img-src 'self' data:
  blob:`, `style-src 'self' 'unsafe-inline'` for inline styles and script-set geometry,
  `script-src 'self'` plus the `sha256` hashes of the inline theme/login/setup scripts (no
  `'unsafe-inline'` script escape hatch), `connect-src 'self'`, `font-src 'self'`,
  `object-src 'none'`, `base-uri 'none'`, `form-action 'self'` and `frame-ancestors 'none'`.
- Uploads: MIME allow-list (no SVG, because scripts), matching magic-byte signature (PNG,
  JPEG, GIF, WebP, AVIF) checked against the declared type before the file is kept,
  server-generated names, 20 MB cap, and an optional per-account cap
  (`FLOWNOTES_UPLOAD_QUOTA_MB`, 0 means unlimited). Uploads must declare `Content-Length` and
  stay under 20 MB plus 1 MB of multipart framing, so an oversized form is refused before
  Starlette spools it to disk; one account's uploads are serialized against its quota.
- Request bodies: every `/api/` body is bounded before FastAPI parses it. Note bodies
  (`POST`/`PUT /api/note`) allow 8 MB, other JSON bodies 64 KiB, and a chunked JSON body is
  counted as it arrives; over the limit the answer is `413` and nothing on disk is touched.
  Non-empty JSON requests must declare `application/json`, so a cross-site HTML form cannot reach
  a JSON handler with a simple `text/plain` or url-encoded request.
- The setup wizard creates the first administrator without authentication, which is why
  `FLOWNOTES_SETUP_TOKEN` exists. Set it before exposing the port.

## TLS and reverse proxies

Flow Notes serves plain HTTP: uvicorn listens on port 8000 and the image carries no certificate, no
ACME client and no HSTS header. The session cookie is not `Secure`, because a LAN address over
plain HTTP has to be able to sign in. Keep the port on the LAN, or terminate TLS in
front and leave the app as it is. Nothing in the app depends on the scheme: there are no absolute
URLs, no WebSocket upgrade and no redirect to HTTPS.

Bind the published port to loopback so only the proxy can reach it:

```yaml
ports:
  - "127.0.0.1:8000:8000"
```

Caddy obtains and renews the certificate by itself:

```
notes.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

nginx with a certificate from another CA. The body size matters because uploads are capped at
20 MB, and `X-Forwarded-For` is what lets the login throttle see the real client:

```nginx
server {
    listen 443 ssl;
    server_name notes.example.com;
    client_max_body_size 21m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

Add HSTS or an HTTP-to-HTTPS redirect at the proxy if you want them. The app sends neither: a
browser that learned HSTS for a bare IP would lock you out of plain-HTTP access.

### Trusted proxies and client addresses

Failed sign-ins are counted per client address: 10 per account and 30 per address in five minutes.
Behind a reverse proxy the app would only see the proxy's address, so set
`FLOWNOTES_TRUSTED_PROXIES` to a comma-separated list of IPs or CIDRs. Only when the direct peer
matches that list does the app read `X-Forwarded-For`. It walks the header from right to left,
skipping trusted proxy addresses, and takes the first untrusted address as the client: anything
further left can be supplied by the client and is ignored, so a spoofed leading entry cannot dodge
the limit. Otherwise the header is ignored entirely, so a client reaching uvicorn directly cannot
spoof its address either. Caddy sets the header itself; nginx needs the line above.

In Docker the proxy reaches the container from the bridge gateway (commonly `172.17.0.1` for the
default bridge, `172.18.0.1` for a compose network), not from `127.0.0.1`; check with
`docker network inspect <network>`. Leave the variable empty when the port is published directly.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| The container restarts with `Permission denied: '/app/data/notes'` | The entrypoint could not take ownership. It only chowns when the process starts as root, so remove `user:` from the compose service (or `--user` from `docker run`) and let `FLOWNOTES_UID`/`FLOWNOTES_GID` do the work. If the mount itself refuses `chown` (NFS root squash, read-only bind), fix it on the host: `sudo chown -R 1000:1000 data` or `chmod 777 data`. On rootless Docker set both ids to `0` in `.env`. |
| `429` on login | The rate limit for that address and account is full. Wait five minutes, or restart the service to clear it. |
| A note edited over SSH does not appear in search | The next search syncs the index first if the last walk is more than two seconds old, so refresh the search box. If it still does not appear, run `POST /api/resync`. |
| Searching a Chinese word finds nothing | FTS tokenises whole CJK runs and the `LIKE` fallback runs only when FTS returns nothing. Try a shorter prefix. |
| Upload rejected with `415` | Only PNG, JPEG, GIF, WebP and AVIF are accepted. |
| Images `403` | You are signed in as another account; only the owner or an administrator may read them. |
| A note appeared as `Name (conflict …).md` | Two saves changed the same characters. The original keeps the text that was already on disk, the copy holds the other text; the browser offers the copy in a snackbar, and you can merge them by hand and delete the copy. |
| `/setup` is gone | At least one account exists. Use `/login`, or `python -m app.cli passwd` for a reset. |
| Everything looks unstyled | `static/vendor/app.css` or the route is blocked by a proxy; check the browser console rather than the app logs. |

## Development

```bash
docker compose up -d --build
python3 -m py_compile app/*.py
cd vendor-build && npm ci && node build.mjs   # only when the editor deps change
```

CI (`.github/workflows/docker.yml`) builds a multi-architecture image, pushes it to the registry and
boots it to run the setup/login/write/search smoke test, then prunes old runs. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the checks to run locally.

## Licence

MIT; see [LICENSE](LICENSE). Third-party components and their licences are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
