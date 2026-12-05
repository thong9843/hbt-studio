"""Bộ hiệu ứng 60fps bằng NumPy + Pillow (không dùng FFmpeg zoompan) cho Viralls."""

from __future__ import annotations

import logging
import math
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from hbt.config import BRAND_DIR
from hbt.pipeline.ffutil import ffmpeg_exe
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

RED_CALLOUT_HEX = (239, 68, 68)  # #EF4444
GOLD_ACCENT_HEX = (250, 204, 21)  # #FACC15
BRAND_DARK_HEX = (11, 13, 18)  # #0B0D12
BRAND_RED_HEX = (217, 35, 46)  # #D9232E
CROSS_DISSOLVE_S = 0.18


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


def build_headline_bar_rgba(
    headline_text: str,
    *,
    width: int,
    height: int,
) -> Image.Image | None:
    """Vẽ dải tiêu đề in hoa cho layout `headline_frame` nằm gọn trong Safe-Zone trên."""
    clean = (headline_text or "").strip().upper()
    if not clean:
        return None
    s = width / 1080.0
    safe_l, safe_t, safe_r, _ = compute_safe_zone(width, height)
    bar_h = max(84, int(round(148 * s)))
    bar = Image.new("RGBA", (width, bar_h), (24, 8, 11, 236))
    draw = ImageDraw.Draw(bar)

    # Đường viền đỏ thương hiệu ở đáy dải tiêu đề
    accent_h = max(3, int(round(5 * s)))
    draw.rectangle((0, bar_h - accent_h, width, bar_h), fill=(*BRAND_RED_HEX, 255))

    max_text_w = max(120, (safe_r - safe_l) - int(round(28 * s)))
    font, lines = _fit_font_and_wrap(
        clean,
        FONT_EXTRABOLD,
        max_width=max_text_w,
        start_size=max(20, int(round(46 * s))),
        min_size=max(14, int(round(26 * s))),
        max_lines=2,
    )
    line_heights = [draw.textbbox((0, 0), ln, font=font)[3] for ln in lines]
    gap = max(4, int(round(8 * s)))
    total_h = sum(line_heights) + gap * max(0, len(lines) - 1)
    y = max(4, (bar_h - accent_h - total_h) // 2)
    center_x = (safe_l + safe_r) // 2
    for ln, lh in zip(lines, line_heights, strict=True):
        tw = draw.textbbox((0, 0), ln, font=font)[2]
        x = max(safe_l + 6, center_x - tw // 2)
        draw.text((x, y), ln, font=font, fill=(255, 255, 255, 255))
        y += lh + gap
    _ = safe_t
    return bar


def build_smart_blur_headline_rgba(
    headline_text: str,
    *,
    width: int,
    height: int,
) -> Image.Image | None:
    """Vẽ hộp tiêu đề ngắn 1–2 dòng gọn trong Safe-Zone ngay trên video `smart_blur` 16:9."""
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
        max_width=max(120, box_w - int(round(76 * s))),
        start_size=max(16, int(round(34 * s))),
        min_size=max(13, int(round(22 * s))),
        max_lines=2,
    )
    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)
    line_boxes = [d0.textbbox((0, 0), ln, font=font) for ln in lines]
    probe.close()
    gap = max(4, int(round(8 * s)))
    text_h = sum(max(12, b[3] - b[1]) for b in line_boxes) + gap * max(0, len(lines) - 1)
    pad_y = max(10, int(round(16 * s)))
    box_h = min(max(64, int(round(126 * s))), text_h + pad_y * 2)

    card = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle(
        (0, 0, box_w - 1, box_h - 1),
        radius=max(10, int(round(16 * s))),
        fill=(11, 13, 18, 185),
        outline=(250, 204, 21, 95),
        width=max(1, int(round(2 * s))),
    )
    stripe_w = max(4, int(round(6 * s)))
    draw.rounded_rectangle(
        (0, 0, stripe_w, box_h - 1),
        radius=max(2, stripe_w // 2),
        fill=(*BRAND_RED_HEX, 235),
    )

    y = max(4, (box_h - text_h) // 2)
    for ln, lb in zip(lines, line_boxes, strict=True):
        tw = lb[2] - lb[0]
        lh = max(12, lb[3] - lb[1])
        tx = max(stripe_w + 10, (box_w - tw) // 2)
        ty = y - lb[1]
        draw.text((tx + 2, ty + 2), ln, font=font, fill=(0, 0, 0, 190))
        draw.text((tx, ty), ln, font=font, fill=(255, 255, 255, 252))
        y += lh + gap
    return card


def build_credit_badge_rgba(
    credit_label: str,
    *,
    width: int,
    max_width: int,
) -> Image.Image:
    """Vẽ huy hiệu nguồn `Credit: @...` gọn sắc nét đặt trong Safe-Zone."""
    s = width / 1080.0
    text = (credit_label or "Credit: @source").strip()
    font = load_cached_font(FONT_BOLD, max(13, int(round(25 * s))))
    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)
    box = d0.textbbox((0, 0), text, font=font)
    while box[2] - box[0] > max_width - int(round(42 * s)) and getattr(font, "size", 20) > 13:
        font = load_cached_font(FONT_BOLD, int(font.size) - 2)
        box = d0.textbbox((0, 0), text, font=font)
    probe.close()

    tw = max(12, box[2] - box[0])
    th = max(12, box[3] - box[1])
    pad_x = max(10, int(round(16 * s)))
    pad_y = max(6, int(round(9 * s)))
    dot_r = max(3, int(round(5 * s)))
    dot_gap = max(6, int(round(10 * s)))
    pill_w = min(max_width, pad_x * 2 + dot_r * 2 + dot_gap + tw)
    pill_h = th + pad_y * 2

    pill = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(pill)
    draw.rounded_rectangle(
        (0, 0, pill_w - 1, pill_h - 1),
        radius=pill_h // 2,
        fill=(11, 13, 18, 195),
        outline=(250, 204, 21, 180),
        width=max(1, int(round(2 * s))),
    )
    cx = pad_x + dot_r
    cy = pill_h // 2
    draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=(*GOLD_ACCENT_HEX, 255))
    draw.text(
        (cx + dot_r + dot_gap, pad_y - box[1]),
        text,
        font=font,
        fill=(255, 255, 255, 245),
    )
    return pill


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


def group_karaoke_phrases(words: Sequence[KaraokeWord]) -> list[KaraokePhrase]:
    """Gom các từ Karaoke thành cụm ngắn 3–6 từ vừa bề ngang Safe-Zone."""
    if not words:
        return []
    phrases: list[KaraokePhrase] = []
    cur: list[KaraokeWord] = []
    p_idx = 0

    for w in words:
        cur_chars = sum(len(x.text) + 1 for x in cur)
        if cur and (w.chunk_break or len(cur) >= 5 or cur_chars + len(w.text) > 26):
            phrases.append(
                KaraokePhrase(
                    phrase_idx=p_idx,
                    start_s=cur[0].start_s,
                    end_s=cur[-1].end_s,
                    words=tuple(cur),
                )
            )
            p_idx += 1
            cur = []
        cur.append(
            KaraokeWord(
                text=w.text,
                start_s=w.start_s,
                end_s=w.end_s,
                phrase_idx=p_idx,
                chunk_break=w.chunk_break,
            )
        )
    if cur:
        phrases.append(
            KaraokePhrase(
                phrase_idx=p_idx,
                start_s=cur[0].start_s,
                end_s=cur[-1].end_s,
                words=tuple(cur),
            )
        )
    return phrases


def _render_karaoke_pill(
    phrase: KaraokePhrase,
    active_idx: int,
    *,
    width: int,
    max_width: int,
) -> Image.Image:
    s = width / 1080.0
    font_size = max(18, int(round(42 * s)))
    font = load_cached_font(FONT_EXTRABOLD, font_size)
    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)
    full_text = " ".join(w.text for w in phrase.words)
    box = d0.textbbox((0, 0), full_text, font=font)
    while box[2] - box[0] > max_width - int(round(40 * s)) and getattr(font, "size", 24) > 16:
        font = load_cached_font(FONT_EXTRABOLD, int(font.size) - 2)
        box = d0.textbbox((0, 0), full_text, font=font)
    space_w = max(4, d0.textbbox((0, 0), " ", font=font)[2])
    word_boxes = [d0.textbbox((0, 0), w.text, font=font) for w in phrase.words]
    probe.close()

    total_text_w = sum(wb[2] - wb[0] for wb in word_boxes) + space_w * max(0, len(phrase.words) - 1)
    text_h = max((wb[3] - wb[1] for wb in word_boxes), default=24)
    pad_x = max(12, int(round(22 * s)))
    pad_y = max(8, int(round(13 * s)))
    pill_w = min(max_width, total_text_w + pad_x * 2)
    pill_h = text_h + pad_y * 2

    pill = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(pill)
    draw.rounded_rectangle(
        (0, 0, pill_w - 1, pill_h - 1),
        radius=max(10, int(round(18 * s))),
        fill=(11, 13, 18, 205),
        outline=(255, 255, 255, 45),
        width=1,
    )

    x = max(pad_x, (pill_w - total_text_w) // 2)
    min_top = min((wb[1] for wb in word_boxes), default=0)
    y = pad_y - min_top
    for idx, (word, wb) in enumerate(zip(phrase.words, word_boxes, strict=True)):
        color = (*GOLD_ACCENT_HEX, 255) if idx == active_idx else (255, 255, 255, 250)
        draw.text((x + 2, y + 2), word.text, font=font, fill=(0, 0, 0, 190))
        draw.text((x, y), word.text, font=font, fill=color)
        x += (wb[2] - wb[0]) + space_w
    return pill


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
    ) -> None:
        self.width = width
        self.height = height
        self.safe_zone = compute_safe_zone(width, height)
        safe_l, safe_t, safe_r, safe_b = self.safe_zone
        s = width / 1080.0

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
        is_landscape_blur = (
            style.frame_layout == "smart_blur" and src_aspect is not None and src_aspect > 1.25
        )
        self.smart_blur_headline: Image.Image | None = None
        self.smart_blur_headline_xy: tuple[int, int] = (safe_l, safe_t)
        if is_landscape_blur:
            _, stg_y, _, stg_h = compute_smart_blur_stage_rect(width, height, src_aspect or 1.777)
            self.smart_blur_headline = build_smart_blur_headline_rgba(
                style.headline_text, width=width, height=height
            )
            if self.smart_blur_headline is not None:
                hl_y = max(
                    safe_t + max(36, int(round(62 * s))),
                    stg_y - self.smart_blur_headline.height - max(12, int(round(22 * s))),
                )
                self.smart_blur_headline_xy = (safe_l, hl_y)
                badge_y = max(
                    safe_t + max(4, int(round(6 * s))),
                    hl_y - self.credit_badge.height - max(10, int(round(16 * s))),
                )
            else:
                badge_y = max(
                    safe_t + max(4, int(round(6 * s))),
                    stg_y - self.credit_badge.height - max(10, int(round(18 * s))),
                )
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
            karaoke_bottom_y = safe_b - max(18, int(round(28 * s)))

        self.credit_xy = (safe_l + max(4, int(round(8 * s))), badge_y)

        self.watermark = _load_brand_watermark_patch(width=width, brand_dir=brand_dir)
        self.watermark_xy = (
            (safe_r - self.watermark.width - max(6, int(round(8 * s))), badge_y)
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

    def get_karaoke_overlay(
        self,
        phrases: Sequence[KaraokePhrase],
        t_sec: float,
    ) -> tuple[Image.Image, tuple[int, int]] | None:
        active_phrase: KaraokePhrase | None = None
        for p in phrases:
            if p.start_s - 0.05 <= t_sec <= p.end_s + 0.08:
                active_phrase = p
                break
        if active_phrase is None:
            return None

        active_idx = 0
        for idx, w in enumerate(active_phrase.words):
            if t_sec >= w.start_s - 0.03:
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
) -> tuple[Image.Image, tuple[float, float]]:
    """Dựng 1 khung 9:16 kèm camera viewport trên ảnh nguồn + trả tọa độ `focus_xy` đã chiếu."""
    src_img = Image.fromarray(src_rgb, mode="RGB")
    sw, sh = src_img.size
    src_aspect = sw / max(1, sh)

    if frame_layout == "headline_frame":
        canvas = Image.new("RGB", (width, height), BRAND_DARK_HEX)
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

    # Nền mờ mượt nhẹ ấm ở kích thước nhỏ (O(1) RAM) trước khi upscale lên 1080x1920
    bg_small = src_img.resize((72, 128), Image.Resampling.BILINEAR)
    bg_blurred = bg_small.filter(ImageFilter.GaussianBlur(radius=6))
    bg_small.close()
    warm_tint = Image.new("RGB", (72, 128), (18, 15, 16))
    bg_toned = Image.blend(bg_blurred, warm_tint, 0.28)
    bg_blurred.close()
    warm_tint.close()
    canvas = bg_toned.resize((width, height), Image.Resampling.BILINEAR)
    bg_toned.close()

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
    draw = ImageDraw.Draw(canvas)
    border_pad = max(2, int(round(3 * (width / 1080.0))))
    draw.rectangle(
        (max(0, sx), max(0, sy - border_pad), width, min(height, sy + stg_h + border_pad)),
        fill=(12, 14, 20),
    )
    canvas.paste(fg, (sx, sy))
    fg.close()
    return canvas, proj_focus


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


def draw_freeze_red_callout(
    img: Image.Image,
    *,
    focus_xy: tuple[float, float],
    callout_text: str | None,
    progress: float,
    safe_zone: tuple[int, int, int, int],
) -> Image.Image:
    """Vẽ vòng khoanh đỏ `#EF4444` tại `focus_xy` (trơn không chữ khi `callout_text` rỗng)."""
    w, h = img.size
    s = w / 1080.0
    safe_l, safe_t, safe_r, safe_b = safe_zone
    out = img.convert("RGBA")
    draw = ImageDraw.Draw(out)

    cx = max(safe_l + 30, min(safe_r - 30, int(round(focus_xy[0] * w))))
    cy = max(safe_t + 30, min(safe_b - 30, int(round(focus_xy[1] * h))))

    ease = 1.0 - (1.0 - max(0.0, min(1.0, progress))) ** 3
    radius = int(round((88 - 20 * ease) * s))
    ring_w = max(3, int(round(8 * s)))

    # Vòng phát sáng dịu + vòng đỏ #EF4444 sắc nét
    draw.ellipse(
        (cx - radius - 4, cy - radius - 4, cx + radius + 4, cy + radius + 4),
        outline=(239, 68, 68, 120),
        width=ring_w + 4,
    )
    draw.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        outline=(*RED_CALLOUT_HEX, 255),
        width=ring_w,
    )

    clean_label = (callout_text or "").strip().upper()
    if clean_label:
        # Chỉ vẽ mũi tên & hộp chữ khi người dùng chủ động nhập nhãn callout
        arrow_above = cy - safe_t > safe_b - cy
        tip_y = (
            cy - radius - int(round(12 * s)) if arrow_above else cy + radius + int(round(12 * s))
        )
        tail_y = tip_y - int(round(88 * s)) if arrow_above else tip_y + int(round(88 * s))
        tail_y = max(safe_t + 42, min(safe_b - 42, tail_y))
        tip_x = cx
        tail_x = cx - int(round(46 * s)) if cx > (safe_l + safe_r) // 2 else cx + int(round(46 * s))
        tail_x = max(safe_l + 40, min(safe_r - 40, tail_x))

        draw.line([(tail_x, tail_y), (tip_x, tip_y)], fill=(*RED_CALLOUT_HEX, 255), width=ring_w)
        ang = math.atan2(tip_y - tail_y, tip_x - tail_x)
        head_len = max(12, int(round(24 * s)))
        p1 = (
            tip_x - head_len * math.cos(ang - 0.52),
            tip_y - head_len * math.sin(ang - 0.52),
        )
        p2 = (
            tip_x - head_len * math.cos(ang + 0.52),
            tip_y - head_len * math.sin(ang + 0.52),
        )
        draw.polygon([(tip_x, tip_y), p1, p2], fill=(*RED_CALLOUT_HEX, 255))

        font = load_cached_font(FONT_EXTRABOLD, max(16, int(round(36 * s))))
        tb = draw.textbbox((0, 0), clean_label, font=font)
        tw = tb[2] - tb[0]
        th = tb[3] - tb[1]
        px, py = max(10, int(round(18 * s))), max(6, int(round(10 * s)))
        box_w = min(safe_r - safe_l - 8, tw + px * 2)
        box_h = th + py * 2
        bx = max(safe_l + 4, min(safe_r - box_w - 4, tail_x - box_w // 2))
        by = (
            max(safe_t + 4, tail_y - box_h - int(round(10 * s)))
            if arrow_above
            else min(safe_b - box_h - 4, tail_y + int(round(10 * s)))
        )
        draw.rounded_rectangle(
            (bx, by, bx + box_w, by + box_h),
            radius=max(8, int(round(12 * s))),
            fill=(*RED_CALLOUT_HEX, 245),
            outline=(255, 255, 255, 230),
            width=max(1, int(round(2 * s))),
        )
        draw.text(
            (bx + (box_w - tw) // 2, by + py - tb[1]),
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
    )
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
    try:
        assert enc_proc.stdin is not None
        for beat in plan.beats:
            if emitted_frames >= target_total_frames:
                break
            cum_target = min(target_total_frames, int(round(beat.timeline_end * fps)))
            beat_frames = max(0, cum_target - emitted_frames)
            if beat_frames <= 0:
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
            effective_focus = (0.5, 0.5) if effective_fx == "none" else beat.focus_xy

            freeze_start_idx = -1
            freeze_count = 0
            if effective_fx == "freeze_red_callout" and beat.freeze_dur_s > 0.0:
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
                        frame_img, projected_focus = compose_frame_with_camera(
                            cur_rgb,
                            width=width,
                            height=height,
                            frame_layout=style.frame_layout,
                            headline_bar=bank.headline_bar,
                            headline_y=bank.headline_y,
                            focus_xy=effective_focus,
                            scale=scale_v,
                            dx=dx,
                            dy=dy,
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
                            )
                            frame_img.close()
                            frame_img = drawn_freeze

                        stage_arr = np.asarray(frame_img, dtype=np.uint8)
                        last_clip_stage_rgb = stage_arr
                        if (
                            dissolve_len > 0
                            and local_cf < dissolve_len
                            and prev_stage_rgb is not None
                        ):
                            u = (local_cf + 1) / float(dissolve_len + 1)
                            alpha = 0.5 - 0.5 * math.cos(math.pi * u)
                            mixed_arr = blend_cross_dissolve_rgb(prev_stage_rgb, stage_arr, alpha)
                            frame_img.close()
                            frame_img = Image.fromarray(mixed_arr, mode="RGB")

                        # Phủ Credit + Tiêu đề 3 tầng + Watermark + Karaoke trong Safe-Zone (0 mờ)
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

                        enc_proc.stdin.write(frame_img.tobytes())
                        frame_img.close()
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
