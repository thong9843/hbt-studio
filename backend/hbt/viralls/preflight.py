"""VirallsPreflightGate: kiểm định hợp đồng kỹ thuật, Safe-Zone `LayoutSpec` & Storyboard."""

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
from hbt.viralls.compositor.backdrop_baker import (
    CHAMPAGNE_GOLD_HEX,
    CRIMSON_HBT_HEX,
    FONT_BOLD,
    FONT_EXTRABOLD,
    _fit_font_and_wrap,
)
from hbt.viralls.compositor.layout_spec import compute_layout_spec
from hbt.viralls.contracts import MediaPlan
from hbt.viralls.director.blueprint import compute_three_act_stats
from hbt.viralls.models import STRONG_IMPACT_FX, VirallsProject, pacing_budget_for_beats


class PreflightIssue(BaseModel):
    level: Literal["error", "warn"] = "error"
    code: str
    beat_id: str | None = None
    message: str


class PreflightReport(BaseModel):
    ok: bool
    issues: list[PreflightIssue] = Field(default_factory=list)
    storyboard_path: Path | None = None
    elapsed_ms: float = 0.0
    beat_count: int = 0
    total_duration_sec: float = 0.0


def _sample_frame_rgb(source_path: Path, t_sec: float, tile_w: int, tile_h: int) -> Image.Image:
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
        (
            f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease:flags=bilinear,"
            f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=0x0B0D12"
        ),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    exp = tile_w * tile_h * 3
    try:
        pr = subprocess.run(
            cmd, capture_output=True, timeout=5.0, creationflags=WINDOWS_LOW_PRIO_FLAGS, check=False
        )
        if pr.returncode == 0 and len(pr.stdout) >= exp:
            return Image.frombytes("RGB", (tile_w, tile_h), pr.stdout[:exp])
    except Exception:
        pass
    return Image.new("RGB", (tile_w, tile_h), (18, 22, 30))


def _build_storyboard_sheet(
    items: list[dict[str, object]], source_path: Path, out_path: Path
) -> Path | None:
    if not items or not source_path.is_file():
        return None
    info = probe_media_info(source_path)
    tile_w = 240
    tile_h = max(
        160, min(420, int(round(tile_w * ((info.height or 1280) / max(1, info.width or 720)))))
    )
    tile_h += tile_h % 2
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        frames = list(
            pool.map(
                lambda t: _sample_frame_rgb(source_path, t, tile_w, tile_h),
                [float(it["sample_t"]) for it in items],
            )
        )
    n = len(items)
    cols, rows = min(5, max(2, n)), max(1, math.ceil(n / min(5, max(2, n))))
    card_w, card_h, pad = tile_w + 16, tile_h + 80, 14
    sheet = Image.new("RGB", (cols * card_w + pad * 2, 48 + rows * card_h + pad), (11, 13, 18))
    draw = ImageDraw.Draw(sheet)
    draw.text(
        (pad, 14),
        f"VIRALLS PREFLIGHT STORYBOARD • {n} BEATS",
        font=load_cached_font(FONT_EXTRABOLD, 18),
        fill=CHAMPAGNE_GOLD_HEX,
    )
    f_tag, f_sub = load_cached_font(FONT_BOLD, 13), load_cached_font(FONT_BOLD, 12)
    for idx, (item, thumb) in enumerate(zip(items, frames, strict=True)):
        x0, y0 = pad + (idx % cols) * card_w, 48 + (idx // cols) * card_h
        draw.rounded_rectangle(
            (x0 + 4, y0 + 4, x0 + card_w - 4, y0 + card_h - 4),
            radius=10,
            fill=(22, 26, 36),
            outline=(56, 64, 82),
            width=1,
        )
        draw.text(
            (x0 + 10, y0 + 10),
            f"{item['id']} · {item['role']} · I{item['intensity']}",
            font=f_tag,
            fill=(255, 255, 255),
        )
        tx, ty = x0 + 8, y0 + 34
        sheet.paste(thumb, (tx, ty))
        thumb.close()
        fx_x, fx_y = item["focus_xy"]  # type: ignore[misc]
        rx, ry = tx + int(round(float(fx_x) * tile_w)), ty + int(round(float(fx_y) * tile_h))
        draw.ellipse((rx - 12, ry - 12, rx + 12, ry + 12), outline=CRIMSON_HBT_HEX, width=3)
        draw.text(
            (x0 + 10, ty + tile_h + 8),
            f"[{float(item['eff_start']):.2f}-{float(item['eff_end']):.2f}s]"
            f" ({float(item['dur']):.2f}s)",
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
    plan: MediaPlan | None = None,
    *,
    out_dir: Path | None = None,
) -> PreflightReport:
    """Kiểm định credit, Safe-Zone `LayoutSpec`, PacingGovernor & dựng Storyboard 1 trang."""
    t0 = time.perf_counter()
    issues: list[PreflightIssue] = []
    src = Path(source_path)

    if not (project.style.credit_label or "").strip():
        issues.append(
            PreflightIssue(
                level="error", code="MISSING_CREDIT", message="Thiếu nhãn nguồn `credit_label`."
            )
        )
    if project.script_meta.used_fallback:
        issues.append(
            PreflightIssue(
                level="warn",
                code="FALLBACK_SCRIPT_USED",
                message="Đang dùng kịch bản fallback offline.",
            )
        )

    src_dur = float(project.source.duration_sec or 0.0)
    if not src.is_file():
        issues.append(
            PreflightIssue(
                level="error", code="MISSING_SOURCE", message=f"Không tìm thấy video nguồn: {src}"
            )
        )
    else:
        probed = probe_media_info(src)
        if probed.duration_s > 0.0:
            src_dur = probed.duration_s
    if src_dur <= 0.0:
        issues.append(
            PreflightIssue(
                level="error", code="INVALID_SOURCE_DURATION", message="Thời lượng nguồn phải > 0s."
            )
        )

    items_src = plan.beats if plan is not None else project.beats
    if not items_src:
        issues.append(
            PreflightIssue(level="error", code="EMPTY_BEATS", message="Kịch bản chưa có beat nào.")
        )

    lay = compute_layout_spec(frame_layout=project.style.frame_layout)
    if project.style.headline_text.strip() and lay.has_headline:
        _, lines = _fit_font_and_wrap(
            project.style.headline_text.strip().upper(),
            FONT_EXTRABOLD,
            lay.text_max_w - 20,
            44,
            26,
            2,
        )
        if len(" ".join(lines)) < len(project.style.headline_text.strip()) - 6:
            issues.append(
                PreflightIssue(
                    level="error",
                    code="SAFE_ZONE_OVERFLOW",
                    message="Tiêu đề quá dài, tràn Safe-Zone [160, 920].",
                )
            )
    if len(project.style.credit_label.strip()) > 64:
        issues.append(
            PreflightIssue(
                level="error", code="SAFE_ZONE_OVERFLOW", message="credit_label vượt quá 64 ký tự."
            )
        )

    n_five = n_freeze = 0
    prev_fx: str | None = None
    sb_items: list[dict[str, object]] = []
    tot_dur = 0.0
    for item in items_src:
        if plan is not None:
            bid = item.beat_id  # type: ignore[union-attr]
            sc0 = item.subclips[0]  # type: ignore[union-attr]
            eff_s, eff_e = sc0.src_start, sc0.src_end
            dur = item.duration_sec  # type: ignore[union-attr]
        else:
            bid = item.id  # type: ignore[union-attr]
            eff_s, eff_e = item.src_start, item.src_end  # type: ignore[union-attr]
            dur = max(0.0, eff_e - eff_s)
        tot_dur += dur
        if dur < 0.8:
            issues.append(
                PreflightIssue(
                    level="error",
                    code="INVALID_BEAT_BOUNDS",
                    beat_id=bid,
                    message=f"Beat {dur:.2f}s < 0.80s.",
                )
            )
        fx, fy = item.focus_xy
        if not (0.05 <= fx <= 0.95 and 0.05 <= fy <= 0.95):
            issues.append(
                PreflightIssue(
                    level="error",
                    code="FOCUS_OUT_OF_SAFE_BOUNDS",
                    beat_id=bid,
                    message="focus_xy ngoài [0.05, 0.95].",
                )
            )
        n_five += int(item.intensity == 5)
        n_freeze += int(item.impact_fx == "freeze_red_callout")
        if prev_fx in STRONG_IMPACT_FX and item.impact_fx in STRONG_IMPACT_FX:
            issues.append(
                PreflightIssue(
                    level="error",
                    code="PACING_VIOLATION",
                    beat_id=bid,
                    message="2 beat liên tiếp dùng impact_fx mạnh.",
                )
            )
        prev_fx = item.impact_fx
        sb_items.append(
            {
                "id": bid,
                "role": item.beat_role,
                "intensity": item.intensity,
                "impact_fx": item.impact_fx,
                "focus_xy": item.focus_xy,
                "eff_start": eff_s,
                "eff_end": eff_e,
                "dur": dur,
                "sample_t": eff_s + max(0.0, eff_e - eff_s) * float(item.impact_offset_ratio),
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
                message=f"intensity==5 ({n_five}) > {max_five}.",
            )
        )
    if n_freeze > max_freeze:
        issues.append(
            PreflightIssue(
                level="error",
                code="PACING_VIOLATION",
                message=f"freeze_red_callout ({n_freeze}) > {max_freeze}.",
            )
        )

    if len(items_src) >= 4:
        st = compute_three_act_stats(items_src, project.style.target_duration_preset)
        if st["act3"] < st["min_act3_beats"]:
            issues.append(
                PreflightIssue(
                    level="warn",
                    code="ACT3_UNDERWEIGHT",
                    message=f"Hồi 3 chỉ có {st['act3']} beat (< {st['min_act3_beats']}).",
                )
            )

    tdir = (
        Path(out_dir)
        if out_dir is not None
        else (src.parent.parent if src.parent.name == "build" else src.parent)
    )
    sb_path = _build_storyboard_sheet(sb_items, src, tdir / "preflight_contact_sheet.jpg")
    return PreflightReport(
        ok=not any(i.level == "error" for i in issues),
        issues=issues,
        storyboard_path=sb_path,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        beat_count=len(items_src),
        total_duration_sec=round(plan.total_duration_sec if plan is not None else tot_dur, 3),
    )
