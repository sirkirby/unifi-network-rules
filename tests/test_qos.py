"""Tests for QoS rule updates."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from custom_components.unifi_network_rules.models.qos_rule import QoSRule
from custom_components.unifi_network_rules.udm.api import UDMAPI

RULE = {
    "_id": "1f05a4d5-cfd9-4870-85ae-e3f02ea8540c",
    "enabled": False,
    "name": "Test",
    "objective": "LIMIT_AND_PRIORITIZE",
    "index": 1,
    "download_limit_kbps": 5000,
    "source": {"matching_target": "CLIENT", "client_macs": ["aa:bb:cc:dd:ee:ff"]},
    "destination": {"matching_target": "ANY", "port_matching_type": "ANY"},
    "schedule": {"mode": "EVERY_DAY", "time_range_start": "08:00", "time_range_end": "12:00"},
}


class FakeController:
    """Controller that stores one QoS rule and replaces it on a PUT to the rule itself."""

    def __init__(self, applies_updates: bool = True) -> None:
        self.rule = deepcopy(RULE)
        self.applies_updates = applies_updates

    async def request(self, request):
        if request.method == "PUT" and request.path == f"/qos-rules/{RULE['_id']}" and self.applies_updates:
            self.rule = deepcopy(request.data)
        return {"meta": {"rc": "ok"}, "data": [deepcopy(self.rule)]}


@pytest.fixture
def api() -> UDMAPI:
    api = UDMAPI(host="192.0.2.1", username="admin", password="password")
    api.controller = FakeController()
    return api


async def test_toggle_changes_only_the_enabled_state(api):
    rule = QoSRule(deepcopy(RULE))

    assert await api.toggle_qos_rule(rule, True) is True
    assert api.controller.rule == {**RULE, "enabled": True}
    assert rule.raw == RULE

    assert await api.toggle_qos_rule(QoSRule(api.controller.rule), False) is True
    assert api.controller.rule == RULE


async def test_toggle_fails_when_controller_ignores_the_update(api):
    api.controller = FakeController(applies_updates=False)

    assert await api.toggle_qos_rule(QoSRule(deepcopy(RULE)), True) is False


async def test_toggle_fails_when_request_fails(api):
    async def request(_):
        raise RuntimeError("500")

    api.controller = SimpleNamespace(request=request)

    assert await api.toggle_qos_rule(QoSRule(deepcopy(RULE)), True) is False


async def test_update_keeps_fields_the_model_does_not_know(api):
    """A forced backup restore sends the rule through update_qos_rule."""
    assert await api.update_qos_rule(QoSRule({**RULE, "name": "Restored"})) is True
    assert api.controller.rule == {**RULE, "name": "Restored"}
