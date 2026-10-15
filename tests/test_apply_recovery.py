import csv
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from music_transfer.errors import TransferError
from music_transfer.models import Artist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.apply_recovery import apply_recovery
from music_transfer.pipeline.importing import TransferJournal
from music_transfer.pipeline.pilot import SearchCache
from music_transfer.providers.apple.web import AppleProbe, AppleWebCredentials


def song(source_id: str, title: str) -> Track:
    return Track(
        ref=ResourceRef(provider="yandex", kind="track", id=source_id),
        title=title,
        artists=[Artist(name="Artist")],
        album_title="Album",
        duration_ms=180_000,
    )


class ApplyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot = Snapshot(
            source="yandex",
            liked_tracks=[song("1", "Found"), song("2", "Found"), song("3", "Other")],
        )
        self.snapshot_bytes = b"snapshot"
        self.credentials = AppleWebCredentials("Bearer example", "user example")
        fingerprint = hashlib.sha256(self.credentials.media_user_token.encode()).hexdigest()[:12]
        self.run_id = hashlib.sha256(
            self.snapshot_bytes + b"kg" + fingerprint.encode()
        ).hexdigest()[:12]
        self.recovery = self.root / f"recovery-candidates-{self.run_id}.csv"
        self.journal = TransferJournal(self.root / "transfer.sqlite", self.run_id)
        for source_id in ("1", "2", "3"):
            self.journal.set(source_id, "unresolved", None, "Previous search missed")
        self.journal.close()
        cache = SearchCache(self.root / "search-cache.sqlite")
        cache.put_apple_search(
            "kg",
            "Artist Found",
            [
                {
                    "id": "101", "title": "Found", "artist": "Artist",
                    "album": "Album", "duration_ms": 180_000,
                }
            ],
        )
        cache.put_apple_search(
            "kg",
            "Artist Other",
            [
                {
                    "id": "102", "title": "Other", "artist": "Wrong Artist",
                    "album": "Album", "duration_ms": 180_000,
                }
            ],
        )
        cache.close()
        self._write_recovery(("1", "2", "3"))

    def _write_recovery(self, ids):
        with self.recovery.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(
                stream, fieldnames=["yandex_id", "new_status", "apple_id", "catalog_query"]
            )
            writer.writeheader()
            for source_id in ids:
                title = "Other" if source_id == "3" else "Found"
                writer.writerow(
                    {
                        "yandex_id": source_id,
                        "new_status": "found",
                        "apple_id": "102" if source_id == "3" else "101",
                        "catalog_query": f"Artist {title}",
                    }
                )

    def test_preview_then_import_deduplicates_and_resumes(self):
        with (
            patch("music_transfer.pipeline.apply_recovery.web.probe", return_value=AppleProbe("kg", True)),
            patch(
                "music_transfer.pipeline.apply_recovery.web.library_catalog_ids",
                side_effect=[set(), set(), {"101"}, {"101"}],
            ),
            patch("music_transfer.pipeline.apply_recovery.web.add_songs_to_library") as add,
            patch("music_transfer.pipeline.apply_recovery.time.sleep"),
        ):
            preview, error = apply_recovery(
                self.snapshot,
                self.snapshot_bytes,
                self.recovery,
                self.credentials,
                self.root,
            )
            self.assertIsNone(error)
            self.assertEqual(preview["ready_to_submit"], 2)
            self.assertEqual(preview["unique_ids_to_submit"], 1)
            self.assertEqual(preview["needs_review"], 1)
            journal = TransferJournal(self.root / "transfer.sqlite", self.run_id)
            self.assertEqual(journal.get("1")[0], "unresolved")
            journal.close()
            add.assert_not_called()

            imported, error = apply_recovery(
                self.snapshot,
                self.snapshot_bytes,
                self.recovery,
                self.credentials,
                self.root,
                execute=True,
                limit=1,
            )
            self.assertIsNone(error)
            self.assertEqual(imported["actually_submitted_ids"], 1)
            self.assertEqual(imported["confirmed_total"], 2)
            add.assert_called_once_with(self.credentials, ["101"])
            journal = TransferJournal(self.root / "transfer.sqlite", self.run_id)
            self.assertEqual(journal.get("1")[0], "added")
            self.assertEqual(journal.get("2")[0], "added")
            self.assertEqual(journal.get("3")[0], "unresolved")
            journal.close()

            apply_recovery(
                self.snapshot,
                self.snapshot_bytes,
                self.recovery,
                self.credentials,
                self.root,
                execute=True,
            )
            add.assert_called_once()

    def test_incomplete_recovery_report_is_rejected(self):
        self._write_recovery(("1",))
        with patch(
            "music_transfer.pipeline.apply_recovery.web.probe", return_value=AppleProbe("kg", True)
        ), self.assertRaisesRegex(TransferError, "неполон"):
            apply_recovery(
                self.snapshot,
                self.snapshot_bytes,
                self.recovery,
                self.credentials,
                self.root,
            )
