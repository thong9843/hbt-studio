"""StreamRenderer — Chỉ đọc (MediaPlan + WhisperTimings + LayoutSpec) để xuất 60fps mượt nhẹ RAM."""

from __future__ import annotations

import logging
import math
import os
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from hbt.shared.ffmpeg_utils import (
    WINDOWS_LOW_PRIO_FLAGS,
    ProcessTreeProfiler,
    extract_frame_rgb,
    ffmpeg_exe,
    open_rawvideo_encoder_pipe,
)
from hbt.shared.pillow_utils import load_cached_font
from hbt.viralls.compositor.backdrop_baker import FONT_EXTRABOLD, BakedBackdrop
from hbt.viralls.compositor.karaoke_cache import KaraokePillCache
from hbt.viralls.compositor.layout_spec import LayoutSpec
from hbt.viralls.compositor.transitions import (
    apply_stage_transition,
    transition_frame_count,
)
from hbt.viralls.contracts import (
    KaraokePhrase,
    MediaBeatSpec,
    MediaPlan,
    MediaSubClip,
    RenderManifest,
)
from hbt.viralls.models import VirallsStyle

logger = logging.getLogger(__name__)


def _bake_stat_callout_pill(
    label: str,
    layout: LayoutSpec,
    *,
    is_twist: bool,
) -> tuple[np.ndarray, np.ndarray, int, int] | None:
    """Pre-bake 1 lần/beat huy hiệu số liệu cao trào gọn trong `stat_callout_rect` (0% tăng CPU)."""
    clean = " ".join((label or "").strip().upper().split())[:16]
    if not clean:
        return None
    rx, ry, max_w, max_h = layout.stat_callout_rect
    s = layout.width / 1080.0
    font_sz = max(14, int(round(26 * s)))
    font = load_cached_font(FONT_EXTRABOLD, font_sz)
    probe = Image.new("RGBA", (16, 16))
    d0 = ImageDraw.Draw(probe)
    while font_sz > 12:
        font = load_cached_font(FONT_EXTRABOLD, font_sz)
        bx = d0.textbbox((0, 0), clean, font=font)
        if (bx[2] - bx[0]) <= max_w - max(16, int(round(28 * s))):
            break
        font_sz -= 2
    bx = d0.textbbox((0, 0), clean, font=font)
    probe.close()

    pad_x = max(10, int(round(16 * s)))
    pad_y = max(5, int(round(9 * s)))
    bw = min(max_w, (bx[2] - bx[0]) + pad_x * 2)
    bh = min(max_h, (bx[3] - bx[1]) + pad_y * 2)
    img = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if is_twist:
        fill = (217, 35, 46, 238)
        border = (250, 204, 21, 225)
        txt_col = (255, 255, 255, 255)
    else:
        fill = (250, 204, 21, 240)
        border = (14, 17, 24, 210)
        txt_col = (14, 17, 24, 255)
    d.rounded_rectangle(
        (0, 0, bw - 1, bh - 1),
        radius=max(8, bh // 2),
        fill=fill,
        outline=border,
        width=max(1, int(round(2 * s))),
    )
    tx = max(4, (bw - (bx[2] - bx[0])) // 2 - bx[0])
    ty = max(2, (bh - (bx[3] - bx[1])) // 2 - bx[1])
    d.text((tx, ty), clean, font=font, fill=txt_col)
    arr = np.asarray(img, dtype=np.uint16)
    img.close()
    rgb_u16 = arr[:, :, :3]
    a_u16 = (arr[:, :, 3:4] * 256) // 255
    return rgb_u16, a_u16, rx, ry


def _blit_stat_callout(
    frame: np.ndarray,
    baked_pill: tuple[np.ndarray, np.ndarray, int, int] | None,
    *,
    beat_local_s: float,
    height: int,
) -> None:
    if baked_pill is None:
        return
    rgb_u16, a_u16, rx, ry = baked_pill
    bh, bw = rgb_u16.shape[:2]
    fh, fw = frame.shape[:2]
    if rx < 0 or ry < 0 or rx + bw > fw or ry + bh > fh:
        return
    t_rel = min(1.0, max(0.0, float(beat_local_s) / 0.18))
    ease = 1.0 - (1.0 - t_rel) ** 3
    shift_y = int(round((1.0 - ease) * max(3, int(round(10 * (height / 1920.0))))))
    dy = max(0, min(fh - bh, ry + shift_y))
    alpha_scale = int(round(ease * 256))
    if alpha_scale <= 0:
        return
    eff_a = (a_u16 * alpha_scale) >> 8
    eff_inv = 256 - eff_a
    dst = frame[dy : dy + bh, rx : rx + bw].astype(np.uint16)
    frame[dy : dy + bh, rx : rx + bw] = ((rgb_u16 * eff_a + dst * eff_inv) >> 8).astype(np.uint8)


def _motion_params(motion_style: str, ease: float, *, is_static: bool) -> tuple[float, float]:
    """Trả về `(scale, pan_x_frac)` liên tục từ `ease ∈ [0, 1]` (0 snap-back)."""
    if not is_static:
        return 1.00 + 0.03 * ease, 0.0
    if motion_style in ("smooth_pan_right", "pan_right"):
        return 1.09, -0.035 + 0.070 * ease
    if motion_style in ("smooth_pull_out", "slow_pull_out"):
        return 1.085 - 0.085 * ease, 0.0
    if motion_style in ("smooth_pan_left", "pan_left"):
        return 1.09, 0.035 - 0.070 * ease
    return 1.00 + 0.085 * ease, 0.0


def _affine_crop_stage_rgb(
    src_img: Image.Image,
    *,
    stage_w: int,
    stage_h: int,
    focus_xy: tuple[float, float],
    scale: float,
    pan_x_frac: float = 0.0,
) -> np.ndarray:
    """Sub-pixel AFFINE BICUBIC cover-crop quanh `focus_xy` với tọa độ thực float (khử rung)."""
    sw_in, sh_in = src_img.size
    stg_asp = stage_w / max(1, stage_h)
    src_asp = sw_in / max(1, sh_in)
    if src_asp >= stg_asp:
        base_h = float(sh_in)
        base_w = base_h * stg_asp
    else:
        base_w = float(sw_in)
        base_h = base_w / stg_asp

    eff_s = max(1.0, float(scale))
    crop_w = max(8.0, min(float(sw_in), base_w / eff_s))
    crop_h = max(8.0, min(float(sh_in), base_h / eff_s))
    cx = max(0.0, min(1.0, float(focus_xy[0]))) * float(sw_in) + float(pan_x_frac) * base_w
    cy = max(0.0, min(1.0, float(focus_xy[1]))) * float(sh_in)
    x0 = max(0.0, min(float(sw_in) - crop_w, cx - crop_w * 0.5))
    y0 = max(0.0, min(float(sh_in) - crop_h, cy - crop_h * 0.5))

    out = src_img.transform(
        (stage_w, stage_h),
        Image.Transform.AFFINE,
        (crop_w / float(stage_w), 0.0, x0, 0.0, crop_h / float(stage_h), y0),
        resample=Image.Resampling.BILINEAR,
    )
    try:
        return np.asarray(out, dtype=np.uint8).copy()
    finally:
        out.close()


def _compose_stage_into_frame(
    stage_rgb: np.ndarray,
    *,
    backdrop: BakedBackdrop,
    layout: LayoutSpec,
    is_wikimedia: bool,
    callout_active: bool = False,
    focus_xy: tuple[float, float] = (0.5, 0.5),
) -> np.ndarray:
    sx, sy, sw, sh = layout.stage_rect
    if layout.is_full_bleed:
        frame = stage_rgb.copy()
        if backdrop.full_bleed_hud is not None:
            hud_rgb, hud_a, hud_inv, y_lo, y_hi = backdrop.full_bleed_hud
            dst = frame[y_lo:y_hi, :, :].astype(np.uint16)
            frame[y_lo:y_hi, :, :] = ((hud_rgb * hud_a + dst * hud_inv) >> 8).astype(np.uint8)
    else:
        frame = backdrop.backdrop_rgb.copy()
        if backdrop.stage_mask_u16 is not None and backdrop.stage_inv_u16 is not None:
            dst = frame[sy : sy + sh, sx : sx + sw].astype(np.uint16)
            blended = (
                stage_rgb.astype(np.uint16) * backdrop.stage_mask_u16 + dst * backdrop.stage_inv_u16
            ) >> 8
            frame[sy : sy + sh, sx : sx + sw] = blended.astype(np.uint8)
        else:
            frame[sy : sy + sh, sx : sx + sw] = stage_rgb

    if callout_active:
        im = Image.fromarray(frame, mode="RGB")
        try:
            rx = sx + int(round(focus_xy[0] * sw))
            ry = sy + int(round(focus_xy[1] * sh))
            if backdrop.callout_reticle is not None:
                rw = max(84, int(round(180 * (layout.width / 1080.0))))
                ret = backdrop.callout_reticle.resize((rw, rw), Image.Resampling.BILINEAR)
                im.paste(ret, (rx - rw // 2, ry - rw // 2), ret)
                ret.close()
            else:
                rad = max(44, int(round(88 * (layout.width / 1080.0))))
                ImageDraw.Draw(im).ellipse(
                    (rx - rad, ry - rad, rx + rad, ry + rad), outline=(255, 77, 87), width=5
                )
            frame = np.asarray(im, dtype=np.uint8).copy()
        finally:
            im.close()

    if is_wikimedia:
        bx, by = backdrop.wiki_badge_xy
        bh, bw = backdrop.wiki_badge_rgb_u16.shape[:2]
        dst = frame[by : by + bh, bx : bx + bw].astype(np.uint16)
        blended = (
            backdrop.wiki_badge_rgb_u16 * backdrop.wiki_badge_a_u16
            + dst * backdrop.wiki_badge_inv_u16
        ) >> 8
        frame[by : by + bh, bx : bx + bw] = blended.astype(np.uint8)
    return frame


def _prepare_wikimedia_image(img_path: Path, stage_w: int, stage_h: int) -> Image.Image:
    pad_w = max(320, int(round(stage_w * 1.15)) & ~1)
    pad_h = max(240, int(round(stage_h * 1.15)) & ~1)
    with Image.open(img_path) as im:
        rgb = im.convert("RGB")
        try:
            scale = max(pad_w / max(1, rgb.width), pad_h / max(1, rgb.height))
            nw = max(pad_w, int(round(rgb.width * scale)))
            nh = max(pad_h, int(round(rgb.height * scale)))
            return rgb.resize((nw, nh), Image.Resampling.LANCZOS)
        finally:
            rgb.close()


def _extract_static_shot_image(
    source_path: Path, t_sec: float, stage_w: int, stage_h: int
) -> Image.Image:
    """Trích 1 khung hình sắc nét cho cảnh tĩnh để chạy AFFINE 60fps không giật/không bleed."""
    pad_w = max(320, int(round(stage_w * 1.15)) & ~1)
    pad_h = max(240, int(round(stage_h * 1.15)) & ~1)
    for attempt_t in (max(0.0, float(t_sec)), max(0.0, float(t_sec) - 0.5)):
        arr = extract_frame_rgb(
            source_path,
            attempt_t,
            width=pad_w,
            height=pad_h,
            scale_mode="crop",
            flags="lanczos",
            timeout=10.0,
        )
        if arr is not None:
            return Image.fromarray(arr, mode="RGB")
    return Image.new("RGB", (pad_w, pad_h), (18, 22, 30))


def _resolve_subclip_camera(
    sc: MediaSubClip,
    beat: MediaBeatSpec,
    u: float,
    *,
    is_static: bool,
    continuous_from_prev: bool,
    prev_end_scale: float,
) -> tuple[float, float, tuple[float, float]]:
    ease = 0.5 - 0.5 * math.cos(math.pi * u)
    if continuous_from_prev and not is_static:
        base_s = max(1.0, prev_end_scale)
        return min(1.055, base_s + 0.015 * ease), 0.0, beat.focus_xy
    if beat.impact_fx == "punch_zoom_shake":
        mono_ease = 1.0 - (1.0 - u) ** 3
        return 1.00 + 0.095 * mono_ease, 0.0, beat.focus_xy
    scale_v, pan_x = _motion_params(sc.motion_style, ease, is_static=is_static)
    focus_xy = (
        beat.focus_xy if beat.impact_fx in ("slow_push_in", "freeze_red_callout") else (0.5, 0.5)
    )
    return scale_v, pan_x, focus_xy


def _emit_subclip_frames(
    sc: MediaSubClip,
    beat: MediaBeatSpec,
    *,
    seg_frames: int,
    emitted_start: int,
    fps: int,
    media_plan: MediaPlan,
    layout: LayoutSpec,
    backdrop: BakedBackdrop,
    k_cache: KaraokePillCache,
    phrases: Sequence[KaraokePhrase],
    prev_stage_rgb: np.ndarray | None,
    prev_sc: MediaSubClip | None,
    prev_end_scale: float,
    enc_stdin,
    profiler: ProcessTreeProfiler | None = None,
    stat_pill: tuple[np.ndarray, np.ndarray, int, int] | None = None,
    beat_frame_offset: int = 0,
) -> tuple[np.ndarray | None, float]:
    _, _, sw, sh = layout.stage_rect
    is_wiki = (
        sc.visual_source == "wikimedia_photo"
        and bool(sc.image_path)
        and Path(sc.image_path).is_file()
    )
    continuous_from_prev = (
        prev_sc is not None
        and prev_sc.visual_source == "source_video"
        and sc.visual_source == "source_video"
        and not prev_sc.is_static_clip
        and not sc.is_static_clip
        and abs(sc.src_start - prev_sc.src_end) <= 0.08
    )
    do_trans = prev_stage_rgb is not None and not continuous_from_prev
    trans_len = (
        transition_frame_count(fps, is_full_bleed=layout.is_full_bleed, seg_frames=seg_frames)
        if do_trans
        else 0
    )
    last_stage: np.ndarray | None = None
    last_scale = 1.0

    # Nhánh 1: Ảnh Wikimedia hoặc shot tĩnh (`is_static_clip=True`) -> 1 ảnh gốc + AFFINE 60fps
    if is_wiki or sc.is_static_clip:
        if is_wiki and sc.image_path:
            src_img = _prepare_wikimedia_image(Path(sc.image_path), sw, sh)
        else:
            t_mid = (sc.src_start + sc.src_end) * 0.5
            src_img = _extract_static_shot_image(media_plan.source_path, t_mid, sw, sh)
        try:
            for cf in range(seg_frames):
                u = cf / max(1.0, float(seg_frames - 1))
                scale_v, pan_x, focus_xy = _resolve_subclip_camera(
                    sc,
                    beat,
                    u,
                    is_static=True,
                    continuous_from_prev=False,
                    prev_end_scale=prev_end_scale,
                )
                last_scale = scale_v
                stage_arr = _affine_crop_stage_rgb(
                    src_img,
                    stage_w=sw,
                    stage_h=sh,
                    focus_xy=focus_xy,
                    scale=scale_v,
                    pan_x_frac=pan_x,
                )
                if trans_len > 0 and cf < trans_len and prev_stage_rgb is not None:
                    stage_arr = apply_stage_transition(
                        prev_stage_rgb,
                        stage_arr,
                        frame_idx=cf,
                        total_trans_frames=trans_len,
                        is_full_bleed=layout.is_full_bleed,
                    )
                last_stage = stage_arr
                frame = _compose_stage_into_frame(
                    stage_arr, backdrop=backdrop, layout=layout, is_wikimedia=is_wiki
                )
                if stat_pill is not None:
                    _blit_stat_callout(
                        frame,
                        stat_pill,
                        beat_local_s=(beat_frame_offset + cf) / float(fps),
                        height=layout.height,
                    )
                k_cache.blit_at_time(frame, phrases, (emitted_start + cf) / float(fps))
                enc_stdin.write(frame.tobytes())
        finally:
            src_img.close()
        return (last_stage.copy() if last_stage is not None else prev_stage_rgb), last_scale

    # Nhánh 2: Video nguồn có chuyển động thật -> passthrough nhanh 60fps, chỉ AFFINE khi FX/EOF
    needs_camera_affine = beat.impact_fx in ("punch_zoom_shake", "slow_push_in")
    if needs_camera_affine:
        pad_k = min(1.10, 1280.0 / max(1, sw), 2160.0 / max(1, sh))
        dec_w = max(320, int(round(sw * pad_k)) & ~1)
        dec_h = max(240, int(round(sh * pad_k)) & ~1)
    else:
        dec_w, dec_h = sw, sh
    frame_bytes = dec_w * dec_h * 3
    clip_span = max(0.10, (sc.src_end - sc.src_start) - 0.04)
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
        f"{max(0.0, sc.src_start):.3f}",
        "-t",
        f"{clip_span:.3f}",
        "-i",
        str(media_plan.source_path),
        "-vf",
        (
            f"setpts=(PTS-STARTPTS)/{sc.speed_factor:.5f},fps={fps},"
            f"scale={dec_w}:{dec_h}:force_original_aspect_ratio=increase:flags=bilinear,"
            f"crop={dec_w}:{dec_h}"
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
    if profiler is not None:
        profiler.track_proc(dec_proc)
    last_rgb = np.zeros((dec_h, dec_w, 3), dtype=np.uint8)
    eof = False
    eof_start_cf: int | None = None
    freeze_cnt = (
        min(seg_frames, max(0, int(round(beat.freeze_dur_s * fps))))
        if (beat.impact_fx == "freeze_red_callout" and beat.freeze_dur_s > 0)
        else 0
    )
    freeze_st = (
        max(0, min(seg_frames - freeze_cnt, int(round(float(beat.freeze_at_local_s or 0.0) * fps))))
        if freeze_cnt > 0
        else -1
    )
    frozen_rgb: np.ndarray | None = None

    try:
        assert dec_proc.stdout is not None
        for cf in range(seg_frames):
            in_freeze = freeze_cnt > 0 and freeze_st <= cf < freeze_st + freeze_cnt
            if in_freeze:
                if frozen_rgb is None:
                    chunk = dec_proc.stdout.read(frame_bytes)
                    if len(chunk) == frame_bytes:
                        last_rgb = np.frombuffer(chunk, dtype=np.uint8).reshape((dec_h, dec_w, 3))
                    frozen_rgb = last_rgb.copy()
                cur_rgb = frozen_rgb
            else:
                if not eof:
                    chunk = dec_proc.stdout.read(frame_bytes)
                    if len(chunk) == frame_bytes:
                        last_rgb = np.frombuffer(chunk, dtype=np.uint8).reshape((dec_h, dec_w, 3))
                    else:
                        eof = True
                        eof_start_cf = cf
                cur_rgb = last_rgb

            u = cf / max(1.0, float(seg_frames - 1))
            if needs_camera_affine or eof_start_cf is not None:
                scale_v, pan_x, focus_xy = _resolve_subclip_camera(
                    sc,
                    beat,
                    u,
                    is_static=False,
                    continuous_from_prev=continuous_from_prev,
                    prev_end_scale=prev_end_scale,
                )
                if eof_start_cf is not None and not in_freeze:
                    eof_u = (cf - eof_start_cf) / max(1.0, float(seg_frames - eof_start_cf))
                    scale_v = max(
                        scale_v,
                        min(1.09, scale_v + 0.055 * (0.5 - 0.5 * math.cos(math.pi * eof_u))),
                    )
                last_scale = scale_v

                cur_img = Image.fromarray(cur_rgb, mode="RGB")
                try:
                    stage_arr = _affine_crop_stage_rgb(
                        cur_img,
                        stage_w=sw,
                        stage_h=sh,
                        focus_xy=focus_xy,
                        scale=scale_v,
                        pan_x_frac=pan_x,
                    )
                finally:
                    cur_img.close()
            else:
                last_scale = 1.0
                stage_arr = cur_rgb

            if trans_len > 0 and cf < trans_len and prev_stage_rgb is not None:
                stage_arr = apply_stage_transition(
                    prev_stage_rgb,
                    stage_arr,
                    frame_idx=cf,
                    total_trans_frames=trans_len,
                    is_full_bleed=layout.is_full_bleed,
                )
            last_stage = stage_arr
            frame = _compose_stage_into_frame(
                stage_arr,
                backdrop=backdrop,
                layout=layout,
                is_wikimedia=False,
                callout_active=in_freeze,
                focus_xy=beat.focus_xy,
            )
            if stat_pill is not None:
                _blit_stat_callout(
                    frame,
                    stat_pill,
                    beat_local_s=(beat_frame_offset + cf) / float(fps),
                    height=layout.height,
                )
            k_cache.blit_at_time(frame, phrases, (emitted_start + cf) / float(fps))
            enc_stdin.write(frame.tobytes())
            if profiler is not None and cf % 30 == 0:
                profiler.sample()
    finally:
        if dec_proc.stdout is not None:
            dec_proc.stdout.close()
        if dec_proc.poll() is None:
            dec_proc.kill()
        dec_proc.wait()
    return (last_stage.copy() if last_stage is not None else prev_stage_rgb), last_scale


def stream_viralls_video(
    media_plan: MediaPlan,
    style: VirallsStyle,
    out_video_mp4: Path,
    *,
    layout: LayoutSpec,
    backdrop: BakedBackdrop,
    karaoke_phrases: Sequence[KaraokePhrase] = (),
    fps: int = 60,
) -> RenderManifest:
    """Stream toàn bộ 60fps RGB24 vào FFmpeg encoder clamped, trả `RenderManifest` bất biến."""
    out = Path(out_video_mp4)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out.with_name(f"{out.stem}.tmp.mp4")

    t0 = time.perf_counter()
    profiler = ProcessTreeProfiler()

    total_frames = max(1, int(round(media_plan.total_duration_sec * fps)))
    enc_proc = open_rawvideo_encoder_pipe(
        tmp_out, width=layout.width, height=layout.height, fps=fps
    )
    profiler.track_proc(enc_proc)
    k_cache = KaraokePillCache(layout)

    emitted = 0
    prev_stage: np.ndarray | None = None
    prev_sc: MediaSubClip | None = None
    prev_end_scale = 1.0
    used_stat_callout = False
    try:
        assert enc_proc.stdin is not None
        for beat in media_plan.beats:
            if emitted >= total_frames:
                break
            cum_target = min(total_frames, int(round(beat.timeline_end * fps)))
            beat_frames = max(0, cum_target - emitted)
            if beat_frames <= 0:
                continue
            stat_pill = (
                _bake_stat_callout_pill(
                    beat.stat_callout,
                    layout,
                    is_twist=(beat.slot_type == "twist_reveal"),
                )
                if beat.stat_callout
                else None
            )
            if stat_pill is not None:
                used_stat_callout = True
            durs = [sc.timeline_dur for sc in beat.subclips]
            tot_d = max(0.05, sum(durs))
            counts: list[int] = []
            acc = 0
            for idx_s, d_s in enumerate(durs):
                cf = (
                    max(0, beat_frames - acc)
                    if idx_s == len(durs) - 1
                    else max(1, min(beat_frames - acc, int(round(beat_frames * (d_s / tot_d)))))
                )
                counts.append(cf)
                acc += cf
            seg_emitted = emitted
            beat_frame_offset = 0
            for sc, cf in zip(beat.subclips, counts, strict=True):
                if cf <= 0:
                    continue
                prev_stage, prev_end_scale = _emit_subclip_frames(
                    sc,
                    beat,
                    seg_frames=cf,
                    emitted_start=seg_emitted,
                    fps=fps,
                    media_plan=media_plan,
                    layout=layout,
                    backdrop=backdrop,
                    k_cache=k_cache,
                    phrases=karaoke_phrases,
                    prev_stage_rgb=prev_stage,
                    prev_sc=prev_sc,
                    prev_end_scale=prev_end_scale,
                    enc_stdin=enc_proc.stdin,
                    profiler=profiler,
                    stat_pill=stat_pill,
                    beat_frame_offset=beat_frame_offset,
                )
                prev_sc = sc
                seg_emitted += cf
                beat_frame_offset += cf
            emitted += beat_frames
            profiler.sample()

        enc_proc.stdin.close()
        stderr = enc_proc.stderr.read().decode("utf-8", errors="replace") if enc_proc.stderr else ""
        rc = enc_proc.wait()
        if rc != 0:
            raise RuntimeError(f"FFmpeg encode lỗi (rc={rc}): {stderr[-300:]}")
        os.replace(tmp_out, out)
    finally:
        if enc_proc.poll() is None:
            enc_proc.kill()
            enc_proc.wait()
        tmp_out.unlink(missing_ok=True)

    profiler.sample()
    wall_s = round(max(0.01, time.perf_counter() - t0), 3)
    eff_fps = round(emitted / wall_s, 2)
    return RenderManifest(
        video_path=out,
        layout_mode=style.frame_layout,
        stage_rect=layout.stage_rect,
        center_x=layout.center_x,
        text_left=layout.text_left,
        text_right=layout.text_right,
        overlays_used=tuple(
            dict.fromkeys(
                [
                    *backdrop.overlays_used,
                    *(["stat_callout"] if used_stat_callout else []),
                ]
            )
        ),
        render_wall_s=wall_s,
        render_fps=eff_fps,
        peak_cpu_pct=round(profiler.peak_cpu_pct, 2),
        peak_rss_mb=round(profiler.peak_rss_mb, 2),
    )
