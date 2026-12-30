"""Social Video Saver — web downloader backend.

FastAPI + yt-dlp. Paste a public link -> list formats -> download the file.
Designed for a free Render web service (Docker, so ffmpeg is available for
merging video+audio and for MP3 extraction).

Endpoints
    GET  /              service info
    GET  /api/health    health check (use as Render healthCheckPath)
    POST /api/info      {"url": "..."} -> title/thumbnail/formats
    GET  /api/download?url=...&quality=720|1080|2160|best|mp3|m4a -> file

Only download content you own or have the right to download.
"""
from __future__ import annotations

import ipaddress
import os
import re
import shutil
import socket
import tempfile
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

import yt_dlp

MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "300"))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]

app = FastAPI(title="Social Video Saver API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# Free tier is tiny: cap parallel downloads, rate-limit per IP (in-memory).
_download_slots = threading.BoundedSemaphore(int(os.getenv("MAX_PARALLEL_DOWNLOADS", "2")))
_hits: dict[str, deque] = defaultdict(deque)
_hits_lock = threading.Lock()


def _rate_limit(request: Request, bucket: str, limit: int, window: int) -> None:
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() \
        or (request.client.host if request.client else "unknown")
    key = f"{bucket}:{ip}"
    now = time.time()
    with _hits_lock:
        q = _hits[key]
        while q and q[0] < now - window:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(429, "Too many requests. Wait a bit and try again.")
        q.append(now)


def validate_url(url: str) -> str:
    url = (url or "").strip()
    if len(url) > 2048:
        raise HTTPException(400, "Link is too long.")
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise HTTPException(400, "Paste a valid http(s) video link.")
    if p.username or p.password:
        raise HTTPException(400, "Links with embedded credentials are not allowed.")
    host = p.hostname.lower()
    if host in ("localhost",) or host.endswith((".local", ".internal", ".lan")):
        raise HTTPException(400, "That host is not allowed.")
    # SSRF guard: block private/loopback/link-local/reserved destinations.
    # (Explicit networks, not ip.is_global: some DNS setups hand out
    # 198.18.0.0/15 "fake-IP" answers for public names — set
    # ALLOW_FAKE_IP_DNS=1 only in such an environment, never on Render.)
    blocked = [ipaddress.ip_network(n) for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
        "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16",
        "::1/128", "fc00::/7", "fe80::/10",
    )]
    fake_ip = ipaddress.ip_network("198.18.0.0/15")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise HTTPException(400, "Could not resolve that link's host.")
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip in fake_ip and os.getenv("ALLOW_FAKE_IP_DNS") == "1":
            continue
        if any(ip.version == net.version and ip in net for net in blocked) \
                or ip.is_multicast or ip.is_unspecified or ip in fake_ip:
            raise HTTPException(400, "That host is not allowed.")
    return url


def _base_opts() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "restrictfilenames": True,
        "windowsfilenames": True,
    }


def _clean_error(exc: Exception) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()
    msg = re.sub(r"^ERROR:\s*", "", msg)
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return ("This site is blocking the server with a bot check right now. "
                "Try another link, or use the Android app for this one.")
    if "private" in low or "login" in low or "log in" in low:
        return "This video is private or needs a login, so the website can't fetch it."
    if "unsupported url" in low:
        return "This link is not supported yet."
    if "max-filesize" in low or "larger than max" in low:
        return f"This file is larger than the {MAX_FILE_MB} MB web limit. Pick a lower quality."
    return (msg[:300] or "Could not fetch that link.")


def _fmt_size(n) -> str | None:
    if not n:
        return None
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


class InfoRequest(BaseModel):
    url: str = Field(min_length=4, max_length=2048)


@app.get("/")
def root():
    return {"service": "Social Video Saver API", "status": "ok",
            "endpoints": ["/api/health", "/api/info", "/api/download"]}


@app.get("/api/health")
def health():
    return {"status": "ok", "yt_dlp": yt_dlp.version.__version__,
            "ffmpeg": bool(shutil.which("ffmpeg")), "max_file_mb": MAX_FILE_MB}


@app.post("/api/info")
def info(body: InfoRequest, request: Request):
    _rate_limit(request, "info", limit=30, window=60)
    url = validate_url(body.url)
    opts = {**_base_opts(), "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except Exception as exc:  # yt-dlp raises many types
        raise HTTPException(422, _clean_error(exc))
    if data.get("entries"):
        entries = [e for e in data["entries"] if e]
        if not entries:
            raise HTTPException(422, "No video found at that link.")
        data = entries[0]

    formats = data.get("formats") or []
    best_audio_size = max(
        ((f.get("filesize") or f.get("filesize_approx") or 0)
         for f in formats if f.get("acodec") not in (None, "none")
         and f.get("vcodec") in (None, "none")),
        default=0,
    )

    # One option per height: best bitrate, prefer mp4 for compatibility.
    by_height: dict[int, dict] = {}
    for f in formats:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none"):
            continue
        score = (f.get("tbr") or 0) + (50 if f.get("ext") == "mp4" else 0)
        if h not in by_height or score > by_height[h]["_score"]:
            size = f.get("filesize") or f.get("filesize_approx")
            if not size and f.get("tbr") and data.get("duration"):
                size = int(f["tbr"] * 1000 / 8 * data["duration"])  # estimate
            if size and f.get("acodec") in (None, "none"):
                size += best_audio_size
            by_height[h] = {"_score": score, "size": size, "ext": f.get("ext")}

    options = []
    for h in sorted(by_height, reverse=True):
        label = f"{h}p" + (" (4K)" if h >= 2160 else " (2K)" if h >= 1440 else "")
        options.append({
            "quality": str(h), "label": label, "height": h,
            "ext": "mp4", "size": _fmt_size(by_height[h]["size"]),
            "type": "video",
        })
    if not options:
        options.append({"quality": "best", "label": "Best quality", "height": None,
                        "ext": data.get("ext") or "mp4",
                        "size": _fmt_size(data.get("filesize") or data.get("filesize_approx")),
                        "type": "video"})
    options.append({"quality": "mp3", "label": "MP3 audio", "height": None,
                    "ext": "mp3", "size": None, "type": "audio"})
    options.append({"quality": "m4a", "label": "M4A audio", "height": None,
                    "ext": "m4a", "size": _fmt_size(best_audio_size), "type": "audio"})

    return {
        "title": data.get("title") or "Untitled",
        "thumbnail": data.get("thumbnail"),
        "duration": data.get("duration"),
        "uploader": data.get("uploader") or data.get("channel"),
        "extractor": data.get("extractor_key") or data.get("extractor"),
        "webpage_url": data.get("webpage_url") or url,
        "formats": options,
    }


def _selector(quality: str) -> tuple[str, list[dict]]:
    if quality == "mp3":
        return "bestaudio/best", [{
            "key": "FFmpegExtractAudio", "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    if quality == "m4a":
        return "bestaudio[ext=m4a]/bestaudio/best", [{
            "key": "FFmpegExtractAudio", "preferredcodec": "m4a",
        }]
    if quality == "best":
        return "bestvideo+bestaudio/best", []
    h = int(quality)
    return (f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best", [])


@app.get("/api/download")
def download(request: Request,
             url: str = Query(min_length=4, max_length=2048),
             quality: str = Query(default="best", pattern=r"^(best|mp3|m4a|\d{3,4})$")):
    _rate_limit(request, "download", limit=15, window=600)
    url = validate_url(url)
    if not _download_slots.acquire(blocking=False):
        raise HTTPException(429, "Server is busy with other downloads. Try again in a moment.")

    tmp = Path(tempfile.mkdtemp(prefix="svs-"))

    def cleanup():
        shutil.rmtree(tmp, ignore_errors=True)
        _download_slots.release()

    try:
        fmt, postprocessors = _selector(quality)
        opts = {
            **_base_opts(),
            "format": fmt,
            "outtmpl": str(tmp / "%(title).80s [%(id)s].%(ext)s"),
            "max_filesize": MAX_FILE_BYTES,
            "merge_output_format": "mp4",
            "postprocessors": postprocessors,
            "concurrent_fragment_downloads": 4,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
        files = [p for p in tmp.iterdir()
                 if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
        if not files:
            raise HTTPException(422, "Download produced no file. Try another quality.")
        path = max(files, key=lambda p: p.stat().st_size)
        if path.stat().st_size > MAX_FILE_BYTES:
            raise HTTPException(
                413, f"This file is larger than the {MAX_FILE_MB} MB web limit. "
                     "Pick a lower quality.")
        return FileResponse(
            path, filename=path.name, media_type="application/octet-stream",
            background=BackgroundTask(cleanup),
        )
    except HTTPException:
        cleanup()
        raise
    except Exception as exc:
        cleanup()
        raise HTTPException(422, _clean_error(exc))


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})
