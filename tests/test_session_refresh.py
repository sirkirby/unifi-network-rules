"""Tests for session renewal."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiounifi.controller import Controller
from aiounifi.models.configuration import Configuration

from custom_components.unifi_network_rules.constants.config import CONF_SESSION_REFRESH_INTERVAL
from custom_components.unifi_network_rules.constants.integration import SESSION_REFRESH_INTERVAL_SECONDS
from custom_components.unifi_network_rules.coordination.data_fetcher import CoordinatorDataFetcher
from custom_components.unifi_network_rules.udm.api import UDMAPI


@pytest.fixture
def api() -> UDMAPI:
    """Return an API with a real aiounifi controller whose login is mocked."""
    api = UDMAPI(host="192.0.2.1", username="admin", password="password")
    api.controller = Controller(
        Configuration(session=SimpleNamespace(), host="192.0.2.1", username="admin", password="password")
    )
    api.controller.login = AsyncMock()
    return api


def age_session(api: UDMAPI, seconds: float) -> None:
    api._last_successful_login = time.time() - seconds


async def poll(api: UDMAPI) -> None:
    """Do the session check of one polling cycle with a new fetcher, so only the API holds state."""
    await CoordinatorDataFetcher(api, None, SimpleNamespace())._refresh_session_if_needed()


async def test_polling_does_not_log_in_while_session_is_recent(api):
    """With proactive refresh enabled, a session younger than the interval is left alone."""
    age_session(api, 3600 - 60)

    await poll_with_options(api, {CONF_SESSION_REFRESH_INTERVAL: 3600})

    api.controller.login.assert_not_awaited()


async def test_polling_logs_in_once_when_session_is_old(api):
    """With proactive refresh enabled, an expired session is renewed once per cycle."""
    age_session(api, 3600 + 1)

    await poll_with_options(api, {CONF_SESSION_REFRESH_INTERVAL: 3600})
    await poll_with_options(api, {CONF_SESSION_REFRESH_INTERVAL: 3600})

    api.controller.login.assert_awaited_once()


async def test_refresh_session_logs_in_after_an_auth_error(api):
    """Recovery after a 401 has to log in even if the session is recent."""
    age_session(api, 60)

    assert await api.refresh_session() is True

    api.controller.login.assert_awaited_once()


async def test_refresh_session_reports_failure_after_one_attempt(api):
    api.controller.login.side_effect = RuntimeError("no route to host")

    assert await api.refresh_session() is False

    api.controller.login.assert_awaited_once()


async def poll_with_options(api: UDMAPI, options: dict) -> None:
    """Do the session check of one polling cycle with a config entry carrying options."""
    entry = SimpleNamespace(options=options)
    coordinator = SimpleNamespace(config_entry=entry)
    await CoordinatorDataFetcher(api, None, coordinator)._refresh_session_if_needed()


async def test_options_interval_overrides_default(api):
    """The configured session refresh interval supersedes the built-in default."""
    age_session(api, 120)

    await poll_with_options(api, {CONF_SESSION_REFRESH_INTERVAL: 60})
    await poll_with_options(api, {CONF_SESSION_REFRESH_INTERVAL: 60})

    api.controller.login.assert_awaited_once()


async def test_options_interval_above_default_postpones_login(api):
    age_session(api, SESSION_REFRESH_INTERVAL_SECONDS + 1)

    await poll_with_options(api, {CONF_SESSION_REFRESH_INTERVAL: 86400})

    api.controller.login.assert_not_awaited()


async def test_options_zero_disables_proactive_refresh(api):
    """A session interval of 0 falls back to the 401 retry path, never a proactive login."""
    age_session(api, SESSION_REFRESH_INTERVAL_SECONDS + 1)

    await poll_with_options(api, {CONF_SESSION_REFRESH_INTERVAL: 0})

    api.controller.login.assert_not_awaited()


async def test_proactive_refresh_is_disabled_by_default(api):
    """The default is 0: no proactive login, however old the session is."""
    age_session(api, 100 * 3600)

    await poll_with_options(api, {})

    api.controller.login.assert_not_awaited()


async def test_default_without_config_entry_disables_refresh(api):
    """Without a config entry the built-in default also disables proactive refresh."""
    age_session(api, 100 * 3600)

    await poll(api)

    api.controller.login.assert_not_awaited()
