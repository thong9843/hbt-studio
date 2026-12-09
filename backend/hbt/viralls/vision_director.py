"""AI Vision Director: Contact Sheet có mốc giây, Gemini 3.1 Flash Lite & PacingGovernor."""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import logging
import math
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
    STRONG_IMPACT_FX,
    VIRALLS_AI_MODEL,
    BeatRole,
    CalloutRevealMode,
    ContactSheetMeta,
    EvidenceMode,
    ImpactFx,
    OrigAudioMode,
    ShotInfo,
    SourceMeta,
    TargetDurationPreset,
    ThumbnailConfig,
    VirallsBeat,
    VirallsScriptResult,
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

    clusters: list[tuple[str, int, np.ndarray]] = []
    out: list[ShotInfo] = []
    try:
        for sh, tile in zip(shot_list, sampled_tiles, strict=True):
            h64 = _compute_tile_dhash64(tile)
            hist = _compute_tile_color_hist(tile)
            matched_cid: str | None = None
            for cid, rep_hash, rep_hist in clusters:
                dist = _dhash_hamming(h64, rep_hash)
                if dist <= hamming_threshold:
                    matched_cid = cid
                    break
                if dist <= hamming_threshold + 9:
                    inter = float(np.minimum(hist, rep_hist).sum())
                    if inter >= hist_threshold:
                        matched_cid = cid
                        break
            if matched_cid is None:
                matched_cid = f"C{len(clusters) + 1:02d}"
                clusters.append((matched_cid, h64, hist))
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
    duration_sec: float = 0.0,
    original_duration_sec: float = 0.0,
) -> list[str]:
    """Tách luật ban theo độ dài: clip ngắn `<=90s` áp Ban Cap 55%/40%; `>90s` giữ khóa."""
    valid_ids = {s.shot_id.upper() for s in shots}
    norm_auto = list(
        dict.fromkeys(
            str(x).strip().upper()
            for x in auto_banned_shot_ids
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
    combined = list(dict.fromkeys([*norm_auto, *norm_ai]))
    if not combined or not shots:
        return combined

    total_shots = len(shots)
    banned_set = set(combined)
    effective_src_dur = max(float(duration_sec or 0.0), float(original_duration_sec or 0.0))

    if effective_src_dur > 90.0:
        if len(banned_set) >= total_shots:
            non_auto = [s for s in shots if s.shot_id.upper() not in set(norm_auto)] or list(shots)
            keep_clean = max(non_auto, key=lambda s: s.end - s.start).shot_id.upper()
            return [sid for sid in combined if sid != keep_clean]
        return combined

    shot_ratio = len(banned_set) / total_shots
    total_dur = (
        float(duration_sec) if duration_sec > 0.0 else sum(max(0.0, s.end - s.start) for s in shots)
    )
    clean_dur = sum(max(0.0, s.end - s.start) for s in shots if s.shot_id.upper() not in banned_set)
    clean_ratio = (clean_dur / total_dur) if total_dur > 0.0 else 1.0

    if shot_ratio > BAN_CAP_MAX_SHOT_RATIO or clean_ratio < BAN_CAP_MIN_CLEAN_DURATION_RATIO:
        kept = norm_auto if len(norm_auto) < total_shots else []
        logger.warning(
            "Ban Cap kích hoạt: %.0f%% shot (%d/%d) bị gắn cấm, chỉ còn %.0f%% thời lượng sạch "
            "— xả bớt shot AI gắn quá tay, giữ lại %d shot rác đơn sắc.",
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


def _enforce_shot_audit_and_zoom_lock(
    beats: list[VirallsBeat],
    shots: Sequence[ShotInfo],
    banned_shot_ids: Sequence[str],
) -> list[VirallsBeat]:
    """Khóa `banned_shot_ids`, chống lặp shot/cluster dHash, xóa beat câm & Zoom Lock."""
    if not shots or not beats:
        return drop_silent_dead_beats(beats)

    shot_map = {s.shot_id.upper(): s for s in shots}
    shot_idx = {s.shot_id.upper(): i for i, s in enumerate(shots)}
    banned_set = {
        str(sid).strip().upper()
        for sid in banned_shot_ids
        if str(sid).strip() and str(sid).strip().upper() in shot_map
    }
    clean_shots = [s for s in shots if s.shot_id.upper() not in banned_set]
    if not clean_shots:
        clean_shots = list(shots)
        banned_set = set()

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

    used_ids: set[str] = set()
    used_clusters: set[str] = set()
    out: list[VirallsBeat] = []
    last_body_end = 0.0

    for b_idx, b in enumerate(beats):
        audio_mode: OrigAudioMode = b.orig_audio_mode
        ev_mode: EvidenceMode = b.evidence_mode
        want_pause = audio_mode == "pause_listen"
        has_voice = bool((b.voice or "").strip())

        if not has_voice and audio_mode == "mute" and ev_mode != "sfx_evidence":
            continue

        def _is_shot_ok(sh_id: str, *, for_pause: bool = want_pause) -> bool:
            if sh_id not in shot_map or sh_id in banned_set or sh_id in used_ids:
                return False
            sh = shot_map[sh_id]
            if _cluster_of(sh) in used_clusters:
                return False
            if for_pause and has_audio_tags and sh.audio_tag != "clean_action":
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
                # Hết shot/cluster độc nhất -> gộp lời vào beat trước, CẤM tái sử dụng cảnh cũ!
                txt_add = (b.voice or "").strip()
                if txt_add and out:
                    prev_v = next(
                        (j for j in range(len(out) - 1, -1, -1) if (out[j].voice or "").strip()),
                        None,
                    )
                    if prev_v is not None:
                        prev_b = out[prev_v]
                        nxt_role = (
                            b.beat_role
                            if b.beat_role in ("twist", "payoff", "outro")
                            else prev_b.beat_role
                        )
                        out[prev_v] = prev_b.model_copy(
                            update={
                                "voice": f"{prev_b.voice.rstrip()} {txt_add}".strip(),
                                "beat_role": nxt_role,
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
            )
        )

    if not cleaned:
        return [], ""

    if len(shots) >= 2:
        effective_banned = apply_banned_shot_cap(
            shots,
            banned_shot_ids,
            duration_sec=dur,
            original_duration_sec=original_duration_sec,
        )
        cleaned = _enforce_shot_audit_and_zoom_lock(cleaned, shots, effective_banned)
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
) -> list[VirallsBeat]:
    """Đảm bảo số beat khớp gói thời lượng (nhưng KHÔNG phình quá số cụm cảnh độc nhất)."""
    if not beats:
        return []
    cfg = DURATION_PRESET_CONFIG.get(target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"])
    min_b = min(int(cfg["min_beats"]), 5) if duration_sec < 15.0 else int(cfg["min_beats"])
    max_b = int(cfg["max_beats"])
    if max_unique_clusters is not None and max_unique_clusters > 0:
        min_b = min(min_b, max_unique_clusters)
        max_b = min(max_b, max_unique_clusters)
    out = list(beats[:max_b])
    while len(out) < min_b and len(out) > 0:
        splittable = [
            i
            for i, b in enumerate(out)
            if (b.src_end - b.src_start) >= 1.6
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
        for i in range(5):
            src = out[i] if i < len(out) else out[-1]
            s = round(min(max(0.0, duration_sec - 0.8), i * step), 2)
            e = round(min(duration_sec, max(s + 0.8, (i + 1) * step)), 2)
            rebuilt.append(
                src.model_copy(
                    update={
                        "id": f"b{i + 1:02d}",
                        "beat_role": roles[i],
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


def _resolve_viralls_gemini_key(api_key: str | None = None) -> str:
    direct = (api_key or "").strip()
    if direct:
        return direct
    loaded = load_gemini_api_key()
    if is_valid_gemini_api_key(loaded):
        return loaded
    env_fallback = _read_env_file(REPO_ROOT / ".env").get("GEMINI_API_KEY", "").strip()
    return env_fallback or loaded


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


def _call_gemini_vision_director(
    contact_sheet_path: Path,
    source_meta: SourceMeta,
    duration_sec: float,
    tone: str,
    transcript: str,
    *,
    extra_sheet_paths: Sequence[Path] = (),
    shots: Sequence[ShotInfo] = (),
    context_notes: str = "",
    reference_snippets: str = "",
    callout_reveal_mode: CalloutRevealMode = "off",
    target_duration_preset: TargetDurationPreset = "standard_65s",
    extra_feedback: str = "",
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Gửi Multimodal Vision lên `gemini-3.1-flash-lite` (kèm audit từng shot & Zoom Lock)."""
    key = _resolve_viralls_gemini_key(api_key)
    if not is_valid_gemini_api_key(key):
        raise GeminiClientError(
            "Chưa cấu hình hoặc GEMINI_API_KEY không hợp lệ trong .env.",
            status_code=401,
            reason="invalid_or_missing_api_key",
        )

    sheet_paths = [contact_sheet_path, *[p for p in extra_sheet_paths if Path(p).is_file()]]
    sheet_b64_list = [_encode_contact_sheet_b64(Path(p)) for p in sheet_paths]
    tone_guide = _TONE_GUIDES.get(tone, _TONE_GUIDES["shock_twist"])
    preset_cfg = DURATION_PRESET_CONFIG.get(
        target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"]
    )
    seg_lines = [
        f"- [{s.local_start:.1f}s..{s.local_end:.1f}s] "
        f"(gốc {_fmt_orig_mmss(s.orig_start)}–{_fmt_orig_mmss(s.orig_end)}) "
        f"{s.chapter_title or s.reason}".strip()
        for s in (source_meta.selected_segments or [])
    ]
    seg_map_txt = "\n".join(seg_lines) if seg_lines else "(video nguồn đơn 1 khúc)"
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
    story_chapter = (source_meta.selected_story_chapter or "").strip()
    story_lock_rule = (
        f"0. **KHÓA 1 CÂU CHUYỆN DUY NHẤT (`{story_chapter}`):** Toàn bộ kịch bản CHỈ kể sâu "
        f"1 câu chuyện thống nhất thuộc chương `{story_chapter}` — CẤM nhảy cóc sang các chủ đề "
        "khác nhau thành nồi lẩu Listicle!\n"
        if story_chapter
        else ""
    )
    climax_txt = (
        "\n".join(f"- {f}" for f in (source_meta.climax_facts or []))
        if source_meta.climax_facts
        else "(chưa trích trước — hãy đọc kỹ cuối transcript)"
    )

    if callout_reveal_mode == "tease_then_reveal":
        callout_guide = (
            "CHIẾN LƯỢC VÒNG KHOANH ĐỎ (`tease_then_reveal`):\n"
            "- Ở nửa đầu/giữa video (beat `hook` hoặc `build`): chỉ đặt TỐI ĐA 1–2 beat "
            '`impact_fx: "freeze_red_callout"` với `"callout_text": ""` (VÒNG TRÒN ĐỎ TRƠN) '
            "CHỈ KHI trong ĐÚNG 1 `shot_ids` đó thấy rõ vật chứng khớp lời đọc "
            "(vết dầu tràn, bảng lỗi phanh, thông số, logo...) và ghi rõ `focus_shot_id`, "
            "`focus_subject`, `focus_xy` ĐÚNG tọa độ `[x, y]`.\n"
            "- Ở 2 beat CUỐI (`twist` / `payoff`): BẮT BUỘC nêu thẳng tối thiểu 2 sự cố "
            "và con số cụ thể từ `CLIMAX_FACTS` — CẤM kết bài chung chung!"
        )
    elif callout_reveal_mode == "direct_highlight":
        callout_guide = (
            "CHIẾN LƯỢC VÒNG KHOANH ĐỎ (`direct_highlight`):\n"
            '- Đặt `impact_fx: "freeze_red_callout"` với `"callout_text": ""` '
            "tại đúng 1 `shot_id` bằng chứng rõ nhất, "
            "ghi rõ `focus_shot_id`, `focus_subject`, `focus_xy`."
        )
    else:
        callout_guide = (
            "CHIẾN LƯỢC KHUNG HÌNH (`off`): "
            "KHÔNG dùng `freeze_red_callout`; chỉ dùng `slow_push_in`, `punch_zoom_shake` "
            "hoặc `slow_mo_twist` khi thỏa mãn Single-Shot Zoom Lock."
        )

    prompt = (
        "Bạn là AI Vision Director cho kênh video ngắn tiếng Việt Hay Biết Tuốt (HBT).\n"
        "Ảnh đính kèm là danh sách KHUNG GIỮA CỦA TỪNG SHOT thực tế trong `source.mp4` "
        "(mỗi ô có nhãn `[Sxx · start-end]` màu vàng góc trên-trái).\n"
        f"- Tiêu đề gốc: {source_meta.original_title or 'Không rõ'}\n"
        f"- Kênh gốc: {source_meta.channel_name or source_meta.channel_handle or 'Không rõ'}\n"
        f"- Thời lượng file `source.mp4` cục bộ: {duration_sec:.2f} giây.\n"
        f"- Gói thời lượng mục tiêu (`{target_duration_preset}`): **{preset_cfg['min_beats']}–"
        f"{preset_cfg['max_beats']} beats**, tổng độ dài video xuất **{preset_cfg['target_sec']} "
        f"giây** (~**{preset_cfg['target_words']} từ tiếng Việt**).\n"
        f"- Giọng điệu ({tone}): {tone_guide}\n"
        f"- Danh sách toàn bộ SHOT trong `source.mp4`:\n{shot_manifest}\n"
        f"- Bản đồ phân đoạn ghép từ gốc:\n{seg_map_txt}\n"
        f"- SỰ CỐ CAO TRÀO THỰC TẾ (`CLIMAX_FACTS`):\n{climax_txt}\n"
        f"- Lời thoại / Transcript nguồn:\n{transcript[:5500] if transcript else '(không có)'}\n"
        f"- Ghi chú sự thật / Ngữ cảnh:\n"
        f"{context_notes.strip()[:1200] if context_notes.strip() else '(không có)'}\n"
        f"- Thông tin link tham khảo:\n"
        f"{reference_snippets.strip()[:1200] if reference_snippets.strip() else '(không có)'}\n\n"
        f"{callout_guide}\n\n"
        "LUẬT CỨNG BẮT BUỘC (VI PHẠM SẼ BỊ TỪ CHỐI):\n"
        + story_lock_rule
        + "1. AUDIT SHOT CẤM (`banned_shot_ids`): Soi TẤT CẢ các ô `[Sxx]` trên MỌI trang ảnh!\n"
        "   - CHỈ gắn cờ cấm (`banned_shot_ids`) cho: (a) TẤT CẢ các ô quay host / YouTuber "
        "phòng thu ngồi bình luận trước micro hoặc kệ đồ trên video tổng hợp dài (kể cả nếu nhãn "
        "`AUDIO:` ghi `clean_quote` — vẫn CẤM tuyệt đối nếu thấy mặt host ngồi phòng thu!), HOẶC "
        "(b) khung chuyển cảnh đen/trắng/đơn sắc rác không có nội dung.\n"
        "   - CẤM TUYỆT ĐỐI gắn cờ cấm cho nhân vật chính đang diễn ra câu chuyện trong clip "
        "(người tham gia thử thách, nhân vật phỏng vấn, người đang ăn uống/nói chuyện/"
        "tương tác trên clip ngắn TikTok/Shorts/Reels).\n"
        "   - Nếu clip ngắn chỉ có nhân vật câu chuyện và không có host phòng thu -> đặt "
        '`"banned_shot_ids": []` (tuyệt đối không cấm quá 50% tổng số shot).\n'
        "2. PHÂN BỔ ĐỀU & CHỐNG LẶP CẢNH (GLOBAL UNIQUE SHOT & CLUSTER): Rải đều beat đi qua "
        "ĐỦ MỌI phân đoạn sạch (gồm cả phân đoạn B-roll nếu có), CẤM dồn hết vào 15s đầu! "
        "Mỗi `shot_id` VÀ mỗi `CLUSTER:Cxx` CHỈ ĐƯỢC DÙNG TỐI ĐA 1 LẦN trong cả kịch bản; "
        "TUYỆT ĐỐI KHÔNG chọn nhiều shot cùng `CLUSTER:Cxx` và KHÔNG dùng `shot_ids` trong "
        "`banned_shot_ids`.\n"
        "3. KHÓA ZOOM 1 SHOT (`Single-Shot Zoom Lock`):\n"
        "   - Chỉ đặt `impact_fx != 'none'` (`slow_push_in`, `punch_zoom_shake`, "
        "`freeze_red_callout`, `slow_mo_twist`) khi beat dùng **1 shot duy nhất** "
        "(`len(shot_ids) == 1`) có độ dài **(dài >= 2.80s)** (`end - start >= 2.8s`, "
        "HOẶC >= 2.2s với `freeze_red_callout`), `focus_shot_id == shot_ids[0]`, "
        "`focus_subject` mô tả VẬT THỂ BẰNG CHỨNG CỤ THỂ nhìn thấy rõ kèm `focus_xy` chính xác, "
        "VÀ lời đọc beat đó viết THẬT GỌN **8–12 từ** (KHÔNG gộp 2 sự cố hay nhiều số km/h "
        "vào cùng 1 beat zoom để lời đọc ~3.2–4.2s vừa khít trong 1 shot)!\n"
        "   - Nếu beat dùng >= 2 shot HOẶC chọn shot ngắn < 2.2s -> BẮT BUỘC `impact_fx: 'none'`.\n"
        f"4. KHÓA BỐ CỤC 3 HỒI & KẾT CỤC THẬT (TỶ LỆ BẮT BUỘC):\n"
        f"   - **Hồi 1 (`hook`, `setup`, 12%–20%):** 1–2 beat, đặt đúng 1 câu hỏi/xung đột "
        f"khớp trực tiếp `headline_text`.\n"
        f"   - **Hồi 2 (`build`, `tension`, `evidence`, 42%–52%):** đi đúng mạch nhân quả/"
        f"thời gian, KHÔNG liệt kê lan man.\n"
        f"   - **Hồi 3 (`twist`, `impact`, `payoff`, 28%–38%):** BẮT BUỘC tối thiểu "
        f"**{preset_cfg['min_act3_beats']} beat riêng biệt**\n"
        f"     (nguyên nhân cụ thể → bằng chứng/hậu quả thật từ `CLIMAX_FACTS` → câu chốt "
        f"trả lời thẳng tiêu đề),\n"
        f"     CẤM nén kết bài thành 1–2 câu cụt ngủn ở 10 giây cuối!\n"
        + (
            "   - **LUẬT `short_30s` 1 TRỌNG TÂM CỨNG:** CHỈ khai thác đúng 1 lát cắt/"
            "sự kiện đắt giá nhất\n"
            "     (không kể lịch sử nhiều năm), mỗi beat tối đa 14–18 từ để tổng <= 35s!\n"
            if target_duration_preset == "short_30s"
            else ""
        )
        + "5. NHỊP DẪN CHỨNG ÂM THANH (`evidence` / `pause_listen`):\n"
        + "   - CHỈ được đặt `orig_audio_mode: 'pause_listen'` lên shot mang nhãn "
        "`[AUDIO: clean_action ...]` (âm thanh cơ khí/động cơ/hành động sạch 100%, "
        "tuyệt đối KHÔNG có lời người nói).\n"
        + "   - **CẤM TUYỆT ĐỐI** bật `pause_listen` lên shot `host_speech` hoặc `clean_quote`.\n"
        + "   - Nếu 0 có shot `clean_action`, có thể đặt 1 beat `beat_role: 'evidence'`, "
        "`evidence_mode: 'sfx_evidence'`, `orig_audio_mode: 'mute'`, `voice: ''`.\n"
        + f"6. **LUẬT KHỚP HÌNH 1-1 THEO TRANSCRIPT & SHOT (>= 2.2s/shot):** Chia thành "
        f"**{preset_cfg['min_beats']}–{preset_cfg['max_beats']} beats**, mỗi beat 1 câu ngắn "
        f"11–16 từ để đạt **{preset_cfg['target_words']} từ** (**{preset_cfg['target_sec']}s**).\n"
        "   - ĐỌC KỸ cả ảnh ô `[Sxx]` lẫn dòng `GỐC ĐANG NÓI:` của từng shot!\n"
        "   - CẤM TUYỆT ĐỐI dùng shot quay chủ thể A (vd cầu thủ Ronaldo, robot hàn nhà máy, "
        "người đi bộ sa mạc) để minh họa cho lời thoại về chủ thể B (vd chủ xe Việt Nam, "
        "bản chế thủ công, chìa khóa tốc độ). Nếu không có shot khớp chủ thể -> chọn shot "
        "cận cảnh xe/động cơ sạch đúng mạch!\n"
        "   - Ưu tiên shot dài `>= 2.2s`, tránh cắt nháy `< 1.4s`; điền `visual_match` "
        "mô tả đúng hình nhìn thấy trong `shot_ids`.\n"
        + '7. Beat có lời đọc đặt `orig_audio_mode: "mute"`. SFX chỉ đặt trên beat '
        "`intensity >= 4`\n"
        '   và `impact_fx != "none"` (hoặc beat `sfx_evidence`), CHỈ dùng `"deep bass drop"`, '
        '"whoosh",\n'
        '   "cinematic hit", "riser", "engine rev" (CẤM comedy/cartoon/laugh/horn).\n'
        "8. CẤM văn mẫu sáo rỗng & CẤM enum (`myth_reveal`...).\n"
        f"9. PacingGovernor: tối đa {preset_cfg['max_intensity_5']} beat `intensity == 5`, "
        f'tối đa {preset_cfg["max_freeze"]} beat `freeze_red_callout`, `callout_text` để `""`.\n'
        "10. Trả về đúng JSON object:\n"
        "{\n"
        '  "banned_shot_ids": ["S02", "S07"],\n'
        '  "headline_text": "TIÊU ĐỀ IN HOA NGẮN GỌN <= 55 KÝ TỰ",\n'
        '  "thumbnail_hook": "2-5 TỪ CLICKBAIT SẠCH",\n'
        '  "hero_beat_id": "b04",\n'
        '  "beats": [\n'
        "    {\n"
        '      "id": "b01",\n'
        '      "beat_role": "hook|setup|build|tension|evidence|'
        'impact|twist|payoff|reaction|outro",\n'
        '      "intensity": 1..5,\n'
        '      "shot_ids": ["S01"],\n'
        '      "src_start": 0.0,\n'
        '      "src_end": 2.4,\n'
        '      "visual_match": "Mô tả hình ảnh thực tế trong shot S01",\n'
        '      "voice": "Lời thuyết minh tiếng Việt cụ thể bám sát hình & sự thật",\n'
        '      "orig_audio_mode": "mute|pause_listen",\n'
        '      "evidence_mode": "none|source_audio|sfx_evidence",\n'
        '      "impact_fx": "none|slow_push_in|punch_zoom_shake|'
        'freeze_red_callout|slow_mo_twist",\n'
        '      "focus_shot_id": "S01",\n'
        '      "focus_subject": "Vật chứng nhìn thấy trong shot nếu impact_fx != none",\n'
        '      "impact_offset_ratio": 0.65,\n'
        '      "focus_xy": [0.5, 0.5],\n'
        '      "callout_text": "",\n'
        '      "sfx_query": null\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    prompt_text = (
        prompt if not extra_feedback else f"{prompt}\n\nLƯU Ý SỬA LẠI NGAY:\n{extra_feedback}"
    )
    msg_parts: list[dict[str, Any]] = [{"text": prompt_text}]
    for b64 in sheet_b64_list:
        msg_parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})

    payload = {
        "contents": [{"role": "user", "parts": msg_parts}],
        "generationConfig": {
            "temperature": 0.35,
            "responseMimeType": "application/json",
        },
    }

    url = build_gemini_url(VIRALLS_AI_MODEL)
    headers = build_gemini_headers(key)
    last_exc: Exception | None = None

    with httpx.Client(timeout=60.0, transport=transport) as client:
        for attempt in range(2):
            try:
                resp = client.post(url, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_exc = GeminiClientError(
                    f"Lỗi kết nối/timeout Gemini Vision ({exc.__class__.__name__}: {exc})",
                    reason="network_error",
                )
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                raise last_exc from exc

            if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(1.0)
                continue

            if resp.status_code >= 400:
                raise GeminiClientError(
                    f"Gemini Vision trả HTTP {resp.status_code}: {resp.text[:240]}",
                    status_code=resp.status_code,
                    reason="http_error",
                )

            try:
                data = resp.json()
                candidates = data.get("candidates") or []
                parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
                raw_text = "".join(str(p.get("text", "")) for p in parts).strip()
                if not raw_text:
                    raise GeminiClientError(
                        "Gemini Vision không trả nội dung văn bản", reason="invalid_response"
                    )
                parsed = json.loads(_extract_json_text(raw_text))
                if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
                    parsed = parsed[0]
                if not isinstance(parsed, dict):
                    raise GeminiClientError(
                        "Gemini Vision không trả JSON object", reason="invalid_response"
                    )
                return parsed
            except (GeminiClientError, json.JSONDecodeError, ValueError) as exc:
                last_exc = (
                    exc
                    if isinstance(exc, GeminiClientError)
                    else GeminiClientError(
                        f"Gemini Vision trả JSON lỗi ({exc})", reason="invalid_response"
                    )
                )
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                raise last_exc from exc

    assert last_exc is not None
    raise last_exc


def generate_viralls_script(
    source_path: Path,
    source_meta: SourceMeta,
    tone: str = "shock_twist",
    transcript: str = "",
    *,
    contact_sheet_path: Path | None = None,
    context_notes: str = "",
    reference_urls: Sequence[str] = (),
    callout_reveal_mode: CalloutRevealMode = "off",
    mute_source_on_vo: bool = True,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    reuse_existing_contact_sheet: bool = False,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
    reference_transport: httpx.BaseTransport | None = None,
    allow_offline_fallback: bool = False,
) -> VirallsScriptResult:
    """Trích/dùng lại Contact Sheet -> Gemini 3.1 Flash Lite Vision -> `sanitize_viralls_beats`."""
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
    eff_notes = (context_notes or source_meta.context_notes or "").strip()
    eff_refs = list(reference_urls) if reference_urls else list(source_meta.reference_urls or [])
    ref_snippets = fetch_reference_snippets(eff_refs, transport=reference_transport)

    used_fallback = False
    fallback_reason = ""
    preset_cfg = DURATION_PRESET_CONFIG.get(
        target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"]
    )
    min_req_beats = int(preset_cfg["min_beats"])
    min_req_words = {
        "short_30s": 60,
        "short_45s": 105,
        "standard_65s": 195,
        "story_100s": 245,
        "deep_180s": 390,
    }.get(target_duration_preset, 195)
    try:
        raw_script = _call_gemini_vision_director(
            cs_meta.image_path,
            source_meta,
            duration_sec,
            tone,
            eff_transcript,
            extra_sheet_paths=cs_meta.extra_image_paths,
            shots=shots,
            context_notes=eff_notes,
            reference_snippets=ref_snippets,
            callout_reveal_mode=callout_reveal_mode,
            target_duration_preset=target_duration_preset,
            api_key=api_key,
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
        if (
            duration_sec >= 25.0
            and transport is None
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
                f">={min_req_words} từ, tối thiểu {min_act3_req} beat Hồi 3 chiếm 28–38%)!\n"
                "- BẮT BUỘC điều chỉnh lại phân bổ 3 hồi (Mở 12–20% · Thân 42–52% · Kết 28–38%)\n"
                "  và bổ sung đủ số beat Hồi 3 nêu nguyên nhân, dẫn chứng & câu chốt."
            )
            logger.info(
                "Kịch bản Viralls cần cân chỉnh (%d beats, %d từ, %d Hồi 3) — gọi lại 1 lần",
                len(raw_b),
                raw_words,
                raw_act3_count,
            )
            expanded = _call_gemini_vision_director(
                cs_meta.image_path,
                source_meta,
                duration_sec,
                tone,
                eff_transcript,
                extra_sheet_paths=cs_meta.extra_image_paths,
                shots=shots,
                context_notes=eff_notes,
                reference_snippets=ref_snippets,
                callout_reveal_mode=callout_reveal_mode,
                target_duration_preset=target_duration_preset,
                extra_feedback=retry_note,
                api_key=api_key,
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
    except Exception as exc:
        if not allow_offline_fallback:
            raise
        used_fallback = True
        fallback_reason = f"{exc.__class__.__name__}: {exc}"
        logger.warning("Gemini Vision Director rơi về fallback (%s)", fallback_reason)
        raw_script = _offline_fallback_script(
            source_meta, duration_sec, tone, callout_reveal_mode=callout_reveal_mode
        )

    raw_ai_bans = _propagate_static_studio_bans(
        src,
        shots,
        raw_script.get("banned_shot_ids") or (),
    )
    banned_ids = apply_banned_shot_cap(
        shots,
        raw_ai_bans,
        auto_banned_shot_ids=cs_meta.auto_banned_shot_ids or (),
        duration_sec=duration_sec,
        original_duration_sec=source_meta.original_duration_sec,
    )
    raw_beats = raw_script.get("beats") or []
    sanitized, resolved_hero = sanitize_viralls_beats(
        raw_beats,
        duration_sec,
        hero_beat_id=str(raw_script.get("hero_beat_id") or ""),
        source_has_speech=source_meta.source_has_speech,
        mute_source_on_vo=mute_source_on_vo,
        callout_reveal_mode=callout_reveal_mode,
        target_duration_preset=target_duration_preset,
        shots=shots,
        banned_shot_ids=banned_ids,
        original_duration_sec=source_meta.original_duration_sec,
    )
    unique_clean_clusters = (
        len(
            {
                (s.visual_cluster_id or s.shot_id).upper()
                for s in shots
                if s.shot_id.upper() not in {x.upper() for x in banned_ids}
            }
        )
        if len(shots) >= 2
        else None
    )
    bounded = _ensure_beat_count_for_preset(
        sanitized,
        duration_sec,
        target_duration_preset,
        max_unique_clusters=unique_clean_clusters,
    )
    final_beats, final_hero = sanitize_viralls_beats(
        bounded,
        duration_sec,
        hero_beat_id=resolved_hero,
        source_has_speech=source_meta.source_has_speech,
        mute_source_on_vo=mute_source_on_vo,
        callout_reveal_mode=callout_reveal_mode,
        target_duration_preset=target_duration_preset,
        shots=shots,
        banned_shot_ids=banned_ids,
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
        model=VIRALLS_AI_MODEL,
        used_fallback=used_fallback,
        fallback_reason=fallback_reason,
    )
