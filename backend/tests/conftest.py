"""Mặc định test không chạy Whisper thật (không model, không GPU, không chờ).

Test nào cần Whisper giả thì tự patch `hbt.pipeline.render.run_whisper`."""

import pytest

from hbt.pipeline import render
from hbt.pipeline.whisper import WhisperFailed


@pytest.fixture(autouse=True)
def whisper_off(monkeypatch):
    def unavailable(*args, **kwargs):
        raise WhisperFailed("Whisper tắt trong test")

    monkeypatch.setattr(render, "run_whisper", unavailable)


@pytest.fixture(autouse=True)
def vieneu_off(monkeypatch):
    """Mặc định test không đụng VieNeu thật: coi như chưa cài. Test cần giọng truyền `voice=`."""
    from hbt import main
    from hbt.core import tts_pipeline
    from hbt.postv import voice as postv_voice
    from hbt.shared import tts as shared_tts
    from hbt.shared.tts import FakeVoice

    monkeypatch.setattr(main, "make_voice_provider", lambda settings: FakeVoice(ok=False))
    fake_cls = lambda *_a, **_kw: FakeVoice(ok=False)  # noqa: E731
    monkeypatch.setattr(shared_tts, "VieNeuProvider", fake_cls)
    monkeypatch.setattr(tts_pipeline, "VieNeuProvider", fake_cls)
    monkeypatch.setattr(postv_voice, "VieNeuProvider", fake_cls)


@pytest.fixture(autouse=True)
def isolate_external_services(monkeypatch):
    """Cô lập LLM/AI/Whisper/Playwright/Flux trong pytest qua DI/module switches chuẩn."""
    from hbt.core import render as core_render
    from hbt.postv import auto as postv_auto
    from hbt.postv import threads as postv_threads
    from hbt.shared import publish_kit
    from hbt.stickv import render as stickv_render
    from hbt.viralls.director import ingest as viralls_ingest

    monkeypatch.setattr(core_render, "DEFAULT_AUTO_GENERATE_IMAGES", False)
    monkeypatch.setattr(core_render, "DEFAULT_AUTO_WHISPER_KARAOKE", False)
    monkeypatch.setattr(stickv_render, "DEFAULT_AUTO_WHISPER_KARAOKE", False)
    monkeypatch.setattr(postv_auto, "DEFAULT_USE_AI_RANKER", False)
    monkeypatch.setattr(postv_auto, "DEFAULT_USE_AI_VOICE", False)
    monkeypatch.setattr(publish_kit, "DEFAULT_USE_LLM", False)
    monkeypatch.setattr(viralls_ingest, "DEFAULT_ENABLE_WHISPER_TRANSCRIPT", False)
    monkeypatch.setattr(postv_threads, "_scrape_threads_with_playwright", lambda *_a, **_kw: None)
