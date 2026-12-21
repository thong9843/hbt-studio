"""Unit tests Wave Q2 cho HBT Core (`GD1-HBT`) — 100% offline/mock, không gọi mạng."""

from __future__ import annotations

import json
import wave
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw

from hbt.core.audio import (
    SOFT_TRANSITION_SFX_VOLUME,
    plan_soft_transition_cues,
    resolve_soft_transition_sfx,
)
from hbt.core.hbt_voice import spoken_chunks
from hbt.core.models import HbtCoreSegment, SegmentVoiceTiming
from hbt.core.render import (
    CoreImageItemSpec,
    _align_core_karaoke_phrases,
    _parse_core_voice_tokens,
    build_episode_style_directive,
    generate_core_scene_images,
    layout_cream_card_lines,
)
from hbt.core.voice import _segment_hash, spoken_text_for_segment
from hbt.pipeline.visual import font
from hbt.shared.image_gen.cloudflare_flux import (
    STICKV_STYLE_ANCHOR,
    STYLE_ANCHOR,
    build_styled_prompt,
    generate_illustration_image,
)


def _make_wav(path: Path, *, dur_s: float = 0.4, sr: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x10\x00" * int(round(dur_s * sr)))
    return path


def _png_bytes(size: tuple[int, int] = (768, 1344)) -> bytes:
    import io

    buf = io.BytesIO()
    im = Image.new("RGB", size, (45, 70, 95))
    try:
        im.save(buf, format="PNG")
    finally:
        im.close()
    return buf.getvalue()


def test_q2_core_tts_pronunciation_and_karaoke_display_preserved() -> None:
    raw = (
        "Sử gia Herodotus | tả Babylon và thành Nineveh, "
        "cũng như Kheops cách đây 4.500 năm, cao 100{một trăm} mét."
    )
    spoken = spoken_text_for_segment(raw)
    assert "hê rô đô tút" in spoken
    assert "ba bi lon" in spoken
    assert "ni nơ ve" in spoken
    assert "khê ốp" in spoken
    assert "bốn nghìn năm trăm" in spoken
    assert "một trăm" in spoken
    assert "Herodotus" not in spoken
    assert "Nineveh" not in spoken

    chunks = spoken_chunks(raw)
    assert len(chunks) == 2
    assert "hê rô đô tút" in chunks[0]
    assert "ni nơ ve" in chunks[1]
    assert "một trăm" in chunks[1]

    # Cache hash thay đổi khi phát âm thay đổi
    assert _segment_hash("adam_bua", spoken) != _segment_hash("adam_bua", raw)

    # Whisper/Karaoke tokens giữ nguyên chữ hiển thị gốc đẹp, chỉ Việt hóa `.syl`
    tokens = _parse_core_voice_tokens(raw)
    disp_words = [t["disp"] for t in tokens]
    assert "Herodotus" in disp_words
    assert "Nineveh," in disp_words
    assert "Kheops" in disp_words
    assert "4.500" in disp_words
    assert "100" in disp_words

    hero_tok = next(t for t in tokens if t["disp"] == "Herodotus")
    assert hero_tok["syl"] == ["he", "ro", "do", "tut"]
    nin_tok = next(t for t in tokens if t["disp"] == "Nineveh,")
    assert nin_tok["syl"] == ["ni", "no", "ve"]
    custom_tok = next(t for t in tokens if t["disp"] == "100")
    assert custom_tok["syl"] == ["mot", "tram"]

    phrases, src = _align_core_karaoke_phrases(
        [HbtCoreSegment(order=1, text=raw)],
        timings=[
            SegmentVoiceTiming(
                order=1,
                text=raw,
                voice_id="adam_bua",
                wav_path="",
                start_us=0,
                end_us=4_000_000,
                duration_us=4_000_000,
                start_s=0.0,
                end_s=4.0,
                duration_s=4.0,
            )
        ],
    )
    assert src == "rms_syllable"
    joined_karaoke = " ".join(" ".join(p.words) for p in phrases)
    assert "Herodotus" in joined_karaoke
    assert "Nineveh" in joined_karaoke
    assert "hê rô đô tút" not in joined_karaoke
    assert "ni nơ ve" not in joined_karaoke


def test_q2_cream_card_keeps_number_unit_together() -> None:
    sample_cases = [
        ("Kim tự tháp Kheops Cao 146 m khoảng 2,3 triệu khối đá", ("146 m", "2,3 triệu")),
        ("Ngọn núi đá dựng hơn 4.500 năm trước trên sa mạc", ("4.500 năm",)),
        ("Tỷ lệ bảo toàn hình dáng ban đầu tới 100 % kỳ lạ", ("100 %",)),
        ("Cơn gió quật mạnh vận tốc 200 km/h suốt đêm", ("200 km/h",)),
        ("Công trình cao nhất thế giới suốt ~3.800 NĂM", ("~3.800 NĂM",)),
    ]
    scratch = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    try:
        draw = ImageDraw.Draw(scratch)
        for text, required_pairs in sample_cases:
            lines, eff_sz = layout_cream_card_lines(text, max_text_width=888, start_size=62)
            assert 1 <= len(lines) <= 3
            assert 36 <= eff_sz <= 62
            fnt = font("ExtraBold" if eff_sz >= 70 else "Bold", eff_sz)
            for ln in lines:
                assert "\u00a0" not in ln
                assert draw.textlength(ln, font=fnt) <= 888
            for pair in required_pairs:
                assert any(pair in ln for ln in lines), f"{pair!r} bị tách dòng trong {lines}"
    finally:
        scratch.close()


def test_q2_episode_style_directive_and_stickv_unchanged(tmp_path: Path, monkeypatch: Any) -> None:
    episode_style = build_episode_style_directive("history", "Vì sao không ai tìm thấy Babylon?")
    assert "no corner star" in episode_style
    assert "no sparkle emblem" in episode_style
    assert "no watermark" in episode_style
    assert episode_style == build_episode_style_directive(
        "history", "Vì sao không ai tìm thấy Babylon?"
    )

    prompts = [
        build_styled_prompt(
            f"Ancient Babylon garden terrace scene {i}", style_directive=episode_style
        )
        for i in range(1, 11)
    ]
    assert all(p.startswith(STYLE_ANCHOR) for p in prompts)
    assert all(episode_style in p for p in prompts)

    captured_bodies: list[bytes] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(request.content)
        return httpx.Response(200, content=_png_bytes(), headers={"content-type": "image/png"})

    import hbt.shared.image_gen.cloudflare_flux as cf_mod

    class _PatchedClient(httpx.Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", httpx.MockTransport(_handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(cf_mod.httpx, "Client", _PatchedClient)
    res = generate_core_scene_images(
        [
            CoreImageItemSpec(prompt="Babylon terrace vista", fallback_context="S1"),
            CoreImageItemSpec(prompt="Tigris river irrigation", fallback_context="S2"),
            CoreImageItemSpec(prompt="Stone relief carvings", fallback_context="S3"),
        ],
        project_dir=tmp_path / "core_proj",
        account_id="acc",
        api_token="tok",
        model="flux",
        seed=99,
        style_directive=episode_style,
    )
    assert res.generated == 3
    assert len(captured_bodies) == 3
    for body in captured_bodies:
        assert b"Uniform character proportions" in body
        assert b"no corner star" in body
        assert b'name="input_image_0"' not in body  # use_style_ref=False mặc định

    # Đảm bảo StickV caller (generate_illustration_image + STICKV_STYLE_ANCHOR) giữ nguyên 100%
    stickv_bodies: list[bytes] = []

    def _stickv_handler(request: httpx.Request) -> httpx.Response:
        stickv_bodies.append(request.content)
        return httpx.Response(
            200, content=_png_bytes((768, 512)), headers={"content-type": "image/png"}
        )

    client_sv = httpx.Client(transport=httpx.MockTransport(_stickv_handler))
    try:
        out_sv = generate_illustration_image(
            "Simple compass on desk",
            tmp_path / "stickv_illus.png",
            account_id="acc",
            api_token="tok",
            client=client_sv,
        )
    finally:
        client_sv.close()
    assert out_sv.is_file()
    payload = json.loads(stickv_bodies[0].decode("utf-8"))
    assert payload["prompt"].startswith(STICKV_STYLE_ANCHOR)
    assert "Uniform character proportions" not in payload["prompt"]


def test_q2_soft_transition_cues_plan_and_safety(tmp_path: Path) -> None:
    empty_lib = tmp_path / "empty_lib"
    empty_lib.mkdir()
    assert resolve_soft_transition_sfx(empty_lib) is None
    assert (
        plan_soft_transition_cues(
            [HbtCoreSegment(order=1, text="A"), HbtCoreSegment(order=2, text="B")],
            [0.0, 2.5],
            ["hook", "explain"],
            empty_lib,
        )
        == []
    )

    lib_dir = tmp_path / "lib"
    whoosh_wav = _make_wav(lib_dir / "sfx" / "soft_whoosh.wav")
    _make_wav(lib_dir / "sfx" / "boom_impact.wav")
    (lib_dir / "sfx" / "index.json").write_text(
        json.dumps(
            [
                {
                    "file": "soft_whoosh.wav",
                    "title": "Whoosh clean",
                    "moods": ["whoosh"],
                    "tags": [],
                },
                {"file": "boom_impact.wav", "title": "Heavy hit", "moods": ["hit"], "tags": []},
            ]
        ),
        encoding="utf-8",
    )

    assert resolve_soft_transition_sfx(lib_dir) == whoosh_wav

    segs = [
        HbtCoreSegment(order=1, text="Hook", sfx="whoosh"),
        HbtCoreSegment(order=2, text="Giải thích 1", sfx="whoosh"),
        HbtCoreSegment(order=3, text="Giải thích 2", sfx="whoosh"),
        HbtCoreSegment(order=4, text="Twist bất ngờ", punch=True, sfx="impact"),
        HbtCoreSegment(order=5, text="Giải thích tiếp", sfx="whoosh"),
        HbtCoreSegment(order=6, text="Bình luận nhé", sfx="whoosh"),
    ]
    starts = [0.0, 3.0, 6.0, 9.0, 12.0, 15.0]
    roles = ["hook", "explain", "explain", "punch", "explain", "cta"]

    cues = plan_soft_transition_cues(
        segs,
        starts,
        roles,
        lib_dir,
        punch_or_sfx_indices={0, 3},
    )
    cue_indices = [c["scene_index"] for c in cues]
    assert 0 not in cue_indices
    assert 3 not in cue_indices  # tuyệt đối không chồng lên cảnh punch
    assert 1 in cue_indices  # vào hồi explain
    assert 5 in cue_indices  # chuyển hồi CTA cuối
    assert all(0.10 <= c["volume"] <= 0.12 for c in cues)
    assert all(c["volume"] == SOFT_TRANSITION_SFX_VOLUME for c in cues)
    assert all(c["sfx_file"] == whoosh_wav for c in cues)
