"""Động cơ thứ 5: Viralls (`/viralls`) — Ingest, Channel Radar, Vision Director & Render 60fps."""

from hbt.viralls.ingest import ingest_source, scan_channel_or_search
from hbt.viralls.models import (
    DEFAULT_SOURCE_CACHE_MAX_BYTES,
    MAX_FREEZE_CALLOUT_BEATS,
    MAX_INTENSITY_FIVE_BEATS,
    STRONG_IMPACT_FX,
    VIRALLS_AI_MODEL,
    ContactSheetMeta,
    IngestResult,
    SourceMeta,
    ThumbnailConfig,
    ViralCandidate,
    VirallsBeat,
    VirallsProject,
    VirallsScriptResult,
    VirallsStyle,
)
from hbt.viralls.packaging import (
    compute_laplacian_sharpness,
    extract_sharpest_hero_frame,
    generate_viralls_publish_kit,
    generate_viralls_thumbnails,
)
from hbt.viralls.preflight import PreflightIssue, PreflightReport, run_viralls_preflight
from hbt.viralls.render import VirallsRenderResult, render_viralls
from hbt.viralls.storage import (
    cleanup_source_cache,
    create_viralls_project,
    delete_viralls_project,
    list_viralls_projects,
    load_viralls_project,
    save_viralls_project,
    slugify_viralls,
    viralls_project_dir,
    viralls_root,
)
from hbt.viralls.timelock import (
    LockedBeat,
    TimeLockPlan,
    build_timelock_plan,
    synthesize_viralls_beats,
)
from hbt.viralls.vision_director import (
    extract_timestamped_contact_sheet,
    generate_viralls_script,
    sanitize_viralls_beats,
)

__all__ = [
    "ContactSheetMeta",
    "DEFAULT_SOURCE_CACHE_MAX_BYTES",
    "IngestResult",
    "LockedBeat",
    "MAX_FREEZE_CALLOUT_BEATS",
    "MAX_INTENSITY_FIVE_BEATS",
    "PreflightIssue",
    "PreflightReport",
    "STRONG_IMPACT_FX",
    "SourceMeta",
    "ThumbnailConfig",
    "TimeLockPlan",
    "VIRALLS_AI_MODEL",
    "ViralCandidate",
    "VirallsBeat",
    "VirallsProject",
    "VirallsRenderResult",
    "VirallsScriptResult",
    "VirallsStyle",
    "build_timelock_plan",
    "cleanup_source_cache",
    "compute_laplacian_sharpness",
    "create_viralls_project",
    "delete_viralls_project",
    "extract_sharpest_hero_frame",
    "extract_timestamped_contact_sheet",
    "generate_viralls_publish_kit",
    "generate_viralls_script",
    "generate_viralls_thumbnails",
    "ingest_source",
    "list_viralls_projects",
    "load_viralls_project",
    "render_viralls",
    "run_viralls_preflight",
    "sanitize_viralls_beats",
    "save_viralls_project",
    "scan_channel_or_search",
    "slugify_viralls",
    "synthesize_viralls_beats",
    "viralls_project_dir",
    "viralls_root",
]
