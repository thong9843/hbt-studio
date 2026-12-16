"""PostV: tách chữ dán, kiểm tra kịch bản, danh sách từ che (IMPLEMENT-POSTV.md mục 5)."""

from __future__ import annotations

import io
import json
import math
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query, Response
from PIL import Image
from pydantic import BaseModel, Field, model_validator

from hbt.api.deps import State, file_url
from hbt.backups import create_backup, list_backups, read_backup, write_project_bytes
from hbt.config import BRAND_DIR
from hbt.models import Publish, Thumbnail
from hbt.pipeline.thumbnail import LOGO_FILE, render_cover
from hbt.postv.auto import find_existing_url
from hbt.postv.auto_script import load_script_styles
from hbt.postv.captions import BAND, render_state, style_for
from hbt.postv.card import composite_preview, load_template, render_project_card
from hbt.postv.censor import compile_censor
from hbt.postv.models import PostvHook, PostvProject, PostvSegment
from hbt.postv.parse import MAX_TEXT, ParseResult, parse_threads_text
from hbt.postv.publish import (
    build_postv_publish_kit,
    format_postv_publish_text,
    write_postv_publish_kit,
)
from hbt.postv.render import (
    read_postv_thumbnail_preset,
    resolve_postv_thumbnail_sources,
    write_postv_thumbnail_preset,
)
from hbt.postv.script import check_script
from hbt.postv.threads import ThreadsFetchError, extract_threads_post, is_threads_url
from hbt.sensitive import SensitiveWords
from hbt.shared.publish_kit import PublishKit
from hbt.shared.thumbnail_pro import (
    THUMBNAIL_PRESETS,
    ThumbnailPreset,
    generate_thumbnail_pro,
    normalize_thumbnail_preset,
)
from hbt.storage import BadRequest, Conflict, NotFound, StorageError, Unprocessable

router = APIRouter(tags=["postv"])


class ParseBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT)


class FetchThreadsBody(BaseModel):
    url: str


@router.post("/postv/parse", response_model=ParseResult)
def parse(body: ParseBody):
    """Tách bài + bình luận từ chữ dán hoặc tự động bóc tách nếu dán URL Threads."""
    trimmed = body.text.strip()
    if not trimmed:
        raise Unprocessable("Chưa có chữ để tách")
    if is_threads_url(trimmed):
        try:
            return extract_threads_post(trimmed)
        except ThreadsFetchError as e:
            raise Unprocessable(str(e)) from e
    return parse_threads_text(body.text)


@router.post("/postv/fetch-threads", response_model=ParseResult)
def fetch_threads(body: FetchThreadsBody):
    """Trích xuất bài viết Threads trực tiếp từ URL."""
    url = body.url.strip()
    if not is_threads_url(url):
        raise Unprocessable("Đường dẫn không phải link bài viết Threads hợp lệ")
    try:
        return extract_threads_post(url)
    except ThreadsFetchError as e:
        raise Unprocessable(str(e)) from e


class PostvQuickAutoBody(BaseModel):
    url: str | None = None
    text: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    force_new: bool = False


@router.post("/postv/auto")
def postv_quick_auto(body: PostvQuickAutoBody, state: State):
    """Bắt đầu chuỗi tự động hoá PostV 6 bước từ link hoặc chữ dán (PV9)."""
    raw_input = (body.url or body.text or "").strip()
    if not raw_input:
        raise Unprocessable(
            "Chưa có đường dẫn hoặc nội dung bài viết. Gợi ý: Dán chữ bài vào khung."
        )

    # Kiểm tra liên kết đã từng làm video
    if is_threads_url(raw_input) and not body.force_new:
        existing = find_existing_url(state.storage, raw_input)
        if existing:
            return {
                "project_slug": existing,
                "existing_slug": existing,
                "job_id": None,
            }

    # Tạo dự án PostV mới
    project = state.storage.create_postv("Video Threads")
    slug = project.slug
    if is_threads_url(raw_input):
        project.source.url = raw_input
        state.storage.save_any(slug, project)
    if isinstance(body.options, dict) and body.options.get("thumbnail_preset"):
        write_postv_thumbnail_preset(
            state.storage.project_dir(slug), str(body.options["thumbnail_preset"])
        )

    job = state.jobs.submit_postv_quick(slug, raw_input, body.options)
    return {
        "project_slug": slug,
        "job_id": job.id,
        "existing_slug": None,
    }


@router.post("/postv/auto/{job_id}/retry")
def postv_quick_retry(job_id: str, state: State):
    """Thử lại chuỗi tự động từ bước gặp lỗi (PV9)."""
    old_job = state.jobs.get(job_id)
    if not old_job.finished or old_job.status != "failed":
        raise Conflict(f"Chỉ có thể thử lại job đã thất bại (trạng thái: {old_job.status})")

    failed_stage = getattr(old_job, "last_stage", None) or "fetch"
    new_job = state.jobs.submit_postv_quick(
        old_job.slug,
        getattr(old_job, "auto_input", ""),
        getattr(old_job, "auto_options", {}),
        start_stage=failed_stage,
    )
    return {
        "job_id": new_job.id,
        "project_slug": old_job.slug,
        "resumed_stage": failed_stage,
    }


class PostvPickBody(BaseModel):
    comment_ids: list[str]


class PostvSettingsBody(BaseModel):
    voice_id: str


@router.post("/postv/auto/{job_id}/pick")
def postv_quick_pick(job_id: str, body: PostvPickBody, state: State):
    """Chọn danh sách bình luận thủ công và tiếp tục dựng video từ bước script."""
    job = state.jobs.get(job_id)
    if job.status != "waiting_pick":
        raise Conflict(
            f"Chỉ có thể chọn bình luận khi job ở trạng thái waiting_pick (hiện tại: {job.status})"
        )

    project = state.storage.load_any(job.slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{job.slug}' không phải dự án PostV")

    chosen_set = set(body.comment_ids)
    by_id = {c.id: c for c in project.comments}

    chosen_comments = []
    for cid in body.comment_ids:
        if cid in by_id:
            c = by_id[cid]
            c.picked = True
            chosen_comments.append(c)

    other_comments = []
    for c in project.comments:
        if c.id not in chosen_set:
            c.picked = False
            other_comments.append(c)

    project.comments = chosen_comments + other_comments
    state.storage.save_any(job.slug, project)

    pick_event = getattr(job, "_pick_event", None)
    if pick_event is not None and not pick_event.is_set():
        pick_event.set()
        return {
            "ok": True,
            "job_id": job.id,
            "project_slug": job.slug,
            "status": "running",
        }

    new_job = state.jobs.submit_postv_quick(
        job.slug,
        getattr(job, "auto_input", ""),
        getattr(job, "auto_options", {}),
        start_stage="script",
    )
    return {
        "ok": True,
        "job_id": new_job.id,
        "project_slug": job.slug,
        "status": "running",
    }


@router.get("/postv/auto/{job_id}/pick")
def get_postv_quick_pick_data(job_id: str, state: State):
    """Lấy dữ liệu bài viết và danh sách bình luận cho bảng chọn bình luận thủ công."""
    job = state.jobs.get(job_id)
    pick_data = getattr(job, "_waiting_pick_data", None)
    if pick_data:
        res = dict(pick_data)
        res["job_id"] = job.id
        return res

    project = state.storage.load_any(job.slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{job.slug}' không phải dự án PostV")

    from hbt.postv.auto import inspect_comment_filter
    from hbt.postv.script import estimate_seconds, voice_chars

    current_chars = voice_chars(project.post.text)
    current_sec = estimate_seconds(current_chars)

    seen: set[str] = set()
    comments_data = []
    for c in project.comments:
        reason = inspect_comment_filter(c, seen)
        comments_data.append(
            {
                "id": c.id,
                "handle": c.handle,
                "age": c.age,
                "text": c.text,
                "likes": c.likes if c.likes is not None else 0,
                "replies": c.replies if c.replies is not None else 0,
                "parent": c.parent,
                "picked": c.picked,
                "filter_reason": reason,
            }
        )

    return {
        "job_id": job.id,
        "handle": project.post.handle,
        "post_text": project.post.text,
        "snippet": project.post.text[:120],
        "comments": comments_data,
        "picked_count": len([c for c in project.comments if c.picked]),
        "total_comments": len(project.comments),
        "target_seconds": float(getattr(job, "auto_options", {}).get("target_seconds", 90)),
        "estimated_seconds": current_sec,
    }


@router.get("/postv/settings")
def get_postv_settings(state: State):
    """Lấy cài đặt ghi nhớ của PostV (giọng đọc gần nhất)."""
    ws_dir = getattr(state.storage, "workspace_dir", None)
    if not ws_dir:
        ws_dir = Path("workspace")
    from hbt.postv.prefs import PostvPrefs

    return {"voice_id": PostvPrefs(ws_dir).voice_id()}


@router.post("/postv/settings")
def set_postv_settings(body: PostvSettingsBody, state: State):
    """Lưu cài đặt ghi nhớ của PostV (giọng đọc gần nhất)."""
    ws_dir = getattr(state.storage, "workspace_dir", None)
    if not ws_dir:
        ws_dir = Path("workspace")
    from hbt.postv.prefs import PostvPrefs

    PostvPrefs(ws_dir).set_voice_id(body.voice_id)
    return {"ok": True, "voice_id": body.voice_id}


@router.delete("/postv/{slug}", status_code=204)
def delete_postv_project(slug: str, state: State):
    """Xoá dự án PostV (không đụng api/projects.py)."""
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án đang bận (đang dựng), không thể xoá")
    state.storage.delete(slug)
    return Response(status_code=204)


@router.post("/postv/{slug}/unlock")
def unlock_postv_project(slug: str, state: State):
    """Huỷ tác vụ bị kẹt và mở khoá dự án PostV."""
    return state.jobs.unlock_project(slug)


@router.post("/projects/{slug}/postv/script/check")
def script_check(slug: str, state: State):
    """Ước thời lượng và nhắc từ nhạy cảm của dự án PostV (chỉ nhắc, không chặn)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án đang được dựng, hãy đợi xong rồi kiểm tra")
    hbt_words = state.sensitive.load()
    censor = compile_censor(hbt_words, state.postv_words.load())
    return check_script(project, censor, hbt_words)


@router.get("/settings/postv-words", response_model=SensitiveWords)
def get_postv_words(state: State):
    return state.postv_words.load()


@router.put("/settings/postv-words", response_model=SensitiveWords)
def put_postv_words(body: SensitiveWords, state: State):
    return state.postv_words.save(body)


def _preview_background(
    project: PostvProject, state: State, t: float | None = None
) -> Image.Image | None:
    """Khung nền để xem thẻ: clip đầu của dự án, không có thì của thư viện, không có thì None.

    Nếu `t` được truyền (giây t): trích khung bằng ffmpeg từ clip;
    nếu không có clip hoặc lỗi thì dùng thumb.
    """
    ids = project.background.clip_ids or [e.id for e in state.backgrounds.list()]
    for clip_id in ids:
        entry = None
        try:
            entry, clip_path = state.backgrounds.find(clip_id)
            if t is not None and t >= 0 and clip_path.is_file():
                cmd = [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-ss",
                    f"{t:.3f}",
                    "-i",
                    str(clip_path),
                    "-vframes",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "-",
                ]
                try:
                    res = subprocess.run(cmd, capture_output=True, check=True)
                    if res.stdout:
                        return Image.open(io.BytesIO(res.stdout)).copy()
                except Exception:
                    pass
        except (StorageError, OSError):
            pass
        try:
            return Image.open(state.backgrounds.thumb_path(clip_id)).copy()
        except (StorageError, OSError):
            continue
    return None


@router.get("/projects/{slug}/postv/card.png")
def card_png(
    slug: str,
    state: State,
    kind: Literal["hook", "post", "comment"] = "post",
    ref: str | None = None,
    w: int | None = Query(default=None, ge=16, le=1080, description="chiều rộng thu nhỏ (px)"),
    layer: bool = Query(default=False, description="true: lớp thẻ trong suốt 1080×1920"),
) -> Response:
    """Thẻ bài vẽ bằng Pillow theo dữ liệu đã lưu: tiêu đề, bài gốc hoặc một bình luận (`ref`)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")
    cfg = project.settings.censor
    censor = (
        compile_censor(state.sensitive.load(), state.postv_words.load())
        if cfg.enabled and cfg.blur_card
        else None
    )
    tpl = load_template(project.template)
    if kind == "comment":
        if ref is None:
            raise Unprocessable("Cần `ref` (id bình luận) cho thẻ bình luận")
        if not any(c.id == ref for c in project.comments):
            raise NotFound(f"Không có bình luận '{ref}'")
    image = render_project_card(
        project, kind, ref, tpl, censor, cfg.text, project_dir=state.storage.project_dir(slug)
    )
    out = image if layer else composite_preview(image, _preview_background(project, state))
    if w and w < out.width:
        out = out.resize((w, round(out.height * w / out.width)), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-cache"})


def generate_bleep_wav(
    seconds: float = 0.35,
    sr: int = 44100,
    vol: float = 0.35,
    freq: float = 1000.0,
    fade: float = 0.005,
) -> bytes:
    """Tổng hợp tiếng bíp 1 kHz stereo PCM 16-bit fade 5 ms ở mức quy định (PV6)."""
    total_samples = int(sr * seconds)
    fade_samples = max(int(sr * fade), 1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(total_samples):
            env = 1.0
            if i < fade_samples:
                env = i / fade_samples
            elif i > total_samples - fade_samples:
                env = (total_samples - i) / fade_samples
            val = math.sin(2 * math.pi * freq * (i / sr)) * vol * env
            sample = int(max(min(val, 1.0), -1.0) * 32767)
            frames.extend(struct.pack("<hh", sample, sample))
        wf.writeframes(frames)
    return buf.getvalue()


@router.get("/postv/bleep.wav")
def bleep_wav(
    seconds: float = Query(default=0.35, ge=0.05, le=2.0, description="độ dài tiếng bíp (giây)"),
) -> Response:
    """Tiếng bíp 1 kHz chuẩn 0,35 để nghe thử trước khi xuất (PV6)."""
    wav_bytes = generate_bleep_wav(seconds=seconds, vol=0.35)
    return Response(
        wav_bytes,
        media_type="audio/wav",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/projects/{slug}/postv/preview.png")
def postv_preview_png(
    slug: str,
    state: State,
    t: float | None = Query(default=None, description="mốc thời gian"),
    kind: Literal["hook", "post", "comment"] | None = Query(default=None),
    ref: str | None = Query(default=None),
    w: int | None = Query(default=None, ge=16, le=1080),
) -> Response:
    """Xem trước tĩnh 9:16: nền gameplay + thẻ bài + dải phụ đề mẫu (PV6)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")

    cfg = project.settings.censor
    censor = (
        compile_censor(state.sensitive.load(), state.postv_words.load())
        if cfg.enabled and cfg.blur_card
        else None
    )
    tpl = load_template(project.template)

    # Chọn loại thẻ: mặc định mở đầu thẳng bằng thẻ Bài Gốc (chỉ hiện hook nếu đoạn đầu là hook)
    actual_kind: Literal["hook", "post", "comment"]
    if kind is not None:
        actual_kind = kind
    elif project.segments and project.segments[0].role == "hook" and project.hook.text.strip():
        actual_kind = "hook"
    else:
        actual_kind = "post"

    if actual_kind == "comment":
        if ref is None:
            if project.comments:
                ref = project.comments[0].id
            else:
                actual_kind = "post"
        elif not any(c.id == ref for c in project.comments):
            raise NotFound(f"Không có bình luận '{ref}'")

    card_img = render_project_card(
        project,
        actual_kind,
        ref,
        tpl,
        censor,
        cfg.text,
        project_dir=state.storage.project_dir(slug),
    )
    bg = _preview_background(project, state, t=t)
    out = composite_preview(card_img, bg)

    # Phụ đề mẫu (nếu bật captions)
    if project.settings.captions:
        sample_words: list[str] = []
        for s in project.segments:
            words = s.voice.strip().split()
            if words:
                sample_words = words[:3]
                break
        if not sample_words:
            if project.hook.text.strip():
                sample_words = project.hook.text.strip().split()[:3]
            else:
                sample_words = ["Hay", "Biết", "Tuốt"]

        style = style_for(project.style.caption.preset, project.style.caption.highlight_color)
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            render_state(
                words=sample_words,
                act=0,
                masked=[False] * len(sample_words),
                style=style,
                mode=cfg.text,
                path=tmp_path,
            )
            with Image.open(tmp_path) as band_img:
                out_rgba = out.convert("RGBA")
                out_rgba.alpha_composite(band_img, (0, style.y - BAND // 2))
                out = out_rgba.convert("RGB")
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    if w and w < out.width:
        out = out.resize((w, round(out.height * w / out.width)), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-cache"})


class DraftThumbnail(BaseModel):
    thumbnail: Thumbnail | None = None


@router.post("/projects/{slug}/postv/thumbnail/preview.jpg")
def draft_postv_thumbnail_preview(
    slug: str,
    body: DraftThumbnail,
    state: State,
    w: int | None = Query(default=None, ge=16, le=1080),
) -> Response:
    """Xem trước ảnh bìa PostV (ảnh tải lên hoặc khung gameplay) (PV6)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")

    thumb = body.thumbnail or project.thumbnail
    if thumb is None:
        raise Unprocessable("Project chưa có khối thumbnail (ảnh bìa)")

    project_dir = state.storage.project_dir(slug)
    tmp_bg: Path | None = None

    if thumb.image:
        source = project_dir / thumb.image
        if not source.is_file():
            raise Unprocessable(f"Thiếu ảnh bìa {thumb.image}")
        fit = True
    else:
        fit = True
        clip_source: Path | None = None
        ids = project.background.clip_ids or [e.id for e in state.backgrounds.list()]
        for cid in ids:
            try:
                clip_source = state.backgrounds.thumb_path(cid)
                break
            except (StorageError, OSError):
                continue
        if clip_source and clip_source.is_file():
            source = clip_source
        else:
            tmp_dir = project_dir / "build"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_bg = tmp_dir / "gameplay_placeholder_cover.jpg"
            img = Image.new("RGB", (1080, 1920), (35, 42, 54))
            img.save(tmp_bg, format="JPEG", quality=90)
            source = tmp_bg

    logo = state.brand_dir / LOGO_FILE
    if not logo.is_file():
        logo = BRAND_DIR / LOGO_FILE

    try:
        cover = render_cover(
            source,
            thumb.lines,
            thumb.series or project.series,
            thumb.accent,
            logo,
            fit_background=fit,
        )
    except OSError as e:
        raise Unprocessable(f"Không vẽ được ảnh bìa: {e}") from e
    finally:
        if tmp_bg and tmp_bg.exists():
            try:
                tmp_bg.unlink()
            except OSError:
                pass

    if w and w < cover.width:
        cover = cover.resize((w, round(cover.height * w / cover.width)), Image.LANCZOS)
    buf = io.BytesIO()
    cover.save(buf, format="JPEG", quality=90)
    return Response(buf.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


# ===================================================================== PVA (Tự động)
@router.get("/postv/styles")
def get_postv_styles(state: State):
    """Danh sách 5 phong cách kịch bản cho chip chọn (PVA)."""
    settings_dir = state.storage.workspace_dir / "settings" if state.storage.workspace_dir else None
    return [s.view() for s in load_script_styles(settings_dir)]


class AutoBody(BaseModel):
    style: str = "ke-chuyen"
    comments: int = Field(default=3, ge=2, le=5)
    comment_count: int | None = None
    voices: Literal["random", "manual"] = "random"
    seed: int | None = None

    @model_validator(mode="before")
    @classmethod
    def unify_comments(cls, values):
        if isinstance(values, dict):
            if "comment_count" in values and "comments" not in values:
                values["comments"] = values["comment_count"]
        return values


@router.post("/projects/{slug}/postv/auto", status_code=202)
def start_postv_auto(slug: str, body: AutoBody, state: State):
    """Bắt đầu chuỗi 7 pha tự động, dừng ở Xem nhanh 10 s (PVA)."""
    job = state.jobs.submit_postv_auto(
        slug,
        style=body.style,
        comments=body.comments,
        voices=body.voices,
        seed=body.seed,
    )
    return {"job_id": job.id}


class ScriptJsonCheckResult(BaseModel):
    ok: bool
    issues: list[str] = []
    warnings: list[str] = []
    segments_count: int = 0


def _validate_postv_script_json(
    body: dict, project: PostvProject, state: State
) -> tuple[list[str], list[str]]:
    """Kiểm tra tính hợp lệ của JSON kịch bản PostV (PVA)."""
    issues: list[str] = []
    warnings: list[str] = []

    if not isinstance(body, dict):
        return ["Dữ liệu phải là JSON object"], []

    if body.get("postv_script") != 1:
        issues.append("Trường `postv_script` phải có giá trị là 1")

    allowed_keys = {"postv_script", "style", "hook", "segments", "cast", "publish"}
    for k in body:
        if k not in allowed_keys:
            issues.append(f"Trường lạ không được phép: '{k}'")

    segments = body.get("segments")
    if not isinstance(segments, list) or len(segments) < 2 or len(segments) > 40:
        issues.append("Cần danh sách `segments` từ 2 đến 40 đoạn")
        return issues, warnings

    known_comments = {c.id for c in project.comments}
    allowed_speakers = {"narrator", "post", *known_comments}

    voices_known: set[str] = set()
    if state.voice is not None:
        try:
            voices_known = {v.id for v in state.voice.list_voices()}
        except Exception:
            pass

    for i, s in enumerate(segments, 1):
        if not isinstance(s, dict):
            issues.append(f"Đoạn {i} không hợp lệ")
            continue
        role = s.get("role")
        if role not in ("hook", "post", "comment", "commentary"):
            issues.append(f"Đoạn {i} có role không hợp lệ: '{role}'")
        if role == "comment":
            ref = s.get("ref")
            if not ref or ref not in known_comments:
                issues.append(f"Đoạn {i} trỏ tới bình luận không có trong bài: '{ref}'")
        speaker = s.get("speaker")
        if speaker and speaker not in allowed_speakers:
            issues.append(f"Đoạn {i} có người đọc không hợp lệ: '{speaker}'")
        voice_text = str(s.get("voice", ""))
        if any(ch in voice_text for ch in ("{", "}", "|")):
            warnings.append(f"Đoạn {i} chứa ký tự đặc biệt ({'{'}, {'}'}, |), PostV đọc nguyên văn")

    cast = body.get("cast")
    if isinstance(cast, dict):
        for who, vid in cast.items():
            if who not in allowed_speakers:
                issues.append(f"Gán giọng cho người không có: '{who}'")
            if voices_known and vid not in voices_known:
                issues.append(f"Giọng '{vid}' không có trong danh sách giọng")

    return issues, warnings


@router.post("/projects/{slug}/postv/script-json/check", response_model=ScriptJsonCheckResult)
def check_postv_script_json(slug: str, body: dict, state: State):
    """Kiểm tra JSON kịch bản trước khi áp (không ghi gì) (PVA)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")
    issues, warnings = _validate_postv_script_json(body, project, state)
    segments = body.get("segments") if isinstance(body, dict) else []
    return ScriptJsonCheckResult(
        ok=len(issues) == 0,
        issues=issues,
        warnings=warnings,
        segments_count=len(segments) if isinstance(segments, list) else 0,
    )


@router.post("/projects/{slug}/postv/script-json/apply")
def apply_postv_script_json(slug: str, body: dict, state: State):
    """Áp dụng JSON kịch bản: tự động sao lưu, giữ tối đa 10 bản (PVA)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án đang bận (đang dựng hoặc sinh giọng), hãy đợi hoặc huỷ job")

    issues, _ = _validate_postv_script_json(body, project, state)
    if issues:
        raise Unprocessable("; ".join(issues))

    pdir = state.storage.project_dir(slug)
    backup_id = create_backup(pdir, reason="apply")

    if "hook" in body and isinstance(body["hook"], dict):
        project.hook = PostvHook(**body["hook"])
    if "segments" in body and isinstance(body["segments"], list):
        project.segments = [PostvSegment(**s) for s in body["segments"]]
    if "cast" in body and isinstance(body["cast"], dict):
        project.voice.cast = {str(k): str(v) for k, v in body["cast"].items()}
    if "publish" in body and isinstance(body["publish"], dict):
        project.publish = Publish(**body["publish"])

    state.storage.save_any(slug, project)
    return {"ok": True, "backup_id": backup_id, "project": project.model_dump(mode="json")}


@router.get("/projects/{slug}/postv/backups")
def get_postv_backups(slug: str, state: State):
    """Danh sách các bản sao lưu kịch bản của dự án PostV."""
    pdir = state.storage.project_dir(slug)
    return list_backups(pdir)


@router.post("/projects/{slug}/postv/backups/{backup_id}/restore")
def restore_postv_backup(slug: str, backup_id: str, state: State):
    """Khôi phục bản sao lưu kịch bản PostV (tự động tạo bản sao lưu trước khi khôi phục)."""
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án đang bận, hãy đợi hoặc huỷ job")
    pdir = state.storage.project_dir(slug)
    raw = read_backup(pdir, backup_id)
    create_backup(pdir, reason="restore")
    write_project_bytes(pdir, raw)
    restored = state.storage.load_any(slug)
    return {"ok": True, "restored_id": backup_id, "project": restored.model_dump(mode="json")}


# ===================================================================== Gỡ Voice / Music
@router.delete("/projects/{slug}/postv/assets/voice", status_code=204)
def delete_postv_voice_asset(slug: str, state: State) -> None:
    """Gỡ file giọng đã nạp/sinh (xoá file + bỏ tham chiếu) (PVA)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án đang bận, hãy đợi hoặc huỷ job")
    if project.voice.file:
        pdir = state.storage.project_dir(slug)
        fpath = pdir / project.voice.file
        try:
            if fpath.is_file():
                fpath.unlink()
        except OSError:
            pass
        project.voice.file = None
        project.voice.engine = "vieneu"
        project.voice.trim_end = None
        state.storage.save_any(slug, project)


@router.delete("/projects/{slug}/postv/assets/music", status_code=204)
def delete_postv_music_asset(slug: str, state: State) -> None:
    """Gỡ nhạc nền đã chọn/nạp (xoá file trong project nếu có + bỏ tham chiếu) (PVA)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án đang bận, hãy đợi hoặc huỷ job")
    if project.music is not None:
        if project.music.file:
            pdir = state.storage.project_dir(slug)
            mf = pdir / project.music.file
            try:
                if mf.is_file():
                    mf.unlink()
            except OSError:
                pass
        project.music = None
        state.storage.save_any(slug, project)


# ===================================================================== Xoá nguồn (PV8)
@router.delete("/projects/{slug}/postv/source", status_code=204)
def delete_postv_source(slug: str, state: State) -> None:
    """Xoá chữ nguồn: chỉ xoá post.text, comments[].text, source.url; giữ segments.

    Không xoá các lần xuất video đã có.
    """
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")
    if state.jobs.is_busy(slug):
        raise Conflict("Dự án đang bận, hãy đợi hoặc huỷ job")
    project.post.text = ""
    for c in project.comments:
        c.text = ""
    project.source.url = ""
    state.storage.save_any(slug, project)


@router.post("/postv/{slug}/open-folder")
def open_postv_folder(slug: str, state: State) -> dict[str, Any]:
    """Mở thư mục chứa video/dự án PostV trên máy local."""
    import os
    import sys

    project_dir = state.storage.project_dir(slug)
    renders_dir = project_dir / "renders"
    target = renders_dir if renders_dir.is_dir() else project_dir
    if sys.platform == "win32" and hasattr(os, "startfile"):
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]
        except OSError:
            pass
    return {"ok": True, "path": str(target)}


# ============================================================ Publish Kit & Thumbnail Pro (Wave 2)
class PostvPublishKitBody(BaseModel):
    use_llm: bool = True


class PostvThumbnailProBody(BaseModel):
    preset: ThumbnailPreset | None = None
    hook_text: str | None = None


def _latest_postv_render_dir(slug: str, state: State) -> Path | None:
    """Tìm thư mục render mới nhất của dự án PostV."""
    candidates: list[tuple[float, Path]] = []
    assets_dir = getattr(state.settings, "assets_dir", None)
    if assets_dir is not None:
        postv_renders = Path(assets_dir) / "renders" / "postv"
        if postv_renders.is_dir():
            for d in postv_renders.iterdir():
                if not d.is_dir():
                    continue
                meta_p = d / "meta.json"
                if not meta_p.is_file():
                    continue
                try:
                    m = json.loads(meta_p.read_text(encoding="utf-8"))
                    if m.get("slug") == slug:
                        candidates.append((d.stat().st_mtime, d))
                except Exception:
                    continue
    proj_renders = state.storage.project_dir(slug) / "renders"
    if proj_renders.is_dir():
        for d in proj_renders.iterdir():
            if d.is_dir() and (
                (d / "video.mp4").is_file()
                or (d / "publish_kit.json").is_file()
                or (d / "cover_9x16.jpg").is_file()
            ):
                candidates.append((d.stat().st_mtime, d))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _expose_postv_cover_url(path: Path | None, slug: str, state: State) -> str | None:
    if path is None or not path.is_file():
        return None
    ws_resolved = state.settings.workspace_dir.resolve()
    resolved = path.resolve()
    if resolved.is_relative_to(ws_resolved):
        return file_url(resolved.relative_to(ws_resolved).as_posix())
    mirror_dir = state.storage.project_dir(slug) / "renders" / "thumbnail_pro"
    mirror_dir.mkdir(parents=True, exist_ok=True)
    mirror = mirror_dir / path.name
    shutil.copy2(resolved, mirror)
    return file_url(f"projects/{slug}/renders/thumbnail_pro/{path.name}")


@router.get("/projects/{slug}/postv/publish-kit")
@router.get("/postv/{slug}/publish-kit")
def get_postv_publish_kit(slug: str, state: State) -> dict[str, Any]:
    """Trả về gói Publish Kit Pro của dự án PostV (ưu tiên file render mới nhất)."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")

    latest_dir = _latest_postv_render_dir(slug, state)
    if latest_dir is not None:
        kit_json = latest_dir / "publish_kit.json"
        if kit_json.is_file():
            try:
                kit = PublishKit.from_dict(json.loads(kit_json.read_text(encoding="utf-8")))
                pub_txt_path = latest_dir / "publish.txt"
                pub_text = (
                    pub_txt_path.read_text(encoding="utf-8")
                    if pub_txt_path.is_file()
                    else format_postv_publish_text(project, kit)
                )
                return {
                    "ok": True,
                    "slug": slug,
                    "publish_kit": kit.to_dict(),
                    "publish_text": pub_text,
                }
            except Exception:
                pass

    kit = build_postv_publish_kit(project, use_llm=False)
    pub_text = format_postv_publish_text(project, kit)
    return {
        "ok": True,
        "slug": slug,
        "publish_kit": kit.to_dict(),
        "publish_text": pub_text,
    }


@router.post("/projects/{slug}/postv/publish-kit")
@router.post("/postv/{slug}/publish-kit")
def generate_postv_publish_kit_api(
    slug: str,
    state: State,
    body: PostvPublishKitBody | None = None,
) -> dict[str, Any]:
    """Tạo/làm mới gói Publish Kit Pro cho PostV (`gemini-3.1-flash-lite` + fallback offline)."""
    body = body or PostvPublishKitBody()
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")

    kit = build_postv_publish_kit(project, use_llm=body.use_llm, timeout=15.0)
    thumb_lines = project.thumbnail.lines if project.thumbnail else None
    pub_text = format_postv_publish_text(project, kit, thumbnail_lines=thumb_lines)
    latest_dir = _latest_postv_render_dir(slug, state)
    if latest_dir is not None:
        write_postv_publish_kit(latest_dir, project, kit, thumbnail_lines=thumb_lines)
    return {
        "ok": True,
        "slug": slug,
        "publish_kit": kit.to_dict(),
        "publish_text": pub_text,
    }


@router.get("/projects/{slug}/postv/thumbnail-pro")
@router.get("/postv/{slug}/thumbnail-pro")
def get_postv_thumbnail_pro(slug: str, state: State) -> dict[str, Any]:
    """Trả về danh sách preset Thumbnail Pro, preset đang chọn và ảnh bìa mới nhất của PostV."""
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")

    project_dir = state.storage.project_dir(slug)
    active_preset = read_postv_thumbnail_preset(project_dir)
    latest_dir = _latest_postv_render_dir(slug, state)

    cover_url: str | None = None
    youtube_url: str | None = None
    for cand_dir in (latest_dir, project_dir / "renders" / "thumbnail_pro"):
        if cand_dir is None:
            continue
        c9 = cand_dir / "cover_9x16.jpg"
        y3 = cand_dir / "youtube_3x2.jpg"
        if cover_url is None and c9.is_file():
            cover_url = _expose_postv_cover_url(c9, slug, state)
        if youtube_url is None and y3.is_file():
            youtube_url = _expose_postv_cover_url(y3, slug, state)

    return {
        "ok": True,
        "slug": slug,
        "title": project.title,
        "presets": list(THUMBNAIL_PRESETS),
        "preset": active_preset,
        "cover_9x16_url": cover_url,
        "youtube_3x2_url": youtube_url,
    }


@router.post("/projects/{slug}/postv/thumbnail-pro")
@router.post("/postv/{slug}/thumbnail-pro")
def generate_postv_thumbnail_pro_api(
    slug: str,
    state: State,
    body: PostvThumbnailProBody | None = None,
) -> dict[str, Any]:
    """Tạo/tái sinh ảnh bìa High-CTR (`cover_9x16.jpg` + `youtube_3x2.jpg`) cho PostV."""
    body = body or PostvThumbnailProBody()
    project = state.storage.load_any(slug)
    if not isinstance(project, PostvProject):
        raise BadRequest(f"'{slug}' không phải dự án PostV")

    project_dir = state.storage.project_dir(slug)
    chosen_preset = (
        write_postv_thumbnail_preset(project_dir, body.preset)
        if body.preset is not None
        else read_postv_thumbnail_preset(project_dir)
    )

    latest_dir = _latest_postv_render_dir(slug, state)
    hook = (body.hook_text or "").strip()
    if not hook and project.thumbnail and project.thumbnail.lines:
        hook = " ".join(project.thumbnail.lines).strip()
    if not hook and latest_dir is not None:
        kit_json = latest_dir / "publish_kit.json"
        if kit_json.is_file():
            try:
                hook = PublishKit.from_dict(
                    json.loads(kit_json.read_text(encoding="utf-8"))
                ).thumbnail_hook
            except Exception:
                hook = ""
    if not hook:
        hook = build_postv_publish_kit(project, use_llm=False).thumbnail_hook

    build_dir = project_dir / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    primary_img, secondary_img = resolve_postv_thumbnail_sources(
        project, project_dir, build_dir, None, 10.0
    )
    out_dir = project_dir / "renders" / "thumbnail_pro"
    series_label = (
        (project.thumbnail.series if project.thumbnail else "") or project.series or "Hay Biết Tuốt"
    )
    res = generate_thumbnail_pro(
        primary_img,
        out_dir,
        hook_text=hook,
        preset=normalize_thumbnail_preset(chosen_preset),
        series=series_label,
        secondary_image=secondary_img,
        brand_dir=getattr(state.jobs, "brand_dir", None) or BRAND_DIR,
    )
    if latest_dir is not None and latest_dir.resolve() != out_dir.resolve():
        shutil.copy2(res.cover_9x16, latest_dir / "cover_9x16.jpg")
        shutil.copy2(res.youtube_3x2, latest_dir / "youtube_3x2.jpg")

    c9_rel = f"projects/{slug}/renders/thumbnail_pro/{res.cover_9x16.name}"
    y3_rel = f"projects/{slug}/renders/thumbnail_pro/{res.youtube_3x2.name}"
    return {
        "ok": True,
        "slug": slug,
        "preset": res.preset,
        "hook_text": res.hook_text,
        "cover_9x16": f"renders/thumbnail_pro/{res.cover_9x16.name}",
        "youtube_3x2": f"renders/thumbnail_pro/{res.youtube_3x2.name}",
        "cover_9x16_url": file_url(c9_rel),
        "youtube_3x2_url": file_url(y3_rel),
        "text_bbox_9x16": list(res.text_bbox_9x16),
        "brand_bbox_9x16": list(res.brand_bbox_9x16),
    }
