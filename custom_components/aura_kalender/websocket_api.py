"""WebSocket-Befehle der Oberfläche (``aura_kalender/...``), Datenvertrag siehe Plan.

Lesen und Schreiben darf jeder angemeldete Nutzer (kein ``require_admin``). Der Termin wird mit ``event_id`` angesprochen: ``id`` ist im WebSocket-Protokoll die Nummer der Nachricht.
Eingaben prüft voluptuous in den
Handlern selbst, damit Fehler den Code ``invalid`` tragen (das Schema der Dekoratoren würde ``invalid_format`` melden).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import SLOTS, WS_PREFIX
from .hub import KalenderError, KalenderHub, allowed_window, get_hub
from .model import REPEATS

_LOGGER = logging.getLogger(__name__)


def _day(value: Any) -> date:
    try:
        if isinstance(value, str) and len(value) == 10:
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise vol.Invalid("Datum erwartet (YYYY-MM-DD)")


def _times_together(data: dict[str, Any]) -> dict[str, Any]:
    """Beginn und Ende gehören zusammen; ``all_day`` allein ändert nichts."""
    if ("start" in data) != ("end" in data) or ("all_day" in data and "start" not in data):
        raise vol.Invalid("start und end müssen gemeinsam angegeben werden")
    return data


_TITLE = vol.All(str, vol.Strip, vol.Length(min=1, max=1024))
_LOCATION = vol.Any(None, vol.All(str, vol.Length(max=1024)))
_KEY = vol.In(list(SLOTS))
_SCOPE = vol.In(["one", "series"])
_ID = vol.All(str, vol.Length(min=1))

_WINDOW = {vol.Optional("start"): _day, vol.Optional("end"): _day}

_SCHEMAS: dict[str, vol.Schema] = {
    "get": vol.Schema(_WINDOW),
    "subscribe": vol.Schema(_WINDOW),
    "ensure_range": vol.Schema({vol.Required("start"): _day, vol.Required("end"): _day}),
    "create": vol.Schema(
        {
            vol.Required("key"): _KEY,
            vol.Required("title"): _TITLE,
            vol.Required("start"): str,
            vol.Required("end"): str,
            vol.Required("all_day"): bool,
            vol.Optional("location"): _LOCATION,
            vol.Optional("repeat", default="none"): vol.In(REPEATS),
            vol.Optional("attendees"): [_KEY],
        }
    ),
    "update": vol.Schema(
        vol.All(
            {
                vol.Required("event_id"): _ID,
                vol.Optional("instance"): vol.Any(None, _ID),
                vol.Required("scope"): _SCOPE,
                vol.Optional("title"): _TITLE,
                vol.Optional("start"): str,
                vol.Optional("end"): str,
                vol.Optional("all_day"): bool,
                vol.Optional("location"): _LOCATION,
                vol.Optional("repeat"): vol.In(REPEATS),
                vol.Optional("key"): _KEY,
                vol.Optional("attendees"): [_KEY],
            },
            _times_together,
        )
    ),
    "delete": vol.Schema({vol.Required("event_id"): _ID, vol.Optional("instance"): vol.Any(None, _ID), vol.Required("scope"): _SCOPE}),
}


WINDOW_LIMIT_TEXT = "Dieser Zeitraum kann nicht angezeigt werden."


def _window(data: dict[str, Any]) -> None:
    if "start" in data and "end" in data and data["end"] <= data["start"]:
        raise vol.Invalid("Das Ende des Fensters muss nach dem Beginn liegen")
    low, high = allowed_window(dt_util.now().date())  # keine beliebig weiten Fenster (Abgleich mit Google, Cache)
    if any(key in data and not low <= data[key] <= high for key in ("start", "end")):
        raise vol.Invalid(WINDOW_LIMIT_TEXT)


Handler = Callable[[HomeAssistant, websocket_api.ActiveConnection, dict[str, Any], KalenderHub, dict[str, Any]], Awaitable[None]]


def _command(name: str) -> Callable[[Handler], Any]:
    """Befehl ``aura_kalender/<name>``: prüft die Eingabe (``invalid``) und übersetzt ``KalenderError`` in Fehlercodes."""

    def decorate(func: Handler):
        # Das Schema des Dekorators prüft nur ``type``; die übrigen Felder prüft ``_SCHEMAS`` (Fehlercode ``invalid``).
        @websocket_api.websocket_command(
            vol.All(vol.Schema({vol.Required("type"): WS_PREFIX + name}, extra=vol.ALLOW_EXTRA))
        )
        @websocket_api.async_response
        async def handler(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
            try:
                args = _SCHEMAS[name]({k: v for k, v in msg.items() if k not in ("id", "type")})
                if "event_id" in args:
                    args["id"] = args.pop("event_id")  # Name im Hub und im Snapshot
                if name in ("get", "subscribe", "ensure_range"):
                    _window(args)
            except vol.Invalid as err:
                connection.send_error(msg["id"], "invalid", str(err))
                return
            try:
                await func(hass, connection, msg, get_hub(hass), args)
            except KalenderError as err:
                connection.send_error(msg["id"], err.code, str(err))

        handler.__name__ = f"ws_{name}"
        return handler

    return decorate


@callback
def async_register(hass: HomeAssistant) -> None:
    for cmd in (ws_get, ws_subscribe, ws_ensure_range, ws_create, ws_update, ws_delete):
        websocket_api.async_register_command(hass, cmd)


async def _ensure_window(hub: KalenderHub, args: dict[str, Any]) -> None:
    """Fenster laden, falls es über das geladene hinausgeht (``hub.ensure_range`` prüft das selbst)."""
    if "start" in args or "end" in args:
        start, end = hub.loaded_range
        await hub.ensure_range(args.get("start", start), args.get("end", end))


@_command("get")
async def ws_get(hass, connection, msg, hub, args) -> None:
    await _ensure_window(hub, args)
    connection.send_result(msg["id"], hub.snapshot(args.get("start"), args.get("end")))


@_command("subscribe")
async def ws_subscribe(hass, connection, msg, hub, args) -> None:
    msg_id = msg["id"]

    @callback
    def _push() -> None:
        connection.send_message(websocket_api.event_message(msg_id, hub.snapshot(args.get("start"), args.get("end"))))

    async def _refresh() -> None:
        """Fenster nachladen und Abgleich anstoßen, wenn der letzte über 60 s zurückliegt; Ergebnis kommt als Snapshot."""
        try:
            await _ensure_window(hub, args)
            await hub.sync()
        except Exception:  # noqa: BLE001 – ein Fehler hier darf das Abo nicht beenden
            _LOGGER.exception("Kalender-Abgleich beim Abonnieren fehlgeschlagen")

    connection.subscriptions[msg_id] = hub.add_listener(_push)
    connection.send_result(msg_id)
    _push()
    hass.async_create_background_task(_refresh(), "aura_kalender subscribe refresh")


@_command("ensure_range")
async def ws_ensure_range(hass, connection, msg, hub, args) -> None:
    await hub.ensure_range(args["start"], args["end"])
    connection.send_result(msg["id"], {})


@_command("create")
async def ws_create(hass, connection, msg, hub, args) -> None:
    connection.send_result(msg["id"], {"id": await hub.create(args)})


@_command("update")
async def ws_update(hass, connection, msg, hub, args) -> None:
    await hub.update(args)
    connection.send_result(msg["id"], {})


@_command("delete")
async def ws_delete(hass, connection, msg, hub, args) -> None:
    await hub.delete(args)
    connection.send_result(msg["id"], {})
