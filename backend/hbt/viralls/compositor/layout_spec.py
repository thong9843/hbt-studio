"""LayoutSpec — Nguồn sự thật hình học duy nhất cho toàn bộ thành phẩm Viralls.

Khóa cứng:
- Tâm ngang `center_x = 540px` trên canvas 1080×1920.
- Hộp chữ đối xứng `x ∈ [160, 920]` (`max_w = 760px`), cách ly cụm nút phải TikTok (`x > 920`).
- Khóa 1 hình học `stage_rect` duy nhất xuyên suốt toàn bộ video (0% nhảy `9:16 ↔ 16:9`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hbt.viralls.models import FrameLayout

CANVAS_W = 1080
CANVAS_H = 1920
CENTER_X = 540
TEXT_LEFT = 160
TEXT_RIGHT = 920
TEXT_MAX_W = 760  # (160 + 920) // 2 == 540


@dataclass(frozen=True)
class LayoutSpec:
    """Thông số bố cục bất biến dùng chung cho Backdrop, Headline, Credit, Logo và Karaoke."""

    width: int
    height: int
    center_x: int
    text_left: int
    text_right: int
    text_max_w: int
    safe_top: int
    safe_bottom: int
    frame_layout: FrameLayout
    is_full_bleed: bool
    has_headline: bool
    stage_rect: tuple[int, int, int, int]
    stage_radius: int
    headline_center_x: int
    headline_y: int
    credit_center_x: int
    credit_y: int
    watermark_right_x: int
    watermark_y: int
    karaoke_center_x: int
    karaoke_bottom_y: int
    wikimedia_badge_margin: int
    stat_callout_rect: tuple[int, int, int, int]

    def summary(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "center_x": self.center_x,
            "text_box": [self.text_left, self.text_right],
            "text_max_w": self.text_max_w,
            "frame_layout": self.frame_layout,
            "is_full_bleed": self.is_full_bleed,
            "has_headline": self.has_headline,
            "stage_rect": list(self.stage_rect),
            "stat_callout_rect": list(self.stat_callout_rect),
            "karaoke_center_x": self.karaoke_center_x,
            "headline_center_x": self.headline_center_x,
        }


def compute_layout_spec(
    *,
    width: int = CANVAS_W,
    height: int = CANVAS_H,
    frame_layout: FrameLayout = "smart_blur",
    src_aspect: float = 16.0 / 9.0,
) -> LayoutSpec:
    """Tính 1 lần duy nhất toàn bộ hình học khung hình (0 mutate giữa các beat)."""
    sx = width / float(CANVAS_W)
    sy = height / float(CANVAS_H)

    center_x = width // 2
    text_left = int(round(TEXT_LEFT * sx))
    text_right = int(round(TEXT_RIGHT * sx))
    # Bảo đảm (text_left + text_right) đối xứng quanh center_x
    half_span = min(center_x - text_left, text_right - center_x)
    text_left = center_x - half_span
    text_right = center_x + half_span
    text_max_w = max(120, text_right - text_left)

    safe_top = int(round(200 * sy))
    safe_bottom = int(round(1520 * sy))
    is_vertical_full = frame_layout == "smart_blur" and 0.0 < src_aspect < 0.9

    if is_vertical_full:
        stage_rect = (0, 0, width, height)
        stage_radius = 0
        has_headline = False
        headline_y = safe_top
        credit_y = safe_top + max(6, int(round(10 * sy)))
        karaoke_bottom_y = safe_bottom - max(18, int(round(28 * sy)))
        sc_w = min(int(round(440 * sx)), text_max_w)
        sc_h = max(36, int(round(64 * sy)))
        stat_callout_rect = (text_left, karaoke_bottom_y - int(round(210 * sy)), sc_w, sc_h)
    else:
        # Khóa cứng khung 16:9 đối xứng quanh 540px cho mọi beat (cả nguồn lẫn Wikimedia)
        card_w = min(width - max(16, int(round(76 * sx))), int(round(1004 * sx)))
        card_w -= card_w % 2
        card_h = int(round(card_w * 9.0 / 16.0))
        card_h += card_h % 2
        card_x = (width - card_w) // 2
        card_y = int(round(620 * sy))
        stage_rect = (card_x, card_y, card_w, card_h)
        stage_radius = max(10, int(round(24 * sx)))
        has_headline = True
        headline_y = max(safe_top + max(44, int(round(56 * sy))), card_y - int(round(170 * sy)))
        credit_y = max(safe_top + max(6, int(round(8 * sy))), headline_y - int(round(46 * sy)))
        karaoke_bottom_y = min(
            safe_bottom - max(12, int(round(18 * sy))),
            card_y + card_h + int(round(215 * sy)),
        )
        sc_margin = max(14, int(round(20 * sx)))
        stat_callout_rect = (
            card_x + sc_margin,
            card_y + sc_margin,
            min(int(round(420 * sx)), max(120, card_w // 2)),
            max(36, int(round(64 * sy))),
        )

    return LayoutSpec(
        width=width,
        height=height,
        center_x=center_x,
        text_left=text_left,
        text_right=text_right,
        text_max_w=text_max_w,
        safe_top=safe_top,
        safe_bottom=safe_bottom,
        frame_layout=frame_layout,
        is_full_bleed=is_vertical_full,
        has_headline=has_headline,
        stage_rect=stage_rect,
        stage_radius=stage_radius,
        headline_center_x=center_x,
        headline_y=headline_y,
        credit_center_x=center_x,
        credit_y=credit_y,
        watermark_right_x=text_right,
        watermark_y=safe_top + max(4, int(round(6 * sy))),
        karaoke_center_x=center_x,
        karaoke_bottom_y=karaoke_bottom_y,
        wikimedia_badge_margin=max(8, int(round(14 * sx))),
        stat_callout_rect=stat_callout_rect,
    )
