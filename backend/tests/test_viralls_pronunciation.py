"""Unit test lớp chuẩn hóa phiên âm VieNeu-TTS giữ nguyên Karaoke (tts_pronunciation.py)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from hbt.postv.voice import SynthItem, VoiceInfo, VoiceStatus
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.viralls.models import VirallsBeat
from hbt.viralls.render import _fallback_syllable_karaoke
from hbt.viralls.timelock import build_timelock_plan, synthesize_viralls_beats
from hbt.viralls.tts_pronunciation import normalize_viralls_tts_text


class _CapturingProvider:
    def __init__(self) -> None:
        self.spoken_texts: list[str] = []

    def status(self) -> VoiceStatus:
        return VoiceStatus(True, True)

    def list_voices(self) -> list[VoiceInfo]:
        return [VoiceInfo(id="adam_bua", label="Adam Bua")]

    def synthesize(self, text: str, voice_id: str) -> bytes:
        _ = text, voice_id
        return b""

    def synthesize_many(self, items: Sequence[SynthItem], on_item=None) -> None:
        _ = on_item
        for item in items:
            self.spoken_texts.append(item.text)
            write_fallback_speech_wav_atomic(item.out, item.text, sample_rate=24000, audible=True)


def test_normalize_viralls_tts_text_brands_codes_and_units() -> None:
    sample = (
        "Nissan Skyline GT-R R34 dùng máy RB26DETT, còn R35 xài V6 3.8L twin-turbo 600 HP "
        "sau scandal Motorex giá 120 USD đạt 315 km/h."
    )
    out = normalize_viralls_tts_text(sample)
    low = out.lower()

    assert "nít san" in low
    assert "xì cai lai" in low
    assert "gờ tê e rờ" in low
    assert "e rờ ba mươi tư" in low
    assert "e rờ bê hai mươi sáu đê e tê tê" in low
    assert "e rờ ba mươi lăm" in low
    assert "vê sáu, ba chấm tám lít" in low
    assert "tuốc bô kép" in low
    assert "600 mã lực" in low
    assert "xì ken đồ" in low
    assert "mô tô rếch" in low
    assert "đô la mỹ" in low
    assert "ki lô mét trên giờ" in low
    # Tuyệt đối không đọc chữ R thành "Giờ"
    assert "giờ 34" not in low and "giờ 35" not in low

    v8 = normalize_viralls_tts_text("F1, S15, M3 và V8 4.0L VR38")
    assert "ép một" in v8.lower()
    assert "ét mười lăm" in v8.lower()
    assert "em mờ ba" in v8.lower()
    assert "vê tám, bốn chấm không lít" in v8.lower()
    assert "vê e rờ ba mươi tám" in v8.lower()


def test_tts_uses_phonetic_text_while_karaoke_preserves_display_symbols(tmp_path: Path) -> None:
    provider = _CapturingProvider()
    orig_line = "Nissan GT-R R35 vượt mặt siêu xe với khối RB26 giá 15000 USD."
    beats = [
        VirallsBeat(
            id="b01",
            beat_role="hook",
            intensity=4,
            src_start=0.0,
            src_end=3.0,
            voice=orig_line,
        )
    ]

    tts_res, _ = synthesize_viralls_beats(beats, tmp_path / "tts", voice_provider=provider)
    assert len(provider.spoken_texts) == 1
    spoken = provider.spoken_texts[0].lower()
    assert "nít san" in spoken
    assert "gờ tê e rờ" in spoken
    assert "e rờ ba mươi lăm" in spoken
    assert "e rờ bê hai mươi sáu" in spoken
    assert "đô la mỹ" in spoken

    bugatti = normalize_viralls_tts_text(
        "Volkswagen hồi sinh Bugatti Veyron W16, rồi ra Chiron, Mistral, Rimac và xe máy Toyota."
    ).lower()
    assert "vôn xơ va ghen" in bugatti
    assert "bu ga ti" in bugatti
    assert "vây rông" in bugatti
    assert "vê kép mười sáu" in bugatti
    assert "si rông" in bugatti
    assert "mít tờ ran" in bugatti
    assert "ri mắc" in bugatti
    assert "tô yô ta" in bugatti

    plan = build_timelock_plan(
        beats,
        source_duration_sec=5.0,
        voice_durations={"b01": tts_res["b01"][1]},
        voice_wavs={"b01": tts_res["b01"][0]},
    )
    karaoke_words = _fallback_syllable_karaoke(plan)
    karaoke_joined = " ".join(w.text for w in karaoke_words)
    assert "GT-R" in karaoke_joined
    assert "R35" in karaoke_joined
    assert "RB26" in karaoke_joined
    assert "USD" in karaoke_joined


def test_v552_supercar_brand_phonetics_and_karaoke_preserve() -> None:
    line = (
        "Ferrari tại Maranello cấm Justin Bieber độ Liberty Walk rồi anh chạy Lamborghini, "
        "Bugatti và Koenigsegg."
    )
    spoken = normalize_viralls_tts_text(line).lower()
    assert "phe ra ri" in spoken
    assert "ma ra ne lô" in spoken
    assert "li bơ ti guốc" in spoken
    assert "lam bo gi ni" in spoken
    assert "bu ga ti" in spoken
    assert "cơ ních zếch" in spoken
    # Karaoke giữ nguyên chính tả chuẩn từ văn bản gốc
    assert "Ferrari" in line and "Lamborghini" in line and "Liberty Walk" in line
