"""VirallsPreflightGate: kiểm định kỹ thuật, Safe-Zone & dựng Storyboard 1 trang (< 2000ms)."""

from __future__ import annotations

import concurrent.futures
import math
import subprocess
import time
from pathlib import Path
from typing import Literal

from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import WINDOWS_LOW_PRIO_FLAGS, probe_media_info
from hbt.shared.pillow_utils import load_cached_font
from hbt.viralls.effects import (
    FONT_BOLD,
    FONT_EXTRABOLD,
    GOLD_ACCENT_HEX,
    RED_CALLOUT_HEX,
    _fit_font_and_wrap,
    compute_safe_zone,
)
from hbt.viralls.models import (
    STRONG_IMPACT_FX,
    VirallsProject,
    pacing_budget_for_beats,
)
from hbt.viralls.timelock import TimeLockPlan
from hbt.viralls.vision_director import compute_three_act_stats


class PreflightIssue(BaseModel):
    """Một cảnh báo hoặc lỗi chặn xuất của VirallsPreflightGate."""

    level: Literal["error", "warn"] = "error"
    code: str
    beat_id: str | None = None
    message: str


class PreflightReport(BaseModel):
    """Báo cáo kiểm định trước khi dựng kèm đường dẫn Storyboard Contact Sheet 1 trang."""

    ok: bool
    issues: list[PreflightIssue] = Field(default_factory=list)
    storyboard_path: Path | None = None
    elapsed_ms: float = 0.0
    beat_count: int = 0
    total_duration_sec: float = 0.0


def _sample_frame_rgb(
    source_path: Path,
    t_sec: float,
    tile_w: int,
    tile_h: int,
) -> Image.Image:
    """Fast-seek 1 khung tại `t_sec` bằng FFmpeg (clamp 1 thread, low-prio) vào RAM."""
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{max(0.0, float(t_sec)):.3f}",
        "-i",
        str(source_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease:flags=bilinear,"
        f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=0x0B0D12",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    expected = tile_w * tile_h * 3
    try:
        pr = subprocess.run(
            cmd,
            capture_output=True,
            timeout=5.0,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        if pr.returncode == 0 and len(pr.stdout) >= expected:
            return Image.frombytes("RGB", (tile_w, tile_h), pr.stdout[:expected])
    except Exception:
        pass
    return Image.new("RGB", (tile_w, tile_h), (18, 22, 30))


def _build_storyboard_sheet(
    items: list[dict[str, object]],
    source_path: Path,
    out_path: Path,
) -> Path | None:
    if not items or not source_path.is_file():
        return None

    info = probe_media_info(source_path)
    src_w = info.width or 720
    src_h = info.height or 1280
    tile_w = 240
    tile_h = max(160, min(420, int(round(tile_w * (src_h / max(1, src_w))))))
    if tile_h % 2 == 1:
        tile_h += 1

    sample_times = [float(it["sample_t"]) for it in items]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        frames = list(
            pool.map(lambda t: _sample_frame_rgb(source_path, t, tile_w, tile_h), sample_times)
        )

    n = len(items)
    cols = min(5, max(2, n))
    rows = max(1, math.ceil(n / cols))
    header_h = 34
    footer_h = 46
    card_w = tile_w + 16
    card_h = tile_h + header_h + footer_h
    pad = 14
    sheet_w = cols * card_w + pad * 2
    sheet_h = 48 + rows * card_h + pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), (11, 13, 18))
    draw = ImageDraw.Draw(sheet)
    f_head = load_cached_font(FONT_EXTRABOLD, 18)
    f_tag = load_cached_font(FONT_BOLD, 13)
    f_sub = load_cached_font(FONT_BOLD, 12)
    draw.text(
        (pad, 14),
        f"VIRALLS PREFLIGHT STORYBOARD • {n} BEATS",
        font=f_head,
        fill=(*GOLD_ACCENT_HEX,),
    )

    for idx, (item, thumb) in enumerate(zip(items, frames, strict=True)):
        c = idx % cols
        r = idx // cols
        x0 = pad + c * card_w
        y0 = 48 + r * card_h

        # Nền thẻ beat
        draw.rounded_rectangle(
            (x0 + 4, y0 + 4, x0 + card_w - 4, y0 + card_h - 4),
            radius=10,
            fill=(22, 26, 36),
            outline=(56, 64, 82),
            width=1,
        )

        # Header beat
        bid = str(item["id"])
        role = str(item["role"])
        intensity = int(item["intensity"])  # type: ignore[arg-type]
        fx = str(item["impact_fx"])
        draw.text(
            (x0 + 10, y0 + 10),
            f"{bid} · {role} · I{intensity}",
            font=f_tag,
            fill=(255, 255, 255),
        )
        fx_color = RED_CALLOUT_HEX if fx in STRONG_IMPACT_FX else (148, 163, 184)
        fx_short = fx[:11]
        fx_w = draw.textbbox((0, 0), fx_short, font=f_sub)[2]
        draw.text((x0 + card_w - fx_w - 10, y0 + 11), fx_short, font=f_sub, fill=fx_color)

        # Thumbnail + vòng ngắm focus_xy
        tx, ty = x0 + 8, y0 + header_h
        sheet.paste(thumb, (tx, ty))
        thumb.close()

        fx_x, fx_y = item["focus_xy"]  # type: ignore[misc]
        rx = tx + int(round(float(fx_x) * tile_w))
        ry = ty + int(round(float(fx_y) * tile_h))
        draw.ellipse((rx - 14, ry - 14, rx + 14, ry + 14), outline=RED_CALLOUT_HEX, width=3)
        draw.ellipse((rx - 3, ry - 3, rx + 3, ry + 3), fill=GOLD_ACCENT_HEX)

        # Footer mốc cắt & thời lượng
        s_t = float(item["eff_start"])  # type: ignore[arg-type]
        e_t = float(item["eff_end"])  # type: ignore[arg-type]
        dur = float(item["dur"])  # type: ignore[arg-type]
        fy = ty + tile_h + 8
        draw.text(
            (x0 + 10, fy),
            f"[{s_t:.2f}s - {e_t:.2f}s]  ({dur:.2f}s)",
            font=f_sub,
            fill=(226, 232, 240),
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=85, optimize=True)
    sheet.close()
    return out_path


def run_viralls_preflight(
    project: VirallsProject,
    source_path: Path,
    plan: TimeLockPlan | None = None,
    *,
    out_dir: Path | None = None,
) -> PreflightReport:
    """Kiểm định credit, biên beat, PacingGovernor, Safe-Zone & dựng Storyboard 1 trang."""
    t0 = time.perf_counter()
    issues: list[PreflightIssue] = []
    src = Path(source_path)

    if not (project.style.credit_label or "").strip():
        issues.append(
            PreflightIssue(
                level="error",
                code="MISSING_CREDIT",
                message="Thiếu nhãn nguồn `credit_label` bắt buộc.",
            )
        )

    if project.script_meta.used_fallback:
        reason = (project.script_meta.fallback_reason or "").strip()
        suffix = f" ({reason})" if reason else ""
        issues.append(
            PreflightIssue(
                level="warn",
                code="FALLBACK_SCRIPT_USED",
                message=f"Kịch bản hiện tại được sinh bằng chế độ dự phòng offline{suffix}.",
            )
        )

    src_dur = float(project.source.duration_sec or 0.0)
    if not src.is_file():
        issues.append(
            PreflightIssue(
                level="error",
                code="MISSING_SOURCE",
                message=f"Không tìm thấy video nguồn: {src}",
            )
        )
    else:
        probed = probe_media_info(src)
        if probed.duration_s > 0.0:
            src_dur = probed.duration_s

    if src_dur <= 0.0:
        issues.append(
            PreflightIssue(
                level="error",
                code="INVALID_SOURCE_DURATION",
                message="Thời lượng video nguồn phải > 0 giây.",
            )
        )

    items_src = plan.beats if plan is not None else project.beats
    if not items_src:
        issues.append(
            PreflightIssue(
                level="error",
                code="EMPTY_BEATS",
                message="Kịch bản Viralls chưa có beat nào.",
            )
        )

    safe_l, _, safe_r, _ = compute_safe_zone(1080, 1920)
    safe_w = safe_r - safe_l

    # Kiểm Safe-Zone cho headline & credit_label
    if project.style.frame_layout == "headline_frame" and project.style.headline_text.strip():
        _, lines = _fit_font_and_wrap(
            project.style.headline_text.strip().upper(),
            FONT_EXTRABOLD,
            max_width=safe_w - 28,
            start_size=46,
            min_size=26,
            max_lines=2,
        )
        if len(" ".join(lines)) < len(project.style.headline_text.strip()) - 6:
            issues.append(
                PreflightIssue(
                    level="error",
                    code="SAFE_ZONE_OVERFLOW",
                    message="Tiêu đề `headline_text` quá dài, bị tràn khỏi Safe-Zone 2 dòng.",
                )
            )

    if len(project.style.credit_label.strip()) > 64:
        issues.append(
            PreflightIssue(
                level="error",
                code="SAFE_ZONE_OVERFLOW",
                message="Nhãn nguồn `credit_label` vượt quá 64 ký tự Safe-Zone.",
            )
        )

    n_five = 0
    n_freeze = 0
    prev_fx: str | None = None
    storyboard_items: list[dict[str, object]] = []
    total_dur = 0.0

    banned_set = {
        str(x).strip().upper() for x in (project.source.banned_shot_ids or []) if str(x).strip()
    }
    banned_intervals = [
        (s.start, s.end, s.shot_id)
        for s in (project.source.shots or [])
        if s.shot_id.upper() in banned_set
    ]
    host_speech_intervals = [
        (s.start, s.end, s.shot_id)
        for s in (project.source.shots or [])
        if s.audio_tag == "host_speech"
    ]

    for item in items_src:
        bid = item.beat_id if plan is not None else item.id  # type: ignore[union-attr]
        eff_s = item.eff_src_start if plan is not None else item.src_start  # type: ignore[union-attr]
        eff_e = item.eff_src_end if plan is not None else item.src_end  # type: ignore[union-attr]
        dur = item.duration_sec if plan is not None else max(0.0, eff_e - eff_s)  # type: ignore[union-attr]
        total_dur += dur

        clips = (
            list(getattr(item, "shot_clips", None) or getattr(item, "clips", None) or [])
            if plan is not None
            else []
        )
        intervals = [(c.src_start, c.src_end) for c in clips] if clips else [(eff_s, eff_e)]

        hit_banned: list[str] = []
        hit_seen: set[str] = set()
        for cs, ce in intervals:
            if src_dur > 0.0 and (cs < 0.0 or ce > src_dur + 0.05 or ce <= cs):
                issues.append(
                    PreflightIssue(
                        level="error",
                        code="INVALID_BEAT_BOUNDS",
                        beat_id=bid,
                        message=f"Mốc cắt [{cs:.2f}, {ce:.2f}] vượt ngoài [0, {src_dur:.2f}].",
                    )
                )
            for bs_s, bs_e, bs_id in banned_intervals:
                if min(ce, bs_e) - max(cs, bs_s) > 0.02 and bs_id not in hit_seen:
                    hit_seen.add(bs_id)
                    hit_banned.append(bs_id)
        if hit_banned:
            issues.append(
                PreflightIssue(
                    level="warn",
                    code="BANNED_SHOT_OVERLAP",
                    beat_id=bid,
                    message=f"{bid} chạm shot {', '.join(hit_banned)}",
                )
            )
        if item.orig_audio_mode == "pause_listen" and host_speech_intervals:
            hit_host_speech = [
                hs_id
                for cs, ce in intervals
                for hs_s, hs_e, hs_id in host_speech_intervals
                if min(ce, hs_e) - max(cs, hs_s) > 0.05
            ]
            if hit_host_speech:
                issues.append(
                    PreflightIssue(
                        level="warn",
                        code="PAUSE_LISTEN_ON_HOST_SPEECH",
                        beat_id=bid,
                        message=(
                            f"{bid} đặt pause_listen trên shot có lời host "
                            f"({', '.join(dict.fromkeys(hit_host_speech))})."
                        ),
                    )
                )
        if dur < 0.8:
            issues.append(
                PreflightIssue(
                    level="error",
                    code="INVALID_BEAT_BOUNDS",
                    beat_id=bid,
                    message=f"Thời lượng beat {dur:.2f}s nhỏ hơn mức tối thiểu 0.80s.",
                )
            )

        fx, fy = item.focus_xy
        if not (0.05 <= fx <= 0.95 and 0.05 <= fy <= 0.95):
            issues.append(
                PreflightIssue(
                    level="error",
                    code="FOCUS_OUT_OF_SAFE_BOUNDS",
                    beat_id=bid,
                    message=f"Tọa độ focus_xy={item.focus_xy} nằm ngoài vùng [0.05, 0.95].",
                )
            )

        if item.intensity == 5:
            n_five += 1
        if item.impact_fx == "freeze_red_callout":
            n_freeze += 1
            if item.callout_text and len(item.callout_text.strip()) > 32:
                issues.append(
                    PreflightIssue(
                        level="error",
                        code="SAFE_ZONE_OVERFLOW",
                        beat_id=bid,
                        message="Chữ callout_text vượt quá 32 ký tự Safe-Zone.",
                    )
                )
        if prev_fx in STRONG_IMPACT_FX and item.impact_fx in STRONG_IMPACT_FX:
            issues.append(
                PreflightIssue(
                    level="error",
                    code="PACING_VIOLATION",
                    beat_id=bid,
                    message="Hai beat liên tiếp không được cùng dùng impact_fx mạnh.",
                )
            )
        prev_fx = item.impact_fx

        sample_t = eff_s + max(0.0, eff_e - eff_s) * float(item.impact_offset_ratio)
        storyboard_items.append(
            {
                "id": bid,
                "role": item.beat_role,
                "intensity": item.intensity,
                "impact_fx": item.impact_fx,
                "focus_xy": item.focus_xy,
                "eff_start": eff_s,
                "eff_end": eff_e,
                "dur": dur,
                "sample_t": sample_t,
            }
        )

    max_five, max_freeze = pacing_budget_for_beats(
        len(items_src), project.style.target_duration_preset
    )
    if n_five > max_five:
        issues.append(
            PreflightIssue(
                level="error",
                code="PACING_VIOLATION",
                message=f"Số beat intensity == 5 ({n_five}) vượt trần {max_five}.",
            )
        )
    if n_freeze > max_freeze:
        issues.append(
            PreflightIssue(
                level="error",
                code="PACING_VIOLATION",
                message=f"Số beat freeze_red_callout ({n_freeze}) vượt trần {max_freeze}.",
            )
        )

    if len(items_src) >= 4:
        act_stats = compute_three_act_stats(items_src, project.style.target_duration_preset)
        if act_stats["act3_underweight"]:
            issues.append(
                PreflightIssue(
                    level="warn",
                    code="ACT3_UNDERWEIGHT",
                    message=(
                        f"Hồi 3 mới chiếm {act_stats['act3_pct']:.1f}% "
                        f"({act_stats['act3_beats']} beat), "
                        f"dưới chuẩn 28–38% (>= {act_stats['min_act3_beats']} beat)."
                    ),
                )
            )
        if act_stats["duration_exceeded"]:
            issues.append(
                PreflightIssue(
                    level="warn",
                    code="DURATION_CAP_EXCEEDED",
                    message=(
                        f"Tổng thời lượng {act_stats['total_sec']:.1f}s vượt trần "
                        f"{act_stats['max_dur_sec']:.0f}s của gói "
                        f"{project.style.target_duration_preset}."
                    ),
                )
            )

    target_dir = (
        Path(out_dir)
        if out_dir is not None
        else (src.parent.parent if src.parent.name == "build" else src.parent)
    )
    sb_path = _build_storyboard_sheet(
        storyboard_items, src, target_dir / "preflight_contact_sheet.jpg"
    )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    has_errors = any(iss.level == "error" for iss in issues)
    return PreflightReport(
        ok=not has_errors,
        issues=issues,
        storyboard_path=sb_path,
        elapsed_ms=elapsed_ms,
        beat_count=len(items_src),
        total_duration_sec=round(plan.total_duration_sec if plan is not None else total_dur, 3),
    )
