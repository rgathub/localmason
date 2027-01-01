import json
from contextlib import closing
from importlib.metadata import version

import pytest

from localmason.server import admin
from localmason.server.accounts import Role
from localmason.server.store import Store


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    config = tmp_path / "localmason.toml"
    config.write_text(
        f'data_dir = {json.dumps(str(data))}\nhost_data_dir = "/srv/localmason"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCALMASON_CONFIG", str(config))
    return data


def run(capsys, *args):
    code = admin.main(list(args))
    out, err = capsys.readouterr()
    return code, out, err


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


def test_revoke_needs_a_name_that_only_one_user_has(data_dir, capsys):
    with closing(Store(data_dir / "localmason.db")) as store:
        for user in ("anna", "bob"):
            store.accounts.create_user(user, Role.ADMIN)
            store.accounts.create_key("laptop", user)
        code, out, err = run(capsys, "key", "revoke", "laptop")
        assert (code, out) == (1, "")
        assert "several users have a key named laptop" in err
        assert len(store.accounts.keys()) == 2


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


@pytest.mark.parametrize("args", [[], ["key"], ["key", "create"]])
def test_incomplete_command(args, capsys):
    with pytest.raises(SystemExit) as exit:
        admin.main(args)
    assert exit.value.code == 2
