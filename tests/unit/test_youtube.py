import gzip
import io
import json
import random
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests
from urllib3 import HTTPResponse
from youtube_transcript_api import _errors as yt

from app.services import youtube
from app.services.youtube import FetchError, Track, parse_video_id, select_track

VIDEO = "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/watch?v={VIDEO}",
        f"https://youtube.com/watch?list=PL1&v={VIDEO}&t=42s",
        f"http://m.youtube.com/watch?v={VIDEO}",
        f"https://music.youtube.com/watch?v={VIDEO}",
        f"https://youtu.be/{VIDEO}?si=abc",
        f"youtu.be/{VIDEO}",
        f"https://www.youtube.com/shorts/{VIDEO}",
        f"https://www.youtube.com/embed/{VIDEO}?rel=0",
        f"https://www.youtube.com/live/{VIDEO}",
        f"https://www.youtube-nocookie.com/embed/{VIDEO}",
        f"  https://WWW.YouTube.com/watch?v={VIDEO}  ",
    ],
)
def test_video_urls(url):
    assert parse_video_id(url) == VIDEO


@pytest.mark.parametrize(
    "url",
    [
        "",
        VIDEO,
        "https://www.youtube.com/",
        "https://www.youtube.com/@channel",
        "https://www.youtube.com/playlist?list=PL123",
        "https://www.youtube.com/watch?v=short",
        f"https://www.youtube.com/watch?v={VIDEO}extra",
        f"https://evil.com/watch?v={VIDEO}",
        f"https://youtube.com.evil.com/watch?v={VIDEO}",
        f"https://youtube.com@evil.com/watch?v={VIDEO}",
        f"ftp://youtube.com/watch?v={VIDEO}",
        "https://[broken/watch",
    ],
)
def test_other_urls_are_rejected(url):
    assert parse_video_id(url) is None


def tracks(*specs):
    return [Track(s.lstrip("~"), s, s.startswith("~")) for s in specs]  # ~ = automatic


@pytest.mark.parametrize(
    ("available", "wanted", "expected"),
    [
        (["de", "en"], "en", "en"),
        (["~en", "en"], "en", "en"),
        (["~en", "en-US"], "en", "~en"),
        (["~en-GB", "en-US"], "en", "en-US"),
        (["en"], "en-US", "en"),
        (["pt-BR"], "PT-br", "pt-BR"),
        (["zh-Hans"], "zh", "zh-Hans"),
        (["zh-Hans"], "zh-Hant", None),
        (["de", "~fr"], "en", None),
        ([], "en", None),
    ],
)
def test_language_choice(available, wanted, expected):
    found = select_track(tracks(*available), wanted)
    assert (found.name if found else None) == expected


# --- fetching, with YouTube faked at the HTTP level -------------------------


class FakeYouTube:
    """Answers the three requests a fetch makes, and records them."""

    def __init__(self):
        self.key = "KEY1"
        self.player = {
            "playabilityStatus": {"status": "OK"},
            "captions": {
                "playerCaptionsTracklistRenderer": {
                    "captionTracks": [
                        {
                            "baseUrl": "https://www.youtube.com/api/timedtext?v=x",
                            "name": {"runs": [{"text": "English"}]},
                            "languageCode": "en",
                        }
                    ]
                }
            },
        }
        self.caption_results = []  # popped first: exceptions, or (status, body)
        self.player_results = []
        self.calls = []

    def request(self, method, url, **kwargs):
        assert kwargs["timeout"] == (youtube.CONNECT_TIMEOUT, youtube.READ_TIMEOUT)
        if "/watch" in url:
            self.calls.append("page")
            return self.reply(200, f'"INNERTUBE_API_KEY": "{self.key}"')
        if "/player" in url:
            self.calls.append("player")
            if self.player_results:
                return self.reply(*self.player_results.pop(0))
            if f"key={self.key}" not in url:
                return self.reply(400, "bad key")
            return self.reply(200, json.dumps(self.player))
        self.calls.append("captions")
        if self.caption_results:
            result = self.caption_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return self.reply(*result)
        return self.reply(
            200, '<transcript><text start="1.5" dur="2">it&amp;#39;s</text></transcript>'
        )

    @staticmethod
    def reply(status, body):
        response = requests.Response()
        response.status_code = status
        response.encoding = "utf-8"
        response.raw = HTTPResponse(io.BytesIO(body.encode()), preload_content=False)
        return response


@pytest.fixture
def fake(monkeypatch):
    fake = FakeYouTube()
    monkeypatch.setattr(
        requests.Session, "request", lambda s, method, url, **kw: fake.request(method, url, **kw)
    )
    monkeypatch.setattr(youtube, "_shared_key", youtube._SharedKey())
    fake.pauses = []
    monkeypatch.setattr(youtube.time, "sleep", fake.pauses.append)
    return fake


def test_the_watch_page_is_downloaded_once(fake):
    first = youtube._fetch_blocking(VIDEO, "en")
    second = youtube._fetch_blocking("aaaaaaaaaaa", "en")
    assert fake.calls == ["page", "player", "captions", "player", "captions"]
    assert first.segments == [{"start": 1.5, "duration": 2.0, "text": "it's"}]
    assert 0 < second.bytes_used < first.bytes_used


def test_a_missing_language_lists_the_tracks_without_downloading_any(fake):
    result = youtube._fetch_blocking(VIDEO, "de")
    assert result.track is None
    assert [track.language for track in result.tracks] == ["en"]
    assert "captions" not in fake.calls


def test_a_rejected_key_is_replaced(fake, monkeypatch):
    youtube._fetch_blocking(VIDEO, "en")
    fake.key = "KEY2"
    monkeypatch.setattr(youtube, "KEY_MIN_AGE", 0)
    fake.calls.clear()
    assert youtube._fetch_blocking(VIDEO, "en").segments
    assert fake.calls == ["player", "page", "player", "captions"]


def test_a_new_key_is_not_replaced_again_at_once(fake):
    """A 403 right after a refresh is a blocked IP; re-reading costs 360 KB."""
    youtube._fetch_blocking(VIDEO, "en")
    fake.calls.clear()
    fake.player_results = [(403, "blocked")]
    assert youtube._fetch_blocking(VIDEO, "en").segments
    assert fake.calls == ["player", "player", "captions"]


@pytest.mark.parametrize(
    "problem",
    [requests.ReadTimeout(), requests.exceptions.ProxyError(), (429, ""), (500, ""), (200, "")],
)
def test_temporary_problems_are_retried(fake, problem):
    fake.caption_results = [problem, problem]
    result = youtube._fetch_blocking(VIDEO, "en")
    assert result.segments and fake.calls.count("captions") == 3


def test_retries_are_limited(fake):
    fake.caption_results = [requests.ReadTimeout()] * 9
    with pytest.raises(FetchError) as error:
        youtube._fetch_blocking(VIDEO, "en")
    assert error.value.code == youtube.SOURCE_UNAVAILABLE and not error.value.permanent
    assert fake.calls.count("captions") == youtube.MAX_ATTEMPTS
    assert fake.pauses == list(youtube.RETRY_PAUSES)
    assert error.value.bytes_used > 0


def test_the_last_attempt_can_still_succeed(fake, monkeypatch):
    sessions = []
    attempt = youtube._attempt
    monkeypatch.setattr(
        youtube, "_attempt", lambda s, *args: sessions.append(s) or attempt(s, *args)
    )
    fake.caption_results = [(429, "")] * (youtube.MAX_ATTEMPTS - 1)
    assert youtube._fetch_blocking(VIDEO, "en").segments
    # A new session each time, so a rotating proxy gives a new IP.
    assert len(set(map(id, sessions))) == youtube.MAX_ATTEMPTS


def test_no_attempt_starts_after_the_deadline(fake, monkeypatch):
    monkeypatch.setattr(youtube, "RETRY_DEADLINE", 0)
    fake.caption_results = [requests.ReadTimeout()] * 9
    with pytest.raises(FetchError):
        youtube._fetch_blocking(VIDEO, "en")
    assert fake.calls.count("captions") == 1 and fake.pauses == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ({"status": "ERROR", "reason": "This video is unavailable"}, "VIDEO_UNAVAILABLE"),
        ({"status": "LOGIN_REQUIRED", "reason": "This video is private"}, "VIDEO_UNAVAILABLE"),
        (
            {"status": "LOGIN_REQUIRED", "reason": "This video may be inappropriate for some users."},
            "VIDEO_RESTRICTED",
        ),
        ({"status": "OK"}, "CAPTIONS_UNAVAILABLE"),
    ],
)
def test_permanent_problems_are_not_retried(fake, status, code):
    fake.player = {"playabilityStatus": status}
    with pytest.raises(FetchError) as error:
        youtube._fetch_blocking(VIDEO, "en")
    assert (error.value.code, error.value.permanent) == (code, True)
    assert fake.calls.count("player") == 1


def test_bot_checks_and_country_blocks_are_retried_on_another_ip():
    assert youtube._classify(yt.RequestBlocked(VIDEO)) == ("SOURCE_UNAVAILABLE", False)
    blocked = yt.VideoUnplayable(VIDEO, "Not available in your country", [])
    assert youtube._classify(blocked) == ("VIDEO_UNAVAILABLE", False)


@pytest.mark.parametrize("cut_off", [False, True])
def test_the_meter_counts_compressed_chunked_downloads(cut_off):
    """Against a real server: YouTube compresses and chunks its responses."""
    text = "".join(random.Random(1).choices("abcdefgh ", k=300_000))
    packed = gzip.compress(text.encode())
    sent = packed[: len(packed) // 2] if cut_off else packed

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for start in range(0, len(sent), 10_000):
                piece = sent[start : start + 10_000]
                self.wfile.write(b"%x\r\n%b\r\n" % (len(piece), piece))
            if not cut_off:
                self.wfile.write(b"0\r\n\r\n")
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    session = youtube._MeteredSession()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        if cut_off:
            with pytest.raises(Exception) as error:
                session.get(url)
            assert youtube._classify(error.value) == ("SOURCE_UNAVAILABLE", False)
        else:
            assert session.get(url).text == text
    finally:
        server.shutdown()
        server.server_close()
    assert len(sent) <= session.bytes_used + 10_000
    assert session.bytes_used <= len(sent) + 1_000
