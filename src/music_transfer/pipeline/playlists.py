"""Named playlist selection and durable, single-request playlist creation."""

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from music_transfer.errors import TransferError
from music_transfer.models import Playlist, Snapshot, Track
from music_transfer.pipeline.apply_recovery import _merge_song, _safe_match
from music_transfer.pipeline.deep_search import deep_candidates, search_remaining
from music_transfer.pipeline.discovery import verified_candidates
from music_transfer.pipeline.matching import (
    CLEAN_MARKER,
    DEFAULT_PREFERENCES,
    MatchDecision,
    MatchPreferences,
    decide,
    decide_alternative,
    is_deluxe_album,
)
from music_transfer.pipeline.pilot import (
    SearchCache,
    refresh_missing_content_ratings,
    run_pilot,
    save_report,
    save_report_markdown,
    search_term,
    unique_tracks,
)
from music_transfer.pipeline.recovery import catalog_term
from music_transfer.pipeline.thorough import discover_and_verify_tracks
from music_transfer.providers.apple import web


def format_playlist_summary(report: dict[str, object]) -> str:
    """Format a concise console summary of playlist matching and edition stats."""
    positions = int(report.get("positions_sampled", 0))
    unique = int(report.get("unique_tracks", 0))
    matched = int(report.get("matched_positions", 0))
    skipped = int(report.get("skipped_positions", max(0, positions - matched)))
    percent = round(matched * 100 / positions) if positions else 0

    statuses = report.get("statuses") or {}
    if not isinstance(statuses, dict):
        statuses = {}
    unresolved = int(statuses.get("unresolved", 0)) + int(statuses.get("not_found", 0))
    ambiguous = int(statuses.get("ambiguous", 0))

    explicit = 0
    clean = 0
    deluxe = 0
    decisions = report.get("decisions") or []
    if isinstance(decisions, list):
        for item in decisions:
            if not isinstance(item, dict) or item.get("status") != "found":
                continue
            selected = item.get("selected")
            if not isinstance(selected, dict):
                continue
            rating = str(selected.get("content_rating") or "").casefold()
            if rating == "explicit":
                explicit += 1
            elif rating == "clean":
                clean += 1
            album = selected.get("album")
            if isinstance(album, str) and is_deluxe_album(album):
                deluxe += 1

    cache_hits = int(report.get("cache_hits", 0))
    itunes_total = int(report.get("itunes_calls", 0)) + int(
        report.get("discovery_itunes_requests", 0)
    )
    apple_search = int(report.get("apple_search_calls", 0))

    return "\n".join(
        [
            (
                f"Итог: найдено {matched} из {positions} позиций ({percent}%), "
                f"пропущено {skipped} (не найдено: {unresolved}, спорных: {ambiguous})."
            ),
            (
                f"Уникальных треков: {unique} (из кэша: {cache_hits}; "
                f"новых запросов: iTunes — {itunes_total}, Apple — {apple_search})."
            ),
            (
                f"Версии среди найденных: Explicit [E] — {explicit}, "
                f"Clean — {clean}, Deluxe-альбомы — {deluxe}."
            ),
        ]
    )


def select_named_playlist(
    snapshot: Snapshot, name: str | None = None, playlist_id: str | None = None,
) -> Playlist:
    if (name is None) == (playlist_id is None):
        raise TransferError("Укажите ровно один параметр: --name или --playlist-id.")
    if name is not None and not name.strip():
        raise TransferError("Название плейлиста не должно быть пустым.")
    matches = [p for p in snapshot.playlists if (
        p.ref.id == playlist_id if playlist_id is not None
        else p.name.strip().casefold() == name.strip().casefold()
    )]
    if not matches:
        raise TransferError("Плейлист не найден; посмотрите list-playlists или обновите export-yandex.")
    if len(matches) > 1:
        ids = ", ".join(p.ref.id for p in matches)
        raise TransferError(f"Название неоднозначно. Укажите --playlist-id: {ids}")
    return matches[0]


def _is_clean_selected(decision: dict[str, object]) -> bool:
    selected = decision.get("selected")
    if not isinstance(selected, dict):
        return False
    rating = str(selected.get("content_rating") or "").casefold()
    if rating == "clean":
        return True
    if rating == "explicit":
        return False
    context = f"{selected.get('title') or ''} {selected.get('album') or ''}"
    return bool(CLEAN_MARKER.search(context))


def _needs_search(decision: dict[str, object], prefs: MatchPreferences) -> bool:
    return decision["status"] != "found" or (prefs.prefer_explicit and _is_clean_selected(decision))


def _combined_candidates(
    track: Track, cache: SearchCache, storefront: str
) -> list[dict[str, object]]:
    by_id: dict[str, dict[str, object]] = {}
    for item in cache.get(storefront, search_term(track)) or []:
        cached, song = cache.get_apple_lookup(storefront, str(item["id"]))
        if cached and song is not None:
            _merge_song(by_id, song)
    for song in verified_candidates(cache.connection, track, storefront):
        _merge_song(by_id, song)
    for song in cache.get_apple_search(storefront, catalog_term(track)) or []:
        _merge_song(by_id, song)
    for song in deep_candidates(cache.connection, track, storefront):
        _merge_song(by_id, song)
    for song_id, song in list(by_id.items()):
        if "content_rating" not in song:
            cached, looked_up = cache.get_apple_lookup(storefront, song_id)
            if cached and looked_up is not None and "content_rating" in looked_up:
                _merge_song(by_id, looked_up)
    return list(by_id.values())


def _apply_refreshed(
    candidates_by_track: dict[str, list[dict[str, object]]],
    refreshed: dict[str, dict[str, object]],
) -> None:
    if not refreshed:
        return
    for track_id, candidates in candidates_by_track.items():
        candidates_by_track[track_id] = [
            refreshed.get(str(candidate["id"]), candidate) for candidate in candidates
        ]


def _evaluate(
    track: Track,
    candidates: list[dict[str, object]],
    initial_was_found: bool,
    allow_alternates: bool,
    prefs: MatchPreferences,
) -> MatchDecision:
    decision = decide(track, candidates, preferences=prefs)
    if decision.status != "found" and allow_alternates:
        return decide_alternative(track, candidates, preferences=prefs)
    if (
        decision.status == "found"
        and decision.selected is not None
        and not allow_alternates
        and not initial_was_found
        and not _safe_match(track, decision.selected)
    ):
        return MatchDecision(
            decision.source,
            "ambiguous",
            "Needs review after expanded search",
            None,
            decision.candidates,
        )
    return decision


def _run_thorough_playlist_search(
    playlist: Playlist,
    report: dict[str, object],
    credentials: web.AppleWebCredentials,
    cache_path: Path,
    allow_alternates: bool,
    deep_search: bool,
    prefs: MatchPreferences,
    discovery_progress: Callable[[int, int, int], None] | None,
    verification_progress: Callable[[int, int, int], None] | None,
    deep_progress: Callable[[int, int, int], None] | None,
) -> None:
    storefront = str(report["storefront"])
    unique = unique_tracks(playlist, len(playlist.tracks))
    decisions_by_id = {item["source"]["id"]: item for item in report["decisions"]}
    initial_found_ids = {
        track_id for track_id, item in decisions_by_id.items() if item["status"] == "found"
    }
    remaining = [t for t in unique if _needs_search(decisions_by_id[t.ref.id], prefs)]
    discovery_counts: Counter[str] = Counter()
    deep_counts: Counter[str] = Counter()

    def reevaluate(tracks_subset: list[Track]) -> None:
        cache = SearchCache(cache_path)
        try:
            candidates_by_track = {
                track.ref.id: _combined_candidates(track, cache, storefront)
                for track in tracks_subset
            }
            if prefs.prefer_explicit:
                refreshed = refresh_missing_content_ratings(
                    list(candidates_by_track.values()), cache, credentials, storefront
                )
                _apply_refreshed(candidates_by_track, refreshed)
        finally:
            cache.close()
        for track in tracks_subset:
            updated = _evaluate(
                track,
                candidates_by_track[track.ref.id],
                track.ref.id in initial_found_ids,
                allow_alternates,
                prefs,
            )
            current = decisions_by_id[track.ref.id]
            if current["status"] != "found" or updated.status == "found":
                decisions_by_id[track.ref.id] = updated.as_dict()

    if remaining:
        discovery_counts = discover_and_verify_tracks(
            remaining,
            storefront,
            cache_path,
            credentials,
            discovery_progress,
            verification_progress,
        )
        reevaluate(remaining)
        still_remaining = [
            t for t in remaining if _needs_search(decisions_by_id[t.ref.id], prefs)
        ]
        if deep_search and still_remaining:
            deep_counts = search_remaining(
                still_remaining, cache_path, credentials, storefront, deep_progress
            )
            reevaluate(still_remaining)

    report["decisions"] = [decisions_by_id[track.ref.id] for track in unique]
    report["statuses"] = dict(Counter(item["status"] for item in report["decisions"]))
    report["apple_search_calls"] = deep_counts["requests"]
    report["thorough"] = True
    report["allow_alternates"] = allow_alternates
    report["deep_search"] = deep_search
    report["prefer_explicit"] = prefs.prefer_explicit
    report["prefer_deluxe"] = prefs.prefer_deluxe
    report["discovery_itunes_requests"] = discovery_counts["itunes_requests"]
    report["discovery_catalog_ids_checked"] = discovery_counts["catalog_ids_to_check"]
    report["deep_search_requests"] = deep_counts["requests"]


def transfer_playlist(
    snapshot: Snapshot,
    playlist: Playlist,
    credentials: web.AppleWebCredentials,
    data_dir: Path,
    execute: bool = False,
    progress: Callable[[int, int], None] | None = None,
    *,
    thorough: bool = True,
    allow_alternates: bool = True,
    deep_search: bool = True,
    preferences: MatchPreferences | None = None,
    discovery_progress: Callable[[int, int, int], None] | None = None,
    verification_progress: Callable[[int, int, int], None] | None = None,
    deep_progress: Callable[[int, int, int], None] | None = None,
) -> tuple[Path, str | None]:
    """Preview by default; never automatically retry an uncertain creation POST."""
    material = json.dumps({
        "source": snapshot.source,
        "account": snapshot.source_account_id,
        "playlist": playlist.model_dump(
            mode="json", exclude={"revision", "snapshot_version", "ownership"},
        ),
        "target": credentials.account_fingerprint(),
    }, sort_keys=True, ensure_ascii=False).encode()
    run_id = hashlib.sha256(material).hexdigest()[:20]
    data_dir.mkdir(parents=True, exist_ok=True)
    output = data_dir / f"playlist-{run_id}.json"
    prefs = preferences or DEFAULT_PREFERENCES
    cache_path = data_dir / "search-cache.sqlite"
    with closing(sqlite3.connect(data_dir / "transfer.sqlite")) as journal:
        journal.execute(
            "CREATE TABLE IF NOT EXISTS playlist_transfer ("
            "run_id TEXT PRIMARY KEY, status TEXT NOT NULL, apple_id TEXT)"
        )
        previous = journal.execute(
            "SELECT status, apple_id FROM playlist_transfer WHERE run_id = ?", (run_id,),
        ).fetchone()
        if previous:
            if previous[0] == "created":
                return output, previous[1]
            raise TransferError(
                "Предыдущий запрос создания плейлиста имеет неизвестный исход. "
                "Проверьте плейлисты в Apple Music; повторная отправка заблокирована, "
                "чтобы не создать дубликат."
            )
        report = run_pilot(
            snapshot,
            playlist,
            credentials,
            cache_path,
            max(1, len(playlist.tracks)),
            progress,
            preferences=prefs,
        )
        if thorough and playlist.tracks:
            _run_thorough_playlist_search(
                playlist,
                report,
                credentials,
                cache_path,
                allow_alternates,
                deep_search,
                prefs,
                discovery_progress,
                verification_progress,
                deep_progress,
            )
        matches = {
            item["source"]["id"]: str(item["selected"]["id"])
            for item in report["decisions"]
            if item["status"] == "found" and item["selected"]
        }
        ids = [matches[t.ref.id] for t in playlist.tracks if t.ref.id in matches]
        report["matched_positions"] = len(ids)
        report["skipped_positions"] = len(playlist.tracks) - len(ids)
        save_report(report, output)
        save_report_markdown(report, output.with_suffix(".md"))
        if not execute:
            return output, None
        if playlist.tracks and not ids:
            raise TransferError(f"Нет надёжных совпадений; плейлист не создан. Отчёт: {output}")
        # Persist before POST, including across process termination and concurrent invocations.
        try:
            with journal:
                journal.execute(
                    "INSERT INTO playlist_transfer VALUES (?, 'pending', NULL)", (run_id,),
                )
        except sqlite3.IntegrityError:
            raise TransferError("Этот плейлист уже обрабатывается; повторите команду позже.") from None
        apple_id = web.create_library_playlist(credentials, playlist.name, ids, playlist.description)
        with journal:
            journal.execute(
                "UPDATE playlist_transfer SET status = 'created', apple_id = ? WHERE run_id = ?",
                (apple_id, run_id),
            )
        return output, apple_id
