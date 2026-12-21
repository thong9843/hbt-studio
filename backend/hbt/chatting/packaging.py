"""Đóng gói Publish Kit Pro & Auto-Thumbnail High-CTR dùng chung cho Chatting."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from hbt.chatting.models import ChatDoc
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

logger = logging.getLogger(__name__)

DEFAULT_CHATTING_THUMBNAIL_PRESET = "split_contrast"

_GENERIC_HOOKS = frozenset({"đoạn chat vui", "hay biết tuốt", "tin nhắn mới", "câu chuyện hay"})
_CLICKBAIT_HOOK_RE = re.compile(
    r"(?i)\b(?:cực\s+sốc|gây\s+sốc|sốc\s+nặng|chấn\s+động|gây\s+bão|"
    r"không\s+thể\s+tin\s+nổi|xem\s+ngay\s+kẻo\s+lỡ)\b[!?:]*"
)
_TAIL_STOP_WORDS = frozenset(
    {"và", "của", "cho", "với", "là", "mà", "thì", "rồi", "để", "nhé", "nha", "ạ", "ơi", "luôn"}
)


def refine_chatting_thumbnail_hook(doc: ChatDoc, candidate: str | None = None) -> str:
    """Chốt câu hook bìa Chatting 4–6 từ giàu tò mò, không clickbait, ưu tiên cú bẻ lái."""

    def _clean(raw: str) -> list[str]:
        s = _CLICKBAIT_HOOK_RE.sub("", raw or "")
        s = re.sub(r"[\"'“”‘’()\[\]{}]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip(" ,.;:!?…-")
        return [w for w in s.split() if w]

    def _fit_4_to_6(words: list[str]) -> str:
        ws = list(words)
        if len(ws) > 6:
            ws = ws[:6]
            while len(ws) > 4 and ws[-1].lower().strip(",.;:!?…") in _TAIL_STOP_WORDS:
                ws.pop()
        if len(ws) == 3:
            ws = ["Sự", "thật", *ws]
        elif len(ws) == 2:
            ws = ["Sự", "thật", "về", *ws]
        elif len(ws) == 1:
            ws = ["Bất", "ngờ", "với", *ws]
        elif not ws:
            ws = ["Tin", "nhắn", "bất", "ngờ"]
        return " ".join(ws[:6]).strip(" ,.;:…")

    cand_words = _clean(candidate or "")
    cand_low = " ".join(cand_words).lower()
    if 4 <= len(cand_words) <= 6 and cand_low not in _GENERIC_HOOKS:
        return " ".join(cand_words)

    title_words = _clean(doc.title)
    if title_words and " ".join(title_words).lower() not in _GENERIC_HOOKS:
        if 4 <= len(title_words) <= 6:
            return " ".join(title_words)
        if len(title_words) < 4:
            return _fit_4_to_6(title_words)

    for role in ("twist", "punchline", "turn"):
        for m in doc.messages:
            if str(getattr(m, "beat_role", "") or "").lower() == role:
                mw = _clean(m.display_text or m.text)
                if len(mw) >= 4:
                    return _fit_4_to_6(mw)

    return _fit_4_to_6(cand_words or title_words)


_MOOD_TO_KIT_TOPIC: dict[str, str] = {
    "vui_nhon": "fun",
    "kich_tinh": "history",
    "hanh_dong": "history",
    "bi_an": "mystery",
    "thu_gian": "science",
}


def _resolve_chat_source_meta(
    doc: ChatDoc, source_data: dict[str, Any] | None = None
) -> tuple[str, str, str]:
    src = source_data or {}
    source_url = str(src.get("source_url") or getattr(doc.source, "url", "") or "").strip()
    kind = str(getattr(doc.source, "kind", "") or "").strip().lower()
    if source_url:
        if "reddit" in source_url.lower() or kind == "reddit":
            credit = f"Credit: Reddit · {source_url}"
            platform = "reddit"
        elif "threads" in source_url.lower() or kind == "threads":
            credit = f"Credit: Threads · {source_url}"
            platform = "threads"
        else:
            credit = f"Credit: {source_url}"
            platform = kind or doc.platform
    elif kind == "reddit":
        credit = "Credit: Reddit"
        platform = "reddit"
    elif kind == "threads":
        credit = "Credit: Threads"
        platform = "threads"
    else:
        credit = "Hay Biết Tuốt Chatting"
        platform = doc.platform
    return source_url, credit, platform


def build_chatting_publish_kit(
    doc: ChatDoc,
    source_data: dict[str, Any] | None = None,
    *,
    use_llm: bool = True,
    timeout: float = 15.0,
) -> PublishKit:
    """Tạo gói Publish Kit Pro cho Chatting (`gemini-3.1-flash-lite` + fallback offline)."""
    char_names = {c.id: c.name for c in doc.characters}
    segments_text = [
        f"{char_names.get(m.from_, m.from_)}: {m.display_text or m.text}"
        for m in doc.messages
        if (m.display_text or m.text).strip()
    ]
    source_url, source_credit, source_platform = _resolve_chat_source_meta(doc, source_data)
    mood_key = str(getattr(doc, "music_mood", "") or "").strip().lower()
    topic = _MOOD_TO_KIT_TOPIC.get(mood_key, "fun")
    eff_llm = bool(use_llm and os.environ.get("CHATTING_FAKE_LLM") != "1")

    kit = build_publish_kit(
        title=doc.title,
        segments_text=segments_text,
        topic=topic,
        series="Hay Biết Tuốt",
        use_llm=eff_llm,
        timeout=timeout,
        engine="chatting",
        source_credit=source_credit,
        source_url=source_url,
        source_title=doc.title,
        source_platform=source_platform,
    )
    refined_hook = refine_chatting_thumbnail_hook(doc, kit.thumbnail_hook)
    return replace(kit, thumbnail_hook=refined_hook)


def format_chatting_publish_text(
    doc: ChatDoc,
    kit: PublishKit,
    source_data: dict[str, Any] | None = None,
) -> str:
    """Xuất văn bản `publish.txt` giữ `[TikTok]`, `[YouTube Shorts]` và nguồn gốc."""
    _ = (doc, source_data)
    return format_publish_txt(
        kit,
        title=doc.title,
        series="Hay Biết Tuốt",
        thumbnail_lines=[kit.thumbnail_hook] if kit.thumbnail_hook else None,
    )


def write_chatting_publish_kit(
    out_dir: Path,
    doc: ChatDoc,
    kit: PublishKit,
    source_data: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Ghi nguyên tử `publish.txt` + `publish_kit.json` cho Chatting."""
    _ = source_data
    return write_publish_kit(
        out_dir,
        kit,
        title=doc.title,
        series="Hay Biết Tuốt",
        thumbnail_lines=[kit.thumbnail_hook] if kit.thumbnail_hook else None,
    )


def pick_peak_message_index(doc: ChatDoc) -> int:
    """Chọn tin nhắn cao trào/nổi bật nhất để trích khung nền bìa (media > twist/punchline)."""
    msgs = doc.messages
    if not msgs:
        return 0

    best_idx = max(0, min(len(msgs) - 1, int(len(msgs) * 0.65)))
    best_score = -1.0
    for idx, m in enumerate(msgs):
        score = float(getattr(m, "intensity", 2) or 2)
        role = str(getattr(m, "beat_role", "") or "").lower()
        if role in ("twist", "punchline"):
            score += 4.0
        elif role == "turn":
            score += 2.0
        if getattr(m, "media_type", "none") != "none" and getattr(m, "media_path", None):
            score += 5.0
        if getattr(m, "sticker", None):
            score += 1.5
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _render_static_chat_cover_source(
    project_dir: Path,
    doc: ChatDoc,
    msg_idx: int,
    dest_path: Path,
) -> Path:
    """Dựng khung chat Pillow sắc nét làm nền bìa fallback khi chưa có file MP4."""
    from hbt.chatting.draw import CANVAS_HEIGHT, CANVAS_WIDTH, ChatFrameRenderer
    from hbt.chatting.themes import get_theme

    avatar_images: dict[str, Image.Image] = {}
    for c in doc.characters:
        if c.avatar:
            av = project_dir / c.avatar
            if av.is_file():
                try:
                    avatar_images[c.id] = Image.open(av).convert("RGBA")
                except Exception:
                    pass

    theme = get_theme(doc.platform)
    renderer = ChatFrameRenderer(theme, doc.characters, avatar_images, project_dir=project_dir)
    bg = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), (20, 24, 38))
    draw = ImageDraw.Draw(bg)
    # Điểm nhấn gradient đơn giản trên nền để bìa có chiều sâu
    draw.rectangle((0, 0, CANVAS_WIDTH, CANVAS_HEIGHT // 2), fill=(26, 33, 52))
    try:
        upto = max(1, min(len(doc.messages), msg_idx + 1))
        fg = renderer.render_chat_view(doc.messages[:upto])
        bg_rgba = bg.convert("RGBA")
        bg_rgba.alpha_composite(fg)
        fg.close()
        rgb = bg_rgba.convert("RGB")
        bg_rgba.close()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        rgb.save(dest_path, format="JPEG", quality=92)
        rgb.close()
    finally:
        bg.close()
        renderer.close()
        for av in avatar_images.values():
            av.close()
    return dest_path


def _extract_frame_to_jpeg(video_path: Path, timestamp_s: float, out_jpg: Path) -> Path | None:
    arr = extract_frame_rgb(video_path, timestamp_s, width=1080, height=1920)
    if arr is None:
        return None
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    im = Image.fromarray(arr, mode="RGB")
    try:
        im.save(out_jpg, format="JPEG", quality=92)
    finally:
        im.close()
    return out_jpg if out_jpg.is_file() else None


def resolve_chatting_thumbnail_sources(
    workspace_dir: Path,
    slug: str,
    doc: ChatDoc,
    library_dir: Path,
    build_dir: Path,
    *,
    rendered_mp4: Path | None = None,
    peak_time_s: float | None = None,
) -> tuple[Path, Path | None]:
    """Chọn ảnh nền chính + ảnh phụ cho Thumbnail Pro của Chatting."""
    _ = library_dir
    project_dir = workspace_dir / "chatting" / slug
    build_dir.mkdir(parents=True, exist_ok=True)

    primary_path: Path | None = None
    custom_rel = getattr(doc, "custom_cover", None)
    if custom_rel:
        cpath = Path(custom_rel)
        cand = (project_dir / custom_rel) if not cpath.is_absolute() else cpath
        if cand.is_file():
            primary_path = cand

    candidate_mp4 = rendered_mp4
    if candidate_mp4 is None or not candidate_mp4.is_file():
        renders_dir = project_dir / "renders"
        mp4s = sorted(
            (p for p in renders_dir.glob("render_*.mp4") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if mp4s:
            candidate_mp4 = mp4s[0]
        elif (project_dir / "preview.mp4").is_file():
            candidate_mp4 = project_dir / "preview.mp4"

    if primary_path is None and candidate_mp4 is not None and candidate_mp4.is_file():
        ts = max(0.8, float(peak_time_s)) if peak_time_s is not None else 5.0
        extracted = _extract_frame_to_jpeg(candidate_mp4, ts, build_dir / "thumb_peak_frame.jpg")
        if extracted is not None:
            primary_path = extracted

    if primary_path is None:
        peak_idx = pick_peak_message_index(doc)
        primary_path = _render_static_chat_cover_source(
            project_dir, doc, peak_idx, build_dir / "thumb_peak_fallback.jpg"
        )

    # Ảnh phụ cho preset `split_contrast`: ưu tiên ảnh đính kèm trong bong bóng, fallback frame đầu
    secondary_path: Path | None = None
    for m in doc.messages:
        if getattr(m, "media_type", "none") == "image" and getattr(m, "media_path", None):
            mp = project_dir / str(m.media_path)
            if mp.is_file() and mp.resolve() != primary_path.resolve():
                secondary_path = mp
                break

    if secondary_path is None and candidate_mp4 is not None and candidate_mp4.is_file():
        sec_ts = max(0.5, (float(peak_time_s) * 0.35) if peak_time_s else 1.8)
        extracted_sec = _extract_frame_to_jpeg(
            candidate_mp4, sec_ts, build_dir / "thumb_secondary_frame.jpg"
        )
        if extracted_sec is not None:
            secondary_path = extracted_sec

    if secondary_path is None:
        sec_idx = min(2, max(0, len(doc.messages) - 1))
        secondary_path = _render_static_chat_cover_source(
            project_dir, doc, sec_idx, build_dir / "thumb_secondary_fallback.jpg"
        )

    return primary_path, secondary_path


def generate_chatting_thumbnails(
    workspace_dir: Path,
    slug: str,
    doc: ChatDoc,
    library_dir: Path,
    brand_dir: Path | None,
    out_dir: Path,
    *,
    hook_text: str | None = None,
    preset: str | None = None,
    rendered_mp4: Path | None = None,
    peak_time_s: float | None = None,
    publish_kit: PublishKit | None = None,
) -> ThumbnailProResult:
    """Dựng cặp ảnh bìa `cover_9x16.jpg` (1080x1920) + `youtube_3x2.jpg` (1080x720) cho Chatting."""
    eff_preset = normalize_thumbnail_preset(
        preset or getattr(doc, "thumbnail_preset", None) or DEFAULT_CHATTING_THUMBNAIL_PRESET
    )
    kit = publish_kit or build_chatting_publish_kit(doc, use_llm=False)
    eff_hook = (hook_text or "").strip() or refine_chatting_thumbnail_hook(
        doc, kit.thumbnail_hook or doc.title
    )
    build_dir = workspace_dir / "chatting" / slug / "build"

    primary_img, secondary_img = resolve_chatting_thumbnail_sources(
        workspace_dir,
        slug,
        doc,
        library_dir,
        build_dir,
        rendered_mp4=rendered_mp4,
        peak_time_s=peak_time_s,
    )

    return generate_thumbnail_pro(
        primary_img,
        out_dir,
        hook_text=eff_hook,
        preset=eff_preset,
        series="Hay Biết Tuốt",
        secondary_image=secondary_img,
        brand_dir=brand_dir,
    )


__all__ = [
    "DEFAULT_CHATTING_THUMBNAIL_PRESET",
    "THUMBNAIL_PRESETS",
    "build_chatting_publish_kit",
    "format_chatting_publish_text",
    "generate_chatting_thumbnails",
    "pick_peak_message_index",
    "refine_chatting_thumbnail_hook",
    "resolve_chatting_thumbnail_sources",
    "write_chatting_publish_kit",
]
