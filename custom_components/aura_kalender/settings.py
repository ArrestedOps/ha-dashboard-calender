"""Globale Einstellungen (Store ``aura_kalender.settings``), von allen Config-Entries gemeinsam genutzt."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

STORE_KEY = "aura_kalender.settings"
STORE_VERSION = 1
TRASH_PREFIX = "calendar.mull_"


def _store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    return Store(hass, STORE_VERSION, STORE_KEY)


async def async_load_settings(hass: HomeAssistant) -> dict[str, Any]:
    """``{"trash": [entity_ids], "holidays_ics": str | None}``.

    Solange nichts gespeichert wurde, ist ``trash`` mit allen ``calendar.mull_*``-Entitäten vorbelegt.
    """
    stored = await _store(hass).async_load() or {}
    trash = stored.get("trash")
    if trash is None:
        trash = sorted(s.entity_id for s in hass.states.async_all("calendar") if s.entity_id.startswith(TRASH_PREFIX))
    return {"trash": list(trash), "holidays_ics": stored.get("holidays_ics") or None}


async def async_save_settings(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """Speichert ``trash`` und ``holidays_ics`` (leere ICS-Adresse wird zu ``None``)."""
    await _store(hass).async_save(
        {"trash": list(data.get("trash", [])), "holidays_ics": data.get("holidays_ics") or None}
    )
