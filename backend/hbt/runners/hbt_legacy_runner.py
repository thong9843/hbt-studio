"""Runner dựng video HBT truyền thống & sinh giọng VieNeu theo cảnh."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hbt.core.hbt_voice import build_hbt_plan, synthesize_hbt
from hbt.models import Voice
from hbt.pipeline import cancel
from hbt.pipeline.audio import TailTrimNeedsConfirmation
from hbt.pipeline.cancel import RenderCancelled
from hbt.pipeline.render import RenderOptions
from hbt.postv.voice import VoiceError, build_plan, synthesize_plan
from hbt.runners.postv_runner import mirror_postv_render_to_workspace

if TYPE_CHECKING:
    from hbt.jobs import Job, JobManager

log = logging.getLogger(__name__)


def _timing_mtime(folder: Path) -> int | None:
    try:
        return (folder / "build" / "timing.json").stat().st_mtime_ns
    except OSError:
        return None


def run_legacy_render(manager: JobManager, job: Job) -> None:
    """Thực thi dựng video mặc định (HBT Core legacy / PostV render)."""
    from hbt.jobs import CANCELLED, DONE, FAILED, write_run_stats

    folder = manager.storage.project_dir(job.slug)
    cfg = manager.app_settings.load() if manager.app_settings is not None else None
    opts = RenderOptions(
        preview=job.preview,
        fps=job.fps,
        outro=job.outro,
        allow_long_trim=job.allow_long_trim,
        preview_seconds=job.preview_seconds,
        sensitive_words=manager.sensitive.load() if manager.sensitive is not None else None,
        library_dir=manager.library_dir,
        brand_dir=manager.brand_dir,
        whisper_model=cfg.whisper_model if cfg else None,
        whisper_timeout=cfg.whisper_timeout_seconds if cfg else None,
        job_id=job.id,
        aspect_mode=job.aspect_mode,
    )
    timing_before = _timing_mtime(folder)
    try:
        is_postv = manager.storage.kind_of(job.slug) == "postv"
        if is_postv:
            words = manager.postv_words.load() if manager.postv_words is not None else None
            result = manager._render_postv(
                folder,
                opts,
                progress=job._progress,
                cancel_token=job.token,
                censor_words=words,
            )
            result = mirror_postv_render_to_workspace(
                manager.storage.workspace_dir, folder, result, job.id
            )
        else:
            result = manager._render(folder, opts, progress=job._progress, cancel_token=job.token)

        rel = manager.storage.rel
        output = {
            "video": rel(result.video),
            "publish": rel(result.publish),
            "log": rel(result.log),
            "srt": rel(result.srt) if result.srt else None,
            "cover": rel(result.cover) if result.cover else None,
            "youtube_cover": rel(result.youtube_cover) if result.youtube_cover else None,
            "fps": result.fps,
            "width": result.width,
            "height": result.height,
            "duration": round(result.duration, 3),
            "lufs": round(result.lufs, 2) if result.lufs is not None else None,
            "preview_seconds": result.preview_seconds,
            "aligner": result.aligner,
            "aligner_info": result.aligner_info,
            "trimmed_tail": rel(result.trimmed_tail) if result.trimmed_tail else None,
            "trimmed_tail_seconds": (
                round(result.trimmed_tail_seconds, 2) if result.trimmed_tail else None
            ),
            "seconds": round(result.seconds, 1),
            "warnings": result.warnings,
        }
        align_cached = timing_before is not None and timing_before == _timing_mtime(folder)
        write_run_stats(result.job_dir, result.seconds, align_cached)
        eng = "postv" if is_postv else "core"
        try:
            proj_title = manager.storage.load_any(job.slug).title
        except Exception:  # noqa: BLE001
            proj_title = job.slug
        manager._upsert_render_index(
            engine=eng,
            slug=job.slug,
            title=proj_title,
            video_path=result.video,
            cover_path=result.cover or "",
            duration_sec=result.duration,
            publish_path=result.publish,
        )
        job._finish(DONE, output=output)
    except RenderCancelled:
        job._finish(CANCELLED)
    except TailTrimNeedsConfirmation as e:
        cut = manager.storage.rel(e.cut_file) if e.cut_file else None
        job._finish(FAILED, error=str(e), needs_confirmation=True, cut_audio=cut)
    except BaseException as e:  # noqa: BLE001
        log.exception("Lỗi job dựng '%s': %s", job.slug, e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)


def run_postv_voice(manager: JobManager, job: Job) -> None:
    """Sinh giọng từng đoạn PostV (tiến trình con VieNeu), nối thành `voice.wav`."""
    from hbt.jobs import CANCELLED, DONE, FAILED
    from hbt.postv.timeline import estimate_meme_pause_slots

    with manager._lock:
        manager.is_generating_voice[job.slug] = True
    try:
        with cancel.use_token(job.token):
            project = manager.storage.load_any(job.slug)
            job._progress(1, "voice", "Đang nạp danh sách giọng")
            assert manager.voice is not None
            plan, cast = build_plan(project, manager.voice.list_voices())

            def on_detail(detail: dict[str, Any]) -> None:
                job._progress(
                    float(detail.get("percent", 0)),
                    "voice",
                    str(detail.get("message", "")),
                    current=detail.get("current", 0),
                    total=detail.get("total", 0),
                    percent=detail.get("percent", 0),
                )

            post_gaps = estimate_meme_pause_slots(
                [s for s in project.segments if s.voice.strip()],
                manager.library_dir,
            )
            result = synthesize_plan(
                plan,
                manager.storage.project_dir(job.slug),
                manager.voice,
                cast,
                job._progress,
                post_gaps=post_gaps,
                on_detail=on_detail,
            )
        latest = manager.storage.load_any(job.slug)
        latest.voice = latest.voice.model_copy(
            update={"engine": "vieneu", "file": "voice.wav", "trim_end": None}
        )
        manager.storage.save_any(job.slug, latest)
        job._progress(
            100,
            "voice",
            "Đã sinh xong giọng",
            current=result.segments,
            total=result.segments,
            percent=100,
        )
        job._finish(
            DONE,
            output={
                "voice": manager.storage.rel(result.file),
                "seconds": round(result.seconds, 2),
                "segments": result.segments,
                "cast": result.cast,
                "generated": result.generated,
                "cached": result.cached,
            },
        )
    except RenderCancelled:
        job._finish(CANCELLED)
    except VoiceError as e:
        job._finish(FAILED, error=str(e))
    except Exception as e:  # noqa: BLE001
        job._finish(FAILED, error=str(e) or e.__class__.__name__)
    finally:
        with manager._lock:
            manager.is_generating_voice[job.slug] = False


def run_hbt_voice(manager: JobManager, job: Job) -> None:
    """Sinh giọng HBT theo cảnh (đã xử lý {} và |), nối thành `voice.wav`."""
    from hbt.jobs import CANCELLED, DONE, FAILED

    voice_id: str = job.hbt_voice_id  # type: ignore[attr-defined]
    try:
        with cancel.use_token(job.token):
            project = manager.storage.load(job.slug)
            job._progress(1, "voice", "Đang đọc lời các cảnh")
            plan = build_hbt_plan(project, voice_id)
            assert manager.voice is not None
            result = synthesize_hbt(
                plan, manager.storage.project_dir(job.slug), manager.voice, job._progress
            )
        latest = manager.storage.load(job.slug)
        latest.voice = Voice(file="voice.wav")
        manager.storage.save(job.slug, latest)
        job._progress(100, "voice", "Đã sinh xong giọng")
        job._finish(
            DONE,
            output={
                "voice": manager.storage.rel(result.file),
                "seconds": round(result.seconds, 2),
                "scenes": result.scenes,
                "voice_id": voice_id,
                "generated": result.generated,
                "cached": result.cached,
            },
        )
    except RenderCancelled:
        job._finish(CANCELLED)
    except VoiceError as e:
        job._finish(FAILED, error=str(e))
    except Exception as e:  # noqa: BLE001
        job._finish(FAILED, error=str(e) or e.__class__.__name__)
