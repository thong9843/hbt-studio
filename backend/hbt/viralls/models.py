"""Mô hình dữ liệu Pydantic cho động cơ Viralls (`/viralls`)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

VIRALLS_AI_MODEL = "gemini-3.1-flash-lite"
VirallsDirectorModel = Literal[
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]
VIRALLS_DIRECTOR_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)
DEFAULT_VIRALLS_DIRECTOR_MODEL: VirallsDirectorModel = "gemini-3.5-flash-lite"
VisualSource = Literal["source_video", "wikimedia_photo"]
VisualFocus = Literal[
    "interior_detail",
    "mechanical_detail",
    "cargo_space",
    "exterior_action",
    "talking_head_cabin",
    "general",
]
_VALID_VISUAL_FOCUS: frozenset[str] = frozenset(
    {
        "interior_detail",
        "mechanical_detail",
        "cargo_space",
        "exterior_action",
        "talking_head_cabin",
        "general",
    }
)


def normalize_visual_focus(value: Any) -> VisualFocus:
    """Chuẩn hóa nhãn loại cảnh quay `visual_focus`, rơi về `general` nếu lạ/rỗng."""
    clean = str(value or "").strip().lower()
    if clean in _VALID_VISUAL_FOCUS:
        return clean  # type: ignore[return-value]
    return "general"


DEFAULT_SOURCE_CACHE_MAX_BYTES = 2 * 1024**3  # 2 GB LRU source cache
MAX_INTENSITY_FIVE_BEATS = 2
MAX_FREEZE_CALLOUT_BEATS = 1
STRONG_IMPACT_FX: frozenset[str] = frozenset({"punch_zoom_shake", "freeze_red_callout"})

NarrativeTone = Literal["shock_twist", "myth_reveal", "dramatic_narration"]
NarrativeMode = Literal["plot_twist_misdirect", "truth_decode"]
InputMode = Literal["guided_link", "topic_chat"]
ViralSlotType = Literal[
    "hook_bait",
    "setup_misdirect",
    "tension_clue",
    "twist_reveal",
    "closing_payoff",
]
FrameLayout = Literal["smart_blur", "headline_frame"]


def default_narrative_mode_for_tone(tone: str) -> NarrativeMode:
    """Ánh xạ mặc định giọng điệu kể -> luồng kịch bản (`truth_decode` / `plot_twist_misdirect`)."""
    if str(tone or "").strip().lower() == "myth_reveal":
        return "truth_decode"
    return "plot_twist_misdirect"


class VerifiedFact(BaseModel):
    """Một dữ kiện thật đã kiểm chứng từ transcript/hình nguồn cho TruthAnchor."""

    id: str
    fact: str = ""
    source_evidence: str = ""


class StoryBlueprint(BaseModel):
    """Khối Neo Sự Thật (TruthAnchor) khóa đích đến trước khi viết lời thoại."""

    narrative_mode: NarrativeMode = "plot_twist_misdirect"
    central_subject: str = ""
    false_expectation_setup: str = ""
    verified_facts: list[VerifiedFact] = Field(default_factory=list)
    real_truth_payoff: str = ""
    closing_punch: str = ""


BeatRole = Literal[
    "hook",
    "setup",
    "build",
    "tension",
    "evidence",
    "impact",
    "twist",
    "payoff",
    "reaction",
    "outro",
]
ShotAudioTag = Literal["clean_action", "clean_quote", "host_speech", "quiet_or_music"]
EvidenceMode = Literal["none", "source_audio", "sfx_evidence"]
OrigAudioMode = Literal["mute", "low", "pause_listen"]
ImpactFx = Literal[
    "none",
    "slow_push_in",
    "punch_zoom_shake",
    "freeze_red_callout",
    "slow_mo_twist",
]
CalloutRevealMode = Literal["tease_then_reveal", "direct_highlight", "off"]
TargetDurationPreset = Literal[
    "short_30s",
    "short_45s",
    "standard_65s",
    "story_100s",
    "deep_180s",
]
ThumbnailPreset = Literal["red_spotlight", "split_contrast", "editorial_hook"]


def pacing_budget_for_beats(
    beat_count: int,
    preset: TargetDurationPreset = "standard_65s",
) -> tuple[int, int]:
    """Trả về `(max_intensity_5, max_freeze_red_callout)` tương ứng độ dài dự án."""
    if preset == "short_30s":
        return (1, 1)
    if beat_count <= 8 or preset == "short_45s":
        return (MAX_INTENSITY_FIVE_BEATS, MAX_FREEZE_CALLOUT_BEATS)
    if preset == "deep_180s":
        return (5, 3)
    if preset == "story_100s":
        return (4, 2)
    return (3, 2)


class ShotInfo(BaseModel):
    """Một shot liên tục thực tế trong `source.mp4` tách bằng FFmpeg scene-cut detection."""

    shot_id: str
    start: float = Field(ge=0.0)
    end: float = Field(ge=0.0)
    mid: float = Field(ge=0.0)
    audio_tag: ShotAudioTag | None = None
    peak_dbfs: float | None = None
    rms_dbfs: float | None = None
    speech_ratio: float | None = None
    source_transcript: str = ""
    visual_cluster_id: str | None = None
    is_talking_head_cabin: bool = False
    visual_focus: VisualFocus = "general"

    @field_validator("visual_focus", mode="before")
    @classmethod
    def _norm_shot_visual_focus(cls, value: Any) -> VisualFocus:
        return normalize_visual_focus(value)


class SelectedSegment(BaseModel):
    """Một phân đoạn trích từ video nguồn dài và ánh xạ sang mốc cục bộ trên `source.mp4`."""

    orig_start: float = Field(ge=0.0)
    orig_end: float = Field(ge=0.0)
    local_start: float = Field(ge=0.0)
    local_end: float = Field(ge=0.0)
    chapter_title: str = ""
    reason: str = ""
    is_broll_supplement: bool = False


def now_iso() -> str:
    """Trả về dấu thời gian ISO-8601 UTC hiện tại."""
    return datetime.now(UTC).isoformat()


def _clamp_focus_xy(value: Any) -> tuple[float, float]:
    """Chuẩn hóa tọa độ tâm `(x, y)` về `[0.0, 1.0]`."""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            x = max(0.0, min(1.0, float(value[0])))
            y = max(0.0, min(1.0, float(value[1])))
            return (round(x, 4), round(y, 4))
        except (TypeError, ValueError):
            pass
    return (0.5, 0.5)


class SourceMeta(BaseModel):
    """Thông tin video nguồn gốc dùng cho Ingest, Credit và Auto-Cleanup."""

    url: str = ""
    input_mode: InputMode = "guided_link"
    topic_prompt: str = ""
    story_angle: str = ""
    platform: str = "youtube"
    video_id: str = ""
    channel_name: str = ""
    channel_handle: str = ""
    original_title: str = ""
    duration_sec: float = Field(default=0.0, ge=0.0)
    original_duration_sec: float = Field(default=0.0, ge=0.0)
    section_start: float | None = Field(default=None, ge=0.0)
    section_end: float | None = Field(default=None, ge=0.0)
    selected_segments: list[SelectedSegment] = Field(default_factory=list)
    selected_story_chapter: str = ""
    shots: list[ShotInfo] = Field(default_factory=list)
    banned_shot_ids: list[str] = Field(default_factory=list)
    talking_head_cabin_shot_ids: list[str] = Field(default_factory=list)
    climax_facts: list[str] = Field(default_factory=list)
    auto_cleanup_source: bool = True
    transcript: str = ""
    source_has_speech: bool = False
    context_notes: str = ""
    reference_urls: list[str] = Field(default_factory=list)

    def default_credit_label(self) -> str:
        """Sinh nhãn nguồn chuẩn `Credit: @handle` (luôn khác rỗng)."""
        handle = (self.channel_handle or "").strip()
        if handle:
            normalized = handle if handle.startswith("@") else f"@{handle}"
            return f"Credit: {normalized}"
        name = (self.channel_name or "").strip()
        if name:
            return f"Credit: {name}"
        return "Credit: @source"


class WikimediaCredit(BaseModel):
    """Thông tin ghi nhận nguồn ảnh tư liệu Wikimedia Commons cho Publish Kit."""

    beat_id: str = ""
    title: str = ""
    url: str = ""
    artist: str = ""
    license: str = ""
    local_path: str = ""


class VirallsStyle(BaseModel):
    """Phong cách kể chuyện, khung hình và tín hiệu thương hiệu của dự án Viralls."""

    narrative_tone: NarrativeTone = "shock_twist"
    frame_layout: FrameLayout = "smart_blur"
    headline_text: str = ""
    credit_label: str = "Credit: @source"
    voice_id: str = "adam_bua"
    voice_speed: float = Field(default=1.08, ge=0.7, le=1.5)
    music_mood: str = "kich_tinh"
    bgm_track: str = "auto"
    include_outro: bool = True
    mute_source_on_vo: bool = True
    callout_reveal_mode: CalloutRevealMode = "off"
    target_duration_preset: TargetDurationPreset = "standard_65s"
    director_model: VirallsDirectorModel = DEFAULT_VIRALLS_DIRECTOR_MODEL
    narrative_mode: NarrativeMode | None = None

    @field_validator("narrative_mode", mode="before")
    @classmethod
    def _normalize_narrative_mode(cls, value: Any) -> NarrativeMode | None:
        clean = str(value or "").strip().lower()
        if clean in ("plot_twist_misdirect", "truth_decode"):
            return clean  # type: ignore[return-value]
        return None

    @field_validator("director_model", mode="before")
    @classmethod
    def _normalize_director_model(cls, value: Any) -> VirallsDirectorModel:
        clean = str(value or "").strip()
        while clean.startswith("models/"):
            clean = clean[len("models/") :].strip()
        if clean in VIRALLS_DIRECTOR_MODELS:
            return clean  # type: ignore[return-value]
        return DEFAULT_VIRALLS_DIRECTOR_MODEL

    @field_validator("credit_label")
    @classmethod
    def _validate_credit_label(cls, value: str) -> str:
        clean = (value or "").strip()
        if not clean:
            raise ValueError("credit_label bắt buộc khác rỗng để ghi nhận nguồn gốc")
        return clean


class VirallsBeat(BaseModel):
    """Một phân đoạn cắt dựng (beat) trên video nguồn kèm lời thuyết minh và hiệu ứng."""

    id: str
    beat_role: BeatRole = "build"
    intensity: int = Field(default=2, ge=1, le=5)
    src_start: float = Field(ge=0.0)
    src_end: float = Field(ge=0.0)
    voice: str = ""
    orig_audio_mode: OrigAudioMode = "mute"
    impact_fx: ImpactFx = "none"
    impact_offset_ratio: float = Field(default=0.65, ge=0.0, le=1.0)
    focus_xy: tuple[float, float] = (0.5, 0.5)
    callout_text: str | None = None
    stat_callout: str | None = None
    sfx_query: str | None = None
    shot_ids: list[str] = Field(default_factory=list)
    focus_shot_id: str | None = None
    focus_subject: str = ""
    visual_match: str = ""
    evidence_mode: EvidenceMode = "none"
    visual_source: VisualSource = "source_video"
    visual_intent: str = ""
    visual_focus: VisualFocus = "general"
    slot_type: ViralSlotType | None = None
    fact_ids: list[str] = Field(default_factory=list)
    broll_entity_en: str = ""
    broll_query: str = ""
    broll_image_path: str | None = None
    broll_credit: str = ""
    broll_url: str = ""
    broll_secondary_image_path: str | None = None
    broll_secondary_credit: str = ""
    broll_secondary_url: str = ""

    @field_validator("slot_type", mode="before")
    @classmethod
    def _normalize_slot_type(cls, value: Any) -> ViralSlotType | None:
        clean = str(value or "").strip().lower()
        if clean in (
            "hook_bait",
            "setup_misdirect",
            "tension_clue",
            "twist_reveal",
            "closing_payoff",
        ):
            return clean  # type: ignore[return-value]
        return None

    @field_validator("visual_focus", mode="before")
    @classmethod
    def _norm_beat_visual_focus(cls, value: Any) -> VisualFocus:
        return normalize_visual_focus(value)

    @field_validator("focus_xy", mode="before")
    @classmethod
    def _normalize_focus_xy(cls, value: Any) -> tuple[float, float]:
        return _clamp_focus_xy(value)


class ThumbnailConfig(BaseModel):
    """Cấu hình ảnh bìa Clickbait Thumbnail Pro cho dự án Viralls."""

    preset: ThumbnailPreset = "red_spotlight"
    hook_text: str = ""
    hero_beat_id: str = ""
    focus_xy: tuple[float, float] = (0.5, 0.5)

    @field_validator("focus_xy", mode="before")
    @classmethod
    def _normalize_focus_xy(cls, value: Any) -> tuple[float, float]:
        return _clamp_focus_xy(value)


class ScriptMeta(BaseModel):
    """Metadata lần sinh kịch bản (phát hiện fallback và lý do lỗi thật)."""

    used_fallback: bool = False
    model_used: str = VIRALLS_AI_MODEL
    director_model_requested: str = DEFAULT_VIRALLS_DIRECTOR_MODEL
    director_model_used: str = ""
    fallback_reason: str = ""
    story_blueprint: StoryBlueprint | None = None
    central_subject: str = ""
    core_thesis: str = ""
    spoken_narrative: str = ""
    talking_head_cabin_shot_ids: list[str] = Field(default_factory=list)
    burned_in_text_banned_ids: list[str] = Field(default_factory=list)
    off_topic_meme_banned_ids: list[str] = Field(default_factory=list)
    off_topic_brand_banned_ids: list[str] = Field(default_factory=list)
    numeric_consistency_violations: list[dict[str, Any]] = Field(default_factory=list)
    numeric_auto_repairs: list[dict[str, Any]] = Field(default_factory=list)


class VirallsProject(BaseModel):
    """Schema tổng của dự án Viralls lưu tại `workspace/viralls/<slug>/project.json`."""

    slug: str
    source: SourceMeta = Field(default_factory=SourceMeta)
    style: VirallsStyle = Field(default_factory=VirallsStyle)
    beats: list[VirallsBeat] = Field(default_factory=list)
    thumbnail: ThumbnailConfig = Field(default_factory=ThumbnailConfig)
    wikimedia_credits: list[WikimediaCredit] = Field(default_factory=list)
    publish_draft: dict[str, Any] = Field(default_factory=dict)
    script_meta: ScriptMeta = Field(default_factory=ScriptMeta)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ViralCandidate(BaseModel):
    """Ứng viên clip từ Channel Radar hoặc tìm kiếm từ khóa (0 MB tải video)."""

    video_id: str
    url: str
    title: str
    channel: str = ""
    duration_sec: float = 0.0
    view_count: int = 0
    thumbnail: str = ""
    viral_score: int = Field(default=50, ge=1, le=100)
    curiosity_hook: str = ""
    reason: str = ""


class IngestResult(BaseModel):
    """Kết quả bước tải & chuẩn hóa nguồn của `ingest_source`."""

    source_path: Path
    source_meta: SourceMeta
    transcript: str = ""
    chapters: list[dict[str, Any]] = Field(default_factory=list)
    heatmap: list[dict[str, Any]] = Field(default_factory=list)
    downloaded_section: tuple[float, float] | None = None
    selected_segments: list[SelectedSegment] = Field(default_factory=list)
    selected_story_chapter: str = ""
    climax_facts: list[str] = Field(default_factory=list)
    shots: list[ShotInfo] = Field(default_factory=list)
    evicted_cache_files: list[str] = Field(default_factory=list)


class ContactSheetMeta(BaseModel):
    """Thông số lưới khung hình có nhãn timestamp dùng gửi cho Vision Director."""

    image_path: Path
    extra_image_paths: list[Path] = Field(default_factory=list)
    width: int
    height: int
    cols: int
    rows: int
    frame_count: int
    duration_sec: float
    timestamps_sec: list[float] = Field(default_factory=list)
    shot_ids: list[str] = Field(default_factory=list)
    shot_clusters: dict[str, str] = Field(default_factory=dict)
    auto_banned_shot_ids: list[str] = Field(default_factory=list)


class VirallsScriptResult(BaseModel):
    """Kết quả sinh kịch bản & hậu kiểm PacingGovernor từ AI Vision Director."""

    headline_text: str
    thumbnail_hook: str
    hero_beat_id: str
    beats: list[VirallsBeat]
    thumbnail: ThumbnailConfig
    contact_sheet: ContactSheetMeta
    shots: list[ShotInfo] = Field(default_factory=list)
    banned_shot_ids: list[str] = Field(default_factory=list)
    burned_in_text_banned_ids: list[str] = Field(default_factory=list)
    off_topic_meme_banned_ids: list[str] = Field(default_factory=list)
    off_topic_brand_banned_ids: list[str] = Field(default_factory=list)
    numeric_consistency_violations: list[dict[str, Any]] = Field(default_factory=list)
    numeric_auto_repairs: list[dict[str, Any]] = Field(default_factory=list)
    talking_head_cabin_shot_ids: list[str] = Field(default_factory=list)
    story_blueprint: StoryBlueprint | None = None
    central_subject: str = ""
    core_thesis: str = ""
    spoken_narrative: str = ""
    model: str = VIRALLS_AI_MODEL
    director_model_used: str = ""
    wikimedia_credits: list[WikimediaCredit] = Field(default_factory=list)
    numeric_consistency_violations: list[dict[str, Any]] = Field(default_factory=list)
    numeric_auto_repairs: list[dict[str, Any]] = Field(default_factory=list)
    used_fallback: bool = False
    fallback_reason: str = ""
