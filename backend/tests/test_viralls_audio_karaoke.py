"""Unit test Tầng 3 Audio & Karaoke: BGM skip intro, Delta dB [-16, -12], 1-1 Whisper."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import numpy as np

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.audio_mix import MASTER_SR, read_wav_stereo_float32, write_stereo_wav_atomic
from hbt.viralls.audio.audio_builder import build_audio_track, select_viralls_bgm_profile
from hbt.viralls.audio.karaoke_align import (
    MIN_CHUNK_DUR_S,
    align_viralls_karaoke,
    chunk_karaoke_words,
)
from hbt.viralls.contracts import KaraokeWord, MediaBeatSpec, MediaPlan, MediaSubClip
from hbt.viralls.director.story_director import story_plan_from_project
from hbt.viralls.models import SourceMeta, VirallsBeat, VirallsProject, VirallsStyle


def _synth_tone_wav(path: Path, dur_s: float, amp: float = 0.28, freq: float = 220.0) -> Path:
    n = int(round(dur_s * MASTER_SR))
    t = np.arange(n, dtype=np.float32) / float(MASTER_SR)
    sig = (amp * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
    stereo = np.stack([sig, sig], axis=1)
    write_stereo_wav_atomic(path, stereo)
    return path


def test_audio_builder_locks_delta_db_and_bgm_profile(tmp_path: Path) -> None:
    assert (
        select_viralls_bgm_profile("Siêu xe Ferrari tốc độ cao", "kich_tinh") == "energetic_drive"
    )
    assert select_viralls_bgm_profile("Hài hước đường phố", "hai_huoc") == "playful_upbeat"

    lib = tmp_path / "library"
    (lib / "music").mkdir(parents=True)
    n_bgm = int(12.0 * MASTER_SR)
    t_bgm = np.arange(n_bgm, dtype=np.float32) / float(MASTER_SR)
    env = np.where(t_bgm < 2.6, 0.005, 0.35).astype(np.float32)
    bgm_sig = (env * np.sin(2.0 * math.pi * 110.0 * t_bgm)).astype(np.float32)
    write_stereo_wav_atomic(
        lib / "music" / "phonk_drive_demo.wav", np.stack([bgm_sig, bgm_sig], axis=1)
    )

    v1 = _synth_tone_wav(tmp_path / "v1.wav", 2.0, amp=0.25, freq=260.0)
    v2 = _synth_tone_wav(tmp_path / "v2.wav", 2.0, amp=0.25, freq=300.0)
    proj = VirallsProject(
        slug="audio-test",
        source=SourceMeta(url="https://youtube.com/shorts/demo", duration_sec=6.0),
        style=VirallsStyle(headline_text="SIÊU XE FERRARI", narrative_mode="truth_decode"),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                src_start=0.0,
                src_end=2.0,
                voice="Ferrari rất đắt.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="twist_reveal",
                beat_role="twist",
                src_start=2.0,
                src_end=4.0,
                voice="Nhưng vẫn bị lỗi.",
            ),
        ],
    )
    sp = story_plan_from_project(proj)
    mplan = MediaPlan(
        source_path=tmp_path / "missing.mp4",
        source_width=1080,
        source_height=1920,
        source_duration_sec=6.0,
        total_duration_sec=4.4,
        locked_source_video_only=True,
        beats=(
            MediaBeatSpec(
                beat_id="b01",
                beat_index=0,
                slot_type="hook_bait",
                beat_role="hook",
                intensity=5,
                timeline_start=0.0,
                timeline_end=2.2,
                duration_sec=2.2,
                voice_dur_sec=2.0,
                visual_source="source_video",
                subclips=(
                    MediaSubClip(
                        "source_video", "S01", 0.0, 2.2, 1.0, None, 2.2, "slow_push_in", "C1"
                    ),
                ),
            ),
            MediaBeatSpec(
                beat_id="b02",
                beat_index=1,
                slot_type="twist_reveal",
                beat_role="twist",
                intensity=5,
                timeline_start=2.2,
                timeline_end=4.4,
                duration_sec=2.2,
                voice_dur_sec=2.0,
                visual_source="source_video",
                subclips=(
                    MediaSubClip(
                        "source_video", "S02", 2.2, 4.4, 1.0, None, 2.2, "pan_right", "C2"
                    ),
                ),
            ),
        ),
    )
    track = build_audio_track(
        mplan,
        sp,
        {"b01": v1, "b02": v2},
        tmp_path / "missing.mp4",
        tmp_path / "build",
        library_dir=lib,
        workspace_dir=tmp_path,
    )
    assert track.master_wav.is_file()
    assert (tmp_path / "build" / "viralls_bgm_ducked.wav").is_file()
    assert track.bgm_to_voice_delta_db is not None
    assert -16.0 <= track.bgm_to_voice_delta_db <= -12.0
    assert track.bgm_start_sec >= 1.0


def test_chunk_karaoke_words_and_1to1_alignment(tmp_path: Path, monkeypatch) -> None:
    words = [
        KaraokeWord("Hãng", 0.0, 0.30, chunk_break=True),
        KaraokeWord("Ferrari", 0.30, 0.65),
        KaraokeWord("đã", 0.65, 0.90),
        KaraokeWord("triệu", 0.90, 1.15),
        KaraokeWord("hồi", 1.15, 1.32),
    ]
    phrases = chunk_karaoke_words(words, min_words=2, max_words=4)
    assert len(phrases) == 2
    assert all(len(p.words) >= 2 for p in phrases)
    assert all((p.end_s - p.start_s) >= MIN_CHUNK_DUR_S - 1e-6 for p in phrases)

    proj = VirallsProject(
        slug="kar-test",
        source=SourceMeta(url="https://youtube.com/shorts/demo", duration_sec=4.0),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                src_start=0.0,
                src_end=3.0,
                voice="Ferrari W16 chạy nhanh.",
            )
        ],
    )
    sp = story_plan_from_project(proj)
    mplan = MediaPlan(
        source_path=tmp_path / "missing.mp4",
        source_width=1080,
        source_height=1920,
        source_duration_sec=4.0,
        total_duration_sec=3.0,
        locked_source_video_only=True,
        beats=(
            MediaBeatSpec(
                beat_id="b01",
                beat_index=0,
                slot_type="hook_bait",
                beat_role="hook",
                intensity=5,
                timeline_start=0.0,
                timeline_end=3.0,
                duration_sec=3.0,
                voice_dur_sec=2.8,
                visual_source="source_video",
                subclips=(
                    MediaSubClip(
                        "source_video", "S01", 0.0, 3.0, 1.0, None, 3.0, "slow_push_in", "C1"
                    ),
                ),
            ),
        ),
    )
    voice_wav = _synth_tone_wav(tmp_path / "voice_full.wav", 3.0, amp=0.2)

    class _FakeAlign:
        def __init__(self, n: int) -> None:
            self.times = [(round(i * 0.25, 3), round((i + 1) * 0.25, 3)) for i in range(n)]

    monkeypatch.setattr(
        "hbt.viralls.audio.karaoke_align.whisper_alignment",
        lambda toks, scene_of, wav, cfg, log: _FakeAlign(len(toks)),
    )
    timings = align_viralls_karaoke(mplan, sp, voice_wav, tmp_path / "build")
    assert timings.alignment_source == "whisper"
    assert timings.word_coverage == 1.0
    assert timings.orphan_single_word_chunks == 0
    assert timings.min_chunk_dur_s >= MIN_CHUNK_DUR_S
    assert [w.text for w in timings.words] == ["Ferrari", "W16", "chạy", "nhanh"]


def test_audio_builder_extracts_real_source_audio_for_pause_listen(tmp_path: Path) -> None:
    src_mp4 = tmp_path / "src_with_tone.mp4"
    subprocess.run(
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x112233:s=320x180:d=5.0:r=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=5.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-shortest",
            str(src_mp4),
        ],
        check=True,
    )
    v1 = _synth_tone_wav(tmp_path / "v1.wav", 1.8, amp=0.25, freq=260.0)
    proj = VirallsProject(
        slug="pause-listen-test",
        source=SourceMeta(url="https://youtube.com/watch?v=demo", duration_sec=5.0),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                src_start=0.0,
                src_end=1.8,
                voice="Chủ xe nói.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="tension_clue",
                beat_role="evidence",
                src_start=1.8,
                src_end=4.5,
                voice="",
                orig_audio_mode="pause_listen",
            ),
        ],
    )
    sp = story_plan_from_project(proj)
    mplan = MediaPlan(
        source_path=src_mp4,
        source_width=320,
        source_height=180,
        source_duration_sec=5.0,
        total_duration_sec=4.6,
        locked_source_video_only=False,
        beats=(
            MediaBeatSpec(
                beat_id="b01",
                beat_index=0,
                slot_type="hook_bait",
                beat_role="hook",
                intensity=4,
                timeline_start=0.0,
                timeline_end=1.9,
                duration_sec=1.9,
                voice_dur_sec=1.8,
                visual_source="source_video",
                subclips=(
                    MediaSubClip(
                        "source_video", "S01", 0.0, 1.8, 1.0, None, 1.9, "smooth_push_in", "C1"
                    ),
                ),
            ),
            MediaBeatSpec(
                beat_id="b02",
                beat_index=1,
                slot_type="tension_clue",
                beat_role="evidence",
                intensity=3,
                timeline_start=1.9,
                timeline_end=4.6,
                duration_sec=2.7,
                voice_dur_sec=2.7,
                visual_source="source_video",
                orig_audio_mode="pause_listen",
                subclips=(
                    MediaSubClip(
                        "source_video", "S02", 1.8, 4.5, 1.0, None, 2.7, "smooth_pan_right", "C2"
                    ),
                ),
            ),
        ),
    )
    track = build_audio_track(
        mplan,
        sp,
        {"b01": v1},
        src_mp4,
        tmp_path / "build",
        library_dir=tmp_path / "empty_lib",
        workspace_dir=tmp_path,
    )
    voice_mix = read_wav_stereo_float32(track.voice_full_wav)
    s0 = int(2.1 * MASTER_SR)
    s1 = int(4.2 * MASTER_SR)
    quote_rms = float(np.sqrt(np.mean(voice_mix[s0:s1] ** 2)))
    assert quote_rms > 0.05
