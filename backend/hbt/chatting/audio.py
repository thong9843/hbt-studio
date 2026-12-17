"""Trộn âm thanh Playlist BGM (48kHz, pre-norm -27 LUFS + ducking, 2-pass -14 LUFS) cho Chatting."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from hbt.shared.asset_director.freshness import FreshnessMemory
from hbt.shared.audio_mix import (
    AUDIO_EXTS as SUPPORTED_AUDIO_EXTS,
)
from hbt.shared.audio_mix import (
    BGM_PRENORM_LUFS,
    MASTER_SR,
    TARGET_LUFS,
    build_bgm_playlist,
    build_outro_audio_48k,
    build_topic_bgm_playlist,
    join_audio_48k,
    list_music_files,
    master_loudnorm_48k,
    measure_loudness_lufs,
    mix_voice_with_bgm_ducking,
    pick_initial_music,
    render_bgm_playlist_wav,
)
from hbt.shared.ffmpeg_utils import media_duration

logger = logging.getLogger(__name__)

_MOOD_TO_TOPIC: dict[str, str] = {
    "vui_nhon": "fun",
    "kich_tinh": "history",
    "hanh_dong": "history",
    "bi_an": "mystery",
    "thu_gian": "science",
}


def _map_chat_mood_to_topic(mood: str | None) -> str | None:
    if not mood:
        return None
    return _MOOD_TO_TOPIC.get(mood.strip().lower())


def _resolve_music_by_name(library_dir: Path, music_name: str | None) -> Path | None:
    if not music_name:
        return None
    for t in list_music_files(library_dir):
        if t.stem == music_name or t.name == music_name:
            return t
    return None


def _select_fresh_playlist(
    library_dir: Path,
    music_name: str | None,
    total_duration: float,
    *,
    workspace_dir: Path,
    mood: str | None = None,
    seed: int | str | None = None,
    record_freshness: bool = True,
) -> list[tuple[Path, float]]:
    """Chọn playlist BGM chống lặp xuyên video bằng FreshnessMemory."""
    tracks = list_music_files(library_dir)
    if not tracks or total_duration <= 0:
        return []

    topic = _map_chat_mood_to_topic(mood)
    mem = FreshnessMemory(Path(workspace_dir) / "asset_usage.json")
    explicit = _resolve_music_by_name(library_dir, music_name)

    # Nếu chỉ định rõ bài nhạc chưa trong cooldown thì ưu tiên mở đầu bằng bài đó,
    # còn nếu trùng/cooldown (hoặc dùng giá trị mặc định lặp) thì xoay sang bài tươi nhất.
    if explicit is not None and not mem.is_in_cooldown("bgm", explicit.name):
        chosen_paths: list[Path] = [explicit]
        try:
            d0 = float(media_duration(explicit) or 60.0)
        except Exception:
            d0 = 60.0
        if d0 < total_duration + 1.0:
            extra = build_topic_bgm_playlist(
                library_dir,
                total_duration,
                topic=topic,
                seed=seed,
                crossfade_s=2.0,
                freshness_memory=mem,
                record_usage=False,
            )
            for p in extra:
                if p.name != explicit.name and p not in chosen_paths:
                    chosen_paths.append(p)
        if record_freshness:
            seq = mem.advance_video_seq()
            mem.record_usage(
                "bgm",
                explicit.name,
                source="local",
                source_id=explicit.stem,
                video_seq=seq,
            )
    else:
        chosen_paths = build_topic_bgm_playlist(
            library_dir,
            total_duration,
            topic=topic,
            seed=seed,
            crossfade_s=2.0,
            freshness_memory=mem,
            record_usage=record_freshness,
        )

    playlist: list[tuple[Path, float]] = []
    for p in chosen_paths:
        try:
            dur = float(media_duration(p) or 60.0)
        except Exception:
            dur = 60.0
        playlist.append((p, max(1.0, dur)))
    return playlist


def mix_voice_and_bgm_playlist(
    voice_mix_wav: Path,
    library_dir: Path,
    music_name: str | None,
    total_duration: float,
    out_wav: Path,
    workdir: Path,
    *,
    workspace_dir: Path | None = None,
    mood: str | None = None,
    seed: int | str | None = None,
    record_freshness: bool = True,
    out_info: dict[str, Any] | None = None,
) -> Path:
    """Trộn track giọng với Playlist BGM (-27 LUFS + ducking) -> 2-pass `-14.0 LUFS` @ 48kHz."""
    if workspace_dir is not None:
        playlist = _select_fresh_playlist(
            library_dir,
            music_name,
            total_duration,
            workspace_dir=workspace_dir,
            mood=mood,
            seed=seed,
            record_freshness=record_freshness,
        )
    else:
        playlist = build_bgm_playlist(library_dir, music_name, total_duration, crossfade_s=2.0)

    if not playlist:
        try:
            lufs = master_loudnorm_48k(
                voice_mix_wav,
                out_wav,
                total_dur=max(0.5, float(total_duration)),
                target_lufs=TARGET_LUFS,
                sr=MASTER_SR,
            )
            if out_info is not None:
                out_info["lufs"] = lufs
                out_info["bgm_track"] = None
            return out_wav
        except Exception:
            shutil.copyfile(voice_mix_wav, out_wav)
            return out_wav

    bgm_wav = Path(workdir) / "bgm_playlist.wav"
    try:
        render_bgm_playlist_wav(
            playlist,
            total_duration,
            bgm_wav,
            crossfade_s=2.0,
            fade_out_s=2.0,
            bgm_lufs=BGM_PRENORM_LUFS,
            sample_rate=MASTER_SR,
        )
        lufs = mix_voice_with_bgm_ducking(
            voice_mix_wav,
            bgm_wav,
            out_wav,
            total_duration=total_duration,
            target_lufs=TARGET_LUFS,
            sample_rate=MASTER_SR,
        )
        if out_info is not None:
            out_info["lufs"] = lufs
            out_info["bgm_track"] = playlist[0][0].name
        return out_wav
    except Exception as e:
        logger.warning("Trộn Playlist BGM thất bại: %s, chuẩn hóa lại track giọng thuần", e)
        try:
            lufs = master_loudnorm_48k(
                voice_mix_wav,
                out_wav,
                total_dur=max(0.5, float(total_duration)),
                target_lufs=TARGET_LUFS,
                sr=MASTER_SR,
            )
            if out_info is not None:
                out_info["lufs"] = lufs
                out_info["bgm_track"] = None
        except Exception:
            shutil.copyfile(voice_mix_wav, out_wav)
        return out_wav
    finally:
        bgm_wav.unlink(missing_ok=True)


__all__ = [
    "SUPPORTED_AUDIO_EXTS",
    "build_bgm_playlist",
    "build_outro_audio_48k",
    "join_audio_48k",
    "list_music_files",
    "measure_loudness_lufs",
    "mix_voice_and_bgm_playlist",
    "pick_initial_music",
    "render_bgm_playlist_wav",
]
