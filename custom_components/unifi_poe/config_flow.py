"""Config Flow für UniFi PoE Ports."""

from __future__ import annotations

from collections.abc import Mapping
import ssl
from typing import Any

import aiohttp
import voluptuous as vol
from aiounifi.controller import Controller
from aiounifi.errors import (
    AiounifiException,
    Forbidden,
    LoginRequired,
    RequestError,
    Unauthorized,
)
from aiounifi.models.configuration import Configuration

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_SITE,
    CONF_VERIFY_SSL,
    DEFAULT_PORT,
    DEFAULT_SITE,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(CONF_SITE, default=DEFAULT_SITE): str,
        vol.Optional(CONF_VERIFY_SSL, default=DEFAULT_VERIFY_SSL): bool,
    }
)


async def _validate_input(hass: Any, data: dict[str, Any]) -> None:
    """Verbindung zum UniFi-Controller mit den eingegebenen Daten testen."""
    session = async_get_clientsession(hass, verify_ssl=False)
    ssl_context: ssl.SSLContext | bool = False
    if data.get(CONF_VERIFY_SSL, False):
        ssl_context = ssl.create_default_context()

    config = Configuration(
        session,
        data[CONF_HOST],
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        port=data[CONF_PORT],
        site=data.get(CONF_SITE, DEFAULT_SITE),
        ssl_context=ssl_context,
    )
    controller = Controller(config)
    await controller.login()


class UnifiPoeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Config Flow für UniFi PoE Ports."""

    VERSION = 1

    async def _async_check(self, data: dict[str, Any]) -> str | None:
        """Zugangsdaten testen; liefert den Fehlerschlüssel oder None."""
        try:
            await _validate_input(self.hass, data)
        except (Unauthorized, LoginRequired, Forbidden):
            return "invalid_auth"
        except (RequestError, aiohttp.ClientError, TimeoutError):
            return "cannot_connect"
        except AiounifiException:
            return "unknown"
        return None

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Der Controller lehnt die gespeicherten Zugangsdaten ab."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Benutzername und Passwort neu abfragen."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if error := await self._async_check({**entry.data, **user_input}):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, **user_input}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default=entry.data[CONF_USERNAME]): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ersten (und einzigen) Konfigurationsschritt behandeln."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._async_abort_entries_match(
                {CONF_HOST: user_input[CONF_HOST], CONF_SITE: user_input[CONF_SITE]}
            )

            if error := await self._async_check(user_input):
                errors["base"] = error
            else:
                title = f"UniFi PoE ({user_input[CONF_HOST]})"
                return self.async_create_entry(title=title, data=user_input)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )
