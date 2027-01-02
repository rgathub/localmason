"""The firewall rules of a build's network.

A short-lived container that shares the network of a build runs this with a plan, as root with only
NET_ADMIN, and ends. It fails unless the rules that it reads back are the ones that it set, as no
step may start without them. Only the table "filter" is ever written: Docker's own name lookup lives
in "nat".
"""

import ipaddress
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

RESOLV_CONF = Path("/etc/resolv.conf")
IF_INET6 = Path("/proc/net/if_inet6")  # the IPv6 addresses here, if the kernel has IPv6 at all
DOCKER_RESOLVER = "127.0.0.11"
# The IPv4 ranges that are private, link-local or special in another way.
BLOCKED = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
ESTABLISHED = "-m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"


@dataclass(frozen=True)
class Plan:
    block: bool  # whether private addresses are blocked
    packages: tuple[str, ...]  # the IPv4 subnets of the package network
    hosts: tuple[str, ...]  # the addresses of this machine in them
    ports: tuple[int, ...]  # what a build may reach on them
    allow: tuple[tuple[str, int], ...]  # further IPv4 addresses and ports

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> "Plan":
        values = json.loads(text)
        if not isinstance(values["block"], bool):  # or null or "" would open everything
            raise ValueError("block is neither true nor false")
        return cls(
            block=values["block"],
            packages=tuple(values["packages"]),
            hosts=tuple(values["hosts"]),
            ports=tuple(values["ports"]),
            allow=tuple((address, port) for address, port in values["allow"]),
        )


def _ipv4(text: str) -> ipaddress.IPv4Address | None:
    try:
        return ipaddress.IPv4Address(text)
    except ValueError:
        return None


def resolvers(resolv_conf: str) -> list[str]:
    """The name servers that a build itself has to reach, from its resolv.conf."""
    lines = [line.split() for line in resolv_conf.splitlines()]
    named = [words[1] for words in lines if len(words) > 1 and words[0] == "nameserver"]
    if DOCKER_RESOLVER in named:
        # Docker asks the servers written as host(...) from the host's network, and the others from
        # the container's own, where the rules apply.
        for listed in re.findall(r"^# ExtServers: \[(.*)\]", resolv_conf, re.MULTILINE):
            named += listed.split()
    found = (_ipv4(name) for name in named)
    return list(dict.fromkeys(str(a) for a in found if a and not a.is_loopback))


def _table(output: str, rules: list[str]) -> str:
    """Input of iptables-restore. Nothing comes in or passes through but what a rule accepts."""
    lines = ["*filter", ":INPUT DROP [0:0]", ":FORWARD DROP [0:0]", f":OUTPUT {output} [0:0]"]
    return "\n".join([*lines, *rules, "COMMIT", ""])


def rules4(plan: Plan, resolvers: list[str]) -> str:
    rules = [
        "-A INPUT -i lo -j ACCEPT",
        f"-A INPUT {ESTABLISHED}",
        "-A OUTPUT -o lo -j ACCEPT",
        f"-A OUTPUT {ESTABLISHED}",
    ]
    if plan.block:
        opened = [(address, protocol, 53) for address in resolvers for protocol in ("udp", "tcp")]
        opened += [(address, "tcp", port) for address, port in plan.allow]
        rules += [
            f"-A OUTPUT -d {to} -p {protocol} --dport {port} -j ACCEPT"
            for to, protocol, port in opened
        ]
        # First, as the subnets hold them. Else whatever listens on all addresses of this machine
        # could be reached on the ports of the package cache.
        rules += [f"-A OUTPUT -d {host} -j REJECT" for host in plan.hosts]
        rules += [
            f"-A OUTPUT -d {subnet} -p tcp --dport {port} -j ACCEPT"
            for subnet in plan.packages
            for port in plan.ports
        ]
        rules += [f"-A OUTPUT -d {network} -j REJECT" for network in BLOCKED]
    return _table("ACCEPT", rules)


def rules6() -> str:
    """All of IPv6 is closed, as devices at home can have public addresses."""
    return _table("DROP", ["-A INPUT -i lo -j ACCEPT", "-A OUTPUT -o lo -j ACCEPT"])


def _run(command: list[str], text: str | None = None) -> str:
    result = subprocess.run(command, input=text, capture_output=True, text=True)
    if result.returncode:
        # Lines starting "#" only warn, such as about the old rules of some hosts.
        said = [line for line in result.stderr.splitlines() if not line.startswith("#")]
        raise RuntimeError(f"{command[0]} failed with {result.returncode}: {' '.join(said)}")
    return result.stdout


def _shape(lines: list[str]) -> tuple[dict[str, str], Counter]:
    """The policy of each chain and how many rules it has.

    iptables writes a rule back in words of its own, so the rules themselves cannot be compared.
    """
    words = [line.split() for line in lines]
    policies = {w[0].lstrip(":"): w[1] for w in words if w and w[0].startswith(":")}
    policies |= {w[1]: w[2] for w in words if w and w[0] == "-P"}
    policies |= {w[1]: "-" for w in words if w and w[0] == "-N"}  # a chain that nobody asked for
    return policies, Counter(w[1] for w in words if w and w[0] == "-A")


def _apply(program: str, rules: str) -> None:
    _run([f"{program}-restore"], rules)
    if _shape(_run([program, "-S"]).splitlines()) != _shape(rules.splitlines()):
        raise RuntimeError(f"the rules that {program} reads back are not the ones that were set")


def _has_ipv6() -> bool:
    try:
        return bool(IF_INET6.read_text().strip())
    except FileNotFoundError:
        return False


def main(argv: list[str]) -> int:
    try:
        [text] = argv
        plan = Plan.from_json(text)
        names = resolvers(RESOLV_CONF.read_text(errors="replace")) if plan.block else []
        _apply("iptables", rules4(plan, names))
        if _has_ipv6():
            _apply("ip6tables", rules6())
    except Exception as error:  # whatever it is, no step may start
        reason = " ".join(str(error).split())
        print(f"cannot set the network rules: {type(error).__name__}: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
