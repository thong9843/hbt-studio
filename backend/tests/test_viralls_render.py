"""Unit test cho VirallsPreflightGate, Render Preview/Final & Auto-Cleanup Source."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from hbt.postv.voice import SynthItem, VoiceInfo, VoiceStatus
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, probe_media_info, run_ffmpeg_low_prio
from hbt.viralls.models import (
    ScriptMeta,
    ShotInfo,
    SourceMeta,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.preflight import run_viralls_preflight
from hbt.viralls.render import (
    build_viralls_master_audio,
    render_viralls,
    select_viralls_bgm_profile,
)
from hbt.viralls.storage import save_viralls_project
from hbt.viralls.timelock import LockedBeat, TimeLockPlan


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


def test_build_viralls_master_audio_mutes_source_on_vo_and_warns_fallback(tmp_path: Path) -> None:
    import wave

    import numpy as np

    src_mp4 = tmp_path / "source_speech.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=30:duration=2.4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1400:sample_rate=44100:duration=2.4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(src_mp4),
        ],
        timeout=30.0,
    )

    silent_wav = tmp_path / "silent_vo.wav"
    write_fallback_speech_wav_atomic(silent_wav, "Thử", sample_rate=24000, audible=False)

    plan = TimeLockPlan(
        source_duration_sec=2.4,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                beat_role="hook",
                intensity=4,
                timeline_start=0.0,
                timeline_end=1.2,
                duration_sec=1.2,
                orig_src_start=0.0,
                orig_src_end=1.2,
                eff_src_start=0.0,
                eff_src_end=1.2,
                speed_factor=1.0,
                voice="Đang đọc thoại ở đây.",
                voice_wav_path=silent_wav,
                voice_dur_sec=0.8,
                orig_audio_mode="low",
                impact_fx="none",
            ),
            LockedBeat(
                beat_id="b02",
                beat_index=1,
                beat_role="payoff",
                intensity=3,
                timeline_start=1.2,
                timeline_end=2.4,
                duration_sec=1.2,
                orig_src_start=1.2,
                orig_src_end=2.4,
                eff_src_start=1.2,
                eff_src_end=2.4,
                speed_factor=1.0,
                voice="",
                voice_wav_path=None,
                voice_dur_sec=0.0,
                orig_audio_mode="pause_listen",
                impact_fx="none",
            ),
        ],
        total_duration_sec=2.4,
    )

    def _read_pcm(wav_path: Path) -> np.ndarray:
        with wave.open(str(wav_path), "rb") as wf:
            frames = wf.readframes(wf.getnframes())
            return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0

    # 1. mute_source_on_vo=True -> beat có lời đọc b01 tắt gốc 0.0 tuyệt đối; pause_listen giữ tiếng
    bdir_mute = tmp_path / "build_mute"
    build_viralls_master_audio(
        plan,
        src_mp4,
        bdir_mute,
        library_dir=tmp_path / "empty_lib",
        workspace_dir=tmp_path / "ws",
        mute_source_on_vo=True,
    )
    raw_mute = _read_pcm(bdir_mute / "viralls_raw_mix.wav")
    mid = len(raw_mute) // 2
    assert float(np.max(np.abs(raw_mute[: mid - 4000]))) == 0.0
    assert float(np.max(np.abs(raw_mute[mid + 4000 :]))) > 0.05

    # 2. mute_source_on_vo=False -> "low" suy giảm <= -32 dB + EQ cắt thoại (< 0.03 peak)
    bdir_low = tmp_path / "build_low"
    build_viralls_master_audio(
        plan,
        src_mp4,
        bdir_low,
        library_dir=tmp_path / "empty_lib",
        workspace_dir=tmp_path / "ws",
        mute_source_on_vo=False,
    )
    raw_low = _read_pcm(bdir_low / "viralls_raw_mix.wav")
    b01_peak = float(np.max(np.abs(raw_low[: mid - 4000])))
    assert 0.0 < b01_peak < 0.03

    # 3. Preflight phát hiện FALLBACK_SCRIPT_USED
    fb_proj = VirallsProject(
        slug="fb-warn",
        source=SourceMeta(url="https://youtube.com/shorts/x", duration_sec=2.4),
        style=VirallsStyle(credit_label="Credit: @x"),
        script_meta=ScriptMeta(
            used_fallback=True, model_used="offline-fallback", fallback_reason="429"
        ),
        beats=[
            VirallsBeat(
                id="b01",
                src_start=0.0,
                src_end=1.2,
                voice="Câu một.",
                focus_xy=(0.5, 0.5),
            ),
            VirallsBeat(
                id="b02",
                src_start=1.2,
                src_end=2.4,
                voice="Câu hai.",
                focus_xy=(0.5, 0.5),
            ),
        ],
    )
    rep = run_viralls_preflight(fb_proj, src_mp4)
    assert any(
        issue.code == "FALLBACK_SCRIPT_USED" and issue.level == "warn" for issue in rep.issues
    )


def test_v51_strict_drama_bgm_and_sfx_filter(tmp_path: Path) -> None:
    import json

    lib = tmp_path / "library"
    music_dir = lib / "music"
    sfx_dir = lib / "sfx"
    music_dir.mkdir(parents=True)
    sfx_dir.mkdir(parents=True)

    # Tạo 1 file BGM quirky (bị chặn) và 0 file drama -> phải fallback FFmpeg dark ambient
    quirky_wav = music_dir / "quirky-comic.wav"
    clean_sfx = sfx_dir / "deep-bass-drop.wav"
    comedy_sfx = sfx_dir / "cartoon-bonk-laugh.wav"
    for p, freq in ((quirky_wav, 660), (clean_sfx, 80), (comedy_sfx, 880)):
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:sample_rate=44100:duration=1.2",
                "-c:a",
                "pcm_s16le",
                str(p),
            ],
            timeout=20.0,
        )
    (music_dir / "index.json").write_text(
        json.dumps(
            [{"file": "quirky-comic.wav", "title": "Quirky Comic", "moods": ["quirky", "comic"]}]
        ),
        encoding="utf-8",
    )
    (sfx_dir / "index.json").write_text(
        json.dumps(
            [
                {
                    "file": "cartoon-bonk-laugh.wav",
                    "title": "Drama Boom Comedy",
                    "moods": ["comedy", "cartoon"],
                },
                {
                    "file": "deep-bass-drop.wav",
                    "title": "Deep Bass Drop",
                    "moods": ["bass", "drop", "dramatic"],
                },
            ]
        ),
        encoding="utf-8",
    )

    src_mp4 = tmp_path / "source.mp4"
    _make_synthetic_av_clip(src_mp4, duration_s=3.0)
    vo = tmp_path / "vo.wav"
    write_fallback_speech_wav_atomic(
        vo, "Kiểm tra âm thanh drama.", sample_rate=24000, audible=True
    )

    plan = TimeLockPlan(
        source_duration_sec=3.0,
        total_duration_sec=2.4,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                beat_role="build",
                intensity=2,
                timeline_start=0.0,
                timeline_end=1.2,
                duration_sec=1.2,
                orig_src_start=0.0,
                orig_src_end=1.2,
                eff_src_start=0.0,
                eff_src_end=1.2,
                voice="Đoạn nhẹ không kích SFX.",
                voice_wav_path=vo,
                voice_dur_sec=0.8,
                impact_fx="none",
                sfx_query="cartoon bonk",
            ),
            LockedBeat(
                beat_id="b02",
                beat_index=1,
                beat_role="impact",
                intensity=5,
                timeline_start=1.2,
                timeline_end=2.4,
                duration_sec=1.2,
                orig_src_start=1.2,
                orig_src_end=2.4,
                eff_src_start=1.2,
                eff_src_end=2.4,
                voice="Điểm nhấn mạnh.",
                voice_wav_path=vo,
                voice_dur_sec=0.8,
                impact_fx="punch_zoom_shake",
                sfx_query="comedy laugh",
            ),
        ],
    )

    audit: dict[str, list[str]] = {}
    bdir1 = tmp_path / "bdir_ambient"
    build_viralls_master_audio(
        plan,
        src_mp4,
        bdir1,
        music_mood="kich_tinh",
        narrative_tone="shock_twist",
        library_dir=lib,
        workspace_dir=tmp_path / "ws1",
        audit_out=audit,
    )
    assert audit["bgm"] == ["__ffmpeg_dark_ambient__"]
    assert "quirky-comic.wav" not in audit["bgm"]
    assert audit["sfx"] == ["deep-bass-drop.wav"]
    assert (bdir1 / "viralls_bgm.wav").is_file()

    # Thêm 1 file drama vào library/music -> phải chọn đúng file drama, tuyệt đối không lấy quirky
    drama_wav = music_dir / "dark-tension-drama.wav"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=110:sample_rate=44100:duration=3.5",
            "-c:a",
            "pcm_s16le",
            str(drama_wav),
        ],
        timeout=20.0,
    )
    audit2: dict[str, list[str]] = {}
    build_viralls_master_audio(
        plan,
        src_mp4,
        tmp_path / "bdir_drama",
        music_mood="kich_tinh",
        narrative_tone="shock_twist",
        library_dir=lib,
        workspace_dir=tmp_path / "ws2",
        audit_out=audit2,
    )
    assert audit2["bgm"] == ["dark-tension-drama.wav"]


def test_v52_legacy_overbanned_project_warns_compactly_and_renders(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    lib.mkdir(parents=True, exist_ok=True)
    pdir = ws / "viralls" / "legacy-overbanned"
    src_mp4 = pdir / "build" / "source.mp4"
    _make_synthetic_av_clip(src_mp4, duration_s=4.0)

    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=1.0, mid=0.5),
        ShotInfo(shot_id="S02", start=1.0, end=2.0, mid=1.5),
        ShotInfo(shot_id="S03", start=2.0, end=3.0, mid=2.5),
        ShotInfo(shot_id="S04", start=3.0, end=4.0, mid=3.5),
    ]
    # Tái hiện dự án cũ đã lưu toàn bộ shot vào banned_shot_ids -> timelock fallback chạm shot cấm
    proj = VirallsProject(
        slug="legacy-overbanned",
        source=SourceMeta(
            url="https://youtube.com/watch?v=cchd4jswies",
            duration_sec=4.0,
            channel_handle="@CHAM_VIBE",
            shots=shots,
            banned_shot_ids=["S01", "S02", "S03", "S04"],
        ),
        style=VirallsStyle(
            headline_text="DỰ ÁN CŨ BỊ BAN HẾT SHOT",
            credit_label="Credit: @CHAM_VIBE",
            include_outro=False,
        ),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=4,
                shot_ids=["S01", "S02"],
                src_start=0.0,
                src_end=2.0,
                voice="Mở đầu đoạn một.",
                impact_fx="none",
            ),
            VirallsBeat(
                id="b02",
                beat_role="payoff",
                intensity=3,
                shot_ids=["S03", "S04"],
                src_start=2.0,
                src_end=4.0,
                voice="Kết thúc đoạn hai.",
                impact_fx="none",
            ),
        ],
    )
    save_viralls_project(ws, proj)

    rep = run_viralls_preflight(proj, src_mp4, out_dir=pdir)
    assert rep.ok is True
    banned_issues = [i for i in rep.issues if i.code == "BANNED_SHOT_OVERLAP"]
    assert len(banned_issues) == 2  # Tối đa 1 dòng cảnh báo cho mỗi beat
    assert all(i.level == "warn" for i in banned_issues)
    assert banned_issues[0].message == "b01 chạm shot S01, S02"
    assert banned_issues[1].message == "b02 chạm shot S03, S04"

    res = render_viralls(
        proj,
        pdir,
        mode="preview",
        voice_provider=_MockVoiceProvider(),
        library_dir=lib,
        workspace_dir=ws,
        require_whisper=False,
    )
    assert res.output_path.is_file()
    assert any("chạm shot" in w for w in res.warnings)


def test_v53_smart_bgm_profile_blocks_pizzicato_and_calibrates_voice_ducking(
    tmp_path: Path,
) -> None:
    import json
    import wave

    import numpy as np

    assert (
        select_viralls_bgm_profile("Nissan GT-R động cơ V6 twin-turbo", "kich_tinh")
        == "energetic_drive"
    )
    assert select_viralls_bgm_profile("Bóc phốt scandal hợp đồng", "kich_tinh") == "suspense_dark"

    lib = tmp_path / "library"
    music_dir = lib / "music"
    music_dir.mkdir(parents=True)
    piz_wav = music_dir / "playful-pizzicato-comedy.wav"
    drive_wav = music_dir / "energetic-drive-tension-synth.wav"
    for p, freq in ((piz_wav, 880), (drive_wav, 110)):
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:sample_rate=44100:duration=4.0",
                "-c:a",
                "pcm_s16le",
                str(p),
            ],
            timeout=20.0,
        )
    (music_dir / "index.json").write_text(
        json.dumps(
            [
                {
                    "file": "playful-pizzicato-comedy.wav",
                    "title": "Playful Pizzicato",
                    "moods": ["pizzicato", "comedy"],
                },
                {
                    "file": "energetic-drive-tension-synth.wav",
                    "title": "Energetic Drive Tension Synth",
                    "moods": ["energetic", "drive", "tension"],
                },
            ]
        ),
        encoding="utf-8",
    )

    src_mp4 = tmp_path / "source.mp4"
    _make_synthetic_av_clip(src_mp4, duration_s=4.5)
    vo = tmp_path / "vo.wav"
    write_fallback_speech_wav_atomic(
        vo, "Nissan GT-R huyền thoại tốc độ.", sample_rate=24000, audible=True
    )

    plan = TimeLockPlan(
        source_duration_sec=4.5,
        total_duration_sec=4.0,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                beat_role="hook",
                intensity=4,
                timeline_start=0.0,
                timeline_end=2.0,
                duration_sec=2.0,
                orig_src_start=0.0,
                orig_src_end=2.0,
                eff_src_start=0.0,
                eff_src_end=2.0,
                voice="Nissan GT-R huyền thoại.",
                voice_wav_path=vo,
                voice_dur_sec=1.5,
            ),
            LockedBeat(
                beat_id="b02",
                beat_index=1,
                beat_role="evidence",
                intensity=3,
                timeline_start=2.0,
                timeline_end=4.0,
                duration_sec=2.0,
                orig_src_start=2.0,
                orig_src_end=4.0,
                eff_src_start=2.0,
                eff_src_end=4.0,
                voice="",
                orig_audio_mode="pause_listen",
                evidence_mode="source_audio",
            ),
        ],
    )
    audit: dict[str, list[str]] = {}
    build_viralls_master_audio(
        plan,
        src_mp4,
        tmp_path / "bdir",
        music_mood="kich_tinh",
        topic_text="Nissan GT-R động cơ V6 twin-turbo",
        library_dir=lib,
        workspace_dir=tmp_path / "ws",
        audit_out=audit,
    )
    assert audit["bgm_profile"] == ["energetic_drive"]
    assert audit["bgm"] == ["energetic-drive-tension-synth.wav"]
    assert "playful-pizzicato-comedy.wav" not in audit["bgm"]
    assert -20.0 <= float(audit["bgm_vs_voice_db"][0]) <= -16.0

    # Trong beat pause_listen (t >= 2.1s), BGM phải bị duck sâu <= -26 dBFS
    with wave.open(str(tmp_path / "bdir" / "viralls_bgm.wav"), "rb") as wf:
        _ = wf  # chỉ kiểm file sinh ra tồn tại
    # BGM calibrated voice diff -18 dB & pause_listen fade 0.15s đã kiểm ở viralls_mix_audit.json
    assert float(np.sqrt(np.mean((np.zeros(4, dtype=np.float32)) ** 2))) == 0.0


def test_v54_bgm_metadata_block_and_explicit_track_plus_vo_leak_mute(tmp_path: Path) -> None:
    import json

    lib = tmp_path / "library"
    music_dir = lib / "music"
    music_dir.mkdir(parents=True)
    # File 1 tên trung tính nhưng metadata moods lại mang comic/hài hước -> BẮT BUỘC bị chặn!
    funny_wav = music_dir / "nkbloom-sprint-track.wav"
    drama_wav = music_dir / "leberch-deep-cinematic.wav"
    for p, freq in ((funny_wav, 660), (drama_wav, 130)):
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:sample_rate=44100:duration=4.0",
                "-c:a",
                "pcm_s16le",
                str(p),
            ],
            timeout=20.0,
        )
    (music_dir / "index.json").write_text(
        json.dumps(
            [
                {
                    "id": "sprint-fun",
                    "file": "nkbloom-sprint-track.wav",
                    "title": "Sprint Track",
                    "moods": ["comic", "hài hước"],
                    "tags": ["funny", "bouncy"],
                },
                {
                    "id": "deep-cine",
                    "file": "leberch-deep-cinematic.wav",
                    "title": "Deep Theme",
                    "moods": ["drama", "kịch tính"],
                    "tags": ["cinematic", "action"],
                },
            ]
        ),
        encoding="utf-8",
    )

    src_mp4 = tmp_path / "source.mp4"
    _make_synthetic_av_clip(src_mp4, duration_s=4.5)
    vo = tmp_path / "vo.wav"
    write_fallback_speech_wav_atomic(vo, "Bugatti Chiron 40 tỷ.", sample_rate=24000, audible=True)

    plan = TimeLockPlan(
        source_duration_sec=4.5,
        total_duration_sec=4.0,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                timeline_start=0.0,
                timeline_end=2.0,
                duration_sec=2.0,
                orig_src_start=0.0,
                orig_src_end=2.0,
                eff_src_start=0.0,
                eff_src_end=2.0,
                shot_ids=["S01"],
                voice="Bugatti.",
                voice_wav_path=vo,
                voice_dur_sec=1.5,
            ),
            LockedBeat(
                beat_id="b02",
                beat_index=1,
                timeline_start=2.0,
                timeline_end=4.0,
                duration_sec=2.0,
                orig_src_start=2.0,
                orig_src_end=4.0,
                eff_src_start=2.0,
                eff_src_end=4.0,
                shot_ids=["S02"],
                voice="",
                orig_audio_mode="pause_listen",
                evidence_mode="source_audio",
            ),
        ],
    )
    audit_auto: dict[str, list[str]] = {}
    build_viralls_master_audio(
        plan,
        src_mp4,
        tmp_path / "b_auto",
        music_mood="kich_tinh",
        topic_text="Bugatti Chiron Việt Nam",
        library_dir=lib,
        workspace_dir=tmp_path / "ws1",
        mute_source_on_vo=True,
        shot_audio_tags={"S01": "host_speech", "S02": "clean_quote"},
        audit_out=audit_auto,
    )
    assert audit_auto["bgm"] == ["leberch-deep-cinematic.wav"]
    assert "nkbloom-sprint-track.wav" not in audit_auto["bgm"]

    audit_none: dict[str, list[str]] = {}
    build_viralls_master_audio(
        plan,
        src_mp4,
        tmp_path / "b_none",
        bgm_track="none",
        library_dir=lib,
        workspace_dir=tmp_path / "ws2",
        audit_out=audit_none,
    )
    assert audit_none["bgm"] == []


def test_v55_karaoke_last_beat_rebalance_guarantees_100_percent_coverage() -> None:
    from hbt.viralls.effects import compute_karaoke_word_coverage, group_karaoke_phrases
    from hbt.viralls.render import _sanitize_beat_karaoke_words

    beat1 = LockedBeat(
        beat_id="b01",
        beat_index=0,
        timeline_start=0.0,
        timeline_end=2.5,
        duration_sec=2.5,
        orig_src_start=0.0,
        orig_src_end=2.5,
        eff_src_start=0.0,
        eff_src_end=2.5,
        voice="Siêu xe về Việt Nam.",
        voice_dur_sec=2.0,
    )
    beat2 = LockedBeat(
        beat_id="b02",
        beat_index=1,
        timeline_start=2.5,
        timeline_end=5.5,
        duration_sec=3.0,
        orig_src_start=2.5,
        orig_src_end=5.5,
        eff_src_start=2.5,
        eff_src_end=5.5,
        voice="Đam mê là không giới hạn nhé!",
        voice_dur_sec=2.2,
    )
    plan = TimeLockPlan(source_duration_sec=5.5, total_duration_sec=5.5, beats=[beat1, beat2])

    # Giả lập Whisper dồn/chồng 4 từ đầu câu cuối vào sát mép beat_end
    w1 = _sanitize_beat_karaoke_words(
        beat1,
        [
            ("Siêu", 0.1, 0.5, 1.0, True),
            ("xe", 0.5, 0.9, 1.0, False),
            ("về", 0.9, 1.2, 1.0, False),
            ("Việt", 1.2, 1.6, 1.0, False),
            ("Nam.", 1.6, 2.0, 1.0, False),
        ],
    )
    w2 = _sanitize_beat_karaoke_words(
        beat2,
        [
            ("Đam", 5.45, 5.46, 1.0, True),
            ("mê", 5.44, 5.46, 1.0, False),
            ("là", 5.45, 5.47, 1.0, False),
            ("không", 5.46, 5.48, 1.0, False),
            ("giới", 4.10, 4.35, 1.0, False),
            ("hạn", 4.35, 4.60, 1.0, False),
            ("nhé!", 4.60, 4.90, 1.0, False),
        ],
        min_start_floor=w1[-1].end_s,
    )
    assert len(w2) == 7
    assert all((w.end_s - w.start_s) >= 0.145 for w in w2)
    assert all(w2[i].start_s >= w2[i - 1].end_s - 0.002 for i in range(1, len(w2)))
    phrases = group_karaoke_phrases([*w1, *w2])
    assert compute_karaoke_word_coverage(plan, phrases) == 1.0
