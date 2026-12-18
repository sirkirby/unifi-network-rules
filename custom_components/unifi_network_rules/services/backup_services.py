"""Backup services for UniFi Network Rules integration."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import aiofiles
import voluptuous as vol
from aiounifi.models.firewall_policy import FirewallPolicy
from aiounifi.models.port_forward import PortForward

# Import the typed model classes for conversion
from aiounifi.models.traffic_route import TrafficRoute
from aiounifi.models.traffic_rule import TrafficRule
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from ..const import BACKUP_FILE_PREFIX, BACKUP_LOCATION, DOMAIN, LOGGER
from ..helpers.id_parser import parse_rule_id
from ..models.firewall_rule import FirewallRule
from ..models.nat_rule import NATRule
from ..models.network import NetworkConf
from ..models.oon_policy import OONPolicy
from ..models.qos_rule import QoSRule
from ..models.static_route import StaticRoute
from ..models.vpn_config import VPNConfig
from .constants import (
    CONF_FILENAME,
    CONF_NAME_FILTER,
    CONF_RULE_IDS,
    CONF_RULE_TYPES,
    SERVICE_BACKUP,
    SERVICE_RESTORE,
)
from .rule_services import run_queued

# Schema for backup_rules service
BACKUP_RULES_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_FILENAME): cv.string,
    }
)

# Schema for restore_rules service
RESTORE_RULES_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_FILENAME): cv.string,
        vol.Optional(CONF_RULE_IDS): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(CONF_NAME_FILTER): cv.string,
        vol.Optional(CONF_RULE_TYPES): vol.All(
            cv.ensure_list,
            [
                vol.In(
                    [
                        "policy",
                        "port_forward",
                        "route",
                        "qos_rule",
                        "vpn_client",
                        "port_profile",
                        "network",
                        "nat",
                        "oon_policy",
                    ]
                )
            ],
            description="Types of rules to restore: policy (firewall), port_forward, route (traffic routes), qos_rule (QoS rules), vpn_client (VPN clients), port_profile (switch port configurations), network (network configurations), nat (NAT rules), oon_policy (Object-Oriented Network policies)",
        ),
    }
)


class _RestoreSpec(NamedTuple):
    """How to restore one collection of a backup."""

    rule_type: str  # Value of the rule_types filter that selects this collection
    update_method: str
    add_method: str | None  # None when the integration cannot create this type
    model: Callable[[dict[str, Any]], Any]


_RESTORE_SPECS = {
    "firewall_policies": _RestoreSpec("policy", "update_firewall_policy", "add_firewall_policy", FirewallPolicy),
    "traffic_rules": _RestoreSpec("policy", "update_traffic_rule", "add_traffic_rule", TrafficRule),
    "port_forwards": _RestoreSpec("port_forward", "update_port_forward", "add_port_forward", PortForward),
    "legacy_firewall_rules": _RestoreSpec(
        "policy", "update_legacy_firewall_rule", "add_legacy_firewall_rule", FirewallRule
    ),
    "traffic_routes": _RestoreSpec("route", "update_traffic_route", "add_traffic_route", TrafficRoute),
    "nat_rules": _RestoreSpec("nat", "update_nat_rule", None, NATRule),
    "static_routes": _RestoreSpec("route", "update_static_route", "add_static_route", StaticRoute),
    "qos_rules": _RestoreSpec("qos_rule", "update_qos_rule", "add_qos_rule", QoSRule),
    "vpn_clients": _RestoreSpec("vpn_client", "update_vpn_client", "add_vpn_client", VPNConfig),
    "port_profiles": _RestoreSpec("port_profile", "update_port_profile", "add_port_profile", dict),
    "networks": _RestoreSpec("network", "update_network", None, NetworkConf),
    "oon_policies": _RestoreSpec("oon_policy", "update_oon_policy", "add_oon_policy", OONPolicy),
}


def _rule_id(rule: Any) -> str:
    """Return the UniFi ID of a rule object or of its raw data."""
    if isinstance(rule, dict):
        return rule.get("_id") or rule.get("id") or ""
    return getattr(rule, "id", None) or ""


def _rule_name(rule_dict: dict[str, Any]) -> str:
    """Return the name of a backed-up rule. Traffic rules, traffic routes and NAT rules only have a description."""
    return rule_dict.get("name") or rule_dict.get("description") or ""


async def _restore_rule(api: Any, spec: _RestoreSpec, rule_dict: dict[str, Any], exists: bool) -> bool:
    """Write one backed-up rule to the controller.

    Args:
        api: The UDMAPI instance
        spec: How to restore this type of rule
        rule_dict: The backed-up rule
        exists: Whether the controller still has the rule

    Returns:
        True if the controller accepted the rule, False otherwise
    """
    if exists:
        return await run_queued(api, getattr(api, spec.update_method), spec.model(rule_dict))
    if spec.add_method is None:
        LOGGER.error("Creating rules of type %s is not supported", spec.rule_type)
        return False
    # The controller assigns a new ID and rejects a create request that has one
    new_rule = {key: value for key, value in rule_dict.items() if key not in ("_id", "id")}
    return await run_queued(api, getattr(api, spec.add_method), new_rule)


def create_backup_from_coordinator(coordinator, filename: str, hostname: str = None) -> dict:
    """Create a backup data structure from a coordinator's data.

    Args:
        coordinator: The coordinator containing the rule data
        filename: The filename for the backup
        hostname: Optional hostname override (will use coordinator's api.host if not provided)

    Returns:
        Dict containing the backup data structure
    """
    if not hostname and hasattr(coordinator.api, "host"):
        hostname = coordinator.api.host

    # Create backup data structure
    backup_data = {"hostname": hostname, "timestamp": datetime.now().isoformat(), "rules": {}}

    # Track which rule types we've backed up
    available_rules = []

    # Collect all rules from the coordinator data
    for rule_type, rules in coordinator.data.items():
        if not rules:
            continue

        # Serialize rules for backup (data is now pre-filtered in coordinator)
        serialized_rules = []
        for rule in rules:
            if hasattr(rule, "raw"):
                # API objects usually have a raw property with the dict representation
                serialized_rules.append(rule.raw)
            elif isinstance(rule, dict):
                # Some rules might already be dictionaries
                serialized_rules.append(rule)

        if serialized_rules:
            backup_data["rules"][rule_type] = serialized_rules
            available_rules.append(rule_type)

    return backup_data, available_rules


async def async_backup_rules_service(hass: HomeAssistant, coordinators: dict, call: ServiceCall) -> None:
    """Back up rules to a file."""
    entry_id = call.data.get("config_entry_id")
    filename = call.data.get("filename")

    # Get coordinator and API for the specified entry or use the first available one
    if entry_id and entry_id in coordinators:
        coordinator = coordinators[entry_id]
    else:
        # If no specific entry_id is provided or it's invalid, use the first available coordinator
        if not coordinators:
            raise ValueError("No UniFi Network Rules coordinators available")
        entry_id = next(iter(coordinators))
        coordinator = coordinators[entry_id]
        LOGGER.info("Using default coordinator for entry_id: %s", entry_id)

    api = coordinator.api

    # Generate backup filename
    if not filename:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        hostname = api.host.replace(".", "_")
        filename = f"{BACKUP_FILE_PREFIX}_{hostname}_{timestamp}.json"
    elif not filename.endswith(".json"):
        filename = f"{filename}.json"

    # Get rules data using helper function
    backup_data, available_rules = create_backup_from_coordinator(coordinator, filename)

    # Save backup file
    backup_path = hass.config.path(BACKUP_LOCATION, filename)

    # Ensure the backup directory exists
    Path(os.path.dirname(backup_path)).mkdir(parents=True, exist_ok=True)

    # Use aiofiles for async file operations
    async with aiofiles.open(backup_path, "w") as f:
        await f.write(json.dumps(backup_data, indent=2))

    LOGGER.info("Backed up %d rule types to %s", len(available_rules), backup_path)

    return {
        "status": "success",
        "filename": filename,
        "path": backup_path,
        "rule_types": available_rules,
        "rule_count": sum(len(backup_data["rules"].get(rule_type, [])) for rule_type in available_rules),
    }


async def async_restore_rules_service(hass: HomeAssistant, coordinators: dict, call: ServiceCall) -> dict[str, Any]:
    """Restore rules from a file.

    Raises:
        ValueError: If the backup file is missing or invalid
        HomeAssistantError: If any selected rule could not be restored
    """
    entry_id = call.data.get("config_entry_id")
    filename = call.data.get("filename")
    force_restore = call.data.get("force_restore", False)
    rule_ids = call.data.get("rule_ids", [])

    # Normalize rule_ids to handle entity IDs and unique IDs
    if rule_ids:
        normalized_rule_ids = []
        for rid in rule_ids:
            normalized_id, _ = parse_rule_id(rid)  # Extract clean UniFi ID
            normalized_rule_ids.append(normalized_id)
        rule_ids = normalized_rule_ids
        LOGGER.debug("Normalized rule_ids for restore: %s", rule_ids)
    name_filter = call.data.get("name_filter", "")
    rule_types = call.data.get("rule_types", [])

    if rule_types:
        LOGGER.info("Filtering restore to only include rule types: %s", rule_types)
    if rule_ids:
        LOGGER.info("Filtering restore to only include rule IDs: %s", rule_ids)
    if name_filter:
        LOGGER.info("Filtering restore to only include rules with names containing: %s", name_filter)

    # Get coordinator and API for the specified entry or use the first available one
    if entry_id and entry_id in coordinators:
        coordinator = coordinators[entry_id]
    else:
        # If no specific entry_id is provided or it's invalid, use the first available coordinator
        if not coordinators:
            raise ValueError("No UniFi Network Rules coordinators available")
        entry_id = next(iter(coordinators))
        coordinator = coordinators[entry_id]
        LOGGER.info("Using default coordinator for entry_id: %s", entry_id)

    api = coordinator.api

    # Validate parameters
    if not filename:
        raise ValueError("Filename is required")

    # Make sure filename has .json extension
    if not filename.endswith(".json"):
        filename = f"{filename}.json"

    # Load backup file
    backup_path = hass.config.path(BACKUP_LOCATION, filename)

    # Ensure the backup directory exists
    Path(os.path.dirname(backup_path)).mkdir(parents=True, exist_ok=True)

    try:
        # Use aiofiles for async file operations
        async with aiofiles.open(backup_path) as f:
            backup_data = json.loads(await f.read())
    except FileNotFoundError:
        raise ValueError(f"Backup file {filename} not found") from None
    except json.JSONDecodeError:
        raise ValueError(f"Backup file {filename} is not valid JSON") from None

    # Get rules from backup
    if "rules" not in backup_data:
        raise ValueError("Invalid backup file: 'rules' section not found")

    backup_entry = backup_data["rules"]

    # Ensure we have fresh data before processing
    LOGGER.info("Refreshing coordinator data to ensure we have the latest state...")
    previous_data = coordinator.data or {}
    await coordinator.async_refresh()

    # Create an automatic backup of the current state before restoring
    # This serves as a safety net in case anything goes wrong during restore
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    auto_backup_filename = f"auto_backup_before_restore_{timestamp}.json"
    LOGGER.info("Creating automatic backup of current state before restoration: %s", auto_backup_filename)

    # Use the helper function to create the backup data
    auto_backup_data, auto_backup_rule_types = create_backup_from_coordinator(coordinator, auto_backup_filename)

    # Save the automatic backup file
    auto_backup_path = hass.config.path(BACKUP_LOCATION, auto_backup_filename)
    Path(os.path.dirname(auto_backup_path)).mkdir(parents=True, exist_ok=True)

    # Use aiofiles for async file operations
    async with aiofiles.open(auto_backup_path, "w") as f:
        await f.write(json.dumps(auto_backup_data, indent=2))

    LOGGER.info("Automatic backup created at %s with %d rule types", auto_backup_path, len(auto_backup_rule_types))

    # Log restore mode
    if force_restore:
        LOGGER.info("Force restore mode enabled - all rules will be restored/overwritten")
    else:
        LOGGER.info("Selective restore mode - only restoring rules that don't already exist")

    def is_selected(rule_dict: dict[str, Any], spec: _RestoreSpec) -> bool:
        """Return whether the service call's filters select a rule."""
        if rule_ids and _rule_id(rule_dict) not in rule_ids:
            return False
        if name_filter and name_filter.lower() not in _rule_name(rule_dict).lower():
            return False
        return not rule_types or spec.rule_type in rule_types

    restore_counts: dict[str, int] = {}
    skip_counts: dict[str, int] = {}
    failed_counts: dict[str, int] = {}
    for collection, spec in _RESTORE_SPECS.items():
        if collection not in backup_entry:
            continue

        current_rules = coordinator.data.get(collection) or []
        existing_ids = {_rule_id(rule) for rule in current_rules}
        # API reads return an empty list on errors, which would make every rule look deleted and restore duplicates
        read_failed = not current_rules and bool(previous_data.get(collection))
        if read_failed:
            LOGGER.error(
                "Not restoring %s: the controller returned none, but had some before this restore. "
                "If they were all just deleted, run the restore again",
                collection,
            )
        restored = skipped = failed = 0

        for rule_dict in backup_entry[collection]:
            rule_id = _rule_id(rule_dict)
            exists = rule_id in existing_ids
            if not rule_id or not is_selected(rule_dict, spec) or (exists and not force_restore):
                skipped += 1
                continue

            try:
                success = not read_failed and await _restore_rule(api, spec, rule_dict, exists)
            except Exception as err:
                LOGGER.error("Error restoring rule: %s", err)
                success = False

            if success:
                restored += 1
            else:
                failed += 1
                LOGGER.error("Failed to restore %s rule %s (%s)", collection, _rule_name(rule_dict), rule_id)

        restore_counts[collection] = restored
        skip_counts[collection] = skipped
        failed_counts[collection] = failed
        LOGGER.info("Processed %s (restored: %d, skipped: %d, failed: %d)", collection, restored, skipped, failed)

    unsupported = [collection for collection in backup_entry if collection not in _RESTORE_SPECS]
    if unsupported:
        LOGGER.info("Not restored, because restoring these types is not supported: %s", ", ".join(unsupported))

    # Refresh data after restore
    await coordinator.async_refresh()

    total_restored = sum(restore_counts.values())
    total_skipped = sum(skip_counts.values())
    total_failed = sum(failed_counts.values())
    LOGGER.info(
        "Completed restoring rules from %s (restored: %d, skipped: %d, failed: %d)",
        backup_path,
        total_restored,
        total_skipped,
        total_failed,
    )

    if total_failed:
        raise HomeAssistantError(
            f"Failed to restore {total_failed} of {total_failed + total_restored} rules from {filename}. "
            f"See the log for details. The rules as they were before the restore are in {auto_backup_filename}"
        )

    return {
        "status": "success",
        "filename": filename,
        "path": backup_path,
        "rule_types_restored": list(restore_counts),
        "restore_counts": restore_counts,
        "skip_counts": skip_counts,
        "total_restored": total_restored,
        "total_skipped": total_skipped,
        "mode": "force" if force_restore else "selective",
        "automatic_backup": {
            "filename": auto_backup_filename,
            "path": auto_backup_path,
            "rule_types": auto_backup_rule_types,
            "rule_count": sum(
                len(auto_backup_data["rules"].get(rule_type, [])) for rule_type in auto_backup_rule_types
            ),
        },
    }


async def async_setup_backup_services(hass: HomeAssistant, coordinators: dict) -> None:
    """Set up backup services."""

    async def handle_backup_rules(call: ServiceCall) -> None:
        """Handle backup rules service call."""
        return await async_backup_rules_service(hass, coordinators, call)

    async def handle_restore_rules(call: ServiceCall) -> None:
        """Handle restore rules service call."""
        return await async_restore_rules_service(hass, coordinators, call)

    # Register services with the improved schema
    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKUP,
        handle_backup_rules,
        schema=vol.Schema(
            {
                vol.Optional("config_entry_id"): cv.string,
                vol.Optional("filename"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_RESTORE,
        handle_restore_rules,
        schema=vol.Schema(
            {
                vol.Optional("config_entry_id"): cv.string,
                vol.Required("filename"): cv.string,
                vol.Optional("force_restore"): cv.boolean,
                vol.Optional("rule_ids"): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("name_filter"): cv.string,
                vol.Optional("rule_types"): vol.All(
                    cv.ensure_list,
                    [
                        vol.In(
                            [
                                "policy",
                                "port_forward",
                                "route",
                                "qos_rule",
                                "vpn_client",
                                "port_profile",
                                "network",
                                "nat",
                                "oon_policy",
                            ]
                        )
                    ],
                    description="Types of rules to restore: policy (firewall), port_forward, route (traffic routes), qos_rule (QoS rules), vpn_client (VPN clients), port_profile (switch port configurations), network (network configurations), nat (NAT rules), oon_policy (Object-Oriented Network policies)",
                ),
            }
        ),
    )
