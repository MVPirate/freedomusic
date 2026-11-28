"""Report recording duplicates and merge reviewed pairs in a SQLite copy."""

import argparse
import json
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
from pathlib import Path

from backend import artist_catalog as catalog
from backend.artist_catalog_store import AUTO_REVIEW_TOLERANCE_MS, artist_credit_keys, recording_title_key
from backend.display_title import display_title, title_content_markers

ARTISTS = {"friendly thug 52 ngg", "баста"}
LINKS = ("likes", "playlist_tracks", "artist_catalog_tracks", "yandex_recordings",
         "artist_import_items", "playlist_sync_tracks", "track_complaints", "yandex_import_submissions",
         "yandex_import_destinations")


def merge_duplicate(conn, duplicate_id: int, track_id: int) -> None:
    if duplicate_id == track_id:
        raise ValueError("Укажите два разных ID.")
    if conn.execute("SELECT 1 FROM complaint_audio WHERE track_id = ?", (duplicate_id,)).fetchone():
        raise ValueError("У дубля есть замена по жалобе. Сначала разберите жалобу.")
    ids = (duplicate_id, track_id)
    submission = conn.execute(
        "SELECT source_id FROM yandex_import_submissions WHERE track_id = ?", (duplicate_id,),
    ).fetchone()
    if submission:
        conn.execute("INSERT OR IGNORE INTO yandex_import_submissions VALUES (?, ?)", (track_id, submission[0]))
        if conn.execute("SELECT source_id FROM yandex_import_submissions WHERE track_id = ?", (track_id,)).fetchone()[0] != submission[0]:
            raise ValueError("У записей разные заявки Яндекс Музыки. Сначала проверьте их привязки.")
        conn.execute("""
            INSERT INTO yandex_import_destinations (track_id, user_id, destination, position)
            SELECT ?, user_id, destination, position FROM yandex_import_destinations WHERE track_id = ?
            ON CONFLICT (track_id, user_id, destination) DO UPDATE SET
                position = MIN(yandex_import_destinations.position, excluded.position)
        """, (track_id, duplicate_id))
    conn.execute("""
        DELETE FROM likes WHERE track_id IN (?, ?) AND EXISTS (
            SELECT 1 FROM likes other WHERE other.track_id IN (?, ?) AND other.user_id = likes.user_id
              AND (other.position, other.rowid) < (likes.position, likes.rowid)
        )
    """, (*ids, *ids))
    conn.execute("UPDATE likes SET track_id = ? WHERE track_id = ?", (track_id, duplicate_id))
    conn.execute("""
        UPDATE telegram_topics SET rev = rev + 1, run_after = CURRENT_TIMESTAMP
        WHERE playlist_id IN (SELECT playlist_id FROM playlist_tracks WHERE track_id IN (?, ?))
    """, ids)
    conn.execute("""
        DELETE FROM playlist_tracks WHERE track_id IN (?, ?) AND EXISTS (
            SELECT 1 FROM playlist_tracks other WHERE other.track_id IN (?, ?)
              AND other.playlist_id = playlist_tracks.playlist_id
              AND (
                  other.position < playlist_tracks.position OR (
                      other.position = playlist_tracks.position
                      AND (COALESCE(other.added_at, ''), other.id) >
                          (COALESCE(playlist_tracks.added_at, ''), playlist_tracks.id)
                  )
              )
        )
    """, (*ids, *ids))
    for table in ("playlist_tracks", "playlist_sync_tracks", "artist_catalog_tracks",
                  "artist_import_items", "yandex_recordings"):
        conn.execute(f"UPDATE {table} SET track_id = ? WHERE track_id = ?", (track_id, duplicate_id))
    conn.execute("""
        UPDATE track_complaints SET resolved_at = CURRENT_TIMESTAMP, resolution = 'duplicate'
        WHERE track_id = ? AND resolved_at IS NULL AND EXISTS (
            SELECT 1 FROM track_complaints keep WHERE keep.track_id = ?
            AND keep.user_id = track_complaints.user_id AND keep.resolved_at IS NULL
        )
    """, ids)
    conn.execute("UPDATE track_complaints SET track_id = ? WHERE track_id = ?", (track_id, duplicate_id))
    for row in conn.execute("""
        SELECT m.playlist_id, m.track_ids FROM playlist_market_previews m
        WHERE EXISTS (SELECT 1 FROM json_each(m.track_ids) WHERE value = ?)
    """, (duplicate_id,)).fetchall():
        ids_after = dict.fromkeys(track_id if value == duplicate_id else value for value in json.loads(row["track_ids"]))
        conn.execute("UPDATE playlist_market_previews SET track_ids = ? WHERE playlist_id = ?",
                     (json.dumps(list(ids_after)), row["playlist_id"]))
    conn.execute("""
        UPDATE tracks SET complaint_count = (
            SELECT COUNT(*) FROM track_complaints WHERE track_id = ? AND resolved_at IS NULL
        ) WHERE id = ?
    """, (track_id, track_id))
    conn.execute("DELETE FROM tracks WHERE id = ?", (duplicate_id,))


def duplicate_groups(conn):
    bindings = catalog.load_bindings(conn)
    groups = defaultdict(list)
    for row in conn.execute("SELECT * FROM tracks WHERE status = 'approved' ORDER BY id"):
        credits = {"баста" if credit == "basta" else credit
                   for credit in artist_credit_keys(row["artist"], bindings)}
        if credits & ARTISTS:
            groups[(frozenset(credits), recording_title_key(row["title"]))].append(row)
    return groups.values()


def compatible(left, right):
    # Identical bytes are sufficient even for old records with no duration.
    if left["file_hash"] and left["file_hash"] == right["file_hash"]:
        return True
    return bool(left["duration"] and right["duration"] and
                abs(left["duration"] - right["duration"]) * 1000 <= AUTO_REVIEW_TOLERANCE_MS)


def report(conn, duplicate, keep):
    remove_id = duplicate["id"]
    return {
        "duplicate_id": remove_id,
        "keep_id": keep["id"],
        "artist": keep["artist"],
        "titles": [duplicate["title"], keep["title"]],
        "durations_s": [duplicate["duration"], keep["duration"]],
        "file_hash_matches": bool(keep["file_hash"] and keep["file_hash"] == duplicate["file_hash"]),
        "yandex_ids": {
            row["id"]: [value[0] for value in conn.execute(
                "SELECT source_id FROM yandex_recordings WHERE track_id = ? ORDER BY source_id", (row["id"],)
            )] for row in (duplicate, keep)
        },
        "links_to_move": {
            table: conn.execute(f"SELECT COUNT(*) FROM {table} WHERE track_id = ?", (remove_id,)).fetchone()[0]
            for table in LINKS
        },
        "yandex_release_links": conn.execute("""
            SELECT COUNT(*) FROM yandex_recording_releases rel
            JOIN yandex_recordings rec USING (source_id) WHERE rec.track_id = ?
        """, (remove_id,)).fetchone()[0],
        "overlapping_links": {
            table: conn.execute(f"""
                SELECT COUNT(*) FROM {table} AS source
                WHERE source.track_id = ? AND EXISTS (
                    SELECT 1 FROM {table} AS target WHERE target.track_id = ?
                    AND target.{scope} = source.{scope}
                )
            """, (remove_id, keep["id"])).fetchone()[0]
            for table, scope in (("likes", "user_id"), ("playlist_tracks", "playlist_id"))
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Path to an existing SQLite database")
    parser.add_argument("--pair", metavar=("DUPLICATE_ID", "KEEP_ID"), type=int, nargs=2, action="append")
    parser.add_argument("--apply", action="store_true", help="Apply explicitly reviewed pairs")
    args = parser.parse_args(argv)
    if args.apply and not args.pair:
        parser.error("--apply requires one or more reviewed --pair DUPLICATE_ID KEEP_ID")
    if args.pair:
        old_ids = [old for old, _ in args.pair]
        if len(old_ids) != len(set(old_ids)) or set(old_ids) & {keep for _, keep in args.pair}:
            parser.error("Each duplicate must have one destination. The destination must remain in the catalog.")
    with closing(catalog.connect(args.db, args.apply)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if args.apply else "BEGIN")
        groups = list(duplicate_groups(conn))
        pairs = {}
        for group in groups:
            for left, right in combinations(group, 2):
                if compatible(left, right):
                    pairs[(left["id"], right["id"])] = (left, right)
        if args.pair:
            selected = []
            for old, keep in args.pair:
                forward = pairs.get((old, keep))
                backward = pairs.get((keep, old))
                if forward or backward:
                    selected.append(forward or backward[::-1])
                elif (conn.execute("SELECT 1 FROM tracks WHERE id = ?", (keep,)).fetchone()
                      and not conn.execute("SELECT 1 FROM tracks WHERE id = ?", (old,)).fetchone()):
                    print(json.dumps({"duplicate_id": old, "keep_id": keep, "status": "duplicate_missing"}))
                else:
                    raise ValueError(f"Pair {old} -> {keep} did not pass the recording checks.")
        else:
            selected = []
            linked = {row[0] for row in conn.execute("SELECT DISTINCT track_id FROM yandex_recordings")}
            for older, newer in pairs.values():
                selected.append((older, newer) if newer["id"] in linked and older["id"] not in linked
                                else (newer, older))
        for duplicate, keep in selected:
            print(json.dumps(report(conn, duplicate, keep), ensure_ascii=True))
        if not args.apply and not args.pair:
            changes = Counter()
            markers = Counter()
            for row in conn.execute("SELECT title FROM tracks"):
                raw = row["title"]
                display = display_title(raw)
                markers.update(title_content_markers(raw))
                if display != raw:
                    changes[(raw, display)] += 1
            print(json.dumps({
                "candidate_pairs": len(selected),
                "title_markers": dict(markers.most_common()),
                "title_examples": [{"raw": raw, "display": display, "count": count}
                                   for (raw, display), count in changes.most_common(30)],
                "titles_changed": sum(changes.values()),
            }, ensure_ascii=True))
        if args.apply:
            for duplicate, keep in selected:
                if not keep["file_path"] or not Path(keep["file_path"]).is_file():
                    raise ValueError(f"Missing audio for destination track #{keep['id']}.")
                merge_duplicate(conn, duplicate["id"], keep["id"])
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Database contains invalid references. The merge was rolled back.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
