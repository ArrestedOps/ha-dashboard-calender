"""Application Credentials für Aura Kalender (Google OAuth2)."""

from __future__ import annotations

from homeassistant.components.application_credentials import AuthorizationServer
from homeassistant.core import HomeAssistant

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"


async def async_get_authorization_server(hass: HomeAssistant) -> AuthorizationServer:
    """Google-Endpunkte. ``access_type=offline``/``prompt=consent`` hängt der Config-Flow an die Anmelde-Adresse an."""
    return AuthorizationServer(authorize_url=AUTHORIZE_URL, token_url=TOKEN_URL)


async def async_get_description_placeholders(hass: HomeAssistant) -> dict[str, str]:
    """Links für den Dialog „Anwendungsanmeldedaten“."""
    return {
        "oauth_consent_url": "https://console.cloud.google.com/apis/credentials/consent",
        "oauth_creds_url": "https://console.cloud.google.com/apis/credentials",
        "more_info_url": "https://github.com/ArrestedOps/ha-dashboard-calender",
    }
