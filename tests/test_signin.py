"""How long to wait after wrong passwords, and where a sign-in may come from."""

import pytest

from localmason.server.runner import BuildNetwork
from localmason.server.signin import MOST_PAIRS, Patience, own_gateways, refused_from

HOME = "192.0.2.10"
BUILDS = BuildNetwork(("198.51.100.0/24", "2001:db8:1::/64"), open_between_builds=False)
GATEWAYS = frozenset({"203.0.113.1"})  # the server's own


@pytest.fixture
def clock():
    """The time in seconds, as the only item."""
    return [1000.0]


@pytest.fixture
def patience(clock):
    return Patience(now=lambda: clock[0])


def fail(patience, times, name="anna", address=HOME):
    for _ in range(times):
        patience.begin(name, address)


def test_the_waits_grow(patience, clock):
    for _ in range(5):
        assert patience.wait("anna", HOME) == 0
        patience.begin("anna", HOME)
    for seconds in (1, 2, 4, 8, 16, 32, 60, 60):
        assert patience.wait("anna", HOME) == seconds
        clock[0] += seconds - 0.25
        assert patience.wait("anna", HOME) == 0.25
        clock[0] += 0.25
        assert patience.wait("anna", HOME) == 0
        patience.begin("anna", HOME)


def test_very_many_tries(patience, clock):
    for _ in range(2000):
        patience.begin("anna", HOME)
        clock[0] += 60
    patience.begin("anna", HOME)
    assert patience.wait("anna", HOME) == 60


def test_others_are_not_held_up(patience):
    fail(patience, 9)
    assert patience.wait("anna", HOME) > 0
    assert patience.wait("anna", "192.0.2.11") == patience.wait("bob", HOME) == 0


def test_a_name_counts_in_any_capitals(patience):
    for name in ("anna", "ANNA", "Anna", "aNNA", "annA"):
        patience.begin(name, HOME)
    assert patience.wait("AnnA", HOME) == 1


def test_an_address_counts_in_any_form(patience):
    fail(patience, 5, address=f"::ffff:{HOME}")
    assert patience.wait("anna", HOME) == 1


def test_tries_count_when_they_begin(patience):
    fail(patience, 6)
    assert patience.wait("anna", HOME) == 2


def test_success_clears_it(patience):
    fail(patience, 9)
    fail(patience, 9, name="bob")
    patience.succeeded("ANNA", HOME)
    patience.succeeded("carl", HOME)  # who never failed
    assert patience.wait("anna", HOME) == 0 and patience.wait("bob", HOME) > 0
    fail(patience, 4)
    assert patience.wait("anna", HOME) == 0


def test_so_do_15_minutes_without_a_try(patience, clock):
    fail(patience, 9)
    clock[0] += 15 * 60 - 1
    patience.begin("anna", HOME)
    assert patience.wait("anna", HOME) == 32
    clock[0] += 15 * 60
    fail(patience, 4)
    assert patience.wait("anna", HOME) == 0
    patience.begin("anna", HOME)
    assert patience.wait("anna", HOME) == 1


def test_only_so_many_are_kept(patience):
    fail(patience, 5, name="first")
    fail(patience, 5, name="second")
    for number in range(MOST_PAIRS - 2):
        patience.begin(f"name-{number}", HOME)
    patience.begin("first", HOME)  # so "second" is the one that was tried longest ago
    patience.begin("one more", HOME)
    assert MOST_PAIRS == 10_000 and len(patience._tries) == MOST_PAIRS
    assert patience.wait("first", HOME) == 2 and patience.wait("second", HOME) == 0


def test_old_ones_are_not_kept(patience, clock):
    for number in range(100):
        patience.begin(f"name-{number}", HOME)
    clock[0] += 15 * 60
    patience.begin("anna", HOME)
    assert len(patience._tries) == 1


@pytest.mark.parametrize("from_host", [False, True])
@pytest.mark.parametrize(
    "address",
    [
        "198.51.100.7",
        "198.51.100.1",  # the gateway of the builds
        "::ffff:198.51.100.7",
        "2001:db8:1::7",
    ],
)
def test_builds_cannot_sign_in(address, from_host):
    why = refused_from(address, BUILDS, GATEWAYS, from_host)
    assert why == "nobody can sign in from the network of the builds"


@pytest.mark.parametrize("address", ["203.0.113.1", "::ffff:203.0.113.1"])
def test_the_servers_gateway_only_if_it_is_allowed(address):
    assert "sign_in_from_host" in refused_from(address, BUILDS, GATEWAYS, False)
    assert refused_from(address, BUILDS, GATEWAYS, True) is None


def test_the_servers_gateway_if_it_is_on_the_network_of_the_builds():
    """As on Docker Desktop, where all are on the network "bridge"."""
    gateways = frozenset({"198.51.100.1"})
    assert "sign_in_from_host" in refused_from("198.51.100.1", BUILDS, gateways, False)
    assert refused_from("198.51.100.1", BUILDS, gateways, True) is None
    for from_host in (False, True):
        why = refused_from("198.51.100.7", BUILDS, gateways, from_host)
        assert why == "nobody can sign in from the network of the builds"


@pytest.mark.parametrize("address", [HOME, "203.0.113.1"])
def test_a_network_without_subnets_is_as_good_as_unknown(address):
    network = BuildNetwork((), open_between_builds=False)
    why = "Docker does not tell which addresses builds have"
    assert refused_from(address, network, GATEWAYS, True) == why
    assert refused_from("127.0.0.1", network, GATEWAYS, False) is None


@pytest.mark.parametrize("address", [HOME, f"::ffff:{HOME}", "2001:db8:2::7", "fe80::1%eth0"])
def test_from_home(address):
    assert refused_from(address, BUILDS, GATEWAYS, False) is None
    assert refused_from(address, None, GATEWAYS, True) == "Docker has not answered yet"


@pytest.mark.parametrize("address", ["127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"])
def test_loopback_is_always_allowed(address):
    for network in (BUILDS, None):
        assert refused_from(address, network, GATEWAYS, False) is None


@pytest.mark.parametrize("address", ["", "unknown", "192.0.2.10:80"])
def test_an_address_that_cannot_be_read_is_refused(address):
    assert refused_from(address, BUILDS, GATEWAYS, True) == "it is not known where this comes from"


ROUTES = """\
Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eth0\t00000000\t017100CB\t0003\t0\t0\t0\t00000000\t0\t0\t0
eth1\t00000000\t016433C6\t0003\t0\t0\t100\t00000000\t0\t0\t0
eth0\t007100CB\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0
eth2\t000200C0\t017100CC\t0003\t0\t0\t0\t00FFFFFF\t0\t0\t0
tun0\t00000000\t00000000\t0001\t0\t0\t0\t00000000\t0\t0\t0
tun1\t00000000\t017100CD\t0003\t0\t0\t0\t00000080\t0\t0\t0
"""


def test_own_gateways_are_those_of_default_routes(tmp_path):
    route = tmp_path / "route"
    route.write_text(ROUTES)
    assert own_gateways(route) == {"203.0.113.1", "198.51.100.1"}
    route.write_text(ROUTES.splitlines()[0])
    assert own_gateways(route) == frozenset()
    assert own_gateways(tmp_path / "missing") == frozenset()
