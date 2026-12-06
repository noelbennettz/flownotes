"""flownotes rescue tool: reset a forgotten admin password, list accounts, create the first administrator.

It reads and writes data/index.db directly, so the server does not need to run and the
change takes effect immediately (no restart).

    docker compose exec flownotes python -m app.cli list
    docker compose exec flownotes python -m app.cli passwd admin
    docker compose exec flownotes python -m app.cli create admin
"""

from __future__ import annotations

import argparse
import getpass
import sys

from . import database, file_ops, settings, users


def _prepare() -> None:
    """Prepare directories and tables like the server does, so an empty data folder works."""
    file_ops.ensure_dirs()
    database.init_db()
    users.ensure_schema()


def _ask_password() -> str:
    first = getpass.getpass("New password: ")
    second = getpass.getpass("Repeat password: ")
    if first != second:
        raise SystemExit("Passwords do not match; nothing changed")
    if len(first) < users.MIN_PASSWORD:
        raise SystemExit(f"Password must be at least {users.MIN_PASSWORD} characters")
    return first


def _cmd_list() -> int:
    rows = users.list_users()
    if not rows:
        print(
            "No accounts yet: open /setup in a browser, or run create to make the first administrator."
        )
        return 0
    for user in rows:
        state = "disabled" if user.disabled else "active"
        role = "administrator" if user.is_admin else "user"
        print(f"{user.username:<20} {role} · {state}")
    return 0


def _cmd_passwd(username: str) -> int:
    clean = username.strip().lower()
    if users.get_user(clean) is None:
        print(f"Account {clean} not found; run list to see existing accounts.", file=sys.stderr)
        return 1
    password = _ask_password()
    users.set_password(clean, password)
    print(f"Password reset for {clean}; earlier sessions are now invalid.")
    return 0


def _cmd_create(username: str) -> int:
    if users.count_users() > 0:
        print(
            "Accounts already exist. Add users from Settings, and use passwd to reset a password.",
            file=sys.stderr,
        )
        return 1
    password = _ask_password()
    created = users.create_first_admin(username, password)
    print(f"Administrator {created.username} created; sign in at /login.")
    return 0


def _cmd_prune_trash(days: int | None, dry_run: bool) -> int:
    """Delete trash folders past the retention period, for every account."""
    keep = settings.load()["trash_retention_days"] if days is None else days
    if keep <= 0:
        print("Retention is off (0 days); nothing to prune.")
        return 0
    total = 0
    for user in users.list_users():
        root = file_ops.user_root(user.username)
        if dry_run:
            for stamp_dir in file_ops.expired_trash_folders(root, keep):
                print(f"would remove {user.username}: {stamp_dir.name}")
                total += 1
            continue
        total += file_ops.purge_trash(root, keep)
    verb = "would remove" if dry_run else "removed"
    print(f"{verb} {total} trash folder(s) older than {keep} day(s).")
    return 0


def _cmd_quota(username: str, value: str) -> int:
    """Set a per-account upload limit: megabytes, 0 for unlimited, `default` to inherit."""
    clean = username.strip().lower()
    if users.get_user(clean) is None:
        print(f"Account {clean} not found; run list to see existing accounts.", file=sys.stderr)
        return 1
    if value == "default":
        users.set_quota(clean, None)
        print(f"{clean} inherits FLOWNOTES_UPLOAD_QUOTA_MB.")
        return 0
    try:
        megabytes = int(value)
    except ValueError:
        print("Use a whole number of megabytes, or 'default'.", file=sys.stderr)
        return 1
    if megabytes < 0:
        print("The limit cannot be negative.", file=sys.stderr)
        return 1
    users.set_quota(clean, megabytes)
    print(f"{clean}: {'unlimited' if megabytes == 0 else f'{megabytes} MB'}")
    return 0


def _cmd_gc_uploads(apply: bool) -> int:
    """List (or delete) uploads that no note mentions any more."""
    total = 0
    for user in users.list_users():
        result = file_ops.gc_uploads(user.username, dry_run=not apply)
        for name in result["removed"]:
            print(("removed " if apply else "would remove ") + f"{user.username}/{name}")
        total += len(result["removed"])
    verb = "removed" if apply else "would remove"
    print(f"{verb} {total} unreferenced upload(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="flownotes rescue tool")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list every account")

    passwd = sub.add_parser(
        "passwd", help="reset an account password (the old one is not required)"
    )
    passwd.add_argument("username")

    create = sub.add_parser(
        "create", help="create the first administrator (only when there are no accounts)"
    )
    create.add_argument("username")

    prune = sub.add_parser(
        "prune-trash", help="delete trashed notes older than the retention setting"
    )
    prune.add_argument(
        "--days",
        type=int,
        default=None,
        help="override the stored retention for this run (0 disables pruning)",
    )
    prune.add_argument("--dry-run", action="store_true", help="only report what would go")

    gc = sub.add_parser(
        "gc-uploads", help="list uploads no note references (deletes them with --apply)"
    )
    gc.add_argument("--apply", action="store_true", help="delete the files instead of listing")

    quota = sub.add_parser(
        "quota", help="per-account upload limit in MB (0 = unlimited, 'default' = inherit)"
    )
    quota.add_argument("username")
    quota.add_argument("value")

    args = parser.parse_args(argv)
    _prepare()

    if args.command == "list":
        return _cmd_list()
    if args.command == "passwd":
        return _cmd_passwd(args.username)
    if args.command == "create":
        return _cmd_create(args.username)
    if args.command == "prune-trash":
        return _cmd_prune_trash(args.days, args.dry_run)
    if args.command == "gc-uploads":
        return _cmd_gc_uploads(args.apply)
    if args.command == "quota":
        return _cmd_quota(args.username, args.value)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
