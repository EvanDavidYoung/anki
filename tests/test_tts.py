"""TTS provider choice: OpenRouter when a key is set, edge-tts otherwise or on failure.

No real network: httpx goes through a MockTransport and edge-tts is replaced by a stub.
"""

import asyncio
import json
import logging

import httpx
import pytest

from anki_client import tts

FAKE_KEY = "sk-or-test-not-a-real-key"
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" * 8
EDGE_MP3 = b"\xff\xfb\x90\x00EDGE"


@pytest.fixture(autouse=True)
def tts_env(monkeypatch):
    for name in (
        "OPENROUTER_TTS_KEY",
        "TTS_PROVIDER",
        "TTS_OPENROUTER_MODEL",
        "TTS_OPENROUTER_VOICE",
        "TTS_OPENROUTER_CONCURRENCY",
        "TTS_OPENROUTER_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def edge_calls(monkeypatch):
    calls: list[tuple[str, str]] = []

    async def fake_edge(text, voice):
        calls.append((text, voice))
        return EDGE_MP3

    monkeypatch.setattr(tts, "_edge_synthesize", fake_edge)
    return calls


def use_transport(monkeypatch, handler):
    """Route OpenRouter calls through handler; returns the list of requests seen."""
    seen: list[httpx.Request] = []

    async def wrapped(request):
        seen.append(request)
        result = handler(request)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    monkeypatch.setattr(
        tts,
        "_new_http_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(wrapped), timeout=timeout),
    )
    return seen


def ok(request):
    return httpx.Response(200, content=MP3, headers={"content-type": "audio/mpeg"})


class FakeAnki:
    def __init__(self):
        self.stored: dict[str, bytes] = {}

    def store_media_file(self, filename, data):
        self.stored[filename] = data


# --- provider choice --------------------------------------------------------


def test_key_present_uses_openrouter(monkeypatch, edge_calls):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    seen = use_transport(monkeypatch, ok)

    clip = tts.synthesize("{{c1::你好}}<b>！</b>", "zh-TW-HsiaoChenNeural")

    assert clip.provider == "openrouter"
    assert clip.model == "fish-audio/s2.1-pro-free:free"
    assert clip.audio == MP3
    assert edge_calls == []
    assert len(seen) == 1
    req = seen[0]
    assert str(req.url) == "https://openrouter.ai/api/v1/audio/speech"
    assert req.headers["authorization"] == f"Bearer {FAKE_KEY}"
    body = json.loads(req.content)
    assert body["model"] == "fish-audio/s2.1-pro-free:free"
    assert body["input"] == "你好！"  # clean_text applied
    assert body["response_format"] == "mp3"
    assert "voice" not in body  # Edge voice ids mean nothing to OpenRouter


def test_configured_model_and_voice_are_sent(monkeypatch, edge_calls):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    monkeypatch.setenv("TTS_OPENROUTER_MODEL", "some/other-model")
    monkeypatch.setenv("TTS_OPENROUTER_VOICE", "alloy")
    seen = use_transport(monkeypatch, ok)

    clip = tts.synthesize("你好", "zh-TW-HsiaoChenNeural")

    body = json.loads(seen[0].content)
    assert body["model"] == "some/other-model"
    assert body["voice"] == "alloy"
    assert clip.model == "some/other-model"
    assert clip.voice == "alloy"


def test_key_missing_uses_edge(monkeypatch, edge_calls):
    seen = use_transport(monkeypatch, ok)

    clip = tts.synthesize("你好", "pt-BR-FranciscaNeural")

    assert clip.provider == "edge"
    assert clip.voice == "pt-BR-FranciscaNeural"
    assert clip.audio == EDGE_MP3
    assert seen == []
    assert edge_calls == [("你好", "pt-BR-FranciscaNeural")]


def test_force_edge_even_with_key(monkeypatch, edge_calls):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    monkeypatch.setenv("TTS_PROVIDER", "edge")
    seen = use_transport(monkeypatch, ok)

    clip = tts.synthesize("你好", "zh-TW-YunJheNeural")

    assert clip.provider == "edge"
    assert seen == []


def test_provider_info_reports_what_is_in_use(monkeypatch):
    assert tts.provider_info()["provider"] == "edge"
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    info = tts.provider_info()
    assert info["provider"] == "openrouter"
    assert info["model"] == "fish-audio/s2.1-pro-free:free"
    assert FAKE_KEY not in json.dumps(info)


# --- fallback ---------------------------------------------------------------


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(429, json={"error": "rate limited"}),
        lambda r: httpx.Response(401, json={"error": "bad key"}),
        lambda r: httpx.Response(503, text="upstream down"),
        lambda r: httpx.Response(200, json={"error": "not audio"}),
        lambda r: httpx.Response(200, content=b""),
    ],
    ids=["429", "401", "503", "json-200", "empty-200"],
)
def test_openrouter_failure_falls_back_to_callers_edge_voice(
    monkeypatch, edge_calls, caplog, handler
):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    use_transport(monkeypatch, handler)

    with caplog.at_level(logging.WARNING, logger="anki_client.tts"):
        clip = tts.synthesize("你好", "zh-TW-YunJheNeural")

    assert clip.provider == "edge"
    assert clip.voice == "zh-TW-YunJheNeural"
    assert clip.filename == tts._filename("你好", "zh-TW-YunJheNeural")
    assert edge_calls == [("你好", "zh-TW-YunJheNeural")]
    assert "falling back to edge" in caplog.text
    assert FAKE_KEY not in caplog.text


@pytest.mark.parametrize(
    "exc", [httpx.ReadTimeout("timed out"), httpx.ConnectError("no route")], ids=["timeout", "network"]
)
def test_network_errors_fall_back(monkeypatch, edge_calls, caplog, exc):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)

    def boom(request):
        raise exc

    use_transport(monkeypatch, boom)
    with caplog.at_level(logging.WARNING, logger="anki_client.tts"):
        clip = tts.synthesize("你好", "zh-TW-HsiaoChenNeural")

    assert clip.provider == "edge"
    assert edge_calls == [("你好", "zh-TW-HsiaoChenNeural")]
    assert FAKE_KEY not in caplog.text


def test_one_failing_clip_does_not_fail_the_batch(monkeypatch, edge_calls):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)

    def flaky(request):
        if json.loads(request.content)["input"] == "壞":
            return httpx.Response(500, text="nope")
        return ok(request)

    use_transport(monkeypatch, flaky)
    anki = FakeAnki()
    tags = tts.generate_and_store(
        [("好", "zh-TW-HsiaoChenNeural"), ("壞", "zh-TW-YunJheNeural"), ("對", "zh-TW-HsiaoChenNeural")],
        anki,
    )

    assert len(tags) == 3
    assert edge_calls == [("壞", "zh-TW-YunJheNeural")]
    assert tags[1] == f"[sound:{tts._filename('壞', 'zh-TW-YunJheNeural')}]"
    names = [t[len("[sound:") : -1] for t in tags]
    assert anki.stored[names[0]] == MP3
    assert anki.stored[names[1]] == EDGE_MP3
    assert anki.stored[names[2]] == MP3


# --- filenames --------------------------------------------------------------


def test_edge_filename_is_unchanged():
    # Value produced by the pre-OpenRouter implementation; existing media depends on it.
    assert tts._filename("你好", "zh-TW-HsiaoChenNeural") == "tts_d161f4abfdf0.mp3"


def test_openrouter_filename_is_stable_and_distinct(monkeypatch, edge_calls):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    use_transport(monkeypatch, ok)

    a = tts.synthesize("你好", "zh-TW-HsiaoChenNeural").filename
    b = tts.synthesize("你好", "zh-TW-YunJheNeural").filename
    assert a == b  # the Edge voice isn't sent, so it doesn't change the clip
    assert a == tts.synthesize("你好", "zh-TW-HsiaoChenNeural").filename
    assert a != tts._filename("你好", "zh-TW-HsiaoChenNeural")
    assert a.startswith("tts_") and a.endswith(".mp3")

    monkeypatch.setenv("TTS_OPENROUTER_MODEL", "some/other-model")
    assert tts.synthesize("你好", "zh-TW-HsiaoChenNeural").filename != a


# --- concurrency ------------------------------------------------------------


def test_openrouter_concurrency_is_capped(monkeypatch, edge_calls):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    monkeypatch.setenv("TTS_OPENROUTER_CONCURRENCY", "3")
    in_flight = 0
    peak = 0

    async def slow(request):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return ok(request)

    seen = use_transport(monkeypatch, slow)
    tags = tts.generate_and_store([(f"句子{i}", "zh-TW-HsiaoChenNeural") for i in range(32)], FakeAnki())

    assert len(tags) == 32
    assert len(seen) == 32
    assert peak == 3
    assert edge_calls == []


def test_generate_and_store_works_inside_running_loop(monkeypatch, edge_calls):
    monkeypatch.setenv("OPENROUTER_TTS_KEY", FAKE_KEY)
    use_transport(monkeypatch, ok)

    async def caller():
        return tts.generate_and_store([("你好", "zh-TW-HsiaoChenNeural")], FakeAnki())

    assert len(asyncio.run(caller())) == 1
