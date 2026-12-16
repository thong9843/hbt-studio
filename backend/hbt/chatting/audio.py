"""Trộn âm thanh Playlist BGM (48kHz, pre-norm -27 LUFS + ducking, 2-pass -14 LUFS) cho Chatting."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from hbt.shared.audio_mix import (
    AUDIO_EXTS as SUPPORTED_AUDIO_EXTS,
)
from hbt.shared.audio_mix import (
    BGM_PRENORM_LUFS,
    MASTER_SR,
    TARGET_LUFS,
    build_bgm_playlist,
    list_music_files,
    mix_voice_with_bgm_ducking,
    pick_initial_music,
    render_bgm_playlist_wav,
)

logger = logging.getLogger(__name__)


def mix_voice_and_bgm_playlist(
    voice_mix_wav: Path,
    library_dir: Path,
    music_name: str | None,
    total_duration: float,
    out_wav: Path,
    workdir: Path,
) -> Path:
    """Trộn track giọng với Playlist BGM (-27 LUFS + ducking) -> 2-pass `-14.0 LUFS` @ 48kHz."""
    playlist = build_bgm_playlist(library_dir, music_name, total_duration, crossfade_s=2.0)
    if not playlist:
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
        mix_voice_with_bgm_ducking(
            voice_mix_wav,
            bgm_wav,
            out_wav,
            total_duration=total_duration,
            target_lufs=TARGET_LUFS,
            sample_rate=MASTER_SR,
        )
        return out_wav
    except Exception as e:
        logger.warning("Trộn Playlist BGM thất bại: %s, giữ nguyên track giọng thuần", e)
        shutil.copyfile(voice_mix_wav, out_wav)
        return out_wav
    finally:
        bgm_wav.unlink(missing_ok=True)


__all__ = [
    "SUPPORTED_AUDIO_EXTS",
    "build_bgm_playlist",
    "list_music_files",
    "mix_voice_and_bgm_playlist",
    "pick_initial_music",
    "render_bgm_playlist_wav",
]
