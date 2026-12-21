"""Unit tests offline cho Q3A StickV: TTS, cấm biển báo Flux, stat_badge & Silence Drop."""

from __future__ import annotations

import json
import wave
from pathlib import Path
from unittest.mock import patch

import httpx
import numpy as np
import pytest
from PIL import Image

from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.image_gen.cloudflare_flux import (
    CORE_NEGATIVE_DIRECTIVE,
    STICKV_STYLE_ANCHOR,
    STYLE_ANCHOR,
    build_styled_prompt,
    generate_scene_image,
)
from hbt.shared.online_sources.reference_images import (
    NO_TEXT_ILLUSTRATION_DIRECTIVE,
    sanitize_editorial_flux_prompt,
)
from hbt.stickv.audio import (
    BeatTimelineEntry,
    _beat_tts_cache_sig,
    _build_bgm_silence_drop_filter,
    _compute_timing_cache_key,
    _parse_stickv_voice_tokens,
    _strip_tts_markup_for_display,
    compute_stickv_twist_duck_windows,
    format_stickv_tts_text,
    mix_stickv_audio,
    synth_stickv_beats_audio,
)
from hbt.stickv.beat_cache import BEAT_CACHE_SCHEMA_VERSION
from hbt.stickv.llm import assign_stickv_stat_badges
from hbt.stickv.models import StickvBeat
from hbt.stickv.stage import (
    _compute_visual_first_rects,
    _draw_visual_first_board,
    compute_stat_badge_rect,
    resolve_stage_palette,
)


def _write_tone_wav(dest: Path, dur_s: float = 1.0, sr: int = 48000, ch: int = 2) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    n = max(1, int(round(dur_s * sr)))
    t = np.linspace(0.0, dur_s, n, endpoint=False, dtype=np.float32)
    wave_f = 0.2 * np.sin(2.0 * np.pi * 440.0 * t)
    if ch > 1:
        wave_f = np.repeat(wave_f[:, None], ch, axis=1)
    pcm = np.clip(np.round(wave_f * 32767.0), -32768, 32767).astype(np.int16)
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(ch)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


class _FakeVoiceProvider:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def status(self):
        from types import SimpleNamespace

        return SimpleNamespace(ok=True, note="mock")

    def list_voices(self):
        from types import SimpleNamespace

        return [SimpleNamespace(id="Thanh Bình")]

    def synthesize_many(self, items) -> None:
        for it in items:
            self.calls.append(it.text)
            write_fallback_speech_wav_atomic(it.out, it.text, sample_rate=24000, audible=True)


def test_format_stickv_tts_text_respects_manual_braces_and_pipe() -> None:
    raw = "100{một trăm} người | đi qua sa mạc Nevada và Area 51."
    spoken = format_stickv_tts_text(raw)
    assert "một trăm" in spoken
    assert "100" not in spoken
    assert "|" not in spoken
    assert "nê va đa" in spoken.lower()
    assert "khu vực năm mươi mốt" in spoken.lower()

    disp = _strip_tts_markup_for_display(raw)
    assert disp == "100 người đi qua sa mạc Nevada và Area 51."
    assert "nê va đa" not in disp.lower()
    assert "{" not in disp and "}" not in disp and "|" not in disp


def test_parse_stickv_voice_tokens_keeps_display_and_phonetic_syl() -> None:
    toks = _parse_stickv_voice_tokens("Bầu trời Nevada? Có 4.500 người và Herodotus.")
    disps = [t["disp"] for t in toks]
    assert "Nevada?" in disps
    assert "4.500" in disps
    assert "Herodotus." in disps
    nev_tok = next(t for t in toks if t["disp"] == "Nevada?")
    assert nev_tok["syl"] == ["ne", "va", "da"]
    her_tok = next(t for t in toks if t["disp"] == "Herodotus.")
    assert "he" in her_tok["syl"] and "tut" in her_tok["syl"]


def test_synth_stickv_beats_audio_sends_normalized_tts_and_keeps_display_sidecar(
    tmp_path: Path,
) -> None:
    vp = _FakeVoiceProvider()
    beat = StickvBeat(
        id="b006",
        narration="Vệt sáng bí ẩn trên bầu trời sa mạc Nevada?",
    )
    out = synth_stickv_beats_audio(
        [beat],
        tmp_path / "audio",
        voice_provider=vp,
        voice_id="Thanh Bình",
    )
    assert len(out) == 1
    assert any("nê va đa" in txt.lower() for txt in vp.calls)
    segs = json.loads((tmp_path / "audio" / "b006.segments.json").read_text(encoding="utf-8"))
    assert "Nevada?" in segs[0]["text"]
    assert "nê va đa" not in segs[0]["text"].lower()

    # Cache sig phải đổi khi salt/văn bản phát âm đổi
    s1 = _beat_tts_cache_sig(
        narration="Nevada", voice_id="Thanh Bình", scale=1.0, lead_s=0.04, gap_s=0.2, tail_s=0.24
    )
    s2 = _beat_tts_cache_sig(
        narration="Herodotus",
        voice_id="Thanh Bình",
        scale=1.0,
        lead_s=0.04,
        gap_s=0.2,
        tail_s=0.24,
    )
    assert s1 != s2
    k_rms = _compute_timing_cache_key(tmp_path / "missing.wav", [beat], None, -0.025)
    assert len(k_rms) == 64


def test_flux_stickv_bans_signs_and_keeps_hbt_core_untouched(tmp_path: Path) -> None:
    for banned in (
        "no signs",
        "no warning boards",
        "no street signs",
        "no banners",
        "no document lettering",
        "no corner star",
        "no sparkle emblem",
        "no watermark",
    ):
        assert banned in STICKV_STYLE_ANCHOR.lower()
        assert banned in NO_TEXT_ILLUSTRATION_DIRECTIVE.lower()

    b004_raw = (
        "Area 51 border — A metal warning sign on a wire fence in the middle of a vast desert, "
        "ominous atmosphere, 2D art, no text, no labels, no arrows, no watermark"
    )
    b004_clean = sanitize_editorial_flux_prompt(b004_raw, entity="Area 51 border")
    assert "warning sign" not in b004_clean.lower()
    assert "barbed wire security fence" in b004_clean.lower()
    assert "no warning boards" in b004_clean.lower()
    assert "no corner star" in b004_clean.lower()

    b003_raw = (
        "CIA declassified documents — A stack of official documents with red top secret stamps "
        "on a wooden desk, editorial 2D illustration"
    )
    b003_clean = sanitize_editorial_flux_prompt(b003_raw, entity="CIA declassified documents")
    assert "top secret stamp" not in b003_clean.lower()
    assert "wax seal" in b003_clean.lower()

    # HBT Core caller giữ nguyên 100%
    core_prompt = build_styled_prompt("Ancient Babylon garden", style_directive="warm terracotta")
    assert core_prompt.startswith(STYLE_ANCHOR)
    assert CORE_NEGATIVE_DIRECTIVE in core_prompt
    assert "no warning boards" not in STYLE_ANCHOR.lower()

    seen_prompts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_prompts.append(request.content.decode("utf-8", errors="ignore"))
        img = Image.new("RGB", (64, 64), (200, 120, 80))
        import io

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return httpx.Response(200, content=buf.getvalue(), headers={"content-type": "image/png"})

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        generate_scene_image(
            "Ancient pyramid at sunrise",
            tmp_path / "core_scene.png",
            account_id="acc",
            api_token="tok",
            client=client,
        )
    assert any(STYLE_ANCHOR in p for p in seen_prompts)


def test_stat_badge_assignment_caps_spacing_and_layout() -> None:
    assert BEAT_CACHE_SCHEMA_VERSION == "visual_first_v5_stat_badge"

    beats = [
        StickvBeat(
            id="b001", narration="Mở đầu có 51 năm bí ẩn", board_title="Bí ẩn 51", sfx_tag="whoosh"
        ),
        StickvBeat(
            id="b002",
            narration="Máy bay gián điệp cũ.",
            board_title="Máy bay U-2",
            sfx_tag="pop",
        ),
        StickvBeat(
            id="b003",
            narration="Hồ sơ bị giữ kín.",
            board_title="Tài liệu mật",
            sfx_tag="none",
        ),
        StickvBeat(
            id="b004",
            narration="Hàng rào nghiêm ngặt cấm xâm nhập.",
            board_title="Hàng rào cấm nghiêm ngặt",
            pose="shock_hands_up",
            sfx_tag="vine_boom",
        ),
        StickvBeat(
            id="b005",
            narration="Khu vực 51 nằm ở Nevada.",
            board_title="Vùng sa mạc",
            emotion="shock",
        ),
        StickvBeat(
            id="b006",
            narration="Thử nghiệm vũ khí tối mật suốt 50 năm.",
            board_title="Bí mật 50 năm",
            pose="point_up",
            sfx_tag="ding",
        ),
        StickvBeat(
            id="b007",
            narration="Hãy để lại bình luận phía dưới video nhé.",
            board_title="Chia sẻ ý kiến",
            sfx_tag="ding",
        ),
    ]
    out = assign_stickv_stat_badges(beats, max_badges=2)
    badged = [(i, b.id, b.stat_badge) for i, b in enumerate(out) if b.stat_badge]
    assert 1 <= len(badged) <= 2
    assert all(i != 0 and i != len(out) - 1 for i, _, _ in badged)
    assert all(len(lbl or "") <= 16 and lbl == lbl.upper() for _, _, lbl in badged)
    if len(badged) == 2:
        assert abs(badged[1][0] - badged[0][0]) >= 2

    # Pydantic model bỏ nhãn dài quá 16 ký tự thay vì cắt cụt giữa từ
    too_long = StickvBeat(id="bx", narration="Test", stat_badge="CHUỖI NHÃN QUÁ DÀI HƠN 16")
    assert too_long.stat_badge is None

    # Layout stat_badge nằm gọn trong inner rect và không chạm khung tiêu đề
    box = (60, 260, 1020, 1140)
    rects = _compute_visual_first_rects(box)
    brect = compute_stat_badge_rect(rects["inner"], "HÀNG RÀO CẤM")
    assert brect[0] >= rects["inner"][0] + 16
    assert brect[1] >= rects["inner"][1] + 16
    assert brect[2] <= rects["inner"][2] - 16
    assert brect[1] > rects["head"][3]

    canvas = Image.new("RGBA", (1080, 1920), (245, 240, 230, 255))
    photo = Image.new("RGB", (800, 500), (40, 80, 120))
    _draw_visual_first_board(
        canvas,
        out[3],
        box,
        resolve_stage_palette("paper_classic", "cream"),
        photo_img=photo,
    )
    arr = np.asarray(canvas)
    # Góc trên-trái pill đỏ #D9232E có mặt trong ảnh
    crop = arr[brect[1] : brect[3], brect[0] : brect[2], :3]
    red_pixels = np.sum((crop[:, :, 0] > 180) & (crop[:, :, 1] < 80) & (crop[:, :, 2] < 80))
    assert red_pixels > 200


def test_twist_silence_drop_windows_and_filtergraph(tmp_path: Path) -> None:
    beats = [
        StickvBeat(id="b001", narration="Hook", sfx_tag="vine_boom", stat_badge="BỎ QUA"),
        StickvBeat(id="b002", narration="Setup", sfx_tag="pop"),
        StickvBeat(
            id="b003",
            narration="Twist 1",
            sfx_tag="vine_boom",
            pose="shock_hands_up",
            stat_badge="HÀNG RÀO CẤM",
        ),
        StickvBeat(id="b004", narration="Next", sfx_tag="none"),
        StickvBeat(id="b005", narration="Twist 2", emotion="shock", pose="lean_secret"),
        StickvBeat(id="b006", narration="Hãy để lại bình luận nhé.", face_mood="warm_cta"),
    ]
    timeline = [
        BeatTimelineEntry(0, 0.0, 2.0, 0.1, 1.8),
        BeatTimelineEntry(1, 2.0, 4.0, 2.05, 3.8),
        BeatTimelineEntry(2, 4.0, 6.0, 4.05, 5.8),
        BeatTimelineEntry(3, 6.0, 8.0, 6.05, 7.8),
        BeatTimelineEntry(4, 8.0, 10.0, 8.05, 9.8),
        BeatTimelineEntry(5, 10.0, 12.0, 10.05, 11.8),
    ]
    wins = compute_stickv_twist_duck_windows(beats, timeline, drop_duration_s=0.28, max_drops=2)
    assert len(wins) == 2
    assert wins[0] == pytest.approx((3.72, 4.0), abs=1e-3)
    assert wins[1] == pytest.approx((7.72, 8.0), abs=1e-3)
    expr = _build_bgm_silence_drop_filter(wins)
    assert "volume=volume='" in expr
    assert ":eval=frame" in expr
    assert "0.04" in expr

    # Kiểm tra mix_stickv_audio ghi silence_drop_windows & gắn volume envelope vào filtergraph
    lib_dir = tmp_path / "lib"
    (lib_dir / "music").mkdir(parents=True)
    _write_tone_wav(lib_dir / "music" / "science_test.wav", dur_s=14.0, sr=48000, ch=2)
    master = tmp_path / "master.wav"
    _write_tone_wav(master, dur_s=12.0, sr=48000, ch=1)

    seen_scripts: list[str] = []

    def _fake_ffmpeg(cmd, *args, **kwargs):
        for i, arg in enumerate(cmd):
            if "filter_complex" in str(arg) and i + 1 < len(cmd):
                sp = Path(cmd[i + 1])
                if sp.is_file():
                    seen_scripts.append(sp.read_text(encoding="utf-8"))
        Path(cmd[-1]).write_bytes(b"FAKE")

    lufs_box: dict = {"lufs": None}
    with patch("hbt.stickv.audio.run_ffmpeg", side_effect=_fake_ffmpeg):
        mix_stickv_audio(
            beats=beats,
            beat_wavs=[(master, 2.0) for _ in beats],
            topic="science",
            library_dir=lib_dir,
            assets_dir=tmp_path / "assets",
            out_wav=tmp_path / "out.wav",
            music_mood="curious_science",
            workspace_dir=tmp_path / "ws",
            voice_full_wav=master,
            beat_timeline=timeline,
            lufs_out=lufs_box,
        )
    assert lufs_box["silence_drop_windows"] == [[3.72, 4.0], [7.72, 8.0]]
    assert seen_scripts and "eval=frame" in seen_scripts[0]
    assert "0.04" in seen_scripts[0]
