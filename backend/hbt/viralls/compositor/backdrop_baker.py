"""BackdropBaker — Pre-bake 1 LẦN DUY NHẤT toàn bộ lớp tĩnh ra 1 canvas RGB 1080×1920."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from hbt.config import BRAND_DIR
from hbt.shared.pillow_utils import load_cached_font
from hbt.shared.pipeline.watermark import resolve_watermark_logo
from hbt.viralls.compositor.layout_spec import LayoutSpec
from hbt.viralls.models import VirallsStyle

_FONTS_DIR = Path(__file__).resolve().parents[2] / "fonts"
FONT_BOLD = _FONTS_DIR / "BeVietnamPro-Bold.ttf"
FONT_EXTRABOLD = _FONTS_DIR / "BeVietnamPro-ExtraBold.ttf"

CRIMSON_HBT_HEX = (255, 77, 87)
CHAMPAGNE_GOLD_HEX = (246, 200, 95)
BRAND_DARK_HEX = (9, 11, 16)

_DRAMA_BG_RE = re.compile(
    r"(?i)(?:bóc phốt|lừa đảo|scandal|thảm họa|vụ án|tội phạm|bí ẩn|"
    r"kinh dị|tranh cãi|cảnh báo|drama|mystery|crime)"
)
_HIGHLIGHT_RE = re.compile(
    r"(\d|ferrari|lamborghini|bugatti|chiron|veyron|mistral|gt|w16|triệu|tỷ|km/h|usd|bí mật)",
    re.I,
)


@dataclass(frozen=True)
class BakedBackdrop:
    """Toàn bộ lớp tĩnh đã pre-bake sẵn cho vòng lặp 60fps (O(1) cấp phát mỗi khung)."""

    backdrop_rgb: np.ndarray
    stage_mask_u16: np.ndarray | None
    stage_inv_u16: np.ndarray | None
    wiki_badge_rgb_u16: np.ndarray
    wiki_badge_a_u16: np.ndarray
    wiki_badge_inv_u16: np.ndarray
    wiki_badge_xy: tuple[int, int]
    full_bleed_hud: tuple[np.ndarray, np.ndarray, np.ndarray, int, int] | None
    callout_reticle: Image.Image | None
    overlays_used: tuple[str, ...]


def _resolve_brand_asset(brand_dir: Path | None, name: str) -> Path | None:
    bdir = Path(brand_dir) if brand_dir is not None else BRAND_DIR
    for cand in (bdir / "viralls_overlays" / name, bdir / name):
        if cand.is_file():
            return cand
    return None


def _load_clean_bg(
    brand_dir: Path | None, name: str, w: int, h: int
) -> tuple[Image.Image, str | None]:
    p = _resolve_brand_asset(brand_dir, name)
    if p is None:
        img = Image.new("RGB", (w, h), BRAND_DARK_HEX)
        d = ImageDraw.Draw(img)
        for y in range(0, h, 4):
            alpha = int(14 * (1.0 - abs(y - h * 0.45) / (h * 0.55)))
            d.line(
                [(0, y), (w, y)],
                fill=(18 + max(0, alpha), 20 + max(0, alpha), 28 + max(0, alpha)),
                width=4,
            )
        return img, None
    with Image.open(p) as raw:
        rgb = raw.convert("RGB")
        # Cắt bỏ 12% góc dưới-phải để loại sạch watermark AI tĩnh
        cw, ch = int(round(rgb.width * 0.88)), int(round(rgb.height * 0.88))
        cropped = rgb.crop((0, 0, max(16, cw), max(16, ch)))
        rgb.close()
        scaled = cropped.resize((w, h), Image.Resampling.LANCZOS)
        cropped.close()
    return scaled, p.name


def _fit_font_and_wrap(
    text: str, font_path: Path, max_w: int, start_sz: int, min_sz: int, max_lines: int
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    probe = Image.new("RGBA", (16, 16))
    d = ImageDraw.Draw(probe)
    words = text.split()
    try:
        for sz in range(start_sz, min_sz - 1, -2):
            fnt = load_cached_font(font_path, sz)
            lines: list[str] = []
            cur = ""
            for w in words:
                cand = f"{cur} {w}".strip()
                if d.textbbox((0, 0), cand, font=fnt)[2] <= max_w or not cur:
                    cur = cand
                else:
                    lines.append(cur)
                    cur = w
            if cur:
                lines.append(cur)
            if len(lines) <= max_lines and all(
                d.textbbox((0, 0), ln, font=fnt)[2] <= max_w for ln in lines
            ):
                return fnt, lines
        fnt = load_cached_font(font_path, min_sz)
        lines = []
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip()
            if d.textbbox((0, 0), cand, font=fnt)[2] <= max_w or not cur:
                cur = cand
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return fnt, lines[:max_lines]
    finally:
        probe.close()


def _draw_centered_headline(canvas: Image.Image, headline_text: str, layout: LayoutSpec) -> None:
    clean = " ".join((headline_text or "").split()).strip().upper()
    if not clean or not layout.has_headline:
        return
    s = layout.width / 1080.0
    font, lines = _fit_font_and_wrap(
        clean,
        FONT_EXTRABOLD,
        max_w=layout.text_max_w - int(round(20 * s)),
        start_sz=max(18, int(round(44 * s))),
        min_sz=max(14, int(round(26 * s))),
        max_lines=2,
    )
    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)
    boxes = [d0.textbbox((0, 0), ln, font=font) for ln in lines]
    sp_w = max(5, d0.textbbox((0, 0), " ", font=font)[2])
    probe.close()

    gap = max(6, int(round(10 * s)))
    draw = ImageDraw.Draw(canvas)
    y = layout.headline_y
    for ln, lb in zip(lines, boxes, strict=True):
        toks = ln.split()
        t_boxes = [draw.textbbox((0, 0), t, font=font) for t in toks]
        tot_w = sum(tb[2] - tb[0] for tb in t_boxes) + sp_w * max(0, len(toks) - 1)
        x = layout.headline_center_x - tot_w // 2
        ty = y - lb[1]
        for tok, tb in zip(toks, t_boxes, strict=True):
            is_hi = bool(_HIGHLIGHT_RE.search(tok))
            color = (*CHAMPAGNE_GOLD_HEX, 255) if is_hi else (255, 255, 255, 255)
            draw.text((x + 2, ty + 3), tok, font=font, fill=(0, 0, 0, 200))
            draw.text((x, ty), tok, font=font, fill=color)
            x += (tb[2] - tb[0]) + sp_w
        y += max(14, lb[3] - lb[1]) + gap

    bar_w = max(36, int(round(76 * s)))
    bar_h = max(3, int(round(3 * s)))
    bx0 = layout.headline_center_x - bar_w // 2
    by0 = y - gap + max(8, int(round(12 * s)))
    draw.rounded_rectangle(
        (bx0, by0, bx0 + bar_w, by0 + bar_h), radius=2, fill=(*CRIMSON_HBT_HEX, 230)
    )
    glint = max(12, bar_w // 3)
    draw.rounded_rectangle(
        (
            layout.headline_center_x - glint // 2,
            by0,
            layout.headline_center_x + glint // 2,
            by0 + bar_h,
        ),
        radius=2,
        fill=(*CHAMPAGNE_GOLD_HEX, 245),
    )


def _draw_centered_credit(canvas: Image.Image, credit_label: str, layout: LayoutSpec) -> None:
    raw = re.sub(
        r"^(?:credit|nguồn)\s*:\s*", "", (credit_label or "@source").strip(), flags=re.I
    ).strip()
    text = f"NGUỒN: {raw.upper()}" if raw else "NGUỒN: @SOURCE"
    s = layout.width / 1080.0
    font = load_cached_font(FONT_BOLD, max(11, int(round(20 * s))))
    d = ImageDraw.Draw(canvas)
    bx = d.textbbox((0, 0), text, font=font)
    tw, th = bx[2] - bx[0], bx[3] - bx[1]
    pad_x, pad_y = max(10, int(round(14 * s))), max(4, int(round(6 * s)))
    bw = min(layout.text_max_w, tw + pad_x * 2)
    bh = th + pad_y * 2
    x0 = layout.credit_center_x - bw // 2
    y0 = layout.credit_y
    d.rounded_rectangle(
        (x0, y0, x0 + bw, y0 + bh),
        radius=bh // 2,
        fill=(9, 11, 16, 165),
        outline=(255, 255, 255, 50),
        width=1,
    )
    tx = layout.credit_center_x - min(tw, bw - pad_x * 2) // 2
    d.text((tx, y0 + pad_y - bx[1]), text, font=font, fill=(228, 232, 240, 235))


def _paste_logo(canvas: Image.Image, brand_dir: Path | None, layout: LayoutSpec) -> None:
    logo_path = resolve_watermark_logo(brand_dir or BRAND_DIR)
    if logo_path is None or not logo_path.is_file():
        return
    s = layout.width / 1080.0
    target_w = max(36, int(round(78 * s)))
    with Image.open(logo_path) as raw:
        rgba = raw.convert("RGBA")
        th = max(16, int(round(rgba.height * (target_w / max(1, rgba.width)))))
        resized = rgba.resize((target_w, th), Image.Resampling.LANCZOS)
        rgba.close()
        r, g, b, a = resized.split()
        resized = Image.merge("RGBA", (r, g, b, a.point(lambda p: int(p * 0.72))))
        for ch in (r, g, b, a):
            ch.close()
        lx = layout.watermark_right_x - target_w - max(6, int(round(8 * s)))
        canvas.alpha_composite(resized, dest=(lx, layout.watermark_y))
        resized.close()


def _build_wiki_badge(
    layout: LayoutSpec,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int]]:
    s = layout.width / 1080.0
    font = load_cached_font(FONT_BOLD, max(10, int(round(18 * s))))
    txt = "Tư liệu · Wikimedia"
    probe = Image.new("RGBA", (16, 16))
    bx = ImageDraw.Draw(probe).textbbox((0, 0), txt, font=font)
    probe.close()
    px, py = max(6, int(round(10 * s))), max(3, int(round(4 * s)))
    bw, bh = (bx[2] - bx[0]) + px * 2, (bx[3] - bx[1]) + py * 2
    img = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        (0, 0, bw - 1, bh - 1),
        radius=max(6, int(round(10 * s))),
        fill=(9, 11, 16, 160),
        outline=(255, 255, 255, 50),
        width=1,
    )
    d.text((px, py - bx[1]), txt, font=font, fill=(255, 255, 255, 220))
    arr = np.asarray(img, dtype=np.uint16)
    img.close()
    rgb_u16 = arr[:, :, :3]
    a_u16 = (arr[:, :, 3:4] * 256) // 255
    inv_u16 = 256 - a_u16
    sx, sy, sw, sh = layout.stage_rect
    pad = layout.wikimedia_badge_margin
    if layout.is_full_bleed:
        xy = (layout.text_right - bw - pad, layout.safe_bottom - bh - pad)
    else:
        xy = (sx + sw - bw - pad, sy + sh - bh - pad)
    return rgb_u16, a_u16, inv_u16, xy


def bake_static_backdrop(
    style: VirallsStyle,
    layout: LayoutSpec,
    *,
    brand_dir: Path | None = None,
    topic_text: str = "",
) -> BakedBackdrop:
    """Pre-bake 1 lần duy nhất toàn bộ lớp tĩnh: BG + shadow + bezel + credit + headline + logo."""
    overlays_used: list[str] = []
    hay = f"{topic_text} {style.headline_text} {style.music_mood} {style.narrative_tone}"
    bg_name = "bg_drama_crimson.png" if _DRAMA_BG_RE.search(hay) else "bg_luxury_obsidian.png"
    bg_rgb_img, bg_lbl = _load_clean_bg(brand_dir, bg_name, layout.width, layout.height)
    if bg_lbl:
        overlays_used.append(bg_lbl)

    canvas = bg_rgb_img.convert("RGBA")
    bg_rgb_img.close()

    stage_mask_u16: np.ndarray | None = None
    stage_inv_u16: np.ndarray | None = None
    if not layout.is_full_bleed:
        sx, sy, sw, sh = layout.stage_rect
        rad = layout.stage_radius
        pad = max(14, int(round(24 * (layout.width / 1080.0))))
        sh_img = Image.new("RGBA", (sw + pad * 2, sh + pad * 2), (0, 0, 0, 0))
        ImageDraw.Draw(sh_img).rounded_rectangle(
            (pad, pad + 6, pad + sw - 1, pad + sh + 5), radius=rad, fill=(0, 0, 0, 155)
        )
        sh_blur = sh_img.filter(ImageFilter.GaussianBlur(radius=max(6, pad // 2)))
        sh_img.close()
        canvas.alpha_composite(sh_blur, dest=(sx - pad, sy - pad))
        sh_blur.close()

        bz_path = _resolve_brand_asset(brand_dir, "frame_bezel_16x9.png")
        if bz_path is not None:
            overlays_used.append(bz_path.name)
            rim_d = ImageDraw.Draw(canvas)
            rim_d.rounded_rectangle(
                (sx - 2, sy - 2, sx + sw + 1, sy + sh + 1),
                radius=rad + 2,
                outline=(*CHAMPAGNE_GOLD_HEX, 110),
                width=2,
            )

        mask_im = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(mask_im).rounded_rectangle((0, 0, sw - 1, sh - 1), radius=rad, fill=255)
        m_arr = (np.asarray(mask_im, dtype=np.uint16)[:, :, None] * 256) // 255
        mask_im.close()
        stage_mask_u16 = m_arr
        stage_inv_u16 = 256 - m_arr

    _draw_centered_credit(canvas, style.credit_label, layout)
    _draw_centered_headline(canvas, style.headline_text, layout)
    _paste_logo(canvas, brand_dir, layout)

    full_bleed_hud: tuple[np.ndarray, np.ndarray, np.ndarray, int, int] | None = None
    if layout.is_full_bleed:
        hud = Image.new("RGBA", (layout.width, layout.height), (0, 0, 0, 0))
        _draw_centered_credit(hud, style.credit_label, layout)
        _paste_logo(hud, brand_dir, layout)
        y_lo = max(0, layout.safe_top - 8)
        y_hi = min(
            layout.height, layout.safe_top + max(96, int(round(110 * (layout.height / 1920.0))))
        )
        crop_hud = hud.crop((0, y_lo, layout.width, y_hi))
        hud.close()
        h_arr = np.asarray(crop_hud, dtype=np.uint16)
        crop_hud.close()
        h_a = (h_arr[:, :, 3:4] * 256) // 255
        full_bleed_hud = (h_arr[:, :, :3], h_a, 256 - h_a, y_lo, y_hi)

    callout_img: Image.Image | None = None
    ret_path = _resolve_brand_asset(brand_dir, "callout_reticle.png")
    if ret_path is not None:
        overlays_used.append(ret_path.name)
        with Image.open(ret_path) as rim:
            callout_img = rim.convert("RGBA")

    rgb_final = np.asarray(canvas.convert("RGB"), dtype=np.uint8).copy()
    canvas.close()
    wb_rgb, wb_a, wb_inv, wb_xy = _build_wiki_badge(layout)
    return BakedBackdrop(
        backdrop_rgb=rgb_final,
        stage_mask_u16=stage_mask_u16,
        stage_inv_u16=stage_inv_u16,
        wiki_badge_rgb_u16=wb_rgb,
        wiki_badge_a_u16=wb_a,
        wiki_badge_inv_u16=wb_inv,
        wiki_badge_xy=wb_xy,
        full_bleed_hud=full_bleed_hud,
        callout_reticle=callout_img,
        overlays_used=tuple(dict.fromkeys(overlays_used)),
    )
