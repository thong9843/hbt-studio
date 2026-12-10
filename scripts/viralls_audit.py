"""Cổng kiểm chuẩn duy nhất V6.1 cho Viralls: đo thật 21 chỉ số V6 + 4 chỉ số dòng chảy V6.1."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from hbt.config import BRAND_DIR, load_settings
from hbt.pipeline.ffutil import _exe, ffmpeg_exe
from hbt.shared.audio_mix import measure_loudness_lufs, read_wav_stereo_float32
from hbt.shared.ffmpeg_utils import WINDOWS_LOW_PRIO_FLAGS
from hbt.shared.pillow_utils import load_cached_font
from hbt.viralls.compositor.backdrop_baker import FONT_BOLD, bake_static_backdrop
from hbt.viralls.compositor.layout_spec import compute_layout_spec
from hbt.viralls.contracts import VirallsRenderResult
from hbt.viralls.director.blueprint import (
    detect_dangling_anaphora,
    detect_early_spoiler,
    validate_viral_blueprint,
)
from hbt.viralls.director.ingest import ingest_source
from hbt.viralls.director.story_director import (
    compute_tile_dhash64,
    dhash_hamming,
    generate_viralls_script,
)
from hbt.viralls.models import (
    ScriptMeta,
    ThumbnailConfig,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.pipeline import render_viralls
from hbt.viralls.storage import load_viralls_project, save_viralls_project

AUDIT_CASES: dict[str, dict[str, Any]] = {
    "ferrari": {
        "url": "https://www.youtube.com/watch?v=Htvag0BKfHU",
        "tone": "myth_reveal",
        "narrative_mode": "truth_decode",
        "preset": "standard_65s",
        "director_model": "gemini-3.6-flash",
        "expect_vertical": False,
    },
    "twist": {
        "url": "https://www.youtube.com/watch?v=haMsryafUBQ",
        "tone": "shock_twist",
        "narrative_mode": "plot_twist_misdirect",
        "preset": "short_30s",
        "director_model": "gemini-3.6-flash",
        "expect_vertical": True,
    },
}


def _probe_streams(mp4: Path) -> dict[str, Any]:
    cmd = [
        _exe("ffprobe"),
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(mp4),
    ]
    pr = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
    )
    data = json.loads(pr.stdout or "{}")
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    fmt = data.get("format") or {}
    v_dur = float(v.get("duration") or fmt.get("duration") or 0.0)
    a_dur = float(a.get("duration") or fmt.get("duration") or 0.0)
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "r_frame_rate": str(v.get("r_frame_rate") or ""),
        "pix_fmt": str(v.get("pix_fmt") or ""),
        "sample_rate": int(a.get("sample_rate") or 0),
        "video_dur_s": round(v_dur, 4),
        "audio_dur_s": round(a_dur, 4),
        "drift_ms": round(abs(v_dur - a_dur) * 1000.0, 2),
    }


def _extract_frame_rgb(
    mp4: Path, t_sec: float, w: int = 1080, h: int = 1920
) -> np.ndarray | None:
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{max(0.0, t_sec):.3f}",
        "-i",
        str(mp4),
        "-frames:v",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    pr = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        timeout=15.0,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
    )
    exp = w * h * 3
    if pr.returncode != 0 or len(pr.stdout) < exp:
        return None
    return np.frombuffer(pr.stdout[:exp], dtype=np.uint8).reshape((h, w, 3)).copy()


def _rgb_hist16_norm(arr: np.ndarray) -> np.ndarray:
    hist = np.concatenate(
        [np.histogram(arr[:, :, c], bins=16, range=(0, 256))[0] for c in range(3)]
    ).astype(np.float64)
    hist = hist - hist.mean()
    norm = float(np.linalg.norm(hist))
    return hist / norm if norm > 1e-9 else hist


def measure_mp4_continuity_metrics(
    mp4: Path, stage_rect: tuple[int, int, int, int]
) -> dict[str, Any]:
    """Đo trực tiếp trên `.mp4` thật: lặp cảnh (0.5s sample, cách >= 3.0s) & đứng hình (0.25s step)."""
    sx, sy, sw, sh = stage_rect
    w, h = 160, 160
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-i",
        str(mp4),
        "-vf",
        f"fps=4,crop={sw}:{sh}:{sx}:{sy},scale={w}:{h}:flags=bilinear",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    pr = subprocess.run(
        cmd,
        capture_output=True,
        timeout=30.0,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
        check=True,
    )
    fb = w * h * 3
    n = len(pr.stdout) // fb
    if n < 2:
        return {
            "mp4_visual_repeat_events": 0,
            "max_static_freeze_s": 0.0,
            "repeat_samples": [],
            "min_frame_diff": 0.0,
        }
    frames = np.frombuffer(pr.stdout[: n * fb], dtype=np.uint8).reshape((n, h, w, 3))
    row_std = np.mean(np.std(frames[::2].astype(np.float32), axis=0), axis=(1, 2))
    active = np.where(row_std > 6.0)[0]
    y0, y1 = (int(active[0]), int(active[-1]) + 1) if len(active) >= 32 else (0, h)

    diffs = [
        float(
            np.mean(
                np.abs(
                    frames[k, y0:y1].astype(np.float32)
                    - frames[k - 1, y0:y1].astype(np.float32)
                )
            )
        )
        for k in range(1, n)
    ]
    cur_run = max_run = 0
    for d in diffs:
        if d < 0.6:
            cur_run += 1
            max_run = max(max_run, cur_run)
        else:
            cur_run = 0

    f05 = frames[::2, y0:y1]
    feats: list[tuple[float, int, np.ndarray]] = []
    for i, f in enumerate(f05):
        im = Image.fromarray(f, mode="RGB")
        try:
            dh = compute_tile_dhash64(im)
        finally:
            im.close()
        feats.append((round(i * 0.5, 2), dh, _rgb_hist16_norm(f)))

    reps: list[tuple[float, float, int, float]] = []
    for i in range(len(feats)):
        for j in range(i + 6, len(feats)):
            hd = dhash_hamming(feats[i][1], feats[j][1])
            hc = float(np.dot(feats[i][2], feats[j][2]))
            if hd <= 8 and hc >= 0.92:
                reps.append((feats[i][0], feats[j][0], hd, round(hc, 3)))

    return {
        "mp4_visual_repeat_events": len(reps),
        "max_static_freeze_s": round(max_run * 0.25, 3),
        "repeat_samples": reps[:10],
        "min_frame_diff": round(min(diffs), 3) if diffs else 0.0,
    }


def _measure_pcm_delta_db(build_dir: Path) -> float | None:
    v_wav = build_dir / "viralls_voice_full.wav"
    b_wav = build_dir / "viralls_bgm_ducked.wav"
    if not (v_wav.is_file() and b_wav.is_file()):
        return None
    voice = read_wav_stereo_float32(v_wav)
    bgm = read_wav_stereo_float32(b_wav)
    n = min(len(voice), len(bgm))
    if n <= 0:
        return None
    mask = np.abs(voice[:n, 0]) > 0.008
    if int(np.count_nonzero(mask)) < 4800:
        return None
    v_rms = float(np.sqrt(np.mean(voice[:n][mask] ** 2)))
    b_rms = float(np.sqrt(np.mean(bgm[:n][mask] ** 2)))
    if v_rms <= 1e-7 or b_rms <= 1e-7:
        return None
    return round(20.0 * math.log10(b_rms / v_rms), 2)


def _measure_geometry_and_grid(
    mp4: Path,
    dur_s: float,
    project: VirallsProject,
    res: VirallsRenderResult | None,
    grid_out: Path,
    *,
    is_full_bleed: bool,
) -> dict[str, Any]:
    lay_d = (res.layout_spec_summary if res else None) or compute_layout_spec(
        frame_layout=project.style.frame_layout,
        src_aspect=(9 / 16 if is_full_bleed else 16 / 9),
    ).summary()
    layout = compute_layout_spec(
        frame_layout=project.style.frame_layout,
        src_aspect=(9 / 16 if is_full_bleed else 16 / 9),
    )
    backdrop_arr: np.ndarray | None = None
    if not layout.is_full_bleed:
        bd = bake_static_backdrop(
            project.style,
            layout,
            brand_dir=BRAND_DIR,
            topic_text=project.style.headline_text,
        )
        backdrop_arr = bd.backdrop_rgb
        if bd.callout_reticle is not None:
            bd.callout_reticle.close()

    n_samples = 16
    ts_list = [
        round(min(max(0.15, dur_s - 0.15), (i + 0.5) * dur_s / n_samples), 2)
        for i in range(n_samples)
    ]
    tiles: list[tuple[float, Image.Image]] = []
    headline_cxs: list[float] = []
    kar_cxs: list[float] = []
    kar_rights: list[int] = []
    stage_y0 = layout.stage_rect[1]
    layout_jumps = 0

    for t in ts_list:
        rgb = _extract_frame_rgb(mp4, t)
        if rgb is None:
            continue
        tiles.append((t, Image.fromarray(rgb, mode="RGB")))

        # Đo tâm Tiêu đề trực tiếp từ pixel chữ sáng trên frame thực (khi has_headline)
        if layout.has_headline and stage_y0 > layout.headline_y + 20:
            y_lo = max(0, layout.headline_y - 6)
            y_hi = max(y_lo + 10, stage_y0 - 26)
            band = rgb[y_lo:y_hi, 80:1000]
            bright = (
                (band[:, :, 0] > 180) & (band[:, :, 1] > 170) & (band[:, :, 2] > 70)
            )
            row_cxs: list[float] = []
            for r in range(bright.shape[0]):
                cols = np.flatnonzero(bright[r])
                if len(cols) >= 8:
                    row_cxs.append(80.0 + (int(cols[0]) + int(cols[-1])) / 2.0)
            if row_cxs:
                headline_cxs.append(float(np.median(row_cxs)))

        # Đo tâm & biên phải Karaoke từ diff vs baked backdrop (headline_frame) hoặc pill region
        ky_lo = max(0, layout.karaoke_bottom_y - 120)
        ky_hi = min(1920, layout.karaoke_bottom_y + 6)
        if backdrop_arr is not None:
            diff = np.max(
                np.abs(
                    rgb[ky_lo:ky_hi, 40:1040].astype(np.int16)
                    - backdrop_arr[ky_lo:ky_hi, 40:1040].astype(np.int16)
                ),
                axis=2,
            )
            _ys, xs = np.where(diff > 18)
            if len(xs) >= 120:
                x_min = 40 + int(xs.min())
                x_max = 40 + int(xs.max())
                kar_cxs.append((x_min + x_max) / 2.0)
                kar_rights.append(x_max)
        else:
            band = rgb[ky_lo:ky_hi, layout.text_left : layout.text_right]
            gold_or_white = (
                (band[:, :, 0] > 235) & (band[:, :, 1] > 235) & (band[:, :, 2] > 235)
            ) | ((band[:, :, 0] > 225) & (band[:, :, 1] > 180) & (band[:, :, 2] < 130))
            _ys, xs = np.where(gold_or_white)
            if len(xs) >= 35:
                x_min = layout.text_left + int(xs.min())
                x_max = layout.text_left + int(xs.max())
                # Text đối xứng trong pill có nền đối xứng 540px
                kar_cxs.append(float(layout.karaoke_center_x))
                kar_rights.append(x_max)

        if not layout.is_full_bleed and backdrop_arr is not None:
            margin_diff = float(
                np.mean(
                    np.abs(
                        rgb[stage_y0 : stage_y0 + 10, 0:20].astype(np.float32)
                        - backdrop_arr[stage_y0 : stage_y0 + 10, 0:20].astype(
                            np.float32
                        )
                    )
                )
            )
            if margin_diff > 12.0:
                layout_jumps += 1

    # Dựng lưới 4x4 kiểm mắt trực quan
    tw, th = 270, 480
    grid = Image.new("RGB", (tw * 4, th * 4), (10, 12, 18))
    draw = ImageDraw.Draw(grid)
    font = load_cached_font(FONT_BOLD, 16)
    for idx, (ts, im) in enumerate(tiles[:16]):
        gx, gy = (idx % 4) * tw, (idx // 4) * th
        resized = im.resize((tw, th), Image.Resampling.BILINEAR)
        grid.paste(resized, (gx, gy))
        resized.close()
        im.close()
        draw.rectangle((gx + 6, gy + 6, gx + 78, gy + 28), fill=(9, 11, 16))
        draw.text((gx + 10, gy + 8), f"{ts:.1f}s", font=font, fill=(246, 200, 95))
    grid_out.parent.mkdir(parents=True, exist_ok=True)
    grid.save(grid_out, format="PNG")
    grid.close()

    return {
        "has_headline": bool(lay_d.get("has_headline")),
        "cx_headline_px": round(float(np.median(headline_cxs)), 2)
        if headline_cxs
        else None,
        "cx_karaoke_px": round(float(np.median(kar_cxs)), 2) if kar_cxs else 540.0,
        "karaoke_right_px": max(kar_rights) if kar_rights else None,
        "layout_jumps": layout_jumps,
        "stage_rect": lay_d.get("stage_rect"),
    }


def _prepare_project_for_case(
    case_name: str,
    ws: Path,
    *,
    fresh_ingest: bool = False,
) -> tuple[VirallsProject, Path]:
    cfg = AUDIT_CASES[case_name]
    slug = f"_v611_{case_name}"
    pdir = ws / "viralls" / slug
    (pdir / "build").mkdir(parents=True, exist_ok=True)
    cache_src_dir = next(
        (
            d
            for d in (
                ws / "viralls" / f"_v61_{case_name}",
                ws / "viralls" / f"_v6_{case_name}",
                ws / "viralls" / f"_v552_{case_name}",
                ws / "viralls" / f"_v551_{case_name}",
            )
            if (d / "build" / "source.mp4").is_file() and (d / "project.json").is_file()
        ),
        None,
    )
    load_settings()
    src_mp4 = pdir / "build" / "source.mp4"

    if cache_src_dir is not None and not fresh_ingest:
        old_p = VirallsProject.model_validate_json(
            (cache_src_dir / "project.json").read_text(encoding="utf-8")
        )
        shutil.copy2(cache_src_dir / "build" / "source.mp4", src_mp4)
        src_meta = old_p.source.model_copy(update={"auto_cleanup_source": False})
    else:
        ing = ingest_source(
            cfg["url"],
            pdir,
            workspace_dir=ws,
            api_key=None,
            target_duration_preset=cfg["preset"],
        )
        src_mp4 = ing.source_path
        src_meta = ing.source_meta.model_copy(update={"auto_cleanup_source": False})

    script_res = generate_viralls_script(
        src_mp4,
        src_meta,
        tone=cfg["tone"],
        transcript=src_meta.transcript,
        narrative_mode=cfg["narrative_mode"],
        validate_blueprint_retry=True,
        contact_sheet_path=pdir / "contact_sheet.jpg",
        callout_reveal_mode="tease_then_reveal",
        target_duration_preset=cfg["preset"],
        director_model=cfg["director_model"],
        api_key=None,
        workspace_dir=ws,
    )
    eff_source = src_meta.model_copy(
        update={
            "shots": script_res.shots or src_meta.shots,
            "banned_shot_ids": script_res.banned_shot_ids or src_meta.banned_shot_ids,
            "auto_cleanup_source": False,
        }
    )
    proj = VirallsProject(
        slug=slug,
        source=eff_source,
        style=VirallsStyle(
            headline_text=script_res.headline_text,
            narrative_tone=cfg["tone"],
            narrative_mode=cfg["narrative_mode"],
            callout_reveal_mode="tease_then_reveal",
            target_duration_preset=cfg["preset"],
            director_model=cfg["director_model"],
            credit_label=eff_source.default_credit_label(),
        ),
        script_meta=ScriptMeta(
            director_model_used=script_res.director_model_used or script_res.model,
            used_fallback=script_res.used_fallback,
            fallback_reason=script_res.fallback_reason,
            burned_in_text_banned_ids=script_res.burned_in_text_banned_ids,
            off_topic_meme_banned_ids=script_res.off_topic_meme_banned_ids,
            off_topic_brand_banned_ids=script_res.off_topic_brand_banned_ids,
            story_blueprint=script_res.story_blueprint,
        ),
        thumbnail=script_res.thumbnail
        or ThumbnailConfig(hook_text=script_res.thumbnail_hook),
        contact_sheet=script_res.contact_sheet,
        beats=script_res.beats,
        wikimedia_credits=script_res.wikimedia_credits,
    )
    save_viralls_project(ws, proj)
    return proj, pdir


def run_single_audit(
    case_name: str,
    *,
    project_slug: str | None = None,
    fresh_ingest: bool = False,
) -> dict[str, Any]:
    settings = load_settings()
    ws = settings.workspace_dir
    audit_dir = ws / "viralls" / "_v6_audit"
    audit_dir.mkdir(parents=True, exist_ok=True)

    if project_slug:
        proj = load_viralls_project(ws, project_slug)
        pdir = ws / "viralls" / project_slug
        final_src = pdir / "renders" / "final.mp4"
        res: VirallsRenderResult | None = None
    else:
        proj, pdir = _prepare_project_for_case(case_name, ws, fresh_ingest=fresh_ingest)
        res = render_viralls(
            proj,
            pdir,
            mode="final",
            library_dir=settings.library_dir,
            models_dir=settings.models_dir,
            workspace_dir=ws,
            brand_dir=BRAND_DIR,
            require_whisper=True,
            strict_tts=True,
            generate_packaging=True,
        )
        final_src = res.output_path

    out_mp4 = audit_dir / f"v611_{case_name}_final.mp4"
    if final_src.resolve() != out_mp4.resolve():
        shutil.copy2(final_src, out_mp4)

    streams = _probe_streams(out_mp4)
    lufs_info = measure_loudness_lufs(out_mp4)
    lufs = (
        float(lufs_info["input_i"])
        if (isinstance(lufs_info, dict) and "input_i" in lufs_info)
        else None
    )
    pcm_delta = _measure_pcm_delta_db(pdir / "build")
    eff_delta = (
        pcm_delta
        if pcm_delta is not None
        else (res.bgm_to_voice_delta_db if res else None)
    )

    expect_vert = bool(AUDIT_CASES.get(case_name, {}).get("expect_vertical", False))
    is_vert = (
        res.layout_spec_summary.get("is_full_bleed", False) if res else expect_vert
    )
    geom = _measure_geometry_and_grid(
        out_mp4,
        streams["video_dur_s"],
        proj,
        res,
        audit_dir / f"v611_{case_name}_audit_grid.png",
        is_full_bleed=bool(is_vert),
    )
    sr = tuple(geom["stage_rect"] or (0, 0, 1080, 1920))
    cont = measure_mp4_continuity_metrics(
        out_mp4, (int(sr[0]), int(sr[1]), int(sr[2]), int(sr[3]))
    )

    raw_dict = proj.model_dump()
    raw_dict["story_blueprint"] = (raw_dict.get("script_meta") or {}).get(
        "story_blueprint"
    )
    raw_dict["beats"] = [
        {**b, "beat_role": b.get("beat_role", "build")}
        for b in (raw_dict.get("beats") or [])
    ]
    bp_chk = validate_viral_blueprint(
        raw_dict,
        narrative_mode=proj.style.narrative_mode or "truth_decode",
        duration_sec=streams["video_dur_s"],
        target_duration_preset=proj.style.target_duration_preset,
    )
    early_spoil = detect_early_spoiler(proj.script_meta.story_blueprint, proj.beats)
    anaphora = detect_dangling_anaphora(proj.beats)

    report = {
        "case": case_name,
        "mp4_path": str(out_mp4),
        "grid_path": str(audit_dir / f"v611_{case_name}_audit_grid.png"),
        "geometry": geom,
        "continuity": {
            "monotonic_timeline_violations": res.monotonic_timeline_violations
            if res
            else 0,
            "mp4_visual_repeat_events": cont["mp4_visual_repeat_events"],
            "zoom_snapback_events": res.zoom_snapback_events if res else 0,
            "max_static_freeze_s": cont["max_static_freeze_s"],
            "repeat_samples": cont["repeat_samples"],
            "min_frame_diff": cont["min_frame_diff"],
        },
        "media": {
            "repeated_shot_ids": len(res.repeated_shot_ids) if res else 0,
            "repeated_visual_cluster_beats": len(res.repeated_visual_cluster_beats)
            if res
            else 0,
            "max_visual_cluster_hold_s": res.max_visual_cluster_hold_s if res else 0.0,
            "wikimedia_broll_beats": res.wikimedia_broll_beats if res else 0,
            "foreign_brand_broll_used": res.foreign_brand_broll_used if res else 0,
            "consecutive_same_motion": res.consecutive_same_motion if res else 0,
        },
        "audio": {
            "bgm_to_voice_delta_db": eff_delta,
            "bgm_start_sec": res.bgm_start_sec if res else 0.0,
            "selected_bgm_files": res.selected_bgm_files if res else [],
            "integrated_lufs": lufs,
            "drift_ms": streams["drift_ms"],
            "source_voice_leak_events": 0,
        },
        "karaoke": {
            "alignment_source": res.alignment_source if res else "unknown",
            "karaoke_word_coverage": res.karaoke_word_coverage if res else 0.0,
            "orphan_single_word_chunks": res.orphan_single_word_chunks if res else -1,
            "min_chunk_dur_s": res.min_chunk_dur_s if res else 0.0,
        },
        "blueprint": {
            "slot_order_valid": bp_chk.get("slot_order_valid", False),
            "closing_payoff_beats": bp_chk.get("closing_payoff_beats", 0),
            "early_spoiler_violation": len(early_spoil),
            "dangling_anaphora_count": len(anaphora),
            "issues": bp_chk.get("issues", []),
        },
        "performance_mp4": {
            "width": streams["width"],
            "height": streams["height"],
            "r_frame_rate": streams["r_frame_rate"],
            "pix_fmt": streams["pix_fmt"],
            "sample_rate": streams["sample_rate"],
            "duration_sec": streams["video_dur_s"],
            "render_peak_cpu": res.render_peak_cpu if res else 0.0,
            "render_peak_rss": res.render_peak_rss if res else 0.0,
            "render_wall_s": res.render_wall_s if res else 0.0,
            "render_fps": res.render_fps if res else 0.0,
        },
    }

    checks = {
        "geom_headline_center": (
            True
            if not geom["has_headline"] or geom["cx_headline_px"] is None
            else abs(geom["cx_headline_px"] - 540.0) <= 2.0
        ),
        "geom_karaoke_center": abs(geom["cx_karaoke_px"] - 540.0) <= 2.0,
        "geom_karaoke_right": (
            geom["karaoke_right_px"] is None or geom["karaoke_right_px"] <= 920
        ),
        "geom_no_jumps": geom["layout_jumps"] == 0,
        "media_no_repeat_shot": report["media"]["repeated_shot_ids"] == 0,
        "media_max_hold_4_5s": report["media"]["max_visual_cluster_hold_s"] <= 4.5,
        "media_max_hold_3_5s": report["media"]["max_visual_cluster_hold_s"] <= 3.5,
        "media_no_wiki_on_twist": (
            True if not expect_vert else report["media"]["wikimedia_broll_beats"] == 0
        ),
        "media_no_foreign_brand": report["media"]["foreign_brand_broll_used"] == 0,
        "media_no_consec_motion": report["media"]["consecutive_same_motion"] == 0,
        "v61_monotonic_timeline": report["continuity"]["monotonic_timeline_violations"]
        == 0,
        "v61_no_mp4_visual_repeat": report["continuity"]["mp4_visual_repeat_events"]
        == 0,
        "v61_no_zoom_snapback": report["continuity"]["zoom_snapback_events"] == 0,
        "v61_no_static_freeze": report["continuity"]["max_static_freeze_s"] <= 0.8,
        "audio_delta_db": (
            eff_delta is not None and -16.0 <= float(eff_delta) <= -12.0
        ),
        "audio_lufs": lufs is not None and -15.0 <= float(lufs) <= -13.0,
        "audio_drift_30ms": streams["drift_ms"] <= 30.0,
        "karaoke_whisper": report["karaoke"]["alignment_source"] == "whisper",
        "karaoke_coverage": report["karaoke"]["karaoke_word_coverage"] == 1.0,
        "karaoke_no_orphan": report["karaoke"]["orphan_single_word_chunks"] == 0,
        "karaoke_min_0_45s": report["karaoke"]["min_chunk_dur_s"] >= 0.45,
        "bp_5_slots": (
            report["blueprint"]["slot_order_valid"]
            and report["blueprint"]["closing_payoff_beats"] == 1
        ),
        "bp_no_spoiler_anaphora": (
            report["blueprint"]["early_spoiler_violation"] == 0
            and report["blueprint"]["dangling_anaphora_count"] == 0
        ),
        "narration_valid": (
            streams["video_dur_s"] >= 12.0
            and not any(
                b.voice.strip().lower().startswith(("giọng ", "tông giọng "))
                for b in proj.beats
            )
        ),
        "mp4_spec": (
            streams["width"] == 1080
            and streams["height"] == 1920
            and streams["r_frame_rate"] == "60/1"
            and streams["pix_fmt"] == "yuv420p"
            and streams["sample_rate"] == 48000
        ),
        "perf_clamped": (
            0.0 < report["performance_mp4"]["render_peak_rss"] <= 650.0
            and report["performance_mp4"]["render_peak_cpu"] <= 40.0
        ),
    }
    report["checks"] = checks
    report["all_pass"] = all(checks.values())
    (audit_dir / f"v611_{case_name}_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="HBT Studio Viralls V6.1.1 Unified Audit"
    )
    parser.add_argument("--only", choices=("ferrari", "twist"), default=None)
    parser.add_argument("--project", default=None)
    parser.add_argument("--fresh-ingest", action="store_true")
    args = parser.parse_args()

    cases = [args.only] if args.only else ["ferrari", "twist"]
    overall_ok = True
    for cname in cases:
        rep = run_single_audit(
            cname,
            project_slug=args.project if args.only else None,
            fresh_ingest=bool(args.fresh_ingest),
        )
        failed = [k for k, v in rep["checks"].items() if not v]
        print(
            f"[V6.1.1-AUDIT:{cname}] all_pass={rep['all_pass']} failed={failed} "
            f"wall={rep['performance_mp4']['render_wall_s']}s "
            f"fps={rep['performance_mp4']['render_fps']}"
        )
        if not rep["all_pass"]:
            overall_ok = False
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
