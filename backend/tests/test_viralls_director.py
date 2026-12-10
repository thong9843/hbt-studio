"""Unit test Tầng 1 Director (TruthAnchor 5 ô, fallback 3.6->3.5->3.1, StoryPlan bất biến)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path

import httpx
import pytest

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.viralls.director.blueprint import (
    compute_density_capped_preset,
    detect_dangling_anaphora,
    detect_early_spoiler,
    resolve_viralls_director_model,
    should_lock_source_video_only,
    validate_viral_blueprint,
)
from hbt.viralls.director.story_director import (
    detect_off_brand_transcript_shots,
    draft_spoken_narrative,
    extract_clean_facts,
    generate_viralls_script,
    normalize_updated_beats,
    story_plan_from_project,
)
from hbt.viralls.models import (
    ScriptMeta,
    ShotInfo,
    SourceMeta,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
)


def _make_sample_video(path: Path, duration: float = 16.0) -> Path:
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
            f"color=c=0x162238:s=320x180:d={duration:.1f}:r=15",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
    )
    return path


def test_director_model_fallback_chain_never_uses_2x() -> None:
    chain = resolve_viralls_director_model("gemini-3.6-flash")
    assert chain == ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert all("gemini-2." not in m for m in chain)
    assert resolve_viralls_director_model("gemini-3.5-flash-lite") == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]


def test_truth_anchor_blueprint_and_spoiler_anaphora_gates() -> None:
    bad_anaphora = [
        {"id": "b01", "slot_type": "hook_bait", "voice": "Sự cố phanh này khiến ai cũng sững sờ."}
    ]
    assert detect_dangling_anaphora(bad_anaphora)

    good_raw = {
        "headline_text": "SỰ THẬT FERRARI TRIỆU HỒI",
        "story_blueprint": {
            "narrative_mode": "truth_decode",
            "central_subject": "Ferrari 458 và 488",
            "false_expectation_setup": (
                "Nhiều người tưởng siêu xe trăm tỷ thì phanh không bao giờ lỗi."
            ),
            "hidden_twist": (
                "Hãng Ferrari phải triệu hồi toàn cầu vì nắp dầu phanh dễ mất áp suất."
            ),
            "real_truth_payoff": "Linh kiện nắp bình dầu phanh có thể nứt làm mất áp suất phanh.",
            "closing_punch": "Đôi khi an toàn cả cỗ máy trăm tỷ nằm ở một nắp nhựa nhỏ.",
            "banned_in_pre_reveal": ["triệu hồi toàn cầu", "nắp dầu phanh", "mất áp suất"],
            "verified_facts": [
                {
                    "id": "F1",
                    "fact": "23.000 xe Ferrari bị đưa vào diện kiểm tra năm 2022.",
                    "source_evidence": "Hồ sơ an toàn NHTSA 2022",
                },
                {
                    "id": "F2",
                    "fact": "Nắp bình dầu phanh không thoát khí gây mất áp suất.",
                    "source_evidence": "Thông báo triệu hồi Ferrari",
                },
            ],
        },
        "beats": [
            {
                "id": "b01",
                "slot_type": "hook_bait",
                "beat_role": "hook",
                "visual_intent": "Siêu xe Ferrari lăn bánh ngoài đường",
                "voice": "Siêu xe Ferrari giá hàng chục tỷ đồng có thật sự hoàn hảo tuyệt đối?",
            },
            {
                "id": "b02",
                "slot_type": "setup_misdirect",
                "beat_role": "setup",
                "visual_intent": "Khoang động cơ siêu xe hào nhoáng",
                "voice": "Ai cũng nghĩ chỉ xe phổ thông giá rẻ mới hay phải sửa lỗi nhà máy.",
            },
            {
                "id": "b03",
                "slot_type": "tension_clue",
                "beat_role": "build",
                "fact_ids": ["F1"],
                "visual_intent": "Cận cảnh hệ thống kiểm định an toàn",
                "voice": "Nhưng hồ sơ an toàn năm 2022 lại ghi nhận 23.000 xe bị kiểm tra.",
            },
            {
                "id": "b04",
                "slot_type": "twist_reveal",
                "beat_role": "twist",
                "fact_ids": ["F2"],
                "visual_intent": "Khoang bình dầu phanh Ferrari",
                "voice": "Hãng Ferrari phát lệnh triệu hồi toàn cầu vì nắp dầu phanh mất áp suất.",
            },
            {
                "id": "b05",
                "slot_type": "closing_payoff",
                "beat_role": "payoff",
                "visual_intent": "Cận cảnh logo ngựa chồm Ferrari",
                "voice": "An toàn của cả cỗ máy trăm tỷ đôi khi phụ thuộc một linh kiện nhỏ.",
            },
        ],
    }
    res_ok = validate_viral_blueprint(
        good_raw,
        narrative_mode="truth_decode",
        duration_sec=30.0,
        target_duration_preset="short_30s",
    )
    assert res_ok["ok"], res_ok["issues"]

    spoiled_bp = {**good_raw["story_blueprint"], "narrative_mode": "plot_twist_misdirect"}
    spoiled_hook = {
        **good_raw["beats"][0],
        "voice": "Hóa ra nắp bình dầu phanh có thể nứt làm mất áp suất!",
    }
    spoiled = {
        **good_raw,
        "story_blueprint": spoiled_bp,
        "beats": [spoiled_hook, *good_raw["beats"][1:]],
    }
    assert detect_early_spoiler(spoiled["story_blueprint"], spoiled["beats"])
    res_bad = validate_viral_blueprint(
        spoiled, narrative_mode="plot_twist_misdirect", duration_sec=30.0
    )
    assert res_bad["ok"] is False


def test_density_cap_and_source_video_lock() -> None:
    eff_preset, _cfg, capped = compute_density_capped_preset(
        "[0s] Ferrari lỗi nắp dầu phanh.", "deep_180s"
    )
    assert capped is True
    assert eff_preset in ("short_30s", "short_45s")

    assert (
        should_lock_source_video_only(
            source_duration_sec=35.0, src_aspect=9 / 16, narrative_mode="plot_twist_misdirect"
        )
        is True
    )
    assert (
        should_lock_source_video_only(
            source_duration_sec=60.0, src_aspect=16 / 9, narrative_mode="truth_decode"
        )
        is False
    )


def test_generate_viralls_script_two_pass_and_frozen_story_plan(tmp_path: Path) -> None:
    src = _make_sample_video(tmp_path / "src.mp4", duration=16.0)
    shots = [
        ShotInfo(
            shot_id=f"S0{i}",
            start=i * 3.0,
            end=(i + 1) * 3.0,
            mid=i * 3.0 + 1.5,
            visual_cluster_id=f"C{i}",
        )
        for i in range(5)
    ]

    pass1_json = {
        "headline_text": "CÚ LẬT ĐỨNG TIM TRÊN ĐƯỜNG ĐUA",
        "thumbnail_hook": "CÚ LẬT ĐỨNG TIM",
        "hero_beat_id": "b04",
        "story_blueprint": {
            "narrative_mode": "plot_twist_misdirect",
            "central_subject": "Tay đua xe mô hình",
            "misdirect_premise": "Khán giả tưởng chiếc xe thật đang lao ra khỏi đường đua.",
            "hidden_twist": "Thực chất đó chỉ là mô hình tỷ lệ nhỏ đặt ngay trước ống kính.",
            "closing_payoff": "Góc máy thông minh đủ đánh lừa mọi giác quan.",
            "banned_in_pre_reveal": ["mô hình", "tỷ lệ nhỏ"],
        },
        "beats": [
            {
                "id": "b01",
                "slot_type": "hook_bait",
                "beat_role": "hook",
                "voice": "Cú bẻ lái ở khúc cua tử thần này khiến ai xem cũng phải nín thở.",
                "intensity": 5,
            },
            {
                "id": "b02",
                "slot_type": "setup_misdirect",
                "beat_role": "setup",
                "voice": "Chiếc xe đua đang lao thẳng về phía rào chắn với tốc độ chóng mặt.",
                "intensity": 2,
            },
            {
                "id": "b03",
                "slot_type": "tension_clue",
                "beat_role": "build",
                "voice": "Bỗng một bàn tay khổng lồ xuất hiện ngay cạnh mép đường nhựa.",
                "intensity": 3,
            },
            {
                "id": "b04",
                "slot_type": "twist_reveal",
                "beat_role": "twist",
                "voice": "Hóa ra cả chiếc xe đua đó chỉ là mô hình đặt trước ống kính.",
                "intensity": 5,
            },
            {
                "id": "b05",
                "slot_type": "closing_payoff",
                "beat_role": "payoff",
                "voice": "Chỉ một thay đổi phối cảnh đã biến đồ chơi thành phim hành động.",
                "intensity": 2,
            },
        ],
    }
    pass2_json = {
        "headline_text": "CÚ LẬT ĐỨNG TIM TRÊN ĐƯỜNG ĐUA",
        "hero_beat_id": "b04",
        "spoiler_shot_ids": ["S04"],
        "beats": [
            {
                "id": "b01",
                "shot_ids": ["S00"],
                "visual_source": "source_video",
                "impact_fx": "none",
            },
            {
                "id": "b02",
                "shot_ids": ["S01"],
                "visual_source": "source_video",
                "impact_fx": "none",
            },
            {
                "id": "b03",
                "shot_ids": ["S02"],
                "visual_source": "source_video",
                "impact_fx": "none",
            },
            {
                "id": "b04",
                "shot_ids": ["S04"],
                "visual_source": "source_video",
                "impact_fx": "freeze_red_callout",
                "callout_text": "MÔ HÌNH!",
            },
            {
                "id": "b05",
                "shot_ids": ["S03"],
                "visual_source": "source_video",
                "impact_fx": "none",
            },
        ],
    }
    stage_a_json = {
        "central_subject": "Model race car",
        "core_thesis": "Góc máy cận đánh lừa khán giả tưởng xe đua thật.",
        "false_expectation_setup": "Chiếc xe đua đang lao thẳng về rào chắn.",
        "verified_facts": [
            {"id": "F1", "fact": "Đây chỉ là mô hình tỷ lệ nhỏ.", "timestamp_sec": 9.0}
        ],
        "tradeoffs_or_twist": ["Góc quay cực thấp biến mô hình thành thật."],
        "punchy_quote_candidates": [],
    }
    stage_b_text = (
        "Cú bẻ lái ở khúc cua tử thần này khiến ai xem cũng phải nín thở. "
        "Chiếc xe đua đang lao thẳng về phía rào chắn với tốc độ chóng mặt. "
        "Bỗng một bàn tay khổng lồ xuất hiện ngay cạnh mép đường nhựa. "
        "Hóa ra cả chiếc xe đua đó chỉ là mô hình đặt trước ống kính. "
        "Chỉ một thay đổi phối cảnh đã biến đồ chơi thành phim hành động."
    )
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        idx = len(calls)
        if idx == 1:
            txt = json.dumps(stage_a_json)
        elif idx == 2:
            txt = stage_b_text
        elif idx == 3:
            txt = json.dumps(pass1_json)
        else:
            txt = json.dumps(pass2_json)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": txt}]}}]})

    res = generate_viralls_script(
        src,
        SourceMeta(url="https://youtube.com/shorts/demo", duration_sec=16.0, shots=shots),
        tone="shock_twist",
        narrative_mode="plot_twist_misdirect",
        validate_blueprint_retry=False,
        contact_sheet_path=tmp_path / "cs.jpg",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
    )
    assert len(calls) == 4
    assert res.central_subject == "Model race car"
    assert res.spoken_narrative == stage_b_text
    assert len(res.beats) == 5
    assert res.hero_beat_id == "b04"

    meta_s = ScriptMeta(
        story_blueprint=res.story_blueprint, director_model_used=res.director_model_used
    )
    proj = VirallsProject(
        slug="test-freeze",
        source=SourceMeta(url="https://youtube.com/shorts/demo", duration_sec=16.0, shots=shots),
        style=VirallsStyle(headline_text=res.headline_text, narrative_mode="plot_twist_misdirect"),
        script_meta=meta_s,
        beats=res.beats,
    )
    plan = story_plan_from_project(proj)
    assert len(plan.beats) == 5
    assert all(
        b.display_tokens and b.spoken_syllables and len(b.token_map) == len(b.display_tokens)
        for b in plan.beats
    )
    with pytest.raises(FrozenInstanceError):
        plan.headline_text = "mutate"  # type: ignore[misc]

    clamped, _ = normalize_updated_beats(
        [
            VirallsBeat(id="b01", intensity=5, src_start=0.0, src_end=25.0),
            VirallsBeat(
                id="b02", intensity=5, src_start=1.0, src_end=4.0, impact_fx="freeze_red_callout"
            ),
            VirallsBeat(id="b03", intensity=5, src_start=4.0, src_end=7.0),
        ],
        duration_sec=16.0,
    )
    assert clamped[0].src_start == 0.0 and clamped[0].src_end == 16.0
    assert sum(1 for b in clamped if b.intensity == 5) == 2
    assert clamped[1].impact_fx == "freeze_red_callout"


def test_off_topic_brand_banned_ids_propagate_to_hard_ban(tmp_path: Path) -> None:
    src = _make_sample_video(tmp_path / "ferrari.mp4", duration=12.0)
    shots = [
        ShotInfo(
            shot_id="S01",
            start=0.0,
            end=3.0,
            mid=1.5,
            source_transcript="Ferrari luôn nổi tiếng với thiết kế Pininfarina.",
        ),
        ShotInfo(
            shot_id="S02",
            start=3.0,
            end=6.0,
            mid=4.5,
            source_transcript="Studio tạo nên những mẫu xe điện tương lai.",
        ),
        ShotInfo(
            shot_id="S03",
            start=6.0,
            end=9.0,
            mid=7.5,
            source_transcript="Như mẫu xe điện VinFast VF 8 chạy ngoài đường.",
        ),
    ]
    assert detect_off_brand_transcript_shots(shots, "Sự thật thiết kế Ferrari") == ["S02", "S03"]

    pass1 = {
        "headline_text": "SỰ THẬT THIẾT KẾ FERRARI",
        "story_blueprint": {
            "narrative_mode": "truth_decode",
            "central_subject": "Ferrari",
            "verified_facts": [{"id": "F1", "fact": "Ferrari tự thiết kế."}],
            "real_truth_payoff": "Ferrari Styling Center.",
            "closing_punch": "Độc lập hoàn toàn.",
        },
        "beats": [
            {
                "id": "b01",
                "slot_type": "hook_bait",
                "beat_role": "hook",
                "voice": "Vì sao Ferrari thay đổi thiết kế?",
                "visual_intent": "Ferrari",
            },
            {
                "id": "b02",
                "slot_type": "twist_reveal",
                "beat_role": "twist",
                "fact_ids": ["F1"],
                "voice": "Ferrari lập trung tâm riêng.",
                "visual_intent": "Ferrari",
            },
            {
                "id": "b03",
                "slot_type": "closing_payoff",
                "beat_role": "payoff",
                "voice": "Kỷ nguyên mới của Ferrari.",
                "visual_intent": "Ferrari",
            },
        ],
    }
    pass2 = {
        "off_topic_brand_banned_ids": ["S03"],
        "beats": [
            {"id": "b01", "shot_ids": ["S01"], "visual_source": "source_video"},
            {"id": "b02", "shot_ids": ["S03"], "visual_source": "source_video"},
            {"id": "b03", "shot_ids": ["S02"], "visual_source": "source_video"},
        ],
    }
    stage_a = {
        "central_subject": "Ferrari",
        "core_thesis": "Ferrari lập trung tâm thiết kế riêng.",
        "verified_facts": [{"id": "F1", "fact": "Ferrari tự thiết kế."}],
        "tradeoffs_or_twist": ["Rời Pininfarina để tự chủ thiết kế."],
        "punchy_quote_candidates": [],
    }
    stage_b = (
        "Vì sao Ferrari thay đổi thiết kế? Ferrari lập trung tâm riêng. Kỷ nguyên mới của Ferrari."
    )
    calls: list[int] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        calls.append(1)
        n = len(calls)
        txt = (
            json.dumps(stage_a)
            if n == 1
            else (stage_b if n == 2 else (json.dumps(pass1) if n == 3 else json.dumps(pass2)))
        )
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": txt}]}}]})

    res = generate_viralls_script(
        src,
        SourceMeta(url="https://youtube.com/watch?v=fer", duration_sec=12.0, shots=shots),
        tone="myth_reveal",
        narrative_mode="truth_decode",
        validate_blueprint_retry=False,
        contact_sheet_path=tmp_path / "cs.jpg",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
    )
    assert "S03" in res.off_topic_brand_banned_ids
    assert "S02" in res.off_topic_brand_banned_ids
    proj = VirallsProject(
        slug="fer-ban",
        source=SourceMeta(
            url="https://youtube.com/watch?v=fer",
            duration_sec=12.0,
            shots=shots,
            banned_shot_ids=res.banned_shot_ids,
        ),
        style=VirallsStyle(headline_text=res.headline_text, narrative_mode="truth_decode"),
        script_meta=ScriptMeta(
            story_blueprint=res.story_blueprint,
            off_topic_brand_banned_ids=res.off_topic_brand_banned_ids,
        ),
        beats=res.beats,
    )
    sp = story_plan_from_project(proj)
    assert "S03" in sp.hard_banned_shot_ids
    assert "S02" in sp.hard_banned_shot_ids


def test_three_stage_director_asr_cleanup_plain_text_and_pause_listen_quote(tmp_path: Path) -> None:
    src = _make_sample_video(tmp_path / "crv.mp4", duration=20.0)
    shots = [
        ShotInfo(shot_id=f"S0{i + 1}", start=i * 4.0, end=(i + 1) * 4.0, mid=i * 4.0 + 2.0)
        for i in range(5)
    ]
    seen_configs: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body_json = json.loads(req.content.decode("utf-8"))
        seen_configs.append(body_json.get("generationConfig", {}))
        idx = len(seen_configs)
        if idx == 1:
            txt = json.dumps(
                {
                    "central_subject": "Honda CR-V",
                    "core_thesis": "400 triệu nên chọn Honda CR-V cũ rộng rãi hay xe hạng B mới.",
                    "false_expectation_setup": "Xe cũ tầm 400 triệu thường bị ngại tốn xăng.",
                    "verified_facts": [
                        {
                            "id": "F1",
                            "fact": "Có chế độ tiết kiệm nhiên liệu ECON và khoang sau cực rộng.",
                            "timestamp_sec": 4.0,
                            "source_evidence": "00:04",
                        }
                    ],
                    "tradeoffs_or_twist": ["Thay cả dàn gầm/lốp tốn khoảng 9 triệu sau 10 năm."],
                    "punchy_quote_candidates": [
                        {
                            "quote": "Thay cả bộ mất 9 triệu, thế thôi hết rồi.",
                            "start_sec": 8.0,
                            "end_sec": 11.0,
                            "lead_in_hint": "Chủ xe chia sẻ thẳng thắn chi phí bảo dưỡng:",
                        }
                    ],
                }
            )
        elif idx == 2:
            txt = (
                "Cầm 400 triệu nên mua Honda CR-V cũ hay xe hạng B mới? "
                "Dù đời 2013–2014, mẫu xe này rộng vượt trội và giữ chi phí hợp lý. "
                "Tuy nhiên bạn vẫn phải dự trù khoảng 9 triệu thay thế đồ gầm. "
                "Hợp người cần xe gia đình rộng, còn chuộng bảo hành mới hãy chọn hạng B."
            )
        elif idx == 3:
            txt = json.dumps(
                {
                    "headline_text": "400 TRIỆU CHỌN CR-V CŨ HAY XE HẠNG B MỚI",
                    "thumbnail_hook": "CR-V CŨ 400 TRIỆU",
                    "hero_beat_id": "b03",
                    "story_blueprint": {
                        "narrative_mode": "truth_decode",
                        "central_subject": "Honda CR-V",
                        "verified_facts": [{"id": "F1", "fact": "Rộng hơn xe hạng B mới."}],
                        "real_truth_payoff": "Khoảng 9 triệu bảo dưỡng gầm.",
                        "closing_punch": "Hợp gia đình cần rộng.",
                    },
                    "beats": [
                        {
                            "id": "b01",
                            "slot_type": "hook_bait",
                            "beat_role": "hook",
                            "voice": "Cầm 400 triệu nên mua Honda CR-V cũ hay xe hạng B mới?",
                            "visual_intent": "Honda CR-V ngoài đường",
                        },
                        {
                            "id": "b02",
                            "slot_type": "tension_clue",
                            "beat_role": "build",
                            "fact_ids": ["F1"],
                            "voice": "Mẫu SUV này có không gian rộng vượt trội trong phân khúc.",
                            "visual_intent": "Khoang sau Honda CR-V",
                        },
                        {
                            "id": "b03",
                            "slot_type": "twist_reveal",
                            "beat_role": "twist",
                            "fact_ids": ["F1"],
                            "voice": "Điểm đánh đổi là phải dự trù khoảng 9 triệu làm gầm.",
                            "visual_intent": "Honda CR-V bảo dưỡng",
                        },
                        {
                            "id": "b04",
                            "slot_type": "closing_payoff",
                            "beat_role": "payoff",
                            "voice": "Gia đình cần rộng chọn CR-V, chuộng xe mới chọn hạng B.",
                            "visual_intent": "Honda CR-V 2014",
                        },
                    ],
                }
            )
        else:
            txt = json.dumps(
                {
                    "talking_head_cabin_ids": ["S01"],
                    "banned_shot_ids": [],
                    "beats": [
                        {"id": "b01", "shot_ids": ["S02"], "visual_source": "source_video"},
                        {"id": "b02", "shot_ids": ["S02"], "visual_source": "source_video"},
                        {"id": "b03", "shot_ids": ["S04"], "visual_source": "source_video"},
                        {"id": "b04", "shot_ids": ["S05"], "visual_source": "source_video"},
                    ],
                }
            )
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": txt}]}}]})

    res = generate_viralls_script(
        src,
        SourceMeta(
            url="https://youtube.com/watch?v=5HnUlWas1ok",
            story_angle="So sánh mua Honda CR-V cũ tầm 400 triệu với xe hạng B mới",
            duration_sec=20.0,
            source_has_speech=True,
            shots=shots,
        ),
        tone="myth_reveal",
        narrative_mode="truth_decode",
        story_angle="So sánh mua Honda CR-V cũ tầm 400 triệu với xe hạng B mới",
        validate_blueprint_retry=False,
        contact_sheet_path=tmp_path / "cs.jpg",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
    )
    # Stage B (index 1) MUST NOT request responseMimeType == application/json
    assert "responseMimeType" not in seen_configs[1]
    assert seen_configs[0].get("responseMimeType") == "application/json"
    assert res.central_subject == "Honda CR-V"
    assert res.talking_head_cabin_shot_ids == ["S01"]
    assert shots and any(s.shot_id == "S01" and s.is_talking_head_cabin for s in res.shots)
    pause_beats = [b for b in res.beats if b.orig_audio_mode == "pause_listen"]
    assert len(pause_beats) == 1
    assert 2.5 <= (pause_beats[0].src_end - pause_beats[0].src_start) <= 3.5

    # Test exportability of extract_clean_facts & draft_spoken_narrative standalone
    cf, _ = extract_clean_facts(
        SourceMeta(url="u", duration_sec=20.0),
        20.0,
        "[2s] icon philip đề và",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {"central_subject": "Honda CR-V", "core_thesis": "Test"}
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        ),
    )
    assert cf["central_subject"] == "Honda CR-V"
    prose, _ = draft_spoken_narrative(
        cf,
        20.0,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"parts": [{"text": "**Mở:** Văn nói tự nhiên."}]}}]
                },
            )
        ),
    )
    assert prose == "Mở: Văn nói tự nhiên."
