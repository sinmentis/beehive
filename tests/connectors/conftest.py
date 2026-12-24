"""No connector test may depend on real DNS: the suite has to pass offline."""
from __future__ import annotations

import ipaddress

import pytest

PUBLIC_ADDRESS = "93.184.216.34"


def _fake_resolve(hostname: str) -> list[str]:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return [PUBLIC_ADDRESS]
    return [hostname]


@pytest.fixture(autouse=True)
def _offline_resolver(monkeypatch):
    """Every host name resolves to one public address. Address literals still resolve to
    themselves, so the address rules stay in force here, and a test about them sets its own
    resolver."""
    monkeypatch.setattr("beehive.url_safety._resolve", _fake_resolve)
