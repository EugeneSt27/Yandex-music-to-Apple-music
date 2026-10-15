import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from music_transfer.models import Artist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.pipeline.recovery import run_recovery
from music_transfer.providers.apple.web import AppleProbe, AppleWebCredentials


def track(source_id: str, title: str) -> Track:
    return Track(
        ref=ResourceRef(provider="yandex", kind="track", id=source_id),
        title=title,
        artists=[Artist(name="Artist")],
        duration_ms=180_000,
    )


class RecoveryTests(unittest.TestCase):
    def test_fallback_is_read_only_and_reuses_its_search_cache(self):
        snapshot = Snapshot(
            source="yandex",
            liked_tracks=[track("1", "Found"), track("2", "Already added"), track("3", "Sent")],
        )
        credentials = AppleWebCredentials("Bearer example", "user example")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missed = root / "not-added.csv"
            with missed.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["yandex_id", "status"])
                writer.writeheader()
                writer.writerows(
                    [
                        {"yandex_id": "1", "status": "unresolved"},
                        {"yandex_id": "3", "status": "submitted"},
                    ]
                )
            cache_path = root / "search-cache.sqlite"
            cache = SearchCache(cache_path)
            cache.put("kg", "Artist Found", [])
            cache.close()
            song = {
                "id": "101", "title": "Found", "artist": "Artist",
                "album": "Single", "duration_ms": 180_000,
            }
            with (
                patch("music_transfer.pipeline.recovery.web.probe", return_value=AppleProbe("kg", True)),
                patch(
                    "music_transfer.pipeline.recovery.web.search_songs",
                    return_value=[song],
                ) as search,
                patch("music_transfer.pipeline.recovery.web.add_songs_to_library") as add,
            ):
                output = root / "recovery.csv"
                _, counts = run_recovery(snapshot, missed, credentials, cache_path, output)
                self.assertEqual(counts["found"], 1)
                with output.open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["yandex_id"], "1")
                self.assertEqual(rows[0]["apple_id"], "101")
                self.assertEqual(rows[0]["catalog_query"], "Artist Found")
                run_recovery(snapshot, missed, credentials, cache_path, output)
                search.assert_called_once()
                add.assert_not_called()

    def test_ambiguous_search_selects_only_ambiguous_rows(self):
        snapshot = Snapshot(
            source="yandex",
            liked_tracks=[track("1", "Unresolved"), track("2", "Ambiguous")],
        )
        credentials = AppleWebCredentials("Bearer example", "user example")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missed = root / "not-added.csv"
            with missed.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["yandex_id", "status"])
                writer.writeheader()
                writer.writerows(
                    [
                        {"yandex_id": "1", "status": "unresolved"},
                        {"yandex_id": "2", "status": "ambiguous"},
                    ]
                )
            song = {
                "id": "202", "title": "Ambiguous", "artist": "Artist",
                "album": "Single", "duration_ms": 180_000,
            }
            with (
                patch("music_transfer.pipeline.recovery.web.probe", return_value=AppleProbe("kg", True)),
                patch("music_transfer.pipeline.recovery.web.search_songs", return_value=[song]) as search,
                patch("music_transfer.pipeline.recovery.web.add_songs_to_library") as add,
            ):
                output = root / "ambiguous-candidates.csv"
                _, counts = run_recovery(
                    snapshot, missed, credentials, root / "cache.sqlite", output,
                    status="ambiguous",
                )
                self.assertEqual(counts["found"], 1)
                with output.open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["yandex_id"], "2")
                self.assertEqual(rows[0]["old_status"], "ambiguous")
                search.assert_called_once_with(credentials, "kg", "Artist Ambiguous")
                add.assert_not_called()


if __name__ == "__main__":
    unittest.main()
