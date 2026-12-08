"""Der Kalender-Hub: gleicht Google-Kalender, Müll und Ferien ab, hält den Cache und liefert den Snapshot.

Ein Exemplar pro Home Assistant (``hass.data[DOMAIN]["hub"]``). Jedes Konto (Config-Entry) meldet sich mit
seinem ``GoogleCalendarApi`` an.

Quellen-Zweige ("Feeds"), jeder mit eigener Termin-Liste im Cache (``events_by_source``):

``g:<entry_id>:<google_cal_id>``  ein zugeordneter Google-Kalender (Slot r/c/f/h), inkrementell über Sync-Token
``t:<entity_id>``                 ein Müll-Kalender aus Home Assistant (Slot m)
``i:ics``                         Schulferien aus der ICS-Adresse (Slot h)

Der Feiertags-Kalender von Google wird als ``g:<erstes Konto>:de.german#holiday@…`` (Slot h, nur lesen) gelesen.

Für Schreibzugriffe (Task 5) tragen die Termine im Cache interne Felder: ``_feed``, ``_cal`` (Google-Kalender-ID),
``instance`` (Google-Event-ID), ``_series_id`` (Serie) und ``_account`` (Entry-ID des Kontos). ``find_event``
liefert den zusammengeführten Termin samt dieser Felder, ``calendar_for_key`` das Ziel eines Aura-Kalenders und
``account_api`` den Client des Kontos.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging
import os
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    FUTURE_MONTHS,
    MAX_FUTURE_YEARS,
    MAX_PAST_YEARS,
    PAST_MONTHS,
    PERSON_SLOTS,
    RESYNC_ON_SUB_S,
    SLOTS,
    SYNC_INTERVAL_S,
)
from .google_api import (
    REASON_API_DISABLED,
    GoogleApiError,
    GoogleAuthError,
    GoogleCalendarApi,
    GoogleUnavailable,
    SyncTokenExpired,
)
from .model import (
    is_declined,
    master_time,
    node_zone,
    merge_events,
    normalize_google,
    parse_when,
    rrule_from_repeat,
    series_times,
    shift_recurrence,
    when_body,
)
from .settings import async_load_settings
from .sources import fetch_holidays_ics, fetch_trash

_LOGGER = logging.getLogger(__name__)

CACHE_KEY = "aura_kalender.cache"
CACHE_VERSION = 2  # 2: Termine tragen ``_attendees``; Sync-Tokens des Vorgängers werden verworfen (Voll-Abgleich)
SAVE_DELAY_S = 10
EXTENSION_TTL = timedelta(hours=1)  # so lange bleibt ein per ensure_range erweitertes Fenster geladen
KICK_DELAY_S = 3  # Anmeldungen mehrerer Konten beim Start bündeln, bevor der erste Abgleich läuft
MASTER_CONCURRENCY = 5
RESYNC_TIMEOUT_S = 10  # so lange wartet eine Schreibantwort höchstens auf den Abgleich danach

ISSUE_API_NOT_ENABLED = "calendar_api_not_enabled"
CALENDAR_API_URL = "https://console.cloud.google.com/apis/library/calendar-json.googleapis.com"
HOLIDAY_CALENDAR = "de.german#holiday@group.v.calendar.google.com"
WRITABLE_ROLES = ("owner", "writer")


class KalenderError(HomeAssistantError):
    """Schreiben abgelehnt; ``code`` ist einer der Fehlercodes der WebSocket-API (Datenvertrag)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _Account:
    entry: ConfigEntry
    api: GoogleCalendarApi
    auth_error: bool = False


@dataclass(frozen=True)
class _Feed:
    id: str
    kind: str  # google | trash | ics
    key: str  # Aura-Kalender r/c/f/m/h
    account: str | None = None  # Entry-ID (nur google)
    target: str = ""  # Google-Kalender-ID, Entität oder Adresse


def _month_start(day: date, offset: int = 0) -> date:
    index = day.year * 12 + day.month - 1 + offset
    return date(index // 12, index % 12 + 1, 1)


def default_window(today: date) -> tuple[date, date]:
    """3 Monate zurück, 13 Monate voraus, auf Monatsgrenzen (Ende exklusiv)."""
    return _month_start(today, -PAST_MONTHS), _month_start(today, FUTURE_MONTHS)


def _add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29. Februar
        return day.replace(year=day.year + years, day=28)


def allowed_window(today: date) -> tuple[date, date]:
    """Zeitraum, den die Oberfläche anfordern darf: heute minus 2 Jahre bis heute plus 5 Jahre (Ende exklusiv)."""
    return _add_years(today, -MAX_PAST_YEARS), _add_years(today, MAX_FUTURE_YEARS)


def _ceil_month(day: date) -> date:
    return day if day.day == 1 else _month_start(day, 1)


def _replace_rrule(lines: list[str], rules: list[str]) -> list[str]:
    """``recurrence`` mit ersetzter RRULE; EXDATE, RDATE u. a. bleiben (die neue Regel steht an Stelle der ersten alten)."""
    out: list[str] = []
    placed = False
    for line in lines:
        if line.partition(":")[0].strip().upper() == "RRULE":
            if not placed:
                out.extend(rules)
                placed = True
        else:
            out.append(line)
    return out if placed else [*rules, *out]


def _new_event_id() -> str:
    """Google-Event-ID für eine neue Anlage: base32hex (``a-v``, ``0-9``), 26 Zeichen (erlaubt sind 5–1024)."""
    return base64.b32hexencode(os.urandom(16)).decode().lower().rstrip("=")


def _public(event: dict) -> dict:
    return {k: v for k, v in event.items() if not k.startswith("_")}


class _CacheStore(Store[dict[str, Any]]):
    """Cache-Store; Version 1 hatte keine Teilnehmer an den Terminen, deshalb ohne Sync-Tokens/Fenster laden (Voll-Abgleich)."""

    async def _async_migrate_func(self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]) -> dict[str, Any]:
        if old_major_version < 2:
            old_data = {k: v for k, v in old_data.items() if k not in ("sync_tokens", "feed_ranges")}
        return old_data


class KalenderHub:
    """Abgleich, Cache und Snapshot für alle Konten."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = _CacheStore(hass, CACHE_VERSION, CACHE_KEY)
        self._accounts: dict[str, _Account] = {}
        self._listeners: list[Callable[[], None]] = []
        self._loaded = False
        self._load_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._passes_started = 0
        self._unsub_interval: CALLBACK_TYPE | None = None
        self._unsub_kick: CALLBACK_TYPE | None = None
        self._unsub_stop: CALLBACK_TYPE | None = None
        self._tasks: set[asyncio.Task] = set()
        self._settings: dict[str, Any] = {"trash": [], "holidays_ics": None}

        # Cache (wird gespeichert)
        self._events: dict[str, list[dict]] = {}
        self._tokens: dict[str, str] = {}
        self._accept_tried: dict[str, set[str]] = {}  # Entry-ID -> Termin-IDs, die schon zugesagt wurden/versucht sind
        self._feed_ranges: dict[str, list[str]] = {}
        self._writable: dict[str, bool] = {}
        self._emails: list[str] | None = None
        self._stand: datetime | None = None
        self._range: tuple[date, date] = default_window(dt_util.now().date())
        # Laufzeit
        self._extension: tuple[date, date] | None = None  # vorübergehend (ensure_range)
        self._extension_until: datetime | None = None
        self._state: dict[str, str] = {}  # feed -> ok | stale
        self._online = True
        self._last_ok: datetime | None = None
        self._merged: list[dict] | None = None

    # ------------------------------------------------------------------ Anmeldung der Konten

    async def async_register_account(self, entry: ConfigEntry, api: GoogleCalendarApi) -> None:
        """Konto anmelden (auch nach Neuladen). Der erste Abgleich läuft im Hintergrund."""
        await self._async_ensure_loaded()
        self._accounts[entry.entry_id] = _Account(entry, api)
        self._settings = await async_load_settings(self.hass)
        if self._unsub_interval is None:
            self._unsub_interval = async_track_time_interval(
                self.hass, self._async_interval, timedelta(seconds=SYNC_INTERVAL_S)
            )
        if self._unsub_stop is None:
            self._unsub_stop = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_on_stop)
        self._touch()
        self._kick()

    async def async_unregister_account(self, entry_id: str, *, purge: bool = False) -> None:
        """Konto abmelden. Der Cache bleibt (Neuladen ohne Lücke); ``purge`` löscht ihn (Konto entfernt)."""
        self._accounts.pop(entry_id, None)
        if purge:
            await self._async_ensure_loaded()  # sonst bliebe der noch nicht geladene Cache unberührt (Löschen nach Neustart)
            prefix = f"g:{entry_id}:"
            for store in (self._events, self._tokens, self._feed_ranges, self._writable, self._state):
                for feed_id in [f for f in store if f.startswith(prefix)]:
                    del store[feed_id]
            self._emails = None
            self._schedule_save()
        if not self._accounts:
            self._cancel_timers()
        self._touch()

    async def async_shutdown(self) -> None:
        """Timer und laufende Abgleiche beenden, Cache sichern."""
        self._cancel_timers()
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._loaded:
            await self._store.async_save(self._cache_data())

    async def _async_on_stop(self, _event: Event) -> None:
        self._unsub_stop = None
        await self.async_shutdown()

    def _cancel_timers(self) -> None:
        for name in ("_unsub_interval", "_unsub_kick"):
            if (unsub := getattr(self, name)) is not None:
                unsub()
                setattr(self, name, None)

    @callback
    def _kick(self) -> None:
        """Abgleich kurz verzögert anstoßen (mehrere Anmeldungen -> ein Abgleich)."""
        if self._unsub_kick is not None:
            self._unsub_kick()

        @callback
        def _fire(_now: datetime) -> None:
            self._unsub_kick = None
            self._spawn(self.sync(force=True))

        self._unsub_kick = async_call_later(self.hass, KICK_DELAY_S, _fire)

    @callback
    def _async_interval(self, _now: datetime) -> None:
        if self._unsub_kick is not None:
            self._unsub_kick()
            self._unsub_kick = None
        self._spawn(self.sync(force=True))

    def _spawn(self, coro) -> None:
        task = self.hass.async_create_background_task(self._guarded(coro), "aura_kalender sync")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _guarded(coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 – ein Abgleich darf den Hub nie beenden
            _LOGGER.exception("Kalender-Abgleich abgebrochen")

    # ------------------------------------------------------------------ Listener

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """``cb()`` bei jeder Änderung des Snapshots; gibt die Abmeldefunktion zurück."""
        self._listeners.append(cb)

        def _unsub() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unsub

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Fehler in Kalender-Listener")

    def _touch(self) -> None:
        self._merged = None
        self._notify()

    # ------------------------------------------------------------------ Cache

    async def _async_ensure_loaded(self) -> None:
        async with self._load_lock:
            if self._loaded:
                return
            data = await self._store.async_load() or {}
            self._events = {k: list(v) for k, v in (data.get("events_by_source") or {}).items()}
            self._tokens = dict(data.get("sync_tokens") or {})
            self._feed_ranges = {k: list(v) for k, v in (data.get("feed_ranges") or {}).items()}
            self._writable = dict(data.get("writable") or {})
            self._emails = data.get("emails")
            if stand := data.get("stand"):
                self._stand = dt_util.parse_datetime(stand)
            rng = data.get("range") or {}
            try:
                self._range = (date.fromisoformat(rng["start"]), date.fromisoformat(rng["end"]))
            except (KeyError, ValueError, TypeError):
                pass
            self._loaded = True

    def _cache_data(self) -> dict[str, Any]:
        return {
            "events_by_source": self._events,
            "sync_tokens": self._tokens,
            "feed_ranges": self._feed_ranges,
            "writable": self._writable,
            "emails": self._emails,
            "stand": self._stand.isoformat() if self._stand else None,
            "range": {"start": self._range[0].isoformat(), "end": self._range[1].isoformat()},
        }

    def _schedule_save(self) -> None:
        if not self._loaded:
            return
        self._store.async_delay_save(self._cache_data, SAVE_DELAY_S)

    # ------------------------------------------------------------------ Plan der Quellen-Zweige

    def _sorted_accounts(self) -> list[_Account]:
        return sorted(self._accounts.values(), key=lambda a: str(getattr(a.entry, "created_at", "")))

    def _own_emails(self) -> set[str]:
        return {
            str(a.entry.data.get("email") or "").lower() for a in self._accounts.values() if a.entry.data.get("email")
        }

    def _plan(self) -> dict[str, _Feed]:
        feeds: dict[str, _Feed] = {}
        accounts = self._sorted_accounts()
        for acc in accounts:
            for cal_id, key in (acc.entry.options.get("slots") or {}).items():
                if key in SLOTS and key != "m":
                    fid = f"g:{acc.entry.entry_id}:{cal_id}"
                    feeds[fid] = _Feed(fid, "google", key, acc.entry.entry_id, cal_id)
        if accounts:
            holder = next((a for a in accounts if not a.auth_error), accounts[0])
            fid = f"g:{holder.entry.entry_id}:{HOLIDAY_CALENDAR}"
            feeds.setdefault(fid, _Feed(fid, "google", "h", holder.entry.entry_id, HOLIDAY_CALENDAR))
        for entity_id in self._settings.get("trash") or []:
            feeds[f"t:{entity_id}"] = _Feed(f"t:{entity_id}", "trash", "m", None, entity_id)
        if ics := self._settings.get("holidays_ics"):
            feeds["i:ics"] = _Feed("i:ics", "ics", "h", None, ics)
        return feeds

    # ------------------------------------------------------------------ Abgleich

    async def sync(self, force: bool = False) -> None:
        """Alle Quellen abgleichen.

        Ohne ``force`` entfällt der Abgleich, wenn der letzte vollständige jünger als 60 s ist. Läuft gerade ein
        Abgleich, der vor diesem Aufruf begann, folgt ein weiterer; ein Abgleich, der danach begann, genügt.
        """
        requested = self._passes_started
        async with self._sync_lock:
            if self._passes_started > requested:
                return
            if not force and self._last_ok and (dt_util.utcnow() - self._last_ok).total_seconds() < RESYNC_ON_SUB_S:
                return
            self._passes_started += 1
            await self._sync_locked()

    def _window(self) -> tuple[date, date]:
        """Gewünschtes Fenster: Standardfenster (3 Monate zurück, 13 voraus) plus eine noch gültige Erweiterung."""
        low, high = default_window(dt_util.now().date())
        if self._extension and self._extension_until and dt_util.utcnow() < self._extension_until:
            return min(low, self._extension[0]), max(high, self._extension[1])
        self._extension = self._extension_until = None
        return low, high

    async def ensure_range(self, start: date, end: date) -> None:
        """Fenster vorübergehend (1 Stunde ab der letzten Anfrage) auf Monatsgrenzen um ``[start, end)`` erweitern."""
        await self._async_ensure_loaded()
        request = (_month_start(start), _ceil_month(end))
        low, high = default_window(dt_util.now().date())
        if request[0] < low or request[1] > high:
            self._window()  # abgelaufene Erweiterung verwerfen
            ext = self._extension or request
            self._extension = (min(ext[0], request[0]), max(ext[1], request[1]))
            self._extension_until = dt_util.utcnow() + EXTENSION_TTL
        if request[0] >= self._range[0] and request[1] <= self._range[1]:
            return
        await self.sync(force=True)

    async def _sync_locked(self) -> None:
        await self._async_ensure_loaded()
        self._settings = await async_load_settings(self.hass)
        plan = self._plan()
        want = self._window()

        emails = sorted(self._own_emails())
        if self._emails != emails:  # andere Konten verbunden: „Veranstalter ist eigenes Konto“ neu bewerten
            for fid in [f for f in self._tokens if f.startswith("g:")]:
                del self._tokens[fid]
            self._emails = emails

        results = await self._run_pass(plan, want, emails)
        if results["extension_failed"]:
            # Google lehnt das erweiterte Fenster ab (kein Kalender-, sondern ein Fensterproblem): zurück zum Standard
            _LOGGER.warning("Google lehnt das erweiterte Zeitfenster ab; es gilt wieder das Standardfenster")
            self._extension = self._extension_until = None
            want = default_window(dt_util.now().date())
            results = await self._run_pass(plan, want, emails)

        await self._auto_accept(plan)

        # Zweige entfernter Zuordnungen verwerfen (nur Konten, die angemeldet sind, und lokale Quellen)
        for fid in list(self._events):
            if fid in plan:
                continue
            if fid.startswith("g:") and fid.split(":", 2)[1] not in self._accounts:
                continue
            for store in (self._events, self._tokens, self._feed_ranges, self._writable, self._state):
                store.pop(fid, None)

        if results["api_disabled"]:
            self._report_api_disabled()
        elif results["google_ok"]:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_API_NOT_ENABLED)
        if results["attempted"]:
            self._online = not results["unavailable"]
        if results["ok"]:
            self._stand = dt_util.now()
        if not results["unavailable"]:
            self._range = want
            self._last_ok = dt_util.utcnow()
            self._trim(want)
        self._schedule_save()
        self._touch()

    async def _auto_accept(self, plan: dict[str, _Feed]) -> None:
        """Offene Einladungen (``needsAction``) in Konten mit Option ``auto_accept`` zusagen, still (``sendUpdates=none``).

        Betrifft nur zugeordnete Kalender des Kontos und fremd organisierte Termine; Serien einmal über den Hauptterminen.
        Jede Termin-ID wird je Konto höchstens einmal versucht (Fehler: Warnung, Abgleich läuft weiter).
        """
        for acc in self._accounts.values():
            if not acc.entry.options.get("auto_accept") or acc.auth_error:
                continue
            tried = self._accept_tried.setdefault(acc.entry.entry_id, set())
            todo: dict[str, list[dict]] = {}  # Ziel-ID -> zugehörige Termine im Cache
            for feed in plan.values():
                if feed.kind != "google" or feed.account != acc.entry.entry_id or feed.key == "h":
                    continue
                for event in self._events.get(feed.id, []):
                    mine = next((a for a in event.get("_attendees") or [] if a.get("self")), None)
                    if event.get("_organizer_self") or mine is None or mine.get("responseStatus") != "needsAction":
                        continue
                    todo.setdefault(self._target_id(event, "series"), []).append(event)
            for target, events in todo.items():
                if target in tried:
                    continue
                tried.add(target)
                feed_id = events[0]["_feed"]
                try:
                    # Frisch von Google lesen (bei Serien den Hauptterminen): der Cache darf nicht die Grundlage sein
                    live = await acc.api.get(events[0]["_cal"], target)
                    live_attendees = [a for a in live.get("attendees") or [] if isinstance(a, dict)]
                    mine = next((a for a in live_attendees if a.get("self")), None)
                    if (
                        (live.get("organizer") or {}).get("self")
                        or mine is None
                        or mine.get("responseStatus") != "needsAction"
                    ):
                        continue
                    attendees = [{**a, "responseStatus": "accepted"} if a.get("self") else a for a in live_attendees]
                    await acc.api.patch(events[0]["_cal"], target, {"attendees": attendees}, send_updates="none")
                except (GoogleAuthError, GoogleUnavailable) as err:
                    tried.discard(target)  # kein Fehler des Termins: nächste Runde wieder versuchen
                    _LOGGER.debug("Einladung %s nicht zugesagt (%s): %s", target, acc.entry.title, err)
                    break
                except GoogleApiError as err:
                    _LOGGER.warning("Einladung %s in %s nicht zugesagt: %s", target, acc.entry.title, err)
                    continue
                for event in self._events.get(feed_id, []):
                    if self._target_id(event, "series") == target:
                        event["_attendees"] = [
                            {**a, "responseStatus": "accepted"} if a.get("self") else a for a in event["_attendees"]
                        ]

    async def _run_pass(self, plan: dict[str, _Feed], want: tuple[date, date], emails: list[str]) -> dict[str, bool]:
        """Alle Zweige des Plans einmal abgleichen (Konten und lokale Quellen parallel, jeder Auftrag für sich abgesichert)."""
        results = {"ok": False, "google_ok": False, "unavailable": False, "attempted": False, "extension_failed": False, "api_disabled": False}
        by_account: dict[str, list[_Feed]] = {}
        others: list[_Feed] = []
        for feed in plan.values():
            if feed.kind == "google":
                by_account.setdefault(feed.account, []).append(feed)
            else:
                others.append(feed)

        jobs = []
        for entry_id, feeds in by_account.items():
            acc = self._accounts.get(entry_id)
            if acc is not None and not acc.auth_error:
                jobs.append(self._guard_job(feeds, self._sync_account(acc, feeds, want, set(emails), results)))
        for feed in others:
            jobs.append(self._guard_job([feed], self._sync_local_feed(feed, want, results)))
        if jobs:
            await asyncio.gather(*jobs)
        return results

    async def _guard_job(self, feeds: list[_Feed], job) -> None:
        """Ein unerwarteter Fehler in einem Auftrag (Konto oder lokale Quelle) macht nur dessen Quellen ``stale``, der Abgleich läuft weiter."""
        try:
            await job
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Kalender-Abgleich von %s fehlgeschlagen", ", ".join(f.target for f in feeds))
            for feed in feeds:
                self._state[feed.id] = "stale"

    def _report_api_disabled(self) -> None:
        """Reparaturhinweis: die Google Calendar API ist im Cloud-Projekt der Zugangsdaten nicht aktiviert."""
        _LOGGER.error("Die Google Calendar API ist im Google-Cloud-Projekt nicht aktiviert: %s", CALENDAR_API_URL)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_API_NOT_ENABLED,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_API_NOT_ENABLED,
            learn_more_url=CALENDAR_API_URL,
        )

    def _trim(self, window: tuple[date, date]) -> None:
        """Termine außerhalb des Fensters verwerfen (nach dem Schrumpfen einer Erweiterung)."""
        for fid, events in self._events.items():
            kept = [e for e in events if self._overlaps(e, *window)]
            if len(kept) != len(events):
                self._events[fid] = kept

    async def _sync_account(
        self, acc: _Account, feeds: list[_Feed], want: tuple[date, date], emails: set[str], results: dict[str, bool]
    ) -> None:
        """Alle Zweige eines Kontos; Fehler bleiben auf dieses Konto (Anmeldung, Netz) oder den Zweig (übrige) beschränkt."""
        results["attempted"] = True
        try:
            await self._refresh_access(acc, feeds)
            for feed in feeds:
                await self._sync_feed(acc, feed, want, emails, results)
        except GoogleAuthError as err:
            _LOGGER.warning("Anmeldung von %s ungültig: %s", acc.entry.title, err)
            acc.auth_error = True
            for feed in feeds:
                self._state[feed.id] = "stale"
            acc.entry.async_start_reauth(self.hass)
        except GoogleUnavailable as err:
            _LOGGER.debug("Google nicht erreichbar (%s): %s", acc.entry.title, err)
            results["unavailable"] = True
            for feed in feeds:
                self._state[feed.id] = "stale"
        except GoogleApiError as err:  # Kalenderliste o. Ä.
            _LOGGER.warning("Kalender-Abgleich von %s fehlgeschlagen: %s", acc.entry.title, err)

    async def _sync_feed(
        self, acc: _Account, feed: _Feed, want: tuple[date, date], emails: set[str], results: dict[str, bool]
    ) -> None:
        """Ein Google-Zweig. Anmeldung und Erreichbarkeit betreffen das ganze Konto (Ausnahme nach oben); alles andere nur diesen Zweig."""
        try:
            try:
                await self._sync_google_feed(acc, feed, want, emails)
            except (GoogleAuthError, GoogleUnavailable):
                raise
            except GoogleApiError as err:
                default = default_window(dt_util.now().date())
                if want != default:  # liegt es am erweiterten Fenster? Mit dem Standardfenster noch einmal versuchen
                    try:
                        await self._sync_google_feed(acc, feed, default, emails)
                    except (GoogleAuthError, GoogleUnavailable):
                        raise
                    except GoogleApiError:
                        pass  # auch das Standardfenster scheitert: der Kalender selbst ist das Problem
                    else:
                        results["extension_failed"] = True
                        return
                self._feed_rejected(feed, err, results)
            else:
                self._state[feed.id] = "ok"
                results["ok"] = results["google_ok"] = True
        except (GoogleAuthError, GoogleUnavailable):
            raise
        except Exception:  # noqa: BLE001 – ein unerwarteter Fehler in einem Zweig lässt die übrigen weiterlaufen
            _LOGGER.exception("Kalender %s nicht abrufbar", feed.target)
            self._state[feed.id] = "stale"

    def _feed_rejected(self, feed: _Feed, err: GoogleApiError, results: dict[str, bool]) -> None:
        """Google lehnt den Abruf dauerhaft ab (4xx, kein Kontingent): Zweig ist ``stale``; fehlende API-Freigabe wird gemeldet."""
        _LOGGER.warning("Kalender %s nicht abrufbar: %s", feed.target, err)
        if err.reason == REASON_API_DISABLED:
            results["api_disabled"] = True
        self._state[feed.id] = "stale"  # dauerhaft kaputter Kalender: bremst die anderen nicht

    async def _refresh_access(self, acc: _Account, feeds: list[_Feed]) -> None:
        """Schreibrechte der zugeordneten Kalender aus der Kalenderliste (Feiertage und Slot h sind nur lesbar)."""
        try:
            roles = {c["id"]: c["accessRole"] for c in await acc.api.list_calendars()}
        except (GoogleAuthError, GoogleUnavailable):
            raise
        except GoogleApiError as err:
            _LOGGER.warning("Kalenderliste von %s nicht abrufbar: %s", acc.entry.title, err)
            return
        for feed in feeds:
            self._writable[feed.id] = feed.key != "h" and roles.get(feed.target) in WRITABLE_ROLES

    async def _sync_google_feed(self, acc: _Account, feed: _Feed, want: tuple[date, date], emails: set[str]) -> None:
        api = acc.api
        time_min = dt_util.start_of_local_day(want[0]).isoformat()
        time_max = dt_util.start_of_local_day(want[1]).isoformat()
        span = [want[0].isoformat(), want[1].isoformat()]

        token = self._tokens.get(feed.id)
        if token and self._feed_ranges.get(feed.id) != span:
            token = None  # Fenster geändert: neu laden
        full = token is None
        try:
            items, new_token = await api.list_events(feed.target, time_min, time_max, token)
        except SyncTokenExpired:
            full = True
            items, new_token = await api.list_events(feed.target, time_min, time_max, None)

        masters = await self._series_rules(api, feed.target, items)
        writable = self._writable.get(feed.id, False)
        events: dict[str, dict] = {} if full else {e["instance"]: e for e in self._events.get(feed.id, [])}
        for item in items:
            item_id = item.get("id")
            if item.get("status") == "cancelled":
                events.pop(item_id, None)
                for instance in [i for i, e in events.items() if e.get("_series_id") == item_id]:
                    del events[instance]
                continue
            if "start" not in item or "end" not in item:
                continue
            if is_declined(item):  # abgelehnte Einladung: nicht zeigen (auch wenn sie zuvor angenommen war)
                events.pop(item.get("id"), None)
                continue
            series_id = item.get("recurringEventId")
            if series_id and not item.get("recurrence") and masters.get(series_id):
                item = {**item, "recurrence": masters[series_id]}
            try:
                event = normalize_google(item, feed.key, own_emails=emails, writable=writable)
            except (KeyError, ValueError, TypeError) as err:
                _LOGGER.debug("Termin %s übersprungen: %s", item_id, err)
                continue
            event.update(_feed=feed.id, _cal=feed.target, _account=feed.account)
            events[event["instance"]] = event

        self._events[feed.id] = list(events.values())
        if new_token:
            self._tokens[feed.id] = new_token
        else:
            self._tokens.pop(feed.id, None)
        self._feed_ranges[feed.id] = span

    async def _series_rules(self, api: GoogleCalendarApi, cal_id: str, items: list[dict]) -> dict[str, list[str] | None]:
        """``recurrence`` der Serien-Hauptterminen zu den aufgelösten Vorkommen (einmal je Serie und Abgleich)."""
        series_ids = sorted(
            {
                i["recurringEventId"]
                for i in items
                if i.get("status") != "cancelled" and i.get("recurringEventId") and not i.get("recurrence")
            }
        )
        if not series_ids:
            return {}
        gate = asyncio.Semaphore(MASTER_CONCURRENCY)

        async def fetch(series_id: str) -> list[str] | None:
            async with gate:
                try:
                    master = await api.get(cal_id, series_id)
                except (GoogleAuthError, GoogleUnavailable):
                    raise
                except GoogleApiError as err:
                    _LOGGER.debug("Serie %s nicht lesbar: %s", series_id, err)
                    return None
                return None if master.get("status") == "cancelled" else (master.get("recurrence") or None)

        fetched = await asyncio.gather(*(fetch(s) for s in series_ids), return_exceptions=True)
        for outcome in fetched:
            if isinstance(outcome, BaseException):
                raise outcome
        return dict(zip(series_ids, fetched))

    async def _sync_local_feed(self, feed: _Feed, want: tuple[date, date], results: dict[str, bool]) -> None:
        try:
            if feed.kind == "trash":
                events = await fetch_trash(self.hass, [feed.target], *want)
            else:
                events = await fetch_holidays_ics(self.hass, feed.target, *want)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.debug("Quelle %s nicht abrufbar: %s", feed.id, err)
            self._state[feed.id] = "stale"
            return
        for event in events:
            event["_feed"] = feed.id
        self._events[feed.id] = events
        self._state[feed.id] = "ok"
        results["ok"] = True

    # ------------------------------------------------------------------ Snapshot

    def _merged_events(self) -> list[dict]:
        if self._merged is None:
            all_events = [e for events in self._events.values() for e in events]
            merged = sorted(merge_events(all_events), key=self._sort_key)
            by_email = self._slot_by_email()
            for event in merged:
                event["who"] = self._who(event, by_email)
            self._merged = merged
        return self._merged

    def _slot_email(self, key: str) -> str | None:
        """Google-Adresse des Kontos, dem der Personen-Slot ``key`` gehört (None: Slot ohne Konto)."""
        if key not in PERSON_SLOTS:
            return None
        feed = self._target_feed(key)
        acc = self._accounts.get(feed.account) if feed else None
        if acc is None:
            return None
        email = str(acc.entry.data.get("email") or "").lower()
        return email or None

    def _slot_by_email(self) -> dict[str, str]:
        return {email: key for key in PERSON_SLOTS if (email := self._slot_email(key))}

    @staticmethod
    def _who(event: dict, by_email: dict[str, str]) -> list[str]:
        """Veranstalter-Slot zuerst, dann die eingeladenen Slots; ohne Teilnehmer oder Personen-Veranstalter ``[]``."""
        organizer = event["keys"][0]
        attendees = event.get("_attendees") or []
        if organizer not in PERSON_SLOTS or not attendees:
            return []
        invited = [slot for a in attendees if (slot := by_email.get(str(a.get("email")).lower())) and slot != organizer]
        return [organizer, *dict.fromkeys(invited)]

    def _invite_emails(self, key: str, slots: list[str]) -> dict[str, str]:
        """Adressen der einzuladenden Slots (ohne den Einlader ``key``); ein Slot ohne Konto ist ``invalid``."""
        out: dict[str, str] = {}
        for slot in dict.fromkeys(slots):
            if slot == key:
                continue
            email = self._slot_email(slot)
            if email is None:
                raise KalenderError("invalid", f"{SLOTS[slot]['name']} hat kein verbundenes Google-Konto")
            out[slot] = email
        return out

    def _local_dates(self, event: dict) -> tuple[date, date]:
        """Erster Tag und Tag nach dem letzten (lokal) – für Fenster-Filter und Sortierung."""
        try:
            if event["all_day"]:
                first, after = date.fromisoformat(event["start"]), date.fromisoformat(event["end"])
            else:
                start = dt_util.as_local(datetime.fromisoformat(event["start"]))
                end = dt_util.as_local(datetime.fromisoformat(event["end"]))
                first = start.date()
                after = end.date() if end.time() == datetime.min.time() and end > start else end.date() + timedelta(days=1)
        except (KeyError, ValueError):
            today = dt_util.now().date()
            return today, today + timedelta(days=1)
        return first, max(after, first + timedelta(days=1))

    def _sort_key(self, event: dict) -> tuple:
        return (self._local_dates(event)[0], not event["all_day"], event["start"], event["title"])

    def find_event(self, event_id: str, instance: str | None = None) -> dict | None:
        """Zusammengeführter Termin mit internen Feldern (``_cal``, ``_account``, ``_series_id``, ``_feed``)."""
        for event in self._merged_events():
            if event["id"] == event_id and (instance is None or event.get("instance") == instance):
                return event
        return None

    def _target_feed(self, key: str) -> _Feed | None:
        for feed in self._plan().values():
            if feed.kind == "google" and feed.key == key:
                return feed
        return None

    def calendar_for_key(self, key: str) -> tuple[str, str] | None:
        """(Entry-ID, Google-Kalender-ID) des Aura-Kalenders ``key`` (nur Google-Slots), sonst None."""
        feed = self._target_feed(key)
        return (feed.account, feed.target) if feed else None

    def account_api(self, entry_id: str) -> GoogleCalendarApi | None:
        acc = self._accounts.get(entry_id)
        return acc.api if acc else None

    def _source_status(self, feeds: list[_Feed]) -> str:
        if not feeds:
            return "not_configured"
        states = []
        for feed in feeds:
            acc = self._accounts.get(feed.account) if feed.account else None
            # Noch nicht abgeglichen (Start, frisch zugeordnet): „ok“ – „stale“ heißt, dass ein Abruf gescheitert ist
            states.append("auth_error" if acc is not None and acc.auth_error else self._state.get(feed.id, "ok"))
        for worst in ("auth_error", "stale"):
            if worst in states:
                return worst
        return "ok"

    def _sources(self) -> list[dict[str, Any]]:
        plan = list(self._plan().values())
        out = []
        for key, slot in SLOTS.items():
            feeds = [f for f in plan if f.key == key]
            google = [f for f in feeds if f.kind == "google"]
            account = google[0].account if google and key not in ("m", "h") else None
            person = slot["person"]
            if key in PERSON_SLOTS and account and (acc := self._accounts.get(account)) and acc.entry.options.get("person"):
                person = acc.entry.options["person"]
            picture = None
            if person and (state := self.hass.states.get(person)):
                picture = state.attributes.get("entity_picture")
            out.append(
                {
                    "key": key,
                    "name": slot["name"],
                    "color": slot["color"],
                    "icon": slot["icon"],
                    "picture": picture,
                    "person": person,
                    "writable": key not in ("m", "h") and any(self._writable.get(f.id, False) for f in google),
                    "status": self._source_status(feeds),
                    "account": account,
                }
            )
        return out

    @property
    def loaded_range(self) -> tuple[date, date]:
        """Geladenes Fenster ``[start, end)``."""
        return self._range

    def snapshot(self, start: date | None = None, end: date | None = None) -> dict[str, Any]:
        """Snapshot nach Datenvertrag; mit ``start``/``end`` nur Termine, die dieses Fenster berühren."""
        events = self._merged_events()
        if start is not None or end is not None:
            lo = start or date.min
            hi = end or date.max
            events = [e for e in events if self._overlaps(e, lo, hi)]
        return {
            "now": dt_util.now().replace(microsecond=0).isoformat(),
            "stand": self._stand.replace(microsecond=0).isoformat() if self._stand else None,
            "online": self._online,
            "range": {"start": self._range[0].isoformat(), "end": self._range[1].isoformat()},
            "sources": self._sources(),
            "events": [_public(e) for e in events],
        }

    def _overlaps(self, event: dict, lo: date, hi: date) -> bool:
        first, after = self._local_dates(event)
        return first < hi and after > lo

    # ------------------------------------------------------------------ Schreiben

    def _require_online(self) -> None:
        if not self._online:
            raise KalenderError("offline", "Google ist nicht erreichbar")

    def _tz(self) -> ZoneInfo:
        return ZoneInfo(self.hass.config.time_zone)

    def _writable_target(self, key: str) -> tuple[str, str]:
        """(Entry-ID, Google-Kalender-ID) des Aura-Kalenders ``key``; nur wenn er beschreibbar ist."""
        feed = self._target_feed(key)
        if feed is None or not self._writable.get(feed.id, False):
            raise KalenderError("not_writable", "Dieser Kalender ist nicht beschreibbar")
        return feed.account, feed.target

    def _target_event(self, data: dict[str, Any]) -> dict:
        """Zu ändernder Termin samt internen Feldern; prüft Schreibrecht und ``instance``."""
        event = self.find_event(data["id"], data.get("instance"))
        if event is None:
            raise KalenderError("not_found", "Termin nicht gefunden")
        if not event.get("editable") or not event.get("_cal") or not event.get("_account"):
            raise KalenderError("not_writable", "Dieser Termin ist nicht änderbar")
        if data["scope"] == "one" and event.get("_series_id") and not data.get("instance"):
            raise KalenderError("invalid", "Für ein einzelnes Vorkommen fehlt die instance")
        return event

    @staticmethod
    def _target_id(event: dict, scope: str) -> str:
        """Google-ID, auf die die Operation wirkt: das Vorkommen oder die Serie (ohne Serie: der Termin selbst)."""
        return event["instance"] if scope == "one" else (event.get("_series_id") or event["instance"])

    async def _write(self, entry_id: str, op: str, *args: Any, **kwargs: Any) -> Any:
        """Google-Aufruf ``op`` des Kontos; Fehler werden zu ``KalenderError`` (``auth``/``offline``/``not_found`` …)."""
        acc = self._accounts.get(entry_id)
        if acc is None:
            raise KalenderError("not_writable", "Konto nicht verfügbar")
        if acc.auth_error:
            raise KalenderError("auth", "Anmeldung bei Google ungültig")
        try:
            return await getattr(acc.api, op)(*args, **kwargs)
        except GoogleAuthError as err:
            _LOGGER.warning("Anmeldung von %s ungültig: %s", acc.entry.title, err)
            acc.auth_error = True
            acc.entry.async_start_reauth(self.hass)
            self._touch()
            raise KalenderError("auth", "Anmeldung bei Google ungültig") from err
        except GoogleUnavailable as err:
            raise KalenderError("offline", "Google ist nicht erreichbar") from err
        except GoogleApiError as err:
            if err.status == 409 and op == "insert" and (event_id := args[1].get("id")):
                # Die selbst vergebene ID gibt es schon: dieselbe Anlage kam bereits an. Der Termin existiert, also Erfolg.
                _LOGGER.debug("Termin %s existiert schon (409), gilt als angelegt", event_id)
                return {"id": event_id, "iCalUID": f"{event_id}@google.com"}
            if err.status in (404, 410):
                self._spawn(self.sync(force=True))  # Cache ist veraltet
                raise KalenderError("not_found", "Termin nicht mehr vorhanden") from err
            if err.status == 403:
                raise KalenderError("not_writable", "Google verweigert das Schreiben") from err
            _LOGGER.warning("Google lehnt die Anfrage ab (%s): %s", err.status, err)
            raise KalenderError("invalid", "Google hat die Anfrage abgelehnt") from err

    async def _resync(self) -> None:
        """Abgleich nach einer Änderung; die Antwort wartet höchstens ``RESYNC_TIMEOUT_S`` darauf (Fehler zählen nicht)."""
        task = self.hass.async_create_background_task(self._guarded(self.sync(force=True)), "aura_kalender resync")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        await asyncio.wait({task}, timeout=RESYNC_TIMEOUT_S)

    def _times(self, data: dict[str, Any], all_day: bool) -> tuple[date | datetime, date | datetime]:
        tz = self._tz()
        try:
            start = parse_when(data["start"], all_day, tz)
            end = parse_when(data["end"], all_day, tz)
        except ValueError as err:
            raise KalenderError("invalid", str(err)) from err
        if end <= start:
            raise KalenderError("invalid", "Das Ende muss nach dem Beginn liegen")
        return start, end

    async def create(self, data: dict[str, Any]) -> str:
        """Termin im Google-Kalender von ``data["key"]`` anlegen; gibt die Aura-ID zurück."""
        self._require_online()
        repeat = data.get("repeat", "none")
        if repeat == "custom":
            raise KalenderError("invalid", "Eine benutzerdefinierte Wiederholung lässt sich nicht anlegen")
        start, end = self._times(data, data["all_day"])
        entry_id, cal_id = self._writable_target(data["key"])
        invited = self._invite_emails(data["key"], data.get("attendees") or [])
        tz_name = self.hass.config.time_zone
        body: dict[str, Any] = {
            "id": _new_event_id(),  # eigene ID: eine wiederholte Anlage derselben ID liefert 409 statt eines Duplikats
            "summary": data["title"],
            "start": when_body(start, tz_name),
            "end": when_body(end, tz_name),
        }
        if data.get("location"):
            body["location"] = data["location"]
        if rules := rrule_from_repeat(repeat):
            body["recurrence"] = rules
        if invited:
            body["attendees"] = [{"email": email} for email in invited.values()]
            created = await self._write(entry_id, "insert", cal_id, body, send_updates="all")
        else:
            created = await self._write(entry_id, "insert", cal_id, body)
        await self._resync()
        return str(created.get("iCalUID") or created.get("id") or "")

    async def update(self, data: dict[str, Any]) -> None:
        """Termin ändern (``scope``: ``one`` = Vorkommen, ``series`` = ganze Serie); ``key`` ändern = verschieben."""
        self._require_online()
        scope = data["scope"]
        event = self._target_event(data)
        entry_id, cal_id = event["_account"], event["_cal"]
        target = self._target_id(event, scope)
        in_series = bool(event.get("_series_id"))
        tz = self._tz()
        body: dict[str, Any] = {}

        move_to = None
        if (key := data.get("key")) is not None and key != event["keys"][0]:
            if scope == "one" and in_series:  # Google dokumentiert das Verschieben eines einzelnen Vorkommens nicht
                raise KalenderError("not_writable", "Ein einzelnes Vorkommen einer Serie lässt sich nicht verschieben")
            dest_account, dest_cal = self._writable_target(key)
            if dest_account != entry_id:
                raise KalenderError("not_writable", "Verschieben zwischen Konten ist nicht möglich")
            if dest_cal != cal_id:
                move_to = dest_cal

        if "title" in data:
            body["summary"] = data["title"]
        if "location" in data:
            body["location"] = data["location"]
        live_attendees: list[dict] | None = None
        if "attendees" in data:
            # Frisch von Google lesen (Organisator-Kopie): ``patch`` ersetzt die ganze Liste, der Cache darf nicht die Grundlage sein
            live = await self._write(entry_id, "get", cal_id, target)
            live_attendees = [a for a in live.get("attendees") or [] if isinstance(a, dict) and a.get("email")]
            people = self._attendee_list(event, data["attendees"], live_attendees)
            if people is not None:
                body["attendees"] = people

        ha_zone = self.hass.config.time_zone
        master: dict[str, Any] | None = None
        shift: tuple | None = None  # (alter Beginn, neuer Beginn, Zone) des Haupttermins -> EXDATE/RDATE/RRULE
        times_set = False
        if "start" in data:  # Beginn und Ende kommen immer zusammen (das Schema prüft es)
            all_day = data.get("all_day", event["all_day"])
            start, end = self._times(data, all_day)
            current = (parse_when(event["start"], event["all_day"], tz), parse_when(event["end"], event["all_day"], tz))
            # Der Dialog schickt die Zeiten oft unverändert mit: dann bleiben sie unangetastet.
            if all_day != event["all_day"] or (start, end) != current:
                zone_name = ha_zone
                if scope == "series" and in_series:
                    master = await self._write(entry_id, "get", cal_id, target)
                    master_zone = node_zone(master["start"], tz)
                    zone_name = master_zone.key
                    master_start = master_time(master["start"], master_zone)
                    start, end = series_times(current[0], start, end, master_start, master_zone, tz)
                    shift = (master_start, start, master_zone)
                toggled = all_day != event["all_day"]
                body["start"] = when_body(start, zone_name, clear_other=toggled)
                body["end"] = when_body(end, zone_name, clear_other=toggled)
                times_set = True

        repeat = data.get("repeat")
        recurrence: list[str] | None = None
        # Ein einzelnes Vorkommen einer Serie hat keine eigene Regel; „custom“ und „unverändert“ rühren sie nie an.
        if repeat not in (None, "custom") and repeat != event["repeat"] and (scope == "series" or not in_series):
            rules = rrule_from_repeat(repeat)
            if rules is None:
                recurrence = []
            elif scope == "series" and in_series:
                if master is None:
                    master = await self._write(entry_id, "get", cal_id, target)
                recurrence = _replace_rrule(master.get("recurrence") or [], rules)  # EXDATE/RDATE bleiben
            else:
                recurrence = rules
                if not times_set and not event["all_day"]:  # Google verlangt für Serien mit Uhrzeit die Zeitzone
                    body["start"] = when_body(parse_when(event["start"], False, tz), ha_zone)
                    body["end"] = when_body(parse_when(event["end"], False, tz), ha_zone)
        if shift is not None and recurrence != []:
            # Die Serie wandert: Ausnahmen (EXDATE/RDATE) ziehen mit, BYDAY/BYMONTHDAY der RRULE folgen dem neuen Tag.
            # Eine eben erst ersetzte Regel (``recurrence``) hat kein BYDAY/UNTIL und gilt schon für den neuen Beginn.
            base = recurrence if recurrence is not None else (master.get("recurrence") or [])
            try:
                shifted = shift_recurrence(base, *shift)
            except ValueError as err:
                _LOGGER.debug("Serie lässt sich nicht verschieben: %s", err)
                raise KalenderError("invalid", "Diese Serie bitte in der Google-App verschieben.") from err
            if recurrence is not None or shifted != base:
                recurrence = shifted
        if recurrence is not None:
            body["recurrence"] = recurrence

        if not body and move_to is None:
            return
        changed = False
        try:
            if move_to is not None:
                await self._write(entry_id, "move", cal_id, target, move_to)
                changed = True
            if body:
                if body.get("attendees") or (live_attendees if live_attendees is not None else event.get("_attendees")):
                    await self._write(entry_id, "patch", move_to or cal_id, target, body, send_updates="all")
                else:
                    await self._write(entry_id, "patch", move_to or cal_id, target, body)
                changed = True
        finally:
            if changed:
                await self._resync()

    def _attendee_list(self, event: dict, slots: list[str], existing: list[dict]) -> list[dict] | None:
        """Neue Teilnehmerliste: fremde Adressen und der Veranstalter bleiben, Personen-Slots werden durch ``slots`` ersetzt.

        ``None``, wenn sich nichts ändert.
        """
        organizer = event["keys"][0]
        wanted = self._invite_emails(organizer, slots)
        by_email = self._slot_by_email()
        result: list[dict] = []
        for att in existing:
            email = str(att.get("email")).lower()
            slot = by_email.get(email)
            if slot is None or slot == organizer or att.get("organizer") or slot in wanted:
                result.append(att)
        have = {str(a.get("email")).lower() for a in result}
        result.extend({"email": email} for email in wanted.values() if email not in have)
        if [a.get("email") for a in result] == [a.get("email") for a in existing]:
            return None
        return result

    async def delete(self, data: dict[str, Any]) -> None:
        """Termin löschen: ``scope`` ``one`` = Vorkommen, ``series`` = ganze Serie."""
        self._require_online()
        event = self._target_event(data)
        args = (event["_account"], "delete", event["_cal"], self._target_id(event, data["scope"]))
        if event.get("_attendees"):
            await self._write(*args, send_updates="all")
        else:
            await self._write(*args)
        await self._resync()


def get_hub(hass: HomeAssistant) -> KalenderHub:
    """Hub aus ``hass.data`` (legt ihn beim ersten Aufruf an)."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if (hub := domain_data.get("hub")) is None:
        hub = domain_data["hub"] = KalenderHub(hass)
    return hub
