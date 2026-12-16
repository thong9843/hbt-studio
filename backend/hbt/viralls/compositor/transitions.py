"""Animation chuyển cảnh 60fps đồng đều có Cubic Ease-In-Out cho cả 16:9 và 9:16."""

from __future__ import annotations

import math

import numpy as np
from PIL import Image

TRANSITION_16X9_SEC = 0.24  # 14 frames @ 60fps
TRANSITION_9X16_SEC = 0.16  # 10 frames @ 60fps


def cubic_ease_in_out(p: float) -> float:
    """Đường cong Cubic Ease-In-Out chuẩn cho chuyển cảnh mượt (`p ∈ [0, 1]`)."""
    t = max(0.0, min(1.0, float(p)))
    if t < 0.5:
        return 4.0 * t * t * t
    return 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0


def transition_frame_count(fps: int, *, is_full_bleed: bool, seg_frames: int) -> int:
    """Số frame chuyển cảnh đồng đều (`0.24s` cho 16:9 Bezel, `0.16s` cho 9:16 Full-Bleed)."""
    if seg_frames < 4 or fps <= 0:
        return 0
    dur_s = TRANSITION_9X16_SEC if is_full_bleed else TRANSITION_16X9_SEC
    raw = max(2, int(round(dur_s * float(fps))))
    return min(raw, max(2, seg_frames // 3))


def _affine_stage_zoom_shift(
    stage_rgb: np.ndarray,
    *,
    scale: float,
    dx_px: float = 0.0,
) -> np.ndarray:
    """Biến đổi `stage_rgb` bằng Pillow AFFINE tọa độ thực (edge-pad chống viền đen)."""
    sh, sw = stage_rgb.shape[:2]
    eff_s = max(0.5, float(scale))
    if abs(eff_s - 1.0) <= 1e-4 and abs(dx_px) <= 1e-3:
        return stage_rgb

    need_pad = eff_s < 1.0 or abs(dx_px) > 1e-3
    if need_pad:
        pad = max(
            4,
            int(math.ceil(abs(dx_px) + sw * max(0.0, 1.0 - eff_s) * 0.6)) + 2,
        )
        work = np.pad(stage_rgb, ((pad, pad), (pad, pad), (0, 0)), mode="edge")
        pad_f = float(pad)
    else:
        work = stage_rgb
        pad_f = 0.0

    inv_s = 1.0 / eff_s
    crop_w = float(sw) * inv_s
    crop_h = float(sh) * inv_s
    x0 = pad_f + (float(sw) - crop_w) * 0.5 - float(dx_px) * inv_s
    y0 = pad_f + (float(sh) - crop_h) * 0.5

    im = Image.fromarray(work, mode="RGB")
    try:
        out = im.transform(
            (sw, sh),
            Image.Transform.AFFINE,
            (inv_s, 0.0, x0, 0.0, inv_s, y0),
            resample=Image.Resampling.BILINEAR,
        )
        try:
            return np.asarray(out, dtype=np.uint8).copy()
        finally:
            out.close()
    finally:
        im.close()


def apply_stage_transition(
    prev_stage_rgb: np.ndarray,
    cur_stage_rgb: np.ndarray,
    *,
    frame_idx: int,
    total_trans_frames: int,
    is_full_bleed: bool,
) -> np.ndarray:
    """Chuyển giao đồng đều 60fps: Smooth Zoom-Glide (`16:9`) & Quick Zoom-Whip (`9:16`)."""
    if total_trans_frames <= 0:
        return cur_stage_rgb
    p = (frame_idx + 1) / float(total_trans_frames + 1)
    e = cubic_ease_in_out(p)

    if is_full_bleed:
        out_arr = _affine_stage_zoom_shift(prev_stage_rgb, scale=1.0 + 0.06 * e, dx_px=0.0)
        in_arr = _affine_stage_zoom_shift(cur_stage_rgb, scale=0.95 + 0.05 * e, dx_px=0.0)
        # Chỉ 3-4 frame giao nhau ở tâm để tuyệt đối không tạo bóng ma chữ gốc kéo dài
        a_p = max(0.0, min(1.0, (p - 0.30) / 0.40))
        alpha = cubic_ease_in_out(a_p)
    else:
        out_arr = _affine_stage_zoom_shift(prev_stage_rgb, scale=1.0 + 0.045 * e, dx_px=-18.0 * e)
        in_arr = _affine_stage_zoom_shift(
            cur_stage_rgb, scale=0.965 + 0.035 * e, dx_px=24.0 * (1.0 - e)
        )
        alpha = e

    w_in = int(round(max(0.0, min(1.0, alpha)) * 256.0))
    if w_in <= 0:
        return out_arr
    if w_in >= 256:
        return in_arr
    w_out = 256 - w_in
    return ((out_arr.astype(np.uint16) * w_out + in_arr.astype(np.uint16) * w_in) >> 8).astype(
        np.uint8
    )
