"""Re-export shim (Wave 0): chuẩn hóa tiếng Việt đã hợp nhất về `hbt.shared.tts_pronunciation`."""

from __future__ import annotations

from hbt.shared.tts_pronunciation import (
    EMOJI_RE,
    EMOTICON_RE,
    URL_RE,
    VI_LLM_CONTEXTUAL_TOKENS,
    VI_OFFLINE_PRONOUNS,
    VI_UNAMBIGUOUS_ABBREVIATIONS,
    has_vietnamese_abbreviations,
    normalize_postv_voice,
    strip_voice_noise,
)

__all__ = [
    "EMOJI_RE",
    "EMOTICON_RE",
    "URL_RE",
    "VI_LLM_CONTEXTUAL_TOKENS",
    "VI_OFFLINE_PRONOUNS",
    "VI_UNAMBIGUOUS_ABBREVIATIONS",
    "has_vietnamese_abbreviations",
    "normalize_postv_voice",
    "strip_voice_noise",
]
