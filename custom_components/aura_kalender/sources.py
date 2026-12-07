"""Nicht-Google-Quellen von Aura Kalender: Müll (HA-Kalender-Entitäten) und Schulferien (ICS-Adresse).

Beide liefern Termine im Aura-Format (Datenvertrag) mit den internen Feldern ``_organizer_self`` und
``_series_id``; der Hub ergänzt ``_feed``. Fehler (Entität fehlt, Adresse nicht erreichbar, ungültige ICS-Datei)
werden als ``HomeAssistantError`` bzw. ``ValueError`` geworfen, damit der Hub die bisherigen Daten behalten kann.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import re
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

TRASH_PREFIX_RE = re.compile(r"^\s*Müll\s+", re.IGNORECASE)
ICS_TIMEOUT_S = 20
ICS_MAX_BYTES = 5_000_000


def _day_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    return dt_util.start_of_local_day(start), dt_util.start_of_local_day(end)


def _all_day(value: str | None) -> bool:
    return bool(value) and "T" not in str(value)


def trash_title(hass: HomeAssistant, entity_id: str) -> str:
    """Kalendername ohne das Präfix „Müll “ (``calendar.mull_rest`` mit Name „Müll Restmüll“ -> „Restmüll“)."""
    state = hass.states.get(entity_id)
    name = (state.attributes.get("friendly_name") if state else None) or entity_id.partition(".")[2]
    stripped = TRASH_PREFIX_RE.sub("", str(name)).strip()
    return stripped or str(name)


async def fetch_trash(hass: HomeAssistant, entity_ids: list[str], start: date, end: date) -> list[dict[str, Any]]:
    """Müllabfuhr-Termine aus HA-Kalendern (``calendar.get_events``), ``end`` exklusiv.

    Aura-ID ``m:<entity>:<start>:<summary>`` (zwei Termine zur selben Zeit bleiben getrennt). Wirft ``HomeAssistantError``, wenn ein Abruf scheitert.
    """
    if not entity_ids:
        return []
    start_dt, end_dt = _day_bounds(start, end)
    result: list[dict[str, Any]] = []
    for entity_id in entity_ids:
        response = await hass.services.async_call(
            "calendar",
            "get_events",
            {"entity_id": entity_id, "start_date_time": start_dt, "end_date_time": end_dt},
            blocking=True,
            return_response=True,
        )
        title = trash_title(hass, entity_id)
        for item in (response or {}).get(entity_id, {}).get("events", []):
            raw_start, raw_end = item.get("start"), item.get("end")
            if not raw_start:
                continue
            raw_start = str(raw_start)
            all_day = _all_day(raw_start)
            raw_end = str(raw_end) if raw_end else raw_start
            if all_day and raw_end <= raw_start:
                raw_end = (date.fromisoformat(raw_start) + timedelta(days=1)).isoformat()
            result.append(
                {
                    "id": f"m:{entity_id}:{raw_start}:{item.get('summary') or ''}",
                    "instance": None,
                    "keys": ["m"],
                    "title": title,
                    "start": raw_start,
                    "end": raw_end,
                    "all_day": all_day,
                    "location": None,
                    "private": False,
                    "editable": False,
                    "organizer": None,
                    "repeat": "none",
                    "_organizer_self": True,
                    "_series_id": None,
                }
            )
    return result


def _parse_ics(text: str, start: date, end: date) -> list[dict[str, Any]]:
    """ICS-Text -> Aura-Termine im Fenster (Wiederholungen aufgelöst). Läuft im Executor."""
    from ical.calendar_stream import IcsCalendarStream  # schwerer Import erst bei Bedarf

    calendar = IcsCalendarStream.calendar_from_ics(text)
    start_dt, end_dt = _day_bounds(start, end)
    out: list[dict[str, Any]] = []
    for event in calendar.timeline.overlapping(start_dt, end_dt):
        ev_start, ev_end = event.start, event.end
        if isinstance(ev_start, datetime):
            if ev_start.tzinfo is None:
                ev_start = ev_start.replace(tzinfo=dt_util.get_default_time_zone())
            if ev_end.tzinfo is None:
                ev_end = ev_end.replace(tzinfo=dt_util.get_default_time_zone())
            raw_start = ev_start.astimezone(dt_util.get_default_time_zone()).isoformat()
            raw_end = ev_end.astimezone(dt_util.get_default_time_zone()).isoformat()
            all_day = False
        else:
            raw_start, raw_end, all_day = ev_start.isoformat(), ev_end.isoformat(), True
        out.append(
            {
                "id": f"h:{event.uid or event.summary}:{raw_start}",
                "instance": None,
                "keys": ["h"],
                "title": event.summary or "(Ohne Titel)",
                "start": raw_start,
                "end": raw_end,
                "all_day": all_day,
                "location": None,
                "private": False,
                "editable": False,
                "organizer": None,
                "repeat": "none",
                "_organizer_self": True,
                "_series_id": None,
            }
        )
    return out


async def fetch_holidays_ics(hass: HomeAssistant, url: str, start: date, end: date) -> list[dict[str, Any]]:
    """Schulferien aus einer ICS-Adresse, Wiederholungen aufgelöst, Aura-ID ``h:<uid>:<start>``.

    Wirft ``HomeAssistantError`` (Abruf) oder ``ValueError`` (ungültige Datei).
    """
    web = async_get_clientsession(hass)
    try:
        async with web.get(url, timeout=aiohttp.ClientTimeout(total=ICS_TIMEOUT_S)) as resp:
            if resp.status != 200:
                raise HomeAssistantError(f"ICS-Adresse antwortet mit HTTP {resp.status}")
            text = await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        raise HomeAssistantError(f"ICS-Adresse nicht erreichbar: {err}") from err
    if len(text) > ICS_MAX_BYTES:
        raise ValueError("ICS-Datei zu groß")
    try:
        return await hass.async_add_executor_job(_parse_ics, text, start, end)
    except Exception as err:  # ical wirft eigene Fehlerklassen (CalendarParseError, …)
        raise ValueError(f"ICS-Datei ungültig: {err}") from err
