"""Packaging Viralls: Publish Kit kèm nguồn/References & Clickbait Thumbnail Pro (9:16 + 3:2)."""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image

from hbt.config import BRAND_DIR
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import WINDOWS_LOW_PRIO_FLAGS, probe_media_info
from hbt.shared.publish_kit import build_publish_kit, write_publish_kit
from hbt.shared.thumbnail_pro import (
    THUMBNAIL_PRESETS,
    VIRALLS_3X2_SIZE,
    ThumbnailProResult,
    generate_thumbnail_pro,
)
from hbt.viralls.contracts import MediaBeatSpec, MediaPlan
from hbt.viralls.models import VirallsBeat, VirallsProject

logger = logging.getLogger(__name__)


def compute_laplacian_sharpness(img: Image.Image) -> float:
    """Chấm điểm độ nét bằng phương sai Laplacian 2D trên NumPy (loại khung tối đen)."""
    w, h = img.size
    if w <= 4 or h <= 4:
        return 0.0
    max_dim = max(w, h)
    if max_dim > 480:
        scale = 480.0 / max_dim
        small = img.convert("L").resize(
            (max(8, int(round(w * scale))), max(8, int(round(h * scale)))),
            Image.Resampling.BILINEAR,
        )
    else:
        small = img.convert("L")

    try:
        arr = np.asarray(small, dtype=np.float32)
        if float(arr.mean()) < 14.0:
            return 0.0
        lap = (
            arr[:-2, 1:-1] + arr[2:, 1:-1] + arr[1:-1, :-2] + arr[1:-1, 2:] - 4.0 * arr[1:-1, 1:-1]
        )
        return round(float(np.var(lap)), 3)
    finally:
        small.close()


def select_sharpest_frame_from_images(
    candidates: Sequence[tuple[float, Image.Image]],
) -> tuple[float, Image.Image, list[dict[str, float]]]:
    """Chọn khung hình nét nhất trong danh sách `(t_sec, Image)` theo Laplacian variance."""
    if not candidates:
        raise ValueError("Danh sách khung hình ứng viên rỗng")
    scores: list[dict[str, float]] = []
    best_idx = 0
    best_score = -1.0
    for idx, (t_sec, img) in enumerate(candidates):
        score = compute_laplacian_sharpness(img)
        scores.append({"t_sec": round(float(t_sec), 3), "sharpness": score})
        if score > best_score:
            best_score = score
            best_idx = idx
    best_t, best_img = candidates[best_idx]
    return float(best_t), best_img, scores


def _extract_raw_frame(video_path: Path, t_sec: float, w: int, h: int) -> Image.Image:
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
        str(video_path),
        "-frames:v",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    expected = w * h * 3
    pr = subprocess.run(
        cmd,
        capture_output=True,
        timeout=15.0,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
        check=False,
    )
    if pr.returncode != 0 or len(pr.stdout) < expected:
        raise RuntimeError(f"FFmpeg không trích được khung tại {t_sec:.2f}s từ {video_path}")
    return Image.frombytes("RGB", (w, h), pr.stdout[:expected])


def _resolve_beat_sample_window(
    video_path: Path,
    beat: VirallsBeat | MediaBeatSpec,
    plan: MediaPlan | None,
    vid_dur: float,
) -> tuple[float, float, float]:
    if isinstance(beat, MediaBeatSpec):
        use_timeline = (
            plan is not None
            and vid_dur > 0.0
            and abs(vid_dur - plan.total_duration_sec) <= 5.5
            and video_path.name in ("final.mp4", "preview_10s.mp4")
        )
        if use_timeline:
            s, e = beat.timeline_start, beat.timeline_end
        else:
            sc0 = beat.subclips[0]
            s, e = sc0.src_start, sc0.src_end
        return s, e, float(beat.impact_offset_ratio)

    if plan is not None:
        matched = next((mb for mb in plan.beats if mb.beat_id == beat.id), None)
        if matched is not None:
            return _resolve_beat_sample_window(video_path, matched, plan, vid_dur)
    return float(beat.src_start), float(beat.src_end), float(beat.impact_offset_ratio)


def extract_sharpest_hero_frame(
    video_path: Path,
    hero_beat: VirallsBeat | MediaBeatSpec,
    *,
    out_path: Path,
    plan: MediaPlan | None = None,
    num_samples: int = 7,
) -> tuple[Path, list[dict[str, float]]]:
    """Lấy mẫu 5–7 khung quanh điểm nhấn của `hero_beat` và lưu khung nét nhất (Laplacian)."""
    vpath = Path(video_path)
    if (
        isinstance(hero_beat, VirallsBeat)
        and hero_beat.visual_source == "wikimedia_photo"
        and hero_beat.broll_image_path
        and Path(hero_beat.broll_image_path).is_file()
        and vpath.name not in ("final.mp4", "preview_10s.mp4")
    ):
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(hero_beat.broll_image_path) as im:
            rgb = im.convert("RGB")
            try:
                rgb.save(dest, format="JPEG", quality=94, optimize=True)
            finally:
                rgb.close()
        return dest, [{"t_sec": 0.0, "sharpness": 100.0}]

    if not vpath.is_file():
        raise FileNotFoundError(f"Không tìm thấy video trích khung bìa: {vpath}")

    info = probe_media_info(vpath)
    vid_w = info.width or 1080
    vid_h = info.height or 1920
    vid_dur = info.duration_s or 10.0

    win_s, win_e, ratio = _resolve_beat_sample_window(vpath, hero_beat, plan, vid_dur)
    win_s = max(0.0, min(win_s, max(0.0, vid_dur - 0.1)))
    win_e = max(win_s + 0.1, min(win_e, max(0.1, vid_dur - 0.04)))
    span = max(0.2, win_e - win_s)
    center = win_s + span * max(0.0, min(1.0, ratio))

    lo = max(win_s, center - span * 0.35)
    hi = min(win_e, center + span * 0.35)
    n = max(5, min(9, int(num_samples)))
    sample_times = [round(float(t), 3) for t in np.linspace(lo, hi, n)]

    candidates: list[tuple[float, Image.Image]] = []
    try:
        for t in sample_times:
            try:
                img = _extract_raw_frame(vpath, t, vid_w, vid_h)
                candidates.append((t, img))
            except Exception:
                continue
        if not candidates:
            fallback_img = _extract_raw_frame(
                vpath, min(center, max(0.0, vid_dur - 0.1)), vid_w, vid_h
            )
            candidates.append((center, fallback_img))

        _, winner_img, scores = select_sharpest_frame_from_images(candidates)
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.stem}.tmp.jpg")
        try:
            winner_img.save(tmp, format="JPEG", quality=94, optimize=True)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        return dest, scores
    finally:
        for _, im in candidates:
            im.close()


def _resolve_hero_and_secondary_beats(
    project: VirallsProject,
) -> tuple[VirallsBeat, VirallsBeat | None]:
    if not project.beats:
        raise ValueError("Dự án Viralls chưa có beat nào để trích ảnh bìa")

    hero_id = (project.thumbnail.hero_beat_id or "").strip()
    hero = next((b for b in project.beats if b.id == hero_id), None)
    if hero is None:
        hero = max(
            project.beats,
            key=lambda b: (
                1 if b.impact_fx == "freeze_red_callout" else 0,
                1 if b.beat_role in ("twist", "impact", "hook") else 0,
                b.intensity,
            ),
        )

    others = [b for b in project.beats if b.id != hero.id]
    secondary = (
        max(
            others,
            key=lambda b: (1 if b.beat_role in ("payoff", "setup", "twist") else 0, b.intensity),
        )
        if others
        else None
    )
    return hero, secondary


def _normalize_viralls_hook_text(project: VirallsProject) -> str:
    raw = (
        project.thumbnail.hook_text
        or project.style.headline_text
        or project.source.original_title
        or "SỰ THẬT BẤT NGỜ"
    )
    words = [w for w in " ".join(raw.split()).strip().split() if w]
    if len(words) > 5:
        words = words[:5]
    elif len(words) < 2:
        words = ["SỰ", "THẬT", "BẤT", "NGỜ"]
    return " ".join(words).upper()


def generate_viralls_publish_kit(
    project: VirallsProject,
    out_dir: Path,
    *,
    use_llm: bool = True,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Sinh `publish.txt` & `publish_kit.json` kèm Credit + Source URL + References bắt buộc."""
    seg_texts = [b.voice for b in project.beats if b.voice.strip()]
    if not seg_texts and project.style.headline_text.strip():
        seg_texts = [project.style.headline_text.strip()]

    title = (
        project.style.headline_text
        or project.source.original_title
        or project.slug
        or "Video Viralls"
    ).strip()
    credit = (project.style.credit_label or project.source.default_credit_label()).strip()
    topic = "mystery" if project.style.narrative_tone == "myth_reveal" else "fun"
    extra_refs = [f"Tham khảo: {u.strip()}" for u in project.source.reference_urls if u.strip()]

    wiki_credits: list[str] = []
    seen_wc: set[str] = set()
    for wc in project.wikimedia_credits or ():
        parts = [p for p in (wc.title.strip(), wc.artist.strip()) if p]
        head = " — ".join(parts)
        if wc.license.strip():
            head = f"{head} ({wc.license.strip()})" if head else wc.license.strip()
        url_s = wc.url.strip()
        line = f"{head} | {url_s}" if (head and url_s) else (head or url_s)
        if line and line not in seen_wc:
            seen_wc.add(line)
            wiki_credits.append(line)
    if not wiki_credits:
        for b in project.beats:
            if b.visual_source == "wikimedia_photo" and (b.broll_credit or b.broll_url):
                label = b.broll_entity_en or b.broll_query or "Wikimedia"
                line = b.broll_credit.strip() or f"{label} | {b.broll_url.strip()}"
                if line and line not in seen_wc:
                    seen_wc.add(line)
                    wiki_credits.append(line)

    kit = build_publish_kit(
        title,
        seg_texts,
        topic=topic,
        series="Hay Biết Tuốt Viralls",
        use_llm=use_llm,
        api_key=api_key,
        transport=transport,
        engine="viralls",
        source_credit=credit,
        source_url=project.source.url,
        source_title=project.source.original_title,
        source_platform=project.source.platform,
        references=extra_refs,
        wikimedia_credits=wiki_credits,
    )
    hook_lines = [project.thumbnail.hook_text] if project.thumbnail.hook_text.strip() else None
    txt_path, json_path = write_publish_kit(
        Path(out_dir),
        kit,
        title=title,
        series="Hay Biết Tuốt Viralls",
        thumbnail_lines=hook_lines,
    )
    return {
        "publish_txt": txt_path,
        "publish_kit_json": json_path,
        "publish_kit": kit.to_dict(),
    }


def generate_viralls_thumbnails(
    project: VirallsProject,
    video_path: Path,
    out_dir: Path,
    *,
    plan: MediaPlan | None = None,
    build_dir: Path | None = None,
    brand_dir: Path | None = None,
    all_presets: bool = False,
) -> dict[str, Any]:
    """Trích khung nét nhất tại hero beat và dựng `cover_9x16.jpg` + `youtube_3x2.jpg`."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    bdir = Path(build_dir) if build_dir is not None else out.parent / "build"
    bdir.mkdir(parents=True, exist_ok=True)

    hero_beat, sec_beat = _resolve_hero_and_secondary_beats(project)
    hero_img, hero_scores = extract_sharpest_hero_frame(
        video_path, hero_beat, out_path=bdir / "hero_frame.jpg", plan=plan
    )
    sec_img: Path | None = None
    if sec_beat is not None:
        try:
            sec_img, _ = extract_sharpest_hero_frame(
                video_path, sec_beat, out_path=bdir / "hero_secondary.jpg", plan=plan, num_samples=5
            )
        except Exception:
            sec_img = None

    hook_text = _normalize_viralls_hook_text(project)
    focus_xy = project.thumbnail.focus_xy or hero_beat.focus_xy
    series_label = "HAY BIẾT TUỐT"

    primary_res: ThumbnailProResult = generate_thumbnail_pro(
        hero_img,
        out,
        hook_text=hook_text,
        preset=project.thumbnail.preset,
        series=series_label,
        secondary_image=sec_img,
        brand_dir=brand_dir or BRAND_DIR,
        focus_xy=focus_xy,
        size_3x2=VIRALLS_3X2_SIZE,
    )

    presets_out: dict[str, ThumbnailProResult] = {project.thumbnail.preset: primary_res}
    if all_presets:
        for preset_name in THUMBNAIL_PRESETS:
            p_res = generate_thumbnail_pro(
                hero_img,
                out / "presets" / preset_name,
                hook_text=hook_text,
                preset=preset_name,
                series=series_label,
                secondary_image=sec_img,
                brand_dir=brand_dir or BRAND_DIR,
                focus_xy=focus_xy,
                size_3x2=VIRALLS_3X2_SIZE,
            )
            presets_out[preset_name] = p_res

    return {
        "hero_frame": hero_img,
        "hero_beat_id": hero_beat.id,
        "hero_scores": hero_scores,
        "cover_9x16": primary_res.cover_9x16,
        "youtube_3x2": primary_res.youtube_3x2,
        "primary_result": primary_res,
        "presets": presets_out,
    }
