import asyncio
from typing import Any

from music_transfer.errors import TransferError
from music_transfer.models import Album, Artist, Playlist, ResourceRef, Snapshot, Track
from music_transfer.ports import Capabilities


def ref(kind: str, value: Any) -> ResourceRef:
    if value is None:
        raise TransferError(
            f"Яндекс вернул объект типа {kind} без идентификатора; экспорт остановлен."
        )
    return ResourceRef(provider="yandex", kind=kind, id=str(value))


def artist_model(value: Any) -> Artist:
    return Artist(
        ref=ref("artist", value.id) if value.id is not None else None,
        name=value.name or "Без имени",
    )


def track_model(value: Any) -> Track:
    albums = value.albums or []
    return Track(
        ref=ref("track", value.id),
        title=value.title or "Без названия",
        artists=[artist_model(a) for a in value.artists or []],
        album_title=albums[0].title if albums else None,
        duration_ms=value.duration_ms,
        isrc=getattr(value, "isrc", None),
        version=value.version,
        available=value.available,
    )


def require(value: Any, label: str) -> Any:
    if value is None:
        raise TransferError(f"Яндекс не вернул {label}; полный экспорт невозможен.")
    return value


class YandexSource:
    name = "yandex"
    # Account access is verified by probe, not assumed from the SDK's presence.
    capabilities = Capabilities()

    def __init__(self, token: str):
        self._token = token

    async def export_snapshot(self) -> Snapshot:
        return await asyncio.to_thread(self._export)

    def _export(self) -> Snapshot:
        try:
            from yandex_music import Client

            client = Client(self._token).init()
            snapshot = export_client(client)
            self.capabilities = Capabilities(read_library=True)
            return snapshot
        except TransferError:
            raise
        except Exception:  # noqa: BLE001 - Do not expose raw SDK/network responses.
            raise TransferError(
                "Не удалось выгрузить Яндекс: проверьте вход и подключение. "
                "Снимок не сохранён как полный."
            ) from None


def export_client(client: Any) -> Snapshot:
    uid = client.me.account.uid
    likes = require(client.users_likes_tracks(), "лайкнутые треки")
    cache: dict[str, Track] = {}

    def expand(shorts: list[Any]) -> list[Track]:
        ids = [str(t.id) for t in shorts]
        missing = list(dict.fromkeys(i for i in ids if i not in cache))
        for start in range(0, len(missing), 100):
            values = require(client.tracks(missing[start : start + 100]), "метаданные треков")
            for value in values:
                cache[str(value.id)] = track_model(value)
        if any(i not in cache for i in ids):
            raise TransferError("Часть треков не получена; полный снимок не сохранён.")
        return [cache[i] for i in ids]

    liked_tracks = expand(likes.tracks or [])
    owned = require(client.users_playlists_list(), "список плейлистов")
    saved = require(client.users_likes_playlists(), "сохранённые плейлисты")
    playlist_refs = [(p.owner.uid, p.kind) for p in owned]
    playlist_refs += [(like.playlist.owner.uid, like.playlist.kind) for like in saved]
    playlists = []
    for owner, kind in dict.fromkeys(playlist_refs):
        value = require(client.users_playlists(kind, user_id=owner), "содержимое плейлиста")
        shorts = require(value.tracks, "позиции плейлиста")
        if value.track_count is not None and len(shorts) != value.track_count:
            raise TransferError("Содержимое плейлиста неполное; экспорт остановлен.")
        playlists.append(
            Playlist(
                ref=ref("playlist", f"{owner}:{kind}"),
                name=value.title,
                description=value.description,
                ownership="owned" if str(owner) == str(uid) else "saved",
                tracks=expand(shorts),
            )
        )
    artist_likes = require(client.users_likes_artists(), "любимых артистов")
    album_likes = require(client.users_likes_albums(), "любимые альбомы")
    albums = []
    for like in album_likes:
        value = require(like.album, "метаданные альбома")
        albums.append(
            Album(
                ref=ref("album", value.id),
                title=value.title,
                artists=[artist_model(a) for a in value.artists or []],
                release_date=getattr(value, "release_date", None),
            )
        )
    return Snapshot(
        source="yandex",
        liked_tracks=liked_tracks,
        playlists=playlists,
        liked_albums=albums,
        favorite_artists=[
            artist_model(require(a.artist, "метаданные артиста")) for a in artist_likes
        ],
    )
