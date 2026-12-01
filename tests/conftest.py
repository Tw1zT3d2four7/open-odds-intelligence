"""Test-wide network guard: provider tests must never spend live API quota."""
import ipaddress
import socket

import pytest


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch):
    """Allow loopback-only test servers; reject outbound DNS and socket connects."""
    original_getaddrinfo = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def is_loopback(host):
        if str(host).lower() == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except (TypeError, ValueError):
            return False

    def guarded_getaddrinfo(host, *args, **kwargs):
        if not is_loopback(host):
            raise RuntimeError(
                f"External network access is disabled in tests: DNS lookup for {host!r}"
            )
        return original_getaddrinfo(host, *args, **kwargs)

    def guarded_connect(sock, address):
        host = address[0] if isinstance(address, tuple) and address else address
        if not is_loopback(host):
            raise RuntimeError(
                f"External network access is disabled in tests: connect to {host!r}"
            )
        return original_connect(sock, address)

    def guarded_connect_ex(sock, address):
        host = address[0] if isinstance(address, tuple) and address else address
        if not is_loopback(host):
            raise RuntimeError(
                f"External network access is disabled in tests: connect_ex to {host!r}"
            )
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
