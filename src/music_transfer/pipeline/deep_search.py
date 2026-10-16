"""Additional Apple catalog queries for songs unresolved after broad iTunes search."""

import json
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from music_transfer.models import Track
from music_transfer.pipeline.importing import _retry_read
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.pipeline.recovery import APPLE_SEARCH_INTERVAL_SECONDS, catalog_term
from music_transfer.providers.apple import web


def deep_queries(track: Track) -> list[str]:
    """Search both with and without the possibly incorrect Yandex artist credit."""
    artist = track.artists[0].name if track.artists else track.ugc_artist_name or ""
    short_artist = re.split(
        r"\s+(?:feat\.?|ft\.?|featuring)\s+|\s+[&,]\s+",
        artist, maxsplit=1, flags=re.IGNORECASE,
    )[0].strip()
    return list(dict.fromkeys([
        catalog_term(track),
        f"{short_artist} {track.title}".strip(),
        track.title.strip(),
    ]))


def deep_candidates(
    connection: sqlite3.Connection, track: Track, storefront: str
) -> list[dict[str, object]]:
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'apple_search_deep'"
    ).fetchone()
    if table is None:
        return []
    by_id: dict[str, dict[str, object]] = {}
    for term in deep_queries(track):
        row = connection.execute(
            "SELECT result_json FROM apple_search_deep WHERE storefront = ? AND term = ?",
            (storefront, term),
        ).fetchone()
        if row is not None:
            for song in json.loads(row[0]):
                by_id[str(song["id"])] = song
    return list(by_id.values())


def search_remaining(
    tracks: list[Track], cache_path: Path, credentials: web.AppleWebCredentials,
    storefront: str, progress: Callable[[int, int, int], None] | None = None,
) -> Counter[str]:
    """Cache expanded catalog results; never modify the Apple library."""
    cache = SearchCache(cache_path)
    cache.connection.execute(
        "CREATE TABLE IF NOT EXISTS apple_search_deep ("
        "storefront TEXT NOT NULL, term TEXT NOT NULL, result_json TEXT NOT NULL, "
        "PRIMARY KEY (storefront, term))"
    )
    counts: Counter[str] = Counter()
    last_search: float | None = None
    try:
        for index, track in enumerate(tracks, start=1):
            for term in deep_queries(track):
                cached = cache.connection.execute(
                    "SELECT 1 FROM apple_search_deep WHERE storefront = ? AND term = ?",
                    (storefront, term),
                ).fetchone()
                if cached is not None:
                    continue
                if last_search is not None:
                    time.sleep(max(0, APPLE_SEARCH_INTERVAL_SECONDS - (time.monotonic() - last_search)))
                last_search = time.monotonic()
                found = _retry_read(
                    lambda term=term: web.search_songs(credentials, storefront, term, limit=25)
                )
                with cache.connection:
                    cache.connection.execute(
                        "INSERT INTO apple_search_deep VALUES (?, ?, ?)",
                        (storefront, term, json.dumps(found, ensure_ascii=False)),
                    )
                counts["requests"] += 1
            counts["tracks"] += 1
            if progress and (index % 10 == 0 or index == len(tracks)):
                progress(index, len(tracks), counts["requests"])
        return counts
    finally:
        cache.close()
