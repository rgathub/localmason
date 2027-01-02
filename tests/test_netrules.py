"""The firewall rules of a build's network."""

import ipaddress
import json
import subprocess
from dataclasses import replace

import pytest

from localmason.server import netrules
from localmason.server.netrules import Plan, resolvers, rules4, rules6

PLAN = Plan(True, ("198.51.100.0/24",), ("198.51.100.1",), (3128,), (("192.0.2.5", 5432),))
DOCKER = "nameserver 127.0.0.11\noptions ndots:0\n"
# As iptables says on a host that has the old rules too, which is neither a rule nor a failure.
WARNING = "# Warning: iptables-legacy tables present, use iptables-legacy to see them\n"


def chain(rules, name):
    return [line for line in rules.splitlines() if line.startswith(f"-A {name} ")]


def policies(rules):
    return {line.split()[0][1:]: line.split()[1] for line in rules.splitlines() if line[0] == ":"}


def test_host_resolvers_are_not_allowed():
    assert resolvers(DOCKER + "# ExtServers: [host(192.0.2.1)]\n") == []


def test_resolvers_asked_from_the_container_are_allowed():
    assert resolvers(DOCKER + "# ExtServers: [192.0.2.1 host(192.0.2.2)]\n") == ["192.0.2.1"]


def test_a_plain_resolv_conf():
    assert resolvers("nameserver 192.0.2.1\nnameserver 2001:db8::1\n") == ["192.0.2.1"]


def test_external_servers_count_only_with_docker_s_own():
    assert resolvers("nameserver 192.0.2.1\n# ExtServers: [192.0.2.2]\n") == ["192.0.2.1"]


def test_what_is_allowed_comes_before_what_is_blocked():
    output = chain(rules4(PLAN, ["192.0.2.1"]), "OUTPUT")
    blocked = [f"-A OUTPUT -d {network} -j REJECT" for network in netrules.BLOCKED]
    assert output[-len(blocked) :] == blocked
    assert output[: -len(blocked)] == [
        "-A OUTPUT -o lo -j ACCEPT",
        "-A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        "-A OUTPUT -d 192.0.2.1 -p udp --dport 53 -j ACCEPT",
        "-A OUTPUT -d 192.0.2.1 -p tcp --dport 53 -j ACCEPT",
        "-A OUTPUT -d 192.0.2.5 -p tcp --dport 5432 -j ACCEPT",
        # The machine itself is in the subnet of the package cache.
        "-A OUTPUT -d 198.51.100.1 -j REJECT",
        "-A OUTPUT -d 198.51.100.0/24 -p tcp --dport 3128 -j ACCEPT",
    ]


INSIDE = {
    "0.0.0.0/8": "0.1.2.3",
    "10.0.0.0/8": "10.255.1.2",
    "100.64.0.0/10": "100.127.1.2",
    "127.0.0.0/8": "127.1.2.3",
    "169.254.0.0/16": "169.254.169.254",
    "172.16.0.0/12": "172.31.1.2",
    "192.0.0.0/24": "192.0.0.8",
    "192.168.0.0/16": "192.168.255.1",
    "198.18.0.0/15": "198.19.1.2",
    "224.0.0.0/4": "239.255.255.250",
    "240.0.0.0/4": "255.255.255.255",
}


def refusing(address):
    """The blocked ranges that an address is in."""
    rules = chain(rules4(PLAN, []), "OUTPUT")
    blocked = [rule.split()[3] for rule in rules if rule.endswith("-j REJECT")]
    address = ipaddress.IPv4Address(address)
    return [each for each in blocked if address in ipaddress.IPv4Network(each)]


@pytest.mark.parametrize(("network", "address"), INSIDE.items())
def test_every_private_range_is_blocked(network, address):
    assert refusing(address) == [network]


def test_no_other_range_is_blocked():
    assert set(netrules.BLOCKED) == set(INSIDE)
    for address in ("9.255.255.255", "100.128.0.1", "172.32.0.1", "192.0.1.1", "198.20.0.1"):
        assert refusing(address) == []


def test_without_the_block_builds_are_still_apart():
    rules = rules4(replace(PLAN, block=False), ["192.0.2.1"])
    assert policies(rules) == {"INPUT": "DROP", "FORWARD": "DROP", "OUTPUT": "ACCEPT"}
    assert "REJECT" not in rules
    assert len(chain(rules, "INPUT")) == len(chain(rules, "OUTPUT")) == 2
    assert chain(rules, "FORWARD") == []


def test_ipv6_is_only_the_container_itself():
    rules = rules6()
    assert policies(rules) == {"INPUT": "DROP", "FORWARD": "DROP", "OUTPUT": "DROP"}
    assert [line for line in rules.splitlines() if line.startswith("-A ")] == [
        "-A INPUT -i lo -j ACCEPT",
        "-A OUTPUT -o lo -j ACCEPT",
    ]


def test_nat_is_never_touched():
    """Docker's own name lookup lives there."""
    for rules in (rules4(PLAN, ["192.0.2.1"]), rules6()):
        assert "*nat" not in rules
        assert [line for line in rules.splitlines() if line.startswith("*")] == ["*filter"]
        assert rules.endswith("\nCOMMIT\n")


def test_a_plan_survives_json():
    assert Plan.from_json(PLAN.to_json()) == PLAN


class Iptables:
    """subprocess.run as the iptables programs, which keep what they are given."""

    def __init__(self):
        self.commands = []
        self.rules = {}
        self.change = lambda tool, listing: listing
        self.fail = None

    def __call__(self, command, **options):
        tool = command[0].removesuffix("-restore")
        self.commands.append(command)
        if command[0] == self.fail:
            return subprocess.CompletedProcess(command, 2, "", WARNING + "no\nsuch thing\n")
        if command[0].endswith("-restore"):
            self.rules[tool] = options["input"]
            return subprocess.CompletedProcess(command, 0, "", WARNING)
        assert command[1:] == ["-S"]
        listing = [f"-P {name} {policy}" for name, policy in policies(self.rules[tool]).items()]
        listing += [line for line in self.rules[tool].splitlines() if line.startswith("-A ")]
        listing = self.change(tool, listing)
        return subprocess.CompletedProcess(command, 0, WARNING + "\n".join(listing), WARNING)


@pytest.fixture
def iptables(monkeypatch, tmp_path):
    fake = Iptables()
    monkeypatch.setattr(subprocess, "run", fake)
    (tmp_path / "resolv.conf").write_text("nameserver 192.0.2.1\n")
    (tmp_path / "if_inet6").write_text("0" * 31 + "1 01 80 10 80 lo\n")
    monkeypatch.setattr(netrules, "RESOLV_CONF", tmp_path / "resolv.conf")
    monkeypatch.setattr(netrules, "IF_INET6", tmp_path / "if_inet6")
    return fake


def test_main_sets_the_rules_and_reads_them_back(iptables, capsys):
    assert netrules.main([PLAN.to_json()]) == 0
    assert iptables.rules == {"iptables": rules4(PLAN, ["192.0.2.1"]), "ip6tables": rules6()}
    assert ["iptables", "-S"] in iptables.commands and ["ip6tables", "-S"] in iptables.commands
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("tool", ["iptables", "ip6tables"])
@pytest.mark.parametrize(
    "change",
    [
        lambda listing: listing[:-1],
        lambda listing: [*listing, "-A FORWARD -j ACCEPT"],
        lambda listing: [*listing, "-N OTHER"],
        lambda listing: [line.replace("-P INPUT DROP", "-P INPUT ACCEPT") for line in listing],
        lambda listing: [],
    ],
    ids=["rule-gone", "rule-more", "chain-more", "policy", "nothing"],
)
def test_main_fails_if_the_rules_read_back_differ(iptables, capsys, tool, change):
    iptables.change = lambda which, listing: change(listing) if which == tool else listing
    assert netrules.main([PLAN.to_json()]) == 1
    assert capsys.readouterr().err.count("\n") == 1


@pytest.mark.parametrize("program", ["iptables-restore", "ip6tables-restore", "iptables"])
def test_main_says_in_one_line_why_it_failed(iptables, capsys, program):
    iptables.fail = program
    assert netrules.main([PLAN.to_json()]) == 1
    error = capsys.readouterr().err
    assert error.count("\n") == 1 and program in error and "no such thing" in error
    assert "Warning" not in error


def test_main_closes_ipv6_also_without_the_block(iptables):
    plan = replace(PLAN, block=False)
    assert netrules.main([plan.to_json()]) == 0
    assert iptables.rules == {"iptables": rules4(plan, []), "ip6tables": rules6()}


@pytest.mark.parametrize("block", [0, 1, None, "", "false", []])
def test_a_block_that_is_neither_true_nor_false_is_refused(iptables, block):
    """One that only counts as false would leave everything open."""
    text = json.dumps(json.loads(PLAN.to_json()) | {"block": block})
    with pytest.raises(ValueError, match="block"):
        Plan.from_json(text)
    assert netrules.main([text]) == 1 and iptables.commands == []


@pytest.mark.parametrize("argv", [[], ["not json"], ["{}"], ["[]"]])
def test_main_refuses_what_is_not_a_plan(iptables, capsys, argv):
    assert netrules.main(argv) == 1
    assert capsys.readouterr().err.count("\n") == 1
    assert iptables.commands == []


@pytest.mark.parametrize("content", [None, ""])
def test_a_kernel_without_ipv6_needs_no_rules_for_it(iptables, content):
    netrules.IF_INET6.unlink()
    if content is not None:
        netrules.IF_INET6.write_text(content)
    assert netrules.main([PLAN.to_json()]) == 0
    assert {command[0] for command in iptables.commands} == {"iptables-restore", "iptables"}
