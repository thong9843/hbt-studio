"""Bộ hiệu ứng 60fps bằng NumPy + Pillow (không dùng FFmpeg zoompan) cho Viralls."""

from __future__ import annotations

import logging
import math
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from hbt.config import BRAND_DIR
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.pipeline.text import display as clean_display_token
from hbt.pipeline.text import parse_voice
from hbt.postv.voice_normalize import normalize_postv_voice, strip_voice_noise
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    probe_media_info,
)
from hbt.shared.pillow_utils import load_cached_font
from hbt.shared.pipeline.watermark import resolve_watermark_logo
from hbt.viralls.models import FrameLayout, ImpactFx, VirallsStyle
from hbt.viralls.timelock import ShotClip, TimeLockPlan

logger = logging.getLogger(__name__)

_FONTS_DIR = Path(__file__).resolve().parents[1] / "fonts"
FONT_BOLD = _FONTS_DIR / "BeVietnamPro-Bold.ttf"
FONT_EXTRABOLD = _FONTS_DIR / "BeVietnamPro-ExtraBold.ttf"

# Vùng an toàn chuẩn 1080x1920 (tránh cụm nút phải x>920 và mô tả đáy y>1520 của TikTok/Shorts)
SAFE_LEFT_1080 = 48
SAFE_RIGHT_1080 = 920
SAFE_TOP_1080 = 200
SAFE_BOTTOM_1080 = 1520

RED_CALLOUT_HEX = (255, 77, 87)  # #FF4D57 (Crimson HBT)
CRIMSON_HBT_HEX = RED_CALLOUT_HEX
GOLD_ACCENT_HEX = (246, 200, 95)  # #F6C85F (Champagne Gold)
CHAMPAGNE_GOLD_HEX = GOLD_ACCENT_HEX
BRAND_DARK_HEX = (9, 11, 16)  # #090B10 (Editorial Obsidian)
EDITORIAL_BG_HEX = BRAND_DARK_HEX
BRAND_RED_HEX = (217, 35, 46)  # #D9232E
CROSS_DISSOLVE_S = 0.10
VIRALLS_OVERLAYS_SUBDIR = "viralls_overlays"

_HUD_CACHE: dict[tuple[int, tuple[int, int, int], tuple[int, int, int]], Image.Image] = {}
_ROUNDED_ASSETS_CACHE: dict[
    tuple[int, int, int, int], tuple[Image.Image, Image.Image, Image.Image, int]
] = {}
_GRADIENT_BACKDROP_CACHE: dict[tuple[int, int], Image.Image] = {}
_BG_OVERLAY_CACHE: dict[tuple[str, int, int, int], np.ndarray] = {}
_BEZEL_OVERLAY_CACHE: dict[tuple[str, int, int, int], tuple[np.ndarray, tuple[int, int]]] = {}
_CALLOUT_ASSET_CACHE: dict[tuple[str, int], tuple[Image.Image, bool]] = {}
_DRAMA_BG_RE = re.compile(
    r"(?i)(?:bóc phốt|lừa đảo|scandal|thảm họa|vụ án|tội phạm|bí ẩn|kinh dị|"
    r"rùng rợn|ám ảnh|tranh cãi|cảnh báo|drama|expose|mystery|suspense|crime|horror)"
)
_LUXURY_BG_RE = re.compile(
    r"(?i)(?:xe|siêu xe|bugatti|chiron|veyron|mistral|tourbillon|ferrari|lamborghini|"
    r"koenigsegg|porsche|gt-?r|nissan|toyota|tesla|apple|iphone|công nghệ|"
    r"động cơ|tốc độ|hypercar|supercar|luxury|tech)"
)
_HEADLINE_HIGHLIGHT_RE = re.compile(
    r"(\d|bugatti|chiron|veyron|mistral|gt-?r|r3[245]|v\d+|w16|"
    r"triệu|tỷ|km/h|usd|bí mật|sự thật|thật sự)",
    re.I,
)


def blend_cross_dissolve_rgb(frame_a: np.ndarray, frame_b: np.ndarray, alpha: float) -> np.ndarray:
    """Trộn chuyển cảnh cross-dissolve bằng fixed-point NumPy (O(1) RAM)."""
    a_clamped = max(0.0, min(1.0, float(alpha)))
    w1 = int(round(a_clamped * 256.0))
    w0 = 256 - w1
    if w1 <= 0:
        return frame_a
    if w1 >= 256:
        return frame_b
    blended = (frame_a.astype(np.uint16) * w0 + frame_b.astype(np.uint16) * w1) >> 8
    return blended.astype(np.uint8)


def screen_blend_rgb(base_rgb: np.ndarray, overlay_rgb: np.ndarray) -> np.ndarray:
    """Hòa trộn Screen chuẩn đồ họa broadcast cho PNG nền đen (`callout_reticle` / `bezel`)."""
    b = 255 - base_rgb.astype(np.uint16)
    o = 255 - overlay_rgb.astype(np.uint16)
    return (255 - ((b * o) // 255)).astype(np.uint8)


def _screen_paste_rgb(
    canvas_rgb: np.ndarray,
    overlay_rgb: np.ndarray,
    dest_x: int,
    dest_y: int,
) -> None:
    ch, cw = canvas_rgb.shape[:2]
    oh, ow = overlay_rgb.shape[:2]
    x0 = max(0, dest_x)
    y0 = max(0, dest_y)
    x1 = min(cw, dest_x + ow)
    y1 = min(ch, dest_y + oh)
    if x1 <= x0 or y1 <= y0:
        return
    ox0 = x0 - dest_x
    oy0 = y0 - dest_y
    roi = canvas_rgb[y0:y1, x0:x1]
    ov = overlay_rgb[oy0 : oy0 + (y1 - y0), ox0 : ox0 + (x1 - x0)]
    canvas_rgb[y0:y1, x0:x1] = screen_blend_rgb(roi, ov)


def _resolve_viralls_overlay_path(
    brand_dir: Path | None,
    candidates: Sequence[str],
) -> tuple[Path | None, str | None]:
    root = Path(brand_dir) if brand_dir is not None else BRAND_DIR
    for sub in (VIRALLS_OVERLAYS_SUBDIR, ""):
        base_dir = root / sub if sub else root
        if not base_dir.is_dir():
            continue
        for name in candidates:
            cand = base_dir / name
            if cand.is_file():
                rel = f"{sub}/{name}" if sub else name
                return cand, rel
    return None, None


def select_viralls_bg_overlay_name(
    topic_text: str = "",
    music_mood: str = "",
    narrative_tone: str = "",
) -> str:
    """Chọn `bg_luxury_obsidian.png` hoặc `bg_drama_crimson.png` theo chủ đề & mood."""
    hay = f"{topic_text} {music_mood} {narrative_tone}".lower()
    if _DRAMA_BG_RE.search(hay):
        return "bg_drama_crimson.png"
    if _LUXURY_BG_RE.search(hay):
        return "bg_luxury_obsidian.png"
    if (music_mood or "").strip().lower() in ("suspense", "mystery", "horror", "dark"):
        return "bg_drama_crimson.png"
    return "bg_luxury_obsidian.png"


def load_viralls_bg_overlay(
    brand_dir: Path | None,
    filename: str,
    width: int,
    height: int,
) -> tuple[np.ndarray | None, str | None]:
    """Nạp nền 9:16 Google Flow, cắt 12% góc dưới-phải xóa logo AI & scale LANCZOS."""
    order = (
        ("bg_drama_crimson.png", "bg_luxury_obsidian.png")
        if "crimson" in filename
        else ("bg_luxury_obsidian.png", "bg_drama_crimson.png")
    )
    resolved, label = _resolve_viralls_overlay_path(brand_dir, order)
    if resolved is None or label is None:
        return None, None
    key = (str(resolved.resolve()), resolved.stat().st_mtime_ns, width, height)
    cached = _BG_OVERLAY_CACHE.get(key)
    if cached is not None:
        return cached, label
    try:
        with Image.open(resolved) as raw:
            rgb = raw.convert("RGB")
            rw, rh = rgb.size
            cw = max(16, int(round(rw * 0.88)))
            ch = max(16, int(round(rh * 0.88)))
            cropped = rgb.crop((0, 0, cw, ch))
            scaled = cropped.resize((width, height), Image.Resampling.LANCZOS)
            arr = np.asarray(scaled, dtype=np.uint8).copy()
            scaled.close()
            cropped.close()
            rgb.close()
        _BG_OVERLAY_CACHE[key] = arr
        return arr, label
    except Exception:
        return None, None


def load_viralls_frame_bezel(
    brand_dir: Path | None,
    card_w: int,
    card_h: int,
) -> tuple[np.ndarray | None, tuple[int, int] | None, str | None]:
    """Nạp viền kính `frame_bezel_16x9.png`, xóa 15% đáy & căn khít hộp 16:9 (Screen blend)."""
    resolved, label = _resolve_viralls_overlay_path(
        brand_dir, ("frame_bezel_16x9.png", "frame_bezel_16x9_2.png")
    )
    if resolved is None or label is None:
        return None, None, None
    key = (str(resolved.resolve()), resolved.stat().st_mtime_ns, card_w, card_h)
    cached = _BEZEL_OVERLAY_CACHE.get(key)
    if cached is not None:
        return cached[0], cached[1], label
    try:
        with Image.open(resolved) as raw:
            rgb = raw.convert("RGB")
            arr = np.asarray(rgb, dtype=np.uint8).copy()
            rgb.close()
        rh, rw = arr.shape[:2]
        arr[int(round(rh * 0.85)) :, :, :] = 0
        lum_max = arr.max(axis=2)
        ys, xs = np.where(lum_max > 120)
        if xs.size < 20:
            ys, xs = np.where(lum_max > 48)
        if xs.size < 20 or ys.size < 20:
            return None, None, None
        x0, x1 = int(xs.min()), int(xs.max())
        y0, y1 = int(ys.min()), int(ys.max())
        core_w = max(8, x1 - x0 + 1)
        core_h = max(8, y1 - y0 + 1)
        pad_src = max(8, min(28, int(round(min(core_w, core_h) * 0.06))))
        cx0 = max(0, x0 - pad_src)
        cy0 = max(0, y0 - pad_src)
        cx1 = min(rw, x1 + 1 + pad_src)
        cy1 = min(rh, y1 + 1 + pad_src)
        pad_l = x0 - cx0
        pad_t = y0 - cy0
        pad_r = cx1 - (x1 + 1)
        pad_b = cy1 - (y1 + 1)

        off_l = max(0, int(round(pad_l * card_w / float(core_w))))
        off_t = max(0, int(round(pad_t * card_h / float(core_h))))
        off_r = max(0, int(round(pad_r * card_w / float(core_w))))
        off_b = max(0, int(round(pad_b * card_h / float(core_h))))
        target_w = card_w + off_l + off_r
        target_h = card_h + off_t + off_b

        crop_im = Image.fromarray(arr[cy0:cy1, cx0:cx1], mode="RGB")
        scaled = crop_im.resize((target_w, target_h), Image.Resampling.LANCZOS)
        out_arr = np.asarray(scaled, dtype=np.uint8).copy()
        scaled.close()
        crop_im.close()
        _BEZEL_OVERLAY_CACHE[key] = (out_arr, (off_l, off_t))
        return out_arr, (off_l, off_t), label
    except Exception:
        return None, None, None


@dataclass(frozen=True)
class KaraokeWord:
    """Một từ Karaoke đã căn mốc thời gian trên master timeline."""

    text: str
    start_s: float
    end_s: float
    phrase_idx: int = 0
    chunk_break: bool = False


@dataclass(frozen=True)
class KaraokePhrase:
    """Cụm Karaoke 3–6 từ hiển thị cùng lúc trong Safe-Zone."""

    phrase_idx: int
    start_s: float
    end_s: float
    words: tuple[KaraokeWord, ...]


def compute_safe_zone(width: int, height: int) -> tuple[int, int, int, int]:
    """Tính tọa độ vùng an toàn `(left, top, right, bottom)` theo tỉ lệ khung hình."""
    sx = width / 1080.0
    sy = height / 1920.0
    return (
        int(round(SAFE_LEFT_1080 * sx)),
        int(round(SAFE_TOP_1080 * sy)),
        int(round(SAFE_RIGHT_1080 * sx)),
        int(round(SAFE_BOTTOM_1080 * sy)),
    )


def _wrap_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> list[str]:
    words = (text or "").strip().split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        cand = f"{cur} {word}"
        box = draw.textbbox((0, 0), cand, font=font)
        if box[2] - box[0] <= max_width:
            cur = cand
        else:
            lines.append(cur)
            cur = word
            if len(lines) >= max_lines:
                break
    if len(lines) < max_lines and cur:
        lines.append(cur)
    return lines[:max_lines]


def _fit_font_and_wrap(
    text: str,
    font_path: Path,
    *,
    max_width: int,
    start_size: int,
    min_size: int = 22,
    max_lines: int = 2,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, list[str]]:
    probe_img = Image.new("RGB", (16, 16))
    draw = ImageDraw.Draw(probe_img)
    chosen_font = load_cached_font(font_path, min_size)
    chosen_lines = [text]
    for size in range(start_size, min_size - 1, -2):
        fnt = load_cached_font(font_path, size)
        lines = _wrap_lines(draw, text, fnt, max_width, max_lines=max_lines)
        if not lines:
            continue
        widest = max(draw.textbbox((0, 0), ln, font=fnt)[2] for ln in lines)
        joined = " ".join(lines)
        if widest <= max_width and len(joined) >= len(text.strip()) - 2:
            chosen_font = fnt
            chosen_lines = lines
            break
        chosen_font = fnt
        chosen_lines = lines
    probe_img.close()
    return chosen_font, chosen_lines


def _pick_headline_highlight_indices(words: Sequence[str]) -> set[int]:
    """Chọn từ đắt nhấn màu Vàng Champagne trong tiêu đề (số liệu, tên xe hoặc 1–2 từ chốt)."""
    clean_words = [w.strip() for w in words if w.strip()]
    matched = {i for i, w in enumerate(clean_words) if _HEADLINE_HIGHLIGHT_RE.search(w)}
    if matched and len(matched) < len(clean_words):
        return matched
    n = len(clean_words)
    if n >= 3:
        return {n - 2, n - 1}
    if n == 2:
        return {1}
    return set()


def _draw_shadowed_word_line(
    draw: ImageDraw.ImageDraw,
    line: str,
    *,
    y: int,
    center_x: int,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    accent_tokens: set[str],
    accent_rgb: tuple[int, int, int] = CHAMPAGNE_GOLD_HEX,
) -> None:
    words = line.split()
    if not words:
        return
    space_w = max(4, draw.textbbox((0, 0), " ", font=font)[2])
    boxes = [draw.textbbox((0, 0), w, font=font) for w in words]
    total_w = sum(b[2] - b[0] for b in boxes) + space_w * max(0, len(words) - 1)
    x = center_x - total_w // 2
    min_top = min((b[1] for b in boxes), default=0)
    ty = y - min_top
    for w, box in zip(words, boxes, strict=True):
        fill = (*accent_rgb, 255) if w.upper() in accent_tokens else (255, 255, 255, 255)
        draw.text((x + 2, ty + 3), w, font=font, fill=(0, 0, 0, 185))
        draw.text((x, ty + 1), w, font=font, fill=(0, 0, 0, 120))
        draw.text((x, ty), w, font=font, fill=fill)
        x += (box[2] - box[0]) + space_w


def build_headline_bar_rgba(
    headline_text: str,
    *,
    width: int,
    height: int,
) -> Image.Image | None:
    """Vẽ dải tiêu đề Editorial in hoa cho layout `headline_frame` trong Safe-Zone trên."""
    clean = (headline_text or "").strip().upper()
    if not clean:
        return None
    s = width / 1080.0
    safe_l, _, safe_r, _ = compute_safe_zone(width, height)
    bar_h = max(84, int(round(148 * s)))
    bar = Image.new("RGBA", (width, bar_h), (20, 12, 16, 234))
    draw = ImageDraw.Draw(bar)

    # Đường viền mảnh sang trọng ở đáy dải tiêu đề
    accent_h = max(2, int(round(3 * s)))
    draw.rectangle((0, bar_h - accent_h, width, bar_h), fill=(*CRIMSON_HBT_HEX, 235))

    max_text_w = max(120, (safe_r - safe_l) - int(round(28 * s)))
    font, lines = _fit_font_and_wrap(
        clean,
        FONT_EXTRABOLD,
        max_width=max_text_w,
        start_size=max(20, int(round(46 * s))),
        min_size=max(14, int(round(26 * s))),
        max_lines=2,
    )
    all_words = clean.split()
    hi_idxs = _pick_headline_highlight_indices(all_words)
    accent_tokens = {all_words[i] for i in hi_idxs if 0 <= i < len(all_words)}

    line_heights = [
        max(12, draw.textbbox((0, 0), ln, font=font)[3] - draw.textbbox((0, 0), ln, font=font)[1])
        for ln in lines
    ]
    gap = max(4, int(round(8 * s)))
    total_h = sum(line_heights) + gap * max(0, len(lines) - 1)
    y = max(4, (bar_h - accent_h - total_h) // 2)
    center_x = (safe_l + safe_r) // 2
    for ln, lh in zip(lines, line_heights, strict=True):
        _draw_shadowed_word_line(
            draw,
            ln,
            y=y,
            center_x=center_x,
            font=font,
            accent_tokens=accent_tokens,
        )
        y += lh + gap
    return bar


def build_smart_blur_headline_rgba(
    headline_text: str,
    *,
    width: int,
    height: int,
) -> Image.Image | None:
    """Vẽ tiêu đề Editorial nổi trực tiếp trên nền mờ (0 hộp xám, 0 vạch đỏ, nhấn chữ vàng)."""
    _ = height
    clean = (headline_text or "").strip().upper()
    if not clean:
        return None
    s = width / 1080.0
    safe_l, _, safe_r, _ = compute_safe_zone(width, max(1, height))
    box_w = max(180, safe_r - safe_l)
    font, lines = _fit_font_and_wrap(
        clean,
        FONT_EXTRABOLD,
        max_width=max(120, box_w - int(round(28 * s))),
        start_size=max(18, int(round(46 * s))),
        min_size=max(14, int(round(26 * s))),
        max_lines=2,
    )
    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)
    line_boxes = [d0.textbbox((0, 0), ln, font=font) for ln in lines]
    probe.close()

    all_words = clean.split()
    hi_idxs = _pick_headline_highlight_indices(all_words)
    accent_tokens = {all_words[i] for i in hi_idxs if 0 <= i < len(all_words)}

    gap = max(6, int(round(10 * s)))
    line_heights = [max(14, b[3] - b[1]) for b in line_boxes]
    text_h = sum(line_heights) + gap * max(0, len(lines) - 1)
    accent_gap = max(8, int(round(14 * s)))
    accent_bar_h = max(2, int(round(3 * s)))
    pad_y = max(4, int(round(8 * s)))
    box_h = text_h + accent_gap + accent_bar_h + pad_y * 2

    title_img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    shadow_layer = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    sh_draw = ImageDraw.Draw(shadow_layer)
    y_sh = pad_y
    center_x = box_w // 2
    for ln, lb, lh in zip(lines, line_boxes, line_heights, strict=True):
        tw = lb[2] - lb[0]
        tx = center_x - tw // 2
        sh_draw.text((tx, y_sh - lb[1] + 3), ln, font=font, fill=(0, 0, 0, 175))
        y_sh += lh + gap
    shadow_soft = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(1.5, 4.0 * s)))
    shadow_layer.close()
    title_img.alpha_composite(shadow_soft)
    shadow_soft.close()

    draw = ImageDraw.Draw(title_img)
    y = pad_y
    for ln, lh in zip(lines, line_heights, strict=True):
        _draw_shadowed_word_line(
            draw,
            ln,
            y=y,
            center_x=center_x,
            font=font,
            accent_tokens=accent_tokens,
        )
        y += lh + gap

    bar_w = max(36, int(round(76 * s)))
    bx0 = center_x - bar_w // 2
    by0 = y - gap + accent_gap
    draw.rounded_rectangle(
        (bx0, by0, bx0 + bar_w, by0 + accent_bar_h),
        radius=max(1, accent_bar_h // 2),
        fill=(*CRIMSON_HBT_HEX, 230),
    )
    mid_glint = max(12, bar_w // 3)
    draw.rounded_rectangle(
        (center_x - mid_glint // 2, by0, center_x + mid_glint // 2, by0 + accent_bar_h),
        radius=max(1, accent_bar_h // 2),
        fill=(*CHAMPAGNE_GOLD_HEX, 245),
    )
    return title_img


def _format_eyebrow_credit(credit_label: str) -> str:
    raw = (credit_label or "@source").strip()
    stripped = re.sub(r"^(?:credit|nguồn)\s*:\s*", "", raw, flags=re.I).strip()
    if not stripped:
        stripped = "@source"
    if stripped.upper().startswith("HBT INSIGHT"):
        return stripped.upper()
    return f"HBT INSIGHT  ·  NGUỒN {stripped.upper()}"


def build_credit_badge_rgba(
    credit_label: str,
    *,
    width: int,
    max_width: int,
) -> Image.Image:
    """Vẽ dòng siêu nhãn Editorial `HBT INSIGHT · NGUỒN @...` không đóng viên thuốc vàng."""
    s = width / 1080.0
    text = _format_eyebrow_credit(credit_label)
    font = load_cached_font(FONT_BOLD, max(11, int(round(22 * s))))
    tracking = max(1, int(round(2 * s)))

    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)

    def _measure_tracked(fnt: ImageFont.FreeTypeFont | ImageFont.ImageFont, trk: int) -> int:
        return sum(max(2, d0.textbbox((0, 0), ch, font=fnt)[2]) + trk for ch in text) - trk

    tw = _measure_tracked(font, tracking)
    while tw > max_width - int(round(16 * s)) and getattr(font, "size", 20) > 11:
        font = load_cached_font(FONT_BOLD, int(font.size) - 2)
        tw = _measure_tracked(font, tracking)
    if tw > max_width - int(round(16 * s)):
        tracking = 0
        tw = d0.textbbox((0, 0), text, font=font)[2]
    box = d0.textbbox((0, 0), text, font=font)
    probe.close()

    th = max(10, box[3] - box[1])
    pad_x = max(4, int(round(6 * s)))
    pad_y = max(3, int(round(5 * s)))
    badge_w = min(max_width, max(32, tw + pad_x * 2))
    badge_h = th + pad_y * 2

    badge = Image.new("RGBA", (badge_w, badge_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(badge)
    x = pad_x
    ty = pad_y - box[1]
    if tracking > 0:
        for ch in text:
            ch_w = max(2, draw.textbbox((0, 0), ch, font=font)[2])
            if x + ch_w > badge_w - pad_x:
                break
            draw.text((x + 1, ty + 1), ch, font=font, fill=(0, 0, 0, 160))
            draw.text((x, ty), ch, font=font, fill=(255, 255, 255, 198))
            x += ch_w + tracking
    else:
        draw.text((pad_x + 1, ty + 1), text, font=font, fill=(0, 0, 0, 160))
        draw.text((pad_x, ty), text, font=font, fill=(255, 255, 255, 198))
    return badge


def _load_brand_watermark_patch(
    *,
    width: int,
    brand_dir: Path | None = None,
) -> Image.Image | None:
    logo_path = resolve_watermark_logo("brand/hbt-logo-mark.png", brand_dir=brand_dir or BRAND_DIR)
    if logo_path is None:
        return None
    s = width / 1080.0
    try:
        with Image.open(logo_path) as raw:
            rgba = raw.convert("RGBA")
            target_h = max(18, int(round(42 * s)))
            target_w = max(18, int(round(target_h * (rgba.width / max(1, rgba.height)))))
            patch = rgba.resize((target_w, target_h), Image.Resampling.LANCZOS)
            r, g, b, a = patch.split()
            a = a.point(lambda p: int(round(p * 0.42)))
            patch = Image.merge("RGBA", (r, g, b, a))
            rgba.close()
            return patch
    except Exception:
        return None


def _prebake_vignette_rgba(width: int, height: int) -> Image.Image:
    """Tạo sẵn lớp phủ vignette 1 lần theo kích thước khung (O(1) RAM)."""
    yy, xx = np.mgrid[0:height, 0:width]
    nx = (xx - width * 0.5) / max(1.0, width * 0.5)
    ny = (yy - height * 0.5) / max(1.0, height * 0.5)
    dist = np.sqrt(nx * nx + ny * ny)
    alpha = np.clip((dist - 0.55) / 0.85, 0.0, 1.0) ** 1.6
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[..., 3] = (alpha * 155.0).astype(np.uint8)
    return Image.fromarray(rgba, mode="RGBA")


def _rebalance_phrase_words(
    groups: list[list[KaraokeWord]],
    *,
    max_chars: int,
) -> list[list[KaraokeWord]]:
    """Diệt triệt để cụm mồ côi 1 chữ ở cuối câu/câu ghép (`cao?`, `này?`)."""
    if len(groups) < 2:
        return groups
    out = [list(g) for g in groups if g]
    if len(out) >= 2 and len(out[-1]) == 1:
        prev = out[-2]
        orphan = out[-1][0]
        joined_len = sum(len(x.text) + 1 for x in prev) + len(orphan.text)
        if len(prev) <= 4 and joined_len <= max_chars + 10:
            prev.append(orphan)
            out.pop()
        elif len(prev) >= 3:
            moved = prev.pop()
            out[-1].insert(0, moved)
    return out


def chunk_karaoke_words(
    words: Sequence[KaraokeWord],
    *,
    max_words: int = 5,
    max_chars: int = 26,
) -> list[KaraokePhrase]:
    """Gom từ Karaoke thành cụm 3–5 từ cân đối, cấm tuyệt đối rớt mồ côi 1 từ."""
    if not words:
        return []

    segments: list[list[KaraokeWord]] = []
    cur_seg: list[KaraokeWord] = []
    for idx, w in enumerate(words):
        if cur_seg:
            prev_w = cur_seg[-1]
            gap = max(0.0, w.start_s - prev_w.end_s)
            ends_sentence = bool(prev_w.text) and prev_w.text[-1] in ".?!…"
            if w.chunk_break or gap > 0.48 or ends_sentence:
                segments.append(cur_seg)
                cur_seg = []
        cur_seg.append(w)
        _ = idx
    if cur_seg:
        segments.append(cur_seg)

    raw_chunks: list[list[KaraokeWord]] = []
    for seg in segments:
        seg_chunks: list[list[KaraokeWord]] = []
        cur: list[KaraokeWord] = []
        for w in seg:
            cur_chars = sum(len(x.text) + 1 for x in cur)
            if cur and (len(cur) >= max_words or cur_chars + len(w.text) > max_chars):
                seg_chunks.append(cur)
                cur = []
            cur.append(w)
        if cur:
            seg_chunks.append(cur)
        raw_chunks.extend(_rebalance_phrase_words(seg_chunks, max_chars=max_chars))

    # Gộp nốt cụm 1 chữ đơn lẻ nếu đứng sát cụm liền kề trong cùng nhịp thở
    merged: list[list[KaraokeWord]] = []
    for ch in raw_chunks:
        if len(ch) == 1 and merged:
            prev = merged[-1]
            gap = max(0.0, ch[0].start_s - prev[-1].end_s)
            cand_chars = sum(len(x.text) + 1 for x in prev) + len(ch[0].text)
            if gap <= 0.65 and cand_chars <= max_chars + 12:
                prev.extend(ch)
                continue
        if merged and len(merged[-1]) == 1:
            gap = max(0.0, ch[0].start_s - merged[-1][-1].end_s)
            if gap <= 0.65 and len(ch) >= 2:
                if len(ch) >= 3:
                    merged[-1].append(ch.pop(0))
                else:
                    ch.insert(0, merged[-1][0])
                    merged.pop()
        merged.append(ch)

    phrases: list[KaraokePhrase] = []
    for p_idx, ch in enumerate(merged):
        numbered = tuple(
            KaraokeWord(
                text=w.text,
                start_s=w.start_s,
                end_s=w.end_s,
                phrase_idx=p_idx,
                chunk_break=(wi == 0 and w.chunk_break),
            )
            for wi, w in enumerate(ch)
        )
        phrases.append(
            KaraokePhrase(
                phrase_idx=p_idx,
                start_s=numbered[0].start_s,
                end_s=numbered[-1].end_s,
                words=numbered,
            )
        )
    return phrases


def group_karaoke_phrases(words: Sequence[KaraokeWord]) -> list[KaraokePhrase]:
    """Gom các từ Karaoke thành cụm 3–5 từ cân đối (0 cụm 1 chữ mồ côi)."""
    return chunk_karaoke_words(words)


def _render_karaoke_pill(
    phrase: KaraokePhrase,
    active_idx: int,
    *,
    width: int,
    max_width: int,
) -> Image.Image:
    s = width / 1080.0
    base_size = max(18, int(round(42 * s)))
    font = load_cached_font(FONT_EXTRABOLD, base_size)
    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)
    full_text = " ".join(w.text for w in phrase.words)
    box = d0.textbbox((0, 0), full_text, font=font)
    while box[2] - box[0] > max_width - int(round(48 * s)) and getattr(font, "size", 24) > 16:
        base_size = int(font.size) - 2
        font = load_cached_font(FONT_EXTRABOLD, base_size)
        box = d0.textbbox((0, 0), full_text, font=font)

    active_size = max(base_size + 1, int(round(base_size * 1.04)))
    active_font = load_cached_font(FONT_EXTRABOLD, active_size)
    space_w = max(4, d0.textbbox((0, 0), " ", font=font)[2])
    word_boxes = [
        d0.textbbox((0, 0), w.text, font=(active_font if idx == active_idx else font))
        for idx, w in enumerate(phrase.words)
    ]
    probe.close()

    total_text_w = sum(wb[2] - wb[0] for wb in word_boxes) + space_w * max(0, len(phrase.words) - 1)
    text_h = max((wb[3] - wb[1] for wb in word_boxes), default=24)
    pad_x = max(14, int(round(24 * s)))
    pad_y = max(9, int(round(13 * s)))
    pill_w = min(max_width, total_text_w + pad_x * 2)
    pill_h = text_h + pad_y * 2

    pill = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(pill)
    draw.rounded_rectangle(
        (0, 0, pill_w - 1, pill_h - 1),
        radius=max(12, int(round(20 * s))),
        fill=(10, 12, 18, 124),
        outline=(255, 255, 255, 42),
        width=1,
    )

    x = max(pad_x, (pill_w - total_text_w) // 2)
    min_top = min((wb[1] for wb in word_boxes), default=0)
    base_y = pad_y - min_top
    for idx, (word, wb) in enumerate(zip(phrase.words, word_boxes, strict=True)):
        is_active = idx == active_idx
        fnt = active_font if is_active else font
        y_adj = base_y - (1 if is_active and s >= 0.7 else 0)
        color = (*CHAMPAGNE_GOLD_HEX, 255) if is_active else (255, 255, 255, 252)
        draw.text((x + 2, y_adj + 2), word.text, font=fnt, fill=(0, 0, 0, 200))
        draw.text((x, y_adj), word.text, font=fnt, fill=color)
        x += (wb[2] - wb[0]) + space_w
    return pill


def _build_wikimedia_corner_badge(width: int) -> Image.Image:
    """Nhãn góc siêu mảnh bán trong suốt (`Tư liệu · Wikimedia`, 18px) đặt trong khung 16:9."""
    s = width / 1080.0
    font = load_cached_font(FONT_BOLD, max(10, int(round(18 * s))))
    text = "Tư liệu · Wikimedia"
    probe = Image.new("RGBA", (16, 16))
    box = ImageDraw.Draw(probe).textbbox((0, 0), text, font=font)
    probe.close()
    pad_x = max(6, int(round(10 * s)))
    pad_y = max(3, int(round(4 * s)))
    bw = (box[2] - box[0]) + pad_x * 2
    bh = (box[3] - box[1]) + pad_y * 2
    badge = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(badge)
    d.rounded_rectangle(
        (0, 0, bw - 1, bh - 1),
        radius=max(6, int(round(10 * s))),
        fill=(9, 11, 16, 148),
        outline=(255, 255, 255, 48),
        width=1,
    )
    d.text((pad_x, pad_y - box[1]), text, font=font, fill=(255, 255, 255, 214))
    return badge


def _prepare_wikimedia_broll_rgb(
    img_path: Path,
    card_w: int,
    card_h: int,
    *,
    portrait: bool = False,
) -> np.ndarray:
    """Nạp ảnh Wikimedia 1 lần/beat, cắt khít 16:9 hoặc 9:16 (LANCZOS) ở 60fps O(1) RAM."""
    if portrait:
        target_w = max(360, int(round(card_w * 1.08)) // 2 * 2)
        target_h = max(640, int(round(target_w * 16.0 / 9.0)) // 2 * 2)
    else:
        target_w = max(320, int(round(card_w * 1.12)) // 2 * 2)
        target_h = max(180, int(round(target_w * 9.0 / 16.0)) // 2 * 2)
    with Image.open(img_path) as raw:
        fitted = ImageOps.fit(
            raw.convert("RGB"),
            (target_w, target_h),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        try:
            return np.asarray(fitted, dtype=np.uint8).copy()
        finally:
            fitted.close()


WIKIMEDIA_MOTION_STYLES: tuple[str, ...] = (
    "slow_push_in",
    "pan_right",
    "slow_pull_out",
    "pan_left",
)


def select_wikimedia_motion_style(seq_idx: int, prev_style: str | None = None) -> str:
    """Luân phiên 4 kiểu chuyển động Wikimedia, cấm lặp 2 beat/sub-clip kề nhau."""
    n = len(WIKIMEDIA_MOTION_STYLES)
    cand = WIKIMEDIA_MOTION_STYLES[seq_idx % n]
    if prev_style and cand == prev_style:
        cand = WIKIMEDIA_MOTION_STYLES[(seq_idx + 1) % n]
    return cand


def compute_wikimedia_motion_params(
    motion_style: str,
    ease: float,
) -> tuple[float, tuple[float, float]]:
    """Tính `(scale, focus_xy)` mượt cho 4 kiểu chuyển động Wikimedia không hở nền."""
    if motion_style == "pan_right":
        return 1.08, (round(0.464 + 0.072 * ease, 4), 0.5)
    if motion_style == "pan_left":
        return 1.08, (round(0.536 - 0.072 * ease, 4), 0.5)
    if motion_style == "slow_pull_out":
        return round(1.07 - 0.07 * ease, 4), (0.5, 0.5)
    return round(1.0 + 0.07 * ease, 4), (0.5, 0.5)


def compute_static_micro_motion(
    seq_idx: int,
    ease: float,
) -> tuple[float, tuple[float, float]]:
    """Micro-motion nhẹ (1.00–1.045x / pan êm) cho shot ảnh ghép tĩnh sẵn trong nguồn."""
    mode = seq_idx % 4
    if mode == 1:
        return 1.05, (round(0.478 + 0.044 * ease, 4), 0.5)
    if mode == 2:
        return round(1.045 - 0.045 * ease, 4), (0.5, 0.5)
    if mode == 3:
        return 1.05, (round(0.522 - 0.044 * ease, 4), 0.5)
    return round(1.0 + 0.045 * ease, 4), (0.5, 0.5)


def detect_static_source_clip(
    source_path: Path,
    src_start: float,
    src_end: float,
    *,
    threshold: float = 3.2,
) -> tuple[bool, float]:
    """Đo nhanh độ biến thiên 3 frame 96x54 để kích hoạt micro-motion cho shot tĩnh nguồn."""
    src = Path(source_path)
    span = max(0.0, float(src_end) - float(src_start))
    if not src.is_file() or span < 0.45:
        return (False, 99.0)
    w, h = 96, 54
    frame_bytes = w * h * 3
    sample_fps = 3.0 / max(0.45, span)
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{float(src_start):.3f}",
        "-t",
        f"{span:.3f}",
        "-i",
        str(src),
        "-vf",
        f"fps={sample_fps:.4f},scale={w}:{h}:flags=fast_bilinear",
        "-frames:v",
        "3",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=8.0,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        raw = proc.stdout or b""
        n = min(3, len(raw) // frame_bytes)
        if n < 2:
            return (False, 99.0)
        frames = [
            np.frombuffer(raw[i * frame_bytes : (i + 1) * frame_bytes], dtype=np.uint8).astype(
                np.float32
            )
            for i in range(n)
        ]
        diffs = [
            float(np.mean(np.abs(frames[i] - frames[j]))) for i in range(n) for j in range(i + 1, n)
        ]
        motion_score = max(diffs) if diffs else 99.0
        return (motion_score < threshold, round(motion_score, 3))
    except Exception:
        return (False, 99.0)


class VirallsOverlayBank:
    """Kho lớp phủ đã pre-bake (O(1) RAM) cho khung 9:16 của Viralls."""

    def __init__(
        self,
        style: VirallsStyle,
        *,
        width: int,
        height: int,
        brand_dir: Path | None = None,
        src_aspect: float | None = None,
        topic_text: str = "",
    ) -> None:
        self.width = width
        self.height = height
        self.safe_zone = compute_safe_zone(width, height)
        safe_l, safe_t, safe_r, safe_b = self.safe_zone
        s = width / 1080.0
        self.overlays_used: list[str] = []

        self.headline_bar = (
            build_headline_bar_rgba(style.headline_text, width=width, height=height)
            if style.frame_layout == "headline_frame"
            else None
        )
        self.headline_y = safe_t

        max_badge_w = max(140, (safe_r - safe_l) - int(round(100 * s)))
        self.credit_badge = build_credit_badge_rgba(
            style.credit_label, width=width, max_width=max_badge_w
        )
        ret_im, ret_lbl, ret_screen = load_viralls_callout_reticle(brand_dir)
        self.custom_callout_overlay = ret_im
        self.callout_use_screen = ret_screen
        if ret_lbl:
            self.overlays_used.append(ret_lbl)

        bg_name = select_viralls_bg_overlay_name(
            topic_text or style.headline_text or "",
            style.music_mood,
            style.narrative_tone,
        )
        self.bg_overlay_rgb, bg_lbl = load_viralls_bg_overlay(brand_dir, bg_name, width, height)
        if bg_lbl:
            self.overlays_used.append(bg_lbl)

        self.bezel_overlay: tuple[np.ndarray, tuple[int, int]] | None = None
        is_landscape_blur = (
            style.frame_layout == "smart_blur" and src_aspect is not None and src_aspect > 1.25
        )
        self.smart_blur_headline: Image.Image | None = None
        self.smart_blur_headline_xy: tuple[int, int] = (safe_l, safe_t)
        if is_landscape_blur:
            _, stg_y, _, stg_h = compute_smart_blur_stage_rect(width, height, src_aspect or 1.777)
            card_w, card_h = _compute_landscape_card_size(width, src_aspect or 1.777, stg_h)
            bz_arr, bz_off, bz_lbl = load_viralls_frame_bezel(brand_dir, card_w, card_h)
            if bz_arr is not None and bz_off is not None and bz_lbl:
                self.bezel_overlay = (bz_arr, bz_off)
                self.overlays_used.append(bz_lbl)
            self.smart_blur_headline = build_smart_blur_headline_rgba(
                style.headline_text, width=width, height=height
            )
            if self.smart_blur_headline is not None:
                hl_y = max(
                    safe_t + max(32, int(round(52 * s))),
                    stg_y - self.smart_blur_headline.height - max(12, int(round(20 * s))),
                )
                self.smart_blur_headline_xy = (safe_l, hl_y)
                badge_y = max(
                    safe_t + max(4, int(round(6 * s))),
                    hl_y - self.credit_badge.height - max(6, int(round(10 * s))),
                )
            else:
                badge_y = max(
                    safe_t + max(4, int(round(6 * s))),
                    stg_y - self.credit_badge.height - max(10, int(round(18 * s))),
                )
            badge_x = max(safe_l, ((safe_l + safe_r) - self.credit_badge.width) // 2)
            karaoke_bottom_y = min(
                safe_b - max(12, int(round(18 * s))),
                stg_y + stg_h + max(80, int(round(196 * s))),
            )
        else:
            badge_y = (
                safe_t + self.headline_bar.height + max(8, int(round(12 * s)))
                if self.headline_bar is not None
                else safe_t + max(8, int(round(10 * s)))
            )
            badge_x = safe_l + max(4, int(round(8 * s)))
            karaoke_bottom_y = safe_b - max(18, int(round(28 * s)))

        self.credit_xy = (badge_x, badge_y)

        self.watermark = _load_brand_watermark_patch(width=width, brand_dir=brand_dir)
        self.watermark_xy = (
            (
                safe_r - self.watermark.width - max(6, int(round(8 * s))),
                safe_t + max(4, int(round(4 * s))),
            )
            if self.watermark is not None
            else (0, 0)
        )
        self.vignette = _prebake_vignette_rgba(width, height)
        r, g, b, a = self.vignette.split()
        soft_a = a.point(lambda p: p // 2)
        self.vignette_soft = Image.merge("RGBA", (r, g, b, soft_a))
        soft_a.close()
        r.close()
        g.close()
        b.close()
        a.close()

        self._last_karaoke_key: tuple[int, int] | None = None
        self._last_karaoke_pill: Image.Image | None = None
        self._karaoke_max_w = max(160, (safe_r - safe_l) - int(round(16 * s)))
        self._karaoke_center_x = (safe_l + safe_r) // 2
        self._karaoke_bottom_y = karaoke_bottom_y

        # Nhãn góc Wikimedia & kích thước khung 16:9 (giữ full 9:16 nếu nguồn dọc smart_blur)
        self.is_vertical_source = bool(src_aspect is not None and src_aspect < 0.9)
        _, w_stg_y, _, w_stg_h = compute_smart_blur_stage_rect(width, height, 16.0 / 9.0)
        w_card_w, w_card_h = _compute_landscape_card_size(width, 16.0 / 9.0, w_stg_h)
        w_card_x = (width - w_card_w) // 2
        w_card_y = w_stg_y + (w_stg_h - w_card_h) // 2
        self.wikimedia_card_size = (
            (width, height)
            if (self.is_vertical_source and style.frame_layout == "smart_blur")
            else (w_card_w, w_card_h)
        )
        self.wikimedia_bezel_overlay = None if self.is_vertical_source else self.bezel_overlay
        if (
            self.wikimedia_bezel_overlay is None
            and not self.is_vertical_source
            and style.frame_layout == "smart_blur"
        ):
            wbz_arr, wbz_off, wbz_lbl = load_viralls_frame_bezel(brand_dir, w_card_w, w_card_h)
            if wbz_arr is not None and wbz_off is not None:
                self.wikimedia_bezel_overlay = (wbz_arr, wbz_off)
                if wbz_lbl and wbz_lbl not in self.overlays_used:
                    self.overlays_used.append(wbz_lbl)
        self.wikimedia_badge = _build_wikimedia_corner_badge(width)
        pad_in = max(8, int(round(14 * s)))
        if style.frame_layout == "headline_frame":
            hb_h = self.headline_bar.height if self.headline_bar is not None else 0
            top_b = self.headline_y + hb_h + 12
            bot_b = int(round(height * 0.78))
            avail_h = max(120, bot_b - top_b)
            fg_scale = min(width / 16.0, avail_h / 9.0)
            hf_w = max(2, int(round(16.0 * fg_scale)))
            hf_h = max(2, int(round(9.0 * fg_scale)))
            hf_x = (width - hf_w) // 2
            hf_y = top_b + (avail_h - hf_h) // 2
            self.wikimedia_badge_xy = (
                hf_x + hf_w - self.wikimedia_badge.width - pad_in,
                hf_y + hf_h - self.wikimedia_badge.height - pad_in,
            )
        elif self.is_vertical_source:
            self.wikimedia_badge_xy = (
                safe_r - self.wikimedia_badge.width - pad_in,
                safe_b - self.wikimedia_badge.height - pad_in,
            )
        else:
            self.wikimedia_badge_xy = (
                w_card_x + w_card_w - self.wikimedia_badge.width - pad_in,
                w_card_y + w_card_h - self.wikimedia_badge.height - pad_in,
            )

    @staticmethod
    def select_active_phrase(
        phrases: Sequence[KaraokePhrase],
        t_sec: float,
    ) -> KaraokePhrase | None:
        """Chọn cụm Karaoke khớp `t_sec` (ưu tiên khớp đúng, tránh tail cụm trước nuốt sau)."""
        for p in phrases:
            if p.start_s <= t_sec <= p.end_s:
                return p
        for idx, p in enumerate(phrases):
            prev_end = phrases[idx - 1].end_s + 0.002 if idx > 0 else -1e9
            next_start = phrases[idx + 1].start_s - 0.005 if idx + 1 < len(phrases) else 1e9
            lo = max(p.start_s - 0.04, prev_end)
            hi = min(p.end_s + 0.07, next_start)
            if lo <= t_sec <= hi:
                return p
        return None

    def get_karaoke_overlay(
        self,
        phrases: Sequence[KaraokePhrase],
        t_sec: float,
    ) -> tuple[Image.Image, tuple[int, int]] | None:
        active_phrase = self.select_active_phrase(phrases, t_sec)
        if active_phrase is None:
            return None

        active_idx = 0
        for idx, w in enumerate(active_phrase.words):
            if t_sec >= w.start_s - 0.015:
                active_idx = idx

        key = (active_phrase.phrase_idx, active_idx)
        if key != self._last_karaoke_key or self._last_karaoke_pill is None:
            self._last_karaoke_pill = _render_karaoke_pill(
                active_phrase,
                active_idx,
                width=self.width,
                max_width=self._karaoke_max_w,
            )
            self._last_karaoke_key = key

        pill = self._last_karaoke_pill
        safe_l, _, safe_r, _ = self.safe_zone
        px = max(safe_l, min(safe_r - pill.width, self._karaoke_center_x - pill.width // 2))
        py = self._karaoke_bottom_y - pill.height
        return pill, (px, py)


def compute_smart_blur_stage_rect(
    width: int,
    height: int,
    src_aspect: float,
) -> tuple[int, int, int, int]:
    """Tính khung hiển thị chính `(x, y, w, h)` không cắt rìa ngang (<=4% crop trên 16:9)."""
    dst_aspect = width / max(1, height)
    if abs(src_aspect - dst_aspect) <= 0.08:
        return (0, 0, width, height)
    if src_aspect >= 1.45:
        sy = height / 1920.0
        stage_h = max(64, int(round(624.0 * sy)))
        if stage_h % 2 == 1:
            stage_h += 1
        stage_y = max(0, int(round(590.0 * sy)))
        return (0, stage_y, width, min(height - stage_y, stage_h))
    if src_aspect > 1.25:
        sy = height / 1920.0
        stg_aspect = max(1.22, src_aspect * 0.97)
        stage_h = min(int(round(780.0 * sy)), max(64, int(round(width / stg_aspect))))
        if stage_h % 2 == 1:
            stage_h += 1
        stage_y = max(0, int(round(540.0 * sy)))
        return (0, stage_y, width, min(height - stage_y, stage_h))
    fg_h = min(int(round(height * 0.65)), max(64, int(round(width / max(0.25, src_aspect)))))
    return (0, max(0, (height - fg_h) // 2), width, fg_h)


def crop_source_viewport_and_project(
    src_img: Image.Image,
    *,
    stage_rect: tuple[int, int, int, int],
    canvas_size: tuple[int, int],
    focus_xy: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
    dx: int = 0,
    dy: int = 0,
    resample: Image.Resampling = Image.Resampling.BILINEAR,
) -> tuple[Image.Image, tuple[float, float]]:
    """Crop viewport trực tiếp trên ảnh nguồn quanh `focus_xy` và chiếu tọa độ lên canvas 9:16."""
    sw, sh = src_img.size
    sx, sy, stg_w, stg_h = stage_rect
    cw, ch = canvas_size
    stg_aspect = stg_w / max(1, stg_h)

    if (sw / max(1, sh)) >= stg_aspect:
        base_h = float(sh)
        base_w = float(sh) * stg_aspect
    else:
        base_w = float(sw)
        base_h = float(sw) / stg_aspect

    eff_scale = max(1.0, float(scale))
    crop_w = max(16.0, min(float(sw), base_w / eff_scale))
    crop_h = max(16.0, min(float(sh), base_h / eff_scale))

    fx = max(0.0, min(1.0, float(focus_xy[0])))
    fy = max(0.0, min(1.0, float(focus_xy[1])))
    fcx = fx * sw
    fcy = fy * sh

    dx_src = float(dx) * (crop_w / max(1.0, float(stg_w)))
    dy_src = float(dy) * (crop_h / max(1.0, float(stg_h)))
    x0 = max(0.0, min(float(sw) - crop_w, fcx - crop_w * 0.5 - dx_src))
    y0 = max(0.0, min(float(sh) - crop_h, fcy - crop_h * 0.5 - dy_src))

    ix0 = max(0, min(sw - 16, int(round(x0))))
    iy0 = max(0, min(sh - 16, int(round(y0))))
    ix1 = min(sw, max(ix0 + 16, int(round(x0 + crop_w))))
    iy1 = min(sh, max(iy0 + 16, int(round(y0 + crop_h))))

    cropped = src_img.crop((ix0, iy0, ix1, iy1))
    stage_img = cropped.resize((max(2, stg_w), max(2, stg_h)), resample)
    cropped.close()

    rel_x = (fcx - ix0) / max(1.0, float(ix1 - ix0))
    rel_y = (fcy - iy0) / max(1.0, float(iy1 - iy0))
    proj_nx = max(0.02, min(0.98, (sx + rel_x * stg_w) / max(1.0, float(cw))))
    proj_ny = max(0.02, min(0.98, (sy + rel_y * stg_h) / max(1.0, float(ch))))
    return stage_img, (round(proj_nx, 4), round(proj_ny, 4))


def _get_editorial_gradient_backdrop(width: int, height: int) -> Image.Image:
    """Gradient dọc obsidian mượt (#090B10) để xóa vết cắt thô giữa nền blur & video."""
    key = (width, height)
    cached = _GRADIENT_BACKDROP_CACHE.get(key)
    if cached is not None:
        return cached
    yy = np.linspace(0.0, 1.0, max(2, height), dtype=np.float32)[:, None]
    # Tối sâu trên/dưới để nổi chữ Editorial, thoáng hơn quanh dải video giữa (~0.32..0.64)
    dist_mid = np.abs(yy - 0.48)
    alpha_1d = np.clip(0.30 + (dist_mid / 0.52) * 0.56, 0.25, 0.88)
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[..., 0] = EDITORIAL_BG_HEX[0]
    rgba[..., 1] = EDITORIAL_BG_HEX[1]
    rgba[..., 2] = EDITORIAL_BG_HEX[2]
    rgba[..., 3] = (alpha_1d * 255.0).astype(np.uint8)
    grad = Image.fromarray(rgba, mode="RGBA")
    _GRADIENT_BACKDROP_CACHE[key] = grad
    return grad


def _get_rounded_card_assets(
    card_w: int,
    card_h: int,
    radius: int,
    width: int,
) -> tuple[Image.Image, Image.Image, Image.Image, int]:
    """Tạo sẵn mask bo góc 4x supersampling + đổ bóng đa tầng + viền kính mỏng `1.5px`."""
    key = (card_w, card_h, radius, width)
    cached = _ROUNDED_ASSETS_CACHE.get(key)
    if cached is not None:
        return cached

    s = width / 1080.0
    # 1. Mask bo góc 4x supersampling -> resize LANCZOS 0% răng cưa
    hi_w, hi_h, hi_r = card_w * 4, card_h * 4, radius * 4
    hi_mask = Image.new("L", (hi_w, hi_h), 0)
    hi_draw = ImageDraw.Draw(hi_mask)
    hi_draw.rounded_rectangle((0, 0, hi_w - 1, hi_h - 1), radius=hi_r, fill=255)
    mask = hi_mask.resize((card_w, card_h), Image.Resampling.LANCZOS)
    hi_mask.close()

    # 2. Viền kính 1.5px ở độ phân giải 2x
    rim_2x = Image.new("RGBA", (card_w * 2, card_h * 2), (0, 0, 0, 0))
    rim_draw = ImageDraw.Draw(rim_2x)
    rim_w = max(2, int(round(3.0 * s)))
    rim_draw.rounded_rectangle(
        (0, 0, card_w * 2 - 1, card_h * 2 - 1),
        radius=radius * 2,
        outline=(255, 255, 255, 62),
        width=rim_w,
    )
    rim = rim_2x.resize((card_w, card_h), Image.Resampling.LANCZOS)
    rim_2x.close()

    # 3. Đổ bóng sâu đa tầng mềm mại
    sh_pad = max(12, int(round(34 * s)))
    sh_w, sh_h = card_w + sh_pad * 2, card_h + sh_pad * 2
    shadow_raw = Image.new("RGBA", (sh_w, sh_h), (0, 0, 0, 0))
    sh_draw = ImageDraw.Draw(shadow_raw)
    sh_draw.rounded_rectangle(
        (sh_pad, sh_pad + int(round(8 * s)), sh_pad + card_w, sh_pad + card_h + int(round(14 * s))),
        radius=radius + 2,
        fill=(0, 0, 0, 175),
    )
    shadow = shadow_raw.filter(ImageFilter.GaussianBlur(radius=max(6.0, 18.0 * s)))
    shadow_raw.close()

    assets = (mask, rim, shadow, sh_pad)
    _ROUNDED_ASSETS_CACHE[key] = assets
    return assets


def _compute_landscape_card_size(
    width: int,
    src_aspect: float,
    stg_h: int,
) -> tuple[int, int]:
    s = width / 1080.0
    card_mx = max(10, int(round(22 * s)))
    card_w = max(64, width - 2 * card_mx)
    card_h = min(stg_h, max(64, int(round(card_w / max(1.25, min(1.85, src_aspect))))))
    if card_h % 2 == 1:
        card_h = max(2, card_h - 1)
    return card_w, card_h


def compose_frame_with_camera(
    src_rgb: np.ndarray,
    *,
    width: int,
    height: int,
    frame_layout: FrameLayout,
    headline_bar: Image.Image | None = None,
    headline_y: int = 200,
    focus_xy: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
    dx: int = 0,
    dy: int = 0,
    bg_overlay_rgb: np.ndarray | None = None,
    bezel_overlay: tuple[np.ndarray, tuple[int, int]] | None = None,
) -> tuple[Image.Image, tuple[float, float]]:
    """Dựng 1 khung 9:16 kèm camera viewport trên ảnh nguồn + ghép nền & bezel Google Flow."""
    src_img = Image.fromarray(src_rgb, mode="RGB")
    sw, sh = src_img.size
    src_aspect = sw / max(1, sh)

    if frame_layout == "headline_frame":
        canvas = (
            Image.fromarray(bg_overlay_rgb, mode="RGB")
            if bg_overlay_rgb is not None
            else Image.new("RGB", (width, height), BRAND_DARK_HEX)
        )
        top_bound = headline_y + (headline_bar.height if headline_bar is not None else 0) + 12
        bottom_bound = int(round(height * 0.78))
        avail_w = width
        avail_h = max(120, bottom_bound - top_bound)
        fg_scale = min(avail_w / max(1, sw), avail_h / max(1, sh))
        fg_w = max(2, int(round(sw * fg_scale)))
        fg_h = max(2, int(round(sh * fg_scale)))
        stage_rect = ((width - fg_w) // 2, top_bound + (avail_h - fg_h) // 2, fg_w, fg_h)
        fg, proj_focus = crop_source_viewport_and_project(
            src_img,
            stage_rect=stage_rect,
            canvas_size=(width, height),
            focus_xy=focus_xy,
            scale=scale,
            dx=dx,
            dy=dy,
        )
        src_img.close()
        canvas.paste(fg, (stage_rect[0], stage_rect[1]))
        fg.close()
        if headline_bar is not None:
            canvas.paste(headline_bar, (0, headline_y), headline_bar)
        return canvas, proj_focus

    stage_rect = compute_smart_blur_stage_rect(width, height, src_aspect)
    sx, sy, stg_w, stg_h = stage_rect
    if stage_rect == (0, 0, width, height):
        out_crop, proj_focus = crop_source_viewport_and_project(
            src_img,
            stage_rect=stage_rect,
            canvas_size=(width, height),
            focus_xy=focus_xy,
            scale=scale,
            dx=dx,
            dy=dy,
        )
        src_img.close()
        return out_crop, proj_focus

    if bg_overlay_rgb is not None:
        canvas_rgba = Image.fromarray(bg_overlay_rgb, mode="RGB").convert("RGBA")
    else:
        # Nền Ambient Blur tối kết hợp gradient obsidian dọc (0 vết cắt thô)
        bg_small = src_img.resize((72, 128), Image.Resampling.BILINEAR)
        bg_blurred = bg_small.filter(ImageFilter.GaussianBlur(radius=7))
        bg_small.close()
        deep_tint = Image.new("RGB", (72, 128), EDITORIAL_BG_HEX)
        bg_toned = Image.blend(bg_blurred, deep_tint, 0.45)
        bg_blurred.close()
        deep_tint.close()
        canvas_rgba = bg_toned.resize((width, height), Image.Resampling.BILINEAR).convert("RGBA")
        bg_toned.close()
        canvas_rgba.alpha_composite(_get_editorial_gradient_backdrop(width, height))

    s = width / 1080.0
    if src_aspect > 1.25:
        card_w, card_h = _compute_landscape_card_size(width, src_aspect, stg_h)
        card_x = (width - card_w) // 2
        card_y = sy + (stg_h - card_h) // 2
        card_rect = (card_x, card_y, card_w, card_h)
        radius = max(10, int(round(28 * s)))
    else:
        card_rect = stage_rect
        card_x, card_y, card_w, card_h = card_rect
        radius = max(8, int(round(18 * s)))

    fg, proj_focus = crop_source_viewport_and_project(
        src_img,
        stage_rect=card_rect,
        canvas_size=(width, height),
        focus_xy=focus_xy,
        scale=scale,
        dx=dx,
        dy=dy,
    )
    src_img.close()

    mask, rim, shadow, sh_pad = _get_rounded_card_assets(card_w, card_h, radius, width)
    canvas_rgba.alpha_composite(shadow, dest=(card_x - sh_pad, card_y - sh_pad))
    canvas_rgba.paste(fg, (card_x, card_y), mask)
    fg.close()
    canvas_rgba.alpha_composite(rim, dest=(card_x, card_y))
    canvas_rgb = canvas_rgba.convert("RGB")
    canvas_rgba.close()
    if bezel_overlay is not None and src_aspect > 1.25:
        bz_arr, (off_l, off_t) = bezel_overlay
        c_arr = np.asarray(canvas_rgb, dtype=np.uint8).copy()
        _screen_paste_rgb(c_arr, bz_arr, card_x - off_l, card_y - off_t)
        canvas_rgb.close()
        canvas_rgb = Image.fromarray(c_arr, mode="RGB")
    return canvas_rgb, proj_focus


def compose_frame_layout(
    src_rgb: np.ndarray,
    *,
    width: int,
    height: int,
    frame_layout: FrameLayout,
    headline_bar: Image.Image | None = None,
    headline_y: int = 200,
    focus_xy: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
    dx: int = 0,
    dy: int = 0,
) -> Image.Image:
    """Dựng 1 khung 9:16 theo `smart_blur` hoặc `headline_frame` từ mảng RGB nguồn."""
    canvas, _ = compose_frame_with_camera(
        src_rgb,
        width=width,
        height=height,
        frame_layout=frame_layout,
        headline_bar=headline_bar,
        headline_y=headline_y,
        focus_xy=focus_xy,
        scale=scale,
        dx=dx,
        dy=dy,
    )
    return canvas


def compute_effect_transform(
    impact_fx: ImpactFx,
    *,
    local_t: float,
    duration_sec: float,
    impact_offset_ratio: float,
    fps: int,
    width: int,
    is_frozen: bool = False,
    freeze_elapsed_s: float = 0.0,
) -> tuple[float, int, int, float, float]:
    """Tính `(scale, dx, dy, vignette, flash_alpha)` tại thời điểm `local_t`."""
    dur = max(0.2, float(duration_sec))
    p = max(0.0, min(1.0, local_t / dur))

    if impact_fx == "slow_push_in":
        ease = 0.5 - 0.5 * math.cos(math.pi * p)
        return (round(1.0 + 0.26 * ease, 4), 0, 0, 0.32, 0.0)

    if impact_fx == "punch_zoom_shake":
        impact_t = dur * max(0.0, min(1.0, float(impact_offset_ratio)))
        if local_t < impact_t:
            return (1.0, 0, 0, 0.12, 0.0)
        dt = local_t - impact_t
        settle_s = 0.42
        u = min(1.0, dt / settle_s)
        ease_out = 0.5 - 0.5 * math.cos(math.pi * u)
        scale = 1.32 - 0.14 * ease_out  # 1.32 -> 1.18
        frame_after = int(round(dt * max(1, fps)))
        dx = dy = 0
        if 0 <= frame_after < 5:
            amp = int(round(14.0 * (width / 1080.0) * (1.0 - frame_after / 5.0)))
            pattern = ((1, -1), (-1, 1), (1, 1), (-1, -1), (1, 0))
            sx, sy = pattern[frame_after]
            dx, dy = sx * amp, sy * amp
        return (round(scale, 4), dx, dy, 0.32, 0.0)

    if impact_fx == "freeze_red_callout":
        if not is_frozen:
            ease = 0.5 - 0.5 * math.cos(math.pi * p)
            return (round(1.0 + 0.08 * ease, 4), 0, 0, 0.15, 0.0)
        frame_in_freeze = int(round(max(0.0, freeze_elapsed_s) * max(1, fps)))
        flash = 0.0
        if frame_in_freeze == 0:
            flash = 0.42
        elif frame_in_freeze == 1:
            flash = 0.24
        elif frame_in_freeze == 2:
            flash = 0.10
        return (1.18, 0, 0, 0.38, flash)

    if impact_fx == "slow_mo_twist":
        ease = 0.5 - 0.5 * math.cos(math.pi * p)
        return (round(1.0 + 0.12 * ease, 4), 0, 0, round(0.18 + 0.32 * ease, 3), 0.0)

    return (1.0, 0, 0, 0.0, 0.0)


def apply_zoom_and_shake(
    img: Image.Image,
    *,
    scale: float,
    focus_xy: tuple[float, float],
    dx: int = 0,
    dy: int = 0,
) -> Image.Image:
    """Zoom mượt vào tâm `focus_xy` + dịch shake `(dx, dy)` (không dùng FFmpeg zoompan)."""
    if scale <= 1.001 and dx == 0 and dy == 0:
        return img
    w, h = img.size
    eff_scale = max(1.0, float(scale))
    crop_w = max(16, int(round(w / eff_scale)))
    crop_h = max(16, int(round(h / eff_scale)))

    fx = max(0.0, min(1.0, float(focus_xy[0])))
    fy = max(0.0, min(1.0, float(focus_xy[1])))
    cx = int(round(fx * w))
    cy = int(round(fy * h))

    x0 = max(0, min(w - crop_w, cx - crop_w // 2 - dx))
    y0 = max(0, min(h - crop_h, cy - crop_h // 2 - dy))
    cropped = img.crop((x0, y0, x0 + crop_w, y0 + crop_h))
    resized = cropped.resize((w, h), Image.Resampling.BILINEAR)
    cropped.close()
    img.close()
    return resized


def load_viralls_callout_reticle(
    brand_dir: Path | None = None,
) -> tuple[Image.Image | None, str | None, bool]:
    """Nạp `callout_reticle.png` (Google Flow nền đen -> Screen blend) hoặc PNG RGBA trong suốt."""
    resolved, label = _resolve_viralls_overlay_path(
        brand_dir, ("callout_reticle.png", "reticle.png", "callout_ring.png")
    )
    if resolved is None or label is None:
        return None, None, False
    key = (str(resolved.resolve()), resolved.stat().st_mtime_ns)
    cached = _CALLOUT_ASSET_CACHE.get(key)
    if cached is not None:
        return cached[0], label, cached[1]
    try:
        with Image.open(resolved) as raw:
            rgba = raw.convert("RGBA")
        arr = np.asarray(rgba, dtype=np.uint8)
        rh, rw = arr.shape[:2]
        alpha_min = int(arr[..., 3].min())
        corners = np.concatenate(
            [
                arr[: max(2, rh // 12), :, :3].reshape(-1, 3),
                arr[-max(2, rh // 12) :, :, :3].reshape(-1, 3),
            ]
        )
        border_dark = float(np.mean(corners.max(axis=1) < 25)) if corners.size else 0.0
        if alpha_min >= 250 and border_dark >= 0.70:
            rgb_clean = arr[..., :3].copy()
            rgb_clean[int(round(rh * 0.85)) :, :, :] = 0
            ys, xs = np.where(rgb_clean.max(axis=2) > 28)
            if xs.size >= 16 and ys.size >= 16:
                x0, x1 = int(xs.min()), int(xs.max())
                y0, y1 = int(ys.min()), int(ys.max())
                span = max(x1 - x0 + 1, y1 - y0 + 1)
                cx_m = (x0 + x1) // 2
                cy_m = (y0 + y1) // 2
                half = max(16, int(round(span * 0.56)))
                sq_x0 = max(0, cx_m - half)
                sq_y0 = max(0, cy_m - half)
                sq_x1 = min(rw, cx_m + half)
                sq_y1 = min(rh, cy_m + half)
                cropped_rgb = Image.fromarray(rgb_clean[sq_y0:sq_y1, sq_x0:sq_x1], mode="RGB")
            else:
                cropped_rgb = Image.fromarray(rgb_clean, mode="RGB")
            rgba.close()
            _CALLOUT_ASSET_CACHE[key] = (cropped_rgb, True)
            return cropped_rgb, label, True
        _CALLOUT_ASSET_CACHE[key] = (rgba, False)
        return rgba, label, False
    except Exception:
        return None, None, False


def load_custom_callout_overlay(brand_dir: Path | None = None) -> Image.Image | None:
    """Nạp PNG overlay độ phân giải cao từ `brand/viralls_overlays/` hoặc `brand/`."""
    img, _, _ = load_viralls_callout_reticle(brand_dir)
    return img


def _render_modern_callout_4x(
    size_px: int,
    *,
    accent_rgb: tuple[int, int, int] = CRIMSON_HBT_HEX,
    tick_rgb: tuple[int, int, int] = CHAMPAGNE_GOLD_HEX,
) -> Image.Image:
    """Vẽ khung Spotlight HUD tối giản ở 4x rồi hạ `LANCZOS` (0% răng cưa, 0% đứt nét)."""
    target = max(48, int(size_px))
    key = (target, accent_rgb, tick_rgb)
    cached = _HUD_CACHE.get(key)
    if cached is not None:
        return cached

    hi = target * 4
    pad = int(round(hi * 0.14))
    x0, y0, x1, y1 = pad, pad, hi - pad, hi - pad
    arm = int(round((x1 - x0) * 0.24))
    stroke = max(12, int(round(hi * 0.028)))
    corner_r = max(16, int(round(hi * 0.08)))

    def _draw_brackets(d: ImageDraw.ImageDraw, col: tuple[int, int, int, int], w_px: int) -> None:
        # Top-left, Top-right, Bottom-left, Bottom-right modern brackets bo góc
        d.line([(x0 + corner_r, y0), (x0 + arm, y0)], fill=col, width=w_px)
        d.line([(x0, y0 + corner_r), (x0, y0 + arm)], fill=col, width=w_px)
        d.arc((x0, y0, x0 + corner_r * 2, y0 + corner_r * 2), 180, 270, fill=col, width=w_px)

        d.line([(x1 - arm, y0), (x1 - corner_r, y0)], fill=col, width=w_px)
        d.line([(x1, y0 + corner_r), (x1, y0 + arm)], fill=col, width=w_px)
        d.arc((x1 - corner_r * 2, y0, x1, y0 + corner_r * 2), 270, 360, fill=col, width=w_px)

        d.line([(x0 + corner_r, y1), (x0 + arm, y1)], fill=col, width=w_px)
        d.line([(x0, y1 - arm), (x0, y1 - corner_r)], fill=col, width=w_px)
        d.arc((x0, y1 - corner_r * 2, x0 + corner_r * 2, y1), 90, 180, fill=col, width=w_px)

        d.line([(x1 - arm, y1), (x1 - corner_r, y1)], fill=col, width=w_px)
        d.line([(x1, y1 - arm), (x1, y1 - corner_r)], fill=col, width=w_px)
        d.arc((x1 - corner_r * 2, y1 - corner_r * 2, x1, y1), 0, 90, fill=col, width=w_px)

    # Lớp phát sáng 2 tầng mịn (glow ngoài + glow sát nét)
    glow_layer = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    _draw_brackets(ImageDraw.Draw(glow_layer), (*accent_rgb, 150), stroke + 14)
    glow_wide = glow_layer.filter(ImageFilter.GaussianBlur(radius=16))
    glow_tight = glow_layer.filter(ImageFilter.GaussianBlur(radius=6))
    glow_layer.close()

    hud_hi = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    hud_hi.alpha_composite(glow_wide)
    hud_hi.alpha_composite(glow_tight)
    glow_wide.close()
    glow_tight.close()

    d_main = ImageDraw.Draw(hud_hi)
    _draw_brackets(d_main, (*accent_rgb, 255), stroke)

    # Vòng quỹ đạo mảnh & vạch vàng champagne tinh tế ở bên trong
    ring_m = pad + int(round((x1 - x0) * 0.14))
    tick_w = max(6, stroke // 2)
    for deg in (25, 115, 205, 295):
        d_main.arc(
            (ring_m, ring_m, hi - ring_m, hi - ring_m),
            deg,
            deg + 40,
            fill=(*tick_rgb, 210),
            width=tick_w,
        )
    mid_xy = hi // 2
    dot_r = max(6, stroke // 3)
    d_main.ellipse((mid_xy - dot_r, y0 - dot_r, mid_xy + dot_r, y0 + dot_r), fill=(*tick_rgb, 230))
    d_main.ellipse((mid_xy - dot_r, y1 - dot_r, mid_xy + dot_r, y1 + dot_r), fill=(*tick_rgb, 230))

    hud = hud_hi.resize((target, target), Image.Resampling.LANCZOS)
    hud_hi.close()
    _HUD_CACHE[key] = hud
    return hud


def _apply_spotlight_vignette(
    rgba_img: Image.Image,
    *,
    cx: int,
    cy: int,
    focal_radius: int,
) -> Image.Image:
    """Làm dịu tối vùng ngoài `~28%` quanh `focus_xy` để bật chủ thể trung tâm."""
    w, h = rgba_img.size
    gw = max(24, w // 8)
    gh = max(40, h // 8)
    yy, xx = np.mgrid[0:gh, 0:gw]
    gx = (xx + 0.5) * (w / float(gw))
    gy = (yy + 0.5) * (h / float(gh))
    dist = np.sqrt((gx - cx) ** 2 + (gy - cy) ** 2)
    r_inner = max(20.0, float(focal_radius) * 0.95)
    r_outer = max(r_inner + 40.0, float(min(w, h)) * 0.48)
    t = np.clip((dist - r_inner) / (r_outer - r_inner), 0.0, 1.0)
    smooth = t * t * (3.0 - 2.0 * t)
    alpha_small = (smooth * 72.0).astype(np.uint8)
    overlay_small = np.zeros((gh, gw, 4), dtype=np.uint8)
    overlay_small[..., 0] = EDITORIAL_BG_HEX[0]
    overlay_small[..., 1] = EDITORIAL_BG_HEX[1]
    overlay_small[..., 2] = EDITORIAL_BG_HEX[2]
    overlay_small[..., 3] = alpha_small
    spot_rgba = Image.fromarray(overlay_small, mode="RGBA").resize(
        (w, h), Image.Resampling.BILINEAR
    )
    rgba_img.alpha_composite(spot_rgba)
    spot_rgba.close()
    return rgba_img


def draw_freeze_red_callout(
    img: Image.Image,
    *,
    focus_xy: tuple[float, float],
    callout_text: str | None,
    progress: float,
    safe_zone: tuple[int, int, int, int],
    brand_dir: Path | None = None,
    custom_overlay: Image.Image | None = None,
    use_screen_blend: bool | None = None,
) -> Image.Image:
    """Vẽ Spotlight HUD 4x hoặc `callout_reticle.png` (Screen blend) tại `focus_xy`."""
    w, h = img.size
    s = w / 1080.0
    safe_l, safe_t, safe_r, safe_b = safe_zone
    out = img.convert("RGBA")

    cx = max(safe_l + 30, min(safe_r - 30, int(round(focus_xy[0] * w))))
    cy = max(safe_t + 30, min(safe_b - 30, int(round(focus_xy[1] * h))))

    if custom_overlay is not None:
        ext_overlay = custom_overlay
        screen_mode = (
            use_screen_blend if use_screen_blend is not None else (ext_overlay.mode == "RGB")
        )
    else:
        ext_overlay, _, detected_screen = load_viralls_callout_reticle(brand_dir)
        screen_mode = use_screen_blend if use_screen_blend is not None else detected_screen

    ease = 1.0 - (1.0 - max(0.0, min(1.0, progress))) ** 3
    scale_factor = 1.18 - 0.18 * ease
    base_size = (
        max(96, int(round(290 * s)))
        if (ext_overlay is not None and screen_mode)
        else max(56, int(round(168 * s)))
    )
    hud_size = max(48, int(round(base_size * scale_factor)))
    radius = hud_size // 2

    out = _apply_spotlight_vignette(out, cx=cx, cy=cy, focal_radius=radius)

    px = max(safe_l, min(safe_r - hud_size, cx - hud_size // 2))
    py = max(safe_t, min(safe_b - hud_size, cy - hud_size // 2))
    if ext_overlay is not None:
        hud_patch = ext_overlay.resize((hud_size, hud_size), Image.Resampling.LANCZOS)
        if screen_mode:
            out_rgb_arr = np.asarray(out.convert("RGB"), dtype=np.uint8).copy()
            ret_rgb_arr = np.asarray(hud_patch.convert("RGB"), dtype=np.uint8)
            _screen_paste_rgb(out_rgb_arr, ret_rgb_arr, px, py)
            hud_patch.close()
            out.close()
            out = Image.fromarray(out_rgb_arr, mode="RGB").convert("RGBA")
        else:
            out.alpha_composite(hud_patch, dest=(px, py))
            hud_patch.close()
    else:
        hud_patch = _render_modern_callout_4x(base_size).resize(
            (hud_size, hud_size), Image.Resampling.LANCZOS
        )
        out.alpha_composite(hud_patch, dest=(px, py))
        if hud_size != base_size:
            hud_patch.close()

    clean_label = (callout_text or "").strip().upper()
    if clean_label:
        draw = ImageDraw.Draw(out)
        above = cy - safe_t > safe_b - cy
        font = load_cached_font(FONT_EXTRABOLD, max(15, int(round(32 * s))))
        tb = draw.textbbox((0, 0), clean_label, font=font)
        tw = tb[2] - tb[0]
        th = tb[3] - tb[1]
        pad_x, pad_y = max(12, int(round(20 * s))), max(7, int(round(10 * s)))
        box_w = min(safe_r - safe_l - 8, tw + pad_x * 2)
        box_h = th + pad_y * 2
        bx = max(safe_l + 4, min(safe_r - box_w - 4, cx - box_w // 2))
        gap_y = max(10, int(round(18 * s)))
        by = (
            max(safe_t + 4, py - box_h - gap_y)
            if above
            else min(safe_b - box_h - 4, py + hud_size + gap_y)
        )
        draw.rounded_rectangle(
            (bx, by, bx + box_w, by + box_h),
            radius=max(10, int(round(14 * s))),
            fill=(*CRIMSON_HBT_HEX, 232),
            outline=(*CHAMPAGNE_GOLD_HEX, 225),
            width=max(1, int(round(2 * s))),
        )
        draw.text(
            (bx + (box_w - tw) // 2, by + pad_y - tb[1]),
            clean_label,
            font=font,
            fill=(255, 255, 255, 255),
        )
    return out.convert("RGB")


def _apply_vignette_and_flash(
    img: Image.Image,
    vignette_rgba: Image.Image,
    vignette_soft: Image.Image | None = None,
    *,
    vignette_strength: float,
    flash_alpha: float,
) -> Image.Image:
    out = img
    if vignette_strength > 0.02:
        if vignette_strength >= 0.30 or vignette_soft is None:
            out.paste(vignette_rgba, (0, 0), vignette_rgba)
        else:
            out.paste(vignette_soft, (0, 0), vignette_soft)
    if flash_alpha > 0.01:
        white = Image.new("RGB", out.size, (255, 255, 255))
        blended = Image.blend(out, white, min(0.6, float(flash_alpha)))
        white.close()
        out.close()
        out = blended
    return out


def _compute_decode_size(
    src_w: int,
    src_h: int,
    target_w: int,
    target_h: int,
    frame_layout: FrameLayout,
) -> tuple[int, int]:
    """Giữ độ phân giải cao ở nguồn ngang để viewport zoom 1.26x–1.38x sắc nét tuyệt đối."""
    sw = max(2, src_w)
    sh = max(2, src_h)
    src_aspect = sw / sh
    if frame_layout == "smart_blur" and abs(src_aspect - (target_w / target_h)) <= 0.08:
        scale = max(target_w / sw, target_h / sh)
    elif frame_layout == "smart_blur" and src_aspect > 1.25:
        _, _, _, stg_h = compute_smart_blur_stage_rect(target_w, target_h, src_aspect)
        scale = min(1.0, (stg_h * 1.45) / sh)
    elif frame_layout == "headline_frame":
        scale = min(1.0, max(target_w / sw, (target_h * 0.72) / sh))
    else:
        scale = min(target_w / sw, (target_h * 0.74) / sh)
    dw = max(2, int(round(sw * scale / 2)) * 2)
    dh = max(2, int(round(sh * scale / 2)) * 2)
    return dw, dh


def compute_karaoke_word_coverage(
    plan: TimeLockPlan,
    phrases: Sequence[KaraokePhrase],
) -> float:
    """Đo tỷ lệ từ phát âm có mốc hiển thị hợp lệ (`[beat_start, beat_end]`, chọn được)."""
    expected_words: list[tuple[float, float, str]] = []
    for beat in plan.beats:
        if beat.orig_audio_mode == "pause_listen" or not (beat.voice or "").strip():
            continue
        clean = normalize_postv_voice(strip_voice_noise(beat.voice))
        toks = parse_voice(clean)
        for tok in toks:
            disp = clean_display_token(tok["disp"]).strip()
            if disp:
                expected_words.append((float(beat.timeline_start), float(beat.timeline_end), disp))

    if not expected_words:
        return 1.0

    flat_words = [w for p in phrases for w in p.words]
    if len(flat_words) < len(expected_words):
        return round(len(flat_words) / float(len(expected_words)), 4)

    covered = 0
    for idx, (b_start, b_end, _disp) in enumerate(expected_words):
        w = flat_words[idx]
        if (
            w.start_s < w.end_s
            and (w.end_s - w.start_s) >= 0.04
            and w.start_s >= b_start - 0.005
            and w.end_s <= b_end + 0.005
        ):
            t_mid = (w.start_s + w.end_s) * 0.5
            active = VirallsOverlayBank.select_active_phrase(phrases, t_mid)
            if active is not None and any(pw is w for pw in active.words):
                covered += 1

    return round(covered / float(len(expected_words)), 4)


def _finalize_and_write_stage_frame(
    frame_img: Image.Image,
    *,
    bank: VirallsOverlayBank,
    karaoke_phrases: Sequence[KaraokePhrase],
    global_t: float,
    local_cf: int,
    dissolve_len: int,
    prev_stage_rgb: np.ndarray | None,
    enc_stdin: Any,
) -> np.ndarray:
    """Áp cross-dissolve, phủ lớp Safe-Zone (Credit/Headline/Watermark/Karaoke) và ghi pipe."""
    stage_arr = np.asarray(frame_img, dtype=np.uint8)
    eff_dissolve = dissolve_len
    if eff_dissolve > 0 and local_cf < eff_dissolve and prev_stage_rgb is not None:
        if local_cf == 0:
            prev_luma = float(prev_stage_rgb.mean())
            curr_luma = float(stage_arr.mean())
            if abs(prev_luma - curr_luma) > 55.0:
                eff_dissolve = 0
    if eff_dissolve > 0 and local_cf < eff_dissolve and prev_stage_rgb is not None:
        u = (local_cf + 1) / float(eff_dissolve + 1)
        alpha = 0.5 - 0.5 * math.cos(math.pi * u)
        mixed_arr = blend_cross_dissolve_rgb(prev_stage_rgb, stage_arr, alpha)
        frame_img.close()
        frame_img = Image.fromarray(mixed_arr, mode="RGB")

    frame_img.paste(bank.credit_badge, bank.credit_xy, bank.credit_badge)
    if bank.smart_blur_headline is not None:
        frame_img.paste(
            bank.smart_blur_headline,
            bank.smart_blur_headline_xy,
            bank.smart_blur_headline,
        )
    if bank.watermark is not None:
        frame_img.paste(bank.watermark, bank.watermark_xy, bank.watermark)
    k_res = bank.get_karaoke_overlay(karaoke_phrases, global_t)
    if k_res is not None:
        k_pill, k_xy = k_res
        frame_img.paste(k_pill, k_xy, k_pill)

    enc_stdin.write(frame_img.tobytes())
    frame_img.close()
    return stage_arr


def _render_wikimedia_frames(
    img_path: Path,
    *,
    seg_frames: int,
    motion_style: str,
    emitted_start: int,
    fps: int,
    width: int,
    height: int,
    style: VirallsStyle,
    bank: VirallsOverlayBank,
    karaoke_phrases: Sequence[KaraokePhrase],
    dissolve_max_frames: int,
    prev_stage_rgb: np.ndarray | None,
    last_shot_key: str | None,
    enc_stdin: Any,
) -> tuple[np.ndarray | None, str]:
    """Dựng `seg_frames` 60fps xoay vòng 4 kiểu zoom/pan (16:9 kính hoặc full 9:16 dọc)."""
    w_card_w, w_card_h = bank.wikimedia_card_size
    is_vert_cover = bank.is_vertical_source and style.frame_layout == "smart_blur"
    broll_rgb = _prepare_wikimedia_broll_rgb(img_path, w_card_w, w_card_h, portrait=is_vert_cover)
    broll_shot_key = f"wiki:{img_path}"
    do_dissolve = prev_stage_rgb is not None and broll_shot_key != last_shot_key
    dissolve_len = min(seg_frames // 2, dissolve_max_frames) if do_dissolve else 0
    last_stage: np.ndarray | None = None
    try:
        for f_idx in range(seg_frames):
            u = f_idx / max(1.0, float(seg_frames - 1))
            ease = 0.5 - 0.5 * math.cos(math.pi * u)
            scale_v, broll_focus = compute_wikimedia_motion_params(motion_style, ease)

            frame_img, _ = compose_frame_with_camera(
                broll_rgb,
                width=width,
                height=height,
                frame_layout=style.frame_layout,
                headline_bar=bank.headline_bar,
                headline_y=bank.headline_y,
                focus_xy=broll_focus,
                scale=scale_v,
                dx=0,
                dy=0,
                bg_overlay_rgb=bank.bg_overlay_rgb,
                bezel_overlay=None if is_vert_cover else bank.wikimedia_bezel_overlay,
            )
            frame_img.paste(
                bank.wikimedia_badge,
                bank.wikimedia_badge_xy,
                bank.wikimedia_badge,
            )
            global_t = (emitted_start + f_idx) / float(fps)
            last_stage = _finalize_and_write_stage_frame(
                frame_img,
                bank=bank,
                karaoke_phrases=karaoke_phrases,
                global_t=global_t,
                local_cf=f_idx,
                dissolve_len=dissolve_len,
                prev_stage_rgb=prev_stage_rgb,
                enc_stdin=enc_stdin,
            )
    finally:
        del broll_rgb
    next_prev = last_stage.copy() if last_stage is not None else prev_stage_rgb
    return next_prev, broll_shot_key


def _allocate_segment_frame_counts(durations: Sequence[float], total_frames: int) -> list[int]:
    if not durations:
        return []
    tot_t = max(0.05, sum(max(0.05, float(d)) for d in durations))
    counts: list[int] = []
    acc = 0
    for idx, d in enumerate(durations):
        if idx == len(durations) - 1:
            cf = max(0, total_frames - acc)
        else:
            cf = max(1, int(round(total_frames * (max(0.05, float(d)) / tot_t))))
            cf = min(cf, max(0, total_frames - acc))
        counts.append(cf)
        acc += cf
    return counts


def render_viralls_video_stream(
    plan: TimeLockPlan,
    source_path: Path,
    style: VirallsStyle,
    out_video_mp4: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    fps: int = 60,
    karaoke_phrases: Sequence[KaraokePhrase] = (),
    max_duration_sec: float | None = None,
    brand_dir: Path | None = None,
    topic_text: str = "",
    overlays_used_out: list[str] | None = None,
    wiki_motions_used_out: list[str] | None = None,
) -> Path:
    """Dựng video không tiếng (video-only MP4) bằng pipe NumPy+Pillow -> FFmpeg libx264 clamp."""
    src = Path(source_path)
    out = Path(out_video_mp4)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out.with_name(f"{out.stem}.tmp.mp4")

    src_info = probe_media_info(src)
    src_w = src_info.width or 720
    src_h = src_info.height or 1280
    dec_w, dec_h = _compute_decode_size(src_w, src_h, width, height, style.frame_layout)
    frame_bytes = dec_w * dec_h * 3

    bank = VirallsOverlayBank(
        style,
        width=width,
        height=height,
        brand_dir=brand_dir,
        src_aspect=src_w / max(1, src_h),
        topic_text=topic_text,
    )
    if overlays_used_out is not None:
        overlays_used_out.clear()
        overlays_used_out.extend(bank.overlays_used)
    target_total = (
        min(plan.total_duration_sec, float(max_duration_sec))
        if max_duration_sec is not None
        else plan.total_duration_sec
    )
    target_total_frames = max(1, int(round(target_total * fps)))

    enc_cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-y",
        *FFMPEG_RESOURCE_CLAMP,
        "-filter_complex_threads",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "22",
        "-threads",
        "2",
        "-x264-params",
        "threads=2:lookahead_threads=1:sync-lookahead=0:rc-lookahead=10",
        "-max_muxing_queue_size",
        "128",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-video_track_timescale",
        "60000",
        "-an",
        str(tmp_out),
    ]
    enc_proc = subprocess.Popen(
        enc_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
    )

    emitted_frames = 0
    prev_stage_rgb: np.ndarray | None = None
    last_shot_key: str | None = None
    dissolve_max_frames = max(2, int(round(CROSS_DISSOLVE_S * fps)))
    wiki_motion_seq = 0
    last_wiki_motion: str | None = None
    static_motion_seq = 0
    if wiki_motions_used_out is not None:
        wiki_motions_used_out.clear()
    try:
        assert enc_proc.stdin is not None
        for beat in plan.beats:
            if emitted_frames >= target_total_frames:
                break
            cum_target = min(target_total_frames, int(round(beat.timeline_end * fps)))
            beat_frames = max(0, cum_target - emitted_frames)
            if beat_frames <= 0:
                continue

            if beat.broll_segments:
                seg_counts = _allocate_segment_frame_counts(
                    [s.timeline_dur for s in beat.broll_segments], beat_frames
                )
                seg_emitted = emitted_frames
                for s_i, (seg, seg_f) in enumerate(
                    zip(beat.broll_segments, seg_counts, strict=True)
                ):
                    if seg_f <= 0:
                        continue
                    if (
                        seg.visual_source == "wikimedia_photo"
                        and seg.image_path
                        and Path(seg.image_path).is_file()
                    ):
                        m_style = select_wikimedia_motion_style(wiki_motion_seq, last_wiki_motion)
                        wiki_motion_seq += 1
                        last_wiki_motion = m_style
                        if wiki_motions_used_out is not None:
                            wiki_motions_used_out.append(m_style)
                        prev_stage_rgb, last_shot_key = _render_wikimedia_frames(
                            Path(seg.image_path),
                            seg_frames=seg_f,
                            motion_style=m_style,
                            emitted_start=seg_emitted,
                            fps=fps,
                            width=width,
                            height=height,
                            style=style,
                            bank=bank,
                            karaoke_phrases=karaoke_phrases,
                            dissolve_max_frames=dissolve_max_frames,
                            prev_stage_rgb=prev_stage_rgb,
                            last_shot_key=last_shot_key,
                            enc_stdin=enc_proc.stdin,
                        )
                        seg_emitted += seg_f
                    elif seg.shot_clip is not None:
                        clip = seg.shot_clip
                        shot_key = clip.shot_id or f"{beat.beat_id}_s{s_i}"
                        do_dissolve = prev_stage_rgb is not None and shot_key != last_shot_key
                        dissolve_len = min(seg_f // 2, dissolve_max_frames) if do_dissolve else 0
                        clip_span = max(0.1, clip.src_end - clip.src_start)
                        seg_is_static, _ = detect_static_source_clip(
                            src, clip.src_start, clip.src_end
                        )
                        seg_static_idx = static_motion_seq
                        if seg_is_static:
                            static_motion_seq += 1
                        dec_cmd = [
                            ffmpeg_exe(),
                            "-hide_banner",
                            "-v",
                            "error",
                            "-threads",
                            "1",
                            "-filter_threads",
                            "1",
                            "-ss",
                            f"{clip.src_start:.3f}",
                            "-t",
                            f"{clip_span:.3f}",
                            "-i",
                            str(src),
                            "-vf",
                            (
                                f"setpts=(PTS-STARTPTS)/{clip.speed_factor:.5f},"
                                f"fps={fps},scale={dec_w}:{dec_h}:flags=bilinear"
                            ),
                            "-f",
                            "rawvideo",
                            "-pix_fmt",
                            "rgb24",
                            "-",
                        ]
                        dec_proc = subprocess.Popen(
                            dec_cmd,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL,
                            bufsize=frame_bytes * 2,
                            creationflags=WINDOWS_LOW_PRIO_FLAGS,
                        )
                        last_rgb = np.zeros((dec_h, dec_w, 3), dtype=np.uint8)
                        eof = False
                        last_seg_rgb: np.ndarray | None = None
                        try:
                            assert dec_proc.stdout is not None
                            for local_cf in range(seg_f):
                                if not eof:
                                    chunk = dec_proc.stdout.read(frame_bytes)
                                    if len(chunk) == frame_bytes:
                                        last_rgb = np.frombuffer(chunk, dtype=np.uint8).reshape(
                                            (dec_h, dec_w, 3)
                                        )
                                    else:
                                        eof = True
                                if seg_is_static:
                                    u_st = local_cf / max(1.0, float(seg_f - 1))
                                    ease_st = 0.5 - 0.5 * math.cos(math.pi * u_st)
                                    st_scale, st_focus = compute_static_micro_motion(
                                        seg_static_idx, ease_st
                                    )
                                else:
                                    st_scale, st_focus = 1.0, (0.5, 0.5)
                                frame_img, _ = compose_frame_with_camera(
                                    last_rgb,
                                    width=width,
                                    height=height,
                                    frame_layout=style.frame_layout,
                                    headline_bar=bank.headline_bar,
                                    headline_y=bank.headline_y,
                                    focus_xy=st_focus,
                                    scale=st_scale,
                                    dx=0,
                                    dy=0,
                                    bg_overlay_rgb=bank.bg_overlay_rgb,
                                    bezel_overlay=bank.bezel_overlay,
                                )
                                frame_img = _apply_vignette_and_flash(
                                    frame_img,
                                    bank.vignette,
                                    bank.vignette_soft,
                                    vignette_strength=0.18,
                                    flash_alpha=0.0,
                                )
                                last_seg_rgb = _finalize_and_write_stage_frame(
                                    frame_img,
                                    bank=bank,
                                    karaoke_phrases=karaoke_phrases,
                                    global_t=(seg_emitted + local_cf) / float(fps),
                                    local_cf=local_cf,
                                    dissolve_len=dissolve_len,
                                    prev_stage_rgb=prev_stage_rgb,
                                    enc_stdin=enc_proc.stdin,
                                )
                        finally:
                            if dec_proc.stdout is not None:
                                dec_proc.stdout.close()
                            if dec_proc.poll() is None:
                                dec_proc.kill()
                            dec_proc.wait()
                        if last_seg_rgb is not None:
                            prev_stage_rgb = last_seg_rgb.copy()
                        last_shot_key = shot_key
                        seg_emitted += seg_f
                emitted_frames += beat_frames
                continue

            if (
                beat.visual_source == "wikimedia_photo"
                and beat.broll_image_path
                and Path(beat.broll_image_path).is_file()
            ):
                m_style = select_wikimedia_motion_style(wiki_motion_seq, last_wiki_motion)
                wiki_motion_seq += 1
                last_wiki_motion = m_style
                if wiki_motions_used_out is not None:
                    wiki_motions_used_out.append(m_style)
                prev_stage_rgb, last_shot_key = _render_wikimedia_frames(
                    Path(beat.broll_image_path),
                    seg_frames=beat_frames,
                    motion_style=m_style,
                    emitted_start=emitted_frames,
                    fps=fps,
                    width=width,
                    height=height,
                    style=style,
                    bank=bank,
                    karaoke_phrases=karaoke_phrases,
                    dissolve_max_frames=dissolve_max_frames,
                    prev_stage_rgb=prev_stage_rgb,
                    last_shot_key=last_shot_key,
                    enc_stdin=enc_proc.stdin,
                )
                emitted_frames += beat_frames
                continue

            clips = list(beat.shot_clips or [])
            if not clips:
                clips = [
                    ShotClip(
                        shot_id="",
                        src_start=beat.eff_src_start,
                        src_end=beat.eff_src_end,
                        speed_factor=beat.speed_factor,
                        timeline_dur=max(0.1, beat.duration_sec - beat.freeze_dur_s),
                    )
                ]

            effective_fx: ImpactFx = "none" if len(clips) > 1 else beat.impact_fx
            if style.callout_reveal_mode == "off" and effective_fx == "freeze_red_callout":
                effective_fx = "none" if len(clips) > 1 else "slow_push_in"
            effective_focus = (0.5, 0.5) if effective_fx == "none" else beat.focus_xy

            freeze_start_idx = -1
            freeze_count = 0
            if (
                style.callout_reveal_mode != "off"
                and effective_fx == "freeze_red_callout"
                and beat.freeze_dur_s > 0.0
            ):
                freeze_count = min(beat_frames, max(1, int(round(beat.freeze_dur_s * fps))))
                f_local = float(beat.freeze_at_local_s or 0.0)
                freeze_start_idx = max(
                    0, min(beat_frames - freeze_count, int(round(f_local * fps)))
                )

            if len(clips) == 1:
                clip_frame_counts = [beat_frames]
            else:
                tot_clip_t = max(0.05, sum(max(0.05, c.timeline_dur) for c in clips))
                clip_frame_counts = []
                acc_f = 0
                for ci, c in enumerate(clips):
                    if ci == len(clips) - 1:
                        cf = max(0, beat_frames - acc_f)
                    else:
                        cf = max(
                            1, int(round(beat_frames * (max(0.05, c.timeline_dur) / tot_clip_t)))
                        )
                        cf = min(cf, max(0, beat_frames - acc_f))
                    clip_frame_counts.append(cf)
                    acc_f += cf

            beat_f_idx = 0
            frozen_rgb: np.ndarray | None = None

            for clip_idx, (clip, clip_frames) in enumerate(
                zip(clips, clip_frame_counts, strict=True)
            ):
                if clip_frames <= 0:
                    continue
                shot_key = clip.shot_id or f"{beat.beat_id}_{clip_idx}"
                do_dissolve = prev_stage_rgb is not None and shot_key != last_shot_key
                dissolve_len = min(clip_frames // 2, dissolve_max_frames) if do_dissolve else 0
                last_clip_stage_rgb: np.ndarray | None = None

                clip_span = max(0.1, clip.src_end - clip.src_start)
                clip_is_static = False
                clip_static_idx = 0
                if effective_fx == "none" and freeze_count == 0:
                    clip_is_static, _ = detect_static_source_clip(src, clip.src_start, clip.src_end)
                    if clip_is_static:
                        clip_static_idx = static_motion_seq
                        static_motion_seq += 1
                dec_cmd = [
                    ffmpeg_exe(),
                    "-hide_banner",
                    "-v",
                    "error",
                    "-threads",
                    "1",
                    "-filter_threads",
                    "1",
                    "-ss",
                    f"{clip.src_start:.3f}",
                    "-t",
                    f"{clip_span:.3f}",
                    "-i",
                    str(src),
                    "-vf",
                    (
                        f"setpts=(PTS-STARTPTS)/{clip.speed_factor:.5f},"
                        f"fps={fps},scale={dec_w}:{dec_h}:flags=bilinear"
                    ),
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ]
                dec_proc = subprocess.Popen(
                    dec_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=frame_bytes * 2,
                    creationflags=WINDOWS_LOW_PRIO_FLAGS,
                )

                last_rgb = np.zeros((dec_h, dec_w, 3), dtype=np.uint8)
                has_frame = False
                eof = False

                try:
                    assert dec_proc.stdout is not None
                    for local_cf in range(clip_frames):
                        f_idx = beat_f_idx
                        in_freeze = (
                            freeze_count > 0
                            and freeze_start_idx <= f_idx < freeze_start_idx + freeze_count
                        )
                        if in_freeze:
                            if frozen_rgb is None:
                                if not has_frame and not eof:
                                    chunk = dec_proc.stdout.read(frame_bytes)
                                    if len(chunk) == frame_bytes:
                                        last_rgb = np.frombuffer(chunk, dtype=np.uint8).reshape(
                                            (dec_h, dec_w, 3)
                                        )
                                        has_frame = True
                                    else:
                                        eof = True
                                frozen_rgb = last_rgb.copy()
                            cur_rgb = frozen_rgb
                            freeze_elapsed = (f_idx - freeze_start_idx) / float(fps)
                        else:
                            if not eof:
                                chunk = dec_proc.stdout.read(frame_bytes)
                                if len(chunk) == frame_bytes:
                                    last_rgb = np.frombuffer(chunk, dtype=np.uint8).reshape(
                                        (dec_h, dec_w, 3)
                                    )
                                    has_frame = True
                                else:
                                    eof = True
                            cur_rgb = last_rgb
                            freeze_elapsed = 0.0

                        local_t = f_idx / float(fps)
                        global_t = (emitted_frames + f_idx) / float(fps)

                        scale_v, dx, dy, vig_s, flash_a = compute_effect_transform(
                            effective_fx,
                            local_t=local_t,
                            duration_sec=beat.duration_sec,
                            impact_offset_ratio=beat.impact_offset_ratio,
                            fps=fps,
                            width=width,
                            is_frozen=in_freeze,
                            freeze_elapsed_s=freeze_elapsed,
                        )
                        cur_focus = effective_focus
                        if clip_is_static and not in_freeze and effective_fx == "none":
                            u_cs = local_cf / max(1.0, float(clip_frames - 1))
                            ease_cs = 0.5 - 0.5 * math.cos(math.pi * u_cs)
                            scale_v, cur_focus = compute_static_micro_motion(
                                clip_static_idx, ease_cs
                            )
                        frame_img, projected_focus = compose_frame_with_camera(
                            cur_rgb,
                            width=width,
                            height=height,
                            frame_layout=style.frame_layout,
                            headline_bar=bank.headline_bar,
                            headline_y=bank.headline_y,
                            focus_xy=cur_focus,
                            scale=scale_v,
                            dx=dx,
                            dy=dy,
                            bg_overlay_rgb=bank.bg_overlay_rgb,
                            bezel_overlay=bank.bezel_overlay,
                        )
                        frame_img = _apply_vignette_and_flash(
                            frame_img,
                            bank.vignette,
                            bank.vignette_soft,
                            vignette_strength=vig_s,
                            flash_alpha=flash_a,
                        )
                        if in_freeze:
                            prog = (f_idx - freeze_start_idx) / max(1.0, float(freeze_count - 1))
                            drawn_freeze = draw_freeze_red_callout(
                                frame_img,
                                focus_xy=projected_focus,
                                callout_text=beat.callout_text,
                                progress=prog,
                                safe_zone=bank.safe_zone,
                                brand_dir=brand_dir,
                                custom_overlay=bank.custom_callout_overlay,
                                use_screen_blend=bank.callout_use_screen,
                            )
                            frame_img.close()
                            frame_img = drawn_freeze

                        global_t = (emitted_frames + f_idx) / float(fps)
                        last_clip_stage_rgb = _finalize_and_write_stage_frame(
                            frame_img,
                            bank=bank,
                            karaoke_phrases=karaoke_phrases,
                            global_t=global_t,
                            local_cf=local_cf,
                            dissolve_len=dissolve_len,
                            prev_stage_rgb=prev_stage_rgb,
                            enc_stdin=enc_proc.stdin,
                        )
                        beat_f_idx += 1
                finally:
                    if dec_proc.stdout is not None:
                        dec_proc.stdout.close()
                    if dec_proc.poll() is None:
                        dec_proc.kill()
                    dec_proc.wait()

                if last_clip_stage_rgb is not None:
                    prev_stage_rgb = last_clip_stage_rgb.copy()
                last_shot_key = shot_key

            emitted_frames += beat_frames

        enc_proc.stdin.close()
        stderr_out = (
            enc_proc.stderr.read().decode("utf-8", errors="replace") if enc_proc.stderr else ""
        )
        rc = enc_proc.wait()
        if rc != 0:
            raise RuntimeError(f"FFmpeg encode Viralls lỗi (mã {rc}): {stderr_out[-400:]}")
        tmp_out.replace(out)
        return out
    except Exception:
        if enc_proc.poll() is None:
            enc_proc.kill()
        enc_proc.wait()
        tmp_out.unlink(missing_ok=True)
        raise
