"""Konstanten für Aura Kalender."""

from __future__ import annotations

DOMAIN = "aura_kalender"
WS_PREFIX = "aura_kalender/"

# Aura-Kalender ("Slots"): Schlüssel -> Anzeige. Farben und Symbole sind verbindlich (Oberfläche und Integration).
# ``person``: Entität, deren ``entity_picture`` die Oberfläche als Foto zeigt (Farbring); sonst Symbol (Tabler-Name).
SLOTS = {
    "r": {"name": "René", "color": "#7d9cc4", "icon": None, "person": "person.rene"},
    "c": {"name": "Conny", "color": "#c48b9f", "icon": None, "person": "person.conny"},
    "j": {"name": "Julien", "color": "#8fb39a", "icon": None, "person": "person.julien"},
    "f": {"name": "Familie", "color": "#c9a86a", "icon": "home-heart", "person": None},
    "m": {"name": "Müll", "color": "#8b93a1", "icon": "trash", "person": None},
    "h": {"name": "Feiertage und Ferien", "color": "#8a9bb0", "icon": "beach", "person": None},
}

# Personen-Kalender: Foto (entity_picture der Person) mit Farbring statt Symbol; zwei davon an einem Termin ergeben „Familie“ in der Oberfläche.
PERSON_SLOTS = tuple(key for key, slot in SLOTS.items() if slot["person"])

SYNC_INTERVAL_S = 300  # Abgleich mit Google alle 5 Minuten
RESYNC_ON_SUB_S = 60  # beim Abo erneut abgleichen, wenn der letzte Abgleich älter ist
PAST_MONTHS = 3  # geladenes Fenster: Monate zurück
FUTURE_MONTHS = 13  # geladenes Fenster: Monate voraus
MAX_PAST_YEARS = 2  # die Oberfläche darf höchstens so weit zurückblättern (ab heute)
MAX_FUTURE_YEARS = 5  # … und so weit voraus
