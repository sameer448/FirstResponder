"""Outbound HTTP that cannot be pointed at internal systems.

Workflow steps and webhooks send requests to addresses that people configure.
GuardedSession refuses to talk to anything but the public internet, unless a
connection or webhook explicitly allows its private network. The check is
made on the address actually connected to (after DNS resolution, at connect
time), so a hostname that resolves to an internal address, or changes what it
resolves to between a check and the request, is still refused. IPv4-mapped
IPv6 addresses are unwrapped first.

Proxy settings from the environment are ignored: outbound calls go direct, so
the address checked is the address talked to.
"""

from __future__ import annotations

import ipaddress

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool


class BlockedDestination(Exception):
    """The destination is not on the public internet and private addresses are not allowed."""


def public_address(address: str) -> bool:
    """True for a globally routable unicast address. False for private, loopback,
    link-local (including 169.254.169.254, cloud metadata), carrier-grade NAT,
    multicast, reserved, documentation and unspecified addresses."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _check(sock) -> None:
    peer = sock.getpeername()[0]
    if not public_address(peer):
        sock.close()
        raise BlockedDestination(f"refused to connect to {peer}: not a public internet address "
                                 "(allow_private_network is off for this destination)")


class _GuardedHTTPConnection(HTTPConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _check(sock)
        return sock


class _GuardedHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _check(sock)            # before the TLS handshake: nothing has been sent yet
        return sock


class _GuardedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection


class _GuardedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection


class _GuardedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _GuardedHTTPPool, "https": _GuardedHTTPSPool}


def guarded_session(*, allow_private_network: bool = False) -> requests.Session:
    """A requests session for configured destinations. Without
    allow_private_network, connections to non-public addresses raise
    BlockedDestination before anything is sent."""
    session = requests.Session()
    session.trust_env = False   # no proxies or .netrc from the environment
    if not allow_private_network:
        adapter = _GuardedAdapter()
        session.mount("http://", adapter)
        session.mount("https://", adapter)
    return session
