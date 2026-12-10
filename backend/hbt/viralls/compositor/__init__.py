"""Tầng 4 — Compositor: LayoutSpec tâm 540px, nền pre-bake, cache Karaoke LRU & stream 60fps."""

from hbt.viralls.compositor.backdrop_baker import BakedBackdrop, bake_static_backdrop
from hbt.viralls.compositor.karaoke_cache import KaraokePillCache
from hbt.viralls.compositor.layout_spec import (
    CANVAS_H,
    CANVAS_W,
    CENTER_X,
    TEXT_LEFT,
    TEXT_MAX_W,
    TEXT_RIGHT,
    LayoutSpec,
    compute_layout_spec,
)
from hbt.viralls.compositor.stream_renderer import stream_viralls_video
from hbt.viralls.compositor.transitions import (
    TRANSITION_9X16_SEC,
    TRANSITION_16X9_SEC,
    apply_stage_transition,
    cubic_ease_in_out,
    transition_frame_count,
)

__all__ = [
    "CANVAS_H",
    "CANVAS_W",
    "CENTER_X",
    "TEXT_LEFT",
    "TEXT_MAX_W",
    "TEXT_RIGHT",
    "TRANSITION_9X16_SEC",
    "TRANSITION_16X9_SEC",
    "BakedBackdrop",
    "KaraokePillCache",
    "LayoutSpec",
    "apply_stage_transition",
    "bake_static_backdrop",
    "compute_layout_spec",
    "cubic_ease_in_out",
    "stream_viralls_video",
    "transition_frame_count",
]
