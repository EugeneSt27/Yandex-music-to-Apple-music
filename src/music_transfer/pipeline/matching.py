"""Deterministic, read-only track matching with reviewable decisions."""

import re
import unicodedata
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher

from music_transfer.models import Track


def normalized(value: str | None) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return re.sub(r"[^\w]+", " ", value).strip()


TITLE_SUFFIX_RE = re.compile(
    r"\s*[([]\s*(?:"
    r"ost\b|из серии\b|из фильма\b|music from\b|from the\b|"
    r"explicit(?:\s+version)?|clean(?:\s+(?:version|edit))?"
    r")[^)\]]*[)\]]$",
    re.IGNORECASE,
)
CLEAN_MARKER = re.compile(
    r"[([]\s*(?:clean(?:\s+(?:version|edit))?|edited|censored)\s*[)\]]|\bclean\s+(?:version|edit)\b",
    re.IGNORECASE,
)
EXPLICIT_MARKER = re.compile(
    r"[([]\s*explicit(?:\s+version)?\s*[)\]]|\bexplicit\s+version\b",
    re.IGNORECASE,
)
ALBUM_EDITION_SUFFIX_RE = re.compile(
    r"\s*[([]\s*(?:"
    r"(?:super\s+)?deluxe(?:\s+(?:edition|version))?|"
    r"делюкс(?:\s+версия)?|"
    r"expanded(?:\s+(?:edition|version))?|"
    r"complete(?:\s+(?:edition|version))?|"
    r"special(?:\s+(?:edition|version))?|"
    r"anniversary(?:\s+(?:edition|version))?|"
    r"bonus\s+tracks?(?:\s+(?:edition|version))?|"
    r"explicit(?:\s+(?:edition|version))?|"
    r"clean(?:\s+(?:edition|version|edit))?|"
    r"standard(?:\s+(?:edition|version))?|"
    r"remaster(?:ed)?(?:\s+\d{4})?"
    r")\s*[)\]]$",
    re.IGNORECASE,
)


def title_key(value: str | None) -> str:
    title = value or ""
    while True:
        updated = TITLE_SUFFIX_RE.sub("", title)
        if updated == title:
            break
        title = updated
    return normalized(title).replace("ё", "е")


def latin_key(value: str | None) -> str:
    value = unicodedata.normalize("NFKD", value or "").casefold()
    value = "".join(character for character in value if not unicodedata.combining(character))
    return normalized(value).translate(CYRILLIC_TO_LATIN)


CYRILLIC_TO_LATIN = str.maketrans(
    {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ё": "yo",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "й": "y",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "kh",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "shch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "yu",
        "я": "ya",
    }
)

TITLE_REASONS = frozenset({
    "title matches", "title and source version match", "title and featured artist match",
    "title is close on same album", "ISRC matches",
})
ARTIST_REASONS = frozenset({
    "artist matches", "artist transliteration matches",
    "artist transliteration is close", "primary artist matches",
    "credited artists match", "ISRC matches",
})


def artist_key(value: str) -> str:
    key = re.sub(r"^(gruppa|the)\s+", "", latin_key(value))
    # Catalog credits often use an established English stage name instead of
    # transliterating the Cyrillic spelling used by Yandex.
    aliases = {
        "khaski": "husky",
        "splin": "splean",
        "delfin": "dolphin",
        "affinazh": "affinage",
        "maks korzh": "max korzh",
        "antokha ms": "antoha mc",
        "vremya i steklo": "vremya steklo",
        "aleksey shelygin": "alexey shelygin",
        "meyti": "maite",
    }
    for source, destination in aliases.items():
        if key == source or key.startswith(source + " "):
            return destination + key[len(source):]
    return key


def version_requires_confirmation(version: str | None) -> bool:
    return bool(
        version
        and re.search(
            r"\b(?:live|acoustic|remix|instrumental|demo|slowed|sped|karaoke|feat|cover)\b",
            normalized(version),
        )
    )


def version_confirmed(version: str, candidate_title: str, candidate_artist: str) -> bool:
    context = latin_key(f"{candidate_title} {candidate_artist}")
    expected = latin_key(version)
    if expected in context:
        return True
    for clause in version.split(";"):
        words = latin_key(clause).split()
        if not words:
            continue
        if words[0] == "feat":
            guest_words = set(words[1:]) - {"of"}
            if not guest_words or not guest_words.issubset(set(context.split())):
                return False
        elif "feat" in words or any(word in words for word in (
            "live", "acoustic", "remix", "instrumental", "demo", "slowed",
            "sped", "karaoke", "cover",
        )) and not set(words).issubset(set(context.split())):
            return False
    return True


def artist_score(source: str, destination: str) -> tuple[int, str] | None:
    if normalized(source) == normalized(destination):
        return 35, "artist matches"
    left, right = artist_key(source), artist_key(destination)
    if left == right:
        return 35, "artist transliteration matches"
    # Russian "дж" is commonly written as either "dzh" or "j" in artist names.
    phonetic_left, phonetic_right = left.replace("dzh", "j"), right.replace("dzh", "j")
    if (
        len(phonetic_left) >= 4
        and len(phonetic_right) >= 4
        and phonetic_left[0] == phonetic_right[0]
        and len(phonetic_left.split()) == len(phonetic_right.split())
        and abs(len(phonetic_left) - len(phonetic_right)) <= 2
        and SequenceMatcher(None, phonetic_left, phonetic_right).ratio() >= 0.85
    ):
        return 25, "artist transliteration is close"
    if (
        len(left) >= 4
        and len(right) >= 4
        and left[0] == right[0]
        and len(left.split()) == len(right.split())
        and abs(len(left) - len(right)) <= 2
        and SequenceMatcher(None, left, right).ratio() >= 0.85
    ):
        return 25, "artist transliteration is close"
    return None


@dataclass(frozen=True)
class MatchPreferences:
    prefer_explicit: bool = True
    prefer_deluxe: bool = True


DEFAULT_PREFERENCES = MatchPreferences()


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
    content_rating: str | None = None


@dataclass(frozen=True)
class MatchDecision:
    source: dict[str, object]
    status: str
    reason: str
    selected: MatchCandidate | None
    candidates: list[MatchCandidate]

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def same_recording(left: MatchCandidate, right: MatchCandidate) -> bool:
    """Treat equivalent catalog editions as one choice even when Apple IDs differ."""
    if left.isrc and right.isrc and left.isrc.casefold() == right.isrc.casefold():
        return True
    return (
        title_key(left.title) == title_key(right.title)
        and artist_key(left.artist) == artist_key(right.artist)
        and left.duration_ms is not None
        and right.duration_ms is not None
        and abs(left.duration_ms - right.duration_ms) <= 5_000
    )


def explicitness_rank(candidate: MatchCandidate) -> int:
    rating = (candidate.content_rating or "").casefold()
    if rating == "explicit":
        return 2
    if rating == "clean":
        return 0
    context = f"{candidate.title} {candidate.album or ''}"
    if CLEAN_MARKER.search(context):
        return 0
    if EXPLICIT_MARKER.search(context):
        return 2
    return 1


def is_deluxe_album(album: str | None) -> bool:
    return bool(album and re.search(r"\b(?:deluxe|делюкс)\b", normalized(album)))


def base_album_key(album: str | None) -> str:
    text = album or ""
    while True:
        updated = ALBUM_EDITION_SUFFIX_RE.sub("", text)
        if updated == text:
            break
        text = updated
    return normalized(text)


def _base_album_matches(track: Track, candidate: MatchCandidate) -> bool:
    return bool(
        track.album_title
        and candidate.album
        and base_album_key(track.album_title) == base_album_key(candidate.album)
    )


def _duration_delta(track: Track, candidate: MatchCandidate) -> int:
    if track.duration_ms is not None and candidate.duration_ms is not None:
        return abs(track.duration_ms - candidate.duration_ms)
    return 1_000_000


def _preference_key(
    track: Track, candidate: MatchCandidate, preferences: MatchPreferences
) -> tuple[int, int, int, int, int]:
    return (
        explicitness_rank(candidate) if preferences.prefer_explicit else 0,
        int(is_deluxe_album(candidate.album)) if preferences.prefer_deluxe else 0,
        int(_base_album_matches(track, candidate)),
        candidate.score,
        -_duration_delta(track, candidate),
    )


def _candidate_mismatches(track: Track, candidate: MatchCandidate) -> tuple[bool, bool]:
    duration_mismatch = bool(
        track.duration_ms is not None
        and candidate.duration_ms is not None
        and abs(track.duration_ms - candidate.duration_ms) > 15_000
        and not (
            track.isrc and candidate.isrc and track.isrc.casefold() == candidate.isrc.casefold()
        )
    )
    version_mismatch = bool(
        version_requires_confirmation(track.version)
        and not version_confirmed(track.version, candidate.title, candidate.artist)
    )
    return duration_mismatch, version_mismatch


def decide(
    track: Track,
    raw_candidates: list[dict[str, object]],
    preferences: MatchPreferences | None = None,
) -> MatchDecision:
    prefs = preferences or DEFAULT_PREFERENCES
    candidates = sorted(
        (_score(track, value) for value in raw_candidates),
        key=lambda item: (
            not bool(TITLE_REASONS.intersection(item.reasons)),
            not bool(ARTIST_REASONS.intersection(item.reasons)),
            -item.score,
        ),
    )
    source = {
        "id": track.ref.id,
        "title": track.title,
        "artists": [artist.name for artist in track.artists],
        "album": track.album_title,
        "duration_ms": track.duration_ms,
        "isrc": track.isrc,
        "version": track.version,
        "is_user_uploaded": track.is_user_uploaded,
    }
    if not candidates:
        status = "not_found" if not track.is_user_uploaded else "unsupported"
        reason = (
            "No catalog candidates returned"
            if status == "not_found"
            else "User upload has no catalog candidate"
        )
        return MatchDecision(source, status, reason, None, [])
    best = candidates[0]
    runner_up = next(
        (
            candidate
            for candidate in candidates[1:]
            if not same_recording(best, candidate)
        ),
        None,
    )
    has_identity_evidence = any(
        reason in best.reasons
        for reason in (
            "artist matches",
            "artist transliteration matches",
            "artist transliteration is close",
            "primary artist matches",
            "credited artists match",
            "album matches",
            "ISRC matches",
        )
    )
    has_title_evidence = bool(TITLE_REASONS.intersection(best.reasons))
    if best.score < 60 or not has_identity_evidence or not has_title_evidence:
        return MatchDecision(
            source, "unresolved", "No plausible catalog candidate", None, candidates
        )
    if best.score < 85 or (runner_up is not None and best.score - runner_up.score < 10):
        return MatchDecision(
            source, "ambiguous", "No unique high-confidence candidate", None, candidates
        )
    duration_mismatch, version_mismatch = _candidate_mismatches(track, best)
    if not duration_mismatch and not version_mismatch:
        equivalents = [
            candidate
            for candidate in candidates
            if candidate is best
            or (
                same_recording(best, candidate)
                and candidate.score >= 85
                and TITLE_REASONS.intersection(candidate.reasons)
                and ARTIST_REASONS.intersection(candidate.reasons)
                and not any(_candidate_mismatches(track, candidate))
            )
        ]
        selected = max(equivalents, key=lambda item: _preference_key(track, item, prefs))
        return MatchDecision(source, "found", "High-confidence metadata match", selected, candidates)
    reason = (
        "Duration differs by over 15 seconds"
        if duration_mismatch
        else "Source version is not confirmed"
        if version_mismatch
        else "No unique high-confidence candidate"
    )
    return MatchDecision(source, "ambiguous", reason, None, candidates)


def decide_alternative(
    track: Track,
    raw_candidates: list[dict[str, object]],
    preferred_id: str | None = None,
    preferences: MatchPreferences | None = None,
) -> MatchDecision:
    """Choose the same song and performer when a different edition is acceptable.

    Duration is deliberately not evidence here: live albums and radio edits can
    differ substantially. A conflicting remix or an unspecified guest choice
    remains for review.
    """
    prefs = preferences or DEFAULT_PREFERENCES
    original = decide(track, raw_candidates, preferences=prefs)
    title_reasons = {"title matches", "title and featured artist match",
                     "title and source version match", "ISRC matches"}
    source_context = normalized(f"{track.title} {track.version or ''}")
    source_words = set(source_context.split())
    protected_versions = {"remix", "acoustic", "instrumental", "demo", "slowed",
                          "sped", "karaoke"}
    options = []
    for candidate in original.candidates:
        reasons = set(candidate.reasons)
        if not reasons.intersection(title_reasons) or not reasons.intersection(ARTIST_REASONS):
            continue
        if len(track.artists) <= 1 and reasons.intersection(ARTIST_REASONS) == {
            "primary artist matches"
        }:
            continue
        destination_context = normalized(candidate.title)
        destination_words = set(destination_context.split())
        if any(word in source_words and word not in destination_words
               for word in protected_versions):
            continue
        if any(word in destination_words and word not in source_words
               for word in protected_versions):
            continue
        if len(track.artists) > 1 and not reasons.intersection({
            "featured artists match", "credited artists match",
            "source featured artist matches", "artist matches",
        }):
            continue
        options.append(candidate)
    if not options:
        return original

    if preferred_id is not None:
        chosen = next((item for item in options if item.id == preferred_id), None)
        if chosen is None:
            return MatchDecision(original.source, "ambiguous",
                                 "Preferred Apple ID failed identity checks", None,
                                 original.candidates)
        return MatchDecision(original.source, "found", "User chose this catalog version",
                             chosen, original.candidates)

    def featured_guest(candidate: MatchCandidate) -> str:
        match = re.search(r"\bfeat\.?\s+([^\])]+)", candidate.title, re.IGNORECASE)
        return latin_key(match.group(1)) if match else ""

    guests = {guest for item in options if (guest := featured_guest(item))}
    if len(guests) > 1 and len(track.artists) <= 1 and "feat" not in source_words:
        options = [item for item in options if not featured_guest(item)]
        if not options:
            return MatchDecision(original.source, "ambiguous",
                                 "Multiple guest versions need a choice", None,
                                 original.candidates)

    def rank(candidate: MatchCandidate) -> tuple[int, int, int, int, int, int, int]:
        reasons = set(candidate.reasons)
        guest_evidence = int(bool(reasons.intersection({
            "featured artists match", "source featured artist matches",
            "credited artists match",
        })))
        explicit_rank = explicitness_rank(candidate) if prefs.prefer_explicit else 0
        deluxe_rank = int(is_deluxe_album(candidate.album)) if prefs.prefer_deluxe else 0
        exact_album = int("album matches" in reasons)
        album_evidence = int(bool(exact_album or _base_album_matches(track, candidate)))
        delta = _duration_delta(track, candidate)
        return (
            guest_evidence,
            explicit_rank,
            deluxe_rank,
            album_evidence,
            exact_album,
            int("title matches" in reasons),
            -delta,
        )

    selected = max(options, key=rank)
    return MatchDecision(original.source, "found",
                         "Same song and performer; alternate version allowed",
                         selected, original.candidates)


def _score(track: Track, value: dict[str, object]) -> MatchCandidate:
    title = str(value.get("title") or "")
    artist = str(value.get("artist") or "")
    duration_ms = value.get("duration_ms")
    isrc = value.get("isrc")
    reasons: list[str] = []
    score = 0
    source_artists = track.ugc_artist_name or " ".join(artist.name for artist in track.artists)
    artist_match = artist_score(source_artists, artist)
    primary_artist = track.artists[0].name if track.artists else track.ugc_artist_name or ""
    primary_key = artist_key(primary_artist) if primary_artist else ""
    destination_key = artist_key(artist)
    primary_match = bool(
        primary_key
        and (destination_key == primary_key or destination_key.startswith(primary_key + " "))
    )
    if artist_match is None and primary_match:
        artist_match = (30, "primary artist matches")
    candidate_context = latin_key(f"{artist} {title}")
    credited_artists_match = len(track.artists) > 1 and all(
        artist_key(source_artist.name) in candidate_context for source_artist in track.artists
    )
    album = value.get("album")
    album_match = bool(
        track.album_title
        and isinstance(album, str)
        and normalized(track.album_title) == normalized(album)
    )
    difference = (
        abs(track.duration_ms - duration_ms)
        if track.duration_ms is not None and isinstance(duration_ms, int)
        else None
    )
    if track.isrc and isrc and track.isrc.casefold() == str(isrc).casefold():
        score += 100
        reasons.append("ISRC matches")
    if title_key(track.title) == title_key(title):
        score += 45
        reasons.append("title matches")
    elif track.version and normalized(
        f"{track.title} {track.version}"
    ) == normalized(title):
        score += 60
        reasons.append("title and source version match")
    elif (
        primary_match
        and difference is not None
        and difference <= 5_000
        and normalized(title).startswith(normalized(track.title) + " feat ")
    ):
        score += 45
        reasons.append("title and featured artist match")
    elif (
        artist_match
        and album_match
        and difference is not None
        and difference <= 5_000
        and abs(len(latin_key(track.title)) - len(latin_key(title))) <= 5
        and SequenceMatcher(None, latin_key(track.title), latin_key(title)).ratio() >= 0.92
    ):
        score += 35
        reasons.append("title is close on same album")
    if artist_match:
        artist_points, artist_reason = artist_match
        score += artist_points
        reasons.append(artist_reason)
    elif credited_artists_match:
        score += 35
        reasons.append("credited artists match")
    if primary_match and credited_artists_match:
        # A featured credit distinguishes otherwise identical titles, such as
        # two versions of a song with different guests. The primary artist was
        # already scored above; this rewards evidence for the remaining credits.
        score += 15
        reasons.append("featured artists match")
    if track.version:
        for clause in track.version.split(";"):
            words = latin_key(clause).split()
            if words and words[0] == "feat":
                guest_words = set(words[1:]) - {"of"}
                if guest_words and guest_words.issubset(set(candidate_context.split())):
                    score += 40
                    reasons.append("source featured artist matches")
    if album_match:
        score += 25
        reasons.append("album matches")
    if difference is not None:
        if difference <= 2_000:
            score += 50
            reasons.append("duration within 2 seconds")
        elif difference <= 5_000:
            score += 45
            reasons.append("duration within 5 seconds")
        elif difference <= 15_000:
            score += 3
            reasons.append("duration within 15 seconds")
    return MatchCandidate(
        id=str(value["id"]),
        title=title,
        artist=artist,
        album=value.get("album") if isinstance(value.get("album"), str) else None,
        duration_ms=duration_ms if isinstance(duration_ms, int) else None,
        isrc=isrc if isinstance(isrc, str) else None,
        url=value.get("url") if isinstance(value.get("url"), str) else None,
        score=score,
        reasons=reasons,
        content_rating=(
            value.get("content_rating") if isinstance(value.get("content_rating"), str) else None
        ),
    )
