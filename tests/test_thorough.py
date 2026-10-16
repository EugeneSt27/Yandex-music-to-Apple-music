import csv
import json
from pathlib import Path
from unittest.mock import patch

from music_transfer.models import Artist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.pipeline.thorough import (
    discover_and_verify,
    prepare_reports,
    run_thorough_transfer,
)
from music_transfer.providers.apple.web import AppleProbe, AppleWebCredentials


def _snapshot() -> Snapshot:
    return Snapshot(source="yandex", liked_tracks=[Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="Song", artists=[Artist(name="Artist")], duration_ms=180_000,
    )])


def _missed(path: Path) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["yandex_id", "status"])
        writer.writeheader()
        writer.writerow({"yandex_id": "1", "status": "unresolved"})


def test_thorough_discovery_reuses_queries_and_catalog_checks(tmp_path):
    missed = tmp_path / "not-added-runid.csv"
    _missed(missed)
    candidate = {
        "id": "101", "title": "Song", "artist": "Artist",
        "duration_ms": 180_000,
    }
    credentials = AppleWebCredentials("Bearer example", "user example")
    with (
        patch("music_transfer.pipeline.thorough.web.probe", return_value=AppleProbe("kg")),
        patch("music_transfer.pipeline.thorough.ITUNES_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.thorough.itunes.search_songs", return_value=[candidate]) as search,
        patch("music_transfer.pipeline.thorough.web.lookup_songs", return_value=[candidate]) as lookup,
    ):
        _, first = discover_and_verify(
            _snapshot(), missed, tmp_path / "cache.sqlite", credentials
        )
        assert first["itunes_requests"] == 2
        assert first["catalog_ids_to_check"] == 1
        assert first["catalog_ids_available"] == 1
        _, second = discover_and_verify(
            _snapshot(), missed, tmp_path / "cache.sqlite", credentials
        )
        assert second["itunes_requests"] == 0
        assert second["catalog_ids_to_check"] == 0
        assert search.call_count == 2
        lookup.assert_called_once()


def test_thorough_reports_cover_current_status(tmp_path):
    missed = tmp_path / "not-added-runid.csv"
    _missed(missed)
    unresolved, ambiguous = prepare_reports(_snapshot(), missed, tmp_path)
    with unresolved.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert rows == [{
        "yandex_id": "1", "old_status": "unresolved", "new_status": "unresolved",
        "apple_id": "", "catalog_query": "Artist Song",
    }]
    with ambiguous.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.DictReader(stream)) == []


def test_resume_checks_ids_from_cached_second_query(tmp_path):
    missed = tmp_path / "not-added-runid.csv"
    _missed(missed)
    cache_path = tmp_path / "cache.sqlite"
    candidate = {"id": "101", "title": "Song", "artist": "Artist", "duration_ms": 180_000}
    other = {"id": "102", "title": "Song", "artist": "Artist", "duration_ms": 180_000}
    cache = SearchCache(cache_path)
    with cache.connection:
        cache.connection.execute(
            "CREATE TABLE itunes_discovery (country TEXT, term TEXT, result_json TEXT, "
            "PRIMARY KEY (country, term))"
        )
        cache.connection.executemany(
            "INSERT INTO itunes_discovery VALUES (?, ?, ?)",
            [("kg", "Artist Song", json.dumps([candidate])),
             ("kg", "Song", json.dumps([other]))],
        )
    cache.put_apple_lookups("kg", ["101"], [candidate])
    cache.close()
    credentials = AppleWebCredentials("Bearer example", "user example")
    with (
        patch("music_transfer.pipeline.thorough.web.probe", return_value=AppleProbe("kg")),
        patch("music_transfer.pipeline.thorough.itunes.search_songs") as search,
        patch("music_transfer.pipeline.thorough.web.lookup_songs", return_value=[other]) as lookup,
    ):
        _, counts = discover_and_verify(_snapshot(), missed, cache_path, credentials)
    assert counts["catalog_ids_to_check"] == 1
    lookup.assert_called_once_with(credentials, "kg", ["102"])
    search.assert_not_called()


def test_one_command_finds_and_imports_safe_discovery_match(tmp_path):
    candidate = {
        "id": "101", "title": "Song", "artist": "Artist",
        "duration_ms": 180_000,
    }

    def search(_client, _country, _term, limit=10):
        return [] if limit == 10 else [candidate]

    credentials = AppleWebCredentials("Bearer example", "user example")
    with (
        patch("music_transfer.pipeline.importing.web.probe", return_value=AppleProbe("kg")),
        patch("music_transfer.pipeline.thorough.ITUNES_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.importing.itunes.search_songs", side_effect=search),
        patch("music_transfer.pipeline.thorough.web.lookup_songs", return_value=[candidate]),
        patch("music_transfer.pipeline.importing.web.library_catalog_ids",
              side_effect=[set(), set(), {"101"}]),
        patch("music_transfer.pipeline.apply_recovery.web.add_songs_to_library") as add,
    ):
        missed, checklist, counts = run_thorough_transfer(
            _snapshot(), b"snapshot", credentials, tmp_path
        )
    assert counts["safe_matches_submitted"] == 1
    add.assert_called_once_with(credentials, ["101"])
    with missed.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.DictReader(stream)) == []
    assert checklist.exists()


def test_one_command_accepts_studio_alternative_when_enabled(tmp_path):
    snapshot = Snapshot(source="yandex", liked_tracks=[Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="The Lost Song", artists=[Artist(name="The Cat Empire")],
        album_title="The Cat Empire", duration_ms=195_840, version="Live",
    )])
    song = {
        "id": "101", "title": "The Lost Song", "artist": "The Cat Empire",
        "album": "The Cat Empire", "duration_ms": 195_800,
    }

    def search(_client, _country, _term, limit=10):
        return [] if limit == 10 else [song]

    credentials = AppleWebCredentials("Bearer example", "user example")
    with (
        patch("music_transfer.pipeline.importing.web.probe", return_value=AppleProbe("kg")),
        patch("music_transfer.pipeline.thorough.ITUNES_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.importing.itunes.search_songs", side_effect=search),
        patch("music_transfer.pipeline.thorough.web.lookup_songs", return_value=[song]),
        patch("music_transfer.pipeline.importing.web.library_catalog_ids",
              side_effect=[set(), set(), {"101"}]),
        patch("music_transfer.pipeline.apply_recovery.web.add_songs_to_library") as add,
    ):
        _, _, counts = run_thorough_transfer(
            snapshot, b"snapshot", credentials, tmp_path, allow_alternates=True
        )
    assert counts["safe_matches_submitted"] == 1
    add.assert_called_once_with(credentials, ["101"])


def test_one_command_imports_expanded_apple_catalog_result(tmp_path):
    snapshot = Snapshot(source="yandex", liked_tracks=[Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="Drown", artists=[Artist(name="Bring Me The Horizon")],
        duration_ms=253_000,
    )])
    song = {"id": "101", "title": "Drown", "artist": "Bring Me The Horizon",
            "album": "Drown - Single", "duration_ms": 221_907}
    credentials = AppleWebCredentials("Bearer example", "user example")
    with (
        patch("music_transfer.pipeline.importing.web.probe", return_value=AppleProbe("kg")),
        patch("music_transfer.pipeline.thorough.ITUNES_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.deep_search.APPLE_SEARCH_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.importing.itunes.search_songs", return_value=[]),
        patch("music_transfer.pipeline.deep_search.web.search_songs", return_value=[song]),
        patch("music_transfer.pipeline.importing.web.library_catalog_ids",
              side_effect=[set(), set(), {"101"}]),
        patch("music_transfer.pipeline.apply_recovery.web.add_songs_to_library") as add,
    ):
        _, _, counts = run_thorough_transfer(
            snapshot, b"snapshot", credentials, tmp_path,
            allow_alternates=True, deep_search=True,
        )
    assert counts["deep_requests"] == 2
    assert counts["safe_matches_submitted"] == 1
    add.assert_called_once_with(credentials, ["101"])
