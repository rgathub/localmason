"""localmason-admin: manage accounts, API keys, package caches and images, inside the server
container.

It is also the way back for an owner who cannot sign in. The rules are those of Accounts, and of
storage.py for what may be deleted.
"""

import argparse
import os
import sqlite3
import sys
from collections.abc import Callable, Iterable
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

from localmason.server.accounts import DEFAULT_ADMIN, AccountError, Accounts, Key, Role, User
from localmason.server.config import GIB, MIB, Config, ConfigError, load_config
from localmason.server.database import DATABASE_NAME
from localmason.server.runner import DockerRunner, RunnerError
from localmason.server.storage import (
    NO_PACKAGE_CACHE,
    PACKAGES,
    ImageKept,
    cache_names,
    cache_target,
    kept_because,
    look_at_caches,
)
from localmason.server.store import Store
from localmason.server.workspace import disk_use

DEFAULT_CONFIG = "/config/localmason.toml"


def _check_projects(config: Config, names: Iterable[str]) -> None:
    for name in names:
        if name not in config.projects:
            raise AccountError(f"there is no project {name!r} in the configuration")


def _may_use(projects: tuple[str, ...]) -> str:
    return f"may use: {', '.join(projects)}" if projects else "may use no project"


def _count(number: int, thing: str) -> str:
    return f"{number} {thing}{'' if number == 1 else 's'}"


def _password(password: str, name: str) -> None:
    print(password)
    print(
        f"This is the password of {name}. It cannot be shown again, "
        "and has to be changed after signing in.",
        file=sys.stderr,
    )


def _note_disabled(user: User) -> None:
    """So that nobody takes an account for a way in which is none."""
    if user.disabled:
        print(
            f"{user.name} is disabled: no sign-in and no key of this account works until you "
            f"run: localmason-admin user enable {user.name}",
            file=sys.stderr,
        )


def _user_create(args: argparse.Namespace, store: Store, config: Config) -> None:
    _check_projects(config, args.project)
    accounts = store.accounts
    role = Role.ADMIN if args.admin else Role.USER
    counted = []  # keys and builds, if there is no admin yet

    def count() -> None:
        # In the transaction that hands them over, and after the slow hash, which is not in it.
        if not accounts.has_admin():
            counted.extend(accounts.ownerless())

    try:
        password = accounts.create_user(args.name, role, args.project, check=count)
    except AccountError as error:
        if counted and not args.admin:
            raise AccountError(f"{error}: add --admin") from None
        raise
    _password(password, args.name)
    if counted:
        keys, builds = counted
        print(
            f"{args.name} is the first admin, and now owns "
            f"{_count(keys, 'key')} and {_count(builds, 'build')}.",
            file=sys.stderr,
        )


def _line(user: User) -> str:
    if user.role is Role.ADMIN:
        projects = "all projects"
    elif user.projects:
        projects = f"projects: {', '.join(user.projects)}"
    else:
        projects = "no projects"
    disabled = ["disabled"] if user.disabled else []
    return "  ".join([user.name, user.role, *disabled, projects, _count(user.keys, "key")])


def _user_list(args: argparse.Namespace, store: Store, config: Config) -> None:
    for user in store.accounts.users():
        print(_line(user))


def _user_reset(args: argparse.Namespace, store: Store, config: Config) -> None:
    password = store.accounts.reset_password(args.name)
    user = store.accounts.user(args.name)
    _password(password, user.name)
    _note_disabled(user)


def _user_enable(args: argparse.Namespace, store: Store, config: Config) -> None:
    user = store.accounts.change_user(args.name, disabled=False)
    print(f"Enabled {user.name}.")
    if user.name == DEFAULT_ADMIN and store.accounts.has_default_password():
        print(
            f"{user.name} still has the default password, which everybody knows. "
            f"Replace it now: localmason-admin user reset {user.name}",
            file=sys.stderr,
        )


def _user_disable(args: argparse.Namespace, store: Store, config: Config) -> None:
    user = store.accounts.change_user(args.name, disabled=True)
    print(f"Disabled {user.name}: no sign-in and no key of this account works now.")


def _user_role(args: argparse.Namespace, store: Store, config: Config) -> None:
    user = store.accounts.change_user(args.name, role=Role(args.role))
    if user.role is Role.ADMIN:
        print(f"{user.name} is now an admin, and may use all projects.")
    else:
        print(f"{user.name} is now a user, and {_may_use(user.projects)}.")
    _note_disabled(user)


def _user_projects(args: argparse.Namespace, store: Store, config: Config) -> None:
    _check_projects(config, args.projects)
    user = store.accounts.change_user(args.name, projects=args.projects)
    if user.role is Role.ADMIN:
        print(
            f"{user.name} is an admin, and may use all projects. "
            f"The list counts once {user.name} is a user."
        )
    else:
        print(f"{user.name} {_may_use(user.projects)}.")


def _key_create(args: argparse.Namespace, store: Store, config: Config) -> None:
    if args.user is None and store.accounts.has_admin():
        raise AccountError("say whose key it is: --user NAME")
    print(store.accounts.create_key(args.name, args.user))
    print("Save this key now. It cannot be shown again.", file=sys.stderr)
    if args.user is not None:
        _note_disabled(store.accounts.user(args.user))


def _key_list(args: argparse.Namespace, store: Store, config: Config) -> None:
    for key in store.accounts.keys(args.user):
        made = f"created {key.created_at:%Y-%m-%d %H:%M} UTC"
        if key.user is None:  # there is no admin yet
            print(f"{key.name}  {made}")
        else:
            used = f"last used {key.last_used}" if key.last_used else "never used"
            print(f"{key.user}  {key.name}  {made}  {used}")


def _owner(key: Key) -> str:
    """For a message. An older server can leave a key without an owner beside those of users."""
    return key.user or "nobody"


def _one_key(accounts: Accounts, name: str, user: str | None, option: str) -> Key:
    """The key of that name. Two users may each have one, and then the option says whose."""
    found = [key for key in accounts.keys(user) if key.name == name]
    if len(found) > 1:
        owners = ", ".join(map(_owner, found))
        raise AccountError(
            f"more than one user has a key named {name} ({owners}): add {option} NAME"
        )
    if not found:
        if user is None:
            raise AccountError(f"there is no key named {name}")
        raise AccountError(f"{accounts.user(user).name} has no key named {name}")
    return found[0]


def _key_revoke(args: argparse.Namespace, store: Store, config: Config) -> None:
    key = _one_key(store.accounts, args.name, args.user, "--user")
    if not store.accounts.revoke_key(key.id, args.user):
        raise AccountError(f"there is no key named {args.name}")
    owner = f" of {key.user}" if key.user else ""
    print(f"Revoked the key {key.name}{owner}.")


def _key_give(args: argparse.Namespace, store: Store, config: Config) -> None:
    receiver = store.accounts.user(args.user).name
    key = _one_key(store.accounts, args.name, args.owner, "--from")
    store.accounts.give_key(key.id, receiver)
    print(f"Gave the key {key.name} of {_owner(key)} to {receiver}, with the builds sent with it.")


def _size(size: int | None) -> str:
    if size is None:
        return "unknown size"
    return f"{size / GIB:.1f} GB" if size >= GIB else f"{size / MIB:.1f} MB"


def _storage(args: argparse.Namespace, store: Store, config: Config) -> None:
    """Measures the caches itself, as only the server's own process knows what it has measured."""
    folder = config.data_dir / "cache"
    caches = []
    if folder.is_dir():  # which a server that has not run yet lacks
        caches = look_at_caches(
            folder, store, config.projects, lambda name: disk_use(folder / name)
        )
    print("Package caches:")
    for cache in caches:
        used = f"{cache.last_used:%Y-%m-%d %H:%M} UTC" if cache.last_used else None
        said = [
            cache.project,
            _size(cache.size),
            f"last used {used}" if used else "no use is known",
        ]
        said += [] if cache.configured else ["no longer configured"]
        said += ["is being cleared"] if cache.clearing else []
        print(" ", "  ".join(said))
    if config.packages_limit is not None:
        size = _size(disk_use(config.data_dir / "packages"))
        clearing = "  is being cleared" if PACKAGES in store.cleanups() else ""
        print(f"  of all projects  {size} of at most {_size(config.packages_limit)}{clearing}")
    found = DockerRunner(config).images()
    kept = kept_because(found, config.projects, store.loaded_images())
    print("Images:")
    for image in sorted(found.images, key=lambda image: image.created_at, reverse=True):
        names = ", ".join(image.names) or "without a name"
        why = f"kept: {kept[image.id]}" if kept[image.id] else "can be deleted"
        print(f"  {image.id}  {names}  {_size(image.size)}  {image.created_at:%Y-%m-%d}  {why}")


def _clear_cache(args: argparse.Namespace, store: Store, config: Config) -> None:
    folder = config.data_dir / "cache"
    if not folder.is_dir() or args.project not in cache_names(folder):
        raise AccountError(f"there is no package cache of {args.project!r}")
    store.ask_cleanup(cache_target(args.project))
    print(f"The server clears the package cache of {args.project} once no build uses it.")


def _clear_packages(args: argparse.Namespace, store: Store, config: Config) -> None:
    if config.packages_limit is None:
        raise AccountError(NO_PACKAGE_CACHE)
    store.ask_cleanup(PACKAGES)
    print("The server clears the package cache of all projects once no build uses it.")


def _delete_image(args: argparse.Namespace, store: Store, config: Config) -> None:
    """The server goes on starting builds meanwhile, also such as were sent after the check. But a
    build can only have an image that the server has loaded, and all of those are kept."""
    try:
        DockerRunner(config).delete_image(args.id, store.loaded_images)
    except KeyError:
        raise AccountError(f"LocalMason has no image with the ID {args.id}") from None
    print(f"Deleted {args.id}.")


def _command(
    actions: argparse._SubParsersAction,
    name: str,
    run: Callable[[argparse.Namespace, Store, Config], None],
    help: str,
) -> argparse.ArgumentParser:
    parser = actions.add_parser(name, help=help, description=help)
    parser.set_defaults(run=run)
    return parser


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="localmason-admin",
        description=f"Uses the configuration in LOCALMASON_CONFIG, or {DEFAULT_CONFIG}.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('localmason')}")
    areas = parser.add_subparsers(dest="area", required=True)

    user = areas.add_parser("user", help="manage accounts")
    actions = user.add_subparsers(dest="action", required=True)
    create = _command(actions, "create", _user_create, "create an account and print its password")
    create.add_argument("name")
    create.add_argument("--admin", action="store_true", help="make it an admin")
    create.add_argument(
        "--project",
        nargs="+",
        action="extend",
        default=[],
        help="projects that it may send builds to; NAME has to come before this",
    )
    _command(actions, "list", _user_list, "list the accounts")
    reset = _command(actions, "reset", _user_reset, "print a new password for an account")
    reset.add_argument("name")
    enable = _command(actions, "enable", _user_enable, "let a disabled account work again")
    enable.add_argument("name")
    disable = _command(actions, "disable", _user_disable, "stop an account from working")
    disable.add_argument("name")
    role = _command(actions, "role", _user_role, "make an account a user or an admin")
    role.add_argument("name")
    role.add_argument("role", choices=[role.value for role in Role])
    projects = _command(
        actions, "projects", _user_projects, "set the projects of an account; none takes all away"
    )
    projects.add_argument("name")
    projects.add_argument("projects", nargs="*", metavar="PROJECT")

    key = areas.add_parser("key", help="manage API keys")
    actions = key.add_subparsers(dest="action", required=True)
    create = _command(actions, "create", _key_create, "create a key and print it")
    create.add_argument("name")
    create.add_argument("--user", metavar="NAME", help="whose key it is")
    listing = _command(actions, "list", _key_list, "list keys")
    listing.add_argument("--user", metavar="NAME", help="only those of this account")
    revoke = _command(actions, "revoke", _key_revoke, "stop a key from working")
    revoke.add_argument("name")
    revoke.add_argument("--user", metavar="NAME", help="whose key it is")
    give = _command(actions, "give", _key_give, "give a key to another account")
    give.add_argument("name")
    give.add_argument("--user", metavar="NAME", required=True, help="who gets it")
    give.add_argument("--from", dest="owner", metavar="NAME", help="whose key it is now")

    storage = areas.add_parser("storage", help="show and clean up package caches and images")
    storage.set_defaults(run=_storage)
    actions = storage.add_subparsers(dest="action")
    clear = _command(actions, "clear-cache", _clear_cache, "clear the package cache of a project")
    clear.add_argument("project")
    _command(actions, "clear-packages", _clear_packages, "clear the package cache of all projects")
    delete = _command(actions, "delete-image", _delete_image, "delete an image of LocalMason's")
    delete.add_argument("id", help="the whole ID, as storage prints it")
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
            args.run(args, store, config)
    except (ValueError, RunnerError, ImageKept) as error:
        return _fail(error)
    except sqlite3.Error as error:
        return _fail(f"{database}: {error}")
    return 0
