# Flow Notes

Flow Notes is a note server you run yourself. Each note is a Markdown file under
`data/notes/<account>/`, each folder on disk is a folder in the sidebar, and SQLite holds the
accounts plus a search index that is rebuilt from those files at any time. The browser client makes
no outbound requests: no CDN, no web fonts, no remote icons.

This document describes the project as it stands. There are no numbered releases; the container
image is built from the default branch.

## Requirements

- Docker with Compose, or Python 3.11 or newer.
- A directory for `data/`, writable by the user the process runs as.
- A TLS-terminating reverse proxy if the port is reachable from outside your network.

## Quick start

```bash
mkdir -p data
docker compose up -d --build
```

Open `http://<host>:8000`. With no accounts, `/`, `/login` and `/settings` redirect to `/setup`;
create the administrator there, then add accounts in **Settings → Users**. `docker compose ps`
reports `running (healthy)` once the healthcheck has called `/healthz`, which answers `{"ok": true}`
without a session.

The entrypoint gives `./data` to `FLOWNOTES_UID` and `FLOWNOTES_GID` (default `1000:1000`), then
drops to that user, so the Markdown files belong to the ids you set. Do not add `user:` to the
service: that skips the chown. On rootless Docker set both ids to `0`. [DOCS.md](DOCS.md#install)
covers the ownership model in full.

The service speaks plain HTTP. If the port leaves your network, terminate TLS in front of it;
[DOCS.md](DOCS.md#tls-and-reverse-proxies) has a Caddy and an nginx example.

To run the published image instead of building one:

```bash
docker compose -f docker-compose.ghcr.yml up -d
```

The package is public, so `docker pull` needs no login. The image is published for `linux/amd64`
and `linux/arm64`.

Without Docker:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
FLOWNOTES_DATA="$PWD/data" uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Node is needed only when you change the editor dependencies; the built bundle is committed. What
`docker compose stop`, `down` and `down -v` each delete is in [Removal](DOCS.md#removing-it).

## What you get

- **Plain files.** One Markdown file per note, one folder per sidebar folder. Edit them with any
  editor; the tree and the index catch up on their own.
- **Search.** SQLite FTS5 with highlighted excerpts, and a substring fallback so CJK queries match.
- **Editor.** Tiptap with Markdown round-tripping: tables, task lists, highlighted code, a `/` menu,
  input rules, pasted screenshots, autosave and a browser-side draft when a save cannot land. A
  collapsible outline built from the Markdown headings sits behind the button left of the note
  name; links to other notes open in place and stand out in blue, or red when the target is missing.
- **Multi-device editing.** Several devices on one account can keep the same note open: a visible
  tab polls every few seconds for note and sidebar changes, and saving merges both sides on the
  server — lines first, then characters inside a conflicting block. Only a true same-character
  overlap keeps both texts as a `(conflict …)` copy. There is no character-by-character streaming,
  presence or cursor sharing.
- **Accounts.** Administrators create, disable and delete accounts, reset passwords, set upload
  limits, and revoke every session of an account at once.
- **Trash.** Deleted notes and folders go to a per-account trash with a retention period; the
  snackbar offers an undo.
- **No default account.** The first visit is a setup wizard, and an optional token keeps strangers
  from claiming the instance.
- **Seven interface languages** with a right-to-left layout, light/dark/system themes and six accent
  tones, all served from your host.

Screenshots of the interface are in `docs/screenshots/`.

## Data and backups

Everything the service stores is under `data/`: the notes, the images, `index.db`, the settings, the
trash and the session secret. [DOCS.md](DOCS.md#data-layout) lists every file with its permissions.

To back up, stop the container and copy `data/`. The notes can also be copied while the service
runs, because every write replaces the file atomically; an upload in progress can leave one partial
image in the copy.

## Forgot the admin password

```bash
docker compose exec -it flownotes python -m app.cli list
docker compose exec -it flownotes python -m app.cli passwd admin
```

The CLI writes the database directly, so the change applies immediately and that account's other
sessions end. `python -m app.cli create <name>` works only while no account exists.

## Images and CI

`.github/workflows/docker.yml` builds `linux/amd64` and `linux/arm64` with Buildx on every push to
the default branch, pushes to the GitHub Container Registry, then boots the image and runs an
end-to-end smoke test: setup, login, write a note, search, files on disk. A separate `Checks` job
runs the behaviour suite in `tests/` and the formatter and lint gates. Pull requests build without
pushing. Set the repository variable `DOCKER_PLATFORMS=linux/amd64` to skip the arm64 build, and
`scripts/prune-runs.sh 3` keeps the Actions tab to the newest three runs.

Offline check — prints nothing when the client is clean, because the loopback probe in the
healthcheck is filtered out:

```bash
grep -rn -e 'http://' -e 'https://' app static/app.js static/editor.js static/settings.js \
  static/ui.js static/i18n.js static/vendor/app.css Dockerfile docker-compose.yml requirements.txt |
  grep -v -e '127\.0\.0\.1' -e 'localhost'
```

## Security

Report a vulnerability through GitHub's private reporting: **Security → Report a vulnerability** on
<https://github.com/noelbennettz/flownotes>. If that form is unavailable, open an issue titled
`Security contact request` that says nothing about the technical details. [SECURITY.md](SECURITY.md)
lists what is supported, what is in and out of scope, and what to expect.

The service speaks plain HTTP, so put it behind a TLS terminator before exposing it. The session
cookie is `HttpOnly` and `SameSite=Lax`, and deliberately not `Secure` so a plain-HTTP LAN address
can sign in. Rate limits, path rules and the upload allow-list are in the
[security notes](DOCS.md#security-notes).

## Documentation

| File | Contents |
| --- | --- |
| [DOCS.md](DOCS.md) | Installation, data layout, index internals, the API, operations, TLS and reverse proxies, troubleshooting, development. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Repository layout, how to build and run the checks, house rules, commit style. |
| [SECURITY.md](SECURITY.md) | What is supported, how to report, scope. |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Licence of every Python package in the image and of every library inside the editor bundle. |
| [docker-compose.example.yml](docker-compose.example.yml) | Every port, volume and variable, commented in place. |
| [docker-compose.ghcr.yml](docker-compose.ghcr.yml) | The same deployment with the published image. |

## Contributing

Patches are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers the build, the checks to run before
a pull request, and the two rules that matter most: comments and backend messages are English, and
user-visible strings live only in `static/i18n.js`.

## Licence

MIT; see [LICENSE](LICENSE). Third-party components keep their own licences and are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
