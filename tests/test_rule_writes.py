"""Tests for creating, updating and removing rules through the UniFi API."""

import json
from types import SimpleNamespace

import pytest
from aiounifi.models.port_forward import PortForward

from custom_components.unifi_network_rules.models.firewall_rule import FirewallRule
from custom_components.unifi_network_rules.models.static_route import StaticRoute
from custom_components.unifi_network_rules.udm.api import UDMAPI

V1 = "/proxy/network/api/s/default"
V2 = "/proxy/network/v2/api/site/default"
NEW_ID = "0123456789abcdef01234567"

# create method -> collection path
CREATE_METHODS = {
    "add_firewall_policy": f"{V2}/firewall-policies",
    "add_traffic_rule": f"{V2}/trafficrules",
    "add_traffic_route": f"{V2}/trafficroutes",
    "add_qos_rule": f"{V2}/qos-rules",
    "add_oon_policy": f"{V2}/object-oriented-network-config",
    "add_port_forward": f"{V1}/rest/portforward",
    "add_legacy_firewall_rule": f"{V1}/rest/firewallrule",
    "add_static_route": f"{V1}/rest/routing",
    "add_vpn_client": f"{V1}/rest/networkconf",
}


class FakeController:
    """Controller that records requests and answers them in the v1 or v2 format, decoded by aiounifi."""

    def __init__(self) -> None:
        self.requests = []
        self.returns_data = True

    async def request(self, request):
        path = request.full_path("default", True)
        self.requests.append((request.method.upper(), path))
        items = [{**(request.data or {}), "_id": NEW_ID}] if self.returns_data else []
        if path.startswith(V2):
            body = items[0] if items else []
        else:
            body = {"meta": {"rc": "ok"}, "data": items}
        return request.decode(json.dumps(body).encode())


@pytest.fixture
def api() -> UDMAPI:
    api = UDMAPI(host="192.0.2.1", username="admin", password="password")
    api.controller = FakeController()
    return api


@pytest.mark.parametrize("method", CREATE_METHODS)
async def test_create_returns_the_created_object(api, method):
    path = CREATE_METHODS[method]

    created = await getattr(api, method)({"name": "Test", "enabled": True})

    assert api.controller.requests == [("POST", path)]
    assert created.raw["_id"] == NEW_ID
    assert created.raw["name"] == "Test"


@pytest.mark.parametrize("method", CREATE_METHODS)
async def test_create_fails_when_nothing_was_created(api, method):
    api.controller.returns_data = False

    assert await getattr(api, method)({"name": "Test", "enabled": True}) is None


@pytest.mark.parametrize(
    ("method", "argument", "expected"),
    [
        ("update_port_forward", PortForward({"_id": NEW_ID}), ("PUT", f"{V1}/rest/portforward/{NEW_ID}")),
        ("remove_port_forward", NEW_ID, ("DELETE", f"{V1}/rest/portforward/{NEW_ID}")),
        ("update_legacy_firewall_rule", FirewallRule({"_id": NEW_ID}), ("PUT", f"{V1}/rest/firewallrule/{NEW_ID}")),
        ("remove_legacy_firewall_rule", NEW_ID, ("DELETE", f"{V1}/rest/firewallrule/{NEW_ID}")),
        ("update_static_route", StaticRoute({"_id": NEW_ID}), ("PUT", f"{V1}/rest/routing/{NEW_ID}")),
        ("update_wlan", SimpleNamespace(id=NEW_ID, raw={"_id": NEW_ID}), ("PUT", f"{V1}/rest/wlanconf/{NEW_ID}")),
    ],
)
async def test_v1_write_paths(api, method, argument, expected):
    assert await getattr(api, method)(argument) is True
    assert api.controller.requests == [expected]


async def test_legacy_firewall_read_path(api):
    api.controller.returns_data = False

    assert await api.get_legacy_firewall_rules() == []
    assert api.controller.requests == [("GET", f"{V1}/rest/firewallrule")]
