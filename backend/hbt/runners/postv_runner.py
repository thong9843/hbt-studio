"""Runner cô lập cho động cơ PostV (`postv_auto`, `postv_quick`)."""

from __future__ import annotations

import dataclasses
import json
import logging
import random
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from hbt.library import MusicLibrary
from hbt.models import Music
from hbt.pipeline import cancel
from hbt.pipeline.cancel import RenderCancelled
from hbt.pipeline.render import RenderOptions
from hbt.postv.auto_script import build_auto_script, load_script_styles
from hbt.postv.backgrounds import BackgroundLibrary
from hbt.postv.models import PostvProject
from hbt.postv.voice import VoiceError, VoiceUnavailable, build_plan, resolve_cast, synthesize_plan
from hbt.storage import Unprocessable

if TYPE_CHECKING:
    from hbt.jobs import Job, JobManager

log = logging.getLogger(__name__)


def mirror_postv_render_to_workspace(
    workspace_dir: Path, project_dir: Path, result: Any, job_id: str
) -> Any:
    """Đồng bộ thư mục render PostV vào `projects/<slug>/renders/<job_id>/` khi nó nằm ngoài
    `workspace` để `storage.rel()` và `/api/files/projects/...` phục vụ ổn định."""
    raw_job_dir = getattr(result, "job_dir", None)
    if raw_job_dir is None:
        return result
    job_dir = Path(raw_job_dir).resolve()
    ws = Path(workspace_dir).resolve()
    if job_dir.is_relative_to(ws) or not job_dir.is_dir():
        return result

    dest_dir = (Path(project_dir).resolve() / "renders" / job_id).resolve()
    shutil.copytree(job_dir, dest_dir, dirs_exist_ok=True)
    updates: dict[str, Any] = {"job_dir": dest_dir}
    for field in (
        "video",
        "publish",
        "log",
        "srt",
        "cover",
        "youtube_cover",
        "trimmed_tail",
    ):
        val = getattr(result, field, None)
        if isinstance(val, (Path, str)) and str(val):
            resolved = Path(val).resolve()
            if resolved.is_relative_to(job_dir):
                updates[field] = dest_dir / resolved.relative_to(job_dir)
    if dataclasses.is_dataclass(result):
        return dataclasses.replace(result, **updates)
    return SimpleNamespace(**(vars(result) | updates))


def run_postv_auto(manager: JobManager, job: Job) -> None:
    """Thực thi chuỗi 7 pha tự động cho PostV (PVA)."""
    from hbt.jobs import CANCELLED, DONE, FAILED

    pdir = manager.storage.project_dir(job.slug)
    try:
        with cancel.use_token(job.token):
            project = manager.storage.load_any(job.slug)
            if not isinstance(project, PostvProject):
                raise Unprocessable("Chỉ dự án PostV mới hỗ trợ tạo tự động")

            opts = getattr(job, "auto_options", {})
            style_id = opts.get("style", "ke-chuyen")
            comments_count = opts.get("comments", 3)
            voices_mode = opts.get("voices", "random")
            seed = opts.get("seed", 1)

            job._progress(5, "parse", "Pha 1/7: Kiểm tra bài và bình luận")
            if not project.post.text.strip():
                raise Unprocessable("Chưa có chữ bài gốc để tạo tự động")

            job._progress(15, "script", f"Pha 2–3/7: Soạn kịch bản phong cách '{style_id}'")
            settings_dir = (
                manager.storage.workspace_dir / "settings"
                if manager.storage.workspace_dir
                else None
            )
            styles = load_script_styles(settings_dir)
            project = build_auto_script(
                project,
                style_id=style_id,
                comments_count=comments_count,
                voices_mode=voices_mode,
                seed=seed,
                styles=styles,
            )
            project.auto.style = style_id
            project.auto.comments = comments_count
            project.auto.voices = voices_mode
            project.auto.seed = seed
            manager.storage.save_any(job.slug, project)

            job._progress(25, "cast", "Pha 4/7: Phân chia giọng đọc từng người")
            if manager.voice is not None:
                try:
                    voices = manager.voice.list_voices()
                    speakers = [s.speaker or "narrator" for s in project.segments]
                    unique_speakers = list(dict.fromkeys(speakers))
                    manual_cast = {} if voices_mode == "random" else project.voice.cast
                    cast = resolve_cast(unique_speakers, manual_cast, seed, voices)
                    project.voice.cast = cast
                    manager.storage.save_any(job.slug, project)
                except Exception as e:
                    log.warning("Không nạp được danh sách giọng: %s", e)

            job._progress(35, "assets", "Pha 5/7: Chọn clip nền và nhạc từ thư viện")
            bg_lib = BackgroundLibrary(manager.library_dir)
            bg_entries = bg_lib.list()
            if bg_entries and not project.background.clip_ids:
                rng = random.Random(seed)
                all_ids = [e.id for e in bg_entries]
                rng.shuffle(all_ids)
                project.background.clip_ids = all_ids[: min(3, len(all_ids))]
                project.background.seed = seed
            music_lib = MusicLibrary(manager.library_dir)
            musics = music_lib.list()
            if musics and project.music is None:
                rng = random.Random(seed)
                picked = rng.choice(musics)
                project.music = Music(id=picked.id, file=picked.file, title=picked.title)
            manager.storage.save_any(job.slug, project)

            job._progress(45, "voice", "Pha 6/7: Sinh giọng đọc VieNeu")
            if manager.voice is None:
                raise VoiceUnavailable(
                    "Chưa cấu hình bộ sinh giọng VieNeu. Kịch bản các pha 1–5 đã được lưu."
                )
            st = manager.voice.status()
            if not st.ok:
                raise VoiceUnavailable(
                    f"Thiếu VieNeu hoặc trọng số: {st.note}. Kịch bản các pha 1–5 đã được lưu."
                )

            plan, cast = build_plan(project, manager.voice.list_voices())
            synthesize_plan(plan, pdir, manager.voice, cast, job._progress)
            latest = manager.storage.load_any(job.slug)
            latest.voice = latest.voice.model_copy(
                update={"engine": "vieneu", "file": "voice.wav", "trim_end": None}
            )
            manager.storage.save_any(job.slug, latest)

            job._progress(80, "render", "Pha 7/7: Căn chữ và dựng Xem nhanh 10 s đầu")
            cfg = manager.app_settings.load() if manager.app_settings is not None else None
            opts_r = RenderOptions(
                preview=True,
                preview_seconds=10.0,
                library_dir=manager.library_dir,
                brand_dir=manager.brand_dir,
                whisper_model=cfg.whisper_model if cfg else None,
                whisper_timeout=cfg.whisper_timeout_seconds if cfg else None,
                job_id=job.id,
            )
            words = manager.postv_words.load() if manager.postv_words is not None else None
            render_res = manager._render_postv(
                pdir,
                opts_r,
                progress=lambda pct, step, msg: job._progress(
                    80.0 + pct * 0.19, step, f"Pha 7/7: {msg}"
                ),
                cancel_token=job.token,
                censor_words=words,
            )
            render_res = mirror_postv_render_to_workspace(
                manager.storage.workspace_dir, pdir, render_res, job.id
            )

            rel = manager.storage.rel
            loaded_proj = manager.storage.load_any(job.slug)
            manager._upsert_render_index(
                engine="postv",
                slug=job.slug,
                title=loaded_proj.title,
                video_path=render_res.video,
                cover_path=getattr(render_res, "cover", None) or "",
                duration_sec=float(getattr(render_res, "duration", 0.0) or 0.0),
                publish_path=render_res.publish,
            )
            publish_kit_data: dict[str, Any] | None = None
            kit_json = render_res.job_dir / "publish_kit.json"
            if kit_json.is_file():
                try:
                    publish_kit_data = json.loads(kit_json.read_text(encoding="utf-8"))
                except Exception:
                    publish_kit_data = None
            output = {
                "video": rel(render_res.video),
                "publish": rel(render_res.publish),
                "publish_kit": publish_kit_data,
                "preview_seconds": 10.0,
                "project": loaded_proj.model_dump(mode="json"),
            }
            job._finish(DONE, output=output)
    except RenderCancelled:
        job._finish(CANCELLED)
    except (VoiceError, Unprocessable) as e:
        job._finish(FAILED, error=str(e))
    except Exception as e:  # noqa: BLE001
        job._finish(FAILED, error=str(e) or e.__class__.__name__)


def run_postv_quick(manager: JobManager, job: Job) -> None:
    """Chạy chuỗi tự động 6 bước của PostV (PV9)."""
    from hbt.jobs import DONE
    from hbt.postv.auto import run_auto_job

    run_auto_job(manager, job)
    if job.status == DONE and isinstance(job.output, dict) and job.output.get("video"):
        vrel = str(job.output["video"]).lstrip("/")
        vpath = manager.storage.workspace_dir / vrel
        if not vpath.is_file():
            vpath = manager.storage.project_dir(job.slug) / vrel
        if not vpath.is_file() and Path(vrel).is_file():
            vpath = Path(vrel)
        if vpath.is_file():
            try:
                ptitle = manager.storage.load_any(job.slug).title
            except Exception:  # noqa: BLE001
                ptitle = job.slug
            cover_cand = vpath.parent / "cover_9x16.jpg"
            pub_cand = vpath.parent / "publish.txt"
            manager._upsert_render_index(
                engine="postv",
                slug=job.slug,
                title=ptitle,
                video_path=vpath,
                cover_path=cover_cand if cover_cand.is_file() else "",
                duration_sec=float(job.output.get("duration") or 0.0),
                publish_path=pub_cand if pub_cand.is_file() else None,
            )
