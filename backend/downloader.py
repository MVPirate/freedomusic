import os
import asyncio
import yt_dlp
import requests
import json
import random
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
import logging
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
import uuid
import re
import time
from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from backend.fkcensor import validate_audio
from backend.refresh_soundcloud_cookies import ExpiredSoundCloudCookie, soundcloud_cookie_snapshot
from backend.import_runtime import (
    catalog_state, mark, metrics, record_hitmo_event, rejected_candidate_key, soundcloud_rate_limited,
    source_stage, timed, transient,
)

# Общие функции очистки/сравнения названий, проверки версий и длительности живут в hitmo_parser.py
try:
    from .artist_catalog_store import AUTO_REVIEW_TOLERANCE_MS, requires_exact_metadata, strip_cosmetic_version_labels
    from .hitmo_parser import (
        split_artists, clean_title, build_search_queries, match_track, norm, download_from_hitmo,
        duration_ok, mp3_length, has_bad_marker, has_censored_label, candidate_url_key,
    )
except ImportError:  # модуль запущен не как пакет (backend/ добавлен в sys.path)
    from artist_catalog_store import AUTO_REVIEW_TOLERANCE_MS, requires_exact_metadata, strip_cosmetic_version_labels
    from hitmo_parser import (
        split_artists, clean_title, build_search_queries, match_track, norm, download_from_hitmo,
        duration_ok, mp3_length, has_bad_marker, has_censored_label, candidate_url_key,
    )

logger = logging.getLogger(__name__)
_sc_cookie_log_lock = Lock()
_sc_cookies_logged = False


def _sc_cookiefile() -> Path | None:
    global _sc_cookies_logged
    configured = os.getenv("SOUNDCLOUD_COOKIES", "").strip()
    if not configured:
        return None
    path = Path(configured)
    with _sc_cookie_log_lock:
        if path.is_file():
            return path
        if not _sc_cookies_logged:
            logger.warning("SoundCloud: настроенный файл cookies недоступен")
            _sc_cookies_logged = True
    return None


class _SoundCloudCookieLogger:
    def debug(self, message):
        if "Logging in" in message:
            logger.debug("SoundCloud: yt-dlp подтвердил вход")

    def warning(self, message):
        if "authorization token is invalid" in message.lower():
            logger.warning("SoundCloud: cookie_auth_rejected")
        elif "only available for registered users" in message.lower():
            logger.warning("SoundCloud: cookie_download_requires_login")

    def error(self, message):
        pass  # The caller classifies the exception without logging credentials.


@contextmanager
def _sc_ydl(options):
    global _sc_cookies_logged
    path = _sc_cookiefile()
    snapshot = None
    expired = False
    if path:
        try:
            snapshot = soundcloud_cookie_snapshot(path)
        except ExpiredSoundCloudCookie:
            expired = True
        except (OSError, ValueError):
            pass
        with _sc_cookie_log_lock:
            if not _sc_cookies_logged:
                if snapshot:
                    logger.info("SoundCloud: cookies загружены")
                elif expired:
                    logger.warning("SoundCloud: cookie_auth_expired")
                else:
                    logger.warning("SoundCloud: файл cookies не читается или oauth_token отсутствует")
                _sc_cookies_logged = True
    if snapshot:
        options = {**options, "cookiefile": StringIO(snapshot), "logger": _SoundCloudCookieLogger(),
                   "no_warnings": False}
    else:
        options = {"logger": _SoundCloudCookieLogger(), **options}
    limited = False
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            urlopen = downloader.urlopen

            def open_request(request):
                nonlocal limited
                try:
                    return _sc_api_request(urlopen, request)
                except SoundCloudUnavailable as exc:
                    limited = str(exc) == "rate_limited"
                    raise

            downloader.urlopen = open_request
            yield downloader
    except Exception as exc:
        if limited:
            raise SoundCloudUnavailable("rate_limited") from None
        if re.search(r"\bHTTP Error 429\b", str(exc)):
            response = _sc_response(exc)
            _sc_record_429(getattr(response, "url", "") or "")
            _sc_pause(429, delay=_sc_retry_after(response))
            raise SoundCloudUnavailable("rate_limited") from None
        if snapshot:
            issue = str(exc)
            if re.search(r"\bHTTP Error 401\b", issue):
                logger.warning("SoundCloud: cookie_auth_401")
            elif re.search(r"\bHTTP Error 403\b", issue):
                logger.warning("SoundCloud: cookie_access_403")
            elif "DRM" in issue:
                logger.info("SoundCloud: drm_with_cookies")
        raise
    if limited:
        raise SoundCloudUnavailable("rate_limited")

BASE_DIR = Path(__file__).resolve().parent.parent
UPLOADS_DIR = BASE_DIR / "uploads"
FFMPEG_PATH = "/usr/bin/ffmpeg"
TRUSTED_FILE = Path(__file__).resolve().parent / "trusted_artists.json"
PROXIES_FILE = Path(__file__).resolve().parent / "proxies.txt"

SC_MAX_DOWNLOAD_ATTEMPTS = 4   # сколько кандидатов максимум пробуем скачать на один трек
SC_MAX_QUERIES = 4             # сколько вариантов поискового запроса максимум
SC_COOLDOWN_SECONDS = 120
SC_API_BACKOFF_SECONDS = (2, 4, 8)
SC_API_MAX_INLINE_WAIT = 60
SC_METADATA_FORBIDDEN_LIMIT = 3
_sc_retry_at = 0.0
_sc_pause_status = 0
_sc_cooldown_lock = Lock()
_sc_metadata_forbidden_urls: set[str] = set()
_sc_api_lock = Lock()
_sc_api_next_request = 0.0
_sc_api_resume_at = 0.0
_sc_429_count = 0
_sc_429_log_at = 0.0


class SoundCloudForbidden(Exception):
    pass


class SoundCloudUnavailable(Exception):
    pass


class SoundCloudCandidateUnavailable(Exception):
    """The selected recording cannot be downloaded."""


def soundcloud_cooldown_remaining() -> float:
    return max(0.0, _sc_retry_at - monotonic())


def _sc_in_cooldown() -> bool:
    return soundcloud_cooldown_remaining() > 0


def _sc_cooldown_issue():
    return "rate_limited" if _sc_pause_status == 429 else "cooldown"


def _sc_api_interval():
    try:
        return 1 / max(0.1, min(2.0, float(os.getenv("SOUNDCLOUD_API_RPS", "1"))))
    except ValueError:
        return 1.0


def _sc_record_429(url):
    global _sc_429_count, _sc_429_log_at
    mark("soundcloud_http_429")
    with _sc_api_lock:
        now = monotonic()
        _sc_429_count += 1
        if now < _sc_429_log_at:
            return
        count = _sc_429_count
        _sc_429_count = 0
        _sc_429_log_at = now + 60
    endpoint = urlsplit(url)
    logger.warning("SoundCloud rate_limited status=429 count=%s endpoint=%s%s",
                   count, endpoint.hostname or "", endpoint.path)


def _sc_api_request(urlopen, request):
    global _sc_api_next_request, _sc_api_resume_at
    url = request if isinstance(request, str) else getattr(request, "url", None) or request.full_url
    if urlsplit(url).hostname != "api-v2.soundcloud.com":
        return urlopen(request)
    method = "GET" if isinstance(request, str) else getattr(request, "method", None) or request.get_method()
    backoffs = (*SC_API_BACKOFF_SECONDS, None) if method in {"GET", "HEAD"} else (None,)
    for backoff in backoffs:
        while True:
            if _sc_in_cooldown() and _sc_cooldown_issue() == "rate_limited":
                raise SoundCloudUnavailable("rate_limited")
            with _sc_api_lock:
                now = monotonic()
                wait = max(_sc_api_next_request, _sc_api_resume_at) - now
                if wait <= 0:
                    _sc_api_next_request = now + _sc_api_interval()
                    break
            time.sleep(wait)
        try:
            return urlopen(request)
        except YdlHTTPError as exc:
            if exc.status != 429:
                raise
            retry_after = _sc_retry_after(exc.response)
            exc.close()
            _sc_record_429(url)
            if backoff is None or (retry_after or 0) > SC_API_MAX_INLINE_WAIT:
                _sc_pause(429, delay=retry_after)
                raise SoundCloudUnavailable("rate_limited") from None
            with _sc_api_lock:
                _sc_api_resume_at = max(_sc_api_resume_at, monotonic() + max(backoff, retry_after or 0))


def _sc_pause(status_code: int = 403, *, delay: float | None = None, reason: str = "search_or_download") -> None:
    global _sc_retry_at, _sc_pause_status
    delay = SC_COOLDOWN_SECONDS if delay is None else delay
    with _sc_cooldown_lock:
        deadline = monotonic() + delay
        if deadline <= _sc_retry_at and (_sc_pause_status == 429 or status_code != 429):
            return
        new_rate_pause = status_code == 429 and (_sc_pause_status != 429 or monotonic() >= _sc_retry_at)
        _sc_retry_at = max(_sc_retry_at, deadline)
        _sc_pause_status = status_code
        remaining = _sc_retry_at - monotonic()
    catalog_state().extend_pause("soundcloud", "rate_limited" if status_code == 429 else f"http_{status_code}", remaining)
    if status_code != 429:
        logger.warning("SoundCloud pause status=%s reason=%s seconds=%.1f", status_code, reason, delay)
    elif new_rate_pause:
        with _sc_api_lock:
            additional = _sc_429_count
        logger.warning("SoundCloud pause status=429 state=rate_limited seconds=%.1f additional_429=%s",
                       remaining, additional)


def _sc_response(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        response = getattr(exc, "response", None)
        if response is not None:
            return response
        exc_info = getattr(exc, "exc_info", None)
        exc = getattr(exc, "cause", None) or exc.__cause__ or (exc_info[1] if exc_info else None)


def _sc_retry_after(response):
    headers = getattr(response, "headers", None) or {}
    raw = headers.get("Retry-After")
    retry = None
    if raw:
        try:
            retry = float(int(raw)) if raw.isdigit() else parsedate_to_datetime(raw).timestamp() - time.time()
            retry = max(1.0, retry)
        except (TypeError, ValueError, OverflowError):
            pass
    return retry


def _sc_http_failure(exc, stage, target):
    response = _sc_response(exc)
    status_match = re.search(r"\bHTTP Error (403|429)\b", str(exc))
    endpoint = urlsplit(getattr(response, "url", "") or "")
    retry = _sc_retry_after(response)
    logger.warning("SoundCloud request stage=%s target=%s endpoint=%s status=%s retry_after=%s",
                   stage, target, f"{endpoint.hostname or ''}{endpoint.path}" or "unknown",
                   getattr(response, "status", None) or (status_match[1] if status_match else "unknown"), retry)
    return retry


def _sc_forbidden(error: Exception) -> bool:
    return bool(re.search(r"\bHTTP Error 403\b", str(error)))

# SoundCloud в свежих yt-dlp ходит через имперсонацию браузера (curl_cffi). Без неё на VPS
# страница артиста/поиск может вернуть пусто/403 — а локально (yt-dlp[default] + curl_cffi) всё работало.
try:
    import curl_cffi  # noqa: F401
except ImportError:
    logger.warning(
        "curl_cffi не установлен: SoundCloud может отдавать пустой результат/403. "
        "Установи: pip install -U \"yt-dlp[default,curl-cffi]\" и перезапусти бота."
    )


def _load_proxies() -> list[str]:
    """Загружает список прокси из backend/proxies.txt (построчно)."""
    if not PROXIES_FILE.exists():
        return []
    try:
        with open(PROXIES_FILE, 'r', encoding='utf-8') as f:
            return [line.strip() for line in f if line.strip() and not line.strip().startswith('#')]
    except Exception as e:
        logger.error(f"Ошибка чтения proxies.txt: {e}")
        return []

def _get_ydl_opts(base_path: Path):
    return {
        'format': 'bestaudio/best',
        'outtmpl': str(base_path) + '.%(ext)s',
        'ffmpeg_location': str(FFMPEG_PATH),
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'writethumbnail': True,
        'js_runtimes': {'node': {}, 'deno': {}},
        'retries': 3,
        'fragment_retries': 3,
        'socket_timeout': 60,
        'postprocessors': [
            {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '192'},
            {'key': 'EmbedThumbnail', 'already_have_thumbnail': False}
        ],
    }


# ============================================================
# ТЕГИ И ОБЛОЖКИ (общие хелперы)
# ============================================================
def _ensure_id3(file_path: str) -> None:
    """Если у mp3 нет ID3-заголовка (сырые файлы Яндекса/Hitmo) — создаём пустой."""
    from mutagen.id3 import ID3, ID3NoHeaderError
    try:
        ID3(file_path)
    except ID3NoHeaderError:
        ID3().save(file_path)

def _has_cover(file_path: str) -> bool:
    try:
        from mutagen.id3 import ID3
        return bool(ID3(file_path).getall('APIC'))
    except Exception:
        return False

def embed_cover_bytes(file_path: str, raw: bytes) -> bool:
    """Любую картинку -> JPEG <=320px (лимиты Telegram) -> APIC в mp3."""
    try:
        from PIL import Image
        from io import BytesIO
        from mutagen.id3 import ID3, APIC
        img = Image.open(BytesIO(raw)).convert("RGB")
        img.thumbnail((320, 320))
        out = BytesIO()
        img.save(out, format="JPEG", quality=85)
        _ensure_id3(file_path)
        tags = ID3(file_path)
        tags.delall('APIC')
        tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=out.getvalue()))
        tags.save(file_path)
        return True
    except Exception as e:
        logger.error(f"Не удалось вшить обложку в {file_path}: {e}")
        return False


# ============================================================
# SOUNDCLOUD (запасной источник)
# ============================================================
def _sc_candidate_ok(entry: dict, artist: str, title: str, duration: int, check_artist: bool = True,
                     allow_short: bool = False) -> bool:
    etitle = entry.get('title') or ''
    if not etitle:
        return False
    if has_bad_marker(etitle, title):
        return False  # slowed / 8D / remix / live / cover ... (если этого нет в самом запросе)
    dur = entry.get('duration') or 0
    if dur and dur < 60 and not allow_short:
        return False  # 30-секундные Go+ превью и обрывки
    if duration and dur and not duration_ok(dur, duration):
        return False  # замедленные/ускоренные/удлинённые версии
    signature = f"{entry.get('uploader') or ''} - {etitle}"
    return match_track(signature, artist if check_artist else "", title)

@timed("soundcloud_search")
def _sc_search(query: str, limit: int = 10) -> list[dict]:
    try:
        with _sc_ydl({'quiet': True, 'extract_flat': True, 'socket_timeout': 10,
                               'retries': 1, 'extractor_retries': 0}) as ydl:
            result = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
        return [e for e in ((result or {}).get('entries') or []) if e]
    except SoundCloudUnavailable:
        raise
    except Exception as e:
        if _sc_forbidden(e):
            _sc_http_failure(e, "search", "scsearch")
            raise SoundCloudForbidden("поиск вернул HTTP 403") from e
        if re.search(r"timed?\s*out|timeout", str(e), re.I):
            raise SoundCloudUnavailable("timeout") from e
        logger.error(f"Ошибка поиска SoundCloud: {type(e).__name__}")
        raise SoundCloudUnavailable("network") from e

def _sc_list_page(page_url: str) -> list[dict]:
    try:
        with _sc_ydl({'quiet': True, 'extract_flat': True, 'socket_timeout': 10,
                               'retries': 1, 'extractor_retries': 0}) as ydl:
            result = ydl.extract_info(page_url, download=False)
        return [e for e in ((result or {}).get('entries') or []) if e]
    except SoundCloudUnavailable:
        raise
    except Exception as e:
        if _sc_forbidden(e):
            _sc_http_failure(e, "artist_listing", urlsplit(page_url).path)
        logger.error(f"Ошибка чтения страницы SoundCloud: {type(e).__name__}")
        return []

def _sc_webpage_url(url: str) -> str | None:
    try:
        with _sc_ydl({'quiet': True, 'no_warnings': True, 'socket_timeout': 8,
                               'retries': 0, 'extractor_retries': 0}) as ydl_meta:
            info = ydl_meta.extract_info(url, download=False, process=False)
            if info:
                return info.get('webpage_url') or info.get('permalink_url')
    except SoundCloudUnavailable:
        raise
    except Exception as exc:
        if _sc_forbidden(exc):
            _sc_http_failure(exc, "resolve_url", urlsplit(url).path)
    return None

@timed("soundcloud_download")
def _sc_download(url: str, ydl_opts: dict, base_path: Path) -> str | None:
    proxy_list = _load_proxies()
    opts = dict(ydl_opts)
    if proxy_list:
        opts['proxy'] = random.choice(proxy_list)
        logger.info("SoundCloud: использую настроенный прокси.")
    try:
        with _sc_ydl(opts) as ydl:
            ydl.download([url])
        mp3_path = base_path.with_suffix('.mp3')
        if mp3_path.exists():
            return str(mp3_path)
    except SoundCloudUnavailable:
        raise
    except Exception as e:
        if "DRM" in str(e):
            logger.info(f"SoundCloud: трек защищён DRM, беру следующего кандидата")
            raise SoundCloudCandidateUnavailable("drm") from e
        elif _sc_forbidden(e):
            _sc_http_failure(e, "download", urlsplit(url).path)
            raise SoundCloudForbidden("загрузка вернула HTTP 403") from e
        else:
            logger.warning(f"SoundCloud: не удалось скачать: {type(e).__name__}")
            if re.search(r"timed?\s*out|timeout", str(e), re.I):
                raise SoundCloudUnavailable("timeout") from e
    return None

def is_soundcloud_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return parsed.scheme in {"http", "https"} and (host == "soundcloud.com" or host.endswith(".soundcloud.com"))
    except ValueError:
        return False


def _sc_public_url(url: str) -> bool:
    return is_soundcloud_url(url) and urlsplit(url).hostname in {"soundcloud.com", "www.soundcloud.com"}


def _sc_track_artist(info: dict) -> str:
    names = info.get("artists")
    if isinstance(names, list) and names and all(isinstance(name, str) for name in names):
        return ", ".join(names)
    return info.get("artist") or info.get("uploader") or ""


def _sc_trusted_page(artist: str) -> tuple[str | None, str]:
    if TRUSTED_FILE.exists():
        try:
            with TRUSTED_FILE.open(encoding="utf-8-sig") as file:
                trusted = {name.lower(): url for name, url in json.load(file).items()}
            for name in [artist] + split_artists(artist):
                if name.lower() in trusted:
                    return trusted[name.lower()], name
        except Exception as exc:
            logger.error("Ошибка чтения белого списка: %s", exc)
    return None, ""


class _SoundCloudMetadataLogger(logging.LoggerAdapter):
    def error(self, msg, *args, **kwargs):
        # yt-dlp logs before raising. The caller reports the failure once.
        self.debug(msg, *args, **kwargs)


@timed("soundcloud_metadata")
def inspect_soundcloud_metadata(url: str, match, *, details: dict | None = None) -> str:
    if not _sc_public_url(url):
        return "mismatch"
    if _sc_in_cooldown():
        return _sc_cooldown_issue()
    try:
        with _sc_ydl({
            "quiet": True, "noplaylist": True, "skip_download": True,
            "ignore_no_formats_error": True, "socket_timeout": 8, "retries": 0, "extractor_retries": 0,
            "no_warnings": True, "logger": _SoundCloudMetadataLogger(logger),
        }) as downloader:
            info = downloader.extract_info(url, download=False, process=False)
    except SoundCloudUnavailable as exc:
        return str(exc)
    except yt_dlp.utils.DownloadError as exc:
        if _sc_forbidden(exc):
            _sc_http_failure(exc, "track_metadata", urlsplit(url).path)
            with _sc_cooldown_lock:
                _sc_metadata_forbidden_urls.add(urlsplit(url).path.rstrip("/").casefold())
                should_pause = len(_sc_metadata_forbidden_urls) >= SC_METADATA_FORBIDDEN_LIMIT
                if should_pause:
                    _sc_metadata_forbidden_urls.clear()
            if should_pause:
                _sc_pause(403, reason="distinct_track_metadata_403")
            return "http_403"
        if re.search(r"timed?\s*out|timeout", str(exc), re.I):
            return "timeout"
        return "unavailable"
    with _sc_cooldown_lock:
        _sc_metadata_forbidden_urls.clear()
    if not info or not info.get("title") or info.get("_type") in {"playlist", "multi_video", "url", "url_transparent"}:
        return "unavailable"
    resolved = info.get("webpage_url") or url
    if not is_soundcloud_url(resolved):
        return "mismatch"
    if match.excluded_url and candidate_url_key(resolved) == candidate_url_key(match.excluded_url):
        return "mismatch"
    label = info["title"]
    artist = _sc_track_artist(info)
    if details is not None:
        details.update(expected_title=match.title, expected_artist=match.artist,
                       source_title=label, source_artist=artist, source_duration=info.get("duration"))
    observed_label = strip_cosmetic_version_labels(label) if match.playlist_metadata else label
    if has_censored_label(observed_label, match.title) or has_bad_marker(observed_label, match.title):
        if details is not None:
            details["reason"] = "version_label_conflict"
        return "mismatch"
    if match.matches(label, artist):
        return "match"
    trusted_url, trusted_artist = _sc_trusted_page(match.artist)
    uploader_url = info.get("uploader_url") or ""
    if (trusted_url and _sc_public_url(trusted_url)
            and uploader_url.rstrip("/").casefold() == trusted_url.rstrip("/").casefold()
            and match.matches(label, trusted_artist)):
        return "match"
    if details is not None:
        details["reason"] = match.mismatch(label, artist)
    return "mismatch"


def check_soundcloud_metadata(url: str, match) -> bool | None:
    result = inspect_soundcloud_metadata(url, match)
    if result in ("match", "mismatch"):
        return result == "match"
    return None


def _iter_matches(artist: str, title: str, duration: int, prefer_uncensored=False,
                  *, candidate_match=None, evidence=None) -> Iterator[str]:
    """Перебирает подходящие ссылки, запрашивая следующий источник только при необходимости."""
    seen = {candidate_url_key(candidate_match.excluded_url)} if candidate_match and candidate_match.excluded_url else set()

    def match_entries(entries: list[dict], check_artist: bool = True, trusted_artist: str = "") -> Iterator[str]:
        ranked = []
        for entry in entries:
            webpage = entry.get('webpage_url') or ''
            url = webpage if _sc_public_url(webpage) else entry.get('url')
            allow_short = prefer_uncensored and 0 < duration < 60
            if not url:
                continue
            label = entry.get("title") or ""
            exact = bool(candidate_match and candidate_match.matches(
                label, trusted_artist or _sc_track_artist(entry),
            ))
            duration_filter = 0 if candidate_match else duration
            if not exact and not _sc_candidate_ok(entry, artist, title, duration_filter, check_artist, allow_short):
                continue
            observed_label = strip_cosmetic_version_labels(label) if candidate_match and candidate_match.playlist_metadata else label
            if prefer_uncensored and (not is_soundcloud_url(url) or has_censored_label(observed_label, title)):
                continue
            if candidate_match and candidate_match.confirmed_only and not _sc_public_url(url):
                url = _sc_webpage_url(url)
                if not url or not _sc_public_url(url):
                    continue
            key = candidate_url_key(url)
            if key in seen:
                continue
            seen.add(key)
            if candidate_match is None:
                yield url
            else:
                evidence[url] = exact
                ranked.append((not exact, candidate_match.difference(entry.get("duration") or 0), url))
        for _, _, url in sorted(ranked):
            yield url

    # --- ПРОВЕРКА БЕЛОГО СПИСКА (по полной строке артистов и по каждому артисту отдельно) ---
    artist_url, trusted_artist = _sc_trusted_page(artist)

    # 1. Официальная страница артиста — артиста внутри не проверяем, он и так «свой»
    if artist_url and (not prefer_uncensored or is_soundcloud_url(artist_url)):
        logger.info("⭐ %s в белом списке. Ищу на официальной странице.", trusted_artist)
        yield from match_entries(_sc_list_page(f"{artist_url}/tracks"), check_artist=False, trusted_artist=trusted_artist)

    # 2. Общий поиск: несколько вариантов запроса (главный артист + чистое название, все артисты, первые слова, ...)
    for query in build_search_queries(artist, title, limit=SC_MAX_QUERIES):
        yield from match_entries(_sc_search(query, 10))

    # 3. Фолбэк по исполнителю: берём топ его треков и ищем среди них нужное название
    main_artist = (split_artists(artist) or [""])[0]
    if main_artist and norm(main_artist) != "unknown":
        logger.info(f"SoundCloud: фолбэк-поиск по исполнителю '{main_artist}'")
        yield from match_entries(_sc_search(main_artist, 25))


def _download_candidate(url: str, destination: Path, duration: int, *, bounded: bool = False) -> str | None:
    # Свой временный каталог у каждой попытки: yt-dlp не переиспользует чужой .part.
    with TemporaryDirectory(dir=destination.parent) as temp_dir:
        base_path = Path(temp_dir) / "audio"
        options = _get_ydl_opts(base_path)
        if bounded:
            options.update(socket_timeout=10, retries=1, fragment_retries=1, extractor_retries=0,
                           noprogress=True, writethumbnail=False, postprocessors=options["postprocessors"][:1])
        path = _sc_download(url, options, base_path)
        if not path:
            return None
        real_duration = mp3_length(path)
        if not real_duration or not duration_ok(real_duration, duration):
            logger.warning(
                "SoundCloud: неподходящая длительность (%.0f с, ожидалось ~%s с): %s",
                real_duration, duration or "?", url,
            )
            return None
        Path(path).replace(destination)
    return str(destination)


def _sync_download(artist: str, title: str, filename: str, duration: int = 0, *,
                   uploads_dir: Path = UPLOADS_DIR, prefer_uncensored=False,
                   candidate_match=None) -> tuple[str | None, str | None, str | None]:
    if _sc_in_cooldown():
        return None, _sc_cooldown_issue(), None
    uploads_dir.mkdir(parents=True, exist_ok=True)
    destination = uploads_dir / f"{(filename or 'track')[:55]}_{uuid.uuid4().hex[:12]}.mp3"
    attempts = 0
    forbidden = 0
    evidence = {}
    best = None
    temporary_issue = None
    urls = (_iter_matches(artist, title, duration, prefer_uncensored, candidate_match=candidate_match, evidence=evidence)
            if candidate_match else _iter_matches(artist, title, duration, prefer_uncensored))
    try:
        for attempts, url in enumerate(urls, start=1):
            expected_duration_ms = candidate_match.duration_ms if candidate_match else None
            if candidate_match and candidate_match.confirmed_only:
                if attempts > SC_MAX_DOWNLOAD_ATTEMPTS:
                    break
                rejected_key = rejected_candidate_key("soundcloud", candidate_url_key(url), candidate_match)
                if not candidate_match.use_provider_duration and catalog_state().read(rejected_key):
                    mark("candidate_rejection_cache_hit")
                    continue
                details = {}
                metadata = inspect_soundcloud_metadata(url, candidate_match, details=details)
                if metadata != "match":
                    if metadata == "rate_limited":
                        raise SoundCloudUnavailable(metadata)
                    if metadata != "mismatch":
                        temporary_issue = metadata
                    else:
                        mark("soundcloud_rejected_before_download")
                    if candidate_match.diagnostic_id is not None:
                        logger.info("SoundCloud: track=%s stage=metadata result=%s path=%s details=%r",
                                    candidate_match.diagnostic_id, metadata, urlsplit(url).path, details)
                    continue
                seconds = details.get("source_duration")
                if candidate_match.use_provider_duration and isinstance(seconds, (int, float)) and seconds >= 60:
                    expected_duration_ms = round(seconds * 1000)
                elif isinstance(seconds, (int, float)) and seconds and candidate_match.difference(seconds) > 15000:
                    mark("soundcloud_rejected_before_download")
                    if candidate_match.diagnostic_id is not None:
                        logger.info("SoundCloud: track=%s stage=metadata reason=duration_difference "
                                    "path=%s expected_ms=%s observed_seconds=%s",
                                    candidate_match.diagnostic_id, urlsplit(url).path, candidate_match.duration_ms, seconds)
                    continue
                evidence[url] = True
            if _sc_in_cooldown():
                if best is None:
                    return None, _sc_cooldown_issue(), None
                break
            try:
                target = destination.with_suffix(".candidate.mp3") if candidate_match else destination
                options = {"bounded": True} if candidate_match and candidate_match.confirmed_only else {}
                download_started = monotonic()
                path = _download_candidate(url, target, 0 if candidate_match else duration, **options)
                download_seconds = monotonic() - download_started
            except SoundCloudForbidden as exc:
                if str(exc) == "http_429":
                    raise
                forbidden += 1
                temporary_issue = "http_403"
                if forbidden >= 2:
                    raise
                logger.info("SoundCloud: кандидат вернул HTTP 403, проверяю другую запись.")
            except SoundCloudCandidateUnavailable as exc:
                logger.info("SoundCloud: track=%s stage=download result=%s path=%s",
                            getattr(candidate_match, "diagnostic_id", None), exc, urlsplit(url).path)
            except SoundCloudUnavailable as exc:
                if str(exc) == "rate_limited":
                    raise
                temporary_issue = str(exc)
            else:
                if path:
                    if candidate_match is None:
                        return path, None, url if _sc_public_url(url) else (_sc_webpage_url(url) or url)
                    if candidate_match.confirmed_only:
                        issue = validate_audio(Path(path), expected_duration_ms)
                        if issue:
                            if profile := metrics.get():
                                profile.add("soundcloud_rejected_download", download_seconds)
                            Path(path).unlink(missing_ok=True)
                            if issue == "duration_difference" and not candidate_match.use_provider_duration:
                                catalog_state().write(rejected_key, issue, 1800)
                            continue
                    seconds = mp3_length(path)
                    if candidate_match.use_provider_duration:
                        error = abs(seconds * 1000 - expected_duration_ms)
                    else:
                        error = candidate_match.difference(seconds)
                    score = (not evidence[url], error)
                    if best is None or score < best[0]:
                        Path(path).replace(destination)
                        best = score, url
                    else:
                        Path(path).unlink(missing_ok=True)
                    if evidence[url] and error <= AUTO_REVIEW_TOLERANCE_MS:
                        break
                elif candidate_match and candidate_match.confirmed_only and not temporary_issue:
                    temporary_issue = "download_error"
            if attempts >= SC_MAX_DOWNLOAD_ATTEMPTS:
                break
    except SoundCloudForbidden as exc:
        if str(exc) != "http_429":
            _sc_pause(reason="search_or_distinct_download_403")
        if best is None:
            return None, "rate_limited" if soundcloud_rate_limited(str(exc)) else "forbidden", None
    except SoundCloudUnavailable as exc:
        temporary_issue = str(exc)

    if best is not None:
        score, url = best
        candidate_match.confirmed = not score[0]
        return str(destination), None, url if _sc_public_url(url) else (_sc_webpage_url(url) or url)

    logger.info(f"SoundCloud: ничего не подошло для {artist} - {title} (попыток скачивания: {attempts})")
    return None, temporary_issue or ("not_found" if candidate_match and candidate_match.confirmed_only else "error"), None

@source_stage("soundcloud")
async def download_track_from_youtube(artist: str, title: str, duration: int = 0, *,
                                      uploads_dir: Path = UPLOADS_DIR, prefer_uncensored=False,
                                      candidate_match=None) -> tuple[str | None, str | None, str | None]:
    """Имя оставлено прежним для совместимости (на деле — SoundCloud). duration (сек) — необязательная сверка длины."""
    safe_name = "".join(c for c in f"{artist} - {title}" if c.isalnum() or c in " -_").strip()
    return await asyncio.to_thread(_sync_download, artist, title, safe_name, duration,
                                   uploads_dir=uploads_dir, prefer_uncensored=prefer_uncensored,
                                   candidate_match=candidate_match)


# ============================================================
# ЕДИНАЯ ТОЧКА ВХОДА: SoundCloud -> Hitmo
# ============================================================
# Поиск аудио в SoundCloud/Hitmo, отдельно от метаданных Яндекса.
async def _download_review_issue(path, match, *, require_confirmation):
    duration = await asyncio.to_thread(mp3_length, path)
    if not duration:
        return "invalid_audio"
    if match.difference(duration) > AUTO_REVIEW_TOLERANCE_MS:
        return "duration_difference"
    if not match.confirmed and (require_confirmation or requires_exact_metadata(match.title)):
        return "unconfirmed_metadata"
    return None


async def download_hitmo_for_import(artist, title, uploads_dir, duration, **options):
    from backend.database import add_to_negative_cache, is_in_negative_cache, norm_key, normalize_artist

    match = options.get("candidate_match")
    excluded_url = match.excluded_url if match else ""
    scoped_search = bool(match and (
        match.preferred_hitmo_url or (excluded_url and candidate_url_key(excluded_url)[0] == "hitmo")
    ))
    use_cache = not scoped_search and not (match and match.allow_version_fallback)
    source = "hitmo_playlist_metadata_v2" if match and match.playlist_metadata else "hitmo"
    key = (norm_key(normalize_artist(artist)), norm_key(title), source)
    if use_cache and await is_in_negative_cache(*key):
        record_hitmo_event("cache_hits")
        return None, "negative_cache_hit", None
    result = await download_from_hitmo(artist, title, uploads_dir, duration, **options)
    if result[1] == "not_found":
        if scoped_search:
            return None, "no_alternative", None
        if use_cache:
            await add_to_negative_cache(*key)
    return result


async def download_track_smart(track: dict, *, uploads_dir: Path = UPLOADS_DIR,
                               prefer_uncensored=False, candidate_match=None,
                               validate_match=False, keep_review_candidate=False,
                               add_fallback_cover=True, hold_on_soundcloud=False,
                               soundcloud_only=False) -> tuple[str | None, str | None, str | None]:
    """track = {'artist', 'title', 'duration'?, ...}  ->  (file_path | None, err | None, source_url | None)."""
    artist = track.get('artist') or ''
    title = track.get('title') or ''
    duration = int(track.get('duration') or 0)
    last_err = None
    review_candidate = None
    match_options = {"candidate_match": candidate_match} if candidate_match is not None else {}

    # 1. SoundCloud — ОСНОВНОЙ источник (там 99% без цензуры)
    path, err, src = await download_track_from_youtube(artist, title, duration,
                                                       uploads_dir=uploads_dir, prefer_uncensored=prefer_uncensored,
                                                       **match_options)
    if path and validate_match:
        err = await _download_review_issue(
            path, candidate_match, require_confirmation=keep_review_candidate or candidate_match.confirmed_only,
        )
        if err:
            if keep_review_candidate and err != "invalid_audio":
                review_candidate = (path, err, src, candidate_match.confirmed)
            else:
                Path(path).unlink(missing_ok=True)
            path = None
    if path:
        return path, None, src
    last_err = err
    soundcloud_issue = "rate_limited" if soundcloud_rate_limited(err) else err or "not_found"
    if soundcloud_only:
        if review_candidate is not None:
            path, issue, url, candidate_match.confirmed = review_candidate
            return path, issue, url
        return None, soundcloud_issue, None
    check_hitmo_during_limit = candidate_match and candidate_match.allow_version_fallback and soundcloud_issue == "rate_limited"
    if hold_on_soundcloud and transient(soundcloud_issue) and not check_hitmo_during_limit:
        if review_candidate:
            Path(review_candidate[0]).unlink(missing_ok=True)
        return None, "rate_limited" if soundcloud_issue == "rate_limited" else f"SoundCloud: {soundcloud_issue}", None
    logger.info(f"SoundCloud не дал файл ({err}) для {artist} - {title}, пробую Hitmo")

    # 2. Hitmo — ЗАПАСНОЙ (через прокси, если SoundCloud не смог)
    try:
        if validate_match:
            candidate_match.confirmed = False
        cover_options = {} if add_fallback_cover else {"embed_provider_cover": False}
        path, err, src = await download_hitmo_for_import(artist, title, uploads_dir, duration,
                                                       prefer_uncensored=prefer_uncensored, **match_options, **cover_options)
        if err == "base_version_available" and review_candidate is None:
            return None, err, src
        if (err in {"version_label_conflict", "extra_artists"} and review_candidate is None
                and not transient(soundcloud_issue)):
            return None, err, None
        if err in {"circuit_breaker_open", "negative_cache_hit", "not_found"}:
            if err == "circuit_breaker_open":
                err = "circuit_breaker"
            elif err == "not_found":
                err = "hitmo_not_found"
            if review_candidate is None:
                return None, "rate_limited" if soundcloud_issue == "rate_limited" else err, None
        if path and validate_match:
            err = await _download_review_issue(
                path, candidate_match, require_confirmation=keep_review_candidate or candidate_match.confirmed_only,
            )
            if err:
                if keep_review_candidate and err != "invalid_audio":
                    new_score = (not candidate_match.confirmed, err == "duration_difference")
                    if review_candidate and new_score >= (not review_candidate[3],
                                                        review_candidate[1] == "duration_difference"):
                        Path(path).unlink(missing_ok=True)
                    else:
                        if review_candidate:
                            Path(review_candidate[0]).unlink(missing_ok=True)
                        review_candidate = (path, err, src, candidate_match.confirmed)
                else:
                    Path(path).unlink(missing_ok=True)
                path = None
        if path:
            if review_candidate:
                Path(review_candidate[0]).unlink(missing_ok=True)
            if add_fallback_cover:
                await asyncio.to_thread(ensure_track_has_cover, path, artist, title)
            return path, None, src
        last_err = err or last_err
    except Exception as e:
        logger.error(f"Hitmo упал на {artist} - {title}: {e}")
        if validate_match:
            err = "download_error"

    if review_candidate:
        path, issue, url, candidate_match.confirmed = review_candidate
        return path, issue, url
    if soundcloud_issue == "rate_limited":
        return None, soundcloud_issue, None
    if validate_match:
        return None, f"SoundCloud: {soundcloud_issue}; Hitmo: {err or 'not_found'}", None
    return None, (last_err or "not_found"), None


# --- ФУНКЦИЯ: СКАЧИВАНИЕ ПО ПРЯМОЙ ССЫЛКЕ ---
def _sync_download_by_url(
    url: str, filename: str, *, proxy: str | None = None, uploads_dir: Path = UPLOADS_DIR
) -> tuple[str | None, str | None, str | None]:
    uploads_dir.mkdir(parents=True, exist_ok=True)
    unique_filename = f"{filename}_{uuid.uuid4().hex[:6]}"
    base_path = uploads_dir / unique_filename
    ydl_opts = _get_ydl_opts(base_path)
    if proxy:
        ydl_opts['proxy'] = proxy

    try:
        with (_sc_ydl(ydl_opts) if is_soundcloud_url(url) else yt_dlp.YoutubeDL(ydl_opts)) as ydl:
            info = ydl.extract_info(url, download=True)
            webpage_url = info.get('webpage_url', url)
        
        mp3_path = base_path.with_suffix('.mp3')
        if mp3_path.exists():
            return str(mp3_path), None, webpage_url
    except SoundCloudUnavailable as exc:
        return None, str(exc), None
    except Exception as e:
        logger.error(f"Ошибка скачивания по ссылке: {type(e).__name__}")
        return None, "error", None
    return None, "error", None

async def download_from_soundcloud_url(url: str, artist: str, title: str, *,
                                       uploads_dir: Path = UPLOADS_DIR) -> tuple[str | None, str | None, str | None]:
    safe_name = "".join(c for c in f"{artist} - {title}" if c.isalnum() or c in " -_").strip()[:55]
    return await asyncio.to_thread(_sync_download_by_url, url, safe_name, uploads_dir=uploads_dir)


async def download_from_youtube_url(url: str, artist: str, title: str) -> tuple[str | None, str | None, str | None]:
    safe_name = "".join(c for c in f"{artist} - {title}" if c.isalnum() or c in " -_").strip()
    proxy = os.getenv("HITMO_PROXY")
    return await asyncio.to_thread(_sync_download_by_url, url, safe_name, proxy=proxy)


def find_soundcloud_link(query: str) -> str | None:
    try:
        with _sc_ydl({'quiet': True, 'extract_flat': True}) as ydl:
            result = ydl.extract_info(f"scsearch5:{query} audio", download=False)
            entries = result.get('entries', [])
            for entry in entries:
                url = entry.get('url')
                duration = entry.get('duration', 0)
                if url and (not duration or duration > 30):
                    webpage_url = None
                    try:
                        with _sc_ydl({'quiet': True, 'no_warnings': True}) as ydl_meta:
                            info = ydl_meta.extract_info(url, download=False, process=False)
                            if info:
                                webpage_url = info.get('webpage_url') or info.get('permalink_url')
                    except SoundCloudUnavailable:
                        raise
                    except Exception:
                        pass
                    return webpage_url or url
    except SoundCloudUnavailable:
        return None
    except Exception as e:
        logger.error(f"Ошибка поиска ссылки SoundCloud: {type(e).__name__}")
    return None

def fix_audio_tags(file_path: str, artist: str, title: str) -> None:
    try:
        from mutagen.easyid3 import EasyID3
        _ensure_id3(file_path)  # у сырых mp3 (Яндекс/Hitmo) заголовка ID3 может не быть
        audio = EasyID3(file_path)
        audio['artist'] = str(artist)
        audio['title'] = str(title)
        audio.save()
    except Exception as e:
        logger.error(f"Не удалось исправить теги: {e}")

# --- ОБЛОЖКИ: ПРОВЕРКА И ВШИВАНИЕ ИЗ SOUNDCLOUD ---
def ensure_track_has_cover(file_path: str, artist: str, title: str) -> bool:
    """Проверяет наличие обложки в MP3. Если нет — ищет трек в SoundCloud и вшивает обложку в JPEG.

    Кандидата сверяем по артисту и названию (раньше брался первый результат поиска вслепую
    и мог подтянуться чужой трек).
    """
    if _has_cover(file_path):
        return True
    if _sc_in_cooldown():
        return False

    try:
        main_artist = (split_artists(artist) or [artist])[0]
        query = f"{main_artist} {clean_title(title)}".strip()
        with _sc_ydl({'quiet': True, 'skip_download': True}) as ydl:
            result = ydl.extract_info(f"scsearch3:{query}", download=False)
        for entry in ((result or {}).get('entries') or []):
            if not entry:
                continue
            signature = f"{entry.get('uploader') or ''} - {entry.get('title') or ''}"
            if not match_track(signature, artist, title):
                continue
            thumb_url = entry.get('thumbnail')
            if entry.get('thumbnails'):
                thumb_url = entry['thumbnails'][-1]['url']
            if not thumb_url:
                continue
            response = requests.get(thumb_url, timeout=10)
            if response.status_code != 200:
                continue
            if embed_cover_bytes(file_path, response.content):
                logger.info(f"Обложка (JPEG) успешно добавлена для {artist} - {title}")
                return True
    except SoundCloudUnavailable:
        return False
    except Exception as e:
        logger.error(f"Ошибка при добавлении обложки: {type(e).__name__}")
    return False

# --- СКАЧИВАНИЕ ПО ПРЯМОЙ ССЫЛКЕ (для /import одиночного трека) ---
def _sync_download_direct_url(url: str, filename: str):
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    unique_filename = f"{filename}_{uuid.uuid4().hex[:6]}"
    base_path = UPLOADS_DIR / unique_filename
    ydl_opts = _get_ydl_opts(base_path)
    try:
        with (_sc_ydl(ydl_opts) if is_soundcloud_url(url) else yt_dlp.YoutubeDL(ydl_opts)) as ydl:
            info = ydl.extract_info(url, download=True)
            webpage_url = info.get('webpage_url', url)
        mp3_path = base_path.with_suffix('.mp3')
        if mp3_path.exists():
            return str(mp3_path), None, webpage_url
    except SoundCloudUnavailable as exc:
        return None, str(exc), None
    except Exception as e:
        logger.error(f"Ошибка скачивания по прямой ссылке: {type(e).__name__}")
        return None, "error", None
    return None, "error", None

async def download_track_from_direct_url(url: str, artist: str, title: str):
    safe_name = "".join(c for c in f"{artist} - {title}" if c.isalnum() or c in " -_").strip()
    return await asyncio.to_thread(_sync_download_direct_url, url, safe_name)

def extract_telegram_thumbnail(file_path: str) -> bytes | None:
    from io import BytesIO
    from mutagen.id3 import ID3
    from PIL import Image
    try:
        tags = ID3(file_path)
        frames = tags.getall("APIC")
        if not frames:
            return None
        frame = next((f for f in frames if f.type == 3), frames[0])
        img = Image.open(BytesIO(frame.data)).convert("RGB")
        img.thumbnail((320, 320))
        output = BytesIO()
        img.save(output, format="JPEG", quality=85, optimize=True)
        return output.getvalue()
    except Exception:
        return None
