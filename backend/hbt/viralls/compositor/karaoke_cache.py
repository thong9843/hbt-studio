"""KaraokePillCache — Cache LRU dải chữ Karaoke tâm 540px trong `[160, 920]` cho 60fps."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

from hbt.shared.pillow_utils import load_cached_font
from hbt.viralls.compositor.backdrop_baker import CHAMPAGNE_GOLD_HEX, FONT_EXTRABOLD
from hbt.viralls.compositor.layout_spec import LayoutSpec
from hbt.viralls.contracts import KaraokePhrase


@dataclass(frozen=True)
class CachedPill:
    rgb_u16: np.ndarray
    alpha_u16: np.ndarray
    inv_alpha_u16: np.ndarray
    px: int
    py: int
    pw: int
    ph: int


class KaraokePillCache:
    """Cache LRU (O(1) NumPy alpha-blend) mọi trạng thái `(phrase_idx, active_idx)`."""

    def __init__(self, layout: LayoutSpec, *, max_entries: int = 128) -> None:
        self.layout = layout
        self.max_entries = max(16, int(max_entries))
        self._cache: OrderedDict[tuple[int, int], CachedPill] = OrderedDict()

    @staticmethod
    def select_active_phrase(
        phrases: Sequence[KaraokePhrase], t_sec: float
    ) -> KaraokePhrase | None:
        for p in phrases:
            if p.start_s <= t_sec <= p.end_s:
                return p
        for idx, p in enumerate(phrases):
            prev_e = phrases[idx - 1].end_s + 0.002 if idx > 0 else -1e9
            next_s = phrases[idx + 1].start_s - 0.004 if idx + 1 < len(phrases) else 1e9
            if max(p.start_s - 0.03, prev_e) <= t_sec <= min(p.end_s + 0.06, next_s):
                return p
        return None

    def _render_pill(self, phrase: KaraokePhrase, active_idx: int) -> CachedPill:
        lay = self.layout
        s = lay.width / 1080.0
        max_w = lay.text_max_w
        base_sz = max(18, int(round(42 * s)))
        font = load_cached_font(FONT_EXTRABOLD, base_sz)

        probe = Image.new("RGBA", (16, 16))
        d0 = ImageDraw.Draw(probe)
        full_txt = " ".join(w.text for w in phrase.words)
        box = d0.textbbox((0, 0), full_txt, font=font)
        while (box[2] - box[0]) > (max_w - int(round(48 * s))) and getattr(font, "size", 20) > 16:
            base_sz = int(font.size) - 2
            font = load_cached_font(FONT_EXTRABOLD, base_sz)
            box = d0.textbbox((0, 0), full_txt, font=font)

        act_font = load_cached_font(FONT_EXTRABOLD, max(base_sz + 1, int(round(base_sz * 1.04))))
        space_w = max(4, d0.textbbox((0, 0), " ", font=font)[2])
        w_boxes = [
            d0.textbbox((0, 0), w.text, font=(act_font if i == active_idx else font))
            for i, w in enumerate(phrase.words)
        ]
        probe.close()

        tot_tw = sum(b[2] - b[0] for b in w_boxes) + space_w * max(0, len(phrase.words) - 1)
        text_h = max((b[3] - b[1] for b in w_boxes), default=24)
        pad_x, pad_y = max(14, int(round(24 * s))), max(9, int(round(13 * s)))
        pw = min(max_w, tot_tw + pad_x * 2)
        ph = text_h + pad_y * 2

        pill = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        draw = ImageDraw.Draw(pill)
        draw.rounded_rectangle(
            (0, 0, pw - 1, ph - 1),
            radius=max(12, int(round(20 * s))),
            fill=(10, 12, 18, 138),
            outline=(255, 255, 255, 45),
            width=1,
        )
        x = max(pad_x, (pw - tot_tw) // 2)
        min_top = min((b[1] for b in w_boxes), default=0)
        base_y = pad_y - min_top
        for i, (w, wb) in enumerate(zip(phrase.words, w_boxes, strict=True)):
            is_act = i == active_idx
            fnt = act_font if is_act else font
            y_adj = base_y - (1 if is_act and s >= 0.7 else 0)
            col = (*CHAMPAGNE_GOLD_HEX, 255) if is_act else (255, 255, 255, 252)
            draw.text((x + 2, y_adj + 2), w.text, font=fnt, fill=(0, 0, 0, 200))
            draw.text((x, y_adj), w.text, font=fnt, fill=col)
            x += (wb[2] - wb[0]) + space_w

        arr = np.asarray(pill, dtype=np.uint16)
        pill.close()
        rgb_u16 = arr[:, :, :3]
        a_u16 = (arr[:, :, 3:4] * 256) // 255
        inv_u16 = 256 - a_u16

        # Khóa cứng tọa độ tâm ngang 540px và nằm gọn trong [text_left, text_right]
        px = max(lay.text_left, min(lay.text_right - pw, lay.karaoke_center_x - pw // 2))
        py = max(lay.safe_top, min(lay.safe_bottom - ph, lay.karaoke_bottom_y - ph))
        return CachedPill(
            rgb_u16=rgb_u16, alpha_u16=a_u16, inv_alpha_u16=inv_u16, px=px, py=py, pw=pw, ph=ph
        )

    def get(self, phrase: KaraokePhrase, active_idx: int) -> CachedPill:
        key = (phrase.phrase_idx, active_idx)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        pill = self._render_pill(phrase, active_idx)
        self._cache[key] = pill
        if len(self._cache) > self.max_entries:
            self._cache.popitem(last=False)
        return pill

    def blit_at_time(
        self, frame_rgb: np.ndarray, phrases: Sequence[KaraokePhrase], t_sec: float
    ) -> None:
        """Dán thẳng dải Karaoke vào `frame_rgb` tại `t_sec` bằng NumPy (0 Pillow overhead)."""
        phrase = self.select_active_phrase(phrases, t_sec)
        if phrase is None or not phrase.words:
            return
        act_idx = len(phrase.words) - 1
        for i, w in enumerate(phrase.words):
            if t_sec <= w.end_s:
                act_idx = i
                break
        pill = self.get(phrase, act_idx)
        dst = frame_rgb[pill.py : pill.py + pill.ph, pill.px : pill.px + pill.pw].astype(np.uint16)
        blended = (pill.rgb_u16 * pill.alpha_u16 + dst * pill.inv_alpha_u16) >> 8
        frame_rgb[pill.py : pill.py + pill.ph, pill.px : pill.px + pill.pw] = blended.astype(
            np.uint8
        )
