"""Unit & Smoke test Tầng 4 Compositor (LayoutSpec 540px, BackdropBaker, KaraokeCache)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import probe_media_info
from hbt.viralls.compositor.backdrop_baker import bake_static_backdrop
from hbt.viralls.compositor.karaoke_cache import KaraokePillCache
from hbt.viralls.compositor.layout_spec import compute_layout_spec
from hbt.viralls.compositor.stream_renderer import (
    _affine_crop_stage_rgb,
    _extract_static_shot_image,
    _motion_params,
)
from hbt.viralls.compositor.transitions import (
    apply_stage_transition,
    cubic_ease_in_out,
    transition_frame_count,
)
from hbt.viralls.contracts import KaraokePhrase, KaraokeWord
from hbt.viralls.models import ShotInfo, SourceMeta, VirallsBeat, VirallsProject, VirallsStyle
from hbt.viralls.pipeline import render_viralls


class _DummyVoiceProvider:
    def status(self):
        return type("Status", (), {"ok": False, "has_ffmpeg": True})()

    def list_voices(self) -> list:
        return [type("Voice", (), {"id": "adam_bua", "label": "Adam bựa"})()]


def _make_source_mp4(path: Path, *, width: int = 640, height: int = 360, dur: float = 2.5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-threads",
            "2",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate=15:duration={dur:.1f}",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r=44100:cl=stereo:d={dur:.1f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


def test_layout_spec_540_and_karaoke_pill_centering() -> None:
    lay = compute_layout_spec(
        width=1080, height=1920, frame_layout="headline_frame", src_aspect=16 / 9
    )
    assert lay.center_x == 540
    assert lay.text_left == 160
    assert lay.text_right == 920
    assert lay.text_max_w == 760
    assert lay.headline_center_x == 540
    assert lay.karaoke_center_x == 540
    assert lay.has_headline is True

    lay_vert = compute_layout_spec(
        width=1080, height=1920, frame_layout="smart_blur", src_aspect=9 / 16
    )
    assert lay_vert.is_full_bleed is True
    assert lay_vert.stage_rect == (0, 0, 1080, 1920)
    assert lay_vert.karaoke_center_x == 540

    kcache = KaraokePillCache(lay)
    phrase = KaraokePhrase(
        phrase_idx=0,
        start_s=0.0,
        end_s=1.0,
        words=(
            KaraokeWord("Ferrari", 0.0, 0.4),
            KaraokeWord("triệu", 0.4, 0.7),
            KaraokeWord("hồi", 0.7, 1.0),
        ),
    )
    pill = kcache.get(phrase, 1)
    cx = pill.px + pill.pw / 2.0
    assert abs(cx - 540.0) <= 1.0
    assert pill.px >= lay.text_left
    assert pill.px + pill.pw <= lay.text_right


def test_backdrop_baker_and_end_to_end_render_smoke(tmp_path: Path) -> None:
    lay = compute_layout_spec(
        width=540, height=960, frame_layout="headline_frame", src_aspect=16 / 9
    )
    style = VirallsStyle(
        headline_text="SỰ THẬT FERRARI 458", narrative_mode="truth_decode", include_outro=False
    )
    bd = bake_static_backdrop(style, lay, brand_dir=tmp_path / "no_brand", topic_text="Ferrari")
    assert bd.backdrop_rgb.shape == (960, 540, 3)

    pdir = tmp_path / "workspace" / "viralls" / "smoke"
    src = _make_source_mp4(pdir / "build" / "source.mp4", width=640, height=360, dur=3.0)
    assert src.is_file()
    import numpy as np

    for sample_t in (0.5, 2.99):
        static_im = _extract_static_shot_image(src, sample_t, 320, 180)
        try:
            assert float(np.std(np.asarray(static_im))) > 5.0
        finally:
            static_im.close()
    proj = VirallsProject(
        slug="smoke",
        source=SourceMeta(
            url="https://youtube.com/watch?v=demo",
            duration_sec=3.0,
            auto_cleanup_source=True,
            shots=[
                ShotInfo(shot_id="S01", start=0.0, end=1.5, mid=0.75, visual_cluster_id="C1"),
                ShotInfo(shot_id="S02", start=1.5, end=3.0, mid=2.25, visual_cluster_id="C2"),
            ],
        ),
        style=style,
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                shot_ids=["S01"],
                src_start=0.0,
                src_end=1.5,
                voice="Mở đầu ấn tượng.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="twist_reveal",
                beat_role="twist",
                shot_ids=["S02"],
                src_start=1.5,
                src_end=3.0,
                voice="Sự thật bất ngờ.",
            ),
        ],
    )
    res = render_viralls(
        proj,
        pdir,
        mode="final",
        voice_provider=_DummyVoiceProvider(),
        library_dir=tmp_path / "library",
        models_dir=tmp_path / "models",
        workspace_dir=tmp_path / "workspace",
        brand_dir=tmp_path / "brand",
        allow_online_assets=False,
        generate_packaging=False,
    )
    assert res.output_path.is_file()
    info = probe_media_info(res.output_path)
    assert info.width == 1080 and info.height == 1920
    assert res.layout_spec_summary["center_x"] == 540
    assert res.source_cleaned is True
    assert not src.exists()


def test_affine_subpixel_camera_motion_and_uniform_transitions() -> None:
    import math

    import numpy as np
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (640, 360), (24, 32, 48))
    d = ImageDraw.Draw(im)
    for x in range(0, 640, 40):
        d.rectangle((x, 40, x + 20, 320), fill=(210, 80, 90))
    d.ellipse((240, 100, 400, 260), fill=(246, 200, 95))

    for mstyle in ("smooth_push_in", "smooth_pan_right", "smooth_pull_out", "smooth_pan_left"):
        frames = []
        scales = []
        for cf in range(8):
            ease = 0.5 - 0.5 * math.cos(math.pi * (cf / 7.0))
            sc, px = _motion_params(mstyle, ease, is_static=True)
            scales.append(sc)
            frames.append(
                _affine_crop_stage_rgb(
                    im, stage_w=320, stage_h=180, focus_xy=(0.5, 0.5), scale=sc, pan_x_frac=px
                )
            )
        diffs = [
            float(np.mean(np.abs(frames[i].astype(np.float32) - frames[i - 1].astype(np.float32))))
            for i in range(1, len(frames))
        ]
        assert all(df > 0.05 for df in diffs), f"{mstyle} bị đứng khung: {diffs}"
        if mstyle == "smooth_push_in":
            assert scales == sorted(scales)
        elif mstyle == "smooth_pull_out":
            assert scales == sorted(scales, reverse=True)
    im.close()

    # Kiểm tra transitions.py (Cubic Ease-In-Out 60fps: 14 frame 16:9 / 10 frame 9:16)
    assert cubic_ease_in_out(0.0) == 0.0
    assert cubic_ease_in_out(0.5) == 0.5
    assert cubic_ease_in_out(1.0) == 1.0
    assert transition_frame_count(60, is_full_bleed=False, seg_frames=60) == 14
    assert transition_frame_count(60, is_full_bleed=True, seg_frames=60) == 10

    prev_rgb = np.full((180, 320, 3), 30, dtype=np.uint8)
    cur_rgb = np.full((180, 320, 3), 220, dtype=np.uint8)
    out_16x9 = apply_stage_transition(
        prev_rgb, cur_rgb, frame_idx=6, total_trans_frames=14, is_full_bleed=False
    )
    assert out_16x9.shape == (180, 320, 3)
    assert 40 < float(np.mean(out_16x9)) < 210

    # 9:16 Quick Zoom-Whip: đầu/cuối không nhòe bóng ma (alpha=0 ở frame 0, alpha=1 ở frame cuối)
    first_9x16 = apply_stage_transition(
        prev_rgb, cur_rgb, frame_idx=0, total_trans_frames=10, is_full_bleed=True
    )
    last_9x16 = apply_stage_transition(
        prev_rgb, cur_rgb, frame_idx=9, total_trans_frames=10, is_full_bleed=True
    )
    assert float(np.mean(first_9x16)) < 40.0
    assert float(np.mean(last_9x16)) > 210.0


def test_dynamic_moving_footage_skips_per_frame_affine_crop(tmp_path: Path, monkeypatch) -> None:
    from hbt.viralls.compositor import stream_renderer
    from hbt.viralls.contracts import MediaBeatSpec, MediaPlan, MediaSubClip

    src = _make_source_mp4(tmp_path / "dyn.mp4", width=360, height=640, dur=2.0)
    lay = compute_layout_spec(width=360, height=640, frame_layout="smart_blur", src_aspect=9 / 16)
    style = VirallsStyle(frame_layout="smart_blur", include_outro=False)
    bd = bake_static_backdrop(style, lay, brand_dir=tmp_path / "no_brand", topic_text="Twist")

    calls = [0]
    orig_affine = stream_renderer._affine_crop_stage_rgb

    def spy_affine(*args, **kwargs):
        calls[0] += 1
        return orig_affine(*args, **kwargs)

    monkeypatch.setattr(stream_renderer, "_affine_crop_stage_rgb", spy_affine)
    plan = MediaPlan(
        source_path=src,
        source_width=360,
        source_height=640,
        source_duration_sec=2.0,
        total_duration_sec=1.0,
        locked_source_video_only=True,
        beats=(
            MediaBeatSpec(
                beat_id="b01",
                beat_index=0,
                slot_type="hook_bait",
                beat_role="hook",
                intensity=3,
                timeline_start=0.0,
                timeline_end=1.0,
                duration_sec=1.0,
                voice_dur_sec=0.8,
                visual_source="source_video",
                subclips=(
                    MediaSubClip(
                        visual_source="source_video",
                        shot_id="S01_P1",
                        src_start=0.0,
                        src_end=1.2,
                        speed_factor=1.0,
                        image_path=None,
                        timeline_dur=1.0,
                        motion_style="smooth_push_in",
                        visual_cluster_id="FWD_01",
                        is_static_clip=False,
                    ),
                ),
            ),
        ),
    )
    out_mp4 = tmp_path / "out_dyn.mp4"
    stream_renderer.stream_viralls_video(plan, style, out_mp4, layout=lay, backdrop=bd, fps=15)
    assert out_mp4.is_file()
    assert calls[0] == 0
