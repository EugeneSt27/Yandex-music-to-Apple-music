import csv
import tempfile
import unittest
from pathlib import Path

from music_transfer.models import Artist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.pipeline.review import build_review


class ReviewTests(unittest.TestCase):
    def test_excludes_safe_match_and_shows_alternatives_for_human_review(self):
        snapshot = Snapshot(
            source="yandex",
            liked_tracks=[
                Track(ref=ResourceRef(provider="yandex", kind="track", id="1"),
                      title="Safe", artists=[Artist(name="Artist")], duration_ms=180_000),
                Track(ref=ResourceRef(provider="yandex", kind="track", id="2"),
                      title="Live", artists=[Artist(name="Artist")], duration_ms=180_000,
                      version="Acoustic"),
            ],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / "ambiguous-candidates.csv"
            with report.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(
                    stream, fieldnames=["yandex_id", "old_status", "new_status", "catalog_query"]
                )
                writer.writeheader()
                writer.writerows([
                    {"yandex_id": "1", "old_status": "ambiguous", "new_status": "found",
                     "catalog_query": "Artist Safe"},
                    {"yandex_id": "2", "old_status": "ambiguous", "new_status": "ambiguous",
                     "catalog_query": "Artist Live"},
                ])
            cache = SearchCache(root / "search-cache.sqlite")
            cache.put_apple_search("kg", "Artist Safe", [
                {"id": "101", "title": "Safe", "artist": "Artist", "duration_ms": 180_000}
            ])
            cache.put_apple_search("kg", "Artist Live", [
                {"id": "201", "title": "Live", "artist": "Artist", "duration_ms": 180_000,
                 "url": "https://music.apple.com/example/201"},
                {"id": "202", "title": "Live", "artist": "Artist", "duration_ms": 181_000,
                 "url": "https://music.apple.com/example/202"},
            ])
            cache.close()
            output = root / "review.csv"
            counts = build_review(snapshot, report, root / "search-cache.sqlite", output)
            self.assertEqual(counts["automatic"], 1)
            self.assertEqual(counts["needs_review"], 1)
            with output.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual([row["apple_id"] for row in rows], ["201", "202"])
            self.assertEqual(rows[0]["source_version"], "Acoustic")
            self.assertEqual(rows[0]["apple_url"], "https://music.apple.com/example/201")
