"""Review queued Yandex imports using their existing files. Dry-run by default."""

import argparse
import asyncio
import json
import time
from asyncio import sleep
from collections import Counter
from pathlib import Path
from tempfile import mkdtemp

from mutagen.mp3 import MP3

from backend import artist_catalog, database, fkcensor
from backend.artist_catalog_store import ArtistImportMatch, RECORDING_COVER_SQL
from backend.downloader import (
    UPLOADS_DIR, download_track_smart, fix_audio_tags, inspect_soundcloud_metadata, soundcloud_cooldown_remaining,
    download_hitmo_for_import as download_from_hitmo,
)
from backend import downloader
from backend.hitmo_parser import check_hitmo_metadata
from backend.hitmo_parser import candidate_url_key, prepare_hitmo
from backend.import_runtime import (
    Profile, SOURCE_LIMITS, WORKERS, cache_key, catalog_state, file_signature, mark, measure, metrics,
    record_source_result, soundcloud_rate_limited, source_slots, timed, transient,
)


SOUNDCLOUD_DEFERRED = "soundcloud_cooldown"


@timed("stored_verification")
def review_candidate(track: dict, *, explain: bool = False) -> str:
    if not track["file_path"] or not track["source_url"]:
        return "missing_audio"
    if not track["duration_ms"]:
        return "unknown_duration"
    match = ArtistImportMatch(track["artist"], track["title"], track["duration_ms"], playlist_metadata=True)
    url = track["source_url"]
    path = Path(track["file_path"])
    if track["source"] == fkcensor.AUDIO_SOURCE.lower():
        entry, loaded = fkcensor._lookup(track["source_id"])
        if not loaded:
            return "index_unavailable"
        if not entry or entry[0] != url or not fkcensor.replacement_title_matches(track["title"], entry[1]):
            return "unconfirmed_replacement"
    elif track["source"] == "soundcloud":
        details = {}
        metadata = inspect_soundcloud_metadata(url, match, details=details)
        if explain and metadata == "mismatch" and details:
            print(f"#{track['id']} {json.dumps(details, ensure_ascii=False)}", flush=True)
        if metadata != "match":
            return {
                "mismatch": "unconfirmed_soundcloud_metadata" if not details else details["reason"],
                "unavailable": "soundcloud_metadata_unavailable",
                "http_403": "soundcloud_http_403",
                "http_429": "soundcloud_rate_limited",
                "rate_limited": "soundcloud_rate_limited",
                "timeout": "soundcloud_timeout",
                "cooldown": SOUNDCLOUD_DEFERRED,
            }[metadata]
    elif track["source"] == "hitmo":
        details = {}
        metadata = check_hitmo_metadata(url, match, details=details)
        if metadata is None:
            if details and details.get("provider_issue"):
                return f"hitmo_{details['provider_issue']}"
            return "hitmo_metadata_unavailable"
        if not metadata:
            if details:
                if explain:
                    print(f"#{track['id']} {json.dumps(details, ensure_ascii=False)}", flush=True)
                return details["reason"]
            return "unconfirmed_hitmo_metadata"
    else:
        return "unknown_audio_source"
    issue = fkcensor.validate_audio(path, track["duration_ms"])
    if explain and issue == "duration_difference":
        observed = round(MP3(path).info.length * 1000)
        print(f"#{track['id']} duration_ms expected={track['duration_ms']} actual={observed}", flush=True)
    return issue or "eligible"


def stored_key(track, signature):
    return cache_key("verify", track["source_id"], track["source"], track["source_url"], track["artist"],
                     track["title"], track["duration_ms"], track["media_revision"], signature, "playlist_metadata_v2")


def remember_verified(track):
    if signature := file_signature(track["file_path"]):
        catalog_state().write(stored_key(track, signature), "eligible", 14 * 86400)


@timed("local_duration")
def duration_issue(track, explain):
    if not track["duration_ms"]:
        return "unknown_duration"
    try:
        observed = round(MP3(track["file_path"]).info.length * 1000)
    except (ValueError, fkcensor.MP3Error):
        return "invalid_audio"
    except OSError:
        return "invalid_or_unavailable_audio"
    if abs(observed - track["duration_ms"]) > fkcensor.AUTO_REVIEW_TOLERANCE_MS:
        if explain:
            print(f"#{track['id']} duration_ms expected={track['duration_ms']} actual={observed}", flush=True)
        return "duration_difference"
    return None


async def verify_stored(track, *, explain=True):
    signature = file_signature(track["file_path"]) if track["file_path"] else None
    if not signature:
        return "missing_audio"
    state = catalog_state()
    key = stored_key(track, signature)
    if cached := state.read(key):
        mark("stored_cache_hit")
        return cached[0]
    if issue := await asyncio.to_thread(duration_issue, track, explain):
        if not transient(issue) and file_signature(track["file_path"]) == signature:
            state.write(key, issue, 14 * 86400)
        return issue
    provider = "fkcensor" if track["source"] == fkcensor.AUDIO_SOURCE.lower() else track["source"]
    scope = f"source:{provider}"
    token = None
    slots = source_slots(provider) if provider in SOURCE_LIMITS else None
    if slots:
        with measure("source_wait"):
            await slots.acquire()
    try:
        if slots:
            if pause := state.read(f"source-pause:{provider}"):
                if provider == "soundcloud" and soundcloud_rate_limited(pause[0]):
                    return "soundcloud_rate_limited"
                return f"{provider}_{pause[0]}_cooldown"
            token = state.claim(scope, SOURCE_LIMITS[provider])
            if token is None:
                return f"{provider}_source_busy"
        result = await asyncio.to_thread(review_candidate, track, explain=explain)
    finally:
        if token:
            state.release(scope, token)
        if slots:
            slots.release()
    if file_signature(track["file_path"]) != signature:
        return "changed_during_review"
    status = result.removeprefix(f"{provider}_")
    if status == "http_429" or (status == "http_403" and (
            provider != "soundcloud" or soundcloud_cooldown_remaining())):
        record_source_result(state, provider, status)
    if transient(result) and "source_busy" not in result:
        # A persistently forbidden URL must not consume each new provider retry window.
        pause = state.read(f"source-pause:{provider}")
        ttl = (900 if status == "http_403" else max(1, pause[1] - time.time())
               if pause and ("cooldown" in result or soundcloud_rate_limited(status)) else 30)
        state.write(key, result, ttl)
    elif not transient(result):
        state.write(key, result, 14 * 86400)
    return result


@timed("replacement_total")
async def search_replacement(track: dict, *, apply: bool, fkcensor_only: bool = False,
                             allow_fkcensor: bool = True, uploads_dir: Path | None = None,
                             hitmo_only: bool = False, soundcloud_only: bool = False, reward_for=None,
                             hold_on_soundcloud=False):
    duration_ms = track["duration_ms"]
    if not duration_ms:
        return None
    old_url = track["source_url"] or ""
    entry, loaded = await asyncio.to_thread(fkcensor._lookup, track["source_id"]) if allow_fkcensor else (None, True)
    use_index = entry and candidate_url_key(entry[0]) != candidate_url_key(old_url)
    if fkcensor_only and not use_index:
        return None if loaded else "deferred:fkcensor_index_unavailable"
    root = (uploads_dir or UPLOADS_DIR) / "yandex-import"
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix="review-", dir=root))
    keep = False
    try:
        path = None
        index_issue = None if loaded else "fkcensor_index_unavailable"
        if use_index:
            path, issue, url = await fkcensor.download_replacement(
                track["source_id"], track["title"], duration_ms, directory / "fkcensor.mp3", force=True,
            )
            if issue:
                print(f"#{track['id']} FkCensorData: {issue}", flush=True)
                index_issue = issue
        if not path and not fkcensor_only:
            match = ArtistImportMatch(track["artist"], track["title"], duration_ms,
                                      excluded_url=old_url, confirmed_only=True, diagnostic_id=track["id"],
                                      allow_version_fallback=bool(track.get("allow_version_fallback")),
                                      playlist_metadata=True)
            started = time.monotonic()
            if hitmo_only or soundcloud_only:
                if hitmo_only:
                    path, issue, url = await download_from_hitmo(
                        track["artist"], track["title"], directory, round(duration_ms / 1000),
                        prefer_uncensored=True, candidate_match=match, embed_provider_cover=False,
                    )
                    if issue == "not_found":
                        issue = "hitmo_not_found"
                else:
                    path, issue, url = await downloader.download_track_from_youtube(
                        track["artist"], track["title"], round(duration_ms / 1000), uploads_dir=directory,
                        prefer_uncensored=True, candidate_match=match,
                    )
                if path and not match.confirmed:
                    return None
            else:
                path, issue, url = await download_track_smart(
                    dict(track, duration=round(duration_ms / 1000)), uploads_dir=directory, prefer_uncensored=True,
                    candidate_match=match, validate_match=True, add_fallback_cover=False,
                    **({"hold_on_soundcloud": True} if hold_on_soundcloud else {}),
                )
            provider = "hitmo" if hitmo_only else "soundcloud" if soundcloud_only else "automatic"
            print(f"#{track['id']} replacement provider={provider} result={issue or ('candidate' if path else 'not_found')} "
                  f"elapsed={time.monotonic() - started:.2f}s", flush=True)
        if not path:
            if issue == "base_version_available" and url:
                track["hitmo_base_url"] = url
                return issue
            if issue in {"version_label_conflict", "extra_artists"}:
                return issue
            pending_issue = index_issue if issue != "rate_limited" and transient(index_issue) else issue
            return f"deferred:{pending_issue}" if transient(pending_issue) or pending_issue == "hitmo_not_found" else None
        source = database._import_audio_source(url)
        if not apply:
            return f"eligible_with_{source}"
        await asyncio.to_thread(fix_audio_tags, path, track["artist"], track["title"])
        image_url = artist_catalog.cover_url(track["cover_url"])
        image = await asyncio.to_thread(artist_catalog.fetch_cover, image_url) if image_url else None
        await asyncio.to_thread(artist_catalog.apply_import_cover, path, image)
        info = (await asyncio.to_thread(MP3, path)).info
        with measure("catalog_publish"):
            published = await database.approve_reviewed_yandex_import(
                track, replacement=(path, url, info.bitrate // 1000, round(info.length)),
                **({"reward_for": reward_for} if reward_for is not None else {}),
            )
        published_id, reward = published if isinstance(published, tuple) else (published, 0)
        keep = published_id == track["id"]
        if keep:
            remember_verified(dict(track, file_path=path, source_url=url, source=source,
                                   media_revision=track["media_revision"] + 1))
        result = f"approved_with_{source}" if keep else "changed_during_review"
        return (result, reward) if reward_for is not None else result
    except asyncio.CancelledError:
        # SQLite may have committed while the task was being cancelled.
        keep = True
        raise
    except Exception as exc:
        print(f"#{track['id']} replacement: {type(exc).__name__}: {exc}", flush=True)
        return "replacement_error"
    finally:
        if not keep:
            for target in directory.iterdir():
                if target.is_file():
                    target.unlink(missing_ok=True)
            directory.rmdir()


async def search_once(track, *, apply, fkcensor_only=False, allow_fkcensor=True, uploads_dir=None,
                      hold_on_soundcloud=False, reward_for=None):
    state = catalog_state()
    allow_version_fallback = track.get("allow_version_fallback")
    key = cache_key("search", track["source_id"], track["artist"], track["title"], track["duration_ms"],
                    track["source_url"], fkcensor_only, allow_fkcensor, hold_on_soundcloud, "playlist_metadata_v2",
                    *(("version_fallback",) if allow_version_fallback else ()))

    def cached_search():
        cached = state.read(key)
        if cached and allow_version_fallback and cached[0] in {
            "not_found", "deferred:hitmo_not_found", "deferred:negative_cache_hit",
        }:
            return None
        return cached

    if cached := cached_search():
        mark("search_cache_hit")
        return None if cached[0] == "not_found" else cached[0]
    scope = f"recording:{track['source_id']}"
    token = state.claim(scope)
    if token is None:
        mark("duplicate_recording_deferred")
        return "deferred:recording_busy"
    try:
        if cached := cached_search():
            return None if cached[0] == "not_found" else cached[0]
        if apply:
            current = await database.get_track_by_id(track["id"])
            if (current is None or current["status"] != "pending"
                    or current["media_revision"] != track["media_revision"]
                    or current["source_url"] != track["source_url"]):
                return "changed_during_review"
        result = await search_replacement(track, apply=apply, fkcensor_only=fkcensor_only,
                                          allow_fkcensor=allow_fkcensor, uploads_dir=uploads_dir,
                                          **({"hold_on_soundcloud": True} if hold_on_soundcloud else {}),
                                          **({"reward_for": reward_for} if reward_for is not None else {}))
        if result is None and not allow_version_fallback:
            state.write(key, "not_found", 1800)
        elif isinstance(result, str) and result.startswith("deferred:") and "source_busy" not in result:
            if allow_version_fallback and result in {"deferred:hitmo_not_found", "deferred:negative_cache_hit"}:
                return result
            ttl = 120 if "cooldown" in result or "http_4" in result else 30
            if "rate_limited" in result or ("soundcloud" in result.lower() and
                                           ("cooldown" in result or soundcloud_rate_limited(result))):
                if pause := state.read("source-pause:soundcloud"):
                    ttl = max(1, pause[1] - time.time())
            state.write(key, result, ttl)
        return result
    finally:
        state.release(scope, token)


def soundcloud_retry_at(track, state):
    cached = state.read(stored_key(track, file_signature(track["file_path"]))) if track["file_path"] else None
    pause = state.read("source-pause:soundcloud")
    deadlines = [pause[1]] if pause else []
    if cached and (soundcloud_rate_limited(cached[0]) or "http_403" in cached[0] or "cooldown" in cached[0]):
        deadlines.append(cached[1])
    return max(deadlines, default=0)


async def run(apply: bool, limit: int, after: int, source: str | None = None, *, explain: bool = False,
              prefer_fkcensor: bool = False, search_other: bool = False, ids: tuple[int, ...] = (),
              workers: int = WORKERS, include_approved: bool = False, retry_window: float = 0,
              wall_limit: float = 0, prepare_alternatives: bool = False, reserve_hitmo: bool = False) -> dict:
    if reserve_hitmo and (apply or not wall_limit or not retry_window):
        raise ValueError("Hitmo reserve requires a read-only run with a bounded retry window")
    started = time.monotonic()
    first_publication = None
    profile = Profile()
    context = metrics.set(profile)
    local_slots = asyncio.Semaphore(workers)
    search_slots = asyncio.Semaphore(workers)
    results = {}
    deferred_tracks = {}
    tasks = []
    selected = 0
    expired = False
    preparations = {}
    prepared_results = Counter()
    reserve_results = {}
    reserve_decisions = {}
    reserve_deadline = time.time() + min(retry_window, wall_limit)
    interrupted = False
    id_filter = f"AND t.id IN ({','.join('?' for _ in ids)})" if ids else ""
    status_filter = ("t.status IN ('pending','approved') AND NULLIF(t.file_path, '') IS NOT NULL"
                     if include_approved else "t.status = 'pending'")

    async def prepare(track):
        try:
            async with search_slots:
                with measure("alternative_preparation"):
                    if reserve_hitmo:
                        fkcensor_result = await search_replacement(track, apply=False, fkcensor_only=True)
                        if fkcensor_result and fkcensor_result.startswith("eligible_with_"):
                            reserve_results[track["id"]] = fkcensor_result
                            return
                    entry, loaded = await asyncio.to_thread(fkcensor._lookup, track["source_id"])
                    if (entry and entry[0] != track["source_url"]
                            and fkcensor.replacement_title_matches(track["title"], entry[1])):
                        prepared_results["fkcensor_exact_index_entry"] += 1
                        if not reserve_hitmo:
                            return
                    if not loaded:
                        prepared_results["fkcensor_index_unavailable"] += 1
                    match = ArtistImportMatch(track["artist"], track["title"], track["duration_ms"],
                                              excluded_url=track["source_url"] or "", confirmed_only=True)
                    _, issue, url = await prepare_hitmo(match)
                    prepared_results["hitmo_exact_metadata" if url else f"hitmo:{issue}"] += 1
                    if reserve_hitmo and url:
                        replacement = await search_replacement(track, apply=False, allow_fkcensor=False,
                                                               hitmo_only=True)
                        if replacement == "eligible_with_hitmo" and fkcensor_result is None:
                            reserve_results[track["id"]] = replacement
                        prepared_results[f"hitmo_audio:{replacement or 'rejected'}"] += 1
        except Exception as exc:
            prepared_results["preparation_error"] += 1
            print(f"#{track['id']} alternative preparation: {type(exc).__name__}", flush=True)

    async def handle(track):
        nonlocal first_publication
        try:
            for attempt in range(4):
                async with local_slots:
                    result = await verify_stored(track, explain=explain)
                    if apply and result == "eligible" and not prefer_fkcensor:
                        with measure("catalog_publish"):
                            published = await database.approve_reviewed_yandex_import(track)
                        result = "approved" if published is not None else "changed_during_review"
                if not result.endswith("_source_busy") or attempt == 3:
                    break
                with measure("source_wait"):
                    await sleep(0.25 * (attempt + 1))
            search = prefer_fkcensor or (search_other and not transient(result) and result not in {
                "approved", "eligible", "unknown_duration", "changed_during_review",
            })
            if search:
                for attempt in range(3):
                    async with search_slots:
                        replacement = await search_once(track, apply=apply, fkcensor_only=not search_other)
                    if not replacement or "source_busy" not in replacement:
                        break
                    with measure("source_wait"):
                        await sleep(0.5 * (attempt + 1))
                if replacement:
                    result = replacement
                elif result == "eligible" and apply:
                    with measure("catalog_publish"):
                        published = await database.approve_reviewed_yandex_import(track)
                    result = "approved" if published is not None else "changed_during_review"
                elif result not in {"eligible", "missing_audio", "unknown_duration"} and not transient(result):
                    result = f"needs_review:{result}"
            if transient(result) or result.startswith("deferred:"):
                result = result if result.startswith("deferred:") else f"deferred:{result}"
            if (result.startswith("deferred:soundcloud_") and track["duration_ms"]
                    and search_other and not include_approved):
                async with search_slots:
                    replacement = await search_once(track, apply=apply, fkcensor_only=True)
                if replacement and replacement.startswith(("eligible_with_", "approved_with_")):
                    result = replacement
            if (result.startswith("deferred:soundcloud_") and track["duration_ms"]
                    and (prepare_alternatives or reserve_hitmo) and track["id"] not in preparations):
                preparations[track["id"]] = asyncio.create_task(prepare(track))
            if result.startswith("approved") and first_publication is None:
                first_publication = time.monotonic() - started
        except Exception as exc:
            print(f"#{track['id']} {type(exc).__name__}: {exc}", flush=True)
            result = "review_error"
        results[track["id"]] = result
        if result.startswith("deferred:"):
            deferred_tracks[track["id"]] = track
        else:
            deferred_tracks.pop(track["id"], None)
        print(f"#{track['id']} Yandex {track['source_id']} {track['source']}: {result}", flush=True)

    async def finish_batch():
        if wall_limit:
            await asyncio.wait_for(asyncio.gather(*tasks), max(0, started + wall_limit - time.monotonic()))
        else:
            await asyncio.gather(*tasks)

    try:
        cursor_id = after
        while limit < 0 or len(tasks) < limit:
            page_size = 100 if limit < 0 else min(100, limit - len(tasks))
            with measure("catalog_read"):
                async with database.get_db() as conn, conn.execute(f"""
                    SELECT t.id, t.artist, t.title, t.source, t.source_url, t.file_path, t.media_revision,
                           s.source_id, r.duration_ms, {RECORDING_COVER_SQL} AS cover_url
                    FROM tracks t JOIN yandex_import_submissions s ON s.track_id = t.id
                    JOIN yandex_recordings r ON r.source_id = s.source_id
                    WHERE {status_filter} AND t.id > ? AND (? IS NULL OR t.source = ?)
                    {id_filter}
                    AND NOT EXISTS (
                        SELECT 1 FROM track_complaints c WHERE c.track_id = t.id AND c.resolved_at IS NULL
                    )
                    ORDER BY t.id LIMIT ?
                """, (cursor_id, source, source, *ids, page_size)) as cursor:
                    page = [dict(row) for row in await cursor.fetchall()]
            if not page:
                break
            cursor_id = page[-1]["id"]
            selected += len(page)
            tasks.extend(asyncio.create_task(handle(track)) for track in page)
        await finish_batch()
        deadline = started + (min(retry_window, wall_limit) if wall_limit else retry_window)
        while deferred_tracks:
            state = catalog_state()
            pause = state.read("source-pause:soundcloud")
            sc_only = all(results[track_id].startswith("deferred:soundcloud_") for track_id in deferred_tracks)
            delay = max(1, pause[1] - time.time()) if pause and sc_only else 30
            if not pause and sc_only:
                pending = [state.read(stored_key(track, file_signature(track["file_path"])))
                           for track in deferred_tracks.values()]
                if all(pending):
                    delay = max(1, min(row[1] for row in pending) - time.time())
            if time.monotonic() + delay >= deadline:
                break
            with measure("retry_wait"):
                await sleep(delay)
            tasks = [asyncio.create_task(handle(track)) for track in list(deferred_tracks.values())]
            await finish_batch()
        if preparations:
            tasks = list(preparations.values())
            await finish_batch()
    except asyncio.TimeoutError:
        expired = True
    except asyncio.CancelledError:
        interrupted = True
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        unfinished = [task for task in preparations.values() if not task.done()]
        for task in unfinished:
            task.cancel()
        if unfinished:
            await asyncio.gather(*unfinished, return_exceptions=True)
        if reserve_hitmo:
            state = catalog_state()
            for track_id, replacement in reserve_results.items():
                track = deferred_tracks.get(track_id)
                if track is None:
                    continue
                if replacement == "eligible_with_hitmo" and soundcloud_retry_at(track, state) < reserve_deadline:
                    continue
                results[track_id] = reserve_decisions[track_id] = replacement
                print(f"#{track_id} Yandex {track['source_id']} {track['source']}: {replacement}", flush=True)
        with measure("catalog_read"):
            async with database.get_db() as conn, conn.execute("""
                SELECT COUNT(*) AS total, COUNT(s.track_id) AS yandex
                FROM tracks t LEFT JOIN yandex_import_submissions s ON s.track_id = t.id
                WHERE t.status = 'pending'
            """) as cursor:
                pending = await cursor.fetchone()
        counts = Counter(results.values())
        deferred = sum(count for reason, count in counts.items() if reason.startswith("deferred:"))
        checked = len(results) - deferred
        confirmed = sum(count for reason, count in counts.items() if reason.startswith(("eligible", "approved")))
        errors = counts["review_error"] + counts["changed_during_review"] + counts["replacement_error"]
        elapsed = time.monotonic() - started
        summary = {"checked": checked, "deferred": deferred, "last_id": max(results, default=after),
                   "interrupted": interrupted, "deadline_reached": expired, "results": dict(counts),
                   "confirmed": confirmed, "moderation": checked - confirmed - errors,
                   "waiting_source": deferred, "unchecked": selected - len(results) + errors,
                   "prepared_alternatives": dict(prepared_results),
                   "reserve_decisions": reserve_decisions,
                   "pending_total": pending["total"],
                   "pending_yandex": pending["yandex"], "wall_seconds": round(elapsed, 3),
                   "completed_per_minute": round(60 * checked / max(elapsed, 0.001), 2),
                   "first_publication_seconds": round(first_publication, 3) if first_publication is not None else None,
                   "stage_worker_seconds": {stage: round(seconds, 3) for stage, seconds in profile.seconds.items()},
                   "stage_calls": dict(profile.calls)}
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        metrics.reset(context)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Publish eligible tracks")
    parser.add_argument("--limit", type=int, default=-1, help="Review at most this many tracks")
    parser.add_argument("--after", type=int, default=0, help="Review only track IDs greater than this ID")
    parser.add_argument("--source", choices=("soundcloud", "hitmo", "fkcensordata", "failed_download"),
                        help="Review only tracks from this audio source")
    parser.add_argument("--explain", action="store_true", help="Show compared SoundCloud fields on mismatches")
    parser.add_argument("--prefer-fkcensor", action="store_true", help="Try exact FkCensorData replacements before stored audio")
    parser.add_argument("--search-other", action="store_true", help="Search for a confirmed alternative to rejected audio")
    parser.add_argument("--ids", type=int, nargs="+", help="Review specific track IDs")
    parser.add_argument("--workers", type=int, default=WORKERS)
    parser.add_argument("--retry-window", type=float, default=0,
                        help="Allow delayed source retries within this many seconds from startup")
    parser.add_argument("--wall-limit", type=float, default=0, help="Stop scheduling verifications after this many seconds")
    parser.add_argument("--prepare-alternatives", action="store_true",
                        help="Prepare alternative metadata while SoundCloud is unavailable")
    parser.add_argument("--reserve-hitmo", action="store_true",
                        help="Dry-run audio-verified alternatives when SoundCloud cannot retry within the window")
    parser.add_argument("--include-approved", action="store_true", help="Read-only benchmark of saved files")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    if not 0 <= args.retry_window <= 86400 or not 0 <= args.wall_limit <= 86400:
        parser.error("time limits must be between 0 and 86400 seconds")
    if args.include_approved and (args.apply or args.search_other or args.prefer_fkcensor):
        parser.error("--include-approved is only for stored-file verification")
    if args.reserve_hitmo and (args.apply or not args.wall_limit or not args.retry_window):
        parser.error("--reserve-hitmo requires a dry run with --wall-limit and --retry-window")
    if args.limit < -1 or args.after < 0:
        parser.error("--limit must be -1 or greater and --after must be non-negative")
    if not Path(database.DB_PATH).is_file():
        parser.error(f"Database not found: {database.DB_PATH}")
    try:
        asyncio.run(run(args.apply, args.limit, args.after, args.source, explain=args.explain,
                        prefer_fkcensor=args.prefer_fkcensor, search_other=args.search_other,
                        ids=tuple(args.ids or ()), workers=args.workers, include_approved=args.include_approved,
                        retry_window=args.retry_window, wall_limit=args.wall_limit,
                        prepare_alternatives=args.prepare_alternatives, reserve_hitmo=args.reserve_hitmo))
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
