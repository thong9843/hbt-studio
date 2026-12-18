"""Tầng 1 — Director 2-Pass Gemini (3.6 -> 3.5 -> 3.1) xuất `StoryPlan` bất biến."""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import logging
import math
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image, ImageDraw

from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    extract_frame_rgb,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.shared.llm.gemini import (
    post_gemini_json_with_fallback,
    post_gemini_raw_with_fallback,
    post_gemini_text_with_fallback,
    resolve_gemini_key_pool,
)
from hbt.shared.pillow_utils import load_cached_font
from hbt.shared.tts_pronunciation import analyze_pronunciation, strip_voice_noise
from hbt.viralls.contracts import StoryBeatSpec, StoryPlan
from hbt.viralls.director.blueprint import (
    SLOT_ORDER,
    compute_density_capped_preset,
    extract_era_year_info,
    filter_chapter_transcript,
    fold_plain_vi,
    infer_slot_type,
    infer_visual_focus,
    parse_story_blueprint,
    resolve_viralls_director_model,
    should_lock_source_video_only,
    validate_viral_blueprint,
)
from hbt.viralls.director.ingest import (
    analyze_shot_audio_highlights,
    attach_shot_transcripts,
    detect_shots,
    fetch_reference_snippets,
)
from hbt.viralls.models import (
    DEFAULT_VIRALLS_DIRECTOR_MODEL,
    STRONG_IMPACT_FX,
    BeatRole,
    CalloutRevealMode,
    ContactSheetMeta,
    EvidenceMode,
    ImpactFx,
    NarrativeMode,
    OrigAudioMode,
    ShotInfo,
    SourceMeta,
    TargetDurationPreset,
    ThumbnailConfig,
    VirallsBeat,
    VirallsDirectorModel,
    VirallsProject,
    VirallsScriptResult,
    VisualSource,
    default_narrative_mode_for_tone,
    normalize_visual_focus,
    pacing_budget_for_beats,
)

logger = logging.getLogger(__name__)
_FONT_BOLD = Path(__file__).resolve().parents[2] / "fonts" / "BeVietnamPro-Bold.ttf"

_VALID_BEAT_ROLES: frozenset[str] = frozenset(
    {
        "hook",
        "setup",
        "build",
        "tension",
        "evidence",
        "impact",
        "twist",
        "payoff",
        "reaction",
        "outro",
    }
)
_VALID_EVIDENCE_MODES: frozenset[str] = frozenset({"none", "source_audio", "sfx_evidence"})
_VALID_AUDIO_MODES: frozenset[str] = frozenset({"mute", "low", "pause_listen"})
_VALID_IMPACT_FX: frozenset[str] = frozenset(
    {"none", "slow_push_in", "punch_zoom_shake", "freeze_red_callout", "slow_mo_twist"}
)
_FORBIDDEN_TECH_TOKEN_RE = re.compile(
    r"(?i)\b(?:myth_reveal|shock_twist|dramatic_narration|smart_blur|headline_frame|"
    r"freeze_red_callout|punch_zoom_shake|slow_push_in|slow_mo_twist|tease_then_reveal|"
    r"direct_highlight|pause_listen)\b"
)
_PRE_TWIST_SLOTS: frozenset[str] = frozenset({"hook_bait", "setup_misdirect", "tension_clue"})
_PEAK_CALLOUT_SLOTS: frozenset[str] = frozenset({"tension_clue", "twist_reveal"})
_SENSITIVE_NUMERIC_UNITS: frozenset[str] = frozenset({"trieu", "ty", "lit", "hp", "van"})
_DANGLING_QUOTE_WORDS: frozenset[str] = frozenset(
    {
        "cua",
        "nguoi",
        "va",
        "nhung",
        "thi",
        "ma",
        "la",
        "voi",
        "cho",
        "trong",
        "de",
        "khi",
        "neu",
        "bi",
        "duoc",
        "rat",
        "rang",
        "cac",
        "cai",
        "nay",
        "do",
        "mot",
        "ve",
        "tu",
        "cung",
        "dang",
        "da",
        "se",
        "nen",
        "vi",
        "o",
        "tai",
        "lai",
        "nhu",
    }
)
_VI_ONES_MAP: dict[str, int] = {
    "khong": 0,
    "linh": 0,
    "le": 0,
    "mot": 1,
    "hai": 2,
    "ba": 3,
    "bon": 4,
    "tu": 4,
    "nam": 5,
    "lam": 5,
    "sau": 6,
    "bay": 7,
    "tam": 8,
    "chin": 9,
}
_VI_ONES_WORD: dict[int, str] = {
    0: "không",
    1: "một",
    2: "hai",
    3: "ba",
    4: "bốn",
    5: "năm",
    6: "sáu",
    7: "bảy",
    8: "tám",
    9: "chín",
}
_UNIT_CANON_MAP: tuple[tuple[str, str, str], ...] = (
    (r"trieu\s*dong|trieu", "trieu", "triệu"),
    (r"ty\s*dong|ty|ti", "ty", "tỷ"),
    (r"nghin|ngan", "nghin", "nghìn"),
    (r"lit(?:\s*xang)?", "lit", "lít"),
    (r"ma\s*luc|hp|ps", "hp", "mã lực"),
    (r"van\s*km|van", "van", "vạn"),
    (r"nam\s*tuoi", "nam", "năm"),
    (r"nam", "nam", "năm"),
    (r"tuoi", "tuoi", "tuổi"),
    (r"kilomet|km|cay\s*so", "km", "km"),
)
_DIGIT_NUM_UNIT_RE = re.compile(
    r"(?i)\b(\d+(?:[.,]\d+)?)\s*(triệu\s*đồng|triệu|tỷ\s*đồng|tỷ|tỉ|nghìn|ngàn|"
    r"lít(?:\s*xăng)?|l(?=\s*/\s*\d+\s*km\b|\b)|mã\s*lực|hp|ps|"
    r"vạn(?:\s*km)?|năm(?:\s*tuổi)?|tuổi|km|kilomet|cây\s*số)\b"
)
_VI_NUM_TOK = (
    r"(?:không|một|mốt|hai|ba|tư|bốn|năm|lăm|sáu|bảy|tám|chín|"
    r"mười|mươi|trăm|chục|lẻ|linh|rưỡi|phẩy)"
)
_VI_WORD_NUM_UNIT_RE = re.compile(
    rf"(?i)\b((?:{_VI_NUM_TOK})(?:\s+{_VI_NUM_TOK}){{0,5}})\s+"
    r"(triệu\s*đồng|triệu|tỷ\s*đồng|tỷ|tỉ|nghìn|ngàn|lít(?:\s*xăng)?|"
    r"mã\s*lực|vạn(?:\s*km)?|năm(?:\s*tuổi)?|tuổi|km|kilomet|cây\s*số)\b"
)
_TONE_GUIDES: dict[str, str] = {
    "shock_twist": "Giọng kể lố hài hước, nhịp nhanh, cài bẫy nửa đầu rồi tung cú lật bất ngờ.",
    "myth_reveal": "Giọng giải mã bí mật, đặt nghi vấn ngay Beat 1 rồi bóc tách từng bằng chứng.",
    "dramatic_narration": "Giọng tường thuật kịch tính như phim tài liệu ngắn, nhấn bước ngoặt.",
}
_OFF_BRAND_TOKENS: tuple[str, ...] = (
    "vinfast",
    "vf8",
    "vf 8",
    "vf9",
    "vf 9",
    "tesla",
    "byd",
    "hyundai",
    "kia",
    "mazda",
    "subaru",
    "nissan",
    "ford",
    "toyota",
    "honda",
    "bmw",
    "mercedes",
    "audi",
    "porsche",
    "lamborghini",
    "bugatti",
    "ferrari",
    "mclaren",
    "koenigsegg",
    "pagani",
    "maserati",
)


def detect_off_brand_transcript_shots(
    shots: Sequence[ShotInfo],
    story_text: str,
) -> list[str]:
    """Bắt tất cả shot có transcript nhắc thương hiệu lạ không xuất hiện trong `story_text`."""
    if not shots:
        return []
    story_low = (story_text or "").lower()
    off_idxs: set[int] = set()
    for idx, sh in enumerate(shots):
        tr = (sh.source_transcript or "").lower()
        if not tr:
            continue
        for brand in _OFF_BRAND_TOKENS:
            if re.search(rf"(?<![a-z0-9]){re.escape(brand)}(?![a-z0-9])", tr) and not re.search(
                rf"(?<![a-z0-9]){re.escape(brand)}(?![a-z0-9])", story_low
            ):
                off_idxs.add(idx)
                break
    # Lan sang shot liền kề (±2) nếu cùng nhắc 'xe điện' lệch chủ đề với brand vừa bắt
    if off_idxs and "xe điện" not in story_low:
        for idx, sh in enumerate(shots):
            if "xe điện" in (sh.source_transcript or "").lower() and any(
                abs(idx - oi) <= 2 for oi in off_idxs
            ):
                off_idxs.add(idx)
    return [shots[i].shot_id.upper() for i in sorted(off_idxs)]


def _clean_text(text: str, max_chars: int = 240) -> str:
    cleaned = _FORBIDDEN_TECH_TOKEN_RE.sub("", strip_voice_noise(text or ""))
    cleaned = " ".join(re.sub(r"\s+([,.;:!?])", r"\1", cleaned).split()).strip(" -:;,")
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1].rsplit(" ", 1)[0].strip()
    return (cut if len(cut) >= max(8, max_chars // 3) else cleaned[:max_chars]).rstrip(" ,;:-")


def compute_tile_dhash64(img: Image.Image) -> int:
    """Tính dHash 64-bit phục vụ khử trùng lặp hình ảnh toàn cục."""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    try:
        arr = np.asarray(small, dtype=np.int16)
    finally:
        small.close()
    bits = (arr[:, 1:] > arr[:, :-1]).flatten()
    val = 0
    for b in bits:
        val = (val << 1) | int(bool(b))
    return val


def dhash_hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def is_white_logo_slide_tile(img: Image.Image) -> bool:
    """Nhận diện slide nền trắng tinh / màn đen rỗng."""
    small = img.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
    try:
        arr = np.asarray(small, dtype=np.float32)
    finally:
        small.close()
    luma = np.mean(arr, axis=2)
    chroma = np.max(arr, axis=2) - np.min(arr, axis=2)
    mean_luma = float(np.mean(luma))
    if (
        float(np.mean(luma > 225.0)) >= 0.72
        and mean_luma >= 200.0
        and float(np.mean(chroma)) < 34.0
    ):
        return True
    return mean_luma <= 14.0 and float(np.std(luma)) <= 12.0


def sample_shot_mid_tile(
    source_path: Path, t_sec: float, w: int = 240, h: int = 160
) -> Image.Image:
    """Trích 1 khung JPEG/RGB từ `source_path` tại `t_sec` bằng FFmpeg (clamp 1 thread)."""
    arr = extract_frame_rgb(
        source_path, t_sec, width=w, height=h, scale_mode="pad", flags="bilinear", timeout=8.0
    )
    if arr is not None:
        return Image.fromarray(arr, mode="RGB")
    return Image.new("RGB", (w, h), (18, 22, 30))


def dedupe_visual_shots(
    source_path: Path | None, shots: Sequence[ShotInfo], *, dhash_threshold: int = 10
) -> list[ShotInfo]:
    """Gán `visual_cluster_id` cho các shot trùng lặp dHash."""
    if not shots:
        return []
    tiles: list[Image.Image | None] = []
    if source_path is not None and Path(source_path).is_file():
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            tiles = list(
                pool.map(lambda s: sample_shot_mid_tile(Path(source_path), s.mid, 160, 120), shots)
            )
    else:
        tiles = [None] * len(shots)

    clusters: list[int] = []
    out: list[ShotInfo] = []
    try:
        for idx, (sh, tile) in enumerate(zip(shots, tiles, strict=True)):
            if tile is None:
                out.append(
                    sh.model_copy(
                        update={"visual_cluster_id": sh.visual_cluster_id or f"C{idx + 1:02d}"}
                    )
                )
                continue
            dh = compute_tile_dhash64(tile)
            cid = next(
                (
                    f"C{ci + 1:02d}"
                    for ci, ref in enumerate(clusters)
                    if dhash_hamming(dh, ref) <= dhash_threshold
                ),
                None,
            )
            if cid is None:
                clusters.append(dh)
                cid = f"C{len(clusters):02d}"
            out.append(sh.model_copy(update={"visual_cluster_id": cid}))
    finally:
        for t in tiles:
            if t is not None:
                t.close()
    return out


def extract_timestamped_contact_sheet(
    video_path: Path, out_path: Path, max_frames: int = 24
) -> ContactSheetMeta:
    """Rút đều 16–24 khung hình, vẽ nhãn `[XX.Xs]` và ghép ảnh lưới <= 1600px."""
    src = Path(video_path)
    dur = probe_media_info(src).duration_s or 5.0
    count = (
        min(max(1, min(36, int(max_frames))), max(16, int(round(dur))))
        if max_frames >= 16
        else max_frames
    )
    cols = 6 if count > 16 else 4
    tile_w = 240 if cols == 6 else 320
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="viralls_cs_") as tmp:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(src),
                "-vf",
                f"fps={count / max(dur, 0.25):.5f}:start_time=0,scale={tile_w}:-2:flags=lanczos",
                "-frames:v",
                str(count),
                str(Path(tmp) / "f_%03d.png"),
            ],
            timeout=90.0,
        )
        frames = sorted(Path(tmp).glob("f_*.png"))
        if not frames:
            raise RuntimeError(f"Không trích được khung từ {src}")
        with Image.open(frames[0]) as s0:
            tile_h = max(64, s0.height)
        rows = max(1, math.ceil(len(frames) / cols))
        canvas = Image.new("RGB", (cols * tile_w, rows * tile_h), (11, 13, 18))
        font = load_cached_font(_FONT_BOLD if _FONT_BOLD.is_file() else None, 15)
        timestamps: list[float] = []
        for idx, fp in enumerate(frames):
            ts = round((idx / max(1, len(frames) - 1)) * dur if len(frames) > 1 else 0.0, 2)
            timestamps.append(ts)
            with Image.open(fp) as im:
                tile = im.convert("RGB")
                if tile.size != (tile_w, tile_h):
                    tile = tile.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                d = ImageDraw.Draw(tile)
                badge = f"[{ts:.1f}s]"
                bx = d.textbbox((0, 0), badge, font=font)
                d.rounded_rectangle(
                    (6, 6, 18 + bx[2] - bx[0], 14 + bx[3] - bx[1]),
                    radius=5,
                    fill=(11, 13, 18),
                    outline=(250, 204, 21),
                    width=1,
                )
                d.text((12, 9), badge, font=font, fill=(250, 204, 21))
                canvas.paste(tile, ((idx % cols) * tile_w, (idx // cols) * tile_h))
                tile.close()
        canvas.save(out, format="JPEG", quality=85, optimize=True)
        canvas.close()
    return ContactSheetMeta(
        image_path=out,
        width=cols * tile_w,
        height=rows * tile_h,
        cols=cols,
        rows=rows,
        frame_count=len(timestamps),
        duration_sec=round(dur, 3),
        timestamps_sec=timestamps,
    )


def extract_shot_contact_sheet(
    video_path: Path, shots: Sequence[ShotInfo], out_path: Path, *, max_per_page: int = 36
) -> ContactSheetMeta:
    """Rút đúng 1 khung giữa mỗi shot có nhãn `[Sxx · start-end]`, tự gán `visual_cluster_id`."""
    src = Path(video_path)
    dur = probe_media_info(src).duration_s or (shots[-1].end if shots else 5.0)
    if not shots:
        return extract_timestamped_contact_sheet(src, out_path)
    info = probe_media_info(src)
    tile_w = 240
    tile_h = max(
        120, min(320, int(round(tile_w * ((info.height or 9) / max(1, info.width or 16)))))
    )
    tile_h += tile_h % 2
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        tiles = list(pool.map(lambda s: sample_shot_mid_tile(src, s.mid, tile_w, tile_h), shots))

    clusters: list[int] = []
    shot_clusters: dict[str, str] = {}
    auto_banned: list[str] = []
    for sh, tile in zip(shots, tiles, strict=True):
        dh = compute_tile_dhash64(tile)
        cid = next(
            (f"C{ci + 1:02d}" for ci, ref in enumerate(clusters) if dhash_hamming(dh, ref) <= 10),
            None,
        )
        if cid is None:
            clusters.append(dh)
            cid = f"C{len(clusters):02d}"
        shot_clusters[sh.shot_id] = cid
        if is_white_logo_slide_tile(tile):
            auto_banned.append(sh.shot_id)

    font = load_cached_font(_FONT_BOLD if _FONT_BOLD.is_file() else None, 13)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    pages: list[Path] = []
    w0 = h0 = cols0 = rows0 = 0
    for p_idx in range(math.ceil(len(shots) / max_per_page)):
        sub_s = shots[p_idx * max_per_page : (p_idx + 1) * max_per_page]
        sub_t = tiles[p_idx * max_per_page : (p_idx + 1) * max_per_page]
        cols = min(6, max(2, len(sub_s)))
        rows = max(1, math.ceil(len(sub_s) / cols))
        sheet = Image.new("RGB", (cols * tile_w, rows * tile_h), (11, 13, 18))
        for i, (sh, tile) in enumerate(zip(sub_s, sub_t, strict=True)):
            d = ImageDraw.Draw(tile)
            lbl = f"[{sh.shot_id} · {sh.start:.1f}-{sh.end:.1f}s]"
            bx = d.textbbox((0, 0), lbl, font=font)
            d.rounded_rectangle(
                (4, 4, 14 + bx[2] - bx[0], 10 + bx[3] - bx[1]),
                radius=4,
                fill=(11, 13, 18),
                outline=(250, 204, 21),
                width=1,
            )
            d.text((9, 6), lbl, font=font, fill=(250, 204, 21))
            sheet.paste(tile, ((i % cols) * tile_w, (i // cols) * tile_h))
        dest_p = out if p_idx == 0 else out.with_name(f"{out.stem}_p{p_idx + 1}{out.suffix}")
        sheet.save(dest_p, format="JPEG", quality=84, optimize=True)
        if p_idx == 0:
            w0, h0, cols0, rows0 = sheet.width, sheet.height, cols, rows
        sheet.close()
        pages.append(dest_p)
    for t in tiles:
        t.close()
    return ContactSheetMeta(
        image_path=pages[0],
        extra_image_paths=pages[1:],
        width=w0,
        height=h0,
        cols=cols0,
        rows=rows0,
        frame_count=len(shots),
        duration_sec=round(dur, 3),
        timestamps_sec=[round(s.mid, 2) for s in shots],
        shot_ids=[s.shot_id for s in shots],
        shot_clusters=shot_clusters,
        auto_banned_shot_ids=auto_banned,
    )


def _resolve_key_pool(api_key: str | None = None, workspace_dir: Path | None = None) -> list[str]:
    return resolve_gemini_key_pool(api_key=api_key, workspace_dir=workspace_dir)


def _post_gemini_raw_with_fallback(
    payload: dict[str, Any],
    *,
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 60.0,
) -> tuple[str, str]:
    return post_gemini_raw_with_fallback(
        payload,
        models=resolve_viralls_director_model(director_model),
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=timeout,
    )


def _post_gemini_with_fallback(
    payload: dict[str, Any],
    *,
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 60.0,
) -> tuple[dict[str, Any], str]:
    return post_gemini_json_with_fallback(
        payload,
        models=resolve_viralls_director_model(director_model),
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=timeout,
    )


def _post_gemini_text_with_fallback(
    prompt: str,
    *,
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    temperature: float = 0.65,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 55.0,
) -> tuple[str, str]:
    return post_gemini_text_with_fallback(
        prompt,
        models=resolve_viralls_director_model(director_model),
        temperature=temperature,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=timeout,
    )


def _encode_cs_b64(path: Path) -> str:
    raw = path.read_bytes()
    if len(raw) <= 550_000:
        return base64.b64encode(raw).decode("ascii")
    with Image.open(io.BytesIO(raw)) as im:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=75, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")


_PROSE_WORD_BUDGETS: dict[TargetDurationPreset, str] = {
    "short_30s": "65–85",
    "short_45s": "95–120",
    "standard_65s": "110–135",
    "story_100s": "150–185",
    "deep_180s": "210–255",
}


def extract_clean_facts(
    source_meta: SourceMeta,
    duration_sec: float,
    transcript: str,
    *,
    topic_prompt: str = "",
    story_angle: str = "",
    context_notes: str = "",
    reference_snippets: str = "",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    """Bước A: Rút sự thật, chuẩn hóa thực thể chính & dọn lỗi chính tả auto-caption (0 bịa)."""
    clean_tr = filter_chapter_transcript(transcript) or transcript
    climax_txt = (
        "\n".join(f"- {f}" for f in (source_meta.climax_facts or [])) or "(chưa có climax tóm tắt)"
    )
    user_focus = (
        story_angle
        or source_meta.story_angle
        or topic_prompt
        or source_meta.topic_prompt
        or context_notes
    ).strip()
    angle_txt = (story_angle or source_meta.story_angle or "(tự chọn góc đắt nhất)").strip()
    topic_txt = (topic_prompt or source_meta.topic_prompt or "(không)").strip()
    prompt = (
        "Bạn là Chuyên gia Kiểm chứng Sự thật & Chuẩn hóa Thực thể (Bước A/3).\n"
        f"- Chủ đề / Câu chat: {topic_txt}\n"
        f"- Góc khai thác chính: {angle_txt}\n"
        f"- Tiêu đề nguồn: {source_meta.original_title or 'Không rõ'} (dài {duration_sec:.1f}s)\n"
        f"- Ghi chú bối cảnh: {context_notes[:800] or '(không)'}\n"
        f"- Tham khảo thêm: {reference_snippets[:1000] or '(không)'}\n"
        f"- Climax tóm tắt:\n{climax_txt}\n"
        f"- Phụ đề thô từ video nguồn:\n{clean_tr[:6500] or '(không có phụ đề)'}\n\n"
        "NHIỆM VỤ BẮT BUỘC:\n"
        "1) Dọn lỗi chính tả ASR phổ biến (vd 'đề và' -> giữ tua/mở vòng tua/số S, "
        "'icon' -> chế độ ECON, 'philip' -> facelift, 'vô cấp' -> CVT); "
        "CẤM TUYỆT ĐỐI BỊA ĐẶT tính năng hoặc thông số không tồn tại ngoài đời "
        "nếu từ khóa ASR bị nhiễu không chắc chắn — bỏ qua chi tiết mờ.\n"
        "2) Xác định `central_subject`: tên thực thể chính chuẩn xác bằng tiếng Anh/quốc tế "
        "để tìm ảnh thật (vd 'Honda CR-V', 'Toyota Camry 2022').\n"
        f"3) Đề xuất 1 `core_thesis` sắc nét gắn với "
        f"'{user_focus or source_meta.original_title}', "
        "4–5 `verified_facts` đắt giá nhất (kèm `timestamp_sec`), "
        "1–2 `tradeoffs_or_twist` (mặt trái/đánh đổi thật), "
        "và 0–2 `punchy_quote_candidates` (BẮT BUỘC là câu nói/mệnh đề HOÀN CHỈNH trọn nghĩa "
        "trong nguồn, dài `1.8s–3.8s`, KHÔNG cắt ngang giữa từ hay lửng cụm danh từ như "
        "'...của người', kèm `start_sec`, `end_sec`, `lead_in_hint`).\n"
        'Trả JSON object: {"central_subject":"...","core_thesis":"...",'
        '"false_expectation_setup":"...",'
        '"verified_facts":[{"id":"F1","fact":"...","timestamp_sec":0.0,"source_evidence":"00:12"}],'
        '"tradeoffs_or_twist":["..."],'
        '"punchy_quote_candidates":[{"quote":"...","start_sec":0.0,"end_sec":3.0,"lead_in_hint":"..."}]}'
    )
    return _post_gemini_with_fallback(
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        },
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=50.0,
    )


def draft_spoken_narrative(
    clean_facts: dict[str, Any],
    duration_sec: float,
    *,
    tone: str = "shock_twist",
    narrative_mode: NarrativeMode = "truth_decode",
    target_duration_preset: TargetDurationPreset = "standard_65s",
    topic_prompt: str = "",
    story_angle: str = "",
    context_notes: str = "",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, str]:
    """Bước B: Viết văn nói kể chuyện thuần túy tiếng Việt (0 JSON, 0 schema ràng buộc)."""
    _ = duration_sec
    word_budget = _PROSE_WORD_BUDGETS.get(target_duration_preset, "105–135")
    facts_txt = "\n".join(
        f"- {f.get('fact', '')}"
        for f in (clean_facts.get("verified_facts") or [])
        if isinstance(f, dict)
    )
    twists_txt = "\n".join(f"- {t}" for t in (clean_facts.get("tradeoffs_or_twist") or []) if t)
    quotes_txt = "\n".join(
        f'- "{q.get("quote", "")}" ({q.get("lead_in_hint", "")})'
        for q in (clean_facts.get("punchy_quote_candidates") or [])[:1]
        if isinstance(q, dict) and q.get("quote")
    )
    focus_lbl = (story_angle or topic_prompt or context_notes or "(tự nhiên)").strip()
    tone_guide = _TONE_GUIDES.get(tone, _TONE_GUIDES["shock_twist"])
    prompt = (
        "Bạn là Reviewer & Người kể chuyện Short Video (Bước B/3).\n"
        f"Viết 1 đoạn văn nói tiếng Việt liền mạch ({word_budget} từ) để đọc thành tiếng "
        "(KHÔNG trả JSON, KHÔNG gạch đầu dòng, KHÔNG tiêu đề, KHÔNG chú thích tông giọng).\n"
        f"- Thực thể chính: {clean_facts.get('central_subject', '')}\n"
        f"- Luận điểm trung tâm: {clean_facts.get('core_thesis', '')}\n"
        f"- Chủ đề / Góc khai thác: {focus_lbl}\n"
        f"- Giọng kể ({tone} / {narrative_mode}): {tone_guide}\n"
        f"- Dữ kiện đã kiểm chứng:\n{facts_txt or '(không)'}\n"
        f"- Mặt trái / Đánh đổi:\n{twists_txt or '(không)'}\n"
        + (
            f"- Câu trích dẫn gốc đắt giá (nên có câu dẫn mồi trước nó):\n{quotes_txt}\n"
            if quotes_txt
            else ""
        )
        + "\nCẤU TRÚC KỂ CHUYỆN TỰ NHIÊN BẮT BUỘC:\n"
        "1) Mở bài (1–2 câu): Đặt thẳng bài toán hoặc nghịch lý khiến người xem khựng lại.\n"
        "2) Thân bài (2–3 câu): Chỉ chọn 1–2 bằng chứng đắt giá nhất có cầu nối cảm xúc tự nhiên "
        "(CẤM liệt kê > 3 thông số kỹ thuật rời rạc kiểu đọc brochure!).\n"
        "3) Cú lật / Mặt trái (1–2 câu): Chỉ rõ cái giá phải trả hoặc góc ít người để ý.\n"
        "4) Chốt hạ (1 câu thật gọn 9–14 từ, TUYỆT ĐỐI <= 16 từ): "
        "Kết luận dứt khoát AI NÊN CHỌN và AI NÊN CÂN NHẮC/TRÁNH "
        "(CẤM sáo ngữ rỗng như 'bóc trần sự thật', 'cú ngã đau đớn', 'bài học đắt giá').\n"
        "5) KHÓA SỐ LIỆU TUYỆT ĐỐI: Mọi con số kèm đơn vị (giá tiền, năm tuổi, dung tích, "
        "mức tiêu thụ xăng, chi phí bảo dưỡng/sửa chữa) BẮT BUỘC trích chính xác 100% từ "
        "`Dữ kiện đã kiểm chứng`; CẤM tự làm tròn, phóng đại hay đổi bậc đơn vị "
        "(vd '400 triệu' thành '40 triệu')."
    )
    return _post_gemini_text_with_fallback(
        prompt,
        director_model=director_model,
        temperature=0.65,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=50.0,
    )


def segment_to_story_plan(
    clean_facts: dict[str, Any],
    spoken_narrative: str,
    source_meta: SourceMeta,
    duration_sec: float,
    *,
    narrative_mode: NarrativeMode,
    tone: str = "shock_twist",
    target_duration_preset: TargetDurationPreset = "standard_65s",
    callout_reveal_mode: CalloutRevealMode = "off",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    extra_feedback: str = "",
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    """Bước C: Chia văn nói đã chốt sang `TruthAnchor` beats + query ảnh khóa thực thể chính."""
    _eff_p, cfg, _capped = compute_density_capped_preset(spoken_narrative, target_duration_preset)
    subject = str(clean_facts.get("central_subject") or source_meta.original_title or "").strip()
    verified_json = json.dumps(clean_facts.get("verified_facts") or [], ensure_ascii=False)
    tw_json = json.dumps(clean_facts.get("tradeoffs_or_twist") or [], ensure_ascii=False)
    prompt = (
        f"Đạo diễn Phân cảnh Bước C/3 ({tone} | {narrative_mode} | {target_duration_preset}).\n"
        f"- Thực thể chính khóa Wikimedia (`central_subject`): `{subject}`\n"
        f"- Luận điểm chính: {clean_facts.get('core_thesis', '')}\n"
        f"- Verified facts: {verified_json}\n"
        f"- Mặt trái / Đánh đổi: {tw_json}\n"
        "- VĂN NÓI ĐÃ CHỐT (CHỈ chia nguyên văn hoặc biên tập nhẹ cho vừa 10–18 từ/beat, "
        "giữ đúng mạch hook -> chứng cứ -> lật -> chốt AI NÊN CHỌN/TRÁNH):\n"
        f'"""{spoken_narrative}"""\n\n'
        "LUẬT BẮT BUỘC:\n"
        f"1) Lập `story_blueprint`: `narrative_mode`, `central_subject` (`{subject}`), "
        "`false_expectation_setup`, `verified_facts`, `real_truth_payoff`, `closing_punch`.\n"
        f"2) Chia {cfg['min_beats']}–{cfg['max_beats']} beats (tối thiểu 5 beats), tuần tự 5 ô: "
        "`hook_bait` == 1 -> `setup_misdirect` >= 1 -> `tension_clue` >= 1 -> "
        "`twist_reveal` >= 1 -> `closing_payoff` == 1.\n"
        "3) Ô 5 `closing_payoff.voice` ngắn gọn 9–14 từ (TUYỆT ĐỐI <= 16 từ), "
        "chốt rõ ai nên chọn / tránh; "
        "`tension_clue` và `twist_reveal` gắn `fact_ids` thật.\n"
        f"4) Mọi `broll_entity_en` và `broll_query` dùng ảnh tư liệu PHẢI chứa `{subject}` "
        "(cấm query chung chung như 'car gauge', 'old car').\n"
        f"5) Tối đa {cfg['max_intensity_5']} beat intensity=5"
        + (", KHÔNG dùng `freeze_red_callout`." if callout_reveal_mode == "off" else ".")
        + "\nTrả JSON gồm `story_blueprint`, `headline_text` (<=54 ký tự), `thumbnail_hook`, "
        "`hero_beat_id`, `beats` (id, slot_type, beat_role, fact_ids, intensity, voice, "
        "stat_callout [tùy chọn, CHỈ 1–2 beat tension_clue/twist_reveal, <=16 ký tự IN HOA từ "
        "số liệu đã kiểm chứng, vd '400 TRIỆU', '11L / 100KM'], "
        "visual_intent, broll_entity_en, broll_query, impact_fx, sfx_query)."
        "\nMọi con số + đơn vị trong `voice` và `stat_callout` PHẢI khớp 100% với `Verified facts`."
    )
    if extra_feedback:
        prompt = f"{prompt}\n\nSỬA LẠI NGAY:\n{extra_feedback}"
    return _post_gemini_with_fallback(
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
        },
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=55.0,
    )


def _canonicalize_unit(raw_unit: str) -> tuple[str, str]:
    folded = fold_plain_vi(raw_unit or "")
    for pat, canon, display in _UNIT_CANON_MAP:
        if re.fullmatch(pat, folded):
            return canon, display
    if folded == "l":
        return "lit", "lít"
    return folded, (raw_unit or "").strip()


def _parse_vi_int_tokens(tokens: Sequence[str]) -> float | None:
    if not tokens:
        return None
    val = 0
    cur = 0
    saw = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "ruoi" and saw:
            if val >= 100 and cur == 0:
                val += 50
            elif val >= 10 and cur == 0:
                val += 5
            else:
                return float(val + cur) + 0.5
            i += 1
            continue
        if tok == "tram":
            num = cur if cur > 0 else 1
            val += num * 100
            cur = 0
            saw = True
        elif tok == "muoi":
            if cur > 0:
                val += cur * 10
                cur = 0
            else:
                val += 10
            saw = True
        elif tok == "chuc":
            num = cur if cur > 0 else 1
            val += num * 10
            cur = 0
            saw = True
        elif tok in ("le", "linh"):
            saw = True
        elif tok in _VI_ONES_MAP:
            cur = _VI_ONES_MAP[tok]
            saw = True
        else:
            return None
        i += 1
    return float(val + cur) if saw else None


def _parse_vi_number_words(phrase: str) -> float | None:
    toks = fold_plain_vi(phrase).split()
    if not toks:
        return None
    if "phay" in toks:
        idx = toks.index("phay")
        left = _parse_vi_int_tokens(toks[:idx])
        right = _parse_vi_int_tokens(toks[idx + 1 :])
        if left is None or right is None or right < 0:
            return None
        dec_str = str(int(round(right)))
        return left + int(dec_str) / (10.0 ** len(dec_str))
    return _parse_vi_int_tokens(toks)


def _format_vi_int(n: int) -> str:
    if n < 0:
        return str(n)
    if n < 10:
        return _VI_ONES_WORD[n]
    if n < 20:
        rem = n - 10
        if rem == 0:
            return "mười"
        if rem == 5:
            return "mười lăm"
        return f"mười {_VI_ONES_WORD[rem]}"
    if n < 100:
        tens, rem = divmod(n, 10)
        base = f"{_VI_ONES_WORD[tens]} mươi"
        if rem == 0:
            return base
        if rem == 1:
            return f"{base} mốt"
        if rem == 5:
            return f"{base} lăm"
        return f"{base} {_VI_ONES_WORD[rem]}"
    if n < 1000:
        hundreds, rem = divmod(n, 100)
        base = f"{_VI_ONES_WORD[hundreds]} trăm"
        if rem == 0:
            return base
        if rem < 10:
            return f"{base} lẻ {_VI_ONES_WORD[rem]}"
        return f"{base} {_format_vi_int(rem)}"
    return str(n)


def _format_vi_number_words(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return _format_vi_int(int(round(val)))
    whole = int(val)
    frac_s = f"{val - whole:.2f}".rstrip("0").split(".")[1]
    if frac_s == "5":
        return f"{_format_vi_int(whole)} rưỡi"
    return f"{_format_vi_int(whole)} phẩy {_format_vi_int(int(frac_s))}"


def _format_digit_number(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def _extract_numeric_mentions(text: str) -> list[dict[str, Any]]:
    """Trích các cụm `(value, unit, is_word, start, end, raw)` từ văn bản tiếng Việt."""
    mentions: list[dict[str, Any]] = []
    used_spans: list[tuple[int, int]] = []
    for m in _DIGIT_NUM_UNIT_RE.finditer(text or ""):
        raw_num = m.group(1).replace(",", ".")
        try:
            val = float(raw_num)
        except ValueError:
            continue
        unit, disp = _canonicalize_unit(m.group(2))
        if val <= 0:
            continue
        used_spans.append((m.start(), m.end()))
        mentions.append(
            {
                "value": val,
                "unit": unit,
                "display_unit": disp,
                "is_word": False,
                "start": m.start(),
                "end": m.end(),
                "raw": m.group(0),
            }
        )
    for m in _VI_WORD_NUM_UNIT_RE.finditer(text or ""):
        if any(not (m.end() <= s0 or m.start() >= s1) for s0, s1 in used_spans):
            continue
        val = _parse_vi_number_words(m.group(1))
        if val is None or val <= 0:
            continue
        unit, disp = _canonicalize_unit(m.group(2))
        used_spans.append((m.start(), m.end()))
        mentions.append(
            {
                "value": val,
                "unit": unit,
                "display_unit": disp,
                "is_word": True,
                "start": m.start(),
                "end": m.end(),
                "raw": m.group(0),
            }
        )
    mentions.sort(key=lambda item: int(item["start"]))
    return mentions


def _find_magnitude_anchor(val: float, anchors: Sequence[float]) -> float | None:
    for anc in anchors:
        if anc <= 0:
            continue
        if abs(val - anc) / max(1.0, anc) <= 0.02:
            return None
    for k in (10.0, 0.1, 100.0, 0.01):
        scaled = val * k
        for anc in anchors:
            if anc > 0 and abs(scaled - anc) / anc <= 0.02:
                return anc
    return None


def validate_numeric_consistency(
    clean_facts: dict[str, Any] | None,
    beats: Sequence[VirallsBeat],
    *,
    transcript: str = "",
    extra_sources: Sequence[str] = (),
    auto_repair: bool = True,
) -> tuple[list[VirallsBeat], list[dict[str, Any]], list[dict[str, Any]]]:
    """Khóa nhất quán số liệu + đơn vị giữa `verified_facts` và beat; tự sửa lỗi trượt bậc."""
    fact_texts: list[str] = []
    if isinstance(clean_facts, dict):
        for k in ("central_subject", "core_thesis", "false_expectation_setup"):
            if clean_facts.get(k):
                fact_texts.append(str(clean_facts[k]))
        for vf in clean_facts.get("verified_facts") or ():
            if isinstance(vf, dict):
                fact_texts.append(str(vf.get("fact") or ""))
            elif isinstance(vf, str):
                fact_texts.append(vf)
        for tw in clean_facts.get("tradeoffs_or_twist") or ():
            if tw:
                fact_texts.append(str(tw))
        for pq in clean_facts.get("punchy_quote_candidates") or ():
            if isinstance(pq, dict) and pq.get("quote"):
                fact_texts.append(str(pq["quote"]))

    fact_anchors: dict[str, list[float]] = {}
    for txt in fact_texts:
        for m in _extract_numeric_mentions(txt):
            fact_anchors.setdefault(m["unit"], []).append(float(m["value"]))

    src_anchors: dict[str, list[float]] = {k: list(v) for k, v in fact_anchors.items()}
    for txt in [transcript, *extra_sources]:
        for m in _extract_numeric_mentions(txt or ""):
            src_anchors.setdefault(m["unit"], []).append(float(m["value"]))

    beat_unit_vals: dict[str, list[float]] = {}
    for b in beats:
        for m in _extract_numeric_mentions(b.voice or ""):
            beat_unit_vals.setdefault(m["unit"], []).append(float(m["value"]))

    repairs: list[dict[str, Any]] = []
    out_beats: list[VirallsBeat] = list(beats)

    def _scan_violations(
        cur_beats: Sequence[VirallsBeat],
        *,
        apply_fix: bool,
    ) -> tuple[list[VirallsBeat], list[dict[str, Any]]]:
        viols: list[dict[str, Any]] = []
        next_beats: list[VirallsBeat] = []
        for b in cur_beats:
            voice = b.voice or ""
            mentions = _extract_numeric_mentions(voice)
            edits: list[tuple[int, int, str, dict[str, Any]]] = []
            for m in mentions:
                unit = str(m["unit"])
                val = float(m["value"])
                known_src = src_anchors.get(unit, [])
                if any(abs(val - k) / max(1.0, k) <= 0.02 for k in known_src):
                    continue
                pool = known_src or beat_unit_vals.get(unit, [])
                mag_anc = _find_magnitude_anchor(val, pool)
                if mag_anc is not None:
                    v_info = {
                        "beat_id": b.id,
                        "kind": "magnitude_drift",
                        "unit": unit,
                        "found_raw": m["raw"],
                        "found_value": val,
                        "expected_value": mag_anc,
                    }
                    viols.append(v_info)
                    if apply_fix:
                        num_str = (
                            _format_vi_number_words(mag_anc)
                            if m["is_word"]
                            else _format_digit_number(mag_anc)
                        )
                        tail_u = m["raw"].split(None)[-1] if " " in m["raw"] else m["display_unit"]
                        rep_str = f"{num_str} {m['display_unit'] or tail_u}".strip()
                        edits.append((int(m["start"]), int(m["end"]), rep_str, v_info))
                elif unit in _SENSITIVE_NUMERIC_UNITS and fact_anchors.get(unit):
                    viols.append(
                        {
                            "beat_id": b.id,
                            "kind": "unanchored_number",
                            "unit": unit,
                            "found_raw": m["raw"],
                            "found_value": val,
                            "expected_pool": fact_anchors[unit],
                        }
                    )
            if apply_fix and edits:
                fixed = voice
                for s0, s1, rep_str, v_info in sorted(edits, key=lambda x: x[0], reverse=True):
                    fixed = fixed[:s0] + rep_str + fixed[s1:]
                    repairs.append({**v_info, "repaired_to": rep_str})
                next_beats.append(b.model_copy(update={"voice": fixed}))
            else:
                next_beats.append(b)
        return next_beats, viols

    out_beats, initial_viols = _scan_violations(out_beats, apply_fix=auto_repair)
    if auto_repair and initial_viols:
        out_beats, final_viols = _scan_violations(out_beats, apply_fix=False)
        return out_beats, final_viols, repairs
    return out_beats, initial_viols, repairs


def _is_complete_quote_clause(quote_text: str) -> bool:
    txt = (quote_text or "").strip()
    if not txt:
        return True
    if txt.endswith(("...", "…", ",", ";", "-", ":")):
        return False
    words = fold_plain_vi(txt).split()
    if len(words) < 4:
        return False
    return words[-1] not in _DANGLING_QUOTE_WORDS


def _detect_local_pause_intervals(
    source_path: Path,
    win_start: float,
    win_end: float,
    *,
    silence_db: float = -32.0,
    min_pause_s: float = 0.12,
) -> tuple[list[tuple[float, float]], list[float], float]:
    """Đo khoảng lặng cục bộ (`rms <= -32 dB` dài `>= 120ms`) quanh biên câu trên `source.mp4`."""
    span = max(0.2, float(win_end) - float(win_start))
    sr = 16000
    tmp_wav: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tmp_wav = Path(tf.name)
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-ss",
                f"{max(0.0, float(win_start)):.3f}",
                "-t",
                f"{span:.3f}",
                "-i",
                str(source_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(sr),
                "-c:a",
                "pcm_s16le",
                str(tmp_wav),
            ],
            timeout=20.0,
        )
        raw = tmp_wav.read_bytes()
        if len(raw) <= 44:
            return [], [], 0.01
        pcm = np.frombuffer(raw[44:], dtype=np.int16).astype(np.float32) / 32768.0
    except Exception:
        return [], [], 0.01
    finally:
        if tmp_wav is not None:
            tmp_wav.unlink(missing_ok=True)

    win_n = max(160, int(0.02 * sr))
    hop_n = max(80, int(0.01 * sr))
    if len(pcm) < win_n:
        return [], [], 0.01
    rms_db: list[float] = []
    for pos in range(0, len(pcm) - win_n + 1, hop_n):
        val = float(np.sqrt(np.mean(pcm[pos : pos + win_n] ** 2)))
        db = 20.0 * math.log10(max(val, 1e-6))
        rms_db.append(db)

    pauses: list[tuple[float, float]] = []
    run_start: int | None = None
    hop_s = hop_n / float(sr)
    for idx, db in enumerate(rms_db):
        if db <= silence_db:
            if run_start is None:
                run_start = idx
        elif run_start is not None:
            dur_p = (idx - run_start) * hop_s
            if dur_p >= min_pause_s:
                pauses.append((win_start + run_start * hop_s, win_start + idx * hop_s))
            run_start = None
    if run_start is not None:
        dur_p = (len(rms_db) - run_start) * hop_s
        if dur_p >= min_pause_s:
            pauses.append((win_start + run_start * hop_s, win_start + len(rms_db) * hop_s))
    return pauses, rms_db, hop_s


def snap_pause_listen_window(
    source_path: Path | None,
    start_sec: float,
    end_sec: float,
    duration_sec: float,
    *,
    quote_text: str = "",
    transcript: str = "",
    min_dur_s: float = 1.8,
    max_dur_s: float = 3.8,
) -> tuple[float, float] | None:
    """Căn `[src_start, src_end]` của `pause_listen` theo khoảng nghỉ thật; trả `None` nếu cụt."""
    _ = transcript
    if not _is_complete_quote_clause(quote_text):
        return None
    dur = float(duration_sec or 0.0)
    if dur < min_dur_s or start_sec < 0.0 or start_sec >= dur - min_dur_s * 0.7:
        return None
    raw_end = end_sec if end_sec > start_sec else (start_sec + 2.6)

    if source_path is None or not Path(source_path).is_file():
        if raw_end - start_sec < min_dur_s or raw_end - start_sec > max_dur_s:
            return None
        return round(start_sec, 2), round(min(dur, raw_end), 2)

    w0 = max(0.0, start_sec - 1.5)
    w1 = min(dur, raw_end + 2.0)
    pauses, rms_db, hop_s = _detect_local_pause_intervals(Path(source_path), w0, w1)
    if not rms_db:
        # Video kiểm thử tổng hợp không có track audio -> chỉ khóa câu hoàn chỉnh & [min, max]
        if raw_end - start_sec < min_dur_s or raw_end - start_sec > max_dur_s:
            return None
        return round(start_sec, 2), round(min(dur, raw_end), 2)
    if not pauses and start_sec > 0.15 and raw_end < dur - 0.15:
        return None

    cand_starts: list[float] = []
    if start_sec <= 0.15:
        cand_starts.append(0.0)
    for _ps, pe in pauses:
        s_pt = max(0.0, pe - 0.04)
        if start_sec - 1.2 <= s_pt <= start_sec + 0.9:
            cand_starts.append(s_pt)
    cand_ends: list[float] = []
    if raw_end >= dur - 0.2:
        cand_ends.append(dur)
    for ps, _pe in pauses:
        e_pt = min(dur, ps + 0.06)
        if raw_end - 0.8 <= e_pt <= raw_end + 1.5:
            cand_ends.append(e_pt)

    best_pair: tuple[float, float] | None = None
    best_cost = 1e9
    for cs in cand_starts:
        for ce in cand_ends:
            span = ce - cs
            if span < min_dur_s or span > max_dur_s:
                continue
            i0 = max(0, int(round((cs - w0) / hop_s)))
            i1 = min(len(rms_db), int(round((ce - w0) / hop_s)))
            if i1 > i0:
                seg_db = rms_db[i0:i1]
                active_ratio = sum(1 for v in seg_db if v > -26.0) / float(len(seg_db))
                if active_ratio < 0.15:
                    continue
            cost = abs(cs - start_sec) + abs(ce - raw_end)
            if cost < best_cost:
                best_cost = cost
                best_pair = (round(cs, 2), round(ce, 2))
    return best_pair


def check_pause_listen_boundaries(
    beats: Sequence[VirallsBeat],
    source_path: Path | None,
) -> dict[str, Any]:
    """Kiểm định 100% beat `pause_listen` đều trọn câu `1.8s–3.8s` và nằm sát khoảng nghỉ thật."""
    pause_beats = [b for b in beats if b.orig_audio_mode == "pause_listen"]
    issues: list[str] = []
    for b in pause_beats:
        span = round(float(b.src_end) - float(b.src_start), 3)
        if span < 1.8 - 1e-6 or span > 3.8 + 1e-6:
            issues.append(f"{b.id}:span={span:.2f}s ngoài [1.8,3.8]")
            continue
        q_raw = re.sub(r"^Dẫn chứng gốc:\s*", "", b.visual_intent or "").strip()
        if q_raw and not _is_complete_quote_clause(q_raw):
            issues.append(f"{b.id}:quote_cụt_lửng")
            continue
        if source_path is not None and Path(source_path).is_file():
            w0 = max(0.0, float(b.src_start) - 0.35)
            w1 = float(b.src_end) + 0.35
            pauses, rms_db, _ = _detect_local_pause_intervals(
                Path(source_path), w0, w1, silence_db=-32.0, min_pause_s=0.10
            )
            if rms_db:
                st_ok = float(b.src_start) <= 0.25 or any(
                    abs(pe - float(b.src_start)) <= 0.22 or ps <= float(b.src_start) <= pe + 0.12
                    for ps, pe in pauses
                )
                en_ok = any(
                    abs(ps - float(b.src_end)) <= 0.22 or ps - 0.12 <= float(b.src_end) <= pe
                    for ps, pe in pauses
                )
                if not (st_ok and en_ok):
                    issues.append(f"{b.id}:boundary_no_pause({b.src_start:.2f}-{b.src_end:.2f}s)")
    return {"clean": len(issues) == 0, "count": len(pause_beats), "issues": issues}


def assign_peak_stat_callouts(
    beats: Sequence[VirallsBeat],
    clean_facts: dict[str, Any] | None = None,
) -> list[VirallsBeat]:
    """Gắn tối đa 1–2 huy hiệu số liệu cao trào (`<= 16` ký tự) từ số đã kiểm chứng."""
    _ = clean_facts
    allowed_indices = [
        i
        for i, b in enumerate(beats)
        if b.slot_type in _PEAK_CALLOUT_SLOTS and b.orig_audio_mode != "pause_listen"
    ]
    used_labels: set[str] = set()
    chosen: dict[int, str] = {}

    def _norm_badge(raw: str) -> str | None:
        clean = " ".join((raw or "").strip().upper().split())
        if not clean or len(clean) > 16 or not re.search(r"\d", clean):
            return None
        return clean

    def _derive_from_voice(voice: str) -> str | None:
        for m in _extract_numeric_mentions(voice):
            unit = str(m["unit"])
            val = float(m["value"])
            if unit not in ("trieu", "ty", "lit", "nam", "tuoi", "hp", "van", "km"):
                continue
            num_s = _format_digit_number(val)
            if unit == "lit":
                if "100" in voice and "km" in voice.lower():
                    cand = f"{num_s}L / 100KM"
                else:
                    cand = f"{num_s} LÍT"
            elif unit == "trieu":
                cand = f"{num_s} TRIỆU"
            elif unit == "ty":
                cand = f"{num_s} TỶ"
            elif unit == "nam":
                cand = f"{num_s} NĂM"
            elif unit == "tuoi":
                cand = f"{num_s} TUỔI"
            elif unit == "hp":
                cand = f"{num_s} MÃ LỰC"
            elif unit == "van":
                cand = f"{num_s} VẠN KM"
            else:
                cand = f"{num_s} KM"
            normed = _norm_badge(cand)
            if normed and normed not in used_labels:
                return normed
        return None

    ordered_slots = ("twist_reveal", "tension_clue")
    for sl in ordered_slots:
        if len(chosen) >= 2:
            break
        for idx in allowed_indices:
            b = beats[idx]
            if b.slot_type != sl or idx in chosen:
                continue
            cand = _norm_badge(b.stat_callout or "") or _derive_from_voice(b.voice or "")
            if cand and cand not in used_labels:
                used_labels.add(cand)
                chosen[idx] = cand
                break

    out: list[VirallsBeat] = []
    for i, b in enumerate(beats):
        badge = chosen.get(i)
        if b.orig_audio_mode == "pause_listen" or b.slot_type not in _PEAK_CALLOUT_SLOTS:
            badge = None
        out.append(b.model_copy(update={"stat_callout": badge}))
    return out


def _maybe_insert_pause_listen_quote(
    beats: list[VirallsBeat],
    clean_facts: dict[str, Any],
    source_meta: SourceMeta,
    duration_sec: float,
    *,
    source_path: Path | None = None,
    shots: Sequence[ShotInfo],
    hard_banned: set[str],
    hero_beat_id: str,
) -> tuple[list[VirallsBeat], str]:
    """Cài 1 beat `pause_listen` (1.8–3.8s) neo biên câu thật; bỏ qua nếu thiếu câu trọn."""
    if not beats or not source_meta.source_has_speech or duration_sec < 12.0:
        return beats, hero_beat_id
    if any(b.orig_audio_mode == "pause_listen" for b in beats):
        return beats, hero_beat_id
    cands = [
        q
        for q in (clean_facts.get("punchy_quote_candidates") or [])
        if isinstance(q, dict) and str(q.get("quote") or "").strip()
    ]
    picked: tuple[float, float, str] | None = None
    for q in cands:
        try:
            qs_raw = float(q.get("start_sec") or 0.0)
            qe_raw = float(q.get("end_sec") or (qs_raw + 2.8))
        except (TypeError, ValueError):
            continue
        q_txt = str(q.get("quote") or "").strip()
        snapped = snap_pause_listen_window(
            source_path,
            qs_raw,
            qe_raw,
            duration_sec,
            quote_text=q_txt,
            transcript=source_meta.transcript,
        )
        if snapped is not None:
            picked = (snapped[0], snapped[1], q_txt)
            break
    if picked is None:
        return beats, hero_beat_id
    qs, qe, q_text = picked
    mid_q = (qs + qe) / 2.0
    matched_shots = [
        s.shot_id
        for s in shots
        if s.shot_id.upper() not in hard_banned and s.start <= mid_q <= s.end
    ]
    # Đặt sau beat gần mốc quote (trước closing_payoff) để giữ xuôi chiều & thứ tự ô
    insert_at = 1
    for i, b in enumerate(beats[:-1]):
        if b.src_start <= qs + 0.05:
            insert_at = i + 1
    prev_slot = beats[insert_at - 1].slot_type or "tension_clue"
    next_slot = beats[insert_at].slot_type if insert_at < len(beats) else "closing_payoff"
    quote_slot = "setup_misdirect" if prev_slot == "hook_bait" else prev_slot
    if (
        next_slot in SLOT_ORDER
        and quote_slot in SLOT_ORDER
        and SLOT_ORDER[quote_slot] > SLOT_ORDER[next_slot]
    ):
        quote_slot = next_slot  # type: ignore[assignment]
    quote_beat = VirallsBeat(
        id="b_quote",
        beat_role="evidence",
        slot_type=quote_slot,
        intensity=3,
        src_start=qs,
        src_end=qe,
        voice="",
        orig_audio_mode="pause_listen",
        evidence_mode="source_audio",
        impact_fx="none",
        visual_source="source_video",
        shot_ids=matched_shots[:1],
        visual_intent=f"Dẫn chứng gốc: {q_text[:80]}",
    )
    updated = [*beats[:insert_at], quote_beat, *beats[insert_at:]]
    renumbered: list[VirallsBeat] = []
    new_hero = hero_beat_id
    for idx, b in enumerate(updated):
        nid = f"b{idx + 1:02d}"
        if b.id == hero_beat_id:
            new_hero = nid
        renumbered.append(b.model_copy(update={"id": nid}))
    return renumbered, new_hero


def _pass2_cast_visuals_to_beats(
    p1: dict[str, Any],
    cs_path: Path,
    dur: float,
    *,
    narrative_mode: NarrativeMode,
    lock_source_video: bool,
    extra_sheets: Sequence[Path],
    shots: Sequence[ShotInfo],
    callout_reveal_mode: CalloutRevealMode,
    director_model: str,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    shot_manifest = (
        "\n".join(
            f"- [SHOT {s.shot_id} | {s.start:.2f}-{s.end:.2f}s | "
            f"CLUSTER:{s.visual_cluster_id or 'C00'}"
            + (f' | "{s.source_transcript[:120]}"' if s.source_transcript else "")
            + "]"
            for s in shots
        )
        or "(không tách shot)"
    )
    p1_beats = [b for b in (p1.get("beats") or []) if isinstance(b, dict)]
    compact = [
        {
            "id": str(b.get("id") or f"b{i + 1:02d}"),
            "slot_type": infer_slot_type(b, i, len(p1_beats)),
            "voice": b.get("voice", ""),
            "visual_intent": b.get("visual_intent", ""),
            "broll_entity_en": b.get("broll_entity_en", ""),
            "broll_query": b.get("broll_query", ""),
        }
        for i, b in enumerate(p1_beats)
    ]
    prompt = (
        f"Bạn là Đạo diễn Hình ảnh (Pha 2/2). Video nguồn dài {dur:.2f}s.\n"
        f"Shots:\n{shot_manifest}\n"
        f"Beats Pha 1:\n{json.dumps(compact, ensure_ascii=False)}\n"
        "LUẬT: Liệt kê `banned_shot_ids` (slide trắng/màn lỗi), `talking_head_cabin_ids` "
        "(QUAN TRỌNG: mọi shot quay host ngồi/đứng nói trong cabin xe hoặc studio), "
        "`burned_in_text_banned_ids` (chữ lệch đề), `off_topic_meme_banned_ids` (hoạt hình/meme), "
        "`off_topic_brand_banned_ids` (QUAN TRỌNG: mọi shot hiển thị logo, biển số, mẫu xe "
        "hoặc thương hiệu KHÁC không có trong Beats Pha 1 — vd VinFast VF 8, xe điện/SUV "
        "hãng khác, hoặc đoạn tai nạn/chủ đề ngoài kịch bản được kênh gốc nhắc ké cuối clip), "
        "`spoiler_shot_ids` (lộ đáp án). "
        + (
            "KHÓA 100% `visual_source='source_video'` cho toàn bộ beat.\n"
            if lock_source_video
            else "Gán `source_video` + 1 `shot_ids` sạch không lặp, hoặc `wikimedia_photo` kèm "
            "`broll_entity_en` + `broll_query` PHẢI chứa đúng tên hãng/dòng xe thực thể chính.\n"
        )
        + ("KHÔNG dùng `freeze_red_callout`. " if callout_reveal_mode == "off" else "")
        + "Trả JSON gồm `banned_shot_ids`, `talking_head_cabin_ids`, "
        "`burned_in_text_banned_ids`, `off_topic_meme_banned_ids`, "
        "`off_topic_brand_banned_ids`, `spoiler_shot_ids`, "
        '`shot_visual_focus` (map tùy chọn `{"S06":"interior_detail"}`: '
        "`interior_detail|mechanical_detail|cargo_space|exterior_action|"
        "talking_head_cabin|general`), "
        "`hero_beat_id`, `beats` "
        "(id, visual_source, shot_ids, src_start, src_end, broll_entity_en, broll_query, "
        "visual_match, visual_focus, orig_audio_mode, evidence_mode, impact_fx, focus_shot_id, "
        "focus_subject, focus_xy [0.0..1.0, 0.0..1.0] quanh chủ thể, mặc định [0.5, 0.5])."
    )
    parts: list[dict[str, Any]] = [{"text": prompt}]
    for p in [cs_path, *[ep for ep in extra_sheets if Path(ep).is_file()]]:
        if Path(p).is_file():
            parts.append(
                {"inlineData": {"mimeType": "image/jpeg", "data": _encode_cs_b64(Path(p))}}
            )
    return _post_gemini_with_fallback(
        {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
        },
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=60.0,
    )


def _offline_fallback_script(
    source_meta: SourceMeta, duration_sec: float, tone: str, *, narrative_mode: NarrativeMode
) -> dict[str, Any]:
    dur = max(12.0, float(duration_sec or 30.0))
    title = (source_meta.original_title or "SỰ THẬT BẤT NGỜ").strip()
    slots: list[tuple[str, str, str, str]] = [
        (
            "b01",
            "hook_bait",
            "hook",
            f"Tất cả đều ngỡ {title[:32]} chỉ là một màn phô diễn bình thường.",
        ),
        (
            "b02",
            "setup_misdirect",
            "setup",
            "Nhìn thoáng qua ai cũng tin chi tiết đầu tiên chính là điểm nhấn lớn nhất.",
        ),
        (
            "b03",
            "tension_clue",
            "tension",
            "Nhưng khi soi kỹ từng khung hình, một dấu hiệu lạ bắt đầu lộ ra.",
        ),
        (
            "b04",
            "twist_reveal",
            "twist",
            "Thực tế hoàn toàn đảo ngược, chi tiết then chốt lại nằm ở khúc cuối.",
        ),
        (
            "b05",
            "closing_payoff",
            "payoff",
            "Đó mới là lý do khiến câu chuyện này gây bất ngờ đến vậy.",
        ),
    ]
    seg = dur / len(slots)
    return {
        "story_blueprint": {
            "narrative_mode": narrative_mode,
            "central_subject": title,
            "false_expectation_setup": "Ấn tượng ban đầu dễ gây hiểu nhầm.",
            "verified_facts": [{"id": "F1", "fact": title, "source_evidence": "00:00"}],
            "real_truth_payoff": "Cú đảo chiều ở đoạn kết.",
            "closing_punch": "Đừng tin vào ấn tượng đầu tiên.",
        },
        "headline_text": _clean_text(title, 54).upper() or "SỰ THẬT BẤT NGỜ",
        "thumbnail_hook": "SỰ THẬT BẤT NGỜ",
        "hero_beat_id": "b04",
        "beats": [
            {
                "id": bid,
                "slot_type": sl,
                "beat_role": role,
                "fact_ids": ["F1"],
                "intensity": 5 if sl == "twist_reveal" else 3,
                "src_start": round(i * seg, 2),
                "src_end": round(min(dur, (i + 1) * seg), 2),
                "voice": voice,
                "visual_intent": title,
                "visual_source": "source_video",
                "impact_fx": "slow_push_in" if i % 2 == 0 else "none",
                "orig_audio_mode": "mute",
                "evidence_mode": "none",
                "focus_xy": [0.5, 0.5],
            }
            for i, (bid, sl, role, voice) in enumerate(slots)
        ],
    }


def _build_beats_from_merged(
    raw_beats: Sequence[dict[str, Any]],
    dur: float,
    *,
    shots: Sequence[ShotInfo],
    hard_banned: set[str],
    spoiler_set: set[str],
    lock_source_video: bool,
    narrative_mode: NarrativeMode,
    callout_reveal_mode: CalloutRevealMode,
    preset: TargetDurationPreset,
) -> tuple[list[VirallsBeat], str]:
    shot_map = {s.shot_id.upper(): s for s in shots}
    max_i5, max_fr = pacing_budget_for_beats(len(raw_beats), preset)
    used_i5 = used_fr = 0
    out: list[VirallsBeat] = []
    n_tot = max(1, len(raw_beats))
    seg = max(1.0, dur / n_tot)

    for idx, rb in enumerate(raw_beats):
        bid = str(rb.get("id") or f"b{idx + 1:02d}").strip()
        sl = infer_slot_type(rb, idx, n_tot)
        role_raw = str(rb.get("beat_role") or "build").strip().lower()
        role: BeatRole = (
            role_raw if role_raw in _VALID_BEAT_ROLES else "build"  # type: ignore[assignment]
        )
        v_src_raw = str(rb.get("visual_source") or "source_video").strip().lower()
        v_src: VisualSource = (
            "source_video"
            if (lock_source_video or v_src_raw not in ("source_video", "wikimedia_photo"))
            else v_src_raw
        )  # type: ignore[assignment]
        raw_sids = [str(x).strip().upper() for x in (rb.get("shot_ids") or ()) if str(x).strip()]
        sids = [
            sid
            for sid in raw_sids
            if sid not in hard_banned
            and (
                not (
                    narrative_mode == "plot_twist_misdirect"
                    and sl in _PRE_TWIST_SLOTS
                    and sid in spoiler_set
                )
            )
        ]
        st = float(rb.get("src_start") if rb.get("src_start") is not None else idx * seg)
        en = float(
            rb.get("src_end") if rb.get("src_end") is not None else min(dur, (idx + 1) * seg)
        )
        if sids and sids[0] in shot_map:
            st, en = shot_map[sids[0]].start, shot_map.get(sids[-1], shot_map[sids[0]]).end
        st = max(0.0, min(st, max(0.0, dur - 0.5)))
        en = max(st + 0.5, min(dur, en))

        fx_raw = str(rb.get("impact_fx") or "none").strip().lower()
        fx: ImpactFx = fx_raw if fx_raw in _VALID_IMPACT_FX else "none"  # type: ignore[assignment]
        if callout_reveal_mode == "off" and fx == "freeze_red_callout":
            fx = "slow_push_in"
        if fx == "freeze_red_callout":
            if used_fr >= max_fr:
                fx = "punch_zoom_shake"
            else:
                used_fr += 1

        inten = max(1, min(5, int(rb.get("intensity") or 2)))
        if inten == 5:
            if used_i5 >= max_i5:
                inten = 4
            else:
                used_i5 += 1

        orig_m_raw = str(rb.get("orig_audio_mode") or "mute").strip().lower()
        orig_m: OrigAudioMode = (
            orig_m_raw if orig_m_raw in _VALID_AUDIO_MODES else "mute"  # type: ignore[assignment]
        )
        ev_raw = str(rb.get("evidence_mode") or "none").strip().lower()
        ev_m: EvidenceMode = (
            ev_raw if ev_raw in _VALID_EVIDENCE_MODES else "none"  # type: ignore[assignment]
        )
        b_entity = str(rb.get("broll_entity_en") or "").strip()
        b_query = str(rb.get("broll_query") or "").strip()
        if v_src == "wikimedia_photo" and not (b_entity or b_query):
            v_src = "source_video"

        raw_fx = rb.get("focus_xy")
        fx_pt = (0.5, 0.5)
        if isinstance(raw_fx, (list, tuple)) and len(raw_fx) == 2:
            try:
                fx_x, fx_y = float(raw_fx[0]), float(raw_fx[1])
                if fx_x > 1.5 or fx_y > 1.5:
                    fx_x, fx_y = fx_x / 1000.0, fx_y / 1000.0
                if (fx_x >= 0.92 and fx_y >= 0.92) or (fx_x <= 0.08 and fx_y <= 0.08):
                    fx_pt = (0.5, 0.5)
                else:
                    fx_pt = (
                        round(max(0.15, min(0.85, fx_x)), 3),
                        round(max(0.15, min(0.85, fx_y)), 3),
                    )
            except Exception:
                fx_pt = (0.5, 0.5)

        raw_vf = normalize_visual_focus(rb.get("visual_focus"))
        v_intent = str(rb.get("visual_intent") or "")
        v_voice = _clean_text(str(rb.get("voice") or ""), 280)
        eff_vf = normalize_visual_focus(
            raw_vf if raw_vf != "general" else infer_visual_focus(f"{v_voice} {v_intent}")
        )

        out.append(
            VirallsBeat(
                id=bid,
                beat_role=role,
                intensity=inten,
                src_start=round(st, 3),
                src_end=round(en, 3),
                voice=v_voice,
                orig_audio_mode=orig_m,
                impact_fx=fx,
                impact_offset_ratio=max(
                    0.0, min(1.0, float(rb.get("impact_offset_ratio") or 0.65))
                ),
                focus_xy=fx_pt,
                callout_text="",
                stat_callout=(
                    " ".join(str(rb.get("stat_callout")).strip().upper().split())
                    if rb.get("stat_callout")
                    and len(" ".join(str(rb.get("stat_callout")).strip().upper().split())) <= 16
                    else None
                ),
                sfx_query=rb.get("sfx_query"),
                shot_ids=[] if v_src == "wikimedia_photo" else sids,
                focus_shot_id=rb.get("focus_shot_id"),
                focus_subject=str(rb.get("focus_subject") or ""),
                visual_match=str(rb.get("visual_match") or ""),
                evidence_mode=ev_m,
                visual_source=v_src,
                visual_intent=v_intent,
                visual_focus=eff_vf,
                slot_type=sl,
                fact_ids=[str(f) for f in (rb.get("fact_ids") or ()) if str(f).strip()],
                broll_entity_en=b_entity,
                broll_query=b_query,
            )
        )
    if len(out) >= 3:
        # Giữ thứ tự 5 ô đơn điệu không giảm (`hook_bait <= ... <= closing_payoff`)
        out[0] = out[0].model_copy(update={"slot_type": "hook_bait"})
        out[-1] = out[-1].model_copy(update={"slot_type": "closing_payoff"})
        max_rank = SLOT_ORDER["setup_misdirect"]
        for i in range(1, len(out) - 1):
            cur_sl = out[i].slot_type or "tension_clue"
            cur_rank = SLOT_ORDER.get(cur_sl, 2)
            if cur_rank < max_rank:
                # Tiến tối thiểu tới mức trước đó (trần là twist_reveal cho beat giữa)
                clamped_sl = next(
                    (k for k, r in SLOT_ORDER.items() if r == min(max_rank, 3)),
                    "tension_clue",
                )
                out[i] = out[i].model_copy(update={"slot_type": clamped_sl})
            elif cur_sl == "closing_payoff":
                out[i] = out[i].model_copy(update={"slot_type": "twist_reveal"})
                max_rank = max(max_rank, SLOT_ORDER["twist_reveal"])
            elif cur_sl == "hook_bait":
                out[i] = out[i].model_copy(update={"slot_type": "setup_misdirect"})
                max_rank = max(max_rank, SLOT_ORDER["setup_misdirect"])
            else:
                max_rank = max(max_rank, cur_rank)
    hero_id = next(
        (b.id for b in out if b.impact_fx in STRONG_IMPACT_FX),
        out[min(len(out) - 1, max(0, len(out) // 2))].id if out else "b01",
    )
    return out, hero_id


def generate_viralls_script(
    source_path: Path,
    source_meta: SourceMeta,
    tone: str = "shock_twist",
    transcript: str = "",
    *,
    narrative_mode: NarrativeMode | None = None,
    validate_blueprint_retry: bool | None = None,
    contact_sheet_path: Path | None = None,
    context_notes: str = "",
    topic_prompt: str = "",
    story_angle: str = "",
    reference_urls: Sequence[str] = (),
    callout_reveal_mode: CalloutRevealMode = "off",
    mute_source_on_vo: bool = True,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    director_model: VirallsDirectorModel | str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    reuse_existing_contact_sheet: bool = False,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    reference_transport: httpx.BaseTransport | None = None,
    allow_offline_fallback: bool = False,
) -> VirallsScriptResult:
    """Chạy Đạo diễn 3 Bước tách biệt (A: Sự thật -> B: Văn nói -> C: Beats) + Casting hình ảnh."""
    _ = mute_source_on_vo
    src = Path(source_path)
    cs_path = (
        Path(contact_sheet_path)
        if contact_sheet_path
        else (
            src.parent.parent / "contact_sheet.jpg"
            if src.parent.name == "build"
            else src.with_name("contact_sheet.jpg")
        )
    )
    shots = list(source_meta.shots or [])
    if not shots and not reuse_existing_contact_sheet and src.is_file():
        shots = detect_shots(src)
    eff_tr = (transcript or source_meta.transcript or "").strip()
    if shots and any(s.audio_tag is None for s in shots) and src.is_file():
        shots = analyze_shot_audio_highlights(src, shots, transcript=eff_tr)
    if shots and eff_tr and not any(s.source_transcript for s in shots):
        shots = attach_shot_transcripts(shots, eff_tr)

    if reuse_existing_contact_sheet and cs_path.is_file():
        with Image.open(cs_path) as im:
            cw, ch = im.size
        cs_meta = ContactSheetMeta(
            image_path=cs_path,
            extra_image_paths=sorted(cs_path.parent.glob(f"{cs_path.stem}_p*{cs_path.suffix}")),
            width=cw,
            height=ch,
            cols=6 if cw >= 1400 else 4,
            rows=4,
            frame_count=len(shots) or 16,
            duration_sec=float(source_meta.duration_sec or 15.0),
            shot_ids=[s.shot_id for s in shots],
        )
    elif shots:
        cs_meta = extract_shot_contact_sheet(src, shots[:108], cs_path)
    else:
        cs_meta = extract_timestamped_contact_sheet(src, cs_path, max_frames=24)

    if shots:
        shots = (
            [
                s.model_copy(
                    update={
                        "visual_cluster_id": cs_meta.shot_clusters.get(
                            s.shot_id, s.visual_cluster_id
                        )
                    }
                )
                for s in shots
            ]
            if cs_meta.shot_clusters
            else dedupe_visual_shots(src if src.is_file() else None, shots)
        )

    dur = float(source_meta.duration_sec or cs_meta.duration_sec or 5.0)
    s_info = probe_media_info(src) if src.is_file() else None
    src_aspect = (
        (float(s_info.width) / float(s_info.height))
        if (s_info and s_info.width and s_info.height)
        else None
    )
    eff_mode: NarrativeMode = narrative_mode or default_narrative_mode_for_tone(tone)
    lock_src = should_lock_source_video_only(
        source_duration_sec=dur,
        src_aspect=src_aspect,
        narrative_mode=eff_mode,
        original_duration_sec=source_meta.original_duration_sec,
        selected_story_chapter=source_meta.selected_story_chapter,
    )
    eff_notes = (context_notes or source_meta.context_notes or "").strip()
    eff_topic = (topic_prompt or source_meta.topic_prompt or "").strip()
    eff_angle = (story_angle or source_meta.story_angle or "").strip()
    ref_snippets = fetch_reference_snippets(
        reference_urls or source_meta.reference_urls, transport=reference_transport
    )
    eff_preset, _cfg, _ = compute_density_capped_preset(eff_tr, target_duration_preset)
    model_used = resolve_viralls_director_model(director_model)[0]
    used_fb = False
    fb_reason = ""
    clean_facts: dict[str, Any] = {}
    spoken_narrative = ""

    try:
        clean_facts, m_a = extract_clean_facts(
            source_meta,
            dur,
            eff_tr,
            topic_prompt=eff_topic,
            story_angle=eff_angle,
            context_notes=eff_notes,
            reference_snippets=ref_snippets,
            director_model=str(director_model),
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        spoken_narrative, m_b = draft_spoken_narrative(
            clean_facts,
            dur,
            tone=tone,
            narrative_mode=eff_mode,
            target_duration_preset=eff_preset,
            topic_prompt=eff_topic,
            story_angle=eff_angle,
            context_notes=eff_notes,
            director_model=m_a,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        p1, m1 = segment_to_story_plan(
            clean_facts,
            spoken_narrative,
            source_meta,
            dur,
            narrative_mode=eff_mode,
            tone=tone,
            target_duration_preset=eff_preset,
            callout_reveal_mode=callout_reveal_mode,
            director_model=m_b,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        do_val = (
            (transport is None and dur >= 15.0)
            if validate_blueprint_retry is None
            else validate_blueprint_retry
        )
        if do_val:
            chk = validate_viral_blueprint(
                p1,
                narrative_mode=eff_mode,
                transcript=spoken_narrative or eff_tr,
                duration_sec=dur,
                target_duration_preset=eff_preset,
            )
            if not chk["ok"]:
                p1_retry, m1_retry = segment_to_story_plan(
                    clean_facts,
                    spoken_narrative,
                    source_meta,
                    dur,
                    narrative_mode=eff_mode,
                    tone=tone,
                    target_duration_preset=eff_preset,
                    callout_reveal_mode=callout_reveal_mode,
                    director_model=m1,
                    extra_feedback="\n".join(f"- {x}" for x in chk["issues"]),
                    api_key=api_key,
                    workspace_dir=workspace_dir,
                    transport=transport,
                )
                chk2 = validate_viral_blueprint(
                    p1_retry,
                    narrative_mode=eff_mode,
                    transcript=spoken_narrative or eff_tr,
                    duration_sec=dur,
                    target_duration_preset=eff_preset,
                )
                if len(chk2["issues"]) <= len(chk["issues"]):
                    p1, m1 = p1_retry, m1_retry
        p2, model_used = _pass2_cast_visuals_to_beats(
            p1,
            cs_meta.image_path,
            dur,
            narrative_mode=eff_mode,
            lock_source_video=lock_src,
            extra_sheets=cs_meta.extra_image_paths,
            shots=shots,
            callout_reveal_mode=callout_reveal_mode,
            director_model=m1,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
    except Exception as exc:
        if not allow_offline_fallback:
            raise
        used_fb, fb_reason = True, str(exc)
        p1 = _offline_fallback_script(source_meta, dur, tone, narrative_mode=eff_mode)
        p2 = {}

    p1_beats = [b for b in (p1.get("beats") or []) if isinstance(b, dict)]
    p2_by_id = {
        str(b.get("id") or "").strip(): b
        for b in (p2.get("beats") or [])
        if isinstance(b, dict) and b.get("id")
    }
    merged_raw: list[dict[str, Any]] = []
    for idx, b1 in enumerate(p1_beats):
        bid = str(b1.get("id") or f"b{idx + 1:02d}").strip()
        b2 = p2_by_id.get(bid, {})
        merged_raw.append(
            {
                **b1,
                **b2,
                "id": bid,
                "slot_type": infer_slot_type(b1, idx, len(p1_beats)),
                "voice": b1.get("voice") or b2.get("voice") or "",
            }
        )

    def _upper_ids(v: Any) -> list[str]:
        return list(dict.fromkeys(str(x).strip().upper() for x in (v or ()) if str(x).strip()))

    burned = _upper_ids(p2.get("burned_in_text_banned_ids"))
    meme = _upper_ids(p2.get("off_topic_meme_banned_ids"))
    story_txt_all = " ".join(
        [
            str(p1.get("headline_text") or ""),
            *(str(b.get("voice") or "") for b in merged_raw),
        ]
    )
    off_brand = list(
        dict.fromkeys(
            [
                *_upper_ids(p2.get("off_topic_brand_banned_ids")),
                *detect_off_brand_transcript_shots(shots, story_txt_all),
            ]
        )
    )
    spoiler = _upper_ids(p2.get("spoiler_shot_ids"))
    base_ban = _upper_ids(p2.get("banned_shot_ids"))
    talking_head_ids = _upper_ids(p2.get("talking_head_cabin_ids"))
    talking_head_set = set(talking_head_ids)
    raw_shot_focus = p2.get("shot_visual_focus")
    shot_focus_map: dict[str, str] = {}
    if isinstance(raw_shot_focus, dict):
        for k, v in raw_shot_focus.items():
            nf = normalize_visual_focus(v)
            if str(k).strip() and nf != "general":
                shot_focus_map[str(k).strip().upper()] = nf
    if shots:
        shots = [
            s.model_copy(
                update={
                    "is_talking_head_cabin": s.is_talking_head_cabin
                    or (s.shot_id.upper() in talking_head_set),
                    "visual_focus": normalize_visual_focus(
                        shot_focus_map.get(s.shot_id.upper())
                        or infer_visual_focus(
                            s.source_transcript,
                            is_talking_head_cabin=(
                                s.is_talking_head_cabin or (s.shot_id.upper() in talking_head_set)
                            ),
                        )
                    ),
                }
            )
            for s in shots
        ]
    auto_ban = [s.upper() for s in cs_meta.auto_banned_shot_ids]
    all_ban = list(dict.fromkeys([*base_ban, *burned, *meme, *off_brand, *auto_ban]))
    hard_ban = set(burned) | set(meme) | set(off_brand) | set(auto_ban)

    beats, fb_hero = _build_beats_from_merged(
        merged_raw,
        dur,
        shots=shots,
        hard_banned=hard_ban,
        spoiler_set=set(spoiler),
        lock_source_video=lock_src,
        narrative_mode=eff_mode,
        callout_reveal_mode=callout_reveal_mode,
        preset=eff_preset,
    )
    beats, num_violations, num_repairs = validate_numeric_consistency(
        clean_facts,
        beats,
        transcript=eff_tr,
        extra_sources=(eff_topic, eff_angle, eff_notes, ref_snippets, source_meta.original_title),
        auto_repair=True,
    )
    headline = _clean_text(
        str(
            p1.get("headline_text")
            or p2.get("headline_text")
            or source_meta.original_title
            or "SỰ THẬT BẤT NGỜ"
        ),
        56,
    ).upper()
    thumb_hook = _clean_text(str(p1.get("thumbnail_hook") or headline), 42).upper()
    hero_id = str(p2.get("hero_beat_id") or p1.get("hero_beat_id") or fb_hero)
    if hero_id not in {b.id for b in beats}:
        hero_id = fb_hero
    beats, hero_id = _maybe_insert_pause_listen_quote(
        beats,
        clean_facts,
        source_meta,
        dur,
        source_path=src if src.is_file() else None,
        shots=shots,
        hard_banned=hard_ban,
        hero_beat_id=hero_id,
    )
    beats = assign_peak_stat_callouts(beats, clean_facts)
    hero_b = next((b for b in beats if b.id == hero_id), beats[0] if beats else None)
    bp = parse_story_blueprint(p1.get("story_blueprint"), fallback_mode=eff_mode)
    central_subject = str(
        clean_facts.get("central_subject") or (bp.central_subject if bp else "") or ""
    ).strip()
    core_thesis = str(clean_facts.get("core_thesis") or "").strip()
    if central_subject and bp is not None and not bp.central_subject:
        bp = bp.model_copy(update={"central_subject": central_subject})
    if central_subject:
        subj_low = central_subject.lower()
        beats = [
            b.model_copy(
                update={
                    "broll_entity_en": b.broll_entity_en or central_subject,
                    "broll_query": (
                        b.broll_query
                        if (subj_low in b.broll_query.lower() or not b.broll_query)
                        else f"{central_subject} {b.broll_query}".strip()
                    ),
                }
            )
            if b.visual_source == "wikimedia_photo"
            else b
            for b in beats
        ]

    return VirallsScriptResult(
        headline_text=headline,
        thumbnail_hook=thumb_hook,
        hero_beat_id=hero_id,
        beats=beats,
        thumbnail=ThumbnailConfig(
            preset="red_spotlight",
            hook_text=thumb_hook,
            hero_beat_id=hero_id,
            focus_xy=hero_b.focus_xy if hero_b else (0.5, 0.5),
        ),
        contact_sheet=cs_meta,
        shots=shots,
        banned_shot_ids=all_ban,
        burned_in_text_banned_ids=burned,
        off_topic_meme_banned_ids=meme,
        off_topic_brand_banned_ids=off_brand,
        talking_head_cabin_shot_ids=talking_head_ids,
        story_blueprint=bp,
        central_subject=central_subject,
        core_thesis=core_thesis,
        spoken_narrative=spoken_narrative,
        model=model_used,
        director_model_used=model_used,
        numeric_consistency_violations=num_violations,
        numeric_auto_repairs=num_repairs,
        used_fallback=used_fb,
        fallback_reason=fb_reason,
    )


def story_plan_from_project(project: VirallsProject) -> StoryPlan:
    """Chuyển `VirallsProject` thành `StoryPlan` bất biến kèm `PronunciationResult` từng beat."""
    eff_mode: NarrativeMode = project.style.narrative_mode or default_narrative_mode_for_tone(
        project.style.narrative_tone
    )
    total = len(project.beats)
    specs: list[StoryBeatSpec] = []
    for idx, b in enumerate(project.beats):
        pron = analyze_pronunciation(b.voice or "")
        specs.append(
            StoryBeatSpec(
                beat_id=b.id,
                slot_type=infer_slot_type(b, idx, total),
                beat_role=b.beat_role,
                fact_ids=tuple(b.fact_ids),
                voice=b.voice,
                spoken_text=pron.spoken_text,
                display_tokens=pron.display_tokens,
                spoken_syllables=pron.spoken_syllables,
                token_map=pron.token_map,
                intensity=b.intensity,
                preferred_shot_id=b.shot_ids[0].upper() if b.shot_ids else None,
                src_start=float(b.src_start),
                src_end=float(b.src_end),
                visual_intent=b.visual_intent,
                broll_entity_en=b.broll_entity_en,
                broll_query=b.broll_query,
                visual_source=b.visual_source,
                visual_match=b.visual_match,
                impact_fx=b.impact_fx,
                impact_offset_ratio=float(b.impact_offset_ratio),
                focus_xy=tuple(b.focus_xy),  # type: ignore[arg-type]
                callout_text=b.callout_text or "",
                sfx_query=b.sfx_query,
                orig_audio_mode=b.orig_audio_mode,
                evidence_mode=b.evidence_mode,
                visual_focus=(
                    b.visual_focus
                    if b.visual_focus != "general"
                    else infer_visual_focus(f"{b.voice} {b.visual_intent}")
                ),
                stat_callout=(
                    b.stat_callout
                    if (
                        b.stat_callout
                        and b.orig_audio_mode != "pause_listen"
                        and infer_slot_type(b, idx, total) in _PEAK_CALLOUT_SLOTS
                    )
                    else None
                ),
            )
        )
    story_txt = " ".join(
        [
            project.style.headline_text or "",
            *(b.voice or "" for b in project.beats),
        ]
    )
    det_off_brand = detect_off_brand_transcript_shots(project.source.shots, story_txt)
    hard_ban = tuple(
        dict.fromkeys(
            [
                *(s.upper() for s in project.script_meta.burned_in_text_banned_ids),
                *(s.upper() for s in project.script_meta.off_topic_meme_banned_ids),
                *(s.upper() for s in project.script_meta.off_topic_brand_banned_ids),
                *det_off_brand,
            ]
        )
    )
    all_ban = tuple(
        dict.fromkeys([*(s.upper() for s in project.source.banned_shot_ids), *hard_ban])
    )
    talking_head_ids = tuple(
        dict.fromkeys(
            [
                *(s.upper() for s in project.script_meta.talking_head_cabin_shot_ids),
                *(s.upper() for s in project.source.talking_head_cabin_shot_ids),
                *(s.shot_id.upper() for s in project.source.shots if s.is_talking_head_cabin),
            ]
        )
    )
    central_subject = (
        (project.script_meta.central_subject or "").strip()
        or (
            project.script_meta.story_blueprint.central_subject
            if project.script_meta.story_blueprint
            else ""
        )
        or ""
    ).strip()
    era_year_hint, is_explicit_era = extract_era_year_info(
        central_subject,
        project.source.original_title,
        project.source.story_angle,
        project.source.topic_prompt,
        project.source.context_notes,
    )
    return StoryPlan(
        slug=project.slug,
        headline_text=project.style.headline_text,
        narrative_mode=eff_mode,
        narrative_tone=project.style.narrative_tone,
        preset=project.style.target_duration_preset,
        blueprint=project.script_meta.story_blueprint,
        beats=tuple(specs),
        banned_shot_ids=all_ban,
        hard_banned_shot_ids=hard_ban,
        spoiler_shot_ids=(),
        director_model_used=project.script_meta.director_model_used or project.style.director_model,
        central_subject=central_subject,
        talking_head_cabin_shot_ids=talking_head_ids,
        era_year_hint=era_year_hint,
        explicit_model_year=is_explicit_era,
        numeric_consistency_violations=tuple(project.script_meta.numeric_consistency_violations),
    )


def normalize_updated_beats(
    beats: Sequence[VirallsBeat],
    duration_sec: float,
    *,
    hero_beat_id: str = "",
) -> tuple[list[VirallsBeat], str]:
    """Chuẩn hóa [src_start, src_end], PacingGovernor (<=2 intensity=5) và hero_beat_id."""
    dur = max(1.0, float(duration_sec or 60.0))
    out: list[VirallsBeat] = []
    high_cnt = 0
    prev_freeze = False
    for idx, b in enumerate(beats):
        bid = str(b.id or f"b{idx + 1:02d}").strip()
        s = max(0.0, min(dur - 0.5, float(b.src_start)))
        e = max(s + 0.5, min(dur, float(b.src_end)))
        inten = int(b.intensity)
        if inten >= 5:
            if high_cnt >= 2:
                inten = 4
            else:
                high_cnt += 1
        fx = b.impact_fx
        if fx == "freeze_red_callout":
            if prev_freeze:
                fx = "slow_push_in"
            else:
                prev_freeze = True
        else:
            prev_freeze = False
        out.append(
            b.model_copy(
                update={
                    "id": bid,
                    "src_start": round(s, 3),
                    "src_end": round(e, 3),
                    "intensity": inten,
                    "impact_fx": fx,
                }
            )
        )
    ids = {b.id for b in out}
    if hero_beat_id and hero_beat_id in ids:
        return out, hero_beat_id
    fallback_hero = next((b.id for b in out if b.intensity == 5), out[0].id if out else "")
    return out, fallback_hero
