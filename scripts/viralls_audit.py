"""Cổng kiểm chuẩn duy nhất V6.2 cho Viralls: đo thật V6 + V6.1 + V6.2 (28 chỉ số)."""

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
from hbt.shared.audio_mix import measure_loudness_lufs, read_wav_stereo_float32
from hbt.shared.ffmpeg_utils import (
    WINDOWS_LOW_PRIO_FLAGS,
    _exe,
    extract_frame_rgb,
    ffmpeg_exe,
)
from hbt.shared.pillow_utils import load_cached_font
from hbt.shared.thumbnail_pro import (
    COVER_9X16_SIZE,
    VIRALLS_3X2_SIZE,
    YOUTUBE_3X2_SIZE,
    build_presets_comparison_grid,
)
from hbt.viralls.compositor.backdrop_baker import FONT_BOLD, bake_static_backdrop
from hbt.viralls.compositor.layout_spec import compute_layout_spec
from hbt.viralls.contracts import VirallsRenderResult
from hbt.viralls.director.blueprint import (
    detect_dangling_anaphora,
    detect_early_spoiler,
    extract_era_year_info,
    validate_viral_blueprint,
)
from hbt.viralls.director.ingest import discover_sources_for_topic, ingest_source
from hbt.viralls.director.story_director import (
    check_pause_listen_boundaries,
    compute_tile_dhash64,
    dhash_hamming,
    generate_viralls_script,
    validate_numeric_consistency,
)
from hbt.viralls.media.wikimedia_filter import (
    _era_mismatch_blocked,
    resolve_wikimedia_for_beats,
)
from hbt.viralls.models import (
    ScriptMeta,
    ThumbnailConfig,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.packaging import generate_viralls_thumbnails
from hbt.viralls.pipeline import render_viralls
from hbt.viralls.storage import load_viralls_project, save_viralls_project

AUDIT_CASES: dict[str, dict[str, Any]] = {
    "ferrari": {
        "mode": "guided_link",
        "url": "https://www.youtube.com/watch?v=Htvag0BKfHU",
        "frame_layout": "smart_blur",
        "tone": "myth_reveal",
        "narrative_mode": "truth_decode",
        "preset": "standard_65s",
        "director_model": "gemini-3.5-flash-lite",
        "expect_vertical": False,
    },
    "twist": {
        "mode": "guided_link",
        "url": "https://www.youtube.com/watch?v=haMsryafUBQ",
        "frame_layout": "smart_blur",
        "tone": "shock_twist",
        "narrative_mode": "plot_twist_misdirect",
        "preset": "short_30s",
        "director_model": "gemini-3.5-flash-lite",
        "expect_vertical": True,
    },
    "crv_guided": {
        "mode": "guided_link",
        "url": "https://www.youtube.com/watch?v=5HnUlWas1ok",
        "story_angle": "So sánh mua Honda CR-V cũ tầm 400 triệu với xe hạng B mới",
        "frame_layout": "headline_frame",
        "tone": "myth_reveal",
        "narrative_mode": "truth_decode",
        "preset": "short_45s",
        "director_model": "gemini-3.5-flash-lite",
        "expect_vertical": False,
    },
    "camry_chat": {
        "mode": "topic_chat",
        "topic_prompt": (
            "Làm video về sự thật Toyota Camry 2022 vì sao trở nên hot "
            "và được người dùng ưu tiên lựa chọn"
        ),
        "frame_layout": "headline_frame",
        "tone": "myth_reveal",
        "narrative_mode": "truth_decode",
        "preset": "short_45s",
        "director_model": "gemini-3.5-flash-lite",
        "expect_vertical": False,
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
    return extract_frame_rgb(
        mp4, t_sec, width=w, height=h, scale_mode="raw", timeout=15.0
    )


def _rgb_hist16_norm(arr: np.ndarray) -> np.ndarray:
    hist = np.concatenate(
        [np.histogram(arr[:, :, c], bins=16, range=(0, 256))[0] for c in range(3)]
    ).astype(np.float64)
    hist = hist - hist.mean()
    norm = float(np.linalg.norm(hist))
    return hist / norm if norm > 1e-9 else hist


def measure_mp4_continuity_metrics(
    mp4: Path, stage_rect: tuple[int, int, int, int], *, max_dur_s: float | None = None
) -> dict[str, Any]:
    """Đo trực tiếp trên `.mp4` thật: lặp cảnh (0.5s sample, cách >= 3.0s) & đứng hình (0.25s step)."""
    sx, sy, sw, sh = stage_rect
    w, h = 160, 160
    dur_args = (
        ["-t", f"{max(1.0, float(max_dur_s)):.3f}"] if max_dur_s is not None else []
    )
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        *dur_args,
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


def measure_source_voice_leak_events(
    mp4: Path,
    project: VirallsProject,
    build_dir: Path | None = None,
) -> int:
    """Đo số sự kiện rò rỉ âm thanh gốc (pause_* sai beat hoặc sai lệch năng lượng mix)."""
    leaks = 0
    if build_dir is not None and build_dir.is_dir():
        allowed_pause = {
            b.id for b in project.beats if b.orig_audio_mode == "pause_listen"
        }
        for p_wav in build_dir.glob("pause_*.wav"):
            bid = p_wav.stem.removeprefix("pause_")
            if bid not in allowed_pause and p_wav.stat().st_size > 44:
                leaks += 1
        master_wav = build_dir / "viralls_master_audio.wav"
        if master_wav.is_file() and mp4.is_file():
            try:
                proc = subprocess.run(
                    [
                        ffmpeg_exe(),
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(mp4),
                        "-vn",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                        "-f",
                        "f32le",
                        "-",
                    ],
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
                ref = read_wav_stereo_float32(master_wav)
                if proc.returncode == 0 and proc.stdout and len(ref) > 0:
                    actual = np.frombuffer(proc.stdout, dtype=np.float32)
                    n_frames = min(len(actual) // 2, len(ref))
                    if n_frames >= 12000:
                        act = actual[: n_frames * 2].reshape(n_frames, 2)
                        ref_c = ref[:n_frames]
                        hop = 12000  # 0.25s tại 48kHz
                        n_hops = n_frames // hop
                        act_rms = np.sqrt(
                            np.mean(
                                act[: n_hops * hop].reshape(n_hops, hop, 2) ** 2,
                                axis=(1, 2),
                            )
                        )
                        ref_rms = np.sqrt(
                            np.mean(
                                ref_c[: n_hops * hop].reshape(n_hops, hop, 2) ** 2,
                                axis=(1, 2),
                            )
                        )
                        spike = (act_rms > 0.025) & (act_rms > (ref_rms * 1.7 + 0.015))
                        leaks += int(np.count_nonzero(spike))
            except Exception:
                pass
    return leaks


def _measure_geometry_and_grid(
    mp4: Path,
    dur_s: float,
    project: VirallsProject,
    res: VirallsRenderResult | None,
    grid_out: Path,
    *,
    is_full_bleed: bool,
    body_dur_s: float | None = None,
    include_outro: bool = False,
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

    eff_body_dur = float(body_dur_s) if body_dur_s is not None else dur_s
    if include_outro and dur_s > eff_body_dur + 1.0:
        body_ts = [
            round(
                min(max(0.15, eff_body_dur - 0.15), (i + 0.5) * eff_body_dur / 22),
                2,
            )
            for i in range(22)
        ]
        outro_ts = [
            round(eff_body_dur + 0.05, 2),
            round(max(eff_body_dur + 0.25, dur_s - 0.8), 2),
        ]
        ts_list = [*body_ts, *outro_ts]
    else:
        n_samples = 24
        ts_list = [
            round(min(max(0.15, dur_s - 0.15), (i + 0.5) * dur_s / n_samples), 2)
            for i in range(n_samples)
        ]
    tiles: list[tuple[float, Image.Image, bool]] = []
    headline_cxs: list[float] = []
    kar_cxs: list[float] = []
    kar_rights: list[int] = []
    stage_y0 = layout.stage_rect[1]
    layout_jumps = 0

    for t in ts_list:
        rgb = _extract_frame_rgb(mp4, t)
        if rgb is None:
            continue
        in_outro = bool(include_outro and t >= eff_body_dur)
        tiles.append((t, Image.fromarray(rgb, mode="RGB"), in_outro))
        if in_outro:
            continue

        # Đo tâm Tiêu đề trực tiếp từ pixel chữ sáng trên frame thực (khi has_headline)
        if layout.has_headline and stage_y0 > layout.headline_y + 20:
            y_lo = max(0, layout.headline_y - 6)
            y_hi = max(y_lo + 10, stage_y0 - 26)
            band = rgb[y_lo:y_hi, 80:1000]
            bright = (
                (band[:, :, 0] > 180) & (band[:, :, 1] > 170) & (band[:, :, 2] > 70)
            )
            row_spans: list[tuple[int, int, int]] = []
            for r in range(bright.shape[0]):
                cols = np.flatnonzero(bright[r])
                if len(cols) >= 8:
                    row_spans.append((len(cols), int(cols[0]), int(cols[-1])))
            if row_spans:
                max_cols = max(w for w, _, _ in row_spans)
                # Bỏ qua các hàng dấu tiếng Việt rời rạc hẹp (< 25% bề rộng dòng chính)
                kept = [
                    (x0, x1)
                    for w, x0, x1 in row_spans
                    if w >= max(24, int(max_cols * 0.25))
                ] or [(x0, x1) for _, x0, x1 in row_spans]
                x_min = 80.0 + min(x0 for x0, _ in kept)
                x_max = 80.0 + max(x1 for _, x1 in kept)
                headline_cxs.append((x_min + x_max) / 2.0)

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
                kar_cxs.append(round((x_min + x_max) / 2.0, 2))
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

    # Dựng lưới 6x4 (24 khung) kiểm mắt trực quan
    cols, rows = 6, 4
    tw, th = 180, 320
    grid = Image.new("RGB", (tw * cols, th * rows), (10, 12, 18))
    draw = ImageDraw.Draw(grid)
    font = load_cached_font(FONT_BOLD, 14)
    for idx, (ts, im, in_outro) in enumerate(tiles[:24]):
        gx, gy = (idx % cols) * tw, (idx // cols) * th
        resized = im.resize((tw, th), Image.Resampling.BILINEAR)
        grid.paste(resized, (gx, gy))
        resized.close()
        im.close()
        lbl = f"OUTRO {ts:.1f}s" if in_outro else f"{ts:.1f}s"
        draw.rectangle(
            (gx + 4, gy + 4, gx + (110 if in_outro else 66), gy + 24), fill=(9, 11, 16)
        )
        draw.text(
            (gx + 8, gy + 6),
            lbl,
            font=font,
            fill=(248, 113, 113) if in_outro else (246, 200, 95),
        )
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
    library_dir: Path,
    *,
    prefix: str = "v62",
    fresh_ingest: bool = False,
) -> tuple[VirallsProject, Path]:
    cfg = AUDIT_CASES[case_name]
    slug = f"_{prefix}_{case_name}"
    pdir = ws / "viralls" / slug
    (pdir / "build").mkdir(parents=True, exist_ok=True)
    cache_src_dir = next(
        (
            d
            for d in (
                pdir,
                ws / "viralls" / f"_v62_{case_name}",
                ws / "viralls" / f"_v611_{case_name}",
                ws / "viralls" / f"_v61_{case_name}",
                ws / "viralls" / f"_v6_{case_name}",
            )
            if (d / "build" / "source.mp4").is_file() and (d / "project.json").is_file()
        ),
        None,
    )
    load_settings()
    src_mp4 = pdir / "build" / "source.mp4"
    mode = str(cfg.get("mode") or "guided_link")
    topic_prompt = str(cfg.get("topic_prompt") or "")
    story_angle = str(cfg.get("story_angle") or "")
    ref_urls: list[str] = []

    if cache_src_dir is not None and not fresh_ingest:
        old_p = VirallsProject.model_validate_json(
            (cache_src_dir / "project.json").read_text(encoding="utf-8")
        )
        if cache_src_dir.resolve() != pdir.resolve():
            shutil.copy2(cache_src_dir / "build" / "source.mp4", src_mp4)
        ref_urls = list(old_p.source.reference_urls or ())
        src_meta = old_p.source.model_copy(
            update={
                "auto_cleanup_source": False,
                "banned_shot_ids": [],
                "talking_head_cabin_shot_ids": [],
            }
        )
    else:
        src_url = str(cfg.get("url") or "").strip()
        if mode == "topic_chat" and not src_url:
            found = discover_sources_for_topic(topic_prompt, limit=6, top_k=2)
            if not found:
                raise RuntimeError(f"Không tìm được nguồn YouTube cho '{topic_prompt}'")
            src_url = found[0].url
            ref_urls = [c.url for c in found[1:] if c.url]
        ing = ingest_source(
            src_url,
            pdir,
            workspace_dir=ws,
            api_key=None,
            target_duration_preset=cfg["preset"],
            story_angle=story_angle,
            topic_prompt=topic_prompt,
            input_mode=mode,
        )
        src_mp4 = ing.source_path
        src_meta = ing.source_meta.model_copy(
            update={
                "auto_cleanup_source": False,
                "reference_urls": ref_urls,
                "topic_prompt": topic_prompt,
                "story_angle": story_angle,
                "input_mode": mode,
            }
        )

    script_res = generate_viralls_script(
        src_mp4,
        src_meta,
        tone=cfg["tone"],
        transcript=src_meta.transcript,
        narrative_mode=cfg["narrative_mode"],
        validate_blueprint_retry=True,
        contact_sheet_path=pdir / "contact_sheet.jpg",
        topic_prompt=topic_prompt,
        story_angle=story_angle,
        reference_urls=ref_urls,
        callout_reveal_mode="off",
        target_duration_preset=cfg["preset"],
        director_model=cfg["director_model"],
        api_key=None,
        workspace_dir=ws,
    )
    final_beats = list(script_res.beats)
    final_wiki_credits = list(script_res.wikimedia_credits)
    if any(b.visual_source == "wikimedia_photo" for b in final_beats):
        subj = script_res.central_subject or (
            script_res.story_blueprint.central_subject
            if script_res.story_blueprint
            else ""
        )
        era_hint, explicit_era = extract_era_year_info(
            subj,
            src_meta.original_title,
            story_angle,
            topic_prompt,
        )
        final_beats, final_wiki_credits = resolve_wikimedia_for_beats(
            final_beats,
            library_dir,
            source_path=src_mp4,
            shots=script_res.shots or src_meta.shots,
            story_subject=subj,
            era_year_hint=era_hint,
            explicit_model_year=explicit_era,
        )
    eff_source = src_meta.model_copy(
        update={
            "shots": script_res.shots or src_meta.shots,
            "banned_shot_ids": script_res.banned_shot_ids or src_meta.banned_shot_ids,
            "talking_head_cabin_shot_ids": script_res.talking_head_cabin_shot_ids,
            "auto_cleanup_source": False,
        }
    )
    proj = VirallsProject(
        slug=slug,
        source=eff_source,
        style=VirallsStyle(
            frame_layout=cfg.get("frame_layout", "smart_blur"),
            headline_text=script_res.headline_text,
            narrative_tone=cfg["tone"],
            narrative_mode=cfg["narrative_mode"],
            callout_reveal_mode="off",
            target_duration_preset=cfg["preset"],
            director_model=cfg["director_model"],
            credit_label=eff_source.default_credit_label(),
        ),
        script_meta=ScriptMeta(
            director_model_used=script_res.director_model_used or script_res.model,
            used_fallback=script_res.used_fallback,
            fallback_reason=script_res.fallback_reason,
            central_subject=script_res.central_subject,
            core_thesis=script_res.core_thesis,
            spoken_narrative=script_res.spoken_narrative,
            talking_head_cabin_shot_ids=script_res.talking_head_cabin_shot_ids,
            burned_in_text_banned_ids=script_res.burned_in_text_banned_ids,
            off_topic_meme_banned_ids=script_res.off_topic_meme_banned_ids,
            off_topic_brand_banned_ids=script_res.off_topic_brand_banned_ids,
            numeric_consistency_violations=script_res.numeric_consistency_violations,
            numeric_auto_repairs=script_res.numeric_auto_repairs,
            story_blueprint=script_res.story_blueprint,
        ),
        thumbnail=script_res.thumbnail
        or ThumbnailConfig(hook_text=script_res.thumbnail_hook),
        contact_sheet=script_res.contact_sheet,
        beats=final_beats,
        wikimedia_credits=final_wiki_credits,
    )
    save_viralls_project(ws, proj)
    return proj, pdir


def run_single_audit(
    case_name: str,
    *,
    prefix: str = "v62",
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
        proj, pdir = _prepare_project_for_case(
            case_name,
            ws,
            settings.library_dir,
            prefix=prefix,
            fresh_ingest=fresh_ingest,
        )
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

    out_mp4 = audit_dir / f"{prefix}_{case_name}_final.mp4"
    grid_out = audit_dir / f"{prefix}_{case_name}_audit_grid.png"
    rep_out = audit_dir / f"{prefix}_{case_name}_report.json"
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
    meta_file = pdir / "renders" / "meta.json"
    meta_obj = (
        json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    )
    outro_applied = bool(meta_obj.get("include_outro", False))
    body_dur_s = (
        max(1.0, streams["video_dur_s"] - 4.0)
        if outro_applied and streams["video_dur_s"] > 5.0
        else streams["video_dur_s"]
    )
    geom = _measure_geometry_and_grid(
        out_mp4,
        streams["video_dur_s"],
        proj,
        res,
        grid_out,
        is_full_bleed=bool(is_vert),
        body_dur_s=body_dur_s,
        include_outro=outro_applied,
    )
    sr = tuple(geom["stage_rect"] or (0, 0, 1080, 1920))
    cont = measure_mp4_continuity_metrics(
        out_mp4,
        (int(sr[0]), int(sr[1]), int(sr[2]), int(sr[3])),
        max_dur_s=body_dur_s if outro_applied else None,
    )

    outro_rgb: list[float] | None = None
    outro_ok = True
    if outro_applied:
        arr_outro = _extract_frame_rgb(out_mp4, body_dur_s + 0.04)
        if arr_outro is None:
            outro_ok = False
        else:
            outro_rgb = [round(float(arr_outro[:, :, c].mean()), 2) for c in range(3)]
            outro_ok = outro_rgb[0] >= 60.0 and outro_rgb[0] > outro_rgb[1] + 20.0

    rdir = pdir / "renders"
    c9_p, y3_p = rdir / "cover_9x16.jpg", rdir / "youtube_3x2.jpg"
    pk_json, pk_txt = rdir / "publish_kit.json", rdir / "publish.txt"
    c9_size = None
    y3_size = None
    if c9_p.is_file():
        with Image.open(c9_p) as im9:
            c9_size = list(im9.size)
    if y3_p.is_file():
        with Image.open(y3_p) as im3:
            y3_size = list(im3.size)
    packaging_ok = bool(
        tuple(c9_size or ()) == COVER_9X16_SIZE
        and tuple(y3_size or ()) in (YOUTUBE_3X2_SIZE, VIRALLS_3X2_SIZE)
        and pk_json.is_file()
        and pk_txt.is_file()
        and meta_obj.get("cover_9x16") == "cover_9x16.jpg"
        and meta_obj.get("youtube_3x2") == "youtube_3x2.jpg"
        and isinstance(meta_obj.get("publish_kit"), dict)
    )

    if c9_p.is_file() and case_name == "camry_chat":
        grid_thumb = audit_dir / f"viralls_{prefix}_thumb_check.png"
        hero_p = pdir / "build" / "hero_frame.jpg"
        sec_p = pdir / "build" / "hero_secondary.jpg"
        if not hero_p.is_file():
            thumb_src = (
                (pdir / "build" / "source.mp4")
                if (pdir / "build" / "source.mp4").is_file()
                else out_mp4
            )
            thumb_res = generate_viralls_thumbnails(
                proj,
                thumb_src,
                rdir,
                build_dir=pdir / "build",
                brand_dir=BRAND_DIR,
                all_presets=False,
            )
            hero_p = thumb_res["hero_frame"]
        build_presets_comparison_grid(
            hero_p,
            grid_thumb,
            hook_text=proj.thumbnail.hook_text or proj.style.headline_text or "VIRALLS",
            series="HAY BIẾT TUỐT",
            secondary_image=sec_p if sec_p.is_file() else None,
            brand_dir=BRAND_DIR,
        )

    era_hint, explicit_era = extract_era_year_info(
        proj.script_meta.central_subject,
        proj.source.original_title,
        proj.source.story_angle,
        proj.source.topic_prompt,
    )
    era_wiki_violations = [
        wc.get("title") or ""
        for wc in (
            res.wikimedia_credits
            if res
            else [c.model_dump() for c in proj.wikimedia_credits]
        )
        if _era_mismatch_blocked(
            f"{wc.get('title', '')} {wc.get('artist', '')}",
            era_year_hint=era_hint,
            story_subject=proj.script_meta.central_subject or proj.style.headline_text,
            explicit_model_year=explicit_era,
        )
    ]
    bp_dict = (
        proj.script_meta.story_blueprint.model_dump()
        if proj.script_meta.story_blueprint is not None
        else {}
    )
    _vb, num_viols, _ = validate_numeric_consistency(
        {
            "central_subject": proj.script_meta.central_subject,
            "core_thesis": proj.script_meta.core_thesis,
            **bp_dict,
        },
        proj.beats,
        transcript=proj.source.transcript,
        extra_sources=(
            proj.source.original_title,
            proj.source.story_angle,
            proj.source.topic_prompt,
            proj.source.context_notes,
        ),
        auto_repair=False,
    )
    pl_src = pdir / "build" / "source.mp4"
    pause_check = check_pause_listen_boundaries(
        proj.beats,
        pl_src if pl_src.is_file() else None,
    )
    stat_beats = [b for b in proj.beats if b.stat_callout]
    stat_callout_ok = len(stat_beats) <= 2 and all(
        len((b.stat_callout or "").strip()) <= 16
        and b.slot_type in ("tension_clue", "twist_reveal")
        and b.orig_audio_mode != "pause_listen"
        for b in stat_beats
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
        "grid_path": str(grid_out),
        "story": {
            "input_mode": proj.source.input_mode,
            "discovered_source_url": proj.source.url,
            "topic_prompt": proj.source.topic_prompt,
            "story_angle": proj.source.story_angle,
            "headline_text": proj.style.headline_text,
            "central_subject": proj.script_meta.central_subject,
            "core_thesis": proj.script_meta.core_thesis,
            "spoken_narrative": proj.script_meta.spoken_narrative,
            "selected_segments": [
                s.model_dump(mode="json") for s in proj.source.selected_segments
            ],
            "beats": [
                {
                    "id": b.id,
                    "slot_type": b.slot_type,
                    "orig_audio_mode": b.orig_audio_mode,
                    "visual_source": b.visual_source,
                    "src_start": b.src_start,
                    "src_end": b.src_end,
                    "voice": b.voice,
                    "stat_callout": b.stat_callout,
                    "visual_intent": b.visual_intent,
                    "broll_query": b.broll_query,
                    "broll_credit": b.broll_credit,
                }
                for b in proj.beats
            ],
        },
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
            "subject_matched_wikimedia_ratio": res.subject_matched_wikimedia_ratio
            if res
            else 1.0,
            "talking_head_cabin_ratio": res.talking_head_cabin_ratio if res else 0.0,
            "foreign_brand_broll_used": res.foreign_brand_broll_used if res else 0,
            "consecutive_same_motion": res.consecutive_same_motion if res else 0,
        },
        "audio": {
            "bgm_to_voice_delta_db": eff_delta,
            "bgm_start_sec": res.bgm_start_sec if res else 0.0,
            "selected_bgm_files": res.selected_bgm_files if res else [],
            "integrated_lufs": lufs,
            "drift_ms": streams["drift_ms"],
            "source_voice_leak_events": measure_source_voice_leak_events(
                out_mp4, proj, build_dir=pdir / "build"
            ),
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
            "include_outro": outro_applied,
            "outro_first_frame_rgb": outro_rgb,
            "cover_9x16_size": c9_size,
            "youtube_3x2_size": y3_size,
            "meta_json": meta_obj,
            "era_year_hint": era_hint,
            "explicit_model_year": explicit_era,
            "era_wiki_violations": era_wiki_violations,
            "numeric_consistency_violations": num_viols,
            "numeric_auto_repairs": proj.script_meta.numeric_auto_repairs,
            "pause_listen_boundary_check": pause_check,
            "stat_callouts": [
                {"beat_id": b.id, "slot": b.slot_type, "stat_callout": b.stat_callout}
                for b in stat_beats
            ],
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
        "audio_no_source_leak": report["audio"]["source_voice_leak_events"] == 0,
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
        "bp_no_issues": len(report["blueprint"]["issues"]) == 0,
        "v62_subject_matched_wikimedia_100": (
            report["media"]["subject_matched_wikimedia_ratio"] >= 1.0
        ),
        "v62_talking_head_cabin_le_25": (
            report["media"]["talking_head_cabin_ratio"] <= 0.25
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
        "wave5_outro_no_black": outro_ok,
        "wave5_packaging_complete": packaging_ok,
        "wave5_era_matched_wiki": len(era_wiki_violations) == 0,
        "q1_numeric_consistency": len(num_viols) == 0,
        "q1_pause_listen_clean_boundary": bool(pause_check["clean"]),
        "q1_stat_callout_safe": stat_callout_ok,
    }
    report["checks"] = checks
    report["all_pass"] = all(checks.values())
    rep_out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="HBT Studio Viralls V6.2 Unified Audit"
    )
    parser.add_argument(
        "--only",
        choices=("ferrari", "twist", "crv_guided", "camry_chat", "v62"),
        default="v62",
    )
    parser.add_argument("--prefix", default="v62")
    parser.add_argument("--project", default=None)
    parser.add_argument("--fresh-ingest", action="store_true")
    args = parser.parse_args()

    cases = ["crv_guided", "camry_chat"] if args.only == "v62" else [args.only]
    overall_ok = True
    for cname in cases:
        rep = run_single_audit(
            cname,
            prefix=args.prefix,
            project_slug=args.project if len(cases) == 1 else None,
            fresh_ingest=bool(args.fresh_ingest),
        )
        failed = [k for k, v in rep["checks"].items() if not v]
        print(
            f"[V6.2-AUDIT:{cname}] all_pass={rep['all_pass']} failed={failed} "
            f"wall={rep['performance_mp4']['render_wall_s']}s "
            f"fps={rep['performance_mp4']['render_fps']}"
        )
        if not rep["all_pass"]:
            overall_ok = False
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
