"""Timestamped transcripts for downloaded videos and audio.

1. YouTube: the video's own captions (manual, else auto-generated) via yt-dlp.
   Free, instant and exactly timed.
2. Everything else (Instagram, YouTube without captions): Gemini.

Gemini tends to stop early or summarize when given a long recording in one go,
because a reply has an output limit. So the audio is cut into CHUNK_SECONDS
pieces with ffmpeg (which records each piece's exact start time), every piece
is transcribed separately as structured JSON, and timestamps are shifted by the
piece's start. A piece whose reply still hits the output limit is split in half
and redone, so the whole recording is always covered.
"""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from . import captions, youtube
from .extractor import ExtractionError

ProgressFn = Callable[[float, str], None]

CHUNK_SECONDS = int(os.environ.get("TRANSCRIPT_CHUNK_SECONDS", "120"))
MIN_SPLIT_SECONDS = 20     # don't split pieces shorter than this any further
PARALLEL = int(os.environ.get("TRANSCRIPT_PARALLEL", "2"))  # Gemini's free tier has low per-minute limits
MAX_OUTPUT_TOKENS = 16384

TRANSCRIBE_PROMPT = """You are a professional transcriber. Transcribe this audio clip VERBATIM.

Rules:
- Transcribe EVERY spoken word from the very start to the very end of the clip. Never summarize, shorten, skip or paraphrase anything.
- Keep the original language(s) exactly as spoken. Do not translate.
- Song lyrics count as speech: transcribe them.
- Music or sounds without words: one short segment like "[music]" or "[laughs]".
- One segment per sentence or short phrase (at most about 15 seconds each).
- "start" is when the segment begins, measured from the start of THIS clip, as MM:SS.s (for example "01:07.5").
- If the clip has no speech, lyrics or notable sounds, return an empty list."""

TRANSLATE_RULE = '\n- Also give an English translation of each segment in "english" (copy the text if it is already English).'


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #

def parse_time(value) -> Optional[float]:
    """'01:07.5' / '1:02:03' / '67.5' / 67.5 -> seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    m = re.fullmatch(r"\s*(?:(\d+):)?(?:(\d+):)?(\d+(?:\.\d+)?)\s*", str(value or ""))
    if not m:
        return None
    a, b, c = m.groups()
    parts = [float(x) for x in (a, b) if x is not None] + [float(c)]
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds


def stamp(seconds: float, srt: bool = False) -> str:
    ms = int(round(max(seconds, 0) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    if srt:
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def to_txt(segments: list[dict], key: str = "text") -> str:
    return "\n".join(f"[{stamp(s['start'])}] {s.get(key) or s['text']}" for s in segments)


def to_srt(segments: list[dict], key: str = "text") -> str:
    blocks = []
    for i, s in enumerate(segments, 1):
        blocks.append(f"{i}\n{stamp(s['start'], True)} --> {stamp(s['end'], True)}\n{s.get(key) or s['text']}")
    return "\n\n".join(blocks) + "\n"


def finalize(segments: list[dict], total: Optional[float] = None) -> list[dict]:
    """Sort, drop empties/duplicates, and give every segment a sensible end time."""
    segs = sorted((s for s in segments if s.get("text", "").strip()), key=lambda s: s["start"])
    out: list[dict] = []
    for s in segs:
        if out and abs(out[-1]["start"] - s["start"]) < 0.05 and out[-1]["text"] == s["text"]:
            continue
        out.append({**s, "text": s["text"].strip()})
    for i, s in enumerate(out):
        nxt = out[i + 1]["start"] if i + 1 < len(out) else (total or s["start"] + 5)
        end = s.get("end")
        if end is None or end <= s["start"] or end > nxt:
            end = min(nxt, s["start"] + 15) if nxt > s["start"] else s["start"] + 2
        s["end"] = round(end, 3)
        s["start"] = round(s["start"], 3)
    return out


# --------------------------------------------------------------------------- #
# 1. YouTube captions
# --------------------------------------------------------------------------- #

def parse_json3(data: dict) -> list[dict]:
    segments = []
    for ev in data.get("events", []):
        text = "".join(seg.get("utf8", "") for seg in ev.get("segs") or []).replace("\n", " ").strip()
        if not text:
            continue
        start = ev.get("tStartMs", 0) / 1000
        dur = ev.get("dDurationMs")
        segments.append({"start": start, "end": start + dur / 1000 if dur else None, "text": re.sub(r"\s+", " ", text)})
    return segments


def _pick_track(info: dict, lang: Optional[str]) -> Optional[tuple[str, str, list]]:
    """Return (kind, language, formats). Manual subtitles beat auto-captions."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    video_lang = (info.get("language") or "").split("-")[0]
    if lang:
        if lang in manual:
            return "manual", lang, manual[lang]
        if lang in auto:
            return "auto", lang, auto[lang]
        return None
    for key in (video_lang, "en"):
        if key and key in manual:
            return "manual", key, manual[key]
    key = next((k for k in manual if k != "live_chat"), None)
    if key:
        return "manual", key, manual[key]
    # auto-captions are offered in every language (machine translated); "-orig" / the video's
    # own language is the real speech recognition track
    for key in (f"{video_lang}-orig", video_lang, *[k for k in auto if k.endswith("-orig")], "en"):
        if key and key in auto:
            return "auto", key, auto[key]
    return None


def youtube_captions(url: str, lang: Optional[str] = None) -> Optional[dict]:
    """Captions for a YouTube video, or None if it has none."""
    import yt_dlp

    with yt_dlp.YoutubeDL({**youtube._base_opts(), "skip_download": True}) as ydl:
        try:
            info = ydl.extract_info(url, download=False)
        except Exception as exc:
            raise ExtractionError(youtube._friendly(exc)) from exc
        manual_langs = sorted(k for k in (info.get("subtitles") or {}) if k != "live_chat")
        picked = _pick_track(info, lang)
        if not picked:
            return None
        kind, language, formats = picked
        fmt = next((f for f in formats if f.get("ext") == "json3"), None)
        if not fmt:
            return None
        data = json.loads(ydl.urlopen(fmt["url"]).read().decode("utf-8"))
    segments = finalize(parse_json3(data), info.get("duration"))
    if not segments:
        return None
    return {"segments": segments, "language": language.removesuffix("-orig"),
            "source": f"youtube-{kind}", "languages": manual_langs}


# --------------------------------------------------------------------------- #
# 2. Gemini, in chunks
# --------------------------------------------------------------------------- #

def split_audio(src: str, outdir: str, start: float = 0.0, duration: Optional[float] = None,
                chunk: int = CHUNK_SECONDS, prefix: str = "chunk") -> list[tuple[str, float, float]]:
    """Cut `src` into small mono MP3 pieces. Returns [(path, start, end)] in seconds
    relative to the whole recording (exact, from ffmpeg's segment list)."""
    os.makedirs(outdir, exist_ok=True)
    listfile = os.path.join(outdir, f"{prefix}.csv")
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", src]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
            "-f", "segment", "-segment_time", str(chunk), "-reset_timestamps", "1",
            "-segment_list", listfile, "-segment_list_type", "csv",
            os.path.join(outdir, f"{prefix}%03d.mp3")]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if proc.returncode != 0 or not os.path.exists(listfile):
        if "does not contain any stream" in proc.stderr or "matches no streams" in proc.stderr:
            raise ExtractionError("This file has no audio track to transcribe.")
        raise ExtractionError("Could not read the audio: " + (proc.stderr.strip().splitlines() or ["?"])[-1])
    with open(listfile, newline="") as f:
        rows = [(os.path.join(outdir, r[0]), start + float(r[1]), start + float(r[2])) for r in csv.reader(f) if r]
    return [r for r in rows if os.path.getsize(r[0]) > 0]


def _schema(translate: bool) -> dict:
    props = {"start": {"type": "string", "description": "MM:SS.s from the start of this clip"},
             "end": {"type": "string", "description": "MM:SS.s from the start of this clip"},
             "text": {"type": "string"}}
    required = ["start", "text"]
    if translate:
        props["english"] = {"type": "string"}
        required.append("english")
    return {"type": "array", "items": {"type": "object", "properties": props, "required": required}}


class _Truncated(Exception):
    """The reply hit the output limit, so the piece must be split."""


def _transcribe_piece(client, model: str, path: str, translate: bool) -> list[dict]:
    from google.genai import errors, types

    with open(path, "rb") as f:
        audio = types.Part.from_bytes(data=f.read(), mime_type="audio/mp3")
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=_schema(translate),
        max_output_tokens=MAX_OUTPUT_TOKENS,
    )
    prompt = TRANSCRIBE_PROMPT + (TRANSLATE_RULE if translate else "")
    for attempt in range(4):
        try:
            resp = client.models.generate_content(model=model, contents=[audio, prompt], config=config)
            break
        except errors.APIError as exc:
            if getattr(exc, "code", None) == 429 and attempt < 3:  # per-minute quota: wait and retry
                time.sleep(15 * (attempt + 1))
                continue
            raise
    cand = (resp.candidates or [None])[0]
    if cand is not None and cand.finish_reason == types.FinishReason.MAX_TOKENS:
        raise _Truncated()
    try:
        items = json.loads(resp.text or "[]")
    except json.JSONDecodeError as exc:
        raise _Truncated() from exc  # cut-off JSON: treat like truncation
    out = []
    for it in items if isinstance(items, list) else []:
        start = parse_time(it.get("start"))
        if start is None or not str(it.get("text", "")).strip():
            continue
        seg = {"start": start, "end": parse_time(it.get("end")), "text": str(it["text"])}
        if translate and it.get("english"):
            seg["english"] = str(it["english"]).strip()
        out.append(seg)
    return out


def _transcribe_range(client, model, src, workdir, path, start, end, translate, depth=0) -> list[dict]:
    """Transcribe one piece; on truncation split it in half and recurse."""
    try:
        segs = _transcribe_piece(client, model, path, translate)
    except _Truncated:
        length = end - start
        if length < MIN_SPLIT_SECONDS or depth > 4:
            raise ExtractionError("Gemini kept cutting this part short. Try another model.")
        half = length / 2
        pieces = split_audio(src, os.path.join(workdir, f"split{depth}_{int(start * 1000)}"),
                             start=start, duration=length, chunk=int(half + 1), prefix="p")
        out = []
        for p_path, p_start, p_end in pieces:
            out += _transcribe_range(client, model, src, workdir, p_path, p_start, p_end, translate, depth + 1)
        return out
    length = end - start
    shifted = []
    for s in segs:
        if s["start"] > length + 2:  # model returned an absolute time or nonsense; clamp into the piece
            s["start"] = min(s["start"], length)
        shifted.append({**s, "start": start + s["start"],
                        "end": (start + s["end"]) if s.get("end") is not None else None})
    return shifted


def gemini_transcript(media: str, workdir: str, translate: bool = False, model: Optional[str] = None,
                      progress: Optional[ProgressFn] = None) -> dict:
    progress = progress or (lambda f, s: None)
    if not captions.configured():
        raise ExtractionError("Add your Gemini API key (GEMINI_API_KEY in .env) to transcribe videos without captions.")
    from google.genai import errors

    progress(0.3, "Preparing the audio")
    pieces = split_audio(media, os.path.join(workdir, "chunks"))
    if not pieces:
        raise ExtractionError("This file has no audio to transcribe.")
    total = pieces[-1][2]
    client = captions._client()

    # find a working model on the first piece, then use it for the rest
    models = [model] if model else [m for m in captions.candidates() if m not in captions._unavailable]
    first_path, first_start, first_end = pieces[0]
    results: dict[int, list[dict]] = {}
    chosen = None
    for i, name in enumerate(models):
        try:
            progress(0.35, f"Transcribing 1/{len(pieces)} ({name})")
            results[0] = _transcribe_range(client, name, media, workdir, first_path, first_start, first_end, translate)
            chosen = name
            break
        except errors.APIError as exc:
            if getattr(exc, "code", None) == 404 or "not found" in str(exc).lower():
                captions._unavailable.add(name)
            if model or not captions._skippable(exc) or i == len(models) - 1:
                raise ExtractionError(captions._friendly(exc)) from exc

    done = 1

    def work(idx):
        path, start, end = pieces[idx]
        return idx, _transcribe_range(client, chosen, media, workdir, path, start, end, translate)

    try:
        with ThreadPoolExecutor(max_workers=max(1, PARALLEL)) as pool:
            for idx, segs in pool.map(work, range(1, len(pieces))):
                results[idx] = segs
                done += 1
                progress(0.35 + 0.6 * done / len(pieces), f"Transcribing {done}/{len(pieces)}")
    except errors.APIError as exc:
        raise ExtractionError(captions._friendly(exc)) from exc

    segments = finalize([s for i in sorted(results) for s in results[i]], total)
    return {"segments": segments, "language": None, "source": f"gemini:{chosen}", "languages": [],
            "translated": translate}
