"""Unit test cho VirallsPreflightGate, Render Preview/Final & Auto-Cleanup Source."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from hbt.postv.voice import SynthItem, VoiceInfo, VoiceStatus
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, probe_media_info, run_ffmpeg_low_prio
from hbt.viralls.models import SourceMeta, VirallsBeat, VirallsProject, VirallsStyle
from hbt.viralls.preflight import run_viralls_preflight
from hbt.viralls.render import render_viralls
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


def _make_synthetic_av_clip(out_mp4: Path, duration_s: float = 4.0) -> None:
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


def test_preflight_catches_errors_and_builds_storyboard(tmp_path: Path) -> None:
    clip = tmp_path / "proj" / "build" / "source.mp4"
    _make_synthetic_av_clip(clip, duration_s=4.0)

    bad_proj = VirallsProject(
        slug="bad",
        source=SourceMeta(duration_sec=4.0, channel_handle="@demo"),
        style=VirallsStyle(credit_label="Credit: @demo"),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=0.0,
                src_end=1.5,
                voice="A",
                impact_fx="freeze_red_callout",
                focus_xy=(0.01, 0.5),  # ngoài [0.05, 0.95]
            ),
            VirallsBeat(
                id="b02",
                beat_role="impact",
                intensity=5,
                src_start=1.5,
                src_end=6.0,  # vượt duration 4.0s
                voice="B",
                impact_fx="punch_zoom_shake",  # dính liền b01
            ),
        ],
    )
    rep_bad = run_viralls_preflight(bad_proj, clip)
    assert rep_bad.ok is False
    codes = {i.code for i in rep_bad.issues}
    assert {"FOCUS_OUT_OF_SAFE_BOUNDS", "INVALID_BEAT_BOUNDS", "PACING_VIOLATION"} <= codes

    # Dự án hợp lệ -> PASS + tạo preflight_contact_sheet.jpg < 2000ms
    good_proj = VirallsProject(
        slug="good",
        source=SourceMeta(duration_sec=4.0, channel_handle="@demo"),
        style=VirallsStyle(credit_label="Credit: @demo"),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=0.0,
                src_end=1.5,
                voice="Mở đầu nhanh.",
                impact_fx="punch_zoom_shake",
                focus_xy=(0.5, 0.45),
            ),
            VirallsBeat(
                id="b02",
                beat_role="impact",
                intensity=3,
                src_start=1.5,
                src_end=3.8,
                voice="Chi tiết chính.",
                impact_fx="slow_push_in",
                focus_xy=(0.55, 0.50),
            ),
        ],
    )
    rep_good = run_viralls_preflight(good_proj, clip)
    assert rep_good.ok is True
    assert rep_good.storyboard_path is not None and rep_good.storyboard_path.is_file()
    assert rep_good.elapsed_ms < 5000.0  # thường < 500ms


def test_render_viralls_preview_final_and_auto_cleanup(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    lib.mkdir(parents=True, exist_ok=True)
    pdir = ws / "viralls" / "demo-render"
    src_mp4 = pdir / "build" / "source.mp4"
    _make_synthetic_av_clip(src_mp4, duration_s=2.0)

    proj = VirallsProject(
        slug="demo-render",
        source=SourceMeta(
            url="https://youtube.com/shorts/demo",
            duration_sec=2.0,
            channel_handle="@demo",
            auto_cleanup_source=True,
        ),
        style=VirallsStyle(
            headline_text="DEMO VIRALLS",
            credit_label="Credit: @demo",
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
                orig_audio_mode="low",
                impact_fx="freeze_red_callout",
                callout_text="ĐÂY",
                focus_xy=(0.5, 0.45),
            ),
            VirallsBeat(
                id="b02",
                beat_role="payoff",
                intensity=3,
                src_start=0.9,
                src_end=1.8,
                voice="Xong rồi.",
                orig_audio_mode="mute",
                impact_fx="slow_push_in",
                focus_xy=(0.5, 0.5),
            ),
        ],
    )
    save_viralls_project(ws, proj)

    # 1. Xem nhanh 10s (540x960 @ 30fps) -> KHÔNG xóa source.mp4
    prev_res = render_viralls(
        proj,
        pdir,
        mode="preview",
        voice_provider=_MockVoiceProvider(),
        library_dir=lib,
        workspace_dir=ws,
        require_whisper=False,
    )
    assert prev_res.output_path.is_file()
    assert prev_res.width == 540 and prev_res.height == 960 and prev_res.fps == 30
    assert src_mp4.is_file()

    # 2. Xuất bản đẹp (1080x1920 @ 60fps) -> tự xóa build/source.mp4 khi auto_cleanup_source=True
    final_res = render_viralls(
        proj,
        pdir,
        mode="final",
        voice_provider=_MockVoiceProvider(),
        library_dir=lib,
        workspace_dir=ws,
        require_whisper=False,
    )
    assert final_res.output_path.is_file()
    info = probe_media_info(final_res.output_path)
    assert info.width == 1080 and info.height == 1920
    assert final_res.fps == 60
    assert final_res.source_cleaned is True
    assert not src_mp4.exists()
    assert (pdir / "project.json").is_file()
    assert (pdir / "renders" / "final.mp4").is_file()
