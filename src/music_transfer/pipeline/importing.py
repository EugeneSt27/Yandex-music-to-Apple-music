"""Incremental transfer of liked tracks with a durable journal and missed-song CSV."""

import csv
import hashlib
import os
import sqlite3
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import httpx

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot, Track
from music_transfer.pipeline.matching import MatchPreferences, decide
from music_transfer.pipeline.pilot import ITUNES_INTERVAL_SECONDS, SearchCache, search_term
from music_transfer.providers.apple import itunes, web

BATCH_SIZE = 50
WRITE_BATCH_SIZE = 25
RETRY_DELAYS = (20, 60, 180, 600)
FINAL_STATUSES = frozenset({"added", "ambiguous", "unresolved", "submitted", "uncertain"})


class TransferJournal:
    def __init__(self, path: Path, run_id: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS song_transfer ("
            "run_id TEXT NOT NULL, source_id TEXT NOT NULL, status TEXT NOT NULL, "
            "apple_id TEXT, reason TEXT NOT NULL, updated_at INTEGER NOT NULL, "
            "PRIMARY KEY (run_id, source_id))"
        )
        self.run_id = run_id

    def get(self, source_id: str) -> tuple[str, str | None, str] | None:
        row = self.connection.execute(
            "SELECT status, apple_id, reason FROM song_transfer WHERE run_id = ? AND source_id = ?",
            (self.run_id, source_id),
        ).fetchone()
        return (row[0], row[1], row[2]) if row else None

    def set(self, source_id: str, status: str, apple_id: str | None, reason: str) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO song_transfer VALUES (?, ?, ?, ?, ?, ?)",
                (self.run_id, source_id, status, apple_id, reason, int(time.time())),
            )

    def awaiting_confirmation(self) -> list[tuple[str, str]]:
        return self.connection.execute(
            "SELECT source_id, apple_id FROM song_transfer "
            "WHERE run_id = ? AND status IN ('submitted', 'uncertain', 'pending') "
            "AND apple_id IS NOT NULL",
            (self.run_id,),
        ).fetchall()

    def counts(self, tracks: list[Track]) -> Counter[str]:
        counts = Counter()
        for track in tracks:
            row = self.get(track.ref.id)
            counts[row[0] if row else "not_processed"] += 1
        return counts

    def close(self) -> None:
        self.connection.close()


def report_path(data_dir: Path, run_id: str) -> Path:
    return data_dir / f"not-added-{run_id}.csv"


def write_not_added(tracks: list[Track], journal: TransferJournal, path: Path) -> None:
    """Replace the report atomically so an interrupted run leaves a complete prior version."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".not-added-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["yandex_id", "artist", "title", "album", "status", "reason", "apple_id"])
            for track in tracks:
                row = journal.get(track.ref.id)
                if row and row[0] == "added":
                    continue
                status, apple_id, reason = row or ("not_processed", None, "Ещё не обработано")
                writer.writerow(
                    [
                        track.ref.id,
                        track.ugc_artist_name or ", ".join(a.name for a in track.artists),
                        track.title,
                        track.album_title or "",
                        status,
                        reason,
                        apple_id or "",
                    ]
                )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _retry_read(action: Callable[[], object]) -> object:
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return action()
        except TransferError as error:
            message = str(error)
            transient = "HTTP 429" in message or "HTTP 5" in message or "Ошибка сети" in message
            if not transient or attempt == len(RETRY_DELAYS):
                raise
            time.sleep(RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")


def _tracks(snapshot: Snapshot) -> list[Track]:
    return list({track.ref.id: track for track in snapshot.liked_tracks}.values())


def transfer_run_id(
    snapshot_bytes: bytes,
    storefront: str,
    credentials: web.AppleWebCredentials,
) -> str:
    """Bind progress to one snapshot, Apple storefront and signed-in account."""
    material = snapshot_bytes + storefront.encode() + credentials.account_fingerprint().encode()
    return hashlib.sha256(material).hexdigest()[:12]


def _confirm(journal: TransferJournal, credentials: web.AppleWebCredentials) -> str | None:
    awaiting = journal.awaiting_confirmation()
    if not awaiting:
        return None
    try:
        present = _retry_read(lambda: web.library_catalog_ids(credentials))
    except TransferError as error:
        return str(error)
    for source_id, apple_id in awaiting:
        if apple_id in present:
            journal.set(source_id, "added", apple_id, "Подтверждено в библиотеке Apple Music")
    return None


def run_transfer(
    snapshot: Snapshot,
    snapshot_bytes: bytes,
    credentials: web.AppleWebCredentials,
    data_dir: Path,
    limit: int | None = None,
    progress: Callable[[int, int, Counter[str]], None] | None = None,
    search_progress: Callable[[int, int], None] | None = None,
    *,
    preferences: MatchPreferences | None = None,
) -> tuple[Path, Counter[str], str | None]:
    """Transfer liked songs in chunks, recording every decision and every POST attempt."""
    storefront = _retry_read(lambda: web.probe(credentials)).storefront
    run_id = transfer_run_id(snapshot_bytes, storefront, credentials)
    tracks = _tracks(snapshot)
    journal = TransferJournal(data_dir / "transfer.sqlite", run_id)
    cache = SearchCache(data_dir / "search-cache.sqlite")
    output = report_path(data_dir, run_id)
    verification_error: str | None = None
    selected = tracks if limit is None else tracks[:limit]
    last_itunes: float | None = None
    first_write = True
    itunes_client = httpx.Client(timeout=20.0)
    try:
        write_not_added(tracks, journal, output)
        verification_error = _confirm(journal, credentials)
        present = _retry_read(lambda: web.library_catalog_ids(credentials))
        historical_added: dict[str, str] = {}
        for source_id, apple_id in journal.connection.execute(
            "SELECT source_id, apple_id FROM song_transfer "
            "WHERE run_id != ? AND status = 'added' AND apple_id IS NOT NULL "
            "ORDER BY updated_at DESC",
            (run_id,),
        ):
            if apple_id in present:
                historical_added.setdefault(source_id, apple_id)
        submitted_ids = {
            row[0] for row in journal.connection.execute(
                "SELECT DISTINCT apple_id FROM song_transfer "
                "WHERE run_id = ? AND status IN ('submitted', 'uncertain', 'pending') "
                "AND apple_id IS NOT NULL",
                (run_id,),
            )
        }
        for start in range(0, len(selected), BATCH_SIZE):
            batch = selected[start : start + BATCH_SIZE]
            candidates_by_track: dict[str, list[dict[str, object]]] = {}
            for index, track in enumerate(batch, start=1):
                source_id = track.ref.id
                existing = journal.get(source_id)
                if existing and existing[0] in FINAL_STATUSES | {"pending"}:
                    continue
                if existing is None and source_id in historical_added:
                    journal.set(
                        source_id, "added", historical_added[source_id],
                        "Подтверждено по предыдущему переносу и текущей библиотеке Apple Music",
                    )
                    continue
                term = search_term(track)
                candidates = cache.get(storefront, term)
                if candidates is None:
                    if last_itunes is not None:
                        time.sleep(max(0, ITUNES_INTERVAL_SECONDS - (time.monotonic() - last_itunes)))
                    last_itunes = time.monotonic()
                    try:
                        candidates = _retry_read(
                            lambda term=term: itunes.search_songs(
                                itunes_client, storefront.upper(), term
                            )
                        )
                    except TransferError as error:
                        journal.set(source_id, "search_error", None, str(error))
                        if "HTTP 429" in str(error):
                            raise
                        continue
                    cache.put(storefront, term, candidates)
                candidates_by_track[source_id] = candidates
                if search_progress and ((start + index) % 50 == 0 or start + index == len(selected)):
                    search_progress(start + index, len(selected))

            missing_ids = []
            validated: dict[str, dict[str, object]] = {}
            for candidate in (c for values in candidates_by_track.values() for c in values):
                song_id = str(candidate["id"])
                cached, song = cache.get_apple_lookup(storefront, song_id)
                if cached and song is not None:
                    validated[song_id] = song
                elif not cached and song_id not in missing_ids:
                    missing_ids.append(song_id)
            lookup_error: str | None = None
            for offset in range(0, len(missing_ids), 300):
                ids = missing_ids[offset : offset + 300]
                try:
                    songs = _retry_read(
                        lambda ids=ids: web.lookup_songs(credentials, storefront, ids)
                    )
                except TransferError as error:
                    lookup_error = str(error)
                    if "HTTP 429" in lookup_error:
                        raise
                    break
                cache.put_apple_lookups(storefront, ids, songs)
                validated.update({str(song["id"]): song for song in songs})
            to_add: list[tuple[str, str]] = []
            for track in batch:
                source_id = track.ref.id
                if source_id not in candidates_by_track:
                    continue
                if lookup_error:
                    journal.set(source_id, "lookup_error", None, lookup_error)
                    continue
                candidates = [
                    validated[str(candidate["id"])]
                    for candidate in candidates_by_track[source_id]
                    if str(candidate["id"]) in validated
                ]
                decision = decide(track, candidates, preferences=preferences)
                if decision.status == "found" and decision.selected:
                    apple_id = decision.selected.id
                    if apple_id in present:
                        journal.set(source_id, "added", apple_id, "Уже найдено в библиотеке Apple Music")
                    elif apple_id in submitted_ids:
                        journal.set(source_id, "submitted", apple_id, "ID Apple уже отправлен в этом переносе")
                    else:
                        journal.set(source_id, "ready", apple_id, "Совпадение найдено")
                        to_add.append((source_id, apple_id))
                else:
                    status = "unresolved" if not candidates else decision.status
                    reasons = {
                        "No plausible catalog candidate": "Нет подходящего кандидата",
                        "No unique high-confidence candidate": "Неоднозначное совпадение",
                        "Duration differs by over 15 seconds": "Длительность отличается более чем на 15 секунд",
                        "Source version is not confirmed": "Версия записи не подтверждена",
                    }
                    reason = (
                        "iTunes не дал подтверждённого кандидата в регионе Apple Music"
                        if not candidates
                        else reasons.get(decision.reason, decision.reason)
                    )
                    journal.set(source_id, status, None, reason)
            offset = 0
            while offset < len(to_add):
                requested = to_add[offset : offset + (1 if first_write else WRITE_BATCH_SIZE)]
                offset += len(requested)
                group = []
                for source_id, apple_id in requested:
                    if apple_id in submitted_ids:
                        journal.set(source_id, "submitted", apple_id, "ID Apple уже отправлен в этом переносе")
                    else:
                        group.append((source_id, apple_id))
                if not group:
                    continue
                for source_id, apple_id in group:
                    journal.set(source_id, "pending", apple_id, "Отправка в Apple Music начата")
                try:
                    web.add_songs_to_library(credentials, list(dict.fromkeys(id for _, id in group)))
                except TransferError as error:
                    rejected = any(f"HTTP {status}" in str(error) for status in range(400, 500))
                    for source_id, apple_id in group:
                        journal.set(
                            source_id, "write_error" if rejected else "uncertain", apple_id, str(error)
                        )
                    if first_write or "HTTP 429" in str(error) or "HTTP 401" in str(error) or "HTTP 403" in str(error):
                        raise
                else:
                    first_write = False
                    for source_id, apple_id in group:
                        journal.set(source_id, "submitted", apple_id, "Apple Music принял запрос; ожидается проверка")
                        submitted_ids.add(apple_id)
            write_not_added(tracks, journal, output)
            if progress:
                progress(min(start + len(batch), len(selected)), len(selected), journal.counts(tracks))
        verification_error = _confirm(journal, credentials)
        write_not_added(tracks, journal, output)
        return output, journal.counts(tracks), verification_error
    finally:
        write_not_added(tracks, journal, output)
        itunes_client.close()
        cache.close()
        journal.close()
