"""Read-only, resumable pilot for matching one playlist without a developer key."""

import json
import os
import sqlite3
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import httpx

from music_transfer.errors import TransferError
from music_transfer.models import Playlist, Snapshot, Track
from music_transfer.pipeline.matching import DEFAULT_PREFERENCES, MatchPreferences, decide
from music_transfer.providers.apple import itunes, web

ITUNES_INTERVAL_SECONDS = 3.2  # Apple's published guidance is approximately 20 calls/minute.
APPLE_LOOKUP_INTERVAL_SECONDS = 3.0


def select_playlist(snapshot: Snapshot, playlist_id: str | None) -> Playlist:
    if playlist_id:
        matches = [playlist for playlist in snapshot.playlists if playlist.ref.id == playlist_id]
        if len(matches) != 1:
            raise TransferError("Плейлист с указанным ID не найден в снимке.")
        return matches[0]
    owned = [p for p in snapshot.playlists if p.ownership == "owned" and p.tracks]
    if not owned:
        raise TransferError("В снимке нет собственного непустого плейлиста.")
    suitable = [p for p in owned if 8 <= len(p.tracks) <= 30]
    return min(suitable or owned, key=lambda p: len(p.tracks))


def unique_tracks(playlist: Playlist, limit: int) -> list[Track]:
    """Keep the source order, but search repeated track IDs only once."""
    return list({track.ref.id: track for track in playlist.tracks[:limit]}.values())


class SearchCache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS itunes_search ("
            "country TEXT NOT NULL, term TEXT NOT NULL, result_json TEXT NOT NULL, "
            "PRIMARY KEY (country, term))"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS apple_lookup ("
            "storefront TEXT NOT NULL, song_id TEXT NOT NULL, result_json TEXT NOT NULL, "
            "PRIMARY KEY (storefront, song_id))"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS apple_search ("
            "storefront TEXT NOT NULL, term TEXT NOT NULL, result_json TEXT NOT NULL, "
            "PRIMARY KEY (storefront, term))"
        )

    def get(self, country: str, term: str) -> list[dict[str, object]] | None:
        row = self.connection.execute(
            "SELECT result_json FROM itunes_search WHERE country = ? AND term = ?",
            (country, term),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, country: str, term: str, candidates: list[dict[str, object]]) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO itunes_search VALUES (?, ?, ?)",
                (country, term, json.dumps(candidates, ensure_ascii=False)),
            )

    def get_apple_search(self, storefront: str, term: str) -> list[dict[str, object]] | None:
        row = self.connection.execute(
            "SELECT result_json FROM apple_search WHERE storefront = ? AND term = ?",
            (storefront, term),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def put_apple_search(
        self, storefront: str, term: str, candidates: list[dict[str, object]]
    ) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO apple_search VALUES (?, ?, ?)",
                (storefront, term, json.dumps(candidates, ensure_ascii=False)),
            )

    def get_apple_lookup(
        self, storefront: str, song_id: str
    ) -> tuple[bool, dict[str, object] | None]:
        row = self.connection.execute(
            "SELECT result_json FROM apple_lookup WHERE storefront = ? AND song_id = ?",
            (storefront, song_id),
        ).fetchone()
        return (True, json.loads(row[0])) if row else (False, None)

    def put_apple_lookups(
        self, storefront: str, requested_ids: list[str], songs: list[dict[str, object]]
    ) -> None:
        found = {str(song["id"]): song for song in songs}
        with self.connection:
            self.connection.executemany(
                "INSERT OR REPLACE INTO apple_lookup VALUES (?, ?, ?)",
                (
                    (storefront, song_id, json.dumps(found.get(song_id), ensure_ascii=False))
                    for song_id in requested_ids
                ),
            )

    def close(self) -> None:
        self.connection.close()


def search_term(track: Track) -> str:
    artist = track.ugc_artist_name or " ".join(a.name for a in track.artists)
    return f"{artist} {track.title}".strip()


def prefetch_itunes(
    tracks: list[Track],
    storefront: str,
    cache_path: Path,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, list[dict[str, object]]], int, int]:
    """Cache public catalog candidates; this stage needs no Apple login."""
    cache = SearchCache(cache_path)
    candidates_by_track: dict[str, list[dict[str, object]]] = {}
    calls = 0
    hits = 0
    last_request: float | None = None
    try:
        with httpx.Client(timeout=20.0) as client:
            for index, track in enumerate(tracks, start=1):
                term = search_term(track)
                cached = cache.get(storefront, term)
                if cached is not None:
                    candidates = cached
                    hits += 1
                else:
                    if last_request is not None:
                        time.sleep(
                            max(0.0, ITUNES_INTERVAL_SECONDS - (time.monotonic() - last_request))
                        )
                    last_request = time.monotonic()
                    candidates = itunes.search_songs(client, storefront.upper(), term)
                    calls += 1
                    cache.put(storefront, term, candidates)
                candidates_by_track[track.ref.id] = candidates
                if progress:
                    progress(index, len(tracks))
    finally:
        cache.close()
    return candidates_by_track, calls, hits


def refresh_missing_content_ratings(
    candidate_lists: list[list[dict[str, object]]],
    cache: SearchCache,
    credentials: web.AppleWebCredentials,
    storefront: str,
    freshly_fetched: set[str] | None = None,
) -> dict[str, dict[str, object]]:
    """Backfill Apple contentRating for cached multi-candidate tracks."""
    skip = freshly_fetched or set()
    ids_to_refresh = list(
        dict.fromkeys(
            str(song["id"])
            for candidates in candidate_lists
            if len(candidates) >= 2
            for song in candidates
            if "content_rating" not in song and str(song["id"]) not in skip
        )
    )
    updated: dict[str, dict[str, object]] = {}
    last_lookup: float | None = None
    for start in range(0, len(ids_to_refresh), 300):
        if last_lookup is not None:
            time.sleep(max(0.0, APPLE_LOOKUP_INTERVAL_SECONDS - (time.monotonic() - last_lookup)))
        batch = ids_to_refresh[start : start + 300]
        last_lookup = time.monotonic()
        songs = web.lookup_songs(credentials, storefront, batch)
        cache.put_apple_lookups(storefront, batch, songs)
        updated.update({str(song["id"]): song for song in songs})
    return updated


def run_pilot(
    snapshot: Snapshot,
    playlist: Playlist,
    credentials: web.AppleWebCredentials,
    cache_path: Path,
    limit: int = 10,
    progress: Callable[[int, int], None] | None = None,
    *,
    preferences: MatchPreferences | None = None,
) -> dict[str, object]:
    """Search iTunes and validate candidates in one Apple catalog batch.

    Apple text search is deliberately deferred: the web player returned HTTP 429
    during the first live pilot. An unresolved track is never called absent.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    started = time.monotonic()
    storefront = web.probe(credentials).storefront
    tracks = unique_tracks(playlist, limit)
    itunes_candidates, itunes_calls, cache_hits = prefetch_itunes(
        tracks, storefront, cache_path, progress
    )

    candidate_ids = list(
        dict.fromkeys(
            str(candidate["id"])
            for candidates in itunes_candidates.values()
            for candidate in candidates
        )
    )
    cache = SearchCache(cache_path)
    try:
        validated = {}
        missing_ids = []
        for song_id in candidate_ids:
            cached, song = cache.get_apple_lookup(storefront, song_id)
            if cached:
                if song is not None:
                    validated[song_id] = song
            else:
                missing_ids.append(song_id)
        apple_lookup_calls = 0
        last_lookup: float | None = None
        for start in range(0, len(missing_ids), 300):
            if last_lookup is not None:
                time.sleep(
                    max(0.0, APPLE_LOOKUP_INTERVAL_SECONDS - (time.monotonic() - last_lookup))
                )
            batch = missing_ids[start : start + 300]
            last_lookup = time.monotonic()
            songs = web.lookup_songs(credentials, storefront, batch)
            cache.put_apple_lookups(storefront, batch, songs)
            validated.update({str(song["id"]): song for song in songs})
            apple_lookup_calls += 1
        if (preferences or DEFAULT_PREFERENCES).prefer_explicit:
            track_candidates = [
                [
                    validated[str(candidate["id"])]
                    for candidate in itunes_candidates[track.ref.id]
                    if str(candidate["id"]) in validated
                ]
                for track in tracks
            ]
            validated.update(
                refresh_missing_content_ratings(
                    track_candidates, cache, credentials, storefront, set(missing_ids)
                )
            )
    finally:
        cache.close()
    decisions = {}
    for track in tracks:
        candidates = [
            validated[str(candidate["id"])]
            for candidate in itunes_candidates[track.ref.id]
            if str(candidate["id"]) in validated
        ]
        decision = decide(track, candidates, preferences=preferences).as_dict()
        if not candidates:
            decision["status"] = "unresolved"
            decision["reason"] = "No iTunes candidate confirmed in Apple; text search deferred"
        decisions[track.ref.id] = decision

    statuses = Counter(item["status"] for item in decisions.values())
    return {
        "snapshot_source": snapshot.source,
        "snapshot_captured_at": snapshot.captured_at.isoformat(),
        "storefront": storefront,
        "playlist": {"id": playlist.ref.id, "name": playlist.name},
        "positions_sampled": min(limit, len(playlist.tracks)),
        "playlist_positions": [track.ref.id for track in playlist.tracks[:limit]],
        "unique_tracks": len(tracks),
        "itunes_calls": itunes_calls,
        "cache_hits": cache_hits,
        "apple_lookup_calls": apple_lookup_calls,
        "apple_search_calls": 0,
        "matching_version": 2,
        "elapsed_seconds": round(time.monotonic() - started, 1),
        "statuses": dict(statuses),
        "decisions": list(decisions.values()),
    }


def save_report(report: dict[str, object], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".match-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def render_report(report: dict[str, object]) -> str:
    """A short review view; the JSON file retains every scored candidate."""

    def cell(value: object) -> str:
        return str(value or "").replace("|", "\\|").replace("\n", " ")

    playlist = report["playlist"]
    assert isinstance(playlist, dict)
    decisions = {item["source"]["id"]: item for item in report["decisions"]}
    labels = {
        "found": "Найдено",
        "ambiguous": "Проверить вручную",
        "not_found": "Не найдено",
        "unsupported": "Нет в каталоге",
        "unresolved": "Нужен доп. поиск",
    }
    group_labels = {
        "liked_cyrillic": "Лайки · кириллица",
        "liked_latin": "Лайки · латиница",
        "user_upload": "Загрузка пользователя",
        "playlist_only": "Только плейлист",
    }
    sample_groups = report.get("sample_groups")
    has_groups = isinstance(sample_groups, dict)
    lines = [
        f"# Сопоставление: {playlist['name']}",
        "",
        (
            f"Регион Apple: `{report['storefront']}`. "
            f"Позиций: {report['positions_sampled']}; разных треков: {report['unique_tracks']}."
        ),
        (
            f"Время: {report['elapsed_seconds']} с. "
            f"iTunes: {report['itunes_calls']} запросов ({report['cache_hits']} из кэша); "
            f"Apple: {report['apple_lookup_calls']} пакетных проверок, "
            f"{report['apple_search_calls']} поисков."
        ),
    ]
    if report.get("rescored_offline"):
        lines.append("Оценка обновлена локально без новых запросов к Apple Music.")
    if has_groups:
        lines.append(
            "Диагностическая выборка с фиксированными группами; доли нельзя переносить на всю медиатеку."
        )
        group_statuses = {
            group: Counter(
                decisions[track_id]["status"]
                for track_id, assigned_group in sample_groups.items()
                if assigned_group == group
            )
            for group in group_labels
        }
        lines.extend(
            [
                "",
                "| Группа | Найдено | Проверить | Нужен доп. поиск |",
                "|---|---:|---:|---:|",
            ]
        )
        for group, label in group_labels.items():
            counts = group_statuses[group]
            lines.append(
                f"| {label} | {counts['found']} | {counts['ambiguous']} | {counts['unresolved']} |"
            )
    lines.extend(
        [
            "",
            "| № | "
            + ("Группа | " if has_groups else "")
            + "Исходный трек | Альбом Яндекса | Статус | Кандидат Apple | Альбом Apple | Балл |",
            "|---:|" + ("---|" if has_groups else "") + "---|---|---|---|---|---:|",
        ]
    )
    for position, track_id in enumerate(report["playlist_positions"], start=1):
        decision = decisions[track_id]
        source = decision["source"]
        chosen = decision["selected"]
        candidates = decision["candidates"]
        candidate = chosen or (
            candidates[0] if decision["status"] == "ambiguous" and candidates else None
        )
        source_name = f"{' / '.join(source['artists'])} — {source['title']}"
        if source.get("version"):
            source_name += f" ({source['version']})"
        rating = str(candidate.get("content_rating") or "").casefold() if candidate else ""
        rating_tag = " [E]" if rating == "explicit" else " [Clean]" if rating == "clean" else ""
        candidate_name = (
            f"{candidate['artist']} — {candidate['title']} (`{candidate['id']}`){rating_tag}"
            if candidate
            else ""
        )
        lines.append(
            f"| {position} | "
            + (f"{group_labels.get(sample_groups.get(track_id), '')} | " if has_groups else "")
            + f"{cell(source_name)} | {cell(source.get('album'))} "
            f"| {labels.get(decision['status'], decision['status'])} "
            f"| {cell(candidate_name)} | {cell(candidate['album'] if candidate else '')} "
            f"| {candidate['score'] if candidate else ''} |"
        )
    lines.extend(
        [
            "",
            (
                "«Нужен доп. поиск» означает, что iTunes не дал подтверждённого ID. "
                "Отсутствие песни в Apple не установлено."
            ),
            "Совпадения со статусом «Проверить вручную» не выбираются автоматически.",
            "",
        ]
    )
    return "\n".join(lines)


def save_report_markdown(report: dict[str, object], path: Path) -> None:
    path.write_text(render_report(report), encoding="utf-8")
