"""Waiting after wrong passwords, and where a sign-in may come from."""

import time
from collections.abc import Callable
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from pathlib import Path

from localmason.server.runner import BuildNetwork

FREE_TRIES = 5  # wrong passwords before the first wait
LONGEST_WAIT = 60  # seconds
FORGET_AFTER = 15 * 60  # seconds without a try
MOST_PAIRS = 10_000  # of a name and an address


def _parse(address: str) -> IPv4Address | IPv6Address | None:
    """None if it is not an address. An IPv4 one may come in the form of IPv6."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return None
    return getattr(parsed, "ipv4_mapped", None) or parsed


class Patience:
    """Who has to wait, by name and address, so that nobody can lock out the owner from another
    device. Whether a name exists makes no difference.

    Not for use from several threads. Call begin() right after wait(), before anything else can
    run: then tries that are made at once all count.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic):
        self._now = now
        # How many tries, and when the last one was. The one tried longest ago comes first.
        self._tries: dict[tuple, tuple[int, float]] = {}

    def wait(self, name: str, address: str) -> float:
        """Seconds until the next try may be made."""
        count, last = self._known(_pair(name, address))
        if count < FREE_TRIES:
            return 0
        # Limited before it is raised to a power, as there may be very many.
        pause = min(2 ** min(count - FREE_TRIES, 10), LONGEST_WAIT)
        return max(0, last + pause - self._now())

    def begin(self, name: str, address: str) -> None:
        """Count a try as a wrong one until it is known to be right."""
        pair = _pair(name, address)
        count, _ = self._known(pair)
        self._tries.pop(pair, None)
        self._tries[pair] = count + 1, self._now()
        while len(self._tries) > MOST_PAIRS or not self._known(next(iter(self._tries)))[0]:
            del self._tries[next(iter(self._tries))]

    def succeeded(self, name: str, address: str) -> None:
        self._tries.pop(_pair(name, address), None)

    def _known(self, pair: tuple) -> tuple[int, float]:
        count, last = self._tries.get(pair, (0, 0.0))
        return (count, last) if self._now() - last < FORGET_AFTER else (0, 0.0)


def same_address(address: str) -> str:
    """One form for all forms of an address, to count by."""
    return str(_parse(address) or address)


def _pair(name: str, address: str) -> tuple[str, str]:
    return name.casefold(), same_address(address)


def own_gateways(route: Path = Path("/proc/net/route")) -> frozenset[str]:
    """The gateways of this machine's default routes. Empty where there is no such file."""
    try:
        lines = route.read_text().splitlines()[1:]
    except OSError:
        return frozenset()
    found = set()
    for _, destination, gateway, _, _, _, _, mask, *_ in map(str.split, lines):
        if int(destination, 16) == int(mask, 16) == 0 != int(gateway, 16):
            # The bytes of an address are in the reverse order, as of a little-endian number.
            found.add(str(IPv4Address(bytes.fromhex(gateway)[::-1])))
    return frozenset(found)


def refused_from(
    address: str, network: BuildNetwork | None, gateways: frozenset[str], from_host: bool
) -> str | None:
    """Why nobody may sign in from an address, or None.

    A build must not, as it could try passwords. It is seen with its own address, or with that of
    the server's gateway if it comes through the Docker host.
    """
    source = _parse(address)
    if source is None:
        return "it is not known where this comes from"
    if source.is_loopback:  # which no build can have, so this needs no answer from Docker
        return None
    if network is None:
        return "Docker has not answered yet"
    if not network.subnets:
        return "Docker does not tell which addresses builds have"
    # Before the subnets: the gateway is in them if the server is on the network of the builds.
    if str(source) in gateways:
        if from_host:  # also on that network, as on Docker Desktop
            return None
        return (
            "nobody can sign in from the Docker host, as builds look the same: "
            "sign_in_from_host in the server's configuration allows it"
        )
    if any(source in ip_network(subnet, strict=False) for subnet in network.subnets):
        return "nobody can sign in from the network of the builds"
    return None
