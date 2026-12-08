"""Config-Flow: Google-Anmeldung (OAuth2), Re-Auth und Optionen (Kalender zuordnen, Allgemein)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import async_get_oauth_session
from .const import DOMAIN, PERSON_SLOTS, SLOTS
from .google_api import GoogleApiError, GoogleAuthError, GoogleCalendarApi
from .settings import async_load_settings, async_save_settings

_LOGGER = logging.getLogger(__name__)

OAUTH2_SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
]
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
REQUEST_TIMEOUT_S = 15

NO_SLOT = "none"
# Google-Kalender können nur auf diese Aura-Kalender zugeordnet werden (Müll kommt aus HA-Entitäten).
ASSIGNABLE_SLOTS = (*PERSON_SLOTS, "f", "h")


class _TokenOnlySession:
    """Minimale Sitzung für Aufrufe direkt nach der Anmeldung (Token ist frisch, noch kein Eintrag vorhanden)."""

    def __init__(self, token: Mapping[str, Any]) -> None:
        self.token = token

    async def async_ensure_token_valid(self) -> None:
        return None


class AuraKalenderConfigFlow(config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Eine Google-Anmeldung pro Konto (René, Conny, …)."""

    DOMAIN = DOMAIN
    VERSION = 1

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        return {
            "scope": " ".join(OAUTH2_SCOPES),
            # Ohne diese beiden Parameter liefert Google kein Refresh-Token.
            "access_type": "offline",
            "prompt": "consent",
        }

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AuraKalenderOptionsFlow()

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Anmeldung erneuern (wird von der Integration bei ungültigem Token angestoßen)."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                description_placeholders={"account": self._get_reauth_entry().title},
            )
        return await self.async_step_user()

    async def _async_fetch_email(self, token: Mapping[str, Any]) -> str | None:
        """E-Mail des Kontos: Userinfo, ersatzweise die Kennung des Hauptkalenders (= E-Mail)."""
        headers = {"Authorization": f"Bearer {token['access_token']}"}
        web = async_get_clientsession(self.hass)
        try:
            async with web.get(
                USERINFO_URL, headers=headers, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
            ) as resp:
                if resp.status == 200:
                    if email := (await resp.json(content_type=None) or {}).get("email"):
                        return str(email).lower()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Userinfo nicht abrufbar: %s", err)

        try:
            for cal in await GoogleCalendarApi(_TokenOnlySession(token), web).list_calendars():
                if cal["primary"]:
                    return cal["id"].lower()
        except GoogleApiError as err:
            _LOGGER.debug("Kalenderliste nicht abrufbar: %s", err)
        return None

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Eintrag anlegen (Titel und ``unique_id`` = E-Mail) oder bei Re-Auth das Token ersetzen."""
        email = await self._async_fetch_email(data["token"])
        if email is None:
            return self.async_abort(reason="cannot_connect")
        data = {**data, "email": email}

        await self.async_set_unique_id(email)
        if self.source != SOURCE_REAUTH:
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=email, data=data)

        self._abort_if_unique_id_mismatch(reason="wrong_account")
        return self.async_update_reload_and_abort(self._get_reauth_entry(), data=data)


def _slots_of_other_entries(flow: OptionsFlow) -> set[str]:
    """Von anderen Konten belegte Slots (je Slot höchstens ein Kalender über alle Einträge)."""
    taken: set[str] = set()
    for other in flow.hass.config_entries.async_entries(DOMAIN):
        if other.entry_id == flow.config_entry.entry_id:
            continue
        taken.update((other.options.get("slots") or {}).values())
    return taken


class AuraKalenderOptionsFlow(OptionsFlow):
    """Schritt 1 „Kalender zuordnen“ (je Konto), Schritt 2 „Allgemein“ (global für alle Konten)."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._calendars: list[dict[str, Any]] | None = None  # einmal pro Flow laden, auch beim erneuten Anzeigen

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        if self._calendars is None:
            try:
                session = await async_get_oauth_session(self.hass, entry)
                api = GoogleCalendarApi(session, async_get_clientsession(self.hass))
                self._calendars = await api.list_calendars()
            except GoogleAuthError:
                return self.async_abort(reason="auth_failed")
            except (GoogleApiError, config_entry_oauth2_flow.ImplementationUnavailableError):
                return self.async_abort(reason="cannot_connect")
        calendars = self._calendars

        # Feldname = Kalendername (bei Doppelten mit Kennung), damit die Liste lesbar ist.
        labels: dict[str, str] = {}
        for cal in calendars:
            label = cal["summary"] or cal["id"]
            if label in labels:
                label = f"{label} ({cal['id']})"
            labels[label] = cal["id"]

        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            slots = {
                labels[label]: user_input[label]
                for label in labels
                if user_input.get(label, NO_SLOT) != NO_SLOT
            }
            taken = _slots_of_other_entries(self)
            chosen = Counter(slots.values())
            # belegt: von einem anderen Konto oder in dieser Auswahl mehrfach gewählt
            conflicts = [SLOTS[s]["name"] for s in chosen if s in taken or chosen[s] > 1]
            if conflicts:
                errors["base"] = "slot_taken"
                placeholders["slots"] = ", ".join(conflicts)
            else:
                self._options = {"slots": slots}
                if person := user_input.get("person"):
                    self._options["person"] = person
                if user_input.get("auto_accept"):
                    self._options["auto_accept"] = True
                return await self.async_step_general()

        current = user_input or {}
        saved_slots = entry.options.get("slots") or {}
        schema: dict[Any, Any] = {}
        for label, cal_id in labels.items():
            default = current.get(label, saved_slots.get(cal_id, NO_SLOT))
            schema[vol.Optional(label, default=default)] = SelectSelector(
                SelectSelectorConfig(
                    options=[NO_SLOT, *ASSIGNABLE_SLOTS],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key="slot",
                )
            )
        person = current.get("person", entry.options.get("person"))
        schema[vol.Optional("person", description={"suggested_value": person})] = EntitySelector(
            EntitySelectorConfig(domain="person")
        )
        schema[vol.Optional("auto_accept", default=bool(current.get("auto_accept", entry.options.get("auto_accept", False))))] = bool
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders=placeholders or None,
        )

    async def async_step_general(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            ics = (user_input.get("holidays_ics") or "").strip()
            if ics and not ics.lower().startswith(("http://", "https://")):
                errors["holidays_ics"] = "invalid_ics_url"
            else:
                await async_save_settings(
                    self.hass, {"trash": user_input.get("trash", []), "holidays_ics": ics or None}
                )
                return self.async_create_entry(title="", data=self._options)

        settings = await async_load_settings(self.hass)
        trash = user_input.get("trash", settings["trash"]) if user_input else settings["trash"]
        ics = user_input.get("holidays_ics", settings["holidays_ics"]) if user_input else settings["holidays_ics"]
        return self.async_show_form(
            step_id="general",
            data_schema=vol.Schema(
                {
                    vol.Optional("trash", default=trash): EntitySelector(
                        EntitySelectorConfig(domain="calendar", multiple=True)
                    ),
                    vol.Optional("holidays_ics", description={"suggested_value": ics}): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.URL)
                    ),
                }
            ),
            errors=errors,
        )
