"""Rule services for UniFi Network Rules integration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_registry import async_get as async_get_entity_registry

from ..const import DOMAIN, LOGGER
from ..helpers.id_parser import parse_rule_id, validate_rule_type
from .constants import (
    CONF_NAME_FILTER,
    CONF_RULE_ID,
    CONF_RULE_TYPE,
    CONF_STATE,
    SERVICE_BULK_UPDATE,
    SERVICE_DELETE_RULE,
    SERVICE_TOGGLE_RULE,
)

# Schema for toggle_rule service
TOGGLE_RULE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_RULE_ID): cv.string,
        vol.Required("enabled"): cv.boolean,
        vol.Optional(CONF_RULE_TYPE): cv.string,
    }
)

# Schema for bulk_update_rules service
BULK_UPDATE_RULES_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_NAME_FILTER): cv.string,
        vol.Required(CONF_STATE): cv.boolean,
    }
)

# Schema for delete_rule service
DELETE_RULE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_RULE_ID): cv.string,
        vol.Optional(CONF_RULE_TYPE): cv.string,
    }
)


def find_entity_by_unique_id(hass: HomeAssistant, unique_id: str) -> str | None:
    """Find entity ID by its unique ID.

    Args:
        hass: Home Assistant instance
        unique_id: The unique ID to look for

    Returns:
        The entity ID if found, None otherwise
    """
    entity_registry = async_get_entity_registry(hass)
    entity_id = entity_registry.async_get_entity_id("switch", DOMAIN, unique_id)
    if entity_id:
        return entity_id
    return None


# API method that sets the enabled state of each rule type
_SET_STATE_METHODS = {
    "firewall_policies": "toggle_firewall_policy",
    "traffic_rules": "toggle_traffic_rule",
    "port_forwards": "toggle_port_forward",
    "traffic_routes": "toggle_traffic_route",
    "static_routes": "toggle_static_route",
    "legacy_firewall_rules": "toggle_legacy_firewall_rule",
    "qos_rules": "toggle_qos_rule",
    "wlans": "toggle_wlan",
    "vpn_clients": "toggle_vpn_config",
    "vpn_servers": "toggle_vpn_config",
    "devices": "set_device_led",
    "nat_rules": "toggle_nat_rule",
    "oon_policies": "toggle_oon_policy",
}
_SETTABLE_RULE_TYPES = {*_SET_STATE_METHODS, "port_profiles", "networks"}


async def _run_queued(api: Any, operation: Callable[..., Awaitable[Any]], *args: Any) -> bool:
    """Queue an API operation and wait for its outcome.

    queue_api_operation returns a future, which is truthy whatever the outcome, so it has to be awaited.
    """
    future = await api.queue_api_operation(operation, *args)
    return bool(await future)


async def _set_rule_state(api: Any, rule_type: str, rule_obj: Any, enabled: bool) -> bool:
    """Set a rule to an explicit enabled state.

    Args:
        api: The UDMAPI instance
        rule_type: Service rule type (e.g., "qos_rules")
        rule_obj: The rule object to change
        enabled: The desired state

    Returns:
        True if the API reported success, False otherwise
    """
    if rule_type == "networks":

        async def network_toggle_wrapper(network_obj: Any) -> bool:
            network_obj.raw["enabled"] = enabled
            return await api.update_network(network_obj)

        return await _run_queued(api, network_toggle_wrapper, rule_obj)

    if rule_type == "port_profiles":
        # No preferred native network: the API picks a default when enabling needs one
        return await _run_queued(api, api.toggle_port_profile, rule_obj, None, enabled)

    method = _SET_STATE_METHODS.get(rule_type)
    if method is None:
        LOGGER.error("Rule type %s cannot be enabled or disabled", rule_type)
        return False
    return await _run_queued(api, getattr(api, method), rule_obj, enabled)


async def async_toggle_rule(hass: HomeAssistant, coordinators: dict, call: ServiceCall) -> None:
    """Handle toggling a rule by ID."""
    rule_id = call.data[CONF_RULE_ID]
    enabled = call.data["enabled"]
    rule_type = call.data.get(CONF_RULE_TYPE)

    LOGGER.debug("Toggle rule service called with rule_id: %s, enabled: %s, rule_type: %s", rule_id, enabled, rule_type)

    # Check if we have any coordinators
    if not coordinators:
        LOGGER.error("No UniFi Network Rules coordinators available")
        return {"error": "No coordinators available"}

    # Get the rule based on its ID and type (from any coordinator)
    if not rule_id:
        raise HomeAssistantError("Rule ID is required")

    # Parse and normalize the rule ID using helper
    original_rule_id = rule_id  # Keep for logging
    LOGGER.debug("[TOGGLE_RULE] Original rule_id from automation: %s", original_rule_id)
    rule_id, detected_rule_type = parse_rule_id(rule_id, rule_type)
    LOGGER.debug("[TOGGLE_RULE] Parsed rule_id: %s, detected_type: %s", rule_id, detected_rule_type)

    # Validate we got a clean ID
    if not rule_id:
        raise HomeAssistantError(f"Invalid rule_id format: {original_rule_id}")

    # Use detected rule type if none was provided
    if not rule_type and detected_rule_type:
        rule_type = detected_rule_type

    # Validate rule type if provided
    if rule_type:
        LOGGER.debug("[TOGGLE_RULE] Validating rule_type: %s", rule_type)
        if not validate_rule_type(rule_type):
            raise HomeAssistantError(f"Unsupported rule type: {rule_type}")

    success = False

    # Function to get rule by ID for a specific rule type
    async def get_rule_by_id(api, rule_type, rule_id):
        if rule_type == "firewall_policies":
            policies = await api.get_firewall_policies(include_predefined=True)
            return next((p for p in policies if p.id == rule_id), None)
        elif rule_type == "traffic_rules":
            rules = await api.get_traffic_rules()
            return next((r for r in rules if r.id == rule_id), None)
        elif rule_type == "port_forwards":
            forwards = await api.get_port_forwards()
            return next((f for f in forwards if f.id == rule_id), None)
        elif rule_type == "traffic_routes":
            routes = await api.get_traffic_routes()
            return next((r for r in routes if r.id == rule_id), None)
        elif rule_type == "legacy_firewall_rules":
            rules = await api.get_legacy_firewall_rules()
            return next((r for r in rules if r.id == rule_id), None)
        elif rule_type == "qos_rules":
            rules = await api.get_qos_rules()
            return next((r for r in rules if r.id == rule_id), None)
        elif rule_type == "wlans":
            wlans = await api.get_wlans()
            return next((w for w in wlans if w.id == rule_id), None)
        elif rule_type == "vpn_clients":
            clients = await api.get_vpn_clients()
            return next((c for c in clients if c.id == rule_id), None)
        elif rule_type == "vpn_servers":
            servers = await api.get_vpn_servers()
            return next((s for s in servers if s.id == rule_id), None)
        elif rule_type == "port_profiles":
            profiles = await api.get_port_profiles()
            return next((p for p in profiles if p.get("_id") == rule_id or p.get("id") == rule_id), None)
        elif rule_type == "networks":
            networks = await api.get_networks()
            return next((n for n in networks if n.id == rule_id), None)
        elif rule_type == "devices":
            devices = await api.get_device_led_states()
            return next((d for d in devices if d.mac == rule_id or d.id == rule_id), None)
        elif rule_type == "nat_rules":
            rules = await api.get_nat_rules()
            return next((r for r in rules if r.id == rule_id), None)
        elif rule_type == "oon_policies":
            policies = await api.get_oon_policies()
            return next((p for p in policies if p.id == rule_id), None)
        return None

    for coordinator in coordinators.values():
        api = coordinator.api
        try:
            if rule_type:
                # If rule_type is specified, use it directly
                rule_obj = await get_rule_by_id(api, rule_type, rule_id)
                if rule_obj:
                    if await _set_rule_state(api, rule_type, rule_obj, enabled):
                        success = True
                        break
            else:
                # If rule_type is not specified, try all types
                for type_name in [
                    "firewall_policies",
                    "traffic_rules",
                    "port_forwards",
                    "traffic_routes",
                    "legacy_firewall_rules",
                    "qos_rules",
                    "wlans",
                    "vpn_clients",
                    "vpn_servers",
                    "port_profiles",
                    "networks",
                    "devices",
                    "nat_rules",
                    "oon_policies",
                ]:
                    try:
                        rule_obj = await get_rule_by_id(api, type_name, rule_id)
                        if rule_obj:
                            if await _set_rule_state(api, type_name, rule_obj, enabled):
                                success = True
                                LOGGER.info("Successfully toggled rule using type: %s", type_name)
                                break
                    except Exception as err:
                        LOGGER.debug("Rule %s not handled as %s: %s", rule_id, type_name, err)
                if success:
                    break
        except Exception as err:
            LOGGER.error("Error toggling rule with coordinator: %s", err)

    if not success:
        raise HomeAssistantError(f"Failed to toggle rule {rule_id}")

    # Force a refresh on all coordinators
    for coordinator in coordinators.values():
        await coordinator.async_refresh()

    return {"status": "success", "rule_id": rule_id, "enabled": enabled}


async def async_delete_rule(hass: HomeAssistant, coordinators: dict, call: ServiceCall) -> None:
    """Handle deleting a rule by ID."""
    rule_id = call.data[CONF_RULE_ID]
    rule_type = call.data.get(CONF_RULE_TYPE)

    LOGGER.debug("Delete rule service called with rule_id: %s, rule_type: %s", rule_id, rule_type)

    # Check if we have any coordinators
    if not coordinators:
        LOGGER.error("No UniFi Network Rules coordinators available")
        return {"error": "No coordinators available"}

    # Get the rule based on its ID and type (from any coordinator)
    if not rule_id:
        raise HomeAssistantError("Rule ID is required")

    # Parse and normalize the rule ID using helper
    original_rule_id = rule_id  # Keep for logging
    rule_id, detected_rule_type = parse_rule_id(rule_id, rule_type)

    # Validate we got a clean ID
    if not rule_id:
        raise HomeAssistantError(f"Invalid rule_id format: {original_rule_id}")

    # Use detected rule type if none was provided
    if not rule_type and detected_rule_type:
        rule_type = detected_rule_type

    # Validate rule type if provided
    if rule_type and not validate_rule_type(rule_type):
        raise HomeAssistantError(f"Unsupported rule type: {rule_type}")

    # Helper function to delete rule by type using the API queue
    async def delete_rule(api, rule_type, rule_id):
        """Delete a rule by its type."""
        if rule_type == "firewall_policies":
            return await _run_queued(api, api.remove_firewall_policy, rule_id)
        elif rule_type == "traffic_rules":
            return await _run_queued(api, api.remove_traffic_rule, rule_id)
        elif rule_type == "port_forwards":
            return await _run_queued(api, api.remove_port_forward, rule_id)
        elif rule_type == "traffic_routes":
            return await _run_queued(api, api.remove_traffic_route, rule_id)
        elif rule_type == "legacy_firewall_rules":
            return await _run_queued(api, api.remove_legacy_firewall_rule, rule_id)
        elif rule_type == "qos_rules":
            return await _run_queued(api, api.remove_qos_rule, rule_id)
        elif rule_type in ["vpn_clients", "vpn_servers"]:
            return await _run_queued(api, api.remove_vpn_config, rule_id)
        elif rule_type == "port_profiles":
            return await _run_queued(api, api.remove_port_profile, rule_id)
        elif rule_type == "oon_policies":
            return await _run_queued(api, api.remove_oon_policy, rule_id)
        # Note: Networks and devices are not supported for deletion via this service
        # Networks are infrastructure components and devices are physical hardware
        return False

    success = False
    for coordinator in coordinators.values():
        api = coordinator.api
        try:
            # Try to delete rule based on rule_type
            if rule_type:
                if await delete_rule(api, rule_type, rule_id):
                    success = True
                    LOGGER.info("Successfully deleted rule %s of type %s", rule_id, rule_type)
                    break
            else:
                # Try all rule types that can be deleted (excludes networks and devices)
                for type_name in [
                    "firewall_policies",
                    "traffic_rules",
                    "port_forwards",
                    "traffic_routes",
                    "legacy_firewall_rules",
                    "qos_rules",
                    "vpn_clients",
                    "vpn_servers",
                    "port_profiles",
                    "oon_policies",
                ]:
                    try:
                        if await delete_rule(api, type_name, rule_id):
                            success = True
                            LOGGER.info("Successfully deleted rule %s using type: %s", rule_id, type_name)
                            break
                    except Exception as err:
                        LOGGER.debug("Rule %s not handled as %s: %s", rule_id, type_name, err)
                if success:
                    break
        except Exception as err:
            LOGGER.error("Error deleting rule with API: %s", err)

    if not success:
        raise HomeAssistantError(f"Failed to delete rule {rule_id}")

    # Refresh all coordinators after deletion
    for coordinator in coordinators.values():
        await coordinator.async_refresh()

    return {"status": "success", "rule_id": rule_id}


async def async_bulk_update_rules(hass: HomeAssistant, coordinators: dict, call: ServiceCall) -> None:
    """Service to enable/disable multiple rules based on name matching."""
    name_filter = call.data[CONF_NAME_FILTER].lower()
    desired_state = call.data[CONF_STATE]
    updated_count = 0
    failed_count = 0

    # Check if we have any coordinators
    if not coordinators:
        LOGGER.error("No UniFi Network Rules coordinators available")
        return {"error": "No coordinators available", "updated_count": 0}

    # Function to toggle rule based on its type and current state
    async def toggle_rule_if_needed(api, rule_type, rule_obj, desired_state):
        # Check if the rule is already in the desired state
        current_state = getattr(rule_obj, "enabled", None)
        if current_state is None and isinstance(rule_obj, dict):
            current_state = rule_obj.get("enabled", False)

        # Only toggle if the current state is different from desired state
        if current_state != desired_state:
            return await _set_rule_state(api, rule_type, rule_obj, desired_state)
        return True  # Already in desired state

    entity_registry = async_get_entity_registry(hass)

    # First check entity registry for entities with matching names
    for entity_id, entity in entity_registry.entities.items():
        if entity.platform == DOMAIN and entity.domain == "switch":
            # Get the entity state to access its name
            state = hass.states.get(entity_id)
            if state and state.name and name_filter in state.name.lower():
                LOGGER.debug("Found matching entity: %s (%s)", state.name, entity_id)
                # Find the corresponding rule in coordinators data
                for coordinator in coordinators.values():
                    api = coordinator.api
                    if not api or not coordinator.data:
                        continue

                    # Get unique_id without domain prefix (entity registry format)
                    unique_id = entity.unique_id

                    # Look through rule collections to find matching unique_id
                    for rule_type, rules in coordinator.data.items():
                        if not rules or rule_type not in _SETTABLE_RULE_TYPES:
                            continue

                        for rule in rules:
                            # Check if this rule's ID matches our entity's unique_id
                            from ..helpers.rule import get_rule_id

                            rule_unique_id = get_rule_id(rule)

                            if rule_unique_id == unique_id:
                                try:
                                    if await toggle_rule_if_needed(api, rule_type, rule, desired_state):
                                        updated_count += 1
                                        LOGGER.info(
                                            "Updated rule %s (%s) to state: %s via entity %s",
                                            state.name,
                                            rule_type,
                                            desired_state,
                                            entity_id,
                                        )
                                    else:
                                        failed_count += 1
                                except Exception as err:
                                    failed_count += 1
                                    LOGGER.error("Failed to update entity %s rule: %s", entity_id, err)

    # Also ensure we check directly in coordinator data for rules that might not have entities
    for coordinator in coordinators.values():
        api = coordinator.api
        if not api or not coordinator.data:
            continue

        # Find and update matching rules by name
        for rule_type, rules in coordinator.data.items():
            if not rules or rule_type not in _SETTABLE_RULE_TYPES:
                continue

            for rule in rules:
                # Get rule name consistently whether it's an API object or dict
                rule_name = ""
                if hasattr(rule, "name"):
                    rule_name = rule.name
                elif isinstance(rule, dict) and "name" in rule:
                    rule_name = rule["name"]

                if rule_name and name_filter in rule_name.lower():
                    # Check if we already processed this via entity lookup
                    from ..helpers.rule import get_rule_id

                    rule_unique_id = get_rule_id(rule)
                    entity_id = find_entity_by_unique_id(hass, rule_unique_id)

                    # Skip if we already processed this via an entity
                    if entity_id and hass.states.get(entity_id) is not None:
                        continue

                    try:
                        if await toggle_rule_if_needed(api, rule_type, rule, desired_state):
                            updated_count += 1
                            LOGGER.info(
                                "Updated rule %s (%s) to state: %s directly from API data",
                                rule_name,
                                rule_type,
                                desired_state,
                            )
                        else:
                            failed_count += 1
                    except Exception as err:
                        failed_count += 1
                        LOGGER.error("Failed to update rule %s: %s", rule_name, err)

        # Refresh after updates
        await coordinator.async_refresh()

    if failed_count:
        raise HomeAssistantError(
            f"Failed to update {failed_count} of {failed_count + updated_count} rules matching '{name_filter}'"
        )

    if updated_count == 0:
        LOGGER.warning("No rules found matching filter: %s", name_filter)
    else:
        LOGGER.info("Updated %s rules matching filter: %s", updated_count, name_filter)

    return {"status": "success", "updated_count": updated_count, "filter": name_filter}


async def async_setup_rule_services(hass: HomeAssistant, coordinators: dict) -> None:
    """Set up rule-related services."""

    # Handle the toggle_rule service
    async def handle_toggle_rule(call: ServiceCall) -> None:
        await async_toggle_rule(hass, coordinators, call)

    # Handle the delete_rule service
    async def handle_delete_rule(call: ServiceCall) -> None:
        await async_delete_rule(hass, coordinators, call)

    # Handle the bulk update rules service
    async def handle_bulk_update_rules(call: ServiceCall) -> None:
        await async_bulk_update_rules(hass, coordinators, call)

    # Register services
    hass.services.async_register(DOMAIN, SERVICE_TOGGLE_RULE, handle_toggle_rule, schema=TOGGLE_RULE_SCHEMA)

    hass.services.async_register(DOMAIN, SERVICE_DELETE_RULE, handle_delete_rule, schema=DELETE_RULE_SCHEMA)

    hass.services.async_register(DOMAIN, SERVICE_BULK_UPDATE, handle_bulk_update_rules, schema=BULK_UPDATE_RULES_SCHEMA)
