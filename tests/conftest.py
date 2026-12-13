"""Test-wide setup.

- The server reads the invented test configuration (simulated mode), never the
  real config.toml (customer_mode there would otherwise change which tools are
  registered).
- No network: any connection to a non-loopback address fails the test. The
  loopback is allowed because the asyncio event loop uses a local socket pair
  on Windows.
- The OS credential manager is never read.
"""
import os
import socket
from pathlib import Path

import pytest

os.environ["SAP_B1_MCP_CONFIG"] = str(Path(__file__).parent / "fixtures" / "availability_config.toml")

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class NetworkBlocked(RuntimeError):
    pass


def _host(address) -> str:
    return str(address[0]) if isinstance(address, tuple) else str(address)


@pytest.fixture(autouse=True)
def no_network_no_keyring(monkeypatch):
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and _host(address) not in _LOOPBACK:
            raise NetworkBlocked(f"Network access during tests: {address!r}")
        return real_connect(self, address)

    def guarded_connect_ex(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and _host(address) not in _LOOPBACK:
            raise NetworkBlocked(f"Network access during tests: {address!r}")
        return real_connect_ex(self, address)

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host not in _LOOPBACK and host is not None:
            raise NetworkBlocked(f"DNS lookup during tests: {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)

    try:
        import keyring
    except ImportError:  # pragma: no cover
        return

    def no_keyring(*args, **kwargs):
        raise AssertionError("The OS credential manager must not be read in tests")
    monkeypatch.setattr(keyring, "get_password", no_keyring)
