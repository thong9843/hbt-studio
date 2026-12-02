"""Artifact Gate V2 thật: TimeLock + VieNeu-TTS + Whisper + 60fps Effects + -14 LUFS + Perf."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for p in (str(BACKEND_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from benchmark_render_resources import ResourceMonitor  # noqa: E402
from hbt.core.audio import measure_loudness_lufs  # noqa: E402
from hbt.pipeline.ffutil import ffmpeg_exe  # noqa: E402
from hbt.shared.ffmpeg_utils import WINDOWS_LOW_PRIO_FLAGS  # noqa: E402
from hbt.shared.pillow_utils import load_cached_font  # noqa: E402
from hbt.viralls.effects import FONT_BOLD  # noqa: E402
from hbt.viralls.ingest import ingest_source  # noqa: E402
from hbt.viralls.models import (
    SourceMeta,
    ThumbnailConfig,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
)  # noqa: E402
from hbt.viralls.preflight import run_viralls_preflight  # noqa: E402
from hbt.viralls.render import render_viralls  # noqa: E402
from hbt.viralls.storage import save_viralls_project  # noqa: E402
from hbt.viralls.timelock import build_timelock_plan, synthesize_viralls_beats  # noqa: E402
from hbt.viralls.vision_director import generate_viralls_script  # noqa: E402

CPU_CEILING_PCT = 40.0
RSS_CEILING_MB = 650.0


def _ffprobe_streams(mp4_path: Path) -> dict[str, Any]:
    exe = shutil.which("ffprobe") or "ffprobe"
    pr = subprocess.run(
        [
            exe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt,sample_rate,channels,duration",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(mp4_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15.0,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
        check=True,
    )
    info = json.loads(pr.stdout)
    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    fmt_dur = float((info.get("format") or {}).get("duration") or 0.0)
    v_dur = float(v.get("duration") or fmt_dur or 0.0)
    a_dur = float(a.get("duration") or fmt_dur or 0.0)
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "r_frame_rate": str(v.get("r_frame_rate") or ""),
        "pix_fmt": str(v.get("pix_fmt") or ""),
        "sample_rate": int(a.get("sample_rate") or 0),
        "channels": int(a.get("channels") or 0),
        "video_dur": round(v_dur, 4),
        "audio_dur": round(a_dur, 4),
        "drift_ms": round(abs(v_dur - a_dur) * 1000.0, 2),
        "format_dur": round(fmt_dur, 4),
    }


def _extract_frame(
    mp4_path: Path, t_sec: float, w: int = 1080, h: int = 1920
) -> Image.Image:
    raw = subprocess.run(
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-v",
            "error",
            "-threads",
            "1",
            "-ss",
            f"{max(0.0, t_sec):.3f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        timeout=15.0,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
        check=True,
    ).stdout
    return Image.frombytes("RGB", (w, h), raw[: w * h * 3])


def _load_or_prepare_smoke_project(smoke_dir: Path) -> tuple[VirallsProject, Path]:
    src_mp4 = smoke_dir / "build" / "source.mp4"
    script_json = smoke_dir / "script_check.json"

    if not src_mp4.is_file() or not script_json.is_file():
        ing = ingest_source(
            "https://youtube.com/shorts/haMsryafUBQ",
            smoke_dir,
            workspace_dir=REPO_ROOT / "workspace",
        )
        script_res = generate_viralls_script(
            ing.source_path,
            ing.source_meta,
            tone="shock_twist",
            transcript=ing.transcript,
            contact_sheet_path=smoke_dir / "contact_sheet.jpg",
            allow_offline_fallback=False,
        )
        source_meta = ing.source_meta
        beats = script_res.beats
        headline = script_res.headline_text
        thumb = script_res.thumbnail
        credit = source_meta.default_credit_label()
    else:
        raw = json.loads(script_json.read_text(encoding="utf-8"))
        source_meta = SourceMeta.model_validate(raw["source"])
        beats = [VirallsBeat.model_validate(b) for b in raw["beats"]]
        headline = str(raw.get("headline_text") or source_meta.original_title).strip()
        thumb = ThumbnailConfig.model_validate(raw["thumbnail"])
        credit = str(raw.get("credit_label") or source_meta.default_credit_label())

    proj = VirallsProject(
        slug="_smoke",
        source=source_meta,
        style=VirallsStyle(
            narrative_tone="shock_twist",
            frame_layout="smart_blur",
            headline_text=headline,
            credit_label=credit,
            voice_id="adam_bua",
            voice_speed=1.08,
            music_mood="kich_tinh",
            include_outro=True,
        ),
        beats=beats,
        thumbnail=thumb,
    )
    save_viralls_project(REPO_ROOT / "workspace", proj)
    return proj, src_mp4


def _build_frames_check_grid(
    final_mp4: Path,
    plan_beats: list[Any],
    out_png: Path,
) -> Path:
    def _pick_time(pred, default_t: float) -> float:
        b = next((x for x in plan_beats if pred(x)), None)
        if b is None:
            return default_t
        if b.impact_fx == "freeze_red_callout" and b.freeze_at_local_s is not None:
            return b.timeline_start + float(b.freeze_at_local_s) + 0.30
        return b.timeline_start + b.duration_sec * float(b.impact_offset_ratio)

    samples = [
        (
            "1. Freeze + Red Callout",
            _pick_time(lambda x: x.impact_fx == "freeze_red_callout", 1.0),
        ),
        (
            "2. Slow Push-In",
            _pick_time(lambda x: x.impact_fx == "slow_push_in", 6.0),
        ),
        (
            "3. Karaoke + Credit",
            _pick_time(
                lambda x: x.beat_role in ("setup", "twist") and x.voice_wav_path, 4.0
            ),
        ),
        (
            "4. Punch Zoom Shake",
            _pick_time(lambda x: x.impact_fx == "punch_zoom_shake", 10.0),
        ),
    ]

    tile_w, tile_h = 540, 960
    grid = Image.new("RGB", (tile_w * 2, tile_h * 2), (11, 13, 18))
    draw = ImageDraw.Draw(grid)
    font = load_cached_font(FONT_BOLD, 24)

    for idx, (label, t_sec) in enumerate(samples):
        frame = _extract_frame(final_mp4, t_sec).resize(
            (tile_w, tile_h), Image.Resampling.BILINEAR
        )
        col, row = idx % 2, idx // 2
        x0, y0 = col * tile_w, row * tile_h
        grid.paste(frame, (x0, y0))
        frame.close()
        draw.rectangle((x0 + 10, y0 + 10, x0 + 380, y0 + 52), fill=(11, 13, 18))
        draw.text(
            (x0 + 18, y0 + 18),
            f"{label} ({t_sec:.2f}s)",
            font=font,
            fill=(250, 204, 21),
        )

    out_png.parent.mkdir(parents=True, exist_ok=True)
    grid.save(out_png, format="PNG")
    grid.close()
    return out_png


def _verify_unified_final_packaging_and_cleanup(
    proj: VirallsProject,
    src_mp4: Path,
    smoke_dir: Path,
) -> dict[str, Any]:
    """Kiểm chứng 1 mạch `render_viralls(mode='final', generate_packaging=True)` + `auto_cleanup_source=True`."""
    with tempfile.TemporaryDirectory(prefix="viralls_v4_e2e_") as tmp:
        ws = Path(tmp) / "workspace"
        pdir = ws / "viralls" / proj.slug
        bdir = pdir / "build"
        bdir.mkdir(parents=True, exist_ok=True)
        tmp_src = bdir / "source.mp4"
        shutil.copy2(src_mp4, tmp_src)

        # Tái sử dụng cache VieNeu TTS vừa sinh thật ở bước 1 trên đĩa nếu có
        src_tts_dir = smoke_dir / "build" / "tts"
        if src_tts_dir.is_dir():
            shutil.copytree(src_tts_dir, bdir / "tts", dirs_exist_ok=True)

        proj_clean = proj.model_copy(
            update={
                "source": proj.source.model_copy(update={"auto_cleanup_source": True}),
            }
        )
        save_viralls_project(ws, proj_clean)

        monitor = ResourceMonitor(bdir)
        monitor.start()
        monitor.record_phase(10.0, "unified_final_packaging")
        try:
            res = render_viralls(
                proj_clean,
                pdir,
                mode="final",
                library_dir=REPO_ROOT / "library",
                workspace_dir=ws,
                require_whisper=True,
                strict_tts=True,
                keep_source=False,
                generate_packaging=True,
            )
        finally:
            perf = monitor.stop()

        probe = _ffprobe_streams(res.output_path)
        lufs_stats = measure_loudness_lufs(res.output_path)
        measured_lufs = (
            round(float(lufs_stats["input_i"]), 2)
            if lufs_stats is not None
            else res.integrated_lufs
        )

        assert res.alignment_source == "whisper", (
            f"alignment_source phải là whisper, nhận {res.alignment_source}"
        )
        assert probe["width"] == 1080 and probe["height"] == 1920
        assert probe["r_frame_rate"] == "60/1"
        assert probe["pix_fmt"] == "yuv420p"
        assert probe["sample_rate"] == 48000
        assert probe["drift_ms"] <= 50.0, f"Lệch A/V vượt 50ms: {probe['drift_ms']}ms"
        assert measured_lufs is not None and -15.0 <= measured_lufs <= -13.0, (
            f"LUFS ngoài [-15.0, -13.0]: {measured_lufs}"
        )

        metrics = perf.get("metrics") or {}
        peak_cpu = float(metrics.get("peak_cpu_pct_machine") or 0.0)
        peak_rss = float(metrics.get("peak_rss_mb") or 0.0)
        assert peak_cpu > 0.0 and peak_rss > 0.0
        assert peak_cpu <= CPU_CEILING_PCT, (
            f"Unified vượt trần CPU {CPU_CEILING_PCT}%: {peak_cpu}%"
        )
        assert peak_rss <= RSS_CEILING_MB, (
            f"Unified vượt trần RAM {RSS_CEILING_MB} MB: {peak_rss} MB"
        )

        assert res.cover_9x16_path and res.cover_9x16_path.is_file(), (
            "Thiếu cover_9x16.jpg"
        )
        assert res.youtube_3x2_path and res.youtube_3x2_path.is_file(), (
            "Thiếu youtube_3x2.jpg"
        )
        assert res.publish_txt_path and res.publish_txt_path.is_file(), (
            "Thiếu publish.txt"
        )
        assert res.publish_kit_path and res.publish_kit_path.is_file(), (
            "Thiếu publish_kit.json"
        )

        with Image.open(res.cover_9x16_path) as im9:
            assert im9.size == (1080, 1920), f"cover_9x16 sai kích thước: {im9.size}"
        with Image.open(res.youtube_3x2_path) as im3:
            assert im3.size == (1500, 1000), f"youtube_3x2 sai kích thước: {im3.size}"

        pub_txt = res.publish_txt_path.read_text(encoding="utf-8")
        assert proj_clean.style.credit_label in pub_txt, "publish.txt thiếu Credit"
        if proj_clean.source.url:
            assert proj_clean.source.url in pub_txt, "publish.txt thiếu Source URL"
        kit_data = json.loads(res.publish_kit_path.read_text(encoding="utf-8"))
        assert len(kit_data.get("titles") or []) == 3
        assert kit_data.get("source_credit") == proj_clean.style.credit_label

        assert res.source_cleaned is True, (
            "auto_cleanup_source phải trả source_cleaned=True"
        )
        assert not tmp_src.exists(), "build/source.mp4 vẫn còn sau auto_cleanup_source"
        assert (pdir / "project.json").is_file()
        assert res.output_path.is_file()

        return {
            "ffprobe": probe,
            "integrated_lufs": measured_lufs,
            "alignment_source": res.alignment_source,
            "peak_cpu_machine_pct": peak_cpu,
            "peak_rss_mb": peak_rss,
            "wall_sec": metrics.get("wall_clock_sec"),
            "cover_9x16_size": [1080, 1920],
            "youtube_3x2_size": [1500, 1000],
            "publish_has_credit_and_url": True,
            "source_cleaned": res.source_cleaned,
        }


def _verify_auto_cleanup_on_temp_copy() -> bool:
    """Xác nhận `auto_cleanup_source=True` tự xóa `build/source.mp4` sau render final."""
    with tempfile.TemporaryDirectory(prefix="viralls_cleanup_") as tmp:
        ws = Path(tmp) / "workspace"
        lib = Path(tmp) / "library"
        lib.mkdir(parents=True, exist_ok=True)
        pdir = ws / "viralls" / "cleanup-test"
        src = pdir / "build" / "source.mp4"
        src.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                ffmpeg_exe(),
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-threads",
                "2",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=360x640:rate=30:duration=2.5",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(src),
            ],
            check=True,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
        )
        proj = VirallsProject(
            slug="cleanup-test",
            source=SourceMeta(
                duration_sec=2.5, channel_handle="@demo", auto_cleanup_source=True
            ),
            style=VirallsStyle(credit_label="Credit: @demo", include_outro=False),
            beats=[
                VirallsBeat(
                    id="b01",
                    beat_role="hook",
                    intensity=3,
                    src_start=0.0,
                    src_end=2.2,
                    voice="Kiểm tra dọn nguồn.",
                )
            ],
        )
        save_viralls_project(ws, proj)
        res = render_viralls(
            proj,
            pdir,
            mode="final",
            library_dir=lib,
            workspace_dir=ws,
            require_whisper=False,
        )
        return bool(
            res.source_cleaned
            and not src.exists()
            and (pdir / "project.json").is_file()
            and res.output_path.is_file()
        )


def main() -> int:
    smoke_dir = REPO_ROOT / "workspace" / "viralls" / "_smoke"
    proj, src_mp4 = _load_or_prepare_smoke_project(smoke_dir)

    # 1. Pre-flight check (< 2000ms)
    tts_res, used_fb_tts = synthesize_viralls_beats(
        proj.beats,
        smoke_dir / "build" / "tts",
        voice_id=proj.style.voice_id,
        voice_speed=proj.style.voice_speed,
        allow_fallback=False,
        strict_tts=True,
    )
    assert used_fb_tts is False, "VieNeu-TTS bắt buộc chạy thật trong smoke gate"
    plan = build_timelock_plan(
        proj.beats,
        proj.source.duration_sec,
        {bid: d for bid, (_, d) in tts_res.items()},
        voice_wavs={bid: p for bid, (p, _) in tts_res.items()},
        voice_speed=proj.style.voice_speed,
        voice_id=proj.style.voice_id,
        used_fallback_tts=False,
    )
    preflight = run_viralls_preflight(proj, src_mp4, plan, out_dir=smoke_dir)
    assert preflight.ok, f"Preflight thất bại: {preflight.issues}"
    assert preflight.storyboard_path and preflight.storyboard_path.is_file()
    assert preflight.elapsed_ms < 2000.0, (
        f"Preflight quá chậm: {preflight.elapsed_ms}ms"
    )

    # 2. Preview 10s (540x960 @ 30fps)
    preview_res = render_viralls(
        proj,
        smoke_dir,
        mode="preview",
        require_whisper=True,
        strict_tts=True,
        keep_source=True,
    )
    prev_probe = _ffprobe_streams(preview_res.output_path)
    assert (prev_probe["width"], prev_probe["height"]) == (540, 960)
    assert prev_probe["r_frame_rate"] == "30/1"

    # 3. Final 60fps (1080x1920) + đo Win32 process-tree CPU/RAM
    monitor = ResourceMonitor(smoke_dir / "build")
    monitor.start()
    monitor.record_phase(10.0, "render_final")
    try:
        final_res = render_viralls(
            proj,
            smoke_dir,
            mode="final",
            require_whisper=True,
            strict_tts=True,
            keep_source=True,
        )
    finally:
        perf = monitor.stop()

    probe = _ffprobe_streams(final_res.output_path)
    lufs_stats = measure_loudness_lufs(final_res.output_path)
    measured_lufs = (
        round(float(lufs_stats["input_i"]), 2)
        if lufs_stats is not None
        else final_res.integrated_lufs
    )

    assert final_res.alignment_source == "whisper", (
        f"alignment_source phải là whisper, nhận {final_res.alignment_source}"
    )
    assert probe["width"] == 1080 and probe["height"] == 1920
    assert probe["r_frame_rate"] == "60/1"
    assert probe["pix_fmt"] == "yuv420p"
    assert probe["sample_rate"] == 48000
    assert probe["drift_ms"] <= 50.0, f"Lệch A/V vượt 50ms: {probe['drift_ms']}ms"
    assert measured_lufs is not None and -15.0 <= measured_lufs <= -13.0, (
        f"LUFS ngoài [-15.0, -13.0]: {measured_lufs}"
    )

    metrics = perf.get("metrics") or {}
    peak_cpu = float(metrics.get("peak_cpu_pct_machine") or 0.0)
    peak_rss = float(metrics.get("peak_rss_mb") or 0.0)
    avg_cpu = float(metrics.get("avg_cpu_pct_machine") or 0.0)
    wall_sec = metrics.get("wall_clock_sec")
    print("\n[PERF BREAKDOWN]", json.dumps(perf, ensure_ascii=False, indent=2))
    assert peak_cpu > 0.0 and peak_rss > 0.0, (
        "ResourceMonitor phải đo được CPU & RSS thực"
    )
    assert peak_cpu <= CPU_CEILING_PCT, f"Vượt trần CPU {CPU_CEILING_PCT}%: {peak_cpu}%"
    assert peak_rss <= RSS_CEILING_MB, (
        f"Vượt trần RAM {RSS_CEILING_MB} MB: {peak_rss} MB"
    )
    assert (smoke_dir / "build" / "viralls_bgm.wav").is_file(), (
        "Thiếu BGM viralls_bgm.wav"
    )

    frames_png = _build_frames_check_grid(
        final_res.output_path,
        plan.beats,
        smoke_dir / "viralls_frames_check.png",
    )
    unified_e2e = _verify_unified_final_packaging_and_cleanup(proj, src_mp4, smoke_dir)
    cleanup_ok = _verify_auto_cleanup_on_temp_copy()
    assert cleanup_ok, "Kiểm chứng auto_cleanup_source thất bại"

    summary = {
        "ffprobe": probe,
        "integrated_lufs": measured_lufs,
        "alignment_source": final_res.alignment_source,
        "used_fallback_tts": final_res.used_fallback_tts,
        "preflight_ms": preflight.elapsed_ms,
        "peak_cpu_machine_pct": peak_cpu,
        "avg_cpu_machine_pct": avg_cpu,
        "peak_rss_mb": peak_rss,
        "wall_sec": wall_sec,
        "peak_rss_context": perf.get("peak_rss_context"),
        "auto_cleanup_verified": cleanup_ok,
        "unified_v4_e2e": unified_e2e,
        "preview_path": str(preview_res.output_path),
        "final_path": str(final_res.output_path),
        "storyboard_path": str(preflight.storyboard_path),
        "frames_check_path": str(frames_png),
    }
    (smoke_dir / "v2_smoke_report.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (smoke_dir / "v4_smoke_report.json").write_text(
        json.dumps(unified_e2e, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n=== VIRALLS V2+V3 UNIFIED REAL SMOKE REPORT ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
