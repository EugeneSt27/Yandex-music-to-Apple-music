from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResourceRef(Model):
    provider: str
    kind: Literal["track", "album", "artist", "playlist"]
    id: str


class Artist(Model):
    # Some track credits contain a name but no catalog artist ID.
    ref: ResourceRef | None = None
    name: str


class Track(Model):
    ref: ResourceRef
    title: str
    artists: list[Artist] = Field(default_factory=list)
    album_title: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    isrc: str | None = None
    version: str | None = None
    available: bool | None = None
    # Present on user-uploaded tracks when the source exposes it.  Do not infer
    # a catalog artist ID or turn an unknown value into ``False``.
    is_user_uploaded: bool | None = None
    ugc_artist_name: str | None = None


class Album(Model):
    ref: ResourceRef
    title: str
    artists: list[Artist] = Field(default_factory=list)
    release_date: str | None = None
    upc: str | None = None


class Playlist(Model):
    ref: ResourceRef
    name: str
    description: str | None = None
    ownership: Literal["owned", "saved", "unknown"] = "unknown"
    revision: int | None = None
    snapshot_version: int | None = None
    # Lists preserve order and repeated tracks. Do not convert to sets.
    tracks: list[Track] = Field(default_factory=list)


class Snapshot(Model):
    schema_version: Literal[1] = 1
    source: str
    # Deliberately store the stable provider account ID, not a login or e-mail.
    source_account_id: str | None = None
    captured_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    liked_tracks: list[Track] = Field(default_factory=list)
    playlists: list[Playlist] = Field(default_factory=list)
    liked_albums: list[Album] = Field(default_factory=list)
    favorite_artists: list[Artist] = Field(default_factory=list)
