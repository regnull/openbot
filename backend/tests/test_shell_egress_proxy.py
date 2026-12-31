"""The egress proxy's policy, without Docker (#450).

The proxy is what makes the `egress` network mode enforceable, so its decision function is tested
directly: which hosts an allowlist admits, which addresses may be reached, and what the refusal says.
The parts that need real sockets (the CONNECT loop and its relay) are exercised by the live tests in
`test_shell_container_live.py` under the `docker` marker, where a real container drives a real proxy.
"""
from __future__ import annotations

import pytest

from openbot.tools.builtin import shell_egress_proxy as proxy

ALLOW = ("github.com", "pypi.org", "api.github.com")


# --- which hosts an allowlist admits ---------------------------------------------------------------

@pytest.mark.parametrize("host", ["github.com", "api.github.com", "pypi.org"])
def test_listed_hosts_are_allowed(host):
    assert proxy.allowed_host(host, ALLOW)


@pytest.mark.parametrize("host", ["api.github.com", "codeload.github.com", "objects.githubusercontent.com"])
def test_a_parent_name_allows_its_subdomains(host):
    # A checkout fetches from several names under one parent, and a list that had to name each would
    # both bloat and break as GitHub adds them.
    assert proxy.allowed_host(host, ALLOW + ("objects.githubusercontent.com",))


@pytest.mark.parametrize("host", ["evil.example.com", "github.com.evil.example", "notgithub.com",
                                 "example.com", "", "   "])
def test_unlisted_hosts_are_refused(host):
    assert not proxy.allowed_host(host, ALLOW)


def test_a_suffix_that_is_not_a_label_boundary_is_refused():
    # `notgithub.com` merely *ends with* github.com; only a whole-label suffix is a subdomain. This is
    # the check a naive `endswith` gets wrong, which is why it is pinned.
    assert not proxy.allowed_host("notgithub.com", ("github.com",))
    assert proxy.allowed_host("github.com", ("github.com",))


def test_matching_is_case_insensitive_and_ignores_a_dot():
    assert proxy.allowed_host("GitHub.COM", ("github.com",))
    assert proxy.allowed_host("api.github.com", (".github.com",))
    assert proxy.allowed_host("github.com.", ("github.com",))


def test_an_empty_allowlist_allows_nothing():
    # The failure mode this guards: an empty list read as "no restriction" instead of "no host".
    assert not proxy.allowed_host("github.com", ())


# --- which addresses may be reached ----------------------------------------------------------------

@pytest.mark.parametrize("address", ["140.82.121.4", "1.1.1.1", "8.8.8.8", "2606:4700::1111"])
def test_public_addresses_are_allowed(address):
    assert proxy.public_address(address)


@pytest.mark.parametrize("address", [
    "127.0.0.1",        # OpenBot's own API
    "::1",              # ...and its IPv6 form
    "192.168.86.63",    # the LAN
    "10.0.0.5",
    "172.17.0.1",       # a Docker bridge gateway
    "169.254.169.254",  # link-local: the cloud metadata endpoint
    "0.0.0.0", "::",
])
def test_private_loopback_and_link_local_addresses_are_refused(address):
    assert not proxy.public_address(address)


def test_a_non_address_is_refused():
    assert not proxy.public_address("not-an-ip")
    assert not proxy.public_address("")


# --- the whole decision, and what a refusal says (criterion 4) --------------------------------------

def test_a_listed_host_on_an_allowed_port_is_admitted():
    ok, why = proxy.decide("api.github.com", 443, ALLOW)
    assert ok and "api.github.com" in why


def test_an_unlisted_host_is_refused_with_an_actionable_reason():
    ok, why = proxy.decide("evil.example.com", 443, ALLOW)
    assert not ok
    # The reason has to be usable on its own: the bot sees this line, not the code. It names the host
    # and what the policy does allow, so the next attempt can be a different one.
    assert "evil.example.com" in why
    assert "allowlist" in why
    assert "github.com" in why


def test_an_unlisted_port_is_refused():
    # An allowed host must not become a tunnel to a service neither side allowed (a database, Redis,
    # the Docker API on 2375).
    ok, why = proxy.decide("github.com", 5432, ALLOW)
    assert not ok
    assert "5432" in why


@pytest.mark.parametrize("port", [22, 443, 9418])
def test_the_ports_a_checkout_needs_are_allowed(port):
    assert proxy.decide("github.com", port, ALLOW)[0]


def test_a_request_with_no_host_is_refused():
    ok, why = proxy.decide("", 443, ALLOW)
    assert not ok and "host" in why


def test_resolve_checks_every_address_and_refuses_a_private_one(monkeypatch):
    """A name that resolves to both a public and a private address must be refused outright: the
    public answer working must not make the private one reachable, and the connection is made to a
    *checked* address so a second, different answer cannot be used (DNS rebinding)."""
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.121.4", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
    ])
    address, why = proxy.resolve_public("github.com", 443)
    assert address is None
    assert "127.0.0.1" in why and "not a public address" in why


def test_resolve_returns_the_address_it_checked(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.121.4", 443)),
    ])
    address, why = proxy.resolve_public("github.com", 443)
    assert address == "140.82.121.4" and "140.82.121.4" in why


def test_a_name_that_does_not_resolve_is_refused_not_an_error(monkeypatch):
    import socket

    def fail(*a, **k):
        raise socket.gaierror("Name or service not known")
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    address, why = proxy.resolve_public("nope.example", 443)
    assert address is None and "could not resolve" in why
