from dataclasses import dataclass
from typing import Protocol

from music_transfer.models import Album, Artist, ResourceRef, Snapshot, Track


@dataclass(frozen=True)
class Capabilities:
    """Runtime-supported operations; unknown or unverified operations stay false."""

    read_library: bool = False
    search_catalog: bool = False
    add_library_tracks: bool = False
    add_library_albums: bool = False
    create_playlists: bool = False
    favorite_tracks: bool = False
    favorite_artists: bool = False


class SourceProvider(Protocol):
    name: str
    capabilities: Capabilities

    async def export_snapshot(self) -> Snapshot: ...


class DestinationCatalog(Protocol):
    """Return candidates; the matching pipeline decides which to accept."""

    name: str

    async def search_tracks(self, track: Track) -> list[Track]: ...

    async def search_albums(self, album: Album) -> list[Album]: ...

    async def search_artists(self, artist: Artist) -> list[Artist]: ...


class DestinationWriter(Protocol):
    """Writes are gated by capabilities and an explicitly approved migration plan."""

    name: str
    capabilities: Capabilities

    async def add_library_tracks(self, refs: list[ResourceRef]) -> None: ...

    async def add_library_albums(self, refs: list[ResourceRef]) -> None: ...

    async def create_playlist(self, name: str, description: str | None) -> ResourceRef: ...

    async def append_playlist_tracks(
        self, playlist: ResourceRef, tracks: list[ResourceRef]
    ) -> None: ...

    async def favorite_tracks(self, refs: list[ResourceRef]) -> None: ...

    async def favorite_artists(self, refs: list[ResourceRef]) -> None: ...
