"""Vẽ giao diện chat phẳng chuẩn iOS (Messenger & Instagram DM) bằng Pillow 60fps + Bubble Cache."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageColor, ImageDraw, ImageFont

from hbt.chatting.models import Character, Message
from hbt.chatting.sources import format_scene_transition, is_scene_transition
from hbt.chatting.themes.base import ChatTheme
from hbt.pipeline.ffutil import probe
from hbt.shared.pillow_utils import LayerCache, load_cached_font

MEDIA_MAX_WIDTH = 520
MEDIA_MAX_HEIGHT = 480
MEDIA_CORNER_RADIUS = 20

FONTS_DIR = Path(__file__).resolve().parents[1] / "fonts"
FONT_REGULAR = FONTS_DIR / "BeVietnamPro-Medium.ttf"
FONT_BOLD = FONTS_DIR / "BeVietnamPro-Bold.ttf"

FONT_EMOJI_CANDIDATES = [
    Path("C:/Windows/Fonts/seguiemj.ttf"),
    Path("C:/Windows/Fonts/Segoe UI Emoji.ttf"),
    Path("/System/Library/Fonts/Apple Color Emoji.ttc"),
    Path("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"),
]
_RESOLVED_EMOJI_FONT_PATH: Path | None = next(
    (p for p in FONT_EMOJI_CANDIDATES if p.is_file()),
    None,
)

EMOJI_REGEX = re.compile(
    r"(\u00a9|\u00ae|[\u2000-\u3300]|\ud83c[\ud000-\udfff]|\ud83d[\ud000-\udfff]|\ud83e[\ud000-\udfff]|[\U00010000-\U0010ffff])"
    r"(?:[\ufe00-\ufe0f]|[\U0001F3FB-\U0001F3FF]|\u200d(?:\u00a9|\u00ae|[\u2000-\u3300]|\ud83c[\ud000-\udfff]|\ud83d[\ud000-\udfff]|\ud83e[\ud000-\udfff]|[\U00010000-\U0010ffff])(?:[\ufe00-\ufe0f]|[\U0001F3FB-\U0001F3FF])?)*",
    re.UNICODE,
)

CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920
MEME_SAFE_BOTTOM = 1640


def _apply_opacity(img: Image.Image, opacity: float) -> Image.Image:
    """Nhân kênh alpha theo `opacity` [0..1] mà không làm thay đổi màu RGB."""
    op = max(0.0, min(1.0, float(opacity)))
    if op >= 0.999:
        return img
    out = img.copy()
    r, g, b, a = out.split()
    a = a.point(lambda v: int(round(v * op)))
    out.putalpha(a)
    return out


def compute_meme_rect(
    card_bottom_y: int,
    src_w: int,
    src_h: int,
    *,
    safe_bottom: int = MEME_SAFE_BOTTOM,
    canvas_w: int = CANVAS_WIDTH,
    canvas_h: int = CANVAS_HEIGHT,
) -> tuple[int, int, int, int]:
    """Định vị meme nằm hẳn dưới `card_bottom_y` (trên vùng nền gameplay), không đè chữ."""
    aspect = max(0.3, min(3.5, float(src_w) / max(1.0, float(src_h))))
    y_top = card_bottom_y + 24
    avail_h = safe_bottom - y_top

    if avail_h >= 320:
        max_h = min(520, avail_h)
        max_w = 720
        fit_h = min(max_h, int(round(max_w / aspect)))
        fit_w = int(round(fit_h * aspect))
        if fit_w > max_w:
            fit_w = max_w
            fit_h = int(round(fit_w / aspect))
        mw = max(120, (fit_w // 2) * 2)
        mh = max(120, (fit_h // 2) * 2)
        mx = (canvas_w - mw) // 2
        my = y_top + max(0, (avail_h - mh) // 2)
        return mx, my, mw, mh

    # Khung chat cao: thu gọn meme và đặt sát phía dưới mép khung chat, không đè tin nhắn
    y_start = min(canvas_h - 220, card_bottom_y + 12)
    avail_low = max(180, min(340, canvas_h - y_start - 36))
    max_w = 540
    fit_h = min(avail_low, int(round(max_w / aspect)))
    fit_w = int(round(fit_h * aspect))
    if fit_w > max_w:
        fit_w = max_w
        fit_h = int(round(fit_w / aspect))
    mw = max(120, (fit_w // 2) * 2)
    mh = max(120, (fit_h // 2) * 2)
    mx = (canvas_w - mw) // 2
    my = max(card_bottom_y + 8, min(canvas_h - mh - 24, y_start))
    return mx, my, mw, mh


def get_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Lấy font chữ từ cache LRU dùng chung (`shared/pillow_utils`), không mở lại TTF."""
    font_path = FONT_BOLD if bold else FONT_REGULAR
    return load_cached_font(font_path, size)


def get_emoji_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont | None:
    """Lấy font emoji hệ thống từ cache LRU dùng chung."""
    if _RESOLVED_EMOJI_FONT_PATH is None:
        return None
    return load_cached_font(_RESOLVED_EMOJI_FONT_PATH, size)


def segment_text_and_emojis(text: str) -> list[tuple[str, bool]]:
    """Tách câu thành các phân đoạn văn bản thường và emoji Unicode."""
    pos = 0
    segments = []
    for m in EMOJI_REGEX.finditer(text):
        start, end = m.span()
        if start > pos:
            segments.append((text[pos:start], False))
        segments.append((m.group(0), True))
        pos = end
    if pos < len(text):
        segments.append((text[pos:], False))
    return segments


def measure_line_width(
    text: str,
    font_text: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    font_emoji: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None,
) -> int:
    """Đo chính xác chiều rộng dòng chữ có chứa emoji."""
    total_w = 0
    for seg, is_emoji in segment_text_and_emojis(text):
        if is_emoji and font_emoji:
            bbox = font_emoji.getbbox(seg)
            w = bbox[2] - bbox[0]
            e_sz = getattr(font_emoji, "size", 32)
            total_w += max(w, int(e_sz * 1.05))
        else:
            bbox = font_text.getbbox(seg)
            total_w += bbox[2] - bbox[0]
    return total_w


def wrap_text(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    font_emoji: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None,
) -> list[str]:
    """Chia văn bản thành các dòng không vượt quá max_width, tính đúng chiều rộng emoji."""
    words = text.split()
    if not words:
        return [""]

    lines: list[str] = []
    current_line = words[0]

    for w in words[1:]:
        test_line = f"{current_line} {w}"
        line_w = measure_line_width(test_line, font, font_emoji)
        if line_w <= max_width:
            current_line = test_line
        else:
            lines.append(current_line)
            current_line = w
    lines.append(current_line)
    return lines


def draw_text_with_emoji(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font_text: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    font_emoji: ImageFont.FreeTypeFont | ImageFont.ImageFont | None,
    fill: Any,
) -> int:
    """Vẽ từng đoạn văn bản kết hợp Segoe UI Emoji với embedded_color=True để emoji sắc nét."""
    x, y = xy
    cur_x = x
    for seg, is_emoji in segment_text_and_emojis(text):
        if is_emoji and font_emoji:
            bbox = font_emoji.getbbox(seg)
            e_sz = getattr(font_emoji, "size", 32)
            w = max(bbox[2] - bbox[0], int(e_sz * 1.05))
            try:
                draw.text((cur_x, y), seg, font=font_emoji, fill=fill, embedded_color=True)
            except Exception:
                draw.text((cur_x, y), seg, font=font_text, fill=fill)
            cur_x += w
        else:
            bbox = font_text.getbbox(seg)
            w = bbox[2] - bbox[0]
            draw.text((cur_x, y), seg, font=font_text, fill=fill)
            cur_x += w
    return cur_x - x


def draw_rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    """Tạo mask hình chữ nhật bo góc 8-bit alpha (2x SSAA khử răng cưa)."""
    w, h = max(1, size[0]), max(1, size[1])
    ss = 2
    hi = Image.new("L", (w * ss, h * ss), 0)
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle([(0, 0), (w * ss - 1, h * ss - 1)], radius=radius * ss, fill=255)
    out = hi.resize((w, h), Image.Resampling.LANCZOS)
    hi.close()
    return out


def _make_asymmetric_mask(
    w: int,
    h: int,
    radii: tuple[int, int, int, int],
    ss: int = 2,
) -> Image.Image:
    """Tạo mask bo góc bất đối xứng 2x SSAA mịn sắc nét cho bong bóng chat iOS."""
    w = max(1, w)
    h = max(1, h)
    r_tl, r_tr, r_br, r_bl = radii
    max_r = min(w // 2, h // 2)
    r_tl = max(0, min(r_tl, max_r)) * ss
    r_tr = max(0, min(r_tr, max_r)) * ss
    r_br = max(0, min(r_br, max_r)) * ss
    r_bl = max(0, min(r_bl, max_r)) * ss

    sw, sh = w * ss, h * ss
    hi = Image.new("L", (sw, sh), 255)
    md = ImageDraw.Draw(hi)
    if r_tl > 0:
        md.rectangle([0, 0, r_tl, r_tl], fill=0)
        md.pieslice([0, 0, r_tl * 2, r_tl * 2], 180, 270, fill=255)
    if r_tr > 0:
        md.rectangle([sw - r_tr, 0, sw, r_tr], fill=0)
        md.pieslice([sw - r_tr * 2, 0, sw, r_tr * 2], 270, 360, fill=255)
    if r_br > 0:
        md.rectangle([sw - r_br, sh - r_br, sw, sh], fill=0)
        md.pieslice([sw - r_br * 2, sh - r_br * 2, sw, sh], 0, 90, fill=255)
    if r_bl > 0:
        md.rectangle([0, sh - r_bl, r_bl, sh], fill=0)
        md.pieslice([0, sh - r_bl * 2, r_bl * 2, sh], 90, 180, fill=255)

    mask = hi.resize((w, h), Image.Resampling.LANCZOS)
    hi.close()
    return mask


def _lerp_color(stops: list[tuple[int, int, int]], t: float) -> tuple[int, int, int, int]:
    """Nội suy tuyến tính RGB qua các điểm dừng gradient."""
    tc = max(0.0, min(1.0, t))
    if len(stops) == 1:
        return (*stops[0], 255)
    pos = tc * (len(stops) - 1)
    idx = min(len(stops) - 2, int(pos))
    frac = pos - idx
    c0, c1 = stops[idx], stops[idx + 1]
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * frac)),
        int(round(c0[1] + (c1[1] - c0[1]) * frac)),
        int(round(c0[2] + (c1[2] - c0[2]) * frac)),
        255,
    )


def _make_diagonal_gradient(w: int, h: int, colors: tuple[str, ...]) -> Image.Image:
    """Tạo ảnh nền gradient chéo mịn (dùng cho bong bóng Instagram DM iOS)."""
    stops = [ImageColor.getrgb(c) for c in colors]
    gw, gh = 16, 16
    grid = Image.new("RGBA", (gw, gh))
    pixels: list[tuple[int, int, int, int]] = []
    denom = float((gw - 1) + (gh - 1)) or 1.0
    for yy in range(gh):
        for xx in range(gw):
            # Gradient từ góc trên-trái/trên xuống góc dưới-phải giống IG DM iOS
            t = (0.35 * xx + 0.65 * yy) / (0.35 * (gw - 1) + 0.65 * (gh - 1) or denom)
            pixels.append(_lerp_color(stops, t))
    grid.putdata(pixels)
    out = grid.resize((max(1, w), max(1, h)), Image.Resampling.BILINEAR)
    grid.close()
    return out


def draw_asymmetric_rounded_rect(
    img: Image.Image,
    box: tuple[int, int, int, int],
    radii: tuple[int, int, int, int],  # (r_top_left, r_top_right, r_bottom_right, r_bottom_left)
    fill: str | tuple[int, ...],
    *,
    gradient_colors: tuple[str, ...] | None = None,
    border_color: str | None = None,
) -> None:
    """Vẽ bong bóng bo góc bất đối xứng phẳng (hỗ trợ gradient IG DM và viền mảnh 1px)."""
    x0, y0, x1, y1 = box
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    mask = _make_asymmetric_mask(w, h, radii, ss=2)

    if gradient_colors and len(gradient_colors) >= 2:
        fill_layer = _make_diagonal_gradient(w, h, gradient_colors)
    else:
        fill_layer = Image.new("RGBA", (w, h), fill)

    if border_color and w > 6 and h > 6:
        inner_radii = tuple(max(0, r - 2) for r in radii)
        inner_mask = _make_asymmetric_mask(w - 4, h - 4, inner_radii, ss=2)  # type: ignore[arg-type]
        border_ring = Image.new("RGBA", (w, h), border_color)
        inner_fill = fill_layer.crop((2, 2, w - 2, h - 2))
        border_ring.paste(inner_fill, (2, 2), inner_mask)
        inner_fill.close()
        inner_mask.close()
        fill_layer.close()
        fill_layer = border_ring

    img.paste(fill_layer, (x0, y0), mask)
    fill_layer.close()
    mask.close()


GROUP_CHAR_COLORS: list[tuple[str, tuple[int, int, int, int]]] = [
    ("#0084FF", (0, 132, 255, 255)),  # Xanh dương
    ("#E67E22", (230, 126, 34, 255)),  # Cam
    ("#22A55B", (34, 165, 91, 255)),  # Xanh lá
    ("#D946EF", (217, 70, 239, 255)),  # Tím hồng
    ("#E11D48", (225, 29, 72, 255)),  # Đỏ hồng
    ("#0EA5E9", (14, 165, 233, 255)),  # Xanh ngọc
]


def make_circular_avatar(
    avatar_img: Image.Image | None,
    char: Character,
    size: int,
    bg_color_override: tuple[int, int, int, int] | None = None,
) -> Image.Image:
    """Tạo avatar hình tròn. Nếu không có ảnh, vẽ vòng tròn màu phân biệt kèm chữ cái đầu."""
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    if avatar_img is not None:
        resized = avatar_img.resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")
        mask = Image.new("L", (size * 2, size * 2), 0)
        mask_draw = ImageDraw.Draw(mask)
        mask_draw.ellipse((0, 0, size * 2 - 1, size * 2 - 1), fill=255)
        mask_aa = mask.resize((size, size), Image.Resampling.LANCZOS)
        mask.close()
        canvas.paste(resized, (0, 0), mask_aa)
        resized.close()
        mask_aa.close()
    else:
        if bg_color_override is not None:
            bg_col = bg_color_override
        else:
            color_hash = sum(ord(c) for c in char.name) % len(GROUP_CHAR_COLORS)
            bg_col = GROUP_CHAR_COLORS[color_hash][1]
        draw.ellipse((0, 0, size - 1, size - 1), fill=bg_col)
        initial = (char.name[0] if char.name else "U").upper()
        font = get_font(int(size * 0.5), bold=True)
        bbox = font.getbbox(initial)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.text(
            ((size - tw) // 2 - bbox[0], (size - th) // 2 - bbox[1]),
            initial,
            fill="#FFFFFF",
            font=font,
        )

    return canvas


@dataclass(frozen=True)
class _LayoutItem:
    kind: str  # "time" | "transition" | "message"
    y_top: int
    height: int
    label: str = ""
    msg_idx: int = -1
    bubble_y: int = 0
    bubble_w: int = 0
    bubble_h: int = 0
    lines: tuple[str, ...] = ()
    is_right: bool = False
    same_prev: bool = False
    same_next: bool = False
    show_sender_name: bool = False
    radii: tuple[int, int, int, int] = (34, 34, 34, 34)


class ChatFrameRenderer:
    def __init__(
        self,
        theme: ChatTheme,
        characters: list[Character],
        avatar_images: dict[str, Image.Image] | None = None,
        project_dir: Path | None = None,
    ):
        self.theme = theme
        self.characters = {c.id: c for c in characters}
        self.avatar_images = avatar_images or {}
        self.project_dir = project_dir
        self._media_size_cache: dict[str, tuple[int, int] | None] = {}
        self._measure_cache: dict[
            tuple[str, str | None, str | None], tuple[int, int, list[str]]
        ] = {}
        self._bubble_cache = LayerCache(max_mb=12.0)
        self._avatar_cache = LayerCache(max_mb=4.0)
        self._card_mask_cache = LayerCache(max_mb=2.0)
        self._media_mask_cache = LayerCache(max_mb=1.0)
        self._static_header: Image.Image | None = None
        self._static_header_key: str | None = None
        self._static_footer: Image.Image | None = None

        self.font_msg = get_font(theme.font_size)
        self.font_emoji = get_emoji_font(int(theme.font_size * 0.95))
        self.font_header_title = get_font(34, bold=True)
        self.font_header_status = get_font(24)
        self.font_seen = get_font(22)
        self.font_sender_name = get_font(22, bold=True)
        self.font_input = get_font(26)

        # Gán màu phân biệt cho từng thành viên trong Group Chat
        self.left_chars = [c for c in characters if c.side == "left"]
        self.is_group = len(self.left_chars) > 1
        self.char_colors: dict[str, tuple[str, tuple[int, int, int, int]]] = {}
        for idx, c in enumerate(self.left_chars):
            self.char_colors[c.id] = GROUP_CHAR_COLORS[idx % len(GROUP_CHAR_COLORS)]

    def close(self) -> None:
        """Giải phóng toàn bộ Pillow cache ảnh khi kết thúc render."""
        self._bubble_cache.close()
        self._avatar_cache.close()
        self._card_mask_cache.close()
        self._media_mask_cache.close()
        if self._static_header is not None:
            try:
                self._static_header.close()
            except Exception:
                pass
            self._static_header = None
            self._static_header_key = None
        if self._static_footer is not None:
            try:
                self._static_footer.close()
            except Exception:
                pass
            self._static_footer = None

    def cache_stats(self) -> dict[str, Any]:
        """Thống kê Bubble Cache (hits, misses, hit_rate, entries, current_bytes)."""
        return self._bubble_cache.stats()

    def get_char_color(self, char_id: str) -> tuple[str, tuple[int, int, int, int]]:
        if char_id in self.char_colors:
            return self.char_colors[char_id]
        return GROUP_CHAR_COLORS[0]

    def _resolve_media_path(self, msg: Message) -> Path | None:
        mtype = getattr(msg, "media_type", None)
        mpath_raw = getattr(msg, "media_path", None)
        if mtype not in ("image", "video") or not mpath_raw:
            return None
        p = Path(mpath_raw)
        if not p.is_absolute():
            if self.project_dir is None:
                return None
            p = self.project_dir / p
        return p if p.is_file() else None

    def resolve_message_media_size(self, msg: Message) -> tuple[int, int] | None:
        """Tính kích thước (w, h) của media đính kèm (rộng <= 520px, giữ tỷ lệ)."""
        mtype = getattr(msg, "media_type", None)
        mpath = self._resolve_media_path(msg)
        if mpath is None or mtype not in ("image", "video"):
            return None
        cache_key = f"{mtype}:{mpath}"
        if cache_key in self._media_size_cache:
            return self._media_size_cache[cache_key]

        iw, ih = 520, 292
        if mtype == "image" or mpath.suffix.lower() in {".gif", ".webp"}:
            try:
                with Image.open(mpath) as im:
                    iw, ih = im.size
            except Exception:
                self._media_size_cache[cache_key] = None
                return None
        else:
            try:
                info = probe(mpath)
                vs = next(
                    (s for s in info.get("streams", []) if s.get("codec_type") == "video"),
                    None,
                )
                if vs and int(vs.get("width", 0)) > 0 and int(vs.get("height", 0)) > 0:
                    iw, ih = int(vs["width"]), int(vs["height"])
            except Exception:
                iw, ih = 520, 292

        max_w = min(MEDIA_MAX_WIDTH, self.theme.bubble_max_width - 32)
        scale = min(max_w / max(1, iw), MEDIA_MAX_HEIGHT / max(1, ih), 1.0)
        disp_w = max(80, int(round(iw * scale)))
        disp_h = max(80, int(round(ih * scale)))
        if mtype == "video":
            disp_w = max(80, (disp_w // 2) * 2)
            disp_h = max(80, (disp_h // 2) * 2)
        res = (disp_w, disp_h)
        self._media_size_cache[cache_key] = res
        return res

    def measure_message(self, msg: Message) -> tuple[int, int, list[str]]:
        """Tính (chiều rộng, chiều cao, các dòng chữ) có cache để không đo lại nhiều lần."""
        raw_text = (getattr(msg, "display_text", None) or msg.text).strip()
        mtype = getattr(msg, "media_type", None)
        mpath = getattr(msg, "media_path", None)
        mkey = (raw_text, mtype, mpath)
        cached = self._measure_cache.get(mkey)
        if cached is not None:
            return cached

        lines = (
            wrap_text(raw_text, self.font_msg, self.theme.bubble_max_width - 48, self.font_emoji)
            if raw_text
            else []
        )
        max_line_w = 0
        for line in lines:
            line_w = measure_line_width(line, self.font_msg, self.font_emoji)
            if line_w > max_line_w:
                max_line_w = line_w

        media_size = self.resolve_message_media_size(msg)
        line_h = self.theme.line_spacing
        if media_size is not None:
            mw, mh = media_size
            bubble_w = max(100, max_line_w + 48, mw + 32)
            if lines:
                bubble_h = 16 + len(lines) * line_h + 12 + mh + 16
            else:
                bubble_h = 16 + mh + 16
        else:
            bubble_w = max(100, max_line_w + 48)
            bubble_h = max(1, len(lines)) * line_h + 32

        res = (bubble_w, bubble_h, lines)
        self._measure_cache[mkey] = res
        return res

    def _get_cached_avatar(
        self,
        char: Character,
        size: int,
        bg_color_override: tuple[int, int, int, int] | None = None,
    ) -> Image.Image:
        key = f"av:{char.id}:{size}:{bg_color_override}"
        return self._avatar_cache.get_or_bake(
            key,
            lambda: make_circular_avatar(
                self.avatar_images.get(char.id), char, size, bg_color_override
            ),
        )

    def _get_card_mask(self, width: int, height: int) -> Image.Image:
        return self._card_mask_cache.get_or_bake(
            f"cm:{width}x{height}",
            lambda: draw_rounded_mask((width, height), self.theme.corner_radius),
        )

    def _get_media_mask(self, width: int, height: int) -> Image.Image:
        return self._media_mask_cache.get_or_bake(
            f"mm:{width}x{height}",
            lambda: draw_rounded_mask((width, height), MEDIA_CORNER_RADIUS),
        )

    def _draw_story_ring_avatar(
        self,
        target: Image.Image,
        other_char: Character,
        av_x: int,
        av_y: int,
        av_size: int,
    ) -> None:
        """Vẽ viền Story Ring gradient cho avatar header Instagram DM iOS."""
        ring = _make_diagonal_gradient(av_size, av_size, ("#F58529", "#DD2A7B", "#8134AF"))
        ring_mask = Image.new("L", (av_size * 2, av_size * 2), 0)
        ImageDraw.Draw(ring_mask).ellipse((0, 0, av_size * 2 - 1, av_size * 2 - 1), fill=255)
        ring_mask_aa = ring_mask.resize((av_size, av_size), Image.Resampling.LANCZOS)
        ring_mask.close()
        target.paste(ring, (av_x, av_y), ring_mask_aa)
        ring.close()
        ring_mask_aa.close()

        inner_pad = 4
        white_d = av_size - inner_pad * 2
        draw = ImageDraw.Draw(target)
        draw.ellipse(
            (
                av_x + inner_pad,
                av_y + inner_pad,
                av_x + inner_pad + white_d,
                av_y + inner_pad + white_d,
            ),
            fill="#FFFFFF",
        )
        av_pad = 7
        inner_size = av_size - av_pad * 2
        _, col = self.get_char_color(other_char.id)
        av = make_circular_avatar(
            self.avatar_images.get(other_char.id), other_char, inner_size, col
        )
        target.paste(av, (av_x + av_pad, av_y + av_pad), av)
        av.close()

    def draw_header(self, other_char: Character) -> Image.Image:
        """Vẽ header phẳng 120px chuẩn iOS (Messenger / Instagram DM)."""
        w = self.theme.frame_width
        h = self.theme.header_height
        header = Image.new("RGBA", (w, h), self.theme.header_bg)
        draw = ImageDraw.Draw(header)
        accent = self.theme.header_accent_color

        # Nút back chevron '<' chuẩn iOS
        header_chev_pts = [(36, h // 2 - 13), (22, h // 2), (36, h // 2 + 13)]
        draw.line(header_chev_pts, fill=accent, width=4, joint="curve")

        av_size = self.theme.header_avatar_size
        av_x = 56
        av_y = (h - av_size) // 2

        if self.is_group and len(self.left_chars) >= 2:
            mini_size = int(av_size * 0.72)
            c1, c2 = self.left_chars[0], self.left_chars[1]
            _, col1 = self.get_char_color(c1.id)
            _, col2 = self.get_char_color(c2.id)
            av2 = make_circular_avatar(self.avatar_images.get(c2.id), c2, mini_size, col2)
            av1 = make_circular_avatar(self.avatar_images.get(c1.id), c1, mini_size, col1)
            header.paste(av2, (av_x + av_size - mini_size, av_y), av2)
            header.paste(av1, (av_x, av_y + av_size - mini_size), av1)
            av2.close()
            av1.close()
        elif self.theme.header_story_ring:
            self._draw_story_ring_avatar(header, other_char, av_x, av_y, av_size)
        else:
            av_img = self.avatar_images.get(other_char.id)
            _, col = self.get_char_color(other_char.id)
            av = make_circular_avatar(av_img, other_char, av_size, col)
            header.paste(av, (av_x, av_y), av)
            av.close()

        # Chấm xanh Active cho Messenger iOS
        if self.theme.status_dot_color:
            dot_r = 8
            dot_cx = av_x + av_size - 8
            dot_cy = av_y + av_size - 8
            draw.ellipse(
                (dot_cx - dot_r - 3, dot_cy - dot_r - 3, dot_cx + dot_r + 3, dot_cy + dot_r + 3),
                fill="#FFFFFF",
            )
            draw.ellipse(
                (dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r),
                fill=self.theme.status_dot_color,
            )

        # Text info
        tx = av_x + av_size + 18
        if self.is_group:
            names = ", ".join(c.name for c in self.left_chars[:3])
            if len(self.left_chars) > 3:
                names += "..."
            title = names
            status_text = f"{len(self.characters)} thành viên · Đang hoạt động"
        else:
            title = other_char.name
            status_text = self.theme.header_status_text

        max_title_w = w - tx - 210
        while title and self.font_header_title.getbbox(title)[2] > max_title_w and len(title) > 5:
            title = title[:-4].rstrip() + "..."

        draw.text(
            (tx, av_y + 4),
            title,
            fill=self.theme.header_title_color,
            font=self.font_header_title,
        )
        draw.text(
            (tx, av_y + 44),
            status_text,
            fill=self.theme.header_status_color,
            font=self.font_header_status,
        )

        # Icon hành động bên phải chuẩn iOS
        cy = h // 2
        if self.theme.name == "instagram":
            # Outline phone & video camera (#0F172A)
            px = w - 130
            draw.rounded_rectangle(
                [(px - 10, cy - 14), (px + 10, cy + 14)],
                radius=6,
                outline=accent,
                width=3,
            )
            draw.ellipse([(px - 2, cy + 5), (px + 2, cy + 9)], fill=accent)

            vx = w - 58
            draw.rounded_rectangle(
                [(vx - 18, cy - 11), (vx + 4, cy + 11)],
                radius=4,
                outline=accent,
                width=3,
            )
            draw.polygon(
                [(vx + 5, cy - 5), (vx + 17, cy - 11), (vx + 17, cy + 11), (vx + 5, cy + 5)],
                outline=accent,
                width=3,
            )
        else:
            # Messenger iOS: Phone + Video Call + Info
            px = w - 186
            draw.rounded_rectangle(
                [(px - 8, cy - 12), (px + 8, cy + 12)],
                radius=5,
                outline=accent,
                width=3,
            )
            draw.ellipse([(px - 2, cy + 4), (px + 2, cy + 8)], fill=accent)

            vx = w - 120
            draw.rounded_rectangle([(vx - 15, cy - 10), (vx + 5, cy + 10)], radius=4, fill=accent)
            draw.polygon(
                [(vx + 6, cy - 5), (vx + 16, cy - 11), (vx + 16, cy + 11), (vx + 6, cy + 5)],
                fill=accent,
            )

            ix = w - 52
            draw.ellipse([(ix - 13, cy - 13), (ix + 13, cy + 13)], outline=accent, width=3)
            draw.ellipse([(ix - 2, cy - 8), (ix + 2, cy - 4)], fill=accent)
            draw.rectangle([(ix - 2, cy - 1), (ix + 2, cy + 8)], fill=accent)

        # Viền mảnh ngăn cách header
        draw.line([(0, h - 1), (w, h - 1)], fill=self.theme.divider_color, width=1)
        return header

    def draw_footer(self) -> Image.Image:
        """Vẽ thanh nhập liệu phẳng phía dưới (92px) chuẩn Messenger / Instagram DM iOS."""
        w = self.theme.frame_width
        h = self.theme.footer_height
        footer = Image.new("RGBA", (w, h), self.theme.bg_color)
        draw = ImageDraw.Draw(footer)
        draw.line([(0, 0), (w, 0)], fill=self.theme.divider_color, width=1)

        cy = h // 2
        if self.theme.name == "instagram":
            # Full-width pill #EFEFEF với nút camera xanh #3797F0 + placeholder + icon tối giản
            pill_x0, pill_x1 = 24, w - 24
            pill_y0, pill_y1 = 12, h - 12
            draw.rounded_rectangle(
                [(pill_x0, pill_y0), (pill_x1, pill_y1)],
                radius=(pill_y1 - pill_y0) // 2,
                fill=self.theme.input_pill_bg,
            )
            cam_r = 24
            cam_cx = pill_x0 + 10 + cam_r
            draw.ellipse(
                [(cam_cx - cam_r, cy - cam_r), (cam_cx + cam_r, cy + cam_r)],
                fill="#3797F0",
            )
            draw.rounded_rectangle(
                [(cam_cx - 11, cy - 8), (cam_cx + 11, cy + 9)],
                radius=3,
                fill="#FFFFFF",
            )
            draw.ellipse([(cam_cx - 4, cy - 3), (cam_cx + 4, cy + 5)], fill="#3797F0")

            draw.text(
                (cam_cx + cam_r + 16, cy - 16),
                "Nhắn tin...",
                fill="#737373",
                font=self.font_input,
            )

            # Mic, gallery, smiley bên phải pill
            ic = "#0F172A"
            mx = pill_x1 - 130
            draw.rounded_rectangle(
                [(mx - 5, cy - 11), (mx + 5, cy + 3)], radius=5, outline=ic, width=2
            )
            draw.arc([(mx - 9, cy - 4), (mx + 9, cy + 10)], 0, 180, fill=ic, width=2)
            draw.line([(mx, cy + 10), (mx, cy + 15)], fill=ic, width=2)

            gx = pill_x1 - 86
            draw.rounded_rectangle(
                [(gx - 11, cy - 10), (gx + 11, cy + 10)], radius=3, outline=ic, width=2
            )
            draw.ellipse([(gx - 6, cy - 6), (gx - 2, cy - 2)], fill=ic)
            draw.line([(gx - 8, cy + 7), (gx, cy - 1), (gx + 8, cy + 7)], fill=ic, width=2)

            sx = pill_x1 - 42
            draw.ellipse([(sx - 11, cy - 11), (sx + 11, cy + 11)], outline=ic, width=2)
            draw.arc([(sx - 6, cy - 3), (sx + 6, cy + 6)], 15, 165, fill=ic, width=2)
        else:
            # Messenger iOS: '+' circle, camera, gallery, mic, pill 'Nhắn tin', thumbs-up
            blue = "#0084FF"
            draw.ellipse([(26, cy - 17), (60, cy + 17)], fill=blue)
            draw.line([(43, cy - 8), (43, cy + 8)], fill="#FFFFFF", width=3)
            draw.line([(35, cy), (51, cy)], fill="#FFFFFF", width=3)

            # Camera icon
            cx = 92
            draw.rounded_rectangle([(cx - 13, cy - 9), (cx + 13, cy + 10)], radius=4, fill=blue)
            draw.ellipse([(cx - 5, cy - 4), (cx + 5, cy + 6)], fill="#FFFFFF")

            # Gallery icon
            gx = 138
            draw.rounded_rectangle(
                [(gx - 12, cy - 11), (gx + 12, cy + 11)], radius=4, outline=blue, width=3
            )
            draw.ellipse([(gx - 7, cy - 6), (gx - 3, cy - 2)], fill=blue)

            # Pill 'Nhắn tin'
            pill_x0, pill_x1 = 174, w - 82
            pill_y0, pill_y1 = 16, h - 16
            draw.rounded_rectangle(
                [(pill_x0, pill_y0), (pill_x1, pill_y1)],
                radius=(pill_y1 - pill_y0) // 2,
                fill=self.theme.input_pill_bg,
            )
            draw.text(
                (pill_x0 + 20, cy - 16),
                "Nhắn tin",
                fill="#65676B",
                font=self.font_input,
            )
            sx = pill_x1 - 28
            draw.ellipse([(sx - 11, cy - 11), (sx + 11, cy + 11)], outline=blue, width=2)
            draw.arc([(sx - 6, cy - 3), (sx + 6, cy + 6)], 15, 165, fill=blue, width=2)

            # Like thumb icon
            tx = w - 44
            draw.rounded_rectangle([(tx - 10, cy - 4), (tx + 12, cy + 13)], radius=4, fill=blue)
            draw.rounded_rectangle([(tx - 3, cy - 14), (tx + 5, cy - 1)], radius=3, fill=blue)

        return footer

    def _get_header(self, other_char: Character) -> Image.Image:
        hkey = f"{self.theme.name}:{other_char.id}:{self.is_group}:{len(self.characters)}"
        if self._static_header is None or self._static_header_key != hkey:
            if self._static_header is not None:
                self._static_header.close()
            self._static_header = self.draw_header(other_char)
            self._static_header_key = hkey
        return self._static_header

    def _get_footer(self) -> Image.Image:
        if self._static_footer is None:
            self._static_footer = self.draw_footer()
        return self._static_footer

    def draw_typing_bubble(self, pulse_step: int = 0, opacity: float = 1.0) -> Image.Image:
        """Vẽ bong bóng 3 chấm 'đang nhập' phẳng chuẩn iOS với sóng sin dịu (~1.1s/chu kỳ)."""
        w, h = 128, 64
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw_asymmetric_rounded_rect(
            img,
            (0, 0, w, h),
            (32, 32, 32, 32),
            self.theme.bubble_left_bg,
            border_color=self.theme.bubble_left_border_color,
        )
        draw = ImageDraw.Draw(img)

        dot_r = 6
        cy = h // 2
        spacing = 22
        start_x = (w - (2 * spacing + 2 * dot_r)) // 2

        for i in range(3):
            dx = start_x + i * spacing
            offset_y = int(round(math.sin(pulse_step * (2.0 * math.pi / 66.0) + i * 1.1) * 5.5))
            y = cy + offset_y
            draw.ellipse(
                (dx, y - dot_r, dx + dot_r * 2, y + dot_r),
                fill=self.theme.typing_dot_color,
            )

        if opacity < 0.999:
            faded = _apply_opacity(img, opacity)
            img.close()
            return faded
        return img

    def _bake_bubble(
        self,
        msg: Message,
        is_right: bool,
        radii: tuple[int, int, int, int],
        bubble_w: int,
        bubble_h: int,
        lines: list[str],
    ) -> Image.Image:
        """Vẽ sẵn 1 bong bóng RGBA hoàn chỉnh (nền phẳng/gradient, chữ + emoji, media ảnh)."""
        b_img = Image.new("RGBA", (bubble_w, bubble_h), (0, 0, 0, 0))
        b_draw = ImageDraw.Draw(b_img)

        bg_color = self.theme.bubble_right_bg if is_right else self.theme.bubble_left_bg
        txt_color = (
            self.theme.bubble_right_text_color if is_right else self.theme.bubble_left_text_color
        )
        grad_colors = self.theme.bubble_right_gradient if is_right else None
        border_col = None if is_right else self.theme.bubble_left_border_color

        draw_asymmetric_rounded_rect(
            b_img,
            (0, 0, bubble_w, bubble_h),
            radii,
            bg_color,
            gradient_colors=grad_colors,
            border_color=border_col,
        )

        text_y = 16
        for line in lines:
            draw_text_with_emoji(
                b_draw, (24, text_y), line, self.font_msg, self.font_emoji, txt_color
            )
            text_y += self.theme.line_spacing

        media_size = self.resolve_message_media_size(msg)
        if media_size is not None:
            mw, mh = media_size
            media_x = (bubble_w - mw) // 2
            media_y = text_y + (12 if lines else 0)
            mtype = getattr(msg, "media_type", None)
            mpath = self._resolve_media_path(msg)
            if mtype == "image" and mpath is not None:
                try:
                    with Image.open(mpath) as raw_m:
                        rgba_m = raw_m.convert("RGBA")
                        resized_m = rgba_m.resize((mw, mh), Image.Resampling.LANCZOS)
                        rgba_m.close()
                        rmask = self._get_media_mask(mw, mh)
                        b_img.paste(resized_m, (media_x, media_y), rmask)
                        resized_m.close()
                except Exception:
                    pass
            elif mtype == "video":
                b_draw.rounded_rectangle(
                    [(media_x, media_y), (media_x + mw, media_y + mh)],
                    radius=MEDIA_CORNER_RADIUS,
                    fill=(15, 23, 42, 255),
                    outline=(51, 65, 85, 255),
                    width=2,
                )

        return b_img

    def _get_cached_bubble(
        self,
        msg_idx: int,
        msg: Message,
        is_right: bool,
        radii: tuple[int, int, int, int],
        bubble_w: int,
        bubble_h: int,
        lines: list[str],
    ) -> Image.Image:
        raw_text = (getattr(msg, "display_text", None) or msg.text).strip()
        mtype = getattr(msg, "media_type", None)
        mpath = getattr(msg, "media_path", None)
        key = (
            f"b:{self.theme.name}:{msg_idx}:{msg.from_}:{is_right}:"
            f"{radii}:{raw_text}:{mtype}:{mpath}"
        )
        return self._bubble_cache.get_or_bake(
            key,
            lambda: self._bake_bubble(msg, is_right, radii, bubble_w, bubble_h, lines),
        )

    def _compute_layout(
        self,
        visible_messages: list[Message],
        *,
        show_typing: bool = False,
        active_sticker_img: Image.Image | None = None,
        show_seen: bool = True,
    ) -> tuple[list[_LayoutItem], int, int]:
        """Tính bố cục trục dọc liên tục duy nhất (không phân trang, không xê dịch mốc giờ)."""
        items: list[_LayoutItem] = []
        cur_y = 20
        num_msgs = len(visible_messages)

        if num_msgs > 0:
            items.append(_LayoutItem(kind="time", y_top=cur_y, height=34, label="Hôm nay 20:15"))
            cur_y += 34

        radius_small = self.theme.bubble_grouped_radius
        for idx, msg in enumerate(visible_messages):
            # Mốc giờ cố định mỗi 12 tin (tọa độ Y các tin trước bất biến khi thêm tin mới)
            if idx > 0 and idx % 12 == 0:
                items.append(
                    _LayoutItem(
                        kind="time",
                        y_top=cur_y + 8,
                        height=34,
                        label=f"20:{15 + (idx // 12) * 3:02d}",
                    )
                )
                cur_y += 42

            disp_text = getattr(msg, "display_text", None) or msg.text
            if is_scene_transition(disp_text):
                if idx > 0:
                    cur_y += 14
                items.append(
                    _LayoutItem(
                        kind="transition",
                        y_top=cur_y,
                        height=44,
                        label=format_scene_transition(disp_text),
                        msg_idx=idx,
                    )
                )
                cur_y += 44 + 12
                continue

            char = self.characters.get(msg.from_)
            is_right = (char.side == "right") if char else False
            prev_is_trans = idx > 0 and is_scene_transition(
                getattr(visible_messages[idx - 1], "display_text", None)
                or visible_messages[idx - 1].text
            )
            next_is_trans = idx < num_msgs - 1 and is_scene_transition(
                getattr(visible_messages[idx + 1], "display_text", None)
                or visible_messages[idx + 1].text
            )
            same_prev = (
                idx > 0 and visible_messages[idx - 1].from_ == msg.from_ and not prev_is_trans
            )
            same_next = (
                idx < num_msgs - 1
                and visible_messages[idx + 1].from_ == msg.from_
                and not next_is_trans
            )

            if idx > 0 and not prev_is_trans:
                cur_y += 6 if same_prev else 16

            show_sender_name = self.is_group and not is_right and not same_prev
            name_h = 24 if show_sender_name else 0
            bubble_y = cur_y + name_h
            bubble_w, bubble_h, lines = self.measure_message(msg)

            radius_normal = (
                self.theme.bubble_right_radius if is_right else self.theme.bubble_left_radius
            )
            if is_right:
                r_tr = radius_small if same_prev else radius_normal
                r_br = radius_small if same_next else radius_normal
                radii = (radius_normal, r_tr, r_br, radius_normal)
            else:
                r_tl = radius_small if same_prev else radius_normal
                r_bl = radius_small if same_next else radius_normal
                radii = (r_tl, radius_normal, radius_normal, r_bl)

            items.append(
                _LayoutItem(
                    kind="message",
                    y_top=cur_y,
                    height=name_h + bubble_h,
                    msg_idx=idx,
                    bubble_y=bubble_y,
                    bubble_w=bubble_w,
                    bubble_h=bubble_h,
                    lines=tuple(lines),
                    is_right=is_right,
                    same_prev=same_prev,
                    same_next=same_next,
                    show_sender_name=show_sender_name,
                    radii=radii,
                )
            )
            cur_y = bubble_y + bubble_h

        tail_y = cur_y

        if show_typing:
            cur_y += 14 + 64 + 18
        elif active_sticker_img is not None:
            sw, sh = active_sticker_img.size
            stk_h = int(sh * (360.0 / max(sw, sh))) if (sw > 360 or sh > 360) else sh
            cur_y += 14 + stk_h + 20
        else:
            # Luôn chừa cố định 34px đáy cho 'Đã xem' / khoảng thở -> chiều cao tăng đơn điệu
            _ = show_seen
            cur_y += 34

        return items, cur_y, tail_y

    def viewport_height(self, card_height: int | None = None) -> int:
        """Chiều cao vùng hiển thị tin nhắn giữa header và footer."""
        ch = self.theme.frame_max_height if card_height is None else card_height
        return max(120, int(ch) - self.theme.header_height - self.theme.footer_height)

    def get_content_height(
        self,
        visible_messages: list[Message],
        show_typing: bool = False,
        active_sticker_img: Image.Image | None = None,
        show_seen: bool = True,
    ) -> int:
        """Tính tổng chiều cao trục nội dung liên tục (phục vụ cuộn mượt 60fps)."""
        _, content_h, _ = self._compute_layout(
            visible_messages,
            show_typing=show_typing,
            active_sticker_img=active_sticker_img,
            show_seen=show_seen,
        )
        return content_h

    def compute_card_height(
        self,
        visible_messages: list[Message],
        show_typing: bool = False,
        active_sticker_img: Image.Image | None = None,
        show_seen: bool = True,
    ) -> int:
        """Chiều cao khung chat iOS (mở rộng đơn điệu tới frame_max_height rồi cố định)."""
        content_h = self.get_content_height(
            visible_messages,
            show_typing=show_typing,
            active_sticker_img=active_sticker_img,
            show_seen=show_seen,
        )
        natural_h = self.theme.header_height + content_h + self.theme.footer_height
        return min(self.theme.frame_max_height, max(340, natural_h))

    def compute_card_bottom_y(
        self,
        visible_messages: list[Message],
        show_typing: bool = False,
        show_seen: bool = True,
    ) -> int:
        """Trả về tọa độ đáy Y (trên canvas 1080x1920) của khung chat tại thời điểm hiện tại."""
        return self.theme.top_y + self.compute_card_height(
            visible_messages, show_typing=show_typing, show_seen=show_seen
        )

    def compute_target_scroll_y(
        self,
        visible_messages: list[Message],
        show_typing: bool = False,
        active_sticker_img: Image.Image | None = None,
        show_seen: bool = True,
        *,
        card_height: int | None = None,
    ) -> float:
        """Tính `target_scroll_y = max(0, content_h - viewport_h)` cho trục cuộn liên tục."""
        content_h = self.get_content_height(
            visible_messages,
            show_typing=show_typing,
            active_sticker_img=active_sticker_img,
            show_seen=show_seen,
        )
        ch = (
            card_height
            if card_height is not None
            else self.compute_card_height(
                visible_messages,
                show_typing=show_typing,
                active_sticker_img=active_sticker_img,
                show_seen=show_seen,
            )
        )
        vp_h = self.viewport_height(ch)
        return max(0.0, float(content_h - vp_h))

    def render_chat_view(
        self,
        visible_messages: list[Message],
        show_typing: bool = False,
        typing_char_id: str | None = None,
        typing_pulse_step: int = 0,
        active_sticker_img: Image.Image | None = None,
        sticker_from_right: bool = False,
        scale_last_msg: float = 1.0,
        show_seen: bool = True,
        scroll_offset_override: float | None = None,
        is_meme_cutin: bool = False,
        last_msg_opacity: float = 1.0,
        last_msg_offset_y: float = 0.0,
        typing_opacity: float = 1.0,
        meme_opacity: float = 1.0,
        meme_scale: float = 1.0,
        frame_height_override: int | None = None,
        media_frame_overrides: dict[int, Image.Image] | None = None,
    ) -> Image.Image:
        """Dựng 1 frame 1080x1920 chuẩn iOS phẳng (Continuous Smooth Scroll + Bubble Cache)."""
        canvas = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))

        frame_w = self.theme.frame_width
        frame_max_h = self.theme.frame_max_height
        top_y = self.theme.top_y
        frame_x = (CANVAS_WIDTH - frame_w) // 2

        other_char = (
            self.left_chars[0]
            if self.left_chars
            else Character(id="other", name="Bạn bè", side="left")
        )
        header_img = self._get_header(other_char)
        footer_img = self._get_footer()

        sticker_for_layout = active_sticker_img if not is_meme_cutin else None
        items, content_h, tail_y = self._compute_layout(
            visible_messages,
            show_typing=show_typing,
            active_sticker_img=sticker_for_layout,
            show_seen=show_seen,
        )

        if frame_height_override is not None:
            actual_frame_h = max(340, min(frame_max_h, int(round(frame_height_override))))
        else:
            actual_frame_h = min(
                frame_max_h,
                max(340, self.theme.header_height + content_h + self.theme.footer_height),
            )

        vp_h = self.viewport_height(actual_frame_h)
        if scroll_offset_override is not None:
            scroll_f = max(0.0, float(scroll_offset_override))
        else:
            scroll_f = max(0.0, float(content_h - vp_h))

        # Viewport nền phẳng trắng, tự cắt gọn (clip) mọi bong bóng trượt lên trên
        visible_content = Image.new("RGBA", (frame_w, vp_h), self.theme.bg_color)
        content_draw = ImageDraw.Draw(visible_content)

        def to_screen_y(y_pos: float) -> int:
            return round(y_pos - scroll_f)

        def in_viewport(y_top: int, item_h: int) -> bool:
            vy = y_top - scroll_f
            return (vy + item_h) >= -40 and vy <= vp_h + 40

        num_msgs = len(visible_messages)

        for item in items:
            if not in_viewport(item.y_top, item.height):
                continue

            if item.kind == "time":
                tbox = self.font_seen.getbbox(item.label)
                tw = tbox[2] - tbox[0]
                content_draw.text(
                    ((frame_w - tw) // 2, to_screen_y(item.y_top + 4)),
                    item.label,
                    fill="#8A8D91",
                    font=self.font_seen,
                )
                continue

            if item.kind == "transition":
                tbox = self.font_seen.getbbox(item.label)
                tw = tbox[2] - tbox[0]
                th = tbox[3] - tbox[1]
                pill_w = max(180, tw + 40)
                pill_h = 34
                px = (frame_w - pill_w) // 2
                py = to_screen_y(item.y_top + 5)
                content_draw.rounded_rectangle(
                    [(px, py), (px + pill_w, py + pill_h)],
                    radius=17,
                    fill="#F0F2F5",
                )
                content_draw.text(
                    (px + (pill_w - tw) // 2, py + (pill_h - th) // 2 - tbox[1]),
                    item.label,
                    fill="#65676B",
                    font=self.font_seen,
                )
                continue

            msg = visible_messages[item.msg_idx]
            char = self.characters.get(msg.from_)
            if item.show_sender_name and char:
                char_hex, _ = self.get_char_color(char.id)
                av_size = self.theme.bubble_left_avatar_size
                content_draw.text(
                    (24 + av_size + 18, to_screen_y(item.y_top)),
                    char.name,
                    fill=char_hex,
                    font=self.font_sender_name,
                )

            cached_bubble = self._get_cached_bubble(
                item.msg_idx,
                msg,
                item.is_right,
                item.radii,
                item.bubble_w,
                item.bubble_h,
                list(item.lines),
            )

            bubble_src = cached_bubble
            ov_frame = media_frame_overrides.get(item.msg_idx) if media_frame_overrides else None
            if ov_frame is not None:
                media_size = self.resolve_message_media_size(msg)
                if media_size is not None:
                    mw, mh = media_size
                    media_x = (item.bubble_w - mw) // 2
                    media_y = (
                        16 + len(item.lines) * self.theme.line_spacing + (12 if item.lines else 0)
                    )
                    bubble_src = cached_bubble.copy()
                    frame_rgba = ov_frame if ov_frame.mode == "RGBA" else ov_frame.convert("RGBA")
                    if frame_rgba.size != (mw, mh):
                        resized_ov = frame_rgba.resize((mw, mh), Image.Resampling.BILINEAR)
                        if frame_rgba is not ov_frame:
                            frame_rgba.close()
                        frame_rgba = resized_ov
                    rmask = self._get_media_mask(mw, mh)
                    bubble_src.paste(frame_rgba, (media_x, media_y), rmask)
                    if frame_rgba is not ov_frame:
                        frame_rgba.close()

            is_last = (item.msg_idx == num_msgs - 1) and not show_typing
            scale = scale_last_msg if is_last else 1.0
            opacity = last_msg_opacity if is_last else 1.0
            off_y = last_msg_offset_y if is_last else 0.0

            av_size = self.theme.bubble_left_avatar_size
            bx_full = (frame_w - 28 - item.bubble_w) if item.is_right else (24 + av_size + 14)
            bx_full = max(0, min(frame_w - item.bubble_w, bx_full))
            by_full = to_screen_y(item.bubble_y + off_y)

            # Vẽ avatar bên trái (cùng pha mờ nếu là tin nhắn cuối đang bung)
            if not item.is_right and not item.same_next:
                fallback_char = Character(id=msg.from_, name="?", side="left")
                _, char_rgba = self.get_char_color(msg.from_)
                cached_av = self._get_cached_avatar(char or fallback_char, av_size, char_rgba)
                av_y = by_full + item.bubble_h - av_size
                if opacity < 0.999:
                    faded_av = _apply_opacity(cached_av, opacity)
                    visible_content.paste(faded_av, (24, av_y), faded_av)
                    faded_av.close()
                else:
                    visible_content.paste(cached_av, (24, av_y), cached_av)

            # Bong bóng đang bung (scale 0.78 -> 1.02 -> 1.0) neo đúng góc dưới-phải hoặc dưới-trái
            if abs(scale - 1.0) > 0.001 or opacity < 0.999:
                sw = max(10, int(round(item.bubble_w * scale)))
                sh = max(10, int(round(item.bubble_h * scale)))
                if abs(scale - 1.0) > 0.001:
                    tmp_b = bubble_src.resize((sw, sh), Image.Resampling.BICUBIC)
                else:
                    tmp_b = bubble_src.copy()

                if opacity < 0.999:
                    faded_b = _apply_opacity(tmp_b, opacity)
                    tmp_b.close()
                    tmp_b = faded_b

                if item.is_right:
                    draw_x = (bx_full + item.bubble_w) - sw
                else:
                    draw_x = bx_full
                draw_y = (by_full + item.bubble_h) - sh
                draw_x = max(0, min(frame_w - sw, draw_x))
                visible_content.paste(tmp_b, (draw_x, draw_y), tmp_b)
                tmp_b.close()
            else:
                visible_content.paste(bubble_src, (bx_full, by_full), bubble_src)

            if bubble_src is not cached_bubble:
                bubble_src.close()

        # Bong bóng "đang nhập" 3 chấm
        if show_typing:
            typing_y = tail_y + 14
            if in_viewport(typing_y, 64):
                typing_b = self.draw_typing_bubble(
                    pulse_step=typing_pulse_step, opacity=typing_opacity
                )
                av_size = self.theme.bubble_left_avatar_size
                char = self.characters.get(typing_char_id or "left") or other_char
                _, char_rgba = self.get_char_color(char.id)
                cached_av = self._get_cached_avatar(char, av_size, char_rgba)
                vy = to_screen_y(typing_y)
                if typing_opacity < 0.999:
                    faded_av = _apply_opacity(cached_av, typing_opacity)
                    visible_content.paste(faded_av, (24, vy + typing_b.height - av_size), faded_av)
                    faded_av.close()
                else:
                    visible_content.paste(
                        cached_av, (24, vy + typing_b.height - av_size), cached_av
                    )
                visible_content.paste(typing_b, (24 + av_size + 14, vy), typing_b)
                typing_b.close()

        # Sticker thông thường (không phải cut-in)
        if sticker_for_layout is not None:
            sw, sh = sticker_for_layout.size
            if sw > 360 or sh > 360:
                scale_stk = 360.0 / max(sw, sh)
                stk_resized = sticker_for_layout.resize(
                    (int(sw * scale_stk), int(sh * scale_stk)), Image.Resampling.LANCZOS
                )
            else:
                stk_resized = sticker_for_layout
            stk_y = tail_y + 14
            if in_viewport(stk_y, stk_resized.height):
                sx = (
                    (frame_w - 28 - stk_resized.width)
                    if sticker_from_right
                    else (24 + self.theme.bubble_left_avatar_size + 14)
                )
                visible_content.paste(stk_resized, (sx, to_screen_y(stk_y)), stk_resized)
            if stk_resized is not sticker_for_layout:
                stk_resized.close()

        # Chỉ báo "Đã xem" dưới tin cuối của 'me'
        if show_seen and num_msgs > 0 and not show_typing:
            last_msg = visible_messages[-1]
            last_char = self.characters.get(last_msg.from_)
            if last_char and last_char.side == "right":
                seen_y = tail_y + 6
                if in_viewport(seen_y, 28):
                    vy = to_screen_y(seen_y)
                    if self.theme.seen_style == "mini_avatar":
                        av_mini_size = self.theme.seen_mini_avatar_size
                        _, col = self.get_char_color(other_char.id)
                        mini_av = make_circular_avatar(None, other_char, av_mini_size, col)
                        visible_content.paste(mini_av, (frame_w - 28 - av_mini_size, vy), mini_av)
                        mini_av.close()
                    else:
                        bbox = self.font_seen.getbbox(self.theme.seen_text)
                        tw = bbox[2] - bbox[0]
                        content_draw.text(
                            (frame_w - 28 - tw, vy),
                            self.theme.seen_text,
                            fill="#8E8E93",
                            font=self.font_seen,
                        )

        # Ghép khung phẳng Header + Viewport (đã clip) + Footer (0% box-shadow)
        frame_surface = Image.new("RGBA", (frame_w, actual_frame_h), self.theme.bg_color)
        frame_surface.paste(header_img, (0, 0))
        frame_surface.paste(visible_content, (0, self.theme.header_height))
        frame_surface.paste(footer_img, (0, actual_frame_h - self.theme.footer_height))

        mask = self._get_card_mask(frame_w, actual_frame_h)
        canvas.paste(frame_surface, (frame_x, top_y), mask)

        # Vẽ Meme/Sticker cut-in (ảnh/WebP/GIF) NẰM HẲN DƯỚI đáy khung chat, không đè chữ
        if is_meme_cutin and active_sticker_img is not None and meme_opacity > 0.01:
            card_bottom_y = top_y + actual_frame_h
            mx, my, mw, mh = compute_meme_rect(
                card_bottom_y, active_sticker_img.width, active_sticker_img.height
            )
            sc = max(0.5, min(1.1, float(meme_scale)))
            dw = max(20, int(round(mw * sc)))
            dh = max(20, int(round(mh * sc)))
            dx = mx + (mw - dw) // 2
            dy = my + (mh - dh) // 2
            m_img = active_sticker_img.resize((dw, dh), Image.Resampling.BICUBIC)
            if meme_opacity < 0.999:
                faded_m = _apply_opacity(m_img, meme_opacity)
                m_img.close()
                m_img = faded_m
            canvas.paste(m_img, (dx, dy), m_img)
            m_img.close()

        visible_content.close()
        frame_surface.close()
        return canvas

    def compute_video_media_rects(
        self,
        visible_messages: list[Message],
        scroll_offset: float = 0.0,
        *,
        card_height: int | None = None,
    ) -> list[tuple[int, Path, int, int, int, int]]:
        """Trả về danh sách (msg_idx, video_path, canvas_x, canvas_y, w, h) đang hiển thị."""
        frame_w = self.theme.frame_width
        top_y = self.theme.top_y
        frame_x = (CANVAS_WIDTH - frame_w) // 2
        content_top_y = top_y + self.theme.header_height
        vp_h = self.viewport_height(card_height)

        items, _, _ = self._compute_layout(visible_messages)
        rects: list[tuple[int, Path, int, int, int, int]] = []
        av_size = self.theme.bubble_left_avatar_size

        for item in items:
            if item.kind != "message":
                continue
            msg = visible_messages[item.msg_idx]
            if getattr(msg, "media_type", None) != "video":
                continue
            mpath = self._resolve_media_path(msg)
            media_size = self.resolve_message_media_size(msg)
            if mpath is None or media_size is None:
                continue
            mw, mh = media_size
            bx = (frame_w - 28 - item.bubble_w) if item.is_right else (24 + av_size + 14)
            bx = max(0, min(frame_w - item.bubble_w, bx))
            media_x = bx + (item.bubble_w - mw) // 2
            draw_y = round(item.bubble_y - scroll_offset)
            media_y = (
                draw_y + 16 + len(item.lines) * self.theme.line_spacing + (12 if item.lines else 0)
            )
            if media_y >= 0 and (media_y + mh) <= vp_h:
                rects.append(
                    (
                        item.msg_idx,
                        mpath,
                        frame_x + media_x,
                        content_top_y + media_y,
                        mw,
                        mh,
                    )
                )

        return rects
