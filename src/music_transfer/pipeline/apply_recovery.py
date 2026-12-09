"""Validate and import high-confidence recovery matches without reposting uncertain writes."""

import csv
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot, Track
from music_transfer.pipeline.deep_search import deep_candidates
from music_transfer.pipeline.discovery import has_discovery_search, verified_candidates
from music_transfer.pipeline.importing import (
    WRITE_BATCH_SIZE,
    TransferJournal,
    _confirm,
    _retry_read,
    _tracks,
    report_path,
    transfer_run_id,
    write_not_added,
)
from music_transfer.pipeline.matching import (
    MatchPreferences,
    decide,
    decide_alternative,
    normalized,
)
from music_transfer.pipeline.pilot import SearchCache, search_term
from music_transfer.pipeline.recovery import catalog_term
from music_transfer.providers.apple import web

VERSION_WORDS = re.compile(
    r"\b(?:live|acoustic|remix|instrumental|demo|slowed|sped|karaoke|radio edit|drum mix|8 bit)\b"
)
TITLE_EVIDENCE = frozenset(
    {
        "title matches",
        "title and source version match",
        "title and featured artist match",
        "title is close on same album",
        "ISRC matches",
    }
)
ARTIST_EVIDENCE = frozenset(
    {
        "artist matches",
        "artist transliteration matches",
        "artist transliteration is close",
        "primary artist matches",
        "credited artists match",
        "ISRC matches",
    }
)


def _safe_match(track: Track, candidate) -> bool:
    reasons = set(candidate.reasons)
    if not reasons.intersection(TITLE_EVIDENCE) or not reasons.intersection(ARTIST_EVIDENCE):
        return False
    if (
        track.duration_ms is None
        or candidate.duration_ms is None
        or abs(track.duration_ms - candidate.duration_ms) > 5_000
    ):
        return False
    source_words = set(VERSION_WORDS.findall(normalized(f"{track.title} {track.version or ''}")))
    candidate_words = set(VERSION_WORDS.findall(normalized(candidate.title)))
    return not candidate_words - source_words


def _merge_song(
    by_id: dict[str, dict[str, object]], song: dict[str, object]
) -> None:
    song_id = str(song["id"])
    existing = by_id.get(song_id)
    if existing is None:
        by_id[song_id] = song
        return
    if "content_rating" not in song and "content_rating" in existing:
        by_id[song_id] = {**song, "content_rating": existing["content_rating"]}
        return
    by_id[song_id] = song


def _validated_candidates(track: Track, cache: SearchCache, storefront: str):
    direct = cache.get_apple_search(storefront, catalog_term(track))
    if direct is None and not has_discovery_search(cache.connection, track, storefront):
        raise TransferError("Кэш прямого поиска Apple неполон; повторите retry-missing.")
    by_id: dict[str, dict[str, object]] = {}
    for item in cache.get(storefront, search_term(track)) or []:
        cached, song = cache.get_apple_lookup(storefront, str(item["id"]))
        if cached and song is not None:
            _merge_song(by_id, song)
    for song in direct or []:
        _merge_song(by_id, song)
    for song in verified_candidates(cache.connection, track, storefront):
        _merge_song(by_id, song)
    for song in deep_candidates(cache.connection, track, storefront):
        _merge_song(by_id, song)
    return list(by_id.values())


def apply_recovery(
    snapshot: Snapshot,
    snapshot_bytes: bytes,
    recovery_path: Path,
    credentials: web.AppleWebCredentials,
    data_dir: Path,
    *,
    execute: bool = False,
    limit: int | None = None,
    recheck_all: bool = False,
    allow_alternates: bool = False,
    preferences: MatchPreferences | None = None,
    progress: Callable[[int, int, Counter[str]], None] | None = None,
) -> tuple[Counter[str], str | None]:
    """Preview or add safe matches from a complete recovery report.

    Every selected ID is recalculated from the saved catalog response. The existing
    transfer journal ties the snapshot to the Apple account and prevents reposts.
    """
    storefront = _retry_read(lambda: web.probe(credentials)).storefront
    run_id = transfer_run_id(snapshot_bytes, storefront, credentials)
    report_kind = recovery_path.stem.removesuffix(f"-{run_id}")
    expected_by_report = {
        "recovery-candidates": "unresolved",
        "ambiguous-candidates": "ambiguous",
        "discovery-unresolved": "unresolved",
        "discovery-ambiguous": "ambiguous",
    }
    if report_kind not in expected_by_report:
        raise TransferError("Отчёт поиска относится к другому снимку или аккаунту Apple.")
    expected_status = expected_by_report[report_kind]
    tracks = _tracks(snapshot)
    tracks_by_id = {track.ref.id: track for track in tracks}
    preferred_ids: dict[str, str] = {}
    choices_path = data_dir / "alternate-choices.csv"
    if allow_alternates and choices_path.exists():
        with choices_path.open(encoding="utf-8-sig", newline="") as stream:
            choice_rows = list(csv.DictReader(stream))
        choice_source_ids = [row.get("yandex_id") for row in choice_rows]
        if any(not row.get("yandex_id") or not row.get("apple_id")
               or row["yandex_id"] not in tracks_by_id for row in choice_rows) or (
                   len(choice_source_ids) != len(set(choice_source_ids))
               ):
            raise TransferError("Файл alternate-choices.csv содержит неверный или повторный ID.")
        preferred_ids = {row["yandex_id"]: row["apple_id"] for row in choice_rows}
    with recovery_path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    required = {"yandex_id", "old_status", "new_status", "apple_id", "catalog_query"}
    if not rows or not required.issubset(rows[0]):
        raise TransferError("Отчёт повторного поиска пуст или имеет неверные столбцы.")
    ids = [row["yandex_id"] for row in rows]
    if len(ids) != len(set(ids)) or any(source_id not in tracks_by_id for source_id in ids):
        raise TransferError("Отчёт повторного поиска содержит повторные или чужие ID Яндекса.")
    if any(row["old_status"] != expected_status for row in rows):
        raise TransferError("Отчёт поиска содержит треки с неверным исходным статусом.")

    journal = TransferJournal(data_dir / "transfer.sqlite", run_id)
    cache = SearchCache(data_dir / "search-cache.sqlite")
    counts: Counter[str] = Counter()
    try:
        recorded = journal.connection.execute(
            "SELECT COUNT(*) FROM song_transfer WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        if recorded != len(tracks):
            raise TransferError("Журнал переноса не соответствует снимку; запись остановлена.")
        remaining = {
            track.ref.id
            for track in tracks
            if (entry := journal.get(track.ref.id)) and entry[0] == expected_status
        }
        if not remaining.issubset(ids):
            raise TransferError("Отчёт повторного поиска неполон: в нём нет части выбранных треков.")

        safe: list[tuple[str, str]] = []
        for row in rows:
            source_id = row["yandex_id"]
            entry = journal.get(source_id)
            if entry and entry[0] == "added":
                counts["already_added"] += 1
                continue
            if entry and entry[0] in {"submitted", "pending", "uncertain", "write_error"}:
                counts["awaiting_or_error"] += 1
                continue
            if not entry or entry[0] != expected_status:
                counts["unexpected_journal_status"] += 1
                continue
            if not recheck_all and row["new_status"] != "found":
                counts["not_found_or_ambiguous"] += 1
                continue
            track = tracks_by_id[source_id]
            if row["catalog_query"] != catalog_term(track):
                raise TransferError("Поисковый запрос в отчёте не соответствует снимку Яндекса.")
            candidates = _validated_candidates(track, cache, storefront)
            decision = (
                decide_alternative(
                    track, candidates, preferred_ids.get(source_id), preferences=preferences
                )
                if allow_alternates
                else decide(track, candidates, preferences=preferences)
            )
            if decision.status != "found" or decision.selected is None:
                counts["not_found_or_ambiguous"] += 1
                continue
            if not recheck_all and decision.selected.id != row["apple_id"]:
                counts["changed_or_invalid_match"] += 1
                continue
            if not allow_alternates and not _safe_match(track, decision.selected):
                counts["needs_review"] += 1
                continue
            safe.append((source_id, decision.selected.id))

        present = _retry_read(lambda: web.library_catalog_ids(credentials))
        existing = [(source_id, apple_id) for source_id, apple_id in safe if apple_id in present]
        to_post = [(source_id, apple_id) for source_id, apple_id in safe if apple_id not in present]
        counts["already_in_library"] = len(existing)
        counts["ready_to_submit"] = len(to_post)
        counts["unique_ids_to_submit"] = len({apple_id for _, apple_id in to_post})
        if not execute:
            return counts, None

        for source_id, apple_id in existing:
            journal.set(source_id, "added", apple_id, "Уже найдено в библиотеке Apple Music")
        for source_id, apple_id in journal.awaiting_confirmation():
            if apple_id in present:
                journal.set(source_id, "added", apple_id, "Подтверждено в библиотеке Apple Music")
        output = report_path(data_dir, run_id)
        write_not_added(tracks, journal, output)
        sources_by_apple: dict[str, list[str]] = defaultdict(list)
        for source_id, apple_id in to_post:
            sources_by_apple[apple_id].append(source_id)
        operations = list(sources_by_apple.items())
        if limit is not None:
            operations = operations[:limit]
        first_write = True
        offset = 0
        while offset < len(operations):
            size = 1 if first_write else WRITE_BATCH_SIZE
            group = operations[offset : offset + size]
            offset += len(group)
            for apple_id, source_ids in group:
                for source_id in source_ids:
                    journal.set(source_id, "pending", apple_id, "Отправка в Apple Music начата")
            ids_to_send = [apple_id for apple_id, _ in group]
            try:
                web.add_songs_to_library(credentials, ids_to_send)
            except TransferError as error:
                rejected = any(f"HTTP {code}" in str(error) for code in range(400, 500))
                for apple_id, source_ids in group:
                    for source_id in source_ids:
                        journal.set(
                            source_id,
                            "write_error" if rejected else "uncertain",
                            apple_id,
                            str(error),
                        )
                write_not_added(tracks, journal, output)
                raise
            first_write = False
            for apple_id, source_ids in group:
                for source_id in source_ids:
                    journal.set(
                        source_id,
                        "submitted",
                        apple_id,
                        "Apple Music принял запрос; ожидается проверка",
                    )
            write_not_added(tracks, journal, output)
            if progress:
                progress(offset, len(operations), journal.counts(tracks))
            if offset < len(operations):
                time.sleep(1)

        verification_error = None
        if operations:
            verification_error = _confirm(journal, credentials)
            write_not_added(tracks, journal, output)
        totals = journal.counts(tracks)
        counts["actually_submitted_ids"] = len(operations)
        counts["confirmed_total"] = totals["added"]
        counts["submitted_total"] = totals["submitted"]
        return counts, verification_error
    finally:
        cache.close()
        journal.close()
