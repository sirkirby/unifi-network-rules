"""Tests for the restore service."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.unifi_network_rules.const import BACKUP_LOCATION
from custom_components.unifi_network_rules.services import backup_services
from custom_components.unifi_network_rules.udm.api import UDMAPI

RULE_ID = "0123456789abcdef01234567"
OTHER_ID = "89abcdef0123456701234567"

# collection -> (update method, create method)
COLLECTIONS = {
    "firewall_policies": ("update_firewall_policy", "add_firewall_policy"),
    "traffic_rules": ("update_traffic_rule", "add_traffic_rule"),
    "port_forwards": ("update_port_forward", "add_port_forward"),
    "legacy_firewall_rules": ("update_legacy_firewall_rule", "add_legacy_firewall_rule"),
    "traffic_routes": ("update_traffic_route", "add_traffic_route"),
    "nat_rules": ("update_nat_rule", None),
    "static_routes": ("update_static_route", "add_static_route"),
    "qos_rules": ("update_qos_rule", "add_qos_rule"),
    "vpn_clients": ("update_vpn_client", "add_vpn_client"),
    "port_profiles": ("update_port_profile", "add_port_profile"),
    "networks": ("update_network", None),
    "oon_policies": ("update_oon_policy", "add_oon_policy"),
}
CREATABLE = [collection for collection, (_, add) in COLLECTIONS.items() if add]


def rule(rule_id=RULE_ID, **data):
    return {"_id": rule_id, "name": "Test rule", "enabled": True, **data}


def existing(*rules):
    return [SimpleNamespace(id=raw["_id"], raw=raw) for raw in rules]


@pytest.fixture
def api():
    """Return an API that only has the real methods, accepts every write and runs queued operations at once."""
    api = create_autospec(UDMAPI, instance=True, host="192.0.2.1")

    async def queue_api_operation(operation, *args):
        future = asyncio.get_running_loop().create_future()
        try:
            future.set_result(await operation(*args))
        except Exception as err:
            future.set_exception(err)
        return future

    api.queue_api_operation.side_effect = queue_api_operation
    for update, add in COLLECTIONS.values():
        getattr(api, update).return_value = True
        if add:
            getattr(api, add).return_value = {"_id": "new"}
    return api


@pytest.fixture
def coordinator(api):
    return SimpleNamespace(api=api, data={}, async_refresh=AsyncMock())


@pytest.fixture
def restore(tmp_path, coordinator):
    """Return a function that restores the given backed-up rules."""
    hass = SimpleNamespace(config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))))
    backup_path = tmp_path / BACKUP_LOCATION / "backup.json"
    backup_path.parent.mkdir(parents=True, exist_ok=True)

    async def run(rules, **data):
        backup_path.write_text(json.dumps({"rules": rules}))
        return await backup_services.async_restore_rules_service(
            hass, {"entry": coordinator}, SimpleNamespace(data={"filename": "backup", **data})
        )

    return run


@pytest.mark.parametrize("collection", CREATABLE)
async def test_creates_missing_rules_without_their_id(api, restore, collection):
    result = await restore({collection: [rule()]})

    getattr(api, COLLECTIONS[collection][1]).assert_awaited_once_with({"name": "Test rule", "enabled": True})
    assert result["restore_counts"] == {collection: 1}
    assert result["total_skipped"] == 0


@pytest.mark.parametrize("collection", COLLECTIONS)
async def test_force_restore_updates_existing_rules(api, coordinator, restore, collection):
    coordinator.data = {collection: existing(rule(enabled=False))}

    result = await restore({collection: [rule()]}, force_restore=True)

    update = getattr(api, COLLECTIONS[collection][0])
    update.assert_awaited_once()
    sent = update.await_args.args[0]
    assert (sent if isinstance(sent, dict) else sent.raw).items() >= rule().items()
    assert result["total_restored"] == 1


@pytest.mark.parametrize("collection", COLLECTIONS)
async def test_existing_rules_are_only_counted_as_skipped(api, coordinator, restore, collection):
    coordinator.data = {collection: existing(rule())}

    result = await restore({collection: [rule()]})

    api.queue_api_operation.assert_not_awaited()
    assert result["total_restored"] == 0
    assert result["total_skipped"] == 1


@pytest.mark.parametrize("outcome", [{"return_value": None}, {"side_effect": RuntimeError("boom")}])
async def test_raises_after_trying_every_rule(api, coordinator, restore, outcome):
    api.add_qos_rule.configure_mock(**outcome)

    with pytest.raises(HomeAssistantError, match=r"Failed to restore 1 of 2 rules from backup\.json"):
        await restore({"qos_rules": [rule()], "oon_policies": [rule()]})

    api.add_oon_policy.assert_awaited_once()
    assert coordinator.async_refresh.await_count == 2


@pytest.mark.parametrize("collection", ["nat_rules", "networks"])
async def test_raises_for_missing_rules_it_cannot_create(restore, collection):
    with pytest.raises(HomeAssistantError, match="Failed to restore 1 of 1 rules"):
        await restore({collection: [rule()]})


async def test_does_not_duplicate_rules_when_reading_them_failed(api, coordinator, restore):
    coordinator.data = {"firewall_policies": existing(rule())}

    async def failed_read():
        coordinator.data = {"firewall_policies": []}

    coordinator.async_refresh.side_effect = failed_read

    with pytest.raises(HomeAssistantError, match="Failed to restore 1 of 1 rules"):
        await restore({"firewall_policies": [rule()]})
    api.add_firewall_policy.assert_not_awaited()

    # The controller still has none on the next attempt, so they really were deleted
    await restore({"firewall_policies": [rule()]})
    api.add_firewall_policy.assert_awaited_once()


async def test_rule_types_filter(api, restore):
    result = await restore(
        {"static_routes": [rule()], "traffic_routes": [rule()], "qos_rules": [rule()]}, rule_types=["route"]
    )

    api.add_static_route.assert_awaited_once()
    api.add_traffic_route.assert_awaited_once()
    api.add_qos_rule.assert_not_awaited()
    assert (result["total_restored"], result["total_skipped"]) == (2, 1)


async def test_rule_ids_filter(api, restore):
    await restore({"qos_rules": [rule(), rule(OTHER_ID, name="Other")]}, rule_ids=[f"switch.unr_qos_rule_{OTHER_ID}"])

    api.add_qos_rule.assert_awaited_once_with({"name": "Other", "enabled": True})


async def test_name_filter_matches_rules_that_only_have_a_description(api, restore):
    routes = [{"_id": RULE_ID, "description": "Guest VPN"}, {"_id": OTHER_ID, "description": "Work VPN"}]

    await restore({"traffic_routes": routes}, name_filter="guest")

    api.add_traffic_route.assert_awaited_once_with({"description": "Guest VPN"})


async def test_restores_oon_policies_identified_by_id(api, restore):
    await restore({"oon_policies": [{"id": RULE_ID, "name": "Policy"}]})

    api.add_oon_policy.assert_awaited_once_with({"name": "Policy"})


async def test_types_that_cannot_be_restored_are_not_reported_as_restored(api, restore):
    result = await restore({"wlans": [rule()]})

    api.queue_api_operation.assert_not_awaited()
    assert result["rule_types_restored"] == []
