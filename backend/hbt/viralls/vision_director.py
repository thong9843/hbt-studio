"""AI Vision Director: 2-Pass Director (Gemini 3.6/3.5/3.1 fallback) & PacingGovernor."""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image, ImageDraw

from hbt.config import REPO_ROOT, _read_env_file
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.postv.voice_normalize import normalize_postv_voice, strip_voice_noise
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.shared.llm.gemini import (
    GeminiClientError,
    _extract_json_text,
    build_gemini_headers,
    build_gemini_url,
    is_valid_gemini_api_key,
    load_gemini_api_key,
)
from hbt.shared.pillow_utils import load_cached_font
from hbt.viralls.audio_evidence import analyze_shot_audio_highlights
from hbt.viralls.ingest import (
    attach_shot_transcripts,
    detect_shots,
    fetch_reference_snippets,
)
from hbt.viralls.models import (
    DEFAULT_VIRALLS_DIRECTOR_MODEL,
    STRONG_IMPACT_FX,
    VIRALLS_DIRECTOR_MODELS,
    BeatRole,
    CalloutRevealMode,
    ContactSheetMeta,
    EvidenceMode,
    ImpactFx,
    NarrativeMode,
    OrigAudioMode,
    ShotInfo,
    SourceMeta,
    StoryBlueprint,
    TargetDurationPreset,
    ThumbnailConfig,
    VerifiedFact,
    VirallsBeat,
    VirallsDirectorModel,
    VirallsScriptResult,
    ViralSlotType,
    VisualSource,
    default_narrative_mode_for_tone,
    pacing_budget_for_beats,
)

DURATION_PRESET_CONFIG: dict[TargetDurationPreset, dict[str, Any]] = {
    "short_30s": {
        "min_beats": 4,
        "max_beats": 6,
        "target_sec": "26–35",
        "max_dur_sec": 38.0,
        "target_words": "65–95",
        "min_act3_beats": 2,
        "max_intensity_5": 1,
        "max_freeze": 1,
    },
    "short_45s": {
        "min_beats": 6,
        "max_beats": 9,
        "target_sec": "40–55",
        "max_dur_sec": 56.0,
        "target_words": "115–155",
        "min_act3_beats": 2,
        "max_intensity_5": 2,
        "max_freeze": 1,
    },
    "standard_65s": {
        "min_beats": 14,
        "max_beats": 17,
        "target_sec": "63–75",
        "max_dur_sec": 78.0,
        "target_words": "200–245",
        "min_act3_beats": 3,
        "max_intensity_5": 3,
        "max_freeze": 2,
    },
    "story_100s": {
        "min_beats": 12,
        "max_beats": 16,
        "target_sec": "90–115",
        "max_dur_sec": 120.0,
        "target_words": "260–340",
        "min_act3_beats": 3,
        "max_intensity_5": 4,
        "max_freeze": 2,
    },
    "deep_180s": {
        "min_beats": 16,
        "max_beats": 22,
        "target_sec": "140–175",
        "max_dur_sec": 185.0,
        "target_words": "420–530",
        "min_act3_beats": 3,
        "max_intensity_5": 5,
        "max_freeze": 3,
    },
}

logger = logging.getLogger(__name__)


def should_lock_source_video_only(
    *,
    source_duration_sec: float,
    src_aspect: float | None = None,
    narrative_mode: NarrativeMode | str = "",
    original_duration_sec: float = 0.0,
    selected_story_chapter: str = "",
) -> bool:
    """Khóa 100% `source_video` cho clip ngắn <= 90s hoặc nguồn dọc 9:16 không cắt chương."""
    if (selected_story_chapter or "").strip():
        return False
    eff_mode = str(narrative_mode or "").strip().lower()
    is_vertical = src_aspect is not None and 0.0 < float(src_aspect) < 0.9
    eff_orig_dur = float(original_duration_sec or source_duration_sec or 0.0)
    is_short = 0.0 < eff_orig_dur <= 90.0
    if is_vertical and (is_short or eff_mode == "plot_twist_misdirect"):
        return True
    return is_short and eff_mode == "plot_twist_misdirect"


_FONT_BOLD = Path(__file__).resolve().parents[1] / "fonts" / "BeVietnamPro-Bold.ttf"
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
ACT1_ROLES: frozenset[str] = frozenset({"hook", "setup"})
ACT2_ROLES: frozenset[str] = frozenset({"build", "tension", "evidence", "reaction"})
ACT3_ROLES: frozenset[str] = frozenset({"twist", "impact", "payoff", "outro"})
_VALID_EVIDENCE_MODES: frozenset[str] = frozenset({"none", "source_audio", "sfx_evidence"})
_VALID_AUDIO_MODES: frozenset[str] = frozenset({"mute", "low", "pause_listen"})
_VALID_IMPACT_FX: frozenset[str] = frozenset(
    {"none", "slow_push_in", "punch_zoom_shake", "freeze_red_callout", "slow_mo_twist"}
)
_FORBIDDEN_TECH_TOKEN_RE = re.compile(
    r"(?i)\b(?:"
    r"myth_reveal|shock_twist|dramatic_narration|smart_blur|headline_frame|"
    r"freeze_red_callout|punch_zoom_shake|slow_push_in|slow_mo_twist|"
    r"tease_then_reveal|direct_highlight|pause_listen"
    r")\b"
)
_DEFAULT_CALLOUT_BANNED_RE = re.compile(r"(?i)^điểm\s*mấu\s*chốt[!.]*$")


def _trim_on_word_boundary(text: str, max_chars: int) -> str:
    """Cắt ngắn văn bản theo ranh giới từ, không bao giờ cắt ngang nửa từ."""
    clean = " ".join((text or "").split()).strip()
    if len(clean) <= max_chars:
        return clean
    cut = clean[: max_chars - 1].rsplit(" ", 1)[0].strip()
    if len(cut) < max(8, max_chars // 3):
        cut = clean[:max_chars].strip()
    return cut.rstrip(" ,;:-")


def _strip_forbidden_tech_tokens(text: str) -> str:
    """Loại bỏ hoàn toàn raw enum kỹ thuật (`myth_reveal`...) khỏi lời đọc / callout."""
    cleaned = _FORBIDDEN_TECH_TOKEN_RE.sub("", text or "")
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    return " ".join(cleaned.split()).strip(" -:;,")


_TONE_GUIDES: dict[str, str] = {
    "shock_twist": (
        "Giọng kể lố hài hước, nhịp nhanh, đảo 2.0–3.0s cao trào nhất lên làm Beat 1 (hook), "
        "dồn kịch tính rồi tung cú lật bất ngờ."
    ),
    "myth_reveal": (
        "Giọng giải mã bí mật đằng sau clip, đặt câu hỏi nghi vấn ngay Beat 1 "
        "rồi bóc tách từng chi tiết."
    ),
    "dramatic_narration": (
        "Giọng tường thuật kịch tính như phim tài liệu ngắn, nhấn mạnh bước ngoặt cảm xúc."
    ),
}


def _format_timestamp_badge(seconds: float) -> str:
    """Định dạng nhãn giây thập phân `[XX.Xs]` khớp 1:1 với `src_start`/`src_end` của JSON."""
    sec = max(0.0, float(seconds))
    return f"[{sec:.1f}s]"


def _fmt_orig_mmss(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def extract_timestamped_contact_sheet(
    video_path: Path,
    out_path: Path,
    max_frames: int = 24,
) -> ContactSheetMeta:
    """Rút đều 16–24 khung hình, vẽ nhãn `[MM:SS.s]` góc trên-trái và ghép ảnh lưới `<= 1600px`."""
    src = Path(video_path)
    if not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy video nguồn: {src}")

    info = probe_media_info(src)
    duration_sec = info.duration_s if info.duration_s > 0.0 else 5.0
    cap = max(1, min(36, int(max_frames)))
    if cap >= 16:
        frame_count = min(cap, max(16, int(round(duration_sec))))
    else:
        frame_count = cap

    cols = 6 if frame_count > 16 else 4
    tile_w = 240 if cols == 6 else 320  # 6*240=1440px <= 1600px; 4*320=1280px <= 1600px
    rows = max(1, math.ceil(frame_count / cols))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="viralls_cs_") as tmp:
        tmp_dir = Path(tmp)
        fps_val = frame_count / max(duration_sec, 0.25)
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(src),
                "-vf",
                f"fps={fps_val:.5f}:start_time=0,scale={tile_w}:-2:flags=lanczos",
                "-frames:v",
                str(frame_count),
                str(tmp_dir / "frame_%03d.png"),
            ],
            timeout=90.0,
        )
        extracted = sorted(tmp_dir.glob("frame_*.png"))
        if not extracted:
            raise RuntimeError(f"FFmpeg không trích được khung hình nào từ {src}")

        actual_count = len(extracted)
        rows = max(1, math.ceil(actual_count / cols))
        with Image.open(extracted[0]) as sample:
            tile_h = max(64, sample.height)

        sheet_w = cols * tile_w
        sheet_h = rows * tile_h
        canvas = Image.new("RGB", (sheet_w, sheet_h), (11, 13, 18))
        font = load_cached_font(_FONT_BOLD if _FONT_BOLD.is_file() else None, 15)

        timestamps: list[float] = []
        denom = max(1, actual_count - 1)
        for idx, frame_file in enumerate(extracted):
            ts = round((idx / denom) * duration_sec if actual_count > 1 else 0.0, 2)
            timestamps.append(ts)
            badge = _format_timestamp_badge(ts)

            with Image.open(frame_file) as im:
                tile = im.convert("RGB")
                if tile.size != (tile_w, tile_h):
                    tile = tile.resize((tile_w, tile_h), Image.Resampling.LANCZOS)

                draw = ImageDraw.Draw(tile)
                bbox = draw.textbbox((0, 0), badge, font=font)
                tw = max(1, bbox[2] - bbox[0])
                th = max(1, bbox[3] - bbox[1])
                pad_x, pad_y = 6, 4
                draw.rounded_rectangle(
                    (6, 6, 6 + tw + pad_x * 2, 6 + th + pad_y * 2),
                    radius=5,
                    fill=(11, 13, 18),
                    outline=(250, 204, 21),
                    width=1,
                )
                draw.text((6 + pad_x, 6 + pad_y - 1), badge, font=font, fill=(250, 204, 21))

                col_i = idx % cols
                row_i = idx // cols
                canvas.paste(tile, (col_i * tile_w, row_i * tile_h))

        canvas.save(out, format="JPEG", quality=85, optimize=True)
        canvas.close()

    return ContactSheetMeta(
        image_path=out,
        width=sheet_w,
        height=sheet_h,
        cols=cols,
        rows=rows,
        frame_count=actual_count,
        duration_sec=round(duration_sec, 3),
        timestamps_sec=timestamps,
    )


def _sample_shot_mid_tile(source_path: Path, t_sec: float, tile_w: int, tile_h: int) -> Image.Image:
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{max(0.0, float(t_sec)):.3f}",
        "-i",
        str(source_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease:flags=bilinear,"
        f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=0x0B0D12",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    expected = tile_w * tile_h * 3
    try:
        pr = subprocess.run(
            cmd,
            capture_output=True,
            timeout=6.0,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        if pr.returncode == 0 and len(pr.stdout) >= expected:
            return Image.frombytes("RGB", (tile_w, tile_h), pr.stdout[:expected])
    except Exception:
        pass
    return Image.new("RGB", (tile_w, tile_h), (18, 22, 30))


def is_white_logo_slide_tile(tile: Image.Image) -> bool:
    """Phát hiện slide nền trắng chói chứa logo/chữ tĩnh (`white_ratio > 0.68` hoặc viền trắng)."""
    arr = np.asarray(tile, dtype=np.float32)
    if arr.size == 0 or arr.ndim < 3:
        return False
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    white_mask = (r > 232) & (g > 232) & (b > 232)
    white_ratio = float(np.mean(white_mask))
    if white_ratio > 0.68:
        return True
    h, w = white_mask.shape
    b_px = max(2, min(h, w) // 16)
    border_pixels = np.concatenate(
        [
            white_mask[:b_px, :].ravel(),
            white_mask[-b_px:, :].ravel(),
            white_mask[b_px:-b_px, :b_px].ravel() if h > 2 * b_px else np.empty(0, dtype=bool),
            white_mask[b_px:-b_px, -b_px:].ravel() if h > 2 * b_px else np.empty(0, dtype=bool),
        ]
    )
    border_white_ratio = float(np.mean(border_pixels)) if border_pixels.size else 0.0
    return border_white_ratio > 0.90


def _is_junk_transition_tile(tile: Image.Image) -> bool:
    """Phát hiện khung chuyển cảnh đặc đơn sắc / màn hình đen / slide trắng chứa logo."""
    arr = np.asarray(tile, dtype=np.float32)
    if arr.size == 0:
        return True
    std_val = float(arr.std())
    if std_val < 8.0:
        return True
    if is_white_logo_slide_tile(tile):
        return True
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    dark_ratio = float(np.mean((r < 22) & (g < 22) & (b < 22)))
    if dark_ratio >= 0.85:
        return True
    red_ratio = float(np.mean((r > 180) & (g < 45) & (b < 45)))
    if red_ratio > 0.85 and std_val < 22.0:
        return True
    return False


def _compute_tile_dhash64(tile: Image.Image) -> int:
    """Tính 64-bit difference hash (dHash 9x8 grayscale) cho khung hình shot."""
    gray = tile.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    arr = np.asarray(gray, dtype=np.uint8)
    diff = arr[:, 1:] > arr[:, :-1]
    bits = diff.ravel()
    val = 0
    for i, bit in enumerate(bits):
        if bit:
            val |= 1 << i
    return val


def _dhash_hamming(h1: int, h2: int) -> int:
    return (h1 ^ h2).bit_count()


def _compute_tile_color_hist(tile: Image.Image) -> np.ndarray:
    """Tính histogram RGB 48-bin chuẩn hóa để bắt ảnh tĩnh/zoom nhẹ cùng tông màu."""
    small = tile.convert("RGB").resize((32, 32), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.uint8)
    parts = [np.histogram(arr[..., ch], bins=16, range=(0, 256))[0] for ch in range(3)]
    hist = np.concatenate(parts).astype(np.float32)
    total = float(hist.sum())
    return (hist / total) if total > 0.0 else hist


def is_bright_white_graphic_tile(
    tile: Image.Image,
    *,
    white_ratio_threshold: float = 0.40,
) -> bool:
    """Nhận diện slide đồ họa 3D tách nền trắng chói (>= 40% pixel trắng) để giới hạn dùng 1 lần."""
    small = tile.convert("RGB").resize((96, 54), Image.Resampling.BILINEAR)
    try:
        arr = np.asarray(small, dtype=np.int16)
    finally:
        small.close()
    chroma = np.max(arr, axis=2) - np.min(arr, axis=2)
    white_mask = (arr[..., 0] >= 212) & (arr[..., 1] >= 212) & (arr[..., 2] >= 212) & (chroma <= 26)
    return float(white_mask.mean()) >= white_ratio_threshold


def dedupe_visual_shots(
    source_path: Path | None,
    shots: Sequence[ShotInfo],
    *,
    tiles: Sequence[Image.Image] | None = None,
    hamming_threshold: int = 10,
    hist_threshold: float = 0.86,
) -> list[ShotInfo]:
    """Gom cụm shot giống nhau về hình ảnh bằng dHash + color histogram (`visual_cluster_id`)."""
    shot_list = list(shots)
    if not shot_list:
        return []

    sampled_tiles: list[Image.Image] = []
    need_close = False
    if tiles is not None and len(tiles) == len(shot_list):
        sampled_tiles = list(tiles)
    elif source_path is not None and Path(source_path).is_file():
        src = Path(source_path)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            sampled_tiles = list(
                pool.map(lambda sh: _sample_shot_mid_tile(src, sh.mid, 160, 90), shot_list)
            )
        need_close = True
    else:
        return [
            s.model_copy(update={"visual_cluster_id": s.visual_cluster_id or f"C{i + 1:02d}"})
            for i, s in enumerate(shot_list)
        ]

    clusters: list[tuple[str, int, np.ndarray, int]] = []
    out: list[ShotInfo] = []
    try:
        for idx_s, (sh, tile) in enumerate(zip(shot_list, sampled_tiles, strict=True)):
            if is_bright_white_graphic_tile(tile):
                out.append(sh.model_copy(update={"visual_cluster_id": "BRIGHT_WHITE_GRAPHIC"}))
                continue
            h64 = _compute_tile_dhash64(tile)
            hist = _compute_tile_color_hist(tile)
            matched_cid: str | None = None
            for cid, rep_hash, rep_hist, rep_idx in clusters:
                dist = _dhash_hamming(h64, rep_hash)
                if dist <= hamming_threshold:
                    matched_cid = cid
                    break
                inter = float(np.minimum(hist, rep_hist).sum())
                if dist <= hamming_threshold + 9 and inter >= hist_threshold:
                    matched_cid = cid
                    break
                # Shot kề nhau (`<= 2`) trên cùng slide/zoom nhẹ thường lệch dHash nhỏ -> gộp cụm
                if abs(idx_s - rep_idx) <= 2 and dist <= hamming_threshold + 12 and inter >= 0.88:
                    matched_cid = cid
                    break
            if matched_cid is None:
                matched_cid = f"C{len(clusters) + 1:02d}"
                clusters.append((matched_cid, h64, hist, idx_s))
            out.append(sh.model_copy(update={"visual_cluster_id": matched_cid}))
    finally:
        if need_close:
            for t in sampled_tiles:
                t.close()
    return out


def extract_shot_contact_sheet(
    video_path: Path,
    shots: Sequence[ShotInfo],
    out_path: Path,
    *,
    max_tiles_per_sheet: int = 36,
) -> ContactSheetMeta:
    """Trích mid-frame của TỪNG shot thực tế `[S01 · 0.0-2.4s]`, chia 2+ trang nếu >36 shot."""
    src = Path(video_path)
    if not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy video nguồn: {src}")

    shot_list = list(shots) if shots else detect_shots(src)
    info = probe_media_info(src)
    duration_sec = (
        info.duration_s if info.duration_s > 0.0 else (shot_list[-1].end if shot_list else 5.0)
    )
    if not shot_list:
        return extract_timestamped_contact_sheet(src, out_path, max_frames=24)

    src_w = info.width or 1280
    src_h = info.height or 720
    cols = 6 if len(shot_list) > 12 else 4
    tile_w = 240 if cols == 6 else 320  # <= 1440px (< 1600px)
    tile_h = max(120, min(400, int(round(tile_w * (src_h / max(1, src_w))))))
    if tile_h % 2 == 1:
        tile_h += 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        tiles = list(
            pool.map(
                lambda sh: _sample_shot_mid_tile(src, sh.mid, tile_w, tile_h),
                shot_list,
            )
        )

    clustered_shots = dedupe_visual_shots(src, shot_list, tiles=tiles)
    shot_clusters = {sh.shot_id: (sh.visual_cluster_id or sh.shot_id) for sh in clustered_shots}

    per_sheet = max(6, min(36, int(max_tiles_per_sheet)))
    font = load_cached_font(_FONT_BOLD if _FONT_BOLD.is_file() else None, 13)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    saved_paths: list[Path] = []
    auto_banned: list[str] = []
    first_w = cols * tile_w
    first_h = tile_h
    first_rows = 1

    for page_idx in range(0, len(shot_list), per_sheet):
        chunk_shots = shot_list[page_idx : page_idx + per_sheet]
        chunk_tiles = tiles[page_idx : page_idx + per_sheet]
        rows = max(1, math.ceil(len(chunk_shots) / cols))
        sheet_w = cols * tile_w
        sheet_h = rows * tile_h
        if page_idx == 0:
            first_w, first_h, first_rows = sheet_w, sheet_h, rows
        canvas = Image.new("RGB", (sheet_w, sheet_h), (11, 13, 18))

        for local_i, (sh, tile) in enumerate(zip(chunk_shots, chunk_tiles, strict=True)):
            if _is_junk_transition_tile(tile):
                auto_banned.append(sh.shot_id)
            badge = f"[{sh.shot_id} · {sh.start:.1f}-{sh.end:.1f}s]"
            draw = ImageDraw.Draw(tile)
            bbox = draw.textbbox((0, 0), badge, font=font)
            tw = max(1, bbox[2] - bbox[0])
            th = max(1, bbox[3] - bbox[1])
            pad_x, pad_y = 5, 3
            draw.rounded_rectangle(
                (5, 5, 5 + tw + pad_x * 2, 5 + th + pad_y * 2),
                radius=4,
                fill=(11, 13, 18),
                outline=(250, 204, 21),
                width=1,
            )
            draw.text((5 + pad_x, 5 + pad_y - 1), badge, font=font, fill=(250, 204, 21))
            c = local_i % cols
            r = local_i // cols
            canvas.paste(tile, (c * tile_w, r * tile_h))
            tile.close()

        page_num = (page_idx // per_sheet) + 1
        target_p = out if page_num == 1 else out.with_name(f"{out.stem}_p{page_num}{out.suffix}")
        canvas.save(target_p, format="JPEG", quality=85, optimize=True)
        canvas.close()
        saved_paths.append(target_p)

    return ContactSheetMeta(
        image_path=saved_paths[0],
        extra_image_paths=saved_paths[1:],
        width=first_w,
        height=first_h,
        cols=cols,
        rows=first_rows,
        frame_count=len(shot_list),
        duration_sec=round(duration_sec, 3),
        timestamps_sec=[round(s.mid, 2) for s in shot_list],
        shot_ids=[s.shot_id for s in shot_list],
        shot_clusters=shot_clusters,
        auto_banned_shot_ids=auto_banned,
    )


def _normalize_beat_voice(voice: str, audio_mode: OrigAudioMode) -> str:
    if audio_mode == "pause_listen":
        return ""
    cleaned = strip_voice_noise(_strip_forbidden_tech_tokens(voice or ""))
    return normalize_postv_voice(cleaned).strip()


def _clamp_beat_span(src_start: float, src_end: float, duration_sec: float) -> tuple[float, float]:
    """Kẹp `[src_start, src_end]` trong `[0.0, duration_sec]` với độ dài tối thiểu `0.8s`."""
    dur = max(0.1, float(duration_sec))
    min_len = min(0.8, dur)

    s = float(src_start)
    e = float(src_end)
    if e < s:
        s, e = e, s

    s = max(0.0, min(s, max(0.0, dur - min_len)))
    e = max(s + min_len, min(e, dur))
    if e > dur:
        e = dur
        s = max(0.0, e - min_len)
    return (round(s, 2), round(e, 2))


def _overlap_ratio(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    inter = max(0.0, min(a_end, b_end) - max(a_start, b_start))
    denom = max(0.1, min(a_end - a_start, b_end - b_start))
    return inter / denom


def _deduplicate_beat_windows(beats: list[VirallsBeat], duration_sec: float) -> list[VirallsBeat]:
    """Đảm bảo từ beat 2 trở đi không lặp quá 50% khoảng nguồn của beat trước."""
    if len(beats) <= 2 or duration_sec < 8.0:
        return beats
    out = [beats[0]]
    dur = max(1.0, float(duration_sec))
    for b in beats[1:]:
        span = max(0.8, round(b.src_end - b.src_start, 2))
        has_dup = any(
            _overlap_ratio(b.src_start, b.src_end, u.src_start, u.src_end) > 0.50 for u in out[1:]
        )
        if not has_dup:
            out.append(b)
            continue
        best_s = b.src_start
        best_score = 999.0
        pos = 0.0
        while pos + span <= dur + 0.05:
            cand_s = round(pos, 2)
            cand_e = round(min(dur, cand_s + span), 2)
            max_ov = max(
                (_overlap_ratio(cand_s, cand_e, u.src_start, u.src_end) for u in out[1:]),
                default=0.0,
            )
            score = max_ov * 100.0 + abs(cand_s - b.src_start) * 0.05
            if score < best_score:
                best_score = score
                best_s = cand_s
            pos += 0.5
        best_e = round(min(dur, best_s + span), 2)
        out.append(b.model_copy(update={"src_start": best_s, "src_end": best_e}))
    return out


BAN_CAP_MAX_SHOT_RATIO = 0.55
BAN_CAP_MIN_CLEAN_DURATION_RATIO = 0.40


def estimate_beat_duration_sec(beat: Any) -> float:
    """Ước lượng thời lượng beat từ độ dài lời thoại (hoặc `duration_sec` đã khóa nếu có)."""
    locked_dur = getattr(beat, "duration_sec", None)
    if isinstance(locked_dur, (int, float)) and float(locked_dur) > 0.0:
        return float(locked_dur)
    orig_mode = str(getattr(beat, "orig_audio_mode", "mute") or "mute")
    ev_mode = str(getattr(beat, "evidence_mode", "none") or "none")
    voice = str(getattr(beat, "voice", "") or "").strip()
    if orig_mode == "pause_listen" or not voice:
        s = float(getattr(beat, "src_start", 0.0) or 0.0)
        e = float(getattr(beat, "src_end", 0.0) or 0.0)
        raw_span = max(0.8, e - s)
        return min(3.2, max(1.4, raw_span)) if ev_mode != "none" else min(3.5, raw_span)
    words = len(voice.split())
    return max(1.3, round(words / 3.45 + 0.18, 2))


def compute_three_act_stats(
    beats: Sequence[Any],
    target_duration_preset: TargetDurationPreset = "standard_65s",
) -> dict[str, Any]:
    """Đo tỷ lệ 3 hồi (Mở 12–20% · Thân 42–52% · Kết 28–38%) & kiểm tra trần preset."""
    cfg = DURATION_PRESET_CONFIG.get(target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"])
    min_act3_beats = int(cfg.get("min_act3_beats", 3))
    max_dur_sec = float(cfg.get("max_dur_sec", 90.0))

    act1_s = act2_s = act3_s = 0.0
    act1_n = act2_n = act3_n = 0
    for b in beats:
        d = estimate_beat_duration_sec(b)
        role = str(getattr(b, "beat_role", "build") or "build").strip().lower()
        if role in ACT1_ROLES:
            act1_s += d
            act1_n += 1
        elif role in ACT3_ROLES:
            act3_s += d
            act3_n += 1
        else:
            act2_s += d
            act2_n += 1

    total = max(0.01, act1_s + act2_s + act3_s)
    act1_pct = round((act1_s / total) * 100.0, 1)
    act2_pct = round((act2_s / total) * 100.0, 1)
    act3_pct = round((act3_s / total) * 100.0, 1)
    underweight = len(beats) >= 4 and (act3_pct < 24.0 or act3_n < min_act3_beats)
    return {
        "total_sec": round(total, 2),
        "act1_sec": round(act1_s, 2),
        "act2_sec": round(act2_s, 2),
        "act3_sec": round(act3_s, 2),
        "act1_pct": act1_pct,
        "act2_pct": act2_pct,
        "act3_pct": act3_pct,
        "act1_beats": act1_n,
        "act2_beats": act2_n,
        "act3_beats": act3_n,
        "min_act3_beats": min_act3_beats,
        "max_dur_sec": max_dur_sec,
        "act3_underweight": underweight,
        "duration_exceeded": total > max_dur_sec,
    }


def enforce_three_act_balance(
    beats: list[VirallsBeat],
    target_duration_preset: TargetDurationPreset = "standard_65s",
) -> list[VirallsBeat]:
    """Khóa trần thời lượng `short_30s`/`deep_180s` & đảm bảo số beat Hồi 3 đạt chuẩn."""
    if not beats:
        return []
    cfg = DURATION_PRESET_CONFIG.get(target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"])
    max_beats = int(cfg["max_beats"])
    max_dur = float(cfg.get("max_dur_sec", 90.0))
    min_act3 = int(cfg.get("min_act3_beats", 3))
    out = list(beats[:max_beats])

    if target_duration_preset == "short_30s":
        trimmed: list[VirallsBeat] = []
        for b in out:
            words = (b.voice or "").split()
            if len(words) > 18:
                short_v = " ".join(words[:18]).rstrip(",;:-")
                if short_v and short_v[-1] not in ".!?":
                    short_v += "."
                trimmed.append(b.model_copy(update={"voice": short_v}))
            else:
                trimmed.append(b)
        out = trimmed
        while (
            len(out) > 4 and compute_three_act_stats(out, "short_30s")["total_sec"] > max_dur - 1.5
        ):
            drop_candidates = [i for i in range(1, len(out) - 1) if out[i].beat_role in ACT2_ROLES]
            if not drop_candidates:
                break
            out.pop(drop_candidates[-1])

    if target_duration_preset == "deep_180s":
        while (
            len(out) > 14 and compute_three_act_stats(out, "deep_180s")["total_sec"] > max_dur - 3.0
        ):
            drop_candidates = [i for i in range(1, len(out) - 2) if out[i].beat_role in ACT2_ROLES]
            if not drop_candidates:
                break
            out.pop(drop_candidates[-1])

    if len(out) >= min_act3 + 1:
        act3_count = sum(1 for b in out if b.beat_role in ACT3_ROLES)
        if act3_count < min_act3:
            tail_floor = max(1, len(out) - min_act3)
            promotable = [
                i
                for i in range(len(out) - 1, tail_floor - 1, -1)
                if out[i].beat_role not in ACT3_ROLES
                and out[i].beat_role not in ("hook", "evidence")
            ]
            roles_cycle: tuple[BeatRole, ...] = ("payoff", "twist", "impact")
            for k, idx in enumerate(promotable):
                if act3_count >= min_act3:
                    break
                target_role = roles_cycle[min(k, len(roles_cycle) - 1)]
                out[idx] = out[idx].model_copy(update={"beat_role": target_role})
                act3_count += 1
    return out


def _propagate_static_studio_bans(
    source_path: Path,
    shots: Sequence[ShotInfo],
    banned_shot_ids: Sequence[str],
    *,
    pair_thresh: float = 0.96,
    centroid_thresh: float = 0.96,
) -> list[str]:
    """Tự bắt nốt các shot host ngồi cùng góc máy phòng thu bị AI bỏ sót giữa các trang sheet."""
    base = list(dict.fromkeys(str(x).strip().upper() for x in banned_shot_ids if str(x).strip()))
    src = Path(source_path)
    if not src.is_file() or len(shots) < 4 or len(base) < 2:
        return base

    shot_map = {s.shot_id.upper(): s for s in shots}
    valid_seed = [sid for sid in base if sid in shot_map]
    if len(valid_seed) < 2:
        return base

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            tiles = list(pool.map(lambda s: _sample_shot_mid_tile(src, s.mid, 64, 36), shots))
        vecs: dict[str, np.ndarray] = {}
        for sh, tile in zip(shots, tiles, strict=True):
            small = np.asarray(tile.resize((8, 6)), dtype=np.float32).reshape(-1)
            tile.close()
            norm = float(np.linalg.norm(small))
            if norm > 1e-6:
                vecs[sh.shot_id.upper()] = small / norm

        cluster_ids = [
            a
            for a in valid_seed
            if a in vecs
            and any(
                a != b and b in vecs and float(np.dot(vecs[a], vecs[b])) >= pair_thresh
                for b in valid_seed
            )
        ]
        if len(cluster_ids) < 2:
            return base

        centroid = np.mean([vecs[a] for a in cluster_ids], axis=0)
        c_norm = float(np.linalg.norm(centroid))
        if c_norm <= 1e-6:
            return base
        centroid = centroid / c_norm

        extra: list[str] = []
        base_set = set(base)
        for sh in shots:
            sid = sh.shot_id.upper()
            v = vecs.get(sid)
            if (
                sid not in base_set
                and v is not None
                and float(np.dot(v, centroid)) >= centroid_thresh
            ):
                extra.append(sid)
        if extra:
            logger.info("Studio-host cluster propagation bổ sung %s vào banned_shot_ids", extra)
            return [*base, *extra]
    except Exception as exc:
        logger.debug("Bỏ qua studio-host propagation (%s)", exc)
    return base


def apply_banned_shot_cap(
    shots: Sequence[ShotInfo],
    ai_banned_shot_ids: Sequence[str],
    *,
    auto_banned_shot_ids: Sequence[str] = (),
    hard_banned_shot_ids: Sequence[str] = (),
    duration_sec: float = 0.0,
    original_duration_sec: float = 0.0,
) -> list[str]:
    """Tách luật ban theo độ dài; `hard_banned_shot_ids` (lệch chữ/meme) không bao giờ bị xả."""
    valid_ids = {s.shot_id.upper() for s in shots}
    norm_auto = list(
        dict.fromkeys(
            str(x).strip().upper()
            for x in auto_banned_shot_ids
            if str(x).strip() and (not valid_ids or str(x).strip().upper() in valid_ids)
        )
    )
    norm_hard = list(
        dict.fromkeys(
            str(x).strip().upper()
            for x in hard_banned_shot_ids
            if str(x).strip() and (not valid_ids or str(x).strip().upper() in valid_ids)
        )
    )
    norm_ai = list(
        dict.fromkeys(
            str(x).strip().upper()
            for x in ai_banned_shot_ids
            if str(x).strip() and (not valid_ids or str(x).strip().upper() in valid_ids)
        )
    )
    combined = list(dict.fromkeys([*norm_auto, *norm_hard, *norm_ai]))
    if not combined or not shots:
        return combined

    total_shots = len(shots)
    banned_set = set(combined)
    hard_union = list(dict.fromkeys([*norm_auto, *norm_hard]))
    effective_src_dur = max(float(duration_sec or 0.0), float(original_duration_sec or 0.0))

    if effective_src_dur > 90.0:
        if len(banned_set) >= total_shots:
            non_hard = [s for s in shots if s.shot_id.upper() not in set(hard_union)] or list(shots)
            keep_clean = max(non_hard, key=lambda s: s.end - s.start).shot_id.upper()
            return [sid for sid in combined if sid != keep_clean]
        return combined

    shot_ratio = len(banned_set) / total_shots
    total_dur = (
        float(duration_sec) if duration_sec > 0.0 else sum(max(0.0, s.end - s.start) for s in shots)
    )
    clean_dur = sum(max(0.0, s.end - s.start) for s in shots if s.shot_id.upper() not in banned_set)
    clean_ratio = (clean_dur / total_dur) if total_dur > 0.0 else 1.0

    if shot_ratio > BAN_CAP_MAX_SHOT_RATIO or clean_ratio < BAN_CAP_MIN_CLEAN_DURATION_RATIO:
        kept = hard_union if len(hard_union) < total_shots else norm_auto[: max(0, total_shots - 1)]
        logger.warning(
            "Ban Cap kích hoạt: %.0f%% shot (%d/%d) bị gắn cấm, chỉ còn %.0f%% thời lượng sạch "
            "— xả bớt shot host gắn quá tay, giữ %d shot rác/lệch chữ/meme.",
            shot_ratio * 100.0,
            len(banned_set),
            total_shots,
            clean_ratio * 100.0,
            len(kept),
        )
        return kept
    return combined


def drop_silent_dead_beats(beats: Sequence[VirallsBeat]) -> list[VirallsBeat]:
    """Xóa tuyệt đối mọi beat câm (`voice == ''` và `orig_audio_mode == 'mute'`, không SFX)."""
    return [
        b
        for b in beats
        if (b.voice or "").strip()
        or b.orig_audio_mode != "mute"
        or b.evidence_mode == "sfx_evidence"
    ]


_SLOT_ORDER: dict[str, int] = {
    "hook_bait": 0,
    "setup_misdirect": 1,
    "tension_clue": 2,
    "twist_reveal": 3,
    "closing_payoff": 4,
}
_PRE_TWIST_SLOTS: frozenset[str] = frozenset({"hook_bait", "setup_misdirect", "tension_clue"})
_TWIST_AND_CLOSING_SLOTS: frozenset[str] = frozenset({"twist_reveal", "closing_payoff"})
_OFF_TOPIC_TRANSCRIPT_MARKERS: tuple[str, ...] = (
    "cau truoc",
    "dong co v10",
    "qua bom",
    "visa di y",
    "xuat khau lao dong",
    "long tieng",
    "12 min",
)


def _fold_plain_vi(text: str) -> str:
    import unicodedata

    s = (text or "").replace("đ", "d").replace("Đ", "d")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return " ".join(re.findall(r"[a-z0-9]+", s.lower()))


def _infer_slot_type(beat: Any, idx: int, total: int) -> ViralSlotType:
    explicit = beat.get("slot_type") if isinstance(beat, dict) else getattr(beat, "slot_type", None)
    if str(explicit or "").strip().lower() in _SLOT_ORDER:
        return str(explicit).strip().lower()  # type: ignore[return-value]
    role = (
        str(
            (beat.get("beat_role") if isinstance(beat, dict) else getattr(beat, "beat_role", ""))
            or "build"
        )
        .strip()
        .lower()
    )
    if idx == 0 or role == "hook":
        return "hook_bait"
    if idx == max(0, total - 1) or role == "outro":
        return "closing_payoff"
    if role in ("twist", "impact", "payoff"):
        return "twist_reveal"
    if role in ("tension", "evidence"):
        return "tension_clue"
    return "setup_misdirect"


def _enforce_shot_audit_and_zoom_lock(
    beats: list[VirallsBeat],
    shots: Sequence[ShotInfo],
    banned_shot_ids: Sequence[str],
    *,
    narrative_mode: NarrativeMode | None = None,
    spoiler_shot_ids: Sequence[str] = (),
    hard_banned_shot_ids: Sequence[str] = (),
    central_subject: str = "",
) -> list[VirallsBeat]:
    """Khóa banned/meme/chữ lệch, chống spoil Ô 1–3, chống lặp shot/cluster & Zoom Lock."""
    if not shots or not beats:
        return drop_silent_dead_beats(beats)

    shot_map = {s.shot_id.upper(): s for s in shots}
    shot_idx = {s.shot_id.upper(): i for i, s in enumerate(shots)}
    banned_set = {
        str(sid).strip().upper()
        for sid in (*banned_shot_ids, *hard_banned_shot_ids)
        if str(sid).strip() and str(sid).strip().upper() in shot_map
    }
    spoiler_set = {
        str(sid).strip().upper()
        for sid in spoiler_shot_ids
        if str(sid).strip() and str(sid).strip().upper() in shot_map
    }
    clean_shots = [s for s in shots if s.shot_id.upper() not in banned_set]
    if not clean_shots:
        hard_set = {
            str(sid).strip().upper()
            for sid in hard_banned_shot_ids
            if str(sid).strip() and str(sid).strip().upper() in shot_map
        }
        clean_shots = [s for s in shots if s.shot_id.upper() not in hard_set] or list(shots)
        banned_set = hard_set if clean_shots != list(shots) else set()

    def _cluster_of(sh: ShotInfo) -> str:
        return (sh.visual_cluster_id or sh.shot_id).strip().upper()

    smooth_22 = [s for s in clean_shots if (s.end - s.start) >= 2.2]
    smooth_clean = [s for s in clean_shots if (s.end - s.start) >= 1.4]
    preferred_shots = (
        smooth_22
        if len(smooth_22) >= 3
        else (smooth_clean if len(smooth_clean) >= 3 else clean_shots)
    )
    has_audio_tags = any(s.audio_tag is not None for s in clean_shots)
    subj_fold = _fold_plain_vi(central_subject)

    used_ids: set[str] = set()
    used_clusters: set[str] = set()
    out: list[VirallsBeat] = []
    last_body_end = 0.0
    total_beats = len(beats)

    _audit_auto_brands = (
        "ferrari",
        "lamborghini",
        "bugatti",
        "porsche",
        "mclaren",
        "toyota",
        "honda",
        "bmw",
        "mercedes",
    )

    def _shot_matches_offtopic_listicle(sh: ShotInfo, beat_voice_fold: str) -> bool:
        tr_fold = _fold_plain_vi(sh.source_transcript or "")
        if not tr_fold:
            return False
        for mk in _OFF_TOPIC_TRANSCRIPT_MARKERS:
            if mk in tr_fold and mk not in subj_fold and mk not in beat_voice_fold:
                return True
        voice_brands = {b for b in _audit_auto_brands if b in beat_voice_fold}
        if voice_brands:
            tr_brands = {b for b in _audit_auto_brands if b in tr_fold}
            if tr_brands and not (tr_brands & voice_brands):
                return True
        return False

    for b_idx, b in enumerate(beats):
        audio_mode: OrigAudioMode = b.orig_audio_mode
        ev_mode: EvidenceMode = b.evidence_mode
        want_pause = audio_mode == "pause_listen"
        has_voice = bool((b.voice or "").strip())
        slot_type = _infer_slot_type(b, b_idx, total_beats)
        is_pre_twist = narrative_mode == "plot_twist_misdirect" and slot_type in _PRE_TWIST_SLOTS
        voice_fold = _fold_plain_vi(b.voice or "")

        if not has_voice and audio_mode == "mute" and ev_mode != "sfx_evidence":
            continue
        # Cấm beat sfx_evidence câm thoại khi nguồn là essay host_speech không có clean_action
        if (
            not has_voice
            and ev_mode == "sfx_evidence"
            and has_audio_tags
            and not any(
                s.audio_tag in ("clean_action", "quiet_or_music")
                and s.shot_id.upper() not in used_ids
                and _cluster_of(s) not in used_clusters
                for s in clean_shots
            )
        ):
            continue

        # Beat dùng ảnh thật Wikimedia Commons không chiếm dụng shot/cluster nguồn
        if (
            b.visual_source == "wikimedia_photo"
            and (b.broll_query or b.broll_entity_en or b.broll_image_path)
            and audio_mode != "pause_listen"
        ):
            fx_w: ImpactFx = b.impact_fx
            if fx_w in ("freeze_red_callout", "none"):
                fx_w = "slow_push_in"
            out.append(
                b.model_copy(
                    update={
                        "shot_ids": [],
                        "focus_shot_id": None,
                        "impact_fx": fx_w,
                        "callout_text": None,
                        "visual_source": "wikimedia_photo",
                        "slot_type": slot_type,
                    }
                )
            )
            continue

        def _is_shot_ok(
            sh_id: str,
            *,
            for_pause: bool = want_pause,
            for_sfx_silent: bool = (not has_voice and ev_mode == "sfx_evidence"),
            allow_spoiler_fallback: bool = False,
            pre_twist_flag: bool = is_pre_twist,
            beat_voice_fold: str = voice_fold,
        ) -> bool:
            if sh_id not in shot_map or sh_id in banned_set or sh_id in used_ids:
                return False
            if pre_twist_flag and not allow_spoiler_fallback and sh_id in spoiler_set:
                return False
            sh = shot_map[sh_id]
            if _cluster_of(sh) in used_clusters:
                return False
            if _shot_matches_offtopic_listicle(sh, beat_voice_fold):
                return False
            if for_pause and has_audio_tags and sh.audio_tag != "clean_action":
                return False
            if for_sfx_silent and has_audio_tags and sh.audio_tag == "host_speech":
                return False
            return True

        req: list[str] = []
        seen_req_clusters: set[str] = set()
        for raw_sid in b.shot_ids or ():
            sid = str(raw_sid).strip().upper()
            if _is_shot_ok(sid):
                cid = _cluster_of(shot_map[sid])
                if cid not in seen_req_clusters:
                    req.append(sid)
                    seen_req_clusters.add(cid)

        base_pool = preferred_shots
        if not req and want_pause:
            action_ev = [s for s in clean_shots if _is_shot_ok(s.shot_id.upper(), for_pause=True)]
            if action_ev:
                req = [
                    min(
                        action_ev,
                        key=lambda s: abs(s.mid - (b.src_start + b.src_end) / 2.0),
                    ).shot_id.upper()
                ]
            else:
                audio_mode = "mute"
                want_pause = False
                if b.beat_role == "evidence" or ev_mode == "source_audio":
                    ev_mode = "sfx_evidence"

        if not has_voice and audio_mode == "mute" and ev_mode != "sfx_evidence":
            continue

        if not req:
            overlapping = [
                (
                    max(0.0, min(b.src_end, s.end) - max(b.src_start, s.start)),
                    s.shot_id.upper(),
                )
                for s in base_pool
                if _is_shot_ok(s.shot_id.upper(), for_pause=want_pause)
                and s.end > b.src_start + 0.05
                and s.start < b.src_end - 0.05
            ]
            overlapping.sort(key=lambda row: (-row[0], shot_idx[row[1]]))
            if overlapping:
                first_sid = overlapping[0][1]
                chosen_ov = [first_sid]
                seen_ov_c = {_cluster_of(shot_map[first_sid])}
                if len(overlapping) > 1 and b.impact_fx == "none":
                    for _, sid in overlapping[1:]:
                        cid = _cluster_of(shot_map[sid])
                        if shot_idx[sid] == shot_idx[chosen_ov[-1]] + 1 and cid not in seen_ov_c:
                            chosen_ov.append(sid)
                            seen_ov_c.add(cid)
                req = chosen_ov

        if not req:
            mid_t = (b.src_start + b.src_end) / 2.0
            avail = [s for s in base_pool if _is_shot_ok(s.shot_id.upper(), for_pause=want_pause)]
            if not avail:
                avail = [
                    s for s in clean_shots if _is_shot_ok(s.shot_id.upper(), for_pause=want_pause)
                ]
            if not avail:
                max_wiki_slots = max(1, int(math.floor(len(beats) * 0.65)))
                cur_wiki_slots = sum(1 for x in out if x.visual_source == "wikimedia_photo")
                if (
                    (b.broll_query or b.broll_entity_en)
                    and cur_wiki_slots < max_wiki_slots
                    and not want_pause
                    and has_voice
                ):
                    out.append(
                        b.model_copy(
                            update={
                                "shot_ids": [],
                                "focus_shot_id": None,
                                "impact_fx": "slow_push_in"
                                if b.impact_fx in ("none", "freeze_red_callout")
                                else b.impact_fx,
                                "callout_text": None,
                                "visual_source": "wikimedia_photo",
                                "slot_type": slot_type,
                            }
                        )
                    )
                    continue
                if is_pre_twist and spoiler_set:
                    avail = [
                        s
                        for s in clean_shots
                        if _is_shot_ok(
                            s.shot_id.upper(), for_pause=want_pause, allow_spoiler_fallback=True
                        )
                    ]
                if not avail:
                    # Hết sạch mọi shot/cluster độc nhất -> gộp lời vào beat trước, CẤM lặp cảnh cũ!
                    txt_add = (b.voice or "").strip()
                    if txt_add and out:
                        prev_v = next(
                            (
                                j
                                for j in range(len(out) - 1, -1, -1)
                                if (out[j].voice or "").strip()
                            ),
                            None,
                        )
                        if prev_v is not None:
                            prev_b = out[prev_v]
                            nxt_role = (
                                b.beat_role
                                if b.beat_role in ("twist", "payoff", "outro")
                                else prev_b.beat_role
                            )
                            nxt_slot = (
                                slot_type
                                if slot_type in _TWIST_AND_CLOSING_SLOTS
                                else prev_b.slot_type
                            )
                            out[prev_v] = prev_b.model_copy(
                                update={
                                    "voice": f"{prev_b.voice.rstrip()} {txt_add}".strip(),
                                    "beat_role": nxt_role,
                                    "slot_type": nxt_slot,
                                }
                            )
                    continue
            if b_idx >= 1 and b.beat_role != "hook":
                fwd_avail = [s for s in avail if s.start >= last_body_end - 0.5]
                if fwd_avail:
                    avail = fwd_avail
            nearest = min(avail, key=lambda s: abs(s.mid - mid_t))
            req = [nearest.shot_id.upper()]

        contiguous = [req[0]]
        for sid in req[1:]:
            if shot_idx[sid] == shot_idx[contiguous[-1]] + 1:
                contiguous.append(sid)
            else:
                break
        chosen = contiguous

        if audio_mode == "pause_listen" and any(
            (has_audio_tags and shot_map[sid].audio_tag != "clean_action")
            or shot_map[sid].audio_tag == "host_speech"
            for sid in chosen
        ):
            audio_mode = "mute"
            if b.beat_role == "evidence" or ev_mode == "source_audio":
                ev_mode = "sfx_evidence"

        if (
            ev_mode == "sfx_evidence"
            and not (b.voice or "").strip()
            and has_audio_tags
            and any(shot_map[sid].audio_tag == "host_speech" for sid in chosen)
        ):
            continue

        voice_txt = b.voice
        if audio_mode == "pause_listen" or ev_mode == "sfx_evidence":
            voice_txt = ""

        if not (voice_txt or "").strip() and audio_mode == "mute" and ev_mode != "sfx_evidence":
            continue

        used_ids.update(chosen)
        used_clusters.update(_cluster_of(shot_map[sid]) for sid in chosen)

        s_new = round(shot_map[chosen[0]].start, 2)
        e_new = round(shot_map[chosen[-1]].end, 2)
        if b_idx >= 1 and b.beat_role != "hook":
            last_body_end = max(last_body_end, e_new)

        fx = b.impact_fx
        f_subj = (b.focus_subject or "").strip()
        f_shot = (b.focus_shot_id or "").strip().upper()
        callout = b.callout_text

        if fx != "none":
            if len(chosen) == 1 and f_shot in ("", chosen[0]) and len(f_subj) >= 2:
                f_shot = chosen[0]
            else:
                fx = "none"
                callout = None
                f_shot = ""
        else:
            callout = None
            f_shot = f_shot if f_shot in chosen else ""

        out.append(
            b.model_copy(
                update={
                    "shot_ids": chosen,
                    "src_start": s_new,
                    "src_end": e_new,
                    "voice": voice_txt,
                    "orig_audio_mode": audio_mode,
                    "evidence_mode": ev_mode,
                    "impact_fx": fx,
                    "callout_text": callout,
                    "focus_shot_id": f_shot or None,
                    "focus_subject": f_subj,
                    "slot_type": slot_type,
                }
            )
        )
    return drop_silent_dead_beats(out)


def sanitize_viralls_beats(
    beats: Sequence[VirallsBeat | dict[str, Any]],
    duration_sec: float,
    *,
    hero_beat_id: str | None = None,
    source_has_speech: bool = False,
    mute_source_on_vo: bool = False,
    callout_reveal_mode: CalloutRevealMode | None = None,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    shots: Sequence[ShotInfo] = (),
    banned_shot_ids: Sequence[str] = (),
    hard_banned_shot_ids: Sequence[str] = (),
    spoiler_shot_ids: Sequence[str] = (),
    narrative_mode: NarrativeMode | None = None,
    central_subject: str = "",
    original_duration_sec: float = 0.0,
) -> tuple[list[VirallsBeat], str]:
    """Hậu kiểm bắt buộc: kẹp biên giây, chống lặp/cấm shot, Single-Shot Zoom Lock & Pacing."""
    dur = max(0.1, float(duration_sec))
    cleaned: list[VirallsBeat] = []

    for idx, raw in enumerate(beats):
        data = raw.model_dump() if isinstance(raw, VirallsBeat) else dict(raw)
        bid = str(data.get("id") or f"b{idx + 1:02d}").strip() or f"b{idx + 1:02d}"

        role_raw = str(data.get("beat_role") or ("hook" if idx == 0 else "build")).strip().lower()
        role: BeatRole = role_raw if role_raw in _VALID_BEAT_ROLES else "build"  # type: ignore[assignment]

        try:
            intensity = max(1, min(5, int(data.get("intensity") or 2)))
        except (TypeError, ValueError):
            intensity = 2

        mode_raw = str(data.get("orig_audio_mode") or "mute").strip().lower()
        audio_mode: OrigAudioMode = (
            mode_raw if mode_raw in _VALID_AUDIO_MODES else "mute"  # type: ignore[assignment]
        )

        fx_raw = str(data.get("impact_fx") or "none").strip().lower()
        impact_fx: ImpactFx = fx_raw if fx_raw in _VALID_IMPACT_FX else "none"  # type: ignore[assignment]
        if callout_reveal_mode == "off" and impact_fx == "freeze_red_callout":
            impact_fx = "slow_push_in"

        s, e = _clamp_beat_span(
            float(data.get("src_start") or 0.0),
            float(data.get("src_end") or min(dur, 2.0)),
            dur,
        )
        voice = _normalize_beat_voice(str(data.get("voice") or ""), audio_mode)

        # Chống vọng tiếng gốc: beat có lời đọc mặc định tắt âm nguồn
        if audio_mode == "low" and voice.strip() and (source_has_speech or mute_source_on_vo):
            audio_mode = "mute"

        try:
            offset_ratio = max(0.0, min(1.0, float(data.get("impact_offset_ratio") or 0.65)))
        except (TypeError, ValueError):
            offset_ratio = 0.65

        raw_callout = _strip_forbidden_tech_tokens(str(data.get("callout_text") or ""))
        if _DEFAULT_CALLOUT_BANNED_RE.match(raw_callout):
            raw_callout = ""
        callout: str | None = raw_callout or None
        if impact_fx != "freeze_red_callout":
            callout = None if impact_fx == "none" else callout

        sfx_query = str(data.get("sfx_query") or "").strip() or None
        raw_shot_ids = [
            str(x).strip().upper() for x in (data.get("shot_ids") or []) if str(x).strip()
        ]
        raw_focus_shot = str(data.get("focus_shot_id") or "").strip().upper() or None
        focus_subject = " ".join(str(data.get("focus_subject") or "").split()).strip()
        visual_match = " ".join(str(data.get("visual_match") or "").split()).strip()
        vsrc_raw = str(data.get("visual_source") or "source_video").strip().lower()
        visual_source: VisualSource = (
            "wikimedia_photo" if vsrc_raw == "wikimedia_photo" else "source_video"
        )
        visual_intent = " ".join(str(data.get("visual_intent") or "").split()).strip()
        raw_slot = str(data.get("slot_type") or "").strip().lower()
        slot_type: ViralSlotType | None = (
            raw_slot if raw_slot in _SLOT_ORDER else None  # type: ignore[assignment]
        )
        raw_fact_ids = [str(x).strip() for x in (data.get("fact_ids") or []) if str(x).strip()]
        broll_entity_en = " ".join(str(data.get("broll_entity_en") or "").split()).strip()
        broll_query = " ".join(str(data.get("broll_query") or "").split()).strip()
        broll_image_path = str(data.get("broll_image_path") or "").strip() or None
        broll_credit = " ".join(str(data.get("broll_credit") or "").split()).strip()
        broll_url = str(data.get("broll_url") or "").strip()
        broll_secondary_image_path = (
            str(data.get("broll_secondary_image_path") or "").strip() or None
        )
        broll_secondary_credit = " ".join(
            str(data.get("broll_secondary_credit") or "").split()
        ).strip()
        broll_secondary_url = str(data.get("broll_secondary_url") or "").strip()
        ev_raw = str(data.get("evidence_mode") or "none").strip().lower()
        ev_mode: EvidenceMode = (
            ev_raw if ev_raw in _VALID_EVIDENCE_MODES else "none"  # type: ignore[assignment]
        )
        if audio_mode == "pause_listen" and ev_mode == "none":
            ev_mode = "source_audio"
        raw_fxy = data.get("focus_xy") or (0.5, 0.5)
        try:
            fx_v = float(raw_fxy[0])
            fy_v = float(raw_fxy[1])
        except (TypeError, ValueError, IndexError):
            fx_v, fy_v = 0.5, 0.5
        if impact_fx == "none" and fx_v == 0.0 and fy_v == 0.0:
            fx_v, fy_v = 0.5, 0.5
        clamped_fxy = (
            round(max(0.05, min(0.95, fx_v)), 4),
            round(max(0.05, min(0.95, fy_v)), 4),
        )
        cleaned.append(
            VirallsBeat(
                id=bid,
                beat_role=role,
                intensity=intensity,
                src_start=s,
                src_end=e,
                voice=voice,
                orig_audio_mode=audio_mode,
                impact_fx=impact_fx,
                impact_offset_ratio=round(offset_ratio, 2),
                focus_xy=clamped_fxy,
                callout_text=callout,
                sfx_query=sfx_query,
                shot_ids=raw_shot_ids,
                focus_shot_id=raw_focus_shot,
                focus_subject=focus_subject,
                visual_match=visual_match,
                evidence_mode=ev_mode,
                visual_source=visual_source,
                visual_intent=visual_intent,
                slot_type=slot_type,
                fact_ids=raw_fact_ids,
                broll_entity_en=broll_entity_en,
                broll_query=broll_query,
                broll_image_path=broll_image_path,
                broll_credit=broll_credit,
                broll_url=broll_url,
                broll_secondary_image_path=broll_secondary_image_path,
                broll_secondary_credit=broll_secondary_credit,
                broll_secondary_url=broll_secondary_url,
            )
        )

    if not cleaned:
        return [], ""

    if len(shots) >= 2:
        effective_banned = apply_banned_shot_cap(
            shots,
            banned_shot_ids,
            hard_banned_shot_ids=hard_banned_shot_ids,
            duration_sec=dur,
            original_duration_sec=original_duration_sec,
        )
        cleaned = _enforce_shot_audit_and_zoom_lock(
            cleaned,
            shots,
            effective_banned,
            narrative_mode=narrative_mode,
            spoiler_shot_ids=spoiler_shot_ids,
            hard_banned_shot_ids=hard_banned_shot_ids,
            central_subject=central_subject,
        )
    else:
        cleaned = drop_silent_dead_beats(_deduplicate_beat_windows(cleaned, dur))
    cleaned = enforce_three_act_balance(cleaned, target_duration_preset)
    max_five, max_freeze = pacing_budget_for_beats(len(cleaned), target_duration_preset)

    # 1. Trần PacingGovernor: tối đa `max_freeze` beat `freeze_red_callout` (ưu tiên twist/impact)
    freeze_indices = [i for i, b in enumerate(cleaned) if b.impact_fx == "freeze_red_callout"]
    if len(freeze_indices) > max_freeze:

        def _freeze_priority(i: int) -> tuple[int, int, int]:
            b = cleaned[i]
            role_score = (
                2
                if b.beat_role in ("impact", "twist", "payoff")
                else (1 if b.beat_role == "hook" else 0)
            )
            return (role_score, b.intensity, -i)

        keep_freeze = set(sorted(freeze_indices, key=_freeze_priority, reverse=True)[:max_freeze])
        for i in freeze_indices:
            if i not in keep_freeze:
                cleaned[i] = cleaned[i].model_copy(
                    update={"impact_fx": "slow_push_in", "callout_text": None}
                )

    # 2. Cấm 2 beat liên tiếp cùng có `impact_fx` mạnh (`punch_zoom_shake` / `freeze_red_callout`)
    for i in range(1, len(cleaned)):
        prev_fx = cleaned[i - 1].impact_fx
        curr_fx = cleaned[i].impact_fx
        if prev_fx in STRONG_IMPACT_FX and curr_fx in STRONG_IMPACT_FX:
            if curr_fx == "freeze_red_callout" and prev_fx != "freeze_red_callout":
                cleaned[i - 1] = cleaned[i - 1].model_copy(update={"impact_fx": "slow_push_in"})
            else:
                cleaned[i] = cleaned[i].model_copy(
                    update={"impact_fx": "slow_push_in", "callout_text": None}
                )

    # 3. Trần PacingGovernor: tối đa `max_five` beat `intensity == 5` (ưu tiên hook + climax/freeze)
    five_indices = [i for i, b in enumerate(cleaned) if b.intensity == 5]
    if len(five_indices) > max_five:

        def _five_priority(i: int) -> tuple[int, int, int, int]:
            b = cleaned[i]
            is_freeze = 1 if b.impact_fx == "freeze_red_callout" else 0
            is_climax = 1 if b.beat_role in ("hook", "impact", "twist", "payoff") else 0
            is_strong = 1 if b.impact_fx in STRONG_IMPACT_FX else 0
            return (is_freeze, is_climax, is_strong, -i)

        keep_five = set(sorted(five_indices, key=_five_priority, reverse=True)[:max_five])
        for i in five_indices:
            if i not in keep_five:
                cleaned[i] = cleaned[i].model_copy(update={"intensity": 4})

    # 4. Bảo đảm `hero_beat_id` trỏ đúng vào 1 beat hợp lệ
    id_set = {b.id for b in cleaned}
    resolved_hero = (hero_beat_id or "").strip()
    if resolved_hero not in id_set:
        freeze_beat = next((b for b in cleaned if b.impact_fx == "freeze_red_callout"), None)
        if freeze_beat is not None:
            resolved_hero = freeze_beat.id
        else:
            climax_beat = max(
                cleaned,
                key=lambda b: (
                    1 if b.beat_role in ("impact", "twist", "payoff") else 0,
                    b.intensity,
                ),
            )
            resolved_hero = climax_beat.id

    return cleaned, resolved_hero


def _ensure_beat_count_for_preset(
    beats: list[VirallsBeat],
    duration_sec: float,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    *,
    max_unique_clusters: int | None = None,
    density_capped: bool = False,
) -> list[VirallsBeat]:
    """Đảm bảo số beat khớp gói thời lượng (không phình quá số cụm cảnh hoặc trần dữ kiện)."""
    if not beats:
        return []
    cfg = DURATION_PRESET_CONFIG.get(target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"])
    if density_capped:
        min_b = 5
        max_b = 7
    else:
        min_b = min(int(cfg["min_beats"]), 5) if duration_sec < 15.0 else int(cfg["min_beats"])
        max_b = int(cfg["max_beats"])
    if max_unique_clusters is not None and max_unique_clusters > 0:
        min_b = min(min_b, max_unique_clusters)
        max_b = min(max_b, max_unique_clusters)
    out = list(beats)
    while len(out) > max_b and len(out) > 3:
        # Cắt bớt beat giữa (setup/tension) trước, giữ hook đầu & twist/closing cuối!
        mid_cands = [
            i
            for i in range(1, len(out) - 1)
            if out[i].slot_type in ("setup_misdirect", "tension_clue", None)
            and out[i].beat_role not in ACT3_ROLES
        ]
        if mid_cands:
            out.pop(mid_cands[-1])
        else:
            break
    out = (
        out[:max_b]
        if len(out) > max_b and not any(b.slot_type == "closing_payoff" for b in out)
        else out
    )
    while len(out) < min_b and len(out) > 0:
        splittable = [
            i
            for i, b in enumerate(out)
            if (b.src_end - b.src_start) >= 1.6
            and b.slot_type != "closing_payoff"
            and len([s for s in re.split(r"(?<=[.!?…])\s+", b.voice.strip()) if s.strip()]) >= 2
        ]
        if not splittable:
            break
        # Ưu tiên tách các beat setup/build/tension trước để không làm rách 2 beat climax cuối
        longest_idx = max(
            splittable,
            key=lambda i: (
                0 if out[i].beat_role in ("twist", "payoff", "outro") else 1,
                out[i].src_end - out[i].src_start,
            ),
        )
        target = out[longest_idx]
        sents = [s.strip() for s in re.split(r"(?<=[.!?…])\s+", target.voice.strip()) if s.strip()]
        split_at = max(1, len(sents) // 2)
        mid = round((target.src_start + target.src_end) / 2.0, 2)
        t_shots = list(target.shot_ids or [])
        first_shots = t_shots[:1] if len(t_shots) >= 2 else t_shots
        second_shots = t_shots[1:] if len(t_shots) >= 2 else []
        first = target.model_copy(
            update={"src_end": mid, "voice": " ".join(sents[:split_at]), "shot_ids": first_shots}
        )
        second = target.model_copy(
            update={
                "id": f"b{len(out) + 1:02d}",
                "beat_role": target.beat_role
                if target.beat_role in ("twist", "payoff", "outro")
                else "build",
                "src_start": mid,
                "voice": " ".join(sents[split_at:]),
                "impact_fx": "none",
                "intensity": min(3, target.intensity),
                "shot_ids": second_shots,
                "focus_shot_id": None,
                "focus_subject": "",
            }
        )
        out[longest_idx : longest_idx + 1] = [first, second]
    min_floor = min(5, int(cfg["min_beats"]))
    if max_unique_clusters is not None and max_unique_clusters > 0:
        min_floor = min(min_floor, max_unique_clusters)
    if len(out) < min_floor:
        step = round(max(0.8, duration_sec / 5.0), 2)
        rebuilt: list[VirallsBeat] = []
        roles: tuple[BeatRole, ...] = ("hook", "setup", "build", "impact", "payoff")
        slots: tuple[ViralSlotType, ...] = (
            "hook_bait",
            "setup_misdirect",
            "tension_clue",
            "twist_reveal",
            "closing_payoff",
        )
        for i in range(5):
            src = out[i] if i < len(out) else out[-1]
            s = round(min(max(0.0, duration_sec - 0.8), i * step), 2)
            e = round(min(duration_sec, max(s + 0.8, (i + 1) * step)), 2)
            rebuilt.append(
                src.model_copy(
                    update={
                        "id": f"b{i + 1:02d}",
                        "beat_role": roles[i],
                        "slot_type": slots[i],
                        "src_start": s,
                        "src_end": e,
                        "impact_fx": "punch_zoom_shake"
                        if i == 0
                        else ("freeze_red_callout" if i == 3 else "none"),
                        "intensity": 5 if i in (0, 3) else 3,
                    }
                )
            )
        return rebuilt
    return out


def _offline_fallback_script(
    source_meta: SourceMeta,
    duration_sec: float,
    tone: str,
    *,
    callout_reveal_mode: CalloutRevealMode = "tease_then_reveal",
) -> dict[str, Any]:
    """Fallback cục bộ sạch (0 raw enum, 0 cắt nửa từ, 0 nhãn chữ thừa, 100% mute nền)."""
    _ = tone
    raw_title = (source_meta.original_title or "Câu chuyện đáng chú ý").strip()
    short_title = _trim_on_word_boundary(raw_title, 44)
    headline = _trim_on_word_boundary(raw_title, 52).upper() or "SỰ THẬT ĐẰNG SAU VIDEO NÀY"
    dur = max(4.0, duration_sec)
    seg = dur / 5.0
    use_callout = callout_reveal_mode != "off"
    beats = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 5,
            "src_start": round(max(0.0, dur * 0.60), 2),
            "src_end": round(min(dur, max(dur * 0.60 + 1.8, dur * 0.85)), 2),
            "voice": f"Khoan đã, bạn có thấy điều bất thường trong {short_title} không?",
            "orig_audio_mode": "mute",
            "impact_fx": "punch_zoom_shake",
            "focus_xy": [0.5, 0.45],
            "sfx_query": "vine boom",
        },
        {
            "id": "b02",
            "beat_role": "setup",
            "intensity": 2,
            "src_start": 0.0,
            "src_end": round(seg, 2),
            "voice": "Thoạt nhìn khung cảnh mở đầu dễ khiến nhiều người hiểu nhầm.",
            "orig_audio_mode": "mute",
            "impact_fx": "none",
            "focus_xy": [0.5, 0.5],
        },
        {
            "id": "b03",
            "beat_role": "build",
            "intensity": 4,
            "src_start": round(seg, 2),
            "src_end": round(seg * 2.5, 2),
            "voice": "Hãy để ý kỹ vị trí vừa được khoanh lại trong khung hình này.",
            "orig_audio_mode": "mute",
            "impact_fx": "freeze_red_callout" if use_callout else "slow_push_in",
            "focus_xy": [0.52, 0.46],
            "callout_text": None,
            "sfx_query": "whoosh impact",
        },
        {
            "id": "b04",
            "beat_role": "twist",
            "intensity": 5,
            "src_start": round(seg * 2.5, 2),
            "src_end": round(seg * 4.0, 2),
            "voice": "Hóa ra sự thật thực tế lại khác hẳn so với suy đoán ban đầu.",
            "orig_audio_mode": "mute",
            "impact_fx": "slow_mo_twist",
            "focus_xy": [0.54, 0.44],
        },
        {
            "id": "b05",
            "beat_role": "payoff",
            "intensity": 3,
            "src_start": round(seg * 4.0, 2),
            "src_end": round(dur, 2),
            "voice": "Bạn nghĩ sao về cú bẻ lái này, để lại bình luận nhé.",
            "orig_audio_mode": "mute",
            "impact_fx": "none",
            "focus_xy": [0.5, 0.5],
        },
    ]
    return {
        "headline_text": headline,
        "thumbnail_hook": "SỰ THẬT BẤT NGỜ",
        "hero_beat_id": "b03" if use_callout else "b04",
        "beats": beats,
    }


def resolve_viralls_director_model(requested: str | None = None) -> list[str]:
    """Trả về chuỗi model Viralls Director (3.6 -> 3.5 -> 3.1, cấm hạ về Gemini 2.x)."""
    clean = str(requested or "").strip()
    while clean.startswith("models/"):
        clean = clean[len("models/") :].strip()
    if clean not in VIRALLS_DIRECTOR_MODELS:
        clean = DEFAULT_VIRALLS_DIRECTOR_MODEL
    idx = VIRALLS_DIRECTOR_MODELS.index(clean)
    return list(VIRALLS_DIRECTOR_MODELS[idx:])


def _split_api_key_items(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        items = re.split(r"[\s,;]+", str(raw or "").strip())
    return [item for item in items if item]


def _resolve_viralls_gemini_key_pool(
    api_key: str | None = None,
    workspace_dir: Path | None = None,
) -> list[str]:
    """Gom pool GEMINI API key hợp lệ từ tham số, env, `.env` và `settings/app.json`."""
    candidates: list[str] = []
    if api_key is not None:
        candidates.extend(_split_api_key_items(api_key))
        # Khi test/caller truyền tường minh 1 chuỗi key không hợp lệ -> không rò rỉ sang .env thật
        if not any(is_valid_gemini_api_key(c) for c in candidates):
            return []
    else:
        loaded = load_gemini_api_key()
        if loaded:
            candidates.append(loaded)
        env_map = _read_env_file(REPO_ROOT / ".env")
        for source_map in (os.environ, env_map):
            for k_name in ("GEMINI_API_KEYS", "GEMINI_API_KEY"):
                candidates.extend(_split_api_key_items(source_map.get(k_name, "")))
            for idx in range(1, 10):
                candidates.extend(_split_api_key_items(source_map.get(f"GEMINI_API_KEY_{idx}", "")))
        if workspace_dir is not None:
            app_json = Path(workspace_dir) / "settings" / "app.json"
            if app_json.is_file():
                try:
                    raw_cfg = json.loads(app_json.read_text(encoding="utf-8"))
                    if isinstance(raw_cfg, dict):
                        candidates.extend(_split_api_key_items(raw_cfg.get("gemini_api_keys")))
                        candidates.extend(_split_api_key_items(raw_cfg.get("gemini_api_key")))
                except Exception:
                    pass

    seen: set[str] = set()
    pool: list[str] = []
    for cand in candidates:
        clean = cand.strip().strip('"').strip("'")
        if clean and clean not in seen and is_valid_gemini_api_key(clean):
            seen.add(clean)
            pool.append(clean)
    return pool


def _resolve_viralls_gemini_key(
    api_key: str | None = None,
    workspace_dir: Path | None = None,
) -> str:
    pool = _resolve_viralls_gemini_key_pool(api_key=api_key, workspace_dir=workspace_dir)
    if pool:
        return pool[0]
    direct = (api_key or "").strip()
    return direct


def _encode_contact_sheet_b64(contact_sheet_path: Path) -> str:
    raw = contact_sheet_path.read_bytes()
    if len(raw) <= 550_000:
        return base64.b64encode(raw).decode("ascii")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=76, optimize=True)
            data = buf.getvalue()
            if len(data) <= 1_200_000:
                return base64.b64encode(data).decode("ascii")
            buf2 = io.BytesIO()
            rgb.save(buf2, format="JPEG", quality=65, optimize=True)
            return base64.b64encode(buf2.getvalue()).decode("ascii")
    except Exception:
        return base64.b64encode(raw).decode("ascii")


def _post_gemini_with_fallback(
    payload: dict[str, Any],
    *,
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 60.0,
) -> tuple[dict[str, Any], str]:
    """Xoay vòng hết pool API key trên từng model trước khi trượt bậc 3.6 -> 3.5 -> 3.1."""
    key_pool = _resolve_viralls_gemini_key_pool(api_key=api_key, workspace_dir=workspace_dir)
    if not key_pool:
        raise GeminiClientError(
            "Chưa cấu hình hoặc GEMINI_API_KEY không hợp lệ trong .env.",
            status_code=401,
            reason="invalid_or_missing_api_key",
        )

    models_ladder = resolve_viralls_director_model(director_model)
    last_exc: Exception | None = None

    with httpx.Client(timeout=timeout, transport=transport) as client:
        for model_id in models_ladder:
            url = build_gemini_url(model_id)
            for key_idx, key in enumerate(key_pool):
                headers = build_gemini_headers(key)
                for attempt in range(2):
                    try:
                        resp = client.post(url, json=payload, headers=headers)
                    except (httpx.TimeoutException, httpx.RequestError) as exc:
                        last_exc = GeminiClientError(
                            f"Lỗi kết nối/timeout Gemini ({model_id}, "
                            f"{exc.__class__.__name__}: {exc})",
                            reason="network_error",
                        )
                        if attempt == 0:
                            time.sleep(0.5)
                            continue
                        break

                    if resp.status_code in (429, 500, 502, 503, 504):
                        last_exc = GeminiClientError(
                            f"Gemini ({model_id}) trả HTTP {resp.status_code}: {resp.text[:200]}",
                            status_code=resp.status_code,
                            reason="rate_limited" if resp.status_code == 429 else "http_error",
                        )
                        if resp.status_code != 429 and attempt == 0:
                            time.sleep(0.5)
                            continue
                        # 429 hoặc lỗi server lặp lại -> xoay sang key kế tiếp trong pool
                        logger.warning(
                            "Gemini %s HTTP %s ở key #%d/%d — chuyển key/bậc kế",
                            model_id,
                            resp.status_code,
                            key_idx + 1,
                            len(key_pool),
                        )
                        break

                    if resp.status_code in (400, 401, 403, 404):
                        last_exc = GeminiClientError(
                            f"Gemini ({model_id}) từ chối HTTP {resp.status_code}: "
                            f"{resp.text[:220]}",
                            status_code=resp.status_code,
                            reason="model_or_key_unavailable",
                        )
                        logger.warning(
                            "Gemini %s HTTP %s ở key #%d/%d — chuyển key/bậc kế",
                            model_id,
                            resp.status_code,
                            key_idx + 1,
                            len(key_pool),
                        )
                        break

                    if resp.status_code >= 400:
                        last_exc = GeminiClientError(
                            f"Gemini ({model_id}) trả HTTP {resp.status_code}: {resp.text[:240]}",
                            status_code=resp.status_code,
                            reason="http_error",
                        )
                        break

                    try:
                        data = resp.json()
                        candidates = data.get("candidates") or []
                        parts = (
                            candidates[0].get("content", {}).get("parts", []) if candidates else []
                        )
                        raw_text = "".join(str(p.get("text", "")) for p in parts).strip()
                        if not raw_text:
                            raise GeminiClientError(
                                f"Gemini ({model_id}) không trả nội dung văn bản",
                                reason="invalid_response",
                            )
                        parsed = json.loads(_extract_json_text(raw_text))
                        if (
                            isinstance(parsed, list)
                            and len(parsed) == 1
                            and isinstance(parsed[0], dict)
                        ):
                            parsed = parsed[0]
                        if not isinstance(parsed, dict):
                            raise GeminiClientError(
                                f"Gemini ({model_id}) không trả JSON object",
                                reason="invalid_response",
                            )
                        return parsed, model_id
                    except (GeminiClientError, json.JSONDecodeError, ValueError) as exc:
                        last_exc = (
                            exc
                            if isinstance(exc, GeminiClientError)
                            else GeminiClientError(
                                f"Gemini ({model_id}) trả JSON lỗi ({exc})",
                                reason="invalid_response",
                            )
                        )
                        if attempt == 0:
                            time.sleep(0.5)
                            continue
                        break

    assert last_exc is not None
    raise last_exc


def _filter_chapter_transcript(transcript: str) -> str:
    """Lọc bỏ dòng B-ROLL chương lạ để Pha 1 chỉ kể sâu đúng 1 câu chuyện."""
    if not transcript.strip():
        return ""
    kept = [ln for ln in transcript.splitlines() if "[B-ROLL" not in ln.upper()]
    return "\n".join(kept).strip()


_DENSITY_CAP_CFG: dict[str, Any] = {
    "min_beats": 5,
    "max_beats": 7,
    "target_sec": "35–48",
    "max_dur_sec": 50.0,
    "target_words": "95–135",
    "min_act3_beats": 2,
    "max_intensity_5": 2,
    "max_freeze": 1,
}

_EMPTY_MORALIZING_RE = re.compile(
    r"(?i)(?:cú\s+ngã\s+đau\s+đớn|không\s+hề\s+bất\s+bại|không\s+ai\s+bất\s+bại|"
    r"bài\s+học\s+đắt\s+giá|giáng\s+đòn\s+mạnh\s+vào\s+uy\s+tín|nhìn\s+lại\s+toàn\s+bộ\s+sự\s+việc|"
    r"đến\s+cuối\s+cùng[,:\s]+câu\s+trả\s+lời\s+đã\s+rõ|"
    r"mắc\s+sai\s+lầm\s+nghiêm\s+trọng\s+như\s+bất\s+kỳ|bài\s+học\s+nhớ\s+đời|"
    r"không\s+gì\s+là\s+hoàn\s+hảo\s+tuyệt\s+đối)"
)

_ANAPHORA_PHRASE_RE = re.compile(
    r"(?i)\b(?:sự\s+cố|lỗi|vụ|chiếc|cơ\s+chế|chi\s+tiết|bí\s+mật|hiện\s+tượng|thiết\s+kế|hệ\s+thống)"
    r"\s+([^.,!?;:]{2,36}?)\s+(?:này|ấy|đó)\b"
)

_ANAPHORA_STOPWORDS: frozenset[str] = frozenset(
    {
        "cua",
        "ve",
        "nay",
        "ay",
        "do",
        "rat",
        "cuc",
        "ky",
        "nghiem",
        "trong",
        "lich",
        "su",
        "dau",
        "don",
        "nguy",
        "hiem",
        "la",
        "thu",
        "vi",
        "bi",
        "an",
        "bat",
        "ngo",
    }
)

_SPOILER_STOPWORDS: frozenset[str] = frozenset(
    {
        "su",
        "that",
        "la",
        "hoa",
        "ra",
        "chi",
        "vi",
        "do",
        "khien",
        "bi",
        "duoc",
        "nhung",
        "va",
        "cua",
        "trong",
        "mot",
        "chiec",
        "xe",
        "hang",
        "nguoi",
        "khi",
        "sau",
        "nay",
        "ay",
        "tu",
        "cho",
        "toi",
        "tren",
        "tai",
        "den",
        "o",
        "thuc",
        "chat",
        "bang",
    }
)


def compute_density_capped_preset(
    transcript: str,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    verified_facts_count: int | None = None,
) -> tuple[TargetDurationPreset, dict[str, Any], bool]:
    """Khóa Data Density Cap về 5–7 beats (35–48s) nếu nguồn Listicle mỏng dữ kiện."""
    base_cfg = DURATION_PRESET_CONFIG.get(
        target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"]
    )
    if target_duration_preset == "short_30s":
        return target_duration_preset, dict(base_cfg), False

    clean = _filter_chapter_transcript(transcript) or transcript or ""
    stripped = re.sub(r"\[[^\]]+\]", " ", clean)
    real_words = len(re.findall(r"[^\W_]+", stripped))

    thin_transcript = 0 < real_words < 120
    thin_facts = (
        verified_facts_count is not None
        and verified_facts_count <= 3
        and (real_words == 0 or real_words < 180)
    )
    if thin_transcript or thin_facts:
        return "short_45s", dict(_DENSITY_CAP_CFG), True
    return target_duration_preset, dict(base_cfg), False


def detect_dangling_anaphora(beats: Sequence[Any]) -> list[str]:
    """Bắt cụm chỉ định mù (`sự cố X này`, `lỗi X này`) chưa từng giới thiệu ở beat trước."""
    prior_tokens: set[str] = set()
    issues: list[str] = []
    for idx, b in enumerate(beats):
        bid = str(
            (b.get("id") if isinstance(b, dict) else getattr(b, "id", "")) or f"b{idx + 1:02d}"
        )
        voice = str(
            (b.get("voice") if isinstance(b, dict) else getattr(b, "voice", "")) or ""
        ).strip()
        if not voice:
            continue
        voice_fold_tokens = set(_fold_plain_vi(voice).split())
        has_inline_explain = bool(
            re.search(r"(?i)(?:này|ấy|đó)[^.!?]{0,20}\b(?:vì|do|bởi|bắt nguồn|xảy ra khi)\b", voice)
        )
        for m in _ANAPHORA_PHRASE_RE.finditer(voice):
            noun_phrase = m.group(1) or ""
            core_tokens = [
                t
                for t in _fold_plain_vi(noun_phrase).split()
                if len(t) >= 3 and t not in _ANAPHORA_STOPWORDS
            ]
            if core_tokens and not any(t in prior_tokens for t in core_tokens):
                if not has_inline_explain:
                    issues.append(f"{bid}: '{m.group(0).strip()}'")
        prior_tokens.update(t for t in voice_fold_tokens if len(t) >= 3)
    return issues


_PREMATURE_REVEAL_RE = re.compile(
    r"(?i)\b(?:hóa\s+ra|thực\s+chất|thực\s+tế|thật\s+ra|sự\s+thật\s+là)\b"
)


def detect_early_spoiler(
    blueprint: StoryBlueprint | dict[str, Any] | None,
    beats: Sequence[Any],
) -> list[str]:
    """Bắt lỗi spoil sớm `real_truth_payoff` ở Ô 1 (`hook_bait`) & Ô 2 (`setup_misdirect`)."""
    if not blueprint or not beats:
        return []
    bp = blueprint if isinstance(blueprint, dict) else blueprint.model_dump()
    if str(bp.get("narrative_mode") or "").strip().lower() != "plot_twist_misdirect":
        return []
    payoff = str(bp.get("real_truth_payoff") or "").strip()
    if not payoff:
        return []
    setup_blob = f"{bp.get('central_subject', '')} {bp.get('false_expectation_setup', '')}"
    setup_tokens = set(_fold_plain_vi(setup_blob).split())
    payoff_tokens = [
        t
        for t in dict.fromkeys(_fold_plain_vi(payoff).split())
        if len(t) >= 3 and t not in _SPOILER_STOPWORDS and t not in setup_tokens
    ]
    if not payoff_tokens:
        return []

    leaked_all: list[str] = []
    for idx_b, b in enumerate(beats):
        sl = _infer_slot_type(b, idx_b, len(beats))
        if sl not in ("hook_bait", "setup_misdirect"):
            continue
        b_voice = str((b.get("voice") if isinstance(b, dict) else getattr(b, "voice", "")) or "")
        m_rev = _PREMATURE_REVEAL_RE.search(b_voice)
        if m_rev:
            phrase = m_rev.group(0).strip().lower()
            if phrase not in leaked_all:
                leaked_all.append(phrase)
        b_tokens = set(_fold_plain_vi(b_voice).split())
        leaked = [t for t in payoff_tokens if t in b_tokens]
        threshold = 1 if len(payoff_tokens) <= 2 else 2
        if len(leaked) >= threshold or (leaked and m_rev is not None):
            for t in leaked:
                if t not in leaked_all:
                    leaked_all.append(t)
    return leaked_all


def _parse_story_blueprint(
    raw_obj: Any,
    fallback_mode: NarrativeMode = "plot_twist_misdirect",
) -> StoryBlueprint | None:
    if isinstance(raw_obj, StoryBlueprint):
        return raw_obj
    if not isinstance(raw_obj, dict):
        return None
    mode_raw = str(raw_obj.get("narrative_mode") or fallback_mode).strip().lower()
    mode: NarrativeMode = (
        mode_raw if mode_raw in ("plot_twist_misdirect", "truth_decode") else fallback_mode  # type: ignore[assignment]
    )
    facts: list[VerifiedFact] = []
    for i, row in enumerate(raw_obj.get("verified_facts") or ()):
        if isinstance(row, VerifiedFact):
            facts.append(row)
        elif isinstance(row, dict) and str(row.get("fact") or "").strip():
            facts.append(
                VerifiedFact(
                    id=str(row.get("id") or f"F{i + 1}").strip() or f"F{i + 1}",
                    fact=" ".join(str(row.get("fact") or "").split()).strip(),
                    source_evidence=" ".join(str(row.get("source_evidence") or "").split()).strip(),
                )
            )
    bp = StoryBlueprint(
        narrative_mode=mode,
        central_subject=" ".join(str(raw_obj.get("central_subject") or "").split()).strip(),
        false_expectation_setup=" ".join(
            str(raw_obj.get("false_expectation_setup") or "").split()
        ).strip(),
        verified_facts=facts,
        real_truth_payoff=" ".join(str(raw_obj.get("real_truth_payoff") or "").split()).strip(),
        closing_punch=" ".join(str(raw_obj.get("closing_punch") or "").split()).strip(),
    )
    if not any([bp.central_subject, bp.real_truth_payoff, bp.closing_punch, bp.verified_facts]):
        return None
    return bp


def validate_viral_blueprint(
    raw_script: dict[str, Any],
    *,
    narrative_mode: NarrativeMode = "plot_twist_misdirect",
    transcript: str = "",
    duration_sec: float = 0.0,
    target_duration_preset: TargetDurationPreset = "standard_65s",
) -> dict[str, Any]:
    """Kiểm định cứng TruthAnchor + 5 Ô + Anaphora + Early-Spoiler + Anti-Moralizing."""
    _ = duration_sec
    issues: list[str] = []
    bp = _parse_story_blueprint(raw_script.get("story_blueprint"), fallback_mode=narrative_mode)
    beats = [b for b in (raw_script.get("beats") or []) if isinstance(b, dict)]

    if bp is None:
        issues.append("Thiếu khối `story_blueprint` (TruthAnchor) ở đầu JSON.")
        facts_cnt: int | None = None
    else:
        facts_cnt = len(bp.verified_facts)
        if not bp.central_subject:
            issues.append("`story_blueprint.central_subject` bị rỗng.")
        if facts_cnt < 2:
            issues.append(
                "`story_blueprint.verified_facts` cần tối thiểu 2 sự kiện thật có bằng chứng."
            )
        if not bp.real_truth_payoff:
            issues.append("`story_blueprint.real_truth_payoff` (đích đến lật bài/giải mã) bị rỗng.")
        if not bp.closing_punch:
            issues.append("`story_blueprint.closing_punch` bị rỗng.")
        if narrative_mode == "plot_twist_misdirect" and not bp.false_expectation_setup:
            issues.append("`plot_twist_misdirect` bắt buộc điền `false_expectation_setup`.")

    _eff_preset, _cap_cfg, density_capped = compute_density_capped_preset(
        transcript, target_duration_preset, verified_facts_count=facts_cnt
    )
    if density_capped and len(beats) > 7:
        issues.append(f"Data Density Cap: nguồn mỏng chỉ cho 5–7 beat, đang có {len(beats)} beat.")

    slots: list[ViralSlotType] = []
    hook_n = twist_n = close_n = 0
    order_valid = True
    prev_rank = -1
    moralizing_hits: list[str] = []

    for i, b in enumerate(beats):
        sl = _infer_slot_type(b, i, len(beats))
        slots.append(sl)
        rank = _SLOT_ORDER[sl]
        if rank < prev_rank:
            order_valid = False
        prev_rank = rank
        if sl == "hook_bait":
            hook_n += 1
        elif sl == "twist_reveal":
            twist_n += 1
        elif sl == "closing_payoff":
            close_n += 1

        voice = str(b.get("voice") or "").strip()
        if sl in ("setup_misdirect", "tension_clue", "twist_reveal", "closing_payoff"):
            if not str(b.get("visual_intent") or "").strip():
                issues.append(f"{b.get('id', f'b{i + 1}')} thiếu `visual_intent`.")
            if sl in ("tension_clue", "twist_reveal") and not (b.get("fact_ids") or []):
                issues.append(f"{b.get('id', f'b{i + 1}')} ({sl}) phải gắn `fact_ids` thật.")
        if sl in ("twist_reveal", "closing_payoff") and _EMPTY_MORALIZING_RE.search(voice):
            moralizing_hits.append(str(b.get("id") or f"b{i + 1:02d}"))
        if sl == "closing_payoff" and len(voice.split()) > 16:
            issues.append(
                f"Ô 5 `closing_payoff` ({len(voice.split())} từ) quá dài (>16 từ, dễ vượt 4.5s)."
            )

    if not order_valid:
        issues.append(f"Thứ tự 5 ô `slot_type` bị đảo lộn: {slots}.")
    if hook_n != 1:
        issues.append(f"Ô 1 `hook_bait` phải có đúng 1 beat (đang có {hook_n}).")
    if twist_n < 1:
        issues.append("Ô 4 `twist_reveal` bắt buộc có >= 1 beat lật bài/giải mã.")
    if close_n != 1:
        issues.append(f"Ô 5 `closing_payoff` phải có đúng 1 beat duy nhất (đang có {close_n}).")
    if moralizing_hits:
        issues.append(f"Chứa văn đạo lý rỗng ở {moralizing_hits}.")

    anaphora = detect_dangling_anaphora(beats)
    if anaphora:
        issues.append(f"Dangling anaphora (nhảy cóc đại từ mù chưa giới thiệu): {anaphora}.")

    early_spoilers = detect_early_spoiler(bp, beats)
    if early_spoilers:
        issues.append(f"Spoil sớm `real_truth_payoff` ngay Ô 1–2: {early_spoilers}.")

    closing_overlap_ratio = 0.0
    if len(beats) >= 2:
        last_toks = {
            t
            for t in _fold_plain_vi(str(beats[-1].get("voice") or "")).split()
            if len(t) >= 3 and t not in _SPOILER_STOPWORDS
        }
        prev_toks = {
            t
            for t in _fold_plain_vi(str(beats[-2].get("voice") or "")).split()
            if len(t) >= 3 and t not in _SPOILER_STOPWORDS
        }
        if len(last_toks) >= 3 and len(prev_toks) >= 3:
            closing_overlap_ratio = round(
                len(last_toks & prev_toks) / float(min(len(last_toks), len(prev_toks))), 3
            )
            if closing_overlap_ratio >= 0.60:
                issues.append(
                    f"Ô 5 `closing_payoff` lặp ý ({closing_overlap_ratio:.0%}) với beat liền "
                    "trước; hãy viết câu chốt khác biệt, súc tích hơn."
                )

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "hook_bait_beats": hook_n,
        "twist_reveal_beats": twist_n,
        "closing_payoff_beats": close_n,
        "dangling_anaphora_count": len(anaphora),
        "dangling_anaphora_details": anaphora,
        "early_spoiler_violation": len(early_spoilers),
        "early_spoiler_terms": early_spoilers,
        "empty_moralizing_hits": moralizing_hits,
        "closing_overlap_ratio": closing_overlap_ratio,
        "slot_order_valid": order_valid,
        "density_capped": density_capped,
    }


def _pass1_write_narrative_script(
    source_meta: SourceMeta,
    duration_sec: float,
    tone: str,
    transcript: str,
    *,
    narrative_mode: NarrativeMode | None = None,
    contact_sheet_path: Path | None = None,
    attach_contact_sheet: bool = False,
    context_notes: str = "",
    reference_snippets: str = "",
    callout_reveal_mode: CalloutRevealMode = "off",
    target_duration_preset: TargetDurationPreset = "standard_65s",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    extra_feedback: str = "",
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    """Pha 1: Lập TruthAnchor + viết kịch bản 5 Ô (kèm Contact Sheet nếu clip ngắn hành động)."""
    tone_guide = _TONE_GUIDES.get(tone, _TONE_GUIDES["shock_twist"])
    eff_mode: NarrativeMode = narrative_mode or default_narrative_mode_for_tone(tone)
    _eff_preset, preset_cfg, density_capped = compute_density_capped_preset(
        transcript, target_duration_preset
    )
    story_chapter = (source_meta.selected_story_chapter or "").strip()
    clean_transcript = _filter_chapter_transcript(transcript) or transcript
    seg_lines = [
        f"- [{s.local_start:.1f}s..{s.local_end:.1f}s] "
        f"(gốc {_fmt_orig_mmss(s.orig_start)}–{_fmt_orig_mmss(s.orig_end)}) "
        f"{s.chapter_title or s.reason}".strip()
        for s in (source_meta.selected_segments or [])
        if not s.is_broll_supplement
    ]
    seg_map_txt = "\n".join(seg_lines) if seg_lines else "(video nguồn đơn 1 khúc)"
    climax_txt = (
        "\n".join(f"- {f}" for f in (source_meta.climax_facts or []))
        if source_meta.climax_facts
        else "(đọc kỹ transcript & context_notes để lấy sự kiện kết cục thật)"
    )

    mode_guide = (
        "ĐƯỜNG RAY 1 — `plot_twist_misdirect` (*Gài bẫy dẫn dắt → Bẻ lái bật ngửa*):\n"
        "- Nửa đầu (Ô 1 `hook_bait` + Ô 2 `setup_misdirect`) ĐƯỢC PHÉP kể hơi lố, cài bẫy "
        "nhận thức khiến người xem TƯỞNG chuyện đi theo hướng A (bám vào hình ảnh đầu clip).\n"
        "- TUYỆT ĐỐI KHÔNG spoil `real_truth_payoff` ở Ô 1 VÀ Ô 2; "
        "Ô 3 chỉ thả 1 manh mối nghi ngờ; "
        "chỉ tới Ô 4 (`twist_reveal`) mới lật bài 100% khiến người xem bật ngửa 'hóa ra là vậy!'."
        if eff_mode == "plot_twist_misdirect"
        else "ĐƯỜNG RAY 2 — `truth_decode` (*Giải mã sự thật*):\n"
        "- Ô 1 nêu nghịch lý/câu hỏi gây tò mò gắn đích danh chủ thể, Ô 2–3 bóc dẫn chứng thật "
        "F1–F3 từ nguồn, Ô 4 (`twist_reveal`) giải mã cơ chế/nguyên nhân thật rõ ràng, "
        "Ô 5 chốt hậu quả cụ thể trong 1 câu ngắn."
    )
    cap_note = (
        " (ĐÃ KÍCH HOẠT DATA DENSITY CAP — nguồn dữ kiện ngắn nên khóa chặt 5–7 beat, 35–48s, "
        "CẤM bơm nước đạo lý rỗng!)"
        if density_capped
        else ""
    )

    prompt = (
        "Bạn là Biên kịch trưởng (Pha 1/2) cho kênh YouTube Shorts / Reels tiếng Việt "
        "Hay Biết Tuốt (HBT).\n"
        "NHIỆM VỤ BẮT BUỘC: Lập `story_blueprint` (TruthAnchor) TRƯỚC RỒI MỚI viết từng beat "
        "theo đúng Khung Xương 5 Ô Cố Định — chưa cần chọn mã shot.\n\n"
        f"- Tiêu đề video gốc: {source_meta.original_title or 'Không rõ'}\n"
        f"- Chủ đề/Chương duy nhất: `{story_chapter or 'Toàn clip'}`\n"
        f"- Thời lượng nguồn cục bộ: {duration_sec:.2f}s\n"
        f"- Mục tiêu gói `{target_duration_preset}`{cap_note}: **{preset_cfg['min_beats']}–"
        f"{preset_cfg['max_beats']} beats**, **{preset_cfg['target_words']} từ** "
        f"(**{preset_cfg['target_sec']}s**).\n"
        f"- Giọng điệu ({tone}): {tone_guide}\n"
        f"- {mode_guide}\n"
        f"- Phân đoạn đã trích:\n{seg_map_txt}\n"
        f"- Chi tiết nguồn (`CLIMAX_FACTS`):\n{climax_txt}\n"
        f"- Transcript gốc:\n"
        f"{clean_transcript[:6500] if clean_transcript else '(không có)'}\n"
        f"- Ghi chú sự thật:\n"
        f"{context_notes.strip()[:1200] if context_notes.strip() else '(không có)'}\n"
        f"- Tham khảo bổ sung:\n"
        f"{reference_snippets.strip()[:1200] if reference_snippets.strip() else '(không có)'}\n\n"
        "LUẬT BẮT BUỘC PHA 1:\n"
        + (
            f"1. **KHÓA 1 CÂU CHUYỆN DUY NHẤT (`{story_chapter}`):** "
            if story_chapter
            else "1. **KHÓA 1 CÂU CHUYỆN DUY NHẤT:** "
        )
        + "**LẬP `story_blueprint` TRƯỚC KHI VIẾT THOẠI:**\n"
        "   - `narrative_mode`: `'" + eff_mode + "'`.\n"
        "   - `central_subject`: ĐÚNG 1 câu chuyện duy nhất (cấm gộp 101 chuyện rời rạc).\n"
        "   - `false_expectation_setup`: Giả thuyết đánh lừa / cách hiểu lố ở nửa đầu.\n"
        "   - `verified_facts`: 4–5 sự kiện thật (`F1..F5`, cùng 1 chủ thể chính, KHÔNG trộn "
        "mẫu xe khác).\n"
        "   - `real_truth_payoff`: Sự thật / cú bẻ lái thật giải đáp trọn vẹn mọi tò mò ở Ô 4.\n"
        "   - `closing_punch`: Hậu quả thật / câu chốt gắt `<= 15 từ` cho Ô 5.\n"
        "2. **KHÓA KHUNG XƯƠNG 5 Ô ĐÚNG THỨ TỰ (`slot_type`):**\n"
        "   - MỌI beat thuộc `setup_misdirect`, `tension_clue`, `twist_reveal`, `closing_payoff` "
        "BẮT BUỘC điền mảng `fact_ids` khác rỗng trỏ tới `F1..F5` tương ứng!\n"
        "   - ĐỘ DÀI MỖI CÂU KỂ: giữ **10–14 từ/beat** (gọn ~3.2–4.2s, TRÁNH vượt 16 từ).\n"
        "   - **Ô 1 `hook_bait` (ĐÚNG 1 beat, 10–14 từ):** Đánh thẳng móc tò mò/cài bẫy "
        "(KHÔNG spoil `real_truth_payoff` nếu là `plot_twist_misdirect`).\n"
        "   - **Ô 2 `setup_misdirect` (1–2 beat):** Dẫn bối cảnh / củng cố hướng A + `['F1']`.\n"
        "   - **Ô 3 `tension_clue` (1–2 beat):** Thả manh mối `fact_ids` khiến người xem nghi.\n"
        "     TUYỆT ĐỐI KHÔNG dùng cụm `X này/ấy/đó` nếu từ khóa `X` chưa xuất hiện ở beat trước!\n"
        "   - **Ô 4 `twist_reveal` (1–2 beat, vùng 65–88%):** LẬT BÀI 100%! Giải mã thẳng "
        "`real_truth_payoff` + bằng chứng cụ thể (`fact_ids`).\n"
        "   - **Ô 5 `closing_payoff` (ĐÚNG 1 beat duy nhất, TỐI ĐA 15 TỪ `<= 4.5s`):** Chốt đúng "
        "`closing_punch`. **CẤM TUYỆT ĐỐI** văn đạo lý rỗng ('cú ngã đau đớn', "
        "'không hề bất bại', 'bài học đắt giá'...).\n"
        "3. **MẠCH NỐI & `broll_query` HIỆN ĐẠI:**\n"
        "   - Từ beat 2 trở đi phải có cầu nối tự nhiên với beat trước; CẤM từ kỹ thuật.\n"
        "   - Với chuyện hiện đại (sau 2000), `broll_query` PHẢI chỉ rõ dòng sản phẩm/xe hiện đại "
        "(vd `'Ferrari 458 Italia'`, `'Ferrari 488 GTB'`, `'Justin Bieber Ferrari 458'`), "
        "tuyệt đối không điền tên 1 từ mơ hồ (như chỉ `'Justin'`) hay gợi ý xe cổ 1960s–1980s.\n"
        f"4. PacingGovernor (`{callout_reveal_mode}`): tối đa "
        f"{preset_cfg['max_intensity_5']} beat `intensity == 5`"
        + (
            ", tối đa 1 `freeze_red_callout`."
            if callout_reveal_mode != "off"
            else ", KHÔNG dùng `freeze_red_callout`."
        )
        + "\n5. Trả về ĐÚNG JSON object:\n"
        "{\n"
        '  "story_blueprint": {\n'
        f'    "narrative_mode": "{eff_mode}",\n'
        '    "central_subject": "1 câu chuyện trọng tâm duy nhất",\n'
        '    "false_expectation_setup": "Giả thuyết đánh lừa nửa đầu",\n'
        '    "verified_facts": [\n'
        '      {"id": "F1", "fact": "Dữ kiện thật có con số cụ thể", "source_evidence": "..."}\n'
        "    ],\n"
        '    "real_truth_payoff": "Đích đến bẻ lái / giải mã thật",\n'
        '    "closing_punch": "Câu chốt hậu quả thật <= 15 từ"\n'
        "  },\n"
        '  "headline_text": "TIÊU ĐỀ IN HOA <= 55 KÝ TỰ",\n'
        '  "thumbnail_hook": "2-5 TỪ HOOK SẠCH",\n'
        '  "hero_beat_id": "b04",\n'
        '  "beats": [\n'
        "    {\n"
        '      "id": "b01",\n'
        '      "slot_type": "hook_bait|setup_misdirect|tension_clue|twist_reveal|closing_payoff",\n'
        '      "beat_role": "hook|setup|build|tension|evidence|impact|twist|payoff|outro",\n'
        '      "fact_ids": ["F1"],\n'
        '      "intensity": 1..5,\n'
        '      "voice": "Câu kể tiếng Việt liền mạch có cầu nối từ beat trước",\n'
        '      "visual_intent": "Cảnh thực tế cần thấy đúng beat này",\n'
        '      "broll_entity_en": "Ferrari 488 GTB",\n'
        '      "broll_query": "Ferrari 488 GTB red modern",\n'
        '      "impact_fx": "none|slow_push_in|punch_zoom_shake|slow_mo_twist",\n'
        '      "sfx_query": null\n'
        "    }\n"
        "  ]\n"
        "}"
    )
    prompt_text = (
        prompt if not extra_feedback else f"{prompt}\n\nLƯU Ý SỬA LẠI NGAY:\n{extra_feedback}"
    )
    use_cs = bool(
        attach_contact_sheet
        and contact_sheet_path is not None
        and Path(contact_sheet_path).is_file()
    )
    if use_cs:
        prompt_text = (
            f"{prompt_text}\n\nQUAN SÁT CONTACT SHEET MỞ ĐẦU: Clip ngắn — Ô 1 `hook_bait` "
            "và Ô 2 `setup_misdirect` phải bám đúng động tác đang thấy ở `[S01–S02]` trên hình."
        )
    parts: list[dict[str, Any]] = [{"text": prompt_text}]
    if use_cs and contact_sheet_path is not None:
        parts.append(
            {
                "inlineData": {
                    "mimeType": "image/jpeg",
                    "data": _encode_contact_sheet_b64(Path(contact_sheet_path)),
                }
            }
        )
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.35,
            "responseMimeType": "application/json",
        },
    }
    return _post_gemini_with_fallback(
        payload,
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=55.0,
    )


def _pass2_cast_visuals_to_beats(
    pass1_script: dict[str, Any],
    contact_sheet_path: Path,
    source_meta: SourceMeta,
    duration_sec: float,
    *,
    narrative_mode: NarrativeMode | None = None,
    lock_source_video: bool = False,
    extra_sheet_paths: Sequence[Path] = (),
    shots: Sequence[ShotInfo] = (),
    callout_reveal_mode: CalloutRevealMode = "off",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    """Pha 2 (Vision + Shot Transcript): Lọc chữ conflict/meme, khóa anti-spoiler & Wikimedia."""
    sheet_paths = [contact_sheet_path, *[p for p in extra_sheet_paths if Path(p).is_file()]]
    sheet_b64_list = [_encode_contact_sheet_b64(Path(p)) for p in sheet_paths]
    _ = source_meta

    shot_lines = []
    for s in shots:
        audio_part = (
            f" | AUDIO: {s.audio_tag}, peak {s.peak_dbfs:.1f}dB"
            if s.audio_tag is not None and s.peak_dbfs is not None
            else ""
        )
        tr_clean = (s.source_transcript or "").strip()
        tr_part = f' | GỐC ĐANG NÓI: "{tr_clean[:140]}"' if tr_clean else ""
        cluster_part = f" | CLUSTER:{s.visual_cluster_id}" if s.visual_cluster_id else ""
        shot_lines.append(
            f"- [SHOT {s.shot_id} | {s.start:.2f}–{s.end:.2f}s "
            f"(dài {s.end - s.start:.2f}s){cluster_part}{tr_part}{audio_part}]"
        )
    shot_manifest = "\n".join(shot_lines) if shot_lines else "(không tách shot)"

    pass1_beats = pass1_script.get("beats") or []
    compact_beats = [
        {
            "id": str(b.get("id") or f"b{i + 1:02d}"),
            "slot_type": _infer_slot_type(b, i, len(pass1_beats)),
            "beat_role": b.get("beat_role", "build"),
            "voice": b.get("voice", ""),
            "visual_intent": b.get("visual_intent", ""),
            "broll_entity_en": b.get("broll_entity_en", ""),
            "broll_query": b.get("broll_query", ""),
        }
        for i, b in enumerate(pass1_beats)
        if isinstance(b, dict)
    ]
    n_beats = len(compact_beats)
    max_wiki = max(1, int(math.floor(n_beats * 0.45))) if n_beats else 0
    bp = pass1_script.get("story_blueprint") or {}
    eff_mode = str(
        narrative_mode or (bp.get("narrative_mode") if isinstance(bp, dict) else "") or ""
    ).strip()
    bp_summary = (
        f"- TruthAnchor ({eff_mode or 'truth_decode'}):\n"
        f"  + Chủ thể chính: {bp.get('central_subject', '')}\n"
        f"  + Đích thật (`real_truth_payoff`): {bp.get('real_truth_payoff', '')}\n\n"
        if isinstance(bp, dict) and bp
        else ""
    )

    anti_spoiler_rule = (
        "   - **ANTI-SPOILER (`spoiler_shot_ids`):** Liệt kê mọi shot làm LỘ ĐÁP ÁN "
        "`real_truth_payoff`! CẤM TUYỆT ĐỐI gán `spoiler_shot_ids` vào Ô 1–3 "
        "(`hook_bait`, `setup_misdirect`, `tension_clue`); CHỈ ĐƯỢC tung vào Ô 4–5 "
        "(`twist_reveal`, `closing_payoff`).\n"
        if eff_mode == "plot_twist_misdirect"
        else ""
    )

    src_lock_rule = (
        "   - **KHÓA 100% `source_video` (CLIP NGẮN/DỌC 9:16):** Bắt buộc giữ "
        "`visual_source='source_video'` cho TOÀN BỘ beat khi còn shot sạch; CẤM xen ảnh Wikimedia "
        "làm đứt mạch hành động hoặc nhảy khung.\n"
        if lock_source_video
        else f"   - Tỷ lệ gợi ý: ưu tiên footage sạch, tối đa ~{max_wiki} beat `wikimedia_photo` "
        "(có thể nhiều hơn nếu shot gốc toàn chữ lệch đề hoặc meme).\n"
    )
    brand_color_rule = (
        "   - **KHỚP ĐÚNG HÃNG & MÀU XE:** Khi `voice` nhắc tên hãng/màu (vd 'Lamborghini', "
        "'màu xanh', 'màu trắng'), CẤM gán shot quay hãng/màu khác; `broll_query` Wikimedia "
        "bắt buộc ghi rõ đúng hãng + màu đó (vd `'blue Ferrari 458'`).\n"
    )
    prompt = (
        "Bạn là Đạo diễn Hình ảnh (Pha 2/2) cho kênh Hay Biết Tuốt.\n"
        "Ảnh đính kèm là Contact Sheet `[Sxx · start-end]` của `source.mp4` "
        f"(thời lượng {duration_sec:.2f}s).\n\n"
        f"{bp_summary}"
        f"- Danh sách SHOT trong `source.mp4`:\n{shot_manifest}\n\n"
        f"- Danh sách BEAT từ Pha 1 (GIỮ NGUYÊN THỨ TỰ, `slot_type` & LỜI THOẠI):\n"
        f"{json.dumps(compact_beats, ensure_ascii=False, indent=2)}\n\n"
        "LUẬT KHỚP CẢNH, CHẶN CHỮ LỆCH ĐỀ & DIỆT MEME RÁC (BẮT BUỘC):\n"
        "1. AUDIT 4 NHÓM SHOT CẤM NGAY TỪ ĐẦU:\n"
        "   - `banned_shot_ids`: Shot quay host ngồi phòng thu / slide trắng logo / đen rỗng.\n"
        "   - `burned_in_text_banned_ids`: MỌI shot chứa **chữ in cứng to trên hình** mâu thuẫn "
        "với câu chuyện chính hoặc lời đọc (vd nói *mất phanh* nhưng chữ trên ảnh ghi "
        "'VÌ SỢ BỊ CHÁY', 'CẦU TRƯỚC', 'ĐỘNG CƠ V10', 'ĂN 2 QUẢ BOM' -> CẤM HẾT!).\n"
        "   - `off_topic_meme_banned_ids`: MỌI shot **hoạt hình** (*Cars*...), **meme đen trắng / "
        "nông dân / reaction ngoài lề** (`12 MIN`...), hoặc **biển hiệu đối thủ** (`TOYOTA` "
        "khi đang kể về Ferrari -> CẤM HẾT!).\n"
        + anti_spoiler_rule
        + "2. QUYẾT ĐỊNH `visual_source` CHO TỪNG BEAT (`source_video` vs `wikimedia_photo`):\n"
        "   - Chỉ chọn `'source_video'` + 1 `shot_ids` sạch KHÔNG thuộc 3 nhóm cấm trên và "
        "KHỚP ĐÚNG CHỦ THỂ với `voice` + `visual_intent`.\n"
        + brand_color_rule
        + "   - Nếu video gốc cạn shot sạch sau khi lọc chữ/meme hoặc thiếu cảnh đúng chủ thể "
        "-> chuyển sang `'wikimedia_photo'` kèm `broll_entity_en` + `broll_query` tiếng Anh cụ thể "
        "(xe/sự kiện hiện đại ghi rõ đời/dòng xe hiện đại như `'Ferrari 488 GTB'`, "
        "tuyệt đối không lấy xe cổ 1970s).\n"
        + src_lock_rule
        + "3. **CẤM `sfx_evidence`/`pause_listen` LÊN MEME/HOST:** Giữ `orig_audio_mode='mute'` "
        "& `evidence_mode='none'` trừ khi shot quay hành động thật sạch hoàn toàn.\n"
        "4. **0% LẶP SHOT & CLUSTER:** Mỗi `shot_id` & `CLUSTER:Cxx` chỉ dùng tối đa 1 lần.\n"
        "5. Giữ `callout_text: ''`."
        + (" KHÔNG dùng `freeze_red_callout`." if callout_reveal_mode == "off" else "")
        + "\n6. Trả về đúng JSON object:\n"
        "{\n"
        '  "banned_shot_ids": ["S02"],\n'
        '  "burned_in_text_banned_ids": ["S43"],\n'
        '  "off_topic_meme_banned_ids": ["S22"],\n'
        '  "spoiler_shot_ids": [],\n'
        '  "hero_beat_id": "b04",\n'
        '  "beats": [\n'
        "    {\n"
        '      "id": "b01",\n'
        '      "visual_source": "source_video|wikimedia_photo",\n'
        '      "shot_ids": ["S01"],\n'
        '      "src_start": 0.0,\n'
        '      "src_end": 3.2,\n'
        '      "broll_entity_en": "Ferrari 488 GTB",\n'
        '      "broll_query": "Ferrari 488 GTB red modern",\n'
        '      "visual_match": "Mô tả hình ảnh thực tế khớp beat",\n'
        '      "orig_audio_mode": "mute",\n'
        '      "evidence_mode": "none",\n'
        '      "impact_fx": '
        '"none|slow_push_in|punch_zoom_shake|freeze_red_callout|slow_mo_twist",\n'
        '      "focus_shot_id": "S01",\n'
        '      "focus_subject": "Chủ thể nổi bật",\n'
        '      "focus_xy": [0.5, 0.5]\n'
        "    }\n"
        "  ]\n"
        "}"
    )
    msg_parts: list[dict[str, Any]] = [{"text": prompt}]
    for b64 in sheet_b64_list:
        msg_parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})

    payload = {
        "contents": [{"role": "user", "parts": msg_parts}],
        "generationConfig": {
            "temperature": 0.25,
            "responseMimeType": "application/json",
        },
    }
    return _post_gemini_with_fallback(
        payload,
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=60.0,
    )


def _merge_two_pass_director(
    pass1_script: dict[str, Any],
    pass2_casting: dict[str, Any],
    shots: Sequence[ShotInfo],
    duration_sec: float,
    *,
    narrative_mode: NarrativeMode | None = None,
    lock_source_video: bool = False,
) -> dict[str, Any]:
    """Gộp kịch bản TruthAnchor Pha 1 với phân cảnh + lọc chữ/meme/spoiler Pha 2."""
    p1_beats = [b for b in (pass1_script.get("beats") or []) if isinstance(b, dict)]
    p2_beats = [b for b in (pass2_casting.get("beats") or []) if isinstance(b, dict)]
    p2_by_id = {str(b.get("id") or "").strip(): b for b in p2_beats if b.get("id")}
    shot_map = {s.shot_id.upper(): s for s in shots}
    n_total = max(1, len(p1_beats))
    seg = max(1.0, float(duration_sec) / float(n_total))

    bp_raw = pass1_script.get("story_blueprint")
    eff_mode = (
        str(
            narrative_mode
            or (bp_raw.get("narrative_mode") if isinstance(bp_raw, dict) else "")
            or ""
        )
        .strip()
        .lower()
    )

    def _norm_ids(val: Any) -> list[str]:
        return list(dict.fromkeys(str(x).strip().upper() for x in (val or ()) if str(x).strip()))

    spoiler_ids = _norm_ids(pass2_casting.get("spoiler_shot_ids"))
    spoiler_set = set(spoiler_ids)
    burned_ids = _norm_ids(pass2_casting.get("burned_in_text_banned_ids"))
    meme_ids = _norm_ids(pass2_casting.get("off_topic_meme_banned_ids"))
    base_banned = _norm_ids(pass2_casting.get("banned_shot_ids"))
    all_banned = list(dict.fromkeys([*base_banned, *burned_ids, *meme_ids]))

    merged_beats: list[dict[str, Any]] = []
    for idx, b1 in enumerate(p1_beats):
        bid = str(b1.get("id") or f"b{idx + 1:02d}").strip()
        b2 = p2_by_id.get(bid) or (p2_beats[idx] if idx < len(p2_beats) else {})
        slot_type = _infer_slot_type(b1, idx, n_total)
        raw_v_src = b2.get("visual_source") or b1.get("visual_source") or "source_video"
        v_src = str(raw_v_src).strip().lower()
        if v_src not in ("source_video", "wikimedia_photo") or lock_source_video:
            v_src = "source_video"
        raw_sids = _norm_ids(b2.get("shot_ids") or b1.get("shot_ids"))
        if eff_mode == "plot_twist_misdirect" and slot_type in _PRE_TWIST_SLOTS and spoiler_set:
            raw_sids = [sid for sid in raw_sids if sid not in spoiler_set]
        s_start = b2.get("src_start", b1.get("src_start"))
        s_end = b2.get("src_end", b1.get("src_end"))
        if raw_sids and raw_sids[0] in shot_map:
            sh0 = shot_map[raw_sids[0]]
            sh_last = shot_map.get(raw_sids[-1], sh0)
            s_start = sh0.start if s_start is None else s_start
            s_end = sh_last.end if s_end is None else s_end
        if s_start is None or s_end is None:
            s_start = round(idx * seg, 2)
            s_end = round(min(duration_sec, (idx + 1) * seg), 2)

        b_entity = str(b2.get("broll_entity_en") or b1.get("broll_entity_en") or "").strip()
        b_query = str(b2.get("broll_query") or b1.get("broll_query") or "").strip()
        if v_src == "wikimedia_photo" and not (b_query or b_entity):
            v_src = "source_video"

        merged_beats.append(
            {
                "id": bid,
                "slot_type": slot_type,
                "beat_role": b1.get("beat_role") or b2.get("beat_role") or "build",
                "fact_ids": list(b1.get("fact_ids") or ()),
                "intensity": b1.get("intensity", b2.get("intensity", 2)),
                "src_start": float(s_start),
                "src_end": float(s_end),
                "voice": b1.get("voice") or b2.get("voice") or "",
                "orig_audio_mode": b2.get("orig_audio_mode") or b1.get("orig_audio_mode") or "mute",
                "evidence_mode": b2.get("evidence_mode") or b1.get("evidence_mode") or "none",
                "impact_fx": b2.get("impact_fx") or b1.get("impact_fx") or "none",
                "impact_offset_ratio": b2.get("impact_offset_ratio", 0.65),
                "focus_xy": b2.get("focus_xy") or b1.get("focus_xy") or [0.5, 0.5],
                "callout_text": "",
                "sfx_query": b1.get("sfx_query") or b2.get("sfx_query"),
                "shot_ids": [] if v_src == "wikimedia_photo" else raw_sids,
                "focus_shot_id": None if v_src == "wikimedia_photo" else b2.get("focus_shot_id"),
                "focus_subject": b2.get("focus_subject") or "",
                "visual_match": b2.get("visual_match") or b1.get("visual_intent") or "",
                "visual_source": v_src,
                "visual_intent": b1.get("visual_intent") or "",
                "broll_entity_en": b_entity,
                "broll_query": b_query,
            }
        )

    return {
        "story_blueprint": bp_raw if isinstance(bp_raw, dict) else None,
        "banned_shot_ids": all_banned,
        "burned_in_text_banned_ids": burned_ids,
        "off_topic_meme_banned_ids": meme_ids,
        "spoiler_shot_ids": spoiler_ids,
        "headline_text": pass1_script.get("headline_text")
        or pass2_casting.get("headline_text")
        or "",
        "thumbnail_hook": pass1_script.get("thumbnail_hook")
        or pass2_casting.get("thumbnail_hook")
        or "",
        "hero_beat_id": pass2_casting.get("hero_beat_id") or pass1_script.get("hero_beat_id") or "",
        "beats": merged_beats,
    }


def _cap_wikimedia_beats_ratio(
    beats: list[VirallsBeat],
    *,
    max_ratio: float = 0.45,
    min_wiki_override: int = 0,
) -> list[VirallsBeat]:
    """Giữ tỷ lệ beat ảnh Wikimedia <= 45% (trừ khi shot gốc sạch bị cạn phải bù thêm)."""
    if not beats:
        return beats
    wiki_indices = [i for i, b in enumerate(beats) if b.visual_source == "wikimedia_photo"]
    max_allowed = max(min_wiki_override, max(1, int(math.floor(len(beats) * max_ratio))))
    if len(wiki_indices) <= max_allowed:
        return beats
    keep_set = set(wiki_indices[:max_allowed])
    out: list[VirallsBeat] = []
    for i, b in enumerate(beats):
        if i in wiki_indices and i not in keep_set:
            out.append(b.model_copy(update={"visual_source": "source_video"}))
        else:
            out.append(b)
    return out


def _call_gemini_vision_director(
    contact_sheet_path: Path,
    source_meta: SourceMeta,
    duration_sec: float,
    tone: str,
    transcript: str,
    *,
    narrative_mode: NarrativeMode | None = None,
    lock_source_video: bool = False,
    validate_blueprint_retry: bool | None = None,
    extra_sheet_paths: Sequence[Path] = (),
    shots: Sequence[ShotInfo] = (),
    context_notes: str = "",
    reference_snippets: str = "",
    callout_reveal_mode: CalloutRevealMode = "off",
    target_duration_preset: TargetDurationPreset = "standard_65s",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    extra_feedback: str = "",
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    """Chạy Đạo diễn 2 Pha (Pha 1 TruthAnchor + Retry -> Pha 2 Vision Cast)."""
    eff_mode: NarrativeMode = narrative_mode or default_narrative_mode_for_tone(tone)
    attach_cs_p1 = bool(lock_source_video and eff_mode == "plot_twist_misdirect")
    do_validate = (
        (transport is None and duration_sec >= 15.0)
        if validate_blueprint_retry is None
        else validate_blueprint_retry
    )

    p1_raw, model_p1 = _pass1_write_narrative_script(
        source_meta,
        duration_sec,
        tone,
        transcript,
        narrative_mode=eff_mode,
        contact_sheet_path=contact_sheet_path,
        attach_contact_sheet=attach_cs_p1,
        context_notes=context_notes,
        reference_snippets=reference_snippets,
        callout_reveal_mode=callout_reveal_mode,
        target_duration_preset=target_duration_preset,
        director_model=director_model,
        extra_feedback=extra_feedback,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
    )

    if do_validate:
        best_raw, best_model = p1_raw, model_p1
        best_check = validate_viral_blueprint(
            p1_raw,
            narrative_mode=eff_mode,
            transcript=transcript,
            duration_sec=duration_sec,
            target_duration_preset=target_duration_preset,
        )
        cur_feedback = extra_feedback
        for retry_i in range(2):
            if best_check["ok"]:
                break
            err_txt = "\n".join(f"- {iss}" for iss in best_check["issues"])
            logger.warning(
                "Pha 1 Blueprint chưa đạt (%d lỗi, thử lại %d/2): %s",
                len(best_check["issues"]),
                retry_i + 1,
                best_check["issues"],
            )
            fb = f"{cur_feedback}\n{err_txt}".strip() if cur_feedback else err_txt
            cand_raw, cand_model = _pass1_write_narrative_script(
                source_meta,
                duration_sec,
                tone,
                transcript,
                narrative_mode=eff_mode,
                contact_sheet_path=contact_sheet_path,
                attach_contact_sheet=attach_cs_p1,
                context_notes=context_notes,
                reference_snippets=reference_snippets,
                callout_reveal_mode=callout_reveal_mode,
                target_duration_preset=target_duration_preset,
                director_model=best_model,
                extra_feedback=fb,
                api_key=api_key,
                workspace_dir=workspace_dir,
                transport=transport,
            )
            cand_check = validate_viral_blueprint(
                cand_raw,
                narrative_mode=eff_mode,
                transcript=transcript,
                duration_sec=duration_sec,
                target_duration_preset=target_duration_preset,
            )
            if len(cand_check["issues"]) <= len(best_check["issues"]):
                best_raw, best_model, best_check = cand_raw, cand_model, cand_check
            cur_feedback = fb
        p1_raw, model_p1 = best_raw, best_model

    try:
        p2_raw, model_p2 = _pass2_cast_visuals_to_beats(
            p1_raw,
            contact_sheet_path,
            source_meta,
            duration_sec,
            narrative_mode=eff_mode,
            lock_source_video=lock_source_video,
            extra_sheet_paths=extra_sheet_paths,
            shots=shots,
            callout_reveal_mode=callout_reveal_mode,
            director_model=model_p1,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        merged = _merge_two_pass_director(
            p1_raw,
            p2_raw,
            shots,
            duration_sec,
            narrative_mode=eff_mode,
            lock_source_video=lock_source_video,
        )
        return merged, model_p2
    except Exception as exc:
        logger.warning(
            "Pha 2 Vision Cast gặp lỗi (%s) — giữ kịch bản Pha 1 + khớp shot tất định",
            exc,
        )
        merged = _merge_two_pass_director(
            p1_raw,
            {},
            shots,
            duration_sec,
            narrative_mode=eff_mode,
            lock_source_video=lock_source_video,
        )
        return merged, model_p1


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
    """Trích/dùng lại Contact Sheet -> Đạo diễn 2 Pha (3.6/3.5/3.1) -> `sanitize_viralls_beats`."""
    src = Path(source_path)
    default_cs = (
        src.parent.parent / "contact_sheet.jpg"
        if src.parent.name == "build"
        else src.with_name("contact_sheet.jpg")
    )
    cs_path = Path(contact_sheet_path) if contact_sheet_path is not None else default_cs
    approx_dur = float(source_meta.duration_sec or 15.0)
    shots = list(source_meta.shots or [])
    if not shots and not reuse_existing_contact_sheet and src.is_file():
        shots = detect_shots(src)
    eff_transcript = (transcript or source_meta.transcript or "").strip()
    if shots and any(s.audio_tag is None for s in shots) and src.is_file():
        shots = analyze_shot_audio_highlights(src, shots, transcript=eff_transcript)
    if shots and eff_transcript and not any(s.source_transcript for s in shots):
        shots = attach_shot_transcripts(shots, eff_transcript)

    if reuse_existing_contact_sheet and cs_path.is_file():
        with Image.open(cs_path) as existing_im:
            cs_w, cs_h = existing_im.size
        extra_paths = sorted(cs_path.parent.glob(f"{cs_path.stem}_p*{cs_path.suffix}"))
        cs_meta = ContactSheetMeta(
            image_path=cs_path,
            extra_image_paths=extra_paths,
            width=cs_w,
            height=cs_h,
            cols=6 if cs_w >= 1400 else 4,
            rows=4,
            frame_count=len(shots) or 16,
            duration_sec=round(approx_dur, 3),
            timestamps_sec=[round(s.mid, 2) for s in shots],
            shot_ids=[s.shot_id for s in shots],
        )
    elif shots:
        cs_shots = shots[:108]
        cs_meta = extract_shot_contact_sheet(src, cs_shots, cs_path)
    else:
        max_cs_frames = 36 if approx_dur >= 65.0 else 24
        cs_meta = extract_timestamped_contact_sheet(src, cs_path, max_frames=max_cs_frames)

    if shots:
        if cs_meta.shot_clusters:
            shots = [
                s.model_copy(
                    update={
                        "visual_cluster_id": cs_meta.shot_clusters.get(
                            s.shot_id, s.visual_cluster_id
                        )
                    }
                )
                for s in shots
            ]
        elif not any(s.visual_cluster_id for s in shots):
            shots = dedupe_visual_shots(src if src.is_file() else None, shots)

    duration_sec = float(source_meta.duration_sec or cs_meta.duration_sec or 5.0)
    src_aspect: float | None = None
    if src.is_file():
        s_info = probe_media_info(src)
        if s_info.width and s_info.height:
            src_aspect = float(s_info.width) / float(s_info.height)
    eff_notes = (context_notes or source_meta.context_notes or "").strip()
    eff_refs = list(reference_urls) if reference_urls else list(source_meta.reference_urls or [])
    ref_snippets = fetch_reference_snippets(eff_refs, transport=reference_transport)

    used_fallback = False
    fallback_reason = ""
    eff_mode: NarrativeMode = narrative_mode or default_narrative_mode_for_tone(tone)
    lock_source_video = should_lock_source_video_only(
        source_duration_sec=duration_sec,
        src_aspect=src_aspect,
        narrative_mode=eff_mode,
        original_duration_sec=source_meta.original_duration_sec,
        selected_story_chapter=source_meta.selected_story_chapter,
    )
    eff_ladder = resolve_viralls_director_model(director_model)
    model_used = eff_ladder[0]
    eff_preset, preset_cfg, density_capped = compute_density_capped_preset(
        eff_transcript, target_duration_preset
    )
    min_req_beats = int(preset_cfg["min_beats"])
    min_req_words = (
        85
        if density_capped
        else {
            "short_30s": 60,
            "short_45s": 105,
            "standard_65s": 195,
            "story_100s": 245,
            "deep_180s": 390,
        }.get(eff_preset, 195)
    )
    try:
        raw_script, model_used = _call_gemini_vision_director(
            cs_meta.image_path,
            source_meta,
            duration_sec,
            tone,
            eff_transcript,
            narrative_mode=eff_mode,
            lock_source_video=lock_source_video,
            validate_blueprint_retry=validate_blueprint_retry,
            extra_sheet_paths=cs_meta.extra_image_paths,
            shots=shots,
            context_notes=eff_notes,
            reference_snippets=ref_snippets,
            callout_reveal_mode=callout_reveal_mode,
            target_duration_preset=eff_preset,
            director_model=director_model,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        raw_b = raw_script.get("beats") or []
        raw_words = sum(
            len(str(b.get("voice") or "").split()) for b in raw_b if isinstance(b, dict)
        )
        raw_act3_count = sum(
            1
            for b in raw_b
            if isinstance(b, dict) and str(b.get("beat_role") or "").lower() in ACT3_ROLES
        )
        min_act3_req = int(preset_cfg.get("min_act3_beats", 3))
        bp_already_valid = bool(
            raw_script.get("story_blueprint")
            and validate_viral_blueprint(
                raw_script,
                narrative_mode=eff_mode,
                transcript=eff_transcript,
                duration_sec=duration_sec,
                target_duration_preset=eff_preset,
            )["ok"]
            and len(raw_b) >= 5
        )
        if (
            duration_sec >= 25.0
            and transport is None
            and not bp_already_valid
            and (
                len(raw_b) < min_req_beats
                or raw_words < min_req_words
                or raw_act3_count < min_act3_req
            )
        ):
            retry_note = (
                f"- Lần trước có {len(raw_b)} beats (~{raw_words} từ, "
                f"{raw_act3_count} beat Hồi 3),\n"
                f"  chưa đạt chuẩn ({min_req_beats}–{int(preset_cfg['max_beats'])} beats, "
                f">={min_req_words} từ, tối thiểu {min_act3_req} beat Hồi 3)!\n"
                "- BẮT BUỘC giữ đúng 5 ô (`hook_bait -> setup_misdirect -> tension_clue -> "
                "twist_reveal -> closing_payoff`) và đủ dữ kiện thật."
            )
            logger.info(
                "Kịch bản Viralls cần cân chỉnh (%d beats, %d từ, %d Hồi 3) — gọi lại 1 lần",
                len(raw_b),
                raw_words,
                raw_act3_count,
            )
            expanded, model_used_exp = _call_gemini_vision_director(
                cs_meta.image_path,
                source_meta,
                duration_sec,
                tone,
                eff_transcript,
                narrative_mode=eff_mode,
                lock_source_video=lock_source_video,
                validate_blueprint_retry=validate_blueprint_retry,
                extra_sheet_paths=cs_meta.extra_image_paths,
                shots=shots,
                context_notes=eff_notes,
                reference_snippets=ref_snippets,
                callout_reveal_mode=callout_reveal_mode,
                target_duration_preset=eff_preset,
                director_model=model_used,
                extra_feedback=retry_note,
                api_key=api_key,
                workspace_dir=workspace_dir,
                transport=transport,
            )
            exp_b = expanded.get("beats") or []
            exp_words = sum(
                len(str(b.get("voice") or "").split()) for b in exp_b if isinstance(b, dict)
            )
            exp_act3 = sum(
                1
                for b in exp_b
                if isinstance(b, dict) and str(b.get("beat_role") or "").lower() in ACT3_ROLES
            )
            if (len(exp_b) >= len(raw_b) and exp_words >= raw_words) or exp_act3 > raw_act3_count:
                raw_script = expanded
                model_used = model_used_exp
    except Exception as exc:
        if not allow_offline_fallback:
            raise
        used_fallback = True
        fallback_reason = f"{exc.__class__.__name__}: {exc}"
        logger.warning("Gemini Vision Director rơi về fallback (%s)", fallback_reason)
        raw_script = _offline_fallback_script(
            source_meta, duration_sec, tone, callout_reveal_mode=callout_reveal_mode
        )

    blueprint = _parse_story_blueprint(raw_script.get("story_blueprint"), fallback_mode=eff_mode)
    eff_tr_words = len(_fold_plain_vi(eff_transcript).split())
    if (
        blueprint is not None
        and len(blueprint.verified_facts) <= 3
        and eff_tr_words < 180
        and target_duration_preset != "short_30s"
    ):
        eff_preset = "short_45s"
        density_capped = True

    burned_ids = [
        str(x).strip().upper()
        for x in (raw_script.get("burned_in_text_banned_ids") or ())
        if str(x).strip()
    ]
    meme_ids = [
        str(x).strip().upper()
        for x in (raw_script.get("off_topic_meme_banned_ids") or ())
        if str(x).strip()
    ]
    spoiler_ids = [
        str(x).strip().upper() for x in (raw_script.get("spoiler_shot_ids") or ()) if str(x).strip()
    ]
    hard_bans = list(dict.fromkeys([*burned_ids, *meme_ids]))
    raw_ai_bans = _propagate_static_studio_bans(
        src,
        shots,
        raw_script.get("banned_shot_ids") or (),
    )
    banned_ids = apply_banned_shot_cap(
        shots,
        raw_ai_bans,
        auto_banned_shot_ids=cs_meta.auto_banned_shot_ids or (),
        hard_banned_shot_ids=hard_bans,
        duration_sec=duration_sec,
        original_duration_sec=source_meta.original_duration_sec,
    )
    central_subj = blueprint.central_subject if blueprint is not None else ""
    raw_beats = raw_script.get("beats") or []
    sanitized, resolved_hero = sanitize_viralls_beats(
        raw_beats,
        duration_sec,
        hero_beat_id=str(raw_script.get("hero_beat_id") or ""),
        source_has_speech=source_meta.source_has_speech,
        mute_source_on_vo=mute_source_on_vo,
        callout_reveal_mode=callout_reveal_mode,
        target_duration_preset=eff_preset,
        shots=shots,
        banned_shot_ids=banned_ids,
        hard_banned_shot_ids=hard_bans,
        spoiler_shot_ids=spoiler_ids,
        narrative_mode=eff_mode,
        central_subject=central_subj,
        original_duration_sec=source_meta.original_duration_sec,
    )
    banned_upper = {x.upper() for x in banned_ids}
    clean_clusters_only = (
        len(
            {
                (s.visual_cluster_id or s.shot_id).upper()
                for s in shots
                if s.shot_id.upper() not in banned_upper
            }
        )
        if len(shots) >= 2
        else 999
    )
    needed_wiki_overflow = (
        0
        if (lock_source_video and clean_clusters_only > 0)
        else max(0, len(sanitized) - clean_clusters_only)
    )
    if lock_source_video and clean_clusters_only > 0:
        sanitized = [
            b.model_copy(update={"visual_source": "source_video"})
            if b.visual_source == "wikimedia_photo"
            else b
            for b in sanitized
        ]
    else:
        sanitized = _cap_wikimedia_beats_ratio(
            sanitized, max_ratio=0.45, min_wiki_override=needed_wiki_overflow
        )
    wiki_count = sum(1 for b in sanitized if b.visual_source == "wikimedia_photo")
    unique_clean_clusters = (clean_clusters_only + wiki_count) if len(shots) >= 2 else None
    # Trừ số beat wikimedia khỏi trần để source_video không vượt clean_clusters_only!
    max_supported_beats = (
        clean_clusters_only
        if (lock_source_video and clean_clusters_only > 0)
        else ((clean_clusters_only + wiki_count) if len(shots) >= 2 else None)
    )
    bounded = _ensure_beat_count_for_preset(
        sanitized,
        duration_sec,
        eff_preset,
        max_unique_clusters=max_supported_beats or unique_clean_clusters,
        density_capped=density_capped,
    )
    # Bảo đảm 0 beat source_video nào bị shot_ids=[] khi đã có clean_clusters hạn chế
    if len(shots) >= 2 and not (lock_source_video and clean_clusters_only > 0):
        fixed_bounded: list[VirallsBeat] = []
        for b in bounded:
            if (
                b.visual_source == "source_video"
                and not b.shot_ids
                and (b.broll_query or b.broll_entity_en)
            ):
                fixed_bounded.append(
                    b.model_copy(
                        update={
                            "visual_source": "wikimedia_photo",
                            "impact_fx": "slow_push_in"
                            if b.impact_fx in ("none", "freeze_red_callout")
                            else b.impact_fx,
                            "callout_text": None,
                        }
                    )
                )
            else:
                fixed_bounded.append(b)
        bounded = fixed_bounded
    final_beats, final_hero = sanitize_viralls_beats(
        bounded,
        duration_sec,
        hero_beat_id=resolved_hero,
        source_has_speech=source_meta.source_has_speech,
        mute_source_on_vo=mute_source_on_vo,
        callout_reveal_mode=callout_reveal_mode,
        target_duration_preset=eff_preset,
        shots=shots,
        banned_shot_ids=banned_ids,
        hard_banned_shot_ids=hard_bans,
        spoiler_shot_ids=spoiler_ids,
        narrative_mode=eff_mode,
        central_subject=central_subj,
        original_duration_sec=source_meta.original_duration_sec,
    )
    final_beats = drop_silent_dead_beats(final_beats)

    headline = (
        _strip_forbidden_tech_tokens(
            str(raw_script.get("headline_text") or source_meta.original_title or "VIDEO VIRALLS")
        )
        .strip()
        .upper()
    )
    hook_words = (
        _strip_forbidden_tech_tokens(str(raw_script.get("thumbnail_hook") or "SỰ THẬT BẤT NGỜ"))
        .strip()
        .upper()
        .split()
    )
    if len(hook_words) < 2:
        hook_words = ["SỰ", "THẬT", "BẤT", "NGỜ"]
    thumbnail_hook = " ".join(hook_words[:5])

    hero_beat = next(
        (b for b in final_beats if b.id == final_hero), final_beats[0] if final_beats else None
    )
    hero_focus = hero_beat.focus_xy if hero_beat is not None else (0.5, 0.5)

    thumb_cfg = ThumbnailConfig(
        preset="red_spotlight",
        hook_text=thumbnail_hook,
        hero_beat_id=final_hero,
        focus_xy=hero_focus,
    )

    return VirallsScriptResult(
        headline_text=headline,
        thumbnail_hook=thumbnail_hook,
        hero_beat_id=final_hero,
        beats=final_beats,
        thumbnail=thumb_cfg,
        contact_sheet=cs_meta,
        shots=shots,
        banned_shot_ids=banned_ids,
        burned_in_text_banned_ids=burned_ids,
        off_topic_meme_banned_ids=meme_ids,
        story_blueprint=blueprint,
        model=model_used,
        director_model_used=model_used,
        used_fallback=used_fallback,
        fallback_reason=fallback_reason,
    )
