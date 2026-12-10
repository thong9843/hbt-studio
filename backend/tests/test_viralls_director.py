"""Unit test cho AI Vision Director, Contact Sheet, PacingGovernor & chuẩn hóa tiếng Việt."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
from PIL import Image, ImageDraw

from hbt.shared.asset_director.models import PacingPolicy
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.viralls.ingest import fetch_reference_snippets
from hbt.viralls.models import ShotInfo, SourceMeta, VirallsBeat, VirallsProject, VirallsStyle
from hbt.viralls.preflight import run_viralls_preflight
from hbt.viralls.vision_director import (
    _is_junk_transition_tile,
    _offline_fallback_script,
    apply_banned_shot_cap,
    compute_three_act_stats,
    extract_shot_contact_sheet,
    extract_timestamped_contact_sheet,
    generate_viralls_script,
    sanitize_viralls_beats,
)


def _make_synthetic_clip(out_path: Path, duration_s: float = 5.0) -> None:
    """Tạo clip MP4 giả lập 360x640 (5 giây) bằng FFmpeg với resource clamp."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=360x640:rate=15:duration={duration_s:.1f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(out_path),
        ],
        timeout=30.0,
    )


def test_extract_timestamped_contact_sheet(tmp_path: Path) -> None:
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=5.0)

    cs_path = tmp_path / "contact_sheet.jpg"
    meta = extract_timestamped_contact_sheet(clip, cs_path, max_frames=20)

    assert cs_path.is_file()
    assert meta.width <= 1600
    assert 16 <= meta.frame_count <= 20
    assert meta.timestamps_sec[0] == 0.0
    assert meta.timestamps_sec[-1] >= 4.5

    with Image.open(cs_path) as img:
        assert img.size == (meta.width, meta.height)
        # Ô đầu tiên góc trên-trái phải có huy hiệu nền tối + chữ vàng [00:00.0]
        badge_crop = img.crop((6, 6, 80, 28))
        extrema = badge_crop.getextrema()
        assert any(hi > 180 for _, hi in extrema)


def test_sanitize_viralls_beats_clamps_normalizes_and_enforces_pacing() -> None:
    raw_beats = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 5,
            "src_start": -3.0,
            "src_end": 1.2,
            "voice": "mng xem t làm cái này k thể tin nổi 50k luôn",
            "impact_fx": "punch_zoom_shake",
            "focus_xy": (1.5, -0.2),
        },
        {
            "id": "b02",
            "beat_role": "setup",
            "intensity": 5,
            "src_start": 2.0,
            "src_end": 2.2,  # quá ngắn < 0.8s
            "voice": "m nhìn thử dc k nè, T.P và 10k giữ nguyên",
            "impact_fx": "punch_zoom_shake",  # dính liền b01 -> phải hạ xuống slow_push_in
        },
        {
            "id": "b03",
            "beat_role": "impact",
            "intensity": 5,
            "src_start": 4.0,
            "src_end": 7.0,
            "voice": "đoạn này sốc thật sự mng ơi",
            "impact_fx": "freeze_red_callout",
            "callout_text": "CHÚ Ý!",
        },
        {
            "id": "b04",
            "beat_role": "twist",
            "intensity": 5,
            "src_start": 12.0,
            "src_end": 9.0,  # đảo ngược & vượt duration 10.0s
            "voice": "ko ngờ luôn đó",
            "impact_fx": "freeze_red_callout",  # thừa freeze_red_callout thứ 2 -> phải hạ
            "callout_text": "THỪA",
        },
        {
            "id": "b05",
            "beat_role": "reaction",
            "intensity": 3,
            "src_start": 8.0,
            "src_end": 9.8,
            "voice": "nên bị bỏ vì pause_listen",
            "orig_audio_mode": "pause_listen",
            "impact_fx": "none",
        },
    ]

    sanitized, hero_id = sanitize_viralls_beats(
        raw_beats, duration_sec=10.0, hero_beat_id="missing"
    )

    # Kẹp biên thời gian trong [0.0, 10.0] & >= 0.8s
    for b in sanitized:
        assert 0.0 <= b.src_start < b.src_end <= 10.0
        assert round(b.src_end - b.src_start, 2) >= 0.8
        assert 0.0 <= b.focus_xy[0] <= 1.0
        assert 0.0 <= b.focus_xy[1] <= 1.0

    # Chuẩn hóa tiếng Việt viết tắt và giữ nguyên đại lượng bảo vệ
    assert "Mọi người" in sanitized[0].voice or "mọi người" in sanitized[0].voice.lower()
    assert "tao" in sanitized[0].voice
    assert "không" in sanitized[0].voice
    assert "50k" in sanitized[0].voice
    assert "mày" in sanitized[1].voice
    assert "được" in sanitized[1].voice
    assert "T.P" in sanitized[1].voice
    assert "10k" in sanitized[1].voice
    assert sanitized[4].voice == ""  # pause_listen tắt TTS

    # PacingGovernor: <= 2 intensity == 5, <= 1 freeze_red_callout, 0 dính liền mạnh
    assert sum(1 for b in sanitized if b.intensity == 5) <= 2
    assert sum(1 for b in sanitized if b.impact_fx == "freeze_red_callout") <= 1
    strong = {"punch_zoom_shake", "freeze_red_callout"}
    for i in range(1, len(sanitized)):
        assert not (sanitized[i - 1].impact_fx in strong and sanitized[i].impact_fx in strong)

    assert hero_id in {b.id for b in sanitized}


def test_generate_viralls_script_calls_gemini_3_1_flash_lite_vision(tmp_path: Path) -> None:
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=5.0)
    source_meta = SourceMeta(
        url="https://youtube.com/shorts/demo",
        video_id="demo",
        channel_name="Demo Channel",
        channel_handle="@DemoChannel",
        original_title="Chiếc đồng hồ bí ẩn",
        duration_sec=5.0,
    )

    captured_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), body))
        vision_json = {
            "headline_text": "BÍ MẬT ĐỒNG HỒ CỔ",
            "thumbnail_hook": "BÍ MẬT ĐỒNG HỒ",
            "hero_beat_id": "b03",
            "beats": [
                {
                    "id": "b01",
                    "beat_role": "hook",
                    "intensity": 5,
                    "src_start": 3.5,
                    "src_end": 5.0,
                    "voice": "mng nhìn kỹ kim đồng hồ này đi",
                    "orig_audio_mode": "mute",
                    "impact_fx": "punch_zoom_shake",
                    "focus_xy": [0.55, 0.42],
                    "sfx_query": "vine boom",
                },
                {
                    "id": "b02",
                    "beat_role": "setup",
                    "intensity": 2,
                    "src_start": 0.0,
                    "src_end": 1.2,
                    "voice": "Thoạt nhìn nó k khác gì đồ bình thường.",
                    "orig_audio_mode": "low",
                    "impact_fx": "none",
                },
                {
                    "id": "b03",
                    "beat_role": "impact",
                    "intensity": 5,
                    "src_start": 1.2,
                    "src_end": 2.6,
                    "voice": "Nhưng cơ chế bên trong mới gây sốc.",
                    "orig_audio_mode": "mute",
                    "impact_fx": "freeze_red_callout",
                    "focus_xy": [0.60, 0.40],
                    "callout_text": "LÕI VÀNG",
                },
                {
                    "id": "b04",
                    "beat_role": "build",
                    "intensity": 3,
                    "src_start": 2.6,
                    "src_end": 3.6,
                    "voice": "Và cái kết khiến ai cũng bất ngờ.",
                    "orig_audio_mode": "low",
                    "impact_fx": "slow_push_in",
                },
                {
                    "id": "b05",
                    "beat_role": "payoff",
                    "intensity": 3,
                    "src_start": 3.6,
                    "src_end": 5.0,
                    "voice": "Bạn đánh giá sao về thiết kế này?",
                    "orig_audio_mode": "low",
                    "impact_fx": "none",
                },
            ],
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(vision_json)}]}}]},
        )

    res = generate_viralls_script(
        clip,
        source_meta,
        tone="shock_twist",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
        allow_offline_fallback=False,
    )

    assert len(captured_requests) == 2
    p1_url, p1_body = captured_requests[0]
    p2_url, p2_body = captured_requests[1]
    assert "gemini-3.6-flash:generateContent" in p1_url
    assert "gemini-3.6-flash:generateContent" in p2_url
    # Clip ngắn 5.0s + shock_twist (plot_twist_misdirect) gửi kèm Contact Sheet ở Pha 1
    assert any("inlineData" in p for p in p1_body["contents"][0]["parts"])
    p2_parts = p2_body["contents"][0]["parts"]
    assert any("inlineData" in p and p["inlineData"]["mimeType"] == "image/jpeg" for p in p2_parts)

    assert res.used_fallback is False
    assert res.director_model_used == "gemini-3.6-flash"
    assert 5 <= len(res.beats) <= 10
    assert res.hero_beat_id == "b03"
    assert res.thumbnail.focus_xy == (0.6, 0.4)
    assert "mọi người" in res.beats[0].voice.lower()
    assert "không" in res.beats[1].voice.lower()


def test_pacing_policy_for_viralls_leaves_other_engines_intact() -> None:
    viralls_pol = PacingPolicy.for_engine("viralls")
    assert viralls_pol.max_visual_memes == 2
    assert viralls_pol.forbid_consecutive is True

    # Đảm bảo không làm đổi hành vi chatting / postv / stickv
    assert PacingPolicy.for_engine("chatting").max_visual_memes == 4
    assert PacingPolicy.for_engine("postv").max_visual_memes == 4
    assert PacingPolicy.for_engine("stickv").max_visual_memes == 3


def test_v45_sanitize_fallback_strip_enums_and_mute_low() -> None:
    beats = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 5,
            "src_start": 0.0,
            "src_end": 1.5,
            "voice": "Góc nhìn myth_reveal gây shock_twist",
            "orig_audio_mode": "low",
            "impact_fx": "freeze_red_callout",
            "callout_text": "ĐIỂM MẤU CHỐT",
        },
        {
            "id": "b02",
            "beat_role": "payoff",
            "intensity": 2,
            "src_start": 1.5,
            "src_end": 3.0,
            "voice": "",
            "orig_audio_mode": "pause_listen",
            "impact_fx": "none",
        },
    ]
    cleaned, _hero = sanitize_viralls_beats(
        beats,
        duration_sec=4.0,
        source_has_speech=True,
        mute_source_on_vo=True,
        callout_reveal_mode="tease_then_reveal",
    )
    assert cleaned[0].orig_audio_mode == "mute"
    assert "myth_reveal" not in cleaned[0].voice
    assert "shock_twist" not in cleaned[0].voice
    assert cleaned[0].callout_text is None
    assert cleaned[1].orig_audio_mode == "pause_listen"

    cleaned_off, _ = sanitize_viralls_beats(
        beats,
        duration_sec=4.0,
        callout_reveal_mode="off",
    )
    assert cleaned_off[0].impact_fx == "slow_push_in"

    src_meta = SourceMeta(
        url="https://youtube.com/shorts/x",
        original_title=(
            "Chàng trai lái siêu xe Lamborghini đi tốt nghiệp đại học trước hàng trăm sinh viên"
        ),
        duration_sec=10.0,
        source_has_speech=True,
    )
    fb = _offline_fallback_script(src_meta, 10.0, "myth_reveal")
    joined_voice = " ".join(b["voice"] for b in fb["beats"])
    assert "myth_reveal" not in joined_voice
    assert "đi tố?" not in joined_voice
    assert "đi tố " not in joined_voice
    for b in fb["beats"]:
        assert b.get("callout_text") is None
        assert b["orig_audio_mode"] == "mute"


def test_v45_fetch_reference_snippets_and_prompt_with_context(tmp_path: Path) -> None:
    def html_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                "<html><head>"
                '<meta property="og:title" content="Nhân viên showroom xe sang quay clip" />'
                '<meta property="og:description" content="Không phải tự mua Lamborghini." />'
                "</head><body>ok</body></html>"
            ),
        )

    summary = fetch_reference_snippets(
        ["javascript:alert(1)", "https://www.tiktok.com/@duoc2003"],
        transport=httpx.MockTransport(html_handler),
    )
    assert "alert" not in summary
    assert "Nhân viên showroom xe sang" in summary

    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=5.0)
    cs_path = tmp_path / "contact_sheet.jpg"
    Image.new("RGB", (640, 360), (20, 20, 20)).save(cs_path)

    captured_prompts: list[str] = []

    def fail_handler(request: httpx.Request) -> httpx.Response:
        for p in json.loads(request.content)["contents"][0]["parts"]:
            if "text" in p:
                captured_prompts.append(p["text"])
        return httpx.Response(503, text="Upstream unavailable")

    src_meta = SourceMeta(
        url="https://youtube.com/watch?v=DKXRM3C6oYw",
        original_title="Chàng trai đi lễ tốt nghiệp",
        duration_sec=5.0,
        transcript="[0.0s] Đây là xe của showroom chúng tôi đang chào bán",
        source_has_speech=True,
    )
    res = generate_viralls_script(
        clip,
        src_meta,
        tone="shock_twist",
        context_notes="Nhân vật là nhân viên showroom xe sang.",
        reference_urls=["https://www.tiktok.com/@duoc2003"],
        callout_reveal_mode="tease_then_reveal",
        reuse_existing_contact_sheet=True,
        contact_sheet_path=cs_path,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(fail_handler),
        allow_offline_fallback=True,
    )
    assert captured_prompts
    assert "showroom xe sang" in captured_prompts[0]
    assert "tease_then_reveal" in captured_prompts[0]
    assert "nhân viên showroom" in captured_prompts[0]
    assert res.used_fallback is True
    assert res.fallback_reason != ""


def test_v5_duration_presets_antiduplicate_and_prompt_rules(tmp_path: Path) -> None:
    # 1. standard_65s cho phép tới 13 beats và dedupe beat 2+ trùng > 50%
    raw_beats = [
        {
            "id": f"b{i + 1:02d}",
            "beat_role": "hook" if i == 0 else ("payoff" if i == 11 else "build"),
            "intensity": 5 if i in (0, 5, 10) else 3,
            "src_start": 4.0 if i in (1, 2) else float(i * 4),
            "src_end": 7.0 if i in (1, 2) else float(i * 4 + 3.0),
            "voice": f"Lời thoại beat số {i + 1}.",
            "impact_fx": "freeze_red_callout" if i in (3, 7) else "none",
        }
        for i in range(12)
    ]
    cleaned, _ = sanitize_viralls_beats(
        raw_beats, duration_sec=60.0, target_duration_preset="standard_65s"
    )
    assert len(cleaned) == 12
    assert sum(1 for b in cleaned if b.impact_fx == "freeze_red_callout") == 2
    # b02 & b03 không được trùng nhau > 50% nữa
    inter = max(
        0.0,
        min(cleaned[1].src_end, cleaned[2].src_end)
        - max(cleaned[1].src_start, cleaned[2].src_start),
    )
    denom = min(
        cleaned[1].src_end - cleaned[1].src_start, cleaned[2].src_end - cleaned[2].src_start
    )
    assert inter / max(0.1, denom) <= 0.50

    # 2. story_100s gửi đúng ngân sách 12-16 beats + chống lọt host trong prompt
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=5.0)
    cs_path = tmp_path / "contact_sheet.jpg"
    Image.new("RGB", (640, 360), (20, 20, 20)).save(cs_path)
    prompts: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        for p in json.loads(request.content)["contents"][0]["parts"]:
            if "text" in p:
                prompts.append(p["text"])
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "headline_text": "CHUYỆN SIÊU XE",
                                            "thumbnail_hook": "CÚ LẬT CUỐI",
                                            "hero_beat_id": "b02",
                                            "beats": raw_beats,
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    src_meta = SourceMeta(
        url="https://youtube.com/watch?v=p-fceEue4uw",
        duration_sec=80.0,
        source_has_speech=True,
    )
    res_story = generate_viralls_script(
        clip,
        src_meta,
        target_duration_preset="story_100s",
        reuse_existing_contact_sheet=True,
        contact_sheet_path=cs_path,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(ok_handler),
        allow_offline_fallback=False,
    )
    assert len(res_story.beats) == 12
    assert "260–340" in prompts[0]
    assert any("banned_shot_ids" in p for p in prompts)


def test_v51_shot_contact_sheet_banned_exclusion_and_single_shot_zoom_lock(
    tmp_path: Path,
) -> None:
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=5.0)
    # > 36 shots -> tự tách thành 2 ảnh <= 1600px
    many_shots = [
        ShotInfo(
            shot_id=f"S{i + 1:02d}",
            start=round(i * 0.12, 3),
            end=round(min(5.0, (i + 1) * 0.12), 3),
            mid=round(min(4.95, (i + 0.5) * 0.12), 3),
        )
        for i in range(40)
    ]
    cs_meta = extract_shot_contact_sheet(clip, many_shots, tmp_path / "contact_sheet.jpg")
    assert cs_meta.image_path.is_file()
    assert len(cs_meta.extra_image_paths) == 1
    assert cs_meta.extra_image_paths[0].is_file()
    assert cs_meta.width <= 1600
    assert len(cs_meta.shot_ids) == 40

    # Sanitize: cấm shot S02 (host), chống trùng S01 across beats, khóa Zoom 1 Shot
    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.0, mid=1.0),
        ShotInfo(shot_id="S02", start=2.0, end=4.0, mid=3.0),  # BANNED host
        ShotInfo(shot_id="S03", start=4.0, end=6.5, mid=5.2),
        ShotInfo(shot_id="S04", start=6.5, end=8.5, mid=7.5),
        ShotInfo(shot_id="S05", start=8.5, end=10.0, mid=9.25),
        ShotInfo(shot_id="S06", start=10.0, end=11.5, mid=10.75),
    ]
    raw_beats = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 5,
            "shot_ids": ["S01"],
            "src_start": 0.0,
            "src_end": 2.0,
            "voice": "Bằng chứng đầu tiên.",
            "impact_fx": "slow_push_in",
            "focus_shot_id": "S01",
            "focus_subject": "vết dầu tràn dưới gầm xe",
            "focus_xy": [0.45, 0.62],
        },
        {
            "id": "b02",
            "beat_role": "setup",
            "intensity": 3,
            "shot_ids": ["S02"],  # Trúng shot cấm -> phải né sang shot sạch chưa dùng!
            "src_start": 2.0,
            "src_end": 4.0,
            "voice": "Cảnh kế tiếp.",
            "impact_fx": "punch_zoom_shake",  # thiếu focus_subject -> ép về none
        },
        {
            "id": "b03",
            "beat_role": "build",
            "intensity": 4,
            "shot_ids": ["S01", "S04"],  # trùng S01 -> giữ S04 sạch
            "src_start": 0.0,
            "src_end": 8.5,
            "voice": "Chi tiết thứ ba.",
            "impact_fx": "slow_push_in",
            "focus_shot_id": "S04",
            "focus_subject": "màn hình báo lỗi phanh",
        },
        {
            "id": "b04",
            "beat_role": "payoff",
            "intensity": 3,
            "shot_ids": ["S05", "S06"],  # 2 shot -> bắt buộc impact_fx == none
            "src_start": 8.5,
            "src_end": 11.5,
            "voice": "Kết thúc.",
            "impact_fx": "punch_zoom_shake",
            "focus_subject": "xe kéo lên cứu hộ",
        },
    ]
    cleaned, _ = sanitize_viralls_beats(
        raw_beats,
        duration_sec=11.5,
        shots=shots,
        banned_shot_ids=["S02"],
    )
    all_used = [sid for b in cleaned for sid in b.shot_ids]
    assert "S02" not in all_used
    assert len(all_used) == len(set(all_used))
    assert cleaned[0].impact_fx == "slow_push_in" and cleaned[0].focus_shot_id == "S01"
    assert cleaned[1].impact_fx == "none"
    assert cleaned[3].impact_fx == "none"


def test_v52_ban_cap_junk_threshold_and_banned_beat_remap(tmp_path: Path) -> None:
    # 1. Ngưỡng _is_junk_transition_tile: đen đặc -> True, cảnh tối thực tế (std ~12) -> False
    pure_black = Image.new("RGB", (64, 64), (4, 4, 4))
    solid_white = Image.new("RGB", (64, 64), (248, 248, 248))
    rng = np.random.default_rng(7)
    dark_real_arr = np.clip(rng.normal(28.0, 12.0, (64, 64, 3)), 0, 255).astype(np.uint8)
    dark_real = Image.fromarray(dark_real_arr, mode="RGB")
    assert _is_junk_transition_tile(pure_black) is True
    assert _is_junk_transition_tile(solid_white) is True
    assert _is_junk_transition_tile(dark_real) is False

    # 2. Ban Cap: 13 shots (24.45s) bị AI ban 9/13 shot S05..S13 (>55%) -> xả AI ban, giữ auto-junk
    shots_13 = [
        ShotInfo(
            shot_id=f"S{i + 1:02d}",
            start=round(i * 1.88, 2),
            end=round(24.45 if i == 12 else (i + 1) * 1.88, 2),
            mid=round((i + 0.5) * 1.88, 2),
        )
        for i in range(13)
    ]
    capped_13 = apply_banned_shot_cap(
        shots_13,
        [f"S{i:02d}" for i in range(5, 14)],
        auto_banned_shot_ids=["S01"],
        duration_sec=24.45,
    )
    assert capped_13 == ["S01"]

    # Ban Cap theo thời lượng sạch < 40% (2/5 shot = 40%, nhưng chiếm 68% thời lượng)
    shots_5 = [
        ShotInfo(shot_id="S01", start=0.0, end=7.0, mid=3.5),
        ShotInfo(shot_id="S02", start=7.0, end=14.0, mid=10.5),
        ShotInfo(shot_id="S03", start=14.0, end=16.0, mid=15.0),
        ShotInfo(shot_id="S04", start=16.0, end=18.0, mid=17.0),
        ShotInfo(shot_id="S05", start=18.0, end=20.0, mid=19.0),
    ]
    assert apply_banned_shot_cap(shots_5, ["S01", "S02"], duration_sec=20.0) == []

    # 3. generate_viralls_script bị AI trả về S05..S13 (9/13) -> xả ban & Preflight pass 0 lỗi
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=24.5)
    cs_path = tmp_path / "contact_sheet.jpg"
    Image.new("RGB", (640, 360), (45, 55, 65)).save(cs_path)

    def overban_handler(_request: httpx.Request) -> httpx.Response:
        beats_payload = [
            {
                "id": f"b{i + 1:02d}",
                "beat_role": "hook" if i == 0 else ("payoff" if i == 5 else "build"),
                "intensity": 4 if i in (0, 5) else 3,
                "shot_ids": [f"S{i + 5:02d}"],
                "src_start": shots_13[i + 4].start,
                "src_end": shots_13[i + 4].end,
                "voice": f"Lời dẫn câu chuyện đoạn {i + 1}.",
                "orig_audio_mode": "mute",
                "impact_fx": "none",
            }
            for i in range(6)
        ]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "banned_shot_ids": [f"S{i:02d}" for i in range(5, 14)],
                                            "headline_text": "CHUYỆN THỬ THÁCH ĐỜI THƯỜNG",
                                            "thumbnail_hook": "CÚ LẬT BẤT NGỜ",
                                            "hero_beat_id": "b01",
                                            "beats": beats_payload,
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    src_meta = SourceMeta(
        url="https://youtube.com/watch?v=cchd4jswies",
        duration_sec=24.45,
        shots=shots_13,
        source_has_speech=True,
    )
    res = generate_viralls_script(
        clip,
        src_meta,
        reuse_existing_contact_sheet=True,
        contact_sheet_path=cs_path,
        target_duration_preset="short_45s",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(overban_handler),
        allow_offline_fallback=False,
    )
    assert res.banned_shot_ids == []
    proj = VirallsProject(
        slug="overban-short",
        source=src_meta.model_copy(update={"banned_shot_ids": res.banned_shot_ids}),
        style=VirallsStyle(credit_label="Credit: @CHAM_VIBE"),
        beats=res.beats,
    )
    rep = run_viralls_preflight(proj, clip, out_dir=tmp_path)
    assert rep.ok is True
    assert not any(i.code == "BANNED_SHOT_OVERLAP" for i in rep.issues)

    # 4. sanitize_viralls_beats tự remap beat có [src_start, src_end] nằm trọn trong shot cấm hợp lệ
    remapped, _ = sanitize_viralls_beats(
        [
            {
                "id": "b01",
                "beat_role": "hook",
                "intensity": 3,
                "src_start": 0.2,
                "src_end": 6.8,
                "voice": "Đoạn nằm trọn trong shot cấm S01.",
            },
            {
                "id": "b02",
                "beat_role": "payoff",
                "intensity": 3,
                "src_start": 16.0,
                "src_end": 18.0,
                "voice": "Đoạn kết sạch.",
            },
        ],
        duration_sec=20.0,
        shots=shots_5,
        banned_shot_ids=["S01"],
    )
    assert "S01" not in remapped[0].shot_ids
    assert remapped[0].src_start >= 7.0


def test_v53_five_presets_three_act_balance_and_longform_ban_cap(tmp_path: Path) -> None:
    # 1. short_30s: khóa <= 6 beats và tổng ước lượng <= 38s
    long_short_raw = [
        {
            "id": f"b{i + 1:02d}",
            "beat_role": (
                "hook" if i == 0 else ("payoff" if i >= 6 else ("twist" if i == 5 else "build"))
            ),
            "intensity": 5 if i == 0 else 3,
            "src_start": float(i * 2),
            "src_end": float(i * 2 + 2),
            "voice": " ".join([f"từ{k}" for k in range(25)]),
        }
        for i in range(8)
    ]
    cleaned_30s, _ = sanitize_viralls_beats(
        long_short_raw, duration_sec=30.0, target_duration_preset="short_30s"
    )
    stats_30s = compute_three_act_stats(cleaned_30s, "short_30s")
    assert len(cleaned_30s) <= 6
    assert stats_30s["total_sec"] <= 38.0
    assert stats_30s["act3_beats"] >= 2

    # 2. deep_180s: chấp nhận tới 18 beats, trần <= 185s, Hồi 3 >= 3 beat
    deep_raw = [
        {
            "id": f"b{i + 1:02d}",
            "beat_role": (
                "hook" if i == 0 else ("setup" if i == 1 else ("payoff" if i >= 15 else "build"))
            ),
            "intensity": 3,
            "src_start": float(i * 4),
            "src_end": float(i * 4 + 3.5),
            "voice": "Đây là câu phân tích chi tiết kỹ thuật động cơ siêu xe Nhật Bản.",
        }
        for i in range(18)
    ]
    cleaned_180s, _ = sanitize_viralls_beats(
        deep_raw, duration_sec=120.0, target_duration_preset="deep_180s"
    )
    stats_180s = compute_three_act_stats(cleaned_180s, "deep_180s")
    assert 16 <= len(cleaned_180s) <= 22
    assert stats_180s["total_sec"] <= 185.0
    assert stats_180s["act3_beats"] >= 3

    # 3. Video dài > 90s: KHÔNG xả trắng banned_shot_ids dù > 55% shot bị ban
    long_shots = [
        ShotInfo(
            shot_id=f"S{i + 1:02d}",
            start=float(i * 12),
            end=float((i + 1) * 12),
            mid=float(i * 12 + 6),
        )
        for i in range(10)
    ]
    kept_long_bans = apply_banned_shot_cap(
        long_shots,
        [f"S{i:02d}" for i in range(1, 8)],  # 7/10 = 70%
        duration_sec=120.0,
        original_duration_sec=1200.0,
    )
    assert len(kept_long_bans) == 7

    # 4. Preflight cảnh báo ACT3_UNDERWEIGHT khi Hồi 3 bị nén < 24%
    clip = tmp_path / "underweight.mp4"
    _make_synthetic_clip(clip, duration_s=10.0)
    underweight_raw = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 4,
            "src_start": 0.0,
            "src_end": 2.0,
            "voice": "Câu mở đầu thu hút người xem ngay lập tức về bí mật.",
        },
        {
            "id": "b02",
            "beat_role": "build",
            "intensity": 3,
            "src_start": 2.0,
            "src_end": 4.0,
            "voice": "Phần thân thứ nhất giải thích chi tiết bối cảnh lịch sử phát triển rất dài.",
        },
        {
            "id": "b03",
            "beat_role": "build",
            "intensity": 3,
            "src_start": 4.0,
            "src_end": 6.0,
            "voice": (
                "Phần thân thứ hai tiếp tục phân tích động cơ và quy trình thử nghiệm khắc nghiệt."
            ),
        },
        {
            "id": "b04",
            "beat_role": "build",
            "intensity": 3,
            "src_start": 6.0,
            "src_end": 8.0,
            "voice": "Phần thân thứ ba nói thêm về phản ứng thị trường quốc tế và doanh số.",
        },
        {
            "id": "b05",
            "beat_role": "payoff",
            "intensity": 4,
            "src_start": 8.0,
            "src_end": 9.5,
            "voice": "Kết cụt ngủn.",
        },
    ]
    beats_uw = [VirallsProject.model_validate({"slug": "x", "beats": underweight_raw}).beats][0]
    rep_uw = run_viralls_preflight(
        VirallsProject(
            slug="uw",
            source=SourceMeta(duration_sec=10.0),
            style=VirallsStyle(credit_label="Credit: @demo", target_duration_preset="standard_65s"),
            beats=beats_uw,
        ),
        clip,
        out_dir=tmp_path,
    )
    assert any(i.code == "ACT3_UNDERWEIGHT" and i.level == "warn" for i in rep_uw.issues)

    # 5. focus_xy=(0.0, 0.0) trên beat tĩnh được chuẩn hóa về (0.5, 0.5) & kẹp biên [0.05, 0.95]
    fxy_cleaned, _ = sanitize_viralls_beats(
        [
            {
                "id": "b01",
                "beat_role": "hook",
                "intensity": 3,
                "src_start": 0.0,
                "src_end": 2.0,
                "voice": "Cảnh mở đầu tĩnh.",
                "impact_fx": "none",
                "focus_xy": [0.0, 0.0],
            },
            {
                "id": "b02",
                "beat_role": "payoff",
                "intensity": 4,
                "src_start": 2.0,
                "src_end": 4.0,
                "voice": "Cảnh kết zoom biên.",
                "impact_fx": "slow_push_in",
                "focus_subject": "xe",
                "focus_xy": [0.01, 0.99],
            },
        ],
        duration_sec=5.0,
    )
    assert fxy_cleaned[0].focus_xy == (0.5, 0.5)
    assert fxy_cleaned[1].focus_xy == (0.05, 0.95)


def test_v54_prompt_shot_transcripts_single_story_lock_and_default_off(tmp_path: Path) -> None:
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=5.0)
    cs_path = tmp_path / "contact_sheet.jpg"
    Image.new("RGB", (640, 360), (30, 30, 30)).save(cs_path)
    captured_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        for p in json.loads(request.content)["contents"][0]["parts"]:
            if "text" in p:
                captured_prompts.append(p["text"])
        beats_json = [
            {
                "id": "b01",
                "beat_role": "hook",
                "intensity": 5,
                "shot_ids": ["S01"],
                "src_start": 0.0,
                "src_end": 2.5,
                "visual_match": "Xe Bugatti Veyron màu trắng đen",
                "voice": "Chiếc Bugatti Veyron từng tốn 40 tỷ đồng.",
                "impact_fx": "freeze_red_callout",
                "focus_shot_id": "S01",
                "focus_subject": "Bugatti Veyron",
                "focus_xy": [0.5, 0.5],
            },
            {
                "id": "b02",
                "beat_role": "payoff",
                "intensity": 4,
                "shot_ids": ["S02"],
                "src_start": 2.5,
                "src_end": 5.0,
                "visual_match": "Bản chế Chiron tại xưởng",
                "voice": "Còn bản tự chế chỉ tốn khoảng 600 triệu.",
                "impact_fx": "none",
            },
        ]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "headline_text": "BUGATTI VIỆT NAM",
                                            "thumbnail_hook": "BỐN MƯƠI TỶ",
                                            "hero_beat_id": "b01",
                                            "beats": beats_json,
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    src_meta = SourceMeta(
        url="https://youtube.com/watch?v=NBXXv3YL9Zk",
        duration_sec=5.0,
        selected_story_chapter="Bugatti tại Việt Nam",
        shots=[
            ShotInfo(
                shot_id="S01",
                start=0.0,
                end=2.5,
                mid=1.25,
                source_transcript="Ông Vũ sở hữu Veyron 40 tỷ",
                audio_tag="host_speech",
                peak_dbfs=-3.0,
            ),
            ShotInfo(
                shot_id="S02",
                start=2.5,
                end=5.0,
                mid=3.75,
                source_transcript="Nhết TV làm Chiron 600 triệu",
                audio_tag="host_speech",
                peak_dbfs=-3.0,
            ),
        ],
    )
    res = generate_viralls_script(
        clip,
        src_meta,
        reuse_existing_contact_sheet=True,
        contact_sheet_path=cs_path,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
        allow_offline_fallback=False,
    )
    assert "KHÓA 1 CÂU CHUYỆN DUY NHẤT (`Bugatti tại Việt Nam`)" in captured_prompts[0]
    assert any('GỐC ĐANG NÓI: "Ông Vũ sở hữu Veyron 40 tỷ"' in p for p in captured_prompts)
    # Mặc định callout_reveal_mode = "off" -> hạ freeze_red_callout về slow_push_in
    assert all(b.impact_fx != "freeze_red_callout" for b in res.beats)


def test_v541_visual_dhash_dedupe_white_logo_ban_and_drop_silent_dead_beats(
    tmp_path: Path,
) -> None:
    from hbt.viralls.vision_director import (
        dedupe_visual_shots,
        drop_silent_dead_beats,
        is_white_logo_slide_tile,
    )

    # 1. Chặn slide nền trắng chói chứa logo (~80% trắng + chữ/logo đỏ ở giữa, std > 25)
    white_logo = Image.new("RGB", (240, 136), (250, 250, 250))
    d = ImageDraw.Draw(white_logo)
    d.ellipse((80, 42, 160, 94), fill=(210, 25, 35))
    assert is_white_logo_slide_tile(white_logo) is True
    assert _is_junk_transition_tile(white_logo) is True

    # 2. dedupe_visual_shots gom cụm ảnh giống hệt / zoom nhẹ vào cùng visual_cluster_id
    yy, xx = np.mgrid[0:90, 0:160]
    base_arr = np.zeros((90, 160, 3), dtype=np.uint8)
    base_arr[..., 0] = np.clip(40 + xx * 1.1, 0, 255).astype(np.uint8)
    base_arr[..., 1] = np.clip(60 + yy * 1.6, 0, 255).astype(np.uint8)
    base_arr[..., 2] = 110
    tile_a1 = Image.fromarray(base_arr, mode="RGB")
    d_a1 = ImageDraw.Draw(tile_a1)
    d_a1.rounded_rectangle((35, 32, 125, 68), radius=10, fill=(220, 90, 40))
    tile_a2 = tile_a1.crop((4, 3, 156, 87)).resize((160, 90), Image.Resampling.BILINEAR)
    arr_b = np.full((90, 160, 3), 25, dtype=np.uint8)
    arr_b[:, 80:] = (240, 200, 30)
    tile_b = Image.fromarray(arr_b, mode="RGB")
    arr_c = np.full((90, 160, 3), 30, dtype=np.uint8)
    arr_c[:45, :] = (40, 180, 250)
    tile_c = Image.fromarray(arr_c, mode="RGB")

    shots_4 = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25),
        ShotInfo(shot_id="S02", start=2.5, end=5.0, mid=3.75),
        ShotInfo(shot_id="S03", start=5.0, end=7.5, mid=6.25),  # trùng cụm visual với S01
        ShotInfo(shot_id="S04", start=7.5, end=10.0, mid=8.75),
    ]
    clustered = dedupe_visual_shots(None, shots_4, tiles=[tile_a1, tile_b, tile_a2, tile_c])
    assert clustered[0].visual_cluster_id == clustered[2].visual_cluster_id
    assert clustered[0].visual_cluster_id != clustered[1].visual_cluster_id
    assert clustered[1].visual_cluster_id != clustered[3].visual_cluster_id

    # 3. Cấm tái sử dụng shot/cluster & xóa sạch beat câm (`voice==""` + `mute` không phải SFX)
    raw_beats = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 5,
            "shot_ids": ["S01"],
            "src_start": 0.0,
            "src_end": 2.5,
            "voice": "Câu mở đầu.",
        },
        {
            "id": "b02",
            "beat_role": "build",
            "intensity": 3,
            "shot_ids": ["S03"],  # cùng cụm visual S01 -> phải né sang shot/cluster khác chưa dùng
            "src_start": 5.0,
            "src_end": 7.5,
            "voice": "Câu thứ hai.",
        },
        {
            "id": "b03",
            "beat_role": "twist",
            "intensity": 3,
            "shot_ids": ["S04"],
            "src_start": 7.5,
            "src_end": 10.0,
            "voice": "",
            "orig_audio_mode": "mute",  # beat câm chết -> phải bị xóa!
        },
        {
            "id": "b04",
            "beat_role": "payoff",
            "intensity": 4,
            "shot_ids": ["S04"],
            "src_start": 7.5,
            "src_end": 10.0,
            "voice": "Câu chốt thứ ba.",
        },
        {
            "id": "b05",
            "beat_role": "payoff",
            "intensity": 4,
            "shot_ids": ["S01"],
            "src_start": 0.0,
            "src_end": 2.5,
            "voice": "Lời thừa vượt quá số cụm cảnh.",  # hết cluster -> gộp vào b04, 0 lặp hình!
        },
    ]
    cleaned, _ = sanitize_viralls_beats(raw_beats, duration_sec=10.0, shots=clustered)
    assert all(
        (b.voice or "").strip() or b.orig_audio_mode != "mute" or b.evidence_mode == "sfx_evidence"
        for b in cleaned
    )
    used_sids = [sid for b in cleaned for sid in b.shot_ids]
    c_map = {s.shot_id: s.visual_cluster_id for s in clustered}
    used_cids = [c_map[sid] for sid in used_sids]
    assert len(used_sids) == len(set(used_sids))
    assert len(used_cids) == len(set(used_cids))
    assert "Lời thừa vượt quá số cụm cảnh." in cleaned[-1].voice
    assert (
        drop_silent_dead_beats(
            [VirallsBeat(id="x", src_start=0.0, src_end=1.0, orig_audio_mode="mute", voice="")]
        )
        == []
    )


def test_v55_model_ladder_key_pool_rotation_and_two_pass_hybrid_broll(tmp_path: Path) -> None:
    from hbt.viralls.vision_director import resolve_viralls_director_model

    # 1. Phân tầng model: tuyệt đối không hạ về Gemini 2.x
    assert resolve_viralls_director_model("gemini-3.6-flash") == [
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    assert resolve_viralls_director_model("gemini-3.5-flash-lite") == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    assert resolve_viralls_director_model("gemini-3.1-flash-lite") == ["gemini-3.1-flash-lite"]
    assert resolve_viralls_director_model("gemini-2.5-flash") == [
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]

    # 2. Xoay hết pool API key trên model 3.6 trước khi trượt sang 3.5-flash-lite
    clip = tmp_path / "hybrid.mp4"
    _make_synthetic_clip(clip, duration_s=10.0)
    cs_path = tmp_path / "contact_sheet.jpg"
    Image.new("RGB", (640, 360), (20, 20, 20)).save(cs_path)
    shots = [
        ShotInfo(
            shot_id="S01",
            start=0.0,
            end=2.5,
            mid=1.25,
            visual_cluster_id="C01",
            source_transcript="Bugatti Veyron tại Việt Nam",
        ),
        ShotInfo(
            shot_id="S02",
            start=2.5,
            end=5.0,
            mid=3.75,
            visual_cluster_id="C02",
            source_transcript="Xưởng Nhết TV chế tạo xe",
        ),
        ShotInfo(
            shot_id="S03",
            start=5.0,
            end=7.5,
            mid=6.25,
            visual_cluster_id="C03",
            source_transcript="Xe lăn bánh hoàn thiện",
        ),
        ShotInfo(
            shot_id="S04",
            start=7.5,
            end=10.0,
            mid=8.75,
            visual_cluster_id="C04",
            source_transcript="Kết thúc hành trình",
        ),
    ]
    src_meta = SourceMeta(
        url="https://youtube.com/watch?v=hybrid",
        original_title="Bugatti tại Việt Nam",
        selected_story_chapter="Bugatti tại Việt Nam",
        duration_sec=10.0,
        shots=shots,
    )

    attempts: list[tuple[str, str]] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        key_used = request.headers.get("x-goog-api-key", "")
        url_str = str(request.url)
        model_id = url_str.split("/models/")[1].split(":")[0]
        attempts.append((model_id, key_used))

        # 3.6-flash hết quota (429) trên cả 2 key -> mới rơi xuống 3.5-flash-lite
        if model_id == "gemini-3.6-flash":
            return httpx.Response(429, json={"error": {"message": "Quota exceeded"}})

        body = json.loads(request.content.decode("utf-8"))
        has_img = any("inlineData" in p for p in body["contents"][0]["parts"])
        if not has_img:
            p1 = {
                "headline_text": "SỰ THẬT BUGATTI TẠI VIỆT NAM",
                "thumbnail_hook": "XE TỰ CHẾ VIỆT",
                "hero_beat_id": "b04",
                "beats": [
                    {
                        "id": "b01",
                        "beat_role": "hook",
                        "intensity": 5,
                        "voice": "Bạn nghĩ Việt Nam không có Bugatti thật sao?",
                        "visual_intent": "Siêu xe Bugatti Veyron tại Việt Nam",
                        "broll_entity_en": "Bugatti Veyron",
                        "broll_query": "Bugatti Veyron",
                    },
                    {
                        "id": "b02",
                        "beat_role": "setup",
                        "intensity": 2,
                        "voice": "Ban đầu chiếc Veyron này mang hai tông đen đỏ nổi bật.",
                        "visual_intent": "Bugatti Veyron hai tông màu đen đỏ",
                        "broll_entity_en": "Bugatti Veyron",
                        "broll_query": "Bugatti Veyron red black",
                    },
                    {
                        "id": "b03",
                        "beat_role": "build",
                        "intensity": 3,
                        "voice": "Chưa dừng lại ở đó, đến 2018 xe đổi sang màu trắng.",
                        "visual_intent": "Bugatti Veyron màu trắng tinh khôi",
                        "broll_entity_en": "Bugatti Veyron",
                        "broll_query": "Bugatti Veyron white",
                    },
                    {
                        "id": "b04",
                        "beat_role": "twist",
                        "intensity": 4,
                        "voice": "Thế nhưng bất ngờ nằm ở nhóm bạn trẻ tự chế Chiron.",
                        "visual_intent": "Xưởng Nhết TV chế khung xe",
                        "broll_entity_en": "Bugatti Chiron",
                        "broll_query": "Bugatti Chiron",
                    },
                    {
                        "id": "b05",
                        "beat_role": "payoff",
                        "intensity": 4,
                        "voice": "Và thành phẩm lăn bánh ngoài phố khiến cả thế giới nể phục.",
                        "visual_intent": "Xe tự chế lăn bánh hoàn thiện",
                        "broll_entity_en": "Bugatti Chiron",
                        "broll_query": "Bugatti Chiron",
                    },
                ],
            }
            return httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(p1)}]}}]}
            )

        p2 = {
            "banned_shot_ids": [],
            "hero_beat_id": "b04",
            "beats": [
                {
                    "id": "b01",
                    "visual_source": "source_video",
                    "shot_ids": ["S01"],
                    "src_start": 0.0,
                    "src_end": 2.5,
                    "visual_match": "Bugatti Veyron tại Việt Nam",
                },
                {
                    "id": "b02",
                    "visual_source": "wikimedia_photo",
                    "broll_entity_en": "Bugatti Veyron",
                    "broll_query": "Bugatti Veyron red black",
                    "visual_match": "Ảnh Wikimedia Veyron đen đỏ",
                },
                {
                    "id": "b03",
                    "visual_source": "wikimedia_photo",
                    "broll_entity_en": "Bugatti Veyron",
                    "broll_query": "Bugatti Veyron white",
                    "visual_match": "Ảnh Wikimedia Veyron trắng",
                },
                {
                    "id": "b04",
                    "visual_source": "source_video",
                    "shot_ids": ["S02"],
                    "src_start": 2.5,
                    "src_end": 5.0,
                    "visual_match": "Xưởng Nhết TV",
                },
                {
                    "id": "b05",
                    "visual_source": "source_video",
                    "shot_ids": ["S03"],
                    "src_start": 5.0,
                    "src_end": 7.5,
                    "visual_match": "Thành phẩm xe lăn bánh",
                },
            ],
        }
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(p2)}]}}]}
        )

    k1 = "AIzaSyPoolKeyOne123456789012345678901234"
    k2 = "AIzaSyPoolKeyTwo123456789012345678901234"
    res = generate_viralls_script(
        clip,
        src_meta,
        director_model="gemini-3.6-flash",
        reuse_existing_contact_sheet=True,
        contact_sheet_path=cs_path,
        api_key=f"{k1},{k2}",
        transport=httpx.MockTransport(fallback_handler),
        allow_offline_fallback=False,
    )

    assert attempts[0] == ("gemini-3.6-flash", k1)
    assert attempts[1] == ("gemini-3.6-flash", k2)
    assert attempts[2] == ("gemini-3.5-flash-lite", k1)
    assert res.director_model_used == "gemini-3.5-flash-lite"
    assert res.model == "gemini-3.5-flash-lite"
    wiki_beats = [b for b in res.beats if b.visual_source == "wikimedia_photo"]
    assert len(wiki_beats) == 2
    assert wiki_beats[0].broll_query == "Bugatti Veyron red black"
    assert wiki_beats[1].broll_query == "Bugatti Veyron white"
    assert all(b.shot_ids == [] for b in wiki_beats)


def test_v551_validate_blueprint_misdirect_early_spoiler_and_retry(tmp_path: Path) -> None:
    from hbt.viralls.vision_director import validate_viral_blueprint

    bad_bp = {
        "story_blueprint": {
            "narrative_mode": "plot_twist_misdirect",
            "central_subject": "Người đàn ông đổ nước sôi lên siêu xe giữa trời đông",
            "false_expectation_setup": "Tưởng phá hoại xe triệu đô vì tức giận.",
            "verified_facts": [
                {"id": "F1", "fact": "Nhiệt độ ngoài trời âm 15 độ C.", "source_evidence": "S01"},
                {"id": "F2", "fact": "Màu sơn xe đổi sắc tức thì.", "source_evidence": "S04"},
            ],
            "real_truth_payoff": "Xe phủ sơn cảm nhiệt chuyên dụng đổi màu khi gặp nóng.",
            "closing_punch": "Một pha thử nghiệm lớp sơn độc nhất vô nhị.",
        },
        "headline_text": "ĐỔ NƯỚC SÔI PHÁ SIÊU XE?",
        "thumbnail_hook": "TƯỞNG PHÁ XE",
        "hero_beat_id": "b04",
        "beats": [
            {
                "id": "b01",
                "slot_type": "hook_bait",
                "beat_role": "hook",
                "voice": "Hóa ra xe này dùng sơn cảm nhiệt đổi màu cực ảo.",
                "visual_intent": "Đổ nước lên nắp capo.",
            },
            {
                "id": "b02",
                "slot_type": "setup_misdirect",
                "beat_role": "setup",
                "fact_ids": ["F1"],
                "voice": "Giữa trời đông lạnh cóng, hành động này khiến ai cũng sững sờ.",
                "visual_intent": "Cầm ấm nước sôi tiến lại gần xe.",
            },
            {
                "id": "b03",
                "slot_type": "tension_clue",
                "beat_role": "tension",
                "fact_ids": ["F1"],
                "voice": "Thế nhưng bề mặt kim loại lại không hề bong tróc.",
                "visual_intent": "Nước chảy xuống nắp capo.",
            },
            {
                "id": "b04",
                "slot_type": "twist_reveal",
                "beat_role": "twist",
                "fact_ids": ["F2"],
                "voice": "Thực chất lớp sơn cảm nhiệt phản ứng tức thì dưới nước nóng.",
                "visual_intent": "Mảng sơn đổi màu hiện rõ.",
            },
            {
                "id": "b05",
                "slot_type": "closing_payoff",
                "beat_role": "payoff",
                "fact_ids": ["F2"],
                "voice": "Công nghệ phủ sơn đổi màu này hoàn toàn an toàn cho xe.",
                "visual_intent": "Toàn cảnh xe sau khi đổi màu.",
            },
        ],
    }
    res_bad = validate_viral_blueprint(
        bad_bp,
        narrative_mode="plot_twist_misdirect",
        target_duration_preset="short_30s",
    )
    assert res_bad["ok"] is False
    assert res_bad["early_spoiler_violation"] >= 1

    # Mock retries: call 1 bad spoiler -> call 2 fixed Pass 1 -> call 3 Pass 2 casting spoiler shot
    clip = tmp_path / "build" / "source.mp4"
    _make_synthetic_clip(clip, duration_s=15.0)
    src_meta = SourceMeta(
        url="https://youtube.com/watch?v=twist",
        video_id="twist",
        channel_name="Demo",
        original_title="Clip bẻ lái",
        duration_sec=15.0,
        shots=[
            ShotInfo(shot_id="S01", start=0.0, end=3.0, mid=1.5, visual_cluster_id="C01"),
            ShotInfo(shot_id="S02", start=3.0, end=6.0, mid=4.5, visual_cluster_id="C02"),
            ShotInfo(shot_id="S03", start=6.0, end=9.0, mid=7.5, visual_cluster_id="C03"),
            ShotInfo(shot_id="S04", start=9.0, end=12.0, mid=10.5, visual_cluster_id="C04"),
            ShotInfo(shot_id="S05", start=12.0, end=15.0, mid=13.5, visual_cluster_id="C05"),
        ],
    )
    cs_path = tmp_path / "contact_sheet.jpg"
    Image.new("RGB", (640, 360), (40, 50, 60)).save(cs_path)

    good_p1 = json.loads(json.dumps(bad_bp))
    good_p1["beats"][0]["voice"] = "Chứng kiến anh ta hắt cả ấm nước nóng lên siêu xe tỷ đồng."

    call_idx = 0

    pass1_cs_counts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        parts = body["contents"][0]["parts"]
        prompt_str = str(parts[0].get("text", ""))
        is_pass2 = "Pha 2/2" in prompt_str
        if not is_pass2:
            pass1_cs_counts.append(sum(1 for p in parts if "inlineData" in p))
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": json.dumps(bad_bp if call_idx == 1 else good_p1)}
                                ]
                            }
                        }
                    ]
                },
            )
        p2 = {
            "banned_shot_ids": [],
            "burned_in_text_banned_ids": [],
            "off_topic_meme_banned_ids": [],
            "spoiler_shot_ids": ["S04"],
            "hero_beat_id": "b04",
            "beats": [
                # Cố tình gán nhầm spoiler S04 vào hook_bait b01 -> phải bị chặn!
                {"id": "b01", "visual_source": "source_video", "shot_ids": ["S04"]},
                {"id": "b02", "visual_source": "source_video", "shot_ids": ["S02"]},
                {"id": "b03", "visual_source": "source_video", "shot_ids": ["S03"]},
                {"id": "b04", "visual_source": "source_video", "shot_ids": ["S04"]},
                {"id": "b05", "visual_source": "source_video", "shot_ids": ["S05"]},
            ],
        }
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(p2)}]}}]}
        )

    out = generate_viralls_script(
        clip,
        src_meta,
        tone="shock_twist",
        narrative_mode="plot_twist_misdirect",
        validate_blueprint_retry=True,
        target_duration_preset="short_30s",
        reuse_existing_contact_sheet=True,
        contact_sheet_path=cs_path,
        api_key="AIzaSyMockKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
    )
    assert call_idx == 3
    assert pass1_cs_counts and all(c >= 1 for c in pass1_cs_counts)
    assert "S04" not in out.beats[0].shot_ids
    assert out.beats[0].slot_type == "hook_bait"
    assert out.story_blueprint is not None
    assert out.story_blueprint.narrative_mode == "plot_twist_misdirect"


def test_v551_anaphora_moralizing_density_cap_and_hard_bans() -> None:
    from hbt.viralls.vision_director import (
        _enforce_shot_audit_and_zoom_lock,
        compute_density_capped_preset,
        detect_dangling_anaphora,
        validate_viral_blueprint,
    )

    # 1. Dangling anaphora ("sự cố mất phanh này") + văn đạo lý rỗng + Data Density Cap
    thin_script = {
        "story_blueprint": {
            "narrative_mode": "truth_decode",
            "central_subject": "Vụ triệu hồi Ferrari lỗi nắp dầu phanh",
            "false_expectation_setup": "Tưởng siêu xe triệu đô bất khả xâm phạm.",
            "verified_facts": [
                {"id": "F1", "fact": "Triệu hồi 23.555 xe tại Mỹ", "source_evidence": "S05"},
                {"id": "F2", "fact": "Lỗi nắp bình dầu phanh hở áp suất", "source_evidence": "S06"},
            ],
            "real_truth_payoff": "Nắp bình dầu phanh rò khí làm mất áp suất phanh.",
            "closing_punch": "Ferrari phải thay nắp bình dầu phanh miễn phí cho chủ xe.",
        },
        "beats": [
            {
                "id": "b01",
                "slot_type": "hook_bait",
                "voice": "Liệu Ferrari triệu đô có thật sự hoàn hảo không?",
                "visual_intent": "Xe đỏ trên đường.",
            },
            {
                "id": "b02",
                "slot_type": "twist_reveal",
                "fact_ids": ["F1"],
                "voice": "Thực tế sự cố mất phanh này buộc hãng triệu hồi hơn 23.000 chiếc.",
                "visual_intent": "Thông báo triệu hồi.",
            },
            {
                "id": "b03",
                "slot_type": "closing_payoff",
                "fact_ids": ["F2"],
                "voice": "Cú ngã đau đớn ấy chứng minh Ferrari không hề bất bại trên đường đua.",
                "visual_intent": "Xe nằm gara.",
            },
        ],
    }
    anaphora = detect_dangling_anaphora(thin_script["beats"])
    assert len(anaphora) == 1
    assert "mất phanh" in anaphora[0]
    v_res = validate_viral_blueprint(
        thin_script,
        narrative_mode="truth_decode",
        transcript="[00:05] Ferrari trieu hoi hon 23000 xe vi loi phanh.",
        target_duration_preset="standard_65s",
    )
    assert v_res["ok"] is False
    assert v_res["dangling_anaphora_count"] == 1
    assert len(v_res["empty_moralizing_hits"]) >= 1
    assert v_res["density_capped"] is True

    eff_p, eff_cfg, is_cap = compute_density_capped_preset(
        "[00:05] Nguon chi co hai muoi tu thoi.", "standard_65s", verified_facts_count=2
    )
    assert is_cap is True
    assert eff_p == "short_45s"
    assert eff_cfg["max_beats"] == 7

    # 2. Hard ban (burned_in_text + meme) không bị xả bởi Ban Cap & cấm sfx_evidence trên host
    shots = [
        ShotInfo(
            shot_id="S01",
            start=0.0,
            end=3.0,
            mid=1.5,
            audio_tag="host_speech",
            visual_cluster_id="C01",
        ),
        ShotInfo(
            shot_id="S02",
            start=3.0,
            end=6.0,
            mid=4.5,
            audio_tag="host_speech",
            visual_cluster_id="C02",
        ),
        ShotInfo(
            shot_id="S03",
            start=6.0,
            end=9.0,
            mid=7.5,
            audio_tag="host_speech",
            visual_cluster_id="C03",
        ),
        ShotInfo(
            shot_id="S04",
            start=9.0,
            end=12.0,
            mid=10.5,
            audio_tag="host_speech",
            visual_cluster_id="C04",
        ),
    ]
    kept_bans = apply_banned_shot_cap(
        shots,
        ["S01", "S02", "S03"],  # vượt 55% để kích hoạt Ban Cap
        hard_banned_shot_ids=["S02", "S03"],
        duration_sec=12.0,
    )
    assert "S02" in kept_bans and "S03" in kept_bans

    beats_in = [
        VirallsBeat(
            id="b01",
            slot_type="hook_bait",
            beat_role="hook",
            src_start=0.0,
            src_end=3.0,
            voice="Mở bài sạch.",
            shot_ids=["S01"],
        ),
        VirallsBeat(
            id="b02",
            slot_type="tension_clue",
            beat_role="tension",
            src_start=3.0,
            src_end=6.0,
            voice="",
            evidence_mode="sfx_evidence",
            shot_ids=["S02"],
        ),
        VirallsBeat(
            id="b03",
            slot_type="closing_payoff",
            beat_role="payoff",
            src_start=9.0,
            src_end=12.0,
            voice="Chốt sạch.",
            shot_ids=["S04"],
        ),
    ]
    audited = _enforce_shot_audit_and_zoom_lock(
        beats_in, shots, kept_bans, hard_banned_shot_ids=["S02", "S03"]
    )
    # Beat câm sfx_evidence trên host_speech phải bị loại, hard ban S02/S03 không lọt
    all_used = [sid for b in audited for sid in b.shot_ids]
    assert "S02" not in all_used and "S03" not in all_used
    assert all(b.voice.strip() != "" for b in audited)

    # 3. Cụm từ lật bài sớm ("Thế nhưng thực tế...") ở Ô 2 setup_misdirect phải bị chặn
    from hbt.viralls.vision_director import detect_early_spoiler

    spoiled_o2 = detect_early_spoiler(
        {
            "narrative_mode": "plot_twist_misdirect",
            "central_subject": "Chàng trai nhai cành cây",
            "false_expectation_setup": "Tưởng hắn đang cố tình mài sắc răng.",
            "real_truth_payoff": "Đây là cành cây miswak dùng vệ sinh răng.",
        },
        [
            {
                "id": "b01",
                "slot_type": "hook_bait",
                "voice": "Nhìn hắn gọt cây chắc bạn nghĩ hắn mài răng?",
            },
            {
                "id": "b02",
                "slot_type": "setup_misdirect",
                "voice": "Thế nhưng thực tế anh ta lại dùng nó thay bàn chải nhựa.",
            },
        ],
    )
    assert spoiled_o2, "Cụm từ lật bài sớm tại Ô 2 setup_misdirect phải bị bắt lỗi"


def test_v552_short_vertical_source_lock_bright_white_cluster_and_closing_overlap(
    tmp_path: Path,
) -> None:
    from hbt.viralls.vision_director import (
        dedupe_visual_shots,
        is_bright_white_graphic_tile,
        should_lock_source_video_only,
        validate_viral_blueprint,
    )

    assert should_lock_source_video_only(
        source_duration_sec=22.0,
        src_aspect=0.5625,
        narrative_mode="plot_twist_misdirect",
    )
    assert not should_lock_source_video_only(
        source_duration_sec=65.0,
        src_aspect=1.777,
        narrative_mode="truth_decode",
        original_duration_sec=900.0,
        selected_story_chapter="Ferrari ban",
    )

    # 1. Đồ họa 3D nền trắng/off-white chói (>= 40% pixel >= 212) gom chung BRIGHT_WHITE_GRAPHIC
    white_a = Image.new("RGB", (160, 90), (248, 248, 248))
    ImageDraw.Draw(white_a).rectangle((55, 25, 105, 65), fill=(210, 25, 25))
    white_b = Image.new("RGB", (160, 90), (218, 214, 216))
    ImageDraw.Draw(white_b).ellipse((50, 20, 110, 70), fill=(20, 20, 30))
    outdoor = Image.new("RGB", (160, 90), (35, 110, 45))
    assert is_bright_white_graphic_tile(white_a)
    assert is_bright_white_graphic_tile(white_b)
    assert not is_bright_white_graphic_tile(outdoor)

    shots_w = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25),
        ShotInfo(shot_id="S02", start=2.5, end=5.0, mid=3.75),
        ShotInfo(shot_id="S03", start=5.0, end=7.5, mid=6.25),
    ]
    clustered = dedupe_visual_shots(None, shots_w, tiles=[white_a, white_b, outdoor])
    assert clustered[0].visual_cluster_id == "BRIGHT_WHITE_GRAPHIC"
    assert clustered[1].visual_cluster_id == "BRIGHT_WHITE_GRAPHIC"
    assert clustered[2].visual_cluster_id != "BRIGHT_WHITE_GRAPHIC"

    # 2. Chống lặp ý >= 60% giữa closing_payoff và beat liền trước
    dup_close = {
        "story_blueprint": {
            "narrative_mode": "truth_decode",
            "central_subject": "Justin Bieber bị Ferrari cấm mua xe",
            "false_expectation_setup": "Có tiền là mua được Ferrari.",
            "verified_facts": [
                {"id": "F1", "fact": "Bieber độ màu xanh và bodykit.", "source_evidence": "S02"},
                {
                    "id": "F2",
                    "fact": "Ferrari cấm mua xe, Bieber đi Lamborghini.",
                    "source_evidence": "S04",
                },
            ],
            "real_truth_payoff": "Ferrari cấm cửa vì vi phạm quy chuẩn hình ảnh.",
            "closing_punch": "Nam ca sĩ chuyển sang Lamborghini.",
        },
        "beats": [
            {
                "id": "b01",
                "slot_type": "hook_bait",
                "voice": "Vì sao Justin Bieber bị Ferrari cấm?",
            },
            {
                "id": "b02",
                "slot_type": "setup_misdirect",
                "fact_ids": ["F1"],
                "voice": "Anh độ lại siêu xe Ý theo ý thích.",
                "visual_intent": "Xe Ferrari",
            },
            {
                "id": "b03",
                "slot_type": "tension_clue",
                "fact_ids": ["F1"],
                "voice": "Thế nhưng hãng cực kỳ nghiêm ngặt quy chuẩn.",
                "visual_intent": "Logo hãng",
            },
            {
                "id": "b04",
                "slot_type": "twist_reveal",
                "fact_ids": ["F2"],
                "voice": "Hậu quả là Justin Bieber thoải mái lái siêu xe Lamborghini.",
                "visual_intent": "Lamborghini",
            },
            {
                "id": "b05",
                "slot_type": "closing_payoff",
                "fact_ids": ["F2"],
                "voice": "Justin Bieber vẫn thoải mái cầm lái siêu xe Lamborghini.",
                "visual_intent": "Lamborghini",
            },
        ],
    }
    chk_dup = validate_viral_blueprint(dup_close, narrative_mode="truth_decode")
    assert chk_dup["ok"] is False
    assert chk_dup["closing_overlap_ratio"] >= 0.60

    # 3. Clip dọc ngắn 9:16 + plot_twist_misdirect ép 100% source_video khi còn shot sạch
    vclip = tmp_path / "build" / "short_v.mp4"
    _make_synthetic_clip(vclip, duration_s=12.0)
    cs_v = tmp_path / "cs_v.jpg"
    Image.new("RGB", (640, 360), (40, 80, 50)).save(cs_v)
    vshots = [
        ShotInfo(
            shot_id=f"S0{i}",
            start=(i - 1) * 2.4,
            end=i * 2.4,
            mid=(i - 0.5) * 2.4,
            visual_cluster_id=f"C0{i}",
        )
        for i in range(1, 6)
    ]
    vmeta = SourceMeta(
        url="https://youtube.com/watch?v=vclip",
        original_title="Clip bẻ lái",
        duration_sec=12.0,
        shots=vshots,
    )

    def lock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        txt = str(body["contents"][0]["parts"][0].get("text", ""))
        if "Pha 2/2" not in txt:
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(dup_close)}]}}]},
            )
        p2 = {
            "banned_shot_ids": [],
            "hero_beat_id": "b04",
            "beats": [
                {"id": "b01", "visual_source": "source_video", "shot_ids": ["S01"]},
                {
                    "id": "b02",
                    "visual_source": "wikimedia_photo",
                    "broll_entity_en": "Rural man",
                    "broll_query": "Rural man",
                    "shot_ids": [],
                },
                {"id": "b03", "visual_source": "source_video", "shot_ids": ["S03"]},
                {"id": "b04", "visual_source": "source_video", "shot_ids": ["S04"]},
                {"id": "b05", "visual_source": "source_video", "shot_ids": ["S05"]},
            ],
        }
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(p2)}]}}]}
        )

    locked_res = generate_viralls_script(
        vclip,
        vmeta,
        tone="shock_twist",
        narrative_mode="plot_twist_misdirect",
        validate_blueprint_retry=False,
        target_duration_preset="short_30s",
        reuse_existing_contact_sheet=True,
        contact_sheet_path=cs_v,
        api_key="AIzaSyMockKey123456789012345678901234",
        transport=httpx.MockTransport(lock_handler),
    )
    assert all(b.visual_source == "source_video" for b in locked_res.beats)
    assert all(len(b.shot_ids) >= 1 for b in locked_res.beats)
