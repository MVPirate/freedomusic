"""Refresh a SoundCloud user token issued to a registered OAuth application."""

import base64
import binascii
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


logger = logging.getLogger(__name__)
TOKEN_URL = "https://secure.soundcloud.com/oauth/token"
HTTP_ONLY = "#HttpOnly_"
DEFAULT_FILE = "/root/music-bot/soundcloud_cookies.txt"
HEADER = "# Netscape HTTP Cookie File"
REFRESH_BEFORE_SECONDS = 900


class ExpiredSoundCloudCookie(ValueError):
    pass


def _cookie_fields(line):
    prefix = HTTP_ONLY if line.startswith(HTTP_ONLY) else ""
    raw = line[len(prefix):]
    fields = raw.split("\t")
    if raw.startswith("#") or len(fields) != 7:
        return None, None
    return prefix, fields


def _belongs_to_soundcloud(domain):
    domain = domain.lower().lstrip(".")
    return domain == "soundcloud.com" or domain.endswith(".soundcloud.com")


def _token_row(lines, name):
    for index, line in enumerate(lines):
        prefix, fields = _cookie_fields(line)
        if fields and fields[0].lower().lstrip(".") == "soundcloud.com" and fields[5] == name:
            return index, prefix, fields
    raise ValueError(f"Missing {name}")


def _access_expiry(fields):
    expires = [int(fields[4])] if fields[4].isdigit() and int(fields[4]) else []
    parts = fields[6].split(".")
    if len(parts) == 3:
        try:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            if isinstance(claims, dict) and type(claims.get("exp")) is int:
                expires.append(claims["exp"])
        except (binascii.Error, ValueError, UnicodeError):
            pass
    return min(expires) if expires else None


def _scope_access_cookie(fields):
    fields[0], fields[1], fields[3] = ".soundcloud.com", "TRUE", "TRUE"


def soundcloud_cookie_snapshot(path):
    lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    token_index, _, access = _token_row(lines, "oauth_token")
    if not access[6]:
        raise ValueError("Empty oauth_token")
    expires = _access_expiry(access)
    if expires is not None and expires <= time.time():
        raise ExpiredSoundCloudCookie()
    snapshot = [HEADER]
    for index, line in enumerate(lines):
        prefix, fields = _cookie_fields(line)
        if not fields or not _belongs_to_soundcloud(fields[0]) or fields[5] == "oauth_refresh_token":
            continue
        if fields[4] and not re.fullmatch(r"[0-9]+", fields[4]):
            continue
        if fields[5] == "oauth_token":
            if index != token_index:
                continue
            _scope_access_cookie(fields)
            if expires is not None:
                fields[4] = str(expires)
        if fields[1] == ("TRUE" if fields[0].startswith(".") else "FALSE"):
            snapshot.append(prefix + "\t".join(fields))
    if len(snapshot) == 1:
        raise ValueError("No valid SoundCloud cookies")
    return "\n".join(snapshot) + "\n"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _exchange(client_id, client_secret, refresh_token):
    data = urlencode({
        "grant_type": "refresh_token",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
    }).encode()
    request = Request(TOKEN_URL, data=data, headers={
        "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
    })
    with build_opener(_NoRedirect()).open(request, timeout=20) as response:
        return json.load(response)


def _read_settings(path):
    keys = ("SOUNDCLOUD_COOKIES", "SOUNDCLOUD_CLIENT_ID", "SOUNDCLOUD_CLIENT_SECRET")
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, raw = line.strip().removeprefix("export ").partition("=")
            if separator and key.strip() in keys:
                value = raw.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key.strip()] = value
    return {key: os.environ.get(key, values.get(key, "")).strip() for key in keys}


def refresh_cookies(path, client_id, client_secret):
    """Run under the CLI's exclusive file lock when invoked on the VPS."""
    path = Path(path)
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    access_index, access_prefix, access = _token_row(lines, "oauth_token")
    if (expires := _access_expiry(access)) is not None and expires > time.time() + REFRESH_BEFORE_SECONDS:
        return False
    refresh_index, refresh_prefix, refresh = _token_row(lines, "oauth_refresh_token")
    temp_path = None
    try:
        # Open the replacement before exchanging a single-use refresh token.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", delete=False,
                                         dir=path.parent, prefix=f".{path.name}.", suffix=".tmp") as output:
            temp_path = Path(output.name)
            result = _exchange(client_id, client_secret, refresh[6])
            if not isinstance(result, dict):
                raise ValueError("Malformed OAuth response")
            new_access, new_refresh = result.get("access_token"), result.get("refresh_token")
            duration = result.get("expires_in")
            if not all(isinstance(token, str) and token and not any(c.isspace() for c in token)
                       for token in (new_access, new_refresh)) or type(duration) is not int or duration <= 0:
                raise ValueError("Malformed OAuth response")
            _scope_access_cookie(access)
            access[4], access[6] = str(int(time.time()) + duration), new_access
            refresh[6] = new_refresh
            lines[access_index] = access_prefix + "\t".join(access)
            lines[refresh_index] = refresh_prefix + "\t".join(refresh)
            output.write("\n".join(lines) + "\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, path)
        return True
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def main():
    import fcntl

    try:
        settings = _read_settings(Path(__file__).resolve().parents[1] / ".env")
        path = Path(settings["SOUNDCLOUD_COOKIES"] or DEFAULT_FILE).resolve()
        if not path.is_file():
            logger.warning("SoundCloud: файл cookies не найден")
            return 1
        client_id, client_secret = settings["SOUNDCLOUD_CLIENT_ID"], settings["SOUNDCLOUD_CLIENT_SECRET"]
        if not client_id or not client_secret:
            logger.warning("SoundCloud: для обновления нужны SOUNDCLOUD_CLIENT_ID и SOUNDCLOUD_CLIENT_SECRET")
            return 1
        lock_fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "r+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            if refresh_cookies(path, client_id, client_secret):
                logger.info("SoundCloud: токены обновлены, срок взят из expires_in")
        return 0
    except HTTPError as exc:
        if exc.code in {400, 401}:
            logger.error("SoundCloud: OAuth отклонил обновление (HTTP %s); проверьте приложение и повторную авторизацию",
                         exc.code)
        else:
            logger.error("SoundCloud: обновление недоступно (HTTP %s)", exc.code)
    except (URLError, TimeoutError):
        logger.error("SoundCloud: сеть недоступна при обновлении токена")
    except (OSError, ValueError):
        logger.error("SoundCloud: не удалось прочитать cookies, обработать ответ или записать обновление")
    return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
