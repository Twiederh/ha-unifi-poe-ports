"""DataUpdateCoordinator for the UniFi PoE Ports integration."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import ssl
from time import monotonic

import aiohttp
from aiounifi.controller import Controller
from aiounifi.errors import AiounifiException, LoginRequired, RequestError, Unauthorized
from aiounifi.models.configuration import Configuration
from aiounifi.models.device import DeviceSetPoePortModeRequest
from aiounifi.models.port import Port

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    BATCH_DELAY_SECONDS,
    CONF_SITE,
    CONF_VERIFY_SSL,
    DEFAULT_ON_POE_MODE,
    DOMAIN,
    LOGIN_RETRY_SECONDS,
    OFF_POE_MODE,
    SCAN_INTERVAL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)


class UnifiPoeCoordinator(DataUpdateCoordinator[None]):
    """Fragt regelmäßig den UniFi-Controller nach dem PoE-Zustand aller Ports ab."""

    # Nach einer abgelehnten Anmeldung erst ab diesem Zeitpunkt neu versuchen.
    _login_blocked_until: float = 0.0

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Coordinator einrichten."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.entry = entry

        session = async_get_clientsession(hass, verify_ssl=False)
        ssl_context: ssl.SSLContext | bool = False
        if entry.data.get(CONF_VERIFY_SSL, False):
            ssl_context = ssl.create_default_context()

        config = Configuration(
            session,
            entry.data[CONF_HOST],
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            port=entry.data[CONF_PORT],
            site=entry.data.get(CONF_SITE, "default"),
            ssl_context=ssl_context,
        )
        self.controller = Controller(config)

        # Merkt sich je Port den letzten aktiven (nicht "off") PoE-Modus,
        # damit ein Switch beim Einschalten den richtigen Modus wiederherstellt.
        self.last_active_poe_mode: dict[str, str] = {}

        # Befehle je Switch (MAC) sammeln und gebündelt senden.
        self._pending: dict[str, dict[int, tuple[str, str]]] = {}
        self._pending_futures: dict[str, list[asyncio.Future[None]]] = {}
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._device_locks: dict[str, asyncio.Lock] = {}

    async def async_setup(self) -> None:
        """Login und ersten Datenabruf durchführen.

        Ruft bewusst nicht Controller.initialize() auf: diese Komfortmethode
        ist je nach aiounifi-Version nicht (mehr) vorhanden. Stattdessen wird
        - genau wie in der offiziellen Home-Assistant-UniFi-Integration -
        nur login() plus ein gezielter devices.update() verwendet; das reicht,
        um über die interne Ports-Subscription auch alle Port-Daten zu laden.
        """
        try:
            await self.controller.login()
            await self.controller.devices.update()
        except (Unauthorized, LoginRequired) as err:
            raise ConfigEntryAuthFailed("Anmeldung am UniFi-Controller fehlgeschlagen") from err
        except (RequestError, aiohttp.ClientError, TimeoutError) as err:
            raise ConfigEntryNotReady(f"UniFi-Controller nicht erreichbar: {err}") from err
        except AiounifiException as err:
            raise ConfigEntryNotReady(f"Fehler beim Verbinden mit UniFi-Controller: {err}") from err

        self._remember_active_modes()

    async def _async_update_data(self) -> None:
        """Aktuelle Geräte-/Portdaten vom Controller holen."""
        try:
            await self._async_fetch_devices()
        except (RequestError, aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"UniFi-Controller nicht erreichbar: {err}") from err
        except AiounifiException as err:
            raise UpdateFailed(f"Fehler beim Abrufen der UniFi-Daten: {err}") from err

        self._remember_active_modes()

    async def _async_fetch_devices(self) -> None:
        """Geräte abrufen und eine abgelaufene Sitzung selbst erneuern.

        Bewusst ohne ConfigEntryAuthFailed: damit würde Home Assistant die
        regelmäßige Abfrage bis zum nächsten Neuladen ganz einstellen, auch
        wenn der Controller die Anmeldung nur vorübergehend ablehnt (z. B.
        während eines Neustarts). Stattdessen wird zur erneuten Eingabe der
        Zugangsdaten aufgefordert und trotzdem in Abständen weiter versucht.
        """
        try:
            await self.controller.devices.update()
            return
        except (Unauthorized, LoginRequired) as err:
            if monotonic() < self._login_blocked_until:
                raise UpdateFailed("Anmeldung am UniFi-Controller abgelehnt") from err
        try:
            await self.controller.login()
        except (RequestError, aiohttp.ClientError, TimeoutError):
            raise  # nicht erreichbar - beim nächsten Abruf erneut versuchen
        except AiounifiException as err:
            self._login_blocked_until = monotonic() + LOGIN_RETRY_SECONDS
            if isinstance(err, (Unauthorized, LoginRequired)):
                self.entry.async_start_reauth(self.hass)
            raise UpdateFailed(f"Anmeldung am UniFi-Controller abgelehnt: {err}") from err
        await self.controller.devices.update()

    def _remember_active_modes(self) -> None:
        """Aktuell aktive PoE-Modi für spätere "Einschalten"-Befehle merken."""
        for obj_id, port in self.controller.ports.items():
            mode = port.poe_mode
            if mode and mode != OFF_POE_MODE:
                self.last_active_poe_mode[obj_id] = mode

    def get_port(self, obj_id: str) -> Port | None:
        """Portobjekt anhand seiner ID (mac_portidx) liefern."""
        return self.controller.ports.get(obj_id)

    async def async_set_poe_mode(self, obj_id: str, device_mac: str, port_idx: int, mode: str) -> None:
        """PoE-Modus für einen Port setzen.

        Der Controller erwartet je Switch die komplette Liste ``port_overrides``.
        Würde jeder Port seine eigene Anfrage schicken (z. B. wenn ein
        ``switch.turn_off`` mehrere Ports desselben Switches gleichzeitig
        schaltet), baut jede Anfrage auf demselben alten Stand auf und die
        zuletzt eintreffende setzt alle anderen Ports zurück. Deshalb werden
        Befehle je Switch kurz gesammelt und als *eine* Anfrage geschickt.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        self._pending.setdefault(device_mac, {})[port_idx] = (obj_id, mode)
        self._pending_futures.setdefault(device_mac, []).append(future)
        if device_mac not in self._flush_tasks:
            self._flush_tasks[device_mac] = self.hass.async_create_background_task(
                self._async_flush(device_mac), f"{DOMAIN} PoE {device_mac}"
            )
        await future
        await self.async_request_refresh()

    async def _async_flush(self, device_mac: str) -> None:
        """Gesammelte Befehle eines Switches als eine Anfrage senden."""
        await asyncio.sleep(BATCH_DELAY_SECONDS)
        lock = self._device_locks.setdefault(device_mac, asyncio.Lock())
        async with lock:
            # Ab hier gehen neue Befehle in einen neuen Stapel.
            self._flush_tasks.pop(device_mac, None)
            pending = self._pending.pop(device_mac, {})
            futures = self._pending_futures.pop(device_mac, [])
            try:
                # Frischen Stand holen, damit ein kurz zuvor gesendeter Stapel
                # nicht mit veralteten port_overrides überschrieben wird.
                await self._async_fetch_devices()
                device = self.controller.devices[device_mac]
                targets = [(idx, mode) for idx, (_, mode) in sorted(pending.items())]
                _LOGGER.debug("%s: setze PoE %s", device_mac, targets)
                await self.controller.request(
                    DeviceSetPoePortModeRequest.create(device, targets=targets)
                )
            except Exception as err:  # noqa: BLE001 - an alle Aufrufer weiterreichen
                for future in futures:
                    if not future.done():
                        future.set_exception(err)
                return
            for obj_id, mode in pending.values():
                if mode != OFF_POE_MODE:
                    self.last_active_poe_mode[obj_id] = mode
            for future in futures:
                if not future.done():
                    future.set_result(None)

    def resolve_on_mode(self, obj_id: str) -> str:
        """Modus bestimmen, der beim Einschalten eines Ports verwendet wird."""
        return self.last_active_poe_mode.get(obj_id, DEFAULT_ON_POE_MODE)
