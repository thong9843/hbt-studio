"""Unit test cho 4 kiểm biến V6.1 trong `scripts/viralls_audit.py` & `media_planner.py`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.viralls.contracts import MediaBeatSpec, MediaPlan, MediaSubClip
from hbt.viralls.media.media_planner import (
    count_monotonic_timeline_violations,
    count_zoom_snapback_events,
)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.viralls_audit import measure_mp4_continuity_metrics  # noqa: E402


def _render_lavfi_mp4(out: Path, filter_expr: str) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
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
            filter_expr,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(out),
        ],
        check=True,
    )
    return out


def test_mp4_continuity_metrics_detects_freeze_and_repeat(tmp_path: Path) -> None:
    # 1) Video đứng hình 2.5s -> bị bắt max_static_freeze_s > 0.8
    frozen = _render_lavfi_mp4(tmp_path / "frozen.mp4", "color=c=0x1e293b:s=160x160:d=2.5:r=12")
    rep_frozen = measure_mp4_continuity_metrics(frozen, (0, 0, 160, 160))
    assert rep_frozen["max_static_freeze_s"] > 0.8

    # 2) Video chuyển động liên tục -> đạt max_static_freeze_s <= 0.8 & repeat == 0
    moving = _render_lavfi_mp4(tmp_path / "moving.mp4", "testsrc2=s=160x160:d=4.5:r=12,hue=h=85*t")
    rep_moving = measure_mp4_continuity_metrics(moving, (0, 0, 160, 160))
    assert rep_moving["max_static_freeze_s"] <= 0.8
    assert rep_moving["mp4_visual_repeat_events"] == 0

    # 3) Video lặp lại đúng cảnh đầu sau 3.5s -> bị bắt mp4_visual_repeat_events > 0
    rep_mp4 = tmp_path / "repeat.mp4"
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
            "testsrc2=s=160x160:d=1.5:r=12",
            "-f",
            "lavfi",
            "-i",
            "smptebars=s=160x160:d=2.5:r=12",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x160:d=1.5:r=12",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(rep_mp4),
        ],
        check=True,
    )
    rep_dup = measure_mp4_continuity_metrics(rep_mp4, (0, 0, 160, 160))
    assert rep_dup["mp4_visual_repeat_events"] > 0


def test_plan_monotonic_and_snapback_counters(tmp_path: Path) -> None:
    sc1 = MediaSubClip("source_video", "S01", 0.0, 2.0, 1.0, None, 2.0, "smooth_push_in", "G01")
    sc2_bad = MediaSubClip(
        "source_video", "S01", 0.5, 2.5, 1.0, None, 2.0, "smooth_pan_right", "G01"
    )
    plan_bad = MediaPlan(
        source_path=tmp_path / "s.mp4",
        source_width=1080,
        source_height=1920,
        source_duration_sec=10.0,
        total_duration_sec=4.0,
        locked_source_video_only=False,
        beats=(
            MediaBeatSpec(
                "b01", 0, "hook_bait", "hook", 3, 0.0, 2.0, 2.0, 1.8, "source_video", (sc1,)
            ),
            MediaBeatSpec(
                "b02",
                1,
                "setup_misdirect",
                "setup",
                3,
                2.0,
                4.0,
                2.0,
                1.8,
                "source_video",
                (sc2_bad,),
            ),
        ),
    )
    assert count_monotonic_timeline_violations(plan_bad) == 1
    assert count_zoom_snapback_events(plan_bad) == 1
