"""Kiểm định thật Packet V5 trên video dài 25 phút Martini Official (p-fceEue4uw)."""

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

from PIL import Image, ImageDraw  # noqa: E402

from hbt.config import load_settings  # noqa: E402
from hbt.pipeline.ffutil import _exe as _ff_exe  # noqa: E402
from hbt.postv.voice import SynthItem, VieNeuProvider, VoiceInfo, VoiceStatus  # noqa: E402
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic  # noqa: E402
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio  # noqa: E402
from hbt.viralls.ingest import ingest_source  # noqa: E402
from hbt.viralls.models import VirallsProject, VirallsStyle  # noqa: E402
from hbt.viralls.render import render_viralls  # noqa: E402
from hbt.viralls.storage import save_viralls_project  # noqa: E402
from hbt.viralls.timelock import build_timelock_plan, synthesize_viralls_beats  # noqa: E402
from hbt.viralls.vision_director import generate_viralls_script  # noqa: E402

TARGET_URL = "https://www.youtube.com/watch?v=p-fceEue4uw"


class _FallbackVoice:
    def status(self) -> VoiceStatus:
        return VoiceStatus(True, True)

    def list_voices(self) -> list[VoiceInfo]:
        return [VoiceInfo(id="adam_bua", label="Adam bựa")]

    def synthesize(self, text: str, voice_id: str) -> bytes:
        _ = text, voice_id
        return b""

    def synthesize_many(self, items: list[SynthItem], on_item=None) -> None:
        _ = on_item
        for it in items:
            write_fallback_speech_wav_atomic(
                it.out, it.text, sample_rate=24000, audible=True
            )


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
        if "whisper" not in stage[0].lower():
            r_cpu = max(r_cpu, cpu)
            r_rss = max(r_rss, rss)
        prev_t, prev_w = cur_t, now_w
    stats["render_peak_cpu"] = round(r_cpu, 2)
    stats["overall_peak_cpu"] = round(o_cpu, 2)
    stats["render_peak_rss_mb"] = round(r_rss, 2)
    stats["overall_peak_rss_mb"] = round(o_rss, 2)


def main() -> None:
    ws = ROOT / "workspace"
    pdir = ws / "viralls" / "_v5_check"
    pdir.mkdir(parents=True, exist_ok=True)
    settings = load_settings()

    print("=== PHA 1 & 2: MULTI-SEGMENT INGEST (p-fceEue4uw) ===")
    ing = ingest_source(
        TARGET_URL,
        pdir,
        workspace_dir=ws,
        target_duration_preset="standard_65s",
    )
    segs = ing.selected_segments or ing.source_meta.selected_segments
    print(
        f"Source duration orig={ing.source_meta.original_duration_sec:.1f}s -> "
        f"stitched={ing.source_meta.duration_sec:.2f}s, segments={len(segs)}"
    )
    for i, s in enumerate(segs, start=1):
        print(
            f"  S{i:02d} | orig={s.orig_start:6.1f}..{s.orig_end:6.1f}s | "
            f"local={s.local_start:5.2f}..{s.local_end:5.2f}s | {s.chapter_title} | {s.reason}"
        )

    assert len(segs) >= 5, f"Expected >=5 segments, got {len(segs)}"
    assert any(s.orig_start < 300.0 for s in segs), "Missing opening segment (0-5 min)"
    assert any(720.0 <= s.orig_start <= 1080.0 for s in segs), (
        "Missing confrontation segment (12-18 min)"
    )
    assert any(s.orig_start >= 1140.0 for s in segs), (
        "Missing ending disaster segment (> 19 min)"
    )

    print("\n=== PHA 3: AI VISION DIRECTOR (gemini-3.1-flash-lite, standard_65s) ===")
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
    print(
        f"Model={script_res.model}, used_fallback={script_res.used_fallback}, "
        f"beats={len(script_res.beats)}, headline={script_res.headline_text!r}"
    )
    assert script_res.used_fallback is False
    for b in script_res.beats:
        print(
            f"  {b.id} | {b.beat_role:6s} | {b.src_start:5.2f}..{b.src_end:5.2f}s | "
            f"fx={b.impact_fx:18s} | focus={b.focus_xy} | {b.voice}"
        )

    full_txt = " ".join(b.voice.lower() for b in script_res.beats)
    assert any(
        k in full_txt
        for k in (
            "thanos",
            "ceo",
            "christian",
            "đấu khẩu",
            "chỉ trích",
            "tranh cãi",
            "tuyên chiến",
            "bịt miệng",
            "mâu thuẫn",
            "khiếu nại",
        )
    ), f"Missing CEO/Thanos conflict in script: {full_txt}"
    assert any(
        k in full_txt
        for k in ("regera", "jesko", "lỗi", "hỏng", "dầu", "nhận xe", "thảm họa")
    ), f"Missing car delivery disaster outcome in script: {full_txt}"
    for b in script_res.beats:
        if b.voice.strip() and b.orig_audio_mode != "pause_listen":
            assert b.orig_audio_mode == "mute", (
                f"Voiced beat {b.id} not muted: {b.orig_audio_mode}"
            )

    src_saved = ing.source_meta.model_copy(update={"auto_cleanup_source": False})
    proj = VirallsProject(
        slug="_v5_check",
        source=src_saved,
        style=VirallsStyle(
            narrative_tone="shock_twist",
            frame_layout="smart_blur",
            headline_text=script_res.headline_text,
            credit_label=src_saved.default_credit_label(),
            voice_id="adam_bua",
            include_outro=False,
            mute_source_on_vo=True,
            callout_reveal_mode="tease_then_reveal",
            target_duration_preset="standard_65s",
        ),
        beats=script_res.beats,
        thumbnail=script_res.thumbnail,
    )
    save_viralls_project(ws, proj)

    provider = VieNeuProvider(
        settings.models_dir, cache_file=settings.models_dir / "vieneu_voices_cache.json"
    )
    if not provider.status().ok:
        print("VieNeu server chua bat -> dung _FallbackVoice cho render check")
        provider = _FallbackVoice()  # type: ignore[assignment]

    # Kiểm tra tail_pad beat cuối
    tts_res, _ = synthesize_viralls_beats(
        proj.beats,
        pdir / "build" / "tts",
        voice_id=proj.style.voice_id,
        voice_speed=proj.style.voice_speed,
        voice_provider=provider,
        models_dir=settings.models_dir,
    )
    plan_check = build_timelock_plan(
        proj.beats,
        proj.source.duration_sec,
        {k: d for k, (_p, d) in tts_res.items()},
        voice_wavs={k: p for k, (p, _d) in tts_res.items()},
    )
    last_voiced = [b for b in plan_check.beats if b.voice_wav_path is not None][-1]
    tail_pad = round(last_voiced.duration_sec - last_voiced.voice_dur_sec, 3)
    print(f"Last voiced beat {last_voiced.beat_id} tail_pad={tail_pad}s")
    assert tail_pad >= 0.35, f"Tail pad too short: {tail_pad}"

    print("\n=== PHA 4: RENDER 60FPS + WIN32 RESOURCE + FFPROBE CHECK ===")
    stop_evt = threading.Event()
    stats: dict[str, float] = {}
    stage = ["init"]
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
            models_dir=settings.models_dir,
            keep_source=True,
            generate_packaging=False,
            on_progress=lambda _p, st, _m: stage.__setitem__(0, st),
        )
    finally:
        stop_evt.set()
        mon.join(timeout=2.0)

    probe_raw = subprocess.check_output(
        [
            _ff_exe("ffprobe"),
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,r_frame_rate,pix_fmt,sample_rate,duration",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(res.output_path),
        ],
        text=True,
    )
    pdata = json.loads(probe_raw)
    vstream = next(s for s in pdata["streams"] if s["codec_type"] == "video")
    astream = next(s for s in pdata["streams"] if s["codec_type"] == "audio")
    dur = float(pdata["format"]["duration"])
    drift_ms = (
        abs(
            float(vstream.get("duration") or dur)
            - float(astream.get("duration") or dur)
        )
        * 1000.0
    )
    lufs = float(res.integrated_lufs or -99.0)
    print(
        f"FFprobe: {vstream['width']}x{vstream['height']} @ {vstream['r_frame_rate']} "
        f"{vstream['pix_fmt']}, aac {astream['sample_rate']}Hz, dur={dur:.2f}s, "
        f"drift={drift_ms:.1f}ms, LUFS={lufs:.2f}"
    )
    print(f"Resources: {stats}")

    assert 55.0 <= dur <= 85.0, f"Output duration out of 55..85s: {dur}"
    assert vstream["width"] == 1080 and vstream["height"] == 1920
    assert vstream["r_frame_rate"] == "60/1"
    assert vstream["pix_fmt"] == "yuv420p"
    assert int(astream["sample_rate"]) == 48000
    assert drift_ms <= 50.0
    assert -15.5 <= lufs <= -12.5
    assert stats["render_peak_cpu"] <= 40.0
    assert stats["render_peak_rss_mb"] <= 650.0

    # Trích 6 khung từ final.mp4 -> v5_frames_check.png (3x2)
    sample_ts = [round(dur * r, 2) for r in (0.04, 0.22, 0.42, 0.62, 0.80, 0.94)]
    tiles: list[Image.Image] = []
    for i, ts in enumerate(sample_ts):
        f_png = pdir / "build" / f"v5_f{i}.png"
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(res.output_path),
                "-frames:v",
                "1",
                str(f_png),
            ],
            timeout=20.0,
        )
        with Image.open(f_png) as im:
            tile = im.convert("RGB").resize((360, 640), Image.Resampling.LANCZOS)
            d = ImageDraw.Draw(tile)
            d.rectangle((8, 8, 125, 34), fill=(11, 13, 18))
            d.text((14, 14), f"t={ts:.2f}s", fill=(250, 204, 21))
            tiles.append(tile)
    sheet = Image.new("RGB", (360 * 3, 640 * 2), (11, 13, 18))
    for i, t in enumerate(tiles):
        sheet.paste(t, ((i % 3) * 360, (i // 3) * 640))
        t.close()
    sheet_path = pdir / "v5_frames_check.png"
    sheet.save(sheet_path)
    sheet.close()
    print(f"Saved 6-frame verification sheet -> {sheet_path}")
    print("\nALL V5 LONGFORM GATE CHECKS PASSED!")


if __name__ == "__main__":
    main()
