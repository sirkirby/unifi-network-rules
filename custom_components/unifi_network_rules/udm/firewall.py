"""Module for UniFi firewall operations."""

from typing import Any

# Import directly from specific module rather than models package
from aiounifi.models.firewall_policy import FirewallPolicy, FirewallPolicyListRequest, FirewallPolicyUpdateRequest

from ..const import (
    API_PATH_FIREWALL_POLICIES,
    API_PATH_FIREWALL_POLICIES_BATCH_DELETE,
    API_PATH_LEGACY_FIREWALL_RULE_DETAIL,
    API_PATH_LEGACY_FIREWALL_RULES,
    LOGGER,
)

# Import our custom FirewallRule model for legacy firewall rules
from ..models.firewall_rule import FirewallRule
from .api_base import created_item


class FirewallMixin:
    """Mixin class for firewall operations."""

    async def get_firewall_policies(
        self, include_predefined: bool = False, force_refresh: bool = False
    ) -> list[FirewallPolicy]:
        """Get all firewall policies."""
        try:
            if force_refresh and hasattr(self.controller, "refresh_cache"):
                await self.controller.refresh_cache()

            # Using FirewallPolicyListRequest.create() for proper instantiation
            request = FirewallPolicyListRequest.create()
            data = await self.controller.request(request)

            if data and "data" in data:
                policies_data = data["data"]

                # Filter out predefined rules if not requested
                if not include_predefined:
                    policies_data = [p for p in policies_data if not p.get("predefined", True)]

                # Explicitly convert to FirewallPolicy objects
                result = []
                for policy_data in policies_data:
                    # Create a typed FirewallPolicy object
                    policy = FirewallPolicy(policy_data)
                    result.append(policy)

                LOGGER.debug("Converted %d firewall policies to typed objects", len(result))
                return result
            return []
        except Exception as err:
            LOGGER.error("Failed to get firewall policies: %s", str(err))
            return []

    async def add_firewall_policy(self, policy_data: dict[str, Any]) -> FirewallPolicy | None:
        """Add a new firewall policy."""
        LOGGER.debug("Adding firewall policy: %s", policy_data.get("name", "unnamed"))
        try:
            # Using is_v2=True because this is a v2 API endpoint
            request = self.create_api_request("POST", API_PATH_FIREWALL_POLICIES, data=policy_data, is_v2=True)
            response = await self.controller.request(request)

            if response and "data" in response and len(response["data"]) > 0:
                LOGGER.debug("Firewall policy added successfully")
                # Convert response to typed FirewallPolicy object
                return FirewallPolicy(response["data"][0])

            LOGGER.warning("No policy data returned from API")
            return None
        except Exception as err:
            LOGGER.error("Failed to add firewall policy: %s", str(err))
            return None

    async def update_firewall_policy(self, policy: FirewallPolicy) -> bool:
        """Update a firewall policy.

        Args:
            policy: The FirewallPolicy object to update

        Returns:
            bool: True if the update was successful, False otherwise
        """
        try:
            policy_id = policy.id
            LOGGER.debug("Updating firewall policy %s", policy_id)

            # Get the raw dictionary from the policy
            policy_dict = policy.raw.copy()

            # Using FirewallPolicyUpdateRequest.create() for proper instantiation
            request = FirewallPolicyUpdateRequest.create(policy_dict)

            # Execute with retry if needed
            await self.controller.request(request)
            LOGGER.debug("Firewall policy %s updated successfully", policy_id)
            return True
        except Exception as err:
            LOGGER.error("Failed to update firewall policy: %s", str(err))
            return False

    async def remove_firewall_policy(self, policy_id: str) -> bool:
        """Remove a firewall policy."""
        try:
            # Using batch delete path
            data = {"ids": [policy_id]}
            request = self.create_api_request("POST", API_PATH_FIREWALL_POLICIES_BATCH_DELETE, data=data, is_v2=True)

            # Execute with retry if needed
            await self.controller.request(request)
            LOGGER.debug("Firewall policy %s removed successfully", policy_id)
            return True
        except Exception as err:
            LOGGER.error("Failed to remove firewall policy: %s", str(err))
            return False

    async def toggle_firewall_policy(self, policy: Any, target_state: bool) -> bool:
        """Set a firewall policy to a specific enabled/disabled state.

        Args:
            policy: The FirewallPolicy object to modify
            target_state: The desired state (True=enabled, False=disabled)

        Returns:
            bool: True if the operation was successful, False otherwise
        """
        LOGGER.debug("Setting firewall policy state")
        try:
            # Ensure the policy is a proper FirewallPolicy object
            if not isinstance(policy, FirewallPolicy):
                LOGGER.error("Expected FirewallPolicy object but got %s", type(policy))
                return False

            LOGGER.debug("Setting policy %s to %s", policy.id, target_state)

            # Get the raw dictionary from the policy
            policy_dict = policy.raw.copy()
            policy_dict["enabled"] = target_state

            # Create the update request with the raw dictionary
            # The FirewallPolicyUpdateRequest.create() expects a dict it can access with subscript notation
            request = FirewallPolicyUpdateRequest.create(policy_dict)

            # Execute the API call
            await self.controller.request(request)
            LOGGER.debug("Firewall policy %s set successfully to %s", policy.id, target_state)
            return True
        except Exception as err:
            LOGGER.error("Failed to set firewall policy state: %s", str(err))
            return False

    async def get_legacy_firewall_rules(self) -> list[FirewallRule]:
        """Get the legacy firewall rules, or none on a site that uses the zone-based firewall.

        A site that moved to the zone-based firewall no longer applies legacy rules
        the controller may still hold, so those are left out.
        """
        try:
            request = self.create_api_request("GET", API_PATH_LEGACY_FIREWALL_RULES)
            response = await self.controller.request(request)

            meta = (response or {}).get("meta", {})
            if meta.get("rc") == "error":
                raise ValueError(meta.get("msg", "unknown error"))

            rules = [FirewallRule(FirewallRule.ensure_complete_data(rule)) for rule in (response or {}).get("data", [])]
            if rules and await self._is_zone_based_site():
                LOGGER.debug("Ignoring %d legacy firewall rules: the site uses the zone-based firewall", len(rules))
                return []
            return rules
        except Exception as err:
            if "api.err.InvalidObject" in str(err):
                await self._log_legacy_firewall_unavailable()
            else:
                LOGGER.error("Get legacy firewall rules failed: %s", err)
            return []

    async def _is_zone_based_site(self) -> bool:
        """Return whether the site has firewall zones.

        Only a positive answer is kept, because a failed zone read also returns no zones.
        """
        if not self._zone_based_site:
            self._zone_based_site = bool(await self.get_firewall_zones())
        return self._zone_based_site

    async def _log_legacy_firewall_unavailable(self) -> None:
        """Warn once when the controller rejects the legacy firewall request on a site without zones."""
        if self._legacy_firewall_warned or await self._is_zone_based_site():
            LOGGER.debug("Legacy firewall rules not available (api.err.InvalidObject)")
            return

        self._legacy_firewall_warned = True
        LOGGER.warning(
            "The controller rejected the request for legacy firewall rules (api.err.InvalidObject), and no firewall "
            "zones were found. Legacy firewall rule switches will be unavailable. If this site has legacy firewall "
            "rules, check that the configured UniFi account can manage them"
        )

    async def add_legacy_firewall_rule(self, rule_data: dict[str, Any]) -> FirewallRule | None:
        """Add a new legacy firewall rule."""
        LOGGER.debug("Adding legacy firewall rule: %s", rule_data.get("name", "unnamed"))
        try:
            request = self.create_api_request("POST", API_PATH_LEGACY_FIREWALL_RULES, data=rule_data)
            created = created_item(await self.controller.request(request))
            if created:
                return FirewallRule(FirewallRule.ensure_complete_data(created))
            return None
        except Exception as err:
            LOGGER.error("Failed to add legacy firewall rule: %s", str(err))
            return None

    async def update_legacy_firewall_rule(self, rule: FirewallRule) -> bool:
        """Update an existing legacy firewall rule.

        Args:
            rule: The FirewallRule object to update

        Returns:
            bool: True if the update was successful, False otherwise
        """
        rule_id = rule.id
        LOGGER.debug("Updating legacy firewall rule %s", rule_id)
        try:
            # Convert rule to dictionary for update (required for API)
            rule_dict = rule.raw.copy()

            # Using the DETAIL path with rule_id
            path = API_PATH_LEGACY_FIREWALL_RULE_DETAIL.format(rule_id=rule_id)
            request = self.create_api_request("PUT", path, data=rule_dict)

            # Execute the API call
            await self.controller.request(request)
            LOGGER.debug("Legacy firewall rule %s updated successfully", rule_id)
            return True
        except Exception as err:
            LOGGER.error("Failed to update legacy firewall rule: %s", str(err))
            return False

    async def remove_legacy_firewall_rule(self, rule_id: str) -> bool:
        """Remove a legacy firewall rule.

        Args:
            rule_id: The ID of the rule to remove

        Returns:
            bool: True if the removal was successful, False otherwise
        """
        LOGGER.debug("Removing legacy firewall rule %s", rule_id)
        try:
            path = API_PATH_LEGACY_FIREWALL_RULE_DETAIL.format(rule_id=rule_id)
            await self.controller.request(self.create_api_request("DELETE", path))
            LOGGER.debug("Legacy firewall rule %s removed successfully", rule_id)
            return True
        except Exception as err:
            LOGGER.error("Failed to remove legacy firewall rule: %s", str(err))
            return False

    async def toggle_legacy_firewall_rule(self, rule: Any, target_state: bool) -> bool:
        """Set a legacy firewall rule to a specific enabled/disabled state.

        Args:
            rule: The FirewallRule object to modify
            target_state: The desired state (True=enabled, False=disabled)

        Returns:
            bool: True if the operation was successful, False otherwise
        """
        LOGGER.debug("Setting legacy firewall rule state")
        try:
            # Ensure the rule is a proper FirewallRule object
            if not isinstance(rule, FirewallRule):
                LOGGER.error("Expected FirewallRule object but got %s", type(rule))
                return False

            LOGGER.debug("Setting legacy firewall rule %s to %s", rule.id, target_state)

            # Convert rule to dictionary for update (required for API)
            rule_dict = rule.raw.copy()

            # Update enabled state
            rule_dict["enabled"] = target_state

            # Create a new FirewallRule object with the updated state
            updated_rule = FirewallRule(rule_dict)

            # Update the rule using our standardized method
            result = await self.update_legacy_firewall_rule(updated_rule)
            if result:
                LOGGER.debug("Legacy firewall rule %s set successfully to %s", rule.id, target_state)
            else:
                LOGGER.error("Failed to set legacy firewall rule %s", rule.id)
            return result
        except Exception as err:
            LOGGER.error("Failed to set legacy firewall rule state: %s", str(err))
            return False
