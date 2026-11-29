"""FastAPI web app: paste an Instagram link, download its video, image or audio."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

from . import captions, extractor, jobs, keepalive, potserver, transcripts, tunnel, updater, youtube
from .extractor import ExtractionError, MediaItem, MediaResult
from .ffmpeg_setup import ensure_ffmpeg

ensure_ffmpeg()  # use the pip-bundled ffmpeg if the system has none

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
CACHE_TTL = 30 * 60  # resolved CDN links expire, keep them for 30 minutes
CDN_SUFFIXES = (".cdninstagram.com", ".fbcdn.net")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)



@asynccontextmanager
async def lifespan(_app):
    updater.register_busy(jobs.running_count)  # don't restart mid-download
    updater.start()
    tunnel.start()
    potserver.start()
    keepalive.start()
    yield


app = FastAPI(title="Instagram Downloader", lifespan=lifespan)


@app.middleware("http")
async def track_requests(request, call_next):
    if not request.url.path.startswith("/api/"):
        return await call_next(request)
    updater.request_started()
    try:
        response = await call_next(request)
    except BaseException:
        updater.request_finished()
        raise
    # streamed bodies are still being sent after call_next returns; finish when they're done
    inner = response.background

    async def done():
        try:
            if inner:
                await inner()
        finally:
            updater.request_finished()

    response.background = BackgroundTask(done)
    return response
_cache: dict[str, tuple[float, MediaResult]] = {}


class ResolveRequest(BaseModel):
    url: str


class TranscriptRequest(BaseModel):
    token: str
    index: int = 0
    source: str = "auto"        # "auto": YouTube captions when available, else Gemini; "gemini": always Gemini
    lang: Optional[str] = None  # YouTube caption language
    translate: bool = False     # Gemini: add an English translation


class JobRequest(BaseModel):
    token: str
    index: int = 0
    mode: str = "video"  # "video" | "audio"
    quality: Optional[int] = None  # video height, e.g. 720; None = best


def _put(result: MediaResult) -> str:
    now = time.time()
    for key in [k for k, (ts, _) in _cache.items() if now - ts > CACHE_TTL]:
        _cache.pop(key, None)
    token = secrets.token_urlsafe(12)
    _cache[token] = (now, result)
    return token


def _get(token: str, index: int) -> tuple[MediaResult, MediaItem]:
    entry = _cache.get(token)
    if not entry or time.time() - entry[0] > CACHE_TTL:
        raise HTTPException(410, "This link has expired. Please fetch it again.")
    result = entry[1]
    if not 0 <= index < len(result.items):
        raise HTTPException(404, "Media item not found.")
    return result, result.items[index]


def _check_cdn(url: str) -> None:
    host = (urlparse(url).hostname or "").lower()
    if urlparse(url).scheme != "https" or not host.endswith(CDN_SUFFIXES):
        raise HTTPException(400, "Refusing to fetch media from an unexpected host.")


def _filename(result: MediaResult, item: MediaItem, ext: str) -> str:
    if result.platform == "youtube" and result.title:
        base = re.sub(r"[^\w .()&,'-]+", "", result.title).strip()[:100] or result.shortcode
    else:
        base = "_".join(p for p in (result.owner, result.shortcode or result.kind) if p) or "instagram"
        base = re.sub(r"[^\w.-]+", "_", base)[:80]
    suffix = f"_{item.index + 1}" if len(result.items) > 1 else ""
    return f"{base}{suffix}.{ext}"


@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    """Cheap liveness check, used by the host and by keep-alive pings."""
    return {"ok": True}


@app.get("/api/status")
def status():
    return {
        "public_url": tunnel.state["public_url"],
        "gemini": captions.configured(),
        "logged_in": extractor.has_session(),
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "js_runtime": any(shutil.which(x) for x in ("deno", "node", "bun", "qjs")),  # yt-dlp needs one for YouTube
        "youtube": {**youtube.bot_protection_status(), "pot_server_setup": potserver.state},
        "updater": updater.status(),
        "keep_alive": keepalive.state,
    }


def _is_supported(url: str) -> bool:
    try:
        youtube.video_id(url) if youtube.is_youtube(url) else extractor.parse_link(url)
        return True
    except ExtractionError:
        return False


@app.post("/api/resolve")
async def resolve(req: ResolveRequest):
    try:
        result = await run_in_threadpool(extractor.resolve, req.url)
    except ExtractionError as exc:
        if _is_supported(req.url):
            updater.notify_failure()  # valid link but failed: maybe the extractor is outdated
        raise HTTPException(422, str(exc)) from exc
    token = _put(result)
    data = result.to_dict()
    data["token"] = token
    for item in data["items"]:
        i = item["index"]
        item.pop("url", None)
        if result.platform == "youtube":
            # YouTube files are built server-side by a background job (POST /api/jobs)
            item.update(download_url=None, preview_url=item["thumbnail"], audio_url=None)
            continue
        item["download_url"] = f"/api/download/{token}/{i}"
        item["preview_url"] = f"/api/download/{token}/{i}?inline=1"
        item["audio_url"] = f"/api/audio/{token}/{i}" if item["type"] == "video" else None
    return data


@app.get("/api/download/{token}/{index}")
async def download(token: str, index: int, request: Request, inline: bool = Query(False)):
    result, item = _get(token, index)
    if result.platform != "instagram":
        raise HTTPException(400, "Use /api/jobs to download from this platform.")
    _check_cdn(item.url)

    client = httpx.AsyncClient(follow_redirects=True, timeout=60, headers={"User-Agent": USER_AGENT})
    # pass byte-range requests through, so the video preview can seek (and resume)
    range_header = request.headers.get("range")
    req = client.build_request("GET", item.url, headers={"Range": range_header} if range_header else None)
    upstream = await client.send(req, stream=True)
    if upstream.status_code not in (200, 206):
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(502, f"Instagram CDN returned {upstream.status_code}. Try fetching again.")

    async def close():
        await upstream.aclose()
        await client.aclose()

    ctype = upstream.headers.get("content-type", "video/mp4" if item.type == "video" else "image/jpeg")
    ext = "mp4" if "video" in ctype else ("webp" if "webp" in ctype else ("png" if "png" in ctype else "jpg"))
    headers = {}
    if not inline:
        headers["Content-Disposition"] = f'attachment; filename="{_filename(result, item, ext)}"'
    for name in ("content-length", "content-range", "accept-ranges"):
        if value := upstream.headers.get(name):
            headers[name.title()] = value
    return StreamingResponse(upstream.aiter_bytes(), status_code=upstream.status_code, media_type=ctype,
                             headers=headers, background=BackgroundTask(close))


@app.get("/api/audio/{token}/{index}")
async def audio(token: str, index: int):
    result, item = _get(token, index)
    if result.platform != "instagram":
        raise HTTPException(400, "Use /api/jobs to download from this platform.")
    if item.type != "video":
        raise HTTPException(400, "Audio can only be extracted from videos.")
    if not shutil.which("ffmpeg"):
        raise HTTPException(500, "ffmpeg is not installed on the server.")
    _check_cdn(item.url)

    tmp = tempfile.mkdtemp(prefix="igdl_")
    out = os.path.join(tmp, "audio.mp3")
    ua = ["-user_agent", USER_AGENT] if item.url.startswith("http") else []
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-loglevel", "error", "-y", *ua, "-i", item.url,
        "-vn", "-acodec", "libmp3lame", "-q:a", "2", out,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=180)
    except asyncio.TimeoutError:
        proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(504, "Audio extraction timed out.")
    ok = proc.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0
    if not ok:
        shutil.rmtree(tmp, ignore_errors=True)
        msg = (err or b"").decode(errors="ignore").lower()
        if "does not contain any stream" in msg or "output file is empty" in msg or "matches no streams" in msg:
            raise HTTPException(422, "This video has no audio track.")
        raise HTTPException(502, "Could not extract audio from this video.")
    return FileResponse(out, media_type="audio/mpeg", filename=_filename(result, item, "mp3"),
                        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))


@app.post("/api/jobs")
def create_job(req: JobRequest):
    result, item = _get(req.token, req.index)
    if result.platform != "youtube":
        raise HTTPException(400, "Background jobs are only used for YouTube.")
    if req.mode not in ("video", "audio"):
        raise HTTPException(400, "mode must be 'video' or 'audio'.")
    if not shutil.which("ffmpeg"):
        raise HTTPException(500, "ffmpeg is not installed on the server.")
    quality = req.quality if req.mode == "video" else None
    if quality is not None and quality not in result.qualities:
        raise HTTPException(400, f"Quality must be one of {result.qualities}.")
    ext = "mp3" if req.mode == "audio" else "mp4"
    name = _filename(result, item, ext)
    if quality:
        name = name[: -len(ext) - 1] + f" ({quality}p).{ext}"
    job = jobs.submit(
        lambda workdir, progress: youtube.download(item.url, req.mode, workdir, quality, progress),
        filename=name,
    )
    return job.public()


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found or expired.")
    return job.public()


@app.get("/api/jobs/{job_id}/file")
def job_file(job_id: str):
    job = jobs.get(job_id)
    if not job or job.status != "done" or not job.path or not os.path.exists(job.path):
        raise HTTPException(404, "File not ready or expired.")
    media = "audio/mpeg" if job.path.endswith(".mp3") else "video/mp4"
    return FileResponse(job.path, media_type=media, filename=job.filename)


@app.post("/api/transcript")
def create_transcript(req: TranscriptRequest):
    result, item = _get(req.token, req.index)
    if item.type != "video":
        raise HTTPException(400, "Only videos and audio have a transcript.")
    if req.source not in ("auto", "gemini"):
        raise HTTPException(400, "source must be 'auto' or 'gemini'.")
    is_yt = result.platform == "youtube"
    if not is_yt or req.source == "gemini":
        if not captions.configured():
            raise HTTPException(400, "Add your Gemini API key (GEMINI_API_KEY in .env) to transcribe this video.")
        if not shutil.which("ffmpeg"):
            raise HTTPException(500, "ffmpeg is not installed on the server.")

    def work(workdir: str, progress) -> dict:
        out = None
        if is_yt and req.source == "auto":
            progress(0.1, "Looking for YouTube captions")
            out = transcripts.youtube_captions(item.url, req.lang)
            if out is None and req.lang:
                raise ExtractionError(f"No captions in '{req.lang}' for this video.")
            if out is None and not captions.configured():
                raise ExtractionError("This video has no captions. Add a Gemini API key (GEMINI_API_KEY in .env) "
                                      "to transcribe it with AI.")
        if out is None:
            if is_yt:
                progress(0.15, "Downloading the audio")
                media = youtube.download(item.url, "audio", workdir, None, lambda f, s: progress(0.15 + 0.1 * f, s))
            else:
                _check_cdn(item.url)
                progress(0.15, "Downloading the video")
                media = os.path.join(workdir, "media.mp4")
                with httpx.stream("GET", item.url, headers={"User-Agent": USER_AGENT},
                                  follow_redirects=True, timeout=120) as r:
                    if r.status_code != 200:
                        raise ExtractionError(f"Instagram returned {r.status_code}. Fetch the link again.")
                    with open(media, "wb") as f:
                        for chunk in r.iter_bytes():
                            f.write(chunk)
            out = transcripts.gemini_transcript(media, workdir, translate=req.translate, progress=progress)
        segs = out["segments"]
        out["txt"], out["srt"] = transcripts.to_txt(segs), transcripts.to_srt(segs)
        if any("english" in s for s in segs):
            out["txt_en"], out["srt_en"] = transcripts.to_txt(segs, "english"), transcripts.to_srt(segs, "english")
        out["filename"] = _filename(result, item, "txt")[:-4]
        return out

    return jobs.submit(work).public()


# --------------------------------------------------------------------------- #
# Caption generator (Gemini)
# --------------------------------------------------------------------------- #

MAX_CAPTION_UPLOAD = int(os.environ.get("MAX_CAPTION_UPLOAD_MB", "1024")) * 1024 * 1024
MEDIA_TYPES = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm", ".mkv": "video/x-matroska",
               ".3gp": "video/3gpp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".webp": "image/webp", ".heic": "image/heic"}


@app.get("/api/caption/models")
def caption_models():
    return {"configured": captions.configured(), "models": captions.candidates()}


def _media_from_link(url: str, index: int, workdir: str, progress) -> tuple[str, str]:
    """Download the media behind an Instagram / YouTube link for Gemini to watch."""
    progress(0.05, "Fetching the link")
    result = extractor.resolve(url)
    if result.platform == "youtube":
        progress(0.1, "Downloading the video")
        # Gemini watches about 1 frame per second, so a small file is plenty and uploads faster
        path = youtube.download(result.source_url, "video", workdir, 480,
                                lambda f, s: progress(0.1 + 0.25 * f, s))
        return path, "video/mp4"
    if not 0 <= index < len(result.items):
        raise ExtractionError("That item number doesn't exist in this post.")
    item = result.items[index]
    _check_cdn(item.url)
    progress(0.1, "Downloading the " + item.type)
    path = os.path.join(workdir, "media." + item.ext)
    with httpx.stream("GET", item.url, headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=120) as r:
        if r.status_code != 200:
            raise ExtractionError(f"Instagram returned {r.status_code}. Try again.")
        with open(path, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    return path, "video/mp4" if item.type == "video" else "image/jpeg"


@app.post("/api/caption")
async def create_caption(
    url: str = Form(""),
    index: int = Form(0),
    hint: str = Form(""),
    model: str = Form(""),
    file: Optional[UploadFile] = File(None),
):
    if not captions.configured():
        raise HTTPException(400, "Add your Gemini API key: put GEMINI_API_KEY=... in the .env file and restart.")
    if model and model not in captions.candidates():
        raise HTTPException(400, "Unknown model.")
    has_file = file is not None and bool(file.filename)
    if has_file == bool(url.strip()):
        raise HTTPException(400, "Paste a link or choose a video/photo (one of the two).")

    upload_path = mime = None
    if has_file:
        ext = os.path.splitext(file.filename)[1].lower()
        mime = file.content_type if (file.content_type or "").startswith(("video/", "image/")) else MEDIA_TYPES.get(ext)
        if not mime:
            raise HTTPException(400, "Please choose a video or photo file.")
        tmpdir = tempfile.mkdtemp(prefix="igdl_upload_")
        upload_path = os.path.join(tmpdir, "upload" + (ext if ext in MEDIA_TYPES else ""))
        size = 0
        with open(upload_path, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_CAPTION_UPLOAD:
                    out.close()
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    raise HTTPException(413, f"File is too large (limit {MAX_CAPTION_UPLOAD // 1024 // 1024} MB).")
                out.write(chunk)

    def work(workdir: str, progress) -> dict:
        try:
            if upload_path:
                path, kind = upload_path, mime
            else:
                path, kind = _media_from_link(url.strip(), index, workdir, progress)
            return captions.generate(path, kind, hint=hint, model=model or None, progress=progress)
        finally:
            if upload_path:
                shutil.rmtree(os.path.dirname(upload_path), ignore_errors=True)

    return jobs.submit(work).public()


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
