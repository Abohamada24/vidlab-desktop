#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Watch-sync providers for VidLab: Simkl, AniList and AniDB.

What each service actually supports (verified against their own documentation):

Simkl   - full scrobbling: /scrobble/start, /pause, /stop with a 0-100 progress
          value, plus /scrobble/checkin as a fire-and-forget "watched" call.
          Auth: OAuth 2.0 or the PIN / device flow (no client secret).
          Anime episodes are keyed by AniDB-canonical season and number.

AniList - no scrobbling at all: you write the list entry directly
          (SaveMediaListEntry with progress = episodes watched and a status).
          Auth: OAuth 2.0, implicit grant or the auth-pin redirect; tokens last
          about a year and there are no refresh tokens and no scopes.

AniDB   - read-only over the HTTP API (anime / episode / mylist summary).
          Marking an episode watched is a MyList write, which only exists in the
          UDP API: AUTH with a *registered* client name and version, then
          MYLISTADD keyed by the file's ed2k hash and size. That is implemented
          here, but it cannot be exercised without a registered client.

Everything is stdlib-only so the Windows build needs no extra packages.
"""

from __future__ import annotations

import hashlib
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:                                    # optional: Windows Credential Manager
    import keyring
except Exception:                       # noqa: BLE001
    keyring = None

KEYRING_SERVICE = "VidLab-watch-sync"


def secret_store_available() -> bool:
    return keyring is not None


def save_secret(name, value) -> bool:
    """Store a token/password in the OS credential store, never as plain text on disk."""
    if keyring is None:
        return False
    try:
        if value:
            keyring.set_password(KEYRING_SERVICE, name, value)
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, name)
            except Exception:           # noqa: BLE001
                pass
        return True
    except Exception:                   # noqa: BLE001
        return False


def load_secret(name) -> str:
    if keyring is None:
        return ""
    try:
        return keyring.get_password(KEYRING_SERVICE, name) or ""
    except Exception:                   # noqa: BLE001
        return ""


USER_AGENT = "VidLab/1.1 (Windows)"
SIMKL_BASE = "https://api.simkl.com"
ANILIST_GRAPHQL = "https://graphql.anilist.co"
ANIDB_HTTP = "http://api.anidb.net:9001/httpapi"
ANIDB_UDP_HOST = "api.anidb.net"
ANIDB_UDP_PORT = 9000

WATCHED_PERCENT = 80.0          # Simkl's default "watched" threshold

# Writes are disabled in the public build until season/episode identity, progress
# merging and credential storage are verified. Everything still runs and logs the
# exact payload; nothing leaves the machine.
LIVE_SYNC = False

VIDEO_TAG = re.compile(
    r"\b(480p|720p|1080p|2160p|4k|uhd|bluray|blu-ray|brrip|bdrip|webrip|web-dl|webdl|"
    r"hdtv|dvdrip|x264|x265|h264|h265|hevc|avc|aac|ac3|dts|ddp?5\.1|10bit|8bit|"
    r"proper|repack|remux|hdr|nf|amzn|dsnp|hulu|multi|dual|subbed|dubbed)\b",
    re.IGNORECASE,
)
BRACKETS = re.compile(r"[\[\(\{][^\]\)\}]*[\]\)\}]")
SEASON_EPISODE = [
    re.compile(r"\bS(?P<s>\d{1,2})[ ._-]?E(?P<e>\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\b(?P<s>\d{1,2})x(?P<e>\d{2,3})\b"),
    re.compile(r"\bSeason[ ._-]?(?P<s>\d{1,2})[ ._-]?Episode[ ._-]?(?P<e>\d{1,3})\b", re.IGNORECASE),
]
ANIME_EPISODE = [
    re.compile(r"[ ._-]+(?:E|EP|Episode[ ._-]?)(?P<e>\d{1,4})(?:v\d)?\b", re.IGNORECASE),
    re.compile(r"[ ._-]+(?P<e>\d{1,4})(?:v\d)?\s*$"),
]
YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")


@dataclass
class MediaGuess:
    """What we could read out of a file name."""

    title: str
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    raw: str = ""

    @property
    def is_episode(self) -> bool:
        return self.episode is not None


def _clean_title(text: str) -> str:
    text = BRACKETS.sub(" ", text)
    text = VIDEO_TAG.sub(" ", text)
    text = re.sub(r"[._]+", " ", text)
    text = re.sub(r"\s*-\s*$", "", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip(" -_")


def parse_filename(path) -> MediaGuess:
    """Guess series/film title, season and episode from a file name.

    Handles the usual scene names ("Show.S01E03.1080p.WEB-DL"), anime names
    ("[Group] Show - 12 [1080p]") and plain names ("Show 1x03").
    """
    name = Path(str(path)).stem
    raw = name
    year_hint = YEAR.search(BRACKETS.sub(" ", name)) or YEAR.search(name)
    working = BRACKETS.sub(" ", name)

    for pattern in SEASON_EPISODE:
        match = pattern.search(working)
        if match:
            title = _clean_title(working[: match.start()])
            year_match = YEAR.search(title)
            year = int(year_match.group(1)) if year_match else None
            if year:
                title = _clean_title(title[: year_match.start()])
            return MediaGuess(title or _clean_title(working), int(match.group("s")),
                              int(match.group("e")), year, raw)

    for pattern in ANIME_EPISODE:
        match = pattern.search(working)
        if match:
            title = _clean_title(working[: match.start()])
            if len(title) < 2:
                continue
            year_match = YEAR.search(title)
            year = int(year_match.group(1)) if year_match else None
            if year:
                title = _clean_title(title[: year_match.start()])
            return MediaGuess(title, 1, int(match.group("e")), year, raw)

    title = _clean_title(working)
    year_match = YEAR.search(title)
    year = int(year_match.group(1)) if year_match else (int(year_hint.group(1)) if year_hint else None)
    if year_match is not None:
        title = _clean_title(title[: year_match.start()])
    return MediaGuess(title, None, None, year, raw)


def _request(url, *, method="GET", body=None, headers=None, timeout=15):
    data = None
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", "replace")
            return response.status, (json.loads(payload) if payload.strip() else {})
    except urllib.error.HTTPError as error:
        payload = error.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(payload) if payload.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw": payload[:400]}
        return error.code, parsed
    except (urllib.error.URLError, TimeoutError, socket.timeout) as error:
        return 0, {"error": str(error)}


# ----------------------------------------------------------------- Simkl


class SimklClient:
    """Simkl scrobbling.

    Auth: the PIN flow (GET /oauth/pin, poll GET /oauth/pin/{user_code}) needs no
    client secret, which is the only sane option for a desktop app.
    """

    name = "Simkl"

    def __init__(self, client_id="", token="", dry_run=True, base_url=None):
        self.base_url = base_url or SIMKL_BASE
        self.client_id = client_id
        self.token = token
        self.dry_run = dry_run or not LIVE_SYNC
        self.sent = []          # dry-run log: what would have been sent

    # -- auth -----------------------------------------------------------
    def pin_start(self):
        if self.dry_run or not self.client_id:
            return {"result": "DRY_RUN", "user_code": "DRY-RUN",
                    "verification_uri": "https://simkl.com/pin", "interval": 5}
        status, payload = _request(
            f"{self.base_url}/oauth/pin?client_id={urllib.parse.quote(self.client_id)}"
        )
        return payload

    def pin_poll(self, user_code):
        if self.dry_run or not self.client_id:
            return {"result": "DRY_RUN"}
        status, payload = _request(
            f"{self.base_url}/oauth/pin/{urllib.parse.quote(user_code)}"
            f"?client_id={urllib.parse.quote(self.client_id)}"
        )
        if payload.get("access_token"):
            self.token = payload["access_token"]
        return payload

    # -- catalog --------------------------------------------------------
    def search(self, guess: MediaGuess):
        query = urllib.parse.quote(guess.title)
        kind = "anime" if (guess.season or 1) else "tv"
        url = f"{self.base_url}/search/{kind}?q={query}&client_id={urllib.parse.quote(self.client_id)}"
        if not self.client_id:          # lookups are read-only, so dry run does not block them
            return []
        status, payload = _request(url)
        return payload if isinstance(payload, list) else []

    # -- scrobbling -----------------------------------------------------
    def _payload(self, guess: MediaGuess, progress: float, ids: dict | None = None):
        ids = ids or {}
        item = {"title": guess.title}
        if guess.year:
            item["year"] = guess.year
        if ids:
            item["ids"] = ids
        body = {"progress": round(float(progress), 2)}
        if guess.episode is None:
            body["movie"] = item
        else:
            body["show"] = item
            body["episode"] = {"season": int(guess.season or 1), "number": int(guess.episode)}
        return body

    def add_to_history(self, guess: MediaGuess, ids: dict | None = None):
        """Mark one episode (or film) watched without any playback.

        Simkl's /sync/history is the documented "mark as watched" call; the body
        shape decides whether it is one episode, a season or the whole show.
        """
        item = {"title": guess.title}
        if guess.year:
            item["year"] = guess.year
        if ids:
            item["ids"] = ids
        if guess.episode is None:
            body = {"movies": [item]}
        else:
            body = {"shows": [dict(item, seasons=[{
                "number": int(guess.season or 1),
                "episodes": [{"number": int(guess.episode)}],
            }])]}
        url = f"{self.base_url}/sync/history?client_id={urllib.parse.quote(self.client_id)}"
        if self.dry_run or not self.token:
            self.sent.append(("POST", url, body))
            return {"dry_run": True, "url": url, "body": body}
        status, payload = _request(url, method="POST", body=body,
                                   headers={"Authorization": f"Bearer {self.token}"})
        return {"status": status, "response": payload}

    def scrobble(self, action, guess: MediaGuess, progress: float, ids: dict | None = None):
        """action: start | pause | stop | checkin"""
        body = self._payload(guess, progress, ids)
        url = f"{self.base_url}/scrobble/{action}?client_id={urllib.parse.quote(self.client_id)}"
        if self.dry_run or not self.token:
            self.sent.append(("POST", url, body))
            return {"dry_run": True, "url": url, "body": body}
        status, payload = _request(url, method="POST", body=body,
                                   headers={"Authorization": f"Bearer {self.token}"})
        return {"status": status, "response": payload}


# ----------------------------------------------------------------- AniList


ANILIST_SEARCH = """
query ($search: String) {
  Page(perPage: 5) {
    media(search: $search, type: ANIME, sort: SEARCH_MATCH) {
      id
      episodes
      format
      status
      seasonYear
      title { romaji english native }
    }
  }
}
"""

ANILIST_SAVE = """
mutation ($mediaId: Int, $progress: Int, $status: MediaListStatus) {
  SaveMediaListEntry(mediaId: $mediaId, progress: $progress, status: $status) {
    id
    progress
    status
  }
}
"""


class AniListClient:
    """AniList list updates.

    There is no scrobble endpoint: the app writes progress and status straight
    into the user's list entry. Reads need no auth; writes need a token.
    """

    name = "AniList"

    def __init__(self, token="", dry_run=True, base_url=None):
        self.base_url = base_url or ANILIST_GRAPHQL
        self.token = token
        self.dry_run = dry_run or not LIVE_SYNC
        self.sent = []

    def _graphql(self, query, variables):
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return _request(self.base_url, method="POST",
                        body={"query": query, "variables": variables}, headers=headers)

    def search(self, guess: MediaGuess):
        status, payload = self._graphql(ANILIST_SEARCH, {"search": guess.title})
        media = ((payload or {}).get("data") or {}).get("Page", {}).get("media", []) or []
        return [
            {
                "id": item["id"],
                "episodes": item.get("episodes"),
                "format": item.get("format"),
                "year": item.get("seasonYear"),
                "title": (item.get("title") or {}).get("romaji"),
            }
            for item in media
        ]

    def get_entry(self, media_id):
        """Current list entry for a media id, or None. Read-only."""
        query = """
        query ($id: Int) {
          Media(id: $id) {
            mediaListEntry { id progress status }
          }
        }
        """
        status, payload = self._graphql(query, {"id": int(media_id)})
        if status != 200 or not payload:
            return None
        media = ((payload.get("data") or {}).get("Media") or {})
        return media.get("mediaListEntry")

    def apply_progress(self, media_id, episode, total_episodes=None):
        """Write progress only when it moves forward and the entry is still running.

        Rules: never lower progress, never touch COMPLETED / DROPPED / PAUSED,
        and mark COMPLETED only when the episode count is known and reached.
        """
        entry = self.get_entry(media_id) if not self.dry_run else None
        if entry:
            status = (entry.get("status") or "").upper()
            if status in ("COMPLETED", "DROPPED", "PAUSED"):
                return {"skipped": True, "reason": f"list entry is {status}", "entry": entry}
            if int(entry.get("progress") or 0) >= int(episode):
                return {"skipped": True, "reason": "progress would not increase", "entry": entry}
        finished = bool(total_episodes and int(episode) >= int(total_episodes))
        return self.set_progress(media_id, episode, total_episodes, finished=finished)

    def set_progress(self, media_id, episode, total_episodes=None, finished=False):
        status = "COMPLETED" if finished else "CURRENT"
        variables = {"mediaId": int(media_id), "progress": int(episode), "status": status}
        if self.dry_run or not self.token:
            self.sent.append(("POST", ANILIST_GRAPHQL, {"query": ANILIST_SAVE, "variables": variables}))
            return {"dry_run": True, "variables": variables}
        status_code, payload = self._graphql(ANILIST_SAVE, variables)
        return {"status": status_code, "response": payload}


# ----------------------------------------------------------------- AniDB


class AniDbClient:
    """AniDB.

    Reading anime and episode data works over the HTTP API but needs a client
    name and version registered with AniDB. Marking an episode watched is a
    MyList write that only exists in the UDP API and is keyed by the file's ed2k
    hash, so it needs a registered client, a session, and the local file.
    """

    name = "AniDB"

    def __init__(self, username="", password="", client_name="vidlab", client_version=1,
                 api_key="", dry_run=True):
        self.username = username
        self.password = password
        self.client_name = client_name
        self.client_version = int(client_version)
        self.api_key = api_key
        self.dry_run = dry_run or not LIVE_SYNC
        self.sent = []
        self.session = None
        self._last_packet = 0.0

    # -- read -----------------------------------------------------------
    def search(self, guess: MediaGuess):
        query = urllib.parse.quote(guess.title)
        url = (f"{ANIDB_HTTP}?request=anime&client={urllib.parse.quote(self.client_name)}"
               f"&clientver={self.client_version}&protover=1&query={query}")
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read()
            text = raw.decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            return []
        return re.findall(r'<anime id="(\d+)"[^>]*>.*?<title[^>]*>(.*?)</title>', text, re.S)[:5]

    def episodes(self, aid):
        """Episode list for an anime: [(epno, eid, title)] over the HTTP API."""
        if self.dry_run:
            return []
        url = (f"{ANIDB_HTTP}?request=anime&client={urllib.parse.quote(self.client_name)}"
               f"&clientver={self.client_version}&protover=1&aid={int(aid)}")
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                text = response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            return []
        found = []
        for block in re.findall(r"<episode[^>]*>.*?</episode>", text, re.S):
            epno = re.search(r"<epno[^>]*>(.*?)</epno>", block, re.S)
            eid = re.search(r'id="(\d+)"', block)
            title = re.search(r"<title[^>]*>(.*?)</title>", block, re.S)
            if epno and eid:
                found.append((epno.group(1).strip(), eid.group(1), (title.group(1) if title else "").strip()))
        return found

    # -- write (UDP) ----------------------------------------------------
    def _udp(self, packet: str, timeout=20):
        if self.dry_run:
            self.sent.append(packet)
            return "DRY_RUN"
        gap = 2.1 - (time.time() - self._last_packet)
        if gap > 0:
            time.sleep(gap)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(packet.encode("utf-8"), (ANIDB_UDP_HOST, ANIDB_UDP_PORT))
            try:
                data, _ = sock.recvfrom(1400)
            except socket.timeout:
                self._last_packet = time.time()
                return "TIMEOUT"
        self._last_packet = time.time()
        return data.decode("utf-8", "replace").rstrip("\x00")

    def auth(self):
        if self.dry_run:
            self.session = "DRYRUNSESSION"
            return "DRY_RUN"
        reply = self._udp(
            f"AUTH user={self.username}&pass={self.password}"
            f"&protover=3&client={self.client_name}&clientver={self.client_version}"
        )
        match = re.search(r"session=(\S+)", reply or "")
        if match:
            self.session = match.group(1)
        return reply

    def mark_episode_watched(self, aid, epno, eid=None, size=None, ed2k=None):
        """Mark one episode as watched in the user's MyList.

        Two documented shapes:
          * with a real file: MYLISTADD size=..&ed2k=..&viewed=1
          * generic entry  : MYLISTADD aid=..&generic=1&epno=..&viewed=1
        The generic form is what the site's own "Add to My List" button writes
        and needs no hash, which is the only workable option for re-encodes
        AniDB has never seen.
        """
        if not self.session:
            self.auth()
        if not self.session:
            return {"error": "no AniDB session (client name/version must be registered)"}
        if size and ed2k:
            packet = (f"MYLISTADD s={self.session}&aid={int(aid)}"
                      f"&size={int(size)}&ed2k={ed2k}&state=1&viewed=1")
        else:
            packet = (f"MYLISTADD s={self.session}&aid={int(aid)}&generic=1"
                      f"&epno={epno}&state=1&viewed=1")
        return {"packet": packet, "reply": self._udp(packet)}


def ed2k_hash(path, chunk=9728000) -> str:
    """AniDB identifies files by their eD2k hash (MD4 over MD4 chunk digests)."""
    try:
        md4 = hashlib.new("md4")
    except (ValueError, TypeError):
        md4 = None

    def new_md4():
        if md4 is not None:
            return hashlib.new("md4")
        return _PureMd4()

    parts = []
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            piece = new_md4()
            piece.update(block)
            parts.append(piece.digest())
    if not parts:
        return ""
    if len(parts) == 1:
        # A file smaller than one eD2k chunk is hashed directly.
        return parts[0].hex()
    whole = new_md4()
    whole.update(b"".join(parts))
    return whole.hexdigest()


class _PureMd4:
    """Minimal MD4, used only when hashlib has no md4 (OpenSSL 3 often lacks it)."""

    def __init__(self):
        self._buffer = b""
        self._counter = 0
        self._state = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476]

    def update(self, data: bytes):
        self._buffer += data
        self._counter += len(data)
        while len(self._buffer) >= 64:
            self._block(self._buffer[:64])
            self._buffer = self._buffer[64:]

    def _block(self, block: bytes):
        import struct

        x = list(struct.unpack("<16I", block))
        a, b, c, d = self._state

        def f(x_, y_, z_):
            return (x_ & y_) | (~x_ & z_)

        def g(x_, y_, z_):
            return (x_ & y_) | (x_ & z_) | (y_ & z_)

        def h(x_, y_, z_):
            return x_ ^ y_ ^ z_

        def lrot(value, bits):
            value &= 0xFFFFFFFF
            return ((value << bits) | (value >> (32 - bits))) & 0xFFFFFFFF

        for i in range(16):
            k = i
            s = [3, 7, 11, 19][i % 4]
            a = lrot((a + f(b, c, d) + x[k]) & 0xFFFFFFFF, s)
            a, b, c, d = d, a, b, c
        for i in range(16):
            k = (i % 4) * 4 + i // 4
            s = [3, 5, 9, 13][i % 4]
            a = lrot((a + g(b, c, d) + x[k] + 0x5A827999) & 0xFFFFFFFF, s)
            a, b, c, d = d, a, b, c
        order = [0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15]
        for i in range(16):
            k = order[i]
            s = [3, 9, 11, 15][i % 4]
            a = lrot((a + h(b, c, d) + x[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            a, b, c, d = d, a, b, c
        self._state = [(self._state[0] + a) & 0xFFFFFFFF,
                       (self._state[1] + b) & 0xFFFFFFFF,
                       (self._state[2] + c) & 0xFFFFFFFF,
                       (self._state[3] + d) & 0xFFFFFFFF]

    def digest(self) -> bytes:
        import struct

        clone = _PureMd4()
        clone._buffer = self._buffer
        clone._counter = self._counter
        clone._state = list(self._state)
        length_bits = (clone._counter * 8) & 0xFFFFFFFFFFFFFFFF
        clone._buffer += b"\x80"
        while len(clone._buffer) % 64 != 56:
            clone._buffer += b"\x00"
        clone._buffer += struct.pack("<Q", length_bits)
        while len(clone._buffer) >= 64:
            clone._block(clone._buffer[:64])
            clone._buffer = clone._buffer[64:]
        return struct.pack("<4I", *clone._state)

    def hexdigest(self) -> str:
        return self.digest().hex()


# ----------------------------------------------------------------- manager


@dataclass
class SyncEvent:
    provider: str
    action: str
    payload: dict
    ok: bool = True
    detail: str = ""
    at: float = field(default_factory=time.time)


class SyncManager:
    """Turns playback events into provider calls, honouring each service's rules.

    Rules that shape this class:
      * Simkl wants one call per user action (play, pause, stop), never a timer.
      * AniList has no scrobble: progress is written at the watched threshold.
      * AniDB has no progress percentage: an episode is either viewed or not.
    """

    def __init__(self, settings=None, dry_run=True):
        self.settings = settings
        self.dry_run = dry_run or not LIVE_SYNC
        self.simkl = SimklClient(dry_run=dry_run)
        self.anilist = AniListClient(dry_run=dry_run)
        self.anidb = AniDbClient(dry_run=dry_run)
        self.events: list[SyncEvent] = []
        self.matches: dict[str, dict] = {}
        self.confirmed: dict[str, dict] = {}
        if settings is not None:
            self.load(settings)

    # -- configuration ---------------------------------------------------
    def load(self, settings):
        """Only non-secret identifiers come from disk.

        Tokens and passwords are never written to the settings file: they live in
        memory for the session only, until they move to the Windows credential
        store.
        """
        self.simkl.client_id = str(settings.value("sync/simkl/client_id", "") or "")
        self.anidb.username = str(settings.value("sync/anidb/username", "") or "")
        self.anidb.client_name = str(settings.value("sync/anidb/client", "vidlab") or "vidlab")
        self.anidb.client_version = int(settings.value("sync/anidb/client_version", 1) or 1)
        for stale in ("sync/simkl/token", "sync/anilist/token", "sync/anidb/password"):
            if settings.contains(stale):
                settings.remove(stale)
        self.simkl.token = load_secret("simkl-token")
        self.anilist.token = load_secret("anilist-token")
        self.anidb.password = load_secret("anidb-password")

    def enabled(self):
        return {
            "Simkl": bool(self.simkl.client_id and self.simkl.token),
            "AniList": bool(self.anilist.token),
            "AniDB": bool(self.anidb.username and self.anidb.password),
        }

    # -- matching --------------------------------------------------------
    def match(self, path, guess: MediaGuess | None = None):
        """Find the provider entry for a local file. Returns what it found."""
        guess = guess or parse_filename(path)
        result = {"guess": guess, "simkl": [], "anilist": [], "anidb": []}
        try:
            result["anilist"] = self.anilist.search(guess)
        except Exception as error:                      # noqa: BLE001
            result["anilist_error"] = str(error)
        try:
            result["simkl"] = self.simkl.search(guess)
        except Exception as error:                      # noqa: BLE001
            result["simkl_error"] = str(error)
        try:
            result["anidb"] = self.anidb.search(guess)
        except Exception as error:                      # noqa: BLE001
            result["anidb_error"] = str(error)
        self.matches[str(path)] = result
        return result

    # -- playback events -------------------------------------------------
    def on_play(self, path, position_seconds, duration_seconds):
        guess = self._guess(path)
        percent = self._percent(position_seconds, duration_seconds)
        return [self._simkl("start", guess, percent, path)]

    def on_pause(self, path, position_seconds, duration_seconds):
        guess = self._guess(path)
        percent = self._percent(position_seconds, duration_seconds)
        return [self._simkl("pause", guess, percent, path)]

    def on_stop(self, path, position_seconds, duration_seconds):
        guess = self._guess(path)
        percent = self._percent(position_seconds, duration_seconds)
        events = [self._simkl("stop", guess, percent, path)]
        if percent >= WATCHED_PERCENT:
            events.extend(self.mark_watched(path, guess))
        return events

    def confirm(self, path, media_id, episode, season=None, title=""):
        """Record the user's explicit confirmation for one file."""
        self.confirmed[str(path)] = {
            "media_id": int(media_id), "episode": int(episode),
            "season": int(season) if season is not None else None, "title": title,
        }
        return self.confirmed[str(path)]

    def confirmation_needed(self, path):
        """Why this file needs a human decision before anything is written."""
        if str(path) in self.confirmed:
            return None
        guess = self._guess(path)
        if guess.episode is None:
            return "no episode number in the file name"
        cached = self.matches.get(str(path)) or {}
        candidates = cached.get("anilist") or []
        if not candidates:
            return "no match found yet"
        if len(candidates) > 1:
            titles = {(c.get("title") or "").lower() for c in candidates[:3]}
            if len(titles) > 1:
                return "more than one possible title"
        return None

    def mark_watched(self, path, guess=None):
        """Mark the episode/film watched on every provider that can."""
        guess = guess or self._guess(path)
        if str(path) not in self.matches:
            self.match(path, guess)
        reason = self.confirmation_needed(path)
        if reason:
            return [SyncEvent(provider="Match", action="needs confirmation", ok=False,
                              detail=reason, payload={"reason": reason})]
        results = []
        if guess.episode is not None:
            confirmed = self.confirmed.get(str(path)) or {}
            media = self._anilist_match(path)
            if confirmed.get("media_id"):
                media = {"id": confirmed["media_id"], "episodes": (media or {}).get("episodes")}
            if media:
                results.append(self._record(
                    "AniList", "progress",
                    self.anilist.apply_progress(media["id"], guess.episode,
                                                media.get("episodes"))
                ))
            anidb_entry = self._anidb_match(path)
            if anidb_entry:
                results.append(self._record(
                    "AniDB", "mylist",
                    self.anidb.mark_episode_watched(*anidb_entry)
                ))
        return results

    # -- helpers ---------------------------------------------------------
    def _record(self, provider, action, result):
        ok = not (isinstance(result, dict) and result.get("error"))
        event = SyncEvent(provider=provider, action=action, payload=result, ok=ok,
                          detail="" if ok else str(result.get("error")))
        self.events.append(event)
        return event

    def _simkl(self, action, guess, percent, path):
        ids = {}
        match = self.matches.get(str(path), {})
        for candidate in match.get("simkl") or []:
            if isinstance(candidate, dict) and candidate.get("ids"):
                ids = candidate["ids"]
                break
        return self._record("Simkl", action, self.simkl.scrobble(action, guess, percent, ids))

    def _anilist_match(self, path):
        cached = self.matches.get(str(path), {})
        for candidate in cached.get("anilist") or []:
            return candidate
        return None

    def _anidb_match(self, path):
        """(aid, episode number) for the AniDB MyList write, when a match exists."""
        cached = self.matches.get(str(path), {})
        entries = cached.get("anidb") or []
        guess = self._guess(path)
        if not entries or guess.episode is None:
            return None
        first = entries[0]
        aid = first[0] if isinstance(first, (list, tuple)) else None
        if not aid:
            return None
        return (aid, guess.episode)

    def _guess(self, path):
        cached = self.matches.get(str(path))
        if cached and isinstance(cached.get("guess"), MediaGuess):
            return cached["guess"]
        return parse_filename(path)

    @staticmethod
    def _percent(position, duration):
        try:
            if not duration or duration <= 0:
                return 0.0
            return max(0.0, min(100.0, float(position) / float(duration) * 100.0))
        except (TypeError, ValueError):
            return 0.0
