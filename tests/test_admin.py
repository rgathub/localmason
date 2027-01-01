import json
import sqlite3
from contextlib import closing
from importlib.metadata import version

import httpx
import old_database
import pytest
from test_app import BUILDS, PATIENCE, Program, bearer

from localmason.server import accounts as accounts_module
from localmason.server import admin, passwords
from localmason.server.accounts import Role
from localmason.server.store import Store


@pytest.fixture(autouse=True)
def quick_hashes(monkeypatch):
    monkeypatch.setattr(passwords, "_N", 2)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    config = tmp_path / "localmason.toml"
    projects = "".join(
        f'[projects.{name}]\nimage = "sha256:{"a" * 64}"\n' for name in ("example", "other")
    )
    config.write_text(
        f'data_dir = {json.dumps(str(data))}\nhost_data_dir = "/srv/localmason"\n{projects}',
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCALMASON_CONFIG", str(config))
    return data


def run(capsys, *args):
    code = admin.main(list(args))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def store(data_dir):
    with closing(Store(data_dir / "localmason.db")) as store:
        yield store


@pytest.fixture
def accounts(store):
    return store.accounts


@pytest.fixture
def people(accounts):
    """An admin, anna, and a user, bob."""
    accounts.create_user("anna", Role.ADMIN)
    accounts.create_user("bob", Role.USER, ["example"])


def refused(capsys, *args):
    """What a refused command says."""
    code, out, err = run(capsys, *args)
    assert (code, out) == (1, ""), err
    assert err.startswith("localmason-admin: ")
    return err


def done(capsys, *args):
    """What a command that says something to standard output, and nothing else, says."""
    code, out, err = run(capsys, *args)
    assert (code, err) == (0, "")
    return out


def sign_in(accounts, name, password):
    return accounts.sign_in(name, password, False)


# Users


def test_the_first_admin(data_dir, accounts, capsys):
    code, out, err = run(capsys, "user", "create", "anna", "--admin")
    assert code == 0
    password = out.strip()
    assert out == password + "\n" and password
    assert "anna" in err and "cannot be shown again" in err and password not in err
    assert "the first admin" in err and "0 keys and 0 builds" in err
    _, caller = sign_in(accounts, "anna", password)
    assert caller.is_admin and caller.must_change_password

    code, _, err = run(capsys, "user", "create", "carol", "--admin")
    assert code == 0 and "first" not in err
    assert accounts.user("carol").role == Role.ADMIN


def test_the_first_admin_gets_the_keys_and_builds(data_dir, capsys):
    old_database.make(data_dir / "localmason.db")
    code, _, err = run(capsys, "user", "create", "anna", "--admin")
    assert code == 0
    assert "anna is the first admin, and now owns 2 keys and 3 builds." in err


def test_one_of_each_is_not_said_in_the_plural(data_dir, capsys):
    run(capsys, "key", "create", "laptop")
    code, _, err = run(capsys, "user", "create", "anna", "--admin")
    assert code == 0 and "now owns 1 key and 0 builds." in err


def test_the_server_can_write_while_the_password_is_hashed(data_dir, capsys, monkeypatch):
    hash_password, wrote = accounts_module.hash_password, []

    def hashing(password):
        with closing(sqlite3.connect(data_dir / "localmason.db", timeout=0)) as server:
            try:
                server.execute("BEGIN IMMEDIATE")
                wrote.append(True)
            except sqlite3.OperationalError:
                wrote.append(False)
        return hash_password(password)

    monkeypatch.setattr(accounts_module, "hash_password", hashing)
    assert run(capsys, "user", "create", "anna", "--admin")[0] == 0
    assert run(capsys, "user", "create", "bob")[0] == 0
    assert wrote == [True, True]


def test_a_new_user_with_projects(people, accounts, capsys):
    args = ("--project", "other", "example", "--project", "other")
    code, out, _ = run(capsys, "user", "create", "carol", *args)
    assert code == 0
    user = accounts.user("carol")
    assert (user.role, user.projects) == (Role.USER, ("example", "other"))
    assert sign_in(accounts, "carol", out.strip())


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["carol", "--project", "example", "nowhere"], "no project 'nowhere' in the config"),
        (["BOB"], "already a user named bob"),
        (["a b"], "user name"),
    ],
)
def test_a_user_that_is_not_made(people, accounts, capsys, args, message):
    assert message in refused(capsys, "user", "create", *args)
    assert [user.name for user in accounts.users()] == ["anna", "bob"]


def test_the_first_account_is_not_a_user(data_dir, accounts, capsys):
    err = refused(capsys, "user", "create", "bob")
    assert "the first account must be an admin: add --admin" in err
    assert accounts.users() == []


def test_user_list(data_dir, accounts, capsys):
    assert done(capsys, "user", "list") == ""
    accounts.create_user("anna", Role.ADMIN)
    accounts.create_user("bob", Role.USER, ["other", "example"])
    accounts.create_user("carol", Role.USER)
    accounts.create_key("laptop", "bob")
    accounts.change_user("carol", disabled=True)
    assert done(capsys, "user", "list").splitlines() == [
        "anna  admin  all projects  0 keys",
        "bob  user  projects: example, other  1 key",
        "carol  user  disabled  no projects  0 keys",
    ]


def test_user_reset(people, accounts, capsys):
    old = accounts.reset_password("bob")
    token, _ = sign_in(accounts, "bob", old)
    code, out, err = run(capsys, "user", "reset", "BOB")
    assert code == 0
    password = out.strip()
    assert out == password + "\n" and password != old
    assert "bob" in err and "cannot be shown again" in err and password not in err
    assert "disabled" not in err
    assert accounts.identify(token) is None
    assert sign_in(accounts, "bob", old) is None and sign_in(accounts, "bob", password)


def test_reset_of_a_disabled_user_says_what_else_it_takes(people, accounts, capsys):
    accounts.change_user("bob", disabled=True)
    code, _, err = run(capsys, "user", "reset", "BOB")
    assert code == 0
    assert "bob is disabled" in err and "localmason-admin user enable bob" in err


@pytest.mark.parametrize(
    "args", [["user", "role", "BOB", "admin"], ["key", "create", "laptop", "--user", "BOB"]]
)
def test_a_disabled_account_is_named_as_such(people, accounts, capsys, args):
    accounts.change_user("bob", disabled=True)
    code, _, err = run(capsys, *args)
    assert code == 0
    assert "bob is disabled" in err and "localmason-admin user enable bob" in err


def test_disable_and_enable(people, accounts, capsys):
    key = accounts.create_key("laptop", "bob")
    assert "Disabled bob" in done(capsys, "user", "disable", "BOB")
    assert accounts.user("bob").disabled and accounts.identify(key) is None
    assert "Enabled bob" in done(capsys, "user", "enable", "BOB")
    assert not accounts.user("bob").disabled and accounts.identify(key)


def test_enable_warns_of_the_default_password(accounts, capsys):
    accounts.create_default_admin()
    accounts.create_user("anna", Role.ADMIN)
    done(capsys, "user", "disable", "admin")
    _, _, err = run(capsys, "user", "enable", "admin")
    assert "default password" in err and "localmason-admin user reset admin" in err
    run(capsys, "user", "reset", "admin")
    assert run(capsys, "user", "enable", "admin")[2] == ""


@pytest.mark.parametrize("args", [["disable", "ANNA"], ["role", "anna", "user"]])
def test_the_last_admin_stays(people, accounts, capsys, args):
    assert "anna is the last enabled admin" in refused(capsys, "user", *args)
    assert accounts.user("anna").role == Role.ADMIN and not accounts.user("anna").disabled


def test_user_role(people, accounts, capsys):
    assert done(capsys, "user", "role", "BOB", "admin") == (
        "bob is now an admin, and may use all projects.\n"
    )
    assert accounts.user("bob").role == Role.ADMIN
    assert done(capsys, "user", "role", "BOB", "user") == (
        "bob is now a user, and may use: example.\n"
    )
    assert accounts.user("bob").role == Role.USER
    done(capsys, "user", "role", "bob", "admin")
    assert done(capsys, "user", "role", "anna", "user") == (
        "anna is now a user, and may use no project.\n"
    )


def test_user_projects(people, accounts, capsys):
    assert done(capsys, "user", "projects", "BOB", "other", "example") == (
        "bob may use: example, other.\n"
    )
    assert accounts.user("bob").projects == ("example", "other")
    assert done(capsys, "user", "projects", "bob") == "bob may use no project.\n"
    assert accounts.user("bob").projects == ()


def test_the_projects_of_an_admin(people, accounts, capsys):
    out = done(capsys, "user", "projects", "ANNA", "example")
    assert out == (
        "anna is an admin, and may use all projects. The list counts once anna is a user.\n"
    )
    assert accounts.user("anna").projects == ("example",)


def test_a_project_that_is_not_in_the_configuration(people, accounts, capsys):
    err = refused(capsys, "user", "projects", "bob", "other", "nowhere")
    assert "no project 'nowhere' in the configuration" in err
    assert accounts.user("bob").projects == ("example",)


def test_taking_away_a_project_that_is_gone(people, accounts, capsys):
    accounts.change_user("bob", projects=["example", "gone"])
    done(capsys, "user", "projects", "bob", "example")
    assert accounts.user("bob").projects == ("example",)


@pytest.mark.parametrize(
    "args",
    [
        ["user", "reset", "dora"],
        ["user", "enable", "dora"],
        ["user", "disable", "dora"],
        ["user", "role", "dora", "user"],
        ["user", "projects", "dora"],
        ["key", "create", "laptop", "--user", "dora"],
        ["key", "list", "--user", "dora"],
        ["key", "revoke", "laptop", "--user", "dora"],
        ["key", "give", "laptop", "--user", "dora"],
        ["key", "give", "laptop", "--user", "bob", "--from", "dora"],
    ],
)
def test_an_unknown_user(people, accounts, capsys, args):
    accounts.create_key("laptop", "anna")
    assert "there is no user named dora" in refused(capsys, *args)


# Keys


def test_create_prints_the_key_once(data_dir, capsys):
    code, out, err = run(capsys, "key", "create", "laptop")
    assert code == 0
    key = out.strip()
    assert out == key + "\n" and key.startswith("lm_")
    assert "cannot be shown again" in err
    assert key not in err
    store = Store(data_dir / "localmason.db")
    assert store.accounts.identify(key).client == "laptop"
    store.close()

    code, out, err = run(capsys, "key", "list")
    assert code == 0
    assert "laptop" in out and key not in out + err


def test_without_an_admin_keys_are_as_before(data_dir, accounts, capsys):
    run(capsys, "key", "create", "laptop")
    [key] = accounts.keys()
    assert done(capsys, "key", "list") == (f"laptop  created {key.created_at:%Y-%m-%d %H:%M} UTC\n")
    assert done(capsys, "key", "revoke", "laptop") == "Revoked the key laptop.\n"


def test_list(data_dir, capsys):
    assert run(capsys, "key", "list") == (0, "", "")
    run(capsys, "key", "create", "laptop")
    run(capsys, "key", "create", "desktop")
    code, out, _ = run(capsys, "key", "list")
    assert code == 0
    assert [line.split()[0] for line in out.splitlines()] == ["laptop", "desktop"]


def test_revoke(data_dir, capsys):
    _, key, _ = run(capsys, "key", "create", "laptop")
    code, out, _ = run(capsys, "key", "revoke", "laptop")
    assert code == 0 and "laptop" in out
    store = Store(data_dir / "localmason.db")
    assert store.accounts.identify(key.strip()) is None
    store.close()
    code, out, err = run(capsys, "key", "revoke", "laptop")
    assert (code, out) == (1, "")
    assert "no key named laptop" in err


def test_with_an_admin_a_key_needs_a_user(people, accounts, capsys):
    assert "say whose key it is: --user NAME" in refused(capsys, "key", "create", "laptop")
    assert accounts.keys() == []


def test_a_key_of_a_user(people, accounts, capsys):
    code, out, err = run(capsys, "key", "create", "laptop", "--user", "BOB")
    assert code == 0
    key = out.strip()
    assert out == key + "\n" and "cannot be shown again" in err and key not in err
    assert accounts.identify(key).user == "bob"
    assert "bob already has a key named laptop" in refused(
        capsys, "key", "create", "laptop", "--user", "bob"
    )


def test_list_with_users(people, accounts, capsys):
    accounts.create_key("laptop", "anna")
    used = accounts.create_key("laptop", "bob")
    accounts.identify(used)
    first, second = accounts.keys()
    made = [f"created {key.created_at:%Y-%m-%d %H:%M} UTC" for key in (first, second)]
    lines = [
        f"anna  laptop  {made[0]}  never used",
        f"bob  laptop  {made[1]}  last used {second.last_used}",
    ]
    assert done(capsys, "key", "list").splitlines() == lines
    assert done(capsys, "key", "list", "--user", "BOB").splitlines() == lines[1:]


def test_revoke_needs_a_name_that_only_one_user_has(people, accounts, capsys):
    accounts.create_key("laptop", "anna")
    accounts.create_key("laptop", "bob")
    err = refused(capsys, "key", "revoke", "laptop")
    assert "more than one user has a key named laptop" in err and "--user NAME" in err
    assert len(accounts.keys()) == 2
    assert done(capsys, "key", "revoke", "laptop", "--user", "BOB") == (
        "Revoked the key laptop of bob.\n"
    )
    assert [key.user for key in accounts.keys()] == ["anna"]
    assert done(capsys, "key", "revoke", "laptop") == "Revoked the key laptop of anna.\n"


def test_revoke_a_key_that_a_user_does_not_have(people, accounts, capsys):
    accounts.create_key("laptop", "anna")
    assert "bob has no key named laptop" in refused(
        capsys, "key", "revoke", "laptop", "--user", "BOB"
    )
    assert len(accounts.keys()) == 1


def test_give(people, store, accounts, capsys):
    key = accounts.create_key("laptop", "anna")
    assert done(capsys, "key", "give", "laptop", "--user", "BOB") == (
        "Gave the key laptop of anna to bob, with the builds sent with it.\n"
    )
    assert accounts.identify(key).user == "bob"


def test_give_needs_a_name_that_only_one_user_has(people, accounts, capsys):
    accounts.create_user("carol", Role.USER)
    accounts.create_key("laptop", "anna")
    accounts.create_key("laptop", "bob")
    err = refused(capsys, "key", "give", "laptop", "--user", "carol")
    assert "more than one user has a key named laptop" in err and "--from NAME" in err
    done(capsys, "key", "give", "laptop", "--user", "carol", "--from", "BOB")
    assert [key.user for key in accounts.keys()] == ["anna", "carol"]


@pytest.fixture
def left_behind(people, store, accounts):
    """A key without an owner, as an older server could leave one, beside one of anna."""
    accounts.create_key("laptop", "bob")
    store.db.execute("UPDATE keys SET user_id = NULL")
    accounts.create_key("laptop", "anna")


@pytest.mark.parametrize(
    ("args", "option"),
    [(["revoke", "laptop"], "--user"), (["give", "laptop", "--user", "bob"], "--from")],
)
def test_a_name_that_a_key_without_an_owner_has_too(left_behind, accounts, capsys, args, option):
    assert refused(capsys, "key", *args) == (
        "localmason-admin: more than one user has a key named laptop "
        f"(nobody, anna): add {option} NAME\n"
    )
    assert [key.user for key in accounts.keys()] == [None, "anna"]


def test_giving_away_a_key_without_an_owner(left_behind, accounts, capsys):
    done(capsys, "key", "revoke", "laptop", "--user", "anna")
    assert done(capsys, "key", "give", "laptop", "--user", "bob") == (
        "Gave the key laptop of nobody to bob, with the builds sent with it.\n"
    )
    assert [key.user for key in accounts.keys()] == ["bob"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["phone", "--user", "bob"], "there is no key named phone"),
        (["laptop", "--user", "bob", "--from", "bob"], "bob has no key named laptop"),
        (["laptop", "--user", "anna"], "anna already has a key named laptop"),
    ],
)
def test_give_refused(people, accounts, capsys, args, message):
    accounts.create_key("laptop", "anna")
    assert message in refused(capsys, "key", "give", *args)
    assert [key.user for key in accounts.keys()] == ["anna"]


@pytest.mark.parametrize("name, message", [("a b", "key name"), ("laptop", "already")])
def test_create_refused(data_dir, capsys, name, message):
    run(capsys, "key", "create", "laptop")
    code, out, err = run(capsys, "key", "create", name)
    assert (code, out) == (1, "")
    assert message in err


def test_bad_configuration(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOCALMASON_CONFIG", str(tmp_path / "missing.toml"))
    code, out, err = run(capsys, "key", "list")
    assert (code, out) == (1, "")
    assert "missing.toml" in err


def test_default_configuration_path(monkeypatch, capsys):
    seen = []

    def load(path):
        seen.append(path.as_posix())
        raise admin.ConfigError("stop")

    monkeypatch.delenv("LOCALMASON_CONFIG", raising=False)
    monkeypatch.setattr(admin, "load_config", load)
    assert run(capsys, "key", "list")[0] == 1
    assert seen == ["/config/localmason.toml"]


def test_missing_data_folder(data_dir, capsys):
    data_dir.rmdir()
    code, out, err = run(capsys, "key", "list")
    assert (code, out) == (1, "")
    assert "localmason.db" in err
    assert not data_dir.exists()


def test_the_version(capsys):
    with pytest.raises(SystemExit) as exit:
        admin.main(["--version"])
    assert not exit.value.code
    assert capsys.readouterr().out.split() == ["localmason-admin", version("localmason")]


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["key"],
        ["key", "create"],
        ["key", "give", "laptop"],
        ["user"],
        ["user", "create"],
        ["user", "create", "anna", "--project"],
        ["user", "role", "anna"],
        ["user", "role", "anna", "owner"],
    ],
)
def test_incomplete_command(args, capsys):
    with pytest.raises(SystemExit) as exit:
        admin.main(args)
    assert exit.value.code == 2


# Beside the server


def test_the_running_server_follows(data_dir, tmp_path, capsys):
    server = Program(tmp_path)
    try:
        address = f"http://127.0.0.1:{server.port()}"
        run(capsys, "user", "create", "anna", "--admin")
        run(capsys, "user", "create", "bob")
        _, out, _ = run(capsys, "key", "create", "laptop", "--user", "bob")
        with httpx.Client(base_url=address, trust_env=False, timeout=PATIENCE) as client:
            headers = bearer(out.strip())
            assert client.get(BUILDS, headers=headers).status_code == 200
            done(capsys, "user", "disable", "bob")
            assert client.get(BUILDS, headers=headers).status_code == 401
    finally:
        server.kill()
