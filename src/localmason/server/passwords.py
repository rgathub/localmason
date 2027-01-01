"""Hashing, checking and making passwords.

Each hash takes 32 MB of memory and a good part of a second, on purpose.
"""

import hashlib
import hmac
import secrets

from localmason.server.config import MIB

LEAST = 12  # characters
MOST = 1024  # bytes
_N, _R, _P = 2**15, 8, 3
_MAX_MEMORY = 64 * MIB


def _encode(password: str) -> bytes | None:
    """None for half a character, a lone surrogate, which JSON can have and UTF-8 cannot."""
    try:
        return password.encode()
    except UnicodeEncodeError:
        return None


def _derive(password: bytes, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password, salt=salt, n=n, r=r, p=p, maxmem=_MAX_MEMORY, dklen=32)


def hash_password(password: str) -> str:
    """What to store of a password."""
    salt = secrets.token_bytes(16)
    key = _derive(password.encode(), salt, _N, _R, _P)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${key.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    """Without a stored password it is wrong, but takes as long, so that the time does not tell
    whether an account exists."""
    data = _encode(password)
    if stored is None or data is None:
        _derive(data or b"", bytes(16), _N, _R, _P)
        return False
    _, n, r, p, salt, key = stored.split("$")
    found = _derive(data, bytes.fromhex(salt), int(n), int(r), int(p))
    return hmac.compare_digest(found, bytes.fromhex(key))


def one_time_password() -> str:
    return secrets.token_urlsafe(16)


def check_rules(password: str) -> None:
    """Raise ValueError, with a message for the person, for a password that nobody may choose."""
    if len(password) < LEAST:
        raise ValueError(f"a password needs at least {LEAST} characters")
    data = _encode(password)
    if data is None:
        raise ValueError("a password cannot have half a character")
    if len(data) > MOST:
        raise ValueError(f"a password may have at most {MOST} bytes")
