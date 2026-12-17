"""Đóng gói Publish Kit Pro & Auto-Thumbnail High-CTR dùng chung cho StickV."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from hbt.shared.ffmpeg_utils import extract_frame_rgb
from hbt.shared.publish_kit import (
    PublishKit,
    build_publish_kit,
    format_publish_txt,
    write_publish_kit,
)
from hbt.shared.thumbnail_pro import (
    THUMBNAIL_PRESETS,
    ThumbnailProResult,
    generate_thumbnail_pro,
    normalize_thumbnail_preset,
)
from hbt.stickv.backdrops import normalize_domain
from hbt.stickv.models import STICKV_ASPECT_SIZES, StickvProject
from hbt.stickv.stage import resolve_stage_palette

logger = logging.getLogger(__name__)

_DOMAIN_TO_KIT_TOPIC: dict[str, str] = {
    "physics_science": "science",
    "history_geo": "history",
    "cosmos_mystery": "mystery",
    "psychology_story": "fun",
    "paper_classic": "science",
}

_HOOK_EMOTIONS = frozenset({"shock", "excited", "curious", "idea"})


def _resolve_stickv_kit_topic(project: StickvProject) -> str:
    raw_topic = str(getattr(project, "topic", "") or "").strip().lower()
    if raw_topic in {"history", "science", "mystery", "fun"}:
        return raw_topic
    norm_domain = normalize_domain(getattr(project, "domain", "paper_classic"))
    return _DOMAIN_TO_KIT_TOPIC.get(norm_domain, "science")


def build_stickv_publish_kit(
    project: StickvProject,
    *,
    use_llm: bool = True,
    timeout: float = 15.0,
) -> PublishKit:
    """Tạo gói Publish Kit Pro cho StickV (`gemini-3.1-flash-lite` + fallback offline)."""
    segments_text = [
        (b.narration or "").strip() for b in project.beats if (b.narration or "").strip()
    ]
    topic = _resolve_stickv_kit_topic(project)
    eff_llm = bool(use_llm and os.environ.get("STICKV_FAKE_LLM") != "1")
    return build_publish_kit(
        title=project.title,
        segments_text=segments_text,
        topic=topic,
        series="Hay Biết Tuốt",
        use_llm=eff_llm,
        timeout=timeout,
        engine="stickv",
        source_title=project.title,
    )


def format_stickv_publish_text(project: StickvProject, kit: PublishKit) -> str:
    """Xuất văn bản `publish.txt` (`[TikTok]` / `[YouTube Shorts]`)."""
    return format_publish_txt(
        kit,
        title=project.title,
        series="Hay Biết Tuốt",
        thumbnail_lines=[kit.thumbnail_hook] if kit.thumbnail_hook else None,
    )


def write_stickv_publish_kit(
    out_dir: Path,
    project: StickvProject,
    kit: PublishKit,
) -> tuple[Path, Path]:
    """Ghi nguyên tử `publish.txt` + `publish_kit.json` cho StickV."""
    return write_publish_kit(
        out_dir,
        kit,
        title=project.title,
        series="Hay Biết Tuốt",
        thumbnail_lines=[kit.thumbnail_hook] if kit.thumbnail_hook else None,
    )


def _image_resolution_score(path: Path) -> int:
    try:
        with Image.open(path) as im:
            return int(im.width) * int(im.height)
    except Exception:
        return 0


def _collect_visual_candidates(
    project_dir: Path,
    project: StickvProject,
    build_dir: Path,
    visual_sources: list[dict[str, Any]] | None,
) -> list[tuple[float, Path]]:
    rows: list[dict[str, Any]] = []
    if visual_sources is not None:
        rows = list(visual_sources)
    else:
        vs_path = build_dir / "visual_sources.json"
        if vs_path.is_file():
            try:
                loaded = json.loads(vs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    rows = [r for r in loaded if isinstance(r, dict)]
            except Exception:
                rows = []

    by_beat = {str(r.get("beat_id") or ""): r for r in rows}
    total_b = max(1, len(project.beats))
    scored: list[tuple[float, Path]] = []
    seen: set[str] = set()

    for idx, beat in enumerate(project.beats):
        cand: Path | None = None
        if beat.media_path:
            mp = Path(beat.media_path)
            cand_m = (project_dir / mp) if not mp.is_absolute() else mp
            if cand_m.is_file() and cand_m.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                cand = cand_m
        if cand is None:
            row = by_beat.get(beat.id) or {}
            rp = str(row.get("path") or "").strip()
            if rp:
                p_row = Path(rp)
                if p_row.is_file() and p_row.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                    cand = p_row
        if cand is None:
            continue
        key = str(cand.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        px = _image_resolution_score(cand)
        if px < 120 * 120:
            continue
        score = min(3.0, px / 400_000.0)
        if idx == 0:
            score += 2.5
        elif idx == max(0, total_b // 2):
            score += 1.5
        if str(getattr(beat, "emotion", "") or "").lower() in _HOOK_EMOTIONS:
            score += 1.0
        scored.append((round(score, 4), cand))

    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


def _extract_video_cover_frame(
    video_path: Path,
    dest_jpg: Path,
    *,
    width: int,
    height: int,
    timestamp_s: float = 0.8,
) -> Path | None:
    arr = extract_frame_rgb(video_path, timestamp_s, width=width, height=height)
    if arr is None:
        return None
    dest_jpg.parent.mkdir(parents=True, exist_ok=True)
    im = Image.fromarray(arr, mode="RGB")
    try:
        im.save(dest_jpg, format="JPEG", quality=92)
    finally:
        im.close()
    return dest_jpg if dest_jpg.is_file() else None


def _render_backdrop_cover_fallback(project: StickvProject, dest_jpg: Path) -> Path:
    w, h = STICKV_ASPECT_SIZES.get(project.aspect, (1080, 1920))
    pal = resolve_stage_palette(getattr(project, "domain", "paper_classic"), project.theme)
    bg_rgb = pal["bg"][:3]
    accent_rgb = pal["accent"][:3]
    canvas = Image.new("RGB", (w, h), bg_rgb)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, w, max(24, h // 14)), fill=accent_rgb)
    dest_jpg.parent.mkdir(parents=True, exist_ok=True)
    try:
        canvas.save(dest_jpg, format="JPEG", quality=92)
    finally:
        canvas.close()
    return dest_jpg


def pick_stickv_thumbnail_sources(
    workspace_dir: Path,
    slug: str,
    project: StickvProject,
    build_dir: Path,
    *,
    rendered_mp4: Path | None = None,
    visual_sources: list[dict[str, Any]] | None = None,
) -> tuple[Path, Path | None]:
    """Chọn ảnh nền chính + ảnh phụ cho Thumbnail Pro của StickV (hỗ trợ `9:16` và `16:9`)."""
    project_dir = workspace_dir / "stickv" / slug
    build_dir.mkdir(parents=True, exist_ok=True)
    w, h = STICKV_ASPECT_SIZES.get(project.aspect, (1080, 1920))

    primary_path: Path | None = None
    custom_rel = getattr(project, "custom_cover", None)
    if custom_rel:
        cpath = Path(custom_rel)
        cand = (project_dir / custom_rel) if not cpath.is_absolute() else cpath
        if cand.is_file():
            primary_path = cand

    candidates = _collect_visual_candidates(project_dir, project, build_dir, visual_sources)
    secondary_path: Path | None = None

    if primary_path is None and candidates:
        primary_path = candidates[0][1]
        if len(candidates) > 1:
            secondary_path = candidates[1][1]
    elif primary_path is not None and candidates:
        for _sc, cand_p in candidates:
            if str(cand_p.resolve()).lower() != str(primary_path.resolve()).lower():
                secondary_path = cand_p
                break

    if primary_path is None:
        candidate_mp4 = rendered_mp4
        if candidate_mp4 is None or not candidate_mp4.is_file():
            renders_dir = project_dir / "renders"
            for name in ("final.mp4", "preview.mp4"):
                cand_v = renders_dir / name
                if cand_v.is_file():
                    candidate_mp4 = cand_v
                    break
        if candidate_mp4 is not None and candidate_mp4.is_file():
            extracted = _extract_video_cover_frame(
                candidate_mp4,
                build_dir / "_thumb_src_frame.jpg",
                width=w,
                height=h,
                timestamp_s=0.8,
            )
            if extracted is not None:
                primary_path = extracted

    if primary_path is None:
        primary_path = _render_backdrop_cover_fallback(
            project, build_dir / "_thumb_src_backdrop.jpg"
        )

    return primary_path, secondary_path


def generate_stickv_thumbnails(
    workspace_dir: Path,
    slug: str,
    project: StickvProject,
    brand_dir: Path,
    renders_dir: Path,
    *,
    rendered_mp4: Path | None = None,
    visual_sources: list[dict[str, Any]] | None = None,
    hook_text: str | None = None,
    preset: str | None = None,
    publish_kit: PublishKit | None = None,
) -> ThumbnailProResult:
    """Sinh cặp ảnh bìa `cover_9x16.jpg` + `youtube_3x2.jpg` chuẩn High-CTR cho StickV."""
    project_dir = workspace_dir / "stickv" / slug
    build_dir = project_dir / "build"
    primary_img, secondary_img = pick_stickv_thumbnail_sources(
        workspace_dir,
        slug,
        project,
        build_dir,
        rendered_mp4=rendered_mp4,
        visual_sources=visual_sources,
    )
    chosen_preset = normalize_thumbnail_preset(
        preset if preset is not None else getattr(project, "thumbnail_preset", None)
    )
    eff_hook = (
        (hook_text or "").strip()
        or (publish_kit.thumbnail_hook if publish_kit is not None else "")
        or project.title
    )
    return generate_thumbnail_pro(
        primary_img,
        renders_dir,
        hook_text=eff_hook,
        series="HAY BIẾT TUỐT",
        preset=chosen_preset,
        secondary_image=secondary_img,
        brand_dir=brand_dir,
    )


__all__ = [
    "THUMBNAIL_PRESETS",
    "build_stickv_publish_kit",
    "format_stickv_publish_text",
    "generate_stickv_thumbnails",
    "pick_stickv_thumbnail_sources",
    "write_stickv_publish_kit",
]
