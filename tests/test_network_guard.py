"""The simulated suite resolves local names and numeric addresses only."""

import socket

import pytest


@pytest.mark.parametrize("host", ["guard-check.invalid", b"guard-check.invalid"])
def test_external_name_lookup_is_blocked(host):
    with pytest.raises(RuntimeError, match="Blocked a real name lookup"):
        socket.getaddrinfo(host, 443)


@pytest.mark.parametrize(
    "host", ["127.0.0.1%lo0", "192.0.2.1%1", b"127.0.0.1%lo0", "fe80::1%", "192.0.2.1.5"]
)
def test_malformed_address_is_blocked(host):
    with pytest.raises(RuntimeError, match="Blocked a real name lookup"):
        socket.getaddrinfo(host, 443)


def test_lookup_through_create_connection_is_blocked():
    with pytest.raises(RuntimeError, match="Blocked a real name lookup"):
        socket.create_connection(("guard-check.invalid", 443), timeout=1)


@pytest.mark.parametrize("host", [None, "localhost", b"localhost", "127.0.0.1", "192.0.2.1"])
def test_local_resolution_still_works(host):
    assert socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)


@pytest.mark.parametrize("host", ["::1", "fe80::1%1", b"fe80::1%1"])
def test_numeric_ipv6_resolution_still_works(host):
    found = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    assert found[0][0] == socket.AF_INET6
