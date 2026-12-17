"""Runner cô lập cho động cơ StickV (`stickv`, `stickv_render`)."""

from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import TYPE_CHECKING

from hbt.pipeline.cancel import RenderCancelled

if TYPE_CHECKING:
    from hbt.jobs import Job, JobManager

log = logging.getLogger(__name__)


def resolve_stickv_stage(
    pct: float,
    msg: str,
    *,
    total_beats: int | None = None,
) -> tuple[str, int | None, int | None]:
    """Chuẩn hóa pha tiến độ StickV tiếng Việt và trích chỉ số beat/cụm."""
    low = (msg or "").lower()
    cur_b: int | None = None
    tot_b: int | None = total_beats
    m = re.search(r"(?:beat|cụm|cảnh)\s+(\d+)\s*/\s*(\d+)", low)
    if m:
        cur_b = int(m.group(1))
        tot_b = int(m.group(2))

    if "giọng" in low or "vieneu" in low or pct < 20.0:
        return "Sinh giọng VieNeu-TTS", cur_b, tot_b
    if "căn chỉnh" in low or "kiểm định" in low or "preflight" in low:
        return "Căn chỉnh & Kiểm định", cur_b, tot_b
    if "trộn" in low or "lufs" in low or "sfx" in low or pct < 34.0:
        return "Trộn âm thanh -14 LUFS", cur_b, tot_b
    if "outro" in low or "watermark" in low or "nối" in low or "hoàn tất" in low or pct >= 85.0:
        return "Ghép Outro & Hoàn tất", cur_b, tot_b
    return "Dựng khung hình", cur_b, tot_b


def run_stickv_render(manager: JobManager, job: Job) -> None:
    """Thực thi job stickv và ghi chỉ mục vào `workspace/studio.db`."""
    from hbt.jobs import CANCELLED, DONE, FAILED
    from hbt.stickv.render import render_stickv
    from hbt.stickv.storage import (
        load_stickv_project,
        save_stickv_project,
        stickv_project_dir,
    )

    def on_progress(pct: float, msg: str) -> None:
        stage_lbl, cur_b, tot_b = resolve_stickv_stage(pct, msg, total_beats=job.total_beats)
        job._progress(
            pct,
            stage_lbl,
            msg,
            stage=stage_lbl,
            current_beat=cur_b,
            total_beats=tot_b,
            percent=round(float(pct), 1),
            text=msg,
        )

    try:
        ws = manager.storage.workspace_dir
        assets_dir = ws.parent / "assets"
        proj = load_stickv_project(ws, job.slug)
        proj_updates: dict[str, object] = {}
        outro_override = getattr(job, "stickv_outro", None)
        if outro_override is not None:
            proj_updates["outro"] = bool(outro_override)
        preset_override = getattr(job, "stickv_thumbnail_preset", None)
        if preset_override:
            from hbt.shared.thumbnail_pro import normalize_thumbnail_preset

            proj_updates["thumbnail_preset"] = normalize_thumbnail_preset(str(preset_override))
        if proj_updates:
            proj = proj.model_copy(update=proj_updates)

        job.total_beats = len(proj.beats[:3] if job.preview else proj.beats)
        pdir = stickv_project_dir(ws, job.slug)
        wm = manager.app_settings.load().watermark if manager.app_settings is not None else None

        active_voice = manager.voice
        if active_voice is not None:
            try:
                v_status = active_voice.status()
                if not getattr(v_status, "ok", False):
                    log.warning(
                        "VieNeu-TTS chưa sẵn sàng (%s) -> dùng âm thanh dự phòng cho '%s'",
                        getattr(v_status, "note", ""),
                        job.slug,
                    )
                    active_voice = None
            except Exception:
                active_voice = None

        res = render_stickv(
            proj,
            pdir,
            library_dir=manager.library_dir,
            assets_dir=assets_dir,
            brand_dir=manager.brand_dir,
            voice_provider=active_voice,
            watermark=wm,
            preview=job.preview,
            cancel=job.token,
            on_progress=on_progress,
        )

        out_path = Path(res["file_path"])
        renders_dir = out_path.parent
        cover_file = renders_dir / "cover_9x16.jpg"
        yt_cover_file = renders_dir / "youtube_3x2.jpg"
        pub_file = renders_dir / "publish.txt"
        video_url = f"/api/stickv/{job.slug}/renders/{out_path.name}"
        cover_url = (
            f"/api/stickv/{job.slug}/renders/{cover_file.name}" if cover_file.is_file() else None
        )
        yt_cover_url = (
            f"/api/stickv/{job.slug}/renders/{yt_cover_file.name}"
            if yt_cover_file.is_file()
            else None
        )
        pub_url = f"/api/stickv/{job.slug}/renders/{pub_file.name}" if pub_file.is_file() else None

        last_render: dict[str, object] = {
            "video_url": video_url,
            "duration_sec": res["duration_sec"],
            "size_mb": res["size_mb"],
            "aspect": res["aspect"],
            "preview": job.preview,
        }
        if cover_url:
            last_render["cover_url"] = cover_url
        if yt_cover_url:
            last_render["youtube_cover_url"] = yt_cover_url
        if pub_url:
            last_render["publish_url"] = pub_url
        raw_lufs = res.get("lufs")
        safe_lufs = (
            round(float(raw_lufs), 2)
            if isinstance(raw_lufs, (int, float)) and math.isfinite(float(raw_lufs))
            else None
        )
        if safe_lufs is not None:
            last_render["lufs"] = safe_lufs
        if res.get("aligner"):
            last_render["aligner"] = res["aligner"]

        proj = proj.model_copy(update={"last_render": last_render})
        save_stickv_project(ws, proj)

        manager._upsert_render_index(
            engine="stickv",
            slug=job.slug,
            title=proj.title,
            video_path=out_path,
            cover_path=cover_file if cover_file.is_file() else "",
            publish_path=pub_file if pub_file.is_file() else None,
            duration_sec=float(res["duration_sec"] or 0.0),
        )

        job.stage = "Ghép Outro & Hoàn tất"
        job.progress = 100.0
        job._finish(
            DONE,
            output={
                "slug": job.slug,
                "video": video_url,
                "duration": res["duration_sec"],
                "aspect": res["aspect"],
                "preview": job.preview,
                "cover": cover_url,
                "youtube_cover": yt_cover_url,
                "publish": pub_url,
                "lufs": safe_lufs,
                "aligner": res.get("aligner"),
            },
        )
    except RenderCancelled:
        job._finish(CANCELLED)
    except BaseException as e:  # noqa: BLE001
        log.exception("Lỗi job stickv: %s", e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)
