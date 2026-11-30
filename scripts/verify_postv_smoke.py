"""Kiểm chứng thực tế PostV 60fps (Artifact Gate P3.2): Cold bgbuild + Warm compose + Card-Hole."""

from __future__ import annotations

import argparse
import itertools
import json
import re
import shutil
import subprocess
import sys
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

from benchmark_render_resources import ResourceMonitor
from hbt.pipeline.ffutil import ffmpeg_exe, probe
from hbt.pipeline.render import RenderOptions
from hbt.postv.card import load_template, render_project_card_with_media
from hbt.postv.render import load_postv, render_postv
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio

CPU_CEILING_PCT = 38.0


def _write_speech_wav(
    path: Path, parts: list[tuple[str, float]], sr: int = 24000
) -> None:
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
            f"{t_sec:.3f}",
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


def _prepare_sample_project(sample_dir: Path) -> None:
    if sample_dir.exists():
        shutil.rmtree(sample_dir)
    media_dir = sample_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)

    clip_path = media_dir / "post_clip.mp4"
    _make_sample_post_video(clip_path, seconds=4.5)

    # Giọng mẫu 4 đoạn: hook (1.0s), post (2.8s đủ rải 6 khung), comment (1.3s), commentary (1.0s)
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
    meme_file = next(
        (p.name for p in sorted(memes_dir.glob("*.mp4")) if p.is_file()),
        None,
    )
    bg_dir = REPO_ROOT / "library" / "backgrounds"
    bg_clips = sorted(p.stem for p in bg_dir.glob("*.mp4"))
    bg_id = "minecraft10-1080p60" if "minecraft10-1080p60" in bg_clips else bg_clips[0]

    project: dict[str, Any] = {
        "version": 1,
        "kind": "postv",
        "slug": "p3-2-video-gate",
        "title": "Kiem tra Video Card Hole P3.2",
        "series": "PostV",
        "source": {"url": "https://www.threads.net/@demo/post/P32VIDEO", "note": ""},
        "post": {
            "handle": "tacgia_video",
            "age": "1 giờ",
            "text": "Đoạn clip thực tế phát mượt bên trong khung thẻ bo góc 16px.",
            "likes": 18500,
            "replies": 412,
            "shares": 290,
            "media": ["media/post_clip.mp4"],
            "media_urls": ["https://example.test/post_clip.mp4"],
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
            {
                "role": "post",
                "voice": "Đoạn clip thực tế phát mượt bên trong khung thẻ bo góc.",
            },
            {
                "role": "comment",
                "ref": "c1",
                "voice": "Video trong thẻ chạy mượt quá trời.",
                **(
                    {"meme_id": meme_file, "meme_pos": "bottom_right"}
                    if meme_file
                    else {}
                ),
            },
            {"role": "commentary", "voice": "Không còn khoảng lặng chết."},
        ],
        "hook": {"text": "Clip chạy trong thẻ", "accent": "chạy trong thẻ"},
        "background": {"mode": "manual", "clip_ids": [bg_id], "seed": 1},
        "voice": {"engine": "file", "file": "voice.wav"},
        "settings": {"fps": 60, "aligner": "silence", "outro": False, "captions": True},
    }
    (sample_dir / "project.json").write_text(
        json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _run_measured(sample_dir: Path, job_id: str) -> tuple[Any, dict[str, Any]]:
    opts = RenderOptions(
        preview=False,
        fps=60,
        library_dir=REPO_ROOT / "library",
        brand_dir=REPO_ROOT / "brand",
        job_id=job_id,
        watermark_enabled=False,
        outro=False,
    )
    monitor = ResourceMonitor(sample_dir / "build", interval_sec=0.25)
    monitor.start()
    try:
        res = render_postv(
            sample_dir,
            opts,
            progress=lambda p, s, m: monitor.record_phase(p, f"{s}: {m}"),
        )
    finally:
        perf = monitor.stop()
    return res, perf


def run_smoke() -> dict[str, Any]:
    checks_dir = REPO_ROOT / "workspace" / "postv" / "_checks"
    sample_dir = checks_dir / "p3_2_video_sample"
    _prepare_sample_project(sample_dir)

    # 1. Cold render (dựng mới hoàn toàn bgbuild.py + thẻ + compose_postv)
    _cold_res, cold_perf = _run_measured(sample_dir, "p3-2-cold")

    # 2. Warm render (tái sử dụng cache nền & giọng, đo riêng compose_postv)
    warm_res, warm_perf = _run_measured(sample_dir, "p3-2-warm")

    video = warm_res.video
    info = probe(video)
    vs = next(s for s in info["streams"] if s["codec_type"] == "video")
    aus = next(s for s in info["streams"] if s["codec_type"] == "audio")
    dur = float(info["format"]["duration"])
    num, den = (int(x) for x in vs["r_frame_rate"].split("/"))
    fps_val = round(num / max(den, 1), 2)

    assert (int(vs["width"]), int(vs["height"])) == (1080, 1920), vs
    assert fps_val == 60.0, vs["r_frame_rate"]
    assert vs["pix_fmt"] == "yuv420p", vs["pix_fmt"]
    assert aus["codec_name"] == "aac", aus["codec_name"]
    assert int(aus["sample_rate"]) == 48000, aus["sample_rate"]
    assert abs(dur - warm_res.duration) <= 0.25, (dur, warm_res.duration)

    # Lấy toạ độ media_hole thật của thẻ post và mốc thời gian từ compose.txt
    proj = load_postv(sample_dir)
    card_img, hole = render_project_card_with_media(
        proj,
        "post",
        None,
        load_template(proj.template),
        None,
        "blur",
        project_dir=sample_dir,
    )
    card_img.close()
    assert hole is not None, "Thẻ bài mẫu phải tạo MediaHole cho post_clip.mp4"

    compose_txt = (warm_res.job_dir / "compose.txt").read_text(encoding="utf-8")
    m_post = re.search(r"setpts=PTS\+([0-9.]+)/TB\[c1\]", compose_txt)
    post_start = float(m_post.group(1)) if m_post else 1.8

    timestamps = [round(post_start + 0.45 + 0.35 * i, 3) for i in range(6)]
    frames = [_extract_frame(video, t) for t in timestamps]

    # Đo khác biệt pixel bên trong lỗ video qua 6 khung liên tiếp
    inset = 18
    x0, y0, x1, y1 = (
        hole.x + inset,
        hole.y + inset,
        hole.x + hole.w - inset,
        hole.y + hole.h - inset,
    )
    diffs: list[float] = []
    for a, b in itertools.pairwise(frames):
        arr_a = np.asarray(a.crop((x0, y0, x1, y1)), dtype=np.float32)
        arr_b = np.asarray(b.crop((x0, y0, x1, y1)), dtype=np.float32)
        diffs.append(float(np.abs(arr_a - arr_b).mean()))
    video_hole_diff = round(float(np.mean(diffs)), 3)

    # Kiểm tra góc ngoài hộp media vẫn là màu trắng thẻ (0% tràn góc vuông video)
    corner_px = frames[2].getpixel((hole.x + 1, hole.y + 1))
    assert min(corner_px) >= 220, f"Góc bo 16px bị tràn màu tối: {corner_px}"
    assert video_hole_diff > 0.5, (
        f"Video trong thẻ không chuyển động: diff={video_hole_diff}"
    )

    cold_peak_cpu = float(cold_perf["metrics"]["peak_cpu_pct_machine"])
    warm_peak_cpu = float(warm_perf["metrics"]["peak_cpu_pct_machine"])
    assert cold_peak_cpu <= CPU_CEILING_PCT, f"Cold CPU vượt trần: {cold_peak_cpu}%"
    assert warm_peak_cpu <= CPU_CEILING_PCT, f"Warm CPU vượt trần: {warm_peak_cpu}%"

    # Xuất ảnh kiểm khung 6 ô (2 hàng × 3 cột) chứng minh chuyển động trong lỗ bo góc 16px
    tw, th = 360, 640
    pad = 20
    header_h = 110
    sheet_w = pad * 4 + tw * 3
    sheet_h = header_h + pad * 2 + th * 2 + 70
    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 22, 30))
    sd = ImageDraw.Draw(sheet)
    font_path = REPO_ROOT / "backend" / "hbt" / "fonts" / "BeVietnamPro-Bold.ttf"
    f_title = ImageFont.truetype(str(font_path), 24)
    f_sub = ImageFont.truetype(str(font_path), 17)

    sd.text(
        (pad, 18),
        "HBT PostV P3.2 — Zero-geq Card-Hole Video Check (6 Consecutive Frames)",
        font=f_title,
        fill=(245, 248, 255),
    )
    sd.text(
        (pad, 56),
        f"ffprobe: 1080x1920 @ {fps_val:.0f}fps | {vs['pix_fmt']} | {aus['codec_name']} {aus['sample_rate']}Hz | "
        f"video_hole_diff={video_hole_diff} | cold_peak_cpu={cold_peak_cpu}% | warm_peak_cpu={warm_peak_cpu}%",
        font=f_sub,
        fill=(110, 230, 170),
    )
    for idx, (t_sec, fr) in enumerate(zip(timestamps, frames, strict=True)):
        row, col = divmod(idx, 3)
        px = pad + col * (tw + pad)
        py = header_h + row * (th + 46)
        sheet.paste(fr.resize((tw, th), Image.LANCZOS), (px, py))
        sd.rectangle((px - 1, py - 1, px + tw, py + th), outline=(70, 90, 120), width=2)
        sd.text(
            (px, py + th + 10),
            f"#{idx + 1} t={t_sec:.2f}s",
            font=f_sub,
            fill=(235, 240, 250),
        )

    check_png = checks_dir / "postv_video_card_check.png"
    sheet.save(check_png)

    summary = {
        "video": str(video),
        "check_png": str(check_png),
        "ffprobe": {
            "width": int(vs["width"]),
            "height": int(vs["height"]),
            "fps": fps_val,
            "pix_fmt": vs["pix_fmt"],
            "audio_codec": aus["codec_name"],
            "sample_rate": int(aus["sample_rate"]),
            "duration": round(dur, 3),
        },
        "video_hole_diff": video_hole_diff,
        "corner_px": list(corner_px),
        "cold_perf": cold_perf["metrics"],
        "cold_phases": cold_perf["phases"],
        "warm_perf": warm_perf["metrics"],
        "warm_phases": warm_perf["phases"],
    }
    (checks_dir / "perf_p3_2.json").write_text(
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
                "ffprobe": res["ffprobe"],
                "video_hole_diff": res["video_hole_diff"],
                "corner_px": res["corner_px"],
                "cold_peak_cpu": res["cold_perf"]["peak_cpu_pct_machine"],
                "cold_avg_cpu": res["cold_perf"]["avg_cpu_pct_machine"],
                "cold_peak_rss_mb": res["cold_perf"]["peak_rss_mb"],
                "cold_wall_sec": res["cold_perf"]["wall_clock_sec"],
                "warm_peak_cpu": res["warm_perf"]["peak_cpu_pct_machine"],
                "warm_avg_cpu": res["warm_perf"]["avg_cpu_pct_machine"],
                "warm_peak_rss_mb": res["warm_perf"]["peak_rss_mb"],
                "warm_wall_sec": res["warm_perf"]["wall_clock_sec"],
                "check_png": res["check_png"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
