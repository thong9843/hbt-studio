"""Pipeline Viralls 4 tầng 1 chiều: director -> media -> audio -> compositor -> packaging."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from hbt.config import BRAND_DIR, load_settings
from hbt.shared.audio_mix import build_outro_audio_48k
from hbt.shared.ffmpeg_utils import (
    FFMPEG_ENCODE_CLAMP,
    FFMPEG_RESOURCE_CLAMP,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.viralls.audio import (
    align_viralls_karaoke,
    build_audio_track,
    synthesize_story_voices,
)
from hbt.viralls.compositor import (
    bake_static_backdrop,
    compute_layout_spec,
    stream_viralls_video,
)
from hbt.viralls.contracts import VirallsRenderResult
from hbt.viralls.director import story_plan_from_project
from hbt.viralls.media import build_media_plan
from hbt.viralls.models import VirallsProject
from hbt.viralls.packaging import generate_viralls_publish_kit, generate_viralls_thumbnails
from hbt.viralls.preflight import run_viralls_preflight
from hbt.viralls.storage import save_viralls_project

logger = logging.getLogger(__name__)


def _mux_video_audio(raw_video: Path, master_wav: Path, out_mp4: Path, duration_sec: float) -> Path:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_mp4.with_name(f"{out_mp4.stem}.mux.tmp.mp4")
    v_dur = max(0.1, float(probe_media_info(raw_video).duration_s or duration_sec))
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(raw_video),
                "-i",
                str(master_wav),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-af",
                f"aresample=48000,apad,atrim=0:{v_dur:.6f}",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-t",
                f"{v_dur:.6f}",
                "-movflags",
                "+faststart",
                str(tmp),
            ],
            timeout=120.0,
        )
        os.replace(tmp, out_mp4)
    finally:
        tmp.unlink(missing_ok=True)
    return out_mp4


def _append_outro_if_enabled(
    main_mp4: Path,
    *,
    brand_dir: Path,
    library_dir: Path,
    width: int,
    height: int,
    fps: int,
    build_dir: Path,
) -> Path:
    outro_clip = next(
        (
            p
            for p in (
                brand_dir / "outro" / f"outro_4s_{fps}fps.mp4",
                brand_dir / "outro" / "outro_4s_60fps.mp4",
                brand_dir / "outro" / "outro_4s_50fps.mp4",
                brand_dir / "outro.mp4",
                brand_dir / "outro_hbt.mp4",
            )
            if p.is_file()
        ),
        None,
    )
    if outro_clip is None:
        return main_mp4
    outro_wav = library_dir / "outro" / "voice.wav"
    norm_outro = build_dir / "outro_norm.mp4"
    concat_txt = build_dir / "final_concat.txt"
    tmp_out = main_mp4.with_name(f"{main_mp4.stem}.outro.tmp.mp4")
    built_outro_wav = build_dir / "outro_audio_48k.wav"
    try:
        build_outro_audio_48k(
            outro_wav if outro_wav.is_file() else None,
            built_outro_wav,
            build_dir,
        )
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(outro_clip),
                "-i",
                str(built_outro_wav),
                "-vf",
                (
                    f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                    f"crop={width}:{height},fps={fps},format=yuv420p"
                ),
                "-af",
                "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=0:4.0",
                *FFMPEG_ENCODE_CLAMP,
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-t",
                "4.0",
                str(norm_outro),
            ],
            timeout=60.0,
        )
        concat_txt.write_text(
            f"file '{main_mp4.resolve().as_posix()}'\nfile '{norm_outro.resolve().as_posix()}'\n",
            encoding="utf-8",
        )
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ],
            timeout=90.0,
        )
        os.replace(tmp_out, main_mp4)
    except Exception as exc:
        logger.warning("Bỏ qua ghép outro (%s)", exc)
    finally:
        tmp_out.unlink(missing_ok=True)
        norm_outro.unlink(missing_ok=True)
        concat_txt.unlink(missing_ok=True)
        built_outro_wav.unlink(missing_ok=True)
    return main_mp4


def render_viralls(
    project: VirallsProject,
    project_dir: Path,
    *,
    mode: Literal["preview", "final"] = "final",
    voice_provider: Any = None,
    library_dir: Path | None = None,
    models_dir: Path | None = None,
    workspace_dir: Path | None = None,
    brand_dir: Path | None = None,
    allow_online_assets: bool = True,
    require_whisper: bool = False,
    strict_tts: bool = False,
    generate_packaging: bool = True,
    use_llm_packaging: bool = False,
    on_progress: Callable[[float, str, str], None] | None = None,
    cancel_token: Any = None,
) -> VirallsRenderResult:
    """Thực thi trọn pipeline 4 tầng 1 chiều cho Viralls (`Preview 10s` / `Final 60fps`)."""
    pdir = Path(project_dir)
    build_dir = pdir / "build"
    renders_dir = pdir / "renders"
    build_dir.mkdir(parents=True, exist_ok=True)
    renders_dir.mkdir(parents=True, exist_ok=True)

    settings = load_settings()
    lib = Path(library_dir) if library_dir is not None else settings.library_dir
    mdir = Path(models_dir) if models_dir is not None else settings.models_dir
    bdir = Path(brand_dir) if brand_dir is not None else BRAND_DIR
    ws = (
        Path(workspace_dir)
        if workspace_dir is not None
        else (pdir.parent.parent if pdir.parent.name == "viralls" else settings.workspace_dir)
    )

    src_path = next(
        (
            build_dir / n
            for n in ("source.mp4", "source.mkv", "source.webm")
            if (build_dir / n).is_file()
        ),
        build_dir / "source.mp4",
    )
    if not src_path.is_file():
        raise FileNotFoundError(f"Không tìm thấy video nguồn: {src_path}")

    def _emit(pct: float, stage: str, msg: str) -> None:
        if on_progress is not None:
            on_progress(pct, stage, msg)
        if cancel_token is not None:
            cancel_token.check()

    width, height = 1080, 1920
    fps = 30 if mode == "preview" else 60
    max_dur = 10.0 if mode == "preview" else None
    out_mp4 = renders_dir / ("preview_10s.mp4" if mode == "preview" else "final.mp4")

    # Tầng 1: Director -> StoryPlan bất biến
    _emit(5.0, "Director", "Khóa hợp đồng StoryPlan 5 ô...")
    story_plan = story_plan_from_project(project)

    # Tầng 3a: Tổng hợp TTS lấy độ dài giọng chính xác trước khi khóa MediaPlan
    _emit(12.0, "TTS", "Đang tổng hợp giọng VieNeu-TTS theo từng beat...")
    tts_res, used_fb_tts = synthesize_story_voices(
        story_plan,
        build_dir / "tts",
        voice_id=project.style.voice_id,
        voice_speed=project.style.voice_speed,
        voice_provider=voice_provider,
        models_dir=mdir,
        allow_fallback=not strict_tts,
        strict_tts=strict_tts,
    )
    voice_durs = {bid: dur for bid, (_p, dur) in tts_res.items()}
    voice_wavs = {bid: wp for bid, (wp, _d) in tts_res.items()}

    # Tầng 2: MediaPlanner -> MediaPlan bất biến (source_video, Wikimedia, split <= 3.5s)
    _emit(22.0, "Media", "Đang khóa MediaPlan xuôi chiều & chia sub-clip <= 3.5s...")
    media_plan = build_media_plan(
        story_plan,
        project,
        src_path,
        voice_durs,
        lib,
        allow_online_assets=allow_online_assets,
        max_duration_sec=max_dur,
    )

    # Preflight kiểm tra hợp đồng & tạo Storyboard
    _emit(28.0, "Preflight", "Kiểm định Safe-Zone & Storyboard...")
    preflight_rep = run_viralls_preflight(project, src_path, plan=media_plan, out_dir=pdir)

    # Tầng 3b: AudioTrack (BGM skip intro + Delta dB [-16, -12] + -14 LUFS) & WhisperTimings
    _emit(36.0, "Audio", "Đang trộn nhạc nền & chuẩn hóa -14 LUFS...")
    audio_track = build_audio_track(
        media_plan,
        story_plan,
        voice_wavs,
        src_path,
        build_dir,
        music_mood=project.style.music_mood,
        bgm_track=project.style.bgm_track,
        narrative_tone=project.style.narrative_tone,
        library_dir=lib,
        workspace_dir=ws,
        record_bgm_usage=(mode == "final"),
        mute_source_on_vo=project.style.mute_source_on_vo,
        used_fallback_tts=used_fb_tts,
    )

    _emit(48.0, "Whisper", "Đang căn mốc Karaoke Whisper 1-1...")
    timings = align_viralls_karaoke(
        media_plan,
        story_plan,
        audio_track.voice_full_wav,
        build_dir,
        whisper_model=settings.whisper_model,
        require_whisper=require_whisper,
    )

    # Tầng 4: Compositor (LayoutSpec 540px + Pre-bake backdrop + LRU Karaoke + 60fps stream)
    _emit(58.0, "Compositor", "Đang pre-bake nền tĩnh & dựng 60fps...")
    src_aspect = media_plan.source_width / max(1, media_plan.source_height)
    layout = compute_layout_spec(
        width=width,
        height=height,
        frame_layout=project.style.frame_layout,
        src_aspect=src_aspect,
    )
    backdrop = bake_static_backdrop(
        project.style,
        layout,
        brand_dir=bdir,
        topic_text=story_plan.headline_text,
    )
    raw_mp4 = build_dir / f"viralls_raw_{mode}.mp4"
    manifest = stream_viralls_video(
        media_plan,
        project.style,
        raw_mp4,
        layout=layout,
        backdrop=backdrop,
        karaoke_phrases=timings.phrases,
        fps=fps,
    )
    if backdrop.callout_reticle is not None:
        backdrop.callout_reticle.close()

    _emit(88.0, "Mux", "Đang ghép luồng Video + Audio 48kHz...")
    _mux_video_audio(raw_mp4, audio_track.master_wav, out_mp4, media_plan.total_duration_sec)
    raw_mp4.unlink(missing_ok=True)

    if mode == "final" and project.style.include_outro:
        _append_outro_if_enabled(
            out_mp4,
            brand_dir=bdir,
            library_dir=lib,
            width=width,
            height=height,
            fps=fps,
            build_dir=build_dir,
        )

    cover_9x16: Path | None = None
    yt_3x2: Path | None = None
    pub_txt: Path | None = None
    pub_kit: Path | None = None
    if generate_packaging and mode == "final":
        _emit(93.0, "Packaging", "Đang xuất Thumbnail Pro & Publish Kit...")
        pkg_proj = project.model_copy(
            update={"wikimedia_credits": list(media_plan.wikimedia_credits)}
        )
        kit_res = generate_viralls_publish_kit(pkg_proj, renders_dir, use_llm=use_llm_packaging)
        pub_txt = kit_res["publish_txt"]
        pub_kit = kit_res["publish_kit_json"]
        thumb_res = generate_viralls_thumbnails(
            pkg_proj, out_mp4, renders_dir, plan=media_plan, build_dir=build_dir, brand_dir=bdir
        )
        cover_9x16 = thumb_res["cover_9x16"]
        yt_3x2 = thumb_res["youtube_3x2"]
        try:
            save_viralls_project(
                ws, pkg_proj.model_copy(update={"publish_draft": kit_res.get("publish_kit") or {}})
            )
        except Exception:
            pass

    source_cleaned = False
    if mode == "final" and project.source.auto_cleanup_source:
        try:
            if src_path.is_file():
                src_path.unlink()
                source_cleaned = True
        except Exception as exc:
            logger.warning("Không thể auto_cleanup source (%s)", exc)

    final_dur = probe_media_info(out_mp4).duration_s or media_plan.total_duration_sec
    wiki_beats = sum(1 for mb in media_plan.beats if mb.visual_source == "wikimedia_photo")
    wiki_motions = [
        sc.motion_style
        for mb in media_plan.beats
        for sc in mb.subclips
        if sc.visual_source == "wikimedia_photo"
    ]

    _emit(100.0, "Hoàn tất", "Đã xuất xong video Viralls!")
    return VirallsRenderResult(
        mode=mode,
        output_path=out_mp4,
        master_audio_path=audio_track.master_wav,
        storyboard_path=preflight_rep.storyboard_path,
        width=width,
        height=height,
        fps=fps,
        duration_sec=round(final_dur, 3),
        alignment_source=timings.alignment_source,
        whisper_fallback_reason=timings.fallback_reason,
        integrated_lufs=audio_track.integrated_lufs,
        bgm_to_voice_delta_db=audio_track.bgm_to_voice_delta_db,
        bgm_start_sec=audio_track.bgm_start_sec,
        karaoke_word_coverage=timings.word_coverage,
        orphan_single_word_chunks=timings.orphan_single_word_chunks,
        min_chunk_dur_s=timings.min_chunk_dur_s,
        source_cleaned=source_cleaned,
        used_fallback_tts=audio_track.used_fallback_tts,
        preflight=preflight_rep,
        cover_9x16_path=cover_9x16,
        youtube_3x2_path=yt_3x2,
        publish_txt_path=pub_txt,
        publish_kit_path=pub_kit,
        selected_bgm_files=list(audio_track.bgm_files),
        selected_sfx_files=list(audio_track.sfx_files),
        overlays_used=list(manifest.overlays_used),
        wikimedia_broll_beats=wiki_beats,
        wikimedia_credits=[c.model_dump() for c in media_plan.wikimedia_credits],
        wiki_motions_used=wiki_motions,
        max_visual_cluster_hold_s=media_plan.max_visual_cluster_hold_s,
        repeated_shot_ids=list(media_plan.repeated_shot_ids),
        repeated_visual_cluster_beats=list(media_plan.repeated_visual_cluster_beats),
        consecutive_same_motion=media_plan.consecutive_same_motion,
        foreign_brand_broll_used=media_plan.foreign_brand_broll_used,
        monotonic_timeline_violations=media_plan.monotonic_timeline_violations,
        zoom_snapback_events=media_plan.zoom_snapback_events,
        talking_head_cabin_ratio=media_plan.talking_head_cabin_ratio,
        subject_matched_wikimedia_ratio=media_plan.subject_matched_wikimedia_ratio,
        layout_spec_summary=layout.summary(),
        render_wall_s=manifest.render_wall_s,
        render_fps=manifest.render_fps,
        render_peak_cpu=manifest.peak_cpu_pct,
        render_peak_rss=manifest.peak_rss_mb,
    )
