"""Router API cho động cơ StickV (`/api/stickv`)."""

from __future__ import annotations

import hashlib
import json
import re
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Query, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from hbt.api.deps import State
from hbt.app_settings import resolve_online_api_key
from hbt.config import BRAND_DIR
from hbt.shared.image_gen.cloudflare_flux import (
    CloudflareImageError,
    derive_project_seed,
    generate_illustration_image,
)
from hbt.shared.llm import AVAILABLE_GEMINI_MODELS, GEMINI_MODEL, GeminiClientError
from hbt.shared.online_sources.iconify_props import search_iconify_icons
from hbt.shared.online_sources.reference_images import (
    download_reference_image_url,
    search_reference_images,
)
from hbt.shared.publish_kit import PublishKit
from hbt.shared.thumbnail_pro import THUMBNAIL_PRESETS, normalize_thumbnail_preset
from hbt.stickv.animator import list_available_animations
from hbt.stickv.llm import (
    build_director_prompt,
    generate_stickv_script,
    parse_stickv_json_payload,
    split_raw_narration_to_beats,
)
from hbt.stickv.models import (
    StickvAnimationMode,
    StickvAspect,
    StickvBeat,
    StickvDomain,
    StickvProject,
    StickvTheme,
)
from hbt.stickv.packaging import (
    build_stickv_publish_kit,
    format_stickv_publish_text,
    generate_stickv_thumbnails,
    write_stickv_publish_kit,
)
from hbt.stickv.puppet import PuppetRig, is_puppet_ready
from hbt.stickv.stage import list_available_poses, resolve_pose_png
from hbt.stickv.storage import (
    create_stickv_project,
    delete_stickv_project,
    list_stickv_projects,
    load_stickv_project,
    save_stickv_project,
    stickv_project_dir,
)
from hbt.storage import BadRequest, NotFound, Unprocessable

router = APIRouter(tags=["stickv"])

ALLOWED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm"}
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class StickvCreateBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    topic: str = "science"
    domain: StickvDomain = "paper_classic"
    animation_mode: StickvAnimationMode = "auto"
    music_mood: str = ""
    aspect: StickvAspect = "9:16"
    theme: StickvTheme = "cream"
    target_minutes: float = Field(default=1.0, ge=0.25, le=20.0)
    gemini_model: str = ""
    beats: list[StickvBeat] = Field(default_factory=list)


class StickvGenerateBody(BaseModel):
    idea: str = Field(min_length=1, max_length=2000)
    topic: str = "science"
    domain: StickvDomain | None = None
    animation_mode: StickvAnimationMode = "auto"
    music_mood: str = ""
    aspect: StickvAspect = "9:16"
    theme: StickvTheme = "cream"
    target_minutes: float = Field(default=1.0, ge=0.25, le=20.0)
    model: str = ""
    slug: str = ""


class StickvRenderBody(BaseModel):
    preview: bool = False
    outro: bool | None = None
    thumbnail_preset: str | None = None


class StickvPublishKitBody(BaseModel):
    use_llm: bool = True


class StickvThumbnailProBody(BaseModel):
    preset: str | None = None
    hook_text: str | None = None


class StickvImportJsonBody(BaseModel):
    raw_json: str = Field(min_length=1)
    topic: str = "science"
    domain: StickvDomain = "paper_classic"
    animation_mode: StickvAnimationMode = "auto"
    music_mood: str = ""
    aspect: StickvAspect = "9:16"
    theme: StickvTheme = "cream"


class StickvImportScriptBody(BaseModel):
    raw_text: str = Field(min_length=1)
    title: str = ""
    topic: str = "science"
    domain: StickvDomain = "paper_classic"
    animation_mode: StickvAnimationMode = "auto"
    music_mood: str = ""
    aspect: StickvAspect = "9:16"
    theme: StickvTheme = "cream"


def _poses_for_state(state: State) -> list[str]:
    return list_available_poses(state.settings.library_dir, state.settings.assets_dir)


@router.get("/stickv")
def list_stickv(state: State) -> dict[str, Any]:
    projects = list_stickv_projects(state.settings.workspace_dir)
    poses = _poses_for_state(state)
    return {
        "items": [p.model_dump(mode="json") for p in projects],
        "gemini_models": list(AVAILABLE_GEMINI_MODELS),
        "default_model": GEMINI_MODEL,
        "director_prompt": build_director_prompt(available_poses=poses),
        "poses": poses,
        "puppet_ready": is_puppet_ready(state.settings.library_dir, state.settings.assets_dir),
    }


@router.get("/stickv/poses")
def list_stickv_poses(state: State) -> dict[str, Any]:
    """Liệt kê động toàn bộ tên dáng nhân vật và animation `.webm` có trong kho."""
    return {
        "poses": _poses_for_state(state),
        "animations": list_available_animations(
            state.settings.library_dir, state.settings.assets_dir
        ),
        "puppet_ready": is_puppet_ready(state.settings.library_dir, state.settings.assets_dir),
    }


@router.get("/stickv/puppet/preview")
def preview_stickv_puppet(
    state: State,
    pose: str = Query(default="present_board"),
    emotion: str = Query(default="auto"),
    interaction: str = Query(default="none"),
    facing: str = Query(default="right"),
) -> Response:
    """Dựng 1 ảnh PNG xem trước nhân vật Puppet 2D đã lắp ráp đầy đủ mắt + miệng + biểu cảm."""
    lib_dir = state.settings.library_dir
    assets_dir = state.settings.assets_dir
    if not is_puppet_ready(lib_dir, assets_dir):
        raise NotFound("Bộ linh kiện Puppet 2D chưa sẵn sàng")
    rig = PuppetRig(
        library_dir=lib_dir,
        assets_dir=assets_dir,
        target_height=480,
        pose=pose,
        emotion=emotion,
        interaction=interaction,
        facing="left" if facing == "left" else "right",
        rms_env=[0.35],
    )
    try:
        frame = rig.render_frame(0, 0.0)
        buf = BytesIO()
        frame.save(buf, format="PNG")
        frame.close()
        return Response(content=buf.getvalue(), media_type="image/png")
    finally:
        rig.close()


@router.get("/stickv/iconify/search")
def search_stickv_iconify(q: str = Query(default="")) -> dict[str, Any]:
    """Tìm nhanh icon PNG trên Iconify API để xem trước trên StickvPage."""
    return {"items": search_iconify_icons(q, limit=6)}


class StickvReferenceImageApplyBody(BaseModel):
    url: str = Field(min_length=4, max_length=1200)
    query: str = ""
    caption: str = ""


@router.get("/stickv/reference-images/search")
def search_stickv_reference_images(
    state: State,
    q: str = Query(default=""),
    limit: int = Query(default=6, ge=1, le=12),
) -> dict[str, Any]:
    """Tìm ảnh tư liệu cho thẻ Polaroid (Wikimedia Commons -> Pixabay)."""
    items = search_reference_images(q, limit=limit, workspace_dir=state.settings.workspace_dir)
    return {"items": items}


@router.post("/stickv/{slug}/beats/{beat_id}/reference-image")
def apply_beat_reference_image(
    slug: str,
    beat_id: str,
    body: StickvReferenceImageApplyBody,
    state: State,
) -> dict[str, Any]:
    """Tải và gán nhanh ảnh tư liệu Polaroid cho beat StickV."""
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    if not any(b.id == beat_id for b in proj.beats):
        raise NotFound(f"Không tìm thấy beat '{beat_id}'")
    pdir = stickv_project_dir(state.settings.workspace_dir, slug)
    try:
        saved_path = download_reference_image_url(
            body.url,
            pdir / "media",
            slug_hint=f"{beat_id}_{body.query or 'photo'}",
        )
    except Exception as exc:  # noqa: BLE001
        raise Unprocessable(f"Không tải được ảnh tư liệu: {exc}") from exc

    rel_path = f"media/{saved_path.name}"
    updated_beats: list[StickvBeat] = []
    for b in proj.beats:
        if b.id == beat_id:
            bdata = dict(b.board_data or {})
            if body.caption.strip():
                bdata["caption"] = body.caption.strip()[:80]
            updated_beats.append(
                b.model_copy(
                    update={
                        "media_path": rel_path,
                        "board_type": "pinned_photo",
                        "prop_query": body.query.strip()[:120] or b.prop_query,
                        "board_data": bdata,
                    }
                )
            )
        else:
            updated_beats.append(b)
    saved = save_stickv_project(
        state.settings.workspace_dir, proj.model_copy(update={"beats": updated_beats})
    )
    return {"ok": True, "media_path": rel_path, "project": saved.model_dump(mode="json")}


class StickvGeneratePhotoBody(BaseModel):
    prompt: str = Field(default="", max_length=320)
    caption: str = Field(default="", max_length=120)


@router.post("/stickv/{slug}/beats/{beat_id}/generate-photo")
def generate_beat_ai_photo(
    slug: str,
    beat_id: str,
    body: StickvGeneratePhotoBody,
    state: State,
) -> dict[str, Any]:
    """Vẽ lại tranh minh họa 2D cho khung Polaroid bằng Cloudflare Flux (768x512)."""
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    target_beat = next((b for b in proj.beats if b.id == beat_id), None)
    if target_beat is None:
        raise NotFound(f"Không tìm thấy beat '{beat_id}'")

    ws_dir = state.settings.workspace_dir
    acc_id = resolve_online_api_key("CLOUDFLARE_ACCOUNT_ID", ws_dir)
    token = resolve_online_api_key("CLOUDFLARE_API_TOKEN", ws_dir)
    if not acc_id or not token:
        raise BadRequest(
            "Chưa cấu hình Cloudflare Account ID hoặc API Token. Vào Cài đặt để nhập khóa."
        )

    prompt_txt = (
        body.prompt.strip()
        or (target_beat.image_prompt or "").strip()
        or (target_beat.prop_query or "").strip()
        or (target_beat.board_title or "").strip()
        or (target_beat.narration or "").strip()[:160]
    )
    if not prompt_txt:
        raise BadRequest("Vui lòng nhập mô tả hình minh họa")

    pdir = stickv_project_dir(ws_dir, slug)
    digest = hashlib.sha1(f"{beat_id}:{prompt_txt}".encode(), usedforsecurity=False).hexdigest()[
        :10
    ]
    dest = pdir / "media" / f"{beat_id}_ai_{digest}.jpg"
    try:
        generate_illustration_image(
            prompt_txt,
            dest,
            account_id=acc_id,
            api_token=token,
            width=768,
            height=512,
            seed=derive_project_seed(f"{slug}:{beat_id}"),
        )
    except CloudflareImageError as exc:
        raise Unprocessable(str(exc)) from exc

    rel_path = f"media/{dest.name}"
    updated_beats: list[StickvBeat] = []
    for b in proj.beats:
        if b.id == beat_id:
            bdata = dict(b.board_data or {})
            if body.caption.strip():
                bdata["caption"] = body.caption.strip()[:80]
            updated_beats.append(
                b.model_copy(
                    update={
                        "media_path": rel_path,
                        "board_type": "pinned_photo",
                        "image_prompt": prompt_txt[:320],
                        "board_data": bdata,
                    }
                )
            )
        else:
            updated_beats.append(b)
    saved = save_stickv_project(ws_dir, proj.model_copy(update={"beats": updated_beats}))
    return {"ok": True, "media_path": rel_path, "project": saved.model_dump(mode="json")}


@router.post("/stickv", status_code=201)
def create_stickv(body: StickvCreateBody, state: State) -> dict[str, Any]:
    proj = create_stickv_project(
        state.settings.workspace_dir,
        title=body.title,
        topic=body.topic,
        domain=body.domain,
        animation_mode=body.animation_mode,
        music_mood=body.music_mood,
        aspect=body.aspect,
        theme=body.theme,
        target_minutes=body.target_minutes,
        gemini_model=body.gemini_model,
        beats=body.beats,
    )
    return {"project": proj.model_dump(mode="json")}


@router.post("/stickv/generate")
def generate_stickv(body: StickvGenerateBody, state: State) -> dict[str, Any]:
    try:
        poses = _poses_for_state(state)
        title, beats, meta = generate_stickv_script(
            idea=body.idea,
            topic=body.topic,
            aspect=body.aspect,
            target_minutes=body.target_minutes,
            model=body.model or None,
            available_poses=poses,
        )
    except GeminiClientError as exc:
        raise Unprocessable(str(exc)) from exc
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc

    chosen_domain = body.domain or meta.get("domain") or "paper_classic"
    chosen_mood = body.music_mood or str(meta.get("music_mood") or "curious_science")
    chap_list = meta.get("chapter_list") if isinstance(meta.get("chapter_list"), list) else []
    if body.slug:
        proj = load_stickv_project(state.settings.workspace_dir, body.slug)
        proj = proj.model_copy(
            update={
                "title": title,
                "topic": body.topic,
                "domain": chosen_domain,
                "animation_mode": body.animation_mode,
                "music_mood": chosen_mood,
                "aspect": body.aspect,
                "theme": body.theme,
                "target_minutes": body.target_minutes,
                "gemini_model": body.model or GEMINI_MODEL,
                "chapters": chap_list,
                "beats": beats,
            }
        )
        proj = save_stickv_project(state.settings.workspace_dir, proj)
    else:
        proj = create_stickv_project(
            state.settings.workspace_dir,
            title=title,
            topic=body.topic,
            domain=chosen_domain,
            animation_mode=body.animation_mode,
            music_mood=chosen_mood,
            aspect=body.aspect,
            theme=body.theme,
            target_minutes=body.target_minutes,
            gemini_model=body.model or GEMINI_MODEL,
            beats=beats,
        )
        if chap_list:
            proj = save_stickv_project(
                state.settings.workspace_dir,
                proj.model_copy(update={"chapters": chap_list}),
            )
    return {"project": proj.model_dump(mode="json"), "meta": meta}


@router.post("/stickv/import-json")
def import_stickv_json(body: StickvImportJsonBody, state: State) -> dict[str, Any]:
    try:
        poses = set(_poses_for_state(state))
        title, beats = parse_stickv_json_payload(body.raw_json, allowed_poses=poses)
    except Exception as exc:
        raise Unprocessable(f"JSON kịch bản không hợp lệ: {exc}") from exc
    proj = create_stickv_project(
        state.settings.workspace_dir,
        title=title,
        topic=body.topic,
        domain=body.domain,
        animation_mode=body.animation_mode,
        music_mood=body.music_mood,
        aspect=body.aspect,
        theme=body.theme,
        beats=beats,
    )
    return {"project": proj.model_dump(mode="json")}


@router.post("/stickv/import-script")
def import_stickv_script(body: StickvImportScriptBody, state: State) -> dict[str, Any]:
    try:
        title, beats = split_raw_narration_to_beats(body.raw_text, title=body.title)
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc
    proj = create_stickv_project(
        state.settings.workspace_dir,
        title=title,
        topic=body.topic,
        domain=body.domain,
        animation_mode=body.animation_mode,
        music_mood=body.music_mood,
        aspect=body.aspect,
        theme=body.theme,
        beats=beats,
    )
    return {"project": proj.model_dump(mode="json")}


@router.get("/stickv/poses/{pose}")
def serve_stickv_pose(pose: str, state: State) -> FileResponse:
    """Phục vụ ảnh PNG nhân vật Stickman (ưu tiên ảnh người dùng upload -> mặc định)."""
    if "/" in pose or "\\" in pose or ".." in pose:
        raise Unprocessable("Tên dáng không hợp lệ")
    target = resolve_pose_png(pose, state.settings.library_dir, state.settings.assets_dir)
    return FileResponse(target, headers={"Cache-Control": "no-cache"})


@router.get("/stickv/{slug}")
def get_stickv(slug: str, state: State) -> dict[str, Any]:
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    return {"project": proj.model_dump(mode="json")}


@router.put("/stickv/{slug}")
def update_stickv(slug: str, body: StickvProject, state: State) -> dict[str, Any]:
    load_stickv_project(state.settings.workspace_dir, slug)
    if body.slug != slug:
        body = body.model_copy(update={"slug": slug})
    saved = save_stickv_project(state.settings.workspace_dir, body)
    return {"project": saved.model_dump(mode="json")}


@router.delete("/stickv/{slug}")
def remove_stickv(slug: str, state: State) -> dict[str, Any]:
    delete_stickv_project(state.settings.workspace_dir, slug)
    return {"ok": True, "deleted": slug}


@router.post("/stickv/{slug}/beats/{beat_id}/media")
async def upload_beat_media(
    slug: str,
    beat_id: str,
    state: State,
    file: Annotated[UploadFile, File(...)],
) -> dict[str, Any]:
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    raw_name = Path(file.filename or "clip.mp4").name
    ext = Path(raw_name).suffix.lower()
    if ext not in ALLOWED_MEDIA_EXTS:
        raise Unprocessable(f"Định dạng '{ext}' chưa hỗ trợ cho beat StickV")

    safe_stem = _SAFE_RE.sub("-", Path(raw_name).stem).strip("-.") or beat_id
    pdir = stickv_project_dir(state.settings.workspace_dir, slug)
    media_dir = pdir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    target = media_dir / f"{beat_id}_{safe_stem}{ext}"
    target.write_bytes(await file.read())
    rel_path = f"media/{target.name}"

    updated_beats = [
        b.model_copy(update={"media_path": rel_path}) if b.id == beat_id else b for b in proj.beats
    ]
    saved = save_stickv_project(
        state.settings.workspace_dir, proj.model_copy(update={"beats": updated_beats})
    )
    return {"ok": True, "media_path": rel_path, "project": saved.model_dump(mode="json")}


@router.post("/stickv/{slug}/render", status_code=202)
def render_stickv_endpoint(
    slug: str,
    body: StickvRenderBody,
    state: State,
) -> dict[str, Any]:
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    if not proj.beats:
        raise Unprocessable("Kịch bản StickV chưa có beat nào để dựng")
    job = state.jobs.submit_stickv_render(
        slug,
        preview=body.preview,
        outro=body.outro,
        thumbnail_preset=body.thumbnail_preset,
    )
    return {"job_id": job.id, "slug": slug, "preview": body.preview}


@router.get("/stickv/{slug}/publish-kit")
def get_stickv_publish_kit(slug: str, state: State) -> dict[str, Any]:
    """Lấy Publish Kit Pro của dự án StickV (ưu tiên file đã lưu trong `renders/`)."""
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    renders_dir = stickv_project_dir(state.settings.workspace_dir, slug) / "renders"
    kit_json = renders_dir / "publish_kit.json"
    pub_txt = renders_dir / "publish.txt"
    if kit_json.is_file():
        try:
            kit = PublishKit.from_dict(json.loads(kit_json.read_text(encoding="utf-8")))
            text = (
                pub_txt.read_text(encoding="utf-8")
                if pub_txt.is_file()
                else format_stickv_publish_text(proj, kit)
            )
            return {
                "ok": True,
                "slug": slug,
                "publish_kit": kit.to_dict(),
                "publish_text": text,
            }
        except Exception:
            pass

    kit = build_stickv_publish_kit(proj, use_llm=False)
    text = format_stickv_publish_text(proj, kit)
    return {
        "ok": True,
        "slug": slug,
        "publish_kit": kit.to_dict(),
        "publish_text": text,
    }


@router.post("/stickv/{slug}/publish-kit")
def generate_stickv_publish_kit_api(
    slug: str,
    state: State,
    body: StickvPublishKitBody | None = None,
) -> dict[str, Any]:
    """Tạo/làm mới Publish Kit Pro (`gemini-3.1-flash-lite` + fallback offline)."""
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    req = body or StickvPublishKitBody()
    renders_dir = stickv_project_dir(state.settings.workspace_dir, slug) / "renders"
    kit = build_stickv_publish_kit(proj, use_llm=req.use_llm, timeout=15.0)
    write_stickv_publish_kit(renders_dir, proj, kit)
    pub_text = format_stickv_publish_text(proj, kit)

    meta_p = renders_dir / "meta.json"
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            meta["publish_txt"] = "publish.txt"
            meta["publish_kit"] = kit.to_dict()
            meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    return {
        "ok": True,
        "slug": slug,
        "publish_kit": kit.to_dict(),
        "publish_text": pub_text,
    }


@router.get("/stickv/{slug}/thumbnail-pro")
def get_stickv_thumbnail_pro(slug: str, state: State) -> dict[str, Any]:
    """Trả về preset đang chọn và URL cặp ảnh bìa `cover_9x16.jpg` + `youtube_3x2.jpg`."""
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    renders_dir = stickv_project_dir(state.settings.workspace_dir, slug) / "renders"
    c9 = renders_dir / "cover_9x16.jpg"
    y3 = renders_dir / "youtube_3x2.jpg"
    return {
        "ok": True,
        "slug": slug,
        "title": proj.title,
        "presets": list(THUMBNAIL_PRESETS),
        "preset": normalize_thumbnail_preset(getattr(proj, "thumbnail_preset", None)),
        "cover_9x16_url": f"/api/stickv/{slug}/renders/{c9.name}" if c9.is_file() else None,
        "youtube_3x2_url": f"/api/stickv/{slug}/renders/{y3.name}" if y3.is_file() else None,
    }


@router.post("/stickv/{slug}/thumbnail-pro")
def generate_stickv_thumbnail_pro_api(
    slug: str,
    state: State,
    body: StickvThumbnailProBody | None = None,
) -> dict[str, Any]:
    """Tạo/tái sinh ảnh bìa High-CTR (`cover_9x16.jpg` + `youtube_3x2.jpg`) cho StickV."""
    proj = load_stickv_project(state.settings.workspace_dir, slug)
    req = body or StickvThumbnailProBody()
    chosen_preset = (
        normalize_thumbnail_preset(req.preset)
        if req.preset is not None
        else normalize_thumbnail_preset(getattr(proj, "thumbnail_preset", None))
    )
    if req.preset is not None and proj.thumbnail_preset != chosen_preset:
        proj = save_stickv_project(
            state.settings.workspace_dir,
            proj.model_copy(update={"thumbnail_preset": chosen_preset}),
        )

    renders_dir = stickv_project_dir(state.settings.workspace_dir, slug) / "renders"
    kit: PublishKit | None = None
    kit_json = renders_dir / "publish_kit.json"
    if kit_json.is_file():
        try:
            kit = PublishKit.from_dict(json.loads(kit_json.read_text(encoding="utf-8")))
        except Exception:
            kit = None
    if kit is None:
        kit = build_stickv_publish_kit(proj, use_llm=False)

    brand_dir = getattr(state.jobs, "brand_dir", None) or BRAND_DIR
    res = generate_stickv_thumbnails(
        state.settings.workspace_dir,
        slug,
        proj,
        brand_dir,
        renders_dir,
        hook_text=req.hook_text,
        preset=chosen_preset,
        publish_kit=kit,
    )

    meta_p = renders_dir / "meta.json"
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            meta["cover_9x16"] = res.cover_9x16.name
            meta["youtube_3x2"] = res.youtube_3x2.name
            meta["thumbnail_preset"] = res.preset
            meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    return {
        "ok": True,
        "slug": slug,
        "preset": res.preset,
        "hook_text": res.hook_text,
        "cover_9x16": res.cover_9x16.name,
        "youtube_3x2": res.youtube_3x2.name,
        "cover_9x16_url": f"/api/stickv/{slug}/renders/{res.cover_9x16.name}",
        "youtube_3x2_url": f"/api/stickv/{slug}/renders/{res.youtube_3x2.name}",
        "text_bbox_9x16": list(res.text_bbox_9x16),
        "brand_bbox_9x16": list(res.brand_bbox_9x16),
    }


@router.get("/stickv/{slug}/renders/{filename}")
def serve_stickv_render(slug: str, filename: str, state: State) -> FileResponse:
    if Path(filename).name != filename or "/" in filename or "\\" in filename or ".." in filename:
        raise Unprocessable("Tên tệp không hợp lệ")
    pdir = stickv_project_dir(state.settings.workspace_dir, slug)
    target = (pdir / "renders" / filename).resolve()
    if not target.is_file():
        raise NotFound(f"Không tìm thấy tệp '{filename}'")
    ext = target.suffix.lower()
    media_types = {
        ".mp4": "video/mp4",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".txt": "text/plain; charset=utf-8",
        ".json": "application/json",
    }
    return FileResponse(target, media_type=media_types.get(ext))
