"""Dịch vụ tự động hoá Chatting và điều phối job (chatting_auto, chatting_render)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from PIL import Image

from hbt.app_settings import resolve_online_api_key
from hbt.chatting.llm import GeminiChatClient, sanitize_chat_raw
from hbt.chatting.models import Character, ChatDoc, Message
from hbt.chatting.render import render_chat_video
from hbt.chatting.sources import (
    fetch_reddit,
    fetch_threads,
    parse_direct_script,
    parse_link,
)
from hbt.chatting.store import (
    get_project_dir,
    load_chat,
    save_chat,
    save_job,
    save_source,
)
from hbt.postv.voice import VoiceProvider
from hbt.shared.online_sources.reference_images import (
    WIKIMEDIA_USER_AGENT,
    search_pixabay_images,
    search_wikimedia_images,
)
from hbt.shared.online_sources.stickers_online import DEFAULT_HEADERS, search_giphy_stickers

logger = logging.getLogger(__name__)

ProgressEmit = Callable[[str, dict[str, Any]], None]


def run_chatting_auto_job(
    workspace_dir: Path,
    library_dir: Path,
    brand_dir: Path,
    voice_provider: VoiceProvider,
    chatting_model: str,
    raw_input: str,
    platform: str = "messenger",
    background_name: str = "minecraft4-1080p60",
    slug_override: str | None = None,
    direct_script: bool = False,
    target_duration_s: float | None = None,
    auto_fetch_online: bool = True,
    emit_event: ProgressEmit | None = None,
) -> tuple[str, Path]:
    """Chạy toàn bộ quy trình 4 pha của Chatting:
    1. Lấy bài (fetch)
    2. Viết chat (llm hoặc parse kịch bản trực tiếp)
    3. Giọng đọc (voice)
    4. Xem nhanh (preview)
    """
    slug = slug_override or f"chat-{int(time.time()) % 10000:04d}"

    def emit(phase: str, data: dict[str, Any]) -> None:
        save_job(
            workspace_dir,
            slug,
            {
                "slug": slug,
                "status": "done" if phase == "done" else "running",
                "phase": data.get("phase", phase),
                "percent": data.get("percent", 0),
                "text": data.get("text", ""),
                "timings": data.get("timings"),
                "video": data.get("video"),
                "updated_at": time.time(),
            },
        )
        if emit_event:
            emit_event(phase, data)

    timings: dict[str, Any] = {
        "fetch_s": 0.0,
        "llm_s": 0.0,
        "llm_tokens": 0,
        "llm_retry": 0,
        "model": chatting_model,
    }

    # Pha 1: Lấy bài
    emit("progress", {"phase": "fetch", "percent": 10, "text": "Đang lấy nội dung bài viết..."})
    t0_fetch = time.perf_counter()

    if direct_script:
        kind, link_url = "direct", None
        first_line = raw_input.strip().splitlines()[0] if raw_input.strip() else "Kịch bản"
        title = first_line[:40].strip()
        source_data = {
            "title": title,
            "body": raw_input,
            "comments": [],
            "source_url": None,
        }
    else:
        kind, link_url = parse_link(raw_input)
        if kind == "threads" and link_url:
            try:
                source_data = fetch_threads(link_url)
            except Exception as e:
                logger.warning("Không thể tải Threads trực tiếp: %s, dùng text dán", e)
                lines = [line.strip() for line in raw_input.strip().splitlines() if line.strip()]
                title = lines[0][:60] if lines else "Đoạn chat vui"
                body = "\n".join(lines[1:]) if len(lines) > 1 else lines[0] if lines else "Nội dung"
                source_data = {
                    "title": title,
                    "body": body,
                    "comments": [],
                    "source_url": link_url,
                }
        elif kind == "reddit" and link_url:
            source_data = fetch_reddit(link_url)
        else:
            # Dán chữ
            lines = [line.strip() for line in raw_input.strip().splitlines() if line.strip()]
            title = lines[0][:60] if lines else "Đoạn chat vui"
            body = "\n".join(lines[1:]) if len(lines) > 1 else lines[0] if lines else "Nội dung"
            source_data = {
                "title": title,
                "body": body,
                "comments": [],
                "source_url": None,
            }

    timings["fetch_s"] = round(time.perf_counter() - t0_fetch, 3)
    emit(
        "progress",
        {
            "phase": "fetch_done",
            "percent": 25,
            "text": f"Đã lấy xong bài ({timings['fetch_s']}s)",
            "timings": timings,
        },
    )

    # Đảm bảo thư mục dự án
    project_dir = get_project_dir(workspace_dir, slug)
    project_dir.mkdir(parents=True, exist_ok=True)

    # Pha 2: Viết chat (hoặc phân tích kịch bản trực tiếp)
    if direct_script:
        emit(
            "progress",
            {
                "phase": "llm",
                "percent": 30,
                "text": "Đang phân tích kịch bản trực tiếp...",
                "timings": timings,
            },
        )
        chat_raw = parse_direct_script(raw_input)
        chat_raw = sanitize_chat_raw(chat_raw)
        timings["llm_s"] = 0.0
        timings["llm_tokens"] = 0
    else:
        emit(
            "progress",
            {
                "phase": "llm",
                "percent": 30,
                "text": "Gemini đang viết kịch bản chat...",
                "timings": timings,
            },
        )
        llm_client = GeminiChatClient(model=chatting_model)
        chat_raw, llm_timings = llm_client.generate_chat(
            title=source_data["title"],
            body=source_data["body"],
            comments=source_data.get("comments"),
            platform=platform,
            target_duration_s=target_duration_s,
        )
        timings.update(llm_timings)
        chat_raw = sanitize_chat_raw(chat_raw)

    # Khởi tạo ChatDoc (gán giọng VieNeu khớp giới tính nữ/nam cho từng nhân vật)
    from hbt.chatting.voice import assign_character_voices

    raw_chars_for_voice = [dict(c) for c in chat_raw.get("characters", [])]
    assign_character_voices(raw_chars_for_voice, chat_raw.get("messages", []))

    characters: list[Character] = []
    for c in raw_chars_for_voice:
        characters.append(
            Character(
                id=str(c["id"]),
                name=str(c["name"]),
                side=str(c["side"]),  # type: ignore[arg-type]
                voice=str(c.get("voice") or "Adam bựa"),
                gender=c.get("gender"),  # type: ignore[arg-type]
                avatar=None,
            )
        )

    messages: list[Message] = []
    for m in chat_raw.get("messages", []):
        messages.append(
            Message(
                from_=m["from"],
                text=m["text"],
                display_text=m.get("display_text"),
                spoken_text=m.get("spoken_text"),
                sticker=m.get("sticker"),
                meme_id=m.get("meme_id"),
                beat_role=m.get("beat_role"),
                intensity=int(m.get("intensity", 2)),
                meme_query=m.get("meme_query"),
                sfx_query=m.get("sfx_query"),
                sfx_id=m.get("sfx_id"),
                asset_origin=m.get("asset_origin"),
                media_type=m.get("media_type") or "none",
                media_path=m.get("media_path"),
                media_hint=m.get("media_hint"),
            )
        )

    doc = ChatDoc(
        hbt_chat=1,
        title=chat_raw.get("title", source_data["title"]),
        platform=platform,
        source={"kind": kind, "url": link_url},
        background={"name": background_name, "seed": 7},
        music_mood=chat_raw.get("music_mood"),
        auto_fetch_online=auto_fetch_online,
        target_duration_s=target_duration_s,
        characters=characters,
        messages=messages,
        warnings=chat_raw.get("warnings", []),
    )

    # Smart Asset Director: chốt meme/sticker/SFX không spam, chống trùng lặp & tự tải online
    from hbt.shared.asset_director import AssetDirector

    director = AssetDirector(library_dir, workspace_dir, engine="chatting")
    effective_online = auto_fetch_online and (os.environ.get("CHATTING_FAKE_LLM") != "1")
    doc, director_report = director.direct_chat_doc(doc, auto_fetch_online=effective_online)
    director_summary = {
        "memes_kept": director_report.memes_kept,
        "memes_stripped": director_report.memes_stripped,
        "sfx_kept": director_report.sfx_kept,
        "fetched_online_count": director_report.fetched_online_count,
    }
    timings["director_summary"] = director_summary

    # Lưu chat.json và source.json
    save_chat(workspace_dir, slug, doc)
    source_record = {
        **source_data,
        "timings": timings,
        "director_summary": director_summary,
    }
    save_source(workspace_dir, slug, source_record)

    emit(
        "progress",
        {
            "phase": "llm_done",
            "percent": 50,
            "text": f"Viết xong kịch bản ({timings['llm_s']}s, {timings['llm_tokens']} tokens)",
            "timings": timings,
            "slug": slug,
            "doc": doc.model_dump(by_alias=True),
        },
    )

    # Pha 3 & 4: Giọng đọc và Dựng xem nhanh
    def on_render_progress(pct: int, msg: str) -> None:
        scaled_pct = 50 + int(pct * 0.5)
        phase_name = "voice" if pct < 35 else "render"
        emit(
            "progress",
            {
                "phase": phase_name,
                "percent": scaled_pct,
                "text": msg,
                "timings": timings,
                "slug": slug,
            },
        )

    video_path = render_chat_video(
        workspace_dir=workspace_dir,
        slug=slug,
        doc=doc,
        voice_provider=voice_provider,
        library_dir=library_dir,
        brand_dir=brand_dir,
        preview=True,
        progress=on_render_progress,
    )

    emit(
        "done",
        {
            "phase": "done",
            "percent": 100,
            "text": "Hoàn tất! Video xem nhanh đã sẵn sàng.",
            "slug": slug,
            "video": f"/api/chatting/{slug}/renders/{video_path.name}",
            "timings": timings,
        },
    )

    return slug, video_path


_MEDIA_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_MEDIA_VIDEO_EXTS = {".mp4", ".mov", ".webm"}
_CONTENT_TYPE_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}


def detect_chat_media_type(file_bytes: bytes, ext: str) -> str:
    """Xác định `image` hay `video` (GIF/WebP nhiều khung hình được coi là `video`)."""
    low_ext = ext.lower()
    if low_ext in _MEDIA_VIDEO_EXTS:
        return "video"
    if low_ext not in _MEDIA_IMAGE_EXTS:
        raise ValueError(f"Định dạng media không hỗ trợ: {low_ext}")
    with Image.open(BytesIO(file_bytes)) as im:
        is_anim = bool(getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1)
    return "video" if (low_ext in {".gif", ".webp"} and is_anim) else "image"


async def search_chat_media_online(
    query: str,
    *,
    kind: str = "all",
    limit: int = 12,
    workspace_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Tìm ảnh tĩnh / GIF / clip ngắn online qua các cổng dùng chung (fail-safe khi offline)."""
    q = (query or "").strip()
    if not q:
        return []
    lim = max(1, min(24, int(limit)))
    want_img = kind in ("all", "image")
    want_vid = kind in ("all", "video")

    def _search_images_sync() -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        with httpx.Client(timeout=4.5, follow_redirects=True) as client:
            try:
                pix = search_pixabay_images(
                    q, workspace_dir=workspace_dir, limit=lim, client=client
                )
            except Exception:
                pix = []
            try:
                wiki = search_wikimedia_images(q, limit=lim, client=client)
            except Exception:
                wiki = []
        for it in [*pix, *wiki]:
            dl = str(it.get("url") or "").strip()
            if not dl:
                continue
            ext = Path(urlparse(dl).path).suffix.lower()
            if ext not in _MEDIA_IMAGE_EXTS:
                ext = ".jpg"
            found.append(
                {
                    "id": str(it.get("id") or dl),
                    "title": str(it.get("title") or q)[:100],
                    "thumb_url": str(it.get("thumb_url") or dl),
                    "download_url": dl,
                    "media_type": "image",
                    "ext": ext,
                    "source": str(it.get("source") or "online"),
                }
            )
        return found

    async def _search_giphy_async() -> list[dict[str, Any]]:
        giphy_key = resolve_online_api_key("GIPHY_API_KEY", workspace_dir)
        if not giphy_key:
            return []
        try:
            async with httpx.AsyncClient(
                timeout=4.5, headers=DEFAULT_HEADERS, follow_redirects=True
            ) as client:
                rows = await search_giphy_stickers(q, api_key=giphy_key, limit=lim, client=client)
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for r in rows:
            dl = str(r.get("download_url") or "").strip()
            if not dl:
                continue
            out.append(
                {
                    "id": str(r.get("id") or dl),
                    "title": str(r.get("title") or q)[:100],
                    "thumb_url": str(r.get("preview_url") or dl),
                    "download_url": dl,
                    "media_type": "video",
                    "ext": str(r.get("ext") or ".gif"),
                    "source": "giphy",
                }
            )
        return out

    img_items: list[dict[str, Any]] = []
    vid_items: list[dict[str, Any]] = []
    if want_img and want_vid:
        img_items, vid_items = await asyncio.gather(
            asyncio.to_thread(_search_images_sync),
            _search_giphy_async(),
        )
    elif want_img:
        img_items = await asyncio.to_thread(_search_images_sync)
    elif want_vid:
        vid_items = await _search_giphy_async()

    # Xen kẽ GIF và ảnh khi tìm tất cả để người dùng thấy đủ cả hai loại ngay đầu danh sách
    merged: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    max_len = max(len(img_items), len(vid_items))
    for i in range(max_len):
        for bucket in (vid_items, img_items):
            if i < len(bucket):
                item = bucket[i]
                u = item["download_url"]
                if u not in seen_urls:
                    seen_urls.add(u)
                    merged.append(item)
                    if len(merged) >= lim:
                        return merged
    return merged


def download_and_attach_chat_media(
    workspace_dir: Path,
    slug: str,
    msg_index: int,
    *,
    download_url: str,
    media_type_hint: str | None = None,
) -> dict[str, Any]:
    """Tải media online vào `workspace/chatting/{slug}/media/` và gắn vào đúng tin nhắn."""
    url = (download_url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("URL media không hợp lệ")

    project_dir = get_project_dir(workspace_dir, slug)
    if not project_dir.is_dir():
        raise FileNotFoundError(f"Không tìm thấy dự án {slug}")

    doc = load_chat(workspace_dir, slug)
    if msg_index < 0 or msg_index >= len(doc.messages):
        raise IndexError(f"Không tìm thấy tin nhắn chỉ số {msg_index}")

    with httpx.Client(
        timeout=10.0, headers={"User-Agent": WIKIMEDIA_USER_AGENT}, follow_redirects=True
    ) as client:
        resp = client.get(url)
        resp.raise_for_status()
        raw = resp.content

    if len(raw) > 15 * 1024 * 1024:
        raise ValueError("Tệp media vượt quá giới hạn 15MB")

    ctype = str(resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    ext = Path(urlparse(url).path).suffix.lower()
    if ext not in (_MEDIA_IMAGE_EXTS | _MEDIA_VIDEO_EXTS):
        ext = _CONTENT_TYPE_TO_EXT.get(ctype, ".mp4" if media_type_hint == "video" else ".jpg")

    detected_type = detect_chat_media_type(raw, ext)
    media_dir = project_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{uuid.uuid4().hex[:10]}{ext}"
    (media_dir / fname).write_bytes(raw)

    rel_path = f"media/{fname}"
    msg = doc.messages[msg_index]
    msg.media_type = detected_type
    msg.media_path = rel_path
    save_chat(workspace_dir, slug, doc)

    return {
        "ok": True,
        "msg_id": msg_index,
        "media_type": detected_type,
        "media_path": rel_path,
        "message": msg.model_dump(by_alias=True),
        "doc": doc.model_dump(by_alias=True),
    }
