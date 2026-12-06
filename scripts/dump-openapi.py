#!/usr/bin/env python3
"""Write docs/openapi.json from the running app, or check that the committed copy is current.

`docs_url`/`openapi_url` stay disabled at runtime (a private instance has no reason to publish
its schema), but clients and the DOCS API table need a machine-readable version, so the file is
generated here and the CI job fails when a route change did not regenerate it.

    python scripts/dump-openapi.py            # write the file
    python scripts/dump-openapi.py --check    # exit 1 when it is stale
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TARGET = REPO / "docs" / "openapi.json"


def render() -> str:
    # The import touches the module-level settings and may create the data directory, so point
    # it at a throwaway path before importing the app.
    os.environ.setdefault("FLOWNOTES_DATA", tempfile.mkdtemp(prefix="flownotes-openapi-"))
    sys.path.insert(0, str(REPO))
    from app.main import app  # noqa: PLC0415 - the import must happen after the env is set

    schema = app.openapi()
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    rendered = render()
    if "--check" in argv:
        if not TARGET.is_file():
            print(f"{TARGET} is missing; run scripts/dump-openapi.py", file=sys.stderr)
            return 1
        if TARGET.read_text(encoding="utf-8") != rendered:
            print(
                f"{TARGET} is stale; run scripts/dump-openapi.py and commit the result",
                file=sys.stderr,
            )
            return 1
        print("openapi.json is current")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(rendered, encoding="utf-8")
    print(f"wrote {TARGET.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
