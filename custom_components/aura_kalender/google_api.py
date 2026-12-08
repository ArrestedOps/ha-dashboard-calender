"""Aura Kalender: schlanker Google-Calendar-REST-Client (nur das, was die Integration braucht)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote

import aiohttp

from homeassistant.helpers import config_entry_oauth2_flow

# Ab neueren HA-Versionen kann das Token-Auffrischen eigene Fehlerklassen werfen.
_REAUTH_ERRORS: tuple[type[Exception], ...] = tuple(
    getattr(config_entry_oauth2_flow, name)
    for name in ("OAuth2TokenRequestReauthError",)
    if hasattr(config_entry_oauth2_flow, name)
)
_TRANSIENT_ERRORS: tuple[type[Exception], ...] = tuple(
    getattr(config_entry_oauth2_flow, name)
    for name in ("OAuth2TokenRequestTransientError",)
    if hasattr(config_entry_oauth2_flow, name)
)

API_BASE = "https://www.googleapis.com/calendar/v3"
REQUEST_TIMEOUT_S = 15
PAGE_SIZE = 250

REASON_API_DISABLED = "accessNotConfigured"  # Google Calendar API im Cloud-Projekt nicht aktiviert (403)
_RATE_LIMIT_REASONS = ("rateLimitExceeded", "userRateLimitExceeded")  # 403, aber nur vorübergehend


class GoogleApiError(Exception):
    """Google hat die Anfrage abgelehnt (übrige 4xx); ``status`` trägt den HTTP-Code, ``reason`` den Grund aus dem Fehlerkörper."""

    def __init__(self, message: str = "", status: int | None = None, reason: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason


class GoogleAuthError(GoogleApiError):
    """Anmeldung ungültig oder widerrufen (401, ``invalid_grant``)."""


class GoogleUnavailable(GoogleApiError):
    """Google nicht erreichbar: Netzwerk, Zeitüberschreitung (15 s), 5xx, 429 oder 403 wegen Kontingent (``rateLimitExceeded``)."""


class SyncTokenExpired(GoogleApiError):
    """Der Sync-Token ist abgelaufen (HTTP 410 bei ``list_events`` mit Token); Voll-Abgleich nötig."""


def _error_reason(text: str) -> str | None:
    """Grund aus dem Google-Fehlerkörper (``error.errors[].reason``, ersatzweise ``error.details[].reason``)."""
    try:
        error = json.loads(text).get("error")
    except (ValueError, AttributeError):
        return None
    if not isinstance(error, dict):
        return None
    for entry in (*(error.get("errors") or []), *(error.get("details") or [])):
        if isinstance(entry, dict) and (reason := entry.get("reason")):
            return REASON_API_DISABLED if reason == "SERVICE_DISABLED" else str(reason)
    return None


def _cal(cal_id: str) -> str:
    return f"{API_BASE}/calendars/{quote(cal_id, safe='')}"


def _event(cal_id: str, event_id: str) -> str:
    return f"{_cal(cal_id)}/events/{quote(event_id, safe='')}"


def _updates(send_updates: str | None) -> dict[str, Any] | None:
    """Query-Parameter ``sendUpdates`` (``all`` = Einladungs-/Änderungsmails an die Teilnehmer)."""
    return {"sendUpdates": send_updates} if send_updates else None


class GoogleCalendarApi:
    """Dünner Client über einer OAuth2Session; wirft ausschließlich ``GoogleApiError``-Unterklassen."""

    def __init__(
        self,
        session: config_entry_oauth2_flow.OAuth2Session,
        websession: aiohttp.ClientSession,
    ) -> None:
        self._session = session
        self._web = websession

    async def _headers(self) -> dict[str, str]:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_S):
                await self._session.async_ensure_token_valid()
        except aiohttp.ClientResponseError as err:
            if err.status in (400, 401, 403):  # invalid_grant, widerrufen
                raise GoogleAuthError(err.message, err.status) from err
            raise GoogleUnavailable(err.message, err.status) from err
        except _REAUTH_ERRORS as err:
            raise GoogleAuthError(str(err)) from err
        except (aiohttp.ClientError, asyncio.TimeoutError, *_TRANSIENT_ERRORS) as err:
            raise GoogleUnavailable(str(err) or type(err).__name__) from err
        return {"Authorization": f"Bearer {self._session.token['access_token']}"}

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = await self._headers()
        try:
            async with self._web.request(
                method,
                url,
                params=params,
                json=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
            ) as resp:
                status = resp.status
                if status < 300:
                    if status == 204:
                        return {}
                    return await resp.json(content_type=None) or {}
                body = await resp.text()
                detail = body[:200]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            # ValueError: 2xx mit ungültigem JSON-Text
            raise GoogleUnavailable(str(err) or type(err).__name__) from err

        reason = _error_reason(body) if status == 403 else None
        if status == 401:
            raise GoogleAuthError(detail, status)
        if status >= 500 or status == 429 or reason in _RATE_LIMIT_REASONS:  # Kontingent: später erneut versuchen
            raise GoogleUnavailable(detail, status, reason)
        raise GoogleApiError(detail, status, reason)

    async def list_calendars(self) -> list[dict[str, Any]]:
        """Kalenderliste des Kontos (``id``, ``summary``, ``accessRole``, ``primary``)."""
        out: list[dict[str, Any]] = []
        params: dict[str, Any] = {"maxResults": 250}
        while True:
            data = await self._request("GET", f"{API_BASE}/users/me/calendarList", params=params)
            for c in data.get("items", []):
                out.append(
                    {
                        "id": c["id"],
                        "summary": c.get("summary", ""),
                        "accessRole": c.get("accessRole", "reader"),
                        "primary": bool(c.get("primary", False)),
                    }
                )
            if not (token := data.get("nextPageToken")):
                return out
            params = {"maxResults": 250, "pageToken": token}

    async def list_events(
        self,
        cal_id: str,
        time_min: str,
        time_max: str,
        sync_token: str | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Rohe Google-Termine (Serien aufgelöst) und der neue Sync-Token.

        Mit ``sync_token`` gibt Google ``timeMin``/``timeMax`` nicht zu; dann geht der Token
        allein hinaus und gelöschte Termine (``status: cancelled``) kommen mit zurück.
        """
        base: dict[str, Any] = {"singleEvents": "true", "maxResults": PAGE_SIZE}
        if sync_token:
            base.update(syncToken=sync_token, showDeleted="true")
        else:
            base.update(timeMin=time_min, timeMax=time_max)
        items: list[dict[str, Any]] = []
        page: str | None = None
        while True:
            params = dict(base, pageToken=page) if page else base
            try:
                data = await self._request("GET", f"{_cal(cal_id)}/events", params=params)
            except GoogleApiError as err:
                if err.status == 410 and sync_token:
                    raise SyncTokenExpired(str(err), 410) from err
                raise
            items.extend(data.get("items", []))
            if not (page := data.get("nextPageToken")):
                return items, data.get("nextSyncToken")

    async def insert(self, cal_id: str, body: dict[str, Any], send_updates: str | None = None) -> dict[str, Any]:
        return await self._request("POST", f"{_cal(cal_id)}/events", body=body, params=_updates(send_updates))

    async def patch(
        self, cal_id: str, event_id: str, body: dict[str, Any], send_updates: str | None = None
    ) -> dict[str, Any]:
        return await self._request("PATCH", _event(cal_id, event_id), body=body, params=_updates(send_updates))

    async def delete(self, cal_id: str, event_id: str, send_updates: str | None = None) -> None:
        await self._request("DELETE", _event(cal_id, event_id), params=_updates(send_updates))

    async def move(self, cal_id: str, event_id: str, dest_cal_id: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"{_event(cal_id, event_id)}/move",
            params={"destination": dest_cal_id},
        )

    async def get(self, cal_id: str, event_id: str) -> dict[str, Any]:
        return await self._request("GET", _event(cal_id, event_id))
