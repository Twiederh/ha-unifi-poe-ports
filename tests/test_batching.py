"""Gleichzeitiges Schalten mehrerer Ports (braucht nur aiounifi, HA ist nachgebildet)."""

import asyncio
from copy import deepcopy
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import MagicMock

from aiounifi.errors import LoginRequired
from aiounifi.models.device import Device

ROOT = Path(
    os.environ.get("UNIFI_POE_DIR", Path(__file__).parent.parent / "custom_components/unifi_poe")
)


def _module(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    module.__path__ = []
    sys.modules[name] = module
    return module


class _Coordinator:
    def __class_getitem__(cls, item):
        return cls

    async def async_request_refresh(self):
        pass


_module("homeassistant")
_module("homeassistant.helpers")
_module("homeassistant.config_entries", ConfigEntry=object)
_module(
    "homeassistant.const",
    CONF_HOST="host",
    CONF_PASSWORD="password",
    CONF_PORT="port",
    CONF_USERNAME="username",
    Platform=MagicMock(),
)
_module("homeassistant.core", HomeAssistant=object)
class UpdateFailed(Exception):
    pass


_module(
    "homeassistant.exceptions", ConfigEntryAuthFailed=Exception, ConfigEntryNotReady=Exception
)
_module("homeassistant.helpers.aiohttp_client", async_get_clientsession=MagicMock())
_module(
    "homeassistant.helpers.update_coordinator",
    DataUpdateCoordinator=_Coordinator,
    UpdateFailed=UpdateFailed,
)
_module("unifi_poe").__path__ = [str(ROOT)]

from unifi_poe.coordinator import UnifiPoeCoordinator  # noqa: E402

MAC = "00:11:22:33:44:55"


class FakeController:
    """Ein Switch mit vier Ports, der port_overrides wie UniFi komplett ersetzt."""

    def __init__(self):
        self.server = {
            "mac": MAC,
            "device_id": "1",
            "port_overrides": [{"port_idx": i, "poe_mode": "auto"} for i in range(1, 5)],
            "port_table": [{"port_idx": i} for i in range(1, 5)],
        }
        self.requests = 0
        self.logged_in = True
        self.login_ok = True
        self.logins = 0
        self.ports = {}
        self.fail = False
        self.devices = self
        self._device = Device(deepcopy(self.server))

    def __getitem__(self, mac):
        return self._device

    async def update(self):
        await asyncio.sleep(0.01)
        if not self.logged_in:
            raise LoginRequired
        self._device = Device(deepcopy(self.server))

    async def login(self):
        self.logins += 1
        if not self.login_ok:
            raise LoginRequired
        self.logged_in = True

    async def request(self, request):
        if self.fail:
            raise OSError("Controller nicht erreichbar")
        await asyncio.sleep(0.05)
        self.requests += 1
        self.server["port_overrides"] = deepcopy(request.data["port_overrides"])

    def modes(self):
        return {o["port_idx"]: o["poe_mode"] for o in self.server["port_overrides"]}


def _coordinator():
    coordinator = UnifiPoeCoordinator.__new__(UnifiPoeCoordinator)
    coordinator.controller = FakeController()
    coordinator.last_active_poe_mode = {}
    coordinator.hass = MagicMock()
    coordinator.hass.async_create_background_task = lambda coro, name: asyncio.create_task(coro)
    for name in ("_pending", "_pending_futures", "_flush_tasks", "_device_locks"):
        setattr(coordinator, name, {})
    return coordinator


async def _set(coordinator, ports, mode):
    return await asyncio.gather(
        *(coordinator.async_set_poe_mode(f"{MAC}_{p}", MAC, p, mode) for p in ports),
        return_exceptions=True,
    )


class BatchingTest(unittest.IsolatedAsyncioTestCase):
    async def test_ports_switched_together_all_stay_off(self):
        c = _coordinator()
        await _set(c, (1, 2, 3), "off")
        self.assertEqual(c.controller.modes(), {1: "off", 2: "off", 3: "off", 4: "auto"})
        self.assertEqual(c.controller.requests, 1)

    async def test_switching_back_on(self):
        c = _coordinator()
        await _set(c, (1, 2, 3), "off")
        await _set(c, (1, 2), "auto")
        self.assertEqual(c.controller.modes(), {1: "auto", 2: "auto", 3: "off", 4: "auto"})

    async def test_command_during_running_request_is_kept(self):
        c = _coordinator()
        first = asyncio.create_task(_set(c, (1, 2), "off"))
        await asyncio.sleep(0.53)
        await asyncio.gather(first, _set(c, (3,), "off"))
        self.assertEqual(c.controller.modes(), {1: "off", 2: "off", 3: "off", 4: "auto"})

    async def test_error_reaches_every_caller_and_next_try_works(self):
        c = _coordinator()
        c.controller.fail = True
        self.assertTrue(all(isinstance(r, OSError) for r in await _set(c, (1, 2), "off")))
        c.controller.fail = False
        await _set(c, (1, 2), "off")
        self.assertEqual(c.controller.modes(), {1: "off", 2: "off", 3: "auto", 4: "auto"})


class SessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_expired_session_is_renewed(self):
        c = _coordinator()
        c.controller.logged_in = False
        await c._async_update_data()
        self.assertEqual(c.controller.logins, 1)

    async def test_rejected_login_asks_for_credentials_and_recovers(self):
        c = _coordinator()
        c.entry = MagicMock()
        c.controller.logged_in = c.controller.login_ok = False
        for _ in range(3):
            with self.assertRaises(UpdateFailed):
                await c._async_update_data()
        self.assertEqual(c.controller.logins, 1)  # no hammering
        c.entry.async_start_reauth.assert_called_once()
        c.controller.login_ok = True
        c._login_blocked_until = 0
        await c._async_update_data()


if __name__ == "__main__":
    unittest.main()
