import unittest
from collections import Counter

from music_transfer.models import Artist, Playlist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.sample import QUOTAS, select_sample


def track(song_id: str, title: str, *, user_upload: bool = False) -> Track:
    return Track(
        ref=ResourceRef(provider="yandex", kind="track", id=song_id),
        title=title,
        artists=[Artist(name="Artist")],
        is_user_uploaded=user_upload,
    )


class SampleTests(unittest.TestCase):
    def test_fixed_groups_are_distinct_and_selection_is_stable(self):
        liked = [track(f"c{i}", f"Песня {i}") for i in range(20)]
        liked += [track(f"l{i}", f"Song {i}") for i in range(20)]
        liked += [track(f"u{i}", f"Загрузка {i}", user_upload=True) for i in range(7)]
        playlist_tracks = [track(f"p{i}", f"Playlist {i}") for i in range(8)]
        playlist_tracks.append(liked[0])  # A liked song is not playlist-only.
        playlist = Playlist(
            ref=ResourceRef(provider="yandex", kind="playlist", id="p"),
            name="Test",
            tracks=playlist_tracks,
        )
        forward = select_sample(Snapshot(source="yandex", liked_tracks=liked, playlists=[playlist]))
        reverse = select_sample(
            Snapshot(
                source="yandex",
                liked_tracks=list(reversed(liked)),
                playlists=[playlist.model_copy(update={"tracks": list(reversed(playlist_tracks))})],
            )
        )
        ids = [item.ref.id for item in forward.playlist.tracks]
        self.assertEqual(len(ids), 40)
        self.assertEqual(len(set(ids)), 40)
        self.assertEqual(Counter(forward.groups.values()), QUOTAS)
        self.assertEqual(ids, [item.ref.id for item in reverse.playlist.tracks])


if __name__ == "__main__":
    unittest.main()
