"""Tests for the rule services and the traffic route kill switch."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.unifi_network_rules.services import rule_services
from custom_components.unifi_network_rules.switches.traffic_route import UnifiTrafficRouteKillSwitch
from custom_components.unifi_network_rules.udm.api import UDMAPI

RULE_ID = "0123456789abcdef01234567"

# rule type -> (getter, setter, position of the target state in the setter's arguments)
RULE_TYPES = {
    "firewall_policies": ("get_firewall_policies", "toggle_firewall_policy", 1),
    "traffic_rules": ("get_traffic_rules", "toggle_traffic_rule", 1),
    "port_forwards": ("get_port_forwards", "toggle_port_forward", 1),
    "traffic_routes": ("get_traffic_routes", "toggle_traffic_route", 1),
    "legacy_firewall_rules": ("get_legacy_firewall_rules", "toggle_legacy_firewall_rule", 1),
    "qos_rules": ("get_qos_rules", "toggle_qos_rule", 1),
    "wlans": ("get_wlans", "toggle_wlan", 1),
    "vpn_clients": ("get_vpn_clients", "toggle_vpn_config", 1),
    "vpn_servers": ("get_vpn_servers", "toggle_vpn_config", 1),
    "port_profiles": ("get_port_profiles", "toggle_port_profile", 2),
    "devices": ("get_device_led_states", "set_device_led", 1),
    "nat_rules": ("get_nat_rules", "toggle_nat_rule", 1),
    "oon_policies": ("get_oon_policies", "toggle_oon_policy", 1),
}


@pytest.fixture
def api():
    """Return an API whose methods enforce their real signatures and whose queue runs operations at once."""
    api = create_autospec(UDMAPI, instance=True)

    async def queue_api_operation(operation, *args):
        future = asyncio.get_running_loop().create_future()
        try:
            future.set_result(await operation(*args))
        except Exception as err:
            future.set_exception(err)
        return future

    api.queue_api_operation.side_effect = queue_api_operation
    for getter, _, _ in RULE_TYPES.values():
        getattr(api, getter).return_value = []
    api.get_networks.return_value = []
    return api


@pytest.fixture
def coordinators(api):
    return {"entry": SimpleNamespace(api=api, data={}, async_refresh=AsyncMock())}


def make_rule(rule_type, enabled=False):
    if rule_type == "port_profiles":
        return {"_id": RULE_ID, "name": "Test rule", "enabled": enabled}
    return SimpleNamespace(
        id=RULE_ID, mac="aa:bb:cc:dd:ee:ff", name="Test rule", enabled=enabled, raw={"enabled": enabled}
    )


def call(**data):
    return SimpleNamespace(data=data)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("rule_type", RULE_TYPES)
async def test_toggle_rule_passes_requested_state(api, coordinators, rule_type, enabled):
    getter, setter, state_position = RULE_TYPES[rule_type]
    getattr(api, getter).return_value = [make_rule(rule_type, not enabled)]
    getattr(api, setter).return_value = True

    await rule_services.async_toggle_rule(
        MagicMock(), coordinators, call(rule_id=RULE_ID, enabled=enabled, rule_type=rule_type)
    )

    getattr(api, setter).assert_awaited_once()
    assert getattr(api, setter).await_args.args[state_position] is enabled


async def test_toggle_rule_sets_network_state(api, coordinators):
    api.get_networks.return_value = [make_rule("networks")]
    api.update_network.return_value = True

    await rule_services.async_toggle_rule(
        MagicMock(), coordinators, call(rule_id=RULE_ID, enabled=True, rule_type="networks")
    )

    assert api.update_network.await_args.args[0].raw["enabled"] is True


async def test_toggle_rule_detects_type(api, coordinators):
    api.get_nat_rules.return_value = [make_rule("nat_rules")]
    api.toggle_nat_rule.return_value = True

    await rule_services.async_toggle_rule(MagicMock(), coordinators, call(rule_id=RULE_ID, enabled=True))

    api.toggle_nat_rule.assert_awaited_once()


@pytest.mark.parametrize("outcome", [{"return_value": False}, {"side_effect": RuntimeError("boom")}])
async def test_toggle_rule_raises_when_api_fails(api, coordinators, outcome):
    api.get_qos_rules.return_value = [make_rule("qos_rules")]
    api.toggle_qos_rule.configure_mock(**outcome)

    with pytest.raises(HomeAssistantError, match="Failed to toggle rule"):
        await rule_services.async_toggle_rule(
            MagicMock(), coordinators, call(rule_id=RULE_ID, enabled=True, rule_type="qos_rules")
        )


async def test_delete_rule_raises_when_api_fails(api, coordinators):
    api.remove_qos_rule.return_value = False

    with pytest.raises(HomeAssistantError, match="Failed to delete rule"):
        await rule_services.async_delete_rule(MagicMock(), coordinators, call(rule_id=RULE_ID, rule_type="qos_rules"))


async def test_delete_rule_without_type_tries_the_next_type(api, coordinators):
    api.remove_firewall_policy.return_value = False
    api.remove_traffic_rule.return_value = True

    await rule_services.async_delete_rule(MagicMock(), coordinators, call(rule_id=RULE_ID))

    api.remove_traffic_rule.assert_awaited_once_with(RULE_ID)


@pytest.fixture
def empty_entity_registry():
    registry = SimpleNamespace(entities={}, async_get_entity_id=lambda *_: None)
    with patch.object(rule_services, "async_get_entity_registry", return_value=registry):
        yield


@pytest.mark.usefixtures("empty_entity_registry")
async def test_bulk_update_sets_only_matching_rules_in_other_state(api, coordinators):
    other = make_rule("qos_rules")
    other.name = "Something else"
    coordinators["entry"].data = {
        "qos_rules": [make_rule("qos_rules"), other],
        "nat_rules": [make_rule("nat_rules", enabled=True)],
        "static_routes": [make_rule("static_routes")],
        "firewall_zones": [SimpleNamespace(id="zone", name="Test zone")],
    }
    api.toggle_qos_rule.return_value = True
    api.toggle_static_route.return_value = True

    await rule_services.async_bulk_update_rules(MagicMock(), coordinators, call(name_filter="test", state=True))

    api.toggle_qos_rule.assert_awaited_once()
    assert api.toggle_qos_rule.await_args.args[1] is True
    api.toggle_static_route.assert_awaited_once()
    api.toggle_nat_rule.assert_not_awaited()


@pytest.mark.usefixtures("empty_entity_registry")
async def test_bulk_update_raises_when_a_rule_fails(api, coordinators):
    coordinators["entry"].data = {"qos_rules": [make_rule("qos_rules")], "nat_rules": [make_rule("nat_rules")]}
    api.toggle_qos_rule.return_value = False
    api.toggle_nat_rule.return_value = True

    with pytest.raises(HomeAssistantError, match="Failed to update 1 of 2 rules"):
        await rule_services.async_bulk_update_rules(MagicMock(), coordinators, call(name_filter="test", state=True))

    api.toggle_nat_rule.assert_awaited_once()
    coordinators["entry"].async_refresh.assert_awaited_once()


@pytest.mark.parametrize("enable", [True, False])
async def test_kill_switch_passes_requested_state(api, enable):
    route = SimpleNamespace(id=RULE_ID)
    api.toggle_traffic_route_kill_switch.return_value = True
    switch = MagicMock()
    switch.coordinator.api = api
    switch._get_current_rule.return_value = route

    await UnifiTrafficRouteKillSwitch._async_toggle_rule(switch, enable)

    api.toggle_traffic_route_kill_switch.assert_awaited_once_with(route, enable)
