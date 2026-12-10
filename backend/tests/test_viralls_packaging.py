"""Unit test cho Packaging Viralls: sharpness selection, 6 ảnh bìa 9:16+3:2 & Publish Kit."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from hbt.config import BRAND_DIR
from hbt.postv.voice import SynthItem, VoiceInfo, VoiceStatus
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.shared.thumbnail_pro import (
    COVER_9X16_SIZE,
    RED_SPOTLIGHT_MIN_LABEL_GAP_PX,
    THUMBNAIL_PRESETS,
    VIRALLS_3X2_SIZE,
)
from hbt.viralls.models import (
    SourceMeta,
    ThumbnailConfig,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.packaging import (
    compute_laplacian_sharpness,
    generate_viralls_publish_kit,
    generate_viralls_thumbnails,
    select_sharpest_frame_from_images,
)
from hbt.viralls.pipeline import render_viralls
from hbt.viralls.storage import save_viralls_project


class _MockVoiceProvider:
    def status(self) -> VoiceStatus:
        return VoiceStatus(True, True)

    def list_voices(self) -> list[VoiceInfo]:
        return [VoiceInfo(id="Adam bựa", label="Adam bựa")]

    def synthesize(self, text: str, voice_id: str) -> bytes:
        _ = text, voice_id
        return b""

    def synthesize_many(self, items: Sequence[SynthItem], on_item=None) -> None:
        _ = on_item
        for item in items:
            write_fallback_speech_wav_atomic(item.out, item.text, sample_rate=24000, audible=True)


def _make_synthetic_av_clip(out_mp4: Path, duration_s: float = 2.0) -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=360x640:rate=30:duration={duration_s:.1f}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={duration_s:.1f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(out_mp4),
        ],
        timeout=30.0,
    )


def test_select_sharpest_frame_beats_blurred_and_dark() -> None:
    dark = Image.new("RGB", (320, 480), (4, 4, 4))
    sharp = Image.new("RGB", (320, 480), (30, 40, 60))
    d = ImageDraw.Draw(sharp)
    for x in range(20, 300, 20):
        d.rectangle((x, 40, x + 8, 440), fill=(245, 220, 80))
    blurred = sharp.filter(ImageFilter.GaussianBlur(radius=6))

    try:
        assert compute_laplacian_sharpness(dark) == 0.0
        s_sharp = compute_laplacian_sharpness(sharp)
        s_blur = compute_laplacian_sharpness(blurred)
        assert s_sharp > s_blur * 3.0

        best_t, winner, scores = select_sharpest_frame_from_images(
            [(0.5, dark), (1.0, blurred), (1.5, sharp)]
        )
        assert best_t == 1.5
        assert winner is sharp
        assert len(scores) == 3
    finally:
        dark.close()
        sharp.close()
        blurred.close()


def test_generate_viralls_thumbnails_all_presets_and_3x2_clearance(tmp_path: Path) -> None:
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_av_clip(clip, duration_s=2.0)

    proj = VirallsProject(
        slug="thumb-test",
        source=SourceMeta(
            url="https://youtube.com/shorts/demo",
            duration_sec=2.0,
            channel_handle="@demo",
        ),
        style=VirallsStyle(
            headline_text="SỰ THẬT CHIẾC GỖ LẠ",
            credit_label="Credit: @demo",
        ),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=0.0,
                src_end=1.0,
                voice="Câu mở đầu.",
                impact_fx="freeze_red_callout",
                focus_xy=(0.5, 0.08),  # ép cực sát mép trên để kiểm chứng không đụng nhãn trên
            ),
            VirallsBeat(
                id="b02",
                beat_role="payoff",
                intensity=3,
                src_start=1.0,
                src_end=2.0,
                voice="Kết thúc.",
                focus_xy=(0.5, 0.5),
            ),
        ],
        thumbnail=ThumbnailConfig(
            preset="red_spotlight",
            hook_text="CÂY ĐÁNH RĂNG?",
            hero_beat_id="b01",
            focus_xy=(0.5, 0.08),
        ),
    )

    out_dir = tmp_path / "renders"
    res = generate_viralls_thumbnails(
        proj,
        clip,
        out_dir,
        build_dir=tmp_path / "build",
        brand_dir=BRAND_DIR,
        all_presets=True,
    )
    assert res["hero_frame"].is_file()
    assert res["hero_beat_id"] == "b01"
    assert len(res["presets"]) == 3

    for preset_name in THUMBNAIL_PRESETS:
        p_res = res["presets"][preset_name]
        assert p_res.cover_9x16.is_file()
        assert p_res.youtube_3x2.is_file()
        with Image.open(p_res.cover_9x16) as im9:
            assert im9.size == COVER_9X16_SIZE
            assert float(np.asarray(im9).mean()) > 10.0
        with Image.open(p_res.youtube_3x2) as im3:
            assert im3.size == VIRALLS_3X2_SIZE
            assert float(np.asarray(im3).mean()) > 10.0

    red_res = res["presets"]["red_spotlight"]
    assert red_res.label_gap_px_3x2 is not None
    assert red_res.label_gap_px_3x2 >= RED_SPOTLIGHT_MIN_LABEL_GAP_PX
    assert red_res.circle_bbox_3x2[3] <= red_res.text_bbox_3x2[1]


def test_generate_viralls_publish_kit_offline_and_gemini_mock(tmp_path: Path) -> None:
    proj = VirallsProject(
        slug="kit-test",
        source=SourceMeta(
            url="https://www.youtube.com/watch?v=haMsryafUBQ",
            platform="youtube",
            channel_name="Bản Tin Meo Meo",
            channel_handle="@BảnTinMeoMeo",
            original_title="Anh Chàng Này Đang Làm Gì Với Cái Cây",
            duration_sec=23.7,
        ),
        style=VirallsStyle(
            headline_text="BÍ MẬT ĐẰNG SAU CÂY GỖ LẠ",
            credit_label="Credit: @BảnTinMeoMeo",
        ),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=2.1,
                src_end=4.6,
                voice="Bạn nghĩ anh ta đang mài sạch răng ư? Bạn hoàn toàn sai rồi!",
            )
        ],
        thumbnail=ThumbnailConfig(hook_text="CÂY ĐÁNH RĂNG?", hero_beat_id="b01"),
    )

    off_res = generate_viralls_publish_kit(proj, tmp_path / "off", use_llm=False)
    off_txt = off_res["publish_txt"].read_text(encoding="utf-8")
    assert "Credit: @BảnTinMeoMeo" in off_txt
    assert "https://www.youtube.com/watch?v=haMsryafUBQ" in off_txt
    assert "References:" in off_txt
    assert len(off_res["publish_kit"]["titles"]) == 3

    def handler(req: httpx.Request) -> httpx.Response:
        assert "gemini-3.1-flash-lite:generateContent" in str(req.url)
        payload = {
            "titles": [
                "Tưởng đang cắn vỏ cây, sự thật đằng sau khiến ai cũng bất ngờ",
                "Tại sao người xưa nhai que gỗ này thay bàn chải đánh răng?",
                "Bí mật cây Miswak làm sạch răng tự nhiên suốt hàng thế kỷ",
            ],
            "description": (
                "Cận cảnh que gỗ Miswak giúp làm sạch răng và khử mùi tự nhiên cực ấn tượng. "
                "Theo dõi Hay Biết Tuốt Viralls để xem thêm nhiều điều lạ mỗi ngày!"
            ),
            "hashtags": ["#miswak", "#suthatthuvi", "#khampha", "#haybiettuot", "#shorts"],
            "pinned_comment": "Bạn có dám thử đánh răng bằng que gỗ này 1 tuần không?",
            "thumbnail_hook": "CÂY ĐÁNH RĂNG?",
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
        )

    ai_res = generate_viralls_publish_kit(
        proj,
        tmp_path / "ai",
        use_llm=True,
        api_key="AIzaSyTestVirallsPublishKit1234567890",
        transport=httpx.MockTransport(handler),
    )
    assert ai_res["publish_kit"]["source"] == "gemini"
    assert len({t.lower() for t in ai_res["publish_kit"]["titles"]}) == 3
    ai_txt = ai_res["publish_txt"].read_text(encoding="utf-8")
    assert "Credit: @BảnTinMeoMeo" in ai_txt
    assert "https://www.youtube.com/watch?v=haMsryafUBQ" in ai_txt


def test_render_viralls_final_writes_packaging_before_cleanup(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    lib.mkdir(parents=True, exist_ok=True)
    pdir = ws / "viralls" / "pkg-render"
    src_mp4 = pdir / "build" / "source.mp4"
    _make_synthetic_av_clip(src_mp4, duration_s=1.8)

    proj = VirallsProject(
        slug="pkg-render",
        source=SourceMeta(
            url="https://youtube.com/shorts/pkg",
            duration_sec=1.8,
            channel_handle="@pkgdemo",
            auto_cleanup_source=True,
        ),
        style=VirallsStyle(
            headline_text="KIỂM TRA PACKAGING",
            credit_label="Credit: @pkgdemo",
            include_outro=False,
        ),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=0.0,
                src_end=0.9,
                voice="Thử ngay.",
                impact_fx="freeze_red_callout",
                callout_text="ĐÂY",
                focus_xy=(0.5, 0.4),
            ),
            VirallsBeat(
                id="b02",
                beat_role="payoff",
                intensity=3,
                src_start=0.9,
                src_end=1.8,
                voice="Xong rồi.",
                focus_xy=(0.5, 0.5),
            ),
        ],
        thumbnail=ThumbnailConfig(
            preset="red_spotlight",
            hook_text="THỬ NGAY THÔI",
            hero_beat_id="b01",
            focus_xy=(0.5, 0.4),
        ),
    )
    save_viralls_project(ws, proj)

    res = render_viralls(
        proj,
        pdir,
        mode="final",
        voice_provider=_MockVoiceProvider(),
        library_dir=lib,
        workspace_dir=ws,
        require_whisper=False,
        generate_packaging=True,
    )
    assert res.source_cleaned is True
    assert not src_mp4.exists()
    assert res.cover_9x16_path is not None and res.cover_9x16_path.is_file()
    assert res.youtube_3x2_path is not None and res.youtube_3x2_path.is_file()
    assert res.publish_txt_path is not None and res.publish_txt_path.is_file()
    assert res.publish_kit_path is not None and res.publish_kit_path.is_file()
    assert "@pkgdemo" in res.publish_txt_path.read_text(encoding="utf-8")
