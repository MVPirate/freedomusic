"""Shared SQLite schema and artist identity for the WebApp and catalog CLI."""
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path


CATALOG_DB_PATH = Path(__file__).with_name("music_bot.db")
AUTO_REVIEW_TOLERANCE_MS = 7000

ARTIST_CATALOG_SCHEMA = """
    CREATE TABLE IF NOT EXISTS artist_catalog_bindings (
        artist_key TEXT PRIMARY KEY,
        artist_name TEXT NOT NULL,
        yandex_artist_id TEXT NOT NULL UNIQUE,
        yandex_artist_name TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        attempted_at INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS artist_catalog_albums (
        artist_key TEXT NOT NULL REFERENCES artist_catalog_bindings(artist_key) ON DELETE CASCADE,
        album_id TEXT NOT NULL,
        title TEXT NOT NULL,
        year INTEGER,
        release_type TEXT,
        cover_url TEXT,
        cover BLOB,
        cover_mime TEXT,
        PRIMARY KEY (artist_key, album_id)
    );
    CREATE TABLE IF NOT EXISTS artist_catalog_tracks (
        artist_key TEXT NOT NULL,
        album_id TEXT NOT NULL,
        disc INTEGER NOT NULL,
        position INTEGER NOT NULL,
        yandex_track_id TEXT NOT NULL,
        title TEXT NOT NULL,
        artist TEXT NOT NULL,
        duration_ms INTEGER,
        track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL,
        PRIMARY KEY (artist_key, album_id, disc, position),
        FOREIGN KEY (artist_key, album_id)
            REFERENCES artist_catalog_albums(artist_key, album_id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_artist_catalog_track_id ON artist_catalog_tracks(track_id);
    CREATE INDEX IF NOT EXISTS idx_artist_catalog_source_track ON artist_catalog_tracks(yandex_track_id);
    CREATE INDEX IF NOT EXISTS idx_artist_catalog_refresh ON artist_catalog_bindings(attempted_at, artist_key);
"""

ARTIST_IMPORT_ITEMS_TABLE = """
    CREATE TABLE IF NOT EXISTS artist_import_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id INTEGER NOT NULL REFERENCES artist_import_batches(id) ON DELETE CASCADE,
        source_id TEXT NOT NULL,
        artist TEXT NOT NULL,
        title TEXT NOT NULL,
        duration_ms INTEGER,
        release_title TEXT,
        credited INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'queued',
        attempt INTEGER NOT NULL DEFAULT 0,
        lease_until INTEGER NOT NULL DEFAULT 0,
        hitmo_only INTEGER NOT NULL DEFAULT 0,
        file_path TEXT,
        audio_source TEXT,
        source_url TEXT,
        bitrate INTEGER,
        duration INTEGER,
        issue TEXT,
        track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL,
        album_request_id INTEGER REFERENCES album_import_requests(id),
        compare_existing INTEGER NOT NULL DEFAULT 0,
        reward INTEGER NOT NULL DEFAULT 0,
        auto_review INTEGER NOT NULL DEFAULT 0,
        auto_approved INTEGER NOT NULL DEFAULT 0,
        audio_duration_ms INTEGER
    )
"""

ARTIST_IMPORT_SCHEMA = """
    CREATE TABLE IF NOT EXISTS artist_import_batches (
        id INTEGER PRIMARY KEY,
        artist_key TEXT NOT NULL UNIQUE REFERENCES artist_catalog_bindings(artist_key) ON DELETE CASCADE,
        paused INTEGER NOT NULL DEFAULT 0
    );
""" + ARTIST_IMPORT_ITEMS_TABLE + ";"

ARTIST_IMPORT_ALTERNATIVES_SCHEMA = """
    CREATE TABLE IF NOT EXISTS artist_import_alternatives (
        item_id INTEGER PRIMARY KEY REFERENCES artist_import_items(id) ON DELETE CASCADE,
        file_path TEXT NOT NULL,
        source_url TEXT,
        bitrate INTEGER NOT NULL,
        duration INTEGER NOT NULL,
        duration_ms INTEGER NOT NULL
    );
"""

ARTIST_IMPORT_INDEXES = (
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_artist_import_batch_recording
        ON artist_import_items(batch_id, source_id) WHERE album_request_id IS NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_album_import_request_recording
        ON artist_import_items(album_request_id, source_id) WHERE album_request_id IS NOT NULL""",
    "CREATE INDEX IF NOT EXISTS idx_artist_import_work ON artist_import_items(state, lease_until, id)",
    "CREATE INDEX IF NOT EXISTS idx_artist_import_review ON artist_import_items(batch_id, state, id)",
    """CREATE INDEX IF NOT EXISTS idx_artist_import_local_track ON artist_import_items(track_id)
        WHERE track_id IS NOT NULL AND state IN ('approved', 'existing')""",
    "CREATE INDEX IF NOT EXISTS idx_artist_import_source ON artist_import_items(source_id, state)",
)

RECORDING_SCHEMA = """
    CREATE TABLE IF NOT EXISTS yandex_recordings (
        source_id TEXT PRIMARY KEY,
        track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL,
        title TEXT,
        duration_ms INTEGER,
        credits TEXT NOT NULL DEFAULT '[]',
        cover_url TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_yandex_recordings_track ON yandex_recordings(track_id);
    CREATE TABLE IF NOT EXISTS yandex_recording_releases (
        source_id TEXT NOT NULL REFERENCES yandex_recordings(source_id) ON DELETE CASCADE,
        album_id TEXT NOT NULL,
        title TEXT,
        cover_url TEXT,
        PRIMARY KEY (source_id, album_id)
    );
    CREATE TABLE IF NOT EXISTS yandex_import_submissions (
        track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
        source_id TEXT NOT NULL REFERENCES yandex_recordings(source_id)
    );
    CREATE INDEX IF NOT EXISTS idx_yandex_import_submissions_source ON yandex_import_submissions(source_id);
    CREATE TABLE IF NOT EXISTS yandex_import_reward_queue (
        track_id INTEGER PRIMARY KEY REFERENCES yandex_import_submissions(track_id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS yandex_import_destinations (
        track_id INTEGER NOT NULL REFERENCES yandex_import_submissions(track_id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        destination TEXT NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY (track_id, user_id, destination)
    );
    CREATE TABLE IF NOT EXISTS album_import_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        artist_key TEXT NOT NULL,
        album_id TEXT NOT NULL,
        album_title TEXT NOT NULL,
        code TEXT NOT NULL UNIQUE,
        expires_at INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'created',
        eligible TEXT NOT NULL,
        draft TEXT,
        notified INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_album_import_requests_user ON album_import_requests(user_id, state);
    CREATE TABLE IF NOT EXISTS album_import_rewards (
        source_id TEXT PRIMARY KEY,
        request_id INTEGER NOT NULL REFERENCES album_import_requests(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        amount INTEGER NOT NULL
    );
    CREATE TRIGGER IF NOT EXISTS trg_yandex_recording_link
    AFTER UPDATE OF track_id ON yandex_recordings WHEN NEW.track_id IS NOT NULL BEGIN
        UPDATE artist_catalog_tracks SET track_id = NEW.track_id WHERE yandex_track_id = NEW.source_id;
    END;
"""

BIND_RECORDING_SQL = """
    UPDATE yandex_recordings SET track_id = ?
    WHERE source_id = ? AND (track_id IS NULL OR track_id = ?
        OR NOT EXISTS (SELECT 1 FROM tracks WHERE id = yandex_recordings.track_id AND status = 'approved'))
"""

SAVE_RECORDING_SQL = """
    INSERT INTO yandex_recordings(source_id, title, duration_ms, credits, cover_url)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(source_id) DO UPDATE SET title = excluded.title, duration_ms = excluded.duration_ms,
        credits = excluded.credits, cover_url = COALESCE(excluded.cover_url, yandex_recordings.cover_url)
    WHERE yandex_recordings.track_id IS NULL OR yandex_recordings.title IS NULL
"""

SAVE_RELEASE_MEMBER_SQL = """
    INSERT INTO yandex_recording_releases(source_id, album_id, title, cover_url) VALUES (?, ?, ?, ?)
    ON CONFLICT(source_id, album_id) DO UPDATE SET title = COALESCE(excluded.title, title),
        cover_url = COALESCE(excluded.cover_url, cover_url)
"""

RECORDING_COVER_SQL = """
    COALESCE(NULLIF(r.cover_url, ''), (
        SELECT rel.cover_url FROM yandex_recording_releases rel
        WHERE rel.source_id = r.source_id AND NULLIF(rel.cover_url, '') IS NOT NULL
        ORDER BY rel.album_id
        LIMIT 1
    ))
"""

APPROVED_RECORDING_SQL = """
    SELECT t.* FROM yandex_recordings y JOIN tracks t ON t.id = y.track_id
    WHERE y.source_id = ? AND t.status = 'approved'
"""

CREDIT_SEPARATOR = re.compile(
    r"\s*,\s*|\s+(?:feat\.?|ft\.?|featuring|при\s+уч(?:\.|астии)?|&)\s+", re.IGNORECASE
)


def metadata_key(value: str | None) -> str:
    return " ".join(unicodedata.normalize("NFC", value or "").lower().split())


_CONTENT_WARNING = re.compile(
    r"\s*(?:\((?:explicit|с (?:использованием|содержанием) ненормативной лексики|ненормативная лексика)\)"
    r"|\[(?:explicit|с (?:использованием|содержанием) ненормативной лексики|ненормативная лексика)\])$"
)
_UNCENSORED_SUFFIX = re.compile(
    r"\s*(?:\((?:без (?:цензуры|запиков)|uncensored)\)|\[(?:без (?:цензуры|запиков)|uncensored)\])$"
    r"|\s+(?:[-–—]\s+)?(?:без (?:цензуры|запиков)|uncensored)$"
)
_VERSION_SUFFIX = re.compile(r"^(.*)\s*(?:\(([^()]+)\)|\[([^\[\]]+)\]|\s+[-–—]\s+([^()\[\]]+))$")
_VERSION_MARKER = re.compile(
    r"\b(?:radio edit|clean|clear|live|remix|ремикс|acoustic|акустическая версия|instrumental|remaster(?:ed)?|"
    r"концертная версия|slowed(?: down)?|sped up|speed up|bootleg|mashup)\b"
)
_FEATURE_MARKER = r"(?:feat\.?|ft\.?|featuring|при\s+уч(?:\.|астии)?|п\.у\.)\s+"
_FEATURE_CREDIT = re.compile(
    rf"\s*\({_FEATURE_MARKER}([^()\[\]]+)\)|"
    rf"\s*\[{_FEATURE_MARKER}([^()\[\]]+)\]|"
    rf"\s+{_FEATURE_MARKER}([^()\[\]]+)$",
    re.IGNORECASE,
)
_PRODUCER_CREDIT = re.compile(r"\s*\((?:prod\.?\s+(?:by\s+)?|produced by\s+)([^()]+)\)$", re.IGNORECASE)
_PARENTHETICAL_CREDIT = re.compile(r"\s*\(([^()]+)\)$")
_TITLE_SLASH_SEPARATOR = re.compile(r"(?<=\w)\s+/\s+(?=\w)")
_DOTTED_ARTIST_INITIALS = re.compile(r"(?:[a-z]\.)+[a-z]\.?")
_QUOTED_TITLE_LETTER = re.compile(r"(?<!\w)(['\"])([a-z])\1(?!\w)")
_UPLOAD_SUFFIX = re.compile(r"\s*(?:\[(?:official music(?: video)?|official audio|lyrics)\]|"
                            r"\((?:official music(?: video)?|official audio|lyrics)\)|\.mp3)$")
_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "`": "'", "ʼ": "'"})
_YANDEX_SOUNDTRACK = re.compile(r"\s*\((?:из фильма\b[^()]*|ost|саундтрек)\)", re.IGNORECASE)
_STANDARD_ALBUM_VERSION = re.compile(r"\s*\(album version(?:\s*\(explicit\))?\)$")
_ORIGINAL_VOCAL_SUFFIX = re.compile(r"\s*\(original vocal version\)$")
_COSMETIC_VERSION = re.compile(
    r"\s*\((?:clean|explicit|radio version|remastered \d{4})\)", re.IGNORECASE,
)


def strip_cosmetic_version_labels(title: str) -> str:
    return _COSMETIC_VERSION.sub("", title)
_PLANET_ROCK_ALIAS = re.compile(r"^don't stop\s*(?:\.{2,}|…)\s*planet rock(?=\s|$)")


def _comparison_title(title: str) -> str:
    key = recording_title_key(title).translate(_APOSTROPHES)
    while (clean := _UPLOAD_SUFFIX.sub("", key)) != key:
        key = clean
    key = _STANDARD_ALBUM_VERSION.sub("", key)
    key = _PLANET_ROCK_ALIAS.sub("planet rock", key)
    key = re.sub(r"^\d{1,2}\.\s+(?=\D)", "", key)
    key = re.sub(r"(?<=\w),(?!\w)", "", key)
    key = _QUOTED_TITLE_LETTER.sub(r"\2", key)
    key = re.sub(r"(?<=\w)'(?=\s|$)", "", key)
    return re.sub(r"\s*[-–—]\s*", "-", key)


def _without_producer_credit(title: str) -> str:
    credit = _PRODUCER_CREDIT.search(title)
    if credit and not _VERSION_MARKER.search(credit[1]):
        return title[:credit.start()].rstrip()
    return title


def _title_and_featured_artists(title: str) -> tuple[str, set[str]]:
    featured = set()

    def collect_credits(match: re.Match) -> str:
        featured.update(artist_credit_keys(next(group for group in match.groups() if group is not None)))
        return ""

    return _FEATURE_CREDIT.sub(collect_credits, title), featured


def requires_exact_metadata(title: str) -> bool:
    plain_title, _ = _title_and_featured_artists(recording_title_key(title))
    suffix = _VERSION_SUFFIX.fullmatch(recording_title_key(_without_producer_credit(plain_title)))
    return bool(suffix and _VERSION_MARKER.search(next(label for label in suffix.groups()[1:] if label is not None)))


def recording_title_key(title: str) -> str:
    key = metadata_key(title)
    while (clean := _UNCENSORED_SUFFIX.sub("", _CONTENT_WARNING.sub("", key))) != key:
        key = clean
    suffix = _VERSION_SUFFIX.fullmatch(key)
    if suffix:
        name, *labels = suffix.groups()
        label = next(label for label in labels if label is not None)
        if _VERSION_MARKER.search(label):
            return f"{name.strip()} ({label.strip()})"
    return key


_FALLBACK_SUFFIX = re.compile(
    r"^(.*?)\s*(?:\(([^()]+)\)|\[([^\[\]]+)\]|\s+[-–—]\s+([^()\[\]]+))$"
)
_FALLBACK_VERSION = re.compile(
    r"\b(?:live|remix|ремикс|remaster(?:ed)?|radio (?:edit|version|mix)|lp version|original vocal version|"
    r"clean|explicit|концертная версия)\b",
    re.IGNORECASE,
)


def base_version_title(title: str) -> str | None:
    base = title.strip()
    while suffix := _FALLBACK_SUFFIX.fullmatch(base):
        label = next(label for label in suffix.groups()[1:] if label is not None)
        if not _FALLBACK_VERSION.search(label) or re.search(_FEATURE_MARKER, label, re.IGNORECASE):
            break
        base = suffix[1].strip()
    return base if base and base != title.strip() else None


def _version_core(title: str) -> str:
    return _comparison_title(base_version_title(title) or title)


@dataclass
class ArtistImportMatch:
    artist: str
    title: str
    duration_ms: int | None
    confirmed: bool = False
    excluded_url: str = ""
    confirmed_only: bool = False
    diagnostic_id: int | None = None
    use_provider_duration: bool = False
    allow_version_fallback: bool = False
    preferred_hitmo_url: str = ""
    accept_original_vocal: bool = False
    playlist_metadata: bool = False

    def matches(self, title: str, artist: str = "") -> bool:
        return self.mismatch(title, artist) is None

    def mismatch(self, title: str, artist: str = "") -> str | None:
        def normalize_credits(keys: set[str]) -> set[str]:
            normalized = {key.replace(".", "") if _DOTTED_ARTIST_INITIALS.fullmatch(key) else
                          re.sub(r"(?<=\w)'(?=\w)", "", key.translate(_APOSTROPHES)) for key in keys}
            soulsonic = {"the soul sonic force", "soul sonic force", "the soulsonic force", "soulsonic force"}
            if normalized & soulsonic:
                normalized = (normalized - soulsonic) | {"soulsonic force"}
            # Keep the full credit when the same list also contains its unique, long first name.
            return {key for key in normalized if " " in key or len(key) < 8 or
                    sum(other.startswith(key + " ") for other in normalized) != 1}

        expected_title, expected_featured = _title_and_featured_artists(
            recording_title_key(_YANDEX_SOUNDTRACK.sub("", self.title)),
        )
        def compare_title(value):
            return _comparison_title(strip_cosmetic_version_labels(value) if self.playlist_metadata else value)

        expected = compare_title(_without_producer_credit(expected_title))
        expected_artists = normalize_credits(artist_credit_keys(self.artist) | expected_featured)
        main_credit = split_artist_credits(self.artist)[:1]
        main_artist = normalize_credits({metadata_key(name) for name in main_credit})
        if self.playlist_metadata:
            expected_artists -= {"boo", "marley marl"} - main_artist

        def compare(candidate_title: str, candidate_artist: str) -> str | None:
            plain_title, featured = _title_and_featured_artists(_UPLOAD_SUFFIX.sub("", recording_title_key(candidate_title)))
            primary = artist_credit_keys(re.sub(r"\s+[x×]\s+", ", ", candidate_artist, flags=re.I))
            plain_title = _without_producer_credit(plain_title)
            credit = _PARENTHETICAL_CREDIT.search(plain_title)
            if (credit and len(primary) >= 2 and not _VERSION_MARKER.search(credit[1])
                    and artist_credit_keys(credit[1]) == primary):
                plain_title = plain_title[:credit.start()]
            observed = compare_title(plain_title)
            if self.accept_original_vocal:
                observed = _ORIGINAL_VOCAL_SUFFIX.sub("", observed)
            same_title = observed == expected or (
                ("/" not in expected and _TITLE_SLASH_SEPARATOR.sub(" ", observed) == expected)
                or ("/" not in observed and _TITLE_SLASH_SEPARATOR.sub(" ", expected) == observed)
            )
            if not same_title:
                if (_version_core(expected_title) == _version_core(plain_title)
                        or requires_exact_metadata(expected_title) or requires_exact_metadata(plain_title)):
                    return "version_label_conflict"
                return "title_mismatch"
            credits = normalize_credits(primary | featured)
            if self.playlist_metadata and main_artist and main_artist <= normalize_credits(primary):
                return None
            missing, extra = expected_artists - credits, credits - expected_artists
            if missing and extra:
                return "conflicting_artists"
            if missing or not primary:
                return "missing_artists"
            return "extra_artists" if extra else None

        title = re.sub(r"^\d{1,2}\.\s+(?=\D)", "", title)
        reason = compare(title, artist)
        if reason is None:
            return None
        credit = _PARENTHETICAL_CREDIT.search(title)
        if (reason == "title_mismatch" and credit and re.search(_FEATURE_MARKER, credit[1], re.I)
                and _comparison_title(title[:credit.start()]) == expected):
            observed_artists = normalize_credits(artist_credit_keys(credit[1]))
            if expected_artists - observed_artists and observed_artists - expected_artists:
                return "conflicting_artists"
        for separator in re.finditer(r"\s*[-–—]\s*", title):
            left, right = title[:separator.start()], title[separator.end():]
            for candidate_title, candidate_artist in ((right, left), (left, right)):
                result = compare(candidate_title, candidate_artist)
                if result is None:
                    return None
                if result != "title_mismatch" and reason in {"title_mismatch", "version_label_conflict"}:
                    reason = result
        return reason

    def difference(self, seconds: float) -> float:
        return abs(seconds * 1000 - self.duration_ms) if self.duration_ms and seconds else float("inf")


def split_artist_credits(credit: str | None, confirmed_keys=()) -> list[str]:
    text = (credit or "").strip()
    if not text:
        return []
    if metadata_key(text) in confirmed_keys:
        return [text]
    separators = list(CREDIT_SEPARATOR.finditer(text))
    if not separators:
        return [text]

    # A confirmed name can itself contain a separator, even inside a collaboration.
    starts = [0, *(separator.end() for separator in separators)]
    ends = [*(separator.start() for separator in separators), len(text)]
    names = []
    start = 0
    while start < len(starts):
        end = next(
            (i for i in range(len(ends) - 1, start, -1)
             if metadata_key(text[starts[start]:ends[i]]) in confirmed_keys),
            start,
        )
        name = text[starts[start]:ends[end]].strip()
        if name:
            names.append(name)
        start = end + 1
    return names


def matches_artist_page(credit: str | None, page_key: str, confirmed_keys=()) -> bool:
    return metadata_key(credit) == page_key or any(
        metadata_key(name) == page_key for name in split_artist_credits(credit, confirmed_keys)
    )


def artist_credit_keys(credit: str | None, confirmed_keys=()) -> set[str]:
    return {metadata_key(name) for name in split_artist_credits(credit, confirmed_keys)}
