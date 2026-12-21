"""Hợp đồng dữ liệu bất biến 4 tầng cho pipeline Viralls (director/media/audio/compositor)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from hbt.viralls.models import (
    BeatRole,
    EvidenceMode,
    FrameLayout,
    ImpactFx,
    NarrativeMode,
    OrigAudioMode,
    StoryBlueprint,
    TargetDurationPreset,
    ViralSlotType,
    VisualSource,
    WikimediaCredit,
)


@dataclass(frozen=True)
class StoryBeatSpec:
    """Đầu ra bất biến cho 1 beat từ tầng `director/` (đã kèm ánh xạ phát âm VieNeu)."""

    beat_id: str
    slot_type: ViralSlotType
    beat_role: BeatRole
    fact_ids: tuple[str, ...]
    voice: str
    spoken_text: str
    display_tokens: tuple[str, ...]
    spoken_syllables: tuple[str, ...]
    token_map: tuple[tuple[int, int], ...]
    intensity: int
    preferred_shot_id: str | None
    src_start: float
    src_end: float
    visual_intent: str
    broll_entity_en: str
    broll_query: str
    visual_source: VisualSource
    visual_match: str
    impact_fx: ImpactFx
    impact_offset_ratio: float
    focus_xy: tuple[float, float]
    callout_text: str
    sfx_query: str | None
    orig_audio_mode: OrigAudioMode
    evidence_mode: EvidenceMode
    visual_focus: str = "general"
    stat_callout: str | None = None


@dataclass(frozen=True)
class StoryPlan:
    """Kịch bản 5 Ô bất biến (`TruthAnchor`) do `director/` xuất ra."""

    slug: str
    headline_text: str
    narrative_mode: NarrativeMode
    narrative_tone: str
    preset: TargetDurationPreset
    blueprint: StoryBlueprint | None
    beats: tuple[StoryBeatSpec, ...]
    banned_shot_ids: tuple[str, ...]
    hard_banned_shot_ids: tuple[str, ...]
    spoiler_shot_ids: tuple[str, ...]
    director_model_used: str
    central_subject: str = ""
    talking_head_cabin_shot_ids: tuple[str, ...] = ()
    era_year_hint: int | None = None
    explicit_model_year: bool = False
    numeric_consistency_violations: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class MediaSubClip:
    """Một phân đoạn hình ảnh độc lập trong 1 beat (tối đa 3.5s/cụm)."""

    visual_source: VisualSource
    shot_id: str
    src_start: float
    src_end: float
    speed_factor: float
    image_path: str | None
    timeline_dur: float
    motion_style: str
    visual_cluster_id: str
    is_static_clip: bool = False
    is_talking_head_cabin: bool = False
    subject_matched_wikimedia: bool = True


@dataclass(frozen=True)
class MediaBeatSpec:
    """Beat đã khóa hình học thời gian & sub-clip bất biến do `media/` xuất ra."""

    beat_id: str
    beat_index: int
    slot_type: ViralSlotType
    beat_role: BeatRole
    intensity: int
    timeline_start: float
    timeline_end: float
    duration_sec: float
    voice_dur_sec: float
    visual_source: VisualSource
    subclips: tuple[MediaSubClip, ...]
    impact_fx: ImpactFx = "none"
    impact_offset_ratio: float = 0.5
    focus_xy: tuple[float, float] = (0.5, 0.5)
    freeze_at_local_s: float | None = None
    freeze_dur_s: float = 0.0
    callout_text: str | None = None
    sfx_query: str | None = None
    orig_audio_mode: OrigAudioMode = "duck"
    evidence_mode: EvidenceMode = "narration"
    wikimedia_credit: WikimediaCredit | None = None
    stat_callout: str | None = None


@dataclass(frozen=True)
class MediaPlan:
    """Kế hoạch media & time-lock bất biến do `media/` xuất ra."""

    source_path: Path
    source_width: int
    source_height: int
    source_duration_sec: float
    total_duration_sec: float
    locked_source_video_only: bool
    beats: tuple[MediaBeatSpec, ...]
    wikimedia_credits: tuple[WikimediaCredit, ...] = ()
    max_visual_cluster_hold_s: float = 0.0
    repeated_shot_ids: tuple[str, ...] = ()
    repeated_visual_cluster_beats: tuple[str, ...] = ()
    consecutive_same_motion: int = 0
    foreign_brand_broll_used: int = 0
    monotonic_timeline_violations: int = 0
    zoom_snapback_events: int = 0
    talking_head_cabin_ratio: float = 0.0
    subject_matched_wikimedia_ratio: float = 1.0


@dataclass(frozen=True)
class AudioTrack:
    """Trục âm thanh master đã khóa delta BGM/Voice & -14 LUFS do `audio/` xuất ra."""

    voice_full_wav: Path
    master_wav: Path
    total_duration_sec: float
    integrated_lufs: float | None
    bgm_to_voice_delta_db: float | None
    bgm_files: tuple[str, ...]
    sfx_files: tuple[str, ...]
    bgm_profile: str
    bgm_start_sec: float
    used_fallback_tts: bool
    voice_wavs: dict[str, Path]


@dataclass(frozen=True)
class KaraokeWord:
    """Một từ hiển thị Karaoke đã căn mốc thời gian trên master timeline."""

    text: str
    start_s: float
    end_s: float
    phrase_idx: int = 0
    chunk_break: bool = False


@dataclass(frozen=True)
class KaraokePhrase:
    """Cụm Karaoke 3–5 từ hiển thị cùng lúc trong vùng đối xứng `[160, 920]`."""

    phrase_idx: int
    start_s: float
    end_s: float
    words: tuple[KaraokeWord, ...]


@dataclass(frozen=True)
class WhisperTimings:
    """Toàn bộ mốc Karaoke bất biến do `audio/karaoke_align.py` xuất ra."""

    phrases: tuple[KaraokePhrase, ...]
    words: tuple[KaraokeWord, ...]
    alignment_source: Literal["whisper", "fallback"]
    fallback_reason: str
    word_coverage: float
    orphan_single_word_chunks: int
    min_chunk_dur_s: float


@dataclass(frozen=True)
class RenderManifest:
    """Biên bản dựng thô từ `compositor/`."""

    video_path: Path
    layout_mode: FrameLayout
    stage_rect: tuple[int, int, int, int]
    center_x: int
    text_left: int
    text_right: int
    overlays_used: tuple[str, ...]
    render_wall_s: float
    render_fps: float
    peak_cpu_pct: float
    peak_rss_mb: float


class VirallsRenderResult(BaseModel):
    """Kết quả xuất video Viralls đầy đủ cho API, runner và `scripts/viralls_audit.py`."""

    mode: Literal["preview", "final"]
    output_path: Path
    master_audio_path: Path
    storyboard_path: Path | None = None
    width: int
    height: int
    fps: int
    duration_sec: float
    alignment_source: Literal["whisper", "fallback"]
    whisper_fallback_reason: str = ""
    integrated_lufs: float | None = None
    bgm_to_voice_delta_db: float | None = None
    bgm_start_sec: float = 0.0
    karaoke_word_coverage: float = 1.0
    orphan_single_word_chunks: int = 0
    min_chunk_dur_s: float = 0.0
    source_cleaned: bool = False
    used_fallback_tts: bool = False
    preflight: Any = None
    cover_9x16_path: Path | None = None
    youtube_3x2_path: Path | None = None
    publish_txt_path: Path | None = None
    publish_kit_path: Path | None = None
    selected_bgm_files: list[str] = Field(default_factory=list)
    selected_sfx_files: list[str] = Field(default_factory=list)
    overlays_used: list[str] = Field(default_factory=list)
    wikimedia_broll_beats: int = 0
    wikimedia_credits: list[dict[str, Any]] = Field(default_factory=list)
    wiki_motions_used: list[str] = Field(default_factory=list)
    max_visual_cluster_hold_s: float = 0.0
    repeated_shot_ids: list[str] = Field(default_factory=list)
    repeated_visual_cluster_beats: list[str] = Field(default_factory=list)
    consecutive_same_motion: int = 0
    foreign_brand_broll_used: int = 0
    monotonic_timeline_violations: int = 0
    zoom_snapback_events: int = 0
    talking_head_cabin_ratio: float = 0.0
    subject_matched_wikimedia_ratio: float = 1.0
    layout_spec_summary: dict[str, Any] = Field(default_factory=dict)
    render_wall_s: float = 0.0
    render_fps: float = 0.0
    render_peak_cpu: float = 0.0
    render_peak_rss: float = 0.0
    warnings: list[str] = Field(default_factory=list)
