"""Router API cho động cơ thứ 5: Viralls (`/api/viralls/*`)."""

from __future__ import annotations

import json
import re
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from hbt.api.deps import State
from hbt.config import BRAND_DIR
from hbt.shared.publish_kit import PublishKit, format_publish_txt
from hbt.shared.thumbnail_pro import (
    THUMBNAIL_PRESETS,
    VIRALLS_3X2_SIZE,
    generate_thumbnail_pro,
)
from hbt.storage import BadRequest, Conflict, NotFound, Unprocessable
from hbt.viralls.director.blueprint import extract_era_year_hint
from hbt.viralls.director.ingest import (
    _count_transcript_words,
    analyze_shot_audio_highlights,
    attach_shot_transcripts,
    detect_shots,
    extract_source_transcript_whisper,
    scan_channel_or_search,
)
from hbt.viralls.director.story_director import generate_viralls_script, normalize_updated_beats
from hbt.viralls.media.wikimedia_filter import resolve_wikimedia_for_beats
from hbt.viralls.models import (
    DEFAULT_VIRALLS_DIRECTOR_MODEL,
    CalloutRevealMode,
    FrameLayout,
    InputMode,
    NarrativeMode,
    NarrativeTone,
    ScriptMeta,
    SourceMeta,
    TargetDurationPreset,
    ThumbnailConfig,
    ThumbnailPreset,
    VirallsBeat,
    VirallsDirectorModel,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.packaging import (
    _normalize_viralls_hook_text,
    generate_viralls_publish_kit,
    generate_viralls_thumbnails,
)
from hbt.viralls.preflight import _sample_frame_rgb, run_viralls_preflight
from hbt.viralls.storage import (
    delete_viralls_project,
    list_viralls_projects,
    load_viralls_project,
    save_viralls_project,
    viralls_project_dir,
)

router = APIRouter(prefix="/viralls", tags=["viralls"])

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SOURCE_NAMES = ("source.mp4", "source.mkv", "source.webm")


class VirallsRadarBody(BaseModel):
    query_or_handle: str = Field(min_length=1, max_length=240)
    limit: int = Field(default=25, ge=1, le=50)


class VirallsCreateBody(BaseModel):
    mode: InputMode = "guided_link"
    url: str = Field(default="", max_length=1500)
    topic_prompt: str = Field(default="", max_length=2000)
    story_angle: str = Field(default="", max_length=600)
    slug: str | None = None
    frame_layout: FrameLayout = "smart_blur"
    narrative_tone: NarrativeTone = "shock_twist"
    voice_id: str = "adam_bua"
    context_notes: str = ""
    reference_urls: list[str] = Field(default_factory=list)
    callout_reveal_mode: CalloutRevealMode = "off"
    mute_source_on_vo: bool = True
    target_duration_preset: TargetDurationPreset = "standard_65s"
    bgm_track: str = "auto"
    director_model: VirallsDirectorModel = DEFAULT_VIRALLS_DIRECTOR_MODEL
    narrative_mode: NarrativeMode | None = None


class VirallsRegenerateScriptBody(BaseModel):
    narrative_tone: NarrativeTone | None = None
    topic_prompt: str | None = None
    story_angle: str | None = None
    context_notes: str | None = None
    reference_urls: list[str] | None = None
    callout_reveal_mode: CalloutRevealMode | None = None
    mute_source_on_vo: bool | None = None
    target_duration_preset: TargetDurationPreset | None = None
    bgm_track: str | None = None
    director_model: VirallsDirectorModel | None = None
    narrative_mode: NarrativeMode | None = None


class VirallsUpdateBody(BaseModel):
    source: SourceMeta | None = None
    style: VirallsStyle | None = None
    thumbnail: ThumbnailConfig | None = None
    beats: list[VirallsBeat] | None = None
    publish_draft: dict[str, Any] | None = None


class VirallsRenderBody(BaseModel):
    mode: Literal["preview", "final"] = "final"
    generate_packaging: bool = True


class VirallsPackagingBody(BaseModel):
    hook_text: str | None = Field(default=None, max_length=120)
    preset: ThumbnailPreset | None = None
    hero_beat_id: str | None = None
    focus_xy: tuple[float, float] | None = None
    regen_publish_kit: bool = True
    regen_thumbnails: bool = True
    use_llm: bool = True


class VirallsPublishKitBody(BaseModel):
    use_llm: bool = True


class VirallsThumbnailProBody(BaseModel):
    preset: ThumbnailPreset | None = None
    hook_text: str | None = Field(default=None, max_length=120)
    hero_beat_id: str | None = None
    focus_xy: tuple[float, float] | None = None


def _find_source_video(pdir: Path) -> Path | None:
    build_dir = pdir / "build"
    for name in _SOURCE_NAMES:
        cand = build_dir / name
        if cand.is_file():
            return cand
    return None


def _file_flags(pdir: Path) -> dict[str, bool]:
    renders_dir = pdir / "renders"
    return {
        "has_source": _find_source_video(pdir) is not None,
        "has_contact_sheet": (pdir / "contact_sheet.jpg").is_file(),
        "has_preflight": (pdir / "preflight_contact_sheet.jpg").is_file(),
        "has_preview": (renders_dir / "preview_10s.mp4").is_file(),
        "has_final": (renders_dir / "final.mp4").is_file(),
        "has_publish_kit": (
            (renders_dir / "publish.txt").is_file() or (renders_dir / "publish_kit.json").is_file()
        ),
        "has_thumbnails": (
            (renders_dir / "cover_9x16.jpg").is_file()
            or (renders_dir / "youtube_3x2.jpg").is_file()
        ),
    }


def _packaging_payload(pdir: Path, slug: str, project: VirallsProject) -> dict[str, Any]:
    renders_dir = pdir / "renders"
    kit_file = renders_dir / "publish_kit.json"
    txt_file = renders_dir / "publish.txt"

    publish_kit: dict[str, Any] | None = None
    if kit_file.is_file():
        try:
            loaded = json.loads(kit_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                publish_kit = loaded
        except Exception:
            publish_kit = None
    if publish_kit is None and isinstance(project.publish_draft, dict) and project.publish_draft:
        publish_kit = project.publish_draft

    publish_txt = (
        txt_file.read_text(encoding="utf-8", errors="ignore").strip() if txt_file.is_file() else ""
    )
    return {
        "publish_kit": publish_kit,
        "publish_txt": publish_txt,
        "cover_9x16_url": (
            f"/api/viralls/projects/{slug}/file/renders/cover_9x16.jpg"
            if (renders_dir / "cover_9x16.jpg").is_file()
            else None
        ),
        "youtube_3x2_url": (
            f"/api/viralls/projects/{slug}/file/renders/youtube_3x2.jpg"
            if (renders_dir / "youtube_3x2.jpg").is_file()
            else None
        ),
    }


def _project_detail_payload(ws: Path, project: VirallsProject) -> dict[str, Any]:
    slug = project.slug
    pdir = viralls_project_dir(ws, slug)
    flags = _file_flags(pdir)
    return {
        "project": project.model_dump(mode="json"),
        "files": flags,
        "packaging": _packaging_payload(pdir, slug, project),
        "urls": {
            "contact_sheet": (
                f"/api/viralls/projects/{slug}/file/contact_sheet.jpg"
                if flags["has_contact_sheet"]
                else None
            ),
            "preflight": (
                f"/api/viralls/projects/{slug}/file/preflight_contact_sheet.jpg"
                if flags["has_preflight"]
                else None
            ),
            "preview": (
                f"/api/viralls/projects/{slug}/file/renders/preview_10s.mp4"
                if flags["has_preview"]
                else None
            ),
            "final": (
                f"/api/viralls/projects/{slug}/file/renders/final.mp4"
                if flags["has_final"]
                else None
            ),
        },
    }


@router.post("/radar")
def scan_viralls_radar(body: VirallsRadarBody) -> dict[str, Any]:
    """Quét kênh `@handle` hoặc từ khóa bằng yt-dlp metadata-only (0 MB tải video), trả Top 5."""
    try:
        candidates = scan_channel_or_search(
            body.query_or_handle.strip(),
            limit=body.limit,
            top_k=5,
        )
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise Unprocessable(f"Không quét được Radar kênh: {exc}") from exc

    items = []
    for c in candidates:
        row = c.model_dump(mode="json")
        row["duration"] = c.duration_sec
        items.append(row)
    return {"items": items}


@router.post("/projects", status_code=202)
def create_viralls_project_job(body: VirallsCreateBody, state: State) -> dict[str, Any]:
    """Khởi tạo job nền Viralls (Topic-Chat / Guided-Link -> Ingest -> Director -> project.json)."""
    job = state.jobs.submit_viralls_create(
        mode=body.mode,
        url=body.url,
        topic_prompt=body.topic_prompt,
        story_angle=body.story_angle,
        slug=body.slug,
        frame_layout=body.frame_layout,
        narrative_tone=body.narrative_tone,
        voice_id=body.voice_id,
        context_notes=body.context_notes,
        reference_urls=body.reference_urls,
        callout_reveal_mode=body.callout_reveal_mode,
        mute_source_on_vo=body.mute_source_on_vo,
        target_duration_preset=body.target_duration_preset,
        bgm_track=body.bgm_track,
        director_model=body.director_model,
        narrative_mode=body.narrative_mode,
    )
    return {"job_id": job.id, "slug": job.slug}


@router.get("/projects")
def list_viralls(state: State) -> dict[str, Any]:
    """Liệt kê các dự án Viralls cùng cờ file hiện có."""
    ws = state.settings.workspace_dir
    projects = list_viralls_projects(ws)
    items = []
    for p in projects:
        pdir = viralls_project_dir(ws, p.slug)
        items.append(
            {
                "slug": p.slug,
                "title": p.style.headline_text or p.source.original_title or p.slug,
                "credit_label": p.style.credit_label,
                "beat_count": len(p.beats),
                "duration_sec": p.source.duration_sec,
                "updated_at": p.updated_at,
                "files": _file_flags(pdir),
            }
        )
    return {"items": items}


@router.get("/projects/{slug}")
def get_viralls_project(slug: str, state: State) -> dict[str, Any]:
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    return _project_detail_payload(ws, proj)


@router.put("/projects/{slug}")
def update_viralls_project(slug: str, body: VirallsUpdateBody, state: State) -> dict[str, Any]:
    ws = state.settings.workspace_dir
    current = load_viralls_project(ws, slug)

    next_source = body.source if body.source is not None else current.source
    next_style = body.style if body.style is not None else current.style
    next_thumb = body.thumbnail if body.thumbnail is not None else current.thumbnail
    next_draft = body.publish_draft if body.publish_draft is not None else current.publish_draft

    if body.beats is not None:
        ref_dur = (
            next_source.duration_sec
            if next_source.duration_sec > 0.0
            else max((b.src_end for b in body.beats), default=10.0)
        )
        sanitized_beats, resolved_hero = normalize_updated_beats(
            body.beats,
            ref_dur,
            hero_beat_id=next_thumb.hero_beat_id,
        )
        next_beats = sanitized_beats
        if resolved_hero and next_thumb.hero_beat_id != resolved_hero:
            next_thumb = next_thumb.model_copy(update={"hero_beat_id": resolved_hero})
    else:
        next_beats = current.beats

    updated = current.model_copy(
        update={
            "source": next_source,
            "style": next_style,
            "thumbnail": next_thumb,
            "beats": next_beats,
            "publish_draft": next_draft,
        }
    )
    saved = save_viralls_project(ws, updated)
    return _project_detail_payload(ws, saved)


@router.post("/projects/{slug}/regenerate-script")
def regenerate_viralls_script(
    slug: str, body: VirallsRegenerateScriptBody, state: State
) -> dict[str, Any]:
    """Viết lại kịch bản AI từ `contact_sheet.jpg`, `transcript` và ngữ cảnh mới."""
    ws = state.settings.workspace_dir
    current = load_viralls_project(ws, slug)
    pdir = viralls_project_dir(ws, slug)
    src_video = _find_source_video(pdir)
    cs_file = pdir / "contact_sheet.jpg"
    if src_video is None and not cs_file.is_file():
        raise Unprocessable("Thiếu cả video nguồn và `contact_sheet.jpg` để viết lại kịch bản")

    next_source = current.source
    src_updates: dict[str, Any] = {}
    if body.topic_prompt is not None:
        src_updates["topic_prompt"] = body.topic_prompt.strip()
    if body.story_angle is not None:
        src_updates["story_angle"] = body.story_angle.strip()
    if body.context_notes is not None:
        src_updates["context_notes"] = body.context_notes.strip()
    if body.reference_urls is not None:
        src_updates["reference_urls"] = [
            str(u).strip() for u in body.reference_urls if str(u).strip()
        ]
    if len((next_source.transcript or "").strip()) < 40 and src_video is not None:
        whisper_txt = extract_source_transcript_whisper(src_video)
        if whisper_txt.strip():
            src_updates["transcript"] = whisper_txt
            src_updates["source_has_speech"] = _count_transcript_words(whisper_txt) >= 6
    if not next_source.shots and src_video is not None:
        detected = detect_shots(src_video)
        if detected:
            detected = analyze_shot_audio_highlights(
                src_video,
                detected,
                transcript=src_updates.get("transcript", next_source.transcript),
            )
            detected = attach_shot_transcripts(
                detected,
                src_updates.get("transcript", next_source.transcript),
                selected_segments=next_source.selected_segments,
            )
            src_updates["shots"] = detected
    if src_updates:
        next_source = next_source.model_copy(update=src_updates)

    style_updates: dict[str, Any] = {}
    if body.narrative_tone is not None:
        style_updates["narrative_tone"] = body.narrative_tone
    if body.callout_reveal_mode is not None:
        style_updates["callout_reveal_mode"] = body.callout_reveal_mode
    if body.mute_source_on_vo is not None:
        style_updates["mute_source_on_vo"] = body.mute_source_on_vo
    if body.target_duration_preset is not None:
        style_updates["target_duration_preset"] = body.target_duration_preset
    if body.bgm_track is not None:
        style_updates["bgm_track"] = body.bgm_track.strip() or "auto"
    if body.director_model is not None:
        style_updates["director_model"] = body.director_model
    if body.narrative_mode is not None:
        style_updates["narrative_mode"] = body.narrative_mode
    next_style = current.style.model_copy(update=style_updates) if style_updates else current.style

    script_res = generate_viralls_script(
        src_video if src_video is not None else cs_file,
        next_source,
        tone=next_style.narrative_tone,
        transcript=next_source.transcript,
        narrative_mode=next_style.narrative_mode,
        contact_sheet_path=cs_file,
        context_notes=next_source.context_notes,
        topic_prompt=next_source.topic_prompt,
        story_angle=next_source.story_angle,
        reference_urls=next_source.reference_urls,
        callout_reveal_mode=next_style.callout_reveal_mode,
        mute_source_on_vo=next_style.mute_source_on_vo,
        target_duration_preset=next_style.target_duration_preset,
        director_model=next_style.director_model,
        reuse_existing_contact_sheet=cs_file.is_file(),
        workspace_dir=ws,
        allow_offline_fallback=True,
    )

    final_beats = list(script_res.beats)
    final_wiki_credits = list(script_res.wikimedia_credits)
    if any(b.visual_source == "wikimedia_photo" for b in final_beats):
        try:
            subj = script_res.central_subject or (
                script_res.story_blueprint.central_subject if script_res.story_blueprint else ""
            )
            era_hint = extract_era_year_hint(
                subj,
                next_source.original_title,
                next_source.story_angle,
                next_source.topic_prompt,
            )
            final_beats, final_wiki_credits = resolve_wikimedia_for_beats(
                final_beats,
                state.settings.library_dir,
                source_path=src_video,
                shots=script_res.shots or next_source.shots,
                story_subject=subj,
                era_year_hint=era_hint,
            )
        except Exception:
            pass

    final_style = next_style.model_copy(
        update={"headline_text": script_res.headline_text or next_style.headline_text}
    )
    final_thumb = current.thumbnail.model_copy(
        update={
            "hook_text": script_res.thumbnail.hook_text or current.thumbnail.hook_text,
            "hero_beat_id": script_res.hero_beat_id or current.thumbnail.hero_beat_id,
            "focus_xy": script_res.thumbnail.focus_xy,
        }
    )
    final_source = next_source.model_copy(
        update={
            "banned_shot_ids": script_res.banned_shot_ids,
            "talking_head_cabin_shot_ids": script_res.talking_head_cabin_shot_ids,
            "shots": script_res.shots or next_source.shots,
        }
    )
    dir_used = script_res.director_model_used or script_res.model
    updated = current.model_copy(
        update={
            "source": final_source,
            "style": final_style,
            "beats": final_beats,
            "thumbnail": final_thumb,
            "wikimedia_credits": final_wiki_credits,
            "script_meta": ScriptMeta(
                used_fallback=script_res.used_fallback,
                model_used=script_res.model,
                director_model_requested=next_style.director_model,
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
        }
    )
    saved = save_viralls_project(ws, updated)
    return _project_detail_payload(ws, saved)


@router.delete("/projects/{slug}")
def remove_viralls_project(slug: str, state: State) -> dict[str, Any]:
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án Viralls đang chạy job, hãy đợi hoặc huỷ trước khi xoá")
    delete_viralls_project(state.settings.workspace_dir, slug)
    return {"ok": True, "deleted": slug}


@router.post("/projects/{slug}/preflight")
def preflight_viralls_project(slug: str, state: State) -> dict[str, Any]:
    """Chạy VirallsPreflightGate + sinh `preflight_contact_sheet.jpg`."""
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    pdir = viralls_project_dir(ws, slug)
    src_path = _find_source_video(pdir)
    if src_path is None:
        raise Unprocessable("Không tìm thấy video nguồn `build/source.mp4` để chạy Preflight")
    report = run_viralls_preflight(proj, src_path, out_dir=pdir)
    payload = report.model_dump(mode="json")
    sb_file = pdir / "preflight_contact_sheet.jpg"
    payload["storyboard_url"] = (
        f"/api/viralls/projects/{slug}/file/preflight_contact_sheet.jpg"
        if sb_file.is_file()
        else None
    )
    return payload


@router.post("/projects/{slug}/render", status_code=202)
def render_viralls_endpoint(slug: str, body: VirallsRenderBody, state: State) -> dict[str, Any]:
    """Khởi tạo job dựng Preview 10s (30fps) hoặc Final 60fps Viralls."""
    job = state.jobs.submit_viralls_render(
        slug,
        mode=body.mode,
        generate_packaging=body.generate_packaging,
    )
    return {"job_id": job.id, "slug": slug, "mode": body.mode}


@router.post("/projects/{slug}/packaging")
def regenerate_viralls_packaging(
    slug: str, body: VirallsPackagingBody, state: State
) -> dict[str, Any]:
    """Tái sinh nhanh Publish Kit và/hoặc Thumbnail Pro (9:16 + 3:2) không cần render lại."""
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    pdir = viralls_project_dir(ws, slug)
    renders_dir = pdir / "renders"
    build_dir = pdir / "build"
    renders_dir.mkdir(parents=True, exist_ok=True)
    build_dir.mkdir(parents=True, exist_ok=True)

    thumb_updates: dict[str, Any] = {}
    if body.hook_text is not None:
        thumb_updates["hook_text"] = body.hook_text.strip()
    if body.preset is not None:
        thumb_updates["preset"] = body.preset
    if body.hero_beat_id is not None:
        thumb_updates["hero_beat_id"] = body.hero_beat_id.strip()
    if body.focus_xy is not None:
        thumb_updates["focus_xy"] = body.focus_xy

    if thumb_updates:
        proj = proj.model_copy(
            update={"thumbnail": proj.thumbnail.model_copy(update=thumb_updates)}
        )

    if body.regen_publish_kit:
        kit_res = generate_viralls_publish_kit(proj, renders_dir, use_llm=body.use_llm)
        proj = proj.model_copy(update={"publish_draft": kit_res.get("publish_kit") or {}})

    if body.regen_thumbnails:
        video_cand = next(
            (
                p
                for p in (
                    _find_source_video(pdir),
                    renders_dir / "final.mp4",
                    renders_dir / "preview_10s.mp4",
                )
                if p is not None and p.is_file()
            ),
            None,
        )
        hero_cache = build_dir / "hero_frame.jpg"
        if video_cand is not None:
            generate_viralls_thumbnails(
                proj,
                video_cand,
                renders_dir,
                build_dir=build_dir,
                brand_dir=BRAND_DIR,
            )
        elif hero_cache.is_file():
            sec_cache = build_dir / "hero_secondary.jpg"
            generate_thumbnail_pro(
                hero_cache,
                renders_dir,
                hook_text=_normalize_viralls_hook_text(proj),
                preset=proj.thumbnail.preset,
                series="HAY BIẾT TUỐT",
                secondary_image=sec_cache if sec_cache.is_file() else None,
                brand_dir=BRAND_DIR,
                focus_xy=proj.thumbnail.focus_xy,
                size_3x2=VIRALLS_3X2_SIZE,
            )
        else:
            raise Unprocessable("Chưa có video hoặc khung hero để tạo lại ảnh bìa")

    saved = save_viralls_project(ws, proj)
    meta_p = renders_dir / "meta.json"
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            if body.regen_publish_kit and isinstance(proj.publish_draft, dict):
                meta["publish_txt"] = "publish.txt"
                meta["publish_kit"] = proj.publish_draft
            if body.regen_thumbnails:
                meta["cover_9x16"] = "cover_9x16.jpg"
                meta["youtube_3x2"] = "youtube_3x2.jpg"
                meta["thumbnail_preset"] = proj.thumbnail.preset
            meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return _project_detail_payload(ws, saved)


def _update_renders_meta(renders_dir: Path, updates: dict[str, Any]) -> None:
    meta_p = renders_dir / "meta.json"
    if not meta_p.is_file():
        return
    try:
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        if isinstance(meta, dict):
            meta.update(updates)
            meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


@router.get("/projects/{slug}/publish-kit")
def get_viralls_publish_kit_api(slug: str, state: State) -> dict[str, Any]:
    """Trả về gói Publish Kit Pro hiện tại của dự án Viralls (lấy từ đĩa hoặc dựng offline)."""
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    pdir = viralls_project_dir(ws, slug)
    renders_dir = pdir / "renders"
    pkg = _packaging_payload(pdir, slug, proj)
    pub_kit = pkg.get("publish_kit")
    pub_txt = pkg.get("publish_txt") or ""

    if pub_kit is None:
        kit_res = generate_viralls_publish_kit(proj, renders_dir, use_llm=False)
        pub_kit = kit_res.get("publish_kit") or {}
        txt_path = kit_res.get("publish_txt")
        if txt_path and Path(txt_path).is_file():
            pub_txt = Path(txt_path).read_text(encoding="utf-8", errors="ignore").strip()
    elif not pub_txt:
        kit_obj = PublishKit.from_dict(pub_kit)
        title = (
            proj.style.headline_text or proj.source.original_title or proj.slug or "Video Viralls"
        ).strip()
        hook_lines = [proj.thumbnail.hook_text] if proj.thumbnail.hook_text.strip() else None
        pub_txt = format_publish_txt(
            kit_obj,
            title=title,
            series="Hay Biết Tuốt Viralls",
            thumbnail_lines=hook_lines,
        ).strip()

    return {
        "ok": True,
        "slug": slug,
        "title": proj.style.headline_text or proj.source.original_title or slug,
        "publish_kit": pub_kit,
        "publish_text": pub_txt,
    }


@router.post("/projects/{slug}/publish-kit")
def regenerate_viralls_publish_kit_api(
    slug: str,
    state: State,
    body: VirallsPublishKitBody | None = None,
) -> dict[str, Any]:
    """Tạo/làm mới Publish Kit Pro (`gemini-3.1-flash-lite` 15s + fallback offline)."""
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    req = body or VirallsPublishKitBody()
    pdir = viralls_project_dir(ws, slug)
    renders_dir = pdir / "renders"
    kit_res = generate_viralls_publish_kit(proj, renders_dir, use_llm=req.use_llm, timeout=15.0)
    kit_dict = kit_res.get("publish_kit") or {}
    txt_p = kit_res.get("publish_txt")
    pub_txt = (
        Path(txt_p).read_text(encoding="utf-8", errors="ignore").strip()
        if txt_p and Path(txt_p).is_file()
        else ""
    )
    save_viralls_project(ws, proj.model_copy(update={"publish_draft": kit_dict}))
    _update_renders_meta(renders_dir, {"publish_txt": "publish.txt", "publish_kit": kit_dict})
    return {
        "ok": True,
        "slug": slug,
        "publish_kit": kit_dict,
        "publish_text": pub_txt,
    }


@router.get("/projects/{slug}/thumbnail-pro")
def get_viralls_thumbnail_pro_api(slug: str, state: State) -> dict[str, Any]:
    """Trả về preset đang chọn và URL cặp ảnh bìa `cover_9x16.jpg` + `youtube_3x2.jpg`."""
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    renders_dir = viralls_project_dir(ws, slug) / "renders"
    c9 = renders_dir / "cover_9x16.jpg"
    y3 = renders_dir / "youtube_3x2.jpg"
    return {
        "ok": True,
        "slug": slug,
        "title": proj.style.headline_text or proj.source.original_title or slug,
        "presets": list(THUMBNAIL_PRESETS),
        "preset": proj.thumbnail.preset,
        "cover_9x16_url": (
            f"/api/viralls/projects/{slug}/file/renders/{c9.name}" if c9.is_file() else None
        ),
        "youtube_3x2_url": (
            f"/api/viralls/projects/{slug}/file/renders/{y3.name}" if y3.is_file() else None
        ),
    }


@router.post("/projects/{slug}/thumbnail-pro")
def regenerate_viralls_thumbnail_pro_api(
    slug: str,
    state: State,
    body: VirallsThumbnailProBody | None = None,
) -> dict[str, Any]:
    """Tạo/tái sinh ảnh bìa High-CTR (`cover_9x16.jpg` + `youtube_3x2.jpg`) cho Viralls."""
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    req = body or VirallsThumbnailProBody()
    thumb_updates: dict[str, Any] = {}
    if req.preset is not None:
        thumb_updates["preset"] = req.preset
    if req.hook_text is not None:
        thumb_updates["hook_text"] = req.hook_text.strip()
    if req.hero_beat_id is not None:
        thumb_updates["hero_beat_id"] = req.hero_beat_id.strip()
    if req.focus_xy is not None:
        thumb_updates["focus_xy"] = req.focus_xy
    if thumb_updates:
        proj = proj.model_copy(
            update={"thumbnail": proj.thumbnail.model_copy(update=thumb_updates)}
        )

    pdir = viralls_project_dir(ws, slug)
    renders_dir = pdir / "renders"
    build_dir = pdir / "build"
    renders_dir.mkdir(parents=True, exist_ok=True)
    build_dir.mkdir(parents=True, exist_ok=True)

    video_cand = next(
        (
            p
            for p in (
                _find_source_video(pdir),
                renders_dir / "final.mp4",
                renders_dir / "preview_10s.mp4",
            )
            if p is not None and p.is_file()
        ),
        None,
    )
    hero_cache = build_dir / "hero_frame.jpg"
    hook_resolved = _normalize_viralls_hook_text(proj)
    if video_cand is not None:
        generate_viralls_thumbnails(
            proj, video_cand, renders_dir, build_dir=build_dir, brand_dir=BRAND_DIR
        )
    elif hero_cache.is_file():
        sec_cache = build_dir / "hero_secondary.jpg"
        generate_thumbnail_pro(
            hero_cache,
            renders_dir,
            hook_text=hook_resolved,
            preset=proj.thumbnail.preset,
            series="HAY BIẾT TUỐT",
            secondary_image=sec_cache if sec_cache.is_file() else None,
            brand_dir=BRAND_DIR,
            focus_xy=proj.thumbnail.focus_xy,
            size_3x2=VIRALLS_3X2_SIZE,
        )
    else:
        raise Unprocessable("Chưa có video hoặc khung hero để tạo lại ảnh bìa")

    saved = save_viralls_project(ws, proj)
    _update_renders_meta(
        renders_dir,
        {
            "cover_9x16": "cover_9x16.jpg",
            "youtube_3x2": "youtube_3x2.jpg",
            "thumbnail_preset": saved.thumbnail.preset,
        },
    )
    return {
        "ok": True,
        "slug": slug,
        "preset": saved.thumbnail.preset,
        "hook_text": hook_resolved,
        "cover_9x16": "cover_9x16.jpg",
        "youtube_3x2": "youtube_3x2.jpg",
        "cover_9x16_url": f"/api/viralls/projects/{slug}/file/renders/cover_9x16.jpg",
        "youtube_3x2_url": f"/api/viralls/projects/{slug}/file/renders/youtube_3x2.jpg",
    }


@router.get("/projects/{slug}/beats/{beat_id}/frame.jpg")
def get_viralls_beat_frame(slug: str, beat_id: str, state: State) -> Response:
    """Trích nhanh khung hình JPEG đại diện cho beat đang chọn trong `FocusPickerPreview`."""
    ws = state.settings.workspace_dir
    proj = load_viralls_project(ws, slug)
    beat = next((b for b in proj.beats if b.id == beat_id), None)
    if beat is None:
        raise NotFound(f"Không tìm thấy beat '{beat_id}'")

    if (
        beat.visual_source == "wikimedia_photo"
        and beat.broll_image_path
        and Path(beat.broll_image_path).is_file()
    ):
        return FileResponse(
            Path(beat.broll_image_path),
            media_type="image/jpeg",
            headers={"Cache-Control": "no-cache"},
        )

    pdir = viralls_project_dir(ws, slug)
    src_video = _find_source_video(pdir)
    if src_video is not None:
        sample_t = beat.src_start + max(0.0, beat.src_end - beat.src_start) * float(
            beat.impact_offset_ratio
        )
        safe_id = _SAFE_ID_RE.sub("-", beat.id).strip("-.") or "beat"
        cache_dir = pdir / "build" / "beat_frames"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"{safe_id}_{sample_t:.2f}.jpg"
        if cache_file.is_file():
            return FileResponse(
                cache_file,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-cache"},
            )
        img = _sample_frame_rgb(src_video, sample_t, 540, 960)
        try:
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=88)
            raw = buf.getvalue()
            cache_file.write_bytes(raw)
            return Response(
                content=raw,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-cache"},
            )
        finally:
            img.close()

    for fallback in (
        pdir / "build" / "hero_frame.jpg",
        pdir / "contact_sheet.jpg",
        pdir / "renders" / "cover_9x16.jpg",
    ):
        if fallback.is_file():
            return FileResponse(
                fallback,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-cache"},
            )

    raise NotFound("Chưa có ảnh khung hình cho beat này")


@router.get("/projects/{slug}/file/{relpath:path}")
def serve_viralls_file(slug: str, relpath: str, state: State) -> FileResponse:
    """Phục vụ tệp an toàn trong `workspace/viralls/<slug>/`, chặn tuyệt đối path traversal."""
    clean_rel = (relpath or "").strip()
    if not clean_rel or "\\" in clean_rel or ".." in Path(clean_rel).parts:
        raise BadRequest("Đường dẫn tệp vượt khỏi phạm vi cho phép")

    pdir = viralls_project_dir(state.settings.workspace_dir, slug).resolve()
    target = (pdir / clean_rel).resolve()
    try:
        target.relative_to(pdir)
    except ValueError as exc:
        raise BadRequest("Đường dẫn tệp vượt khỏi phạm vi cho phép") from exc

    if not target.is_file():
        raise NotFound(f"Không tìm thấy tệp '{clean_rel}'")
    return FileResponse(target, headers={"Cache-Control": "no-cache"})
