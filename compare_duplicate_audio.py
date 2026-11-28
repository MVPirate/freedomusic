"""Compare approved audio pairs on the server without writing to the database."""
import argparse
import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path


def fingerprint(path):
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
         "-f", "chromaprint", "-fp_format", "raw", "pipe:1"],
        capture_output=True, check=True, timeout=90,
    )
    raw = result.stdout
    if not raw or len(raw) % 4:
        raise ValueError("empty or invalid audio fingerprint")
    return [int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)]


def similarity(left, right):
    scores = []
    for offset in range(-60, 61):
        a, b = left[max(0, offset):], right[max(0, -offset):]
        count = min(len(a), len(b))
        if count >= 0.9 * max(len(left), len(right)):
            mismatched = sum((x ^ y).bit_count() for x, y in zip(a, b))
            scores.append((1 - mismatched / (32 * count), count / max(len(left), len(right))))
    return max(scores, default=(0, 0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--pair", type=int, nargs=2, action="append", required=True)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for old, keep in args.pair:
            row = {"duplicate_id": old, "keep_id": keep}
            try:
                paths = [
                    db.execute("SELECT file_path FROM tracks WHERE id = ? AND status = 'approved'", (track_id,))
                    .fetchone() for track_id in (old, keep)
                ]
                if any(not item or not item[0] for item in paths):
                    raise ValueError("approved audio record is missing")
                score, coverage = similarity(*(fingerprint(Path(item[0])) for item in paths))
                row.update(similarity=round(score, 4), coverage=round(coverage, 4))
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                row.update(error=type(error).__name__)
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
