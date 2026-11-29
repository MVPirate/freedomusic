"""Resolve Yandex track IDs against the optional FkCensorData audio index."""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from urllib.error import URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, build_opener

from mutagen.mp3 import MP3, error as MP3Error
from backend.import_runtime import measure, metrics, source_stage, timed

from backend.artist_catalog_store import (
    AUTO_REVIEW_TOLERANCE_MS, metadata_key, recording_title_key, requires_exact_metadata,
)


logger = logging.getLogger(__name__)
INDEX_URL = "https://raw.githubusercontent.com/fcensor-data/FkCensorData/refs/heads/main/list_v2.json"
AUDIO_SOURCE = "FkCensorData"
MAX_AUDIO_BYTES = 49 * 1024 * 1024
_audio_path = re.compile(r"/fcensor-data/FkCensorData_\d+/refs/heads/main/tracks/[0-9]+(?:\.mp3)?")
_lock = Lock()
_entries = {}
_recordings = {}
_refresh_at = 0.0


def enabled() -> bool:
    return os.getenv("FKCENSOR_IMPORT_ENABLED", "").strip() == "1"


def is_audio_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc == "raw.githubusercontent.com"
            and _audio_path.fullmatch(parts.path) is not None)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = build_opener(_NoRedirects())


@dataclass(frozen=True)
class ReplacementRecording:
    title: str
    credits: tuple[tuple[str, str], ...]
    duration_ms: int
    version: str
    cover_uri: str | None


def _parse_index(data, recordings: dict[str, ReplacementRecording] | None = None):
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        raise ValueError("invalid_index")
    from backend.artist_catalog import cover_url

    entries, metadata = {}, {}
    album_covers = {}
    for source in data["sources"]:
        for track_id, meta in source.get("tracks", {}).items():
            if track_id not in metadata or not metadata[track_id].get("title"):
                metadata[track_id] = meta
        if recordings is not None:
            for album in source.get("albums", {}).values():
                uri = album.get("coverUri")
                image = cover_url(uri) if isinstance(uri, str) else None
                if image:
                    for volume in album.get("volumes") or ():
                        for item in volume:
                            track_id = str(item.get("id") if isinstance(item, dict) else item)
                            album_covers.setdefault(track_id, image)
    for source in reversed(data["sources"]):
        for storage in source.get("tracksStorages", []):
            template = storage.get("urlTemplate") or ""
            rows = list(storage.get("tracks", {}).items())
            rows.extend((entry.get("id"), entry) if isinstance(entry, dict) else (entry, entry)
                        for entry in storage.get("trackIds", []))
            for track_id, entry in rows:
                track_id = str(track_id)
                if not track_id.isascii() or not track_id.isdigit() or track_id in entries:
                    continue
                raw = entry.get("url", track_id) if isinstance(entry, dict) else entry
                if not isinstance(raw, (str, int)):
                    continue
                raw = str(raw)
                if "/" not in raw:
                    raw = template.replace("%%", raw)
                if not raw:
                    continue
                url = raw if "://" in raw else "https://" + raw
                if not is_audio_url(url):
                    continue
                version = entry.get("v") if isinstance(entry, dict) else None
                if version is not None:
                    parts = urlsplit(url)
                    query = dict(parse_qsl(parts.query))
                    query["v"] = str(version)
                    url = urlunsplit(parts._replace(query=urlencode(query)))
                meta = metadata.get(track_id, {})
                title = meta.get("title")
                version = meta.get("version")
                version = version.strip() if isinstance(version, str) else ""
                label = title if isinstance(title, str) else None
                if label and version and not recording_title_key(label).endswith(f"({metadata_key(version)})"):
                    label = f"{label} ({version})"
                entries[track_id] = (url, label)
                if recordings is None or not isinstance(title, str) or not title.strip():
                    continue
                duration = entry.get("durationMs") if isinstance(entry, dict) else None
                if type(duration) is not int or duration <= 0:
                    duration = meta.get("durationMs")
                artists = meta.get("artists")
                if type(duration) is not int or duration <= 0 or not isinstance(artists, list) or not artists:
                    continue
                credits = []
                for artist in artists:
                    artist_id = str(artist.get("id")) if isinstance(artist, dict) else ""
                    name = artist.get("name") if isinstance(artist, dict) else None
                    if not artist_id.isascii() or not artist_id.isdigit() or not isinstance(name, str) or not name.strip():
                        break
                    credits.append((artist_id, name.strip()))
                if len(credits) == len(artists):
                    cover = meta.get("coverUri")
                    cover = cover_url(cover) if isinstance(cover, str) else None
                    recordings[track_id] = ReplacementRecording(
                        title.strip(), tuple(credits), duration, version,
                        cover or album_covers.get(track_id),
                    )
    if not entries:
        raise ValueError("empty_index")
    return entries


def _refresh_index() -> None:
    global _entries, _recordings, _refresh_at
    profile = metrics.get()
    with _lock:
        if profile and getattr(profile, "fkcensor_index_loaded", False):
            return
        if time.monotonic() >= _refresh_at:
            try:
                with measure("fkcensor_index"), _opener.open(INDEX_URL, timeout=5) as response:
                    limit = 4 * 1024 * 1024
                    payload = response.read(limit + 1)
                if len(payload) > limit:
                    raise ValueError("index_too_large")
                recordings: dict[str, ReplacementRecording] = {}
                entries = _parse_index(json.loads(payload), recordings)
                _entries, _recordings = entries, recordings
                _refresh_at = time.monotonic() + 600
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                logger.warning("FkCensorData index update failed: %s", exc)
                _refresh_at = time.monotonic() + 60
        if profile and _entries:
            profile.fkcensor_index_loaded = True


def _lookup(track_id: str):
    _refresh_index()
    entries = _entries
    return entries.get(track_id), bool(entries)


def lookup_recording(track_id: str) -> ReplacementRecording | None:
    if not enabled():
        return None
    _refresh_index()
    return _recordings.get(track_id)


def replacement_title_matches(title: str, replacement_title: str | None) -> bool:
    if (requires_exact_metadata(title) or (replacement_title and requires_exact_metadata(replacement_title))):
        if not replacement_title or recording_title_key(replacement_title) != recording_title_key(title):
            return False
    return not (replacement_title and "explicit" in metadata_key(title) and "clean" in metadata_key(replacement_title))


def validate_audio(path: Path, duration_ms: int) -> str | None:
    try:
        if abs(round(MP3(path).info.length * 1000) - duration_ms) > AUTO_REVIEW_TOLERANCE_MS:
            return "duration_difference"
        ffmpeg = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        with measure("ffmpeg"):
            result = subprocess.run(
                [ffmpeg, "-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0", "-f", "null", "-"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        return "invalid_audio" if result.returncode else None
    except (OSError, ValueError, MP3Error, subprocess.TimeoutExpired):
        return "invalid_or_unavailable_audio"


@timed("fkcensor_download_and_validation")
def _download(track_id: str, title: str, duration_ms: int | None, path: Path):
    hit, loaded = _lookup(track_id)
    if not hit:
        return None, "not_listed" if loaded else "index_unavailable", None
    url, replacement_title = hit
    if not replacement_title_matches(title, replacement_title):
        return None, "unconfirmed_version", None
    if not duration_ms:
        return None, "unknown_duration", None

    keep = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _opener.open(url, timeout=8) as response, path.open("wb") as output:
            size = 0
            deadline = time.monotonic() + 45
            while chunk := response.read1(128 * 1024):
                size += len(chunk)
                if size > MAX_AUDIO_BYTES or time.monotonic() > deadline:
                    return None, "download_limit", None
                output.write(chunk)
        if issue := validate_audio(path, duration_ms):
            return None, issue, None
        keep = True
        return str(path), None, url
    except URLError as exc:
        return None, f"http_{exc.code}" if hasattr(exc, "code") else "download_error", None
    except (OSError, ValueError, MP3Error, subprocess.TimeoutExpired):
        return None, "invalid_or_unavailable_audio", None
    finally:
        if not keep:
            path.unlink(missing_ok=True)


@source_stage("fkcensor")
async def download_replacement(track_id: str, title: str, duration_ms: int | None, path: Path, *, force=False):
    if not force and not enabled():
        return None, None, None
    path, reason, url = await asyncio.to_thread(_download, str(track_id), title, duration_ms, path)
    if reason:
        logger.info("FkCensorData track %s: %s", track_id, reason)
    return path, reason, url
