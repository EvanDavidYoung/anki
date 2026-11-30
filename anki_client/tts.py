"""Text-to-speech for card audio.

Clips come from OpenRouter's speech endpoint when OPENROUTER_TTS_KEY is set,
and from edge-tts otherwise. Any OpenRouter failure (network error, timeout,
non-200, a body that isn't MP3) falls back to edge-tts for that clip alone,
using the Edge voice the caller passed.
"""

import asyncio
import concurrent.futures
import hashlib
import html
import logging
import os
import random
import re
import tempfile
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import edge_tts
import httpx

from .config import TTSSettings, get_tts_settings

if TYPE_CHECKING:
    from .client import AnkiClient

log = logging.getLogger(__name__)

VOICES = ["zh-TW-HsiaoChenNeural", "zh-TW-YunJheNeural"]

OPENROUTER_SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"
KEY_ENV = "OPENROUTER_TTS_KEY"

_CLOZE_RE = re.compile(r"\{\{c\d+::(.+?)(?:::.+?)?\}\}")
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class Clip:
    audio: bytes
    filename: str
    provider: str  # "openrouter" or "edge"
    model: str  # OpenRouter model id, or "edge-tts"
    voice: str  # voice actually used ("" when the model chose its own)


def clean_text(text: str) -> str:
    """Prepare text for TTS: strip cloze markers, HTML/SSML tags, and unescape HTML entities."""
    text = _CLOZE_RE.sub(r"\1", text)   # {{c1::word}} or {{c1::word::hint}} → word
    text = _TAG_RE.sub("", text)         # <b>, <speak>, SSML tags, etc.
    text = html.unescape(text)           # &amp; → &, &lt; → <, etc.
    return text.strip()


def random_voice() -> str:
    return random.choice(VOICES)


def _filename(text: str, voice: str) -> str:
    """Edge clip filename. Unchanged from before OpenRouter: existing media relies on it."""
    digest = hashlib.sha256(f"{voice}:{text}".encode()).hexdigest()[:12]
    return f"tts_{digest}.mp3"


def _openrouter_filename(text: str, model: str, voice: str) -> str:
    """OpenRouter clip filename: provider and model in the hash, so it never
    collides with the edge clip for the same text."""
    digest = hashlib.sha256(f"openrouter:{model}:{voice}:{text}".encode()).hexdigest()[:12]
    return f"tts_{digest}.mp3"


def _use_openrouter(settings: TTSSettings) -> bool:
    provider = settings.tts_provider.strip().lower()
    if provider == "edge":
        return False
    if provider not in ("auto", "openrouter"):
        log.warning("Unknown tts_provider %r; treating it as 'auto'", settings.tts_provider)
    return bool(os.environ.get(KEY_ENV))


def provider_info() -> dict:
    """Which provider and model new clips will come from (never includes the key)."""
    settings = get_tts_settings()
    if _use_openrouter(settings):
        return {
            "provider": "openrouter",
            "model": settings.tts_openrouter_model,
            "voice": settings.tts_openrouter_voice or "(model default)",
            "fallback": "edge-tts with the requested Edge voice, per clip, on any OpenRouter failure",
        }
    reason = "forced by tts_provider=edge" if settings.tts_provider.strip().lower() == "edge" else (
        f"{KEY_ENV} is not set"
    )
    return {"provider": "edge", "model": "edge-tts", "voice": "the requested Edge voice", "reason": reason}


# --- edge-tts ----------------------------------------------------------------


async def _edge_synthesize(text: str, voice: str) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
        tmp = f.name
    try:
        await edge_tts.Communicate(text, voice).save(tmp)
        return Path(tmp).read_bytes()
    finally:
        Path(tmp).unlink(missing_ok=True)


# --- OpenRouter --------------------------------------------------------------


class _OpenRouterError(Exception):
    """A reason to fall back. Its message must never contain the key."""


def _new_http_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


def _looks_like_mp3(data: bytes) -> bool:
    # ID3 tag, or a bare MPEG audio frame sync (11 set bits).
    return data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0)


async def _openrouter_synthesize(
    client: httpx.AsyncClient, key: str, text: str, model: str, voice: str
) -> bytes:
    body: dict[str, str] = {"model": model, "input": text, "response_format": "mp3"}
    if voice:
        body["voice"] = voice
    try:
        resp = await client.post(
            OPENROUTER_SPEECH_URL, json=body, headers={"Authorization": f"Bearer {key}"}
        )
    except httpx.TimeoutException:
        raise _OpenRouterError("request timed out") from None
    except httpx.HTTPError as e:
        raise _OpenRouterError(f"network error ({type(e).__name__})") from None
    if resp.status_code != 200:
        raise _OpenRouterError(f"HTTP {resp.status_code}")
    if not _looks_like_mp3(resp.content):
        ctype = resp.headers.get("content-type", "?")
        raise _OpenRouterError(f"response is not MP3 audio ({ctype}, {len(resp.content)} bytes)")
    return resp.content


# --- one clip, with fallback -------------------------------------------------


async def _synthesize_one(
    text: str,
    voice: str,
    *,
    settings: TTSSettings,
    client: httpx.AsyncClient | None,
    limit: asyncio.Semaphore | None,
) -> Clip:
    """Synthesize one clip. `client` is None when OpenRouter is not in use."""
    spoken = clean_text(text)
    if client is not None and limit is not None:
        model = settings.tts_openrouter_model
        or_voice = settings.tts_openrouter_voice
        try:
            async with limit:
                audio = await _openrouter_synthesize(
                    client, os.environ.get(KEY_ENV, ""), spoken, model, or_voice
                )
            return Clip(audio, _openrouter_filename(text, model, or_voice), "openrouter", model, or_voice)
        except _OpenRouterError as e:
            log.warning("OpenRouter TTS failed (%s); falling back to edge-tts voice %s", e, voice)
    audio = await _edge_synthesize(spoken, voice)
    return Clip(audio, _filename(text, voice), "edge", "edge-tts", voice)


async def _synthesize_all(texts_voices: list[tuple[str, str]]) -> list[Clip]:
    settings = get_tts_settings()
    if not _use_openrouter(settings):
        return list(
            await asyncio.gather(
                *[_synthesize_one(t, v, settings=settings, client=None, limit=None) for t, v in texts_voices]
            )
        )
    limit = asyncio.Semaphore(settings.tts_openrouter_concurrency)
    async with _new_http_client(settings.tts_openrouter_timeout) as client:
        return list(
            await asyncio.gather(
                *[_synthesize_one(t, v, settings=settings, client=client, limit=limit) for t, v in texts_voices]
            )
        )


def _run_blocking(coro: Coroutine[Any, Any, list[Clip]]) -> list[Clip]:
    """Run a coroutine to completion from sync code.

    Callers reach this both from plain scripts and from inside a running event
    loop (FastMCP dispatches sync tools on the loop thread). asyncio.run() raises
    in the latter case, so hand the coroutine to a worker thread with its own
    loop when one is already running here.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def synthesize_many(texts_voices: list[tuple[str, str]]) -> list[Clip]:
    """Synthesize (text, Edge voice) pairs concurrently without touching Anki."""
    return _run_blocking(_synthesize_all(texts_voices))


def synthesize(text: str, voice: str) -> Clip:
    """Synthesize one clip without touching Anki. `voice` is the Edge voice used on fallback."""
    return synthesize_many([(text, voice)])[0]


def generate_and_store_clips(texts_voices: list[tuple[str, str]], anki: "AnkiClient") -> list[Clip]:
    """Like generate_and_store, but returns the Clips (provider, model, voice, filename)."""
    clips = synthesize_many(texts_voices)
    for clip in clips:
        anki.store_media_file(clip.filename, clip.audio)
    return clips


def generate_and_store(texts_voices: list[tuple[str, str]], anki: "AnkiClient") -> list[str]:
    """Generate TTS audio for (text, voice) pairs concurrently, store in Anki's media
    collection, and return a [sound:filename.mp3] tag for each pair."""
    return [f"[sound:{c.filename}]" for c in generate_and_store_clips(texts_voices, anki)]
