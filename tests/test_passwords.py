import hashlib

import pytest

from localmason.server import passwords
from localmason.server.passwords import (
    check_password,
    check_rules,
    hash_password,
    one_time_password,
)


@pytest.fixture
def computed(monkeypatch):
    """The parameters of each hash that was computed."""
    calls = []
    scrypt = hashlib.scrypt

    def noted(password, **parameters):
        calls.append({name: parameters[name] for name in "nrp"})
        return scrypt(password, **parameters)

    monkeypatch.setattr(passwords.hashlib, "scrypt", noted)
    return calls


def test_the_stored_form():
    first, second = hash_password("correct horse"), hash_password("correct horse")
    name, n, r, p, salt, key = first.split("$")
    assert (name, n, r, p) == ("scrypt", "32768", "8", "3")
    assert len(bytes.fromhex(salt)) == 16 and len(bytes.fromhex(key)) == 32
    expected = hashlib.scrypt(
        b"correct horse", salt=bytes.fromhex(salt), n=2**15, r=8, p=3, maxmem=2**26, dklen=32
    )
    assert bytes.fromhex(key) == expected
    assert salt != second.split("$")[4] and key != second.split("$")[5]


def test_only_the_same_text_passes():
    stored = hash_password(" grüner Apfel 42 ")
    assert check_password(" grüner Apfel 42 ", stored)
    for other in ("grüner Apfel 42", " grüner Apfel 42", " Grüner Apfel 42 ", ""):
        assert not check_password(other, stored)


def test_without_a_stored_password_it_takes_as_long(computed):
    assert check_password("x", None) is False
    assert computed == [{"n": 2**15, "r": 8, "p": 3}]


def test_half_a_character_is_wrong_and_takes_as_long(computed):
    stored = hash_password("correct horse")
    computed.clear()
    assert check_password("\ud800" * 12, stored) is False
    assert check_password("\ud800" * 12, None) is False
    assert computed == [{"n": 2**15, "r": 8, "p": 3}] * 2


def test_the_parameters_are_those_of_the_stored_password(computed):
    salt = bytes(16)
    key = hashlib.scrypt(b"old password", salt=salt, n=2**4, r=4, p=1, dklen=32)
    computed.clear()
    assert check_password("old password", f"scrypt$16$4$1${salt.hex()}${key.hex()}")
    assert computed == [{"n": 16, "r": 4, "p": 1}]


def test_rules():
    with pytest.raises(ValueError, match="at least 12 characters"):
        check_rules("ü" * 11)
    check_rules("ü" * 12)
    check_rules(" " * 12)
    check_rules("ü" * 512)
    with pytest.raises(ValueError, match="at most 1024 bytes"):
        check_rules("ü" * 512 + "x")
    with pytest.raises(ValueError, match="^a password cannot have half a character$"):
        check_rules("\ud800" * 12)


def test_one_time_passwords():
    first, second = one_time_password(), one_time_password()
    assert first != second and len(first) >= 16
    check_rules(first)
