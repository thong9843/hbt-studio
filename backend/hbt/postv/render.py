"""Bộ dựng video PostV (IMPLEMENT-POSTV.md mục 6).

Nền gameplay chạy liền, thẻ và phụ đề phủ lên bằng **một** lệnh ffmpeg (không trượt cả khung qua
Python như HBT). Dùng lại từ `pipeline/`: chuẩn hoá giọng, căn chữ, trộn nhạc, outro, bìa, đo độ
lớn; chép phần điều phối (D15). `pipeline/` không bị sửa (N1); khoá cache có `PIPELINE_VERSION` và
`POSTV_VERSION` (băm mã `postv/`), riêng nền chỉ có `BG_VERSION` nên đổi thẻ không dựng lại nền.
"""

from __future__ import annotations

import gc
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hbt.config import ALLOWED_FPS, BRAND_DIR, load_settings
from hbt.pipeline import audio, cache, cancel
from hbt.pipeline import whisper as _whisper
from hbt.pipeline.cancel import CancelToken, RenderCancelled
from hbt.pipeline.captions import write_ffconcat
from hbt.pipeline.ffutil import (
    FFmpegError,
    ffmpeg_exe,
    measure_lufs,
    media_duration,
    probe,
)
from hbt.pipeline.render import (
    OUTRO_FILE,
    OUTRO_FILE_60,
    PIPELINE_VERSION,
    Alignment,
    ProgressFn,
    RenderError,
    RenderOptions,
    RenderResult,
    X,
    _Reporter,
    offsets_valid,
    quality_for,
    run_alignment,
    scene_offsets,
)
from hbt.pipeline.text import parse_voice
from hbt.pipeline.whisper import WhisperConfig
from hbt.postv import audio as _postv_audio
from hbt.postv import bgbuild, captions, cardfx, censorfx, publish
from hbt.postv import card as _card
from hbt.postv import censor as _censor
from hbt.postv.backgrounds import BackgroundLibrary, background_problems
from hbt.postv.card import load_template
from hbt.postv.censor import CensorMatcher, compile_censor
from hbt.postv.models import PostvProject
from hbt.sensitive import SensitiveWords
from hbt.shared.audio_mix import measure_loudness_lufs
from hbt.shared.db.media_index import upsert_render
from hbt.shared.ffmpeg_utils import (
    FFMPEG_ENCODE_CLAMP,
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    concat_video_clips_copy,
    normalize_outro_clip,
    run_ffmpeg_low_prio,
)
from hbt.shared.thumbnail_pro import (
    DEFAULT_THUMBNAIL_PRESET,
    ThumbnailPreset,
    generate_thumbnail_pro,
    normalize_thumbnail_preset,
)

POSTV_VERSION = hashlib.sha1(
    (
        cache.code_digest(sys.modules[__name__], bgbuild, cardfx, captions, censorfx, publish)
        + cache.code_digest(_card, _censor)
        + "".join(cache.file_digest(_card.TEMPLATE_DIR / f"{n}.json") for n in _card.TEMPLATES)
    ).encode()
).hexdigest()[:12]
ALIGN_START, ALIGN_END = 10.0, 25.0  # khung tiến độ của bước 3 (Căn chữ)
LONG_SECONDS = 185.0
MAX_PREVIEW_SECONDS = 60
CROSSFADE = audio.OUTRO_CROSSFADE
POSTV_FFMPEG_THREADS = 2
POSTV_FINAL_PRESET = "veryfast"
POSTV_FINAL_CRF = 22
POSTV_MAX_MUXING_QUEUE = 512
POSTV_CHUNK_MAX_S = 6.0
POSTV_MIN_CHUNK_S = 0.5
MEME_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg"})
MEME_ANIM_IMAGE_EXTS = frozenset({".gif", ".apng"})
MEME_WEBP_EXTS = frozenset({".webp"})
MEME_AUDIO_VOLUME = 0.65


def _prepare_ffmpeg_image_or_anim_input(src: Path, work_dir: Path) -> tuple[Path, str]:
    """Chuẩn hóa đầu vào ảnh/động cho FFmpeg (chuyển `.webp` tĩnh → `.png`, `.webp` động → `.apng`).

    Trả về `(resolved_path, kind)` với `kind` ∈ `{"static_image", "animated_image", "video"}`.
    Không bao giờ để `.webp` đi thẳng vào FFmpeg với `-loop 1` (lỗi `Option loop not found`).
    """
    ext = src.suffix.lower()
    if ext == ".webp":
        from PIL import Image, ImageSequence

        work_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(str(src.resolve()).encode("utf-8", errors="ignore")).hexdigest()[:10]
        stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in src.stem)[:40]
        tag = f"{stem}_{digest}"
        with Image.open(src) as img:
            n_frames = int(getattr(img, "n_frames", 1) or 1)
            is_anim = bool(getattr(img, "is_animated", False)) and n_frames > 1
            if is_anim:
                frames: list[Image.Image] = []
                durations: list[int] = []
                try:
                    for fr in ImageSequence.Iterator(img):
                        frames.append(fr.convert("RGBA"))
                        dur_ms = int(fr.info.get("duration") or img.info.get("duration") or 60)
                        durations.append(max(20, dur_ms))
                    apng_path = work_dir / f"{tag}.apng"
                    frames[0].save(
                        apng_path,
                        format="PNG",
                        save_all=True,
                        append_images=frames[1:],
                        duration=durations,
                        loop=0,
                        disposal=1,
                    )
                    return apng_path, "animated_image"
                finally:
                    for f in frames:
                        f.close()
            rgba = img.convert("RGBA")
            try:
                png_path = work_dir / f"{tag}.png"
                rgba.save(png_path, format="PNG")
                return png_path, "static_image"
            finally:
                rgba.close()
    if ext in MEME_IMAGE_EXTS:
        return src, "static_image"
    if ext in MEME_ANIM_IMAGE_EXTS:
        return src, "animated_image"
    return src, "video"


def _encode_clamp_args(preset: str, crf: int) -> list[str]:
    """Dựng danh sách cờ mã hoá libx264 từ `FFMPEG_ENCODE_CLAMP`, giữ kẹp luồng & lookahead."""
    args = list(FFMPEG_ENCODE_CLAMP)
    for flag, val in (
        ("-preset", str(preset)),
        ("-crf", str(crf)),
        ("-x264-params", "threads=2:lookahead_threads=1:sync-lookahead=0:rc-lookahead=10"),
    ):
        if flag in args:
            args[args.index(flag) + 1] = val
    return args


def postv_outro_clip(fps: int, brand_dir: Path) -> Path:
    """Clip outro theo fps: 50 → clip 50; 60 → clip 60; 30 → clip 60 (`fps=30` bỏ khung chẵn/lẻ
    đúng tỉ lệ 2:1, R6). Khác `outro_clip_for` của HBT vốn đưa 30 fps về clip 50."""
    folder = brand_dir / "outro"
    if fps == 50:
        return folder / OUTRO_FILE
    clip = folder / OUTRO_FILE_60
    return clip if clip.is_file() else folder / OUTRO_FILE


def load_postv(project_dir: Path) -> PostvProject:
    path = project_dir / "project.json"
    try:
        return PostvProject.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        raise RenderError(f"Không đọc được project PostV: {e}") from e


def voiced_tokens(project: PostvProject) -> tuple[list[dict], list[int], int]:
    """Token lời đọc của các đoạn có lời; mỗi đoạn là một "cảnh". Trả (tokens, scene_of, n)."""
    tokens: list[dict] = []
    scene_of: list[int] = []
    n = 0
    for seg in project.segments:
        if not seg.voice.strip():
            continue
        parsed = parse_voice(seg.voice)
        if not parsed:
            continue
        tokens += parsed
        scene_of += [n] * len(parsed)
        n += 1
    return tokens, scene_of, n


def voiced_segments(project: PostvProject):
    return [s for s in project.segments if s.voice.strip() and parse_voice(s.voice)]


def _resolve_postv_meme_file(library_dir: Path | None, meme_id: str | None) -> Path | None:
    """Phân giải `meme_id` (clip phông xanh `.mp4/.mov/.webm` hoặc ảnh/GIF tĩnh)."""
    if not meme_id or not str(meme_id).strip() or library_dir is None:
        return None
    from hbt.postv.memes import resolve_meme_file
    from hbt.shared.media_library import resolve_meme_or_sticker_path

    found = resolve_meme_file(library_dir, meme_id)
    if found is not None and found.is_file():
        return found
    return resolve_meme_or_sticker_path(library_dir, str(meme_id))


def _resolve_segment_memes(
    segs,
    project: PostvProject,
    library_dir: Path | None,
) -> tuple[dict[int, tuple[Path, float, float, str, bool]], dict[int, float]]:
    """Ánh xạ mọi đoạn có lời (`seg.voice`) hoặc media đính kèm và gắn `meme_id` hợp lệ."""
    from hbt.postv.timeline import resolve_meme_cutin_duration
    from hbt.shared.media_library import get_meme_metadata

    resolved_memes: dict[int, tuple[Path, float, float, str, bool]] = {}
    meme_durations: dict[int, float] = {}
    comments_by_id = {c.id: c for c in project.comments}

    for k, seg in enumerate(segs):
        seg_voice = (getattr(seg, "voice", "") or getattr(seg, "text", "") or "").strip()
        if seg.role == "post" or seg.card == "post":
            seg_media = project.post.media
        elif seg.ref and seg.ref in comments_by_id:
            seg_media = comments_by_id[seg.ref].media
        else:
            seg_media = getattr(seg, "media", None) or []
        if not seg_voice and not [m for m in seg_media if m]:
            continue

        m_id = getattr(seg, "meme_id", None)
        if not m_id:
            continue
        m_file = _resolve_postv_meme_file(library_dir, m_id)
        if m_file is None or not m_file.is_file():
            continue

        ext = m_file.suffix.lower()
        if ext in (MEME_IMAGE_EXTS | MEME_ANIM_IMAGE_EXTS | MEME_WEBP_EXTS):
            ss_start = 0.0
            cutin_dur = resolve_meme_cutin_duration(library_dir, str(m_id))
            needs_loop = True
        else:
            meta = get_meme_metadata(library_dir, m_file.name) if library_dir is not None else {}
            ss_start = float(meta.get("start_time", 0.0))
            cutin_dur = resolve_meme_cutin_duration(library_dir, m_file.name)
            try:
                m_info = probe(m_file)
                m_file_dur = float(m_info.get("format", {}).get("duration", 3.0))
            except Exception:
                m_file_dur = 3.0
            avail_file = max(0.5, m_file_dur - ss_start) if m_file_dur > ss_start else m_file_dur
            needs_loop = avail_file + 0.05 < cutin_dur

        m_pos = getattr(seg, "meme_pos", None) or "bottom_right"
        resolved_memes[k] = (m_file, cutin_dur, ss_start, m_pos, needs_loop)
        meme_durations[k] = cutin_dur

    return resolved_memes, meme_durations


def _run_with_progress(cmd: list[str], total: float, on_frac, partial: Path) -> None:
    """Chạy ffmpeg, đọc `-progress` để báo tiến độ; huỷ thì kill và xoá file dở."""
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            [*cmd, "-progress", "pipe:1", "-nostats"],
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
        )
        token = cancel.current()
        if token is not None:
            token.track(proc)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        done = int(line.split("=", 1)[1]) / 1e6
                    except ValueError:
                        continue
                    on_frac(min(max(done / max(total, 1e-3), 0.0), 1.0))
            proc.wait()
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if token is not None:
                token.untrack(proc)
        try:
            cancel.check_current()  # bộ mã hoá chết vì bị huỷ thì không phải lỗi mã hoá
            if proc.returncode != 0:
                err.seek(0)
                detail = err.read().decode("utf-8", errors="replace").strip()[-800:]
                raise RenderError(f"Bộ mã hoá lỗi (mã {proc.returncode}):\n{detail}")
        except BaseException:
            partial.unlink(missing_ok=True)
            raise


def _plan_compose_chunks(
    frames: int,
    fps: int,
    cards: Sequence[tuple[Any, ...]],
    memes: Sequence[tuple[Any, ...]] = (),
    *,
    max_chunk_s: float = POSTV_CHUNK_MAX_S,
    min_chunk_s: float = POSTV_MIN_CHUNK_S,
) -> list[tuple[int, int]]:
    """Chia trục `0..frames` tại mốc xuất hiện thẻ/meme và giới hạn mỗi đoạn <= `max_chunk_s`."""
    total_f = max(1, int(frames))
    min_f = max(1, int(round(min_chunk_s * fps)))
    max_f = max(min_f + 1, int(round(max_chunk_s * fps)))

    raw_cuts: set[int] = {0, total_f}
    for item in cards:
        span = item[2]
        f_idx = int(round(float(span.start) * fps))
        if 0 < f_idx < total_f:
            raw_cuts.add(f_idx)
    for m_item in memes:
        f_idx = int(round(float(m_item[1]) * fps))
        if 0 < f_idx < total_f:
            raw_cuts.add(f_idx)

    sorted_cuts = sorted(raw_cuts)
    merged: list[int] = [0]
    for pt in sorted_cuts[1:-1]:
        if pt - merged[-1] >= min_f and total_f - pt >= min_f:
            merged.append(pt)
    merged.append(total_f)

    chunks: list[tuple[int, int]] = []
    for a, b in zip(merged, merged[1:], strict=False):
        span_f = b - a
        if span_f <= max_f:
            chunks.append((a, b))
        else:
            parts = max(2, (span_f + max_f - 1) // max_f)
            base_f, rem_f = divmod(span_f, parts)
            cur = a
            for idx_p in range(parts):
                nxt = cur + base_f + (1 if idx_p < rem_f else 0)
                chunks.append((cur, nxt))
                cur = nxt
    return chunks


def _parse_ffconcat_entries(concat_path: Path) -> list[tuple[Path, float, float]]:
    """Đọc `ffconcat` thành danh sách `(file_path, start_s, end_s)` theo thứ tự."""
    if not concat_path.is_file():
        return []
    lines = concat_path.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: list[tuple[Path, float, float]] = []
    cur_file: Path | None = None
    cursor = 0.0
    for raw in lines:
        ln = raw.strip()
        if ln.startswith("file "):
            val = ln[5:].strip()
            if (val.startswith("'") and val.endswith("'")) or (
                val.startswith('"') and val.endswith('"')
            ):
                val = val[1:-1]
            val = val.replace("'\\''", "'")
            cur_file = Path(val)
        elif ln.startswith("duration ") and cur_file is not None:
            try:
                dur = float(ln.split(None, 1)[1])
            except ValueError:
                dur = 0.0
            if dur > 0.0:
                entries.append((cur_file, cursor, cursor + dur))
                cursor += dur
            cur_file = None
    return entries


def _write_ffconcat_slice(
    entries: Sequence[tuple[Path, float, float]],
    start_s: float,
    end_s: float,
    out_path: Path,
    *,
    max_slice_s: float = cardfx.MAX_FFCONCAT_SLICE_S,
) -> bool:
    """Cắt danh sách ffconcat theo đoạn `[start_s, end_s)` với từng mảnh <= `max_slice_s`."""
    if end_s - start_s <= 1e-4 or not entries:
        return False
    lines = ["ffconcat version 1.0"]
    last_path: Path | None = None
    step_cap = max(0.05, float(max_slice_s))
    for path, t0, t1 in entries:
        lo = max(start_s, t0)
        hi = min(end_s, t1)
        if hi - lo <= 1e-4:
            continue
        rem = hi - lo
        posix_p = path.resolve().as_posix().replace("'", "'\\''")
        while rem > step_cap + 1e-4:
            lines += [f"file '{posix_p}'", f"duration {step_cap:.6f}"]
            rem -= step_cap
        lines += [f"file '{posix_p}'", f"duration {rem:.6f}"]
        last_path = path

    if last_path is None:
        return False
    escaped_last = last_path.resolve().as_posix().replace("'", "'\\''")
    lines.append(f"file '{escaped_last}'")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _probe_video_dur_safe(path: Path, default: float = 3.0) -> float:
    try:
        dur = float((probe(path).get("format") or {}).get("duration") or default)
        return max(0.2, dur)
    except Exception:
        return default


def compose_postv(
    *,
    bg: Path,
    caption_concat: Path,
    caption_y: int,
    cards: list,
    tpl: dict,
    fps: int,
    width: int,
    height: int,
    frames: int,
    outro_clip: Path | None,
    audio_wav: Path,
    out_seconds: float,
    preset: str,
    crf: int,
    audio_bitrate: str,
    out: Path,
    on_frac,
    memes: list[tuple[Any, ...]] | None = None,
    watermark_png: Path | None = None,
    outro_cache_dir: Path | None = None,
) -> None:
    """Ghép video PostV: giữ luồng 1-lệnh ngắn khi không thẻ/outro, còn lại tách chunk sự kiện
    để xả RAM FFmpeg xuống <= 700 MB rồi nối `-c:v copy` + mux AAC 48 kHz sạch A/V drift."""
    out.parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="postv_media_conv_", dir=out.parent))
    try:
        scale = width / 1080
        memes_list = list(memes or [])

        # Đường nhanh tương thích ngược cho unit test ngắn không thẻ & không outro (<= 6.5s)
        if not cards and outro_clip is None and frames <= int(round(6.5 * fps)):
            inputs: list[str | Path] = [
                "-thread_queue_size",
                "8",
                "-threads",
                "1",
                "-i",
                bg,
                "-thread_queue_size",
                "8",
                "-threads",
                "1",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                caption_concat,
            ]
            graph = [f"[0:v]fps={fps},setsar=1,tpad=stop_mode=clone:stop_duration=1[b0]"]
            prev, index = "b0", 2
            for m_idx, m_item in enumerate(memes_list):
                m_path, m_start, m_dur, m_pos = Path(m_item[0]), m_item[1], m_item[2], m_item[3]
                ss_start = float(m_item[4]) if len(m_item) >= 5 else 0.0
                loop_tail = ["-stream_loop", "-1"] if len(m_item) >= 6 and m_item[5] else []
                conv_path, meme_kind = _prepare_ffmpeg_image_or_anim_input(m_path, work_dir)
                if meme_kind == "static_image":
                    inputs += ["-loop", "1", "-t", f"{m_dur:.2f}", "-i", conv_path]
                    chroma = ""
                elif meme_kind == "animated_image":
                    inputs += ["-ignore_loop", "0", "-t", f"{m_dur:.2f}", "-i", conv_path]
                    chroma = ""
                else:
                    if ss_start > 0:
                        inputs += [
                            "-threads",
                            "1",
                            *loop_tail,
                            "-ss",
                            f"{ss_start:.2f}",
                            "-t",
                            f"{m_dur:.2f}",
                            "-i",
                            conv_path,
                        ]
                    else:
                        inputs += [
                            "-threads",
                            "1",
                            *loop_tail,
                            "-t",
                            f"{m_dur:.2f}",
                            "-i",
                            conv_path,
                        ]
                    chroma = "colorkey=0x00FF00:0.35:0.15,"
                if m_pos == "center":
                    m_w, m_h = round(720 * scale), round(900 * scale)
                    pos_expr = "x=(W-w)/2:y=(H-h)/2"
                elif m_pos == "bottom_center":
                    m_w, m_h = round(420 * scale), round(520 * scale)
                    pos_expr = f"x=(W-w)/2:y=H-h-{round(220 * scale)}"
                else:
                    m_w, m_h = round(420 * scale), round(520 * scale)
                    pos_expr = f"x=W-w-{round(36 * scale)}:y=H-h-{round(220 * scale)}"
                graph.append(
                    f"[{index}:v]fps={fps},setsar=1,"
                    f"scale={m_w}:{m_h}:force_original_aspect_ratio=decrease:flags=bilinear,"
                    f"format=rgba,{chroma}setpts=PTS-STARTPTS+{m_start:.4f}/TB[m{m_idx}]"
                )
                graph.append(
                    f"[{prev}][m{m_idx}]overlay={pos_expr}:enable='between(t,{m_start:.4f},"
                    f"{m_start + m_dur:.4f})':eof_action=pass:repeatlast=0:format=auto[b_m{m_idx}]"
                )
                prev = f"b_m{m_idx}"
                index += 1
            cap = f"[1:v]fps={fps},format=rgba"
            if scale != 1.0:
                cap += f",scale=w='round(iw*{scale})':h='round(ih*{scale})':flags=lanczos"
            graph.append(cap + "[cap]")
            cap_y = round(caption_y * scale)
            graph.append(f"[{prev}][cap]overlay=x=0:y={cap_y}:eof_action=pass:format=auto[ov]")
            ov_label = "ov"
            if watermark_png is not None and watermark_png.is_file():
                inputs += ["-loop", "1", "-t", f"{out_seconds:.2f}", "-i", watermark_png]
                graph.append(f"[{index}:v]fps={fps},format=rgba[wm]")
                graph.append("[ov][wm]overlay=0:0:eof_action=pass:format=auto[ov_wm]")
                ov_label = "ov_wm"
                index += 1
            graph.append(
                f"[{ov_label}]fps={fps},trim=end_frame={frames},setpts=PTS-STARTPTS,format=yuv420p[body]"
            )
            graph.append("[body]null[v]")
            inputs += ["-i", audio_wav]
            partial = out.with_name(out.stem + ".part.mp4")
            cmd = [
                ffmpeg_exe(), "-hide_banner", "-v", "error", "-y",
                *FFMPEG_RESOURCE_CLAMP,
                "-filter_complex_threads", "1",
                *map(str, inputs),
                "-filter_complex", ";".join(graph),
                "-map", "[v]", "-map", f"{index}:a", "-r", str(fps),
                *_encode_clamp_args(preset, crf),
                "-profile:v", "high", "-pix_fmt", "yuv420p", "-g", str(2 * fps),
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", audio_bitrate,
                "-shortest", "-movflags", "+faststart", str(partial),
            ]  # fmt: skip
            out.with_name("compose.txt").write_text(
                "\n".join(str(a) for a in cmd), encoding="utf-8"
            )
            token = cancel.current()
            if token is not None:
                token.check()
            _run_with_progress(cmd, out_seconds, on_frac, partial)
            cache.publish_atomic(partial, out)
            return

        # Đường chính Wave 2: tách chunk theo mốc sự kiện -> concat -c:v copy -> mux 48 kHz
        chunks = _plan_compose_chunks(frames, fps, cards, memes_list)
        cap_entries = _parse_ffconcat_entries(caption_concat)

        # Chuẩn hóa trước mọi media đính kèm & meme (không gọi FFmpeg trên .webp)
        prepared_card_media: dict[int, tuple[Path, str, float]] = {}
        for k, (_concat, asset, _span, _timing) in enumerate(cards):
            v_media = getattr(asset, "video_media", None)
            v_box = getattr(asset, "video_box", None)
            if v_media is not None and Path(v_media).is_file() and v_box is not None:
                conv_m, kind_m = _prepare_ffmpeg_image_or_anim_input(Path(v_media), work_dir)
                dur_m = _probe_video_dur_safe(conv_m) if kind_m == "video" else 0.0
                prepared_card_media[k] = (conv_m, kind_m, dur_m)

        prepared_memes: list[tuple[Path, str, float, float, float, str, bool, float]] = []
        for m_item in memes_list:
            m_path = Path(m_item[0])
            m_start = float(m_item[1])
            m_dur = float(m_item[2])
            m_pos = str(m_item[3])
            ss_start = float(m_item[4]) if len(m_item) >= 5 else 0.0
            needs_loop = bool(m_item[5]) if len(m_item) >= 6 else False
            conv_p, kind_p = _prepare_ffmpeg_image_or_anim_input(m_path, work_dir)
            m_file_dur = _probe_video_dur_safe(conv_p) if kind_p == "video" else 0.0
            prepared_memes.append(
                (conv_p, kind_p, m_start, m_dur, ss_start, m_pos, needs_loop, m_file_dur)
            )

        compose_log_lines: list[str] = []
        chunk_clips: list[Path] = []
        encode_args = _encode_clamp_args(preset, crf)

        for ch_idx, (f0, f1) in enumerate(chunks):
            token = cancel.current()
            if token is not None:
                token.check()

            c_start = f0 / float(fps)
            c_end = f1 / float(fps)
            c_frames = f1 - f0
            c_dur = c_frames / float(fps)

            ch_inputs: list[str | Path] = [
                "-thread_queue_size",
                "4",
                "-threads",
                "1",
                "-ss",
                f"{c_start:.6f}",
                "-t",
                f"{c_dur + 0.35:.6f}",
                "-i",
                bg,
            ]
            ch_graph: list[str] = [
                f"[0:v]fps={fps},setsar=1,tpad=stop_mode=clone:stop_duration=1.0,"
                f"trim=end_frame={c_frames},setpts=PTS-STARTPTS[b0]"
            ]
            prev, idx_in = "b0", 1

            # Chỉ nạp thẻ đang hiện trong [c_start, c_end)
            for k, (_concat, asset, span, timing) in enumerate(cards):
                card_end = span.start + float(timing["seconds"])
                if card_end <= c_start + 1e-4 or span.start >= c_end - 1e-4:
                    continue
                ov_start = max(c_start, span.start)
                ov_end = min(c_end, card_end)
                rel_start = ov_start - span.start
                rel_end = ov_end - span.start
                slice_ff = work_dir / f"card_{k}_ch_{ch_idx:03d}.ffconcat"
                if not cardfx.write_card_concat_slice(
                    asset, float(timing["seconds"]), rel_start, rel_end, slice_ff
                ):
                    continue

                card_in_idx = idx_in
                ch_inputs += [
                    "-thread_queue_size",
                    "4",
                    "-threads",
                    "1",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    slice_ff,
                ]
                idx_in += 1

                vid_in_idx: int | None = None
                if k in prepared_card_media:
                    conv_m, kind_m, dur_m = prepared_card_media[k]
                    ov_dur = max(0.05, ov_end - ov_start)
                    vid_in_idx = idx_in
                    if kind_m == "static_image":
                        ch_inputs += [
                            "-thread_queue_size",
                            "4",
                            "-loop",
                            "1",
                            "-t",
                            f"{ov_dur + 0.1:.3f}",
                            "-i",
                            conv_m,
                        ]
                    elif kind_m == "animated_image":
                        ch_inputs += [
                            "-thread_queue_size",
                            "4",
                            "-ignore_loop",
                            "0",
                            "-t",
                            f"{ov_dur + 0.1:.3f}",
                            "-i",
                            conv_m,
                        ]
                    else:
                        eff_ss = (rel_start % dur_m) if dur_m > 0.1 else 0.0
                        ch_inputs += [
                            "-thread_queue_size",
                            "4",
                            "-threads",
                            "1",
                            "-stream_loop",
                            "-1",
                            *(["-ss", f"{eff_ss:.3f}"] if eff_ss > 0.01 else []),
                            "-t",
                            f"{ov_dur + 0.1:.3f}",
                            "-i",
                            conv_m,
                        ]
                    idx_in += 1

                next_lbl = f"b_{k}_{ch_idx}"
                ch_graph += cardfx.card_chain_chunk(
                    card_in_idx,
                    f"c{k}",
                    asset,
                    span,
                    timing,
                    tpl,
                    fps,
                    scale,
                    prev,
                    next_lbl,
                    chunk_start=c_start,
                    chunk_end=c_end,
                    video_index=vid_in_idx,
                    overlay_format="yuv420",
                )
                prev = next_lbl

            # Chỉ nạp meme đang xuất hiện trong [c_start, c_end)
            for m_idx, (
                conv_p,
                meme_kind,
                m_start,
                m_dur,
                ss_start,
                m_pos,
                needs_loop,
                m_file_dur,
            ) in enumerate(prepared_memes):
                m_end = m_start + m_dur
                if m_end <= c_start + 1e-4 or m_start >= c_end - 1e-4:
                    continue
                ov_start = max(c_start, m_start)
                ov_end = min(c_end, m_end)
                ov_dur = max(0.05, ov_end - ov_start)
                local_m_start = max(0.0, ov_start - c_start)
                m_elapsed = max(0.0, ov_start - m_start)

                if meme_kind == "static_image":
                    ch_inputs += ["-loop", "1", "-t", f"{ov_dur + 0.1:.3f}", "-i", conv_p]
                    chroma = ""
                elif meme_kind == "animated_image":
                    ch_inputs += ["-ignore_loop", "0", "-t", f"{ov_dur + 0.1:.3f}", "-i", conv_p]
                    chroma = ""
                else:
                    eff_ss = ss_start + m_elapsed
                    if needs_loop and m_file_dur > 0.2 and eff_ss >= m_file_dur - 0.1:
                        eff_ss = eff_ss % m_file_dur
                    loop_tail = ["-stream_loop", "-1"] if needs_loop else []
                    ch_inputs += [
                        "-threads",
                        "1",
                        *loop_tail,
                        *(["-ss", f"{eff_ss:.3f}"] if eff_ss > 0.01 else []),
                        "-t",
                        f"{ov_dur + 0.1:.3f}",
                        "-i",
                        conv_p,
                    ]
                    chroma = "colorkey=0x00FF00:0.35:0.15,"

                if m_pos == "center":
                    m_w, m_h = round(720 * scale), round(900 * scale)
                    pos_expr = "x=(W-w)/2:y=(H-h)/2"
                elif m_pos == "bottom_center":
                    m_w, m_h = round(420 * scale), round(520 * scale)
                    pos_expr = f"x=(W-w)/2:y=H-h-{round(220 * scale)}"
                else:
                    m_w, m_h = round(420 * scale), round(520 * scale)
                    pos_expr = f"x=W-w-{round(36 * scale)}:y=H-h-{round(220 * scale)}"

                ch_graph.append(
                    f"[{idx_in}:v]fps={fps},setsar=1,"
                    f"scale={m_w}:{m_h}:force_original_aspect_ratio=decrease:flags=bilinear,"
                    f"format=rgba,{chroma}setpts=PTS-STARTPTS+{local_m_start:.4f}/TB[m{m_idx}]"
                )
                ov_end_local = local_m_start + ov_dur
                ch_graph.append(
                    f"[{prev}][m{m_idx}]overlay={pos_expr}:enable='between(t,{local_m_start:.4f},"
                    f"{ov_end_local:.4f})':eof_action=pass:repeatlast=0:format=yuv420[b_m{m_idx}]"
                )
                prev = f"b_m{m_idx}"
                idx_in += 1

            # Cắt dải phụ đề theo chunk [c_start, c_end)
            cap_slice = work_dir / f"cap_ch_{ch_idx:03d}.ffconcat"
            ov_label = prev
            if _write_ffconcat_slice(cap_entries, c_start, c_end, cap_slice):
                ch_inputs += [
                    "-thread_queue_size",
                    "4",
                    "-threads",
                    "1",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    cap_slice,
                ]
                cap_flt = f"[{idx_in}:v]fps={fps},format=rgba"
                if scale != 1.0:
                    cap_flt += f",scale=w='round(iw*{scale})':h='round(ih*{scale})':flags=lanczos"
                ch_graph.append(cap_flt + "[cap]")
                cap_y = round(caption_y * scale)
                ch_graph.append(
                    f"[{prev}][cap]overlay=x=0:y={cap_y}:eof_action=pass:format=yuv420[ov]"
                )
                ov_label = "ov"
                idx_in += 1

            # Watermark tĩnh 1 khung (không dùng -loop 1 để giữ RAM thấp)
            if watermark_png is not None and watermark_png.is_file():
                ch_inputs += ["-i", watermark_png]
                ch_graph.append(f"[{idx_in}:v]format=rgba[wm]")
                ch_graph.append(
                    f"[{ov_label}][wm]overlay=0:0:eof_action=repeat:format=yuv420[ov_wm]"
                )
                ov_label = "ov_wm"
                idx_in += 1

            ch_graph.append(
                f"[{ov_label}]fps={fps},trim=end_frame={c_frames},setpts=PTS-STARTPTS,"
                f"format=yuv420p,setsar=1,settb=1/15360[v]"
            )
            chunk_mp4 = work_dir / f"chunk_{ch_idx:03d}.mp4"
            chunk_cmd = [
                ffmpeg_exe(), "-hide_banner", "-v", "error", "-y",
                *FFMPEG_RESOURCE_CLAMP,
                "-filter_complex_threads", "1",
                *map(str, ch_inputs),
                "-filter_complex", ";".join(ch_graph),
                "-map", "[v]",
                "-r", str(fps),
                *encode_args,
                "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
                "-g", str(2 * fps),
                "-video_track_timescale", "15360",
                "-an",
                str(chunk_mp4),
            ]  # fmt: skip
            compose_log_lines.append(
                f"# chunk {ch_idx + 1}/{len(chunks)} [{c_start:.3f}s..{c_end:.3f}s]"
            )
            compose_log_lines.extend(chunk_cmd)
            _run_with_progress(
                chunk_cmd,
                c_dur,
                lambda f, a=f0, n=c_frames: on_frac(min(0.92, 0.92 * (a + f * n) / max(frames, 1))),
                chunk_mp4,
            )
            chunk_clips.append(chunk_mp4)

        clips_to_concat = list(chunk_clips)
        if outro_clip is not None:
            if outro_cache_dir is not None:
                outro_norm = outro_cache_dir / f"outro_norm_{width}x{height}_{fps}fps.mp4"
                outro_key = cache.digest("postv_outro_v2", outro_clip, width, height, fps, 0.12)
                if not cache.is_fresh(outro_norm, outro_key):
                    normalize_outro_clip(
                        outro_clip,
                        outro_norm,
                        width=width,
                        height=height,
                        fps=fps,
                        duration_s=4.0,
                        trim_start_s=0.12,
                    )
                    cache.mark(outro_norm, outro_key)
            else:
                outro_norm = work_dir / "outro_norm.mp4"
                normalize_outro_clip(
                    outro_clip,
                    outro_norm,
                    width=width,
                    height=height,
                    fps=fps,
                    duration_s=4.0,
                    trim_start_s=0.12,
                )
            clips_to_concat.append(outro_norm)

        token = cancel.current()
        if token is not None:
            token.check()

        video_only = work_dir / "video_only.mp4"
        concat_video_clips_copy(clips_to_concat, video_only, workdir=work_dir)
        on_frac(0.96)

        v_only_dur = _probe_video_dur_safe(video_only, default=out_seconds)
        mux_af = f"aresample=48000,apad,atrim=0:{v_only_dur:.6f}"
        partial = out.with_name(out.stem + ".part.mp4")
        mux_cmd = [
            ffmpeg_exe(), "-hide_banner", "-v", "error", "-y",
            *FFMPEG_RESOURCE_CLAMP,
            "-threads", "1", "-i", str(video_only),
            "-threads", "1", "-i", str(audio_wav),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy",
            "-af", mux_af,
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", audio_bitrate,
            "-movflags", "+faststart",
            str(partial),
        ]  # fmt: skip
        compose_log_lines.append("# final mux")
        compose_log_lines.extend(str(a) for a in mux_cmd)
        out.with_name("compose.txt").write_text("\n".join(compose_log_lines), encoding="utf-8")

        token = cancel.current()
        if token is not None:
            token.check()
        _run_with_progress(
            mux_cmd,
            v_only_dur,
            lambda f: on_frac(min(1.0, 0.96 + 0.04 * f)),
            partial,
        )
        cache.publish_atomic(partial, out)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def render_postv(
    project_dir: str | Path,
    options: RenderOptions | None = None,
    progress: ProgressFn | None = None,
    cancel_token: CancelToken | None = None,
    *,
    censor_words: SensitiveWords | None = None,
    thumbnail_preset: str | None = None,
) -> RenderResult:
    """Dựng video PostV. `cancel_token.cancel()` (từ luồng khác) kill ffmpeg, ném RenderCancelled.

    `options.sensitive_words`: danh sách nhạy cảm HBT (chỉ lấy mức chặn); `censor_words`: danh sách
    từ che riêng của PostV. Cả hai thiếu thì không che."""
    with cancel.use_token(cancel_token):
        return _render_postv(project_dir, options, progress, censor_words, thumbnail_preset)


def _render_postv(
    project_dir: str | Path,
    options: RenderOptions | None,
    progress: ProgressFn | None,
    censor_words: SensitiveWords | None,
    thumbnail_preset: str | None = None,
) -> RenderResult:
    opts = options or RenderOptions()
    t_start = time.time()
    project_dir = Path(project_dir).resolve()
    settings = load_settings()
    library_dir = _postv_audio.resolve_library_dir(opts.library_dir or settings.library_dir)
    brand_dir = opts.brand_dir or BRAND_DIR
    whisper_cfg = WhisperConfig(
        model=_whisper.effective_model(opts.whisper_model or "auto", settings.whisper_model),
        device=settings.whisper_device,
        timeout=opts.whisper_timeout or _whisper.DEFAULT_TIMEOUT,
        models_dir=settings.models_dir,
    )
    project = load_postv(project_dir)
    job_id = opts.job_id or time.strftime("%Y%m%d-%H%M%S") + ("-preview" if opts.preview else "")
    assets_root = getattr(settings, "assets_dir", None)
    if assets_root is not None:
        job_dir = Path(assets_root) / "renders" / "postv" / job_id
    else:
        job_dir = Path(__file__).resolve().parents[3] / "assets" / "renders" / "postv" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    rep = _Reporter(job_dir / "log.txt", progress)
    warnings: list[str] = []

    def warn(msg: str) -> None:
        warnings.append(msg)
        rep.say("CẢNH BÁO: " + msg)

    # ---- 1. Kiểm tra (0–3)
    rep.at(0, "Kiểm tra")
    fps = opts.fps or project.settings.fps
    if fps not in ALLOWED_FPS:
        raise RenderError(f"fps phải là một trong {ALLOWED_FPS}, nhận {fps}")
    q = quality_for(opts.preview, fps)
    use_outro = project.settings.outro if opts.outro is None else opts.outro
    if opts.preview and opts.fps:
        rep.say("Chế độ Xem nhanh luôn dùng 30 fps, bỏ qua --fps")
    if opts.preview_seconds is not None:
        if not opts.preview:
            raise RenderError("preview_seconds chỉ dùng với chế độ Xem nhanh")
        if not 0 < opts.preview_seconds <= MAX_PREVIEW_SECONDS:
            raise RenderError(f"preview_seconds phải trong (0, {MAX_PREVIEW_SECONDS}] giây")
    problems = project.render_problems()
    library = BackgroundLibrary(library_dir)
    problems += background_problems(project.background.clip_ids, library)
    if problems:
        raise RenderError("Project chưa đủ để dựng:\n  - " + "\n  - ".join(problems))
    entries = library.list()
    chosen = [e for e in entries if e.id in project.background.clip_ids] or entries
    voice_src = project_dir / (project.voice.file or "")
    music_src = _postv_audio.resolve_project_music_src(project, project_dir, library_dir)
    missing = [str(voice_src)] if not voice_src.is_file() else []
    if project.music and project.music.file and music_src is None:
        missing.append(str(project_dir / project.music.file))
    if missing:
        raise RenderError("Thiếu file:\n  " + "\n  ".join(missing))
    tokens, scene_of, n_scenes = voiced_tokens(project)
    if not tokens:
        raise RenderError("Chưa có đoạn nào có lời đọc")
    segs = voiced_segments(project)
    censor_cfg = project.settings.censor
    matchers: list[CensorMatcher] = []
    if censor_cfg.enabled:
        matchers = compile_censor(
            *(w for w in (opts.sensitive_words, censor_words) if w is not None)
        )
    build = project_dir / "build"
    for sub in ("cards", "captions"):
        (build / sub).mkdir(parents=True, exist_ok=True)
    rep.say(
        f"Dựng {'Xem nhanh' if opts.preview else 'bản đẹp'} PostV: {q.width}x{q.height} @ "
        f"{q.fps} fps, {n_scenes} đoạn, outro {'có' if use_outro else 'không'}"
    )

    # ---- 2. Giọng (3–10)
    rep.at(3, "Chuẩn hoá giọng")
    voice_wav = build / "voice_48k.wav"
    key = cache.digest("prep-48k", voice_src, PIPELINE_VERSION, POSTV_VERSION)
    if cache.is_fresh(voice_wav, key):
        rep.say("voice.wav: dùng bản đã có")
    else:
        _postv_audio.prep_postv_voice_48k(voice_src, voice_wav)
        cache.mark(voice_wav, key)
    prepped_total = media_duration(voice_wav)
    voice_align = voice_wav
    if project.voice.trim_end is not None:  # cắt tay trước khi căn chữ; VieNeu không có đuôi thừa
        voice_end = project.voice.trim_end + audio.VOICE_DELAY
        content_end = prepped_total - audio.TAIL
        if voice_end >= content_end:
            raise RenderError(
                f"voice.trim_end = {project.voice.trim_end:g} giây nằm sau hết file giọng"
            )
        voice_align = build / "voice_cut_48k.wav"
        key = cache.digest(
            "cut-48k", voice_wav, round(voice_end, 3), PIPELINE_VERSION, POSTV_VERSION
        )
        if not cache.is_fresh(voice_align, key):
            _postv_audio.trim_postv_voice_tail_48k(voice_wav, voice_align, voice_end)
            cache.mark(voice_align, key)
        prepped_total = media_duration(voice_align)

    # ---- 3. Căn chữ (10–25)
    rep.at(10, "Căn chữ")
    timing_path = build / "timing.json"
    key = cache.digest(
        "timing", voice_align, [t["disp"] for t in tokens], scene_of, project.settings.aligner,
        whisper_cfg.key_parts(), PIPELINE_VERSION,
    )  # fmt: skip
    if cache.is_fresh(timing_path, key):
        data = json.loads(timing_path.read_text(encoding="utf-8"))
        alignment = Alignment(
            [tuple(x) for x in data["times"]],
            data["aligner"], data["dropped"], data["warning"], data["info"],
        )  # fmt: skip
        rep.say(f"Mốc thời gian chữ: dùng bản đã có (aligner: {alignment.aligner})")
    else:
        alignment = run_alignment(
            tokens, scene_of, str(voice_align), prepped_total, project.settings.aligner,
            whisper_cfg, rep.say, lambda f: rep.tick(ALIGN_START + (ALIGN_END - ALIGN_START) * f),
        )  # fmt: skip
        timing_path.write_text(
            json.dumps(
                {
                    "aligner": alignment.aligner,
                    "dropped": alignment.dropped,
                    "warning": alignment.warning,
                    "info": alignment.info,
                    "times": alignment.times,
                }
            ),
            encoding="utf-8",
        )
        cache.mark(timing_path, key)
    times, aligner = alignment.times, alignment.aligner
    if alignment.warning:
        warn(alignment.warning)
    if aligner == "silence" and project.settings.aligner == "auto":
        reason = alignment.info.get("whisper_error", "Whisper không dùng được")
        warn(f"Whisper rơi về căn theo khoảng lặng ({reason}); phụ đề có thể kém chính xác")
    rep.say(f"Aligner đã dùng: {aligner}")
    total = media_duration(voice_align)
    rep.say(f"Phần có lời dài {total:.2f} giây")
    if total >= LONG_SECONDS:
        warn(f"Video dài {total:.0f} s, nên dưới {LONG_SECONDS:.0f} s (3 phút)")

    from hbt.postv.timeline import (
        pad_voice_wav_for_memes,
        plan_meme_cutin_and_card_starts,
    )
    from hbt.shared.media_library import extract_meme_audio

    resolved_memes, meme_durations = _resolve_segment_memes(segs, project, library_dir)

    if meme_durations:
        padded_wav = build / "voice_meme_padded.wav"
        voice_align, times, was_padded = pad_voice_wav_for_memes(
            voice_align, padded_wav, times, scene_of, n_scenes, meme_durations
        )
        if was_padded:
            total = media_duration(voice_align)
            rep.say(f"Đồng bộ {len(meme_durations)} meme thủ công: tự đệm khoảng lặng (+0.3s)")

    # ---- 3b. Che từ nhạy cảm (25)
    rep.at(25, "Che từ nhạy cảm")
    windows = censorfx.censor_windows(tokens, scene_of, times, matchers, total) if matchers else []
    masked = censorfx.masked_tokens(windows)
    voice_mix = voice_align
    sfx: list[tuple[Path, float, float]] = []
    if windows:
        voice_mix = build / "voice_censored.wav"
        key = cache.digest(
            "pv-mute", voice_align, [(round(w.start, 3), round(w.end, 3)) for w in windows],
            PIPELINE_VERSION, POSTV_VERSION,
        )  # fmt: skip
        if not cache.is_fresh(voice_mix, key):
            censorfx.mute_voice(voice_align, voice_mix, windows)
            cache.mark(voice_mix, key)
        sfx = censorfx.bleep_sfx(windows, build)
        rep.say(f"Che {len(windows)} khoảng: " + ", ".join(sorted({w.word for w in windows})))

    # ---- 4. Mốc đổi thẻ & Cửa sổ Meme Cut-in Pause độc lập (25)
    rep.at(25, "Mốc đổi thẻ")
    offsets = scene_offsets(times, scene_of, n_scenes)
    if n_scenes > 1 and not offsets_valid(offsets):
        raise RenderError("Mốc chuyển đoạn không hợp lệ: có đoạn quá ngắn so với lời đọc")
    first_start, last_end = [0.0] * n_scenes, [0.0] * n_scenes
    for si in range(n_scenes):
        idx = [i for i, s in enumerate(scene_of) if s == si]
        first_start[si], last_end[si] = times[idx[0]][0], times[idx[-1]][1]

    base_starts = cardfx.segment_starts(offsets, n_scenes, X)
    starts, meme_windows = plan_meme_cutin_and_card_starts(
        segs, offsets, first_start, last_end, base_starts, meme_durations, total
    )
    partial = (
        opts.preview_seconds if opts.preview_seconds and opts.preview_seconds < total else None
    )
    if partial:
        use_outro = False
        rep.say(f"Xem nhanh {partial:g} s đầu, không outro")
    spans = cardfx.plan_for_template(
        project.template, [cardfx.card_of(s) for s in segs], starts, total
    )
    if partial:
        spans = [s for s in spans if s.start < partial]

    # ---- 5. Nền (25–45)
    rep.at(25, "Nền")
    body_seconds = partial or total
    pieces = bgbuild.pick_pieces(
        chosen, library.root, body_seconds, project.background.seed, project.background.start_offset
    )
    if sum(e.duration for e in chosen) < body_seconds:
        warn("Nền ngắn hơn video nên phải nối lặp clip")
    aspect_mode = "fit"
    bg = build / f"bg_{q.width}_{q.fps}_{aspect_mode}.mp4"
    key = bgbuild.bg_key(
        pieces, q.width, q.height, q.fps, q.clip_preset, q.clip_crf, aspect_mode=aspect_mode
    )
    if cache.is_fresh(bg, key):
        rep.say("Nền: dùng bản đã có")
    else:
        bgbuild.build_background(
            pieces,
            q.width,
            q.height,
            q.fps,
            q.clip_preset,
            q.clip_crf,
            bg,
            aspect_mode=aspect_mode,
        )
        cache.mark(bg, key)
    rep.tick(45)

    # ---- 6. Thẻ (45–50)
    rep.at(45, "Thẻ")
    tpl = load_template(project.template)
    card_censor = matchers if censor_cfg.blur_card and matchers else None
    cards = []
    for k, span in enumerate(spans):
        timing = cardfx.card_timing(span, tpl, project.settings.card_animation, total)
        asset = cardfx.build_asset(
            project, span, tpl, card_censor, censor_cfg.text, project.settings.count_up,
            build / "cards", timing["bounce"], project_dir=project_dir,
        )  # fmt: skip
        concat = build / "cards" / f"c{k}.ffconcat"
        cardfx.write_card_concat(asset, timing["seconds"], concat)
        cards.append((concat, asset, span, timing))
        rep.tick(45 + 5 * (k + 1) / len(spans))
    rep.say(f"{len(cards)} thẻ")
    gc.collect()

    # ---- 6b. Memes (phông xanh & ảnh tĩnh/GIF) + SFX chuyển thẻ / nhấn mạnh
    meme_items: list[tuple[Path, float, float, str, float, bool]] = []
    for k, (m_file, _cutin_dur, ss_start, m_pos, needs_loop) in resolved_memes.items():
        win = meme_windows.get(k)
        if win is None:
            continue
        m_start, m_dur = win.start, win.duration
        if partial and m_start >= partial:
            continue
        meme_items.append((m_file, m_start, m_dur, m_pos, ss_start, needs_loop))

        if m_file.suffix.lower() in (MEME_IMAGE_EXTS | MEME_ANIM_IMAGE_EXTS):
            continue
        m_raw = build / "memes" / f"m_{k}_{m_file.stem}_raw.wav"
        if not (m_raw.is_file() and m_raw.stat().st_size > 1000):
            extract_meme_audio(m_file, m_raw, start_time=ss_start, max_duration=m_dur)
        if m_raw.is_file() and m_raw.stat().st_size > 1000:
            m_clean = build / "memes" / f"m_{k}_{m_file.stem}_{round(m_dur, 2):.2f}.wav"
            try:
                _postv_audio.prepare_sfx_clip(m_raw, m_clean, max_duration=m_dur, fade_out=0.12)
                sfx.append((m_clean, m_start, MEME_AUDIO_VOLUME))
            except Exception:
                sfx.append((m_raw, m_start, MEME_AUDIO_VOLUME))
    if meme_items:
        rep.say(f"{len(meme_items)} meme cut-in pause (không đè TTS)")

    # Quét SFX chuyển cảnh & nhấn mạnh từ library/sfx/
    trans_sfx, emph_sfx = _postv_audio.categorize_sfx_files(library_dir)
    sfx_dir = build / "sfx"
    sfx_limit = partial or total
    if trans_sfx and len(spans) > 1:
        added_trans = 0
        for idx_s, sp in enumerate(spans[1:], start=1):
            if sp.start >= sfx_limit - 0.2:
                continue
            src_sfx = trans_sfx[(idx_s - 1) % len(trans_sfx)]
            clip_wav = sfx_dir / f"tr_{src_sfx.stem}.wav"
            try:
                _postv_audio.prepare_sfx_clip(src_sfx, clip_wav, max_duration=0.65, fade_out=0.12)
                sfx.append((clip_wav, sp.start, 0.22))
                added_trans += 1
            except Exception:
                continue
        if added_trans:
            rep.say(f"Chèn {added_trans} SFX chuyển thẻ từ library/sfx/")

    if emph_sfx and len(spans) > 2:
        added_emph = 0
        cmt_by_id = {c.id: c for c in project.comments}
        for idx_s, sp in enumerate(spans):
            if added_emph >= 2:
                break
            if sp.kind != "comment" or sp.ref is None or sp.start >= sfx_limit - 0.5:
                continue
            # Tránh đè lên khoảng dừng có meme
            if any(w.start - 0.4 <= sp.start <= w.end + 0.4 for w in meme_windows.values()):
                continue
            cmt = cmt_by_id.get(sp.ref)
            if cmt is not None and ((cmt.likes or 0) >= 50 or idx_s % 4 == 2):
                src_e = emph_sfx[added_emph % len(emph_sfx)]
                clip_e = sfx_dir / f"em_{src_e.stem}.wav"
                try:
                    _postv_audio.prepare_sfx_clip(src_e, clip_e, max_duration=0.85, fade_out=0.15)
                    sfx.append((clip_e, sp.start + 0.05, 0.25))
                    added_emph += 1
                except Exception:
                    continue

    # ---- 7. Âm thanh (50–55)
    rep.at(50, "Âm thanh")
    music_start = 0.0
    music_start_source = None
    effective_music_src = music_src
    music_playlist_names: list[str] = []
    bgm_prenormed = False
    if music_src is not None:
        bgm_wav = build / "bgm_playlist.wav"
        avail_tracks = _postv_audio.list_available_bgm(library_dir)
        bgm_key = cache.digest(
            "pv-bgm-playlist-48k",
            [(str(t.path), t.path.stat().st_mtime) for t in avail_tracks],
            music_src.name,
            round(total, 3),
            POSTV_VERSION,
        )
        if avail_tracks and cache.is_fresh(bgm_wav, bgm_key):
            effective_music_src = bgm_wav
            music_start = 0.0
            music_start_source = "playlist"
            music_playlist_names = [t.path.name for t in avail_tracks]
            bgm_prenormed = True
            rep.say("Playlist BGM: dùng bản đã nối sẵn")
        else:
            playlist = _postv_audio.build_postv_bgm_playlist_wav(
                library_dir,
                music_src.name,
                total,
                bgm_wav,
                crossfade_s=2.0,
                workspace_dir=settings.workspace_dir,
                record_usage=not partial and not q.preview,
            )
            if playlist:
                cache.mark(bgm_wav, bgm_key)
                effective_music_src = bgm_wav
                music_start = 0.0
                music_start_source = "playlist"
                music_playlist_names = [p.name for p, _ in playlist]
                bgm_prenormed = True
                rep.say(f"Playlist BGM nối {len(playlist)} bài (acrossfade=2s)")
            else:
                if project.music.start is not None:
                    music_start, music_start_source = project.music.start, "manual"
                else:
                    music_start = audio.pick_music_start(music_src, total)
                    music_start_source = "auto"
                rep.say(f"Nhạc bắt đầu từ {music_start:.1f} s ({music_start_source})")
                if music_start + total > media_duration(music_src):
                    warn("Nhạc ngắn hơn video")
                local_bgm = build / "bgm_local_48k.wav"
                rendered_bgm = _postv_audio.render_smart_bgm_wav(
                    [music_src], total, local_bgm, start_sec=music_start
                )
                if rendered_bgm is not None and rendered_bgm.is_file():
                    effective_music_src = rendered_bgm
                    music_start = 0.0
                    bgm_prenormed = True
                    music_playlist_names = [music_src.name]

    punch_duck_windows = [(w.start, w.end) for w in meme_windows.values()] or None
    mix = build / "mix_48k.wav"
    key = cache.digest(
        "mix-48k", voice_mix, effective_music_src, music_start, round(total, 3),
        [(p.name, round(at, 3), vol) for p, at, vol in sfx],
        [(round(a, 3), round(b, 3)) for a, b in (punch_duck_windows or ())],
        PIPELINE_VERSION, POSTV_VERSION,
    )  # fmt: skip
    if not cache.is_fresh(mix, key):
        _postv_audio.mix_postv_audio_48k(
            voice_mix,
            effective_music_src,
            total,
            mix,
            sfx=sfx,
            punch_duck_windows=punch_duck_windows,
            bgm_prenorm_lufs=None if bgm_prenormed else -27.0,
        )
        cache.mark(mix, key)
    final_audio, out_total, outro_clip = mix, total, None
    if partial:
        out_total = partial
        final_audio = build / "preview_audio_48k.wav"
        _postv_audio.trim_postv_preview_audio_48k(mix, partial, final_audio)
    elif use_outro:
        outro_clip = postv_outro_clip(fps, brand_dir)
        if not outro_clip.is_file():
            raise RenderError(f"Thiếu clip outro: {outro_clip}")
        outro_voice = library_dir / "outro" / "voice.wav"
        if not outro_voice.is_file():
            warn(f"Không có {outro_voice}; outro chỉ có tiếng ting")
            outro_voice = None
        outro_audio = build / "outro_audio_48k.wav"
        key = cache.digest("outro-48k", outro_voice, PIPELINE_VERSION, POSTV_VERSION)
        if not cache.is_fresh(outro_audio, key):
            _postv_audio.build_outro_audio_48k(outro_voice, outro_audio, build)
            cache.mark(outro_audio, key)
        final_audio = build / "final_audio_48k.wav"
        out_total = _postv_audio.join_audio_48k(
            mix,
            outro_audio,
            final_audio,
            crossfade_s=0.0,
            normalize_lufs=(outro_voice is None),
        )

    # ---- 8. Phụ đề (55–60)
    rep.at(55, "Phụ đề")
    cap_style = captions.style_for(
        project.style.caption.preset, project.style.caption.highlight_color
    )
    phrases = (
        captions.build_phrases(tokens, times, scene_of, masked) if project.settings.captions else []
    )
    timeline = captions.render_states(
        phrases, cap_style, censor_cfg.text, build / "captions", out_total + 1.0
    )
    concat = build / "captions.ffconcat"
    write_ffconcat(timeline, concat)
    srt = None
    if phrases and not partial:
        srt = job_dir / "captions.srt"
        captions.write_srt(phrases, srt)
    rep.say(f"{len(phrases)} cụm phụ đề, {len(timeline)} trạng thái")

    # ---- 9. Ghép cuối (60–98)
    rep.at(60, "Ghép cuối")
    gc.collect()
    from hbt.app_settings import AppSettingsStore
    from hbt.shared.pipeline.watermark import render_watermark_png

    wm_cfg = AppSettingsStore(settings.workspace_dir, settings.default_fps).load().watermark
    if opts.watermark_enabled is not None:
        wm_cfg = wm_cfg.model_copy(update={"enabled": opts.watermark_enabled})
    wm_png: Path | None = None
    if wm_cfg.enabled:
        wm_png = build / f"watermark_{q.width}.png"
        render_watermark_png(
            wm_png,
            wm_cfg,
            width=q.width,
            height=q.height,
            brand_dir=brand_dir,
            assets_dir=assets_root,
        )

    video = job_dir / "video.mp4"
    compose_preset = POSTV_FINAL_PRESET if not q.preview else q.final_preset
    compose_crf = POSTV_FINAL_CRF if not q.preview else q.final_crf
    compose_postv(
        bg=bg, caption_concat=concat, caption_y=captions.band_y(cap_style), cards=cards, tpl=tpl,
        fps=q.fps, width=q.width, height=q.height, frames=int(round(body_seconds * q.fps)),
        outro_clip=outro_clip, audio_wav=final_audio, out_seconds=out_total,
        preset=compose_preset, crf=compose_crf, audio_bitrate=q.audio_bitrate, out=video,
        on_frac=lambda f: rep.tick(60 + 38 * f), memes=meme_items, watermark_png=wm_png,
        outro_cache_dir=build,
    )  # fmt: skip
    gc.collect()

    # ---- 10. Kiểm tra đầu ra (98–100)
    rep.at(98, "Kiểm tra đầu ra")
    info = probe(video)
    vs = next(s for s in info["streams"] if s["codec_type"] == "video")
    has_audio = any(s["codec_type"] == "audio" for s in info["streams"])
    duration = float(info["format"]["duration"])
    if (int(vs["width"]), int(vs["height"])) != (q.width, q.height):
        raise RenderError(f"Kích thước đầu ra sai: {vs['width']}x{vs['height']}")
    if vs["r_frame_rate"] != f"{q.fps}/1":
        raise RenderError(f"fps đầu ra sai: {vs['r_frame_rate']} (cần {q.fps})")
    if not has_audio:
        raise RenderError("Video đầu ra không có tiếng")
    if abs(duration - out_total) > 0.25:
        raise RenderError(f"Độ dài đầu ra {duration:.2f} s lệch dự kiến {out_total:.2f} s")
    lufs = None
    if not partial:
        lufs_stats = measure_loudness_lufs(video)
        lufs = float(lufs_stats["input_i"]) if lufs_stats else measure_lufs(video)
        if not -15.0 <= lufs <= -13.0:
            warn(f"Độ lớn tổng {lufs:.1f} LUFS nằm ngoài khoảng −15…−13")

    kit = publish.build_postv_publish_kit(
        project,
        use_llm=(not q.preview and not partial),
        timeout=15.0,
    )
    thumb_lines = project.thumbnail.lines if project.thumbnail else None
    publish_path, _ = publish.write_postv_publish_kit(
        job_dir,
        project,
        kit,
        chosen,
        thumbnail_lines=thumb_lines,
    )

    cover = youtube_cover = None
    active_preset = normalize_thumbnail_preset(
        thumbnail_preset or read_postv_thumbnail_preset(project_dir)
    )
    if thumbnail_preset is not None:
        write_postv_thumbnail_preset(project_dir, active_preset)
    if not q.preview and not partial:
        try:
            cover, youtube_cover = _make_covers_pro(
                project,
                project_dir,
                build,
                bg,
                total,
                brand_dir,
                job_dir,
                hook_text=kit.thumbnail_hook,
                preset=active_preset,
            )
            rep.say(f"Ảnh bìa ({active_preset}): {cover.name}, {youtube_cover.name}")
        except RenderCancelled:
            raise
        except Exception as e:  # noqa: BLE001 — lỗi vẽ bìa không làm hỏng video
            warn(f"Không vẽ được ảnh bìa: {e}")

    meta = {
        "kind": "postv",
        "slug": project.slug,
        "title": project.title,
        "job_id": job_id,
        "preview": q.preview,
        "fps": q.fps,
        "width": q.width,
        "height": q.height,
        "duration": round(duration, 3),
        "lufs": round(lufs, 2) if lufs is not None else None,
        "aligner": aligner,
        "aligner_info": alignment.info,
        "trimmed_tail": None,
        "trimmed_tail_seconds": None,
        "music_start": round(music_start, 3) if music_src is not None else None,
        "music_start_source": music_start_source,
        "music_playlist": music_playlist_names,
        "preview_seconds": partial,
        "thumbnail_preset": active_preset,
        "cover_9x16": cover.name if cover else None,
        "youtube_3x2": youtube_cover.name if youtube_cover else None,
        "publish_kit": kit.to_dict(),
        "music_sha256": cache.sha256_file(music_src) if music_src is not None else None,
        "background_ids": sorted({p.clip_id for p in pieces}),
        "censored_words": len(windows),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (job_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    ws_dir = getattr(settings, "workspace_dir", None)
    if not partial and ws_dir is not None:
        try:
            ws_resolved = Path(ws_dir).resolve()
            if project_dir.is_relative_to(ws_resolved):
                upsert_render(
                    render_id=f"postv:{project.slug}:{job_dir.name}:{video.name}",
                    slug=project.slug,
                    title=project.title or project.slug,
                    engine="postv",
                    file_path=video,
                    cover_path=cover or "",
                    duration_sec=round(duration, 3),
                    source_credit=publish_path.read_text(encoding="utf-8", errors="ignore").strip(),
                    db_path=ws_resolved / "studio.db",
                    base_dir=ws_resolved.parent,
                )
        except Exception as e:  # noqa: BLE001
            warn(f"Không đồng bộ được studio.db: {e}")

    rep.at(100, "Xong")
    rep.say(
        f"Xong: {video} — {duration:.2f} s, {q.fps} fps, "
        f"{f'{lufs:.1f} LUFS, ' if lufs is not None else ''}"
        f"{video.stat().st_size / 1e6:.1f} MB, aligner {aligner}"
    )
    gc.collect()
    return RenderResult(
        job_dir=job_dir, video=video, srt=srt, publish=publish_path, log=job_dir / "log.txt",
        fps=q.fps, width=q.width, height=q.height, duration=duration, lufs=lufs,
        aligner=aligner, aligner_info=alignment.info, seconds=time.time() - t_start,
        warnings=warnings, preview_seconds=partial, cover=cover, youtube_cover=youtube_cover,
    )  # fmt: skip


def read_postv_thumbnail_preset(project_dir: Path) -> ThumbnailPreset:
    p = Path(project_dir) / "build" / "postv_thumbnail_preset.txt"
    if p.is_file():
        return normalize_thumbnail_preset(p.read_text(encoding="utf-8").strip())
    return DEFAULT_THUMBNAIL_PRESET


def write_postv_thumbnail_preset(project_dir: Path, preset: str | None) -> ThumbnailPreset:
    chosen = normalize_thumbnail_preset(preset)
    if preset is not None:
        p = Path(project_dir) / "build" / "postv_thumbnail_preset.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(chosen, encoding="utf-8")
    return chosen


def _extract_cover_frame(src_media: Path, out_png: Path, timestamp_s: float) -> Path:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-ss",
            f"{max(0.0, float(timestamp_s)):.2f}",
            "-i",
            str(src_media),
            "-frames:v",
            "1",
            str(out_png),
        ],
        timeout=30.0,
    )
    return out_png


def resolve_postv_thumbnail_sources(
    project: PostvProject,
    project_dir: Path,
    build: Path,
    bg: Path | None,
    total: float,
) -> tuple[Path, Path | None]:
    """Chọn ảnh chính (ưu tiên ảnh bìa tải lên -> media bài gốc -> media bình luận -> nền)
    và ảnh phụ cho preset `split_contrast`."""
    candidates: list[Path] = []
    if project.thumbnail and project.thumbnail.image:
        custom = project_dir / project.thumbnail.image
        if custom.is_file():
            candidates.append(custom)
        else:
            raise FileNotFoundError(f"Thiếu ảnh bìa {project.thumbnail.image}")

    raw_media: list[str] = list(project.post.media or [])
    for c in project.comments:
        raw_media.extend(c.media or [])

    for idx_m, rel_m in enumerate(raw_media):
        mp = project_dir / rel_m if not Path(rel_m).is_absolute() else Path(rel_m)
        if not mp.is_file():
            continue
        ext = mp.suffix.lower()
        if ext in MEME_IMAGE_EXTS:
            candidates.append(mp)
        elif ext in (MEME_ANIM_IMAGE_EXTS | MEME_WEBP_EXTS):
            conv_m, kind_m = _prepare_ffmpeg_image_or_anim_input(mp, build / "cover_conv")
            if kind_m == "static_image" and conv_m.is_file():
                candidates.append(conv_m)
            else:
                try:
                    candidates.append(
                        _extract_cover_frame(conv_m, build / f"cover_media_{idx_m}.png", 0.1)
                    )
                except FFmpegError:
                    pass
        else:
            try:
                candidates.append(_extract_cover_frame(mp, build / f"cover_media_{idx_m}.png", 0.5))
            except FFmpegError:
                pass
        if len(candidates) >= 2:
            break

    bg_frame: Path | None = None
    if bg is not None and bg.is_file():
        bg_frame_path = build / "cover_frame.png"
        try:
            bg_frame = _extract_cover_frame(bg, bg_frame_path, min(3.0, max(0.1, total / 2)))
        except FFmpegError as e:
            if not candidates:
                raise FileNotFoundError(f"Không trích được khung nền: {e}") from e

    if not candidates:
        if bg_frame is not None:
            candidates.append(bg_frame)
        else:
            from PIL import Image

            fallback_bg = build / "cover_fallback.png"
            fallback_bg.parent.mkdir(parents=True, exist_ok=True)
            im = Image.new("RGB", (1080, 1920), (24, 30, 42))
            try:
                im.save(fallback_bg, format="PNG")
            finally:
                im.close()
            candidates.append(fallback_bg)

    primary = candidates[0]
    secondary = next(
        (c for c in candidates[1:] if c.resolve() != primary.resolve()),
        bg_frame if (bg_frame is not None and bg_frame.resolve() != primary.resolve()) else None,
    )
    return primary, secondary


def _make_covers_pro(
    project: PostvProject,
    project_dir: Path,
    build: Path,
    bg: Path | None,
    total: float,
    brand_dir: Path,
    out_dir: Path,
    *,
    hook_text: str = "",
    preset: ThumbnailPreset = DEFAULT_THUMBNAIL_PRESET,
) -> tuple[Path, Path]:
    """Sinh cặp bìa High-CTR `cover_9x16.jpg` + `youtube_3x2.jpg` qua `shared/thumbnail_pro.py`."""
    primary_img, secondary_img = resolve_postv_thumbnail_sources(
        project, project_dir, build, bg, total
    )
    custom_lines = (
        " ".join(project.thumbnail.lines).strip()
        if project.thumbnail and project.thumbnail.lines
        else ""
    )
    effective_hook = custom_lines or hook_text or project.hook.text or project.title
    series_label = (
        (project.thumbnail.series if project.thumbnail else "") or project.series or "Hay Biết Tuốt"
    )
    res = generate_thumbnail_pro(
        primary_img,
        out_dir,
        hook_text=effective_hook,
        preset=preset,
        series=series_label,
        secondary_image=secondary_img,
        brand_dir=brand_dir,
    )
    return res.cover_9x16, res.youtube_3x2


__all__ = [
    "POSTV_VERSION",
    "compose_postv",
    "load_postv",
    "postv_outro_clip",
    "read_postv_thumbnail_preset",
    "render_postv",
    "resolve_postv_thumbnail_sources",
    "voiced_tokens",
    "write_postv_thumbnail_preset",
]
