"""Apply user-selected Apple song URLs from a manual checklist."""

import csv
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from music_transfer.errors import TransferError
from music_transfer.models import Snapshot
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
from music_transfer.providers.apple import web


def song_id(value: str) -> str | None:
    """Read a catalog ID from an Apple Music song URL or a plain numeric ID."""
    value = value.strip()
    if not value or value.casefold() in {"skip", "not found", "нет", "пропустить"}:
        return None
    if value.isdecimal():
        return value
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.netloc.lower() != "music.apple.com":
        raise TransferError(f"Нужна ссылка на песню Apple Music: {value}")
    query_id = parse_qs(parsed.query).get("i", [None])[0]
    if query_id and query_id.isdecimal():
        return query_id
    if "/song/" in parsed.path:
        path_id = parsed.path.rstrip("/").split("/")[-1]
        if path_id.isdecimal():
            return path_id
    raise TransferError(f"Ссылка не содержит ID песни Apple Music: {value}")


def apply_manual_review(
    snapshot: Snapshot, snapshot_bytes: bytes, checklist_path: Path,
    credentials: web.AppleWebCredentials, data_dir: Path, *, execute: bool = False,
) -> tuple[Counter[str], str | None]:
    """Preview or import explicit choices with the same journal safeguards as recovery."""
    storefront = _retry_read(lambda: web.probe(credentials)).storefront
    run_id = transfer_run_id(snapshot_bytes, storefront, credentials)
    if not checklist_path.stem.startswith(f"manual-checklist-thorough-{run_id}-"):
        raise TransferError("Список ручной проверки относится к другому снимку или аккаунту.")
    tracks = _tracks(snapshot)
    tracks_by_id = {track.ref.id: track for track in tracks}
    with checklist_path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or not {"yandex_id", "manual_result"}.issubset(reader.fieldnames):
            raise TransferError("В списке нет столбцов yandex_id и manual_result.")
        rows = list(reader)
    source_ids = [row["yandex_id"] for row in rows]
    if len(source_ids) != len(set(source_ids)) or any(
        source_id not in tracks_by_id for source_id in source_ids
    ):
        raise TransferError("Список содержит повторные или чужие ID Яндекса.")
    choices = {
        row["yandex_id"]: chosen
        for row in rows
        if (chosen := song_id(row["manual_result"] or "")) is not None
    }
    counts: Counter[str] = Counter(selected=len(choices))
    if not choices:
        return counts, None

    journal = TransferJournal(data_dir / "transfer.sqlite", run_id)
    try:
        recorded = journal.connection.execute(
            "SELECT COUNT(*) FROM song_transfer WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        if recorded != len(tracks):
            raise TransferError("Журнал переноса не соответствует снимку; запись остановлена.")
        current: dict[str, str] = {}
        for source_id, apple_id in choices.items():
            entry = journal.get(source_id)
            if entry and entry[0] in {"added", "submitted", "pending", "uncertain", "write_error"}:
                counts["already_handled"] += 1
                continue
            if not entry or entry[0] not in {"ambiguous", "unresolved"}:
                raise TransferError("Ручной выбор не соответствует текущему статусу журнала.")
            current[source_id] = apple_id
        if not current:
            return counts, None

        wanted_ids = sorted(set(current.values()))
        catalog = _retry_read(
            lambda: web.lookup_songs(credentials, storefront, wanted_ids)
        )
        available = {str(song["id"]) for song in catalog}
        if set(wanted_ids) != available:
            raise TransferError("Не все выбранные ID доступны в каталоге Apple этого региона.")
        present = _retry_read(lambda: web.library_catalog_ids(credentials))
        existing = [(source_id, apple_id) for source_id, apple_id in current.items()
                    if apple_id in present]
        to_post = [(source_id, apple_id) for source_id, apple_id in current.items()
                   if apple_id not in present]
        counts["already_in_library"] = len(existing)
        counts["ready_to_submit"] = len(to_post)
        counts["unique_ids_to_submit"] = len({apple_id for _, apple_id in to_post})
        if not execute:
            return counts, None

        output = report_path(data_dir, run_id)
        for source_id, apple_id in existing:
            journal.set(source_id, "added", apple_id, "Выбрано вручную; уже в библиотеке Apple")
        for source_id, apple_id in journal.awaiting_confirmation():
            if apple_id in present:
                journal.set(source_id, "added", apple_id, "Подтверждено в библиотеке Apple Music")
        write_not_added(tracks, journal, output)
        sources_by_apple: dict[str, list[str]] = defaultdict(list)
        for source_id, apple_id in to_post:
            sources_by_apple[apple_id].append(source_id)
        operations = list(sources_by_apple.items())
        offset = 0
        first_write = True
        while offset < len(operations):
            group = operations[offset:offset + (1 if first_write else WRITE_BATCH_SIZE)]
            offset += len(group)
            for apple_id, grouped_sources in group:
                for source_id in grouped_sources:
                    journal.set(source_id, "pending", apple_id, "Ручной выбор: отправка начата")
            try:
                web.add_songs_to_library(credentials, [apple_id for apple_id, _ in group])
            except TransferError as error:
                rejected = any(f"HTTP {code}" in str(error) for code in range(400, 500))
                for apple_id, grouped_sources in group:
                    for source_id in grouped_sources:
                        journal.set(source_id, "write_error" if rejected else "uncertain",
                                    apple_id, str(error))
                write_not_added(tracks, journal, output)
                raise
            first_write = False
            for apple_id, grouped_sources in group:
                for source_id in grouped_sources:
                    journal.set(source_id, "submitted", apple_id,
                                "Apple Music принял ручной выбор; ожидается проверка")
            write_not_added(tracks, journal, output)
            if offset < len(operations):
                time.sleep(1)
        verification_error = _confirm(journal, credentials) if operations else None
        write_not_added(tracks, journal, output)
        totals = journal.counts(tracks)
        counts["submitted_ids"] = len(operations)
        counts["confirmed_total"] = totals["added"]
        counts["submitted_total"] = totals["submitted"]
        return counts, verification_error
    finally:
        journal.close()
