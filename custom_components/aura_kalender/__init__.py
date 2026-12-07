"""Aura Kalender – Familienkalender mit Google-Anbindung."""

from __future__ import annotations

from copy import deepcopy

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from . import websocket_api
from .google_api import GoogleCalendarApi
from .hub import get_hub

type AuraKalenderConfigEntry = ConfigEntry[config_entry_oauth2_flow.OAuth2Session]


async def async_get_oauth_session(
    hass: HomeAssistant, entry: ConfigEntry
) -> config_entry_oauth2_flow.OAuth2Session:
    """OAuth2-Sitzung des Kontos (frischt das Token bei Bedarf auf)."""
    implementation = await config_entry_oauth2_flow.async_get_config_entry_implementation(hass, entry)
    return config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """WebSocket-Befehle registrieren (einmal, unabhängig von den Konten)."""
    websocket_api.async_register(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AuraKalenderConfigEntry) -> bool:
    """Konto einrichten: OAuth2-Sitzung anlegen und beim Hub anmelden (der erste Abgleich läuft im Hintergrund)."""
    try:
        entry.runtime_data = await async_get_oauth_session(hass, entry)
    except config_entry_oauth2_flow.ImplementationUnavailableError as err:
        raise ConfigEntryNotReady("Google-Zugangsdaten (Anwendungsanmeldedaten) fehlen") from err
    options = deepcopy(dict(entry.options))  # Stand bei der Anmeldung; nur Änderungen daran laden neu
    api = GoogleCalendarApi(entry.runtime_data, async_get_clientsession(hass))
    await get_hub(hass).async_register_account(entry, api)

    async def _async_options_updated(hass: HomeAssistant, entry: AuraKalenderConfigEntry) -> None:
        """Zuordnung oder Person geändert: Konto neu laden. Token-Auffrischen (``data``) lädt nicht neu."""
        if dict(entry.options) != options:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AuraKalenderConfigEntry) -> bool:
    """Konto beim Hub abmelden (der Cache bleibt für das Neuladen)."""
    await get_hub(hass).async_unregister_account(entry.entry_id)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: AuraKalenderConfigEntry) -> None:
    """Konto entfernt: seine zwischengespeicherten Termine verwerfen."""
    await get_hub(hass).async_unregister_account(entry.entry_id, purge=True)
