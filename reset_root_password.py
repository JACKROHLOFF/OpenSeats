#!/usr/bin/env python3
"""Reset the Root Admin password from the server (SSH recovery).

Run on the VM from the app directory:

  cd /opt/usc-schedule-alarm
  sudo -u usc-alarm .venv/bin/python reset_root_password.py
  # or with an explicit password (avoid shell history when possible):
  sudo -u usc-alarm .venv/bin/python reset_root_password.py 'YourNewPassword'

This is the recovery path when the Root Admin password is forgotten.
Regular admins cannot reset Root Admin from the web UI.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

# Allow running from the install directory without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from usc_alarm.storage import DEFAULT_DB_PATH, Storage


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reset the permanent Root Admin account password.",
    )
    parser.add_argument(
        "password",
        nargs="?",
        help="New password (min 8 chars). If omitted, you will be prompted.",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("ALARM_DB", str(DEFAULT_DB_PATH)),
        help=f"Path to SQLite DB (default: {DEFAULT_DB_PATH})",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    password = args.password
    if not password:
        password = getpass.getpass("New Root Admin password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match.", file=sys.stderr)
            return 1

    storage = Storage(db_path)
    try:
        root = storage.reset_root_admin_password(password)
    except (ValueError, LookupError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(
        f"Root Admin password updated for {root.username!r} "
        f"(id={root.id}). Sign in at the site with that username."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
