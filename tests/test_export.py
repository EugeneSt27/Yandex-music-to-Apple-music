import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot
from music_transfer.pipeline.export import load_snapshot, save_snapshot
from music_transfer.providers.apple.web import credentials_from_headers
from music_transfer.providers.yandex.adapter import export_client


def client_fixture():
    artist = NS(id=7, name="Исполнитель")
    track = NS(
        id=1,
        title="Песня",
        artists=[artist],
        albums=[],
        duration_ms=120000,
        version=None,
        available=False,
        isrc=None,
    )
    playlist = NS(
        owner=NS(uid=20),
        kind=5,
        title="Чужой плейлист",
        description=None,
        track_count=2,
        tracks=[NS(id=1), NS(id=1)],
    )
    client = Mock()
    client.me.account.uid = 10
    client.users_likes_tracks.return_value = NS(tracks=[NS(id=1)])
    client.users_playlists_list.return_value = []
    client.users_likes_playlists.return_value = [NS(playlist=playlist)]
    client.users_playlists.return_value = playlist
    client.users_likes_artists.return_value = [NS(artist=artist)]
    client.users_likes_albums.return_value = []
    client.tracks.return_value = [track]
    return client


class ExportTests(unittest.TestCase):
    def test_apple_web_credentials_require_both_secret_headers(self):
        credentials = credentials_from_headers(
            {"Authorization": "Bearer public", "Media-User-Token": "private"}
        )
        self.assertIsNotNone(credentials)
        self.assertEqual(credentials.headers()["Media-User-Token"], "private")
        self.assertNotIn("Bearer public", repr(credentials))
        self.assertNotIn("private", repr(credentials))
        self.assertIsNone(credentials_from_headers({"Authorization": "Bearer public"}))

    def test_artist_credit_without_catalog_id_is_preserved(self):
        client = client_fixture()
        client.tracks.return_value[0].artists = [NS(id=None, name="Имя из метаданных")]
        snapshot = export_client(client)
        credit = snapshot.liked_tracks[0].artists[0]
        self.assertIsNone(credit.ref)
        self.assertEqual(credit.name, "Имя из метаданных")
        restored = Snapshot.model_validate_json(snapshot.model_dump_json())
        self.assertEqual(restored.liked_tracks[0].artists, [credit])
        self.assertIsNotNone(snapshot.favorite_artists[0].ref)

    def test_saved_playlist_duplicates_and_unavailable_track_survive(self):
        client = client_fixture()
        snapshot = export_client(client)
        self.assertEqual(snapshot.playlists[0].ref.id, "20:5")
        self.assertEqual(snapshot.playlists[0].ownership, "saved")
        self.assertEqual([t.ref.id for t in snapshot.playlists[0].tracks], ["1", "1"])
        self.assertFalse(snapshot.playlists[0].tracks[0].available)
        self.assertIsNone(snapshot.playlists[0].revision)
        self.assertIsNone(snapshot.playlists[0].snapshot_version)
        self.assertEqual(snapshot.source_account_id, "10")
        self.assertEqual(snapshot.favorite_artists[0].name, "Исполнитель")
        client.tracks.assert_called_once_with(["1"])
        client.users_playlists.assert_called_once_with(5, user_id=20)

    def test_ugc_metadata_and_playlist_version_survive(self):
        client = client_fixture()
        track = client.tracks.return_value[0]
        track.ugc_artist_name = "Авторская подпись"
        playlist = client.users_playlists.return_value
        playlist.revision = 17
        playlist.snapshot = 23
        snapshot = export_client(client)
        exported = snapshot.liked_tracks[0]
        self.assertTrue(exported.is_user_uploaded)
        self.assertEqual(exported.ugc_artist_name, "Авторская подпись")
        self.assertEqual(snapshot.playlists[0].revision, 17)
        self.assertEqual(snapshot.playlists[0].snapshot_version, 23)
        self.assertEqual(Snapshot.model_validate_json(snapshot.model_dump_json()), snapshot)

    def test_export_reports_progress(self):
        progress = Mock()
        export_client(client_fixture(), progress)
        self.assertIn(
            ("Лайкнутые треки", 1, 1),
            [call.args for call in progress.call_args_list],
        )

    def test_missing_track_stops_export(self):
        client = client_fixture()
        client.tracks.return_value = []
        with self.assertRaises(TransferError):
            export_client(client)

    def test_incomplete_playlist_stops_export(self):
        client = client_fixture()
        client.users_playlists.return_value.track_count = 3
        with self.assertRaises(TransferError):
            export_client(client)

    def test_failed_category_is_not_empty_collection(self):
        client = client_fixture()
        client.users_likes_artists.return_value = None
        with self.assertRaises(TransferError):
            export_client(client)

    def test_snapshot_roundtrip_and_failed_replace_preserves_old_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            original = export_client(client_fixture())
            save_snapshot(original, path)
            self.assertEqual(load_snapshot(path), original)
            with (
                patch("music_transfer.pipeline.export.os.replace", side_effect=OSError),
                self.assertRaises(OSError),
            ):
                save_snapshot(Snapshot(source="yandex"), path)
            self.assertEqual(load_snapshot(path), original)
            self.assertEqual(list(Path(directory).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
