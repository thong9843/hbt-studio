"""StreamRenderer — Chỉ đọc (MediaPlan + WhisperTimings + LayoutSpec) để xuất 60fps nhẹ RAM."""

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

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import WINDOWS_LOW_PRIO_FLAGS, open_rawvideo_encoder_pipe
from hbt.viralls.compositor.backdrop_baker import BakedBackdrop
from hbt.viralls.compositor.karaoke_cache import KaraokePillCache
from hbt.viralls.compositor.layout_spec import LayoutSpec
from hbt.viralls.contracts import (
    KaraokePhrase,
    MediaBeatSpec,
    MediaPlan,
    MediaSubClip,
    RenderManifest,
)
from hbt.viralls.models import VirallsStyle

logger = logging.getLogger(__name__)

CROSS_DISSOLVE_S = 0.10


def _motion_params(motion_style: str, ease: float) -> tuple[float, tuple[float, float]]:
    if motion_style == "pan_right":
        return 1.07, (0.42 + 0.16 * ease, 0.50)
    if motion_style == "slow_pull_out":
        return 1.09 - 0.08 * ease, (0.50, 0.50)
    if motion_style == "pan_left":
        return 1.07, (0.58 - 0.16 * ease, 0.50)
    return 1.00 + 0.08 * ease, (0.50, 0.50)


def _crop_stage_rgb(
    src_rgb: np.ndarray,
    *,
    stage_w: int,
    stage_h: int,
    focus_xy: tuple[float, float],
    scale: float,
) -> np.ndarray:
    """Cover-crop trên `src_rgb` quanh `focus_xy` và scale vừa khít `(stage_w, stage_h)`."""
    sh, sw = src_rgb.shape[:2]
    stg_asp = stage_w / max(1, stage_h)
    src_asp = sw / max(1, sh)
    if src_asp >= stg_asp:
        base_h = float(sh)
        base_w = base_h * stg_asp
    else:
        base_w = float(sw)
        base_h = base_w / stg_asp

    eff_s = max(1.0, float(scale))
    crop_w = max(8.0, min(float(sw), base_w / eff_s))
    crop_h = max(8.0, min(float(sh), base_h / eff_s))
    cx = max(0.0, min(1.0, float(focus_xy[0]))) * sw
    cy = max(0.0, min(1.0, float(focus_xy[1]))) * sh
    x0 = int(round(max(0.0, min(sw - crop_w, cx - crop_w * 0.5))))
    y0 = int(round(max(0.0, min(sh - crop_h, cy - crop_h * 0.5))))
    x1 = min(sw, max(x0 + 4, int(round(x0 + crop_w))))
    y1 = min(sh, max(y0 + 4, int(round(y0 + crop_h))))

    im = Image.fromarray(src_rgb[y0:y1, x0:x1], mode="RGB")
    try:
        resized = im.resize((stage_w, stage_h), Image.Resampling.BILINEAR)
        try:
            return np.asarray(resized, dtype=np.uint8).copy()
        finally:
            resized.close()
    finally:
        im.close()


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


def _blend_cross_dissolve(prev_rgb: np.ndarray, cur_rgb: np.ndarray, alpha: float) -> np.ndarray:
    w1 = int(round(max(0.0, min(1.0, alpha)) * 256.0))
    if w1 <= 0:
        return prev_rgb
    if w1 >= 256:
        return cur_rgb
    w0 = 256 - w1
    return ((prev_rgb.astype(np.uint16) * w0 + cur_rgb.astype(np.uint16) * w1) >> 8).astype(
        np.uint8
    )


def _prepare_wikimedia_rgb(img_path: Path, stage_w: int, stage_h: int) -> np.ndarray:
    pad_w = int(round(stage_w * 1.15))
    pad_h = int(round(stage_h * 1.15))
    with Image.open(img_path) as im:
        rgb = im.convert("RGB")
        try:
            scale = max(pad_w / max(1, rgb.width), pad_h / max(1, rgb.height))
            nw, nh = (
                max(pad_w, int(round(rgb.width * scale))),
                max(pad_h, int(round(rgb.height * scale))),
            )
            resized = rgb.resize((nw, nh), Image.Resampling.LANCZOS)
            try:
                return np.asarray(resized, dtype=np.uint8).copy()
            finally:
                resized.close()
        finally:
            rgb.close()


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
    dissolve_max: int,
    prev_stage_rgb: np.ndarray | None,
    last_shot_key: str | None,
    enc_stdin,
) -> tuple[np.ndarray | None, str]:
    _, _, sw, sh = layout.stage_rect
    shot_key = (
        f"wiki:{sc.image_path}" if sc.visual_source == "wikimedia_photo" else f"vid:{sc.shot_id}"
    )
    do_dissolve = prev_stage_rgb is not None and shot_key != last_shot_key
    dissolve_len = min(seg_frames // 2, dissolve_max) if do_dissolve else 0
    last_stage: np.ndarray | None = None

    if sc.visual_source == "wikimedia_photo" and sc.image_path and Path(sc.image_path).is_file():
        src_rgb = _prepare_wikimedia_rgb(Path(sc.image_path), sw, sh)
        for cf in range(seg_frames):
            u = cf / max(1.0, float(seg_frames - 1))
            ease = 0.5 - 0.5 * math.cos(math.pi * u)
            scale_v, focus_xy = _motion_params(sc.motion_style, ease)
            stage_arr = _crop_stage_rgb(
                src_rgb, stage_w=sw, stage_h=sh, focus_xy=focus_xy, scale=scale_v
            )
            if dissolve_len > 0 and cf < dissolve_len and prev_stage_rgb is not None:
                alpha = 0.5 - 0.5 * math.cos(math.pi * ((cf + 1) / float(dissolve_len + 1)))
                stage_arr = _blend_cross_dissolve(prev_stage_rgb, stage_arr, alpha)
            last_stage = stage_arr
            frame = _compose_stage_into_frame(
                stage_arr, backdrop=backdrop, layout=layout, is_wikimedia=True
            )
            k_cache.blit_at_time(frame, phrases, (emitted_start + cf) / float(fps))
            enc_stdin.write(frame.tobytes())
        return (last_stage.copy() if last_stage is not None else prev_stage_rgb), shot_key

    # Giải mã đoạn video nguồn giữ đúng tỷ lệ gốc (không bóp méo dọc/ngang)
    pad_k = min(1.10, 1280.0 / max(1, sw), 2160.0 / max(1, sh))
    dec_w = max(320, int(round(sw * pad_k)) & ~1)
    dec_h = max(240, int(round(sh * pad_k)) & ~1)
    frame_bytes = dec_w * dec_h * 3
    clip_span = max(0.25, (sc.src_end - sc.src_start) + 0.25)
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
    last_rgb = np.zeros((dec_h, dec_w, 3), dtype=np.uint8)
    eof = False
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
                cur_rgb = last_rgb

            u = cf / max(1.0, float(seg_frames - 1))
            ease = 0.5 - 0.5 * math.cos(math.pi * u)
            if beat.impact_fx == "punch_zoom_shake":
                scale_v, focus_xy = (
                    1.0 + 0.12 * math.sin(math.pi * min(1.0, u * 1.4)),
                    beat.focus_xy,
                )
            else:
                scale_v, focus_xy = _motion_params(sc.motion_style, ease)
                if beat.impact_fx == "slow_push_in":
                    focus_xy = beat.focus_xy

            stage_arr = _crop_stage_rgb(
                cur_rgb, stage_w=sw, stage_h=sh, focus_xy=focus_xy, scale=scale_v
            )
            if dissolve_len > 0 and cf < dissolve_len and prev_stage_rgb is not None:
                alpha = 0.5 - 0.5 * math.cos(math.pi * ((cf + 1) / float(dissolve_len + 1)))
                stage_arr = _blend_cross_dissolve(prev_stage_rgb, stage_arr, alpha)
            last_stage = stage_arr
            frame = _compose_stage_into_frame(
                stage_arr,
                backdrop=backdrop,
                layout=layout,
                is_wikimedia=False,
                callout_active=in_freeze,
                focus_xy=beat.focus_xy,
            )
            k_cache.blit_at_time(frame, phrases, (emitted_start + cf) / float(fps))
            enc_stdin.write(frame.tobytes())
    finally:
        if dec_proc.stdout is not None:
            dec_proc.stdout.close()
        if dec_proc.poll() is None:
            dec_proc.kill()
        dec_proc.wait()
    return (last_stage.copy() if last_stage is not None else prev_stage_rgb), shot_key


def _sample_proc_usage(
    proc_self: object | None,
    prev_cpu_s: float,
    prev_wall: float,
) -> tuple[float, float, float, float]:
    """Đo RSS (MB) và %CPU thật của tiến trình hiện tại qua `psutil` hoặc Win32 API."""
    now_w = time.perf_counter()
    if proc_self is not None:
        try:
            rss_mb = float(proc_self.memory_info().rss) / (1024.0 * 1024.0)  # type: ignore[attr-defined]
            cpu_p = float(proc_self.cpu_percent(interval=None)) / max(  # type: ignore[attr-defined]
                1, os.cpu_count() or 1
            )
            return rss_mb, cpu_p, prev_cpu_s, now_w
        except Exception:
            pass
    rss_mb = 0.0
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _MemCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = _MemCounters()
            pmc.cb = ctypes.sizeof(_MemCounters)
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.windll.psapi
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_MemCounters),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                rss_mb = float(pmc.PeakWorkingSetSize or pmc.WorkingSetSize) / (1024.0 * 1024.0)
        except Exception:
            rss_mb = 0.0
    t_now = os.times()
    cur_cpu = float(t_now.user + t_now.system)
    dw = max(0.05, now_w - prev_wall)
    ncpu = max(1, os.cpu_count() or 1)
    cpu_p = max(0.0, min(100.0, ((cur_cpu - prev_cpu_s) / dw / ncpu) * 100.0))
    return rss_mb, cpu_p, cur_cpu, now_w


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
    peak_cpu = 0.0
    peak_rss = 0.0
    t_init = os.times()
    prev_cpu_s = float(t_init.user + t_init.system)
    prev_wall = t0
    try:
        import psutil

        proc_self = psutil.Process(os.getpid())
        proc_self.cpu_percent(interval=None)
    except Exception:
        proc_self = None

    total_frames = max(1, int(round(media_plan.total_duration_sec * fps)))
    enc_proc = open_rawvideo_encoder_pipe(
        tmp_out, width=layout.width, height=layout.height, fps=fps
    )
    dissolve_max = max(2, int(round(CROSS_DISSOLVE_S * fps)))
    k_cache = KaraokePillCache(layout)

    emitted = 0
    prev_stage: np.ndarray | None = None
    last_shot_key: str | None = None
    try:
        assert enc_proc.stdin is not None
        for beat in media_plan.beats:
            if emitted >= total_frames:
                break
            cum_target = min(total_frames, int(round(beat.timeline_end * fps)))
            beat_frames = max(0, cum_target - emitted)
            if beat_frames <= 0:
                continue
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
            for sc, cf in zip(beat.subclips, counts, strict=True):
                if cf <= 0:
                    continue
                prev_stage, last_shot_key = _emit_subclip_frames(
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
                    dissolve_max=dissolve_max,
                    prev_stage_rgb=prev_stage,
                    last_shot_key=last_shot_key,
                    enc_stdin=enc_proc.stdin,
                )
                seg_emitted += cf
            emitted += beat_frames

            rss_mb, cpu_p, prev_cpu_s, prev_wall = _sample_proc_usage(
                proc_self, prev_cpu_s, prev_wall
            )
            peak_rss = max(peak_rss, rss_mb)
            peak_cpu = max(peak_cpu, cpu_p)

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

    wall_s = round(max(0.01, time.perf_counter() - t0), 3)
    eff_fps = round(emitted / wall_s, 2)
    return RenderManifest(
        video_path=out,
        layout_mode=style.frame_layout,
        stage_rect=layout.stage_rect,
        center_x=layout.center_x,
        text_left=layout.text_left,
        text_right=layout.text_right,
        overlays_used=backdrop.overlays_used,
        render_wall_s=wall_s,
        render_fps=eff_fps,
        peak_cpu_pct=round(peak_cpu, 2),
        peak_rss_mb=round(peak_rss, 2),
    )
