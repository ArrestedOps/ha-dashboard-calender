"""Reines Modell von Aura Kalender (ohne Home-Assistant-Importe).

Übersetzt Google-Calendar-Termine in das Aura-Termin-Format (Datenvertrag Integration <-> Oberfläche),
bildet Wiederholungen ab und führt gleiche Termine aus mehreren Kalendern zusammen.

Ein normalisierter Termin hat die Felder des Datenvertrags
(``id, instance, keys, title, start, end, all_day, location, private, editable, organizer, repeat``)
und zusätzlich interne Felder mit Unterstrich-Präfix. Sie sind nur für die Integration gedacht und werden
vor dem Senden an die Oberfläche entfernt:

``_organizer_self``  True, wenn diese Kopie im Kalender des Veranstalters liegt (Google: ``organizer.self``
                     oder keine Veranstalter-Angabe). Nur diese Kopie ist das Schreibziel; ``merge_events``
                     stellt sie an die erste Stelle von ``keys``.
``_series_id``       Google-ID der Serie (``recurringEventId``), sonst None; für „Ganze Serie“ ändern/löschen.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

BUSY_TITLE = "Beschäftigt"
NO_TITLE = "(Ohne Titel)"
PRIVATE_VISIBILITIES = ("private", "confidential")

REPEATS = ("none", "daily", "weekly", "biweekly", "monthly", "custom")

_RRULE_BY_REPEAT = {
    "daily": ["RRULE:FREQ=DAILY"],
    "weekly": ["RRULE:FREQ=WEEKLY"],
    "biweekly": ["RRULE:FREQ=WEEKLY;INTERVAL=2"],
    "monthly": ["RRULE:FREQ=MONTHLY"],
}


_WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _start_date(start: str | None) -> date | None:
    if not start:
        return None
    try:
        return datetime.fromisoformat(start).date()  # Datum in der Zeit des Termins (Offset bleibt erhalten)
    except ValueError:
        return None


def repeat_from_rrule(rules: list[str] | None, start: str | None = None) -> str:
    """Google-``recurrence`` -> Wiederholung des Dialogs (``none|daily|weekly|biweekly|monthly|custom``).

    Alles, was der Dialog nicht ausdrücken kann (jährlich, mehrere Wochentage, COUNT/UNTIL, anderes Intervall,
    mehrere Regeln), ist ``custom``. EXDATE-Zeilen (gelöschte Vorkommen) ändern die Einordnung nicht.

    Mit ``start`` (Beginn des Termins, ``YYYY-MM-DD`` oder ISO-Zeit) werden auch die Schreibweisen der
    Google-Apps erkannt: ``FREQ=WEEKLY;BYDAY=<Wochentag des Beginns>`` ist ``weekly``/``biweekly``,
    ``FREQ=MONTHLY;BYMONTHDAY=<Tag des Beginns>`` ist ``monthly``. Ohne ``start`` bleiben sie ``custom``.
    """
    if not rules:
        return "none"
    rrules = []
    for line in rules:
        name = str(line).partition(":")[0].strip().upper()
        if name == "RRULE":
            rrules.append(str(line).partition(":")[2])
        elif name not in ("EXDATE", "EXRULE"):
            return "custom"  # RDATE o. Ä.
    if len(rrules) != 1:
        return "custom"
    parts: dict[str, str] = {}
    for chunk in rrules[0].split(";"):
        name, _, value = chunk.partition("=")
        if name.strip():
            parts[name.strip().upper()] = value.strip().upper()
    freq = parts.pop("FREQ", "")
    interval = parts.pop("INTERVAL", "1")
    start_day = _start_date(start)
    if start_day is not None:
        if freq == "WEEKLY" and parts.get("BYDAY") == _WEEKDAYS[start_day.weekday()]:
            del parts["BYDAY"]
        elif freq == "MONTHLY" and parts.get("BYMONTHDAY") == str(start_day.day):
            del parts["BYMONTHDAY"]
    if parts:  # BYDAY, COUNT, UNTIL, …
        return "custom"
    if freq == "DAILY" and interval == "1":
        return "daily"
    if freq == "WEEKLY" and interval == "1":
        return "weekly"
    if freq == "WEEKLY" and interval == "2":
        return "biweekly"
    if freq == "MONTHLY" and interval == "1":
        return "monthly"
    return "custom"


def rrule_from_repeat(repeat: str) -> list[str] | None:
    """Wiederholung des Dialogs -> Google-``recurrence``. ``none`` und ``custom`` ergeben None (nichts schreiben)."""
    if repeat in ("none", "custom"):
        return None
    try:
        return list(_RRULE_BY_REPEAT[repeat])
    except KeyError:
        raise ValueError(f"Unbekannte Wiederholung: {repeat!r}") from None


def _time_field(node: dict[str, Any]) -> tuple[str, bool]:
    """Google ``start``/``end`` -> (Wert, ganztägig). Ganztägig: ``YYYY-MM-DD``; sonst ISO-Zeit mit Offset."""
    if node.get("date"):
        return str(node["date"]), True
    value = str(node["dateTime"])
    if node.get("timeZone"):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return value, False
        if parsed.tzinfo is None:  # Zeit ohne Offset: Zone des Feldes anwenden
            try:
                return parsed.replace(tzinfo=ZoneInfo(node["timeZone"])).isoformat(), False
            except (KeyError, ValueError, OSError):
                return value, False
    return value, False


def _is_own_organizer(organizer: dict[str, Any] | None, own_emails: set[str]) -> bool:
    """Veranstalter ist eines der verbundenen Konten (oder es gibt keine Angabe = eigener Termin)."""
    if not organizer:
        return True
    if organizer.get("self"):
        return True
    email = str(organizer.get("email") or "").lower()
    return bool(email) and email in {e.lower() for e in own_emails}


def is_declined(item: dict) -> bool:
    """Hat das verbundene Konto die Einladung abgelehnt? (Der eigene Teilnehmer, ``self``, hat ``responseStatus`` ``declined``.)

    Google zeigt solche Termine nicht; Aura Kalender blendet sie ebenfalls aus.
    """
    return any(
        isinstance(a, dict) and a.get("self") and a.get("responseStatus") == "declined" for a in item.get("attendees") or []
    )


def normalize_google(item: dict, key: str, *, own_emails: set[str], writable: bool = True) -> dict:
    """Google-Termin (JSON) -> Aura-Termin.

    ``key`` ist der Aura-Kalender, aus dem die Kopie stammt, ``own_emails`` die E-Mail-Adressen aller verbundenen
    Google-Konten, ``writable`` ob der Kalender Schreibrechte erlaubt (``accessRole`` writer/owner).

    - Aura-ID ist die ``iCalUID`` (gleich in allen Kalendern, in denen der Termin steht), ersatzweise die Event-ID.
    - Private und vertrauliche Termine (``visibility`` private/confidential) werden hier maskiert: Titel
      „Beschäftigt“, kein Ort, kein Veranstalter, nicht editierbar. Beschreibung wird nie übernommen.
    - ``editable``: Kalender beschreibbar, nicht privat und Veranstalter ist ein verbundenes Konto (oder unbekannt).
    - ``repeat``: aus ``recurrence``. Ein einzelnes Vorkommen einer Serie (``recurringEventId``) trägt von Google
      keine Regel; hat der Aufrufer sie nicht als ``recurrence`` ergänzt, gilt ``custom`` (nie fälschlich ``none``).
    """
    start, all_day = _time_field(item["start"])
    end, _ = _time_field(item["end"])
    private = item.get("visibility") in PRIVATE_VISIBILITIES
    organizer = item.get("organizer") or None
    own_organizer = _is_own_organizer(organizer, own_emails)
    organizer_self = organizer is None or bool(organizer.get("self"))

    if item.get("recurrence"):
        repeat = repeat_from_rrule(item["recurrence"], start=start)
    elif item.get("recurringEventId"):
        repeat = "custom"
    else:
        repeat = "none"

    organizer_name = None
    if not own_organizer and not private:
        organizer_name = organizer.get("displayName") or organizer.get("email") or None

    return {
        "id": item.get("iCalUID") or item["id"],
        "instance": item["id"],
        "keys": [key],
        "title": BUSY_TITLE if private else (item.get("summary") or NO_TITLE),
        "start": start,
        "end": end,
        "all_day": all_day,
        "location": None if private else (item.get("location") or None),
        "private": private,
        "editable": bool(writable and not private and own_organizer),
        "organizer": organizer_name,
        "repeat": repeat,
        "_organizer_self": organizer_self,
        "_series_id": item.get("recurringEventId") or None,
        "_attendees": [a for a in item.get("attendees") or [] if isinstance(a, dict) and a.get("email")],
    }


def _instant(value: str, all_day: bool) -> str:
    """Vergleichswert für „gleicher Beginn“: UTC-Zeitpunkt, bei ganztägigen Terminen das Datum."""
    if all_day:
        return value
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        return parsed.isoformat()
    return parsed.astimezone(timezone.utc).isoformat()


def merge_events(events: list[dict]) -> list[dict]:
    """Gleiche Termine aus mehreren Kalendern zu einem zusammenführen (Schlüssel: ``id`` + Beginn).

    Einzelne Vorkommen einer Serie teilen die ``iCalUID``, unterscheiden sich aber im Beginn und bleiben getrennt.
    Das Ergebnis folgt der Reihenfolge des ersten Auftretens und nimmt die Felder der Veranstalter-Kopie
    (``_organizer_self``, sonst die erste); ``keys`` ist die Vereinigung, Veranstalter-Kalender zuerst
    (Schreibziel). ``editable`` gilt nur, wenn diese Kopie editierbar ist; liegt keine Veranstalter-Kopie vor,
    ist der Termin nicht editierbar. Ist irgendeine Kopie privat, ist
    der ganze Termin maskiert. Eingaben werden nicht verändert.
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    for event in events:
        groups.setdefault((event["id"], _instant(event["start"], event["all_day"])), []).append(event)

    merged = []
    for copies in groups.values():
        ordered = sorted(copies, key=lambda e: not e.get("_organizer_self", False))  # stabil
        result = dict(ordered[0])
        result["keys"] = list(dict.fromkeys(k for e in ordered for k in e["keys"]))
        if not ordered[0].get("_organizer_self", False):  # keine Veranstalter-Kopie: Schreibziel wäre eine Gast-Kopie
            result["editable"] = False
        if any(e["private"] for e in ordered):
            result.update(title=BUSY_TITLE, location=None, organizer=None, private=True, editable=False)
        merged.append(result)
    return merged


# ---------------------------------------------------------------------------------------------- Schreiben


def parse_when(value: str, all_day: bool, tz: ZoneInfo) -> date | datetime:
    """Zeitangabe des Dialogs -> ``date`` (ganztägig) oder zeitzonenbehaftetes ``datetime``.

    Ganztägig: genau ``YYYY-MM-DD``. Sonst ISO-Zeit; ohne Offset gilt die Zone ``tz``.
    Wirft ``ValueError`` bei ungültigen Werten.
    """
    if not isinstance(value, str):
        raise ValueError(f"Ungültige Zeitangabe: {value!r}")
    try:
        if all_day:
            if len(value) != 10:
                raise ValueError
            return date.fromisoformat(value)
        if len(value) <= 10:
            raise ValueError
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Ungültige Zeitangabe: {value!r}") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def when_body(value: date | datetime, tz_name: str, *, clear_other: bool = False) -> dict[str, str | None]:
    """Beginn/Ende für Google: ganztägig ``{"date"}``, sonst ``{"dateTime", "timeZone"}``.

    ``clear_other`` (Umschalten ganztägig <-> mit Uhrzeit per PATCH): das Feld der anderen Art ausdrücklich auf
    ``None`` setzen, sonst behält Google es und lehnt den Termin ab.
    """
    if isinstance(value, datetime):
        body: dict[str, str | None] = {"dateTime": value.isoformat(), "timeZone": tz_name}
        if clear_other:
            body["date"] = None
        return body
    body = {"date": value.isoformat()}
    if clear_other:
        body["dateTime"] = None
    return body


def node_zone(node: dict[str, Any], default: ZoneInfo) -> ZoneInfo:
    """Zone eines Google-``start``/``end`` (``timeZone``); ohne gültige Angabe ``default``."""
    try:
        return ZoneInfo(node["timeZone"]) if node.get("timeZone") else default
    except (KeyError, ValueError, OSError):
        return default


def master_time(node: dict[str, Any], tz: ZoneInfo) -> date | datetime:
    """``start`` eines Google-Termins (Serien-Haupttermins) als ``parse_when``-Wert."""
    value, all_day = _time_field(node)
    return parse_when(value, all_day, tz)


def _wall(value: date | datetime, tz: ZoneInfo) -> datetime:
    """Uhrzeit auf der Wanduhr der Zone ``tz`` (ganztägig: Mitternacht), ohne Zeitzone."""
    if isinstance(value, datetime):
        return value.astimezone(tz).replace(tzinfo=None)
    return datetime.combine(value, time.min)


def series_times(
    instance_start: date | datetime,
    new_start: date | datetime,
    new_end: date | datetime,
    master_start: date | datetime,
    tz: ZoneInfo,
    local_tz: ZoneInfo | None = None,
) -> tuple[date | datetime, date | datetime]:
    """Neue Zeiten des Serien-Haupttermins, wenn ein Vorkommen („Ganze Serie“) verschoben wird.

    Der Dialog liefert Beginn und Ende des *Vorkommens*. Der Haupttermin behält sein Datum: er wird um dieselbe
    Wanduhr-Differenz verschoben (Sommerzeit-fest) und erhält dieselbe Dauer. ``tz`` ist die Zone des
    Haupttermins (Wanduhr und Ergebnis). Ganztägig, wenn ``new_start`` ein ``date`` ist: dann gilt die Differenz in
    ganzen Tagen, gemessen am Tag des Vorkommens in ``local_tz`` (Zone des Nutzers, Vorgabe ``tz``).
    """
    if not isinstance(new_start, datetime):
        if isinstance(instance_start, datetime):
            instance_day = instance_start.astimezone(local_tz or tz).date()
        else:
            instance_day = instance_start
        start_day = _wall(master_start, tz).date() + (new_start - instance_day)
        return start_day, start_day + (new_end - new_start)
    start = _wall(master_start, tz) + (_wall(new_start, tz) - _wall(instance_start, tz))
    end = start + (_wall(new_end, tz) - _wall(new_start, tz))
    return start.replace(tzinfo=tz), end.replace(tzinfo=tz)


_DATE_LINES = ("EXDATE", "RDATE")
_COMPLEX_BY = ("BYSETPOS", "BYYEARDAY", "BYWEEKNO", "BYMONTH")  # hängen am Datum, lassen sich nicht sicher umsetzen
_STAMP = "%Y%m%dT%H%M%S"


def _shift_line(line: str, old: date | datetime, new: date | datetime, tz: ZoneInfo) -> str:
    head, sep, values = line.partition(":")
    name, *params = [p.strip() for p in head.split(";")]
    if name.upper() not in _DATE_LINES or not sep:
        return line
    pmap = {k.upper(): v for k, _, v in (p.partition("=") for p in params)}
    if pmap.get("VALUE", "DATE-TIME").upper() not in ("DATE", "DATE-TIME"):
        raise ValueError(f"{name}: Wertart {pmap['VALUE']} wird nicht unterstützt")
    is_date = pmap.get("VALUE", "").upper() == "DATE"
    to_all_day = not isinstance(new, datetime)
    from_all_day = not isinstance(old, datetime)
    delta = _wall(new, tz) - _wall(old, tz)
    day_delta = _wall(new, tz).date() - _wall(old, tz).date()
    try:
        line_zone = ZoneInfo(pmap["TZID"]) if "TZID" in pmap else None
    except (KeyError, OSError) as err:  # ZoneInfoNotFoundError ist ein KeyError
        raise ValueError(f"{name}: unbekannte Zone {pmap['TZID']!r}") from err
    # Datumswerte (VALUE=DATE) hängen nur am Tag: sie ziehen mit, wenn der Tag wechselt, nicht bei Uhrzeit-Änderungen.
    # Nur wenn die Serie von ganztägig auf Uhrzeit umgestellt wird, werden sie zu Zeiten.
    date_to_time = is_date and from_all_day and not to_all_day
    out = []
    for raw in (v.strip() for v in values.split(",") if v.strip()):
        if is_date:
            day = datetime.strptime(raw, "%Y%m%d").date()
            if date_to_time:
                out.append((datetime.combine(day, time.min) + delta).strftime(_STAMP))
            else:
                out.append((day + day_delta).strftime("%Y%m%d"))
            continue
        utc = raw.endswith("Z")
        naive = datetime.strptime(raw.rstrip("Z"), _STAMP)
        if utc:
            wall = naive.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
        elif line_zone is not None:
            wall = naive.replace(tzinfo=line_zone).astimezone(tz).replace(tzinfo=None)
        else:  # ohne Zone: Wanduhr des Haupttermins
            wall = naive
        shifted = wall + delta
        if to_all_day:
            out.append(shifted.strftime("%Y%m%d"))
        elif utc:
            out.append(shifted.replace(tzinfo=tz).astimezone(timezone.utc).strftime(_STAMP + "Z"))
        elif line_zone is not None:
            out.append(shifted.replace(tzinfo=tz).astimezone(line_zone).strftime(_STAMP))
        else:
            out.append(shifted.strftime(_STAMP))
    kept = [p for p in params if p.split("=")[0].strip().upper() not in ("TZID", "VALUE")]
    if to_all_day:
        kept.append("VALUE=DATE")
    elif date_to_time:
        kept.append(f"TZID={tz.key}")
    elif is_date:
        kept.append("VALUE=DATE")
    elif line_zone is not None:
        kept.append(f"TZID={line_zone.key}")
    return ";".join([name, *kept]) + ":" + ",".join(out)


def shift_date_lines(lines: list[str], old: date | datetime, new: date | datetime, tz: ZoneInfo) -> list[str]:
    """``EXDATE``/``RDATE`` einer Serie mit dem Haupttermin verschieben (``old`` -> ``new``, Wanduhr in ``tz``).

    Ohne das passen ausgenommene Vorkommen nach einer Zeitänderung nicht mehr (gelöschte Termine kehren zurück).
    Zeiten mit ``Z`` oder ``TZID`` bleiben in ihrer Schreibweise; Datumswerte (``VALUE=DATE``) ziehen nur bei einem
    Tageswechsel mit und werden erst beim Wechsel von ganztägig auf Uhrzeit zu Zeiten. Wird die Serie ganztägig,
    werden alle Werte zu Datumsangaben. Andere Zeilen bleiben unverändert.
    Wirft ``ValueError`` bei Werten, die nicht sicher zu verschieben sind (z. B. ``VALUE=PERIOD``).
    """
    return [_shift_line(line, old, new, tz) for line in lines]


def _retarget_rrule(line: str, old: date | datetime, new: date | datetime, tz: ZoneInfo) -> str:
    """RRULE nach dem Verschieben des Haupttermins anpassen: BYDAY/BYMONTHDAY folgen dem neuen Tag, UNTIL der Zeit.

    Nur die einfachen Formen (ein BYDAY gleich dem alten Wochentag, BYMONTHDAY gleich dem alten Tag) werden
    umgeschrieben; alles andere, das am Datum hängt, wirft ``ValueError`` statt die Serie zu beschädigen.
    """
    name, sep, rule = line.partition(":")
    if name.strip().upper() != "RRULE" or not sep:
        return line
    old_wall, new_wall = _wall(old, tz), _wall(new, tz)
    day_changed = old_wall.date() != new_wall.date()
    toggled = isinstance(old, datetime) != isinstance(new, datetime)
    parts = []
    for chunk in rule.split(";"):
        key, eq, value = chunk.partition("=")
        ukey, uval = key.strip().upper(), value.strip().upper()
        if ukey in _COMPLEX_BY and day_changed:
            raise ValueError(f"{ukey} lässt sich beim Verschieben nicht umsetzen")
        if ukey == "BYDAY" and day_changed:
            if uval != _WEEKDAYS[old_wall.weekday()]:
                raise ValueError("BYDAY lässt sich beim Verschieben nicht umsetzen")
            chunk = f"{key}={_WEEKDAYS[new_wall.weekday()]}"
        elif ukey == "BYMONTHDAY" and day_changed:
            if uval != str(old_wall.day):
                raise ValueError("BYMONTHDAY lässt sich beim Verschieben nicht umsetzen")
            chunk = f"{key}={new_wall.day}"
        elif ukey == "UNTIL" and eq:
            if toggled or (len(uval) > 8 and day_changed):
                raise ValueError("UNTIL lässt sich beim Verschieben nicht umsetzen")
            if len(uval) <= 8:  # Datum: zieht mit dem Tageswechsel
                moved = datetime.strptime(uval, "%Y%m%d").date() + (new_wall.date() - old_wall.date())
                chunk = f"{key}={moved.strftime('%Y%m%d')}"
            else:  # Zeit: gleiche Wanduhr-Differenz wie der Haupttermin
                utc = uval.endswith("Z")
                moment = datetime.strptime(uval.rstrip("Z"), _STAMP)
                if utc:
                    moment = moment.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
                moment += new_wall - old_wall
                if utc:
                    chunk = f"{key}={moment.replace(tzinfo=tz).astimezone(timezone.utc).strftime(_STAMP + 'Z')}"
                else:
                    chunk = f"{key}={moment.strftime(_STAMP)}"
        parts.append(chunk)
    return f"{name}:{';'.join(parts)}"


def shift_recurrence(lines: list[str], old: date | datetime, new: date | datetime, tz: ZoneInfo) -> list[str]:
    """``recurrence`` einer Serie, deren Haupttermin von ``old`` nach ``new`` wandert (Wanduhr in ``tz``).

    Ändert sich nichts (gleicher Beginn, gleiche Art), bleibt alles unberührt (reine Änderung der Dauer).
    Sonst ziehen EXDATE/RDATE mit (``shift_date_lines``) und die RRULE folgt dem neuen Tag (``_retarget_rrule``).
    Wirft ``ValueError``, wenn das nicht sicher möglich ist; der Aufrufer schreibt dann nichts.
    """
    if _wall(old, tz) == _wall(new, tz) and isinstance(old, datetime) == isinstance(new, datetime):
        return list(lines)
    return [_shift_line(_retarget_rrule(line, old, new, tz), old, new, tz) for line in lines]
