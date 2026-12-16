"""Kiểm chứng thực tế PostV Wave 2 (Artifact Gate — cấm mock):
1. Dự án PostV thật (`video-threads` clone: 1 ảnh trọng tâm + bình luận + meme động/phông xanh + BGM + Outro 4s):
   - Đo ProcessTreeProfiler: peak_rss <= 700 MB, peak_cpu <= 40%
   - ffprobe: 1080x1920 @ 60/1, yuv420p, aac 48000 Hz, av_drift_ms <= 30ms
   - Loudness: -14.0 ± 0.5 LUFS
   - Outro không đen ở frame đầu `CUT -> OUTRO` (`mean_rgb[0] > 100`)
   - Meme hiển thị thật trong khung
   - Publish Kit Pro (`publish_kit.json`, `publish.txt`) + Thumbnail Pro (`cover_9x16.jpg`, `youtube_3x2.jpg`)
   - Xuất lưới 16 khung `postv_wave2_contact_sheet.png` & lưới 3 bìa `postv_wave2_thumb_check.png`
2. Dự án Video Card-Hole (`p3_2_video_sample`, `fps=60`, `outro=True`):
   - `video_hole_diff > 0.5`, bo góc 16px sạch (`min(corner_px) >= 220`), `peak_rss <= 700 MB`, `peak_cpu <= 40%`
3. Lưu bảng so sánh Trước (`perf_postv_before.json`) vs Sau (`perf_postv_wave2.json`).
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for p in (str(BACKEND_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from hbt.config import BRAND_DIR
from hbt.pipeline.ffutil import ffmpeg_exe, measure_lufs, probe
from hbt.pipeline.render import RenderOptions
from hbt.postv.card import load_template, render_project_card_with_media
from hbt.postv.publish import build_postv_publish_kit
from hbt.postv.render import load_postv, render_postv, resolve_postv_thumbnail_sources
from hbt.shared.audio_mix import measure_loudness_lufs
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    ProcessTreeProfiler,
    extract_frame_rgb,
    run_ffmpeg_low_prio,
)
from hbt.shared.thumbnail_pro import build_presets_comparison_grid

RSS_CEILING_MB = 700.0
CPU_CEILING_PCT = 40.0
AV_DRIFT_CEILING_MS = 30.0


def _write_speech_wav(path: Path, parts: list[tuple[str, float]], sr: int = 24000) -> None:
    chunks: list[np.ndarray] = []
    for kind, dur in parts:
        n = max(1, round(sr * dur))
        if kind == "tone":
            t = np.arange(n, dtype=np.float32) / sr
            sig = 0.35 * np.sin(2.0 * np.pi * 240.0 * t)
            chunks.append((sig * 32767).astype(np.int16))
        else:
            chunks.append(np.zeros(n, dtype=np.int16))
    pcm = np.concatenate(chunks)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def _make_sample_post_video(out_mp4: Path, seconds: float = 4.0) -> None:
    """Tạo clip mẫu 640×400 @ 30fps có chuyển động rõ rệt qua từng khung hình."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=640x400:r=30:d={seconds:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
            out_mp4,
        ]
    )


def _extract_frame(video: Path, t_sec: float) -> Image.Image:
    raw = subprocess.run(
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, t_sec):.3f}",
            "-i",
            str(video),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    return Image.frombytes("RGB", (1080, 1920), raw)


def _probe_metrics(video_mp4: Path) -> dict[str, Any]:
    info = probe(video_mp4)
    streams = info.get("streams") or []
    vs = next(s for s in streams if s.get("codec_type") == "video")
    aus = next(s for s in streams if s.get("codec_type") == "audio")
    fmt_dur = float((info.get("format") or {}).get("duration") or 0.0)
    v_dur = float(vs.get("duration") or fmt_dur)
    a_dur = float(aus.get("duration") or fmt_dur)
    num, den = (int(x) for x in str(vs["r_frame_rate"]).split("/"))
    return {
        "width": int(vs["width"]),
        "height": int(vs["height"]),
        "r_frame_rate": str(vs["r_frame_rate"]),
        "fps": round(num / max(den, 1), 2),
        "pix_fmt": str(vs["pix_fmt"]),
        "video_codec": str(vs["codec_name"]),
        "audio_codec": str(aus["codec_name"]),
        "sample_rate": int(aus["sample_rate"]),
        "video_duration_s": round(v_dur, 4),
        "audio_duration_s": round(a_dur, 4),
        "duration": round(fmt_dur, 4),
        "av_drift_ms": round(abs(v_dur - a_dur) * 1000.0, 2),
    }


def _run_with_profiler(
    project_dir: Path,
    opts: RenderOptions,
    *,
    thumbnail_preset: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    profiler = ProcessTreeProfiler(os.getpid())
    phase_lock = threading.Lock()
    current_phase = "init"
    phase_t0 = time.perf_counter()
    phases: dict[str, dict[str, Any]] = {}
    stop_ev = threading.Event()

    def _record(step_name: str, rss: float, cpu: float) -> None:
        st = phases.setdefault(
            step_name,
            {"wall_s": 0.0, "peak_cpu_pct": 0.0, "peak_rss_mb": 0.0, "samples": 0},
        )
        st["peak_cpu_pct"] = round(max(float(st["peak_cpu_pct"]), cpu), 2)
        st["peak_rss_mb"] = round(max(float(st["peak_rss_mb"]), rss), 2)
        st["samples"] += 1

    def _on_progress(_pct: float, step: str, _msg: str) -> None:
        nonlocal current_phase, phase_t0
        rss, cpu = profiler.sample()
        now = time.perf_counter()
        with phase_lock:
            if step != current_phase:
                prev = phases.setdefault(
                    current_phase,
                    {"wall_s": 0.0, "peak_cpu_pct": 0.0, "peak_rss_mb": 0.0, "samples": 0},
                )
                prev["wall_s"] = round(float(prev["wall_s"]) + (now - phase_t0), 3)
                current_phase = step
                phase_t0 = now
            _record(current_phase, rss, cpu)

    def _sampler() -> None:
        while not stop_ev.is_set():
            rss, cpu = profiler.sample()
            with phase_lock:
                _record(current_phase, rss, cpu)
            stop_ev.wait(0.2)

    t = threading.Thread(target=_sampler, daemon=True)
    t.start()
    t0 = time.perf_counter()
    try:
        res = render_postv(
            project_dir,
            opts,
            progress=_on_progress,
            thumbnail_preset=thumbnail_preset,
        )
    finally:
        stop_ev.set()
        t.join(timeout=2.0)
        now = time.perf_counter()
        with phase_lock:
            prev = phases.setdefault(
                current_phase,
                {"wall_s": 0.0, "peak_cpu_pct": 0.0, "peak_rss_mb": 0.0, "samples": 0},
            )
            prev["wall_s"] = round(float(prev["wall_s"]) + (now - phase_t0), 3)

    perf = {
        "wall_clock_sec": round(time.perf_counter() - t0, 2),
        "peak_rss_mb": round(profiler.peak_rss_mb, 2),
        "peak_cpu_pct": round(profiler.peak_cpu_pct, 2),
        "compose_peak_rss_mb": phases.get("Ghép cuối", {}).get("peak_rss_mb"),
        "compose_peak_cpu_pct": phases.get("Ghép cuối", {}).get("peak_cpu_pct"),
        "phases": phases,
    }
    return res, perf


def _clone_real_postv_project(checks_dir: Path) -> Path:
    src_dir = REPO_ROOT / "workspace" / "projects" / "video-threads"
    work_dir = checks_dir / "wave2_real_postv"
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        if item.name in ("build", "renders", "backups"):
            continue
        dst = work_dir / item.name
        if item.is_dir():
            shutil.copytree(item, dst)
        else:
            shutil.copy2(item, dst)

    pj_path = work_dir / "project.json"
    pj = json.loads(pj_path.read_text(encoding="utf-8"))
    pj["settings"]["fps"] = 60
    pj["settings"]["outro"] = True
    pj["settings"]["aligner"] = "silence"
    if not pj.get("music"):
        music_dir = REPO_ROOT / "library" / "music"
        mfile = next(
            (
                p.name
                for p in sorted(music_dir.iterdir())
                if p.is_file() and p.suffix.lower() in (".mp3", ".wav", ".m4a")
            ),
            None,
        )
        if mfile:
            pj["music"] = {"file": mfile, "credit": mfile}
    pj_path.write_text(json.dumps(pj, ensure_ascii=False, indent=2), encoding="utf-8")
    return work_dir


def _build_wave2_contact_sheet(
    video_mp4: Path,
    card_times: list[float],
    meme_windows: list[tuple[float, float]],
    body_end_s: float,
    total_dur_s: float,
    out_png: Path,
) -> Path:
    specs: list[tuple[float, str]] = []
    if card_times:
        specs.append((max(0.25, card_times[0] + 0.45), "HERO CARD"))
    for idx, ct in enumerate(card_times[1:6], start=2):
        specs.append((min(body_end_s - 0.1, ct + 0.35), f"CARD {idx}"))
    for idx, (ms, md) in enumerate(meme_windows[:2], start=1):
        specs.append((max(0.1, ms - 0.25), f"PRE-MEME {idx}"))
        specs.append((ms + min(0.8, md * 0.45), f"MEME {idx} ACTIVE"))
    specs.extend(
        [
            (max(0.05, body_end_s - 0.10), "BODY END -0.1s"),
            (min(total_dur_s - 0.05, body_end_s + 0.02), "CUT -> OUTRO"),
            (min(total_dur_s - 0.05, body_end_s + 0.15), "OUTRO +0.15s"),
            (min(total_dur_s - 0.05, body_end_s + 2.00), "OUTRO +2.0s"),
        ]
    )
    while len(specs) < 16:
        idx = len(specs)
        t_s = min(max(0.2, body_end_s - 0.2), (idx + 0.5) * body_end_s / 16.0)
        specs.append((t_s, f"SAMPLE {idx + 1}"))
    specs = specs[:16]

    tw, th = 270, 480
    sheet = Image.new("RGB", (tw * 4, th * 4), (11, 13, 18))
    draw = ImageDraw.Draw(sheet)
    for idx, (t_s, label) in enumerate(specs):
        col, row = idx % 4, idx // 4
        x0, y0 = col * tw, row * th
        arr = extract_frame_rgb(
            video_mp4, t_s, width=tw, height=th, scale_mode="crop", flags="bilinear"
        )
        if arr is not None:
            tile = Image.fromarray(arr, mode="RGB")
            try:
                sheet.paste(tile, (x0, y0))
            finally:
                tile.close()
        draw.rectangle((x0, y0, x0 + tw - 1, y0 + 24), fill=(11, 13, 18))
        draw.rectangle((x0, y0, x0 + tw - 1, y0 + th - 1), outline=(70, 80, 95), width=1)
        draw.text((x0 + 8, y0 + 6), f"t={t_s:.2f}s | {label}", fill=(250, 204, 21))

    out_png.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_png, format="PNG")
    sheet.close()
    return out_png


def _run_real_postv_case(checks_dir: Path) -> dict[str, Any]:
    work_dir = _clone_real_postv_project(checks_dir)
    opts = RenderOptions(
        preview=False,
        fps=60,
        outro=True,
        library_dir=REPO_ROOT / "library",
        brand_dir=BRAND_DIR,
        job_id="wave2-real-postv",
        watermark_enabled=True,
    )
    res, perf = _run_with_profiler(work_dir, opts, thumbnail_preset="red_spotlight")

    video = res.video
    ff = _probe_metrics(video)
    assert (ff["width"], ff["height"]) == (1080, 1920), ff
    assert ff["r_frame_rate"] == "60/1", ff
    assert ff["pix_fmt"] == "yuv420p", ff
    assert ff["audio_codec"] == "aac", ff
    assert ff["sample_rate"] == 48000, ff
    assert ff["av_drift_ms"] <= AV_DRIFT_CEILING_MS, ff

    lufs_info = measure_loudness_lufs(video)
    lufs_val = round(float(lufs_info["input_i"]) if lufs_info else measure_lufs(video), 2)
    assert -14.5 <= lufs_val <= -13.5, f"LUFS ngoài -14.0 ± 0.5: {lufs_val}"

    assert perf["peak_rss_mb"] <= RSS_CEILING_MB, f"Peak RSS vượt 700 MB: {perf['peak_rss_mb']}"
    assert perf["peak_cpu_pct"] <= CPU_CEILING_PCT, f"Peak CPU vượt 40%: {perf['peak_cpu_pct']}"
    if perf["compose_peak_rss_mb"] is not None:
        assert perf["compose_peak_rss_mb"] <= RSS_CEILING_MB, perf

    # Xác minh frame đầu outro không đen
    body_end_s = max(0.5, ff["duration"] - 4.0)
    outro_arr = extract_frame_rgb(
        video, body_end_s + 0.02, width=270, height=480, scale_mode="crop", flags="bilinear"
    )
    assert outro_arr is not None
    outro_rgb = [round(float(outro_arr[:, :, c].mean()), 2) for c in range(3)]
    assert outro_rgb[0] > 100.0, f"Outro frame đầu bị đen/tối: {outro_rgb}"

    # Trích mốc thẻ & meme từ compose.txt để kiểm tra meme xuất hiện thật
    compose_txt = (res.job_dir / "compose.txt").read_text(encoding="utf-8")
    card_times: list[float] = []
    for m in re.finditer(r"# chunk \d+/\d+ \[([0-9.]+)s\.\.", compose_txt):
        val = float(m.group(1))
        if not card_times or val - card_times[-1] > 0.8:
            card_times.append(val)

    meme_windows: list[tuple[float, float]] = []
    for ch_blk in compose_txt.split("# chunk ")[1:]:
        m_t = re.match(r"\d+/\d+ \[([0-9.]+)s\.\.", ch_blk)
        if not m_t:
            continue
        ch_start = float(m_t.group(1))
        for bet in re.finditer(r"between\(t,([0-9.]+),([0-9.]+)\)", ch_blk):
            a, b = float(bet.group(1)), float(bet.group(2))
            meme_windows.append((round(ch_start + a, 3), round(b - a, 3)))

    meme_diff = 0.0
    if meme_windows:
        ms, md = meme_windows[0]
        fr_pre = _extract_frame(video, max(0.05, ms - 0.3))
        fr_act = _extract_frame(video, ms + min(0.6, md * 0.45))
        # Vùng góc dưới-phải / giữa-dưới (nơi hiển thị meme bottom_right/bottom_center/center)
        box = (180, 700, 1050, 1720)
        meme_diff = round(
            float(
                np.abs(
                    np.asarray(fr_act.crop(box), dtype=np.float32)
                    - np.asarray(fr_pre.crop(box), dtype=np.float32)
                ).mean()
            ),
            3,
        )
        assert meme_diff > 5.0, f"Meme không xuất hiện rõ trong khung: diff={meme_diff}"

    # Kiểm tra Publish Kit Pro + Thumbnail Pro + meta.json
    cover_9x16 = res.job_dir / "cover_9x16.jpg"
    youtube_3x2 = res.job_dir / "youtube_3x2.jpg"
    pub_kit_json = res.job_dir / "publish_kit.json"
    pub_txt = res.job_dir / "publish.txt"
    meta_json = res.job_dir / "meta.json"
    for req_p in (cover_9x16, youtube_3x2, pub_kit_json, pub_txt, meta_json):
        assert req_p.is_file(), f"Thiếu artifact Wave 2: {req_p}"
    with Image.open(cover_9x16) as c9:
        assert c9.size == (1080, 1920)
    with Image.open(youtube_3x2) as y3:
        assert y3.size == (1080, 720)
    kit_obj = json.loads(pub_kit_json.read_text(encoding="utf-8"))
    assert len(kit_obj.get("titles") or []) == 3
    meta_obj = json.loads(meta_json.read_text(encoding="utf-8"))
    assert meta_obj.get("cover_9x16") == "cover_9x16.jpg"
    assert meta_obj.get("youtube_3x2") == "youtube_3x2.jpg"
    assert meta_obj.get("lufs") is not None and meta_obj.get("aligner")

    contact_png = checks_dir / "postv_wave2_contact_sheet.png"
    _build_wave2_contact_sheet(
        video, card_times, meme_windows, body_end_s, ff["duration"], contact_png
    )

    proj_obj = load_postv(work_dir)
    primary_img, secondary_img = resolve_postv_thumbnail_sources(
        proj_obj, work_dir, work_dir / "build", None, ff["duration"]
    )
    kit_for_grid = build_postv_publish_kit(proj_obj, use_llm=False)
    thumb_grid_png = checks_dir / "postv_wave2_thumb_check.png"
    build_presets_comparison_grid(
        primary_img,
        thumb_grid_png,
        hook_text=kit_obj.get("thumbnail_hook") or kit_for_grid.thumbnail_hook,
        series=proj_obj.series or "Hay Biết Tuốt",
        secondary_image=secondary_img,
        brand_dir=BRAND_DIR,
        banner_title="POSTV — THUMBNAIL HIGH-CTR PRESETS (9:16 + 3:2)",
    )

    return {
        "video": str(video),
        "contact_sheet": str(contact_png),
        "thumb_grid": str(thumb_grid_png),
        "cover_9x16": str(cover_9x16),
        "youtube_3x2": str(youtube_3x2),
        "publish_kit_json": str(pub_kit_json),
        "ffprobe": ff,
        "lufs": lufs_val,
        "outro_first_frame_rgb": outro_rgb,
        "meme_diff": meme_diff,
        "perf": {k: v for k, v in perf.items() if k != "phases"},
        "phases": perf["phases"],
    }


def _prepare_video_hole_sample(sample_dir: Path) -> None:
    if sample_dir.exists():
        shutil.rmtree(sample_dir)
    media_dir = sample_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    _make_sample_post_video(media_dir / "post_clip.mp4", seconds=4.5)
    _write_speech_wav(
        sample_dir / "voice.wav",
        [
            ("gap", 0.3),
            ("tone", 1.0),
            ("gap", 0.7),
            ("tone", 2.8),
            ("gap", 0.7),
            ("tone", 1.3),
            ("gap", 0.7),
            ("tone", 1.0),
            ("gap", 0.4),
        ],
    )
    memes_dir = REPO_ROOT / "library" / "memes"
    meme_file = next((p.name for p in sorted(memes_dir.glob("*.mp4")) if p.is_file()), None)
    bg_dir = REPO_ROOT / "library" / "backgrounds"
    bg_clips = sorted(p.stem for p in bg_dir.glob("*.mp4"))
    bg_id = "minecraft10-1080p60" if "minecraft10-1080p60" in bg_clips else bg_clips[0]
    project: dict[str, Any] = {
        "version": 1,
        "kind": "postv",
        "slug": "p3-2-video-gate",
        "title": "Kiem tra Video Card Hole Wave 2",
        "series": "PostV",
        "source": {"url": "https://www.threads.net/@demo/post/W2VIDEO", "note": ""},
        "post": {
            "handle": "tacgia_video",
            "age": "1 giờ",
            "text": "Đoạn clip thực tế phát mượt bên trong khung thẻ bo góc 16px.",
            "likes": 18500,
            "replies": 412,
            "shares": 290,
            "media": ["media/post_clip.mp4"],
        },
        "comments": [
            {
                "id": "c1",
                "handle": "binhluan_hay",
                "age": "40 phút",
                "text": "Video trong thẻ chạy mượt quá trời luôn!",
                "likes": 620,
            }
        ],
        "segments": [
            {"role": "hook", "voice": "Clip trong thẻ chạy thật."},
            {"role": "post", "voice": "Đoạn clip thực tế phát mượt bên trong khung thẻ bo góc."},
            {
                "role": "comment",
                "ref": "c1",
                "voice": "Video trong thẻ chạy mượt quá trời.",
                **({"meme_id": meme_file, "meme_pos": "bottom_right"} if meme_file else {}),
            },
            {"role": "commentary", "voice": "Không còn khoảng lặng chết."},
        ],
        "hook": {"text": "Clip chạy trong thẻ", "accent": "chạy trong thẻ"},
        "background": {"mode": "manual", "clip_ids": [bg_id], "seed": 1},
        "voice": {"engine": "file", "file": "voice.wav"},
        "settings": {"fps": 60, "aligner": "silence", "outro": True, "captions": True},
    }
    (sample_dir / "project.json").write_text(
        json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _run_video_hole_case(checks_dir: Path) -> dict[str, Any]:
    sample_dir = checks_dir / "p3_2_video_sample"
    _prepare_video_hole_sample(sample_dir)
    opts = RenderOptions(
        preview=False,
        fps=60,
        library_dir=REPO_ROOT / "library",
        brand_dir=BRAND_DIR,
        job_id="wave2-video-hole",
        watermark_enabled=False,
        outro=True,
    )
    res, perf = _run_with_profiler(sample_dir, opts)
    video = res.video
    ff = _probe_metrics(video)
    assert (ff["width"], ff["height"]) == (1080, 1920), ff
    assert ff["r_frame_rate"] == "60/1", ff
    assert ff["pix_fmt"] == "yuv420p", ff
    assert ff["sample_rate"] == 48000, ff
    assert ff["av_drift_ms"] <= AV_DRIFT_CEILING_MS, ff
    assert perf["peak_rss_mb"] <= RSS_CEILING_MB, perf
    assert perf["peak_cpu_pct"] <= CPU_CEILING_PCT, perf

    proj = load_postv(sample_dir)
    card_img, hole = render_project_card_with_media(
        proj, "post", None, load_template(proj.template), None, "blur", project_dir=sample_dir
    )
    card_img.close()
    assert hole is not None

    compose_txt = (res.job_dir / "compose.txt").read_text(encoding="utf-8")
    m_post = re.search(r"setpts=PTS-STARTPTS\+([0-9.]+)/TB\[c1\]", compose_txt)
    post_start = 1.85
    for ch_blk in compose_txt.split("# chunk ")[1:]:
        if "[c1]" in ch_blk:
            mc = re.match(r"\d+/\d+ \[([0-9.]+)s\.\.", ch_blk)
            if mc:
                post_start = float(mc.group(1))
                break
    if m_post and post_start == 1.85:
        post_start = max(post_start, float(m_post.group(1)))

    timestamps = [round(post_start + 0.45 + 0.30 * i, 3) for i in range(6)]
    frames = [_extract_frame(video, t) for t in timestamps]
    inset = 18
    x0, y0, x1, y1 = hole.x + inset, hole.y + inset, hole.x + hole.w - inset, hole.y + hole.h - inset
    diffs = [
        float(
            np.abs(
                np.asarray(a.crop((x0, y0, x1, y1)), dtype=np.float32)
                - np.asarray(b.crop((x0, y0, x1, y1)), dtype=np.float32)
            ).mean()
        )
        for a, b in itertools.pairwise(frames)
    ]
    video_hole_diff = round(float(np.mean(diffs)), 3)
    corner_px = frames[2].getpixel((hole.x + 1, hole.y + 1))
    assert min(corner_px) >= 220, f"Góc bo 16px bị tràn: {corner_px}"
    assert video_hole_diff > 0.5, f"Video trong thẻ không chuyển động: diff={video_hole_diff}"

    # Lưới 6 khung kiểm card-hole
    tw, th = 360, 640
    pad = 20
    header_h = 110
    sheet = Image.new("RGB", (pad * 4 + tw * 3, header_h + pad * 2 + th * 2 + 70), (18, 22, 30))
    sd = ImageDraw.Draw(sheet)
    font_path = REPO_ROOT / "backend" / "hbt" / "fonts" / "BeVietnamPro-Bold.ttf"
    f_title = ImageFont.truetype(str(font_path), 24)
    f_sub = ImageFont.truetype(str(font_path), 17)
    sd.text((pad, 18), "HBT PostV Wave 2 — Card-Hole 16px & Chunked RAM Gate", font=f_title, fill=(245, 248, 255))
    sd.text(
        (pad, 56),
        f"1080x1920 @ 60fps | hole_diff={video_hole_diff} | peak_rss={perf['peak_rss_mb']}MB | peak_cpu={perf['peak_cpu_pct']}%",
        font=f_sub,
        fill=(110, 230, 170),
    )
    for idx, (t_sec, fr) in enumerate(zip(timestamps, frames, strict=True)):
        row, col = divmod(idx, 3)
        px, py = pad + col * (tw + pad), header_h + row * (th + 46)
        sheet.paste(fr.resize((tw, th), Image.LANCZOS), (px, py))
        sd.rectangle((px - 1, py - 1, px + tw, py + th), outline=(70, 90, 120), width=2)
        sd.text((px, py + th + 10), f"#{idx + 1} t={t_sec:.2f}s", font=f_sub, fill=(235, 240, 250))
    check_png = checks_dir / "postv_video_card_check.png"
    sheet.save(check_png)
    sheet.close()

    return {
        "video": str(video),
        "check_png": str(check_png),
        "ffprobe": ff,
        "video_hole_diff": video_hole_diff,
        "corner_px": list(corner_px),
        "perf": {k: v for k, v in perf.items() if k != "phases"},
    }


def run_smoke() -> dict[str, Any]:
    checks_dir = REPO_ROOT / "workspace" / "postv" / "_checks"
    checks_dir.mkdir(parents=True, exist_ok=True)

    real_res = _run_real_postv_case(checks_dir)
    hole_res = _run_video_hole_case(checks_dir)

    before_path = checks_dir / "perf_postv_before.json"
    before_obj = (
        json.loads(before_path.read_text(encoding="utf-8")) if before_path.is_file() else {}
    )
    comparison = {
        "before_peak_rss_mb": before_obj.get("peak_rss_mb"),
        "before_compose_peak_rss_mb": before_obj.get("compose_peak_rss_mb"),
        "before_peak_cpu_pct": before_obj.get("peak_cpu_pct"),
        "before_wall_clock_sec": before_obj.get("wall_clock_sec"),
        "after_peak_rss_mb": real_res["perf"]["peak_rss_mb"],
        "after_compose_peak_rss_mb": real_res["perf"]["compose_peak_rss_mb"],
        "after_peak_cpu_pct": real_res["perf"]["peak_cpu_pct"],
        "after_wall_clock_sec": real_res["perf"]["wall_clock_sec"],
    }

    summary = {
        "comparison": comparison,
        "real_postv": real_res,
        "video_hole": hole_res,
    }
    (checks_dir / "perf_postv_wave2.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--render-video-card", action="store_true", default=True)
    parser.parse_args()
    res = run_smoke()
    print(
        json.dumps(
            {
                "comparison": res["comparison"],
                "real_postv_ffprobe": res["real_postv"]["ffprobe"],
                "real_postv_lufs": res["real_postv"]["lufs"],
                "real_postv_outro_rgb": res["real_postv"]["outro_first_frame_rgb"],
                "real_postv_meme_diff": res["real_postv"]["meme_diff"],
                "real_postv_video": res["real_postv"]["video"],
                "contact_sheet": res["real_postv"]["contact_sheet"],
                "thumb_grid": res["real_postv"]["thumb_grid"],
                "video_hole_diff": res["video_hole"]["video_hole_diff"],
                "video_hole_perf": res["video_hole"]["perf"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
