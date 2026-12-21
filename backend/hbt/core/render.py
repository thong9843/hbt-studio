"""Pipeline dựng video tự động cho HBT Core (Chế độ V1 & V2).

Đảm bảo thực thi đầy đủ Nhiệm vụ 1:
1. Giọng đọc tự động VieNeu-TTS (.venv-tts, HF_HUB_OFFLINE=1), tính mốc micro-giây chính xác và bắn
   sự kiện tiến trình SSE `{step: "voice", current, total, percent}`.
2. Nhạc nền BGM thông minh: quét `library/music/` theo `topic` (history / fun / science / mystery)
   và nối dài bằng bộ lọc FFmpeg `acrossfade=d=2.0`.
3. Âm thanh hiệu ứng SFX & Sticker: quét `library/sfx/` (whoosh, pop) chèn vào các điểm chuyển cảnh.
4. Kẹp chuẩn tài nguyên CPU & Chống rò rỉ RAM:
   - Áp dụng triệt để: `-threads 2`, `-filter_threads 2`, `-preset veryfast`, `-crf 22`,
     `-max_muxing_queue_size 512`.
   - Quản lý bộ nhớ ảnh Pillow bằng context manager (`with Image.open(...)`) / `.close()` tường minh
     và gọi `gc.collect()` sau mỗi phân đoạn.
"""

from __future__ import annotations

import gc
import json
import logging
import re
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from hbt.config import BRAND_DIR, REPO_ROOT, load_settings
from hbt.core.audio import (
    build_topic_bgm_playlist,
    compute_punch_duck_windows,
    measure_loudness_lufs,
    plan_soft_transition_cues,
    prepare_core_sfx_clip,
    render_smart_bgm_wav,
    resolve_sfx_file,
    tighten_core_voice_timings,
)
from hbt.core.models import HbtCoreScript, HbtCoreSegment, SegmentVoiceTiming, infer_music_topic
from hbt.core.voice import (
    LEAD_PAD_US,
    build_core_voice_full_wav,
    sync_wavs_to_audio_folder,
    synthesize_core_segments,
    trim_wav_speech_bounds,
)
from hbt.models import Card, CardLine, Music, Project, Scene, Voice
from hbt.pipeline import cache, cancel, captions
from hbt.pipeline import whisper as _whisper
from hbt.pipeline.ffutil import media_duration, probe
from hbt.pipeline.render import whisper_alignment
from hbt.pipeline.text import RAW_TOKEN_RE, TOKEN_RE, norm, parse_voice, weight
from hbt.pipeline.visual import CARD_Y, CREAM, SIZES, H, W, color_of, font
from hbt.pipeline.whisper import WhisperConfig, WhisperFailed
from hbt.shared.audio_mix import (
    build_outro_audio_48k,
    join_audio_48k,
    mix_voice_with_bgm_ducking,
)
from hbt.shared.ffmpeg_utils import (
    FFMPEG_ENCODE_CLAMP,
    FFMPEG_RESOURCE_CLAMP,
    concat_video_clips_copy,
    normalize_outro_clip,
    resolve_outro_clip,
)
from hbt.shared.ffmpeg_utils import (
    run_ffmpeg_low_prio as run_ffmpeg,
)
from hbt.shared.image_gen.cloudflare_flux import CORE_NEGATIVE_DIRECTIVE
from hbt.shared.pipeline.aspect import AspectMode, build_aspect_filter
from hbt.shared.publish_kit import build_publish_kit, write_publish_kit
from hbt.shared.sse_manager import SSEProgressEmitter
from hbt.shared.thumbnail_pro import (
    DEFAULT_THUMBNAIL_PRESET,
    generate_thumbnail_pro,
    normalize_thumbnail_preset,
)
from hbt.shared.tts import VoiceProvider
from hbt.shared.tts_pronunciation import analyze_pronunciation

logger = logging.getLogger(__name__)

DEFAULT_AUTO_GENERATE_IMAGES: bool = True
DEFAULT_AUTO_WHISPER_KARAOKE: bool = True


@dataclass
class CoreRenderResult:
    """Kết quả xuất video của HBT Core."""

    job_dir: Path
    video: Path
    publish: Path
    log: Path
    fps: int
    width: int
    height: int
    duration: float
    seconds: float
    timings: list[SegmentVoiceTiming] = field(default_factory=list)
    bgm_tracks: list[str] = field(default_factory=list)
    sfx_used: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    publish_kit: dict[str, Any] = field(default_factory=dict)
    cover_9x16: Path | None = None
    youtube_3x2: Path | None = None
    thumbnail_preset: str = DEFAULT_THUMBNAIL_PRESET
    srt: Path | None = None
    lufs: float | None = None
    aligner: str = "rms_syllable"


TOPIC_SERIES_LABELS: dict[str, str] = {
    "history": "Vì Sao Lịch Sử",
    "fun": "Vì Sao Thú Vị",
    "science": "Vì Sao Khoa Học",
    "mystery": "Vì Sao Bí Ẩn",
}

TOPIC_BG_PALETTES: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "history": ((62, 42, 28), (120, 82, 48)),
    "fun": ((38, 65, 112), (82, 130, 195)),
    "science": ((24, 58, 74), (46, 118, 138)),
    "mystery": ((36, 26, 58), (78, 52, 112)),
}

EPISODE_PALETTE_PRESETS: dict[str, str] = {
    "history": (
        "Consistent episode palette: warm terracotta sandstone, aged golden ochre, "
        "muted azure sky, soft directional sunlit shadows"
    ),
    "mystery": (
        "Consistent episode palette: deep midnight indigo, misty slate gray, "
        "warm amber lantern highlights, dramatic atmospheric depth"
    ),
    "science": (
        "Consistent episode palette: clean teal blue, warm parchment cream, "
        "crisp coral orange accents, balanced daylight clarity"
    ),
    "fun": (
        "Consistent episode palette: vibrant warm coral, sunny buttercream, "
        "fresh sky blue, bright playful even illumination"
    ),
    "nature": (
        "Consistent episode palette: sage olive green, earthy umber, "
        "soft mineral blue, natural diffused outdoor light"
    ),
}


def build_episode_style_directive(
    topic: str = "",
    title: str = "",
    *,
    keywords: Sequence[str] = (),
) -> str:
    """Khóa chung 1 bảng màu + ánh sáng nhất quán cho toàn bộ 10-12 cảnh trong 1 tập HBT Core."""
    kw_text = " ".join(str(k or "") for k in keywords)
    hay = f"{topic} {title} {kw_text}".lower()
    if any(k in hay for k in ("rừng", "biển", "đại dương", "động vật", "thiên nhiên", "nature")):
        palette_key = "nature"
    else:
        palette_key = infer_music_topic(topic, f"{title} {kw_text}")
    palette_desc = EPISODE_PALETTE_PRESETS.get(palette_key, EPISODE_PALETTE_PRESETS["science"])
    return (
        f"{palette_desc}. Uniform character proportions, consistent ink line weight "
        f"across all scenes. {CORE_NEGATIVE_DIRECTIVE}"
    )


def auto_card_headline(text: str, max_words: int = 8) -> str:
    """Tạo dòng chữ tiêu đề ngắn trên thẻ kem từ lời thoại phân đoạn."""
    clean = (text or "").replace("|", " ").strip()
    import re

    clean = re.sub(r"\{[^}]*\}", "", clean)
    words = [w for w in clean.split() if w]
    if not words:
        return "HBT Studio"
    first_clause = re.split(r"[.!?;:—–]", " ".join(words))[0].strip()
    clause_words = first_clause.split()
    if 2 <= len(clause_words) <= max_words:
        return first_clause
    snippet = " ".join(words[:max_words])
    return snippet + ("…" if len(words) > max_words else "")


def resolve_segment_image(
    project_dir: Path,
    image_ref: str,
    segment_order: int,
    topic: str = "science",
    title: str = "",
) -> str:
    """Tìm ảnh có sẵn trong project hoặc kho cục bộ; nếu chưa có thì vẽ ảnh minh họa cục bộ
    vào `project_dir / images/` (quản lý bộ nhớ bằng `.close()`). Trả về `images/...`.
    """
    images_dir = project_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    ref = (image_ref or "").strip()
    if ref:
        # 1. Đường dẫn tương đối trong project_dir
        cand1 = project_dir / ref
        if cand1.is_file():
            if cand1.parent == images_dir:
                return f"images/{cand1.name}"
            dest = images_dir / cand1.name
            if not dest.is_file():
                shutil.copy2(cand1, dest)
            return f"images/{dest.name}"

        # 2. Tìm theo tên file trong project_dir/images
        cand2 = images_dir / Path(ref).name
        if cand2.is_file():
            return f"images/{cand2.name}"

        # 3. Đường dẫn tuyệt đối hoặc trong workspace/library cục bộ
        cand3 = Path(ref)
        if cand3.is_file():
            dest = images_dir / cand3.name
            if not dest.is_file():
                shutil.copy2(cand3, dest)
            return f"images/{dest.name}"

        for search_dir in (
            REPO_ROOT / "library" / "images",
            REPO_ROOT / "brand",
        ):
            if search_dir.is_dir():
                cand_lib = search_dir / Path(ref).name
                if cand_lib.is_file():
                    dest = images_dir / cand_lib.name
                    if not dest.is_file():
                        shutil.copy2(cand_lib, dest)
                    return f"images/{dest.name}"

    # 4. Nếu trong project_dir/images đã có sẵn ảnh theo thứ tự thì tái sử dụng
    existing_imgs = sorted(
        f
        for f in images_dir.iterdir()
        if f.is_file()
        and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        and not f.name.startswith("cover.")
    )
    if existing_imgs and segment_order <= len(existing_imgs) and not ref:
        return f"images/{existing_imgs[segment_order - 1].name}"

    # 5. Sinh ảnh nền minh họa cục bộ 1080x1920 theo chủ đề (Offline 100%, không dùng ComfyUI)
    fallback_name = f"scene-{segment_order:02d}.png"
    fallback_path = images_dir / fallback_name
    if not fallback_path.is_file():
        top_rgb, bot_rgb = TOPIC_BG_PALETTES.get(topic, TOPIC_BG_PALETTES["science"])
        canvas = Image.new("RGB", (W, H), top_rgb)
        try:
            draw = ImageDraw.Draw(canvas)
            step = 8
            for y in range(0, H, step):
                ratio = y / max(1, H - 1)
                r = int(top_rgb[0] * (1 - ratio) + bot_rgb[0] * ratio)
                g = int(top_rgb[1] * (1 - ratio) + bot_rgb[1] * ratio)
                b = int(top_rgb[2] * (1 - ratio) + bot_rgb[2] * ratio)
                draw.rectangle((0, y, W, min(H, y + step)), fill=(r, g, b))
            # Họa tiết khung viền cổ điển nhẹ nhàng
            draw.rounded_rectangle(
                (54, 80, W - 54, H - 80),
                radius=32,
                outline=(246, 238, 222),
                width=3,
            )
            if title:
                f_sub = font("Bold", 40)
                badge = TOPIC_SERIES_LABELS.get(topic, "HBT Core").upper()
                tw = draw.textlength(badge, font=f_sub)
                draw.text(((W - tw) / 2, H - 180), badge, font=f_sub, fill=(246, 238, 222))
            canvas.save(fallback_path, format="PNG")
        finally:
            canvas.close()

    return f"images/{fallback_name}"


def sync_script_to_project(
    project: Project,
    project_dir: Path,
    script: HbtCoreScript,
) -> Project:
    """Đồng bộ kịch bản `HbtCoreScript` (V1/V2) vào `Project` (`project.json`) chuẩn của HBT.

    Nếu kịch bản có ít hơn 3 phân đoạn (trong khi model `Project` cũ yêu cầu tối thiểu 3 cảnh),
    vẫn giữ nguyên danh sách phân đoạn trong `core_script.json` và tự động điền đủ cảnh hợp lệ
    cho `project.json` để không bao giờ làm đứt gãy logic cũ.
    """
    music_topic = infer_music_topic(script.topic, script.title)
    project.title = script.title
    project.series = TOPIC_SERIES_LABELS.get(music_topic, project.series or "Hay Biết Tuốt")

    old_scene_images = [s.image for s in project.scenes]
    new_scenes: list[Scene] = []
    for idx_seg, seg in enumerate(script.segments):
        # Ưu tiên ảnh thật trong project.scenes (tránh mất ảnh sau khi Storage.load() hash tên)
        img_ref = seg.image
        if idx_seg < len(old_scene_images) and old_scene_images[idx_seg]:
            cand_old = project_dir / old_scene_images[idx_seg]
            cand_seg = project_dir / img_ref if img_ref else None
            if cand_old.is_file() and (cand_seg is None or not cand_seg.is_file()):
                img_ref = old_scene_images[idx_seg]
        rel_img = resolve_segment_image(
            project_dir,
            img_ref,
            seg.order,
            topic=music_topic,
            title=script.title,
        )
        headline = (seg.title or seg.card_text or auto_card_headline(seg.text)).strip()
        card = Card(
            y="top",
            lines=[
                CardLine(
                    text=headline[:90],
                    size="m",
                    color="primary" if seg.order == 1 else "ink",
                )
            ],
        )
        new_scenes.append(
            Scene(
                image=rel_img,
                card=card,
                labels=[],
                voice=seg.text,
                punch=bool(seg.punch or seg.sfx == "impact"),
                caption_y=None,
            )
        )

    # Đảm bảo tương thích ngược với ràng buộc MIN_SCENES=3..MAX_SCENES=12 của Project.scenes
    while len(new_scenes) < 3 and new_scenes:
        last = new_scenes[-1]
        new_scenes.append(
            last.model_copy(
                deep=True,
                update={"voice": last.voice, "punch": False},
            )
        )
    if len(new_scenes) > 12:
        new_scenes = new_scenes[:12]

    project.scenes = new_scenes
    # Lưu kèm core_script.json để giữ nguyên trạng 100% các trường order, text, image, sfx của V1/V2
    core_json_path = project_dir / "core_script.json"
    core_json_path.write_text(
        json.dumps(script.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return project


@dataclass
class CoreImageItemSpec:
    """Đặc tả tối thiểu để sinh ảnh 2D Cloudflare cho 1 cảnh HBT Core."""

    prompt: str
    fallback_context: str
    existing_rel: str = ""


@dataclass
class CoreImagesBatchResult:
    """Kết quả tổng hợp 1 đợt sinh ảnh 2D Cloudflare cho HBT Core."""

    generated: int = 0
    skipped: int = 0
    saved_images: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def generate_core_scene_images(
    items: Sequence[CoreImageItemSpec],
    *,
    project_dir: Path,
    account_id: str,
    api_token: str,
    model: str,
    seed: int,
    overwrite: bool = False,
    economy_mode: bool = False,
    fail_fast: bool = False,
    style_directive: str = "",
    initial_scene1_ref: Path | None = None,
    on_scene_progress: Callable[[str, int, int, str], None] | None = None,
    on_scene_saved: Callable[[int, str], str] | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> CoreImagesBatchResult:
    """Hàm dùng chung sinh tuần tự ảnh 2D Cloudflare Flux (giữ đồng nhất `scene1_ref`)."""
    from hbt.shared.image_gen.cloudflare_flux import CloudflareImageError, generate_scene_image

    images_dir = Path(project_dir) / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    scene1_ref: Path | None = (
        initial_scene1_ref
        if initial_scene1_ref is not None and initial_scene1_ref.is_file()
        else None
    )
    total = len(items)
    res = CoreImagesBatchResult()

    for idx, item in enumerate(items, start=1):
        if check_cancel is not None:
            check_cancel()
        rel_img = f"images/scene-{idx:02d}.png"
        dest = images_dir / f"scene-{idx:02d}.png"
        existing_rel = (item.existing_rel or "").strip()
        cand_existing = (project_dir / existing_rel) if existing_rel else None
        has_real = (
            (cand_existing is not None and cand_existing.is_file())
            if existing_rel
            else dest.is_file()
        )
        if not overwrite and has_real:
            kept_rel = (
                existing_rel
                if (existing_rel and cand_existing is not None and cand_existing.is_file())
                else rel_img
            )
            kept_path = project_dir / kept_rel
            res.skipped += 1
            res.saved_images.append(kept_rel)
            if idx == 1 and kept_path.is_file():
                scene1_ref = kept_path
            if on_scene_progress is not None:
                on_scene_progress("skip", idx, total, f"Giữ ảnh có sẵn cảnh {idx}/{total}")
            continue

        if on_scene_progress is not None:
            on_scene_progress("start", idx, total, f"Đang vẽ ảnh cảnh {idx}/{total}")

        fallback_ref = images_dir / "scene-01.png"
        ref_img = (
            (scene1_ref if scene1_ref and scene1_ref.is_file() else fallback_ref)
            if idx > 1
            else None
        )
        if ref_img is not None and not ref_img.is_file():
            ref_img = None

        try:
            generate_scene_image(
                item.prompt,
                dest,
                account_id=account_id,
                api_token=api_token,
                model=model,
                seed=seed,
                reference_image=ref_img,
                economy_mode=economy_mode,
                fallback_context=item.fallback_context,
                style_directive=style_directive,
            )
            res.generated += 1
        except CloudflareImageError as exc:
            if fail_fast:
                raise
            msg = f"Cloudflare vẽ ảnh cảnh {idx} lỗi: {exc}"
            logger.warning(msg)
            res.warnings.append(msg)
            res.saved_images.append(existing_rel)
            continue

        actual_rel = rel_img
        if on_scene_saved is not None:
            actual_rel = on_scene_saved(idx, rel_img) or rel_img
        if idx == 1:
            cand1 = project_dir / actual_rel
            if cand1.is_file():
                scene1_ref = cand1
        res.saved_images.append(actual_rel)
        if on_scene_progress is not None:
            on_scene_progress("done", idx, total, f"Đã vẽ xong cảnh {idx}/{total}")

    return res


_NUMBER_UNIT_RE = re.compile(
    r"(?i)(?<!\w)([~≈<>]?\s*\d+(?:[.,]\d+)*)\s+"
    r"(km/h|km²|m²|°c|tấn|triệu|nghìn|ngàn|tháng|phút|ngày|giây|tuổi|năm|giờ|lần|mẫu|lít|tỷ|tcn|"
    r"km|cm|mm|kg|m|g|l|%)"
    r"(?=$|[\s,.;:!?…)\]\x22”’])"
)


def _bind_number_unit_tokens(text: str) -> str:
    """Khóa cụm `số + đơn vị đo` bằng NBSP để không bị rớt dòng tách đôi số và đơn vị."""
    return _NUMBER_UNIT_RE.sub(lambda m: f"{m.group(1)}\u00a0{m.group(2)}", text)


def layout_cream_card_lines(
    text: str,
    *,
    max_text_width: int = 888,
    start_size: int = 62,
    min_size: int = 36,
    max_lines: int = 3,
) -> tuple[list[str], int]:
    """Tự động cân đối xuống dòng (khóa cụm số+đơn vị, tránh rớt lẻ 1 từ) và hạ cỡ chữ
    (tối thiểu `min_size=36px`) để tiêu đề thẻ kem tuyệt đối không tràn viền `max_text_width`."""
    clean = " ".join((text or "").split()).strip()
    if not clean:
        return [], start_size

    words = _bind_number_unit_tokens(clean).split(" ")
    scratch = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    try:
        draw = ImageDraw.Draw(scratch)

        def _measure(s: str, fnt: Any) -> float:
            return float(draw.textlength(s.replace("\u00a0", " "), font=fnt))

        def _wrap(fnt: Any) -> list[str]:
            lines: list[str] = []
            cur = ""
            for tok in words:
                cand = f"{cur} {tok}".strip()
                if _measure(cand, fnt) <= max_text_width or not cur:
                    cur = cand
                else:
                    lines.append(cur)
                    cur = tok
            if cur:
                lines.append(cur)
            # Cân đối để tránh rớt lẻ 1 từ ngắn ở dòng cuối khi tổng có 2–3 dòng
            if len(lines) >= 2 and len(lines[-1].split(" ")) == 1:
                prev_words = lines[-2].split(" ")
                if len(prev_words) >= 3:
                    cand_prev = " ".join(prev_words[:-1])
                    cand_last = f"{prev_words[-1]} {lines[-1]}"
                    if _measure(cand_last, fnt) <= max_text_width:
                        lines[-2] = cand_prev
                        lines[-1] = cand_last
            return lines

        chosen_size = min_size
        chosen_lines: list[str] = []
        for sz in range(start_size, min_size - 1, -4):
            fnt = font("ExtraBold" if sz >= 70 else "Bold", sz)
            wrapped = _wrap(fnt)
            fits_width = all(_measure(ln, fnt) <= max_text_width for ln in wrapped)
            if fits_width and len(wrapped) <= max_lines:
                chosen_size = sz
                chosen_lines = wrapped
                break
            chosen_size = sz
            chosen_lines = wrapped

        fnt_final = font("ExtraBold" if chosen_size >= 70 else "Bold", chosen_size)
        if len(chosen_lines) > max_lines:
            chosen_lines = chosen_lines[:max_lines]
        # Cắt gọn an toàn nếu một từ đơn quá dài vượt biên ngay cả ở cỡ tối thiểu 36px
        safe_lines: list[str] = []
        for ln in chosen_lines:
            cur_ln = ln.replace("\u00a0", " ")
            while cur_ln and draw.textlength(cur_ln, font=fnt_final) > max_text_width:
                cur_ln = cur_ln[:-1].rstrip()
            if cur_ln:
                safe_lines.append(cur_ln)
        return safe_lines, chosen_size
    finally:
        scratch.close()


def build_core_scene_layers_safe(
    scene_dict: dict[str, Any],
    img_src: Path,
    base_out: Path,
    card_out: Path,
    theme: dict[str, str],
    *,
    aspect_mode: AspectMode = "fill",
    watermark_png: Path | None = None,
) -> None:
    """Vẽ ảnh nền + thẻ kem + phụ đề tóm tắt bằng Pillow với quản lý bộ nhớ nghiêm ngặt:
    dùng context manager `with Image.open(...)`, gọi `.close()` cho mọi ảnh trung gian
    và gọi tường minh `gc.collect()` sau khi xử lý xong phân đoạn.
    """
    base_out.parent.mkdir(parents=True, exist_ok=True)
    card_out.parent.mkdir(parents=True, exist_ok=True)

    # 1. Cắt chuẩn 1080x1920 bằng context manager và .close()
    with Image.open(img_src) as raw_im:
        rgb_im = raw_im.convert("RGB")
        try:
            if aspect_mode == "fit":
                bg_blur = ImageOps.fit(rgb_im, (W, H), Image.LANCZOS).filter(
                    ImageFilter.GaussianBlur(radius=25)
                )
                fg_fit = ImageOps.contain(rgb_im, (W, H), Image.LANCZOS)
                try:
                    bg_blur.paste(fg_fit, ((W - fg_fit.width) // 2, (H - fg_fit.height) // 2))
                    bg_blur.save(base_out)
                finally:
                    fg_fit.close()
                    bg_blur.close()
            else:
                fitted = ImageOps.fit(rgb_im, (W, H), Image.LANCZOS)
                try:
                    fitted.save(base_out)
                finally:
                    fitted.close()
        finally:
            rgb_im.close()

    # 2. Vẽ lớp thẻ chữ giấy kem + hộp thoại lời đọc trên nền trong suốt
    lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    try:
        card = scene_dict.get("card") or {}
        lines = card.get("lines") or []
        y_raw = card.get("y", "top")
        y_pos = CARD_Y.get(y_raw, 110) if isinstance(y_raw, str) else int(y_raw)

        tmp_draw = ImageDraw.Draw(lay)
        maxw, pad = 960, 36
        max_text_w = maxw - 2 * pad
        rows: list[tuple[str, Any, tuple[int, int, int], int]] = []
        for ln in lines:
            txt = str(ln.get("text", "")).strip()
            if not txt:
                continue
            base_sz = SIZES.get(ln.get("size", "m"), 62)
            col = color_of(ln.get("color", "ink"), theme)
            wrapped, eff_sz = layout_cream_card_lines(
                txt,
                max_text_width=max_text_w,
                start_size=base_sz,
                min_size=36,
                max_lines=3,
            )
            f = font("ExtraBold" if eff_sz >= 70 else "Bold", eff_sz)
            for r_txt in wrapped:
                rows.append((r_txt, f, col, int(eff_sz * 1.28)))

        if rows:
            bw = min(
                float(maxw),
                max(tmp_draw.textlength(r[0], font=r[1]) for r in rows) + 2 * pad,
            )
            bh = sum(r[3] for r in rows) + 2 * pad - 8
            border = color_of("primary", theme)
            card_im = Image.new("RGBA", (int(bw) + 30, int(bh) + 30), (0, 0, 0, 0))
            try:
                d = ImageDraw.Draw(card_im)
                d.rounded_rectangle((12, 14, bw + 12, bh + 14), 18, fill=(0, 0, 0, 110))
                d.rounded_rectangle(
                    (0, 0, bw, bh),
                    18,
                    fill=CREAM + (255,),
                    outline=border + (255,),
                    width=5,
                )
                yy = pad - 6
                for r_txt, f, col, lh in rows:
                    d.text(((bw - d.textlength(r_txt, font=f)) / 2, yy), r_txt, font=f, fill=col)
                    yy += lh
                lay.alpha_composite(card_im, (int((W - card_im.width) / 2), int(y_pos)))
            finally:
                card_im.close()

        if watermark_png is not None and watermark_png.is_file():
            try:
                with Image.open(watermark_png) as wm_raw:
                    wm_im = wm_raw.convert("RGBA")
                    if wm_im.size != (W, H):
                        wm_resized = wm_im.resize((W, H), Image.Resampling.LANCZOS)
                        wm_im.close()
                        wm_im = wm_resized
                    lay.alpha_composite(wm_im)
                    wm_im.close()
            except Exception:
                pass

        lay.save(card_out)
    finally:
        lay.close()
        gc.collect()


DEFAULT_CORE_FPS = 60
KEN_BURNS_MODES: tuple[str, ...] = ("zoom_in", "zoom_out", "pan_right", "pan_left")
EXPLAIN_KEN_BURNS_MODES: tuple[str, ...] = ("pan_right", "zoom_out", "pan_left")
XFADE_TRANSITIONS: tuple[str, ...] = ("fade", "smoothleft", "smoothright", "dissolve")
XFADE_DURATION_S = 0.45

_SCENE_ROLE_TWIST_CUES: tuple[str, ...] = (
    "nhưng khoan",
    "sự thật",
    "bất ngờ",
    "ngờ đâu",
    "thực chất",
    "ít ai ngờ",
    "bí mật",
)


def infer_core_scene_role(seg: HbtCoreSegment, idx1: int, total_segs: int) -> str:
    """Suy ra vai trò cảnh (`hook` | `punch` | `explain` | `cta`) để điều phối nhịp Micro-Zoom."""
    if idx1 <= 1:
        return "hook"
    sfx_low = (seg.sfx or "").strip().lower()
    stk_low = (seg.sticker or "").strip().lower()
    txt_low = (seg.text or "").strip().lower()
    if (
        bool(seg.punch)
        or sfx_low == "impact"
        or stk_low in ("shock", "warning")
        or any(cue in txt_low for cue in _SCENE_ROLE_TWIST_CUES)
    ):
        return "punch"
    if total_segs >= 2 and idx1 >= total_segs:
        return "cta"
    return "explain"


def build_ken_burns_filter(
    segment_index1: int,
    n_frames: int,
    *,
    width: int = 1080,
    height: int = 1920,
    fps: int = DEFAULT_CORE_FPS,
    punch: bool = False,
    scene_role: str | None = None,
) -> tuple[str, str]:
    """Tạo bộ lọc `zoompan` 60fps với đường cong Cosine Ease-In-Out (`0.5 - 0.5*cos(PI*p)`).

    Khi truyền `scene_role` (`hook`/`punch`/`explain`/`cta`), áp nhịp Micro-Zoom theo vai trò cảnh.
    """
    n = max(1, int(n_frames))
    denom = max(1, n - 1)
    ease = f"(0.5-0.5*cos(PI*on/{denom}))"
    role = (scene_role or "").strip().lower()

    if role in ("hook", "punch", "twist"):
        mode = "micro_zoom_hook" if role == "hook" else "micro_zoom_punch"
        z_expr = f"1.00+0.06*{ease}"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif role in ("cta", "outro"):
        mode = "calm_cta"
        z_expr = f"1.00+0.02*{ease}"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif role == "explain":
        mode = EXPLAIN_KEN_BURNS_MODES[(max(1, segment_index1) - 1) % len(EXPLAIN_KEN_BURNS_MODES)]
        if mode == "zoom_out":
            z_expr = f"1.05-0.05*{ease}"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        elif mode == "pan_right":
            z_expr = "1.05"
            x_expr = f"iw/2-(iw/zoom/2)+(iw-iw/zoom)*({ease}-0.5)"
            y_expr = "ih/2-(ih/zoom/2)"
        else:
            z_expr = "1.05"
            x_expr = f"iw/2-(iw/zoom/2)+(iw-iw/zoom)*(0.5-{ease})"
            y_expr = "ih/2-(ih/zoom/2)"
    elif punch:
        mode = "punch"
        z_expr = f"1.10-0.07*{ease}"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    else:
        mode = KEN_BURNS_MODES[(max(1, segment_index1) - 1) % len(KEN_BURNS_MODES)]
        if mode == "zoom_in":
            z_expr = f"1.00+0.07*{ease}"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        elif mode == "zoom_out":
            z_expr = f"1.07-0.07*{ease}"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        elif mode == "pan_right":
            z_expr = "1.06"
            x_expr = f"iw/2-(iw/zoom/2)+(iw-iw/zoom)*({ease}-0.5)"
            y_expr = "ih/2-(ih/zoom/2)"
        else:
            z_expr = "1.06"
            x_expr = f"iw/2-(iw/zoom/2)+(iw-iw/zoom)*(0.5-{ease})"
            y_expr = "ih/2-(ih/zoom/2)"

    zp = f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={n}:s={width}x{height}:fps={fps}"
    return mode, zp


def build_xfade_filter(
    clip_durations_s: list[float],
    *,
    transition_s: float = XFADE_DURATION_S,
    fps: int = DEFAULT_CORE_FPS,
) -> tuple[str, str, float]:
    """Nối danh sách clip bằng `xfade` mượt luân phiên (`fade`, `smoothleft`, `smoothright`,
    `dissolve`, mặc định `0.45s` ở `60fps`, đồng bộ `format=yuv420p,settb=AVTB`).

    Trả về `(filter_complex, out_label, total_duration_s)`.
    """
    if not clip_durations_s:
        raise ValueError("Cần ít nhất 1 clip để nối xfade")
    if len(clip_durations_s) == 1:
        return (
            f"[0:v]fps={fps},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[vbody]",
            "[vbody]",
            float(clip_durations_s[0]),
        )

    parts: list[str] = [
        f"[{i}:v]fps={fps},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[c{i}]"
        for i in range(len(clip_durations_s))
    ]
    cur_label = "[c0]"
    acc_dur = float(clip_durations_s[0])
    for idx in range(1, len(clip_durations_s)):
        tr = XFADE_TRANSITIONS[(idx - 1) % len(XFADE_TRANSITIONS)]
        eff_t = min(transition_s, max(0.05, clip_durations_s[idx] * 0.4), max(0.05, acc_dur * 0.4))
        offset = max(0.0, acc_dur - eff_t)
        next_label = "[vbody]" if idx == len(clip_durations_s) - 1 else f"[xf{idx}]"
        parts.append(
            f"{cur_label}[c{idx}]xfade=transition={tr}:duration={eff_t:.3f}"
            f":offset={offset:.3f}{next_label}"
        )
        acc_dur = offset + float(clip_durations_s[idx])
        cur_label = next_label
    return ";".join(parts), "[vbody]", round(acc_dur, 4)


def compute_scene_timeline(
    timings: list[SegmentVoiceTiming],
    total_duration_s: float,
    *,
    transition_s: float = XFADE_DURATION_S,
) -> tuple[list[float], list[float], float]:
    """Tính mốc bắt đầu (`scene_starts`) và độ dài từng clip (`clip_durations`) trên trục video
    thực tế đã trừ `xfade`, bảo đảm giọng đọc và hình ảnh khớp từng mili-giây không bị trôi."""
    n = len(timings)
    if n == 0:
        return [], [], 0.0
    xfade_d = transition_s if n > 1 else 0.0
    clip_durations: list[float] = []
    for idx, timing in enumerate(timings, start=1):
        slot_start = 0.0 if idx == 1 else float(timing.start_s)
        slot_end = float(timings[idx].start_s) if idx < n else float(total_duration_s)
        dur = max(0.8, round((slot_end - slot_start) + (xfade_d if idx < n else 0.0), 3))
        clip_durations.append(dur)

    scene_starts: list[float] = [0.0]
    acc_dur = clip_durations[0]
    for idx in range(1, n):
        eff_t = min(xfade_d, max(0.05, clip_durations[idx] * 0.4), max(0.05, acc_dur * 0.4))
        offset = max(0.0, acc_dur - eff_t)
        scene_starts.append(round(offset, 4))
        acc_dur = offset + clip_durations[idx]
    return scene_starts, clip_durations, round(acc_dur, 4)


def token_spoken_weight(tok: Any) -> float:
    """Trọng số âm tiết khi fallback không có Whisper: cộng đúng số âm tiết cho số (`2014`,
    `777`), mã lẫn chữ-số (`MH370`) và chữ viết tắt in hoa (`ACARS`, `NASA`)."""
    import re

    base = max(0.2, float(weight(tok)))
    if isinstance(tok, dict):
        syl = tok.get("syl") or []
        if isinstance(syl, list) and len(syl) > 1:
            return base
        raw = str(tok.get("disp") or "").strip()
    else:
        raw = str(getattr(tok, "disp", "") or getattr(tok, "display", "") or "").strip()
    core = re.sub(r"[^\w]", "", raw)
    if not core:
        return base

    # Nếu tác giả đã ghi chú cách đọc rõ nhiều từ (vd 2014{hai nghìn không trăm mười bốn})
    if len(raw.split()) > 1:
        return max(base, float(len(raw.split())))

    # Mã lẫn chữ và số (vd MH370, B777, F16) -> mỗi chữ cái & chữ số thường đọc thành 1 âm tiết
    if any(ch.isdigit() for ch in core) and any(ch.isalpha() for ch in core):
        return max(base, float(len(core)))

    # Chuỗi toàn chữ số (vd 2014 -> ~4.5 âm tiết, 777 -> 3.5 âm tiết, 370 -> 3.5 âm tiết)
    if core.isdigit():
        digits = len(core)
        if digits >= 4:
            return max(base, float(digits) + 0.5)
        if digits == 3:
            return max(base, 3.5)
        if digits == 2:
            return max(base, 2.0)
        return max(base, 1.0)

    # Từ viết tắt tiếng Anh toàn chữ hoa dài 2–6 ký tự (vd ACARS, FBI, UFO, radar)
    if core.isupper() and core.isascii() and 2 <= len(core) <= 6:
        return max(base, float(len(core)))

    return base


def _parse_core_voice_tokens(raw_text: str) -> list[dict[str, Any]]:
    """Tách token hiển thị gốc cho Karaoke, gắn âm tiết phát âm Việt hóa ngoài vùng `{...}`."""
    tokens = parse_voice(raw_text)
    if not tokens:
        return tokens
    raw_items = [r for r in RAW_TOKEN_RE.findall(raw_text) if r != "|"]
    if len(raw_items) != len(tokens):
        return tokens

    def _enrich_run(run_indices: list[int]) -> None:
        if not run_indices:
            return
        plain_str = " ".join(tokens[i]["disp"] for i in run_indices)
        pr = analyze_pronunciation(plain_str)
        if len(pr.display_tokens) == len(run_indices):
            for idx_tok, (lo, hi) in zip(run_indices, pr.token_map, strict=True):
                syl = [norm(s) for s in pr.spoken_syllables[lo:hi] if norm(s)]
                if syl:
                    tokens[idx_tok]["syl"] = syl
            return
        for idx_tok in run_indices:
            pr_one = analyze_pronunciation(tokens[idx_tok]["disp"])
            syl = [norm(s) for s in pr_one.spoken_syllables if norm(s)]
            if syl:
                tokens[idx_tok]["syl"] = syl

    plain_run: list[int] = []
    for idx_tok, raw_item in enumerate(raw_items):
        if TOKEN_RE.match(raw_item):
            _enrich_run(plain_run)
            plain_run.clear()
        else:
            plain_run.append(idx_tok)
    _enrich_run(plain_run)
    return tokens


def _align_core_karaoke_phrases(
    segments: list[HbtCoreSegment],
    timings: list[SegmentVoiceTiming],
    *,
    voice_full_wav: Path | None = None,
    scene_starts: list[float] | None = None,
    cache_dir: Path | None = None,
    whisper_cfg: WhisperConfig | None = None,
    log: Callable[[str], None] | None = None,
) -> tuple[list[captions.Phrase], str]:
    """Căn cụm Karaoke từ Whisper (kèm cache) hoặc fallback RMS+âm tiết, trả `(phrases, source)`."""
    all_tokens: list[Any] = []
    all_scenes: list[int] = []
    per_scene_tokens: list[tuple[int, SegmentVoiceTiming, list[Any]]] = []

    for seg_idx, (seg, timing) in enumerate(zip(segments, timings, strict=False)):
        toks = _parse_core_voice_tokens(seg.text or "")
        if not toks:
            continue
        all_tokens.extend(toks)
        all_scenes.extend([seg_idx] * len(toks))
        per_scene_tokens.append((seg_idx, timing, toks))

    if not all_tokens:
        return [], "none"

    if voice_full_wav is not None and voice_full_wav.is_file() and whisper_cfg is not None:
        timing_file = (cache_dir / "timing.json") if cache_dir is not None else None
        script_sig = "|".join(s.text or "" for s in segments)
        cache_key = cache.digest("core_whisper_v2", voice_full_wav, script_sig, whisper_cfg.model)
        if timing_file is not None and cache.is_fresh(timing_file, cache_key):
            try:
                cached = json.loads(timing_file.read_text(encoding="utf-8"))
                raw_times = cached.get("times") if isinstance(cached, dict) else None
                if isinstance(raw_times, list) and len(raw_times) == len(all_tokens):
                    times_loaded = [(float(a), float(b)) for a, b in raw_times]
                    src = str(cached.get("aligner") or "whisper_cache")
                    return captions.build_phrases(all_tokens, times_loaded, all_scenes), src
            except Exception:
                pass
        try:
            aligned = whisper_alignment(
                all_tokens,
                all_scenes,
                voice_full_wav,
                whisper_cfg,
                log or (lambda _m: None),
            )
            if len(aligned.times) == len(all_tokens):
                src = str(aligned.aligner or "whisper")
                if timing_file is not None:
                    timing_file.parent.mkdir(parents=True, exist_ok=True)
                    timing_file.write_text(
                        json.dumps(
                            {
                                "aligner": src,
                                "info": aligned.info,
                                "times": [[round(a, 4), round(b, 4)] for a, b in aligned.times],
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    cache.mark(timing_file, cache_key)
                return captions.build_phrases(all_tokens, aligned.times, all_scenes), src
        except (WhisperFailed, RuntimeError, ImportError, OSError) as exc:
            logger.info("Whisper chưa chạy được cho HBT Core (%s), dùng fallback RMS+âm tiết", exc)

    lead_pad_s = LEAD_PAD_US / 1_000_000
    all_times: list[tuple[float, float]] = []
    for seg_idx, timing, toks in per_scene_tokens:
        if scene_starts is not None and seg_idx < len(scene_starts):
            base_start = float(scene_starts[seg_idx]) + (lead_pad_s if seg_idx == 0 else 0.0)
        else:
            base_start = float(timing.start_s)

        wav_p = Path(timing.wav_path) if timing.wav_path else None
        if wav_p is not None and wav_p.is_file():
            speech_lo, speech_hi = trim_wav_speech_bounds(wav_p)
            start_s = base_start + speech_lo
            end_s = max(start_s + 0.2, base_start + speech_hi)
        else:
            start_s = base_start
            end_s = max(start_s + 0.2, base_start + float(timing.duration_s))

        span = end_s - start_s
        weights = [token_spoken_weight(tok) for tok in toks]
        total_w = sum(weights) or 1.0
        cursor = start_s
        for w in weights:
            dur = span * (w / total_w)
            t_hi = min(end_s, cursor + dur)
            all_times.append((round(cursor, 4), round(max(cursor + 0.02, t_hi), 4)))
            cursor = t_hi

    return captions.build_phrases(all_tokens, all_times, all_scenes), "rms_syllable"


def build_core_karaoke_phrases(
    segments: list[HbtCoreSegment],
    timings: list[SegmentVoiceTiming],
    *,
    voice_full_wav: Path | None = None,
    scene_starts: list[float] | None = None,
    cache_dir: Path | None = None,
    whisper_cfg: WhisperConfig | None = None,
    log: Callable[[str], None] | None = None,
) -> list[captions.Phrase]:
    """Tách lời thoại thành cụm Karaoke ngắn 4-7 từ (Whisper ưu tiên hoặc fallback RMS+âm tiết)."""
    phrases, _ = _align_core_karaoke_phrases(
        segments,
        timings,
        voice_full_wav=voice_full_wav,
        scene_starts=scene_starts,
        cache_dir=cache_dir,
        whisper_cfg=whisper_cfg,
        log=log,
    )
    return phrases


def _write_segment_caption_ffconcat(
    cap_timeline: Sequence[tuple[Path, float]],
    seg_start: float,
    seg_dur: float,
    out_path: Path,
) -> Path | None:
    """Cắt đoạn timeline PNG Karaoke toàn cục `[seg_start, seg_start + seg_dur]` cho 1 segment."""
    if not cap_timeline or seg_dur <= 0.01:
        return None
    seg_end = seg_start + seg_dur
    cur = 0.0
    sub: list[tuple[Path, float]] = []
    for png, dur in cap_timeline:
        nxt = cur + dur
        ov_lo = max(cur, seg_start)
        ov_hi = min(nxt, seg_end)
        if ov_hi - ov_lo > 1e-4:
            sub.append((png, ov_hi - ov_lo))
        cur = nxt
        if cur >= seg_end:
            break
    if not sub:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    captions.write_ffconcat(sub, out_path)
    return out_path


def render_core_segment_clip(
    base_png: Path,
    card_png: Path,
    duration_s: float,
    segment_index1: int,
    out_mp4: Path,
    *,
    fps: int = DEFAULT_CORE_FPS,
    width: int = 1080,
    height: int = 1920,
    punch: bool = False,
    scene_role: str | None = None,
    aspect_mode: AspectMode = "fill",
    caption_concat: Path | None = None,
    fade_in_s: float = 0.0,
    fade_out_s: float = 0.0,
) -> Path:
    """Dựng video clip 60fps 1-pass chuẩn `width x height` (không upscale 4x, hỗ trợ phụ đề)."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.8, round(duration_s, 6))
    n_frames = max(1, int(round(dur * fps)))

    _, zp_filter = build_ken_burns_filter(
        segment_index1,
        n_frames,
        width=width,
        height=height,
        fps=fps,
        punch=punch,
        scene_role=scene_role,
    )
    aspect_fc = build_aspect_filter(
        aspect_mode,
        width=width,
        height=height,
        input_label="0:v",
        output_label="bg_norm",
    )
    card_loop_dur = min(dur, 0.45)
    scale_ov = f"scale={width}:{height}," if (width != W or height != H) else ""
    inputs: list[str | Path] = [
        "-i",
        base_png,
        "-framerate",
        str(fps),
        "-loop",
        "1",
        "-t",
        f"{card_loop_dur:.3f}",
        "-i",
        card_png,
    ]
    super_w, super_h = int(width) * 2, int(height) * 2
    fc_parts = [
        aspect_fc,
        f"[bg_norm]scale={super_w}:{super_h}:flags=lanczos,{zp_filter},format=yuv420p[bg]",
        f"[1:v]{scale_ov}format=rgba,fade=t=in:st=0.10:d=0.30:alpha=1[card]",
        "[bg][card]overlay=0:0:eof_action=repeat:shortest=0:format=yuv420[vc]",
    ]
    cur_v = "[vc]"
    if caption_concat is not None and caption_concat.is_file():
        inputs.extend(["-f", "concat", "-safe", "0", "-i", caption_concat])
        cap_in = "[2:v]"
        if scale_ov:
            fc_parts.append(f"[2:v]{scale_ov}format=rgba[cap]")
            cap_in = "[cap]"
        fc_parts.append(
            f"{cur_v}{cap_in}overlay=0:0:eof_action=pass:repeatlast=1:format=yuv420[vcap]"
        )
        cur_v = "[vcap]"

    fade_filters: list[str] = []
    if fade_in_s > 0.02:
        fade_filters.append(f"fade=t=in:st=0:d={fade_in_s:.3f}")
    if fade_out_s > 0.02 and dur > fade_out_s + 0.1:
        fade_st = max(0.0, dur - fade_out_s)
        fade_filters.append(f"fade=t=out:st={fade_st:.3f}:d={fade_out_s:.3f}")
    fade_chain = (",".join(fade_filters) + ",") if fade_filters else ""
    fc_parts.append(f"{cur_v}{fade_chain}setsar=1,settb=1/15360[v]")
    fc = ";".join(fc_parts)

    tmp_mp4 = out_mp4.with_name(out_mp4.stem + ".tmp.mp4")
    # KHÔNG dùng `-loop 1` cho `base_png` vì `zoompan` sẽ reset `on=0` mỗi frame làm ảnh đứng im.
    run_ffmpeg(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-filter_complex_threads",
            "2",
            *inputs,
            "-filter_complex",
            fc,
            "-map",
            "[v]",
            "-frames:v",
            str(n_frames),
            "-r",
            str(fps),
            *FFMPEG_ENCODE_CLAMP,
            "-profile:v",
            "high",
            "-level",
            "4.1",
            "-pix_fmt",
            "yuv420p",
            "-video_track_timescale",
            "15360",
            "-x264-params",
            "threads=2:lookahead_threads=1:sync-lookahead=0:rc-lookahead=10",
            "-an",
            tmp_mp4,
        ]
    )
    cache.publish_atomic(tmp_mp4, out_mp4)
    gc.collect()
    return out_mp4


def mix_core_audio_track(
    voice_wav: Path,
    bgm_wav: Path | None,
    sfx_events: list[tuple[Path, int]],
    total_duration_s: float,
    out_wav: Path,
    *,
    punch_duck_windows: list[tuple[float, float]] | None = None,
    sfx_volumes: list[float] | None = None,
) -> Path:
    """Ủy quyền sang `hbt.shared.audio_mix` (48kHz, BGM -27 LUFS + ducking, 2-pass -14 LUFS)."""
    mix_voice_with_bgm_ducking(
        voice_wav,
        bgm_wav,
        out_wav,
        total_duration=total_duration_s,
        sfx_events=sfx_events,
        sfx_volumes=sfx_volumes,
        punch_duck_windows=punch_duck_windows,
        highpass_hz=70,
        normalize_voice_lufs=-14.0,
        bgm_prenorm_lufs=None,
    )
    return out_wav


def render_hbt_core_auto(
    project_dir: Path,
    script: HbtCoreScript,
    *,
    voice_provider: VoiceProvider | None = None,
    voice_id: str | None = None,
    library_dir: Path | None = None,
    brand_dir: Path | None = None,
    fps: int = DEFAULT_CORE_FPS,
    preview: bool = False,
    aspect_mode: AspectMode = "fill",
    thumbnail_preset: str | None = None,
    job_id: str | None = None,
    progress: Callable[..., None] | None = None,
    cancel_token: cancel.CancelToken | None = None,
) -> CoreRenderResult:
    """Thực thi toàn bộ chuỗi tự động HBT Core (dùng chung cho V1 & V2):
    Sinh giọng VieNeu-TTS -> BGM acrossfade=d=2.0 -> Chèn SFX -> Render FFmpeg kẹp luồng.
    """
    with cancel.use_token(cancel_token):
        return _render_hbt_core_auto_impl(
            project_dir=project_dir,
            script=script,
            voice_provider=voice_provider,
            voice_id=voice_id,
            library_dir=library_dir,
            brand_dir=brand_dir,
            fps=fps,
            preview=preview,
            aspect_mode=aspect_mode,
            thumbnail_preset=thumbnail_preset,
            job_id=job_id,
            progress=progress,
        )


def _render_hbt_core_auto_impl(
    *,
    project_dir: Path,
    script: HbtCoreScript,
    voice_provider: VoiceProvider | None,
    voice_id: str | None,
    library_dir: Path | None,
    brand_dir: Path | None,
    fps: int,
    preview: bool,
    aspect_mode: AspectMode,
    thumbnail_preset: str | None,
    job_id: str | None,
    progress: Callable[..., None] | None,
) -> CoreRenderResult:
    t0 = time.time()
    project_dir = Path(project_dir).resolve()
    settings = load_settings()
    lib_dir = Path(library_dir or settings.library_dir).resolve()
    _ = brand_dir or BRAND_DIR

    jid = job_id or time.strftime("%Y%m%d-%H%M%S")
    job_dir = project_dir / "renders" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    build_dir = project_dir / "build" / "core"
    build_dir.mkdir(parents=True, exist_ok=True)

    log_path = job_dir / "log.txt"
    warnings: list[str] = []

    emitter = SSEProgressEmitter(progress)

    def emit(pct: float, step: str, message: str, **extra: Any) -> None:
        cancel.check_current()
        line = f"[{time.time() - t0:6.1f}s] [{step}] {message}"
        with log_path.open("a", encoding="utf-8") as lf:
            lf.write(line + "\n")
        emitter.emit(pct, step, message, **extra)

    # 1. Đồng bộ script vào project.json (tự vẽ Cloudflare AI cho cảnh chưa có ảnh nếu có key)
    emit(2.0, "init", f"Khởi tạo kịch bản '{script.title}' (chủ đề: {script.topic})")
    pj_path = project_dir / "project.json"
    if pj_path.is_file():
        project = Project.model_validate(json.loads(pj_path.read_text(encoding="utf-8")))
    else:
        project = Project(
            slug=project_dir.name, title=script.title, scenes=[Scene() for _ in range(3)]
        )

    # Tự vẽ ảnh 2D Cloudflare cho các cảnh chưa có ảnh thật
    if DEFAULT_AUTO_GENERATE_IMAGES:
        from hbt.app_settings import resolve_cloudflare_config
        from hbt.shared.image_gen.cloudflare_flux import derive_project_seed

        cf_acc, cf_tok, cf_model = resolve_cloudflare_config(settings.workspace_dir)
        if cf_acc and cf_tok:
            img_specs: list[CoreImageItemSpec] = []
            for idx_s, seg in enumerate(script.segments, start=1):
                existing_rel = (
                    project.scenes[idx_s - 1].image if idx_s - 1 < len(project.scenes) else ""
                ) or seg.image
                img_specs.append(
                    CoreImageItemSpec(
                        prompt=seg.image_prompt or "",
                        fallback_context=f"{seg.title or ''}. {seg.text}".strip(". "),
                        existing_rel=existing_rel or "",
                    )
                )

            def _on_img_prog(state: str, idx_s: int, total_s: int, _msg: str) -> None:
                if state == "start":
                    emit(
                        round(2.0 + (idx_s / max(1, total_s)) * 3.0, 1),
                        "images",
                        f"Tự vẽ ảnh 2D Cloudflare cảnh {idx_s}/{total_s}",
                    )

            img_res = generate_core_scene_images(
                img_specs,
                project_dir=project_dir,
                account_id=cf_acc,
                api_token=cf_tok,
                model=cf_model,
                seed=derive_project_seed(project.slug),
                fail_fast=False,
                style_directive=build_episode_style_directive(script.topic, script.title),
                on_scene_progress=_on_img_prog,
            )
            warnings.extend(img_res.warnings)
            for seg, saved_rel in zip(script.segments, img_res.saved_images, strict=False):
                if saved_rel:
                    seg.image = saved_rel

    project = sync_script_to_project(project, project_dir, script)

    # Nếu chưa có voice_provider truyền vào, tự nạp VieNeuProvider cục bộ nếu khả dụng
    active_voice_provider = voice_provider
    if active_voice_provider is None:
        try:
            from hbt.shared.tts import VieNeuProvider

            cache_file = settings.workspace_dir / "cache" / "vieneu_voices.json"
            cand_vp = VieNeuProvider(settings.models_dir, cache_file=cache_file)
            if cand_vp.status().ok:
                active_voice_provider = cand_vp
        except Exception:
            active_voice_provider = None

    if active_voice_provider is None or not getattr(active_voice_provider.status(), "ok", False):
        note = (
            getattr(active_voice_provider.status(), "note", "")
            if active_voice_provider is not None
            else "Chưa cài đặt .venv-tts"
        )
        warn_msg = f"VieNeu-TTS chưa sẵn sàng ({note}), đang dùng âm thanh dự phòng."
        logger.warning(warn_msg)
        warnings.append(warn_msg)

    # 2. Sinh giọng VieNeu-TTS từng phân đoạn + bắn SSE {step: "voice", current, total, percent}
    def on_voice_sse(ev: dict[str, Any]) -> None:
        v_pct = float(ev.get("percent", 0))
        overall_pct = round(5.0 + v_pct * 0.30, 1)
        emit(
            overall_pct,
            "voice",
            str(ev.get("message", "Đang sinh giọng VieNeu-TTS")),
            current=ev.get("current", 0),
            total=ev.get("total", 0),
            percent=ev.get("percent", 0),
        )

    voice_wav, timings = synthesize_core_segments(
        script.segments,
        project_dir,
        voice_provider=active_voice_provider,
        voice_id=voice_id,
        on_sse_event=on_voice_sse,
    )
    sync_wavs_to_audio_folder(
        [(t.order, Path(t.wav_path)) for t in timings],
        project_dir,
    )
    timings = tighten_core_voice_timings(timings, build_dir / "voice_trimmed")
    project.voice = Voice(file="voice.wav")

    # Lưu bảng mốc thời gian micro-giây của các segment (sau khi siết khoảng lặng chết)
    timings_path = build_dir / "segment_timings.json"
    timings_path.write_text(
        json.dumps([t.model_dump(mode="json") for t in timings], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    width, height = (540, 960) if preview else (1080, 1920)
    out_fps = 30 if preview else (fps or DEFAULT_CORE_FPS)
    total_duration_s = (
        max(2.0, timings[-1].end_s + 1.0)
        if timings
        else max(2.0, float(media_duration(voice_wav) or 0.0))
    )
    total_segs = len(script.segments)
    _, raw_seg_durs, _ = compute_scene_timeline(
        timings,
        total_duration_s,
        transition_s=0.0,
    )
    # Khóa thời lượng từng phân đoạn về bội nguyên frame để ghép concat 0 ms lệch khung
    min_seg_frames = max(1, int(round(0.8 * out_fps)))
    segment_durations: list[float] = []
    scene_starts: list[float] = []
    acc_frames = 0
    for d in raw_seg_durs:
        n_fr = max(min_seg_frames, int(round(d * out_fps)))
        scene_starts.append(round(acc_frames / out_fps, 6))
        segment_durations.append(round(n_fr / out_fps, 6))
        acc_frames += n_fr
    total_body_dur = round(acc_frames / out_fps, 6)

    # Ghép lại trục giọng chuẩn khớp từng mili-giây với `scene_starts` concat
    voice_full_wav = build_core_voice_full_wav(
        timings,
        scene_starts,
        total_body_dur,
        build_dir / "core_voice_full.wav",
    )

    # 3. Nhạc nền BGM thông minh (theo topic + FreshnessMemory + acrossfade=d=2.0)
    music_topic = infer_music_topic(script.topic, script.title)
    emit(38.0, "bgm", f"Chọn nhạc nền BGM theo chủ đề '{music_topic}' (acrossfade=d=2.0)")
    bgm_playlist = build_topic_bgm_playlist(
        lib_dir,
        total_body_dur,
        topic=music_topic,
        seed=project.slug,
        workspace_dir=settings.workspace_dir,
        record_usage=True,
    )
    bgm_wav: Path | None = None
    bgm_names: list[str] = [p.name for p in bgm_playlist] if bgm_playlist else []
    existing_bgm = [p for p in bgm_playlist if p.is_file()]
    if existing_bgm:
        bgm_out = build_dir / "bgm_acrossfade.wav"
        try:
            bgm_wav = render_smart_bgm_wav(existing_bgm, total_body_dur, bgm_out)
            if bgm_wav and bgm_wav.is_file():
                shutil.copy2(bgm_wav, project_dir / "music.wav")
                project.music = Music(file="music.wav", credit=", ".join(dict.fromkeys(bgm_names)))
        except Exception as exc:
            logger.warning("Không nối được nhạc nền BGM: %s", exc)
            warnings.append(f"Bỏ qua BGM do lỗi FFmpeg: {exc}")

    # 4. Quét & chuẩn bị SFX chuyển nhịp / punch từ library/sfx/ + cầu nối âm thanh êm + ducking
    emit(45.0, "sfx", "Quét thư viện library/sfx/ và chèn hiệu ứng âm thanh chuyển cảnh")
    scene_roles = [
        infer_core_scene_role(seg, i, total_segs) for i, seg in enumerate(script.segments, start=1)
    ]
    sfx_events: list[tuple[Path, int]] = []
    sfx_volumes: list[float] = []
    sfx_used: list[str] = []
    soft_transition_cues: list[dict[str, Any]] = []
    occupied_sfx_indices: set[int] = set()
    sfx_cache_dir = build_dir / "sfx"
    sfx_cache_dir.mkdir(parents=True, exist_ok=True)

    for idx, (seg, timing) in enumerate(zip(script.segments, timings, strict=False)):
        raw_sfx = (seg.sfx or "").strip().lower()
        is_punch = bool(seg.punch or raw_sfx == "impact")
        explicit_sfx = (
            is_punch
            or (raw_sfx not in ("", "none", "off", "whoosh"))
            or (idx == 0 and raw_sfx == "whoosh")
        )
        if not explicit_sfx:
            continue
        sfx_req = "impact" if (seg.punch and raw_sfx in ("", "whoosh")) else raw_sfx
        sfx_src = resolve_sfx_file(lib_dir, sfx_req, index=idx)
        if sfx_src is not None:
            if sfx_src.is_file():
                prepped_sfx = sfx_cache_dir / f"sfx_{idx + 1:02d}_{sfx_src.stem}.wav"
                if not prepped_sfx.is_file():
                    try:
                        prepare_core_sfx_clip(sfx_src, prepped_sfx)
                    except Exception as exc:
                        logger.warning("Không chuẩn bị được SFX %s: %s", sfx_src.name, exc)
                        continue
                anchor_s = scene_starts[idx] if idx < len(scene_starts) else timing.start_s
                delay_ms = int(round(max(0.0, anchor_s) * 1000.0))
                sfx_events.append((prepped_sfx, delay_ms))
                sfx_volumes.append(0.40 if is_punch else 0.32)
                occupied_sfx_indices.add(idx)
            sfx_used.append(sfx_src.name)

    for cue in plan_soft_transition_cues(
        script.segments,
        scene_starts,
        scene_roles,
        lib_dir,
        punch_or_sfx_indices=occupied_sfx_indices,
    ):
        cue_src: Path = cue["sfx_file"]
        cue_idx = int(cue["scene_index"])
        prepped_soft = sfx_cache_dir / f"soft_{cue_idx + 1:02d}_{cue_src.stem}.wav"
        if not prepped_soft.is_file():
            try:
                prepare_core_sfx_clip(cue_src, prepped_soft, max_dur_s=float(cue["max_dur_s"]))
            except Exception as exc:
                logger.warning("Không chuẩn bị được soft transition %s: %s", cue_src.name, exc)
                continue
        sfx_events.append((prepped_soft, int(cue["delay_ms"])))
        sfx_volumes.append(float(cue["volume"]))
        sfx_used.append(cue_src.name)
        soft_transition_cues.append(
            {
                "scene_order": int(cue["scene_order"]),
                "role": str(cue["role"]),
                "delay_ms": int(cue["delay_ms"]),
                "volume": float(cue["volume"]),
                "file": cue_src.name,
            }
        )

    punch_duck_windows = compute_punch_duck_windows(script.segments, scene_starts)

    # 5. Căn chữ Karaoke trước + dựng mỗi phân đoạn 1-pass (1080x1920 @ out_fps, kẹp CPU/RAM)
    theme_dict = project.theme.model_dump()
    segment_clips: list[Path] = []

    from hbt.app_settings import AppSettingsStore
    from hbt.shared.pipeline.watermark import render_watermark_png

    app_cfg = AppSettingsStore(settings.workspace_dir, settings.default_fps).load()
    emit(48.0, "captions", "Căn phụ đề Karaoke theo giọng đọc (Whisper / RMS)")
    whisper_cfg: WhisperConfig | None = None
    if DEFAULT_AUTO_WHISPER_KARAOKE:
        whisper_cfg = WhisperConfig(
            model=_whisper.effective_model(app_cfg.whisper_model, settings.whisper_model),
            device=settings.whisper_device,
            timeout=app_cfg.whisper_timeout_seconds or _whisper.DEFAULT_TIMEOUT,
            models_dir=settings.models_dir,
        )
    phrases, alignment_source = _align_core_karaoke_phrases(
        script.segments,
        timings,
        voice_full_wav=voice_full_wav,
        scene_starts=scene_starts,
        cache_dir=build_dir,
        whisper_cfg=whisper_cfg,
        log=lambda m: emit(49.0, "captions", m),
    )
    cap_timeline: list[tuple[Path, float]] = []
    srt_path: Path | None = None
    if phrases:
        cap_dir = build_dir / "captions"
        if cap_dir.is_dir():
            shutil.rmtree(cap_dir, ignore_errors=True)
        cap_timeline = captions.render_states(
            phrases,
            [captions.DEFAULT_Y] * max(1, total_segs),
            cap_dir,
            total_body_dur,
        )
        srt_path = job_dir / "captions.srt"
        captions.write_srt(phrases, srt_path)

    wm_cfg = app_cfg.watermark
    wm_png: Path | None = None
    if wm_cfg.enabled:
        wm_png = build_dir / "watermark_1080.png"
        render_watermark_png(
            wm_png,
            wm_cfg,
            width=W,
            height=H,
            brand_dir=brand_dir or BRAND_DIR,
            assets_dir=getattr(settings, "assets_dir", None),
        )

    resolved_images: list[Path] = []
    ken_burns_modes: list[str] = []
    render_tasks: list[tuple[int, Path, Path, float, bool, str, Path | None, Path]] = []
    for idx, (seg, seg_dur_s, seg_start_s) in enumerate(
        zip(script.segments, segment_durations, scene_starts, strict=False), start=1
    ):
        cancel.check_current()
        scene_img_ref = (
            project.scenes[idx - 1].image
            if idx - 1 < len(project.scenes) and project.scenes[idx - 1].image
            else seg.image
        )
        rel_img = resolve_segment_image(
            project_dir,
            scene_img_ref,
            seg.order,
            topic=music_topic,
            title=script.title,
        )
        img_src = project_dir / rel_img
        if img_src.is_file():
            resolved_images.append(img_src)
        base_png = build_dir / f"base_{idx:02d}.png"
        card_png = build_dir / f"card_{idx:02d}.png"
        headline = (seg.title or seg.card_text or auto_card_headline(seg.text)).strip()
        scene_dict = {
            "card": {
                "y": "top",
                "lines": [
                    {
                        "text": headline[:90],
                        "size": "m",
                        "color": "primary" if idx == 1 else "ink",
                    }
                ],
            },
            "voice": seg.text,
            "labels": [],
        }

        build_core_scene_layers_safe(
            scene_dict,
            img_src,
            base_png,
            card_png,
            theme_dict,
            aspect_mode=aspect_mode,
            watermark_png=wm_png,
        )

        scene_role = scene_roles[idx - 1]
        is_punch = bool(seg.punch or seg.sfx == "impact")
        kb_mode, _ = build_ken_burns_filter(
            idx,
            max(1, int(round(max(0.8, seg_dur_s) * out_fps))),
            width=width,
            height=height,
            fps=out_fps,
            punch=is_punch,
            scene_role=scene_role,
        )
        ken_burns_modes.append(kb_mode)

        seg_cap_concat = _write_segment_caption_ffconcat(
            cap_timeline,
            seg_start_s,
            seg_dur_s,
            build_dir / f"cap_seg_{idx:02d}.ffconcat",
        )
        clip_path = build_dir / f"seg_clip_{idx:02d}.mp4"
        render_tasks.append(
            (idx, base_png, card_png, seg_dur_s, is_punch, scene_role, seg_cap_concat, clip_path)
        )

    active_token = cancel.current()

    def _run_seg_task(
        task: tuple[int, Path, Path, float, bool, str, Path | None, Path],
    ) -> Path:
        t_idx, b_png, c_png, s_dur, s_punch, s_role, cap_ff, c_out = task
        with cancel.use_token(active_token):
            return render_core_segment_clip(
                b_png,
                c_png,
                s_dur,
                t_idx,
                c_out,
                fps=out_fps,
                width=width,
                height=height,
                punch=s_punch,
                scene_role=s_role,
                aspect_mode=aspect_mode,
                caption_concat=cap_ff,
            )

    # Khóa tuần tự 1 worker để giữ Peak CPU <= 42% và Peak RSS <= 650 MB (INV-17) trên i5-10400
    for done_i, task in enumerate(render_tasks, start=1):
        emit(
            round(50.0 + (done_i / max(1, total_segs)) * 32.0, 1),
            "render",
            f"Dựng hình 1-pass phân đoạn {done_i}/{total_segs}",
            current=done_i,
            total=total_segs,
            percent=int(round((done_i / max(1, total_segs)) * 100)),
        )
        segment_clips.append(_run_seg_task(task))
    gc.collect()

    # Lưu lại project.json đã đồng bộ đầy đủ ảnh, giọng, nhạc
    (project_dir / "project.json").write_text(
        json.dumps(project.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 6. Trộn âm thanh tổng 48kHz (-14 LUFS + ducking BGM + SFX) & ghép Outro 60fps/48kHz
    emit(86.0, "mix", "Trộn âm thanh 48kHz (-14 LUFS, ducking BGM + SFX)")
    mixed_wav = build_dir / "final_mix.wav"
    mix_core_audio_track(
        voice_full_wav,
        bgm_wav,
        sfx_events,
        total_body_dur,
        mixed_wav,
        punch_duck_windows=punch_duck_windows,
        sfx_volumes=sfx_volumes,
    )

    active_brand_dir = Path(brand_dir or BRAND_DIR).resolve()
    outro_mp4 = resolve_outro_clip(active_brand_dir, fps=out_fps)
    outro_voice = lib_dir / "outro" / "voice.wav"
    use_outro = bool(project.settings.outro) and not preview and outro_mp4 is not None
    final_audio_wav = mixed_wav
    if use_outro:
        try:
            outro_dir = build_dir / "outro"
            outro_dir.mkdir(parents=True, exist_ok=True)
            outro_wav = outro_dir / "outro_audio.wav"
            build_outro_audio_48k(
                outro_voice if outro_voice.is_file() else None,
                outro_wav,
                outro_dir,
            )
            joined_wav = build_dir / "final_with_outro.wav"
            join_audio_48k(
                mixed_wav,
                outro_wav,
                joined_wav,
                crossfade_s=0.0,
                normalize_lufs=(not outro_voice.is_file()),
            )
            if joined_wav.is_file():
                final_audio_wav = joined_wav
            else:
                use_outro = False
        except Exception as exc:
            logger.warning("Không ghép được âm thanh Outro 4s: %s", exc)
            warnings.append(f"Bỏ qua Outro 4s do lỗi: {exc}")
            use_outro = False

    # 7. Concat segment đồng chuẩn (-c:v copy, 0 re-encode) + Outro 60fps + Mux AAC 48kHz
    emit(92.0, "compose", "Nối concat video 1-pass & mux AAC 48kHz")
    clips_to_concat = list(segment_clips)
    if use_outro and outro_mp4 is not None:
        outro_norm = build_dir / f"outro_norm_{width}x{height}_{out_fps}fps.mp4"
        outro_key = cache.digest("core_outro_v2", outro_mp4, width, height, out_fps)
        if not cache.is_fresh(outro_norm, outro_key):
            normalize_outro_clip(outro_mp4, outro_norm, width=width, height=height, fps=out_fps)
            cache.mark(outro_norm, outro_key)
        clips_to_concat.append(outro_norm)

    temp_compose_files: list[Path] = []
    video_out = job_dir / "video.mp4"
    partial_video = job_dir / "video.part.mp4"
    video_only = build_dir / "video_only.mp4"
    temp_compose_files.append(video_only)
    concat_video_clips_copy(clips_to_concat, video_only, workdir=build_dir)

    # Mux video + audio `-c:v copy` + `aac 48000Hz` (0 re-encode, khóa đúng độ dài)
    v_only_dur = float(media_duration(video_only) or 0.0) if video_only.is_file() else 0.0
    mux_af = (
        f"aresample=48000,apad,atrim=0:{v_only_dur:.6f}" if v_only_dur > 0.1 else "aresample=48000"
    )
    run_ffmpeg(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-threads",
            "1",
            "-i",
            video_only,
            "-threads",
            "1",
            "-i",
            final_audio_wav,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-af",
            mux_af,
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            partial_video,
        ]
    )

    for tf in temp_compose_files:
        tf.unlink(missing_ok=True)
    cache.publish_atomic(partial_video, video_out)
    gc.collect()

    # 8. Tạo Publish Kit Pro + Thumbnail High-CTR Pro (9:16 & 3:2) và ghi meta.json
    emit(96.0, "publish", "Sinh gói Publish Kit Pro & Thumbnail Pro (9:16 + 3:2)")
    kit = build_publish_kit(
        script.title,
        [s.text for s in script.segments],
        topic=music_topic,
        series=project.series,
    )
    publish_path, _ = write_publish_kit(
        job_dir,
        kit,
        title=project.title,
        series=project.series,
        music_credit=(project.music.credit if project.music else ""),
    )

    preset_file = build_dir / "thumbnail_preset.txt"
    saved_preset = preset_file.read_text(encoding="utf-8").strip() if preset_file.is_file() else ""
    active_preset = normalize_thumbnail_preset(thumbnail_preset or saved_preset)
    cover_9x16_path: Path | None = None
    youtube_3x2_path: Path | None = None
    if resolved_images:
        try:
            thumb_res = generate_thumbnail_pro(
                resolved_images[0],
                job_dir,
                hook_text=kit.thumbnail_hook or script.title,
                preset=active_preset,
                series=project.series,
                secondary_image=resolved_images[1] if len(resolved_images) > 1 else None,
                brand_dir=brand_dir or BRAND_DIR,
            )
            cover_9x16_path = thumb_res.cover_9x16
            youtube_3x2_path = thumb_res.youtube_3x2
        except Exception as exc:
            logger.warning("Không tạo được Thumbnail Pro: %s", exc)
            warnings.append(f"Bỏ qua Thumbnail Pro do lỗi: {exc}")

    try:
        info = probe(video_out)
        actual_duration = float(info.get("format", {}).get("duration", total_duration_s))
    except Exception:
        actual_duration = total_duration_s

    lufs_stats = measure_loudness_lufs(video_out) or measure_loudness_lufs(final_audio_wav)
    measured_lufs = round(lufs_stats["input_i"], 2) if lufs_stats else None

    elapsed = round(time.time() - t0, 2)
    meta = {
        "job_id": jid,
        "mode": "hbt_core_auto",
        "topic": script.topic,
        "preview": preview,
        "fps": out_fps,
        "width": width,
        "height": height,
        "duration": round(actual_duration, 3),
        "lufs": measured_lufs,
        "aligner": alignment_source,
        "alignment_source": alignment_source,
        "srt": srt_path.name if (srt_path and srt_path.is_file()) else None,
        "render_seconds": elapsed,
        "bgm_tracks": bgm_names,
        "sfx_used": sfx_used,
        "soft_transition_cues": soft_transition_cues,
        "punch_duck_windows": [list(w) for w in punch_duck_windows],
        "scene_roles": scene_roles,
        "ken_burns_modes": ken_burns_modes,
        "thumbnail_preset": active_preset,
        "cover_9x16": cover_9x16_path.name if cover_9x16_path else None,
        "youtube_3x2": youtube_3x2_path.name if youtube_3x2_path else None,
        "publish_kit": kit.to_dict(),
        "segments_count": len(script.segments),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (job_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    emit(100.0, "done", f"Hoàn tất dựng video ({actual_duration:.1f}s)")
    return CoreRenderResult(
        job_dir=job_dir,
        video=video_out,
        publish=publish_path,
        log=log_path,
        fps=out_fps,
        width=width,
        height=height,
        duration=round(actual_duration, 3),
        seconds=elapsed,
        timings=timings,
        bgm_tracks=bgm_names,
        sfx_used=sfx_used,
        warnings=warnings,
        publish_kit=kit.to_dict(),
        cover_9x16=cover_9x16_path,
        youtube_3x2=youtube_3x2_path,
        thumbnail_preset=active_preset,
        srt=srt_path if (srt_path and srt_path.is_file()) else None,
        lufs=measured_lufs,
        aligner=alignment_source,
    )
