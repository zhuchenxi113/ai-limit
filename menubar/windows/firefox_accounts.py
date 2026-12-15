"""Select an existing Firefox profile for each read-only quota request."""
import configparser
import hashlib
import os
import pathlib
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

class FirefoxSessionUnavailable(Exception):
    """The selected profile has no usable signed-in session for the service."""


@dataclass(frozen=True)
class Profile:
    key: str
    name: str
    path: pathlib.Path


def profiles():
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []
    root = pathlib.Path(appdata) / "Mozilla" / "Firefox"
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(root / "profiles.ini", encoding="utf-8-sig")
    except (OSError, ValueError, configparser.Error):
        return []

    defaults = {config[s].get("Default") for s in config.sections() if s.startswith("Install")}
    found = {}
    for section in config.sections():
        if not section.startswith("Profile"):
            continue
        entry = config[section]
        raw_path = entry.get("Path")
        if not raw_path:
            continue
        path = pathlib.Path(raw_path)
        if entry.get("IsRelative") == "1":
            path = root / path
        if not path.is_absolute() or not (path / "cookies.sqlite").is_file():
            continue
        key = hashlib.sha256(os.path.normcase(str(path.resolve())).encode()).hexdigest()
        priority = 0 if raw_path in defaults or entry.get("Default") == "1" else 1
        found.setdefault(key, (priority, Profile(key, entry.get("Name") or path.name, path)))
    return [profile for _, profile in sorted(found.values(), key=lambda item: item[0])]


def _signed_in_cookies(profile, service):
    domain = "claude.ai" if service == "claude" else "chatgpt.com"
    db = (profile.path / "cookies.sqlite").as_uri()
    try:
        with closing(sqlite3.connect(db + "?mode=ro", uri=True, timeout=1)) as connection:
            cookies = connection.execute(
                "SELECT name, value FROM moz_cookies "
                "WHERE host IN (?, ?) AND originAttributes = '' AND expiry > ? "
                "ORDER BY length(path) DESC",
                (domain, "." + domain, int(time.time())),
            ).fetchall()
    except sqlite3.Error:
        return []
    # Only the default Firefox container is used. Mixing containers can
    # send several values for the same session cookie in one request.
    names = {name for name, value in cookies if value}
    if service == "claude":
        signed_in = {"sessionKey", "lastActiveOrg"} <= names
    else:
        token = "__Secure-next-auth.session-token"
        signed_in = any(name == token or name.startswith(token + ".") for name in names)
    return cookies if signed_in else []


def scan(service):
    return [profile for profile in profiles() if _signed_in_cookies(profile, service)]


def select(service, selected):
    for profile in profiles():
        if selected and profile.key != selected:
            continue
        cookies = _signed_in_cookies(profile, service)
        if cookies:
            return profile.key, cookies
    raise FirefoxSessionUnavailable
