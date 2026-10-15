"""Prepare a one-row-per-song checklist for songs left for manual Apple search."""

import csv
import sqlite3
from collections import Counter
from pathlib import Path

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot
from music_transfer.pipeline.matching import decide
from music_transfer.pipeline.review import _candidates


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def build_manual_checklist(
    snapshot: Snapshot,
    missed_path: Path,
    ambiguous_path: Path,
    recovery_path: Path,
    output: Path,
    cache_path: Path | None = None,
    storefront: str = "kg",
) -> Counter[str]:
    """Export current ambiguous/unresolved songs without changing the transfer journal."""
    if output.exists():
        raise TransferError("Список уже существует; сохраните отметки в нём, не перезаписывая файл.")
    tracks = {track.ref.id: track for track in snapshot.liked_tracks}
    missed = _read(missed_path)
    selected = [row for row in missed if row["status"] in {"ambiguous", "unresolved"}]
    ids = [row["yandex_id"] for row in selected]
    if len(ids) != len(set(ids)) or any(source_id not in tracks for source_id in ids):
        raise TransferError("CSV пропусков содержит повторные или чужие ID Яндекса.")
    ambiguous = {row["yandex_id"]: row for row in _read(ambiguous_path)}
    recovery = {row["yandex_id"]: row for row in _read(recovery_path)}
    if cache_path is not None and not cache_path.exists():
        raise TransferError("Кэш поиска Apple не найден.")
    cache = (
        sqlite3.connect(f"file:{cache_path.as_posix()}?mode=ro", uri=True)
        if cache_path is not None else None
    )
    columns = [
        "yandex_id", "group", "artist", "title", "album", "version", "duration_ms",
        "user_upload", "apple_search", "candidate_artist", "candidate_title",
        "candidate_album", "candidate_url", "candidate_note", "manual_result", "notes",
    ]
    selected.sort(key=lambda row: (row["status"] != "ambiguous", row["artist"].casefold(),
                                   row["title"].casefold()))
    counts: Counter[str] = Counter()
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with output.open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            for row in selected:
                track = tracks[row["yandex_id"]]
                candidate = (ambiguous if row["status"] == "ambiguous" else recovery).get(
                    row["yandex_id"], {}
                )
                if cache is not None:
                    decision = decide(track, _candidates(cache, track, storefront))
                    best = decision.selected or (
                        decision.candidates[0] if decision.candidates else None
                    )
                    candidate = {
                        "apple_artist": best.artist if best else "",
                        "apple_title": best.title if best else "",
                        "apple_album": best.album if best else "",
                        "url": best.url if best else "",
                    }
                counts[row["status"]] += 1
                writer.writerow({
                    "yandex_id": row["yandex_id"],
                    "group": row["status"],
                    "artist": row["artist"],
                    "title": row["title"],
                    "album": row["album"],
                    "version": track.version or "",
                    "duration_ms": track.duration_ms or "",
                    "user_upload": track.is_user_uploaded is True,
                    "apple_search": f"{row['artist']} {row['title']}",
                    "candidate_artist": candidate.get("apple_artist", ""),
                    "candidate_title": candidate.get("apple_title", ""),
                    "candidate_album": candidate.get("apple_album", ""),
                    "candidate_url": candidate.get("url", ""),
                    "candidate_note": "Подсказка, совпадение не подтверждено"
                    if candidate.get("url") else "",
                    "manual_result": "",
                    "notes": "",
                })
    finally:
        if cache is not None:
            cache.close()
    return counts
