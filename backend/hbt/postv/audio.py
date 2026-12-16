"""Nhận diện nhạc nền BGM tuyệt đối từ `library/music/` và dựng Playlist acrossfade cho PostV."""

from __future__ import annotations

import logging
import random
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from hbt.config import REPO_ROOT
from hbt.library import MusicLibrary
from hbt.models import Music
from hbt.postv.models import PostvProject
from hbt.shared.asset_director.freshness import FreshnessMemory
from hbt.shared.audio_mix import (
    BGM_PRENORM_LUFS,
    MASTER_SR,
    TARGET_LUFS,
    build_bgm_playlist,
    build_outro_audio_48k,
    join_audio_48k,
    list_music_files,
    mix_voice_with_bgm_ducking,
    render_bgm_playlist_wav,
    render_smart_bgm_wav,
)
from hbt.shared.audio_mix import (
    prepare_sfx_clip as _shared_prepare_sfx_clip,
)
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio

SFX_EXTS = (".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac")
_TRANSITION_KEYWORDS = ("swoosh", "whoosh", "pop", "retrieve", "ting", "chime", "click", "swipe")
_EMPHASIS_KEYWORDS = ("bass", "drop", "scratch", "laugh", "trumpet", "trombone", "boom", "hit")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BgmTrack:
    id: str
    file: str
    title: str
    credit: str
    path: Path

    def to_music(self, file_override: str | None = None) -> Music:
        return Music(file=file_override or self.file, credit=self.credit)


def resolve_library_dir(library_dir: Path | str | None = None) -> Path:
    """Trả về đường dẫn tuyệt đối tới thư mục thư viện (`library/`)."""
    if library_dir is None:
        return (REPO_ROOT / "library").resolve()
    p = Path(library_dir)
    if not p.is_absolute():
        return (REPO_ROOT / p).resolve()
    return p.resolve()


def resolve_music_dir(library_dir: Path | str | None = None) -> Path:
    """Trả về đường dẫn tuyệt đối tới thư mục `library/music/`."""
    return resolve_library_dir(library_dir) / "music"


def _slug_fallback(stem: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")
    return clean or "bgm"


def list_available_bgm(library_dir: Path | str | None = None) -> list[BgmTrack]:
    """Quét `index.json` và file nhạc thực tế trong `library/music/` (đường dẫn tuyệt đối)."""
    lib_root = resolve_library_dir(library_dir)
    music_dir = lib_root / "music"
    items: list[BgmTrack] = []
    seen_files: set[Path] = set()

    try:
        entries = MusicLibrary(lib_root).list()
    except Exception as exc:
        log.warning("Không đọc được index.json trong %s: %s", music_dir, exc)
        entries = []

    for entry in entries:
        target = (music_dir / entry.file).resolve()
        if target.is_file():
            items.append(
                BgmTrack(
                    id=entry.id,
                    file=entry.file,
                    title=entry.title,
                    credit=entry.credit,
                    path=target,
                )
            )
            seen_files.add(target)

    # Bổ sung file âm thanh có thật trên đĩa nếu chưa khai báo trong index.json
    for path in list_music_files(lib_root):
        resolved = path.resolve()
        if resolved not in seen_files:
            items.append(
                BgmTrack(
                    id=_slug_fallback(path.stem),
                    file=path.name,
                    title=path.stem,
                    credit="",
                    path=resolved,
                )
            )
            seen_files.add(resolved)

    return items


def _rank_bgm_tracks_by_freshness(
    items: list[BgmTrack],
    memory: FreshnessMemory,
) -> list[BgmTrack]:
    cur_seq = memory.current_video_seq()

    def _score_key(entry_item: tuple[int, BgmTrack]) -> tuple[int, float, int, int]:
        idx, track = entry_item
        entry = memory.get_entry("bgm", track.path.name)
        if entry is None:
            return (0, 0.0, -1, idx)
        last_seq = int(entry.get("last_video_seq", -1))
        penalty = memory.total_penalty("bgm", track.path.name, video_seq=cur_seq)
        in_cd = 1 if memory.is_in_cooldown("bgm", track.path.name, video_seq=cur_seq) else 0
        return (in_cd, penalty, last_seq, idx)

    return [track for _, track in sorted(enumerate(items), key=_score_key)]


def pick_default_bgm(
    library_dir: Path | str | None = None,
    preferred_id: str | None = None,
    rng: random.Random | None = None,
    *,
    workspace_dir: Path | str | None = None,
    record_usage: bool = False,
) -> BgmTrack | None:
    """Chọn bài BGM theo `preferred_id`, `FreshnessMemory` hoặc ngẫu nhiên."""
    items = list_available_bgm(library_dir)
    if not items:
        return None

    chosen: BgmTrack | None = None
    if preferred_id and preferred_id.strip():
        needle = preferred_id.strip()
        for track in items:
            if needle in (track.id, track.file, track.path.name, track.path.stem):
                chosen = track
                break

    memory: FreshnessMemory | None = None
    if workspace_dir is not None:
        memory = FreshnessMemory(Path(workspace_dir) / "asset_usage.json")

    if chosen is None:
        if memory is not None:
            ordered = list(items)
            if rng is not None:
                rng.shuffle(ordered)
            chosen = _rank_bgm_tracks_by_freshness(ordered, memory)[0]
        else:
            chooser = rng or random
            chosen = chooser.choice(items)

    if memory is not None and record_usage and chosen is not None:
        seq = memory.advance_video_seq()
        memory.record_usage(
            "bgm",
            chosen.path.name,
            source="local",
            source_id=chosen.id,
            video_seq=seq,
        )

    return chosen


def resolve_project_music_src(
    project: PostvProject,
    project_dir: Path,
    library_dir: Path | str | None = None,
) -> Path | None:
    """Tìm file nhạc nền của dự án: ưu tiên trong project_dir, rơi về `library/music/`."""
    if project.music is None:
        return None
    lib_root = resolve_library_dir(library_dir)
    music_dir = lib_root / "music"

    if project.music.file:
        local = (project_dir / project.music.file).resolve()
        if local.is_file():
            return local
        in_lib = (music_dir / project.music.file).resolve()
        if in_lib.is_file():
            return in_lib

    if project.music.credit:
        for track in list_available_bgm(lib_root):
            if track.credit and track.credit == project.music.credit:
                return track.path
    return None


def build_postv_bgm_playlist_wav(
    library_dir: Path | str | None,
    first_music_name: str | None,
    total_duration: float,
    out_wav: Path,
    crossfade_s: float = 2.0,
    *,
    workspace_dir: Path | str | None = None,
    record_usage: bool = False,
) -> list[tuple[Path, float]]:
    """Tạo Playlist BGM phủ kín 100% `total_duration` với `acrossfade=d=2.0` @ 48 kHz."""
    lib_root = resolve_library_dir(library_dir)
    memory = (
        FreshnessMemory(Path(workspace_dir) / "asset_usage.json")
        if workspace_dir is not None
        else None
    )
    chosen_first = first_music_name
    if not chosen_first and memory is not None:
        ranked = _rank_bgm_tracks_by_freshness(list_available_bgm(lib_root), memory)
        if ranked:
            chosen_first = ranked[0].path.name
    playlist = build_bgm_playlist(lib_root, chosen_first, total_duration, crossfade_s=crossfade_s)
    if not playlist:
        return []
    render_bgm_playlist_wav(
        playlist,
        total_duration,
        out_wav,
        crossfade_s=crossfade_s,
        fade_out_s=2.0,
        volume_db=None,
        bgm_lufs=BGM_PRENORM_LUFS,
        sample_rate=MASTER_SR,
    )
    if memory is not None and record_usage:
        seq = memory.advance_video_seq()
        primary = playlist[0][0]
        memory.record_usage(
            "bgm",
            primary.name,
            source="local",
            source_id=primary.stem,
            video_seq=seq,
        )
        seen_names = {primary.name}
        for extra, _dur in playlist[1:]:
            if extra.name not in seen_names:
                seen_names.add(extra.name)
                memory.record_usage(
                    "bgm",
                    extra.name,
                    source="local",
                    source_id=extra.stem,
                    video_seq=max(0, seq - 1),
                )
    return playlist


def list_sfx_files(library_dir: Path | str | None = None) -> list[Path]:
    """Quét toàn bộ file hiệu ứng âm thanh trong `library/sfx/`."""
    sfx_dir = resolve_library_dir(library_dir) / "sfx"
    if not sfx_dir.is_dir():
        return []
    return sorted(
        [p for p in sfx_dir.iterdir() if p.is_file() and p.suffix.lower() in SFX_EXTS],
        key=lambda p: p.name.casefold(),
    )


def categorize_sfx_files(library_dir: Path | str | None = None) -> tuple[list[Path], list[Path]]:
    """Phân loại SFX thành (chuyển cảnh thẻ, nhấn mạnh/cao trào) từ `library/sfx/`."""
    all_sfx = list_sfx_files(library_dir)
    if not all_sfx:
        return [], []
    transitions = [p for p in all_sfx if any(kw in p.stem.lower() for kw in _TRANSITION_KEYWORDS)]
    emphases = [p for p in all_sfx if any(kw in p.stem.lower() for kw in _EMPHASIS_KEYWORDS)]
    if not transitions:
        transitions = list(all_sfx)
    if not emphases:
        emphases = list(all_sfx)
    return transitions, emphases


def prepare_sfx_clip(
    src: Path,
    out_wav: Path,
    max_duration: float = 0.75,
    fade_out: float = 0.12,
) -> Path:
    """Giải mã, cắt gọn theo `max_duration` @ 48kHz stereo clamped cho clip SFX/meme."""
    _ = fade_out
    if out_wav.is_file() and out_wav.stat().st_size > 1000:
        return out_wav
    return _shared_prepare_sfx_clip(src, out_wav, max_dur_s=max_duration, sample_rate=MASTER_SR)


def prep_postv_voice_48k(src: Path, dst: Path) -> Path:
    """Chuẩn hoá giọng PostV về 48 kHz mono (-14 LUFS, highpass 70Hz, trễ 0.2s, đệm 1.6s)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    af = (
        f"highpass=f=70,adelay=200:all=1,apad=pad_dur=1.6,"
        f"loudnorm=I=-14:TP=-1.5:LRA=11,aresample={MASTER_SR}"
    )
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-i",
            str(src),
            "-af",
            af,
            "-ac",
            "1",
            "-ar",
            str(MASTER_SR),
            "-c:a",
            "pcm_s16le",
            str(dst),
        ],
        timeout=60.0,
    )
    return dst


def trim_postv_voice_tail_48k(src: Path, dst: Path, voice_end: float, pad: float = 1.6) -> Path:
    """Cắt đuôi giọng PostV ở `voice_end`, fade-out 80ms, đệm `pad`, chuẩn hoá 48 kHz."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fade_st = max(float(voice_end) - 0.08, 0.0)
    af = (
        f"atrim=end={voice_end:.3f},afade=t=out:st={fade_st:.3f}:d=0.08,"
        f"apad=pad_dur={pad:.3f},loudnorm=I=-14:TP=-1.5:LRA=11,aresample={MASTER_SR}"
    )
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-i",
            str(src),
            "-af",
            af,
            "-ac",
            "1",
            "-ar",
            str(MASTER_SR),
            "-c:a",
            "pcm_s16le",
            str(dst),
        ],
        timeout=60.0,
    )
    return dst


def trim_postv_preview_audio_48k(src: Path, seconds: float, dst: Path, fade: float = 0.3) -> Path:
    """Cắt âm thanh Xem nhanh 48 kHz stereo có fade-out sạch ở cuối."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.1, float(seconds))
    fade_d = min(float(fade), dur)
    fade_st = max(dur - fade_d, 0.0)
    af = (
        f"atrim=0:{dur:.6f},afade=t=out:st={fade_st:.6f}:d={fade_d:.3f},"
        f"aresample={MASTER_SR},aformat=sample_fmts=fltp:channel_layouts=stereo"
    )
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-i",
            str(src),
            "-af",
            af,
            "-ar",
            str(MASTER_SR),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(dst),
        ],
        timeout=60.0,
    )
    return dst


def mix_postv_audio_48k(
    voice_wav: Path,
    bgm_wav: Path | None,
    total_duration: float,
    out_wav: Path,
    *,
    sfx: Sequence[tuple[Path, float, float]] = (),
    punch_duck_windows: Sequence[tuple[float, float]] | None = None,
    bgm_prenorm_lufs: float | None = None,
) -> float | None:
    """Trộn giọng + BGM ducking + SFX/bíp 1 kHz/meme về -14.0 LUFS @ 48 kHz stereo."""
    sfx_events = [(Path(p), int(round(max(0.0, float(at)) * 1000.0))) for p, at, _ in sfx]
    sfx_volumes = [float(vol) for _, _, vol in sfx]
    return mix_voice_with_bgm_ducking(
        voice_wav,
        bgm_wav,
        out_wav,
        total_duration=total_duration,
        target_lufs=TARGET_LUFS,
        sample_rate=MASTER_SR,
        sfx_events=sfx_events,
        sfx_volumes=sfx_volumes,
        punch_duck_windows=punch_duck_windows,
        bgm_prenorm_lufs=bgm_prenorm_lufs,
        max_sfx_volume=0.75,
    )


__all__ = [
    "BgmTrack",
    "build_outro_audio_48k",
    "build_postv_bgm_playlist_wav",
    "categorize_sfx_files",
    "join_audio_48k",
    "list_available_bgm",
    "list_sfx_files",
    "mix_postv_audio_48k",
    "pick_default_bgm",
    "prep_postv_voice_48k",
    "prepare_sfx_clip",
    "render_smart_bgm_wav",
    "resolve_library_dir",
    "resolve_music_dir",
    "resolve_project_music_src",
    "trim_postv_preview_audio_48k",
    "trim_postv_voice_tail_48k",
]
