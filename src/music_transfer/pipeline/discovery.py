"""Search variants for catalog discovery beyond the initial transfer pass."""

import json
import re
import sqlite3

from music_transfer.models import Track


def queries(track: Track) -> list[str]:
    """Search full and simplified credits, then the title alone."""
    artist = track.artists[0].name if track.artists else track.ugc_artist_name or ""
    title = track.title.strip()
    short_title = re.sub(r"\s*[([][^)\]]+[)\]]\s*$", "", title).strip()
    variants = [
        f"{artist} {title}".strip(),
        f"{artist} {short_title}".strip() if short_title and short_title != title else "",
        short_title or title,
    ]
    return list(dict.fromkeys(value for value in variants if value))


def verified_candidates(
    connection: sqlite3.Connection, track: Track, storefront: str
) -> list[dict[str, object]]:
    """Return only discovered IDs that were checked in the Apple catalog."""
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'itunes_discovery'"
    ).fetchone()
    if table is None:
        return []
    by_id: dict[str, dict[str, object]] = {}
    for term in queries(track):
        result = connection.execute(
            "SELECT result_json FROM itunes_discovery WHERE country = ? AND term = ?",
            (storefront, term),
        ).fetchone()
        if result is None:
            continue
        for candidate in json.loads(result[0]):
            song_id = str(candidate["id"])
            checked = connection.execute(
                "SELECT result_json FROM apple_lookup WHERE storefront = ? AND song_id = ?",
                (storefront, song_id),
            ).fetchone()
            if checked is not None:
                song = json.loads(checked[0])
                if song is not None:
                    by_id[song_id] = song
    return list(by_id.values())


def has_discovery_search(
    connection: sqlite3.Connection, track: Track, storefront: str
) -> bool:
    """Whether the first broad query completed, including an empty result."""
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'itunes_discovery'"
    ).fetchone()
    if table is None or not queries(track):
        return False
    return connection.execute(
        "SELECT 1 FROM itunes_discovery WHERE country = ? AND term = ?",
        (storefront, queries(track)[0]),
    ).fetchone() is not None
