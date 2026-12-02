"""Album queues and matching for MP3s supplied by the moderator."""

import asyncio
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from mutagen.mp3 import MP3, error as MP3Error

from backend import artist_import as imports, database as db
from backend.artist_catalog_store import (
    AUTO_REVIEW_TOLERANCE_MS, ArtistImportMatch, artist_credit_keys, recording_title_key,
    requires_exact_metadata,
)

TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024
MAX_ARCHIVE_FILES = 160
MAX_ARCHIVE_AUDIO_BYTES = 160 * 1024 * 1024


def ready_to_publish(row: dict) -> bool:
    expected = row["catalog_duration_ms"]
    actual = row["audio_duration_ms"]
    return bool(row["state"] == "found" and row["audio_source"] == "Telegram" and expected and actual
                and abs(actual - expected) <= AUTO_REVIEW_TOLERANCE_MS)


async def flagged_albums(batch_id: int) -> list[dict]:
    async with db.get_db() as conn, conn.execute(
        """SELECT a.album_id, a.title, COUNT(DISTINCT t.yandex_track_id) AS total,
                  COUNT(DISTINCT CASE WHEN i.state IN ('found', 'missing') THEN i.id END) AS pending
           FROM artist_import_batches b
           JOIN artist_catalog_albums a ON a.artist_key = b.artist_key
           JOIN artist_catalog_tracks t USING (artist_key, album_id)
           LEFT JOIN artist_import_items i ON i.batch_id = b.id AND i.source_id = t.yandex_track_id
                AND i.album_request_id IS NULL AND i.compare_existing = 0
           WHERE b.id = ?
           GROUP BY a.album_id, a.title
           HAVING total > 1 AND pending * 2 >= total
           ORDER BY pending DESC, a.title, a.album_id""", (batch_id,),
    ) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def get_album(batch_id: int, album_id: str) -> tuple[dict, list[dict]]:
    async with db.get_db() as conn:
        async with conn.execute(
            """SELECT a.title FROM artist_import_batches b
               JOIN artist_catalog_albums a ON a.artist_key = b.artist_key
               WHERE b.id = ? AND a.album_id = ?""", (batch_id, album_id),
        ) as cursor:
            album = await cursor.fetchone()
        if album is None:
            raise ValueError("Альбом больше не доступен в этой партии.")
        async with conn.execute(
            """SELECT i.*, t.yandex_track_id, t.title AS catalog_title, t.artist AS catalog_artist,
                      t.duration_ms AS catalog_duration_ms
               FROM artist_import_batches b
               JOIN artist_catalog_tracks t ON t.artist_key = b.artist_key
               LEFT JOIN artist_import_items i ON i.batch_id = b.id AND i.source_id = t.yandex_track_id
                    AND i.album_request_id IS NULL AND i.compare_existing = 0
               WHERE b.id = ? AND t.album_id = ? ORDER BY t.disc, t.position""", (batch_id, album_id),
        ) as cursor:
            rows = await cursor.fetchall()
    unique = {}
    for row in rows:
        unique.setdefault(row["yandex_track_id"], dict(row))
    return dict(album), list(unique.values())


def uploaded_files(upload: Path, name: str) -> list[tuple[str, Path]]:
    if Path(name).suffix.lower() == ".mp3":
        return [(name, upload)]
    if Path(name).suffix.lower() != ".zip":
        raise ValueError("Пришлите MP3 или обычный ZIP с MP3.")
    try:
        with ZipFile(upload) as archive:
            entries = [(entry, PurePosixPath(entry.filename.replace("\\", "/")))
                       for entry in archive.infolist() if not entry.is_dir()]
            entries = [(entry, path) for entry, path in entries
                       if path.suffix.lower() == ".mp3" and "__MACOSX" not in path.parts
                       and not path.name.startswith("._")]
            if not entries:
                raise ValueError("В ZIP нет MP3.")
            if len(entries) > MAX_ARCHIVE_FILES or sum(entry.file_size for entry, _ in entries) > MAX_ARCHIVE_AUDIO_BYTES:
                raise ValueError("В архиве слишком много аудио. Пришлите MP3 несколькими группами.")
            files = []
            for index, (entry, path) in enumerate(entries):
                if entry.file_size > imports.MAX_AUDIO_BYTES:
                    raise ValueError("В архиве есть MP3, который слишком велик для прослушивания через бота.")
                target = upload.parent / f"{index}.mp3"
                with archive.open(entry) as source, target.open("wb") as destination:
                    shutil.copyfileobj(source, destination)
                files.append((path.name, target))
            return files
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("Не удалось прочитать ZIP. Пришлите обычный архив без пароля или отдельные MP3.") from exc


def matches_album_tag(album_tag: str, album_title: str) -> bool:
    if not album_tag:
        return False
    tag = recording_title_key(album_tag)
    expected = recording_title_key(album_title)
    if tag == expected:
        return True
    # Yandex can include a version suffix in the catalog only, e.g. "(Live)".
    return requires_exact_metadata(album_title) and tag == expected.rsplit(" (", 1)[0]


def matches_track(row: dict, title: str, artist: str, from_album: bool) -> bool:
    for name, credit in ((row["catalog_title"], row["catalog_artist"]), (row["title"], row["artist"])):
        if not name or not credit:
            continue
        match = ArtistImportMatch(credit, name, row["catalog_duration_ms"])
        if match.matches(title, artist or credit):
            return True
        if requires_exact_metadata(name):
            base, version = recording_title_key(name).rsplit(" (", 1)
            plain_version = f"{base} {version.removesuffix(')')}"
            if ArtistImportMatch(credit, plain_version, row["catalog_duration_ms"]).matches(title, artist or credit):
                return True
            # The album tag identifies editions whose title tags omit the version.
            if from_album and ArtistImportMatch(credit, base, row["catalog_duration_ms"]).matches(title, artist or credit):
                return True
    return False


def identify_file(path: Path, name: str, album: dict, tracks: list[dict]) -> tuple[dict | None, str]:
    try:
        audio = MP3(path)
        duration = round(audio.info.length * 1000)
    except (MP3Error, OSError, ValueError):
        return None, "не удалось прочитать MP3"
    tags = audio.tags or {}
    title = str(tags.get("TIT2", "")).strip()
    artist = str(tags.get("TPE1", "")).strip()
    album_tag = str(tags.get("TALB", "")).strip()
    from_album = matches_album_tag(album_tag, album["title"])
    if not title:
        title = Path(name).stem
    matches = [row for row in tracks if matches_track(row, title, artist, from_album)]
    if not matches and not tags.get("TIT2"):
        unnumbered = re.sub(r"^\d{1,3}\s*[.\-_)]+\s*", "", title)
        if unnumbered != title:
            matches = [row for row in tracks if matches_track(row, unnumbered, artist, from_album)]
    if artist:
        matches = [row for row in matches if artist_credit_keys(artist) in
                   (artist_credit_keys(row["catalog_artist"]), artist_credit_keys(row["artist"]))]
    if not matches:
        return None, "название или версия не совпали"
    fitting = [row for row in matches if row["catalog_duration_ms"] and
               abs(duration - row["catalog_duration_ms"]) <= AUTO_REVIEW_TOLERANCE_MS]
    if not fitting:
        return None, "длительность неизвестна или отличается больше чем на 7 с"
    if len(fitting) != 1:
        return None, "подходит к нескольким трекам"
    return fitting[0], ""


@dataclass
class UploadResult:
    attached: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    uncertain: list[tuple[str, str]] = field(default_factory=list)


async def attach_files(upload: Path, name: str, batch_id: int, album_id: str) -> UploadResult:
    album, tracks = await get_album(batch_id, album_id)
    files = await asyncio.to_thread(uploaded_files, upload, name)
    matches = []
    for filename, path in files:
        row, issue = await asyncio.to_thread(identify_file, path, filename, album, tracks)
        matches.append((filename, path, row, issue))
    duplicates = Counter(row["yandex_track_id"] for _, _, row, _ in matches if row is not None)
    result = UploadResult()
    for filename, path, row, issue in matches:
        if row is None:
            result.uncertain.append((filename, issue))
        elif row["state"] not in {"found", "missing"} or row["audio_source"] == "Telegram":
            result.ignored.append(filename)
        elif duplicates[row["yandex_track_id"]] > 1:
            result.uncertain.append((filename, "несколько файлов для одного трека"))
        else:
            destination = imports.staged_path(row["id"])
            try:
                await asyncio.to_thread(shutil.copyfile, path, destination)
                audio = await asyncio.to_thread(imports.prepare_audio, destination, row, "Telegram")
                await imports.replace_candidate(row, audio)
            except (OSError, ValueError) as exc:
                imports.remove_staged(destination)
                result.uncertain.append((filename, str(exc)))
            else:
                result.attached.append(row["title"])
    return result
