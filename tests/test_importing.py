import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from music_transfer.models import Artist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.importing import TransferJournal, run_transfer
from music_transfer.providers.apple.web import AppleProbe, AppleWebCredentials


def song(source_id: str, title: str) -> Track:
    return Track(
        ref=ResourceRef(provider="yandex", kind="track", id=source_id),
        title=title,
        artists=[Artist(name="Artist")],
        album_title="Album",
        duration_ms=180_000,
    )


class ImportingTests(unittest.TestCase):
    def test_transfer_confirms_addition_and_resume_does_not_write_again(self):
        source = Snapshot(source="yandex", liked_tracks=[song("1", "Found"), song("2", "Missing")])
        credentials = AppleWebCredentials("Bearer example", "user example")

        def search(client, country, term):
            if term.endswith("Found"):
                return [{"id": "101", "title": "Found", "artist": "Artist"}]
            return []

        verified = [
            {
                "id": "101",
                "title": "Found",
                "artist": "Artist",
                "album": "Album",
                "duration_ms": 180_000,
            }
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("music_transfer.pipeline.importing.web.probe", return_value=AppleProbe("kg")),
            patch("music_transfer.pipeline.importing.itunes.search_songs", side_effect=search) as itunes,
            patch("music_transfer.pipeline.importing.web.lookup_songs", return_value=verified),
            patch("music_transfer.pipeline.importing.web.add_songs_to_library") as add,
            patch("music_transfer.pipeline.importing.web.library_catalog_ids",
                  side_effect=[set(), {"101"}, {"101"}]),
            patch("music_transfer.pipeline.importing.ITUNES_INTERVAL_SECONDS", 0),
        ):
                output, counts, error = run_transfer(source, b"snapshot", credentials, Path(directory))
                self.assertIsNone(error)
                self.assertEqual(counts["added"], 1)
                self.assertEqual(counts["unresolved"], 1)
                with output.open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual([row["yandex_id"] for row in rows], ["2"])
                self.assertEqual(rows[0]["status"], "unresolved")
                run_transfer(source, b"snapshot", credentials, Path(directory))
                add.assert_called_once_with(credentials, ["101"])
                self.assertEqual(itunes.call_count, 2)

    def test_unconfirmed_submission_is_reported_and_not_reposted(self):
        source = Snapshot(source="yandex", liked_tracks=[song("1", "Found")])
        credentials = AppleWebCredentials("Bearer example", "user example")
        verified = [
            {
                "id": "101",
                "title": "Found",
                "artist": "Artist",
                "album": "Album",
                "duration_ms": 180_000,
            }
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("music_transfer.pipeline.importing.web.probe", return_value=AppleProbe("kg")),
            patch(
                "music_transfer.pipeline.importing.itunes.search_songs",
                return_value=[{"id": "101", "title": "Found", "artist": "Artist"}],
            ),
            patch("music_transfer.pipeline.importing.web.lookup_songs", return_value=verified),
            patch("music_transfer.pipeline.importing.web.add_songs_to_library") as add,
            patch("music_transfer.pipeline.importing.web.library_catalog_ids", return_value=set()),
        ):
                output, counts, _ = run_transfer(source, b"snapshot", credentials, Path(directory))
                self.assertEqual(counts["submitted"], 1)
                with output.open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(rows[0]["status"], "submitted")
                run_transfer(source, b"snapshot", credentials, Path(directory))
                add.assert_called_once_with(credentials, ["101"])

    def test_new_snapshot_skips_song_already_in_apple_library(self):
        source = Snapshot(source="yandex", liked_tracks=[song("1", "Found")])
        credentials = AppleWebCredentials("Bearer example", "user example")
        verified = [{
            "id": "101", "title": "Found", "artist": "Artist",
            "album": "Album", "duration_ms": 180_000,
        }]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("music_transfer.pipeline.importing.web.probe", return_value=AppleProbe("kg")),
            patch("music_transfer.pipeline.importing.itunes.search_songs",
                  return_value=[{"id": "101", "title": "Found", "artist": "Artist"}]),
            patch("music_transfer.pipeline.importing.web.lookup_songs", return_value=verified),
            patch("music_transfer.pipeline.importing.web.add_songs_to_library") as add,
            patch("music_transfer.pipeline.importing.web.library_catalog_ids",
                  return_value={"101"}),
        ):
            _, counts, _ = run_transfer(source, b"new snapshot", credentials, Path(directory))
            assert counts["added"] == 1
            add.assert_not_called()

    def test_new_snapshot_reuses_confirmed_old_decision_without_search(self):
        source = Snapshot(source="yandex", liked_tracks=[song("1", "Found")])
        credentials = AppleWebCredentials("Bearer example", "user example")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = TransferJournal(root / "transfer.sqlite", "older-run")
            old.set("1", "added", "101", "Confirmed in prior snapshot")
            old.close()
            with (
                patch("music_transfer.pipeline.importing.web.probe",
                      return_value=AppleProbe("kg")),
                patch("music_transfer.pipeline.importing.web.library_catalog_ids",
                      return_value={"101"}),
                patch("music_transfer.pipeline.importing.itunes.search_songs") as search,
                patch("music_transfer.pipeline.importing.web.add_songs_to_library") as add,
            ):
                _, counts, _ = run_transfer(source, b"new snapshot", credentials, root)
            assert counts["added"] == 1
            search.assert_not_called()
            add.assert_not_called()


if __name__ == "__main__":
    unittest.main()
