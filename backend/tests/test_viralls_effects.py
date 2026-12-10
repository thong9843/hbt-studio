"""Unit test cho 60fps NumPy/Pillow Effects Engine (`viralls/effects.py`)."""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.viralls.effects import (
    VirallsOverlayBank,
    apply_zoom_and_shake,
    blend_cross_dissolve_rgb,
    compose_frame_layout,
    compose_frame_with_camera,
    compute_effect_transform,
    compute_safe_zone,
    compute_smart_blur_stage_rect,
    draw_freeze_red_callout,
    render_viralls_video_stream,
)
from hbt.viralls.models import VirallsStyle
from hbt.viralls.timelock import LockedBeat, ShotClip, TimeLockPlan


def test_compose_frame_layout_smart_blur_and_headline_frame() -> None:
    # Nguồn ngang 16:9 (640x360) -> smart_blur tạo nền mờ 9:16 và clip sắc nét ở giữa
    src_16_9 = np.zeros((360, 640, 3), dtype=np.uint8)
    src_16_9[:, :320] = (20, 120, 220)
    src_16_9[:, 320:] = (220, 80, 40)

    out_blur = compose_frame_layout(src_16_9, width=540, height=960, frame_layout="smart_blur")
    assert out_blur.size == (540, 960)
    # Vùng rìa trên là nền blur có màu (không đen xì)
    top_px = out_blur.getpixel((120, 40))
    assert sum(top_px) > 30

    # Nguồn dọc 9:16 (360x640) -> smart_blur phủ full-bleed
    src_9_16 = np.full((640, 360, 3), 180, dtype=np.uint8)
    out_portrait = compose_frame_layout(src_9_16, width=540, height=960, frame_layout="smart_blur")
    assert out_portrait.size == (540, 960)
    assert out_portrait.getpixel((10, 10)) == (180, 180, 180)

    # headline_frame với dải tiêu đề in hoa
    style = VirallsStyle(
        frame_layout="headline_frame",
        headline_text="SỰ THẬT BẤT NGỜ",
        credit_label="Credit: @Demo",
    )
    bank = VirallsOverlayBank(style, width=540, height=960)
    out_head = compose_frame_layout(
        src_16_9,
        width=540,
        height=960,
        frame_layout="headline_frame",
        headline_bar=bank.headline_bar,
        headline_y=bank.headline_y,
    )
    assert out_head.size == (540, 960)
    # Tại y=headline_y có nền dải tiêu đề đỏ thẫm (#18080B)
    assert out_head.getpixel((20, bank.headline_y + 10))[0] >= 18


def test_compute_effect_transform_punch_freeze_push_and_slowmo() -> None:
    # slow_push_in: tăng đều 1.00 -> 1.26
    s0, *_ = compute_effect_transform(
        "slow_push_in",
        local_t=0.0,
        duration_sec=2.0,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
    )
    s1, *_ = compute_effect_transform(
        "slow_push_in",
        local_t=2.0,
        duration_sec=2.0,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
    )
    assert s0 == 1.0 and abs(s1 - 1.26) < 1e-3

    # punch_zoom_shake: tại impact_t bật 1.32 + shake != 0, sau đó hạ về 1.18
    sp, dx, dy, _, _ = compute_effect_transform(
        "punch_zoom_shake",
        local_t=1.0,
        duration_sec=2.0,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
    )
    assert abs(sp - 1.32) < 1e-3
    assert abs(dx) > 0 and abs(dy) > 0
    sp_after, dx_after, dy_after, _, _ = compute_effect_transform(
        "punch_zoom_shake",
        local_t=1.6,
        duration_sec=2.0,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
    )
    assert abs(sp_after - 1.18) < 1e-3
    assert (dx_after, dy_after) == (0, 0)

    # freeze_red_callout: 3 frame đầu có flash trắng
    _, _, _, _, flash0 = compute_effect_transform(
        "freeze_red_callout",
        local_t=1.0,
        duration_sec=2.5,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
        is_frozen=True,
        freeze_elapsed_s=0.0,
    )
    _, _, _, _, flash4 = compute_effect_transform(
        "freeze_red_callout",
        local_t=1.1,
        duration_sec=2.5,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
        is_frozen=True,
        freeze_elapsed_s=0.1,
    )
    assert flash0 > 0.3 and flash4 == 0.0

    # apply_zoom_and_shake giữ nguyên kích thước
    base = Image.new("RGB", (540, 960), (40, 60, 80))
    zoomed = apply_zoom_and_shake(base, scale=1.2, focus_xy=(0.6, 0.4), dx=5, dy=-4)
    assert zoomed.size == (540, 960)


def test_draw_freeze_red_callout_and_credit_badge_inside_safe_zone(tmp_path) -> None:
    w, h = 540, 960
    safe_zone = compute_safe_zone(w, h)
    safe_l, safe_t, safe_r, safe_b = safe_zone

    base = Image.new("RGB", (w, h), (30, 30, 30))
    focus = (0.55, 0.45)
    drawn = draw_freeze_red_callout(
        base,
        focus_xy=focus,
        callout_text="ĐIỂM NÓNG",
        progress=1.0,
        safe_zone=safe_zone,
        brand_dir=tmp_path,
    )
    assert drawn.size == (w, h)

    # Tìm pixel đỏ #EF4444 quanh tâm focus_xy
    arr = np.asarray(drawn)
    red_mask = (arr[..., 0] >= 220) & (arr[..., 1] <= 90) & (arr[..., 2] <= 90)
    assert int(red_mask.sum()) > 150

    # Toàn bộ pixel đỏ của vòng khoanh & hộp callout đều nằm trong Safe-Zone
    ys, xs = np.where(red_mask)
    assert int(xs.min()) >= safe_l and int(xs.max()) <= safe_r
    assert int(ys.min()) >= safe_t and int(ys.max()) <= safe_b

    # Huy hiệu credit_label nằm trọn trong Safe-Zone
    style = VirallsStyle(credit_label="Credit: @TestChannel")
    bank = VirallsOverlayBank(style, width=w, height=h, brand_dir=tmp_path)
    cx, cy = bank.credit_xy
    assert cx >= safe_l and cx + bank.credit_badge.width <= safe_r
    assert cy >= safe_t and cy + bank.credit_badge.height <= safe_b


def test_draw_freeze_red_callout_empty_text_renders_plain_circle_without_label(tmp_path) -> None:
    w, h = 540, 960
    safe_zone = compute_safe_zone(w, h)
    safe_l, safe_t, safe_r, safe_b = safe_zone
    base = Image.new("RGB", (w, h), (128, 128, 128))
    drawn = draw_freeze_red_callout(
        base,
        focus_xy=(0.55, 0.45),
        callout_text="",
        progress=1.0,
        safe_zone=safe_zone,
        brand_dir=tmp_path,
    )
    arr = np.asarray(drawn)
    red_mask = (arr[..., 0] >= 220) & (arr[..., 1] <= 90) & (arr[..., 2] <= 90)
    assert int(red_mask.sum()) > 100
    ys, xs = np.where(red_mask)
    assert int(xs.min()) >= safe_l and int(xs.max()) <= safe_r
    assert int(ys.min()) >= safe_t and int(ys.max()) <= safe_b

    # Không vẽ hộp nền tối hay chữ trắng khi callout_text rỗng
    dark_box_mask = (arr[..., 0] < 40) & (arr[..., 1] < 40) & (arr[..., 2] < 60)
    white_text_mask = (arr[..., 0] > 235) & (arr[..., 1] > 235) & (arr[..., 2] > 235)
    assert int(dark_box_mask.sum()) == 0
    assert int(white_text_mask.sum()) == 0


def test_v5_balanced_16_9_framing_and_offcenter_focus_projection(tmp_path) -> None:
    sx, sy, stg_w, stg_h = compute_smart_blur_stage_rect(1080, 1920, 16.0 / 9.0)
    assert (sx, stg_w) == (0, 1080)
    assert stg_h == 624  # <= 4% crop ngang trên 16:9
    assert sy == 590

    style = VirallsStyle(
        headline_text="SIÊU XE TRIỆU ĐÔ GẶP SỰ CỐ",
        credit_label="Credit: @MartiniOfficial",
    )
    bank = VirallsOverlayBank(
        style, width=1080, height=1920, brand_dir=tmp_path, src_aspect=16.0 / 9.0
    )
    safe_l, safe_t, safe_r, safe_b = bank.safe_zone
    assert bank.smart_blur_headline is not None
    assert safe_t <= bank.credit_xy[1] < bank.smart_blur_headline_xy[1]
    assert bank.smart_blur_headline_xy[1] + bank.smart_blur_headline.height < sy
    assert sy + stg_h < bank._karaoke_bottom_y <= safe_b

    # Kiểm tra bảo toàn chữ rìa trái & rìa phải (x=3% và x=97%) khi không zoom (scale=1.0)
    edge_src = np.full((540, 960, 3), 20, dtype=np.uint8)
    edge_src[:, 24:44] = (0, 240, 120)  # vạch rìa trái (x ~ 3.5%)
    edge_src[:, 916:936] = (0, 220, 250)  # vạch rìa phải (x ~ 96.5%)
    uncropped_canvas, _ = compose_frame_with_camera(
        edge_src,
        width=540,
        height=960,
        frame_layout="smart_blur",
        focus_xy=(0.5, 0.5),
        scale=1.0,
    )
    u_arr = np.asarray(uncropped_canvas)[295 : 295 + 312]  # dải video chính ở scale 0.5x
    assert int(((u_arr[..., 1] > 200) & (u_arr[..., 2] < 150)).sum()) > 100
    assert int(((u_arr[..., 1] > 190) & (u_arr[..., 2] > 210)).sum()) > 100

    # Tạo ảnh 16:9 960x540 với ô vàng đánh dấu tại góc dưới-trái focus_xy=(0.15, 0.85)
    src = np.full((540, 960, 3), 30, dtype=np.uint8)
    src[435:485, 115:175] = (250, 220, 40)

    canvas, proj_focus = compose_frame_with_camera(
        src,
        width=540,
        height=960,
        frame_layout="smart_blur",
        focus_xy=(0.15, 0.85),
        scale=1.22,
    )
    assert canvas.size == (540, 960)
    drawn = draw_freeze_red_callout(
        canvas,
        focus_xy=proj_focus,
        callout_text="",
        progress=1.0,
        safe_zone=compute_safe_zone(540, 960),
        brand_dir=tmp_path,
    )
    arr = np.asarray(drawn)
    # Tâm vòng đỏ sau chiếu phải khớp chính xác ô vàng (sai số <= 40px theo bán kính vòng)
    yellow_mask = (arr[..., 0] >= 200) & (arr[..., 1] >= 180) & (arr[..., 2] <= 80)
    red_mask = (arr[..., 0] >= 220) & (arr[..., 1] <= 90) & (arr[..., 2] <= 90)
    assert int(yellow_mask.sum()) > 100
    assert int(red_mask.sum()) > 100
    ry, rx = np.where(red_mask)
    yy, yx = np.where(yellow_mask)
    assert abs(float(rx.mean()) - float(yx.mean())) < 35.0
    assert abs(float(ry.mean()) - float(yy.mean())) < 35.0


def test_v53_cross_dissolve_blend_and_stream_transition(tmp_path) -> None:
    a = np.full((64, 64, 3), [220, 20, 20], dtype=np.uint8)
    b = np.full((64, 64, 3), [20, 20, 220], dtype=np.uint8)
    mid = blend_cross_dissolve_rgb(a, b, 0.5)
    assert 105 <= int(mid[0, 0, 0]) <= 130
    assert 105 <= int(mid[0, 0, 2]) <= 130

    # Tạo clip 2s: 0-1s đỏ đặc, 1-2s xanh dương đặc, chạy render_viralls_video_stream @ 30fps
    src = tmp_path / "colors.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "color=c=red:size=320x568:rate=30:duration=1.0",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:size=320x568:rate=30:duration=1.0",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        timeout=30.0,
    )
    out_mp4 = tmp_path / "dissolve_out.mp4"
    plan = TimeLockPlan(
        source_duration_sec=2.0,
        total_duration_sec=2.0,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                timeline_start=0.0,
                timeline_end=1.0,
                duration_sec=1.0,
                orig_src_start=0.0,
                orig_src_end=1.0,
                eff_src_start=0.0,
                eff_src_end=1.0,
                shot_ids=["S01"],
                shot_clips=[ShotClip(shot_id="S01", src_start=0.0, src_end=1.0, timeline_dur=1.0)],
            ),
            LockedBeat(
                beat_id="b02",
                beat_index=1,
                timeline_start=1.0,
                timeline_end=2.0,
                duration_sec=1.0,
                orig_src_start=1.0,
                orig_src_end=2.0,
                eff_src_start=1.0,
                eff_src_end=2.0,
                shot_ids=["S02"],
                shot_clips=[ShotClip(shot_id="S02", src_start=1.0, src_end=2.0, timeline_dur=1.0)],
            ),
        ],
    )
    render_viralls_video_stream(
        plan,
        src,
        VirallsStyle(credit_label="Credit: @demo"),
        out_mp4,
        width=360,
        height=640,
        fps=30,
    )
    assert out_mp4.is_file() and out_mp4.stat().st_size > 1024

    # Lấy frame tại 1.03s (vừa qua điểm cắt beat -> đang cross-dissolve đỏ -> xanh dương)
    import subprocess

    from hbt.pipeline.ffutil import ffmpeg_exe

    pr = subprocess.run(
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            "1.03",
            "-i",
            str(out_mp4),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    )
    frame = np.frombuffer(pr.stdout[: 360 * 640 * 3], dtype=np.uint8).reshape((640, 360, 3))
    center = frame[320, 180]
    assert int(center[0]) > 40 and int(center[2]) > 40  # Pha trộn cả đỏ lẫn xanh dương


def test_v54_editorial_graphics_4x_hud_custom_overlay_and_no_orphan_karaoke(
    tmp_path,
) -> None:
    from hbt.viralls.effects import (
        KaraokeWord,
        _render_modern_callout_4x,
        build_smart_blur_headline_rgba,
        chunk_karaoke_words,
        load_custom_callout_overlay,
    )

    # 1. chunk_karaoke_words cấm để mồ côi 1 từ cuối câu ("cao?", "này?")
    raw_words = [
        KaraokeWord(text=w, start_s=i * 0.25, end_s=(i + 1) * 0.25)
        for i, w in enumerate(
            ["Tại", "sao", "chiếc", "siêu", "xe", "Bugatti", "lại", "đắt", "giá", "cao?"]
        )
    ]
    raw_words.extend(
        KaraokeWord(text=w, start_s=(10 + i) * 0.25, end_s=(11 + i) * 0.25, chunk_break=(i == 0))
        for i, w in enumerate(["Hãy", "xem", "ngay", "sự", "thật", "này?"])
    )
    chunks = chunk_karaoke_words(raw_words)
    assert chunks
    assert all(len(c.words) >= 2 for c in chunks)

    # 2. Header Editorial không có hộp xám đục (góc trên-trái nền hoàn toàn trong suốt alpha == 0)
    hl = build_smart_blur_headline_rgba(
        "BUGATTI CHIRON: TỪ 120 TỶ ĐẾN BẢN 600 TRIỆU?", width=540, height=960
    )
    assert hl is not None
    assert hl.getpixel((2, 2))[3] == 0

    # 3. 4x Modern Callout HUD & khe load PNG từ brand/viralls_overlays/reticle.png
    hud = _render_modern_callout_4x(160)
    assert hud.size == (160, 160)
    assert hud.getpixel((0, 0))[3] == 0

    brand_dir = tmp_path / "brand"
    overlays_dir = brand_dir / "viralls_overlays"
    overlays_dir.mkdir(parents=True)
    custom_png = Image.new("RGBA", (128, 128), (0, 240, 200, 255))
    custom_png.save(overlays_dir / "reticle.png")
    loaded = load_custom_callout_overlay(brand_dir)
    assert loaded is not None
    drawn_custom = draw_freeze_red_callout(
        Image.new("RGB", (540, 960), (80, 80, 80)),
        focus_xy=(0.5, 0.5),
        callout_text="",
        progress=1.0,
        safe_zone=compute_safe_zone(540, 960),
        custom_overlay=loaded,
    )
    arr = np.asarray(drawn_custom)
    teal_mask = (arr[..., 1] > 180) & (arr[..., 2] > 160)
    assert int(teal_mask.sum()) > 100

    # 4. Stream render tôn trọng callout_reveal_mode="off" (không đóng băng / không vẽ vòng đỏ)
    assert VirallsStyle(credit_label="Credit: @demo").callout_reveal_mode == "off"


def test_v541_google_flow_png_overlays_and_screen_blend(tmp_path) -> None:
    from hbt.viralls.effects import screen_blend_rgb

    # Screen blend với nền đen (0,0,0) giữ nguyên nền gốc; với nét đỏ (255,40,40) bật sáng rõ
    base_px = np.full((8, 8, 3), 24, dtype=np.uint8)
    ov_black = np.zeros((8, 8, 3), dtype=np.uint8)
    assert np.array_equal(screen_blend_rgb(base_px, ov_black), base_px)

    brand_dir = tmp_path / "brand"
    ov_dir = brand_dir / "viralls_overlays"
    ov_dir.mkdir(parents=True)

    # 1. bg_luxury_obsidian.png & bg_drama_crimson.png kèm badge "AI" góc dưới phải (12% bị cắt)
    bg_lux = Image.new("RGB", (360, 640), (14, 18, 28))
    ImageDraw.Draw(bg_lux).rectangle((328, 590, 355, 635), fill=(255, 255, 0))
    bg_lux.save(ov_dir / "bg_luxury_obsidian.png")
    bg_crm = Image.new("RGB", (360, 640), (42, 10, 14))
    bg_crm.save(ov_dir / "bg_drama_crimson.png")

    # 2. frame_bezel_16x9.png nền đen + viền sáng 16:9 + dấu sao góc dưới phải
    bezel = Image.new("RGB", (400, 720), (0, 0, 0))
    bd = ImageDraw.Draw(bezel)
    bd.rounded_rectangle((30, 240, 370, 430), radius=14, outline=(245, 230, 190), width=4)
    bd.rectangle((350, 650, 390, 700), fill=(255, 255, 255))
    bezel.save(ov_dir / "frame_bezel_16x9.png")

    # 3. callout_reticle.png nền đen + vòng đỏ + chữ AI góc dưới phải
    reticle = Image.new("RGB", (400, 720), (0, 0, 0))
    rd = ImageDraw.Draw(reticle)
    rd.ellipse((90, 220, 310, 440), outline=(255, 50, 60), width=8)
    rd.rectangle((340, 640, 390, 700), fill=(255, 255, 255))
    reticle.save(ov_dir / "callout_reticle.png")

    style_lux = VirallsStyle(headline_text="BUGATTI CHIRON", credit_label="Credit: @demo")
    bank_lux = VirallsOverlayBank(
        style_lux,
        width=540,
        height=960,
        brand_dir=brand_dir,
        src_aspect=16.0 / 9.0,
        topic_text="Siêu xe Bugatti W16",
    )
    assert "viralls_overlays/bg_luxury_obsidian.png" in bank_lux.overlays_used
    assert "viralls_overlays/frame_bezel_16x9.png" in bank_lux.overlays_used
    assert "viralls_overlays/callout_reticle.png" in bank_lux.overlays_used
    assert bank_lux.bg_overlay_rgb is not None
    # Vùng vàng "AI" góc dưới phải đã bị cắt sạch
    assert int(bank_lux.bg_overlay_rgb[-20:, -20:, 0].max()) < 60

    composed, _ = compose_frame_with_camera(
        np.full((270, 480, 3), 20, dtype=np.uint8),
        width=540,
        height=960,
        frame_layout="smart_blur",
        bg_overlay_rgb=bank_lux.bg_overlay_rgb,
        bezel_overlay=bank_lux.bezel_overlay,
    )
    drawn = draw_freeze_red_callout(
        composed,
        focus_xy=(0.5, 0.5),
        callout_text="",
        progress=1.0,
        safe_zone=bank_lux.safe_zone,
        brand_dir=brand_dir,
        custom_overlay=bank_lux.custom_callout_overlay,
        use_screen_blend=bank_lux.callout_use_screen,
    )
    d_arr = np.asarray(drawn)
    assert int(((d_arr[..., 0] >= 200) & (d_arr[..., 1] <= 90)).sum()) > 120

    # Mood drama chọn bg_drama_crimson.png
    bank_drama = VirallsOverlayBank(
        VirallsStyle(headline_text="BÓC PHỐT", credit_label="Credit: @demo", music_mood="suspense"),
        width=540,
        height=960,
        brand_dir=brand_dir,
        src_aspect=16.0 / 9.0,
    )
    assert "viralls_overlays/bg_drama_crimson.png" in bank_drama.overlays_used


def test_v55_wikimedia_broll_60fps_render_and_karaoke_shadow_fix(tmp_path) -> None:
    from hbt.viralls.effects import KaraokePhrase, KaraokeWord, compute_karaoke_word_coverage

    src = tmp_path / "src_16x9.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:size=640x360:rate=30:duration=2.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        timeout=20.0,
    )
    wiki_jpg = tmp_path / "wiki_car.jpg"
    wiki_im = Image.new("RGB", (960, 540), (210, 45, 55))
    ImageDraw.Draw(wiki_im).rectangle((180, 120, 780, 420), fill=(245, 245, 250))
    wiki_im.save(wiki_jpg, format="JPEG")
    wiki_im.close()

    w1 = KaraokeWord(text="Bạn", start_s=0.0, end_s=0.35, phrase_idx=0)
    w2 = KaraokeWord(text="thấy", start_s=0.35, end_s=0.70, phrase_idx=0)
    w3 = KaraokeWord(text="Đam", start_s=1.0, end_s=1.25, phrase_idx=1)
    w4 = KaraokeWord(text="mê", start_s=1.25, end_s=1.50, phrase_idx=1)
    w5 = KaraokeWord(text="lớn", start_s=1.50, end_s=1.80, phrase_idx=1)
    phrases = [
        KaraokePhrase(phrase_idx=0, start_s=0.0, end_s=0.70, words=(w1, w2)),
        KaraokePhrase(phrase_idx=1, start_s=1.0, end_s=1.80, words=(w3, w4, w5)),
    ]
    # Kiểm tra select_active_phrase không để đuôi cụm trước nuốt cụm sau dù sát nhau
    tight_p0 = KaraokePhrase(phrase_idx=0, start_s=0.0, end_s=0.99, words=(w1, w2))
    tight_p1 = KaraokePhrase(phrase_idx=1, start_s=1.0, end_s=1.80, words=(w3, w4, w5))
    picked = VirallsOverlayBank.select_active_phrase([tight_p0, tight_p1], 1.02)
    assert picked is not None and picked.phrase_idx == 1

    plan = TimeLockPlan(
        source_duration_sec=2.0,
        total_duration_sec=2.0,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                timeline_start=0.0,
                timeline_end=1.0,
                duration_sec=1.0,
                orig_src_start=0.0,
                orig_src_end=1.0,
                eff_src_start=0.0,
                eff_src_end=1.0,
                voice="Bạn thấy",
                shot_ids=["S01"],
                shot_clips=[ShotClip(shot_id="S01", src_start=0.0, src_end=1.0, timeline_dur=1.0)],
            ),
            LockedBeat(
                beat_id="b02",
                beat_index=1,
                timeline_start=1.0,
                timeline_end=2.0,
                duration_sec=1.0,
                orig_src_start=1.0,
                orig_src_end=2.0,
                eff_src_start=1.0,
                eff_src_end=2.0,
                voice="Đam mê lớn",
                visual_source="wikimedia_photo",
                broll_image_path=str(wiki_jpg),
            ),
        ],
    )
    assert compute_karaoke_word_coverage(plan, phrases) == 1.0

    out_mp4 = tmp_path / "wiki_render.mp4"
    render_viralls_video_stream(
        plan,
        src,
        VirallsStyle(headline_text="BUGATTI", credit_label="Credit: @demo"),
        out_mp4,
        width=360,
        height=640,
        fps=30,
        karaoke_phrases=phrases,
    )
    assert out_mp4.is_file() and out_mp4.stat().st_size > 1024


def test_v552_motion_rotation_vertical_layout_and_static_micro_motion(tmp_path) -> None:
    from PIL import Image

    from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
    from hbt.viralls.effects import (
        WIKIMEDIA_MOTION_STYLES,
        compose_frame_with_camera,
        compute_wikimedia_motion_params,
        detect_static_source_clip,
        select_wikimedia_motion_style,
    )
    from hbt.viralls.timelock import LockedBeat

    # 1. Xoay vòng 4 kiểu chuyển động Wikimedia, cấm lặp 2 beat kề nhau
    seq = []
    prev: str | None = None
    for i in range(6):
        m = select_wikimedia_motion_style(i, prev)
        assert prev is None or m != prev
        seq.append(m)
        prev = m
    assert set(seq[:4]) == set(WIKIMEDIA_MOTION_STYLES)
    s_in, _ = compute_wikimedia_motion_params("slow_push_in", 1.0)
    s_out, _ = compute_wikimedia_motion_params("slow_pull_out", 1.0)
    _, f_pr = compute_wikimedia_motion_params("pan_right", 1.0)
    _, f_pl = compute_wikimedia_motion_params("pan_left", 1.0)
    assert s_in == 1.07 and s_out == 1.0 and f_pr[0] > 0.5 and f_pl[0] < 0.5

    # 2. Nguồn dọc 9:16 + smart_blur không vẽ bezel hộp 16:9 nền Obsidian cho ảnh Wikimedia
    vert_src = tmp_path / "vert.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=360x640:rate=15:duration=2.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(vert_src),
        ],
        timeout=20.0,
    )
    wiki_img = tmp_path / "wiki_vert.jpg"
    Image.new("RGB", (900, 600), (20, 140, 220)).save(wiki_img)
    bank = VirallsOverlayBank(
        VirallsStyle(frame_layout="smart_blur", headline_text="TWIST", credit_label="@test"),
        width=360,
        height=640,
        src_aspect=360 / 640,
    )
    assert bank.is_vertical_source is True
    assert bank.wikimedia_bezel_overlay is None
    assert bank.wikimedia_card_size == (360, 640)

    # kiểm khung Wikimedia render từ _prepare_wikimedia_broll_rgb(..., portrait=True) đầy 360x640
    from hbt.viralls.effects import _prepare_wikimedia_broll_rgb

    port_rgb = _prepare_wikimedia_broll_rgb(wiki_img, 360, 640, portrait=True)
    comp, _ = compose_frame_with_camera(port_rgb, width=360, height=640, frame_layout="smart_blur")
    assert comp.size == (360, 640)
    comp.close()

    # 3. detect_static_source_clip phân biệt clip tĩnh (color=) vs clip động (testsrc2)
    static_mp4 = tmp_path / "static.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "color=c=0x1e40af:size=320x180:rate=15:duration=2.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(static_mp4),
        ],
        timeout=20.0,
    )
    is_st, score_st = detect_static_source_clip(static_mp4, 0.0, 2.0)
    is_dyn, score_dyn = detect_static_source_clip(vert_src, 0.0, 2.0)
    assert is_st and score_st < 3.2
    assert not is_dyn and score_dyn >= 3.2

    # render full stream với wiki_motions_used_out trên nguồn ngang có 2 beat Wikimedia
    horiz_src = tmp_path / "horiz.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=15:duration=2.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(horiz_src),
        ],
        timeout=20.0,
    )
    plan_w = TimeLockPlan(
        source_duration_sec=2.0,
        total_duration_sec=2.0,
        beats=[
            LockedBeat(
                beat_id="b01",
                beat_index=0,
                timeline_start=0.0,
                timeline_end=1.0,
                duration_sec=1.0,
                orig_src_start=0.0,
                orig_src_end=1.0,
                eff_src_start=0.0,
                eff_src_end=1.0,
                voice="Một.",
                visual_source="wikimedia_photo",
                broll_image_path=str(wiki_img),
            ),
            LockedBeat(
                beat_id="b02",
                beat_index=1,
                timeline_start=1.0,
                timeline_end=2.0,
                duration_sec=1.0,
                orig_src_start=1.0,
                orig_src_end=2.0,
                eff_src_start=1.0,
                eff_src_end=2.0,
                voice="Hai.",
                visual_source="wikimedia_photo",
                broll_image_path=str(wiki_img),
            ),
        ],
    )
    motions_log: list[str] = []
    out_rot = tmp_path / "rot.mp4"
    render_viralls_video_stream(
        plan_w,
        horiz_src,
        VirallsStyle(headline_text="TEST", credit_label="@t"),
        out_rot,
        width=360,
        height=640,
        fps=30,
        wiki_motions_used_out=motions_log,
    )
    assert out_rot.is_file()
    assert motions_log == ["slow_push_in", "pan_right"]
