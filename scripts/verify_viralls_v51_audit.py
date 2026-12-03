"""Kiểm định thật chống xanh giả Hotfix V5.1 trên video dài 25 phút Martini Official (p-fceEue4uw)."""

from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import httpx  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from hbt.config import load_settings  # noqa: E402
from hbt.pipeline.ffutil import _exe as _ff_exe  # noqa: E402
from hbt.postv.voice import VieNeuProvider  # noqa: E402
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio  # noqa: E402
from hbt.shared.llm.gemini import (  # noqa: E402
    _extract_json_text,
    build_gemini_headers,
    build_gemini_url,
    load_gemini_api_key,
)
from hbt.viralls.ingest import ingest_source  # noqa: E402
from hbt.viralls.models import VIRALLS_AI_MODEL, VirallsProject, VirallsStyle  # noqa: E402
from hbt.viralls.render import (  # noqa: E402
    BGM_DRAMA_BLOCK_KEYWORDS,
    SFX_DRAMA_BLOCK_KEYWORDS,
    render_viralls,
)
from hbt.viralls.storage import save_viralls_project  # noqa: E402
from hbt.viralls.timelock import build_timelock_plan, synthesize_viralls_beats  # noqa: E402
from hbt.viralls.vision_director import generate_viralls_script  # noqa: E402

TARGET_URL = "https://www.youtube.com/watch?v=p-fceEue4uw"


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


def _audit_24frames_with_gemini_vision(sheet_paths: list[Path]) -> dict:
    key = load_gemini_api_key()
    parts: list[dict] = []
    prompt = (
        "Bạn là QA Auditor nghiêm khắc đang soi 24 khung hình dọc 9:16 (đánh số #01..#24, mỗi ô tách "
        "bằng viền xám tối) chia làm 2 ảnh nét cao của một video Shorts về drama xe siêu sang "
        "Koenigsegg (Steve Hamilton nhận chiếc Jesko màu cam gặp sự cố rò dầu thủy lực / lỗi phanh).\n"
        "Mỗi khung 9:16 gồm: Credit '@...' ở trên, hộp tiêu đề tiếng Việt, video ngang 16:9 ở giữa "
        "(tỉ lệ ngang được giữ 97.4%, crop ngang <= 2.6% khi tĩnh; một số beat điểm nhấn dùng zoom "
        "vào vật thể nên có thể cắt cạnh trên/dưới khi đang zoom), và cụm Karaoke 2–5 từ ở dưới.\n"
        "Hãy kiểm tra từng ô #01..#24 và trả về ĐÚNG JSON object:\n"
        "{\n"
        '  "host_frame_indices": [CHỈ ghi số ô (1..24) xuất hiện YouTuber bình luận người Việt (Martini Official) ngồi trong phòng thu trước kệ mô hình xe ô tô đồ chơi màu trắng hoặc logo M / micro bàn; KHÔNG nhầm sang Steve Hamilton / chủ xe đứng cạnh siêu xe],\n'
        '  "chopped_text_frame_indices": [CHỈ ghi số ô (1..24) ở khung tĩnh bị lỗi sai tỉ lệ khung ngang khiến chữ lớn bị XÉN MẤT KÝ TỰ ĐẦU HOẶC CUỐI Ở MÉP TRÁI/PHẢI (VD mất số 1 trong "15/11/2025" thành "/11/2025", hoặc mất chữ ở 2 bên; KHÔNG tính việc chữ "15/11/2025" còn nguyên vẹn gần mép trái và KHÔNG tính mép trên/dưới ở cảnh zoom như "leaking brake fluid")],\n'
        '  "ending_shows_real_story": true/false (true nếu các khung cuối #19..#24 quay cảnh chiếc Jesko màu cam rò dầu / chủ xe Steve kiểm tra xe / buồng lái thay vì quay YouTuber ngồi phòng thu hay tiệc tùng không liên quan),\n'
        '  "notes": "mô tả ngắn"\n'
        "}"
    )
    parts.append({"text": prompt})
    for p in sheet_paths:
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    url = build_gemini_url(VIRALLS_AI_MODEL)
    headers = build_gemini_headers(key)
    with httpx.Client(timeout=45.0) as client:
        resp = client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        raw_txt = data["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(_extract_json_text(raw_txt))


def _run_24frame_vision_audit(video_path: Path, pdir: Path, dur: float) -> Path:
    from hbt.viralls.effects import compute_smart_blur_stage_rect

    _, _, stg_w, stg_h = compute_smart_blur_stage_rect(1080, 1920, 16.0 / 9.0)
    horiz_crop = 1.0 - (stg_w / max(1, stg_h)) / (16.0 / 9.0)
    assert horiz_crop <= 0.04, f"16:9 horizontal crop > 4%: {horiz_crop:.4f}"

    print("\n=== PHA 6: 24-FRAME FULL-TIMELINE VISION AUDIT ===")
    n_frames = 24
    cols, rows = 6, 4
    tw, th, gap = 240, 426, 6
    sheet_w = cols * tw + (cols + 1) * gap
    sheet_h = rows * th + (rows + 1) * gap
    sheet = Image.new("RGB", (sheet_w, sheet_h), (24, 28, 38))

    hi_w, hi_h, hi_gap = 320, 568, 8
    hi_sheets = [
        Image.new("RGB", (4 * hi_w + 5 * hi_gap, 3 * hi_h + 4 * hi_gap), (24, 28, 38))
        for _ in range(2)
    ]

    span = max(1.0, dur - 1.0)
    (pdir / "build").mkdir(parents=True, exist_ok=True)
    for i in range(n_frames):
        ts = round(0.5 + (i / (n_frames - 1)) * span, 2)
        f_png = pdir / "build" / f"audit24_{i:02d}.png"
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
        badge_txt = f"#{i + 1:02d} {int(ts // 60):02d}:{ts % 60:04.1f}"
        with Image.open(f_png) as im:
            rgb = im.convert("RGB")
            tile = rgb.resize((tw, th), Image.Resampling.LANCZOS)
            d = ImageDraw.Draw(tile)
            d.rectangle((4, 4, 128, 24), fill=(11, 13, 18))
            d.text((8, 7), badge_txt, fill=(250, 204, 21))
            sheet.paste(
                tile, (gap + (i % cols) * (tw + gap), gap + (i // cols) * (th + gap))
            )
            tile.close()

            hi_tile = rgb.resize((hi_w, hi_h), Image.Resampling.LANCZOS)
            hd = ImageDraw.Draw(hi_tile)
            hd.rectangle((6, 6, 152, 30), fill=(11, 13, 18))
            hd.text((10, 10), badge_txt, fill=(250, 204, 21))
            si = i // 12
            li = i % 12
            hi_sheets[si].paste(
                hi_tile,
                (
                    hi_gap + (li % 4) * (hi_w + hi_gap),
                    hi_gap + (li // 4) * (hi_h + hi_gap),
                ),
            )
            hi_tile.close()
            rgb.close()

    audit_sheet = pdir / "v51_full_audit_24frames.jpg"
    sheet.save(audit_sheet, format="JPEG", quality=88)
    sheet.close()

    hi_paths: list[Path] = []
    for idx, hs in enumerate(hi_sheets, start=1):
        hp = pdir / "build" / f"audit24_hi_p{idx}.jpg"
        hs.save(hp, format="JPEG", quality=88)
        hs.close()
        hi_paths.append(hp)
    print(
        f"Saved 24-frame full audit sheet -> {audit_sheet} (horiz_crop={horiz_crop * 100:.2f}%)"
    )

    vision_audit = _audit_24frames_with_gemini_vision(hi_paths)
    print(
        f"Gemini Vision 24-frame audit: {json.dumps(vision_audit, ensure_ascii=False)}"
    )
    assert vision_audit.get("host_frame_indices") == [], (
        f"Host leaked in frames: {vision_audit}"
    )
    assert vision_audit.get("chopped_text_frame_indices") == [], (
        f"Edge text chopped in frames: {vision_audit}"
    )
    assert vision_audit.get("ending_shows_real_story") is True
    return audit_sheet


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    ws = ROOT / "workspace"
    pdir = ws / "viralls" / "_v51_check"
    pdir.mkdir(parents=True, exist_ok=True)
    settings = load_settings()

    if "--audit-only" in sys.argv[1:]:
        final_mp4 = pdir / "renders" / "final.mp4"
        assert final_mp4.is_file(), f"Missing {final_mp4}"
        pdata = json.loads(
            subprocess.check_output(
                [
                    _ff_exe("ffprobe"),
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "json",
                    str(final_mp4),
                ],
                text=True,
            )
        )
        dur = float(pdata["format"]["duration"])
        print(f"Audit-only mode on {final_mp4} (dur={dur:.2f}s)")
        _run_24frame_vision_audit(final_mp4, pdir, dur)
        print("\nALL V5.1 ANTI-FAKE-GREEN AUDIT CHECKS PASSED!")
        return

    print("=== PHA 1 & 2: CLIMAX-FIRST INGEST & SHOT DETECTION (p-fceEue4uw) ===")
    ing = ingest_source(
        TARGET_URL,
        pdir,
        workspace_dir=ws,
        target_duration_preset="standard_65s",
    )
    segs = ing.selected_segments or ing.source_meta.selected_segments
    shots = ing.shots or ing.source_meta.shots
    print(
        f"Source orig={ing.source_meta.original_duration_sec:.1f}s -> "
        f"stitched={ing.source_meta.duration_sec:.2f}s, segments={len(segs)}, shots={len(shots)}"
    )
    print(f"Climax facts ({len(ing.climax_facts)}):")
    for f in ing.climax_facts:
        print(f"  * {f}")
    for i, s in enumerate(segs, start=1):
        print(
            f"  S{i:02d} | orig={s.orig_start:6.1f}..{s.orig_end:6.1f}s | "
            f"local={s.local_start:5.2f}..{s.local_end:5.2f}s | {s.chapter_title} | {s.reason}"
        )

    assert len(shots) >= 12, f"Expected >=12 shots, got {len(shots)}"
    assert len(ing.climax_facts) >= 2, "Missing climax_facts in 75%-95%"
    # Hai đoạn cuối phải chạm vùng sự cố thực tế 21:20–22:50 (1280..1370s)
    tail_covers_disaster = any(
        max(s.orig_start, 1280.0) < min(s.orig_end, 1370.0) for s in segs[-2:]
    )
    assert tail_covers_disaster, (
        f"Last 2 segments missed 21:20–22:50 (1280..1370s): {segs[-2:]}"
    )

    print("\n=== PHA 3: SHOT-LEVEL VISION DIRECTOR (gemini-3.1-flash-lite) ===")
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
    assert script_res.used_fallback is False
    banned_set = {s.upper() for s in script_res.banned_shot_ids}
    print(
        f"Model={script_res.model}, beats={len(script_res.beats)}, "
        f"banned_shots={sorted(banned_set)}"
    )
    assert len(banned_set) >= 1, "Vision audit must ban host talking-head shots!"

    for b in script_res.beats:
        print(
            f"  {b.id} | {b.beat_role:6s} | shots={b.shot_ids} | {b.src_start:5.2f}..{b.src_end:5.2f}s | "
            f"fx={b.impact_fx:18s} | focus={b.focus_shot_id}:{b.focus_subject!r} | {b.voice}"
        )

    # Kiểm tra 2 beat cuối nêu >= 2 sự cố cụ thể
    tail_txt = " ".join(b.voice.lower() for b in script_res.beats[-2:])
    failure_hits = sum(
        1
        for k in (
            "regera",
            "jesko",
            "6 km",
            "6km",
            "24",
            "dầu",
            "thủy lực",
            "điện",
            "phanh",
            "93",
        )
        if k in tail_txt
    )
    assert failure_hits >= 2, f"Last 2 beats lack >=2 concrete failures: {tail_txt}"

    src_saved = ing.source_meta.model_copy(
        update={
            "auto_cleanup_source": False,
            "banned_shot_ids": script_res.banned_shot_ids,
        }
    )
    proj = VirallsProject(
        slug="_v51_check",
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

    print("\n=== PHA 4: REAL VIENEU-TTS + TIME-LOCK AUDIT ===")
    provider = VieNeuProvider(
        settings.models_dir, cache_file=settings.models_dir / "vieneu_voices_cache.json"
    )
    assert provider.status().ok, f"VieNeu-TTS not ready: {provider.status().note}"

    tts_res, tts_fb = synthesize_viralls_beats(
        proj.beats,
        pdir / "build" / "tts",
        voice_id=proj.style.voice_id,
        voice_speed=proj.style.voice_speed,
        voice_provider=provider,
        models_dir=settings.models_dir,
        allow_fallback=False,
        strict_tts=True,
    )
    assert tts_fb is False, "VieNeu fell back unexpectedly!"

    plan_check = build_timelock_plan(
        proj.beats,
        proj.source.duration_sec,
        {k: d for k, (_p, d) in tts_res.items()},
        voice_wavs={k: p for k, (p, _d) in tts_res.items()},
        shots=shots,
        banned_shot_ids=script_res.banned_shot_ids,
        selected_segments=segs,
    )
    banned_intervals = [
        (s.start, s.end, s.shot_id) for s in shots if s.shot_id.upper() in banned_set
    ]
    overlap_with_banned = 0.0
    used_all_shots: list[str] = []
    for lb in plan_check.beats:
        if lb.impact_fx != "none":
            assert lb.is_single_shot is True, f"Zoom on multi-shot beat {lb.beat_id}!"
            assert lb.focus_shot_id and lb.focus_shot_id.upper() not in banned_set
            assert bool(lb.focus_subject.strip()), (
                f"Missing focus_subject on {lb.beat_id}"
            )
        for cl in lb.shot_clips:
            used_all_shots.append(cl.shot_id.upper())
            assert cl.shot_id.upper() not in banned_set
            for bs, be, _bid in banned_intervals:
                overlap_with_banned += max(
                    0.0, min(cl.src_end, be) - max(cl.src_start, bs)
                )

    assert overlap_with_banned_s == 0.0 if False else overlap_with_banned == 0.0, (
        f"Banned overlap detected: {overlap_with_banned}s"
    )
    assert any(lb.impact_fx != "none" for lb in plan_check.beats), (
        "Expected >= 1 beat passing Single-Shot Zoom Lock!"
    )
    assert len(used_all_shots) == len(set(used_all_shots)), (
        f"Duplicate shot IDs: {used_all_shots}"
    )
    last_voiced = [b for b in plan_check.beats if b.voice_wav_path is not None][-1]
    tail_pad = round(last_voiced.duration_sec - last_voiced.voice_dur_sec, 3)
    print(f"overlap_with_banned_s={overlap_with_banned}, tail_pad={tail_pad}s")
    assert tail_pad >= 0.35

    print(
        "\n=== PHA 5: REAL RENDER (VIENEU + WHISPER + WIN32 + FFPROBE + DRAMA AUDIO) ==="
    )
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
            require_whisper=True,
            strict_tts=True,
            keep_source=True,
            generate_packaging=False,
            on_progress=lambda _p, st, _m: stage.__setitem__(0, st),
        )
    finally:
        stop_evt.set()
        mon.join(timeout=2.0)

    assert res.used_fallback_tts is False
    assert res.alignment_source == "whisper", (
        f"Expected whisper, got {res.alignment_source}"
    )
    print(f"BGM used: {res.selected_bgm_files}")
    print(f"SFX used: {res.selected_sfx_files}")
    assert len(res.selected_sfx_files) >= 1, "Expected >= 1 clean drama SFX triggered!"
    for fn in res.selected_bgm_files:
        low_fn = fn.lower()
        assert not any(bad in low_fn for bad in BGM_DRAMA_BLOCK_KEYWORDS), (
            f"Bad BGM: {fn}"
        )
    for fn in res.selected_sfx_files:
        low_fn = fn.lower()
        assert not any(bad in low_fn for bad in SFX_DRAMA_BLOCK_KEYWORDS), (
            f"Bad SFX: {fn}"
        )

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
    assert 55.0 <= dur <= 85.0
    assert vstream["width"] == 1080 and vstream["height"] == 1920
    assert vstream["r_frame_rate"] == "60/1"
    assert vstream["pix_fmt"] == "yuv420p"
    assert int(astream["sample_rate"]) == 48000
    assert drift_ms <= 50.0
    assert -15.0 <= lufs <= -13.0
    assert stats["render_peak_cpu"] <= 40.0
    assert stats["render_peak_rss_mb"] <= 650.0

    _run_24frame_vision_audit(res.output_path, pdir, dur)
    print("\nALL V5.1 ANTI-FAKE-GREEN AUDIT CHECKS PASSED!")


if __name__ == "__main__":
    main()
