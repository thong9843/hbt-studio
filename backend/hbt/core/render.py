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
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from hbt.config import BRAND_DIR, REPO_ROOT, load_settings
from hbt.core.audio import (
    build_topic_bgm_playlist,
    compute_punch_duck_windows,
    measure_loudness_lufs,
    prepare_core_sfx_clip,
    render_smart_bgm_wav,
    resolve_sfx_file,
    tighten_core_voice_timings,
)
from hbt.core.models import HbtCoreScript, HbtCoreSegment, SegmentVoiceTiming, infer_music_topic
from hbt.core.tts_pipeline import sync_wavs_to_audio_folder
from hbt.core.voice import (
    LEAD_PAD_US,
    build_core_voice_full_wav,
    synthesize_core_segments,
    trim_wav_speech_bounds,
)
from hbt.models import Card, CardLine, Music, Project, Scene, Voice
from hbt.pipeline import cache, cancel, captions
from hbt.pipeline import whisper as _whisper
from hbt.pipeline.audio import OUTRO_CROSSFADE, build_outro_audio, join_audio
from hbt.pipeline.ffutil import media_duration, probe
from hbt.pipeline.render import whisper_alignment
from hbt.pipeline.text import parse_voice, weight
from hbt.pipeline.visual import CARD_Y, CREAM, SIZES, H, W, color_of, font
from hbt.pipeline.whisper import WhisperConfig, WhisperFailed
from hbt.postv.voice import VoiceProvider
from hbt.shared.ffmpeg_utils import (
    FFMPEG_ENCODE_CLAMP,
    FFMPEG_RESOURCE_CLAMP,
)
from hbt.shared.ffmpeg_utils import (
    run_ffmpeg_low_prio as run_ffmpeg,
)
from hbt.shared.pipeline.aspect import AspectMode, build_aspect_filter
from hbt.shared.publish_kit import build_publish_kit, write_publish_kit
from hbt.shared.sse_manager import SSEProgressEmitter
from hbt.shared.thumbnail_pro import (
    DEFAULT_THUMBNAIL_PRESET,
    generate_thumbnail_pro,
    normalize_thumbnail_preset,
)

logger = logging.getLogger(__name__)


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


def layout_cream_card_lines(
    text: str,
    *,
    max_text_width: int = 888,
    start_size: int = 62,
    min_size: int = 36,
    max_lines: int = 3,
) -> tuple[list[str], int]:
    """Tự động cân đối xuống dòng (tránh rớt lẻ 1 từ) và hạ cỡ chữ (tối thiểu `min_size=36px`)
    để tiêu đề thẻ kem tuyệt đối không tràn viền hộp `max_text_width`."""
    clean = " ".join((text or "").split()).strip()
    if not clean:
        return [], start_size

    words = clean.split()
    scratch = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    try:
        draw = ImageDraw.Draw(scratch)

        def _wrap(fnt: Any) -> list[str]:
            lines: list[str] = []
            cur = ""
            for tok in words:
                cand = f"{cur} {tok}".strip()
                if draw.textlength(cand, font=fnt) <= max_text_width or not cur:
                    cur = cand
                else:
                    lines.append(cur)
                    cur = tok
            if cur:
                lines.append(cur)
            # Cân đối để tránh rớt lẻ 1 từ ngắn ở dòng cuối khi tổng có 2–3 dòng
            if len(lines) >= 2 and len(lines[-1].split()) == 1:
                prev_words = lines[-2].split()
                if len(prev_words) >= 3:
                    cand_prev = " ".join(prev_words[:-1])
                    cand_last = f"{prev_words[-1]} {lines[-1]}"
                    if draw.textlength(cand_last, font=fnt) <= max_text_width:
                        lines[-2] = cand_prev
                        lines[-1] = cand_last
            return lines

        chosen_size = min_size
        chosen_lines: list[str] = []
        for sz in range(start_size, min_size - 1, -4):
            fnt = font("ExtraBold" if sz >= 70 else "Bold", sz)
            wrapped = _wrap(fnt)
            fits_width = all(draw.textlength(ln, font=fnt) <= max_text_width for ln in wrapped)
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
            cur_ln = ln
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
    """Tách lời thoại thành các cụm Karaoke ngắn 4-7 từ (tối đa 2 dòng, `y=1400`, `max_width=900`).

    Ưu tiên dùng Whisper word-timestamps thật trên `voice_full_wav` (kèm cache `timing.json`).
    Khi không có Whisper, tự cắt khoảng lặng đầu/cuối từng `.wav` (RMS) và phân bổ theo trọng số
    âm tiết chuẩn cho chữ số / từ viết tắt trên đúng trục `scene_starts`.
    """
    all_tokens: list[Any] = []
    all_scenes: list[int] = []
    per_scene_tokens: list[tuple[int, SegmentVoiceTiming, list[Any]]] = []

    for seg_idx, (seg, timing) in enumerate(zip(segments, timings, strict=False)):
        toks = parse_voice(seg.text or "")
        if not toks:
            continue
        all_tokens.extend(toks)
        all_scenes.extend([seg_idx] * len(toks))
        per_scene_tokens.append((seg_idx, timing, toks))

    if not all_tokens:
        return []

    # 1. Ưu tiên Whisper word-timestamps thật trên `core_voice_full.wav` + cache `timing.json`
    if voice_full_wav is not None and voice_full_wav.is_file() and whisper_cfg is not None:
        timing_file = (cache_dir / "timing.json") if cache_dir is not None else None
        script_sig = "|".join(s.text or "" for s in segments)
        cache_key = cache.digest("core_whisper_v1", voice_full_wav, script_sig, whisper_cfg.model)
        if timing_file is not None and cache.is_fresh(timing_file, cache_key):
            try:
                cached = json.loads(timing_file.read_text(encoding="utf-8"))
                raw_times = cached.get("times") if isinstance(cached, dict) else None
                if isinstance(raw_times, list) and len(raw_times) == len(all_tokens):
                    times_loaded = [(float(a), float(b)) for a, b in raw_times]
                    return captions.build_phrases(all_tokens, times_loaded, all_scenes)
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
                if timing_file is not None:
                    timing_file.parent.mkdir(parents=True, exist_ok=True)
                    timing_file.write_text(
                        json.dumps(
                            {
                                "aligner": aligned.aligner,
                                "info": aligned.info,
                                "times": [[round(a, 4), round(b, 4)] for a, b in aligned.times],
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    cache.mark(timing_file, cache_key)
                return captions.build_phrases(all_tokens, aligned.times, all_scenes)
        except (WhisperFailed, RuntimeError, ImportError, OSError) as exc:
            logger.info("Whisper chưa chạy được cho HBT Core (%s), dùng fallback RMS+âm tiết", exc)

    # 2. Fallback: cắt khoảng lặng đầu/cuối thực tế của từng .wav + trọng số âm tiết số/viết tắt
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

    return captions.build_phrases(all_tokens, all_times, all_scenes)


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
) -> Path:
    """Dựng video clip 60fps cho 1 phân đoạn: phóng ảnh tĩnh 4x (`4320x7680` lanczos) trước
    `zoompan` để khử hoàn toàn jitter làm tròn pixel, kẹp chuẩn tài nguyên FFmpeg."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.8, round(duration_s, 3))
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
    sw, sh = width * 4, height * 4
    aspect_fc = build_aspect_filter(
        aspect_mode,
        width=width,
        height=height,
        input_label="0:v",
        output_label="bg_norm",
    )
    fc = (
        f"{aspect_fc};"
        f"[bg_norm]scale={sw}:{sh}:flags=lanczos,{zp_filter}[bg];"
        f"[1:v]scale={width}:{height},format=rgba,fade=t=in:st=0.10:d=0.30:alpha=1[card];"
        f"[bg][card]overlay=0:0:shortest=1,fps={fps},format=yuv420p,settb=AVTB[v]"
    )

    tmp_mp4 = out_mp4.with_name(out_mp4.stem + ".tmp.mp4")
    # KHÔNG dùng `-loop 1` cho `base_png` vì `zoompan` sẽ reset `on=0` mỗi frame làm ảnh đứng im.
    run_ffmpeg(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-filter_complex_threads",
            "1",
            "-threads",
            "1",
            "-i",
            base_png,
            "-threads",
            "1",
            "-framerate",
            str(fps),
            "-loop",
            "1",
            "-t",
            f"{dur:.3f}",
            "-i",
            card_png,
            "-filter_complex",
            fc,
            "-map",
            "[v]",
            "-frames:v",
            str(n_frames),
            "-r",
            str(fps),
            *FFMPEG_ENCODE_CLAMP,
            "-x264-params",
            "threads=2:lookahead_threads=1:sync-lookahead=0:rc-lookahead=10",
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
    """Trộn giọng đọc VieNeu-TTS (-14 LUFS) + BGM (-27 LUFS + sidechaincompress & punch ducking)
    + SFX theo mốc thời gian, chuẩn hóa tổng đầu ra `-14 LUFS`, `TP=-1.5` (kẹp `-threads 2`).
    """
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    inputs: list[str | Path] = ["-i", voice_wav]
    has_bgm = bgm_wav is not None and bgm_wav.is_file()

    voice_chain = (
        f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"highpass=f=70,loudnorm=I=-14:TP=-1.5:LRA=11,"
        f"apad=whole_dur={total_duration_s:.3f},atrim=0:{total_duration_s:.3f}"
    )
    filter_parts: list[str] = []
    mix_labels: list[str] = ["[voice]"]
    input_idx = 1

    if has_bgm and bgm_wav is not None:
        filter_parts.append(f"{voice_chain},asplit=2[voice][sc]")
        inputs.extend(["-i", bgm_wav])
        filter_parts.append(
            f"[{input_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"apad=whole_dur={total_duration_s:.3f},atrim=0:{total_duration_s:.3f},"
            f"loudnorm=I=-27:TP=-6:LRA=11[bgm_raw]"
        )
        valid_ducks = [
            (max(0.0, float(a)), max(0.0, float(b)))
            for a, b in (punch_duck_windows or [])
            if b - a >= 0.05
        ]
        if valid_ducks:
            between_expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in valid_ducks)
            filter_parts.append(
                "[bgm_raw][sc]sidechaincompress=threshold=0.03:ratio=3:attack=40:release=350[bgm_sc]"
            )
            filter_parts.append(
                f"[bgm_sc]volume=volume='if({between_expr},0.18,1.0)':eval=frame[bgm]"
            )
        else:
            filter_parts.append(
                "[bgm_raw][sc]sidechaincompress=threshold=0.03:ratio=3:attack=40:release=350[bgm]"
            )
        mix_labels.append("[bgm]")
        input_idx += 1
    else:
        filter_parts.append(f"{voice_chain}[voice]")

    for sfx_i, (sfx_path, delay_ms) in enumerate(sfx_events):
        if not sfx_path.is_file():
            continue
        inputs.extend(["-i", sfx_path])
        lbl = f"[sfx{sfx_i}]"
        delay_val = max(0, int(delay_ms))
        vol = (
            max(0.15, min(0.48, float(sfx_volumes[sfx_i])))
            if sfx_volumes is not None and sfx_i < len(sfx_volumes)
            else 0.36
        )
        filter_parts.append(
            f"[{input_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={vol:.2f},adelay={delay_val}|{delay_val}{lbl}"
        )
        mix_labels.append(lbl)
        input_idx += 1

    if len(mix_labels) == 1:
        filter_parts.append("[voice]loudnorm=I=-14:TP=-1.5:LRA=11,alimiter=limit=0.95[aout]")
    else:
        filter_parts.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first"
            f":normalize=0:dropout_transition=0,"
            f"atrim=0:{total_duration_s:.3f},"
            f"loudnorm=I=-14:TP=-1.5:LRA=11,alimiter=limit=0.95[aout]"
        )

    fc = ";".join(filter_parts)
    run_ffmpeg(
        [
            *FFMPEG_RESOURCE_CLAMP,
            *inputs,
            "-filter_complex",
            fc,
            "-map",
            "[aout]",
            "-t",
            f"{total_duration_s:.3f}",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            out_wav,
        ]
    )

    # Pass 2 linear loudnorm nếu độ ồn thực tế lệch > 0.7 LU khỏi -14 LUFS
    if out_wav.is_file() and out_wav.stat().st_size > 1000:
        stats = measure_loudness_lufs(out_wav)
        if stats is not None and abs(stats["input_i"] - (-14.0)) > 0.7:
            tmp_norm = out_wav.with_name(out_wav.stem + ".norm.wav")
            af_linear = (
                f"loudnorm=I=-14:TP=-1.5:LRA=11:"
                f"measured_I={stats['input_i']:.2f}:measured_TP={stats['input_tp']:.2f}:"
                f"measured_LRA={stats['input_lra']:.2f}:measured_thresh={stats['input_thresh']:.2f}:"
                f"offset={stats['target_offset']:.2f}:linear=true,alimiter=limit=0.95"
            )
            run_ffmpeg(
                [
                    *FFMPEG_RESOURCE_CLAMP,
                    "-i",
                    out_wav,
                    "-af",
                    af_linear,
                    "-t",
                    f"{total_duration_s:.3f}",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-c:a",
                    "pcm_s16le",
                    tmp_norm,
                ]
            )
            if tmp_norm.is_file():
                os.replace(tmp_norm, out_wav)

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

    # Tự vẽ ảnh 2D Cloudflare cho các cảnh chưa có ảnh thật (bỏ qua khi chạy pytest)
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        from hbt.app_settings import resolve_cloudflare_config
        from hbt.shared.image_gen.cloudflare_flux import (
            CloudflareImageError,
            derive_project_seed,
            generate_scene_image,
        )

        cf_acc, cf_tok, cf_model = resolve_cloudflare_config(settings.workspace_dir)
        if cf_acc and cf_tok:
            images_dir = project_dir / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            seed = derive_project_seed(project.slug)
            scene1_ref: Path | None = None
            total_s = len(script.segments)
            for idx_s, seg in enumerate(script.segments, start=1):
                existing_rel = (
                    project.scenes[idx_s - 1].image
                    if idx_s - 1 < len(project.scenes)
                    else seg.image
                )
                cand_existing = (project_dir / existing_rel) if existing_rel else None
                cand_named = images_dir / f"scene-{idx_s:02d}.png"
                has_real = (
                    cand_existing is not None and cand_existing.is_file()
                ) or cand_named.is_file()
                if has_real:
                    if idx_s == 1:
                        scene1_ref = (
                            cand_existing
                            if cand_existing is not None and cand_existing.is_file()
                            else cand_named
                        )
                    continue
                emit(
                    round(2.0 + (idx_s / max(1, total_s)) * 3.0, 1),
                    "images",
                    f"Tự vẽ ảnh 2D Cloudflare cảnh {idx_s}/{total_s}",
                )
                try:
                    generate_scene_image(
                        seg.image_prompt or "",
                        cand_named,
                        account_id=cf_acc,
                        api_token=cf_tok,
                        model=cf_model,
                        seed=seed,
                        reference_image=scene1_ref if idx_s > 1 else None,
                        fallback_context=f"{seg.title or ''}. {seg.text}".strip(". "),
                    )
                    seg.image = f"images/{cand_named.name}"
                    if idx_s == 1:
                        scene1_ref = cand_named
                except CloudflareImageError as exc:
                    warn_cf = f"Cloudflare vẽ ảnh cảnh {idx_s} lỗi: {exc}"
                    logger.error(warn_cf)
                    warnings.append(warn_cf)

    project = sync_script_to_project(project, project_dir, script)

    # Nếu chưa có voice_provider truyền vào, tự nạp VieNeuProvider cục bộ nếu khả dụng
    active_voice_provider = voice_provider
    if active_voice_provider is None:
        try:
            from hbt.postv.voice import VieNeuProvider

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

    total_duration_s = (
        max(2.0, timings[-1].end_s + 1.0)
        if timings
        else max(2.0, float(media_duration(voice_wav) or 0.0))
    )
    total_segs = len(script.segments)
    xfade_d = XFADE_DURATION_S if total_segs > 1 else 0.0
    scene_starts, segment_durations, total_body_dur = compute_scene_timeline(
        timings,
        total_duration_s,
        transition_s=xfade_d,
    )
    # Ghép lại trục giọng chuẩn khớp từng mili-giây với `scene_starts` sau khi trừ xfade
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

    # 4. Quét & chuẩn bị SFX chuyển nhịp / punch từ library/sfx/ + ducking trước punchline
    emit(45.0, "sfx", "Quét thư viện library/sfx/ và chèn hiệu ứng âm thanh chuyển cảnh")
    sfx_events: list[tuple[Path, int]] = []
    sfx_volumes: list[float] = []
    sfx_used: list[str] = []
    sfx_cache_dir = build_dir / "sfx"
    sfx_cache_dir.mkdir(parents=True, exist_ok=True)

    for idx, (seg, timing) in enumerate(zip(script.segments, timings, strict=False)):
        raw_sfx = (seg.sfx or "").strip().lower()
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
                sfx_volumes.append(0.40 if (seg.punch or sfx_req == "impact") else 0.32)
            sfx_used.append(sfx_src.name)

    punch_duck_windows = compute_punch_duck_windows(script.segments, scene_starts)

    # 5. Vẽ thẻ kem & dựng clip từng phân đoạn (Pillow .close() + gc.collect() + FFmpeg kẹp luồng)
    width, height = (540, 960) if preview else (1080, 1920)
    out_fps = 30 if preview else (fps or DEFAULT_CORE_FPS)
    theme_dict = project.theme.model_dump()
    segment_clips: list[Path] = []

    from hbt.app_settings import AppSettingsStore
    from hbt.shared.pipeline.watermark import render_watermark_png

    wm_cfg = AppSettingsStore(settings.workspace_dir, settings.default_fps).load().watermark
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
    scene_roles: list[str] = []
    ken_burns_modes: list[str] = []
    for idx, (seg, seg_dur_s) in enumerate(
        zip(script.segments, segment_durations, strict=False), start=1
    ):
        cancel.check_current()
        seg_pct = round(50.0 + (idx / max(1, total_segs)) * 28.0, 1)
        emit(
            seg_pct,
            "render",
            f"Dựng hình phân đoạn {idx}/{total_segs}",
            current=idx,
            total=total_segs,
            percent=int(round((idx / max(1, total_segs)) * 100)),
        )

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

        scene_role = infer_core_scene_role(seg, idx, total_segs)
        kb_mode, _ = build_ken_burns_filter(
            idx,
            max(1, int(round(max(0.8, seg_dur_s) * out_fps))),
            width=width,
            height=height,
            fps=out_fps,
            punch=bool(seg.punch or seg.sfx == "impact"),
            scene_role=scene_role,
        )
        scene_roles.append(scene_role)
        ken_burns_modes.append(kb_mode)

        clip_path = build_dir / f"seg_clip_{idx:02d}.mp4"
        render_core_segment_clip(
            base_png,
            card_png,
            seg_dur_s,
            idx,
            clip_path,
            fps=out_fps,
            width=width,
            height=height,
            punch=bool(seg.punch or seg.sfx == "impact"),
            scene_role=scene_role,
            aspect_mode=aspect_mode,
        )
        segment_clips.append(clip_path)
        gc.collect()

    # Lưu lại project.json đã đồng bộ đầy đủ ảnh, giọng, nhạc
    (project_dir / "project.json").write_text(
        json.dumps(project.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 5b. Căn chữ Karaoke trên `core_voice_full.wav` (ưu tiên Whisper thật + cache timing.json)
    emit(80.0, "captions", "Căn phụ đề Karaoke theo giọng đọc (Whisper / RMS)")
    whisper_cfg: WhisperConfig | None = None
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        app_cfg = AppSettingsStore(settings.workspace_dir, settings.default_fps).load()
        whisper_cfg = WhisperConfig(
            model=_whisper.effective_model(app_cfg.whisper_model, settings.whisper_model),
            device=settings.whisper_device,
            timeout=app_cfg.whisper_timeout_seconds or _whisper.DEFAULT_TIMEOUT,
            models_dir=settings.models_dir,
        )
    phrases = build_core_karaoke_phrases(
        script.segments,
        timings,
        voice_full_wav=voice_full_wav,
        scene_starts=scene_starts,
        cache_dir=build_dir,
        whisper_cfg=whisper_cfg,
        log=lambda m: emit(81.0, "captions", m),
    )
    cap_concat: Path | None = None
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
        cap_concat = build_dir / "captions.ffconcat"
        captions.write_ffconcat(cap_timeline, cap_concat)
        captions.write_srt(phrases, job_dir / "captions.srt")

    # 6. Trộn âm thanh tổng trên đúng trục `core_voice_full.wav` (-14 LUFS + ducking BGM + SFX)
    emit(84.0, "mix", "Trộn âm thanh (-14 LUFS, ducking BGM + SFX)")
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

    # 6b. Ghép Outro 4s chuẩn thương hiệu (nếu bật và không phải preview)
    active_brand_dir = Path(brand_dir or BRAND_DIR).resolve()
    outro_mp4 = active_brand_dir / "outro" / "outro_4s_50fps.mp4"
    outro_voice = lib_dir / "outro" / "voice.wav"
    use_outro = bool(project.settings.outro) and not preview and outro_mp4.is_file()
    final_audio_wav = mixed_wav
    if use_outro:
        try:
            outro_dir = build_dir / "outro"
            outro_dir.mkdir(parents=True, exist_ok=True)
            outro_wav = outro_dir / "outro_audio.wav"
            build_outro_audio(
                outro_voice if outro_voice.is_file() else None,
                outro_wav,
                outro_dir,
            )
            joined_wav = build_dir / "final_with_outro.wav"
            join_audio(mixed_wav, outro_wav, joined_wav)
            if joined_wav.is_file():
                final_audio_wav = joined_wav
            else:
                use_outro = False
        except Exception as exc:
            logger.warning("Không ghép được âm thanh Outro 4s: %s", exc)
            warnings.append(f"Bỏ qua Outro 4s do lỗi: {exc}")
            use_outro = False

    # 7. Ghép các clip phân đoạn (xfade) + phủ Karaoke + nối Outro (nếu có) thành video.mp4
    emit(90.0, "compose", "Ghép nối video hoàn chỉnh (xfade + Karaoke + kẹp CPU/RAM)")

    def _encode_clamp_args() -> list[str]:
        return [
            *FFMPEG_ENCODE_CLAMP,
            "-x264-params",
            "threads=2:lookahead_threads=1:sync-lookahead=0:rc-lookahead=10",
        ]

    temp_compose_files: list[Path] = []
    # Bước 7a: Nếu > 2 phân đoạn, nối xfade từng cặp (O(1) RAM thay vì mở N luồng cùng lúc)
    if len(segment_clips) > 2:
        cur_clip = segment_clips[0]
        acc_dur = float(segment_durations[0])
        for idx in range(1, len(segment_clips)):
            tr = XFADE_TRANSITIONS[(idx - 1) % len(XFADE_TRANSITIONS)]
            dur_i = float(segment_durations[idx])
            eff_t = min(xfade_d, max(0.05, dur_i * 0.4), max(0.05, acc_dur * 0.4))
            offset = max(0.0, acc_dur - eff_t)
            stitched = build_dir / f"stitch_{idx:02d}.mp4"
            pair_fc = (
                f"[0:v]fps={out_fps},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[c0];"
                f"[1:v]fps={out_fps},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[c1];"
                f"[c0][c1]xfade=transition={tr}:duration={eff_t:.3f}:offset={offset:.3f},"
                f"format=yuv420p[v]"
            )
            run_ffmpeg(
                [
                    *FFMPEG_RESOURCE_CLAMP,
                    "-filter_complex_threads",
                    "1",
                    "-threads",
                    "1",
                    "-i",
                    cur_clip,
                    "-threads",
                    "1",
                    "-i",
                    segment_clips[idx],
                    "-filter_complex",
                    pair_fc,
                    "-map",
                    "[v]",
                    "-r",
                    str(out_fps),
                    *_encode_clamp_args(),
                    "-an",
                    stitched,
                ]
            )
            if cur_clip in temp_compose_files:
                cur_clip.unlink(missing_ok=True)
            temp_compose_files.append(stitched)
            cur_clip = stitched
            acc_dur = offset + dur_i
        active_clips = [cur_clip]
        active_durs = [round(acc_dur, 4)]
        body_dur = round(acc_dur, 4)
    else:
        active_clips = list(segment_clips)
        active_durs = list(segment_durations)
        _, _, body_dur = build_xfade_filter(active_durs, transition_s=xfade_d, fps=out_fps)

    # Bước 7b: Nếu bật Outro, dựng xong body (+ phụ đề Karaoke) trước rồi mới xfade Outro;
    # luôn xuất video-only trước rồi mux audio `-c:v copy` (tránh backpressure FIFO tăng RAM).
    has_caps = cap_concat is not None and cap_concat.is_file()
    video_out = job_dir / "video.mp4"
    partial_video = job_dir / "video.part.mp4"
    video_only = build_dir / "video_only.mp4"
    temp_compose_files.append(video_only)

    if use_outro:
        if len(active_clips) == 1 and not has_caps:
            body_mp4 = active_clips[0]
        else:
            body_mp4 = build_dir / "body_with_cap.mp4"
            temp_compose_files.append(body_mp4)
            body_inputs: list[str | Path] = []
            for cp in active_clips:
                body_inputs.extend(["-threads", "1", "-i", cp])
            xf_fc, xf_lbl, _ = build_xfade_filter(active_durs, transition_s=xfade_d, fps=out_fps)
            b_parts: list[str] = [xf_fc]
            b_cur = xf_lbl
            if has_caps and cap_concat is not None:
                body_inputs.extend(
                    ["-threads", "1", "-f", "concat", "-safe", "0", "-i", cap_concat]
                )
                cap_idx = len(active_clips)
                scale_cap = f"scale={width}:{height}," if width != W or height != H else ""
                b_parts.append(
                    f"[{cap_idx}:v]{scale_cap}format=rgba[cap];"
                    f"{b_cur}[cap]overlay=0:0:eof_action=pass:repeatlast=1:format=auto,"
                    f"format=yuv420p[vbody_cap]"
                )
                b_cur = "[vbody_cap]"
            else:
                b_parts.append(f"{b_cur}format=yuv420p[vbody_cap]")
                b_cur = "[vbody_cap]"
            run_ffmpeg(
                [
                    *FFMPEG_RESOURCE_CLAMP,
                    "-filter_complex_threads",
                    "1",
                    *body_inputs,
                    "-filter_complex",
                    ";".join(b_parts),
                    "-map",
                    b_cur,
                    "-r",
                    str(out_fps),
                    *_encode_clamp_args(),
                    "-an",
                    body_mp4,
                ]
            )

        outro_offset = max(0.0, round(body_dur - OUTRO_CROSSFADE, 3))
        scale_outro = f"scale={width}:{height}:flags=lanczos," if width != W or height != H else ""
        outro_fc = (
            f"[0:v]fps={out_fps},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[vbody_fmt];"
            f"[1:v]fps={out_fps},{scale_outro}"
            f"format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[voutro];"
            f"[vbody_fmt][voutro]xfade=transition=fade:duration={OUTRO_CROSSFADE:.3f}"
            f":offset={outro_offset:.3f},format=yuv420p[vfinal]"
        )
        run_ffmpeg(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-filter_complex_threads",
                "1",
                "-threads",
                "1",
                "-i",
                body_mp4,
                "-threads",
                "1",
                "-i",
                outro_mp4,
                "-filter_complex",
                outro_fc,
                "-map",
                "[vfinal]",
                "-r",
                str(out_fps),
                *_encode_clamp_args(),
                "-an",
                video_only,
            ]
        )
    else:
        if len(active_clips) == 1 and not has_caps:
            video_only = active_clips[0]
        else:
            compose_inputs: list[str | Path] = []
            for cp in active_clips:
                compose_inputs.extend(["-threads", "1", "-i", cp])
            xfade_fc, body_label, body_dur = build_xfade_filter(
                active_durs, transition_s=xfade_d, fps=out_fps
            )
            fc_parts: list[str] = [xfade_fc]
            cur_v = body_label
            next_in_idx = len(active_clips)

            if has_caps and cap_concat is not None:
                compose_inputs.extend(
                    ["-threads", "1", "-f", "concat", "-safe", "0", "-i", cap_concat]
                )
                cap_idx = next_in_idx
                scale_cap = f"scale={width}:{height}," if width != W or height != H else ""
                fc_parts.append(
                    f"[{cap_idx}:v]{scale_cap}format=rgba[cap];"
                    f"{cur_v}[cap]overlay=0:0:eof_action=pass:repeatlast=1:format=auto,"
                    f"format=yuv420p[vfinal]"
                )
                cur_v = "[vfinal]"
            else:
                fc_parts.append(f"{cur_v}format=yuv420p[vfinal]")
                cur_v = "[vfinal]"

            run_ffmpeg(
                [
                    *FFMPEG_RESOURCE_CLAMP,
                    "-filter_complex_threads",
                    "1",
                    *compose_inputs,
                    "-filter_complex",
                    ";".join(fc_parts),
                    "-map",
                    cur_v,
                    "-r",
                    str(out_fps),
                    *_encode_clamp_args(),
                    "-an",
                    video_only,
                ]
            )

    # Bước 7c: Mux video + audio `-c:v copy` + `aac 48000Hz` (0 re-encode, khóa đúng độ dài)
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

    lufs_stats = measure_loudness_lufs(video_out) or measure_loudness_lufs(mixed_wav)
    measured_lufs = round(lufs_stats["input_i"], 2) if lufs_stats else -14.0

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
        "aligner": "vieneu_microsecond",
        "render_seconds": elapsed,
        "bgm_tracks": bgm_names,
        "sfx_used": sfx_used,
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
    )
