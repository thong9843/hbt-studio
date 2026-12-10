"""Kiểm thử lõi `shared/audio_mix.py`: delta dB BGM/Voice, start_sec skip intro & clean TTS."""

from __future__ import annotations

import math
import wave
from pathlib import Path

import numpy as np

from hbt.shared.audio_mix import (
    clean_tts_wav,
    mix_bgm_with_delta_db,
    write_stereo_wav_atomic,
)


def test_mix_bgm_with_delta_db_stays_inside_minus_16_to_minus_12_db() -> None:
    sr = 48000
    n = sr * 4
    t = np.linspace(0.0, 4.0, n, endpoint=False, dtype=np.float32)

    # Giọng nói hoạt động 0.5s..2.5s ở mức ~0.18 RMS
    voice = np.zeros((n, 2), dtype=np.float32)
    mask = np.zeros(n, dtype=bool)
    s0, e0 = int(0.5 * sr), int(2.5 * sr)
    tone_v = (0.25 * np.sin(2.0 * math.pi * 220.0 * t[s0:e0])).astype(np.float32)
    voice[s0:e0, 0] = tone_v
    voice[s0:e0, 1] = tone_v
    mask[s0:e0] = True

    # Nhạc nền nhỏ sẵn (~0.02 RMS) để kiểm chứng hệ thống kéo lên đúng [-16, -12] dB
    bgm = np.zeros((n, 2), dtype=np.float32)
    tone_b = (0.03 * np.sin(2.0 * math.pi * 110.0 * t)).astype(np.float32)
    bgm[:, 0] = tone_b
    bgm[:, 1] = tone_b

    mixed_bgm, delta_db = mix_bgm_with_delta_db(voice, bgm, mask, sr=sr)
    assert delta_db is not None
    assert -16.0 <= delta_db <= -12.0

    # Khoảng nghỉ đuôi phải nổi to hơn vùng có giọng đọc (swell)
    vo_rms = float(np.sqrt(np.mean(mixed_bgm[mask] ** 2)))
    tail_rms = float(np.sqrt(np.mean(mixed_bgm[int(3.0 * sr) : int(3.8 * sr)] ** 2)))
    assert tail_rms > vo_rms * 1.3


def test_clean_tts_wav_trims_leading_trailing_silence(tmp_path: Path) -> None:
    sr = 24000
    wav_path = tmp_path / "tts.wav"
    samples = np.zeros((sr * 2, 2), dtype=np.float32)
    t = np.linspace(0.0, 0.6, int(0.6 * sr), endpoint=False, dtype=np.float32)
    sig = (0.25 * np.sin(2.0 * math.pi * 200.0 * t)).astype(np.float32)
    samples[int(0.5 * sr) : int(1.1 * sr), 0] = sig
    samples[int(0.5 * sr) : int(1.1 * sr), 1] = sig
    write_stereo_wav_atomic(wav_path, samples, sr=sr)

    res = clean_tts_wav(wav_path, post_roll_ms=120)
    assert res["cleaned"] is True
    with wave.open(str(wav_path), "rb") as wf:
        cleaned_dur = wf.getnframes() / float(wf.getframerate())
    assert 0.65 <= cleaned_dur <= 1.05
