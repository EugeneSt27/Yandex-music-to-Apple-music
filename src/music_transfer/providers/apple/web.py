"""Apple Music web-player authentication and read-only health checks.

The browser profile and credentials are intentionally local.  Credentials are
kept in the OS keyring and never formatted into exceptions or console output.
"""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from music_transfer.errors import TransferError
from music_transfer.storage.credentials import load_token, save_token

AMP_API = "https://amp-api.music.apple.com"
KEYRING_NAME = "apple-web-credentials"


@dataclass(frozen=True)
class AppleWebCredentials:
    authorization: str
    media_user_token: str

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": self.authorization,
            "Media-User-Token": self.media_user_token,
            "Origin": "https://music.apple.com",
        }


@dataclass(frozen=True)
class AppleProbe:
    storefront: str
    library_access: bool


def credentials_from_headers(headers: Mapping[str, str]) -> AppleWebCredentials | None:
    """Return usable credentials from one web-player backend request."""
    normalized = {key.lower(): value for key, value in headers.items()}
    authorization = normalized.get("authorization")
    media_user_token = normalized.get("media-user-token")
    if not authorization or not media_user_token:
        return None
    return AppleWebCredentials(authorization, media_user_token)


def save_credentials(credentials: AppleWebCredentials) -> None:
    save_token(KEYRING_NAME, json.dumps(credentials.__dict__))


def load_credentials() -> AppleWebCredentials | None:
    encoded = load_token(KEYRING_NAME)
    if not encoded:
        return None
    try:
        value = json.loads(encoded)
        return AppleWebCredentials(**value)
    except (TypeError, ValueError):
        raise TransferError("Сохранённая Apple web-сессия повреждена; выполните auth-apple.") from None


async def authenticate(profile_dir: Path) -> None:
    """Open a dedicated Chrome profile and save a captured web API session."""
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError:
        raise TransferError("Не установлен Playwright; выполните синхронизацию окружения.") from None

    captured: AppleWebCredentials | None = None
    profile_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        try:
            context = await playwright.chromium.launch_persistent_context(
                str(profile_dir), channel="chrome", headless=False
            )
        except PlaywrightError:
            raise TransferError(
                "Не удалось открыть Google Chrome для Apple Music. Проверьте установку Chrome."
            ) from None
        page = context.pages[0] if context.pages else await context.new_page()

        def remember_request(request: Any) -> None:
            nonlocal captured
            if request.url.startswith(AMP_API):
                credentials = credentials_from_headers(request.headers)
                if credentials:
                    captured = credentials

        page.on("request", remember_request)
        await page.goto("https://music.apple.com")
        # The user completes sign-in in Chrome.  No password, code, or terminal
        # input is requested; a successful web-player API request is the signal.
        for _ in range(600):
            if captured:
                break
            await asyncio.sleep(1)
        await context.close()
    if not captured:
        raise TransferError(
            "Apple web-сессия не получена. Убедитесь, что вход завершён и библиотека открывается, затем повторите auth-apple."
        )
    save_credentials(captured)


def probe(credentials: AppleWebCredentials) -> AppleProbe:
    """Verify region and library read access without modifying Apple Music."""
    try:
        with httpx.Client(headers=credentials.headers(), timeout=20.0) as client:
            storefront_response = client.get(f"{AMP_API}/v1/me/storefront")
            storefront_response.raise_for_status()
            storefront = storefront_response.json()["data"][0]["id"]
            library_response = client.get(f"{AMP_API}/v1/me/library/playlists", params={"limit": 1})
            library_response.raise_for_status()
            library_response.json()
        return AppleProbe(storefront=storefront, library_access=True)
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise TransferError(
            "Не удалось проверить Apple Music. Выполните auth-apple заново и проверьте соединение."
        ) from None


def search_songs(credentials: AppleWebCredentials, storefront: str, term: str) -> list[dict[str, object]]:
    """Read catalog candidates only; network failures are never empty results."""
    try:
        with httpx.Client(headers=credentials.headers(), timeout=20.0) as client:
            response = client.get(
                f"{AMP_API}/v1/catalog/{storefront}/search",
                params={"term": term, "types": "songs", "limit": 5},
            )
            response.raise_for_status()
            values = response.json().get("results", {}).get("songs", {}).get("data", [])
    except httpx.HTTPStatusError as error:
        raise TransferError(f"Apple Music вернул HTTP {error.response.status_code} при поиске.") from None
    except (httpx.HTTPError, TypeError, ValueError):
        raise TransferError("Ошибка сети или ответа Apple Music при поиске.") from None
    return [
        {
            "id": value["id"],
            "title": value["attributes"].get("name"),
            "artist": value["attributes"].get("artistName"),
            "duration_ms": value["attributes"].get("durationInMillis"),
            "url": value["attributes"].get("url"),
        }
        for value in values
    ]
