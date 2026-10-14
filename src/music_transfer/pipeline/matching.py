"""Deterministic, read-only track matching with reviewable decisions."""

import re
import unicodedata
from dataclasses import asdict, dataclass

from music_transfer.models import Track


def normalized(value: str | None) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return re.sub(r"[^\w]+", " ", value).strip()


@dataclass(frozen=True)
class MatchCandidate:
    id: str
    title: str
    artist: str
    album: str | None
    duration_ms: int | None
    isrc: str | None
    url: str | None
    score: int
    reasons: list[str]


@dataclass(frozen=True)
class MatchDecision:
    source: dict[str, object]
    status: str
    reason: str
    selected: MatchCandidate | None
    candidates: list[MatchCandidate]

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def decide(track: Track, raw_candidates: list[dict[str, object]]) -> MatchDecision:
    candidates = sorted((_score(track, value) for value in raw_candidates), key=lambda item: -item.score)
    source = {
        "id": track.ref.id,
        "title": track.title,
        "artists": [artist.name for artist in track.artists],
        "duration_ms": track.duration_ms,
        "isrc": track.isrc,
        "is_user_uploaded": track.is_user_uploaded,
    }
    if not candidates:
        status = "not_found" if not track.is_user_uploaded else "unsupported"
        reason = "No catalog candidates returned" if status == "not_found" else "User upload has no catalog candidate"
        return MatchDecision(source, status, reason, None, [])
    best = candidates[0]
    runner_up = candidates[1] if len(candidates) > 1 else None
    if best.score >= 85 and (runner_up is None or best.score - runner_up.score >= 10):
        return MatchDecision(source, "found", "High-confidence metadata match", best, candidates)
    return MatchDecision(source, "ambiguous", "No unique high-confidence candidate", None, candidates)


def _score(track: Track, value: dict[str, object]) -> MatchCandidate:
    title = str(value.get("title") or "")
    artist = str(value.get("artist") or "")
    duration_ms = value.get("duration_ms")
    isrc = value.get("isrc")
    reasons: list[str] = []
    score = 0
    if track.isrc and isrc and track.isrc.casefold() == str(isrc).casefold():
        score += 100
        reasons.append("ISRC matches")
    if normalized(track.title) == normalized(title):
        score += 45
        reasons.append("title matches")
    source_artists = track.ugc_artist_name or " ".join(artist.name for artist in track.artists)
    if normalized(source_artists) == normalized(artist):
        score += 35
        reasons.append("artist matches")
    if track.duration_ms is not None and isinstance(duration_ms, int):
        difference = abs(track.duration_ms - duration_ms)
        if difference <= 2_000:
            score += 15
            reasons.append("duration within 2 seconds")
        elif difference <= 5_000:
            score += 10
            reasons.append("duration within 5 seconds")
        elif difference <= 15_000:
            score += 3
            reasons.append("duration within 15 seconds")
    return MatchCandidate(
        id=str(value["id"]), title=title, artist=artist,
        album=value.get("album") if isinstance(value.get("album"), str) else None,
        duration_ms=duration_ms if isinstance(duration_ms, int) else None,
        isrc=isrc if isinstance(isrc, str) else None,
        url=value.get("url") if isinstance(value.get("url"), str) else None,
        score=score, reasons=reasons,
    )
