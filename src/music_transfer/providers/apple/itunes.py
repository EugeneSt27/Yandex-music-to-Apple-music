"""Unauthenticated iTunes Store search for Apple Music match candidates."""

import httpx

from music_transfer.errors import TransferError

ITUNES_SEARCH = "https://itunes.apple.com/search"


def _content_rating(value: dict[str, object]) -> str | None:
    explicitness = value.get("trackExplicitness")
    if explicitness == "explicit":
        return "explicit"
    if explicitness == "cleaned":
        return "clean"
    return None


def search_songs(
    client: httpx.Client, country: str, term: str, limit: int = 10
) -> list[dict[str, object]]:
    """Find candidate IDs. An HTTP error must never look like an empty search."""
    try:
        response = client.get(
            ITUNES_SEARCH,
            params={
                "country": country,
                "media": "music",
                "entity": "song",
                "term": term,
                "limit": limit,
            },
        )
        response.raise_for_status()
        values = response.json()["results"]
        if not isinstance(values, list):
            raise TypeError("invalid results")
        return [
            {
                "id": str(value["trackId"]),
                "title": value["trackName"],
                "artist": value["artistName"],
                "album": value.get("collectionName"),
                "duration_ms": value.get("trackTimeMillis"),
                "content_rating": _content_rating(value),
                "url": value.get("trackViewUrl"),
            }
            for value in values
            if value.get("kind") == "song" and value.get("trackId") is not None
        ]
    except httpx.HTTPStatusError as error:
        raise TransferError(
            f"iTunes Search вернул HTTP {error.response.status_code}; поиск можно продолжить позже."
        ) from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise TransferError(
            "Ошибка сети или ответа iTunes Search; поиск можно продолжить позже."
        ) from None
