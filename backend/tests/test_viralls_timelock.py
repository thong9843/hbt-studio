"""Unit test cho Audio-Video Time Lock (`viralls/timelock.py`)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from hbt.postv.voice import SynthItem, VoiceInfo, VoiceStatus
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.viralls.audio_evidence import analyze_shot_audio_highlights
from hbt.viralls.models import (
    SelectedSegment,
    ShotInfo,
    SourceMeta,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.preflight import run_viralls_preflight
from hbt.viralls.timelock import (
    BEAT_BREATH_PAD_S,
    EXTENDED_SPEED_FLOOR,
    FREEZE_CALLOUT_DURATION_S,
    LAST_BEAT_TAIL_PAD_S,
    SLOW_MO_MAX_SPEED,
    SLOW_MO_TARGET_SPEED,
    LockedBeat,
    ShotClip,
    TimeLockPlan,
    build_timelock_plan,
    synthesize_viralls_beats,
)


class _FakeVoiceProvider:
    def __init__(self) -> None:
        self.calls: list[list[SynthItem]] = []

    def status(self) -> VoiceStatus:
        return VoiceStatus(True, True)

    def list_voices(self) -> list[VoiceInfo]:
        return [VoiceInfo(id="Adam bựa", label="⭐ Adam bựa — Nam · Bắc · Tự nhiên")]

    def synthesize(self, text: str, voice_id: str) -> bytes:
        _ = text, voice_id
        return b""

    def synthesize_many(self, items: Sequence[SynthItem], on_item=None) -> None:
        _ = on_item
        self.calls.append(list(items))
        for item in items:
            write_fallback_speech_wav_atomic(item.out, item.text, sample_rate=24000, audible=True)


def test_build_timelock_plan_all_five_branches() -> None:
    beats = [
        # 1. Thiếu hình + freeze_red_callout (src=2.5s nhưng voice=4.2s) -> phải nới biên
        VirallsBeat(
            id="b01",
            beat_role="hook",
            intensity=5,
            src_start=2.0,
            src_end=4.5,
            voice="Câu hook dài cần nhiều thời gian đọc.",
            impact_fx="freeze_red_callout",
            impact_offset_ratio=0.5,
            callout_text="SAI RỒI",
        ),
        # 2. Trong ngưỡng 0.85..1.25x -> giữ nguyên biên
        VirallsBeat(
            id="b02",
            beat_role="setup",
            intensity=2,
            src_start=5.0,
            src_end=7.0,
            voice="Đoạn mở đầu vừa khít.",
            impact_fx="none",
        ),
        # 3. Thừa hình (src=5.0s, voice=1.8s) -> cắt gọn đuôi để speed <= 1.25x
        VirallsBeat(
            id="b03",
            beat_role="build",
            intensity=3,
            src_start=8.0,
            src_end=13.0,
            voice="Ngắn gọn.",
            impact_fx="slow_push_in",
        ),
        # 4. slow_mo_twist -> speed trong [0.45, 0.65]
        VirallsBeat(
            id="b04",
            beat_role="twist",
            intensity=5,
            src_start=14.0,
            src_end=15.0,
            voice="Cú lật chậm cực căng.",
            impact_fx="slow_mo_twist",
        ),
        # 5. pause_listen -> tắt TTS, speed = 1.0, giữ nguyên đoạn gốc
        VirallsBeat(
            id="b05",
            beat_role="reaction",
            intensity=3,
            src_start=16.0,
            src_end=18.2,
            voice="Bị tắt khi pause_listen",
            orig_audio_mode="pause_listen",
        ),
        # 6. Thiếu hình chạm kịch biên nguồn (source_duration=20.0s, src=19.2..20.0, voice=3.0s)
        VirallsBeat(
            id="b06",
            beat_role="payoff",
            intensity=3,
            src_start=19.2,
            src_end=20.0,
            voice="Kết thúc chạm biên nguồn.",
            impact_fx="none",
        ),
    ]

    voice_durs = {
        "b01": 4.2,  # +0.14 = 4.34s; motion = 3.64s; 2.5/3.64 = 0.687 < 0.85 -> phải nới biên
        "b02": 1.86,  # +0.14 = 2.0s => ratio = 1.0
        "b03": 1.86,  # +0.14 = 2.0s => max src = 2.5s
        "b04": 2.06,  # +0.14 = 2.2s => slow_mo ~0.45x
        "b06": 3.0,
    }

    plan = build_timelock_plan(beats, source_duration_sec=20.0, voice_durations=voice_durs)
    assert len(plan.beats) == 6

    # Kiểm tra liên tiếp 0 hở khung
    assert plan.beats[0].timeline_start == 0.0
    for i in range(1, len(plan.beats)):
        assert abs(plan.beats[i].timeline_start - plan.beats[i - 1].timeline_end) < 1e-6

    # b01: có freeze 0.70s và đã nới biên quá 2.5s
    b1 = plan.beats[0]
    assert b1.freeze_dur_s == FREEZE_CALLOUT_DURATION_S
    assert b1.freeze_at_local_s is not None
    assert (b1.eff_src_end - b1.eff_src_start) > 2.5
    assert EXTENDED_SPEED_FLOOR <= b1.speed_factor <= 1.25

    # b02: giữ nguyên [5.0, 7.0]
    b2 = plan.beats[1]
    assert (b2.eff_src_start, b2.eff_src_end) == (5.0, 7.0)
    assert abs(b2.speed_factor - 1.0) <= 0.05

    # b03: cắt gọn đuôi để speed <= 1.25x
    b3 = plan.beats[2]
    assert b3.eff_src_end < 13.0
    assert b3.speed_factor <= 1.25

    # b04: slow_mo_twist trong [0.45, 0.65]
    b4 = plan.beats[3]
    assert SLOW_MO_TARGET_SPEED <= b4.speed_factor <= SLOW_MO_MAX_SPEED

    # b05: pause_listen
    b5 = plan.beats[4]
    assert b5.orig_audio_mode == "pause_listen"
    assert b5.speed_factor == 1.0
    assert b5.voice_wav_path is None
    assert abs(b5.duration_sec - 2.2) < 1e-6

    # b06: nới lùi về trái khi chạm cuối clip 20.0s
    b6 = plan.beats[5]
    assert b6.eff_src_end <= 20.0
    assert b6.eff_src_start < 19.2
    assert b6.speed_factor >= EXTENDED_SPEED_FLOOR


def test_synthesize_viralls_beats_uses_cache_and_resolves_voice(tmp_path: Path) -> None:
    provider = _FakeVoiceProvider()
    beats = [
        VirallsBeat(
            id="b01",
            beat_role="hook",
            intensity=5,
            src_start=0.0,
            src_end=2.0,
            voice="mng xem sự thật bất ngờ này đi",
        ),
        VirallsBeat(
            id="b02",
            beat_role="reaction",
            intensity=3,
            src_start=2.0,
            src_end=4.0,
            voice="bỏ qua vì pause_listen",
            orig_audio_mode="pause_listen",
        ),
    ]

    res1, fb1 = synthesize_viralls_beats(
        beats, tmp_path / "tts", voice_id="adam_bua", voice_speed=1.08, voice_provider=provider
    )
    assert fb1 is False
    assert "b01" in res1 and "b02" not in res1
    assert res1["b01"][0].is_file()
    assert res1["b01"][1] > 0.3
    assert len(provider.calls) == 1
    assert provider.calls[0][0].voice_id == "Adam bựa"
    assert "mọi người" in provider.calls[0][0].text.lower()

    # Gọi lần 2 phải hit cache, không gọi lại synthesize_many
    res2, fb2 = synthesize_viralls_beats(
        beats, tmp_path / "tts", voice_id="adam_bua", voice_speed=1.08, voice_provider=provider
    )
    assert fb2 is False
    assert len(provider.calls) == 1
    assert res2["b01"][0] == res1["b01"][0]


def test_v5_last_voiced_beat_keeps_long_tail_pad() -> None:
    assert LAST_BEAT_TAIL_PAD_S >= 0.40
    beats = [
        VirallsBeat(id="b01", src_start=0.0, src_end=2.5, voice="Mở đầu câu chuyện."),
        VirallsBeat(id="b02", src_start=2.5, src_end=5.0, voice="Kết thúc trọn vẹn từng chữ."),
    ]
    plan = build_timelock_plan(
        beats,
        source_duration_sec=10.0,
        voice_durations={"b01": 2.0, "b02": 2.0},
    )
    assert abs(plan.beats[0].duration_sec - (2.0 + BEAT_BREATH_PAD_S)) < 1e-3
    assert plan.beats[1].duration_sec >= 2.0 + LAST_BEAT_TAIL_PAD_S - 1e-3
    assert plan.beats[1].duration_sec - plan.beats[1].voice_dur_sec >= 0.40


def test_v51_timelock_zero_banned_overlap_and_multishot_zoom_lock() -> None:
    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.0, mid=1.0),
        ShotInfo(shot_id="S02", start=2.0, end=5.0, mid=3.5),  # BANNED host
        ShotInfo(shot_id="S03", start=5.0, end=7.2, mid=6.1),
        ShotInfo(shot_id="S04", start=7.2, end=10.0, mid=8.6),
    ]
    segs = [
        SelectedSegment(orig_start=0.0, orig_end=10.0, local_start=0.0, local_end=10.0),
    ]
    # b01 chọn S01 (2.0s) nhưng voice dài 4.2s -> KHÔNG được nới sang S02 [2.0..5.0]!
    # Phải ghép S01 + S03 (+ S04) và hạ impact_fx từ slow_push_in xuống none
    beats = [
        VirallsBeat(
            id="b01",
            beat_role="build",
            intensity=4,
            shot_ids=["S01"],
            src_start=0.0,
            src_end=2.0,
            voice="Lời thoại rất dài cần nhiều hình ảnh hơn một shot ngắn.",
            impact_fx="slow_push_in",
            focus_shot_id="S01",
            focus_subject="đồng hồ xe",
        ),
    ]
    plan = build_timelock_plan(
        beats,
        source_duration_sec=10.0,
        voice_durations={"b01": 4.2},
        shots=shots,
        banned_shot_ids=["S02"],
        selected_segments=segs,
    )
    b1 = plan.beats[0]
    assert b1.is_single_shot is False
    assert b1.impact_fx == "none"
    assert len(b1.shot_clips) >= 2
    assert all(c.shot_id != "S02" for c in b1.shot_clips)
    # 0.00s chồng lấn vào S02 [2.0, 5.0]
    for c in b1.shot_clips:
        ov = max(0.0, min(c.src_end, 5.0) - max(c.src_start, 2.0))
        assert ov == 0.0


def test_v52_preflight_passes_when_shot_clips_jump_over_banned_shot(tmp_path: Path) -> None:
    clip = tmp_path / "build" / "source.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=15:duration=12.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        timeout=30.0,
    )
    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=5.0, mid=2.5),
        ShotInfo(shot_id="S02", start=5.0, end=8.0, mid=6.5),  # BANNED
        ShotInfo(shot_id="S03", start=8.0, end=12.0, mid=10.0),
    ]
    proj = VirallsProject(
        slug="jump-over-banned",
        source=SourceMeta(duration_sec=12.0, shots=shots, banned_shot_ids=["S02"]),
        style=VirallsStyle(credit_label="Credit: @demo"),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="build",
                intensity=3,
                shot_ids=["S01", "S03"],
                src_start=0.0,
                src_end=12.0,
                voice="Nhảy qua shot cấm bằng 2 ShotClip sạch.",
            )
        ],
    )
    # Dải bao eff [0..12] đi qua S02 [5..8], nhưng shot_clips chỉ dùng S01 & S03
    plan = TimeLockPlan(
        source_duration_sec=12.0,
        total_duration_sec=5.0,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                timeline_start=0.0,
                timeline_end=5.0,
                duration_sec=5.0,
                orig_src_start=0.0,
                orig_src_end=12.0,
                eff_src_start=0.0,
                eff_src_end=12.0,
                shot_ids=["S01", "S03"],
                shot_clips=[
                    ShotClip(shot_id="S01", src_start=0.0, src_end=5.0, timeline_dur=2.5),
                    ShotClip(shot_id="S03", src_start=8.0, src_end=12.0, timeline_dur=2.5),
                ],
                is_single_shot=False,
            )
        ],
    )
    rep = run_viralls_preflight(proj, clip, plan, out_dir=tmp_path)
    assert rep.ok is True
    assert not any(i.code == "BANNED_SHOT_OVERLAP" for i in rep.issues)


def test_v53_audio_evidence_tags_blocks_host_speech_and_smooth_opening(tmp_path: Path) -> None:
    # Dựng source 6s: 0-2.5s im/tiếng host, 2.5-5.0s tiếng động cơ lớn (-6dB), 5.0-6.0s im
    src = tmp_path / "evidence_src.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=15:duration=6.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=280:sample_rate=16000:duration=6.0",
            "-af",
            "volume=enable='between(t,2.5,5.0)':volume=4.0,volume=enable='lt(t,2.5)':volume=1.5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(src),
        ],
        timeout=30.0,
    )
    raw_shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25),
        ShotInfo(shot_id="S02", start=2.5, end=5.0, mid=3.75),
        ShotInfo(shot_id="S03", start=5.0, end=6.0, mid=5.5),  # shot vụn < 1.4s
    ]
    tagged = analyze_shot_audio_highlights(
        src,
        raw_shots,
        speech_intervals=[(0.0, 2.0)],  # S01 host speech, S02 cách vùng thoại 0.5s > guard 0.35s
    )
    assert tagged[0].audio_tag == "host_speech"
    assert tagged[1].audio_tag == "clean_action"
    assert tagged[1].peak_dbfs is not None and tagged[1].peak_dbfs > -18.0

    # Nếu beat đòi pause_listen trực tiếp lên S01 (host_speech) -> timelock phải khóa / né sang S02
    beats = [
        VirallsBeat(
            id="b01",
            beat_role="evidence",
            intensity=4,
            shot_ids=["S01"],
            src_start=0.0,
            src_end=2.5,
            orig_audio_mode="pause_listen",
            evidence_mode="source_audio",
            voice="",
        )
    ]
    plan = build_timelock_plan(beats, source_duration_sec=6.0, voice_durations={}, shots=tagged)
    assert plan.beats[0].shot_ids == ["S02"]
    assert plan.beats[0].orig_audio_mode == "pause_listen"

    # Nếu toàn bộ shot là host_speech -> bắt buộc tắt pause_listen sang mute + sfx_evidence
    all_host = [s.model_copy(update={"audio_tag": "host_speech"}) for s in tagged]
    plan_host = build_timelock_plan(
        beats, source_duration_sec=6.0, voice_durations={}, shots=all_host
    )
    assert plan_host.beats[0].orig_audio_mode == "mute"
    assert plan_host.beats[0].evidence_mode == "sfx_evidence"


def test_v54_audio_leak_eradication_blocks_clean_quote_and_edge_speech(tmp_path: Path) -> None:
    # Clip mô phỏng voiceover essay (> 45% mật độ thoại) + 900Hz nhấp nhô (mod > 0.3)
    src = tmp_path / "vo_essay.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x568:rate=15:duration=8.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=900:sample_rate=16000:duration=8.0",
            "-af",
            "tremolo=f=4.5:d=0.9,volume=4.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(src),
        ],
        timeout=30.0,
    )
    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.0, mid=1.0),
        ShotInfo(shot_id="S02", start=2.0, end=4.0, mid=3.0),  # nằm trong đoạn thoại 0..4.2s
        ShotInfo(shot_id="S03", start=4.15, end=5.5, mid=4.8),  # cách thoại 0.05s (< 0.35s guard)
        ShotInfo(shot_id="S04", start=5.5, end=7.5, mid=6.5),  # dải giọng 900Hz nhấp nhô âm tiết
    ]
    tagged = analyze_shot_audio_highlights(
        src,
        shots,
        speech_intervals=[(0.0, 2.5), (2.6, 4.1)],  # >50% nguồn là thoại (voiceover_essay=True)
    )
    # Tuyệt đối KHÔNG trả về clean_quote hay clean_action cho bất kỳ shot nào ở đây
    assert all(s.audio_tag != "clean_quote" for s in tagged)
    assert all(s.audio_tag != "clean_action" for s in tagged)

    beats = [
        VirallsBeat(
            id="b01",
            beat_role="evidence",
            intensity=4,
            shot_ids=["S03"],
            src_start=4.15,
            src_end=5.5,
            orig_audio_mode="pause_listen",
            evidence_mode="source_audio",
            voice="",
        )
    ]
    plan = build_timelock_plan(beats, source_duration_sec=8.0, voice_durations={}, shots=tagged)
    assert plan.beats[0].orig_audio_mode == "mute"


def test_v541_timelock_global_unique_cluster_lock_and_drops_silent_dead_beats() -> None:
    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25, visual_cluster_id="C01"),
        ShotInfo(shot_id="S02", start=2.5, end=5.0, mid=3.75, visual_cluster_id="C01"),  # trùng C01
        ShotInfo(shot_id="S03", start=5.0, end=7.5, mid=6.25, visual_cluster_id="C02"),
        ShotInfo(shot_id="S04", start=7.5, end=10.0, mid=8.75, visual_cluster_id="C03"),
    ]
    beats = [
        VirallsBeat(
            id="b01",
            beat_role="hook",
            intensity=4,
            shot_ids=["S01"],
            src_start=0.0,
            src_end=2.5,
            voice="Mở đầu.",
        ),
        VirallsBeat(
            id="b02",
            beat_role="twist",
            intensity=3,
            shot_ids=["S02"],
            src_start=2.5,
            src_end=5.0,
            orig_audio_mode="pause_listen",
            evidence_mode="none",
            voice="",  # mọi shot đều host_speech hoặc hết clean_action -> hạ mute & bị drop
        ),
        VirallsBeat(
            id="b03",
            beat_role="payoff",
            intensity=4,
            shot_ids=["S02"],  # trùng cụm C01 -> timelock phải chọn S03/S04
            src_start=2.5,
            src_end=5.0,
            voice="Kết bài.",
        ),
    ]
    tagged_all_host = [s.model_copy(update={"audio_tag": "host_speech"}) for s in shots]
    plan = build_timelock_plan(
        beats,
        source_duration_sec=10.0,
        voice_durations={"b01": 1.6, "b03": 1.6},
        shots=tagged_all_host,
    )
    assert all(
        (b.voice or "").strip() or b.orig_audio_mode != "mute" or b.evidence_mode == "sfx_evidence"
        for b in plan.beats
    )
    assert [b.beat_id for b in plan.beats] == ["b01", "b03"]
    used_sids = [sid for b in plan.beats for sid in b.shot_ids]
    c_map = {s.shot_id: s.visual_cluster_id for s in shots}
    used_cids = [c_map[sid] for sid in used_sids]
    assert len(used_sids) == len(set(used_sids))
    assert len(used_cids) == len(set(used_cids))


def test_v55_timelock_hold_cap_and_wikimedia_bypass(tmp_path: Path) -> None:
    from PIL import Image

    from hbt.viralls.timelock import MAX_VISUAL_HOLD_S, compute_max_visual_cluster_hold_s

    wiki_img = tmp_path / "veyron_white.jpg"
    Image.new("RGB", (800, 450), (220, 225, 235)).save(wiki_img)

    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=3.2, mid=1.6, visual_cluster_id="C01"),
        ShotInfo(shot_id="S02", start=3.2, end=6.4, mid=4.8, visual_cluster_id="C02"),
        ShotInfo(shot_id="S03", start=6.4, end=10.0, mid=8.2, visual_cluster_id="C03"),
    ]
    beats = [
        VirallsBeat(
            id="b01",
            beat_role="hook",
            intensity=4,
            shot_ids=["S01"],
            src_start=0.0,
            src_end=3.2,
            voice="Lời thoại beat đầu rất dài hơn bốn giây rưỡi cần chia hai cảnh.",
        ),
        VirallsBeat(
            id="b02",
            beat_role="setup",
            intensity=2,
            src_start=3.2,
            src_end=6.4,
            voice="Ảnh tư liệu Wikimedia minh họa xe trắng.",
            visual_source="wikimedia_photo",
            broll_image_path=str(wiki_img),
            broll_credit="Wikimedia",
        ),
        VirallsBeat(
            id="b03",
            beat_role="payoff",
            intensity=3,
            shot_ids=["S03"],
            src_start=6.4,
            src_end=10.0,
            voice="Chốt lại.",
        ),
    ]
    plan = build_timelock_plan(
        beats,
        source_duration_sec=10.0,
        voice_durations={"b01": 5.6, "b02": 3.0, "b03": 2.0},
        shots=shots,
    )
    assert plan.beats[0].shot_clips and len(plan.beats[0].shot_clips) >= 2
    assert plan.beats[1].visual_source == "wikimedia_photo"
    assert plan.beats[1].shot_ids == []
    assert plan.beats[1].shot_clips == []
    assert plan.beats[2].shot_ids == ["S03"]
    assert compute_max_visual_cluster_hold_s(plan, shots) <= MAX_VISUAL_HOLD_S


def test_v551_final_wikimedia_beat_over_4_5s_splits_and_no_shot_repeat(tmp_path: Path) -> None:
    from PIL import Image

    from hbt.viralls.timelock import MAX_VISUAL_HOLD_S, compute_max_visual_cluster_hold_s

    wiki_1 = tmp_path / "ferrari_488.jpg"
    wiki_2 = tmp_path / "ferrari_458.jpg"
    Image.new("RGB", (800, 450), (200, 30, 35)).save(wiki_1)
    Image.new("RGB", (800, 450), (35, 70, 190)).save(wiki_2)

    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=3.2, mid=1.6, visual_cluster_id="C01"),
        ShotInfo(shot_id="S02", start=3.2, end=6.4, mid=4.8, visual_cluster_id="C02"),
    ]
    beats = [
        VirallsBeat(
            id="b01",
            slot_type="hook_bait",
            beat_role="hook",
            shot_ids=["S01"],
            src_start=0.0,
            src_end=3.2,
            voice="Mở đầu.",
        ),
        VirallsBeat(
            id="b02",
            slot_type="twist_reveal",
            beat_role="twist",
            shot_ids=["S02"],
            src_start=3.2,
            src_end=6.4,
            voice="Bẻ lái.",
        ),
        VirallsBeat(
            id="b03",
            slot_type="closing_payoff",
            beat_role="payoff",
            src_start=6.4,
            src_end=10.0,
            voice="Beat cuối dài bảy giây rưỡi dùng Wikimedia phải tự chia đôi dưới bốn giây rưỡi.",
            visual_source="wikimedia_photo",
            broll_image_path=str(wiki_1),
            broll_secondary_image_path=str(wiki_2),
            broll_credit="Ferrari 488",
        ),
    ]
    plan = build_timelock_plan(
        beats,
        source_duration_sec=10.0,
        voice_durations={"b01": 2.4, "b02": 2.4, "b03": 7.0},
        shots=shots,
    )
    last_beat = plan.beats[-1]
    assert len(last_beat.broll_segments) == 2
    assert last_beat.broll_segments[0].image_path == str(wiki_1)
    assert last_beat.broll_segments[1].image_path == str(wiki_2)
    assert all(seg.timeline_dur <= MAX_VISUAL_HOLD_S for seg in last_beat.broll_segments)
    assert compute_max_visual_cluster_hold_s(plan, shots) <= MAX_VISUAL_HOLD_S
    used_sids = [sid for b in plan.beats for sid in b.shot_ids]
    assert len(used_sids) == len(set(used_sids))

    # Beat source_video > 4.5s không có broll_image_path vẫn tự chia đôi qua shot sạch dư
    src_shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25, visual_cluster_id="C01"),
        ShotInfo(shot_id="S02", start=2.5, end=8.0, mid=5.25, visual_cluster_id="C02"),
        ShotInfo(shot_id="S03", start=8.0, end=9.2, mid=8.6, visual_cluster_id="C03"),
        ShotInfo(shot_id="S04", start=9.2, end=12.0, mid=10.6, visual_cluster_id="C04"),
    ]
    src_beats = [
        VirallsBeat(id="b01", shot_ids=["S01"], src_start=0.0, src_end=2.5, voice="Một."),
        VirallsBeat(
            id="b02",
            shot_ids=["S02"],
            src_start=2.5,
            src_end=8.0,
            voice="Beat giữa dài hơn năm giây không ảnh phụ.",
        ),
        VirallsBeat(id="b03", shot_ids=["S04"], src_start=9.2, src_end=12.0, voice="Cuối."),
    ]
    plan_src = build_timelock_plan(
        src_beats,
        source_duration_sec=12.0,
        voice_durations={"b01": 2.0, "b02": 5.2, "b03": 2.2},
        shots=src_shots,
    )
    assert len(plan_src.beats[1].shot_clips) == 2
    assert compute_max_visual_cluster_hold_s(plan_src, src_shots) <= MAX_VISUAL_HOLD_S
