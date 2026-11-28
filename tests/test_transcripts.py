import json
import subprocess
import time
import types as pt

import pytest
from fastapi.testclient import TestClient
from google.genai import errors, types

from app import captions, main, transcripts
from app.extractor import ExtractionError, MediaItem, MediaResult


# ------------------------------------------------------------ formatting ---

@pytest.mark.parametrize("value,seconds", [("01:07.5", 67.5), ("1:02:03", 3723), ("45", 45), (12.5, 12.5),
                                           ("00:00", 0), ("bad", None), (None, None)])
def test_parse_time(value, seconds):
    assert transcripts.parse_time(value) == seconds


def test_txt_and_srt():
    segs = [{"start": 0, "end": 2.5, "text": "Hello"}, {"start": 3725.25, "end": 3727, "text": "Bye", "english": "Bye EN"}]
    assert transcripts.to_txt(segs) == "[00:00] Hello\n[1:02:05] Bye"
    assert transcripts.to_srt(segs) == ("1\n00:00:00,000 --> 00:00:02,500\nHello\n\n"
                                        "2\n01:02:05,250 --> 01:02:07,000\nBye\n")
    assert transcripts.to_txt(segs, "english").endswith("Bye EN")


def test_finalize_sorts_dedupes_and_fills_ends():
    out = transcripts.finalize([
        {"start": 10, "end": None, "text": " later "},
        {"start": 0, "end": 50, "text": "first"},          # end past the next start: clipped
        {"start": 0, "end": 50, "text": "first"},          # duplicate
        {"start": 5, "end": None, "text": "   "},          # empty
    ], total=12)
    assert out == [{"start": 0, "end": 10, "text": "first"}, {"start": 10, "end": 12, "text": "later"}]


# ------------------------------------------------------- YouTube captions ---

def test_parse_json3():
    data = {"events": [{"tStartMs": 0, "dDurationMs": 2000, "segs": [{"utf8": "hello"}, {"utf8": " world"}]},
                       {"tStartMs": 2000, "segs": [{"utf8": "\n"}]},
                       {"tStartMs": 2500, "dDurationMs": 1000, "segs": [{"utf8": "again\nand  more"}]}]}
    assert transcripts.parse_json3(data) == [{"start": 0, "end": 2, "text": "hello world"},
                                             {"start": 2.5, "end": 3.5, "text": "again and more"}]


def test_pick_track_prefers_manual_then_original_auto():
    info = {"language": "hi", "subtitles": {"live_chat": [], "en": ["m-en"]},
            "automatic_captions": {"hi-orig": ["a-hi"], "fr": ["a-fr"]}}
    assert transcripts._pick_track(info, None) == ("manual", "en", ["m-en"])
    info["subtitles"] = {"live_chat": []}
    assert transcripts._pick_track(info, None) == ("auto", "hi-orig", ["a-hi"])
    assert transcripts._pick_track(info, "fr") == ("auto", "fr", ["a-fr"])
    assert transcripts._pick_track(info, "de") is None


# ------------------------------------------------------ Gemini (chunked) ---

@pytest.fixture
def media(tmp_path):
    """A 5 min 5 s recording -> 3 pieces of up to 2 minutes."""
    path = tmp_path / "talk.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=300:d=305",
                    "-f", "lavfi", "-i", "color=black:s=32x32:d=305", "-shortest", str(path)], check=True)
    return str(path)


def test_split_audio_exact_offsets(media, tmp_path):
    pieces = transcripts.split_audio(media, str(tmp_path / "c"))
    assert len(pieces) == 3
    assert pieces[0][1] == 0 and abs(pieces[1][1] - 120) < 0.1 and abs(pieces[2][1] - 240) < 0.1
    assert abs(pieces[-1][2] - 305) < 0.2
    for (_, _, end), (_, start, _) in zip(pieces, pieces[1:]):
        assert end == start  # no gaps between pieces


def test_split_audio_without_audio_track(tmp_path):
    silent = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=black:s=32x32:d=2", str(silent)], check=True)
    with pytest.raises(ExtractionError, match="no audio"):
        transcripts.split_audio(str(silent), str(tmp_path / "c"))


class FakeGemini:
    """Answers each audio piece with one line per 30 s of its length; can be told to
    truncate pieces longer than `truncate_over` seconds or to 429 once."""

    def __init__(self, truncate_over=None, quota_once=False, missing=()):
        self.truncate_over, self.quota_once, self.missing = truncate_over, quota_once, set(missing)
        self.calls = []
        self.models = pt.SimpleNamespace(generate_content=self.generate)

    def generate(self, model, contents, config):
        audio, prompt = contents
        assert config.response_mime_type == "application/json" and config.max_output_tokens >= 8192
        assert "VERBATIM" in prompt and "Never summarize" in prompt
        if model in self.missing:
            raise errors.ClientError(404, {"error": {"code": 404, "message": f"{model} not found", "status": "NOT_FOUND"}})
        if self.quota_once:
            self.quota_once = False
            raise errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
        length = len(audio.inline_data.data) / 4000  # 32 kbit/s mp3 = 4000 bytes per second
        self.calls.append((model, round(length)))
        if self.truncate_over and length > self.truncate_over:
            return pt.SimpleNamespace(text='[{"start": "00:00", "text": "cut', candidates=[
                pt.SimpleNamespace(finish_reason=types.FinishReason.MAX_TOKENS)])
        lines = [{"start": f"{int(t // 60):02d}:{t % 60:04.1f}", "text": f"line at +{t}s", "english": "en"}
                 for t in range(0, int(length), 30)]
        return pt.SimpleNamespace(text=json.dumps(lines), candidates=[pt.SimpleNamespace(finish_reason=types.FinishReason.STOP)])


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GEMINI_MODELS", raising=False)
    monkeypatch.setattr(captions, "_unavailable", set())
    monkeypatch.setattr(transcripts.time, "sleep", lambda s: None)

    def install(**kw):
        fake = FakeGemini(**kw)
        monkeypatch.setattr(captions, "_client", lambda: fake)
        return fake
    return install


def test_full_recording_is_covered_with_absolute_timestamps(gemini, media, tmp_path):
    fake = gemini()
    out = transcripts.gemini_transcript(media, str(tmp_path))
    starts = [s["start"] for s in out["segments"]]
    assert len(fake.calls) == 3                                    # one request per 2-minute piece
    assert starts == pytest.approx([0, 30, 60, 90, 120, 150, 180, 210, 240, 270, 300], abs=0.2)
    assert out["segments"][-1]["end"] == pytest.approx(305, abs=0.3)  # reaches the end of the audio
    assert out["source"] == "gemini:gemini-3.6-flash"


def test_truncated_piece_is_split_and_redone(gemini, media, tmp_path):
    fake = gemini(truncate_over=90)       # replies for pieces > 90 s get cut off
    out = transcripts.gemini_transcript(media, str(tmp_path))
    starts = [round(s["start"]) for s in out["segments"]]
    assert starts[0] == 0 and starts[-1] >= 270                   # still covers the whole recording
    assert max(length for _, length in fake.calls if length) > 90   # the long pieces were tried first...
    assert len(fake.calls) > 3                                     # ...then redone in halves


def test_quota_error_waits_and_retries(gemini, media, tmp_path):
    gemini(quota_once=True)
    assert transcripts.gemini_transcript(media, str(tmp_path))["segments"]


def test_skips_retired_model(gemini, media, tmp_path):
    fake = gemini(missing={"gemini-3.6-flash"})
    out = transcripts.gemini_transcript(media, str(tmp_path))
    assert out["source"] == "gemini:gemini-2.5-flash"
    assert {m for m, _ in fake.calls} == {"gemini-2.5-flash"}


def test_translation_field(gemini, media, tmp_path):
    gemini()
    out = transcripts.gemini_transcript(media, str(tmp_path), translate=True)
    assert out["segments"][0]["english"] == "en" and out["translated"]


# --------------------------------------------------------------- endpoint ---

def _wait(c, job):
    for _ in range(300):
        if job["status"] in ("done", "error"):
            return job
        time.sleep(0.02)
        job = c.get(f"/api/jobs/{job['id']}").json()
    raise AssertionError("job did not finish")


def test_endpoint_youtube_captions_first(monkeypatch):
    from app import youtube
    monkeypatch.setattr(youtube, "_extract_info", lambda url: {"id": "dQw4w9WgXcQ", "title": "T", "formats": []})
    seen = {}

    def fake_caps(url, lang):
        seen["url"] = url
        return {"segments": [{"start": 0, "end": 1, "text": "hi"}], "language": "en",
                "source": "youtube-auto", "languages": []}
    monkeypatch.setattr(transcripts, "youtube_captions", fake_caps)
    monkeypatch.setattr(transcripts, "gemini_transcript", lambda *a, **k: pytest.fail("Gemini not needed"))
    c = TestClient(main.app)
    token = c.post("/api/resolve", json={"url": "https://youtu.be/dQw4w9WgXcQ"}).json()["token"]
    job = _wait(c, c.post("/api/transcript", json={"token": token}).json())
    assert job["status"] == "done" and job["result"]["txt"] == "[00:00] hi"
    assert job["result"]["srt"].startswith("1\n00:00:00,000 --> 00:00:01,000\nhi")


def test_endpoint_rejects_images_and_needs_key_for_instagram(monkeypatch):
    monkeypatch.setattr(main.extractor, "resolve", lambda url: MediaResult(url, "post", items=[
        MediaItem(0, "image", "https://x.cdninstagram.com/a.jpg"), MediaItem(1, "video", "https://x.cdninstagram.com/b.mp4")]))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    c = TestClient(main.app)
    token = c.post("/api/resolve", json={"url": "x"}).json()["token"]
    assert c.post("/api/transcript", json={"token": token, "index": 0}).status_code == 400
    assert "GEMINI_API_KEY" in c.post("/api/transcript", json={"token": token, "index": 1}).json()["detail"]


def test_youtube_captions_fetches_json3(monkeypatch):
    import yt_dlp
    captions_json = {"events": [{"tStartMs": 1500, "dDurationMs": 2000, "segs": [{"utf8": "namaste"}]}]}
    fetched = []

    class FakeYDL:
        def __init__(self, opts):
            assert opts["skip_download"]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, url, download):
            return {"language": "hi", "duration": 10, "subtitles": {},
                    "automatic_captions": {"hi-orig": [{"ext": "vtt", "url": "u.vtt"}, {"ext": "json3", "url": "u.json3"}],
                                           "en": [{"ext": "json3", "url": "translated"}]}}

        def urlopen(self, url):
            fetched.append(url)
            return pt.SimpleNamespace(read=lambda: json.dumps(captions_json).encode())

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    out = transcripts.youtube_captions("https://www.youtube.com/watch?v=x")
    assert fetched == ["u.json3"]                       # the original-language track, not a machine translation
    assert out["source"] == "youtube-auto" and out["language"] == "hi"
    assert out["segments"] == [{"start": 1.5, "end": 3.5, "text": "namaste"}]
