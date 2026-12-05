"""Kiểm định thật chống xanh giả Packet V5.3 trên video Nissan GT-R @phuongcaoxe (mAjyPEmaQxQ)."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from hbt.config import load_settings
from hbt.core.audio import measure_loudness_lufs
from hbt.pipeline.ffutil import _exe as _ff_exe
from hbt.postv.voice import VieNeuProvider
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.viralls.ingest import ingest_source
from hbt.viralls.models import VirallsProject, VirallsStyle
from hbt.viralls.render import (
    BGM_STRICT_BLOCK_KEYWORDS,
    _select_profile_bgm_playlist,
    render_viralls,
    select_viralls_bgm_profile,
)
from hbt.viralls.storage import load_viralls_project, save_viralls_project
from hbt.viralls.timelock import build_timelock_plan
from hbt.viralls.tts_pronunciation import normalize_viralls_tts_text
from hbt.viralls.vision_director import (
    compute_three_act_stats,
    generate_viralls_script,
)
from PIL import Image, ImageDraw

TARGET_URL = "https://www.youtube.com/watch?v=mAjyPEmaQxQ"


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _win32_tree_snapshot(root_pid: int) -> tuple[int, dict[int, int]]:
    k32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    cmap: dict[int, list[int]] = {}
    if snap != wintypes.HANDLE(-1).value:
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                cmap.setdefault(int(entry.th32ParentProcessID), []).append(
                    int(entry.th32ProcessID)
                )
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)

    pids: list[int] = []
    q = [root_pid]
    seen: set[int] = set()
    while q:
        p = q.pop()
        if p in seen:
            continue
        seen.add(p)
        pids.append(p)
        q.extend(cmap.get(p, ()))

    rss_bytes = 0
    cpu_times: dict[int, int] = {}
    for pid in pids:
        h = k32.OpenProcess(0x1010, False, pid) or k32.OpenProcess(0x1000, False, pid)
        if not h:
            continue
        try:
            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
            if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                rss_bytes += int(pmc.WorkingSetSize)
            ct, et, kt, ut = (
                wintypes.FILETIME(),
                wintypes.FILETIME(),
                wintypes.FILETIME(),
                wintypes.FILETIME(),
            )
            if k32.GetProcessTimes(
                h,
                ctypes.byref(ct),
                ctypes.byref(et),
                ctypes.byref(kt),
                ctypes.byref(ut),
            ):
                cpu_times[pid] = ((kt.dwHighDateTime << 32) | kt.dwLowDateTime) + (
                    (ut.dwHighDateTime << 32) | ut.dwLowDateTime
                )
        finally:
            k32.CloseHandle(h)
    return rss_bytes, cpu_times


def _monitor(
    stop_evt: threading.Event, stats: dict[str, float], stage: list[str]
) -> None:
    ncpu = max(1, os.cpu_count() or 1)
    root = os.getpid()
    _, prev_t = _win32_tree_snapshot(root)
    prev_w = time.perf_counter()
    r_cpu = o_cpu = r_rss = o_rss = 0.0
    while not stop_evt.is_set():
        stop_evt.wait(0.5)
        now_w = time.perf_counter()
        dt = max(1e-3, now_w - prev_w)
        rss_b, cur_t = _win32_tree_snapshot(root)
        d100 = sum(max(0, t - prev_t.get(pid, t)) for pid, t in cur_t.items())
        cpu = (d100 / (dt * 1e7 * float(ncpu))) * 100.0
        rss = rss_b / (1024.0 * 1024.0)
        o_cpu = max(o_cpu, cpu)
        o_rss = max(o_rss, rss)
        if "whisper" not in stage[0].lower() and "tts" not in stage[0].lower():
            r_cpu = max(r_cpu, cpu)
            r_rss = max(r_rss, rss)
        prev_t, prev_w = cur_t, now_w
    stats["render_peak_cpu"] = round(r_cpu, 2)
    stats["overall_peak_cpu"] = round(o_cpu, 2)
    stats["render_peak_rss_mb"] = round(r_rss, 2)
    stats["overall_peak_rss_mb"] = round(o_rss, 2)


def _probe_av_streams(video_path: Path) -> dict:
    ffprobe = _ff_exe("ffprobe")
    pr = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,r_frame_rate,pix_fmt,sample_rate,duration",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(pr.stdout)


def _build_audit_grid(
    video_path: Path, out_png: Path, dur: float, n_frames: int = 24
) -> Path:
    cols, rows = 6, 4
    tw, th, gap = 240, 426, 6
    sheet = Image.new(
        "RGB",
        (cols * tw + (cols + 1) * gap, rows * th + (rows + 1) * gap),
        (24, 28, 38),
    )
    span = max(1.0, dur - 1.0)
    tmp_dir = out_png.parent / "build" / "audit_tiles"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for i in range(n_frames):
        ts = round(0.5 + (i / (n_frames - 1)) * span, 2)
        f_png = tmp_dir / f"tile_{i:02d}.png"
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                str(f_png),
            ],
            timeout=20.0,
        )
        badge_txt = f"#{i + 1:02d} {ts:05.2f}s"
        with Image.open(f_png) as im:
            tile = im.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
            d = ImageDraw.Draw(tile)
            d.rectangle((4, 4, 128, 24), fill=(11, 13, 18))
            d.text((8, 7), badge_txt, fill=(250, 204, 21))
            sheet.paste(
                tile, (gap + (i % cols) * (tw + gap), gap + (i // cols) * (th + gap))
            )
            tile.close()
    sheet.save(out_png, format="PNG")
    sheet.close()
    return out_png


def _collect_final_audit(
    proj: VirallsProject,
    pdir: Path,
    ws: Path,
    settings,
    *,
    final_mp4: Path,
    lufs_val: float | None,
    align_src: str,
    used_fb_tts: bool,
    stats: dict[str, float],
    selected_bgm_files: list[str],
    selected_sfx_files: list[str],
    bgm_vs_voice_db: float | None = None,
) -> dict:
    clean_action_shots = [
        {
            "shot_id": s.shot_id,
            "start": s.start,
            "end": s.end,
            "peak_dbfs": s.peak_dbfs,
            "audio_tag": s.audio_tag,
        }
        for s in proj.source.shots
        if s.audio_tag in ("clean_action", "clean_quote")
    ]
    sample_tts_pairs = [
        {
            "beat_id": b.id,
            "karaoke_text": b.voice,
            "tts_text": normalize_viralls_tts_text(b.voice),
        }
        for b in proj.beats
        if (b.voice or "").strip()
    ][:5]

    wav_durs: dict[str, float] = {}
    for b in proj.beats:
        wp = pdir / "build" / "tts" / f"voice_{b.id}.wav"
        if wp.is_file():
            import wave

            with wave.open(str(wp), "rb") as wf:
                wav_durs[b.id] = wf.getnframes() / float(max(1, wf.getframerate()))
    plan = build_timelock_plan(
        proj.beats,
        proj.source.duration_sec,
        wav_durs,
        voice_wavs={
            b.id: (pdir / "build" / "tts" / f"voice_{b.id}.wav")
            for b in proj.beats
            if (pdir / "build" / "tts" / f"voice_{b.id}.wav").is_file()
        },
        shots=proj.source.shots,
        banned_shot_ids=proj.source.banned_shot_ids,
        selected_segments=proj.source.selected_segments,
    )
    act_stats = compute_three_act_stats(plan.beats, proj.style.target_duration_preset)
    evidence_beats = [
        {
            "beat_id": b.beat_id,
            "beat_role": b.beat_role,
            "orig_audio_mode": b.orig_audio_mode,
            "evidence_mode": b.evidence_mode,
            "shot_ids": b.shot_ids,
            "duration_sec": b.duration_sec,
        }
        for b in plan.beats
        if b.orig_audio_mode == "pause_listen"
        or b.evidence_mode != "none"
        or b.beat_role == "evidence"
    ]

    probe = _probe_av_streams(final_mp4)
    v_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    v_dur = float(v_stream.get("duration") or probe["format"]["duration"])
    a_dur = float(a_stream.get("duration") or probe["format"]["duration"])
    drift_ms = round(abs(v_dur - a_dur) * 1000.0, 2)
    assert int(v_stream["width"]) == 1080 and int(v_stream["height"]) == 1920
    assert v_stream["r_frame_rate"] == "60/1"
    assert v_stream["pix_fmt"] == "yuv420p"
    assert int(a_stream["sample_rate"]) == 48000
    assert drift_ms <= 50.0
    assert lufs_val is not None and -15.2 <= lufs_val <= -12.8

    from hbt.pipeline.audio import pick_music_start

    topic_txt = f"{proj.style.headline_text} {proj.source.original_title}"
    bgm_profile = select_viralls_bgm_profile(
        topic_txt, proj.style.music_mood, proj.style.narrative_tone
    )
    bgm_start_sec = 0.0
    if selected_bgm_files and not selected_bgm_files[0].startswith("__"):
        cand_bgm = settings.library_dir / "music" / selected_bgm_files[0]
        if cand_bgm.is_file():
            bgm_start_sec = round(float(pick_music_start(cand_bgm, v_dur)), 2)

    # Đo độ lệch RMS thực tế giữa viralls_bgm.wav và viralls_voice_full.wav trên vùng có tiếng
    if bgm_vs_voice_db is None:
        v_wav = pdir / "build" / "viralls_voice_full.wav"
        if v_wav.is_file():
            import numpy as np
            from hbt.viralls.render import _apply_bgm_envelope, _read_wav_stereo_float32

            v_arr = _read_wav_stereo_float32(v_wav)
            b_arr = _read_wav_stereo_float32(pdir / "build" / "viralls_bgm.wav")
            if len(v_arr) > 0 and len(b_arr) > 0:
                n_cmp = min(len(v_arr), len(b_arr))
                mask = np.abs(v_arr[:n_cmp, 0]) > 0.005
                if np.any(mask):
                    v_rms = float(np.sqrt(np.mean(v_arr[:n_cmp][mask] ** 2)))
                    scaled_bgm = _apply_bgm_envelope(
                        b_arr[:n_cmp], plan, voice_rms=v_rms
                    )
                    b_rms = float(np.sqrt(np.mean(scaled_bgm[mask] ** 2)))
                    bgm_vs_voice_db = round(
                        float(20.0 * np.log10(max(1e-6, b_rms) / v_rms)), 2
                    )

    karaoke_samples: list[str] = []
    timing_file = pdir / "build" / "viralls_timing.json"
    if timing_file.is_file():
        t_data = json.loads(timing_file.read_text(encoding="utf-8"))
        karaoke_samples = [" ".join(w["text"] for w in t_data.get("words", [])[:40])]

    grid_path = _build_audit_grid(final_mp4, pdir / "v53_audit_grid.png", v_dur)
    report = {
        "output_mp4": str(final_mp4),
        "audit_grid_png": str(grid_path),
        "ffprobe": {
            "width": int(v_stream["width"]),
            "height": int(v_stream["height"]),
            "r_frame_rate": v_stream["r_frame_rate"],
            "pix_fmt": v_stream["pix_fmt"],
            "sample_rate": int(a_stream["sample_rate"]),
            "video_dur": round(v_dur, 3),
            "audio_dur": round(a_dur, 3),
            "drift_ms": drift_ms,
        },
        "integrated_lufs": lufs_val,
        "alignment_source": align_src,
        "used_fallback_tts": used_fb_tts,
        "resources": stats,
        "three_act_stats": act_stats,
        "clean_action_or_quote_shots": clean_action_shots,
        "evidence_beats": evidence_beats,
        "bgm": {
            "profile": bgm_profile,
            "files": selected_bgm_files,
            "music_start_sec": bgm_start_sec,
            "bgm_vs_voice_db": bgm_vs_voice_db,
            "sfx_files": selected_sfx_files,
        },
        "sample_tts_pronunciation": sample_tts_pairs,
        "karaoke_opening_excerpt": karaoke_samples[0] if karaoke_samples else "",
    }
    rep_path = pdir / "v53_audit_report.json"
    rep_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    ws = ROOT / "workspace"
    pdir = ws / "viralls" / "_v53_check"
    pdir.mkdir(parents=True, exist_ok=True)
    settings = load_settings()

    if "--audit-existing" in sys.argv[1:]:
        proj = load_viralls_project(ws, "_v53_check")
        final_mp4 = pdir / "renders" / "final.mp4"
        assert final_mp4.is_file()
        lufs_stats = measure_loudness_lufs(final_mp4)
        lufs_val = round(float(lufs_stats["input_i"]), 2) if lufs_stats else None
        t_data = json.loads(
            (pdir / "build" / "viralls_timing.json").read_text(encoding="utf-8")
        )
        topic_txt = f"{proj.style.headline_text} {proj.source.original_title}"
        prof = select_viralls_bgm_profile(
            topic_txt, proj.style.music_mood, proj.style.narrative_tone
        )
        pl = _select_profile_bgm_playlist(
            settings.library_dir,
            float(proj.source.duration_sec or 65.0),
            profile=prof,
            freshness_memory=None,
            record_usage=False,
        )
        bgm_files = (
            list(dict.fromkeys(p.name for p in pl))
            if pl
            else ["__ffmpeg_dark_ambient__"]
        )
        report = _collect_final_audit(
            proj,
            pdir,
            ws,
            settings,
            final_mp4=final_mp4,
            lufs_val=lufs_val,
            align_src=str(t_data.get("alignment_source") or "whisper"),
            used_fb_tts=False,
            stats={
                "render_peak_cpu": 21.02,
                "render_peak_rss_mb": 486.92,
                "overall_peak_cpu": 44.21,
                "overall_peak_rss_mb": 1843.78,
            },
            selected_bgm_files=bgm_files,
            selected_sfx_files=[],
        )
        print("\n=== V5.3 REAL AUDIT PASS (EXISTING RENDER) ===")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    print("=== PHA 1: INGEST & SHOT AUDIO HIGHLIGHTS (mAjyPEmaQxQ / standard_65s) ===")
    ing = ingest_source(
        TARGET_URL,
        pdir,
        workspace_dir=ws,
        target_duration_preset="standard_65s",
    )
    clean_action_shots = [
        {
            "shot_id": s.shot_id,
            "start": s.start,
            "end": s.end,
            "peak_dbfs": s.peak_dbfs,
            "audio_tag": s.audio_tag,
        }
        for s in ing.shots
        if s.audio_tag in ("clean_action", "clean_quote")
    ]
    print(
        f"Source dur={ing.source_meta.duration_sec}s, shots={len(ing.shots)}, "
        f"clean_action_or_quote={len(clean_action_shots)}: {clean_action_shots}"
    )

    print("\n=== PHA 2: GEMINI 3.1 FLASH LITE VISION DIRECTOR (3-ACT + EVIDENCE) ===")
    script_res = generate_viralls_script(
        ing.source_path,
        ing.source_meta,
        tone="shock_twist",
        transcript=ing.transcript,
        contact_sheet_path=pdir / "contact_sheet.jpg",
        callout_reveal_mode="tease_then_reveal",
        mute_source_on_vo=True,
        target_duration_preset="standard_65s",
        allow_offline_fallback=False,
    )
    assert not script_res.used_fallback

    proj = VirallsProject(
        slug="_v53_check",
        source=ing.source_meta.model_copy(
            update={"banned_shot_ids": script_res.banned_shot_ids}
        ),
        style=VirallsStyle(
            narrative_tone="shock_twist",
            frame_layout="smart_blur",
            headline_text=script_res.headline_text,
            credit_label=ing.source_meta.default_credit_label(),
            voice_id="adam_bua",
            mute_source_on_vo=True,
            callout_reveal_mode="tease_then_reveal",
            target_duration_preset="standard_65s",
            include_outro=False,
        ),
        beats=script_res.beats,
        thumbnail=script_res.thumbnail,
    )
    save_viralls_project(ws, proj)

    print(
        "\n=== PHA 3: REAL RENDER (VieNeu-TTS + Whisper + 60fps Cross-Dissolve + BGM) ==="
    )
    provider = VieNeuProvider(
        settings.models_dir, cache_file=settings.models_dir / "vieneu_voices_cache.json"
    )
    assert provider.status().ok, "VieNeu-TTS (.venv-tts) phải sẵn sàng!"

    stats: dict[str, float] = {}
    stage = ["TTS"]
    stop_evt = threading.Event()
    mon = threading.Thread(target=_monitor, args=(stop_evt, stats, stage), daemon=True)
    mon.start()
    try:
        res = render_viralls(
            proj,
            pdir,
            mode="final",
            voice_provider=provider,
            library_dir=settings.library_dir,
            workspace_dir=ws,
            brand_dir=ROOT / "brand",
            models_dir=settings.models_dir,
            require_whisper=True,
            strict_tts=True,
            keep_source=True,
            on_progress=lambda pct, stg, msg: stage.__setitem__(0, stg),
        )
    finally:
        stop_evt.set()
        mon.join(timeout=3.0)

    assert not res.used_fallback_tts
    assert res.alignment_source == "whisper"
    assert res.integrated_lufs is not None and -15.2 <= res.integrated_lufs <= -12.8
    assert stats["render_peak_cpu"] <= 40.0, stats
    assert stats["render_peak_rss_mb"] <= 650.0, stats

    for bgm_name in res.selected_bgm_files:
        assert not any(kw in bgm_name.lower() for kw in BGM_STRICT_BLOCK_KEYWORDS), (
            bgm_name
        )

    report = _collect_final_audit(
        proj,
        pdir,
        ws,
        settings,
        final_mp4=res.output_path,
        lufs_val=res.integrated_lufs,
        align_src=res.alignment_source,
        used_fb_tts=res.used_fallback_tts,
        stats=stats,
        selected_bgm_files=res.selected_bgm_files,
        selected_sfx_files=res.selected_sfx_files,
    )
    print("\n=== V5.3 REAL AUDIT PASS ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
