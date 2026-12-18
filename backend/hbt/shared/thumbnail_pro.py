"""Bộ sinh ảnh bìa High-CTR dùng chung cho HBT Studio (HBT Core & các động cơ khác).

Xuất đồng thời 2 chuẩn ảnh bìa:
- `cover_9x16.jpg` (1080x1920): khóa Safe-Zone chữ `y = 580..1360`, nhãn/logo `y = 240..1680`.
- `youtube_3x2.jpg` (1080x720): tối ưu hiển thị YouTube Shorts / YouTube.

Hỗ trợ 3 preset bảng màu Hay Biết Tuốt (#D9232E, #FACC15, #FFFFFF, #0B0D12):
- `editorial_hook` (mặc định)
- `red_spotlight`
- `split_contrast`
"""

from __future__ import annotations

import math
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from hbt.config import BRAND_DIR
from hbt.shared.pillow_utils import load_cached_font

ThumbnailPreset = Literal["editorial_hook", "red_spotlight", "split_contrast"]
THUMBNAIL_PRESETS: tuple[str, ...] = ("editorial_hook", "red_spotlight", "split_contrast")
DEFAULT_THUMBNAIL_PRESET: ThumbnailPreset = "editorial_hook"

COVER_9X16_SIZE: tuple[int, int] = (1080, 1920)
YOUTUBE_3X2_SIZE: tuple[int, int] = (1080, 720)
VIRALLS_3X2_SIZE: tuple[int, int] = (1500, 1000)
RED_SPOTLIGHT_MIN_LABEL_GAP_PX = 18

SAFE_TEXT_Y_MIN = 580
SAFE_TEXT_Y_MAX = 1360
SAFE_BRAND_Y_MIN = 240
SAFE_BRAND_Y_MAX = 1680

COLOR_RED: tuple[int, int, int] = (217, 35, 46)  # #D9232E
COLOR_YELLOW: tuple[int, int, int] = (250, 204, 21)  # #FACC15
COLOR_WHITE: tuple[int, int, int] = (255, 255, 255)  # #FFFFFF
COLOR_INK: tuple[int, int, int] = (11, 13, 18)  # #0B0D12

FONT_DIR: Path = Path(__file__).resolve().parents[1] / "fonts"
LOGO_FILE = "hbt-logo-mark.png"
JPEG_QUALITY = 93

_measure_img = Image.new("L", (4, 4), 0)
_measure_draw = ImageDraw.Draw(_measure_img)


@dataclass
class ThumbnailProResult:
    """Kết quả sinh bộ ảnh bìa High-CTR (9:16 + 3:2)."""

    cover_9x16: Path
    youtube_3x2: Path
    preset: str
    hook_text: str
    text_bbox_9x16: tuple[int, int, int, int]
    brand_bbox_9x16: tuple[int, int, int, int]
    circle_bbox_3x2: tuple[int, int, int, int] | None = None
    label_bbox_3x2: tuple[int, int, int, int] | None = None
    text_bbox_3x2: tuple[int, int, int, int] | None = None
    label_gap_px_3x2: int | None = None


def normalize_thumbnail_preset(preset: str | None) -> ThumbnailPreset:
    """Chuẩn hóa tên preset về 1 trong 3 giá trị hợp lệ."""
    clean = (preset or "").strip().lower()
    if clean in THUMBNAIL_PRESETS:
        return clean  # type: ignore[return-value]
    return DEFAULT_THUMBNAIL_PRESET


def _get_font(
    size: int, *, bold_only: bool = False
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    name = "BeVietnamPro-Bold.ttf" if bold_only else "BeVietnamPro-ExtraBold.ttf"
    path = FONT_DIR / name
    if not path.is_file():
        path = FONT_DIR / "BeVietnamPro-Bold.ttf"
    return load_cached_font(path if path.is_file() else None, max(16, int(size)))


def _compute_focal_center(img: Image.Image) -> tuple[float, float]:
    """Tính tọa độ trọng tâm `(cx, cy)` chuẩn hóa [0..1] ưu tiên vùng trên-giữa cho chủ thể."""
    w, h = img.size
    default_cx = 0.50
    default_cy = 0.30 if h >= w * 0.9 else 0.38

    probe_w = 96
    probe_h = max(24, int(round(probe_w * (h / max(1, w)))))
    small = img.convert("L").resize((probe_w, probe_h), Image.Resampling.BILINEAR)
    edges = small.filter(ImageFilter.FIND_EDGES)
    try:
        arr = np.asarray(edges, dtype=np.float32)
        if arr.size == 0:
            return default_cx, default_cy
        # Giảm trọng số vùng rìa ngoài để tránh hút nhầm khung viền trang trí
        yy, xx = np.mgrid[0 : arr.shape[0], 0 : arr.shape[1]]
        weights = np.maximum(0.0, arr - float(np.percentile(arr, 65)))
        total_w = float(weights.sum())
        if total_w <= 1e-3:
            return default_cx, default_cy
        sal_cx = float((xx * weights).sum() / total_w) / max(1, arr.shape[1] - 1)
        sal_cy = float((yy * weights).sum() / total_w) / max(1, arr.shape[0] - 1)
        cx = max(0.30, min(0.70, 0.55 * default_cx + 0.45 * sal_cx))
        cy = max(0.22, min(0.55, 0.65 * default_cy + 0.35 * sal_cy))
        return round(cx, 4), round(cy, 4)
    finally:
        edges.close()
        small.close()


def _focal_smart_crop_mapped(
    img: Image.Image,
    target_size: tuple[int, int],
    *,
    focus_xy: tuple[float, float] | None = None,
) -> tuple[Image.Image, tuple[float, float] | None]:
    """Cắt ảnh theo điểm trọng tâm (hoặc `focus_xy` tường minh) và quy đổi tọa độ sau cắt."""
    tw, th = target_size
    sw, sh = img.size
    if sw <= 0 or sh <= 0:
        return Image.new("RGB", target_size, COLOR_INK), focus_xy

    if focus_xy is not None:
        cx = max(0.05, min(0.95, float(focus_xy[0])))
        cy = max(0.05, min(0.95, float(focus_xy[1])))
    else:
        cx, cy = _compute_focal_center(img)

    target_ar = tw / max(1, th)
    src_ar = sw / max(1, sh)

    if src_ar > target_ar:
        crop_h = sh
        crop_w = max(1, int(round(sh * target_ar)))
        left = int(round(cx * sw - crop_w / 2.0))
        left = max(0, min(sw - crop_w, left))
        top = 0
    else:
        crop_w = sw
        crop_h = max(1, int(round(sw / target_ar)))
        anchor_ratio = 0.50 if focus_xy is not None else 0.42
        top = int(round(cy * sh - crop_h * anchor_ratio))
        top = max(0, min(sh - crop_h, top))
        left = 0

    cropped = img.crop((left, top, left + crop_w, top + crop_h))
    try:
        resized = cropped.resize((tw, th), Image.Resampling.LANCZOS)
    finally:
        cropped.close()

    mapped_focus: tuple[float, float] | None = None
    if focus_xy is not None:
        mx = max(0.05, min(0.95, (float(focus_xy[0]) * sw - left) / max(1, crop_w)))
        my = max(0.05, min(0.95, (float(focus_xy[1]) * sh - top) / max(1, crop_h)))
        mapped_focus = (round(mx, 4), round(my, 4))
    return resized, mapped_focus


def focal_smart_crop(img: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    """Cắt ảnh theo điểm trọng tâm (ưu tiên vùng trên-giữa, giữ chủ thể) và resize LANCZOS."""
    cropped, _ = _focal_smart_crop_mapped(img, target_size)
    return cropped


def _split_balanced_lines(text: str, max_lines: int = 2) -> list[str]:
    clean = unicodedata.normalize("NFC", " ".join((text or "").split())).strip().upper()
    if not clean:
        return ["SỰ THẬT THÚ VỊ"]
    words = clean.split()
    if len(words) <= 2 or max_lines <= 1:
        return [clean]
    if max_lines == 2:
        best_idx = max(1, len(words) // 2)
        best_diff = 10**9
        for idx in range(1, len(words)):
            l1 = " ".join(words[:idx])
            l2 = " ".join(words[idx:])
            diff = abs(len(l1) - len(l2))
            if diff < best_diff:
                best_diff = diff
                best_idx = idx
        return [" ".join(words[:best_idx]), " ".join(words[best_idx:])]
    return [clean]


def layout_hook_lines(
    text: str,
    *,
    max_width: int,
    max_height: int,
    max_size: int = 128,
    min_size: int = 38,
) -> tuple[list[str], int, int]:
    """Tự động chia dòng cân đối và co cỡ chữ bằng `textbbox` sao cho 0px tràn biên."""
    lines = _split_balanced_lines(text, max_lines=2)
    chosen_size = min_size
    chosen_stroke = max(3, int(round(min_size * 0.09)))

    for sz in range(max_size, min_size - 1, -4):
        fnt = _get_font(sz)
        stroke = max(3, int(round(sz * 0.09)))
        line_widths: list[int] = []
        line_heights: list[int] = []
        for ln in lines:
            x0, y0, x1, y1 = _measure_draw.textbbox((0, 0), ln, font=fnt, stroke_width=stroke)
            line_widths.append((x1 - x0) + 10)
            line_heights.append((y1 - y0) + 12)
        gap = max(14, int(round(sz * 0.16)))
        total_h = sum(line_heights) + gap * max(0, len(lines) - 1)
        if max(line_widths) <= max_width and total_h <= max_height:
            chosen_size = sz
            chosen_stroke = stroke
            break

    # Fallback thêm 3 dòng nếu chữ quá dài vẫn chạm max_width ở min_size
    fnt_chk = _get_font(chosen_size)
    max_w_chk = max(
        _measure_draw.textbbox((0, 0), ln, font=fnt_chk, stroke_width=chosen_stroke)[2]
        - _measure_draw.textbbox((0, 0), ln, font=fnt_chk, stroke_width=chosen_stroke)[0]
        for ln in lines
    )
    if max_w_chk > max_width:
        words = " ".join(lines).split()
        wrapped: list[str] = []
        cur = ""
        for tok in words:
            cand = f"{cur} {tok}".strip()
            box = _measure_draw.textbbox((0, 0), cand, font=fnt_chk, stroke_width=chosen_stroke)
            if (box[2] - box[0]) + 10 <= max_width or not cur:
                cur = cand
            else:
                wrapped.append(cur)
                cur = tok
        if cur:
            wrapped.append(cur)
        lines = wrapped[:3]

    return lines, chosen_size, chosen_stroke


def _apply_vignette(canvas: Image.Image, *, darkness: float = 0.56) -> Image.Image:
    w, h = canvas.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    try:
        draw = ImageDraw.Draw(overlay)
        top_a = int(round(215 * darkness))
        mid_a = int(round(125 * darkness))
        bot_a = int(round(225 * darkness))
        step = 16
        for y in range(0, h, step):
            ratio = y / max(1, h - 1)
            if ratio < 0.5:
                u = ratio / 0.5
                alpha = int(round(top_a * (1 - u) + mid_a * u))
            else:
                u = (ratio - 0.5) / 0.5
                alpha = int(round(mid_a * (1 - u) + bot_a * u))
            draw.rectangle((0, y, w, min(h, y + step)), fill=(*COLOR_INK, alpha))
        base_rgba = canvas.convert("RGBA")
        try:
            comp = Image.alpha_composite(base_rgba, overlay)
            try:
                return comp.convert("RGB")
            finally:
                comp.close()
        finally:
            base_rgba.close()
    finally:
        overlay.close()


def _draw_series_pill(
    canvas: Image.Image,
    series: str,
    *,
    y_top: int,
    max_w: int,
    font_size: int,
) -> tuple[int, int, int, int] | None:
    label = unicodedata.normalize("NFC", (series or "").strip()).upper()
    if not label:
        return None
    fnt = _get_font(font_size, bold_only=True)
    x0, y0, x1, y1 = _measure_draw.textbbox((0, 0), label, font=fnt)
    tw, th = x1 - x0, y1 - y0
    pad_x, pad_y = 32, 16
    pw = min(max_w, tw + 2 * pad_x)
    ph = th + 2 * pad_y
    px0 = (canvas.width - pw) // 2
    py0 = y_top

    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    try:
        d = ImageDraw.Draw(overlay)
        d.rounded_rectangle(
            (px0, py0, px0 + pw, py0 + ph),
            radius=ph // 2,
            fill=(*COLOR_RED, 245),
            outline=(*COLOR_YELLOW, 255),
            width=3,
        )
        tx = px0 + (pw - tw) / 2 - x0
        ty = py0 + (ph - th) / 2 - y0
        d.text((tx, ty), label, font=fnt, fill=(*COLOR_WHITE, 255))
        rgba = canvas.convert("RGBA")
        try:
            merged = Image.alpha_composite(rgba, overlay)
            canvas.paste(merged.convert("RGB"))
            merged.close()
        finally:
            rgba.close()
    finally:
        overlay.close()
    return (px0, py0, px0 + pw, py0 + ph)


def _paste_brand_logo(
    canvas: Image.Image,
    brand_dir: Path | None,
    *,
    y_top: int,
    max_w: int = 210,
    max_h: int = 120,
) -> tuple[int, int, int, int] | None:
    bdir = Path(brand_dir or BRAND_DIR)
    logo_path = bdir / LOGO_FILE
    if not logo_path.is_file():
        return None
    try:
        with Image.open(logo_path) as raw_logo:
            logo_rgba = raw_logo.convert("RGBA")
            try:
                scale = min(max_w / max(1, logo_rgba.width), max_h / max(1, logo_rgba.height))
                lw = max(1, int(round(logo_rgba.width * scale)))
                lh = max(1, int(round(logo_rgba.height * scale)))
                resized = logo_rgba.resize((lw, lh), Image.Resampling.LANCZOS)
                try:
                    lx = (canvas.width - lw) // 2
                    ly = y_top
                    base_rgba = canvas.convert("RGBA")
                    try:
                        base_rgba.alpha_composite(resized, (lx, ly))
                        canvas.paste(base_rgba.convert("RGB"))
                    finally:
                        base_rgba.close()
                    return (lx, ly, lx + lw, ly + lh)
                finally:
                    resized.close()
            finally:
                logo_rgba.close()
    except Exception:
        return None


def _draw_hook_text_block(
    canvas: Image.Image,
    lines: list[str],
    font_size: int,
    stroke: int,
    *,
    center_y: int,
    card_bg: tuple[int, int, int, int] | None = None,
    card_border: tuple[int, int, int, int] | None = None,
    accent_bar: bool = False,
) -> tuple[int, int, int, int]:
    fnt = _get_font(font_size)
    metrics: list[tuple[str, int, int, int, int]] = []
    for ln in lines:
        x0, y0, x1, y1 = _measure_draw.textbbox((0, 0), ln, font=fnt, stroke_width=stroke)
        metrics.append((ln, x0, y0, x1 - x0, y1 - y0))

    gap = max(14, int(round(font_size * 0.16)))
    total_h = sum(m[4] for m in metrics) + gap * max(0, len(metrics) - 1)
    max_lw = max(m[3] for m in metrics)

    cur_y = int(round(center_y - total_h / 2.0))
    pad_x, pad_y = 34, 24
    shadow_dx, shadow_dy = 6, 8

    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    try:
        d = ImageDraw.Draw(overlay)
        bbox_x0 = int((canvas.width - max_lw) / 2) - 4
        bbox_y0 = cur_y - 4
        bbox_x1 = int((canvas.width + max_lw) / 2) + shadow_dx + 4
        bbox_y1 = cur_y + total_h + shadow_dy + 4

        if card_bg is not None:
            cx0 = max(36, bbox_x0 - pad_x)
            cy0 = max(20, bbox_y0 - pad_y)
            cx1 = min(canvas.width - 36, bbox_x1 + pad_x - shadow_dx)
            cy1 = min(canvas.height - 20, bbox_y1 + pad_y - shadow_dy)
            d.rounded_rectangle(
                (cx0, cy0, cx1, cy1),
                radius=24,
                fill=card_bg,
                outline=card_border or (*COLOR_RED, 255),
                width=5,
            )
            bbox_x0, bbox_y0, bbox_x1, bbox_y1 = cx0, cy0, cx1, cy1
        elif accent_bar:
            bar_w = min(canvas.width - 140, max(220, int(max_lw * 0.55)))
            bx0 = (canvas.width - bar_w) // 2
            by0 = max(20, bbox_y0 - 24)
            d.rounded_rectangle((bx0, by0, bx0 + bar_w, by0 + 10), radius=5, fill=(*COLOR_RED, 255))
            bbox_y0 = by0

        y_cursor = cur_y
        last_idx = len(metrics) - 1
        for idx, (ln, x0, y0, lw, lh) in enumerate(metrics):
            tx = int(round((canvas.width - lw) / 2.0)) - x0
            ty = y_cursor - y0
            fill_col = COLOR_YELLOW if (idx == last_idx and len(metrics) >= 2) else COLOR_WHITE
            if len(metrics) == 1:
                fill_col = COLOR_YELLOW
            d.text(
                (tx + shadow_dx, ty + shadow_dy),
                ln,
                font=fnt,
                fill=(*COLOR_INK, 210),
                stroke_width=stroke,
                stroke_fill=(*COLOR_INK, 210),
            )
            d.text(
                (tx, ty),
                ln,
                font=fnt,
                fill=(*fill_col, 255),
                stroke_width=stroke,
                stroke_fill=(*COLOR_INK, 255),
            )
            y_cursor += lh + gap

        rgba = canvas.convert("RGBA")
        try:
            merged = Image.alpha_composite(rgba, overlay)
            canvas.paste(merged.convert("RGB"))
            merged.close()
        finally:
            rgba.close()
    finally:
        overlay.close()

    return (
        max(0, bbox_x0),
        max(0, bbox_y0),
        min(canvas.width, bbox_x1),
        min(canvas.height, bbox_y1),
    )


def _merge_bboxes(
    boxes: list[tuple[int, int, int, int] | None],
) -> tuple[int, int, int, int]:
    valid = [b for b in boxes if b is not None]
    if not valid:
        return (0, 0, 0, 0)
    return (
        min(b[0] for b in valid),
        min(b[1] for b in valid),
        max(b[2] for b in valid),
        max(b[3] for b in valid),
    )


def _render_editorial_hook(
    primary: Image.Image,
    target_size: tuple[int, int],
    hook_text: str,
    series: str,
    brand_dir: Path | None,
    *,
    focus_xy: tuple[float, float] | None = None,
) -> tuple[Image.Image, tuple[int, int, int, int], tuple[int, int, int, int]]:
    w, h = target_size
    is_vertical = h > w
    cropped, _ = _focal_smart_crop_mapped(primary, target_size, focus_xy=focus_xy)
    try:
        canvas = _apply_vignette(cropped, darkness=0.58)
    finally:
        cropped.close()

    if is_vertical:
        pill_box = _draw_series_pill(canvas, series, y_top=264, max_w=780, font_size=34)
        lines, fsize, stroke = layout_hook_lines(
            hook_text, max_width=920, max_height=480, max_size=122
        )
        text_box = _draw_hook_text_block(
            canvas, lines, fsize, stroke, center_y=960, accent_bar=True
        )
        logo_box = _paste_brand_logo(canvas, brand_dir, y_top=1440, max_w=220, max_h=120)
        return canvas, text_box, _merge_bboxes([pill_box, logo_box])

    s = w / 1080.0
    pill_box = _draw_series_pill(
        canvas,
        series,
        y_top=int(round(36 * s)),
        max_w=int(round(640 * s)),
        font_size=max(20, int(round(26 * s))),
    )
    lines, fsize, stroke = layout_hook_lines(
        hook_text,
        max_width=int(round(920 * s)),
        max_height=int(round(380 * s)),
        max_size=int(round(102 * s)),
    )
    text_box = _draw_hook_text_block(
        canvas, lines, fsize, stroke, center_y=int(round(h * 0.54)), accent_bar=True
    )
    logo_box = _paste_brand_logo(
        canvas,
        brand_dir,
        y_top=int(round(h - 112 * s)),
        max_w=int(round(160 * s)),
        max_h=int(round(78 * s)),
    )
    return canvas, text_box, _merge_bboxes([pill_box, logo_box])


def _render_red_spotlight(
    primary: Image.Image,
    target_size: tuple[int, int],
    hook_text: str,
    series: str,
    brand_dir: Path | None,
    *,
    focus_xy: tuple[float, float] | None = None,
) -> tuple[
    Image.Image,
    tuple[int, int, int, int],
    tuple[int, int, int, int],
    tuple[int, int, int, int],
    tuple[int, int, int, int] | None,
    int,
]:
    w, h = target_size
    is_vertical = h > w
    s = w / 1080.0
    cropped, mapped_focus = _focal_smart_crop_mapped(primary, target_size, focus_xy=focus_xy)
    try:
        canvas = _apply_vignette(cropped, darkness=0.44)
    finally:
        cropped.close()

    # 1. Vẽ trước nhãn trên + khối Hook dưới để đo AABB thật, bảo đảm vòng đỏ không bao giờ chạm chữ
    if is_vertical:
        pill_box = _draw_series_pill(canvas, series, y_top=260, max_w=760, font_size=32)
        lines, fsize, stroke = layout_hook_lines(
            hook_text, max_width=840, max_height=280, max_size=96
        )
        text_box = _draw_hook_text_block(
            canvas,
            lines,
            fsize,
            stroke,
            center_y=1180,
            card_bg=(*COLOR_INK, 232),
            card_border=(*COLOR_RED, 255),
        )
        logo_box = _paste_brand_logo(canvas, brand_dir, y_top=1445, max_w=210, max_h=115)
    else:
        pill_box = _draw_series_pill(
            canvas,
            series,
            y_top=int(round(24 * s)),
            max_w=int(round(620 * s)),
            font_size=max(18, int(round(24 * s))),
        )
        lines, fsize, stroke = layout_hook_lines(
            hook_text,
            max_width=int(round(860 * s)),
            max_height=int(round(175 * s)),
            max_size=int(round(76 * s)),
        )
        text_box = _draw_hook_text_block(
            canvas,
            lines,
            fsize,
            stroke,
            center_y=int(round(h * 0.72)),
            card_bg=(*COLOR_INK, 232),
            card_border=(*COLOR_RED, 255),
        )
        logo_y = max(text_box[3] + int(round(10 * s)), h - int(round(78 * s)))
        logo_box = _paste_brand_logo(
            canvas,
            brand_dir,
            y_top=min(logo_y, h - int(round(52 * s))),
            max_w=int(round(145 * s)),
            max_h=int(round(60 * s)),
        )

    # 2. Tính khoảng đệm an toàn tuyệt đối giữa đáy nhãn trên & đỉnh khối Hook dưới
    min_gap_px = max(RED_SPOTLIGHT_MIN_LABEL_GAP_PX, int(round(26 * s)))
    label_bottom_y = pill_box[3] if pill_box is not None else int(round(24 * s))
    avail_top = label_bottom_y + min_gap_px
    avail_bot = text_box[1] - min_gap_px
    if avail_bot - avail_top < 64:
        avail_top = label_bottom_y + RED_SPOTLIGHT_MIN_LABEL_GAP_PX
        avail_bot = max(avail_top + 64, text_box[1] - 12)

    halo_pad = max(8, int(round(14 * s)))
    outer_stroke = max(3, int(round(4 * s)))
    inner_stroke = max(6, int(round(11 * s)))
    max_total_r = max(28, (avail_bot - avail_top) // 2 - 2)
    desired_r = int(round(min(w, h) * (0.22 if is_vertical else 0.135)))
    radius = max(18, min(desired_r, max_total_r - halo_pad - outer_stroke))
    total_r = radius + halo_pad + outer_stroke

    margin_x = max(24, int(round(60 * s)))
    if mapped_focus is not None:
        raw_cx = int(round(mapped_focus[0] * w))
        raw_cy = int(round(mapped_focus[1] * h))
    else:
        raw_cx = w // 2
        raw_cy = (
            (avail_top + avail_bot) // 2
            if is_vertical
            else int(round(avail_top + (avail_bot - avail_top) * 0.54))
        )

    ring_cx = max(margin_x + total_r, min(w - margin_x - total_r, raw_cx))
    ring_cy = max(avail_top + total_r, min(avail_bot - total_r, raw_cy))

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    try:
        d = ImageDraw.Draw(overlay)
        d.ellipse(
            (
                ring_cx - radius - halo_pad,
                ring_cy - radius - halo_pad,
                ring_cx + radius + halo_pad,
                ring_cy + radius + halo_pad,
            ),
            outline=(*COLOR_YELLOW, 225),
            width=outer_stroke,
        )
        d.ellipse(
            (ring_cx - radius, ring_cy - radius, ring_cx + radius, ring_cy + radius),
            outline=(*COLOR_RED, 255),
            width=inner_stroke,
        )
        # Vẽ mũi tên chỉ vào vòng tròn khi có focus_xy tường minh (trong avail_top..avail_bot)
        if mapped_focus is not None:
            from_left = ring_cx >= w // 2
            tip_x = (
                ring_cx - total_r - int(round(8 * s))
                if from_left
                else ring_cx + total_r + int(round(8 * s))
            )
            tail_x = tip_x - int(round(110 * s)) if from_left else tip_x + int(round(110 * s))
            tail_x = max(margin_x, min(w - margin_x, tail_x))
            tip_y = ring_cy
            tail_y = max(avail_top + 12, min(avail_bot - 12, ring_cy - int(round(26 * s))))
            d.line([(tail_x, tail_y), (tip_x, tip_y)], fill=(*COLOR_RED, 255), width=inner_stroke)
            ang = math.atan2(tip_y - tail_y, tip_x - tail_x)
            hlen = max(14, int(round(26 * s)))
            p1 = (tip_x - hlen * math.cos(ang - 0.50), tip_y - hlen * math.sin(ang - 0.50))
            p2 = (tip_x - hlen * math.cos(ang + 0.50), tip_y - hlen * math.sin(ang + 0.50))
            d.polygon([(tip_x, tip_y), p1, p2], fill=(*COLOR_RED, 255))

        rgba = canvas.convert("RGBA")
        try:
            merged = Image.alpha_composite(rgba, overlay)
            canvas.paste(merged.convert("RGB"))
            merged.close()
        finally:
            rgba.close()
    finally:
        overlay.close()

    circle_bbox = (
        ring_cx - total_r,
        ring_cy - total_r,
        ring_cx + total_r,
        ring_cy + total_r,
    )
    label_gap_px = circle_bbox[1] - label_bottom_y
    return (
        canvas,
        text_box,
        _merge_bboxes([pill_box, logo_box]),
        circle_bbox,
        pill_box,
        label_gap_px,
    )


def _render_split_contrast(
    primary: Image.Image,
    secondary: Image.Image | None,
    target_size: tuple[int, int],
    hook_text: str,
    series: str,
    brand_dir: Path | None,
    *,
    focus_xy: tuple[float, float] | None = None,
) -> tuple[Image.Image, tuple[int, int, int, int], tuple[int, int, int, int]]:
    w, h = target_size
    is_vertical = h > w

    left_crop, _ = _focal_smart_crop_mapped(primary, target_size, focus_xy=focus_xy)
    if secondary is not None:
        right_crop, _ = _focal_smart_crop_mapped(secondary, target_size)
    else:
        enh = ImageEnhance.Contrast(left_crop)
        contrasted = enh.enhance(1.35)
        try:
            right_crop = contrasted.convert("L").convert("RGB")
        finally:
            contrasted.close()

    try:
        mask = Image.new("L", (w, h), 0)
        try:
            md = ImageDraw.Draw(mask)
            if is_vertical:
                split_y = int(round(h * 0.50))
                skew = 90
                md.polygon([(0, split_y + skew), (w, split_y - skew), (w, h), (0, h)], fill=255)
            else:
                split_x = int(round(w * 0.50))
                skew = int(round(70 * (w / 1080.0)))
                md.polygon([(split_x + skew, 0), (w, 0), (w, h), (split_x - skew, h)], fill=255)
            composed = Image.composite(right_crop, left_crop, mask)
        finally:
            mask.close()
    finally:
        left_crop.close()
        right_crop.close()

    try:
        canvas = _apply_vignette(composed, darkness=0.45)
    finally:
        composed.close()

    # Dải phân cách chéo đỏ-vàng sắc nét
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    try:
        d = ImageDraw.Draw(overlay)
        if is_vertical:
            split_y = int(round(h * 0.50))
            skew = 90
            d.line([(0, split_y + skew), (w, split_y - skew)], fill=(*COLOR_YELLOW, 255), width=14)
            d.line([(0, split_y + skew), (w, split_y - skew)], fill=(*COLOR_RED, 255), width=6)
        else:
            split_x = int(round(w * 0.50))
            skew = int(round(70 * (w / 1080.0)))
            d.line([(split_x + skew, 0), (split_x - skew, h)], fill=(*COLOR_YELLOW, 255), width=14)
            d.line([(split_x + skew, 0), (split_x - skew, h)], fill=(*COLOR_RED, 255), width=6)
        rgba = canvas.convert("RGBA")
        try:
            merged = Image.alpha_composite(rgba, overlay)
            canvas.paste(merged.convert("RGB"))
            merged.close()
        finally:
            rgba.close()
    finally:
        overlay.close()

    if is_vertical:
        pill_box = _draw_series_pill(canvas, series, y_top=264, max_w=760, font_size=32)
        lines, fsize, stroke = layout_hook_lines(
            hook_text, max_width=840, max_height=310, max_size=98
        )
        text_box = _draw_hook_text_block(
            canvas,
            lines,
            fsize,
            stroke,
            center_y=960,
            card_bg=(*COLOR_INK, 236),
            card_border=(*COLOR_YELLOW, 255),
        )
        logo_box = _paste_brand_logo(canvas, brand_dir, y_top=1445, max_w=210, max_h=115)
        return canvas, text_box, _merge_bboxes([pill_box, logo_box])

    s = w / 1080.0
    pill_box = _draw_series_pill(
        canvas,
        series,
        y_top=int(round(32 * s)),
        max_w=int(round(620 * s)),
        font_size=max(18, int(round(24 * s))),
    )
    lines, fsize, stroke = layout_hook_lines(
        hook_text,
        max_width=int(round(860 * s)),
        max_height=int(round(250 * s)),
        max_size=int(round(84 * s)),
    )
    text_box = _draw_hook_text_block(
        canvas,
        lines,
        fsize,
        stroke,
        center_y=int(round(h * 0.54)),
        card_bg=(*COLOR_INK, 236),
        card_border=(*COLOR_YELLOW, 255),
    )
    logo_box = _paste_brand_logo(
        canvas,
        brand_dir,
        y_top=int(round(h - 102 * s)),
        max_w=int(round(150 * s)),
        max_h=int(round(72 * s)),
    )
    return canvas, text_box, _merge_bboxes([pill_box, logo_box])


def _save_jpeg_atomic(img: Image.Image, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.stem + ".tmp.jpg")
    rgb = img.convert("RGB") if img.mode != "RGB" else img
    try:
        rgb.save(tmp, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    finally:
        if rgb is not img:
            rgb.close()
    os.replace(tmp, dest)


def generate_thumbnail_pro(
    primary_image: Path,
    out_dir: Path,
    *,
    hook_text: str,
    preset: str | None = DEFAULT_THUMBNAIL_PRESET,
    series: str = "Hay Biết Tuốt",
    secondary_image: Path | None = None,
    brand_dir: Path | None = None,
    focus_xy: tuple[float, float] | None = None,
    size_3x2: tuple[int, int] = YOUTUBE_3X2_SIZE,
) -> ThumbnailProResult:
    """Dựng đồng thời `cover_9x16.jpg` (1080x1920) & `youtube_3x2.jpg` (1080x720 / 1500x1000)."""
    chosen_preset = normalize_thumbnail_preset(preset)
    clean_hook = unicodedata.normalize("NFC", " ".join((hook_text or "").split())).strip()
    if not clean_hook:
        clean_hook = "Sự thật ít người biết"

    circle_3x2: tuple[int, int, int, int] | None = None
    label_3x2: tuple[int, int, int, int] | None = None
    txt_3x2: tuple[int, int, int, int] | None = None
    gap_3x2: int | None = None

    with Image.open(primary_image) as raw_primary:
        primary_rgb = raw_primary.convert("RGB")
        sec_rgb: Image.Image | None = None
        if secondary_image is not None and secondary_image.is_file():
            try:
                with Image.open(secondary_image) as raw_sec:
                    sec_rgb = raw_sec.convert("RGB")
            except Exception:
                sec_rgb = None
        try:
            if chosen_preset == "red_spotlight":
                img_9x16, txt_9x16, brand_9x16, _, _, _ = _render_red_spotlight(
                    primary_rgb,
                    COVER_9X16_SIZE,
                    clean_hook,
                    series,
                    brand_dir,
                    focus_xy=focus_xy,
                )
                img_3x2, txt_3x2, _, circle_3x2, label_3x2, gap_3x2 = _render_red_spotlight(
                    primary_rgb,
                    size_3x2,
                    clean_hook,
                    series,
                    brand_dir,
                    focus_xy=focus_xy,
                )
            elif chosen_preset == "split_contrast":
                img_9x16, txt_9x16, brand_9x16 = _render_split_contrast(
                    primary_rgb,
                    sec_rgb,
                    COVER_9X16_SIZE,
                    clean_hook,
                    series,
                    brand_dir,
                    focus_xy=focus_xy,
                )
                img_3x2, txt_3x2, _ = _render_split_contrast(
                    primary_rgb,
                    sec_rgb,
                    size_3x2,
                    clean_hook,
                    series,
                    brand_dir,
                    focus_xy=focus_xy,
                )
            else:
                img_9x16, txt_9x16, brand_9x16 = _render_editorial_hook(
                    primary_rgb,
                    COVER_9X16_SIZE,
                    clean_hook,
                    series,
                    brand_dir,
                    focus_xy=focus_xy,
                )
                img_3x2, txt_3x2, _ = _render_editorial_hook(
                    primary_rgb,
                    size_3x2,
                    clean_hook,
                    series,
                    brand_dir,
                    focus_xy=focus_xy,
                )

            cover_path = Path(out_dir) / "cover_9x16.jpg"
            yt_path = Path(out_dir) / "youtube_3x2.jpg"
            try:
                _save_jpeg_atomic(img_9x16, cover_path)
                _save_jpeg_atomic(img_3x2, yt_path)
            finally:
                img_9x16.close()
                img_3x2.close()

            return ThumbnailProResult(
                cover_9x16=cover_path,
                youtube_3x2=yt_path,
                preset=chosen_preset,
                hook_text=clean_hook,
                text_bbox_9x16=txt_9x16,
                brand_bbox_9x16=brand_9x16,
                circle_bbox_3x2=circle_3x2,
                label_bbox_3x2=label_3x2,
                text_bbox_3x2=txt_3x2,
                label_gap_px_3x2=gap_3x2,
            )
        finally:
            if sec_rgb is not None:
                sec_rgb.close()
            primary_rgb.close()


def build_presets_comparison_grid(
    primary_image: Path,
    out_path: Path,
    *,
    hook_text: str,
    series: str = "Vì Sao Lịch Sử",
    secondary_image: Path | None = None,
    brand_dir: Path | None = None,
    banner_title: str | None = None,
) -> Path:
    """Xuất lưới đối chiếu 3 cột (`editorial_hook | red_spotlight | split_contrast`)
    gồm hàng trên `cover_9x16.jpg` và hàng dưới `youtube_3x2.jpg` để nghiệm thu trực quan.
    """
    col_w = 540
    top_h = 960
    bot_h = 360
    pad = 28
    header_h = 84
    sub_h = 44
    total_w = pad * 4 + col_w * 3
    total_h = header_h + sub_h + top_h + pad + bot_h + pad * 2

    grid = Image.new("RGB", (total_w, total_h), (18, 20, 26))
    try:
        draw = ImageDraw.Draw(grid)
        f_title = _get_font(30)
        f_sub = _get_font(22, bold_only=True)
        banner = banner_title or "HBT CORE — THUMBNAIL HIGH-CTR PRESETS (9:16 + 3:2)"
        draw.text((pad, 24), banner, font=f_title, fill=COLOR_YELLOW)

        tmp_base = out_path.parent / "_tmp_presets"
        try:
            for idx, preset in enumerate(THUMBNAIL_PRESETS):
                x = pad + idx * (col_w + pad)
                p_dir = tmp_base / preset
                res = generate_thumbnail_pro(
                    primary_image,
                    p_dir,
                    hook_text=hook_text,
                    preset=preset,
                    series=series,
                    secondary_image=secondary_image,
                    brand_dir=brand_dir,
                )
                draw.text(
                    (x, header_h + 6), f"PRESET: {preset.upper()}", font=f_sub, fill=COLOR_WHITE
                )
                with Image.open(res.cover_9x16) as im9:
                    r9 = im9.resize((col_w, top_h), Image.Resampling.LANCZOS)
                    try:
                        grid.paste(r9, (x, header_h + sub_h))
                    finally:
                        r9.close()
                with Image.open(res.youtube_3x2) as im3:
                    r3 = im3.resize((col_w, bot_h), Image.Resampling.LANCZOS)
                    try:
                        grid.paste(r3, (x, header_h + sub_h + top_h + pad))
                    finally:
                        r3.close()
        finally:
            import shutil

            shutil.rmtree(tmp_base, ignore_errors=True)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_path.with_name(out_path.stem + ".tmp.png")
        grid.save(tmp_out, format="PNG")
        os.replace(tmp_out, out_path)
    finally:
        grid.close()
    return out_path
