"""Inspect a completed transfer's missed-song CSV using only saved local data."""

import argparse
import csv
import json
import sqlite3
from collections import Counter
from pathlib import Path

from music_transfer.pipeline.export import load_snapshot
from music_transfer.pipeline.matching import decide, latin_key
from music_transfer.pipeline.pilot import search_term


def same_recording(left, right) -> bool:
    if left.isrc and right.isrc and left.isrc.casefold() == right.isrc.casefold():
        return True
    return (
        latin_key(left.title) == latin_key(right.title)
        and latin_key(left.artist) == latin_key(right.artist)
        and left.duration_ms is not None
        and right.duration_ms is not None
        and abs(left.duration_ms - right.duration_ms) <= 3_000
    )


def classify(status, candidates, decision) -> str:
    if status == "submitted":
        return "verify_submission"
    if not candidates:
        return "retry_search"
    if decision.status == "unresolved":
        return "retry_search"
    if decision.reason == "Source version is not confirmed":
        return "review_version"
    if decision.reason == "Duration differs by over 15 seconds":
        return "review_duration"
    if decision.status == "ambiguous" and decision.candidates:
        best = decision.candidates[0]
        near = [candidate for candidate in decision.candidates if best.score - candidate.score < 10]
        if best.score >= 85 and all(same_recording(best, other) for other in near[1:]):
            return "review_equivalent_editions"
        return "review_distinct_candidates"
    return "review_other"


def analyze(
    snapshot_path: Path, missed_path: Path, cache_path: Path, output: Path, storefront: str
) -> Counter:
    snapshot = load_snapshot(snapshot_path)
    tracks = {track.ref.id: track for track in snapshot.liked_tracks}
    with missed_path.open(encoding="utf-8-sig", newline="") as stream:
        missed = list(csv.DictReader(stream))
    missing_ids = [row["yandex_id"] for row in missed if row["yandex_id"] not in tracks]
    if missing_ids:
        raise ValueError(f"CSV does not belong to this snapshot: {len(missing_ids)} unknown IDs")

    cache = sqlite3.connect(f"file:{cache_path.as_posix()}?mode=ro", uri=True)
    cache.row_factory = sqlite3.Row
    counts: Counter[str] = Counter()
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with output.open("w", encoding="utf-8-sig", newline="") as stream:
            columns = [
                "yandex_id", "status", "group", "artist", "title", "album", "version",
                "duration_ms", "user_upload", "itunes_count", "apple_candidate_count",
                "top_apple_id", "top_artist", "top_title", "top_album", "top_duration_ms",
                "top_score", "top_url", "second_apple_id", "second_artist",
                "second_title", "second_score", "reason",
            ]
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            for row in missed:
                track = tracks[row["yandex_id"]]
                result = cache.execute(
                    "SELECT result_json FROM itunes_search WHERE country = ? AND term = ?",
                    (storefront, search_term(track)),
                ).fetchone()
                itunes = json.loads(result["result_json"]) if result else []
                candidates = []
                for item in itunes:
                    lookup = cache.execute(
                        "SELECT result_json FROM apple_lookup WHERE storefront = ? AND song_id = ?",
                        (storefront, str(item["id"])),
                    ).fetchone()
                    if lookup and lookup["result_json"] != "null":
                        candidates.append(json.loads(lookup["result_json"]))
                decision = decide(track, candidates)
                group = classify(row["status"], candidates, decision)
                counts[group] += 1
                best = decision.candidates[0] if decision.candidates else None
                second = decision.candidates[1] if len(decision.candidates) > 1 else None
                writer.writerow(
                    {
                        "yandex_id": track.ref.id,
                        "status": row["status"],
                        "group": group,
                        "artist": track.ugc_artist_name or ", ".join(a.name for a in track.artists),
                        "title": track.title,
                        "album": track.album_title or "",
                        "version": track.version or "",
                        "duration_ms": track.duration_ms or "",
                        "user_upload": track.is_user_uploaded is True,
                        "itunes_count": len(itunes),
                        "apple_candidate_count": len(candidates),
                        "top_apple_id": best.id if best else "",
                        "top_artist": best.artist if best else "",
                        "top_title": best.title if best else "",
                        "top_album": best.album if best else "",
                        "top_duration_ms": best.duration_ms if best else "",
                        "top_score": best.score if best else "",
                        "top_url": best.url if best else "",
                        "second_apple_id": second.id if second else "",
                        "second_artist": second.artist if second else "",
                        "second_title": second.title if second else "",
                        "second_score": second.score if second else "",
                        "reason": row["reason"],
                    }
                )
    finally:
        cache.close()
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--missed", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=Path("data/search-cache.sqlite"))
    parser.add_argument("--storefront", default="kg", help="Apple storefront of the transfer")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    summary = analyze(args.snapshot, args.missed, args.cache, args.output, args.storefront)
    print(f"Analyzed {sum(summary.values())} tracks. Report: {args.output.resolve()}")
    for group, count in summary.most_common():
        print(f"{group}: {count}")
