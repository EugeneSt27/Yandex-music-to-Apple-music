import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from music_transfer.errors import TransferError
from music_transfer.models import Artist, Playlist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.pilot import render_report, run_pilot, select_playlist
from music_transfer.providers.apple.itunes import search_songs
from music_transfer.providers.apple.web import AppleProbe, AppleWebCredentials


def track(track_id: str, title: str) -> Track:
    return Track(
        ref=ResourceRef(provider="yandex", kind="track", id=track_id),
        title=title,
        artists=[Artist(name="Artist")],
        duration_ms=180_000,
    )


class PilotTests(unittest.TestCase):
    def test_itunes_rate_limit_is_an_error_not_an_empty_result(self):
        client = httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(429, request=request))
        )
        with client, self.assertRaisesRegex(TransferError, "HTTP 429"):
            search_songs(client, "KG", "Artist Song")

    def test_duplicate_positions_are_searched_once_and_second_run_uses_cache(self):
        first = track("1", "First")
        second = track("2", "Second")
        playlist = Playlist(
            ref=ResourceRef(provider="yandex", kind="playlist", id="p1"),
            name="Test",
            ownership="owned",
            tracks=[first, first, second],
        )
        snapshot = Snapshot(source="yandex", playlists=[playlist])
        credentials = AppleWebCredentials("Bearer test", "test")

        def itunes_result(client, country, term):
            if term.endswith("First"):
                return [{"id": "101", "title": "First", "artist": "Artist"}]
            return []

        verified = [
            {
                "id": "101",
                "title": "First",
                "artist": "Artist",
                "duration_ms": 180_000,
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "cache.sqlite"
            with (
                patch(
                    "music_transfer.pipeline.pilot.web.probe", return_value=AppleProbe("kg", True)
                ),
                patch(
                    "music_transfer.pipeline.pilot.itunes.search_songs", side_effect=itunes_result
                ) as search,
                patch(
                    "music_transfer.pipeline.pilot.web.lookup_songs", return_value=verified
                ) as lookup,
                patch("music_transfer.pipeline.pilot.web.search_songs") as apple_search,
                patch("music_transfer.pipeline.pilot.ITUNES_INTERVAL_SECONDS", 0),
            ):
                first_report = run_pilot(snapshot, playlist, credentials, cache_path, 3)
                second_report = run_pilot(snapshot, playlist, credentials, cache_path, 3)

        self.assertEqual(select_playlist(snapshot, None), playlist)
        self.assertEqual(first_report["positions_sampled"], 3)
        self.assertEqual(first_report["unique_tracks"], 2)
        self.assertEqual(first_report["itunes_calls"], 2)
        self.assertEqual(first_report["apple_lookup_calls"], 1)
        self.assertEqual(first_report["apple_search_calls"], 0)
        self.assertEqual(first_report["statuses"], {"found": 1, "unresolved": 1})
        self.assertEqual(second_report["itunes_calls"], 0)
        self.assertEqual(second_report["cache_hits"], 2)
        self.assertEqual(second_report["apple_lookup_calls"], 0)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(lookup.call_count, 1)
        apple_search.assert_not_called()
        markdown = render_report(first_report)
        self.assertIn("| 1 | Artist — First", markdown)
        self.assertIn("| 2 | Artist — First", markdown)
        self.assertIn("| 3 | Artist — Second", markdown)


if __name__ == "__main__":
    unittest.main()
