from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from .. import tools
from ..config import (
    JS_RUNTIME_NAMES,
    config,
    format_js_runtime,
    normalize_headers,
    parse_js_runtime,
)
from ..models import DownloadRequest, FormatOption, InspectResult
from .base import BaseDownloader, ProgressCallback, ProgressEvent
from .registry import register

# We shell out to the user's yt-dlp.exe for BOTH probe and download. Rationale:
# YouTube's anti-bot machinery (n-challenge, PO tokens, "confirm you're not a
# bot") is a moving target the yt-dlp team patches constantly. The standalone
# binary updates as one blob and is the configuration upstream tests against.
# Using the exe for probe too means both paths share the same reliability
# characteristics — and, critically, the same _youtube_args() below, so the
# formats we offer are the formats we can actually fetch.
#
# Note the exe does NOT bundle a JS runtime: yt-dlp deprecated JS-runtime-less
# YouTube extraction, and without one the good formats are never listed.
#
# The pip-installed `yt_dlp` module is imported lazily only as a last-resort
# fallback for environments that have no exe on disk.


_YT_HOST_RE = re.compile(
    r"^(https?://)?([\w-]+\.)*(youtube\.com|youtu\.be|bilibili\.com|vimeo\.com|"
    r"twitch\.tv|nicovideo\.jp|dailymotion\.com|twitter\.com|x\.com|tiktok\.com|"
    r"instagram\.com|facebook\.com|reddit\.com|soundcloud\.com)/",
    re.IGNORECASE,
)

# yt-dlp progress line: "[download]  16.1% of   12.43MiB at    2.44MiB/s ETA 00:04"
_PROGRESS_RE = re.compile(
    r"\[download\]\s+(?P<pct>\d+\.\d+)%\s+of\s+~?\s*\S+\s+at\s+(?P<speed>\S+\s*\S*)\s+ETA\s+(?P<eta>[\d:\-]+)"
)
_DEST_RE = re.compile(r"\[(?:download|Merger|ExtractAudio)\]\s+(?:Destination|Merging formats into):?\s+\"?(?P<path>.+?)\"?$")


def _header_args(headers: dict[str, str]) -> list[str]:
    """Render headers as yt-dlp CLI args. Note yt-dlp splits --add-header on
    the FIRST colon, so "Name:Value" (no space) is the documented form."""
    args: list[str] = []
    for k, v in normalize_headers(headers).items():
        args += ["--add-header", f"{k}:{v}"]
    return args


def _detect_js_runtime() -> Optional[str]:
    """A --js-runtimes argument value, or None.

    yt-dlp enables only deno by default, so node/bun have to be named
    explicitly even when they are installed.

    The configured value is normalised rather than passed through: the flag
    takes RUNTIME[:PATH], so a plain "/usr/bin/node" would be read as the
    name of an unsupported runtime. parse_js_runtime recovers the name from
    the filename and format_js_runtime renders it back in the form yt-dlp
    accepts. An unrecognisable value falls through to auto-detection instead
    of being passed on to be rejected.
    """
    parsed = parse_js_runtime(getattr(config, "js_runtime", ""))
    if parsed:
        return format_js_runtime(parsed)
    for name in JS_RUNTIME_NAMES:
        if shutil.which(name):
            return name
    return None


_YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def _is_youtube(url: str) -> bool:
    """Host-based, not substring-based: a bare "youtube.com/..." has no dot
    before the host, and "evil-youtube.com" must not match."""
    host = urlsplit(url if "//" in url else f"//{url}").hostname or ""
    host = host.lower()
    return any(host == h or host.endswith(f".{h}") for h in _YT_HOSTS)


def _pinned_client(url: str) -> str:
    """The configured youtube_player_client if it applies to `url`, else ""."""
    if not _is_youtube(url):
        return ""
    return str(getattr(config, "youtube_player_client", "") or "").strip()


# Failures another player client may not have. Anything else (private video,
# no network, disk full, ffmpeg) would only fail a second time, after
# downloading everything again.
_CLIENT_FAILURE_RE = re.compile(
    r"Requested format is not available|No video formats found|"
    r"Only images are available|HTTP Error 403|page needs to be reloaded|"
    r"Sign in to confirm you.{1,3}re not a bot",
    re.IGNORECASE,
)


# YouTube refuses some of the media URLs it hands out: on 2026-12-29 between
# one download in ten and one in three got a 403, on both the August nightly
# and 2026.12.12, and the next extraction usually worked. yt-dlp's own
# --retries reuses the refused URL, so only a new run helps.
_MAX_403_RETRIES = 3


def _fatal_lines(log: list[str]) -> str:
    """The lines saying why yt-dlp stopped. The rest can mention errors it
    recovered from, such as a 403 on a fragment that then downloaded."""
    return "\n".join(x for x in log if "ERROR:" in x or "Giving up after" in x)


def _should_drop_pin(url: str, error: str) -> bool:
    """Whether to retry `url` with yt-dlp's own client selection.

    A pinned client is right only until YouTube changes what it serves that
    client: "web" was pinned while the default 403'd, and by 2026-12-29 it
    returned images only while the default worked.
    """
    return bool(_pinned_client(url)) and bool(_CLIENT_FAILURE_RE.search(error))


def _youtube_args(url: str, *, use_pin: bool = True) -> list[str]:
    """Flags that keep YouTube downloads working, shared by probe and download.

    Two independent breakages, both of which must be worked around or the
    download dies with "HTTP Error 403: Forbidden" partway through:

    - yt-dlp's default client selection currently lands on clients whose media
      URLs 403. Pinning the client fixes it; verified that the default fails
      and web_safari/web/tv succeed on the same video.
    - Those clients only expose the good formats when a JS runtime is present,
      otherwise extraction reports "Requested format is not available".

    Both are YouTube-specific and both are moving targets, so both are
    overridable from config rather than hard-coded.

    MUST be applied identically to probe and download: the probe's format ids
    come from whichever client answered, and a download using a different
    client would be asked for an id that client never offered. The fallback
    in _should_drop_pin keeps to this: the ids we offer are height selectors,
    not itags, and a download that hits the same failure drops the pin too.
    """
    args: list[str] = []
    if not _is_youtube(url):
        return args
    client = _pinned_client(url) if use_pin else ""
    if client:
        args += ["--extractor-args", f"youtube:player_client={client}"]
    runtime = _detect_js_runtime()
    if runtime:
        args += ["--js-runtimes", runtime]
    return args


_BILIBILI_HOSTS = ("bilibili.com",)


def _is_bilibili(url: str) -> bool:
    host = urlsplit(url if "//" in url else f"//{url}").hostname or ""
    host = host.lower()
    return any(host == h or host.endswith(f".{h}") for h in _BILIBILI_HOSTS)


def _site_download_args(url: str) -> list[str]:
    """Download-only flags a particular site needs.

    Bilibili serves video and audio as two whole .m4s files, and part of its
    CDN (upos-*-mirrorcosov.bilivideo.com, verified 2026-11-30) answers a GET
    without a Range header with "HTTP Error 567". yt-dlp fetches a plain file
    in one request with no Range, so the audio failed after the video had
    already downloaded. --http-chunk-size makes every request a ranged one;
    it also lifted throughput from ~0.7 to ~11 MiB/s on the same file.
    """
    if _is_bilibili(url):
        return ["--http-chunk-size", "10M"]
    return []


async def _probe_via_exe(url: str, *, use_pin: bool = True) -> dict[str, Any]:
    """Ask yt-dlp.exe for metadata as JSON. Preferred path — the bundled
    JS runtime handles YouTube's current n-challenge / bot check better
    than the pip package."""
    ytdlp = config.ytdlp_path
    # shutil.which handles both absolute paths and bare command names that
    # resolve via PATH. Path().exists() would falsely reject a bare "yt-dlp"
    # even when the exe is available on PATH.
    if shutil.which(ytdlp) is None:
        raise FileNotFoundError(ytdlp)
    args = [
        ytdlp, url,
        "--dump-single-json", "--no-download", "--no-warnings", "--no-playlist",
    ]
    # Probe must use the same headers as the download, or a site that gates
    # metadata behind a Cookie/Referer fails here before the user ever gets a
    # format list.
    args += _header_args(config.headers())
    args += _youtube_args(url, use_pin=use_pin)
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **tools.SPAWN_KWARGS,  # no console window from the packaged GUI build
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0 or not stdout:
        err = stderr.decode("utf-8", errors="replace").strip() or "yt-dlp.exe returned no output"
        # Strip ANSI colour codes yt-dlp emits on some terminals
        err = re.sub(r"\x1b\[[0-9;]*m", "", err)
        # Long enough to keep the start of the bot-check message, which
        # _CLIENT_FAILURE_RE has to see.
        raise RuntimeError(err[-1000:])
    return json.loads(stdout.decode("utf-8", errors="replace"))


async def _probe_with_fallback(url: str) -> tuple[dict[str, Any], Optional[str]]:
    """Probe, dropping a pinned client that no longer works. Returns the
    metadata and a notice for the user when the pin had to be dropped."""
    try:
        return await _probe_via_exe(url), None
    except RuntimeError as e:
        if not _should_drop_pin(url, str(e)):
            raise
    client = _pinned_client(url)
    try:
        info = await _probe_via_exe(url, use_pin=False)
    except RuntimeError as e:
        raise RuntimeError(f"{e}\n\n{_both_failed_note(client)}") from e
    return info, (
        f"youtube_player_client \"{client}\" 已失效，这次改用 yt-dlp 默认客户端。"
        f"建议把 config.json 里的这一项清空。"
    )


def _both_failed_note(client: str) -> str:
    return (
        f"Tried youtube_player_client \"{client}\" and yt-dlp's default "
        f"client selection; both failed."
    )


async def _probe_via_pip(url: str) -> dict[str, Any]:
    """Last-resort fallback for environments without yt-dlp.exe on disk."""
    import yt_dlp  # noqa: PLC0415 — imported lazily; may not be installed
    opts: dict[str, Any] = {
        "quiet": True, "no_warnings": True, "noprogress": True, "skip_download": True,
    }
    ff = tools.resolve_ffmpeg()
    if ff:
        opts["ffmpeg_location"] = ff
    hdrs = normalize_headers(config.headers())
    if hdrs:
        opts["http_headers"] = hdrs

    def _run() -> dict[str, Any]:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)  # type: ignore[no-any-return]

    return await asyncio.to_thread(_run)


async def _run_ytdlp(
    args: list[str],
    on_progress: ProgressCallback,
    cancel_event: asyncio.Event,
) -> tuple[int, list[str], Optional[str]]:
    """Run one yt-dlp download, reporting progress as it goes. Returns the
    exit code, the last lines of output, and the output path if it named one."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **tools.SPAWN_KWARGS,  # no console window from the packaged GUI build
    )
    assert proc.stdout is not None

    async def cancel_watcher() -> None:
        await cancel_event.wait()
        if proc.returncode is None:
            proc.terminate()

    watcher_task = asyncio.create_task(cancel_watcher())

    log_tail: list[str] = []
    last_pct = 0.0
    output_file: Optional[str] = None

    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            raw = line.decode("utf-8", errors="replace").rstrip()
            if not raw:
                continue
            log_tail.append(raw)
            if len(log_tail) > 30:
                del log_tail[:-30]

            m = _PROGRESS_RE.search(raw)
            if m:
                pct = float(m.group("pct"))
                if pct >= last_pct or pct < 1.0:
                    last_pct = pct
                    await on_progress(
                        ProgressEvent(
                            percent=pct,
                            speed=m.group("speed").strip(),
                            eta=m.group("eta"),
                            status="running",
                        )
                    )
                continue

            dest = _DEST_RE.search(raw)
            if dest:
                output_file = dest.group("path").strip().strip('"')

            # Anything else: surface as log line
            await on_progress(ProgressEvent(percent=last_pct, status="running", message=raw[-160:]))

        rc = await proc.wait()
    finally:
        watcher_task.cancel()
    return rc, log_tail, output_file


@register
class YouTubeDownloader(BaseDownloader):
    name = "youtube"

    @classmethod
    def can_handle(cls, url: str, *, content_hint: Optional[str] = None) -> bool:
        return bool(_YT_HOST_RE.match(url))

    async def probe(self, url: str, *, referer: Optional[str] = None) -> InspectResult:
        # Prefer the exe. Only fall back to the pip package when the exe is
        # genuinely absent — never on YouTube errors, since the pip package
        # tends to be strictly less capable than the exe on those.
        notice: Optional[str] = None
        try:
            info, notice = await _probe_with_fallback(url)
        except FileNotFoundError:
            info = await _probe_via_pip(url)
        except Exception as e:  # noqa: BLE001
            # Append a "your yt-dlp is stale, hit Update in Settings" hint if
            # the exe is older than 30 days — most YouTube-side breakages are
            # fixed within days of yt-dlp release, so a stale exe is the #1
            # cause of these errors.
            info_v = await tools._ytdlp_info()
            hint = tools.stale_hint(info_v.get("age_days"))
            if hint:
                raise RuntimeError(f"{e}\n\n💡 {hint}")
            raise

        if info.get("_type") == "playlist" and info.get("entries"):
            entries = [e for e in info["entries"] if e]
            if entries:
                info = entries[0]

        raw_formats = info.get("formats") or []
        heights = sorted(
            {f["height"] for f in raw_formats if f.get("height") and f.get("vcodec") != "none"},
            reverse=True,
        )

        options: list[FormatOption] = [
            FormatOption(id="bv*+ba/b", label="Best (auto)", note="best video + best audio")
        ]
        for h in heights:
            options.append(
                FormatOption(
                    id=f"bv*[height<={h}]+ba/b[height<={h}]",
                    label=f"{h}p",
                    height=h,
                )
            )
        options.append(FormatOption(id="ba", label="Audio only (best)", note="m4a/opus"))

        return InspectResult(
            type="youtube",
            source_url=url,
            resolved_url=info.get("webpage_url") or url,
            title=info.get("title"),
            thumbnail=info.get("thumbnail"),
            duration=info.get("duration"),
            uploader=info.get("uploader") or info.get("channel"),
            formats=options,
            downloader=self.name,
            notice=notice,
            raw={"extractor": info.get("extractor"), "id": info.get("id")},
        )

    async def download(
        self,
        request: DownloadRequest,
        on_progress: ProgressCallback,
        cancel_event: asyncio.Event,
    ) -> str:
        save_dir = Path(request.save_dir or config.save_dir)
        save_dir.mkdir(parents=True, exist_ok=True)

        ytdlp = config.ytdlp_path
        # Same check as probe: shutil.which accepts bare PATH-resolved names,
        # which Path().exists() would falsely reject — with the default
        # config ("yt-dlp" on PATH) probe succeeded but download refused.
        if shutil.which(ytdlp) is None:
            raise FileNotFoundError(
                f"yt-dlp not found at {ytdlp}. Set 'ytdlp_path' in config.json."
            )

        # Explicit user-typed filename wins. Otherwise use yt-dlp's own template.
        custom = (request.filename_override or "").strip()
        if custom:
            safe = re.sub(r'[\\/:*?"<>|]', "_", custom)
            outtmpl = str(save_dir / f"{safe}.%(ext)s")
        else:
            outtmpl = str(save_dir / "%(title)s [%(id)s].%(ext)s")
        args = [
            ytdlp,
            request.url,
            "-f", request.format_id,
            "-o", outtmpl,
            "--merge-output-format", "mp4",
            "--no-playlist",
            "--newline",       # progress on its own line instead of \r updates
            "--no-color",
            "--concurrent-fragments", "4",
            "--retries", "10",
            # yt-dlp otherwise writes its output in the console code page
            # when piped; on Windows a Chinese title came out as "?" and the
            # "Destination:" path parsed below pointed at no file.
            "--encoding", "utf-8",
        ]
        args += _site_download_args(request.url)
        # --ffmpeg-location accepts either the binary or its directory. Resolve
        # via PATH — deriving .parent from a bare "ffmpeg" yields "." and
        # makes yt-dlp look for ffmpeg in the CWD only, breaking merges.
        ff = tools.resolve_ffmpeg()
        if ff:
            args += ["--ffmpeg-location", ff]

        # Configured headers (cookies, custom Referer, ...) first, then any
        # this request carries, which wins on conflict.
        # Normalised on both sides so a lower-cased request header replaces
        # the configured one instead of being sent alongside it.
        args += _header_args({
            **normalize_headers(config.headers()),
            **normalize_headers(request.headers),
        })

        # Same client/runtime the probe used — see _youtube_args.
        rc, log_tail, output_file = await _run_ytdlp(
            args + _youtube_args(request.url), on_progress, cancel_event,
        )
        client = _pinned_client(request.url)
        dropped_pin = False
        retries_403 = _MAX_403_RETRIES if _is_youtube(request.url) else 0
        while rc != 0 and not cancel_event.is_set():
            output = _fatal_lines(log_tail)
            if not dropped_pin and _should_drop_pin(request.url, output):
                dropped_pin = True
                # --no-continue: the default client may pick another format
                # that lands on the same filename, and resuming the pinned
                # attempt's .part would splice two different streams together.
                args.append("--no-continue")
                message = f'youtube_player_client "{client}" failed; retrying with yt-dlp\'s default'
            elif retries_403 and "HTTP Error 403" in output:
                retries_403 -= 1
                message = "HTTP 403; retrying with fresh media URLs"
            else:
                break
            await on_progress(ProgressEvent(status="running", message=message))
            rc, log_tail, output_file = await _run_ytdlp(
                args + _youtube_args(request.url, use_pin=not dropped_pin),
                on_progress, cancel_event,
            )

        if cancel_event.is_set():
            await on_progress(ProgressEvent(status="error", message="cancelled"))
            raise asyncio.CancelledError("cancelled")
        if rc != 0:
            tail = " | ".join(log_tail[-5:])
            if dropped_pin:
                tail += f"\n\n{_both_failed_note(client)}"
            # Stale yt-dlp is the most common root cause of download failures too.
            info_v = await tools._ytdlp_info()
            hint = tools.stale_hint(info_v.get("age_days"))
            # Bilibili answers 412 to every request from an address it has
            # rate-limited, cookies or not (seen 2026-12-01 after a day of
            # test downloads); it is not something an update fixes.
            if _is_bilibili(request.url) and "HTTP Error 412" in "\n".join(log_tail):
                hint = (
                    "Bilibili is temporarily refusing requests from this network "
                    "(HTTP 412, rate limiting). Wait a while and try again."
                )
            msg = f"exit {rc}: {tail}"
            if hint:
                msg += f"\n\n💡 {hint}"
            await on_progress(ProgressEvent(status="error", message=msg))
            raise RuntimeError(f"yt-dlp exited {rc}: {tail}" + (f"\n\n💡 {hint}" if hint else ""))

        # Best-effort: locate the produced file. The Merger line is most reliable.
        # Fall back to the most recently modified file in save_dir.
        if not output_file or not Path(output_file).exists():
            candidates = sorted(
                (p for p in save_dir.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                output_file = str(candidates[0])

        await on_progress(ProgressEvent(percent=100.0, status="done", output_file=output_file))
        return output_file or ""
