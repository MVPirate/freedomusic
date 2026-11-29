"""Persistent candidates for the administrator's Yandex catalog import."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from mutagen.mp3 import MP3, error as MP3Error

from backend.track_duplicates import merge_duplicate
from backend import artist_catalog as catalog, database as db
from backend.artist_catalog_store import (
    APPROVED_RECORDING_SQL, AUTO_REVIEW_TOLERANCE_MS, BIND_RECORDING_SQL, RECORDING_COVER_SQL,
    ArtistImportMatch, artist_credit_keys,
    metadata_key, recording_title_key, requires_exact_metadata, split_artist_credits,
)
from backend.config import ADMIN_ID
from backend.downloader import (
    check_soundcloud_metadata, download_track_smart, fix_audio_tags, is_soundcloud_url,
)
from backend.hitmo_parser import check_hitmo_metadata, download_from_hitmo, duration_ok
from backend.parser import get_yandex_client
from backend import fkcensor
from backend.import_runtime import catalog_state, transient

logger = logging.getLogger(__name__)
STAGING_DIR = Path(__file__).resolve().parent.parent / "uploads" / "artist-import"
LEASE_SECONDS = 15 * 60
MAX_AUDIO_BYTES = 49 * 1024 * 1024
REFILTER_CONDITIONS = """
    batch_id = ? AND state = 'found' AND auto_review = 1 AND compare_existing = 0
    AND album_request_id IS NULL AND issue IN ('duration_difference', 'unconfirmed_metadata')
    AND audio_source IN ('SoundCloud', 'Hitmo') AND file_path IS NOT NULL
    AND duration_ms > 0 AND audio_duration_ms > 0 AND ABS(audio_duration_ms - duration_ms) <= ?
"""


@dataclass
class ImportPlan:
    artist_id: str
    source_name: str
    local_name: str
    releases: list[catalog.Release]
    tracks: dict[str, tuple[catalog.CatalogTrack, str | None]]
    covers: dict
    revision: int | None


def read_plan(artist_id: str, requested_name: str = "") -> ImportPlan:
    source = catalog.CatalogSource(get_yandex_client(), delay=0.35)
    name, releases = source.discography(artist_id)
    tracks: dict[str, tuple[catalog.CatalogTrack, str | None]] = {}
    for release in releases:
        for track in release.tracks:
            tracks.setdefault(track.id, (track, release.title))
    for track in source.artist_tracks(artist_id):
        tracks.setdefault(track.id, (track, None))
    if not tracks:
        raise ValueError("Яндекс Музыка вернула пустой каталог.")

    with closing(catalog.connect(Path(db.DB_PATH), False)) as conn:
        bindings = catalog.load_bindings(conn)
        known = next((row for row in bindings.values() if row["yandex_artist_id"] == artist_id), None)
        local_name = requested_name or (known["artist_name"] if known else name)
        key = metadata_key(local_name)
        if known and key != known["artist_key"]:
            raise ValueError(f"Артист уже связан со страницей «{known['artist_name']}».")
        if key in bindings and bindings[key]["yandex_artist_id"] != artist_id:
            raise ValueError("У этой страницы уже есть другой ID Яндекс Музыки. Укажите другую страницу через |.")
        if known and not releases and conn.execute(
            "SELECT 1 FROM artist_catalog_albums WHERE artist_key = ? LIMIT 1", (key,),
        ).fetchone():
            raise ValueError("Ранее непустая дискография вернулась пустой.")
        images = catalog.cached_covers(conn, key, known)
    return ImportPlan(artist_id, name, local_name, releases, tracks,
                      catalog.collect_covers(source, releases, images), known["updated_at"] if known else None)


def _reuse_source_recording(conn: sqlite3.Connection, source_id: str, track_id: int) -> list[str]:
    conn.execute("INSERT OR IGNORE INTO yandex_recordings(source_id) VALUES (?)", (source_id,))
    if not conn.execute(BIND_RECORDING_SQL, (track_id, source_id, track_id)).rowcount:
        raise ValueError("ID Яндекс Музыки уже связан с другой записью.")
    active = """source_id = ? AND compare_existing = 0 AND auto_review = 0
                AND (state IN ('queued', 'searching', 'missing')
                     OR (state IN ('found', 'rejected') AND album_request_id IS NULL))"""
    files = [row["file_path"] for row in conn.execute(
        f"SELECT file_path FROM artist_import_items WHERE {active} AND file_path IS NOT NULL", (source_id,),
    )]
    conn.execute(
        f"""UPDATE artist_import_items SET state = 'existing', track_id = ?, attempt = attempt + 1,
                   file_path = NULL, lease_until = 0, issue = NULL
            WHERE {active}""", (track_id, source_id),
    )
    return files


def enqueue_plan(plan: ImportPlan, *, auto_review: bool = False) -> int:
    key = metadata_key(plan.local_name)
    unused_files = []
    with closing(catalog.connect(Path(db.DB_PATH), True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            """SELECT artist_key, yandex_artist_id, updated_at FROM artist_catalog_bindings
               WHERE artist_key = ? OR yandex_artist_id = ?""", (key, plan.artist_id),
        ).fetchall()
        expected = [] if plan.revision is None else [(key, plan.artist_id, plan.revision)]
        if [tuple(row) for row in current] != expected:
            raise ValueError("Каталог успел обновиться. Повторите команду.")
        local = catalog.LocalTracks(conn, plan.local_name, catalog.load_bindings(conn))
        loose = [track for track, album in plan.tracks.values() if album is None]
        extras = catalog.Release("", "", None, None, None, loose)
        matches = catalog.inspect_releases(local, plan.artist_id, [*plan.releases, extras])
        matched_ids = {track.id: local_id for rows in matches.values()
                       for track, local_id, _ in rows if local_id is not None}
        catalog.save_recording_metadata(conn, (track for track, _ in plan.tracks.values()), plan.releases)
        catalog.save_catalog(conn, key, plan.local_name, plan.artist_id, plan.source_name,
                             plan.releases, matches, plan.covers, time.time_ns())
        conn.execute("INSERT OR IGNORE INTO artist_import_batches(artist_key) VALUES (?)", (key,))
        batch_id = conn.execute("SELECT id FROM artist_import_batches WHERE artist_key = ?", (key,)).fetchone()["id"]
        rows = []
        for track, album in plan.tracks.values():
            credit = ", ".join(plan.local_name if person_id == plan.artist_id else name
                               for person_id, name in track.credits)
            credited = any(person_id == plan.artist_id for person_id, _ in track.credits)
            local_id = matched_ids.get(track.id)
            rows.append((batch_id, track.id, credit, track.display_title, track.duration_ms, album, credited,
                         "existing" if local_id and not auto_review else "queued", local_id, auto_review))
        conn.executemany(
            """INSERT INTO artist_import_items
                   (batch_id, source_id, artist, title, duration_ms, release_title, credited, state, track_id, auto_review)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(batch_id, source_id) WHERE album_request_id IS NULL DO UPDATE SET
                   state = excluded.state, track_id = excluded.track_id,
                   artist = excluded.artist, title = excluded.title, duration_ms = excluded.duration_ms,
                   release_title = excluded.release_title, credited = excluded.credited,
                   auto_review = excluded.auto_review, issue = NULL, hitmo_only = 0
               WHERE artist_import_items.compare_existing = 0
                   AND (
                     (excluded.auto_review = 1 AND artist_import_items.auto_approved = 0
                      AND artist_import_items.state IN ('queued','existing','missing','approved'))
                     OR (excluded.auto_review = 0 AND artist_import_items.auto_review = 0
                         AND artist_import_items.state IN ('queued','existing','missing','separate')
                         AND (excluded.track_id IS NOT NULL OR artist_import_items.state IN ('existing','separate')))
                   )""", rows,
        )
        for source_id, track_id in matched_ids.items():
            unused_files.extend(_reuse_source_recording(conn, source_id, track_id))
    for path in unused_files:
        remove_staged(path)
    return batch_id


async def batches(limit: int = 15) -> list[dict]:
    async with db.get_db() as conn, conn.execute(
        """SELECT b.id, a.artist_name FROM artist_import_batches b
           JOIN artist_catalog_bindings a USING(artist_key) ORDER BY b.id DESC LIMIT ?""", (limit,),
    ) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def status(batch_id: int) -> tuple[dict, dict] | None:
    async with db.get_db() as conn:
        async with conn.execute(
            """SELECT b.*, a.artist_name FROM artist_import_batches b JOIN artist_catalog_bindings a USING(artist_key)
               WHERE b.id = ?""", (batch_id,),
        ) as cursor:
            batch = await cursor.fetchone()
        if batch is None:
            return None
        async with conn.execute(
            "SELECT state, COUNT(*) FROM artist_import_items WHERE batch_id = ? GROUP BY state", (batch_id,),
        ) as cursor:
            counts = dict(await cursor.fetchall())
        async with conn.execute(
            """SELECT COUNT(*) FROM artist_import_items i WHERE i.batch_id = ? AND i.state = 'queued'
                AND i.album_request_id IS NULL AND i.compare_existing = 0
               AND EXISTS (
                   SELECT 1 FROM artist_import_items other
                   WHERE other.source_id = i.source_id AND other.batch_id != i.batch_id AND other.state = 'found'
                     AND other.album_request_id IS NULL
               )""", (batch_id,),
        ) as cursor:
            waiting = (await cursor.fetchone())[0]
        async with conn.execute(
            "SELECT COUNT(*) FROM artist_import_items WHERE batch_id = ? AND auto_approved = 1", (batch_id,),
        ) as cursor:
            automatic = (await cursor.fetchone())[0]
        async with conn.execute(
            f"SELECT COUNT(*) FROM artist_import_items WHERE {REFILTER_CONDITIONS}",
            (batch_id, AUTO_REVIEW_TOLERANCE_MS),
        ) as cursor:
            refilterable = (await cursor.fetchone())[0]
        return dict(batch, waiting_for_review=waiting, auto_approved=automatic, refilterable=refilterable), counts


async def control_batch(batch_id: int, action: str) -> None:
    async with db.get_db() as conn:
        if action == "retry":
            await conn.execute(
                """UPDATE artist_import_items SET state = 'queued', attempt = attempt + 1, issue = NULL
                   WHERE batch_id = ? AND state = 'missing' AND album_request_id IS NULL""", (batch_id,),
            )
        else:
            await conn.execute("UPDATE artist_import_batches SET paused = ? WHERE id = ?", (action == "pause", batch_id))
        await conn.commit()


async def next_review(batch_id: int, state: str, after: int = 0) -> dict | None:
    async with db.get_db() as conn, conn.execute(
        """SELECT * FROM artist_import_items WHERE batch_id = ? AND state = ? AND id > ?
           ORDER BY id LIMIT 1""", (batch_id, state, after),
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_item(item_id: int) -> dict | None:
    async with db.get_db() as conn, conn.execute(
        "SELECT * FROM artist_import_items WHERE id = ?", (item_id,),
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_alternative(item_id: int) -> dict | None:
    async with db.get_db() as conn, conn.execute(
        "SELECT * FROM artist_import_alternatives WHERE item_id = ?", (item_id,),
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def claim() -> dict | None:
    now = int(time.time())
    async with db.get_db() as conn, conn.execute(
        """UPDATE artist_import_items SET state = 'searching', attempt = attempt + 1, lease_until = ?
           WHERE id = (
               SELECT i.id FROM artist_import_items i JOIN artist_import_batches b ON b.id = i.batch_id
               WHERE (b.paused = 0 OR i.album_request_id IS NOT NULL)
                 AND (i.state = 'queued' OR (i.state = 'searching' AND i.lease_until <= ?))
                 AND (i.album_request_id IS NOT NULL OR i.compare_existing = 1 OR NOT EXISTS (
                     SELECT 1 FROM artist_import_items other
                     WHERE other.source_id = i.source_id AND other.batch_id != i.batch_id
                       AND other.album_request_id IS NULL
                       AND (other.state = 'found' OR (other.state = 'searching' AND other.lease_until > ?))
                 ))
               ORDER BY i.id LIMIT 1
           ) RETURNING *""", (now + LEASE_SECONDS, now, now),
    ) as cursor:
        row = await cursor.fetchone()
        await cursor.fetchall()
        await conn.commit()
        return dict(row) if row else None


def staged_path(item_id: int) -> Path:
    parent = STAGING_DIR / f"{item_id}-{uuid4().hex}"
    parent.mkdir(parents=True)
    return parent / "audio.mp3"


def remove_staged(path: str | Path | None) -> None:
    if not path:
        return
    file = Path(path)
    if file.parent.parent != STAGING_DIR or file.name != "audio.mp3":
        return
    try:
        file.unlink(missing_ok=True)
        file.parent.rmdir()
    except OSError as exc:
        logger.warning("Не удалось очистить временный файл %s: %s", file, exc)


@dataclass
class AudioCandidate:
    path: str
    source: str
    url: str | None
    bitrate: int
    duration: int
    duration_ms: int | None = None


def prepare_audio(path: Path, item: dict, source: str, url=None) -> AudioCandidate:
    if path.stat().st_size > MAX_AUDIO_BYTES:
        raise ValueError("Файл превышает лимит отправки полного трека через Telegram.")
    try:
        info = MP3(path).info
    except Exception as exc:
        raise ValueError("Файл не удалось прочитать как MP3.") from exc
    duration = round(info.length)
    if duration <= 0:
        raise ValueError("В MP3 не удалось измерить длительность.")
    fix_audio_tags(str(path), item["artist"], item["title"])
    return AudioCandidate(str(path), source, url, info.bitrate // 1000, duration, round(info.length * 1000))


async def save_search_result(item: dict, audio: AudioCandidate | None, issue=None,
                             alternative: AudioCandidate | None = None) -> bool:
    async with db.get_db() as conn, conn.execute(
        """UPDATE artist_import_items SET state = ?, file_path = ?, audio_source = ?, source_url = ?,
                  bitrate = ?, duration = ?, audio_duration_ms = ?, issue = ?, lease_until = 0
           WHERE id = ? AND attempt = ? AND state = 'searching'""",
        ("found" if audio else "unavailable" if item.get("album_request_id") else "missing",
         audio.path if audio else None, audio.source if audio else None,
         audio.url if audio else None, audio.bitrate if audio else None, audio.duration if audio else None,
         audio.duration_ms if audio else None, issue, item["id"], item["attempt"]),
    ) as cursor:
        if cursor.rowcount and alternative:
            await conn.execute(
                """INSERT INTO artist_import_alternatives VALUES (?, ?, ?, ?, ?, ?)""",
                (item["id"], alternative.path, alternative.url, alternative.bitrate, alternative.duration,
                 alternative.duration_ms),
            )
        await conn.commit()
        return bool(cursor.rowcount)


async def postpone_search(item, issue):
    async with db.get_db() as conn:
        await conn.execute(
            """UPDATE artist_import_items SET lease_until = ?, issue = ?
               WHERE id = ? AND attempt = ? AND state = 'searching'""",
            (int(time.time()) + (120 if "cooldown" in issue or "http_4" in issue else 30),
             issue, item["id"], item["attempt"]),
        )
        await conn.commit()


async def search_audio(item: dict) -> None:
    state = catalog_state()
    scope = f"recording:{item['source_id']}"
    token = state.claim(scope)
    if token is None:
        await postpone_search(item, "recording_busy")
        return
    try:
        await _search_audio(item)
    finally:
        state.release(scope, token)


async def _search_audio(item: dict) -> None:
    destination = staged_path(item["id"])
    alternate_path = None
    keep = False
    try:
        seconds = round((item["duration_ms"] or 0) / 1000)
        mode = item["auto_review"] and not item["album_request_id"] and not item["compare_existing"]
        title = recording_title_key(item["title"]) if mode else item["title"]
        match = ArtistImportMatch(item["artist"], title, item["duration_ms"]) if mode else None
        match_options = {"candidate_match": match} if match else {}
        replacement_issue = None
        replacement = False
        if item["hitmo_only"]:
            path, error, url = await download_from_hitmo(
                item["artist"], title, destination.parent, seconds, prefer_uncensored=True,
                embed_provider_cover=False, **match_options,
            )
        else:
            path, replacement_issue, url = await fkcensor.download_replacement(
                item["source_id"], item["title"], item["duration_ms"], destination,
            )
            replacement = bool(path)
            error = None
            if not replacement:
                path, error, url = await download_track_smart(
                    {"artist": item["artist"], "title": title, "duration": seconds},
                    uploads_dir=destination.parent, prefer_uncensored=True, add_fallback_cover=False, **match_options,
                )
        if not path:
            issue = error or "not_found"
            if replacement_issue:
                issue = f"FkCensorData: {replacement_issue} · {issue}"
            if transient(issue):
                await postpone_search(item, issue)
            else:
                await save_search_result(item, None, issue)
            return
        if Path(path) != destination:
            Path(path).replace(destination)
        source = fkcensor.AUDIO_SOURCE if replacement else "SoundCloud" if is_soundcloud_url(url or "") else "Hitmo"
        candidate = await asyncio.to_thread(
            prepare_audio, destination, item, source, url,
        )
        if not replacement and not mode and seconds and not duration_ok(candidate.duration, seconds):
            await save_search_result(item, None, "wrong_version")
            return
        async with db.get_db() as conn, conn.execute(
            f"SELECT {RECORDING_COVER_SQL} AS cover_url FROM yandex_recordings r WHERE r.source_id = ?",
            (item["source_id"],),
        ) as cursor:
            recording = await cursor.fetchone()
        image_url = recording["cover_url"] if recording else None
        image = await asyncio.to_thread(catalog.fetch_cover, image_url) if catalog.cover_url(image_url) else None
        await asyncio.to_thread(catalog.apply_import_cover, candidate.path, image)
        issue = None
        alternative = None
        difference = (abs(candidate.duration_ms - item["duration_ms"])
                      if candidate.duration_ms and item["duration_ms"] else None)
        if mode:
            if difference is None:
                issue = "unknown_duration"
            elif difference > AUTO_REVIEW_TOLERANCE_MS:
                issue = "duration_difference"
            elif not replacement and requires_exact_metadata(item["title"]) and not match.confirmed:
                issue = "unconfirmed_metadata"
            if candidate.source == "SoundCloud" and difference is not None and difference > 30000:
                alternate_path = staged_path(item["id"])
                try:
                    hitmo_match = ArtistImportMatch(item["artist"], title, item["duration_ms"])
                    path, _, hitmo_url = await download_from_hitmo(
                        item["artist"], title, alternate_path.parent, seconds,
                        prefer_uncensored=True, candidate_match=hitmo_match, embed_provider_cover=False,
                    )
                    if path:
                        Path(path).replace(alternate_path)
                        alternative = await asyncio.to_thread(prepare_audio, alternate_path, item, "Hitmo", hitmo_url)
                        await asyncio.to_thread(catalog.apply_import_cover, alternative.path, image)
                except Exception:
                    logger.exception("Не удалось подготовить альтернативу Hitmo для заявки %s", item["id"])
                if alternative is None:
                    remove_staged(alternate_path)
                    alternate_path = None
                    issue = "hitmo_unavailable"
        keep = await save_search_result(item, candidate, issue, alternative)
        if keep and mode and issue is None:
            try:
                user = await db.get_user(ADMIN_ID)
                if not user:
                    raise ValueError("Администратор не зарегистрирован в боте.")
                await review(item["id"], item["attempt"], True, user["id"], automatic=True)
            except ValueError as exc:
                await mark_auto_review_issue(item, str(exc))
            except Exception:
                logger.exception("Не удалось автоматически одобрить заявку %s", item["id"])
                await mark_auto_review_issue(item, "auto_error")
    except asyncio.CancelledError:
        # The SQLite worker may have committed before cancellation was delivered.
        keep = True
        raise
    except Exception as exc:
        logger.warning("Ошибка поиска аудио для заявки %s: %s", item["id"], exc)
        if not keep:
            await save_search_result(item, None, str(exc) if isinstance(exc, ValueError) else "error")
    finally:
        if not keep:
            remove_staged(destination)
            remove_staged(alternate_path)


async def mark_auto_review_issue(item: dict, issue: str) -> None:
    async with db.get_db() as conn:
        await conn.execute(
            "UPDATE artist_import_items SET issue = ? WHERE id = ? AND attempt = ? AND state = 'found'",
            (issue, item["id"], item["attempt"]),
        )
        await conn.commit()


async def preview_refilter(batch_id: int) -> tuple[list[tuple[int, int]], int, int]:
    """Проверяет метаданные ожидающих файлов и возвращает версии заявок для подтверждения."""
    async with db.get_db() as conn, conn.execute(
        f"SELECT * FROM artist_import_items WHERE {REFILTER_CONDITIONS} ORDER BY id",
        (batch_id, AUTO_REVIEW_TOLERANCE_MS),
    ) as cursor:
        candidates = await cursor.fetchall()

    ready = []
    unavailable = 0
    failures = {"SoundCloud": 0, "Hitmo": 0}
    checks = {"SoundCloud": check_soundcloud_metadata, "Hitmo": check_hitmo_metadata}
    for item in candidates:
        source = item["audio_source"]
        if not Path(item["file_path"]).is_file():
            unavailable += 1
            continue
        if not requires_exact_metadata(item["title"]):
            ready.append((item["id"], item["attempt"]))
            continue
        if not item["source_url"] or failures[source] >= 3:
            unavailable += 1
            continue
        match = ArtistImportMatch(item["artist"], recording_title_key(item["title"]), item["duration_ms"])
        try:
            confirmed = await asyncio.to_thread(checks[source], item["source_url"], match)
        except Exception:
            logger.exception("Не удалось перепроверить метаданные заявки %s", item["id"])
            confirmed = None
        if confirmed is None:
            unavailable += 1
            failures[source] += 1
        else:
            failures[source] = 0
            if confirmed:
                ready.append((item["id"], item["attempt"]))
        await asyncio.sleep(0.35)
    return ready, len(candidates), unavailable


async def apply_refilter(batch_id: int, candidates: list[tuple[int, int]], admin_id: int) -> int:
    approved = 0
    for item_id, attempt in candidates:
        try:
            await review(item_id, attempt, True, admin_id, automatic=True, refilter_batch_id=batch_id)
            approved += 1
        except ValueError as exc:
            logger.info("Заявка %s осталась на ручной проверке: %s", item_id, exc)
        except (OSError, sqlite3.Error):
            logger.exception("Не удалось применить повторную проверку заявки %s", item_id)
    return approved


async def worker(send_notice=None) -> None:
    from backend.album_import import send_results

    while True:
        try:
            if send_notice:
                await send_results(send_notice)
            item = await claim()
            if item:
                await search_audio(item)
                continue
        except Exception:
            logger.exception("Ошибка очереди импорта артистов")
        await asyncio.sleep(3)


async def replace_candidate(item: dict, audio: AudioCandidate) -> None:
    async with db.get_db() as conn, conn.execute(
        """UPDATE artist_import_items SET state = 'found', attempt = attempt + 1,
                  file_path = ?, audio_source = ?, source_url = ?, bitrate = ?, duration = ?,
                  audio_duration_ms = ?, issue = NULL
           WHERE id = ? AND attempt = ? AND state IN ('found', 'missing')""",
        (audio.path, audio.source, audio.url, audio.bitrate, audio.duration, audio.duration_ms,
         item["id"], item["attempt"]),
    ) as cursor:
        if not cursor.rowcount:
            raise ValueError("Заявка уже изменилась. Откройте её заново.")
        async with conn.execute(
            "DELETE FROM artist_import_alternatives WHERE item_id = ? RETURNING file_path", (item["id"],),
        ) as alternate:
            removed = await alternate.fetchall()
        await conn.commit()
    remove_staged(item["file_path"])
    for row in removed:
        remove_staged(row["file_path"])


async def search_hitmo_instead(item_id: int, revision: int) -> int:
    item = await get_item(item_id)
    async with db.get_db() as conn, conn.execute(
        """UPDATE artist_import_items SET state = 'queued', hitmo_only = 1, attempt = attempt + 1,
                  file_path = NULL, audio_source = NULL, source_url = NULL,
                  bitrate = NULL, duration = NULL, audio_duration_ms = NULL, issue = NULL
           WHERE id = ? AND attempt = ? AND state = 'found' AND audio_source = 'SoundCloud'
             AND NOT EXISTS (SELECT 1 FROM artist_import_alternatives WHERE item_id = artist_import_items.id)
           RETURNING batch_id""", (item_id, revision),
    ) as cursor:
        batch = await cursor.fetchone()
        await cursor.fetchall()
        if batch is None:
            raise ValueError("Заявка уже изменилась. Откройте её заново.")
        await conn.commit()
    remove_staged(item["file_path"] if item else None)
    return batch["batch_id"]


def _approved_audio(track: sqlite3.Row) -> bool:
    return track["status"] == "approved" and bool(track["file_path"] and Path(track["file_path"]).is_file())


def _matching_library_tracks(conn: sqlite3.Connection, item: dict, track_id: int | None = None) -> list[dict]:
    names = catalog.load_bindings(conn)
    artists = split_artist_credits(item["artist"], names)
    credit_keys = {metadata_key(name) for name in artists}
    artists.append(item["artist"])
    artist_norms = {db.norm_key(db.normalize_artist(name)) for name in artists}
    placeholders = ", ".join("?" for _ in artist_norms)
    title = catalog.candidate_title(item["title"])
    query = f"""SELECT id, artist, title, status, file_path, duration, source_url, bitrate, source,
                       quality_status, media_revision, file_hash
                FROM tracks WHERE status = 'approved' AND (
                    (artist_norm IN ({placeholders}) AND (title_norm = ? OR title_norm LIKE ?))
                    OR id IN (SELECT track_id FROM yandex_recordings WHERE source_id = ?))"""
    args = [*artist_norms, db.norm_key(item["title"]), db.norm_key(title) + "%", item["source_id"]]
    if track_id is not None:
        query += " AND id = ?"
        args.append(track_id)
    candidates = []
    for row in conn.execute(query + " ORDER BY id", args):
        if _approved_audio(row) and (
            (artist_credit_keys(row["artist"], names) & credit_keys and catalog.candidate_title(row["title"]) == title)
            or conn.execute(
                "SELECT 1 FROM yandex_recordings WHERE source_id = ? AND track_id = ?", (item["source_id"], row["id"]),
            ).fetchone()
        ):
            candidates.append(dict(row))
    return candidates


def _read_duplicates(item: dict, track_id: int | None) -> list[dict]:
    with closing(catalog.connect(Path(db.DB_PATH), False)) as conn:
        return _matching_library_tracks(conn, item, track_id)


async def duplicate_candidates(item: dict, track_id: int | None = None) -> list[dict]:
    return await asyncio.to_thread(_read_duplicates, item, track_id)


def _same_recording_duration(seconds, expected_ms, tolerance):
    return bool(seconds and expected_ms and abs(seconds * 1000 - expected_ms) <= tolerance)


def _linked_track(conn: sqlite3.Connection, item: dict, digest: str | None, selected_id: int | None) -> int | None:
    canonical = conn.execute(APPROVED_RECORDING_SQL, (item["source_id"],)).fetchone()
    if canonical:
        if selected_id is not None and selected_id != canonical["id"]:
            raise ValueError(f"Этот трек Яндекс Музыки уже связан с записью #{canonical['id']}.")
        return canonical["id"]
    linked = conn.execute(catalog.APPROVED_IMPORT_LINKS_SQL + " AND i.source_id = ?", (item["source_id"],)).fetchall()
    if len(linked) > 1:
        raise ValueError("У этого ID Яндекс Музыки несколько записей в базе. Проверьте привязки.")
    if linked:
        track_id = linked[0]["track_id"]
        if selected_id is not None and selected_id != track_id:
            raise ValueError(f"Этот трек Яндекс Музыки уже связан с записью #{track_id}.")
        return track_id

    candidates = _matching_library_tracks(conn, item, selected_id)
    if selected_id is not None:
        if not candidates:
            raise ValueError("Запись больше не доступна или не подходит к этому треку. Откройте карточку заново.")
        candidate = candidates[0]
        if (recording_title_key(candidate["title"]) != recording_title_key(item["title"])
                and (requires_exact_metadata(candidate["title"]) or requires_exact_metadata(item["title"]))):
            raise ValueError("Версия записи отличается. Выберите совпадающую версию.")
        if conn.execute("SELECT 1 FROM yandex_recordings WHERE track_id = ?", (selected_id,)).fetchone():
            if (metadata_key(candidate["title"]) != metadata_key(item["title"])
                    or not candidate["duration"] or not item["duration_ms"]
                    or abs(candidate["duration"] * 1000 - item["duration_ms"]) > catalog.DURATION_TOLERANCE_MS):
                raise ValueError("У записи другой ID Яндекс Музыки и отличается название версии или длительность.")
        return selected_id
    if item["album_request_id"] is not None:
        similar = conn.execute("""
            SELECT track_id FROM artist_catalog_tracks e JOIN tracks t ON t.id = e.track_id
            WHERE e.yandex_track_id = ? AND t.status = 'approved' LIMIT 1
        """, (item["source_id"],)).fetchone()
        if similar:
            return similar["track_id"]
    same_title = [
        row for row in candidates
        if recording_title_key(row["title"]) == recording_title_key(item["title"])
        and not conn.execute("SELECT 1 FROM yandex_recordings WHERE track_id = ?", (row["id"],)).fetchone()
    ]
    existing = conn.execute("SELECT id FROM tracks WHERE file_hash = ?", (digest,)).fetchone()
    if existing:
        if any(row["id"] == existing["id"] for row in same_title):
            return existing["id"]
        raise ValueError(f"Такой MP3 уже есть в записи #{existing['id']}. Проверьте версию или пришлите замену.")
    same_audio_url = [
        row for row in same_title
        if item["source_url"] and row["source_url"] == item["source_url"] and row["duration"] and item["duration"]
        and abs(row["duration"] - item["duration"]) * 1000 <= catalog.DURATION_TOLERANCE_MS
    ]
    if len(same_audio_url) == 1:
        return same_audio_url[0]["id"]
    if item["album_request_id"] is None and not item["compare_existing"]:
        exact = [
            row for row in _exact_library_tracks(conn, item)
            if _same_recording_duration(row["duration"], item["duration_ms"], catalog.DURATION_TOLERANCE_MS)
        ]
        if len(exact) > 1:
            raise ValueError("В базе несколько совпадений. Выберите запись вручную.")
        if exact:
            return exact[0]["id"]
    return None


async def queue_comparison(item_id: int, revision: int) -> int:
    async with db.get_db() as conn, conn.execute("""
        UPDATE artist_import_items SET state = 'queued', compare_existing = 1, attempt = attempt + 1,
            hitmo_only = 0, issue = NULL, auto_approved = 0
        WHERE id = ? AND attempt = ? AND state IN ('existing', 'approved') AND album_request_id IS NULL
        RETURNING batch_id
    """, (item_id, revision)) as cursor:
        row = await cursor.fetchone()
        await cursor.fetchall()
        if not row:
            raise ValueError("Карточка уже изменилась. Откройте её заново.")
        await conn.commit()
        return row["batch_id"]


def _replace_library_audio(conn, item, track_id, digest, media_revision, admin_id, *, quality=None):
    current = conn.execute("SELECT * FROM tracks WHERE id = ? AND status = 'approved'", (track_id,)).fetchone()
    if not current or current["media_revision"] != media_revision:
        raise ValueError("Аудио в базе изменилось. Сравните версии заново.")
    if conn.execute("SELECT 1 FROM tracks WHERE file_hash = ? AND id != ?", (digest, track_id)).fetchone():
        raise ValueError("Этот файл уже используется в другой записи.")
    if current["file_hash"] == digest:
        raise ValueError("Это тот же файл, который уже используется в базе.")
    conn.execute("""
        UPDATE tracks SET file_path = ?, file_hash = ?, bitrate = ?, duration = ?, source_url = ?, source = ?,
            file_id = NULL, media_revision = media_revision + 1, verified_by = ?, quality_status = ?
        WHERE id = ?
    """, (item["file_path"], digest, item["bitrate"], item["duration"], item["source_url"],
          item["audio_source"].lower(), admin_id,
          quality or ("Verified+" if current["quality_status"] == "Verified+" else "Verified"), track_id))
    conn.execute("""
        UPDATE telegram_topics SET rev = rev + 1, run_after = CURRENT_TIMESTAMP
        WHERE playlist_id IN (SELECT playlist_id FROM playlist_tracks WHERE track_id = ?)
    """, (track_id,))
    return current["file_path"]


def _exact_library_tracks(conn, item):
    title = recording_title_key(item["title"])
    credits = catalog.load_bindings(conn)
    expected = artist_credit_keys(item["artist"], credits)
    return [
        row for row in conn.execute("""
            SELECT t.* FROM tracks t WHERE t.status = 'approved' AND t.title_norm LIKE ?
              AND NOT EXISTS (SELECT 1 FROM yandex_recordings y WHERE y.track_id = t.id)
              AND NOT EXISTS (SELECT 1 FROM yandex_import_submissions s WHERE s.track_id = t.id)
              AND NOT EXISTS (SELECT 1 FROM artist_import_items i WHERE i.track_id = t.id AND i.source_id != ?)
            ORDER BY t.id
        """, (db.norm_key(catalog.candidate_title(item["title"])) + "%", item["source_id"]))
        if _approved_audio(row) and recording_title_key(row["title"]) == title
        and artist_credit_keys(row["artist"], credits) == expected
        and not catalog.yandex_path_id(row["source_url"] or "", r"/(?:album/[0-9]+/)?track/([0-9]+)/?")
    ]


def _review(item_id: int, revision: int, approve: bool, admin_id: int, selected_id: int | None,
            media_revision: int | None, version_label: str | None, automatic=False, use_hitmo=False,
            refilter_batch_id: int | None = None) -> dict:
    from backend.album_import import award_publication

    unused_files = []
    old_paths = []
    replacing = media_revision is not None
    separate = version_label is not None
    states = {"found", "missing", "rejected"} if approve and selected_id is not None else {"found", "missing"}
    with closing(catalog.connect(Path(db.DB_PATH), True)) as conn, conn:
        row = conn.execute("SELECT * FROM artist_import_items WHERE id = ? AND attempt = ?", (item_id, revision)).fetchone()
        if row is None or row["state"] not in states:
            raise ValueError("Заявка уже обработана или изменилась. Откройте её заново.")
        item = dict(row)
        alternative = conn.execute(
            "SELECT * FROM artist_import_alternatives WHERE item_id = ?", (item_id,),
        ).fetchone()
        primary_path = item["file_path"]
        if use_hitmo:
            if not alternative or item["state"] != "found":
                raise ValueError("Вариант Hitmo больше не доступен. Откройте заявку заново.")
            item.update(file_path=alternative["file_path"], source_url=alternative["source_url"],
                        audio_source="Hitmo", bitrate=alternative["bitrate"], duration=alternative["duration"],
                        audio_duration_ms=alternative["duration_ms"])
        digest = None
        if approve and (selected_id is None or replacing):
            if item["state"] != "found" or not item["file_path"]:
                raise ValueError("Для одобрения нужен полный MP3.")
            try:
                if replacing:
                    info = MP3(item["file_path"]).info
                    duration = round(info.length)
                    if duration <= 0:
                        raise ValueError("Не удалось измерить длительность нового MP3.")
                    item.update(duration=duration, bitrate=info.bitrate // 1000)
                with Path(item["file_path"]).open("rb") as audio:
                    digest = hashlib.file_digest(audio, "sha256").hexdigest()
            except (OSError, MP3Error) as exc:
                raise ValueError("Не удалось прочитать MP3. Пришлите замену.") from exc

        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM artist_import_items WHERE id = ? AND attempt = ? AND state = ?",
            (item_id, revision, item["state"]),
        ).fetchone() is None:
            raise ValueError("Заявка уже изменилась. Откройте её заново.")
        if refilter_batch_id is not None and not conn.execute(
            f"SELECT 1 FROM artist_import_items WHERE id = ? AND {REFILTER_CONDITIONS}",
            (item_id, refilter_batch_id, AUTO_REVIEW_TOLERANCE_MS),
        ).fetchone():
            raise ValueError("Заявка больше не подходит для повторной проверки.")

        request_id = item["album_request_id"]
        if request_id and (separate or replacing):
            raise ValueError("Для заявки альбома требуется запись с исходным ID Яндекс Музыки.")
        if separate and conn.execute("SELECT 1 FROM tracks WHERE file_hash = ?", (digest,)).fetchone():
            raise ValueError("Такой MP3 уже есть в библиотеке. Используйте привязку.")
        if separate:
            label = " ".join(version_label.split())
            if not 1 <= len(label) <= 60 or catalog.has_title_suffix(item["title"], label):
                raise ValueError("Укажите новое название версии длиной до 60 символов.")
            item["title"] += f" ({label})"
        existing_recording = conn.execute(APPROVED_RECORDING_SQL, (item["source_id"],)).fetchone()
        replace_on_approval = (approve and not separate and selected_id is None and item["auto_review"]
                               and not request_id and not item["compare_existing"])
        if replace_on_approval:
            candidates = _exact_library_tracks(conn, item)
            if len(candidates) > 1:
                raise ValueError("В базе несколько треков с таким названием и исполнителем. Выберите запись вручную.")
            target = existing_recording
            if target and recording_title_key(target["title"]) != recording_title_key(item["title"]):
                raise ValueError("Название версии у записи, привязанной к Яндексу, отличается. Сравните вручную.")
            if target is None and candidates:
                target = candidates[0]
            track_id = target["id"] if target else None
            if target is None and conn.execute("SELECT 1 FROM tracks WHERE file_hash = ?", (digest,)).fetchone():
                raise ValueError("Этот файл уже есть в библиотеке. Проверьте привязку записи.")
            if track_id is not None:
                replacing = target["file_hash"] != digest
                media_revision = target["media_revision"]
            if existing_recording and candidates:
                duplicate = candidates[0]
                if not _same_recording_duration(duplicate["duration"], item["duration_ms"], AUTO_REVIEW_TOLERANCE_MS):
                    raise ValueError("Длительность возможного дубля отличается. Сравните записи вручную.")
                merge_duplicate(conn, duplicate["id"], track_id)
                old_paths.append(duplicate["file_path"])
        else:
            track_id = _linked_track(conn, item, digest, selected_id) if approve and not separate else None
        link_source = approve and not separate
        state = "existing" if track_id is not None else "rejected"
        reward = 0
        owner = admin_id
        if request_id:
            owner = conn.execute("SELECT user_id FROM album_import_requests WHERE id = ?", (request_id,)).fetchone()[0]
        if approve and track_id is None:
            track_id = conn.execute(
                """INSERT INTO tracks
                     (artist, title, file_path, file_hash, bitrate, duration, original_duration, import_source,
                      source, source_url, status, quality_status, uploaded_by, verified_by, artist_norm, title_norm)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'approved', ?, ?, ?, ?, ?)""",
                (item["artist"], item["title"], item["file_path"], digest, item["bitrate"], item["duration"],
                 round((item["duration_ms"] or 0) / 1000), "yandex_album" if request_id else "yandex_artist",
                 item["audio_source"].lower(), item["source_url"], "Verified" if request_id else "Verified+",
                 owner, admin_id,
                 db.norm_key(db.normalize_artist(item["artist"])), db.norm_key(item["title"])),
            ).lastrowid
            state = "approved" if link_source else "separate"
            if request_id:
                reward = award_publication(conn, item["source_id"], request_id, owner)
        elif replacing:
            old_paths.append(_replace_library_audio(conn, item, track_id, digest, media_revision, admin_id,
                                                    quality="Verified+"))
        elif item["file_path"]:
            unused_files.append(item["file_path"])
        if link_source and (selected_id is not None or not existing_recording):
            conn.execute("UPDATE tracks SET artist = ?, artist_norm = ? WHERE id = ?",
                         (item["artist"], db.norm_key(db.normalize_artist(item["artist"])), track_id))
        if replace_on_approval:
            conn.execute("""UPDATE tracks SET title = ?, title_norm = ?, original_duration = ?,
                            quality_status = 'Verified+' WHERE id = ?""",
                         (item["title"], db.norm_key(item["title"]), round((item["duration_ms"] or 0) / 1000), track_id))
        elif link_source and not request_id and selected_id is not None:
            conn.execute("UPDATE tracks SET quality_status = 'Verified+' WHERE id = ?", (track_id,))
        conn.execute(
            """UPDATE artist_import_items SET state = ?, attempt = attempt + 1, track_id = ?, file_path = NULL,
                   compare_existing = 0, reward = ?, auto_approved = ?, issue = NULL
               WHERE id = ?""", (state, track_id, reward, automatic, item_id),
        )
        if alternative:
            other = primary_path if use_hitmo else alternative["file_path"]
            unused_files.append(other)
            conn.execute("DELETE FROM artist_import_alternatives WHERE item_id = ?", (item_id,))
        if link_source:
            unused_files.extend(_reuse_source_recording(conn, item["source_id"], track_id))
        old_paths = [path for path in set(old_paths) if path and path != item["file_path"]
                     and not conn.execute("SELECT 1 FROM tracks WHERE file_path = ?", (path,)).fetchone()]
    for path in unused_files:
        remove_staged(path)
    for old_path in old_paths:
        try:
            Path(old_path).unlink(missing_ok=True)
        except OSError:
            logger.warning("Не удалось удалить старый файл трека #%s", track_id, exc_info=True)
    return dict(item, reused=state == "existing", replaced=replacing, reward=reward)


async def review(item_id: int, revision: int, approve: bool, admin_id: int,
                 *, existing_track_id: int | None = None, media_revision: int | None = None,
                 version_label: str | None = None, automatic=False, use_hitmo=False,
                 refilter_batch_id: int | None = None) -> dict:
    return await asyncio.to_thread(_review, item_id, revision, approve, admin_id, existing_track_id,
                                   media_revision, version_label, automatic, use_hitmo, refilter_batch_id)
