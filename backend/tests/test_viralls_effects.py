"""Unit test cho 60fps NumPy/Pillow Effects Engine (`viralls/effects.py`)."""

from __future__ import annotations

import numpy as np
from PIL import Image

from hbt.viralls.effects import (
    VirallsOverlayBank,
    apply_zoom_and_shake,
    compose_frame_layout,
    compute_effect_transform,
    compute_safe_zone,
    draw_freeze_red_callout,
)
from hbt.viralls.models import VirallsStyle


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
    # slow_push_in: tăng đều 1.00 -> 1.12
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
    assert s0 == 1.0 and abs(s1 - 1.12) < 1e-3

    # punch_zoom_shake: tại impact_t bật 1.24 + shake != 0, sau đó hạ về 1.12
    sp, dx, dy, _, _ = compute_effect_transform(
        "punch_zoom_shake",
        local_t=1.0,
        duration_sec=2.0,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
    )
    assert abs(sp - 1.24) < 1e-3
    assert abs(dx) > 0 and abs(dy) > 0
    sp_after, dx_after, dy_after, _, _ = compute_effect_transform(
        "punch_zoom_shake",
        local_t=1.6,
        duration_sec=2.0,
        impact_offset_ratio=0.5,
        fps=60,
        width=1080,
    )
    assert abs(sp_after - 1.12) < 1e-3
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


def test_draw_freeze_red_callout_and_credit_badge_inside_safe_zone() -> None:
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
    bank = VirallsOverlayBank(style, width=w, height=h)
    cx, cy = bank.credit_xy
    assert cx >= safe_l and cx + bank.credit_badge.width <= safe_r
    assert cy >= safe_t and cy + bank.credit_badge.height <= safe_b


def test_draw_freeze_red_callout_empty_text_renders_plain_circle_without_label() -> None:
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
