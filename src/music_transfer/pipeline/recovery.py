"""Read-only second search pass for tracks left unresolved or ambiguous."""

import csv
import os
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot, Track
from music_transfer.pipeline.importing import _retry_read
from music_transfer.pipeline.matching import MatchPreferences, decide
from music_transfer.pipeline.pilot import SearchCache, search_term
from music_transfer.providers.apple import web

RECOVERY_BATCH_SIZE = 10
APPLE_SEARCH_INTERVAL_SECONDS = 3.2


def catalog_term(track: Track) -> str:
    """Keep the principal artist and title without long guest-artist lists."""
    artist = track.artists[0].name if track.artists else track.ugc_artist_name or ""
    return f"{artist} {track.title}".strip()


def _save(rows: list[dict[str, object]], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".recovery-", suffix=".tmp", dir=output.parent)
    columns = [
        "yandex_id",
        "artist",
        "title",
        "old_status",
        "new_status",
        "reason",
        "catalog_query",
        "itunes_candidates",
        "catalog_candidates",
        "apple_candidates",
        "apple_id",
        "apple_artist",
        "apple_title",
        "apple_album",
        "apple_duration_ms",
        "score",
        "url",
    ]
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def run_recovery(
    snapshot: Snapshot,
    missed_path: Path,
    credentials: web.AppleWebCredentials,
    cache_path: Path,
    output: Path,
    limit: int | None = None,
    progress: Callable[[int, int, Counter[str]], None] | None = None,
    *,
    status: str = "unresolved",
    preferences: MatchPreferences | None = None,
) -> tuple[Path, Counter[str]]:
    """Search the Apple Music catalog for songs with the selected journal status.

    This function never changes the Apple library or the transfer journal. Results
    are checkpointed after every batch, so a stopped run can reuse the search cache.
    """
    storefront = _retry_read(lambda: web.probe(credentials)).storefront
    tracks = {track.ref.id: track for track in snapshot.liked_tracks}
    with missed_path.open(encoding="utf-8-sig", newline="") as stream:
        missed = list(csv.DictReader(stream))
    if status not in {"unresolved", "ambiguous"}:
        raise ValueError(f"Неподдерживаемый статус для поиска: {status}")
    selected = [row for row in missed if row["status"] == status]
    unknown = [row["yandex_id"] for row in selected if row["yandex_id"] not in tracks]
    if unknown:
        raise TransferError(f"CSV не соответствует снимку Яндекса: неизвестных ID {len(unknown)}.")
    if limit is not None:
        selected = selected[:limit]

    cache = SearchCache(cache_path)
    results: list[dict[str, object]] = []
    counts: Counter[str] = Counter()
    last_search: float | None = None
    try:
        for start in range(0, len(selected), RECOVERY_BATCH_SIZE):
            batch = selected[start : start + RECOVERY_BATCH_SIZE]
            for row in batch:
                track = tracks[row["yandex_id"]]
                term = catalog_term(track)
                direct = cache.get_apple_search(storefront, term)
                if direct is None:
                    if last_search is not None:
                        time.sleep(
                            max(
                                0.0,
                                APPLE_SEARCH_INTERVAL_SECONDS - (time.monotonic() - last_search),
                            )
                        )
                    last_search = time.monotonic()
                    direct = _retry_read(
                        lambda term=term: web.search_songs(credentials, storefront, term)
                    )
                    cache.put_apple_search(storefront, term, direct)
                itunes_candidates = cache.get(storefront, search_term(track)) or []
                songs_by_id: dict[str, dict[str, object]] = {}
                for item in itunes_candidates:
                    cached, song = cache.get_apple_lookup(storefront, str(item["id"]))
                    if cached and song is not None:
                        songs_by_id[str(song["id"])] = song
                songs_by_id.update({str(song["id"]): song for song in direct})
                songs = list(songs_by_id.values())
                decision = decide(track, songs, preferences=preferences)
                best = decision.selected or (
                    decision.candidates[0] if decision.candidates else None
                )
                status = decision.status if songs else "unresolved"
                counts[status] += 1
                results.append(
                    {
                        "yandex_id": track.ref.id,
                        "artist": track.ugc_artist_name
                        or ", ".join(artist.name for artist in track.artists),
                        "title": track.title,
                        "old_status": row["status"],
                        "new_status": status,
                        "reason": decision.reason if songs else "No candidate in Apple storefront",
                        "catalog_query": term,
                        "itunes_candidates": len(itunes_candidates),
                        "catalog_candidates": len(direct),
                        "apple_candidates": len(songs),
                        "apple_id": best.id if best else "",
                        "apple_artist": best.artist if best else "",
                        "apple_title": best.title if best else "",
                        "apple_album": best.album if best else "",
                        "apple_duration_ms": best.duration_ms if best else "",
                        "score": best.score if best else "",
                        "url": best.url if best else "",
                    }
                )
            _save(results, output)
            if progress:
                progress(len(results), len(selected), counts)
    finally:
        cache.close()
    return output, counts
