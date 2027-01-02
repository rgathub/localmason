import hashlib
import os
import time

import pytest

from localmason.server.package_store import NoRoom, PackageStore

WHEEL = b"a wheel" * 1000


@pytest.fixture
def store(tmp_path):
    return PackageStore(tmp_path / "packages", 10**9)


def digest(data, algorithm="sha256"):
    return hashlib.new(algorithm, data).hexdigest()


def keep(store, data, age=0):
    """A stored file that was last used so many seconds ago, also where there is no room."""
    path = store.path("sha256", digest(data))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (time.time() - age,) * 2)
    return path


def arrive(store, data):
    """A file that is arriving, and not finished."""
    incoming = store.receive("sha256", digest(data), len(data))
    incoming.write(data)
    return incoming


def files(store):
    return sorted(path for path in store.folder.rglob("*") if path.is_file())


@pytest.mark.parametrize("algorithm", ["sha256", "sha512"])
def test_a_file_is_found_by_its_digest(store, algorithm):
    name = digest(WHEEL, algorithm)
    assert store.find(algorithm, name) is None
    incoming = store.receive(algorithm, name)
    incoming.write(WHEEL[:10])
    incoming.write(WHEEL[10:])
    assert store.find(algorithm, name) is None
    assert incoming.finish()
    assert store.find(algorithm, name) == store.folder / "files" / algorithm / name[:2] / name
    assert store.find(algorithm, name).read_bytes() == WHEEL
    assert files(store) == [store.find(algorithm, name)]


def test_another_file_is_not_stored(store):
    incoming = store.receive("sha256", digest(WHEEL))
    incoming.write(b"something else")
    assert not incoming.finish()
    assert files(store) == []


def test_a_discarded_file_leaves_nothing(store):
    incoming = store.receive("sha256", digest(WHEEL))
    incoming.write(WHEEL)
    incoming.discard()
    incoming.discard()
    assert files(store) == []


@pytest.mark.parametrize(
    ("algorithm", "name"),
    [
        ("sha256", "../" * 21 + "a"),
        ("sha256", "A" * 64),
        ("sha256", "a" * 63),
        ("sha256", "a" * 64 + "\n"),
        ("sha512", "a" * 64),
        ("sha1", "a" * 40),
        ("..", "a" * 64),
    ],
)
def test_what_is_no_digest_is_refused(store, algorithm, name):
    with pytest.raises(ValueError):
        store.find(algorithm, name)
    with pytest.raises(ValueError):
        store.receive(algorithm, name)


def test_a_file_that_cannot_be_written_is_still_checked(store, caplog):
    """The build gets its package also when the disk is full."""
    for data, fits in ((WHEEL, True), (b"something else", False)):
        incoming = store.receive("sha256", digest(WHEEL))
        incoming.write(b"")
        incoming._file.close()  # so that the next write fails
        incoming._file = open(os.devnull, "rb")
        incoming.write(data)
        assert incoming.finish() is fits
    assert files(store) == []
    assert "could not store a package" in caplog.text


def test_a_file_larger_than_the_store_is_not_kept(tmp_path):
    store = PackageStore(tmp_path, 1000)
    incoming = store.receive("sha256", digest(WHEEL))
    incoming.write(WHEEL)
    assert files(store) == []
    assert incoming.finish()
    assert store.find("sha256", digest(WHEEL)) is None


def test_what_a_crash_left_is_deleted(store):
    store.receive("sha256", digest(WHEEL)).write(WHEEL)
    left = store.folder / "incoming" / "left"
    left.write_bytes(b"half")
    PackageStore(store.folder, 10**9)
    assert not left.exists()


def test_a_list_is_kept_with_what_is_known_about_it(store):
    assert store.list("npm", "@types/node") is None
    before = time.time()
    store.keep_list("npm", "@types/node", [b"one\n", b"", b"two"], "text/plain", '"tag"')
    stored = store.list("npm", "@types/node")
    assert (stored.body, stored.size) == (b"one\ntwo", 7)
    assert (stored.kind, stored.etag) == ("text/plain", '"tag"')
    assert before - 5 <= stored.fetched_at <= time.time() + 5
    stored.close()
    with store.list("npm", "@types/node") as again:
        assert b"".join(again.parts()) == b"one\ntwo"
    assert store.list("npm-full", "@types/node") is None
    assert store.list("npm", "@types/Node") is None


def test_a_list_is_replaced_and_confirmed(store):
    store.keep_list("crates", "serde", [b"old"], "text/plain", None)
    store.keep_list("crates", "serde", [b"new"], "text/plain", None)
    [path] = files(store)
    os.utime(path, (1000, 1000))
    with store.list("crates", "serde") as stored:
        assert (stored.body, stored.etag, stored.fetched_at) == (b"new", None, 1000)
    store.confirm_list("crates", "serde")
    with store.list("crates", "serde") as stored:
        assert stored.fetched_at > 1000
    store.confirm_list("crates", "unknown")


@pytest.mark.parametrize("damage", [b"", b"\0" * 50, b"{}\n", b"[]\nnew", b'{"size": 99}\nnew'])
def test_a_damaged_list_counts_as_none(store, damage):
    store.keep_list("crates", "serde", [b"new"], "text/plain", None)
    [path] = files(store)
    path.write_bytes(damage)
    assert store.list("crates", "serde") is None


def test_a_list_that_breaks_off_changes_nothing(store):
    def parts():
        yield b"new"
        raise RuntimeError

    store.keep_list("crates", "serde", [b"old"], "text/plain", None)
    with pytest.raises(RuntimeError):
        store.keep_list("crates", "serde", parts(), "text/plain", None)
    with store.list("crates", "serde") as stored:
        assert stored.body == b"old"
    assert len(files(store)) == 1


def test_the_least_used_goes_first(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    day = 24 * 60 * 60
    oldest, old, used, new = (
        keep(store, bytes([number]) * 3000, age=age * day)
        for number, age in enumerate((4, 3, 2, 1))
    )
    assert store.find("sha256", oldest.name) == oldest  # which marks it as used
    store.trim()
    assert [path.exists() for path in (oldest, old, used, new)] == [True, False, True, True]


def test_nothing_goes_below_the_limit(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    paths = [keep(store, bytes([number]) * 2400, age=10**6) for number in range(4)]
    store.trim()  # 96 %
    assert all(path.exists() for path in paths)


def test_trim_leaves_ninety_percent(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    for number in range(20):  # all in the same moment
        keep(store, bytes([number]) * 1000, age=5000)
    store.trim()
    assert sum(path.stat().st_size for path in files(store)) == 9000


def test_lists_count_and_go_as_well(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    store.keep_list("crates", "serde", [b"x" * 3000], "text/plain", None)
    [path] = files(store)
    os.utime(path, (1000, 1000))
    wheel = keep(store, b"x" * 7000)
    store.trim()
    assert files(store) == [wheel]


def test_trim_counts_anew_what_is_received(store):
    assert arrive(store, WHEEL).finish()
    assert store.received == len(WHEEL)
    assert store.needs_trim(len(WHEEL)) and not store.needs_trim(len(WHEEL) + 1)
    store.trim()
    assert store.received == 0


# Room


def sizes(store):
    """Of what is arriving and of what is stored, as they are on the disk."""
    found = files(store)
    arriving = [path for path in found if path.parent == store.incoming]
    return (
        sum(path.stat().st_size for path in arriving),
        sum(path.stat().st_size for path in found if path not in arriving),
    )


@pytest.mark.parametrize(
    ("limit", "arriving"),
    [(50 * 10**9, 5 * 10**9), (200 * 10**9, 20 * 10**9), (4 * 10**9, 2 * 10**9)],
)
def test_how_much_may_arrive_at_once(tmp_path, limit, arriving):
    store = PackageStore(tmp_path, limit)
    assert store.reserve(arriving)
    assert not store.reserve(1)
    store.release(1)
    assert store.reserve(1)


def test_files_that_arrive_together_stay_below_the_limit(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    arriving = [arrive(store, bytes([number]) * 900) for number in range(20)]
    assert sum(incoming._file is not None for incoming in arriving) == 5
    for incoming in arriving[:3]:
        incoming.discard()
    assert arrive(store, b"x" * 2700)._file is not None
    assert all(incoming.finish() for incoming in arriving[3:])
    assert sizes(store)[1] == 1800
    assert sizes(store)[0] <= 2700


def test_stored_and_arriving_together_stay_below_the_limit(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    for number in range(20):
        arrive(store, bytes([number]) * 900).finish()
    assert sizes(store) == (0, 9900)
    assert store.needs_trim(10**9)
    store.trim()  # as there was no room for some
    assert not store.needs_trim(10**9)
    assert sizes(store) == (0, 9000)
    arrive(store, b"x" * 1000).finish()
    assert sizes(store) == (0, 10_000)


def count_looks(store, monkeypatch):
    """How often the whole store is walked through, which takes long in a large one."""
    looks = []
    entries = store._entries

    def note():
        looks.append(1)
        return entries()

    monkeypatch.setattr(store, "_entries", note)
    return looks


def test_trim_makes_room_for_what_was_refused(tmp_path):
    """A tenth of a small store would not do for a file that may take up to half of it."""
    store = PackageStore(tmp_path, 10_000)
    for number in range(9):
        arrive(store, bytes([number]) * 1000).finish()
    data = b"x" * 4000
    for _ in range(2):  # the first finds no room
        incoming = store.receive("sha256", digest(data), 4000)
        for part in (data[:500], data[500:2500], data[2500:]):
            incoming.write(part)
        assert incoming.finish()
        store.trim()
    assert store.find("sha256", digest(data))
    assert sizes(store) == (0, 10_000)  # of which nothing goes before something else is refused


def test_what_was_refused_without_a_length_gets_room_for_what_came(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    for number in range(9):
        arrive(store, bytes([number]) * 1000).finish()
    incoming = store.receive("sha256", digest(WHEEL))
    incoming.write(b"x" * 500)
    incoming.write(b"x" * 1500)
    assert incoming._file is None
    store.trim()
    assert sizes(store) == (0, 6000)  # twice what came, as more would have


def test_a_file_without_a_length_soon_has_its_room(tmp_path):
    """Each time the whole store is looked through, so it must not go part by part."""
    store = PackageStore(tmp_path, 10_000)
    for number in range(100):
        arrive(store, bytes([number]) * 100).finish()
    data = b"x" * 5000  # the most that may arrive
    looks = 0
    while not store.find("sha256", digest(data)):
        incoming = store.receive("sha256", digest(data))
        for start in range(0, len(data), 100):
            incoming.write(data[start : start + 100])
        assert incoming.finish()
        if store.needs_trim(10**9):
            store.trim()
            looks += 1
    assert looks <= 4


def test_nothing_goes_for_what_can_never_fit(tmp_path, monkeypatch):
    store = PackageStore(tmp_path, 10_000)
    for number in range(9):
        arrive(store, bytes([number]) * 1000).finish()
    incoming = store.receive("sha256", digest(WHEEL), 5001)
    incoming.write(b"x" * 2000)
    assert incoming._file is None
    assert not store.needs_trim(10**9)
    store.trim()
    assert sizes(store) == (0, 9000)


def test_the_store_is_not_looked_through_for_nothing(tmp_path, monkeypatch):
    """Such as again and again for files that are never stored, or while others arrive."""
    store = PackageStore(tmp_path, 10_000)
    for number in range(9):
        arrive(store, bytes([number]) * 1000).finish()
    looks = count_looks(store, monkeypatch)
    for _ in range(5):
        incoming = store.receive("sha256", digest(WHEEL), 4000)
        incoming.write(b"x" * 4000)
        incoming.discard()
        if store.needs_trim(10**9):
            assert not looks
            store.trim()
    assert looks
    assert sizes(store) == (0, 6000)
    other = arrive(store, b"y" * 3000)
    assert arrive(store, b"z" * 2000)._file is None
    assert not store.needs_trim(10**9)
    other.discard()


def test_the_same_file_twice_counts_once(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    for _ in range(3):
        both = [arrive(store, b"x" * 2000), arrive(store, b"x" * 2000)]
        assert all(incoming.finish() for incoming in both)
    for _ in range(3):
        store.keep_list("npm", "ms", [b"x" * 1976], "text/plain", None)
    assert sizes(store) == (0, 5000)
    assert store.reserve(5000)


def test_a_store_that_nobody_has_counted_takes_nothing_yet(tmp_path):
    keep(PackageStore(tmp_path, 10_000), b"x" * 8000)
    store = PackageStore(tmp_path, 10_000)
    assert not store.reserve(1)
    store.trim()
    assert store.reserve(2000)
    assert not store.reserve(1)


def test_a_file_that_comes_while_the_store_is_counted(tmp_path, monkeypatch):
    store = PackageStore(tmp_path, 10_000)
    entries = list(store._entries())

    def count():
        assert arrive(store, b"x" * 3000).finish()
        return iter(entries)

    monkeypatch.setattr(store, "_entries", count)
    store.trim()
    assert store._stored == 3000


def test_a_list_without_room_changes_nothing(tmp_path):
    store = PackageStore(tmp_path, 10_000)
    store.keep_list("npm", "ms", [b"old"], "text/plain", None)
    with pytest.raises(NoRoom):
        store.keep_list("npm", "ms", [b"x" * 3000] * 2, "text/plain", None)
    with pytest.raises(NoRoom), store.spool() as spool:
        for _ in range(2):
            spool.write(b"x" * 3000)
    with store.list("npm", "ms") as stored:
        assert stored.body == b"old"
    assert sizes(store)[0] == 0
    assert store.reserve(5000)


def test_trim_follows_no_link(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"x" * 5000)
    store = PackageStore(tmp_path / "packages", 1000)
    try:
        (store.folder / "files" / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("links need a right here")
    store.trim()
    assert (outside / "file").exists()
