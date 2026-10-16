"""Build an offline, human-readable review queue from cached Apple candidates."""

import csv
import json
import os
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot, Track
from music_transfer.pipeline.apply_recovery import _safe_match
from music_transfer.pipeline.deep_search import deep_candidates
from music_transfer.pipeline.discovery import verified_candidates
from music_transfer.pipeline.matching import decide
from music_transfer.pipeline.pilot import search_term
from music_transfer.pipeline.recovery import catalog_term


def _cached(connection: sqlite3.Connection, query: str, *parameters: str):
    row = connection.execute(query, parameters).fetchone()
    return json.loads(row[0]) if row else None


def _candidates(connection: sqlite3.Connection, track: Track, storefront: str):
    direct = _cached(
        connection, "SELECT result_json FROM apple_search WHERE storefront = ? AND term = ?",
        storefront, catalog_term(track),
    )
    by_id = {}
    itunes = _cached(
        connection, "SELECT result_json FROM itunes_search WHERE country = ? AND term = ?",
        storefront, search_term(track),
    ) or []
    for item in itunes:
        song = _cached(
            connection,
            "SELECT result_json FROM apple_lookup WHERE storefront = ? AND song_id = ?",
            storefront, str(item["id"]),
        )
        if song:
            by_id[str(song["id"])] = song
    by_id.update({str(song["id"]): song for song in direct or []})
    by_id.update({str(song["id"]): song for song in verified_candidates(
        connection, track, storefront
    )})
    by_id.update({str(song["id"]): song for song in deep_candidates(
        connection, track, storefront
    )})
    return list(by_id.values())


def build_review(
    snapshot: Snapshot, candidates_path: Path, cache_path: Path, output: Path,
    storefront: str = "kg",
) -> Counter[str]:
    """Write up to three options per unresolved decision; never access Apple or the journal."""
    tracks = {track.ref.id: track for track in snapshot.liked_tracks}
    with candidates_path.open(encoding="utf-8-sig", newline="") as stream:
        reports = list(csv.DictReader(stream))
    if not reports or not {"yandex_id", "old_status", "new_status", "catalog_query"}.issubset(reports[0]):
        raise TransferError("Отчёт спорных треков пуст или имеет неверные столбцы.")
    ids = [row["yandex_id"] for row in reports]
    if len(ids) != len(set(ids)) or any(source_id not in tracks for source_id in ids):
        raise TransferError("Отчёт спорных треков содержит повторные или чужие ID Яндекса.")
    if any(row["old_status"] != "ambiguous" for row in reports):
        raise TransferError("Нужен отчёт поиска только спорных треков.")
    if not cache_path.exists():
        raise TransferError("Кэш поиска Apple не найден.")
    connection = sqlite3.connect(f"file:{cache_path.as_posix()}?mode=ro", uri=True)
    columns = [
        "yandex_id", "review_reason", "source_artist", "source_title", "source_album",
        "source_version", "source_duration_ms", "source_user_upload", "option", "apple_id",
        "apple_artist", "apple_title", "apple_album", "apple_duration_ms", "duration_delta_ms",
        "score", "evidence", "apple_url",
    ]
    counts: Counter[str] = Counter()
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ambiguous-review-", suffix=".tmp", dir=output.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            for report in reports:
                track = tracks[report["yandex_id"]]
                if report["catalog_query"] != catalog_term(track):
                    raise TransferError("Запрос в отчёте не соответствует снимку Яндекса.")
                decision = decide(track, _candidates(connection, track, storefront))
                if decision.status == "found" and decision.selected and _safe_match(
                    track, decision.selected
                ):
                    counts["automatic"] += 1
                    continue
                reason = decision.reason if decision.status != "found" else "Check artist/recording"
                counts["needs_review"] += 1
                base = {
                    "yandex_id": track.ref.id,
                    "review_reason": reason,
                    "source_artist": track.ugc_artist_name
                    or ", ".join(artist.name for artist in track.artists),
                    "source_title": track.title,
                    "source_album": track.album_title or "",
                    "source_version": track.version or "",
                    "source_duration_ms": track.duration_ms or "",
                    "source_user_upload": track.is_user_uploaded is True,
                }
                for rank, candidate in enumerate(decision.candidates[:3], start=1):
                    delta = (
                        abs(track.duration_ms - candidate.duration_ms)
                        if track.duration_ms is not None and candidate.duration_ms is not None
                        else ""
                    )
                    writer.writerow(base | {
                        "option": rank,
                        "apple_id": candidate.id,
                        "apple_artist": candidate.artist,
                        "apple_title": candidate.title,
                        "apple_album": candidate.album or "",
                        "apple_duration_ms": candidate.duration_ms or "",
                        "duration_delta_ms": delta,
                        "score": candidate.score,
                        "evidence": "; ".join(candidate.reasons),
                        "apple_url": candidate.url or "",
                    })
                if not decision.candidates:
                    writer.writerow(base)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    finally:
        connection.close()
        if os.path.exists(temporary):
            os.unlink(temporary)
    return counts
