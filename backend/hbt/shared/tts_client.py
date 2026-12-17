"""Giao thức gọi VieNeu-TTS dùng chung cho HBT Core, PostV, Chatting và StickV."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from hbt.shared.tts import (
    DEFAULT_NARRATOR,
    SynthItem,
    VieNeuProvider,
    VoiceProvider,
)

logger = logging.getLogger(__name__)


def create_vieneu_provider(models_dir: Path, *, cache_file: Path | None = None) -> VoiceProvider:
    """Khởi tạo `VieNeuProvider` dùng chung qua `shared/` (cô lập import khỏi `postv/`)."""
    mdir = Path(models_dir)
    cfile = cache_file if cache_file is not None else (mdir / "vieneu_voices_cache.json")
    return VieNeuProvider(mdir, cache_file=cfile)


def synthesize_vieneu_batch(
    items: Sequence[tuple[str, str, Path]],
    *,
    models_dir: Path,
    voice_provider: VoiceProvider | None = None,
) -> tuple[VoiceProvider, bool, list[str]]:
    """Tổng hợp danh sách `(spoken_text, voice_id, out_wav)` bằng VieNeuProvider dùng chung."""
    provider = voice_provider or create_vieneu_provider(models_dir)
    tts_ok = False
    voices: list[str] = []
    try:
        st = provider.status()
        tts_ok = bool(st.ok)
        voices = list(getattr(st, "voices", ()) or ())
    except Exception:
        tts_ok = False
    if items and tts_ok:
        batch = [
            SynthItem(text=text, voice_id=vid or DEFAULT_NARRATOR, out=out)
            for text, vid, out in items
        ]
        provider.synthesize_many(batch)
    return provider, tts_ok, voices


DEFAULT_VOICE_ALIAS = "vienneu_default"
DEFAULT_VIENEU_VOICE = "Thanh Bình"


def resolve_voice_id(
    voice_id: str | None,
    default_voice: str = DEFAULT_VIENEU_VOICE,
    *,
    available_voices: Sequence[str] | None = None,
) -> str:
    """Chuẩn hóa `voice_id` và tự ánh xạ sang giọng khả dụng nếu không khớp."""
    raw = (voice_id or DEFAULT_VOICE_ALIAS).strip()
    chosen = default_voice if (not raw or raw == DEFAULT_VOICE_ALIAS) else raw

    if available_voices:
        avail_list = [v for v in available_voices if v]
        if avail_list:
            if chosen in avail_list:
                return chosen
            if default_voice in avail_list:
                return default_voice
            return avail_list[0]
    return chosen


def synthesize_single_segment_sync(
    *,
    spoken: str,
    chosen_voice: str,
    dest_wav: Path,
    voice_provider: VoiceProvider | None,
    tts_ok: bool,
    strict_tts: bool,
    index: int,
    fallback_fn,
) -> None:
    """Sinh giọng cho 1 phân đoạn bằng VieNeuProvider, tự rơi về `fallback_fn` nếu không strict."""
    dest_wav.parent.mkdir(parents=True, exist_ok=True)
    if tts_ok and voice_provider is not None and spoken:
        try:
            voice_provider.synthesize_many(
                [SynthItem(text=spoken, voice_id=chosen_voice, out=dest_wav)]
            )
            if dest_wav.is_file() and dest_wav.stat().st_size > 44:
                return
        except Exception as exc:
            if strict_tts:
                raise
            logger.warning(
                "VieNeu-TTS lỗi ở phân đoạn %d (%s), dùng WAV dự phòng: %s",
                index,
                chosen_voice,
                exc,
            )
    if strict_tts and not tts_ok:
        raise RuntimeError("VieNeu-TTS (.venv-tts) chưa sẵn sàng trên máy")
    fallback_fn(dest_wav, spoken or f"phân đoạn {index}")
