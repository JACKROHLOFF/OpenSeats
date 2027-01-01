#!/usr/bin/env python3
"""Is this checkout what the server runs? Ask before changing anything.

    python3 scripts/check-server-code.py coursepilot-audit-....zip
    python3 scripts/check-server-code.py --take coursepilot-audit-....zip

The zip comes from Root page > Performance audit > Download. Exits 0 when the
code is identical. --take copies the server's version of every file that
differs into this checkout, for you to review with git diff; it deletes nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from usc_alarm import source_snapshot, updater  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("audit", type=Path)
    parser.add_argument("--take", action="store_true")
    args = parser.parse_args()

    with zipfile.ZipFile(args.audit) as bundle:
        check = json.loads(bundle.read("code-check.json"))
        server = {
            n.removeprefix("code/"): bundle.read(n)
            for n in bundle.namelist() if n.startswith("code/") and n[-1] != "/"
        }
    print(source_snapshot.describe(check)[0])
    for name in check["left_out"]:
        print(f"  kept on the server, not in the copy: {name}")

    here = source_snapshot.source_files(ROOT)
    skip = source_snapshot.PRIVATE_FILES | {source_snapshot.RELEASE_FILE}
    differ = sorted(n for n in server if n not in skip and server[n] != here.get(n))
    only_here = sorted(here.keys() - server.keys() - skip)
    for name in differ:
        print(f"  {'differs' if name in here else 'only on the server'}: {name}")
    for name in only_here:
        print(f"  only in this checkout: {name}")
    if not differ and not only_here:
        print("This checkout is exactly what the server runs.")
        return 0
    if args.take:
        for name in differ:
            parts = PurePosixPath(name).parts
            if (
                parts[0] not in updater.ALLOWED_TOP_LEVEL or ".." in parts
                or updater.refused_in_release(name)
            ):
                print(f"  refused: {name}")
                continue
            target = ROOT / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(server[name])
        print("Copied the server's versions here. Review with: git diff")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
