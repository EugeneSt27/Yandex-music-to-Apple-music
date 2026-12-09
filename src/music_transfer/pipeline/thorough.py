"""A repeatable full pass for liked songs, including broad catalog discovery."""

import csv
import json
import os
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import httpx

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot, Track
from music_transfer.pipeline.apply_recovery import apply_recovery
from music_transfer.pipeline.deep_search import search_remaining
from music_transfer.pipeline.discovery import queries
from music_transfer.pipeline.importing import _retry_read, run_transfer
from music_transfer.pipeline.manual_checklist import build_manual_checklist
from music_transfer.pipeline.matching import MatchPreferences
from music_transfer.pipeline.pilot import (
    APPLE_LOOKUP_INTERVAL_SECONDS,
    ITUNES_INTERVAL_SECONDS,
    SearchCache,
)
from music_transfer.pipeline.recovery import catalog_term
from music_transfer.providers.apple import itunes, web


def _missed_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def discover_and_verify_tracks(
    tracks: list[Track],
    storefront: str,
    cache_path: Path,
    credentials: web.AppleWebCredentials,
    progress: Callable[[int, int, int], None] | None = None,
    verification_progress: Callable[[int, int, int], None] | None = None,
) -> Counter[str]:
    """Search iTunes with broad queries and confirm public IDs in this storefront."""
    cache = SearchCache(cache_path)
    cache.connection.execute(
        "CREATE TABLE IF NOT EXISTS itunes_discovery ("
        "country TEXT NOT NULL, term TEXT NOT NULL, result_json TEXT NOT NULL, "
        "PRIMARY KEY (country, term))"
    )
    counts: Counter[str] = Counter()
    all_ids: set[str] = set()
    last_search: float | None = None
    try:
        with httpx.Client(timeout=25.0) as client:
            for index, track in enumerate(tracks, start=1):
                for term in queries(track):
                    cached = cache.connection.execute(
                        "SELECT result_json FROM itunes_discovery WHERE country = ? AND term = ?",
                        (storefront, term),
                    ).fetchone()
                    if cached is None:
                        if last_search is not None:
                            time.sleep(
                                max(0, ITUNES_INTERVAL_SECONDS - (time.monotonic() - last_search))
                            )
                        last_search = time.monotonic()
                        found = _retry_read(
                            lambda term=term: itunes.search_songs(client, storefront, term, limit=50)
                        )
                        with cache.connection:
                            cache.connection.execute(
                                "INSERT OR REPLACE INTO itunes_discovery VALUES (?, ?, ?)",
                                (storefront, term, json.dumps(found, ensure_ascii=False)),
                            )
                        counts["itunes_requests"] += 1
                    else:
                        found = json.loads(cached[0])
                    for item in found:
                        song_id = str(item["id"])
                        all_ids.add(song_id)
                # An earlier interrupted run may have cached a second query whose
                # IDs still need catalog verification even if today's score skips it.
                for term in queries(track):
                    prior = cache.connection.execute(
                        "SELECT result_json FROM itunes_discovery WHERE country = ? AND term = ?",
                        (storefront, term),
                    ).fetchone()
                    if prior is not None:
                        all_ids.update(str(item["id"]) for item in json.loads(prior[0]))
                counts["tracks_searched"] += 1
                if progress and (index % 50 == 0 or index == len(tracks)):
                    progress(index, len(tracks), counts["itunes_requests"])

        pending = [
            song_id for song_id in sorted(all_ids)
            if not cache.get_apple_lookup(storefront, song_id)[0]
        ]
        counts["catalog_ids_to_check"] = len(pending)
        for start in range(0, len(pending), 300):
            if start:
                time.sleep(APPLE_LOOKUP_INTERVAL_SECONDS)
            batch = pending[start:start + 300]
            songs = _retry_read(lambda batch=batch: web.lookup_songs(credentials, storefront, batch))
            cache.put_apple_lookups(storefront, batch, songs)
            counts["catalog_ids_available"] += len(songs)
            if verification_progress:
                verification_progress(
                    start + len(batch), len(pending), counts["catalog_ids_available"]
                )
        return counts
    finally:
        cache.close()


def discover_and_verify(
    snapshot: Snapshot,
    missed_path: Path,
    cache_path: Path,
    credentials: web.AppleWebCredentials,
    progress: Callable[[int, int, int], None] | None = None,
    verification_progress: Callable[[int, int, int], None] | None = None,
) -> tuple[str, Counter[str]]:
    """Search two ways and confirm public IDs in this account's storefront."""
    storefront = _retry_read(lambda: web.probe(credentials)).storefront
    tracks = {track.ref.id: track for track in snapshot.liked_tracks}
    selected = [
        row for row in _missed_rows(missed_path)
        if row["status"] in {"ambiguous", "unresolved"}
    ]
    if len({row["yandex_id"] for row in selected}) != len(selected):
        raise TransferError("CSV пропусков содержит повторные ID Яндекса.")
    if any(row["yandex_id"] not in tracks for row in selected):
        raise TransferError("CSV пропусков не соответствует снимку Яндекса.")
    selected_tracks = [tracks[row["yandex_id"]] for row in selected]
    counts = discover_and_verify_tracks(
        selected_tracks, storefront, cache_path, credentials, progress, verification_progress
    )
    return storefront, counts


def prepare_reports(
    snapshot: Snapshot, missed_path: Path, data_dir: Path
) -> tuple[Path, Path]:
    """Build complete, disposable inputs for the journal-safe recovery writer."""
    run_id = missed_path.stem.removeprefix("not-added-")
    tracks = {track.ref.id: track for track in snapshot.liked_tracks}
    selected = _missed_rows(missed_path)
    result: list[Path] = []
    for status in ("unresolved", "ambiguous"):
        output = data_dir / f"discovery-{status}-{run_id}.csv"
        fd, temporary = tempfile.mkstemp(prefix=".discovery-report-", suffix=".tmp", dir=data_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(
                    stream,
                    fieldnames=["yandex_id", "old_status", "new_status", "apple_id",
                                "catalog_query"],
                )
                writer.writeheader()
                for row in selected:
                    if row["status"] == status:
                        track = tracks[row["yandex_id"]]
                        writer.writerow({
                            "yandex_id": row["yandex_id"], "old_status": status,
                            "new_status": "unresolved", "apple_id": "",
                            "catalog_query": catalog_term(track),
                        })
            os.replace(temporary, output)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        result.append(output)
    return result[0], result[1]


def run_thorough_transfer(
    snapshot: Snapshot,
    snapshot_bytes: bytes,
    credentials: web.AppleWebCredentials,
    data_dir: Path,
    progress: Callable[[int, int, int], None] | None = None,
    initial_progress: Callable[[int, int, Counter[str]], None] | None = None,
    initial_search_progress: Callable[[int, int], None] | None = None,
    verification_progress: Callable[[int, int, int], None] | None = None,
    allow_alternates: bool = False,
    deep_search: bool = False,
    deep_progress: Callable[[int, int, int], None] | None = None,
    preferences: MatchPreferences | None = None,
) -> tuple[Path, Path, Counter[str]]:
    """Run initial import, broad search, safe import, and a manual checklist."""
    missed_path, _, verification_error = run_transfer(
        snapshot, snapshot_bytes, credentials, data_dir,
        progress=initial_progress, search_progress=initial_search_progress,
        preferences=preferences,
    )
    if verification_error:
        raise TransferError(f"Не удалось подтвердить записи Apple: {verification_error}")
    storefront, counts = discover_and_verify(
        snapshot, missed_path, data_dir / "search-cache.sqlite", credentials,
        progress, verification_progress,
    )
    if deep_search:
        tracks_by_id = {track.ref.id: track for track in snapshot.liked_tracks}
        remaining = [
            tracks_by_id[row["yandex_id"]] for row in _missed_rows(missed_path)
            if row["status"] in {"unresolved", "ambiguous"}
        ]
        deep_counts = search_remaining(
            remaining, data_dir / "search-cache.sqlite", credentials,
            storefront, deep_progress,
        )
        counts["deep_requests"] = deep_counts["requests"]
    unresolved, ambiguous = prepare_reports(snapshot, missed_path, data_dir)
    for report in (unresolved, ambiguous):
        with report.open(encoding="utf-8-sig", newline="") as stream:
            if not next(csv.DictReader(stream), None):
                continue
        applied, verification_error = apply_recovery(
            snapshot, snapshot_bytes, report, credentials, data_dir,
            execute=True, recheck_all=True, allow_alternates=allow_alternates,
            preferences=preferences,
        )
        counts["safe_matches_submitted"] += applied["actually_submitted_ids"]
        if verification_error:
            raise TransferError(f"Не удалось подтвердить записи Apple: {verification_error}")
    checklist = data_dir / f"manual-checklist-thorough-{missed_path.stem.removeprefix('not-added-')}-{time.time_ns()}.csv"
    build_manual_checklist(
        snapshot, missed_path, ambiguous, unresolved, checklist,
        cache_path=data_dir / "search-cache.sqlite", storefront=storefront,
    )
    return missed_path, checklist, counts
