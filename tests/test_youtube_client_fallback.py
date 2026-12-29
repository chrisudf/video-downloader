"""A pinned youtube_player_client that stops working must not block downloads.

yt-dlp is replaced by tests/fake_ytdlp.py, run as a real subprocess, so the
arguments, exit codes and output parsing are the ones production uses.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from backend.config import config
from backend.downloaders import youtube
from backend.models import DownloadRequest

FAKE = str(Path(__file__).with_name("fake_ytdlp.py"))
YT = "https://www.youtube.com/watch?v=abc"
NO_FORMAT = "ERROR: [youtube] abc: Requested format is not available."
FORBIDDEN = "ERROR: unable to download video data: HTTP Error 403: Forbidden"
PRIVATE = "ERROR: [youtube] abc: Private video"


@pytest.fixture
def ytdlp(monkeypatch, tmp_path):
    """Configure the fake; returns a function giving the calls made so far."""
    log = tmp_path / "calls.jsonl"
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(program, *args, **kwargs):
        return await real_exec(sys.executable, FAKE, *args, **kwargs)

    async def no_info():
        return {"age_days": None}

    monkeypatch.setattr(youtube.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(youtube.tools, "_ytdlp_info", no_info)
    monkeypatch.setitem(config._data, "ytdlp_path", sys.executable)
    monkeypatch.setitem(config._data, "custom_headers", {})
    monkeypatch.setenv("FAKE_LOG", str(log))

    def setup(pin="", pinned_error="", default_error=""):
        monkeypatch.setitem(config._data, "youtube_player_client", pin)
        monkeypatch.setenv("FAKE_PINNED_ERROR", pinned_error)
        monkeypatch.setenv("FAKE_DEFAULT_ERROR", default_error)

    def calls():
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]

    setup.calls = calls
    return setup


def pinned(call):
    return any("player_client=" in a for a in call)


def probe(url=YT):
    return asyncio.run(youtube.YouTubeDownloader().probe(url))


def download(tmp_path, cancel=None, url=YT):
    events = []

    async def go():
        ev = asyncio.Event()

        async def on_progress(e):
            events.append(e)
            if cancel and e.message and cancel in e.message:
                ev.set()

        req = DownloadRequest(
            url=url, format_id="ba", downloader="youtube", save_dir=str(tmp_path / "out")
        )
        return await youtube.YouTubeDownloader().download(req, on_progress, ev)

    return asyncio.run(go()), events


def test_probe_drops_a_broken_pin_and_says_so(ytdlp):
    ytdlp("web", NO_FORMAT)
    result = probe()
    assert [pinned(c) for c in ytdlp.calls()] == [True, False]
    assert any(f.height == 1080 for f in result.formats)
    assert '"web"' in result.notice


def test_probe_keeps_a_working_pin(ytdlp):
    ytdlp("web")
    assert probe().notice is None
    assert [pinned(c) for c in ytdlp.calls()] == [True]


def test_probe_reports_when_both_fail(ytdlp):
    ytdlp("web", NO_FORMAT, FORBIDDEN)
    with pytest.raises(RuntimeError, match="(?s)HTTP Error 403.*both failed"):
        probe()
    assert len(ytdlp.calls()) == 2


@pytest.mark.parametrize("pin,error", [("web", PRIVATE), ("", NO_FORMAT)])
def test_probe_does_not_retry_when_it_cannot_help(ytdlp, pin, error):
    ytdlp(pin, error, error)
    with pytest.raises(RuntimeError) as e:
        probe()
    assert "both failed" not in str(e.value)
    assert len(ytdlp.calls()) == 1


def test_other_sites_ignore_the_pin(ytdlp):
    ytdlp("web", default_error=NO_FORMAT)
    with pytest.raises(RuntimeError):
        probe("https://vimeo.com/1")
    assert [pinned(c) for c in ytdlp.calls()] == [False]


@pytest.mark.parametrize("error", [NO_FORMAT, FORBIDDEN])
def test_download_drops_a_broken_pin(ytdlp, tmp_path, error):
    ytdlp("web", error)
    path, events = download(tmp_path)
    first, second = ytdlp.calls()
    assert pinned(first) and not pinned(second)
    # A different format under the same filename must not be resumed.
    assert "--no-continue" in second and "--no-continue" not in first
    assert Path(path).read_text() == "media"
    assert events[-1].status == "done"
    assert not any(e.status == "error" for e in events)


def test_download_does_not_repeat_unrelated_failures(ytdlp, tmp_path):
    ytdlp("web", "ERROR: No space left on device")
    with pytest.raises(RuntimeError, match="No space left"):
        download(tmp_path)
    assert len(ytdlp.calls()) == 1


@pytest.mark.parametrize("pin", ["web", ""])
def test_download_ignores_a_403_it_recovered_from(ytdlp, tmp_path, pin):
    error = (
        "[download] Got error: HTTP Error 403: Forbidden. Retrying (1/10)...\n"
        "ERROR: No space left on device"
    )
    ytdlp(pin, error, error)
    with pytest.raises(RuntimeError, match="No space left"):
        download(tmp_path)
    assert len(ytdlp.calls()) == 1


def test_download_retries_when_fragments_give_up_on_403(ytdlp, tmp_path, monkeypatch):
    ytdlp(default_error=(
        "[download] Got error: HTTP Error 403: Forbidden. Giving up after 10 retries\n"
        "ERROR: fragment 1 not found, unable to continue"
    ))
    monkeypatch.setenv("FAKE_FAIL_FIRST", "1")
    download(tmp_path)
    assert len(ytdlp.calls()) == 2


def test_probe_recognises_the_long_bot_check_message(ytdlp):
    ytdlp("web", "ERROR: [youtube] abc: Sign in to confirm you're not a bot. " + "x" * 500)
    assert probe().notice


def test_download_reports_when_both_fail(ytdlp, tmp_path):
    ytdlp("web", FORBIDDEN, FORBIDDEN)
    with pytest.raises(RuntimeError, match="both failed"):
        download(tmp_path)
    # Pinned once, then the default: one run plus the 403 retries.
    calls = ytdlp.calls()
    assert [pinned(c) for c in calls] == [True] + [False] * (1 + youtube._MAX_403_RETRIES)
    # The pinned attempt's .part may still be there on any of them.
    assert all("--no-continue" in c for c in calls[1:])


def test_download_retries_a_403_with_fresh_urls(ytdlp, tmp_path, monkeypatch):
    ytdlp(default_error=FORBIDDEN)
    monkeypatch.setenv("FAKE_FAIL_FIRST", "2")
    path, events = download(tmp_path)
    assert Path(path).read_text() == "media"
    assert len(ytdlp.calls()) == 3
    # Same client and format each time, so a partial file can be resumed.
    assert not any("--no-continue" in c for c in ytdlp.calls())
    assert not any(e.status == "error" for e in events)


def test_other_sites_do_not_retry_a_403(ytdlp, tmp_path):
    ytdlp(default_error=FORBIDDEN)
    with pytest.raises(RuntimeError, match="403"):
        download(tmp_path, url="https://vimeo.com/1")
    assert len(ytdlp.calls()) == 1


def test_cancel_during_the_pinned_attempt_does_not_retry(ytdlp, tmp_path):
    ytdlp("web", FORBIDDEN)
    with pytest.raises(asyncio.CancelledError):
        download(tmp_path, cancel="HTTP Error 403")
    assert len(ytdlp.calls()) == 1
