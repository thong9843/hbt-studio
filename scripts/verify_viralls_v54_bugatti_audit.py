"""Kiểm định thật chống xanh giả Packet V5.4 trên video Bugatti `NBXXv3YL9Zk`."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import numpy as np
from hbt.config import load_settings
from hbt.pipeline.ffutil import _exe as _ff_exe
from hbt.postv.voice import VieNeuProvider
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.viralls.effects import (
    KaraokeWord,
    VirallsOverlayBank,
    chunk_karaoke_words,
    compose_frame_with_camera,
    draw_freeze_red_callout,
)
from hbt.viralls.ingest import ingest_source
from hbt.viralls.models import VirallsProject, VirallsStyle
from hbt.viralls.render import (
    BGM_STRICT_BLOCK_KEYWORDS,
    _load_audio_index_entries,
    render_viralls,
    select_viralls_bgm_profile,
)
from hbt.viralls.storage import save_viralls_project
from hbt.viralls.timelock import build_timelock_plan
from hbt.viralls.tts_pronunciation import normalize_viralls_tts_text
from hbt.viralls.vision_director import (
    _sample_shot_mid_tile,
    compute_three_act_stats,
    generate_viralls_script,
    is_white_logo_slide_tile,
)
from PIL import Image, ImageDraw

TARGET_URL = "https://www.youtube.com/watch?v=NBXXv3YL9Zk"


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
            d.text((8, 7), badge_txt, fill=(246, 200, 95))
            sheet.paste(
                tile, (gap + (i % cols) * (tw + gap), gap + (i // cols) * (th + gap))
            )
            tile.close()
    sheet.save(out_png, format="PNG")
    sheet.close()
    return out_png


def _render_callout_preview_png(
    src_video: Path,
    proj: VirallsProject,
    out_png: Path,
    *,
    brand_dir: Path,
) -> Path:
    """Dựng 1 khung 1080x1920 riêng có Spotlight HUD 4x + khung Editorial để kiểm mắt."""
    hero = next(
        (
            b
            for b in proj.beats
            if b.impact_fx != "none"
            and not any(
                sid in (proj.source.banned_shot_ids or []) for sid in b.shot_ids
            )
        ),
        proj.beats[min(2, len(proj.beats) - 1)],
    )
    t_sample = round((hero.src_start + hero.src_end) / 2.0, 2)
    ff = _ff_exe("ffmpeg")
    pr = subprocess.run(
        [
            ff,
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            f"{t_sample:.2f}",
            "-i",
            str(src_video),
            "-frames:v",
            "1",
            "-vf",
            "scale=1280:-2:flags=bilinear",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    )
    # Lấy kích thước thật bằng ffprobe để reshape chính xác
    probe_pr = subprocess.run(
        [
            _ff_exe("ffprobe"),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "json",
            str(src_video),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    v_meta = json.loads(probe_pr.stdout)["streams"][0]
    sw, sh = int(v_meta["width"]), int(v_meta["height"])
    rw = 1280
    rh = round(rw * (sh / max(1, sw)))
    if rh % 2 == 1:
        rh -= 1
    need = rw * rh * 3
    if len(pr.stdout) < need:
        raise RuntimeError("Không trích được frame xem trước callout")
    src_rgb = np.frombuffer(pr.stdout[:need], dtype=np.uint8).reshape((rh, rw, 3))

    focus_xy = hero.focus_xy if hero.focus_xy != (0.5, 0.5) else (0.52, 0.54)
    topic_str = (
        f"{proj.style.headline_text or ''} {proj.source.original_title or ''}".strip()
    )
    bank = VirallsOverlayBank(
        proj.style,
        width=1080,
        height=1920,
        brand_dir=brand_dir,
        src_aspect=rw / max(1, rh),
        topic_text=topic_str,
    )
    frame_img, projected_focus = compose_frame_with_camera(
        src_rgb,
        width=1080,
        height=1920,
        frame_layout=proj.style.frame_layout,
        headline_bar=bank.headline_bar,
        headline_y=bank.headline_y,
        focus_xy=focus_xy,
        scale=1.08,
        bg_overlay_rgb=bank.bg_overlay_rgb,
        bezel_overlay=bank.bezel_overlay,
    )
    drawn = draw_freeze_red_callout(
        frame_img,
        focus_xy=projected_focus,
        callout_text="",
        progress=1.0,
        safe_zone=bank.safe_zone,
        brand_dir=brand_dir,
        custom_overlay=bank.custom_callout_overlay,
        use_screen_blend=bank.callout_use_screen,
    )
    frame_img.close()
    drawn.paste(bank.credit_badge, bank.credit_xy, bank.credit_badge)
    if bank.smart_blur_headline is not None:
        drawn.paste(
            bank.smart_blur_headline,
            bank.smart_blur_headline_xy,
            bank.smart_blur_headline,
        )
    if bank.watermark is not None:
        drawn.paste(bank.watermark, bank.watermark_xy, bank.watermark)
    sample_words = [
        KaraokeWord(text=tok, start_s=i * 0.25, end_s=(i + 1) * 0.25)
        for i, tok in enumerate(["Kiểm", "chứng", "tâm", "điểm", "Spotlight"])
    ]
    sample_phrases = chunk_karaoke_words(sample_words)
    k_res = bank.get_karaoke_overlay(sample_phrases, 0.55)
    if k_res is not None:
        k_pill, k_xy = k_res
        drawn.paste(k_pill, k_xy, k_pill)
    drawn.save(out_png, format="PNG")
    drawn.close()
    return out_png


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    ws = ROOT / "workspace"
    pdir = ws / "viralls" / "_v54_bugatti_check"
    if pdir.exists():
        shutil.rmtree(pdir / "build", ignore_errors=True)
    pdir.mkdir(parents=True, exist_ok=True)
    settings = load_settings()

    print(
        "=== PHA 1: INGEST & SINGLE-STORY LOCK + SHOT AUDIO HIGHLIGHTS (NBXXv3YL9Zk) ==="
    )
    ing = ingest_source(
        TARGET_URL,
        pdir,
        workspace_dir=ws,
        target_duration_preset="standard_65s",
    )
    print(f"selected_story_chapter={ing.selected_story_chapter!r}")
    print(f"selected_segments={[s.model_dump() for s in ing.selected_segments]}")
    assert ing.selected_story_chapter.strip(), (
        "Phải khóa 1 câu chuyện cho video Listicle 15 sự thật!"
    )
    assert not any(s.audio_tag == "clean_quote" for s in ing.shots), (
        "Video voiceover essay cấm tuyệt đối gắn nhãn clean_quote!"
    )

    print(
        "\n=== PHA 2: GEMINI 3.1 FLASH LITE VISION DIRECTOR (1-TO-1 TRANSCRIPT MATCH) ==="
    )
    script_res = generate_viralls_script(
        ing.source_path,
        ing.source_meta,
        tone="shock_twist",
        transcript=ing.transcript,
        contact_sheet_path=pdir / "contact_sheet.jpg",
        callout_reveal_mode="off",
        mute_source_on_vo=True,
        target_duration_preset="standard_65s",
        allow_offline_fallback=False,
    )
    assert not script_res.used_fallback

    proj = VirallsProject(
        slug="_v54_bugatti_check",
        source=ing.source_meta.model_copy(
            update={
                "shots": script_res.shots or ing.source_meta.shots,
                "banned_shot_ids": script_res.banned_shot_ids,
            }
        ),
        style=VirallsStyle(
            narrative_tone="shock_twist",
            frame_layout="smart_blur",
            headline_text=script_res.headline_text,
            credit_label=ing.source_meta.default_credit_label(),
            voice_id="adam_bua",
            bgm_track="auto",
            mute_source_on_vo=True,
            callout_reveal_mode="off",
            target_duration_preset="standard_65s",
            include_outro=False,
        ),
        beats=script_res.beats,
        thumbnail=script_res.thumbnail,
    )
    save_viralls_project(ws, proj)

    print(
        "\n=== PHA 3: REAL RENDER (VieNeu-TTS + Whisper + Editorial 60fps + Smart BGM) ==="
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

    # Kiểm tra BGM metadata từ library/music/index.json (tuyệt đối không lọt nhạc hài/comic)
    idx_entries = _load_audio_index_entries(
        settings.library_dir / "music" / "index.json"
    )
    bgm_meta_list = []
    for bgm_name in res.selected_bgm_files:
        row = idx_entries.get(bgm_name.lower(), {})
        bgm_meta_list.append(row)
        hay = (
            f"{bgm_name} {row.get('title', '')} {' '.join(row.get('moods') or [])} "
            f"{' '.join(row.get('tags') or [])}"
        ).lower()
        assert not any(kw in hay for kw in BGM_STRICT_BLOCK_KEYWORDS), (bgm_name, row)

    # Kiểm tra orphan single-word Karaoke chunks == 0
    timing_file = pdir / "build" / "viralls_timing.json"
    t_data = json.loads(timing_file.read_text(encoding="utf-8"))
    words = [KaraokeWord(**w) for w in t_data.get("words", [])]
    phrases = chunk_karaoke_words(words)
    orphan_chunks = [[w.text for w in p.words] for p in phrases if len(p.words) <= 1]
    assert len(orphan_chunks) == 0, f"Phát hiện cụm 1 từ mồ côi: {orphan_chunks}"

    # Kiểm tra source voice leak events == 0
    shot_map = {s.shot_id.upper(): s for s in proj.source.shots}
    wav_durs = {}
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
        shots=proj.source.shots,
        banned_shot_ids=proj.source.banned_shot_ids,
        selected_segments=proj.source.selected_segments,
    )
    leak_beats = []
    for b in plan.beats:
        if b.orig_audio_mode == "pause_listen":
            for sid in b.shot_ids:
                sh = shot_map.get(sid.upper())
                if sh is not None and sh.audio_tag != "clean_action":
                    leak_beats.append((b.beat_id, sid, sh.audio_tag))
    assert len(leak_beats) == 0, f"Lọt giọng gốc: {leak_beats}"
    assert all(b.impact_fx != "freeze_red_callout" for b in plan.beats)

    # Kiểm tra Global Unique Shot & Cluster Lock, chặn slide trắng logo & 0 beat câm
    seen_shot_ids: set[str] = set()
    dup_shots: list[str] = []
    seen_clusters: set[str] = set()
    dup_clusters: list[str] = []
    white_logo_shots: list[str] = []
    silent_dead_beats = [
        b.beat_id
        for b in plan.beats
        if not (b.voice or "").strip()
        and b.orig_audio_mode == "mute"
        and b.evidence_mode != "sfx_evidence"
    ]
    for b in plan.beats:
        for sid in b.shot_ids:
            u_sid = sid.upper()
            if u_sid in seen_shot_ids:
                dup_shots.append(u_sid)
            else:
                seen_shot_ids.add(u_sid)
                sh = shot_map.get(u_sid)
                if sh is not None:
                    tile = _sample_shot_mid_tile(ing.source_path, sh.mid, 240, 136)
                    try:
                        if is_white_logo_slide_tile(tile):
                            white_logo_shots.append(u_sid)
                    finally:
                        tile.close()
        beat_clusters = {
            (shot_map[sid.upper()].visual_cluster_id or sid.upper()).upper()
            for sid in b.shot_ids
            if sid.upper() in shot_map
        }
        for cid in beat_clusters:
            if cid in seen_clusters:
                dup_clusters.append(cid)
            else:
                seen_clusters.add(cid)

    assert len(dup_shots) == 0, f"Lặp shot_id: {dup_shots}"
    assert len(dup_clusters) == 0, f"Lặp cụm hình ảnh dHash: {dup_clusters}"
    assert len(white_logo_shots) == 0, f"Lọt slide trắng logo: {white_logo_shots}"
    assert len(silent_dead_beats) == 0, f"Tồn tại beat câm chết: {silent_dead_beats}"
    assert len(res.overlays_used) >= 2, (
        f"Chưa nạp đủ overlay Google Flow: {res.overlays_used}"
    )

    # Lưu bản copy đúng tên yêu cầu V5.4 + dựng lưới 24 khung + ảnh preview Callout 4x HUD
    out_named_mp4 = pdir / "v54_bugatti_final.mp4"
    shutil.copy2(res.output_path, out_named_mp4)

    probe = _probe_av_streams(out_named_mp4)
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

    grid_png = _build_audit_grid(
        out_named_mp4, pdir / "v54_bugatti_audit_grid.png", v_dur
    )
    callout_png = _render_callout_preview_png(
        ing.source_path,
        proj,
        pdir / "v54_callout_preview.png",
        brand_dir=ROOT / "brand",
    )

    sample_tts_pairs = [
        {
            "beat_id": b.id,
            "karaoke_text": b.voice,
            "tts_text": normalize_viralls_tts_text(b.voice),
        }
        for b in proj.beats
        if (b.voice or "").strip()
    ][:5]

    report = {
        "output_mp4": str(out_named_mp4),
        "audit_grid_png": str(grid_png),
        "callout_preview_png": str(callout_png),
        "selected_story_chapter": ing.selected_story_chapter,
        "selected_segments": [s.model_dump() for s in ing.selected_segments],
        "callout_reveal_mode": proj.style.callout_reveal_mode,
        "repeated_shot_ids": len(dup_shots),
        "repeated_visual_cluster_beats": len(dup_clusters),
        "white_logo_slides_used": len(white_logo_shots),
        "silent_dead_beats": len(silent_dead_beats),
        "overlays_used": list(res.overlays_used),
        "source_voice_leak_events": len(leak_beats),
        "orphan_single_word_chunks": len(orphan_chunks),
        "total_karaoke_phrases": len(phrases),
        "min_words_per_phrase": min((len(p.words) for p in phrases), default=0),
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
        "integrated_lufs": res.integrated_lufs,
        "alignment_source": res.alignment_source,
        "used_fallback_tts": res.used_fallback_tts,
        "resources": stats,
        "three_act_stats": compute_three_act_stats(
            plan.beats, proj.style.target_duration_preset
        ),
        "bgm": {
            "profile": select_viralls_bgm_profile(
                f"{proj.style.headline_text} {proj.source.original_title}",
                proj.style.music_mood,
                proj.style.narrative_tone,
            ),
            "files": res.selected_bgm_files,
            "metadata": bgm_meta_list,
        },
        "beats_summary": [
            {
                "beat_id": b.beat_id,
                "beat_role": b.beat_role,
                "shot_ids": b.shot_ids,
                "clusters": [
                    shot_map[s.upper()].visual_cluster_id
                    for s in b.shot_ids
                    if s.upper() in shot_map
                ],
                "voice": b.voice,
                "visual_match": b.visual_match,
                "orig_audio_mode": b.orig_audio_mode,
                "impact_fx": b.impact_fx,
            }
            for b in plan.beats
        ],
        "sample_tts_pronunciation": sample_tts_pairs,
    }
    rep_path = pdir / "v54_bugatti_audit_report.json"
    rep_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n=== V5.4 BUGATTI REAL AUDIT PASS ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
