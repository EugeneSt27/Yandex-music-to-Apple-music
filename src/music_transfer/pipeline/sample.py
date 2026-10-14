"""Deterministic diagnostic sample across distinct parts of a Yandex snapshot."""

import hashlib
import re
from dataclasses import dataclass

from music_transfer.errors import TransferError
from music_transfer.models import Playlist, ResourceRef, Snapshot, Track

QUOTAS = {
    "liked_cyrillic": 15,
    "liked_latin": 15,
    "user_upload": 5,
    "playlist_only": 5,
}


@dataclass(frozen=True)
class SampleSelection:
    playlist: Playlist
    groups: dict[str, str]


def select_sample(snapshot: Snapshot) -> SampleSelection:
    """Choose 40 distinct tracks with fixed quotas and stable hash ordering.

    This is a diagnostic sample, not a proportional estimate of the library.
    """
    liked = {track.ref.id: track for track in snapshot.liked_tracks}
    playlist_only = {
        track.ref.id: track
        for playlist in snapshot.playlists
        for track in playlist.tracks
        if track.ref.id not in liked and track.is_user_uploaded is not True
    }
    groups: dict[str, list[Track]] = {name: [] for name in QUOTAS}
    groups["playlist_only"] = list(playlist_only.values())
    for track in liked.values():
        if track.is_user_uploaded is True:
            groups["user_upload"].append(track)
            continue
        text = " ".join([track.title, *(artist.name for artist in track.artists)])
        if re.search(r"[А-Яа-яЁё]", text):
            groups["liked_cyrillic"].append(track)
        elif re.search(r"[A-Za-z]", text):
            groups["liked_latin"].append(track)

    selected: list[Track] = []
    labels: dict[str, str] = {}
    for group, count in QUOTAS.items():
        eligible = sorted(
            groups[group],
            key=lambda track: hashlib.sha256(track.ref.id.encode("utf-8")).digest(),
        )
        if len(eligible) < count:
            raise TransferError(
                f"Недостаточно треков для группы {group}: нужно {count}, есть {len(eligible)}."
            )
        for track in eligible[:count]:
            selected.append(track)
            labels[track.ref.id] = group
    playlist = Playlist(
        ref=ResourceRef(provider="yandex", kind="playlist", id="diagnostic-sample-40"),
        name="Диагностическая выборка (40 треков)",
        ownership="owned",
        tracks=selected,
    )
    return SampleSelection(playlist=playlist, groups=labels)
