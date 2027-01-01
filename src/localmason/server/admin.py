"""localmason-admin: manage API keys, inside the server container."""

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

from localmason.server.config import ConfigError, load_config
from localmason.server.database import DATABASE_NAME
from localmason.server.store import Store

DEFAULT_CONFIG = "/config/localmason.toml"


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="localmason-admin",
        description=f"Uses the configuration in LOCALMASON_CONFIG, or {DEFAULT_CONFIG}.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('localmason')}")
    areas = parser.add_subparsers(dest="area", required=True)
    key = areas.add_parser("key", help="manage API keys")
    actions = key.add_subparsers(dest="action", required=True)
    actions.add_parser("create", help="create a key and print it").add_argument("name")
    actions.add_parser("list", help="list key names and when they were created")
    actions.add_parser("revoke", help="stop a key from working").add_argument("name")
    return parser.parse_args(argv)


def _fail(message: object) -> int:
    print(f"localmason-admin: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    try:
        config = load_config(Path(os.environ.get("LOCALMASON_CONFIG", DEFAULT_CONFIG)))
    except ConfigError as error:
        return _fail(error)
    database = config.data_dir / DATABASE_NAME
    try:
        with closing(Store(database)) as store:
            accounts = store.accounts
            if args.action == "create":
                print(accounts.create_key(args.name))
                print("Save this key now. It cannot be shown again.", file=sys.stderr)
            elif args.action == "list":
                for key in accounts.keys():
                    print(f"{key.name}  created {key.created_at:%Y-%m-%d %H:%M} UTC")
            else:
                found = [key.id for key in accounts.keys() if key.name == args.name]
                if len(found) > 1:
                    return _fail(f"several users have a key named {args.name}")
                if not (found and accounts.revoke_key(found[0])):
                    return _fail(f"there is no key named {args.name}")
                print(f"Revoked the key {args.name}.")
    except ValueError as error:
        return _fail(error)
    except sqlite3.Error as error:
        return _fail(f"{database}: {error}")
    return 0
