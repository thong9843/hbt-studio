"""Kiểm định khói thực tế GD1-HBT (P4.1 & P4.2) trên dự án thật, cấm mock."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from hbt.config import BRAND_DIR, load_settings
from hbt.core.models import HbtCoreScript, HbtCoreSegment, infer_music_topic
from hbt.core.render import (
    build_episode_style_directive,
    layout_cream_card_lines,
    render_hbt_core_auto,
)
from hbt.core.voice import spoken_text_for_segment, synthesize_core_segments
from hbt.shared.audio_mix import measure_loudness_lufs
from hbt.shared.ffmpeg_utils import (
    ProcessTreeProfiler,
    extract_frame_rgb,
    ffmpeg_exe,
    probe,
)
from hbt.shared.image_gen.cloudflare_flux import build_styled_prompt
from hbt.shared.tts import VieNeuProvider

CASES: tuple[dict[str, Any], ...] = (
    {
        "case_id": "p4_1",
        "source_slug": "vi-sao-khong-ai-tim-thay-vuon-treo-babylon",
        "work_dir_name": "p4-1-babylon",
        "report_name": "perf_p4_1.json",
        "contact_sheet_name": "p4_1_contact_sheet.png",
        "thumbnail_preset": "editorial_hook",
        "topic": "history",
    },
    {
        "case_id": "p4_2",
        "source_slug": "vi-sao-nguoi-xua-xay-kim-tu-thap",
        "work_dir_name": "p4-2-pyramid",
        "report_name": "perf_p4_2.json",
        "contact_sheet_name": "p4_2_contact_sheet.png",
        "thumbnail_preset": "red_spotlight",
        "topic": "mystery",
    },
)


def _load_real_script(
    src_dir: Path, work_dir: Path, default_topic: str
) -> HbtCoreScript:
    pj = json.loads((src_dir / "project.json").read_text(encoding="utf-8"))
    src_imgs = src_dir / "images"
    dst_imgs = work_dir / "images"
    dst_imgs.mkdir(parents=True, exist_ok=True)
    for f in src_imgs.iterdir():
        if f.is_file():
            shutil.copy2(f, dst_imgs / f.name)

    segs: list[HbtCoreSegment] = []
    for idx, sc in enumerate(pj.get("scenes") or [], start=1):
        card_lines = (
            ((sc.get("card") or {}).get("lines") or []) if isinstance(sc, dict) else []
        )
        card_title = " ".join(str(ln.get("text") or "") for ln in card_lines).strip()
        segs.append(
            HbtCoreSegment(
                order=idx,
                title=card_title,
                card_text=card_title,
                text=str(sc.get("voice") or "").strip(),
                image=str(sc.get("image") or "").strip(),
                punch=bool(sc.get("punch", False)),
                sfx="impact" if sc.get("punch") else "none",
            )
        )
    title = str(pj.get("title") or work_dir.name).strip()
    topic = infer_music_topic(default_topic, title)
    return HbtCoreScript(title=title, topic=topic, segments=segs)


def _probe_video_metrics(video_mp4: Path) -> dict[str, Any]:
    info = probe(video_mp4)
    streams = info.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), {})
    aus = next((s for s in streams if s.get("codec_type") == "audio"), {})
    fmt_dur = float((info.get("format") or {}).get("duration") or 0.0)
    v_dur = float(vs.get("duration") or fmt_dur)
    a_dur = float(aus.get("duration") or fmt_dur)
    drift_ms = round(abs(v_dur - a_dur) * 1000.0, 2)
    sr = int(aus.get("sample_rate") or 0)
    return {
        "width": int(vs.get("width") or 0),
        "height": int(vs.get("height") or 0),
        "r_frame_rate": str(vs.get("r_frame_rate") or ""),
        "pix_fmt": str(vs.get("pix_fmt") or ""),
        "video_codec": str(vs.get("codec_name") or ""),
        "audio_codec": str(aus.get("codec_name") or ""),
        "audio_sample_rate": sr,
        "video_duration_s": round(v_dur, 4),
        "audio_duration_s": round(a_dur, 4),
        "format_duration_s": round(fmt_dur, 4),
        "av_drift_ms": drift_ms,
    }


def _collect_seg_durations(build_core_dir: Path, n_segs: int) -> list[float]:
    durs: list[float] = []
    for i in range(1, n_segs + 1):
        clip = build_core_dir / f"seg_clip_{i:02d}.mp4"
        if clip.is_file():
            durs.append(float((probe(clip).get("format") or {}).get("duration") or 0.0))
    return durs


def _build_contact_sheet(
    video_mp4: Path,
    seg_durs: list[float],
    total_dur_s: float,
    out_png: Path,
) -> Path:
    """Dựng ảnh lưới 4x4 (16 khung 270x480) qua các mốc zoom giữa cảnh & ranh giới chuyển cảnh."""
    cuts: list[float] = []
    acc = 0.0
    for d in seg_durs:
        acc += d
        cuts.append(acc)

    sample_specs: list[tuple[float, str]] = []
    if seg_durs:
        sample_specs.append((max(0.2, seg_durs[0] * 0.5), "S1 MID"))
    for cut_idx, mid_seg in ((0, 2), (2, 4), (4, None)):
        if cut_idx < len(cuts) - 1:
            t_c = cuts[cut_idx]
            s_a, s_b = cut_idx + 1, cut_idx + 2
            sample_specs.append((max(0.05, t_c - 0.10), f"S{s_a} END -0.1s"))
            sample_specs.append((t_c, f"CUT S{s_a}->S{s_b}"))
            sample_specs.append((min(total_dur_s - 0.1, t_c + 0.10), f"S{s_b} +0.1s"))
        if mid_seg is not None and mid_seg < len(seg_durs):
            prev_end = cuts[mid_seg - 1]
            sample_specs.append(
                (prev_end + seg_durs[mid_seg] * 0.5, f"S{mid_seg + 1} MID")
            )
    if cuts:
        body_end = cuts[-1]
        sample_specs.append((max(0.05, body_end - 0.10), "BODY END -0.1s"))
        sample_specs.append((min(total_dur_s - 0.05, body_end), "CUT -> OUTRO"))
        sample_specs.append((min(total_dur_s - 0.05, body_end + 0.10), "OUTRO +0.1s"))
        sample_specs.append((min(total_dur_s - 0.05, body_end + 2.00), "OUTRO +2.0s"))

    while len(sample_specs) < 16:
        idx = len(sample_specs)
        t = min(max(0.1, total_dur_s - 0.1), (idx + 0.5) * total_dur_s / 16.0)
        sample_specs.append((t, f"FRAME {idx + 1}"))
    sample_specs = sample_specs[:16]

    tw, th = 270, 480
    sheet = Image.new("RGB", (tw * 4, th * 4), (11, 13, 18))
    draw = ImageDraw.Draw(sheet)
    for idx, (t_s, label) in enumerate(sample_specs):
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
        draw.rectangle(
            (x0, y0, x0 + tw - 1, y0 + th - 1), outline=(70, 80, 95), width=1
        )
        draw.text((x0 + 8, y0 + 6), f"t={t_s:.2f}s | {label}", fill=(250, 204, 21))

    out_png.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_png, format="PNG")
    sheet.close()
    return out_png


def _measure_seq_frame_l1_diffs(
    video_mp4: Path, *, start_frame: int = 60, count: int = 12
) -> dict[str, Any]:
    """Đo chuỗi sai phân L1 giữa `count` khung hình 60fps liên tiếp (kiểm tra rung/đứng hình 2× Ken Burns)."""
    w, h = 270, 480
    end_frame = start_frame + count
    cmd = [
        ffmpeg_exe(),
        "-v",
        "error",
        "-i",
        str(video_mp4),
        "-vf",
        f"trim=start_frame={start_frame}:end_frame={end_frame},setpts=PTS-STARTPTS,scale={w}:{h}:flags=bilinear",
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, check=False, timeout=60.0)
    if res.returncode != 0 or not res.stdout:
        return {"start_frame": start_frame, "count": 0, "diffs": [], "zeros": count}
    frame_bytes = w * h * 3
    n_frames = len(res.stdout) // frame_bytes
    if n_frames < 2:
        return {
            "start_frame": start_frame,
            "count": n_frames,
            "diffs": [],
            "zeros": count,
        }
    arr = np.frombuffer(res.stdout[: n_frames * frame_bytes], dtype=np.uint8).reshape(
        n_frames, h, w, 3
    )
    diffs = [
        round(
            float(
                np.mean(
                    np.abs(arr[i].astype(np.float32) - arr[i - 1].astype(np.float32))
                )
            ),
            3,
        )
        for i in range(1, n_frames)
    ]
    zeros = sum(1 for d in diffs if d == 0.0)
    return {
        "start_frame": start_frame,
        "count": n_frames,
        "diffs": diffs,
        "zeros": zeros,
        "min_diff": min(diffs) if diffs else 0.0,
        "max_diff": max(diffs) if diffs else 0.0,
    }


def _measure_outro_first_frame(
    video_mp4: Path, seg_durs: list[float]
) -> dict[str, Any]:
    """Kiểm tra frame đầu Outro (tại ranh giới body_end) không bị đen (mean_r > 100)."""
    body_end = sum(seg_durs)
    arr = extract_frame_rgb(
        video_mp4, body_end, width=270, height=480, scale_mode="crop", flags="bilinear"
    )
    if arr is None:
        return {
            "body_end_s": round(body_end, 4),
            "mean_rgb": [0.0, 0.0, 0.0],
            "non_black": False,
        }
    rgb = [round(float(arr[:, :, c].mean()), 2) for c in range(3)]
    return {
        "body_end_s": round(body_end, 4),
        "mean_rgb": rgb,
        "non_black": rgb[0] > 100.0,
    }


def _run_case(
    cfg: dict[str, Any],
    settings: Any,
    voice_provider: VieNeuProvider,
    checks_root: Path,
) -> dict[str, Any]:
    src_dir = settings.workspace_dir / "projects" / cfg["source_slug"]
    work_dir = checks_root / cfg["work_dir_name"]
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    script = _load_real_script(src_dir, work_dir, cfg["topic"])

    # Pha 1 (Prepare TTS): sinh giọng VieNeu-TTS thật trước như luồng chuẩn bị HBT Core
    t_prep0 = time.perf_counter()
    synthesize_core_segments(script.segments, work_dir, voice_provider=voice_provider)
    prepare_tts_s = round(time.perf_counter() - t_prep0, 2)

    # Pha 2 (Render): đo tổng & bóc tách CPU + RSS từng pha (captions/Whisper vs render FFmpeg 2w...)
    profiler = ProcessTreeProfiler(os.getpid())
    phase_lock = threading.Lock()
    current_phase = "init"
    phase_t0 = time.perf_counter()
    phases: dict[str, dict[str, Any]] = {}
    stop_ev = threading.Event()
    sample_count = 0

    def _record_sample(step_name: str, rss: float, cpu: float) -> None:
        st = phases.setdefault(
            step_name,
            {"wall_s": 0.0, "peak_cpu_pct": 0.0, "peak_rss_mb": 0.0, "samples": 0},
        )
        st["peak_cpu_pct"] = round(max(float(st["peak_cpu_pct"]), cpu), 2)
        st["peak_rss_mb"] = round(max(float(st["peak_rss_mb"]), rss), 2)
        st["samples"] += 1

    def _on_progress(_pct: float, step: str, _msg: str, **_kw: Any) -> None:
        nonlocal current_phase, phase_t0
        rss, cpu = profiler.sample()
        now = time.perf_counter()
        with phase_lock:
            if step != current_phase:
                prev = phases.setdefault(
                    current_phase,
                    {
                        "wall_s": 0.0,
                        "peak_cpu_pct": 0.0,
                        "peak_rss_mb": 0.0,
                        "samples": 0,
                    },
                )
                prev["wall_s"] = round(float(prev["wall_s"]) + (now - phase_t0), 2)
                current_phase = step
                phase_t0 = now
            _record_sample(current_phase, rss, cpu)

    def _poll_proc() -> None:
        nonlocal sample_count
        while not stop_ev.is_set():
            rss, cpu = profiler.sample()
            with phase_lock:
                _record_sample(current_phase, rss, cpu)
            sample_count += 1
            stop_ev.wait(0.20)

    sampler = threading.Thread(target=_poll_proc, daemon=True)
    sampler.start()
    t0 = time.perf_counter()
    try:
        res = render_hbt_core_auto(
            project_dir=work_dir,
            script=script,
            voice_provider=voice_provider,
            library_dir=settings.library_dir,
            brand_dir=BRAND_DIR,
            fps=60,
            preview=False,
            thumbnail_preset=cfg["thumbnail_preset"],
            job_id=cfg["case_id"],
            progress=_on_progress,
        )
    finally:
        stop_ev.set()
        sampler.join(timeout=2.0)
        rss_end, cpu_end = profiler.sample()
        with phase_lock:
            now_end = time.perf_counter()
            last_st = phases.setdefault(
                current_phase,
                {"wall_s": 0.0, "peak_cpu_pct": 0.0, "peak_rss_mb": 0.0, "samples": 0},
            )
            last_st["wall_s"] = round(
                float(last_st["wall_s"]) + (now_end - phase_t0), 2
            )
            _record_sample(current_phase, rss_end, cpu_end)
        sample_count += 1

    wall_s = round(time.perf_counter() - t0, 2)
    probe_stats = _probe_video_metrics(res.video)
    lufs_info = measure_loudness_lufs(res.video)
    real_lufs = round(float(lufs_info["input_i"]), 2) if lufs_info else None
    meta = json.loads((res.job_dir / "meta.json").read_text(encoding="utf-8"))

    seg_durs = _collect_seg_durations(work_dir / "build" / "core", len(script.segments))
    sheet_path = _build_contact_sheet(
        res.video,
        seg_durs,
        probe_stats["format_duration_s"],
        checks_root / cfg["contact_sheet_name"],
    )
    seq_motion = _measure_seq_frame_l1_diffs(res.video, start_frame=60, count=12)
    outro_first_frame = _measure_outro_first_frame(res.video, seg_durs)

    # Kiểm chứng Q2: Phát âm tên riêng + giữ nguyên Karaoke chữ gốc, thẻ kem 146 m, mẫu prompt Flux & soft transition
    srt_text = (
        (res.job_dir / "captions.srt").read_text(encoding="utf-8")
        if (res.job_dir / "captions.srt").is_file()
        else ""
    )
    spoken_joined = " ".join(spoken_text_for_segment(s.text) for s in script.segments)
    if cfg["case_id"] == "p4_1":
        pron_ok = (
            "hê rô đô tút" in spoken_joined
            and "ni nơ ve" in spoken_joined
            and "Herodotus" in srt_text
            and "Nineveh" in srt_text
            and "hê rô đô tút" not in srt_text
            and "ni nơ ve" not in srt_text
        )
    else:
        pron_ok = (
            "khê ốp" in spoken_joined
            and "bốn nghìn năm trăm" in spoken_joined
            and "Kheops" in srt_text
            and "4.500" in srt_text
            and "khê ốp" not in srt_text
        )

    card_unit_ok = True
    card_unit_img_path = ""
    if cfg["case_id"] == "p4_2" and len(script.segments) >= 2:
        s2_lines, _s2_sz = layout_cream_card_lines(
            script.segments[1].card_text or script.segments[1].title
        )
        card_unit_ok = any("146 m" in ln for ln in s2_lines) and not any(
            ln.rstrip().endswith("146") for ln in s2_lines
        )
        card2_png = work_dir / "build" / "core" / "card_02.png"
        if card2_png.is_file():
            with Image.open(card2_png) as c_im:
                crop = c_im.crop((30, 80, 1050, 470)).convert("RGB")
                try:
                    crop_out = checks_root / "cream_card_unit_check.png"
                    crop.save(crop_out, format="PNG")
                    card_unit_img_path = str(crop_out)
                finally:
                    crop.close()

    ep_style = build_episode_style_directive(script.topic, script.title)
    flux_prompt_samples = {
        f"scene_{i}": build_styled_prompt(
            f"Editorial scene {i}: {script.title} — {script.segments[(i - 1) % len(script.segments)].title}",
            style_directive=ep_style,
        )
        for i in (1, 5, 10)
    }
    soft_cues = list(meta.get("soft_transition_cues") or [])
    punch_orders = {s.order for s in script.segments if s.punch or s.sfx == "impact"}
    soft_cues_ok = (
        len(soft_cues) >= 1
        and all(0.10 <= float(c.get("volume", 0.0)) <= 0.12 for c in soft_cues)
        and all(int(c.get("scene_order", 0)) not in punch_orders for c in soft_cues)
    )

    cover_9x16 = res.job_dir / "cover_9x16.jpg"
    youtube_3x2 = res.job_dir / "youtube_3x2.jpg"
    publish_txt = res.job_dir / "publish.txt"
    publish_kit_json = res.job_dir / "publish_kit.json"
    captions_srt = res.job_dir / "captions.srt"

    render_phase = phases.get("render") or {}
    render_cpu = float(render_phase.get("peak_cpu_pct", 999.0))
    render_rss = float(render_phase.get("peak_rss_mb", 9999.0))
    render_video_phase_s = round(
        sum(
            float((phases.get(k) or {}).get("wall_s", 0.0))
            for k in ("render", "mix", "compose")
        ),
        2,
    )

    criteria = {
        "render_cold_e2e_le_120s": wall_s <= 120.0,
        "render_video_phase_le_75s": render_video_phase_s <= 75.0,
        "cpu_le_42": render_cpu <= 42.0 and profiler.peak_cpu_pct <= 42.0,
        "rss_le_650": render_rss <= 650.0,
        "overall_rss_le_650": profiler.peak_rss_mb <= 650.0,
        "resolution_1080x1920": (
            probe_stats["width"] == 1080 and probe_stats["height"] == 1920
        ),
        "fps_60": probe_stats["r_frame_rate"] == "60/1",
        "pix_fmt_yuv420p": probe_stats["pix_fmt"] == "yuv420p",
        "audio_48000hz": probe_stats["audio_sample_rate"] == 48000,
        "av_drift_le_30ms": probe_stats["av_drift_ms"] <= 30.0,
        "lufs_minus14_pm_0_5": real_lufs is not None and -14.5 <= real_lufs <= -13.5,
        "outro_first_frame_non_black": bool(outro_first_frame.get("non_black")),
        "motion_2x_zero_stalls": seq_motion.get("zeros", 1) == 0,
        "real_aligner_recorded": (
            meta.get("aligner") not in (None, "", "vieneu_microsecond")
            and meta.get("alignment_source") == meta.get("aligner")
        ),
        "q2_pronunciation_and_karaoke": pron_ok,
        "q2_cream_card_unit_kept": card_unit_ok,
        "q2_soft_transitions_clean": soft_cues_ok,
        "artifacts_complete": all(
            p.is_file() and p.stat().st_size > 0
            for p in (
                res.video,
                res.job_dir / "meta.json",
                cover_9x16,
                youtube_3x2,
                publish_txt,
                publish_kit_json,
                captions_srt,
            )
        ),
    }
    passed_cnt = sum(1 for v in criteria.values() if v)
    score_pct = round((passed_cnt / len(criteria)) * 100.0, 1)
    verdict = "ĐẠT" if (score_pct >= 75.0 and all(criteria.values())) else "KHÔNG ĐẠT"
    if score_pct < 70.0:
        verdict = "KHÔNG ĐẠT (<70%)"

    report: dict[str, Any] = {
        "case_id": cfg["case_id"],
        "source_slug": cfg["source_slug"],
        "work_dir": str(work_dir),
        "job_dir": str(res.job_dir),
        "video_path": str(res.video),
        "contact_sheet_path": str(sheet_path),
        "prepare_tts_seconds": prepare_tts_s,
        "render_seconds": wall_s,
        "render_cold_e2e_s": wall_s,
        "render_video_phase_s": render_video_phase_s,
        "total_e2e_cold_seconds": round(prepare_tts_s + wall_s, 2),
        "process_tree_profiler": {
            "peak_cpu_pct": profiler.peak_cpu_pct,
            "peak_rss_mb": profiler.peak_rss_mb,
            "peak_children_count": profiler.peak_children_count,
            "samples": sample_count,
        },
        "phase_breakdown": phases,
        "seq_frame_l1_diffs_2x": seq_motion,
        "outro_first_frame": outro_first_frame,
        "ffprobe": probe_stats,
        "measured_lufs": real_lufs,
        "aligner": meta.get("aligner"),
        "bgm_tracks": res.bgm_tracks,
        "sfx_used": res.sfx_used,
        "soft_transition_cues": soft_cues,
        "cream_card_unit_check_path": card_unit_img_path or None,
        "flux_prompt_samples": flux_prompt_samples,
        "thumbnail_preset": res.thumbnail_preset,
        "artifacts": {
            "video": str(res.video),
            "meta_json": str(res.job_dir / "meta.json"),
            "cover_9x16": str(cover_9x16),
            "youtube_3x2": str(youtube_3x2),
            "publish_txt": str(publish_txt),
            "publish_kit_json": str(publish_kit_json),
            "captions_srt": str(captions_srt),
        },
        "criteria": criteria,
        "score_pct": score_pct,
        "verdict": verdict,
    }

    out_json = checks_root / cfg["report_name"]
    out_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    settings = load_settings()
    checks_root = settings.workspace_dir / "hbt" / "_checks"
    checks_root.mkdir(parents=True, exist_ok=True)
    vp = VieNeuProvider(
        settings.models_dir,
        cache_file=settings.workspace_dir / "cache" / "vieneu_voices.json",
    )
    if not vp.status().ok:
        raise RuntimeError(
            f"VieNeuProvider chưa sẵn sàng để dựng thật: {vp.status().note}"
        )

    reports: list[dict[str, Any]] = []
    for cfg in CASES:
        rep = _run_case(cfg, settings, vp, checks_root)
        reports.append(rep)
        print(
            f"[{rep['case_id']}] {rep['verdict']} score={rep['score_pct']}% "
            f"wall={rep['render_seconds']}s dur={rep['ffprobe']['format_duration_s']}s "
            f"res={rep['ffprobe']['width']}x{rep['ffprobe']['height']}@{rep['ffprobe']['r_frame_rate']} "
            f"sr={rep['ffprobe']['audio_sample_rate']}Hz drift={rep['ffprobe']['av_drift_ms']}ms "
            f"lufs={rep['measured_lufs']} rss={rep['process_tree_profiler']['peak_rss_mb']}MB "
            f"cpu={rep['process_tree_profiler']['peak_cpu_pct']}% aligner={rep['aligner']}"
        )

    if len(reports) == 2:
        b1 = reports[0]["bgm_tracks"]
        b2 = reports[1]["bgm_tracks"]
        print(
            f"[BGM Freshness] p4_1={b1} p4_2={b2} primary_repeat={bool(b1 and b2 and b1[0] == b2[0])}"
        )

    ok = all(all(r["criteria"].values()) and r["score_pct"] >= 75.0 for r in reports)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
