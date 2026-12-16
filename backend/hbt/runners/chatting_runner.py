"""Runner cô lập cho động cơ Chatting (`chatting_auto`, `chatting_render`)."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hbt.pipeline.cancel import RenderCancelled

if TYPE_CHECKING:
    from hbt.jobs import Job, JobManager

log = logging.getLogger(__name__)


def _sync_chatting_render_index(
    manager: JobManager,
    slug: str,
    video_path: Path,
    *,
    title: str | None = None,
) -> None:
    """Đồng bộ video + bìa + Publish Kit của Chatting vào `workspace/studio.db`."""
    renders_dir = video_path.parent
    cover_cand = renders_dir / "cover_9x16.jpg"
    pub_cand = renders_dir / "publish.txt"
    meta_cand = renders_dir / "meta.json"
    dur = 0.0
    resolved_title = title or slug
    if meta_cand.is_file():
        try:
            meta = json.loads(meta_cand.read_text(encoding="utf-8"))
            dur = float(meta.get("duration") or 0.0)
            resolved_title = str(meta.get("title") or resolved_title)
        except Exception:
            pass
    fallback_credit = f"{resolved_title}\n#HayBietTuot #Chatting #Shorts"
    manager._upsert_render_index(
        engine="chatting",
        slug=slug,
        title=resolved_title,
        video_path=video_path,
        cover_path=cover_cand if cover_cand.is_file() else "",
        duration_sec=dur,
        publish_path=pub_cand if pub_cand.is_file() else None,
        source_credit="" if pub_cand.is_file() else fallback_credit,
    )


def run_chatting_auto(manager: JobManager, job: Job) -> None:
    """Thực thi job chatting_auto 4 pha."""
    from hbt.chatting.service import run_chatting_auto_job
    from hbt.chatting.store import load_chat
    from hbt.jobs import CANCELLED, DONE, FAILED

    def on_event(event_type: str, data: dict[str, Any]) -> None:
        if event_type == "progress":
            pct = data.get("percent", 0)
            phase = data.get("phase", "")
            msg = data.get("text", "")
            extra = {k: v for k, v in data.items() if k not in ("progress", "step", "message")}
            job._progress(pct, phase, msg, **extra)
        else:
            job._emit(event_type, data)

    workspace_dir = manager.storage.workspace_dir
    try:
        chatting_model = getattr(job, "chatting_model", None) or os.environ.get(
            "CHATTING_MODEL", "gemini-3.1-flash-lite"
        )
        slug, video_path = run_chatting_auto_job(
            workspace_dir=workspace_dir,
            library_dir=manager.library_dir,
            brand_dir=manager.brand_dir,
            voice_provider=manager.voice,
            chatting_model=chatting_model,
            raw_input=job.chatting_input,  # type: ignore[attr-defined]
            platform=job.chatting_platform,  # type: ignore[attr-defined]
            background_name=job.chatting_background,  # type: ignore[attr-defined]
            slug_override=job.slug,
            direct_script=getattr(job, "chatting_direct_script", False),
            target_duration_s=getattr(job, "chatting_target_duration_s", None),
            auto_fetch_online=getattr(job, "chatting_auto_fetch_online", True),
            emit_event=on_event,
        )
        job.slug = slug
        try:
            doc_title = getattr(load_chat(workspace_dir, slug), "title", None) or slug
        except Exception:
            doc_title = slug
        _sync_chatting_render_index(manager, slug, video_path, title=doc_title)
        output = {
            "slug": slug,
            "video": f"/api/chatting/{slug}/renders/{video_path.name}",
        }
        job._finish(DONE, output=output)
    except RenderCancelled:
        job._finish(CANCELLED)
    except Exception as e:  # noqa: BLE001
        log.exception("Lỗi job chatting_auto: %s", e)
        from hbt.chatting.store import save_job

        save_job(
            workspace_dir,
            job.slug,
            {
                "slug": job.slug,
                "status": "failed",
                "percent": 0,
                "error": str(e) or e.__class__.__name__,
                "updated_at": time.time(),
            },
        )
        job._finish(FAILED, error=str(e) or e.__class__.__name__)


def run_chatting_render(manager: JobManager, job: Job) -> None:
    """Thực thi job chatting_render."""
    from hbt.chatting.render import render_chat_video
    from hbt.chatting.store import load_chat
    from hbt.jobs import CANCELLED, DONE, FAILED

    def on_progress(pct: int, msg: str) -> None:
        job._progress(pct, "render", msg, percent=pct, text=msg)

    try:
        workspace_dir = manager.storage.workspace_dir
        doc = load_chat(workspace_dir, job.slug)
        video_path = render_chat_video(
            workspace_dir=workspace_dir,
            slug=job.slug,
            doc=doc,
            voice_provider=manager.voice,
            library_dir=manager.library_dir,
            brand_dir=manager.brand_dir,
            preview=job.preview,
            progress=on_progress,
            aspect_mode=getattr(job, "aspect_mode", None),
            outro=job.outro,
            thumbnail_preset=getattr(job, "thumbnail_preset", None),
        )
        chat_title = getattr(doc, "title", None) or job.slug
        _sync_chatting_render_index(manager, job.slug, video_path, title=chat_title)
        renders_dir = video_path.parent
        cover_file = renders_dir / "cover_9x16.jpg"
        yt_cover_file = renders_dir / "youtube_3x2.jpg"
        pub_file = renders_dir / "publish.txt"
        output = {
            "slug": job.slug,
            "video": f"/api/chatting/{job.slug}/renders/{video_path.name}",
            "preview": job.preview,
            "cover": f"/api/chatting/{job.slug}/renders/{cover_file.name}"
            if cover_file.is_file()
            else None,
            "youtube_cover": f"/api/chatting/{job.slug}/renders/{yt_cover_file.name}"
            if yt_cover_file.is_file()
            else None,
            "publish": f"/api/chatting/{job.slug}/renders/{pub_file.name}"
            if pub_file.is_file()
            else None,
        }
        job._finish(DONE, output=output)
    except RenderCancelled:
        job._finish(CANCELLED)
    except Exception as e:  # noqa: BLE001
        log.exception("Lỗi job chatting_render: %s", e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)
