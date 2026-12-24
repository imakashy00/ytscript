"""Fetching captions from YouTube.

Built on youtube-transcript-api (pinned to an exact version, because this file
relies on its internals). The library downloads the ~360 KB watch page for every
video only to read an API key that is the same for all of them. Residential
proxy data is our main cost, so `_SharedKeyFetcher` reads the key once and
reuses it, which cuts a fetch from roughly 420 KB to 60 KB.

This uses an undocumented YouTube endpoint and can stop working at any time.
"""

from __future__ import annotations

import asyncio
import gzip
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from loguru import logger as log
from youtube_transcript_api import _errors as yt
from youtube_transcript_api._transcripts import TranscriptListFetcher

from app.core.settings import settings

CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 5.0
MAX_ATTEMPTS = 5
# Seconds before the 2nd, 3rd, ... attempt. A blocked IP fails at once, so
# without a pause every attempt could be used up within a second.
RETRY_PAUSES = (0.25, 0.5, 1.0, 2.0)
# No new attempt starts after this many seconds.
RETRY_DEADLINE = 15.0

KEY_MAX_AGE = 24 * 3600
# A rejected key is replaced at most this often. A rejection right after a
# refresh means the proxy IP is blocked, not that the key is wrong.
KEY_MIN_AGE = 300


# ---------------------------------------------------------------------------
# URLs and languages
# ---------------------------------------------------------------------------
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}
_ID_PATHS = {"shorts", "embed", "live", "v"}


def parse_video_id(url: str) -> str | None:
    """The video ID in a YouTube video URL, or None for anything else."""
    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    path = [piece for piece in parts.path.split("/") if piece]
    candidate = ""
    if host in {"youtu.be", "www.youtu.be"}:
        candidate = path[0] if path else ""
    elif host in _YOUTUBE_HOSTS:
        if path == ["watch"]:
            candidate = parse_qs(parts.query).get("v", [""])[0]
        elif len(path) >= 2 and path[0] in _ID_PATHS:
            candidate = path[1]
    return candidate if _VIDEO_ID.fullmatch(candidate) else None


@dataclass(frozen=True, slots=True)
class Track:
    language: str
    name: str
    is_generated: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "language": self.language,
            "name": self.name,
            "is_generated": self.is_generated,
        }


def _same_base(a: str, b: str) -> bool:
    base_a, base_b = a.partition("-")[0], b.partition("-")[0]
    if base_a != base_b:
        return False
    # zh-Hans and zh-Hant are different scripts, not regional variants.
    return base_a != "zh" or a == base_a or b == base_b


def select_track(tracks: list[Track], language: str) -> Track | None:
    """Exact language first, then the same base language ("en" and "en-US").
    Within each, captions written by people win over automatic ones."""
    wanted = language.strip().lower()
    human_first = sorted(tracks, key=lambda track: track.is_generated)
    for track in human_first:
        if track.language.lower() == wanted:
            return track
    for track in human_first:
        if _same_base(track.language.lower(), wanted):
            return track
    return None


# ---------------------------------------------------------------------------
# Results and errors
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class Fetched:
    tracks: list[Track]
    # None when the video has captions, but not in the requested language.
    track: Track | None
    segments: list[dict[str, Any]] = field(default_factory=list)
    bytes_used: int = 0


class FetchError(Exception):
    """`permanent` errors describe the video itself, so retrying cannot help."""

    def __init__(self, code: str, *, permanent: bool, bytes_used: int = 0):
        super().__init__(code)
        self.code = code
        self.permanent = permanent
        self.bytes_used = bytes_used


SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"


def _classify(exc: Exception) -> tuple[str, bool]:
    """(error code, permanent) for anything the library or `requests` raises."""
    if isinstance(exc, yt.TranscriptsDisabled):
        return "CAPTIONS_UNAVAILABLE", True
    if isinstance(exc, yt.AgeRestricted):
        return "VIDEO_RESTRICTED", True
    if isinstance(exc, (yt.VideoUnavailable, yt.InvalidVideoId)):
        return "VIDEO_UNAVAILABLE", True
    if isinstance(exc, yt.VideoUnplayable):
        # Blocked in the proxy's country: another IP may be allowed to watch it.
        if "country" in (exc.reason or "").lower():
            return "VIDEO_UNAVAILABLE", False
        return "VIDEO_UNAVAILABLE", True
    return SOURCE_UNAVAILABLE, False


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class _MeteredSession(requests.Session):
    """Adds timeouts and counts the bytes that crossed the proxy."""

    def __init__(self) -> None:
        super().__init__()
        self.bytes_used = 0
        self.trust_env = False
        self.headers["Accept-Language"] = "en-US"
        self.headers["Accept-Encoding"] = "gzip"
        proxy = settings.PROXY_URL.get_secret_value()
        if proxy:
            self.proxies = {"http": proxy, "https": proxy}

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", (CONNECT_TIMEOUT, READ_TIMEOUT))
        response = super().request(*args, **kwargs, stream=True)
        self.bytes_used += sum(len(k) + len(v) + 4 for k, v in response.headers.items())
        # Read the compressed bytes ourselves, because that is what the proxy
        # bills. urllib3's own counter ignores chunked responses, which YouTube
        # uses. Counting as we go also covers downloads that break off.
        chunks = []
        for chunk in response.raw.stream(65536, decode_content=False):
            self.bytes_used += len(chunk)
            chunks.append(chunk)
        body = b"".join(chunks)
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        response._content = body
        response._content_consumed = True
        return response


class _SharedKey:
    """YouTube's public web API key, read from one watch page and reused."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value: str | None = None
        self._read_at = 0.0

    def _age(self) -> float:
        return time.monotonic() - self._read_at

    def get(self, read) -> str:
        with self._lock:
            if self._value is None or self._age() > KEY_MAX_AGE:
                self._value, self._read_at = read(), time.monotonic()
            return self._value

    def replace(self, rejected: str, read) -> str | None:
        """A newer key than `rejected`, or None if the key is not the problem."""
        with self._lock:
            if self._value != rejected:
                return self._value
            if self._age() < KEY_MIN_AGE:
                return None
            self._value, self._read_at = read(), time.monotonic()
            return self._value if self._value != rejected else None


_shared_key = _SharedKey()


def _status_of(exc: yt.YouTubeRequestFailed) -> int | None:
    # The library keeps only a string; the original HTTPError is its context.
    response = getattr(exc.__context__, "response", None)
    return getattr(response, "status_code", None)


class _SharedKeyFetcher(TranscriptListFetcher):
    def _fetch_captions_json(self, video_id: str, try_number: int = 0) -> dict:
        def read_key() -> str:
            return self._extract_innertube_api_key(
                self._fetch_video_html(video_id), video_id
            )

        key = _shared_key.get(read_key)
        try:
            data = self._fetch_innertube_data(video_id, key)
        except yt.YouTubeRequestFailed as exc:
            if _status_of(exc) not in {400, 403}:
                raise
            new_key = _shared_key.replace(key, read_key)
            if new_key is None:
                raise
            data = self._fetch_innertube_data(video_id, new_key)
        return self._extract_captions_json(data, video_id)


def _attempt(session: _MeteredSession, video_id: str, language: str) -> Fetched:
    listing = {
        Track(item.language_code, item.language, item.is_generated): item
        for item in _SharedKeyFetcher(session, proxy_config=None).fetch(video_id)
    }
    tracks = list(listing)
    track = select_track(tracks, language)
    if track is None:
        return Fetched(tracks, None)
    segments = [
        {"start": item.start, "duration": item.duration, "text": item.text}
        for item in listing[track].fetch()
    ]
    return Fetched(tracks, track, segments)


def _fetch_blocking(video_id: str, language: str) -> Fetched:
    started = time.monotonic()
    used = 0
    code = SOURCE_UNAVAILABLE
    for attempt in range(1, MAX_ATTEMPTS + 1):
        # A new session is a new connection, so a rotating proxy gives a new IP.
        session = _MeteredSession()
        try:
            result = _attempt(session, video_id, language)
        except Exception as exc:
            used += session.bytes_used
            code, permanent = _classify(exc)
            log.info(
                "Fetch {} attempt {} failed: {} ({}), {} bytes",
                video_id, attempt, code, type(exc).__name__, session.bytes_used,
            )  # fmt: skip
            if permanent:
                raise FetchError(code, permanent=True, bytes_used=used) from None
            if attempt == MAX_ATTEMPTS:
                break
            pause = RETRY_PAUSES[attempt - 1]
            if time.monotonic() - started + pause > RETRY_DEADLINE:
                break
            time.sleep(pause)
        else:
            result.bytes_used = used + session.bytes_used
            log.info(
                "Fetch {} ok: attempt {}, {} bytes, {:.2f}s",
                video_id, attempt, result.bytes_used, time.monotonic() - started,
            )  # fmt: skip
            return result
        finally:
            session.close()
    raise FetchError(code, permanent=False, bytes_used=used)


# The library is synchronous. A dedicated pool caps how many fetches run at once.
_pool = ThreadPoolExecutor(
    max_workers=settings.TRANSCRIPT_CONCURRENCY, thread_name_prefix="youtube"
)
_in_flight: dict[tuple[str, str], asyncio.Task[Fetched]] = {}


async def fetch(video_id: str, language: str) -> Fetched:
    """Fetch a transcript. Simultaneous calls for the same one share the work."""
    key = (video_id, language.lower())
    task = _in_flight.get(key)
    if task is None:

        async def run() -> Fetched:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(_pool, _fetch_blocking, video_id, language)

        task = asyncio.create_task(run())
        _in_flight[key] = task
        task.add_done_callback(lambda _: _in_flight.pop(key, None))
    # shield: one caller disconnecting must not cancel the fetch for the others.
    return await asyncio.shield(task)
