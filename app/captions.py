"""Instagram caption generator powered by Google Gemini.

Gemini watches the whole video, including the audio track (music, lyrics and
dialogue), and writes one copy-paste-ready caption using MASTER_PROMPT.

Settings (environment variables or the .env file):
  GEMINI_API_KEY   your key from https://aistudio.google.com/apikey  (GOOGLE_API_KEY also works)
  GEMINI_MODELS    optional comma-separated model list, replacing DEFAULT_CANDIDATES
"""

from __future__ import annotations

import os
import re
import time
from typing import Callable, Optional

from .extractor import ExtractionError

ProgressFn = Callable[[float, str], None]

MASTER_PROMPT = """Act as an expert Instagram content strategist, viral caption writer, and SEO specialist.

Analyze the complete uploaded video, including visuals, characters, expressions, actions, background music, song lyrics, dialogue, emotions, and overall story.

Generate ONE engaging, natural, Instagram-optimized caption based on the actual video.

Caption requirements:

1. Start with a powerful, relatable, emotional, or curiosity-driven hook.
2. Match the actual mood, story, and message of the video.
3. Write naturally, creatively, and humanly. Avoid robotic or generic AI phrases.
4. Include relevant searchable SEO keywords naturally within the caption, without making a separate keyword list.
5. Use suitable emojis naturally.
6. Keep the caption concise, engaging, and easy to read.
7. Include a music credit only when the song and artist are reliably identified.

Hashtag rules:

Include EXACTLY 5 hashtags at the very end of the caption.

The first three must ALWAYS be:
#trending #viral #instagram

Choose the remaining two hashtags based on the actual video content, category, niche, and audience.

STRICT OUTPUT RULES:

- Return only the final Instagram caption.
- Do not write headings such as CAPTION, SEO KEYWORDS, or HASHTAGS.
- Do not provide a separate keyword list.
- Do not explain your analysis.
- Do not provide multiple caption options.
- Do not add unnecessary commentary.
- Keep all five hashtags at the bottom.
- Never generate more or fewer than five hashtags.

The final response must be directly copy-paste ready for an Instagram Reel."""

# Tried in order until one works ("Auto"). gemini-3.6-flash is Google's current
# stable Flash model; the older names are kept as requested, but Google has shut
# several of them down, so they're skipped automatically when the API says
# "not found".
DEFAULT_CANDIDATES = [
    "gemini-3.6-flash",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-1.5-flash",
    "gemini-1.5-flash-8b",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash-lite",
    "gemini-pro",
]

FIXED_TAGS = ["#trending", "#viral", "#instagram"]
HASHTAG = re.compile(r"#[^\s#.,!?;:()\[\]{}\"']+", re.UNICODE)
PROCESSING_TIMEOUT = 600  # seconds Gemini may take to process an uploaded video

_unavailable: set[str] = set()  # models the API reported as missing; skipped from then on


def candidates() -> list[str]:
    env = [m.strip() for m in os.environ.get("GEMINI_MODELS", "").split(",") if m.strip()]
    return env or list(DEFAULT_CANDIDATES)


def api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def configured() -> bool:
    return bool(api_key())


def _client():
    from google import genai

    return genai.Client(api_key=api_key())


# --------------------------------------------------------------------------- #
# hashtag rule enforcement
# --------------------------------------------------------------------------- #

def _clean(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```[a-z]*\n?|\n?```$", "", text).strip()  # stray code fences
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def enforce_hashtags(text: str) -> tuple[str, bool]:
    """Make the caption end with exactly 5 hashtags: the 3 fixed ones + 2 chosen
    by the model. Returns (caption, ok); ok is False when the model gave fewer
    than 2 of its own hashtags, so the caller can ask again."""
    text = _clean(text)
    lines = text.splitlines()
    # trailing lines made up only of hashtags form the hashtag block
    tail: list[str] = []
    while lines and lines[-1].strip() and not HASHTAG.sub("", lines[-1]).strip():
        tail.insert(0, lines.pop())
    while lines and not lines[-1].strip():
        lines.pop()
    body = "\n".join(lines).rstrip()

    tags = HASHTAG.findall(" ".join(tail))
    if not tags:  # hashtags at the end of the last sentence instead of their own line
        m = re.search(r"((?:\s*#[^\s#]+)+)\s*$", body)
        if m:
            tags = HASHTAG.findall(m.group(1))
            body = body[: m.start()].rstrip()

    fixed = {t.lower() for t in FIXED_TAGS}
    own: list[str] = []
    for t in tags:
        if t.lower() not in fixed and t.lower() not in {o.lower() for o in own}:
            own.append(t)
    caption = f"{body}\n\n{' '.join(FIXED_TAGS + own[:2])}".strip()
    return caption, len(own) >= 2


# --------------------------------------------------------------------------- #
# Gemini calls
# --------------------------------------------------------------------------- #

def _upload(client, path: str, mime: str, progress: ProgressFn):
    from google.genai import types

    progress(0.4, "Uploading to Gemini")
    f = client.files.upload(file=path, config={"mime_type": mime})
    deadline = time.time() + PROCESSING_TIMEOUT
    while f.state == types.FileState.PROCESSING:
        if time.time() > deadline:
            raise ExtractionError("Gemini took too long to process the video. Try a shorter clip.")
        progress(0.55, "Gemini is watching the video")
        time.sleep(3)
        f = client.files.get(name=f.name)
    if f.state == types.FileState.FAILED:
        raise ExtractionError("Gemini couldn't process this file. Try another video.")
    return f


def _skippable(exc) -> bool:
    """Errors where trying the next model makes sense."""
    code = getattr(exc, "code", None)
    msg = str(exc).lower()
    if code in (401, 403) or "api key" in msg or "api_key" in msg:
        return False  # bad key: every model would fail the same way
    return code in (404, 429, 500, 502, 503, 504) or "not found" in msg or "not supported" in msg


def _friendly(exc) -> str:
    code = getattr(exc, "code", None)
    msg = str(exc)
    if code in (401, 403) or "api key" in msg.lower():
        return "Gemini rejected the API key. Check GEMINI_API_KEY in your .env file."
    if code == 429:
        return "Gemini's free quota is used up for now. Wait a minute (or a day for daily limits) and try again."
    return f"Gemini error: {msg.splitlines()[0][:300]}"


def generate(path: str, mime: str, hint: str = "", model: Optional[str] = None,
             progress: Optional[ProgressFn] = None) -> dict:
    """Upload `path` (video or image) and return {"caption", "model"}."""
    progress = progress or (lambda f, s: None)
    if not configured():
        raise ExtractionError("Add your Gemini API key: put GEMINI_API_KEY=... in the .env file and restart.")
    from google.genai import errors

    client = _client()
    try:
        uploaded = _upload(client, path, mime, progress)
    except errors.APIError as exc:
        raise ExtractionError(_friendly(exc)) from exc

    prompt = MASTER_PROMPT
    if hint.strip():
        prompt += f"\n\nExtra context from the creator (use it if it fits the video): {hint.strip()[:500]}"

    models = [model] if model else [m for m in candidates() if m not in _unavailable]
    last_error: Optional[Exception] = None
    try:
        for i, name in enumerate(models):
            progress(0.75, f"Writing caption ({name})")
            try:
                resp = client.models.generate_content(model=name, contents=[uploaded, prompt])
                caption, ok = enforce_hashtags(resp.text or "")
                if not ok:  # model ignored the hashtag rule: ask once more
                    resp = client.models.generate_content(model=name, contents=[
                        uploaded, prompt + "\n\nRemember: end with EXACTLY 5 hashtags: "
                        "#trending #viral #instagram plus 2 that fit this video."])
                    caption, _ = enforce_hashtags(resp.text or "")
                if not caption.split("#trending")[0].strip():
                    raise ExtractionError("Gemini returned an empty caption.")
                return {"caption": caption, "model": name}
            except errors.APIError as exc:
                last_error = exc
                if getattr(exc, "code", None) == 404 or "not found" in str(exc).lower():
                    _unavailable.add(name)
                if model or not _skippable(exc) or i == len(models) - 1:
                    raise ExtractionError(_friendly(exc)) from exc
        raise ExtractionError(_friendly(last_error) if last_error else "No Gemini model available.")
    finally:
        try:
            client.files.delete(name=uploaded.name)  # don't leave the upload on Google's servers
        except Exception:
            pass
