"""Runner cô lập cho động cơ Viralls (`viralls_create`, `viralls_render`)."""

from __future__ import annotations

import logging
import math
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from hbt.pipeline import cancel
from hbt.pipeline.cancel import RenderCancelled

if TYPE_CHECKING:
    from hbt.jobs import Job, JobManager

log = logging.getLogger(__name__)


def unique_viralls_slug(ws: Path, url: str, requested_slug: str | None = None) -> str:
    """Sinh slug duy nhất trong `workspace/viralls/` dựa trên URL hoặc tên yêu cầu."""
    from hbt.viralls.storage import slugify_viralls, viralls_root

    root = viralls_root(ws)
    if requested_slug and requested_slug.strip():
        base = slugify_viralls(requested_slug)
    else:
        m = re.search(r"(?:v=|/shorts/|youtu\.be/|/video/)([A-Za-z0-9_-]{5,18})", url or "")
        if m:
            raw_hint = f"viralls-{m.group(1).lower()}"
        elif url and url.strip():
            raw_hint = f"viralls-{slugify_viralls(url.strip()[:36])}"
        else:
            raw_hint = f"viralls-{uuid.uuid4().hex[:6]}"
        base = slugify_viralls(raw_hint)
    if not (root / base).exists():
        return base
    idx = 2
    while (root / f"{base}-{idx}").exists():
        idx += 1
    return f"{base}-{idx}"


def run_viralls_create(manager: JobManager, job: Job) -> None:
    """Thực thi Topic-Discovery -> Multi-Window Ingest -> 3-Stage Director cho Viralls."""
    from hbt.jobs import CANCELLED, DONE, FAILED
    from hbt.viralls.director.blueprint import extract_era_year_hint
    from hbt.viralls.director.ingest import discover_sources_for_topic, ingest_source
    from hbt.viralls.director.story_director import generate_viralls_script
    from hbt.viralls.media.wikimedia_filter import resolve_wikimedia_for_beats
    from hbt.viralls.models import (
        DEFAULT_VIRALLS_DIRECTOR_MODEL,
        ScriptMeta,
        VirallsProject,
        VirallsStyle,
        default_narrative_mode_for_tone,
    )
    from hbt.viralls.storage import save_viralls_project, viralls_project_dir

    opts: dict[str, Any] = getattr(job, "viralls_create_options", {}) or {}
    mode = (
        "topic_chat"
        if str(opts.get("mode") or "").strip().lower() == "topic_chat"
        else "guided_link"
    )
    url = str(opts.get("url") or "").strip()
    topic_prompt = str(opts.get("topic_prompt") or "").strip()
    story_angle = str(opts.get("story_angle") or "").strip()
    frame_layout = str(opts.get("frame_layout") or "smart_blur")
    tone = str(opts.get("narrative_tone") or "shock_twist")
    voice_id = str(opts.get("voice_id") or "adam_bua")
    context_notes = str(opts.get("context_notes") or "").strip()
    reference_urls = [str(u).strip() for u in (opts.get("reference_urls") or []) if str(u).strip()]
    callout_reveal_mode = str(opts.get("callout_reveal_mode") or "off")
    mute_source_on_vo = bool(opts.get("mute_source_on_vo", True))
    target_duration_preset = str(opts.get("target_duration_preset") or "standard_65s")
    bgm_track = str(opts.get("bgm_track") or "auto").strip() or "auto"
    director_model = (
        str(opts.get("director_model") or DEFAULT_VIRALLS_DIRECTOR_MODEL).strip()
        or DEFAULT_VIRALLS_DIRECTOR_MODEL
    )
    raw_nmode = str(opts.get("narrative_mode") or "").strip().lower()
    narrative_mode = (
        raw_nmode
        if raw_nmode in ("plot_twist_misdirect", "truth_decode")
        else default_narrative_mode_for_tone(tone)
    )
    ws = manager.storage.workspace_dir
    pdir = viralls_project_dir(ws, job.slug)
    pdir.mkdir(parents=True, exist_ok=True)

    try:
        with cancel.use_token(job.token):
            job.token.check()
            if mode == "topic_chat" and not url:
                if reference_urls:
                    url = reference_urls[0]
                else:
                    job._progress(
                        5.0, "Tìm nguồn", "Đang tìm video thực tế khớp chủ đề trên YouTube..."
                    )
                    discovered = discover_sources_for_topic(topic_prompt, limit=6, top_k=2)
                    if not discovered:
                        raise RuntimeError(
                            f"Không tìm thấy video nguồn phù hợp cho chủ đề '{topic_prompt}'"
                        )
                    url = discovered[0].url
                    for cand in discovered[1:]:
                        if cand.url and cand.url not in reference_urls:
                            reference_urls.append(cand.url)
            job.token.check()
            job._progress(12.0, "Tải nguồn", "Đang tải video nguồn & trích thoại Whisper...")
            ing = ingest_source(
                url,
                pdir,
                workspace_dir=ws,
                target_duration_preset=target_duration_preset,  # type: ignore[arg-type]
                context_notes=context_notes,
                story_angle=story_angle,
                topic_prompt=topic_prompt,
                input_mode=mode,
            )
            job.token.check()

            eff_transcript = (ing.transcript or ing.source_meta.transcript or "").strip()
            eff_source = ing.source_meta.model_copy(
                update={
                    "input_mode": mode,
                    "topic_prompt": topic_prompt,
                    "story_angle": story_angle,
                    "transcript": eff_transcript,
                    "context_notes": context_notes,
                    "reference_urls": reference_urls,
                }
            )

            job._progress(
                45.0,
                "AI Vision Director",
                "Đang phân tích sự thật, viết văn nói & phân cảnh...",
            )
            script_res = generate_viralls_script(
                ing.source_path,
                eff_source,
                tone=tone,
                transcript=eff_transcript,
                narrative_mode=narrative_mode,  # type: ignore[arg-type]
                contact_sheet_path=pdir / "contact_sheet.jpg",
                context_notes=context_notes,
                topic_prompt=topic_prompt,
                story_angle=story_angle,
                reference_urls=reference_urls,
                callout_reveal_mode=callout_reveal_mode,  # type: ignore[arg-type]
                mute_source_on_vo=mute_source_on_vo,
                target_duration_preset=target_duration_preset,  # type: ignore[arg-type]
                director_model=director_model,
                workspace_dir=ws,
                allow_offline_fallback=True,
            )
            job.token.check()

            final_beats = list(script_res.beats)
            final_wiki_credits = list(script_res.wikimedia_credits)
            if any(b.visual_source == "wikimedia_photo" for b in final_beats):
                try:
                    subj = script_res.central_subject or (
                        script_res.story_blueprint.central_subject
                        if script_res.story_blueprint
                        else ""
                    )
                    era_hint = extract_era_year_hint(
                        subj,
                        eff_source.original_title,
                        eff_source.story_angle,
                        eff_source.topic_prompt,
                    )
                    final_beats, final_wiki_credits = resolve_wikimedia_for_beats(
                        final_beats,
                        manager.library_dir,
                        source_path=ing.source_path,
                        shots=script_res.shots or eff_source.shots,
                        story_subject=subj,
                        era_year_hint=era_hint,
                    )
                except Exception as exc:
                    log.warning("Không tải được ảnh Wikimedia cho '%s': %s", job.slug, exc)

            saved_source = eff_source.model_copy(
                update={
                    "banned_shot_ids": script_res.banned_shot_ids,
                    "talking_head_cabin_shot_ids": script_res.talking_head_cabin_shot_ids,
                    "shots": script_res.shots or eff_source.shots,
                }
            )
            dir_used = script_res.director_model_used or script_res.model
            proj = VirallsProject(
                slug=job.slug,
                source=saved_source,
                style=VirallsStyle(
                    narrative_tone=tone,  # type: ignore[arg-type]
                    frame_layout=frame_layout,  # type: ignore[arg-type]
                    headline_text=script_res.headline_text,
                    credit_label=eff_source.default_credit_label(),
                    voice_id=voice_id or "adam_bua",
                    mute_source_on_vo=mute_source_on_vo,
                    callout_reveal_mode=callout_reveal_mode,  # type: ignore[arg-type]
                    target_duration_preset=target_duration_preset,  # type: ignore[arg-type]
                    bgm_track=bgm_track,
                    director_model=director_model,  # type: ignore[arg-type]
                    narrative_mode=narrative_mode,  # type: ignore[arg-type]
                ),
                beats=final_beats,
                thumbnail=script_res.thumbnail,
                wikimedia_credits=final_wiki_credits,
                script_meta=ScriptMeta(
                    used_fallback=script_res.used_fallback,
                    model_used=script_res.model,
                    director_model_requested=director_model,
                    director_model_used=dir_used,
                    fallback_reason=script_res.fallback_reason,
                    story_blueprint=script_res.story_blueprint,
                    central_subject=script_res.central_subject,
                    core_thesis=script_res.core_thesis,
                    spoken_narrative=script_res.spoken_narrative,
                    talking_head_cabin_shot_ids=script_res.talking_head_cabin_shot_ids,
                    burned_in_text_banned_ids=script_res.burned_in_text_banned_ids,
                    off_topic_meme_banned_ids=script_res.off_topic_meme_banned_ids,
                    off_topic_brand_banned_ids=script_res.off_topic_brand_banned_ids,
                ),
            )
            saved = save_viralls_project(ws, proj)
            job.title = saved.style.headline_text or saved.slug
            job._progress(
                100.0,
                "Hoàn tất",
                "Đã phân tích xong kịch bản Viralls",
                stage="Hoàn tất",
                percent=100.0,
            )
            job._finish(
                DONE,
                output={
                    "slug": saved.slug,
                    "project": saved.model_dump(mode="json"),
                    "contact_sheet": (f"/api/viralls/projects/{saved.slug}/file/contact_sheet.jpg"),
                    "used_fallback": script_res.used_fallback,
                    "fallback_reason": script_res.fallback_reason,
                },
            )
    except RenderCancelled:
        job._finish(CANCELLED)
    except BaseException as e:  # noqa: BLE001
        log.exception("Lỗi job viralls_create '%s': %s", job.slug, e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)


def run_viralls_render(manager: JobManager, job: Job) -> None:
    """Thực thi pipeline render_viralls."""
    from hbt.jobs import CANCELLED, DONE, FAILED
    from hbt.viralls.pipeline import render_viralls
    from hbt.viralls.storage import load_viralls_project, viralls_project_dir

    def on_progress(pct: float, stage: str, msg: str) -> None:
        job._progress(
            pct,
            stage,
            msg,
            stage=stage,
            percent=round(float(pct), 1),
            text=msg,
        )

    try:
        ws = manager.storage.workspace_dir
        proj = load_viralls_project(ws, job.slug)
        pdir = viralls_project_dir(ws, job.slug)
        gen_pkg = bool(getattr(job, "viralls_generate_packaging", True))
        mode: Literal["preview", "final"] = "preview" if job.preview else "final"

        active_voice = manager.voice
        if active_voice is not None:
            try:
                v_status = active_voice.status()
                if not getattr(v_status, "ok", False):
                    active_voice = None
            except Exception:
                active_voice = None

        with cancel.use_token(job.token):
            res = render_viralls(
                proj,
                pdir,
                mode=mode,
                voice_provider=active_voice,
                library_dir=manager.library_dir,
                workspace_dir=ws,
                brand_dir=manager.brand_dir,
                generate_packaging=gen_pkg,
                on_progress=on_progress,
                cancel_token=job.token,
            )

        proj_title = proj.style.headline_text or proj.source.original_title or job.slug
        if mode == "final":
            manager._upsert_render_index(
                engine="viralls",
                slug=job.slug,
                title=proj_title,
                video_path=res.output_path,
                cover_path=res.cover_9x16_path or "",
                duration_sec=float(res.duration_sec or 0.0),
                publish_path=res.publish_txt_path,
            )

        def _file_url(path: Path | None) -> str | None:
            if path is None:
                return None
            try:
                rel = Path(path).resolve().relative_to(pdir.resolve()).as_posix()
                return f"/api/viralls/projects/{job.slug}/file/{rel}"
            except ValueError:
                return None

        job.stage = "Hoàn tất"
        job.progress = 100.0
        job._finish(
            DONE,
            output={
                "slug": job.slug,
                "mode": mode,
                "video": _file_url(res.output_path),
                "cover_9x16": _file_url(res.cover_9x16_path),
                "youtube_3x2": _file_url(res.youtube_3x2_path),
                "publish_txt": _file_url(res.publish_txt_path),
                "publish_kit_json": _file_url(res.publish_kit_path),
                "storyboard": _file_url(res.storyboard_path),
                "duration": round(float(res.duration_sec or 0.0), 3),
                "width": res.width,
                "height": res.height,
                "fps": res.fps,
                "lufs": (
                    round(float(res.integrated_lufs), 2)
                    if isinstance(res.integrated_lufs, (int, float))
                    and math.isfinite(float(res.integrated_lufs))
                    else None
                ),
                "alignment_source": res.alignment_source,
                "source_cleaned": res.source_cleaned,
                "warnings": list(res.warnings),
            },
        )
    except RenderCancelled:
        job._finish(CANCELLED)
    except BaseException as e:  # noqa: BLE001
        log.exception("Lỗi job viralls_render '%s': %s", job.slug, e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)
