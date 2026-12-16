"""Runner cô lập cho động cơ Chatting (`chatting_auto`, `chatting_render`)."""

from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING, Any

from hbt.pipeline.cancel import RenderCancelled

if TYPE_CHECKING:
    from hbt.jobs import Job, JobManager

log = logging.getLogger(__name__)


def run_chatting_auto(manager: JobManager, job: Job) -> None:
    """Thực thi job chatting_auto 4 pha."""
    from hbt.chatting.service import run_chatting_auto_job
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
        )
        chat_title = getattr(doc, "title", None) or job.slug
        manager._upsert_render_index(
            engine="chatting",
            slug=job.slug,
            title=chat_title,
            video_path=video_path,
            source_credit=f"{chat_title}\n#HayBietTuot #Chatting #Shorts",
        )
        output = {
            "slug": job.slug,
            "video": f"/api/chatting/{job.slug}/renders/{video_path.name}",
            "preview": job.preview,
        }
        job._finish(DONE, output=output)
    except RenderCancelled:
        job._finish(CANCELLED)
    except Exception as e:  # noqa: BLE001
        log.exception("Lỗi job chatting_render: %s", e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)
