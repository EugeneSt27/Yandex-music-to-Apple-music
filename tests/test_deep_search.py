from unittest.mock import patch

from music_transfer.models import Artist, ResourceRef, Track
from music_transfer.pipeline.deep_search import deep_candidates, deep_queries, search_remaining
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.providers.apple.web import AppleWebCredentials


def test_deep_search_reuses_cached_catalog_results(tmp_path):
    track = Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="Drown", artists=[Artist(name="Bring Me The Horizon")],
    )
    song = {"id": "101", "title": "Drown", "artist": "Bring Me The Horizon"}
    credentials = AppleWebCredentials("Bearer example", "user example")
    cache_path = tmp_path / "cache.sqlite"
    assert deep_queries(track) == ["Bring Me The Horizon Drown", "Drown"]
    with (
        patch("music_transfer.pipeline.deep_search.APPLE_SEARCH_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.deep_search.web.search_songs", return_value=[song])
        as search,
    ):
        first = search_remaining([track], cache_path, credentials, "kg")
        second = search_remaining([track], cache_path, credentials, "kg")
    assert first["requests"] == 2
    assert second["requests"] == 0
    assert search.call_count == 2
    assert all(call.kwargs["limit"] == 25 for call in search.call_args_list)
    cache = SearchCache(cache_path)
    try:
        assert deep_candidates(cache.connection, track, "kg") == [song]
    finally:
        cache.close()


def test_deep_search_simplifies_long_featured_credit():
    track = Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="AmEN!", artists=[Artist(name="Bring Me The Horizon feat. Lil Uzi Vert")],
    )
    assert deep_queries(track) == [
        "Bring Me The Horizon feat. Lil Uzi Vert AmEN!",
        "Bring Me The Horizon AmEN!",
        "AmEN!",
    ]
