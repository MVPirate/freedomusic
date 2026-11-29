"""Read-only coverage report for a Yandex Music playlist or a fixed list of its track IDs."""

import argparse
import json
import os
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from backend.artist_catalog import cover_url
from backend.artist_catalog_store import CATALOG_DB_PATH, RECORDING_COVER_SQL


def read_playlist_input(url: str) -> tuple[list[str], int]:
    from yandex_music import Client
    from backend.parser import _fetch_yandex_sync_playlist, get_yandex_client, yandex_sync_url

    client = get_yandex_client() if os.getenv("YANDEX_TOKEN", "").strip() else Client()
    playlist = _fetch_yandex_sync_playlist(client, yandex_sync_url(url))
    tracks = playlist.tracks or []
    ids = []
    for item in tracks:
        track_id = (getattr(item, "id", None) or getattr(item, "track_id", None)
                    or getattr(getattr(item, "track", None), "id", None))
        if track_id is not None:
            ids.append(str(track_id))
    original_count = max(len(tracks), getattr(playlist, "track_count", None) or 0)
    return ids, original_count


def measure(db: sqlite3.Connection, track_ids: list[str], input_count: int) -> dict:
    ids = list(dict.fromkeys(track_ids))
    db.row_factory = sqlite3.Row
    counts = Counter()
    sources = Counter()
    rows = []
    for source_id in ids:
        recording = db.execute(f"""
            SELECT {RECORDING_COVER_SQL} AS cover_url, t.id, t.file_path, t.status, t.source
            FROM yandex_recordings r
            LEFT JOIN tracks t ON t.id = r.track_id
            WHERE r.source_id = ?
        """, (source_id,)).fetchone()
        row = recording
        if not row or row["status"] != "approved":
            submission = db.execute(f"""
                SELECT {RECORDING_COVER_SQL} AS cover_url, t.id, t.file_path, t.status, t.source
                FROM yandex_import_submissions s
                JOIN tracks t ON t.id = s.track_id
                JOIN yandex_recordings r ON r.source_id = s.source_id
                WHERE s.source_id = ?
                ORDER BY CASE t.status WHEN 'approved' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, t.id DESC
                LIMIT 1
            """, (source_id,)).fetchone()
            if submission:
                row = submission
        has_audio = bool(row and row["file_path"] and Path(row["file_path"]).is_file())
        if row and row["status"] == "approved":
            status = "published" if has_audio else "published_missing_file"
        elif row and row["status"] == "pending":
            status = "pending_with_audio" if has_audio else "pending_missing_audio"
        elif row and row["status"] == "rejected":
            status = "rejected"
        else:
            status = "not_imported"
        official_artwork = bool(row and cover_url(row["cover_url"]))
        counts[status] += 1
        if status == "published":
            sources[row["source"] or "unknown"] += 1
            counts["published_with_yandex_cover"] += int(official_artwork)
        rows.append({"yandex_id": source_id, "track_id": row["id"] if row else None, "status": status,
                     "source": row["source"] if row else None, "yandex_cover_present": official_artwork})

    unidentified = input_count - len(track_ids)
    unresolved = len(ids) + unidentified - counts["published"]
    return {"input_positions": input_count, "unique_yandex_ids": len(ids),
            "catalog_last_track_id": db.execute("SELECT COALESCE(MAX(id), 0) FROM tracks").fetchone()[0],
            "duplicate_positions": len(track_ids) - len(ids), "positions_without_id": unidentified,
            "unresolved": unresolved, "results": dict(counts), "published_by_source": dict(sources),
            "coverage_target_met": len(ids) >= 1000 and unidentified == 0 and unresolved * 50 <= len(ids),
            "tracks": rows}


def compare_baseline(report: dict, baseline: dict) -> dict:
    if not isinstance(baseline, dict):
        raise ValueError("Исходный отчёт должен быть объектом JSON.")
    before = baseline.get("tracks")
    catalog_last_track_id = baseline.get("catalog_last_track_id")
    if not isinstance(before, list) or type(catalog_last_track_id) is not int:
        raise ValueError("Запиши исходный отчёт текущей версией команды с --details до запуска импорта.")
    before_by_id = {row["yandex_id"]: row["status"] for row in before}
    after_by_id = {row["yandex_id"]: row for row in report["tracks"]}
    if (before_by_id.keys() != after_by_id.keys()
            or baseline.get("input_positions") != report["input_positions"]
            or baseline.get("positions_without_id") != report["positions_without_id"]
            or baseline.get("duplicate_positions") != report["duplicate_positions"]):
        raise ValueError("Исходный и итоговый отчёты должны относиться к одному снимку плейлиста.")

    new_tracks = [row for source_id, row in after_by_id.items() if before_by_id[source_id] == "not_imported"]
    reused = [row for row in new_tracks if row["track_id"] is not None and row["track_id"] <= catalog_last_track_id]
    new_tracks = [row for row in new_tracks if row["track_id"] is None or row["track_id"] > catalog_last_track_id]
    published = [row for row in new_tracks if row["status"] == "published"]
    unresolved = len(new_tracks) - len(published)
    return {"new_tracks": len(new_tracks), "preexisting_tracks": len(after_by_id) - len(new_tracks),
            "linked_to_existing_catalog": len(reused),
            "new_published": len(published), "new_unresolved": unresolved,
            "new_published_without_yandex_cover": sum(not row["yandex_cover_present"] for row in published),
            "new_coverage_target_met": (len(new_tracks) >= 1000 and report["positions_without_id"] == 0
                                        and unresolved * 50 <= len(new_tracks))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument("--playlist", help="Yandex Music playlist URL")
    origin.add_argument("--ids-file", type=Path, help="Fixed snapshot with one Yandex track ID per line")
    parser.add_argument("--db", type=Path, default=CATALOG_DB_PATH)
    parser.add_argument("--details", action="store_true", help="Include one row per track in the JSON report")
    parser.add_argument("--baseline", type=Path, help="Compare against a pre-import report saved with --details")
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error(f"Database not found: {args.db}")
    if args.ids_file:
        ids = [line.strip() for line in args.ids_file.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        input_count = len(ids)
    else:
        ids, input_count = read_playlist_input(args.playlist)
    if any(not value.isascii() or not value.isdigit() for value in ids):
        parser.error("All Yandex track IDs must be decimal numbers")
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        result = measure(db, ids, input_count)
    if args.baseline:
        try:
            baseline = json.loads(args.baseline.read_text(encoding="utf-8-sig"))
            result["comparison"] = compare_baseline(result, baseline)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            parser.error(f"Не удалось сравнить исходный отчёт: {exc}")
    if not args.details:
        del result["tracks"]
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
