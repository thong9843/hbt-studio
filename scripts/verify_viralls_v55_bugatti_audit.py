"""Kiểm định thật chống xanh giả Packet V5.5 trên video Bugatti `NBXXv3YL9Zk`."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import wave
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from hbt.config import load_settings
from hbt.pipeline.ffutil import _exe as _ff_exe
from hbt.postv.voice import VieNeuProvider
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.viralls.broll import resolve_viralls_wikimedia_broll
from hbt.viralls.effects import (
    KaraokeWord,
    chunk_karaoke_words,
    compute_karaoke_word_coverage,
)
from hbt.viralls.ingest import ingest_source
from hbt.viralls.models import ScriptMeta, VirallsProject, VirallsStyle
from hbt.viralls.render import (
    BGM_STRICT_BLOCK_KEYWORDS,
    _load_audio_index_entries,
    render_viralls,
    select_viralls_bgm_profile,
)
from hbt.viralls.storage import save_viralls_project
from hbt.viralls.timelock import build_timelock_plan, compute_max_visual_cluster_hold_s
from hbt.viralls.tts_pronunciation import normalize_viralls_tts_text
from hbt.viralls.vision_director import (
    _sample_shot_mid_tile,
    compute_three_act_stats,
    generate_viralls_script,
    is_white_logo_slide_tile,
)
from PIL import Image, ImageDraw

TARGET_URL = "https://www.youtube.com/watch?v=NBXXv3YL9Zk"
CONTEXT_NOTES = (
    "Tập trung câu chuyện Bugatti tại Việt Nam: chiếc Veyron hai tông màu đen-đỏ "
    "của Minh Nhựa sang tay ông Đặng Lê Nguyên Vũ và sơn lại màu trắng năm 2018; "
    "so sánh Campuchia và màn nhóm YouTuber Việt Nhết TV tự chế chiếc Bugatti Chiron 600 triệu "
    "đến lúc hoàn thiện lăn bánh."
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
    shutil.rmtree(tmp_dir, ignore_errors=True)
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


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    ws = ROOT / "workspace"
    pdir = ws / "viralls" / "_v55_bugatti_check"
    if pdir.exists():
        shutil.rmtree(pdir / "build", ignore_errors=True)
    pdir.mkdir(parents=True, exist_ok=True)
    settings = load_settings()

    print("=== PHA 1: CONTINUOUS SHORT-CHAPTER INGEST (NBXXv3YL9Zk) ===")
    ing = ingest_source(
        TARGET_URL,
        pdir,
        workspace_dir=ws,
        target_duration_preset="standard_65s",
        context_notes=CONTEXT_NOTES,
    )
    print(f"selected_story_chapter={ing.selected_story_chapter!r}")
    print(f"selected_segments={[s.model_dump() for s in ing.selected_segments]}")
    assert ing.selected_story_chapter.strip(), "Phải khóa đúng 1 chương truyện!"
    primary_segs = [s for s in ing.selected_segments if not s.is_broll_supplement]
    assert len(primary_segs) == 1, (
        f"Chương ngắn phải trích liền mạch 1 đoạn: {primary_segs}"
    )
    assert not any(s.audio_tag == "clean_quote" for s in ing.shots), (
        "Video voiceover essay cấm gắn nhãn clean_quote!"
    )

    print("\n=== PHA 2: 2-PASS DIRECTOR (Gemini 3.6/3.5) + WIKIMEDIA HYBRID B-ROLL ===")
    script_res = generate_viralls_script(
        ing.source_path,
        ing.source_meta,
        tone="shock_twist",
        transcript=ing.transcript,
        contact_sheet_path=pdir / "contact_sheet.jpg",
        context_notes=CONTEXT_NOTES,
        callout_reveal_mode="off",
        mute_source_on_vo=True,
        target_duration_preset="standard_65s",
        director_model="gemini-3.6-flash",
        workspace_dir=ws,
        allow_offline_fallback=False,
    )
    assert not script_res.used_fallback
    print(f"director_model_used={script_res.director_model_used!r}")
    assert script_res.director_model_used in (
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    ), f"Model đạo diễn phải là 3.6 hoặc 3.5, nhận {script_res.director_model_used!r}"

    resolved_beats, wiki_credits = resolve_viralls_wikimedia_broll(
        script_res.beats,
        settings.library_dir,
        source_path=ing.source_path,
        shots=script_res.shots or ing.source_meta.shots,
    )
    wiki_broll_beats = sum(
        1
        for b in resolved_beats
        if b.visual_source == "wikimedia_photo"
        and b.broll_image_path
        and Path(b.broll_image_path).is_file()
    )
    print(f"wikimedia_broll_beats={wiki_broll_beats}, credits={len(wiki_credits)}")
    assert wiki_broll_beats >= 2, (
        f"Cần >= 2 beat ảnh Wikimedia thật, nhận {wiki_broll_beats}"
    )

    proj = VirallsProject(
        slug="_v55_bugatti_check",
        source=ing.source_meta.model_copy(
            update={
                "context_notes": CONTEXT_NOTES,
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
            director_model="gemini-3.6-flash",
            include_outro=False,
        ),
        beats=resolved_beats,
        thumbnail=script_res.thumbnail,
        wikimedia_credits=wiki_credits,
        script_meta=ScriptMeta(
            used_fallback=script_res.used_fallback,
            model_used=script_res.model,
            director_model_requested="gemini-3.6-flash",
            director_model_used=script_res.director_model_used,
            fallback_reason=script_res.fallback_reason,
        ),
    )
    save_viralls_project(ws, proj)

    print(
        "\n=== PHA 3: REAL RENDER (VieNeu-TTS + Whisper + 60fps Hybrid B-Roll + Flow) ==="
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
            allow_online_assets=True,
            on_progress=lambda pct, stg, msg: stage.__setitem__(0, stg),
        )
    finally:
        stop_evt.set()
        mon.join(timeout=3.0)

    assert not res.used_fallback_tts
    assert res.alignment_source == "whisper"
    assert res.integrated_lufs is not None and -15.0 <= res.integrated_lufs <= -13.0
    assert stats["render_peak_cpu"] <= 40.0, stats
    assert stats["render_peak_rss_mb"] <= 650.0, stats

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

    shot_map = {s.shot_id.upper(): s for s in proj.source.shots}
    wav_durs: dict[str, float] = {}
    for b in proj.beats:
        wp = pdir / "build" / "tts" / f"voice_{b.id}.wav"
        if wp.is_file():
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

    timing_file = pdir / "build" / "viralls_timing.json"
    t_data = json.loads(timing_file.read_text(encoding="utf-8"))
    words = [KaraokeWord(**w) for w in t_data.get("words", [])]
    phrases = chunk_karaoke_words(words)
    orphan_chunks = [[w.text for w in p.words] for p in phrases if len(p.words) <= 1]
    assert len(orphan_chunks) == 0, f"Phát hiện cụm 1 từ mồ côi: {orphan_chunks}"

    karaoke_cov = compute_karaoke_word_coverage(plan, phrases)
    assert karaoke_cov == 1.0, f"karaoke_word_coverage={karaoke_cov} != 1.0"

    max_hold_s = compute_max_visual_cluster_hold_s(plan, proj.source.shots)
    assert max_hold_s <= 4.8, f"max_visual_cluster_hold_s={max_hold_s} > 4.8"

    leak_beats = []
    for b in plan.beats:
        if b.orig_audio_mode == "pause_listen":
            for sid in b.shot_ids:
                sh = shot_map.get(sid.upper())
                if sh and sh.audio_tag != "clean_action":
                    leak_beats.append((b.beat_id, sid, sh.audio_tag))
    assert len(leak_beats) == 0, f"Phát hiện rò tiếng nguồn: {leak_beats}"

    seen_shots: set[str] = set()
    seen_clusters: set[str] = set()
    dup_shots: list[str] = []
    dup_clusters: list[str] = []
    white_logo_shots: list[str] = []
    silent_dead_beats: list[str] = []
    for b in plan.beats:
        if (
            not (b.voice or "").strip()
            and b.orig_audio_mode == "mute"
            and b.evidence_mode != "sfx_evidence"
        ):
            silent_dead_beats.append(b.beat_id)
        for sid in b.shot_ids:
            u = sid.upper()
            if u in seen_shots:
                dup_shots.append(u)
            else:
                seen_shots.add(u)
            sh = shot_map.get(u)
            if sh is not None and ing.source_path.is_file():
                tile = _sample_shot_mid_tile(ing.source_path, sh.mid, 240, 136)
                try:
                    if is_white_logo_slide_tile(tile):
                        white_logo_shots.append(u)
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
    assert any("bg_luxury_obsidian.png" in x for x in res.overlays_used), (
        res.overlays_used
    )
    assert any("frame_bezel_16x9.png" in x for x in res.overlays_used), (
        res.overlays_used
    )
    assert res.publish_txt_path and "Ảnh tư liệu:" in res.publish_txt_path.read_text(
        encoding="utf-8"
    )

    out_named_mp4 = pdir / "v55_bugatti_final.mp4"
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
        out_named_mp4, pdir / "v55_bugatti_audit_grid.png", v_dur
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
        "publish_txt": str(res.publish_txt_path),
        "director_model_requested": "gemini-3.6-flash",
        "director_model_used": script_res.director_model_used,
        "selected_story_chapter": ing.selected_story_chapter,
        "selected_segments": [s.model_dump() for s in ing.selected_segments],
        "wikimedia_broll_beats": wiki_broll_beats,
        "wikimedia_credits": [wc.model_dump(mode="json") for wc in wiki_credits],
        "max_visual_cluster_hold_s": max_hold_s,
        "karaoke_word_coverage": karaoke_cov,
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
                "visual_source": b.visual_source,
                "shot_ids": b.shot_ids,
                "broll_image_path": b.broll_image_path,
                "broll_credit": b.broll_credit,
                "clusters": [
                    shot_map[s.upper()].visual_cluster_id
                    for s in b.shot_ids
                    if s.upper() in shot_map
                ],
                "duration_sec": b.duration_sec,
                "voice": b.voice,
                "visual_match": b.visual_match,
                "orig_audio_mode": b.orig_audio_mode,
                "impact_fx": b.impact_fx,
            }
            for b in plan.beats
        ],
        "sample_tts_pronunciation": sample_tts_pairs,
    }
    rep_path = pdir / "v55_bugatti_audit_report.json"
    rep_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n=== V5.5 BUGATTI REAL AUDIT PASS ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
