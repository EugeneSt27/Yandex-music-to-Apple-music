import json
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner

from music_transfer.cli import app
from music_transfer.config import Settings
from music_transfer.errors import TransferError
from music_transfer.models import Artist, Playlist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.export import save_snapshot
from music_transfer.pipeline.matching import MatchPreferences
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.pipeline.playlists import (
    format_playlist_summary,
    select_named_playlist,
    transfer_playlist,
)
from music_transfer.providers.apple import web


def playlist(name="В дорогу", playlist_id="1:2", tracks=None):
    return Playlist(
        ref=ResourceRef(provider="yandex", kind="playlist", id=playlist_id),
        name=name,
        tracks=tracks or [],
    )


def track(source_id):
    return Track(ref=ResourceRef(provider="yandex", kind="track", id=source_id), title=source_id)


def test_selection_is_exact_case_insensitive_and_rejects_ambiguity():
    first = playlist()
    source = Snapshot(source="yandex", playlists=[first, playlist("В дорогу ещё", "1:3")])
    assert select_named_playlist(source, "  В ДОРОГУ ") == first
    with pytest.raises(TransferError, match="не найден"):
        select_named_playlist(source, "дорогу")
    source.playlists.append(playlist("в дорогу", "2:2"))
    with pytest.raises(TransferError, match="--playlist-id: 1:2, 2:2"):
        select_named_playlist(source, "В дорогу")
    assert select_named_playlist(source, playlist_id="1:2") == first
    for name, source_id in [(None, None), ("В дорогу", "1:2"), (" ", None)]:
        with pytest.raises(TransferError):
            select_named_playlist(source, name, source_id)


def test_preview_execute_and_rerun_preserve_order_and_duplicates(tmp_path):
    selected = playlist(tracks=[track("2"), track("1"), track("2"), track("3")])
    source = Snapshot(source="yandex", playlists=[selected])
    credentials = web.AppleWebCredentials("test", "test")
    # Matching policy is covered separately; supply pilot decisions here.
    report = {
        "playlist": {"id": "1:2", "name": selected.name},
        "storefront": "kg", "positions_sampled": 4, "unique_tracks": 3,
        "elapsed_seconds": 0, "itunes_calls": 0, "cache_hits": 0,
        "apple_lookup_calls": 0, "apple_search_calls": 0,
        "playlist_positions": ["2", "1", "2", "3"],
        "decisions": [
            {"source": {"id": source_id, "title": source_id, "artists": []},
             "status": "found" if source_id != "3" else "ambiguous",
             "selected": {"id": "10" + source_id, "title": source_id, "artist": "A",
                          "album": "", "score": 100} if source_id != "3" else None,
             "candidates": []}
            for source_id in ("1", "2", "3")
        ],
    }
    with (
        patch("music_transfer.pipeline.playlists.run_pilot", return_value=report) as pilot,
        patch.object(web, "create_library_playlist", return_value="p.test") as create,
    ):
        output, apple_id = transfer_playlist(source, selected, credentials, tmp_path, thorough=False)
        create.assert_not_called()
        assert apple_id is None
        saved = json.loads(output.read_text(encoding="utf-8"))
        assert saved["matched_positions"] == 3
        assert saved["skipped_positions"] == 1
        assert output.with_suffix(".md").exists()
        _, apple_id = transfer_playlist(
            source, selected, credentials, tmp_path, execute=True, thorough=False
        )
        assert apple_id == "p.test"
        create.assert_called_once_with(credentials, selected.name, ["102", "101", "102"], None)
        source = source.model_copy(update={"captured_at": source.captured_at.replace(year=2025)})
        selected = selected.model_copy(update={"revision": 999, "snapshot_version": 999})
        assert transfer_playlist(
            source, selected, credentials, tmp_path, execute=True, thorough=False
        )[1] == "p.test"
        assert pilot.call_count == 2
        assert create.call_count == 1


def test_uncertain_post_is_not_retried(tmp_path):
    selected = playlist()
    source = Snapshot(source="yandex", playlists=[selected])
    credentials = web.AppleWebCredentials("test", "test")
    with (
        patch("music_transfer.pipeline.playlists.run_pilot", return_value={"decisions": []}),
        patch("music_transfer.pipeline.playlists.save_report_markdown"),
        patch.object(web, "create_library_playlist", side_effect=TransferError("timeout")) as create,
    ):
        with pytest.raises(TransferError, match="timeout"):
            transfer_playlist(source, selected, credentials, tmp_path, execute=True, thorough=False)
        with pytest.raises(TransferError, match="неизвестный исход"):
            transfer_playlist(source, selected, credentials, tmp_path, execute=True, thorough=False)
        assert create.call_count == 1
        # A different Apple account has its own transfer state.
        with pytest.raises(TransferError, match="timeout"):
            transfer_playlist(
                source, selected, web.AppleWebCredentials("test", "other"), tmp_path,
                execute=True, thorough=False,
            )
        assert create.call_count == 2


def test_no_matches_does_not_create_nonempty_playlist(tmp_path):
    selected = playlist(tracks=[track("1")])
    with (
        patch("music_transfer.pipeline.playlists.run_pilot", return_value={"decisions": []}),
        patch("music_transfer.pipeline.playlists.save_report_markdown"),
        patch.object(web, "create_library_playlist") as create,
        pytest.raises(TransferError, match="Нет надёжных совпадений"),
    ):
        transfer_playlist(
            Snapshot(source="yandex"), selected, web.AppleWebCredentials("t", "t"),
            tmp_path, execute=True, thorough=False,
        )
    create.assert_not_called()


@pytest.mark.parametrize("status", [201, 202, 500])
def test_create_request_preserves_positions_and_never_retries(status):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, json={"data": [{"id": "p.test"}]})

    original_client = httpx.Client
    with patch.object(web.httpx, "Client", side_effect=lambda **kwargs: original_client(
        transport=httpx.MockTransport(respond), **kwargs,
    )):
        if status == 201:
            assert web.create_library_playlist(
                web.AppleWebCredentials("test", "test"), "Name", ["2", "1", "2"], "Description",
            ) == "p.test"
        else:
            with pytest.raises(TransferError, match=f"HTTP {status}"):
                web.create_library_playlist(
                    web.AppleWebCredentials("test", "test"), "Name", ["2", "1", "2"],
                )
    assert len(requests) == 1
    assert requests[0].url.path == "/v1/me/library/playlists"
    assert [item["id"] for item in json.loads(requests[0].content)["relationships"]["tracks"]["data"]
            ] == ["2", "1", "2"]


def test_cli_lists_names_and_requires_selection_before_authentication(tmp_path):
    path = tmp_path / "source.json"
    save_snapshot(Snapshot(source="yandex", playlists=[playlist()]), path)
    runner = CliRunner()
    result = runner.invoke(app, ["list-playlists", "--snapshot", str(path)])
    assert result.exit_code == 0
    assert "В дорогу" in result.output
    assert "1:2" in result.output
    with patch("music_transfer.cli.load_credentials") as credentials:
        result = runner.invoke(app, ["transfer-playlist", "--snapshot", str(path)])
        assert result.exit_code == 1
        assert "--name" in result.output
        credentials.assert_not_called()


def test_thorough_playlist_default_rescues_unresolved_and_upgrades_clean(tmp_path):
    t_missing = Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="Drown", artists=[Artist(name="Bring Me The Horizon")], duration_ms=253_000,
    )
    t_clean = Track(
        ref=ResourceRef(provider="yandex", kind="track", id="2"),
        title="HUMBLE.", artists=[Artist(name="Kendrick Lamar")],
        album_title="DAMN.", duration_ms=177_000,
    )
    t_clean_only = Track(
        ref=ResourceRef(provider="yandex", kind="track", id="3"),
        title="Only Clean", artists=[Artist(name="Artist")],
        album_title="Album", duration_ms=180_000,
    )
    selected = playlist("My Mix", "1:2", [t_missing, t_clean, t_clean_only])
    source = Snapshot(source="yandex", playlists=[selected])
    credentials = web.AppleWebCredentials("test", "test")

    clean_humble = {
        "id": "201", "title": "HUMBLE.", "artist": "Kendrick Lamar",
        "album": "DAMN.", "duration_ms": 177_000, "content_rating": "clean",
    }
    explicit_humble = {
        "id": "202", "title": "HUMBLE.", "artist": "Kendrick Lamar",
        "album": "DAMN. (Deluxe Edition)", "duration_ms": 177_000, "content_rating": "explicit",
    }
    only_clean_song = {
        "id": "301", "title": "Only Clean", "artist": "Artist",
        "album": "Album", "duration_ms": 180_000, "content_rating": "clean",
    }
    deep_drown = {
        "id": "101", "title": "Drown", "artist": "Bring Me The Horizon",
        "album": "Drown - Single", "duration_ms": 221_907, "content_rating": "explicit",
    }

    def itunes_search(_client, _country, term, limit=10):
        if limit == 10:
            if "HUMBLE." in term:
                return [{"id": "201"}]
            if "Only Clean" in term:
                return [{"id": "301"}]
            return []
        if "HUMBLE." in term:
            return [{"id": "201"}, {"id": "202"}]
        return []

    lookup_map = {"201": clean_humble, "202": explicit_humble, "301": only_clean_song}

    def apple_lookup(_creds, _sf, ids):
        return [lookup_map[i] for i in ids if i in lookup_map]

    def apple_deep_search(_creds, _sf, term, limit=25):
        if "Drown" in term:
            return [deep_drown]
        return []

    with (
        patch("music_transfer.pipeline.pilot.web.probe", return_value=web.AppleProbe("kg")),
        patch("music_transfer.pipeline.pilot.ITUNES_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.thorough.ITUNES_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.deep_search.APPLE_SEARCH_INTERVAL_SECONDS", 0),
        patch("music_transfer.pipeline.pilot.itunes.search_songs", side_effect=itunes_search),
        patch("music_transfer.pipeline.thorough.itunes.search_songs", side_effect=itunes_search),
        patch("music_transfer.pipeline.pilot.web.lookup_songs", side_effect=apple_lookup),
        patch("music_transfer.pipeline.thorough.web.lookup_songs", side_effect=apple_lookup),
        patch("music_transfer.pipeline.deep_search.web.search_songs", side_effect=apple_deep_search),
        patch.object(web, "create_library_playlist", return_value="p.mix") as create,
    ):
        output, apple_id = transfer_playlist(source, selected, credentials, tmp_path, execute=True)

    assert apple_id == "p.mix"
    create.assert_called_once_with(credentials, "My Mix", ["101", "202", "301"], None)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["thorough"] is True
    assert saved["matched_positions"] == 3
    assert saved["statuses"] == {"found": 3}


def test_thorough_playlist_refreshes_cached_candidates_missing_content_rating(tmp_path):
    t_song = Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="Track", artists=[Artist(name="Artist")], album_title="Album", duration_ms=180_000,
    )
    selected = playlist("Cached", "1:2", [t_song])
    source = Snapshot(source="yandex", playlists=[selected])
    credentials = web.AppleWebCredentials("test", "test")

    cache = SearchCache(tmp_path / "search-cache.sqlite")
    cache.put("kg", "Artist Track", [{"id": "101"}, {"id": "102"}])
    # Old cache entries lack the `content_rating` field.
    cache.put_apple_lookups(
        "kg",
        ["101", "102"],
        [
            {"id": "101", "title": "Track", "artist": "Artist", "album": "Album",
             "duration_ms": 180_000},
            {"id": "102", "title": "Track", "artist": "Artist", "album": "Album (Deluxe)",
             "duration_ms": 180_000},
        ],
    )
    cache.close()

    refreshed = [
        {"id": "101", "title": "Track", "artist": "Artist", "album": "Album",
         "duration_ms": 180_000, "content_rating": "clean"},
        {"id": "102", "title": "Track", "artist": "Artist", "album": "Album (Deluxe)",
         "duration_ms": 180_000, "content_rating": "explicit"},
    ]

    with (
        patch("music_transfer.pipeline.pilot.web.probe", return_value=web.AppleProbe("kg")),
        patch("music_transfer.pipeline.pilot.web.lookup_songs", return_value=refreshed) as lookup,
        patch.object(web, "create_library_playlist", return_value="p.cached") as create,
    ):
        _, apple_id = transfer_playlist(source, selected, credentials, tmp_path, execute=True)

    assert apple_id == "p.cached"
    lookup.assert_called_once_with(credentials, "kg", ["101", "102"])
    create.assert_called_once_with(credentials, "Cached", ["102"], None)


def test_settings_load_defaults_overrides_and_validation(tmp_path):
    defaults = Settings.load(tmp_path)
    assert defaults.playlist_thorough is True
    assert defaults.playlist_allow_alternates is True
    assert defaults.playlist_deep_search is True
    assert defaults.prefer_explicit is True
    assert defaults.prefer_deluxe is True

    (tmp_path / "settings.json").write_text(
        json.dumps({"prefer_deluxe": False, "playlist_deep_search": False}),
        encoding="utf-8",
    )
    loaded = Settings.load(tmp_path)
    assert loaded.prefer_deluxe is False
    assert loaded.playlist_deep_search is False
    assert loaded.prefer_explicit is True

    (tmp_path / "settings.json").write_text(json.dumps({"unknown": True}), encoding="utf-8")
    with pytest.raises(TransferError, match="Неизвестные параметры"):
        Settings.load(tmp_path)

    (tmp_path / "settings.json").write_text(json.dumps({"prefer_explicit": "yes"}), encoding="utf-8")
    with pytest.raises(TransferError, match="true или false"):
        Settings.load(tmp_path)


def test_cli_transfer_playlist_uses_settings_and_supports_no_thorough(tmp_path):
    snap_path = tmp_path / "source.json"
    save_snapshot(Snapshot(source="yandex", playlists=[playlist()]), snap_path)
    runner = CliRunner()
    fake_settings = Settings(data_dir=tmp_path, apple_profile_dir=tmp_path / "profile")

    with (
        patch("music_transfer.cli.Settings.load", return_value=fake_settings),
        patch("music_transfer.cli.load_credentials", return_value=web.AppleWebCredentials("t", "t")),
        patch("music_transfer.cli.transfer_playlist", return_value=(tmp_path / "p.json", None)) as tp,
    ):
        result = runner.invoke(
            app, ["transfer-playlist", "--name", "В дорогу", "--snapshot", str(snap_path)]
        )
        assert result.exit_code == 0
        _, kwargs = tp.call_args
        assert kwargs["thorough"] is True
        assert kwargs["allow_alternates"] is True
        assert kwargs["deep_search"] is True
        assert kwargs["preferences"] == MatchPreferences(prefer_explicit=True, prefer_deluxe=True)

        result = runner.invoke(
            app,
            ["transfer-playlist", "--name", "В дорогу", "--snapshot", str(snap_path),
             "--no-thorough", "--no-prefer-explicit"],
        )
        assert result.exit_code == 0
        _, kwargs = tp.call_args
        assert kwargs["thorough"] is False
        assert kwargs["allow_alternates"] is False
        assert kwargs["deep_search"] is False
        assert kwargs["preferences"] == MatchPreferences(prefer_explicit=False, prefer_deluxe=True)


def test_format_playlist_summary_counts_matches_versions_and_network():
    report = {
        "positions_sampled": 164,
        "unique_tracks": 163,
        "matched_positions": 152,
        "skipped_positions": 12,
        "statuses": {"found": 151, "unresolved": 10, "ambiguous": 2},
        "cache_hits": 157,
        "itunes_calls": 6,
        "discovery_itunes_requests": 149,
        "apple_search_calls": 7,
        "decisions": [
            {"status": "found", "selected": {"content_rating": "explicit", "album": "DAMN. (Deluxe)"}},
            {"status": "found", "selected": {"content_rating": "clean", "album": "Standard"}},
            {"status": "found", "selected": {"album": "Sains et saufs (Deluxe)"}},
            {"status": "unresolved", "selected": None},
        ],
    }
    summary = format_playlist_summary(report)
    assert "Итог: найдено 152 из 164 позиций (93%), пропущено 12 (не найдено: 10, спорных: 2)." in summary
    assert "Уникальных треков: 163 (из кэша: 157; новых запросов: iTunes — 155, Apple — 7)." in summary
    assert "Версии среди найденных: Explicit [E] — 1, Clean — 1, Deluxe-альбомы — 2." in summary


def test_cli_transfer_playlist_prints_summary_and_throttles_stage1_progress(tmp_path):
    tracks = [track(str(i)) for i in range(1, 53)]
    tracks.append(track("1"))
    snap_path = tmp_path / "source.json"
    save_snapshot(Snapshot(source="yandex", playlists=[playlist(tracks=tracks)]), snap_path)
    report_path = tmp_path / "playlist-test.json"
    report_path.write_text(
        json.dumps(
            {
                "positions_sampled": 53,
                "unique_tracks": 52,
                "matched_positions": 50,
                "skipped_positions": 3,
                "statuses": {"found": 49, "unresolved": 2, "ambiguous": 1},
                "cache_hits": 40,
                "itunes_calls": 12,
                "discovery_itunes_requests": 4,
                "apple_search_calls": 1,
                "decisions": [
                    {
                        "status": "found",
                        "selected": {"content_rating": "explicit", "album": "Album (Deluxe)"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def fake_transfer(_source, _playlist, _creds, _dir, _execute, stage1_cb, **_kwargs):
        for i in range(1, 53):
            stage1_cb(i, 52)
        return report_path, None

    runner = CliRunner()
    fake_settings = Settings(data_dir=tmp_path, apple_profile_dir=tmp_path / "profile")
    with (
        patch("music_transfer.cli.Settings.load", return_value=fake_settings),
        patch("music_transfer.cli.load_credentials", return_value=web.AppleWebCredentials("t", "t")),
        patch("music_transfer.cli.transfer_playlist", side_effect=fake_transfer),
    ):
        result = runner.invoke(
            app, ["transfer-playlist", "--name", "В дорогу", "--snapshot", str(snap_path)]
        )
    assert result.exit_code == 0
    assert "Плейлист «В дорогу»: 53 позиций (уникальных треков: 52)." in result.output
    assert "Этап 1/3 · Базовый поиск в iTunes: 50/52 треков" in result.output
    assert "Этап 1/3 · Базовый поиск в iTunes: 52/52 треков" in result.output
    assert "Этап 1/3 · Базовый поиск в iTunes: 1/52 треков" not in result.output
    assert "Итог: найдено 50 из 53 позиций (94%)" in result.output
    assert "Explicit [E] — 1, Clean — 0, Deluxe-альбомы — 1." in result.output
