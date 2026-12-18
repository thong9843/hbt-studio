"""Hàng đợi job dựng video: 1 luồng, tiến độ, sự kiện cho SSE, huỷ (IMPLEMENT.md mục 9).

`jobs.py` chỉ giữ lõi `Job` + `JobManager` (hàng đợi, khóa, hủy, SSE); logic từng động cơ
nằm cô lập trong `backend/hbt/runners/*`.
"""

from __future__ import annotations

import json
import logging
import os
import random
import shutil
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from hbt.app_settings import AppSettingsStore
from hbt.config import ALLOWED_FPS
from hbt.core.hbt_voice import spoken_chunks
from hbt.pipeline.cancel import CancelToken
from hbt.pipeline.ffutil import INSTALL_HINT
from hbt.pipeline.lint import describe_issue, lint_project
from hbt.pipeline.render import MAX_PREVIEW_SECONDS, render_project
from hbt.postv.backgrounds import BackgroundLibrary, background_problems
from hbt.postv.censor import CensorStore
from hbt.postv.models import PostvProject
from hbt.postv.render import render_postv
from hbt.runners import (
    resolve_stickv_stage,
    run_chatting_auto,
    run_chatting_render,
    run_hbt_core_auto,
    run_hbt_core_images,
    run_hbt_core_prepare,
    run_hbt_voice,
    run_legacy_render,
    run_postv_auto,
    run_postv_quick,
    run_postv_voice,
    run_stickv_render,
    run_viralls_create,
    run_viralls_render,
    unique_viralls_slug,
)
from hbt.sensitive import SensitiveStore
from hbt.shared.sse_manager import format_sse_progress
from hbt.shared.tts import VoiceError, VoiceProvider
from hbt.storage import Conflict, NotFound, ServiceUnavailable, Storage, Unprocessable

log = logging.getLogger(__name__)

MAX_JOBS = 200  # giữ tối đa chừng này job (bỏ job đã xong cũ nhất)
LOG_TAIL = 20
CANCEL_WAIT = 5.0  # giây chờ job đang chạy dừng hẳn sau khi huỷ
STALE_LOCK_SECONDS = 120.0  # quá hạn không heartbeat + không còn tiến trình con -> tự mở khoá

QUEUED, RUNNING, DONE, FAILED, CANCELLED = "queued", "running", "done", "failed", "cancelled"
FINISHED = (DONE, FAILED, CANCELLED)


def _has_alive_subprocess(job: Job) -> bool:
    """Kiểm tra có tiến trình con (TTS/FFmpeg) nào của job đang thực sự sống không."""
    token = getattr(job, "token", None)
    if token is None:
        return False
    with token._lock:
        procs = list(token._procs)
    return any(p.poll() is None for p in procs)


@dataclass
class Job:
    id: str
    slug: str
    preview: bool
    fps: int | None
    outro: bool | None
    allow_long_trim: bool
    preview_seconds: float | None = None
    aspect_mode: str | None = None
    status: str = QUEUED
    progress: float = 0.0
    step: str = ""
    error: str | None = None
    needs_confirmation: bool = False
    cut_audio: str | None = None
    output: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    last_heartbeat: float = field(default_factory=time.time)
    token: CancelToken = field(default_factory=CancelToken)
    _log: deque = field(default_factory=lambda: deque(maxlen=200))
    _events: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _done: threading.Event = field(default_factory=threading.Event)
    kind: str = "render"
    mode: str = ""
    stage: str = ""
    current_beat: int | None = None
    total_beats: int | None = None
    engine: str = ""
    title: str = ""
    route: str = ""
    updated_at: float = field(default_factory=time.time)

    @property
    def finished(self) -> bool:
        return self.status in FINISHED

    def log_tail(self, n: int = LOG_TAIL) -> list[str]:
        with self._lock:
            return list(self._log)[-n:]

    def events_since(self, index: int) -> list[tuple[str, dict]]:
        with self._lock:
            return list(self._events[index:])

    def wait(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    def _emit(self, kind: str, data: dict) -> None:
        with self._lock:
            if self.status in FINISHED:
                return
            now = time.time()
            self.last_heartbeat = now
            self.updated_at = now
            self._events.append((kind, data))

    def _progress(self, pct: float, step: str, message: str, **extra: Any) -> None:
        with self._lock:
            if self.status in FINISHED:
                return
            now = time.time()
            self.last_heartbeat = now
            self.updated_at = now
            self.progress, self.step = pct, step
            if "stage" in extra and isinstance(extra["stage"], str):
                self.stage = extra["stage"]
            elif step:
                self.stage = step
            if "current_beat" in extra:
                self.current_beat = extra["current_beat"]
            if "total_beats" in extra:
                self.total_beats = extra["total_beats"]
            if message:
                self._log.append(message)
            payload = format_sse_progress(pct, step, message, **extra)
            self._events.append(("progress", payload))

    def _finish_locked(self, status: str, **extra: Any) -> None:
        if self.status in FINISHED:
            return
        now = time.time()
        self.status = status
        self.finished_at = now
        self.updated_at = now
        for k, v in extra.items():
            setattr(self, k, v)
        payload = {"status": status, "error": self.error, "output": self.output}
        self._events.append(("end", payload))
        self._done.set()

    def _finish(self, status: str, **extra: Any) -> None:
        with self._lock:
            self._finish_locked(status, **extra)

    def _cancel_if_queued(self) -> bool:
        with self._lock:
            if self.status != QUEUED:
                return False
            self._finish_locked(CANCELLED)
            return True


def _timing_mtime(folder: Path) -> int | None:
    try:
        return (folder / "build" / "timing.json").stat().st_mtime_ns
    except OSError:
        return None


def write_run_stats(job_dir: Path, render_seconds: float, align_cached: bool) -> None:
    """Gộp `render_seconds`, `align_cached` vào `meta.json` pipeline đã ghi."""
    meta = job_dir / "meta.json"
    tmp = meta.with_name(meta.name + ".tmp")
    try:
        if not meta.is_file():
            return
        data = json.loads(meta.read_text(encoding="utf-8"))
        data["render_seconds"] = round(render_seconds, 1)
        data["align_cached"] = align_cached
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, meta)
    except Exception:  # noqa: BLE001
        log.warning("Không ghi được thống kê dựng vào %s", meta, exc_info=True)
        tmp.unlink(missing_ok=True)


def check_render_tools() -> None:
    """Kiểm tra FFmpeg & ffprobe trên PATH."""
    from hbt.api.health import check_ffmpeg

    missing = check_ffmpeg()
    if missing is None or shutil.which("ffprobe") is None:
        what = "FFmpeg" if missing is None else "ffprobe"
        raise ServiceUnavailable(
            f"Không tìm thấy {what} trên PATH nên chưa dựng được. {INSTALL_HINT}"
        )
    if missing:
        raise ServiceUnavailable(f"FFmpeg trên máy thiếu: {', '.join(missing)}. {INSTALL_HINT}")


def infer_engine_and_route(
    kind: str, slug: str, *, engine_hint: str = "", route_hint: str = ""
) -> tuple[str, str]:
    """Chuẩn hoá cặp `(engine, route)` cho mọi loại job của 5 động cơ."""
    raw = (kind or "").strip()
    if raw in ("viralls", "viralls_create", "viralls_render"):
        engine = "viralls"
        route = f"/viralls?slug={slug}" if slug else "/viralls"
    elif raw in ("stickv", "stickv_render"):
        engine = "stickv"
        route = f"/stickv?slug={slug}" if slug else "/stickv"
    elif raw in ("chatting_auto", "chatting_render"):
        engine = "chatting"
        route = f"/chatting/{slug}" if slug else "/chatting"
    elif raw == "postv_quick":
        engine = "postv"
        route = "/postv"
    elif raw == "postv_auto":
        engine = "postv"
        route = f"/postv/{slug}/export" if slug else "/postv"
    elif raw in ("hbt_core_auto", "hbt_core_images", "hbt_core_prepare"):
        engine = "core"
        route = f"/core?slug={slug}" if slug else "/core"
    else:
        engine = engine_hint or "core"
        route = f"/postv/{slug}/export" if engine == "postv" else f"/p/{slug}/export"
        if not slug:
            route = "/postv" if engine == "postv" else "/core"
    return engine_hint or engine, route_hint or route


class JobManager:
    def __init__(
        self,
        storage: Storage,
        library_dir: Path,
        brand_dir: Path | None = None,
        render_fn=render_project,
        tool_check=check_render_tools,
        sensitive: SensitiveStore | None = None,
        app_settings: AppSettingsStore | None = None,
        voice: VoiceProvider | None = None,
        postv_render_fn=render_postv,
        postv_words: CensorStore | None = None,
        stale_timeout: float = STALE_LOCK_SECONDS,
    ):
        self.storage = storage
        self.library_dir = library_dir
        self.brand_dir = brand_dir
        self._render = render_fn
        self._render_postv = postv_render_fn
        self.postv_words = postv_words
        self._tool_check = tool_check
        self.sensitive = sensitive
        self.app_settings = app_settings
        self.voice = voice
        self.stale_timeout = stale_timeout
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="render")
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._active_workers: set[str] = set()
        self.is_generating_voice: dict[str, bool] = {}
        self.is_rendering: dict[str, bool] = {}

    def _enqueue(self, job: Job) -> Job:
        with self._lock:
            self._jobs[job.id] = job
            self._prune()
        self._pool.submit(self._run, job)
        return job

    def get(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise NotFound(f"Không có job '{job_id}'")
        return job

    def cleanup_stale_locks(self, slug: str | None = None) -> list[str]:
        """Kiểm tra heartbeat & tiến trình sống; tự mở khoá job treo không có TTS/FFmpeg thật."""
        now = time.time()
        stale_jobs: list[Job] = []
        with self._lock:
            for j in self._jobs.values():
                if slug is not None and j.slug != slug:
                    continue
                if (
                    j.finished
                    or j.status != RUNNING
                    or getattr(j, "status", None) == "waiting_pick"
                ):
                    continue
                has_proc = _has_alive_subprocess(j)
                worker_dead = j.id not in self._active_workers
                timed_out = (now - j.last_heartbeat) > self.stale_timeout
                if not has_proc and (worker_dead or timed_out):
                    stale_jobs.append(j)
            if not stale_jobs:
                target_slugs = (
                    [slug]
                    if slug is not None
                    else list(set(self.is_generating_voice) | set(self.is_rendering))
                )
                for s in target_slugs:
                    if not any(j.slug == s and not j.finished for j in self._jobs.values()):
                        self.is_generating_voice[s] = False
                        self.is_rendering[s] = False

        released: list[str] = []
        for j in stale_jobs:
            log.warning("[%s] Tự động mở khoá job treo cho dự án '%s'", j.id, j.slug)
            j.token.cancel()
            j._finish(
                FAILED,
                error=(
                    "Tác vụ trước bị kẹt (không còn tiến trình TTS/FFmpeg hoạt động), "
                    "đã tự mở khoá."
                ),
            )
            released.append(j.id)
        if stale_jobs:
            with self._lock:
                for j in stale_jobs:
                    self._active_workers.discard(j.id)
                    if not any(o.slug == j.slug and not o.finished for o in self._jobs.values()):
                        self.is_generating_voice[j.slug] = False
                        self.is_rendering[j.slug] = False
        return released

    def is_busy(self, slug: str) -> bool:
        self.cleanup_stale_locks(slug)
        with self._lock:
            has_job = any(j.slug == slug and not j.finished for j in self._jobs.values())
            return (
                has_job
                or self.is_generating_voice.get(slug, False)
                or self.is_rendering.get(slug, False)
            )

    def unlock_project(self, slug: str) -> dict[str, Any]:
        """Huỷ mọi tác vụ đang chạy/kẹt và ép giải phóng toàn bộ cờ khoá của dự án."""
        with self._lock:
            targets = [j for j in self._jobs.values() if j.slug == slug and not j.finished]
        for j in targets:
            j.token.cancel()
            if hasattr(j, "_pick_event"):
                j._pick_event.set()
            j._finish(CANCELLED, error="Đã huỷ tác vụ bị kẹt và mở khoá dự án.")
        with self._lock:
            for j in targets:
                self._active_workers.discard(j.id)
            self.is_generating_voice[slug] = False
            self.is_rendering[slug] = False
        return {"ok": True, "slug": slug, "unlocked": len(targets)}

    def active(self) -> list[Job]:
        with self._lock:
            jobs = [j for j in self._jobs.values() if not j.finished]
        return sorted(jobs, key=lambda j: j.created_at)

    def recent(self, limit: int = 15) -> list[Job]:
        with self._lock:
            active_jobs = sorted(
                (j for j in self._jobs.values() if not j.finished), key=lambda j: j.created_at
            )
            done_jobs = sorted(
                (j for j in self._jobs.values() if j.finished),
                key=lambda j: j.finished_at or j.created_at,
                reverse=True,
            )[: max(0, int(limit))]
        return [*active_jobs, *done_jobs]

    def submit(
        self,
        slug: str,
        *,
        preview: bool = False,
        fps: int | None = None,
        outro: bool | None = None,
        allow_long_trim: bool = False,
        preview_seconds: float | None = None,
        aspect_mode: str | None = None,
    ) -> Job:
        project = self.storage.load_any(slug)
        if fps is not None and fps not in ALLOWED_FPS:
            raise Unprocessable(f"fps phải là một trong {ALLOWED_FPS}")
        if preview_seconds is not None:
            if not preview:
                raise Unprocessable("preview_seconds chỉ dùng với chế độ Xem nhanh (preview=true)")
            if not 0 < preview_seconds <= MAX_PREVIEW_SECONDS:
                raise Unprocessable(f"preview_seconds phải trong (0, {MAX_PREVIEW_SECONDS}] giây")
        problems = project.render_problems()
        if isinstance(project, PostvProject):
            problems += background_problems(
                project.background.clip_ids, BackgroundLibrary(self.library_dir)
            )
        if problems:
            raise Unprocessable("Project chưa đủ để dựng: " + "; ".join(problems))
        if self.sensitive is not None and hasattr(project, "scenes"):
            blocked = [
                describe_issue(i)
                for i in lint_project(project, self.sensitive.load())
                if i.level == "block"
            ]
            if blocked:
                raise Unprocessable("Có từ bị chặn, sửa rồi dựng lại: " + "; ".join(blocked))
        if self._tool_check is not None:
            self._tool_check()
        is_postv = isinstance(project, PostvProject)
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            preview,
            fps,
            outro,
            allow_long_trim,
            preview_seconds,
            aspect_mode=aspect_mode,
            engine="postv" if is_postv else "core",
            title=getattr(project, "title", "") or slug,
            route=f"/postv/{slug}/export" if is_postv else f"/p/{slug}/export",
        )
        return self._enqueue(job)

    def submit_voice(self, slug: str) -> Job:
        project = self.storage.load_any(slug)
        if not isinstance(project, PostvProject):
            raise Unprocessable("Chỉ dự án PostV mới sinh giọng bằng VieNeu")
        if self.voice is None:
            raise ServiceUnavailable("Chưa cấu hình bộ sinh giọng")
        status = self.voice.status()
        if not status.ok:
            raise ServiceUnavailable(status.note)
        if not any(s.voice.strip() for s in project.segments):
            raise Unprocessable("Chưa có đoạn nào có lời đọc để sinh giọng")
        if self.is_busy(slug):
            raise Conflict("Dự án đang được dựng hoặc đang sinh giọng, hãy đợi hoặc huỷ job")
        return self._enqueue(
            Job(
                uuid.uuid4().hex[:12],
                slug,
                False,
                None,
                None,
                False,
                kind="voice",
                engine="postv",
                title=getattr(project, "title", "") or slug,
                route=f"/postv/{slug}/script",
            )
        )

    def submit_hbt_voice(self, slug: str, voice_id: str) -> Job:
        project = self.storage.load_any(slug)
        if isinstance(project, PostvProject):
            raise Unprocessable("Dự án PostV sinh giọng ở bước Kịch bản và giọng")
        if self.voice is None:
            raise ServiceUnavailable("Chưa cấu hình bộ sinh giọng")
        status = self.voice.status()
        if not status.ok:
            raise ServiceUnavailable(status.note)
        try:
            known = {v.id for v in self.voice.list_voices()}
        except VoiceError as e:
            raise ServiceUnavailable(str(e)) from e
        if voice_id not in known:
            raise Unprocessable("Giọng đã chọn không có trong danh sách giọng VieNeu")
        if not any(spoken_chunks(s.voice) for s in project.scenes):
            raise Unprocessable("Chưa có cảnh nào có lời đọc để sinh giọng")
        if self.is_busy(slug):
            raise Conflict("Dự án đang được dựng hoặc đang sinh giọng, hãy đợi hoặc huỷ job")
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            False,
            None,
            None,
            False,
            kind="voice",
            engine="core",
            title=getattr(project, "title", "") or slug,
            route=f"/p/{slug}/audio",
        )
        job.hbt_voice_id = voice_id  # type: ignore[attr-defined]
        return self._enqueue(job)

    def submit_postv_auto(
        self,
        slug: str,
        *,
        style: str = "ke-chuyen",
        comments: int = 3,
        voices: str = "random",
        seed: int | None = None,
    ) -> Job:
        project = self.storage.load_any(slug)
        if not isinstance(project, PostvProject):
            raise Unprocessable("Chỉ dự án PostV mới hỗ trợ tạo tự động")
        if self.is_busy(slug):
            raise Conflict("Dự án đang bận (đang dựng hoặc sinh giọng), hãy đợi xong hoặc huỷ")
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            False,
            None,
            None,
            False,
            kind="postv_auto",
            engine="postv",
            title=getattr(project, "title", "") or slug,
            route=f"/postv/{slug}/export",
        )
        job.auto_options = {  # type: ignore[attr-defined]
            "style": style,
            "comments": comments,
            "voices": voices,
            "seed": random.randint(1, 999999) if seed is None else seed,
        }
        return self._enqueue(job)

    def submit_postv_quick(
        self,
        slug: str,
        input_text: str,
        options: dict[str, Any] | None = None,
        start_stage: str = "fetch",
    ) -> Job:
        project = self.storage.load_any(slug)
        if not isinstance(project, PostvProject):
            raise Unprocessable("Chỉ dự án PostV mới hỗ trợ chuỗi tự động")
        if self.is_busy(slug):
            raise Conflict("Dự án đang bận (đang dựng hoặc sinh giọng), hãy đợi xong hoặc huỷ")
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            False,
            None,
            None,
            False,
            kind="postv_quick",
            engine="postv",
            title=getattr(project, "title", "") or slug,
            route="/postv",
        )
        job.auto_input = input_text  # type: ignore[attr-defined]
        job.auto_options = options or {}  # type: ignore[attr-defined]
        job.start_stage = start_stage  # type: ignore[attr-defined]
        job.last_stage = None  # type: ignore[attr-defined]
        return self._enqueue(job)

    def submit_chatting_auto(
        self,
        raw_input: str,
        platform: str = "messenger",
        background_name: str = "minecraft4-1080p60",
        slug: str | None = None,
        direct_script: bool = False,
        target_duration_s: float | None = None,
        auto_fetch_online: bool = True,
        model: str | None = None,
    ) -> Job:
        job_slug = slug or f"chat-{uuid.uuid4().hex[:6]}"
        job = Job(
            uuid.uuid4().hex[:12],
            job_slug,
            False,
            None,
            None,
            False,
            kind="chatting_auto",
            engine="chatting",
            title=job_slug,
            route=f"/chatting/{job_slug}",
        )
        job.chatting_input = raw_input  # type: ignore[attr-defined]
        job.chatting_platform = platform  # type: ignore[attr-defined]
        job.chatting_background = background_name  # type: ignore[attr-defined]
        job.chatting_direct_script = direct_script  # type: ignore[attr-defined]
        job.chatting_target_duration_s = target_duration_s  # type: ignore[attr-defined]
        job.chatting_auto_fetch_online = auto_fetch_online  # type: ignore[attr-defined]
        job.chatting_model = model  # type: ignore[attr-defined]
        return self._enqueue(job)

    def submit_chatting_render(
        self,
        slug: str,
        preview: bool = False,
        aspect_mode: str | None = None,
        outro: bool | None = None,
        thumbnail_preset: str | None = None,
    ) -> Job:
        if self.is_busy(slug):
            raise Conflict("Dự án đang bận (đang dựng), hãy đợi xong hoặc huỷ")
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            preview,
            None,
            outro,
            False,
            aspect_mode=aspect_mode,
            kind="chatting_render",
            engine="chatting",
            title=slug,
            route=f"/chatting/{slug}",
        )
        job.thumbnail_preset = thumbnail_preset  # type: ignore[attr-defined]
        return self._enqueue(job)

    def submit_hbt_core_auto(
        self,
        slug: str,
        script: Any,
        *,
        voice_id: str | None = None,
        fps: int = 60,
        preview: bool = False,
        aspect_mode: str = "fill",
    ) -> Job:
        if self.is_busy(slug):
            raise Conflict("Dự án đang bận (đang dựng hoặc sinh giọng), hãy đợi xong hoặc huỷ")
        if self._tool_check is not None:
            self._tool_check()
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            preview,
            fps,
            None,
            False,
            aspect_mode=aspect_mode,
            kind="hbt_core_auto",
            engine="core",
            title=getattr(script, "title", "") or slug,
            route=f"/core?slug={slug}",
        )
        job.core_script = script  # type: ignore[attr-defined]
        job.core_voice_id = voice_id  # type: ignore[attr-defined]
        return self._enqueue(job)

    def submit_hbt_core_images(
        self, slug: str, *, overwrite: bool = False, economy_mode: bool = False
    ) -> Job:
        project = self.storage.load(slug)
        if self.is_busy(slug):
            raise Conflict("Dự án đang bận, hãy đợi xong hoặc huỷ job hiện tại")
        total = len(project.scenes)
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            False,
            None,
            None,
            False,
            kind="hbt_core_images",
            stage="Tự vẽ ảnh 2D",
            current_beat=0,
            total_beats=total,
            engine="core",
            title=getattr(project, "title", "") or slug,
            route=f"/core?slug={slug}",
        )
        job.core_images_overwrite = overwrite  # type: ignore[attr-defined]
        job.core_images_economy = economy_mode  # type: ignore[attr-defined]
        job._progress(
            2.0,
            "images",
            f"Chuẩn bị vẽ {total} ảnh 2D...",
            stage="Tự vẽ ảnh 2D",
            current_beat=0,
            total_beats=total,
        )
        return self._enqueue(job)

    def submit_hbt_core_prepare(
        self,
        slug: str,
        *,
        prompt: str = "",
        topic: str | None = None,
        model_name: str | None = None,
        script: Any = None,
        voice_id: str | None = None,
        economy_mode: bool = False,
        overwrite_images: bool = False,
    ) -> Job:
        if self.is_busy(slug):
            raise Conflict("Dự án đang chạy tác vụ khác, hãy đợi xong hoặc huỷ")
        total = (
            len(script.segments) if script is not None and getattr(script, "segments", None) else 0
        )
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            False,
            None,
            None,
            False,
            kind="hbt_core_prepare",
            stage="Tạo kịch bản",
            current_beat=0,
            total_beats=total or None,
            engine="core",
            title=(getattr(script, "title", "") if script is not None else "") or slug,
            route=f"/core?slug={slug}",
        )
        job.core_prepare_options = {  # type: ignore[attr-defined]
            "prompt": prompt,
            "topic": topic,
            "model_name": model_name,
            "script": script,
            "voice_id": voice_id,
            "economy_mode": economy_mode,
            "overwrite_images": overwrite_images,
        }
        job._progress(
            2.0,
            "script",
            "Bắt đầu chuẩn bị nội dung 3 pha",
            stage="Tạo kịch bản",
            current_beat=0,
            total_beats=total or None,
        )
        return self._enqueue(job)

    def submit_stickv_render(
        self,
        slug: str,
        *,
        preview: bool = False,
        outro: bool | None = None,
        thumbnail_preset: str | None = None,
    ) -> Job:
        if self.is_busy(slug):
            raise Conflict("Dự án StickV đang bận, hãy đợi xong hoặc huỷ")
        if self._tool_check is not None:
            self._tool_check()
        total_beats: int | None = None
        proj_title = slug
        try:
            from hbt.stickv.storage import load_stickv_project

            proj = load_stickv_project(self.storage.workspace_dir, slug)
            total_beats = len(proj.beats[:3] if preview else proj.beats)
            proj_title = getattr(proj, "title", "") or slug
        except Exception:
            total_beats = None
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            preview,
            None,
            None,
            outro,
            kind="stickv",
            mode="preview" if preview else "final",
            stage="Sinh giọng VieNeu-TTS",
            current_beat=0 if total_beats else None,
            total_beats=total_beats,
            engine="stickv",
            title=proj_title,
            route=f"/stickv?slug={slug}",
        )
        job.stickv_outro = outro  # type: ignore[attr-defined]
        job.stickv_thumbnail_preset = thumbnail_preset  # type: ignore[attr-defined]
        job._progress(
            2.0,
            "Sinh giọng VieNeu-TTS",
            "Đã đưa vào hàng đợi dựng StickV...",
            stage="Sinh giọng VieNeu-TTS",
            current_beat=0 if total_beats else None,
            total_beats=total_beats,
            percent=2.0,
            text="Đã đưa vào hàng đợi dựng StickV...",
        )
        return self._enqueue(job)

    def submit_viralls_create(
        self,
        *,
        mode: str = "guided_link",
        url: str = "",
        topic_prompt: str = "",
        story_angle: str = "",
        slug: str | None = None,
        frame_layout: str = "smart_blur",
        narrative_tone: str = "shock_twist",
        voice_id: str = "adam_bua",
        context_notes: str = "",
        reference_urls: list[str] | None = None,
        callout_reveal_mode: str = "off",
        mute_source_on_vo: bool = True,
        target_duration_preset: str = "standard_65s",
        bgm_track: str = "auto",
        director_model: str = "gemini-3.5-flash-lite",
        narrative_mode: str | None = None,
    ) -> Job:
        clean_mode = (
            "topic_chat" if str(mode or "").strip().lower() == "topic_chat" else "guided_link"
        )
        clean_url = (url or "").strip()
        clean_topic = (topic_prompt or "").strip()
        clean_angle = (story_angle or "").strip()
        clean_refs = [str(u).strip() for u in (reference_urls or []) if str(u).strip()]
        if clean_mode == "guided_link" and len(clean_url) < 4:
            raise Unprocessable("Thiếu URL video nguồn để tạo dự án Viralls")
        if clean_mode == "topic_chat" and not clean_topic:
            raise Unprocessable("Thiếu ý tưởng / câu chat để tạo dự án Viralls")
        ws = self.storage.workspace_dir
        slug_seed = clean_url or (clean_refs[0] if clean_refs else clean_topic)
        chosen_slug = self._unique_viralls_slug(ws, slug_seed, slug)
        if self.is_busy(chosen_slug):
            raise Conflict("Dự án Viralls đang bận, hãy đợi xong hoặc huỷ")
        job = Job(
            uuid.uuid4().hex[:12],
            chosen_slug,
            False,
            None,
            None,
            False,
            kind="viralls_create",
            mode="final",
            stage="Tìm nguồn" if (clean_mode == "topic_chat" and not clean_url) else "Tải nguồn",
            engine="viralls",
            title=chosen_slug,
            route=f"/viralls?slug={chosen_slug}",
        )
        job.viralls_create_options = {  # type: ignore[attr-defined]
            "mode": clean_mode,
            "url": clean_url,
            "topic_prompt": clean_topic,
            "story_angle": clean_angle,
            "frame_layout": frame_layout,
            "narrative_tone": narrative_tone,
            "voice_id": voice_id,
            "context_notes": (context_notes or "").strip(),
            "reference_urls": clean_refs,
            "callout_reveal_mode": callout_reveal_mode,
            "mute_source_on_vo": bool(mute_source_on_vo),
            "target_duration_preset": target_duration_preset or "standard_65s",
            "bgm_track": (bgm_track or "auto").strip() or "auto",
            "director_model": (director_model or "gemini-3.5-flash-lite").strip()
            or "gemini-3.5-flash-lite",
            "narrative_mode": (narrative_mode or "").strip() or None,
        }
        job._progress(
            3.0,
            "Tải nguồn",
            "Đang đưa tác vụ phân tích nguồn Viralls vào hàng đợi...",
            stage="Tải nguồn",
            percent=3.0,
        )
        return self._enqueue(job)

    def submit_viralls_render(
        self,
        slug: str,
        *,
        mode: Literal["preview", "final"] = "final",
        generate_packaging: bool = True,
    ) -> Job:
        from hbt.viralls.storage import load_viralls_project

        proj = load_viralls_project(self.storage.workspace_dir, slug)
        if not proj.beats:
            raise Unprocessable("Dự án Viralls chưa có beat nào để dựng")
        if self.is_busy(slug):
            raise Conflict("Dự án Viralls đang bận, hãy đợi xong hoặc huỷ")
        if self._tool_check is not None:
            self._tool_check()
        total_beats = len(proj.beats)
        job = Job(
            uuid.uuid4().hex[:12],
            slug,
            mode == "preview",
            None,
            None,
            False,
            kind="viralls_render",
            mode=mode,
            stage="TTS",
            current_beat=0 if total_beats else None,
            total_beats=total_beats,
            engine="viralls",
            title=proj.style.headline_text or proj.source.original_title or slug,
            route=f"/viralls?slug={slug}",
        )
        job.viralls_generate_packaging = bool(generate_packaging)  # type: ignore[attr-defined]
        job._progress(
            2.0,
            "TTS",
            "Đã đưa vào hàng đợi dựng Viralls...",
            stage="TTS",
            current_beat=0 if total_beats else None,
            total_beats=total_beats,
            percent=2.0,
        )
        return self._enqueue(job)

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.finished:
            raise Conflict(f"Job đã kết thúc ({job.status})")
        job.token.cancel()
        if hasattr(job, "_pick_event"):
            job._pick_event.set()
        if not job._cancel_if_queued():
            job.wait(CANCEL_WAIT)
            if not job.finished:
                job._finish(CANCELLED)
        return job

    def shutdown(self) -> None:
        with self._lock:
            jobs = [j for j in self._jobs.values() if not j.finished]
        for j in jobs:
            j.token.cancel()
            if hasattr(j, "_pick_event"):
                j._pick_event.set()
        self._pool.shutdown(wait=True, cancel_futures=True)

    def _prune(self) -> None:
        if len(self._jobs) <= MAX_JOBS:
            return
        done = sorted((j for j in self._jobs.values() if j.finished), key=lambda j: j.created_at)
        for j in done[: len(self._jobs) - MAX_JOBS]:
            del self._jobs[j.id]

    def _upsert_render_index(
        self,
        *,
        engine: str,
        slug: str,
        title: str,
        video_path: Path,
        cover_path: Path | str | None = "",
        duration_sec: float = 0.0,
        publish_path: Path | None = None,
        source_credit: str = "",
    ) -> None:
        try:
            from hbt.shared.db.media_index import upsert_render

            ws = self.storage.workspace_dir
            pub_text = source_credit
            if not pub_text and publish_path is not None and publish_path.is_file():
                pub_text = publish_path.read_text(encoding="utf-8", errors="ignore").strip()
            render_id = f"{engine}:{slug}:{video_path.parent.name}:{video_path.name}"
            upsert_render(
                render_id=render_id,
                slug=slug,
                title=title or slug,
                engine=engine,
                file_path=video_path,
                cover_path=cover_path or "",
                duration_sec=float(duration_sec or 0.0),
                source_credit=pub_text,
                db_path=ws / "studio.db",
                base_dir=ws.parent,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Không thể ghi studio.db cho %s/%s: %s", engine, slug, exc)

    def _run(self, job: Job) -> None:
        with job._lock:
            if job.status != QUEUED:
                return
            job.status = RUNNING
            job.started_at = time.time()
            job.last_heartbeat = time.time()
        with self._lock:
            self._active_workers.add(job.id)
            if job.kind == "voice":
                self.is_generating_voice[job.slug] = True
            else:
                self.is_rendering[job.slug] = True
        try:
            if job.kind == "voice":
                if getattr(job, "hbt_voice_id", None):
                    self._run_hbt_voice(job)
                else:
                    self._run_voice(job)
                return
            handlers = {
                "postv_auto": self._run_postv_auto,
                "postv_quick": self._run_postv_quick,
                "chatting_auto": self._run_chatting_auto,
                "chatting_render": self._run_chatting_render,
                "hbt_core_auto": self._run_hbt_core_auto,
                "hbt_core_images": self._run_hbt_core_images,
                "hbt_core_prepare": self._run_hbt_core_prepare,
                "stickv": self._run_stickv_render,
                "stickv_render": self._run_stickv_render,
                "viralls_create": self._run_viralls_create,
                "viralls_render": self._run_viralls_render,
            }
            handler = handlers.get(job.kind)
            if handler is not None:
                handler(job)
            else:
                run_legacy_render(self, job)
        finally:
            if not job.finished:
                job._finish(FAILED, error="Tác vụ dừng đột ngột, đã tự động mở khoá dự án.")
            with self._lock:
                self._active_workers.discard(job.id)
                self.is_generating_voice[job.slug] = False
                self.is_rendering[job.slug] = False

    # Các ủy quyền mỏng tới 6 runner cô lập (giữ nguyên điểm hook cho unit test)
    def _run_voice(self, job: Job) -> None:
        run_postv_voice(self, job)

    def _run_hbt_voice(self, job: Job) -> None:
        run_hbt_voice(self, job)

    def _run_postv_auto(self, job: Job) -> None:
        run_postv_auto(self, job)

    def _run_postv_quick(self, job: Job) -> None:
        run_postv_quick(self, job)

    def _run_chatting_auto(self, job: Job) -> None:
        run_chatting_auto(self, job)

    def _run_chatting_render(self, job: Job) -> None:
        run_chatting_render(self, job)

    def _run_hbt_core_auto(self, job: Job) -> None:
        run_hbt_core_auto(self, job)

    def _run_hbt_core_images(self, job: Job) -> None:
        run_hbt_core_images(self, job)

    def _run_hbt_core_prepare(self, job: Job) -> None:
        run_hbt_core_prepare(self, job)

    @staticmethod
    def _resolve_stickv_stage(
        pct: float, msg: str, *, total_beats: int | None = None
    ) -> tuple[str, int | None, int | None]:
        return resolve_stickv_stage(pct, msg, total_beats=total_beats)

    def _run_stickv_render(self, job: Job) -> None:
        run_stickv_render(self, job)

    @staticmethod
    def _unique_viralls_slug(ws: Path, url: str, requested_slug: str | None = None) -> str:
        return unique_viralls_slug(ws, url, requested_slug)

    def _run_viralls_create(self, job: Job) -> None:
        run_viralls_create(self, job)

    def _run_viralls_render(self, job: Job) -> None:
        run_viralls_render(self, job)
