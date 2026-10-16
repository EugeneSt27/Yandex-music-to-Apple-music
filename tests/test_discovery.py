import json
import sqlite3
from types import SimpleNamespace

import httpx

from music_transfer.models import Artist, ResourceRef, Track
from music_transfer.pipeline.apply_recovery import _validated_candidates
from music_transfer.pipeline.discovery import queries, verified_candidates
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.providers.apple.itunes import search_songs


def test_discovery_queries_include_principal_artist_and_clean_title():
    track = SimpleNamespace(
        artists=[SimpleNamespace(name="Artist"), SimpleNamespace(name="Guest")],
        ugc_artist_name=None,
        title="Song (from a soundtrack)",
    )
    assert queries(track) == [
        "Artist Song (from a soundtrack)", "Artist Song", "Song"
    ]


def test_discovery_can_request_more_than_initial_ten_results():
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.params["country"] == "kg"
        assert request.url.params["limit"] == "50"
        return httpx.Response(200, json={"results": []})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert search_songs(client, "kg", "Artist Song", limit=50) == []


def test_only_catalog_checked_discovery_candidates_are_accepted(tmp_path):
    cache_path = tmp_path / "cache.sqlite"
    cache = SearchCache(cache_path)
    cache.put_apple_search("kg", "Artist Song", [])
    cache.close()
    candidate = {"id": "101", "title": "Song", "artist": "Artist", "duration_ms": 180_000}
    with sqlite3.connect(cache_path) as connection:
        connection.execute(
            "CREATE TABLE itunes_discovery (country TEXT, term TEXT, result_json TEXT, "
            "PRIMARY KEY (country, term))"
        )
        connection.execute(
            "INSERT INTO itunes_discovery VALUES (?, ?, ?)",
            ("kg", "Artist Song", json.dumps([candidate])),
        )
    track = Track(ref=ResourceRef(provider="yandex", kind="track", id="1"),
                  title="Song", artists=[Artist(name="Artist")], duration_ms=180_000)
    cache = SearchCache(cache_path)
    assert _validated_candidates(track, cache, "kg") == []
    cache.close()
    cache = SearchCache(cache_path)
    cache.put_apple_lookups("kg", ["101"], [candidate])
    assert _validated_candidates(track, cache, "kg") == [candidate]
    with cache.connection:
        assert verified_candidates(
            cache.connection,
            track,
            "kg",
        ) == [candidate]
    cache.close()
