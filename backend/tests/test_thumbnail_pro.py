"""Kiểm thử bộ sinh ảnh bìa High-CTR dùng chung (`backend/hbt/shared/thumbnail_pro.py`)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from hbt.config import BRAND_DIR
from hbt.shared.thumbnail_pro import (
    COVER_9X16_SIZE,
    RED_SPOTLIGHT_MIN_LABEL_GAP_PX,
    SAFE_BRAND_Y_MAX,
    SAFE_BRAND_Y_MIN,
    SAFE_TEXT_Y_MAX,
    SAFE_TEXT_Y_MIN,
    THUMBNAIL_PRESETS,
    VIRALLS_3X2_SIZE,
    YOUTUBE_3X2_SIZE,
    build_presets_comparison_grid,
    focal_smart_crop,
    generate_thumbnail_pro,
)


def _make_subject_image(dest: Path, *, size: tuple[int, int] = (900, 1400)) -> Path:
    im = Image.new("RGB", size, (28, 42, 64))
    try:
        draw = ImageDraw.Draw(im)
        cx = size[0] // 2
        cy = int(size[1] * 0.28)
        draw.ellipse((cx - 120, cy - 120, cx + 120, cy + 120), fill=(225, 168, 92))
        draw.rectangle((cx - 140, cy + 120, cx + 140, size[1] - 120), fill=(185, 58, 48))
        im.save(dest, format="PNG")
    finally:
        im.close()
    return dest


def test_focal_smart_crop_keeps_upper_center_subject(tmp_path: Path) -> None:
    src_path = _make_subject_image(tmp_path / "portrait.png", size=(800, 1400))
    with Image.open(src_path) as raw:
        cropped_3x2 = focal_smart_crop(raw, YOUTUBE_3X2_SIZE)
        try:
            assert cropped_3x2.size == YOUTUBE_3X2_SIZE
            arr = np.asarray(cropped_3x2)
            # Vùng mặt màu vàng ấm (225, 168, 92) ở phía trên vẫn nằm trong khung 3:2
            warm_mask = (arr[:, :, 0] > 190) & (arr[:, :, 1] > 140) & (arr[:, :, 2] < 130)
            assert int(warm_mask.sum()) > 1500
        finally:
            cropped_3x2.close()


def test_all_three_thumbnail_presets_safe_zone_and_outputs(tmp_path: Path) -> None:
    p1 = _make_subject_image(tmp_path / "p1.png", size=(1080, 1920))
    p2 = _make_subject_image(tmp_path / "p2.png", size=(1080, 1920))

    for preset in THUMBNAIL_PRESETS:
        out_dir = tmp_path / preset
        res = generate_thumbnail_pro(
            p1,
            out_dir,
            hook_text="Bê tông tự lành 2000 năm",
            preset=preset,
            series="Vì Sao Lịch Sử",
            secondary_image=p2,
            brand_dir=BRAND_DIR,
        )
        assert res.preset == preset
        assert res.cover_9x16.is_file()
        assert res.youtube_3x2.is_file()

        with Image.open(res.cover_9x16) as im9:
            assert im9.size == COVER_9X16_SIZE
        with Image.open(res.youtube_3x2) as im3:
            assert im3.size == YOUTUBE_3X2_SIZE

        tx0, ty0, tx1, ty1 = res.text_bbox_9x16
        assert 0 <= tx0 < tx1 <= COVER_9X16_SIZE[0]
        assert SAFE_TEXT_Y_MIN <= ty0 < ty1 <= SAFE_TEXT_Y_MAX

        bx0, by0, bx1, by1 = res.brand_bbox_9x16
        assert 0 <= bx0 < bx1 <= COVER_9X16_SIZE[0]
        assert SAFE_BRAND_Y_MIN <= by0 < by1 <= SAFE_BRAND_Y_MAX

    grid_out = tmp_path / "grid.png"
    build_presets_comparison_grid(
        p1,
        grid_out,
        hook_text="Bê tông tự lành 2000 năm",
        series="Vì Sao Lịch Sử",
        secondary_image=p2,
        brand_dir=BRAND_DIR,
    )
    assert grid_out.is_file()
    with Image.open(grid_out) as g:
        assert g.width > 1500
        assert g.height > 1200


def test_red_spotlight_3x2_extreme_top_focus_clears_label_and_hook_text(tmp_path: Path) -> None:
    p1 = _make_subject_image(tmp_path / "p1.png", size=(1080, 1920))
    for sz in (YOUTUBE_3X2_SIZE, VIRALLS_3X2_SIZE):
        out_dir = tmp_path / f"sz_{sz[0]}x{sz[1]}"
        res = generate_thumbnail_pro(
            p1,
            out_dir,
            hook_text="SỰ THẬT CÂY ĐÁNH RĂNG",
            preset="red_spotlight",
            series="HAY BIẾT TUỐT",
            brand_dir=BRAND_DIR,
            focus_xy=(0.5, 0.08),
            size_3x2=sz,
        )
        with Image.open(res.youtube_3x2) as im3:
            assert im3.size == sz
        assert res.circle_bbox_3x2 is not None
        assert res.label_bbox_3x2 is not None
        assert res.text_bbox_3x2 is not None
        assert res.label_gap_px_3x2 is not None
        assert res.label_gap_px_3x2 >= RED_SPOTLIGHT_MIN_LABEL_GAP_PX
        assert res.circle_bbox_3x2[1] >= res.label_bbox_3x2[3] + RED_SPOTLIGHT_MIN_LABEL_GAP_PX
        assert res.circle_bbox_3x2[3] <= res.text_bbox_3x2[1]


def test_red_spotlight_3x2_default_focus_clears_series_label(tmp_path: Path) -> None:
    p1 = _make_subject_image(tmp_path / "p1.png", size=(1080, 1920))
    res = generate_thumbnail_pro(
        p1,
        tmp_path / "default_focus",
        hook_text="Sự thật bất ngờ",
        preset="red_spotlight",
        series="Hay Biết Tuốt",
        brand_dir=BRAND_DIR,
        focus_xy=None,
        size_3x2=YOUTUBE_3X2_SIZE,
    )
    assert res.circle_bbox_3x2 is not None
    assert res.label_bbox_3x2 is not None
    assert res.text_bbox_3x2 is not None
    assert res.label_gap_px_3x2 is not None
    assert res.label_gap_px_3x2 > 0
    assert res.label_gap_px_3x2 >= RED_SPOTLIGHT_MIN_LABEL_GAP_PX
    assert res.circle_bbox_3x2[1] > res.label_bbox_3x2[3]
    assert res.circle_bbox_3x2[3] < res.text_bbox_3x2[1]
