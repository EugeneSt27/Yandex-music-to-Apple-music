"""Apple Music web-player authentication and read-only health checks.

The browser profile and credentials are intentionally local.  Credentials are
kept in the OS keyring and never formatted into exceptions or console output.
"""

import asyncio
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from music_transfer.errors import TransferError
from music_transfer.storage.credentials import load_token, save_token

AMP_API = "https://amp-api.music.apple.com"
WEB_API_HOSTS = frozenset({"amp-api.music.apple.com", "amp-api-edge.media.apple.com"})
KEYRING_NAME = "apple-web-credentials"


@dataclass(frozen=True, repr=False)
class AppleWebCredentials:
    authorization: str = field(repr=False)
    media_user_token: str = field(repr=False)

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": self.authorization,
            "Media-User-Token": self.media_user_token,
            "Origin": "https://music.apple.com",
        }

    def account_fingerprint(self) -> str:
        """Return a non-secret identifier for account-specific local journals."""
        return hashlib.sha256(self.media_user_token.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class AppleProbe:
    storefront: str


def credentials_from_headers(headers: Mapping[str, str]) -> AppleWebCredentials | None:
    """Return usable credentials from one web-player backend request."""
    normalized = {key.lower(): value for key, value in headers.items()}
    authorization = normalized.get("authorization")
    media_user_token = normalized.get("media-user-token")
    if not authorization or not media_user_token:
        return None
    return AppleWebCredentials(authorization, media_user_token)


def save_credentials(credentials: AppleWebCredentials) -> None:
    save_token(
        KEYRING_NAME,
        json.dumps(
            {
                "authorization": credentials.authorization,
                "media_user_token": credentials.media_user_token,
            }
        ),
    )


def load_credentials() -> AppleWebCredentials | None:
    encoded = load_token(KEYRING_NAME)
    if not encoded:
        return None
    try:
        value = json.loads(encoded)
        return AppleWebCredentials(**value)
    except (TypeError, ValueError):
        raise TransferError("Сохранённая Apple web-сессия повреждена; выполните auth-apple.") from None


async def _launch_browser_context(playwright: Any, profile_dir: Path) -> Any:
    """Launch Chrome, or fall back to Playwright's Chromium if Chrome is absent."""
    from playwright.async_api import Error as PlaywrightError

    try:
        return await playwright.chromium.launch_persistent_context(
            str(profile_dir), channel="chrome", headless=False
        )
    except PlaywrightError:
        try:
            return await playwright.chromium.launch_persistent_context(
                str(profile_dir), headless=False
            )
        except PlaywrightError:
            raise TransferError(
                "Не удалось открыть Google Chrome или Chromium от Playwright для Apple Music. "
                "Установите Google Chrome или выполните установку браузера Playwright."
            ) from None


async def authenticate(profile_dir: Path) -> None:
    """Open a dedicated browser profile and save a captured web API session."""
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError:
        raise TransferError("Не установлен Playwright; выполните синхронизацию окружения.") from None

    captured: AppleWebCredentials | None = None
    profile_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        context = await _launch_browser_context(playwright, profile_dir)
        try:
            page = context.pages[0] if context.pages else await context.new_page()

            async def remember_request(request: Any) -> None:
                nonlocal captured
                if urlparse(request.url).hostname in WEB_API_HOSTS:
                    # Playwright's `headers` property omits security-sensitive headers.
                    # `all_headers()` is required for Authorization and Media-User-Token.
                    try:
                        headers = await request.all_headers()
                    except PlaywrightError:
                        return
                    credentials = credentials_from_headers(headers)
                    if credentials:
                        captured = credentials

            # Sign-in may open a second page; listen on the whole browser context.
            context.on("request", remember_request)
            await page.goto("https://music.apple.com", wait_until="domcontentloaded")
            # The user completes sign-in in Chrome. A web-player API request is the signal.
            for _ in range(600):
                if captured:
                    break
                await asyncio.sleep(1)
        finally:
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
        return AppleProbe(storefront=storefront)
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise TransferError(
            "Не удалось проверить Apple Music. Выполните auth-apple заново и проверьте соединение."
        ) from None


def search_songs(
    credentials: AppleWebCredentials, storefront: str, term: str, limit: int = 10
) -> list[dict[str, object]]:
    """Read catalog candidates only; network failures are never empty results."""
    try:
        with httpx.Client(headers=credentials.headers(), timeout=20.0) as client:
            response = client.get(
                f"{AMP_API}/v1/catalog/{storefront}/search",
                params={"term": term, "types": "songs", "limit": limit},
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
            "album": value["attributes"].get("albumName"),
            "duration_ms": value["attributes"].get("durationInMillis"),
            "isrc": value["attributes"].get("isrc"),
            "content_rating": value["attributes"].get("contentRating"),
            "url": value["attributes"].get("url"),
        }
        for value in values
    ]


def lookup_songs(
    credentials: AppleWebCredentials, storefront: str, ids: list[str]
) -> list[dict[str, object]]:
    """Confirm iTunes candidate IDs in the subscriber's Apple Music storefront."""
    if not ids:
        return []
    found: list[dict[str, object]] = []
    try:
        with httpx.Client(headers=credentials.headers(), timeout=20.0) as client:
            for start in range(0, len(ids), 300):
                response = client.get(
                    f"{AMP_API}/v1/catalog/{storefront}/songs",
                    params={"ids": ",".join(ids[start : start + 300])},
                )
                response.raise_for_status()
                values = response.json()["data"]
                found.extend(
                    {
                        "id": value["id"],
                        "title": value["attributes"].get("name"),
                        "artist": value["attributes"].get("artistName"),
                        "album": value["attributes"].get("albumName"),
                        "duration_ms": value["attributes"].get("durationInMillis"),
                        "isrc": value["attributes"].get("isrc"),
                        "content_rating": value["attributes"].get("contentRating"),
                        "url": value["attributes"].get("url"),
                    }
                    for value in values
                )
    except httpx.HTTPStatusError as error:
        raise TransferError(
            f"Apple Music вернул HTTP {error.response.status_code} при проверке ID; "
            "поиск можно продолжить позже."
        ) from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise TransferError("Ошибка сети или ответа Apple Music при проверке ID.") from None
    return found


def add_songs_to_library(credentials: AppleWebCredentials, ids: list[str]) -> None:
    """Submit catalog song IDs to the user's library without retrying an uncertain POST."""
    if not ids:
        return
    try:
        with httpx.Client(headers=credentials.headers(), timeout=30.0) as client:
            response = client.post(f"{AMP_API}/v1/me/library", params={"ids[songs]": ",".join(ids)})
            response.raise_for_status()
            if response.status_code != 202:
                raise TransferError(
                    f"Apple Music вернул неожиданный HTTP {response.status_code} при добавлении."
                )
    except httpx.HTTPStatusError as error:
        raise TransferError(
            f"Apple Music вернул HTTP {error.response.status_code} при добавлении."
        ) from None
    except httpx.HTTPError:
        raise TransferError("Связь с Apple Music прервалась при добавлении; исход неизвестен.") from None


def create_library_playlist(
    credentials: AppleWebCredentials,
    name: str,
    ids: list[str],
    description: str | None = None,
) -> str:
    """Create a playlist with ordered catalog songs in one non-retried POST."""
    attributes = {"name": name}
    if description:
        attributes["description"] = description
    payload = {
        "attributes": attributes,
        "relationships": {"tracks": {"data": [
            {"id": song_id, "type": "songs"} for song_id in ids
        ]}},
    }
    try:
        with httpx.Client(headers=credentials.headers(), timeout=60.0) as client:
            response = client.post(f"{AMP_API}/v1/me/library/playlists", json=payload)
            response.raise_for_status()
            if response.status_code != 201:
                raise TransferError(
                    f"Apple Music вернул неожиданный HTTP {response.status_code} "
                    "при создании плейлиста; проверьте результат в Apple Music."
                )
            playlist_id = response.json()["data"][0]["id"]
            if not isinstance(playlist_id, str) or not playlist_id:
                raise ValueError("invalid playlist ID")
            return playlist_id
    except httpx.HTTPStatusError as error:
        raise TransferError(
            f"Apple Music вернул HTTP {error.response.status_code} при создании плейлиста."
        ) from None
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
        raise TransferError(
            "Ошибка связи или ответа Apple Music при создании плейлиста; исход неизвестен. "
            "Проверьте результат в Apple Music."
        ) from None


def library_catalog_ids(credentials: AppleWebCredentials) -> set[str]:
    """List the library for confirmation; an incomplete listing is an error."""
    ids: set[str] = set()
    next_path: str | None = "/v1/me/library/songs?limit=100"
    seen: set[str] = set()
    try:
        with httpx.Client(headers=credentials.headers(), timeout=30.0) as client:
            while next_path:
                if not next_path.startswith("/v1/me/library/songs?") or next_path in seen:
                    raise TransferError("Apple Music вернул некорректную страницу библиотеки.")
                seen.add(next_path)
                response = client.get(f"{AMP_API}{next_path}")
                response.raise_for_status()
                payload = response.json()
                songs = payload["data"]
                if not isinstance(songs, list):
                    raise TypeError("invalid library songs")
                for song in songs:
                    attributes = song.get("attributes", {})
                    catalog_id = attributes.get("playParams", {}).get("catalogId")
                    if catalog_id:
                        ids.add(str(catalog_id))
                next_path = payload.get("next")
    except TransferError:
        raise
    except httpx.HTTPStatusError as error:
        raise TransferError(
            f"Apple Music вернул HTTP {error.response.status_code} при проверке библиотеки."
        ) from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
        raise TransferError("Не удалось полностью прочитать библиотеку Apple Music.") from None
    return ids
