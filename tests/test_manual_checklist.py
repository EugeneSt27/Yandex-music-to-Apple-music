import csv
import tempfile
import unittest
from pathlib import Path

from music_transfer.errors import TransferError
from music_transfer.models import ResourceRef, Snapshot, Track
from music_transfer.pipeline.manual_checklist import build_manual_checklist
from music_transfer.pipeline.pilot import SearchCache


class ManualChecklistTests(unittest.TestCase):
    def test_only_current_manual_statuses_and_preserves_existing_checklist(self):
        snapshot = Snapshot(source="yandex", liked_tracks=[
            Track(ref=ResourceRef(provider="yandex", kind="track", id=str(index)),
                  title=f"Song {index}", is_user_uploaded=index == 2)
            for index in range(1, 5)
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missed = root / "not-added.csv"
            with missed.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(
                    stream, fieldnames=["yandex_id", "artist", "title", "album", "status"]
                )
                writer.writeheader()
                writer.writerows([
                    {"yandex_id": "1", "artist": "A", "title": "Song 1", "album": "",
                     "status": "ambiguous"},
                    {"yandex_id": "2", "artist": "B", "title": "Song 2", "album": "",
                     "status": "unresolved"},
                    {"yandex_id": "3", "artist": "C", "title": "Song 3", "album": "",
                     "status": "submitted"},
                    {"yandex_id": "4", "artist": "D", "title": "Song 4", "album": "",
                     "status": "added"},
                ])
            ambiguous = root / "ambiguous.csv"
            recovery = root / "recovery.csv"
            for path, source_id in ((ambiguous, "1"), (recovery, "2")):
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.DictWriter(
                        stream, fieldnames=["yandex_id", "apple_artist", "apple_title", "url"]
                    )
                    writer.writeheader()
                    writer.writerow({"yandex_id": source_id, "apple_artist": "Hint",
                                     "apple_title": "Maybe", "url": "https://example.com"})
            output = root / "checklist.csv"
            counts = build_manual_checklist(snapshot, missed, ambiguous, recovery, output)
            self.assertEqual(dict(counts), {"ambiguous": 1, "unresolved": 1})
            with output.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual([row["yandex_id"] for row in rows], ["1", "2"])
            self.assertEqual(rows[1]["user_upload"], "True")
            self.assertEqual(rows[0]["candidate_note"], "Подсказка, совпадение не подтверждено")
            with self.assertRaisesRegex(TransferError, "уже существует"):
                build_manual_checklist(snapshot, missed, ambiguous, recovery, output)

            cache_path = root / "search-cache.sqlite"
            cache = SearchCache(cache_path)
            cache.put_apple_search("kg", "Song 1", [
                {"id": "101", "artist": "A", "title": "Song 1", "album": "Current",
                 "duration_ms": 180_000, "url": "https://example.com/current"},
            ])
            cache.put_apple_search("kg", "Song 2", [])
            cache.close()
            refreshed = root / "refreshed.csv"
            build_manual_checklist(
                snapshot, missed, ambiguous, recovery, refreshed, cache_path=cache_path
            )
            with refreshed.open(encoding="utf-8-sig", newline="") as stream:
                current_rows = list(csv.DictReader(stream))
            self.assertEqual(current_rows[0]["candidate_url"], "https://example.com/current")
