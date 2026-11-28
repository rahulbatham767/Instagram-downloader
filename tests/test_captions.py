import subprocess
import time
import types as pytypes

import pytest
from fastapi.testclient import TestClient
from google.genai import errors, types

from app import captions, main
from app.extractor import ExtractionError, MediaItem, MediaResult

BODY = "Some moments don't need words… just a feeling that stays forever. ❤️✨"


# ------------------------------------------------------------ hashtags ---

@pytest.mark.parametrize("raw,expected_tags", [
    (f"{BODY}\n\n#trending #viral #instagram #AnimeLove #RomanticEdit", "#AnimeLove #RomanticEdit"),
    (f"{BODY}\n\n#AnimeLove #trending #RomanticEdit #viral", "#AnimeLove #RomanticEdit"),           # wrong order
    (f"{BODY}\n\n#trending #viral #instagram #a #b #c #d", "#a #b"),                                 # too many
    (f"{BODY} #trending #viral #instagram #AnimeLove #Edit", "#AnimeLove #Edit"),                    # same line
    (f"```\n{BODY}\n\n#trending #viral #instagram #x #y\n```", "#x #y"),                             # code fence
    (f'"{BODY}\n\n#trending\n#viral\n#instagram\n#x\n#y"', "#x #y"),                                  # quoted, one per line
])
def test_enforce_hashtags(raw, expected_tags):
    caption, ok = captions.enforce_hashtags(raw)
    assert ok
    assert caption == f"{BODY}\n\n#trending #viral #instagram {expected_tags}"
    assert len(captions.HASHTAG.findall(caption)) == 5


def test_enforce_hashtags_flags_missing_custom_tags():
    caption, ok = captions.enforce_hashtags(f"{BODY}\n\n#trending #viral #instagram #only")
    assert not ok and caption.endswith("#trending #viral #instagram #only")


def test_inline_hashtag_in_body_is_kept():
    caption, ok = captions.enforce_hashtags("Best #anime moment of 2026 ✨\n\n#trending #viral #instagram #a #b")
    assert ok and caption.startswith("Best #anime moment of 2026 ✨")


# ----------------------------------------------------- generate (mocked) ---

def not_found(model):
    return errors.ClientError(404, {"error": {"code": 404, "message": f"models/{model} is not found", "status": "NOT_FOUND"}})


class FakeClient:
    """Stand-in for google.genai.Client recording what the app does."""

    def __init__(self, replies):
        self.replies = replies  # model -> list of replies (text or exception)
        self.calls, self.deleted = [], []
        self.files = pytypes.SimpleNamespace(upload=self._upload, get=self._get, delete=self._delete)
        self.models = pytypes.SimpleNamespace(generate_content=self._generate)
        self.polls = 0

    def _upload(self, file, config):
        self.uploaded = (file, config)
        return types.File(name="files/abc", state=types.FileState.PROCESSING)

    def _get(self, name):
        self.polls += 1
        return types.File(name=name, state=types.FileState.ACTIVE)

    def _delete(self, name):
        self.deleted.append(name)

    def _generate(self, model, contents):
        self.calls.append((model, contents[1]))
        reply = self.replies[model].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return pytypes.SimpleNamespace(text=reply)


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_MODELS", raising=False)
    monkeypatch.setattr(captions, "_unavailable", set())
    monkeypatch.setattr(captions.time, "sleep", lambda s: None)

    def install(replies):
        client = FakeClient(replies)
        monkeypatch.setattr(captions, "_client", lambda: client)
        return client
    return install


GOOD = f"{BODY}\n\n#trending #viral #instagram #AnimeLove #RomanticEdit"


def test_generate_uses_master_prompt_and_cleans_up(setup):
    client = setup({"gemini-3.6-flash": [GOOD]})
    out = captions.generate("/tmp/v.mp4", "video/mp4", hint="anime edit")
    assert out == {"caption": GOOD, "model": "gemini-3.6-flash"}
    assert client.uploaded == ("/tmp/v.mp4", {"mime_type": "video/mp4"})
    assert client.polls == 1  # waited for PROCESSING -> ACTIVE
    prompt = client.calls[0][1]
    assert prompt.startswith(captions.MASTER_PROMPT) and "anime edit" in prompt
    assert client.deleted == ["files/abc"]


def test_auto_mode_skips_retired_models(setup):
    client = setup({"gemini-3.6-flash": [not_found("gemini-3.6-flash")],
                    "gemini-2.5-flash": [errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})],
                    "gemini-2.0-flash": [GOOD]})
    assert captions.generate("/tmp/v.mp4", "video/mp4")["model"] == "gemini-2.0-flash"
    assert "gemini-3.6-flash" in captions._unavailable  # 404s are remembered
    assert "gemini-2.5-flash" not in captions._unavailable  # quota errors are not


def test_bad_key_stops_immediately(setup):
    client = setup({"gemini-3.6-flash": [errors.ClientError(400, {"error": {"code": 400, "message": "API key not valid", "status": "INVALID_ARGUMENT"}})]})
    with pytest.raises(ExtractionError, match="rejected the API key"):
        captions.generate("/tmp/v.mp4", "video/mp4")
    assert len(client.calls) == 1 and client.deleted == ["files/abc"]


def test_retries_once_when_hashtag_rule_ignored(setup):
    client = setup({"gemini-3.6-flash": [f"{BODY}\n\n#love", GOOD]})
    assert captions.generate("/tmp/v.mp4", "video/mp4")["caption"] == GOOD
    assert len(client.calls) == 2 and "EXACTLY 5 hashtags" in client.calls[1][1]


def test_chosen_model_has_no_fallback(setup):
    setup({"gemini-pro": [not_found("gemini-pro")]})
    with pytest.raises(ExtractionError, match="Gemini error"):
        captions.generate("/tmp/v.mp4", "video/mp4", model="gemini-pro")


def test_missing_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(ExtractionError, match="GEMINI_API_KEY"):
        captions.generate("/tmp/v.mp4", "video/mp4")


def test_models_env_override(monkeypatch):
    monkeypatch.setenv("GEMINI_MODELS", "gemini-3.8-flash, gemini-3.6-flash")
    assert captions.candidates() == ["gemini-3.8-flash", "gemini-3.6-flash"]


def test_default_candidates_include_requested_models():
    assert captions.DEFAULT_CANDIDATES[0] == "gemini-3.6-flash"
    for m in ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash", "gemini-1.5-flash-8b",
              "gemini-2.5-flash-lite", "gemini-2.0-flash-lite", "gemini-pro"]:
        assert m in captions.DEFAULT_CANDIDATES


# ------------------------------------------------------------- endpoints ---

def _wait(c, job):
    for _ in range(200):
        if job["status"] in ("done", "error"):
            return job
        time.sleep(0.02)
        job = c.get(f"/api/jobs/{job['id']}").json()
    raise AssertionError("job did not finish")


def test_upload_endpoint(setup, tmp_path):
    client = setup({"gemini-3.6-flash": [GOOD]})
    video = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=64x64", str(video)], check=True)
    c = TestClient(main.app)
    with open(video, "rb") as f:
        job = c.post("/api/caption", data={"hint": "test", "model": ""},
                     files={"file": ("clip.mp4", f, "video/mp4")}).json()
    job = _wait(c, job)
    assert job["status"] == "done" and job["result"]["caption"] == GOOD and job["file_url"] is None
    assert client.uploaded[1] == {"mime_type": "video/mp4"}


def test_link_endpoint_downloads_instagram_media(setup, monkeypatch):
    setup({"gemini-3.6-flash": [GOOD]})
    monkeypatch.setattr(main.extractor, "resolve", lambda url: MediaResult(
        url, "reel", items=[MediaItem(0, "video", "https://scontent.cdninstagram.com/v.mp4")]))

    class FakeStream:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def iter_bytes(self):
            yield b"videobytes"

    seen = {}
    monkeypatch.setattr(main.httpx, "stream", lambda method, url, **kw: seen.setdefault("url", url) and FakeStream())
    c = TestClient(main.app)
    job = _wait(c, c.post("/api/caption", data={"url": "https://www.instagram.com/reel/abc/"}).json())
    assert job["status"] == "done", job
    assert seen["url"] == "https://scontent.cdninstagram.com/v.mp4"


def test_endpoint_validation(setup, monkeypatch):
    c = TestClient(main.app)
    assert c.post("/api/caption", data={}).status_code == 400                      # neither link nor file
    assert c.post("/api/caption", data={"url": "x", "model": "gpt-5"}).status_code == 400  # unknown model
    monkeypatch.delenv("GEMINI_API_KEY")
    assert "GEMINI_API_KEY" in c.post("/api/caption", data={"url": "x"}).json()["detail"]
    assert c.get("/api/caption/models").json()["configured"] is False


def test_dotenv_loader(tmp_path, monkeypatch):
    import app as pkg
    env = tmp_path / ".env"
    env.write_text('# comment\nGEMINI_API_KEY="from-file"\nexport OTHER_VAR=1\nALREADY=file\n')
    monkeypatch.setenv("GEMINI_API_KEY", "x")   # registers it so monkeypatch restores it afterwards
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("OTHER_VAR", "x")
    monkeypatch.delenv("OTHER_VAR")
    monkeypatch.setenv("ALREADY", "real")
    pkg._load_dotenv(env)
    import os
    assert os.environ["GEMINI_API_KEY"] == "from-file" and os.environ["OTHER_VAR"] == "1"
    assert os.environ["ALREADY"] == "real"  # real env vars win
