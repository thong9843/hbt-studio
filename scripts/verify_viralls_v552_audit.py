"""Kiểm định 1 lượt V5.5.2 (Ferrari `truth_decode` + Twist `plot_twist_misdirect`, hỗ trợ `--only`)."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import threading
import wave
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

from verify_viralls_v55_bugatti_audit import (
    _build_audit_grid,
    _monitor,
    _probe_av_streams,
)

from hbt.config import load_settings
from hbt.postv.voice import VieNeuProvider
from hbt.viralls.broll import (
    normalize_wikimedia_series_key,
    resolve_viralls_wikimedia_broll,
)
from hbt.viralls.effects import (
    KaraokeWord,
    chunk_karaoke_words,
    compute_karaoke_word_coverage,
)
from hbt.viralls.ingest import ingest_source
from hbt.viralls.models import (
    NarrativeMode,
    ScriptMeta,
    TargetDurationPreset,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.render import render_viralls
from hbt.viralls.storage import load_viralls_project, save_viralls_project
from hbt.viralls.timelock import build_timelock_plan, compute_max_visual_cluster_hold_s
from hbt.viralls.vision_director import (
    _sample_shot_mid_tile,
    compute_three_act_stats,
    generate_viralls_script,
    is_white_logo_slide_tile,
    validate_viral_blueprint,
)


def _run_case(
    *,
    case_key: str,
    url: str,
    tone: str,
    narrative_mode: NarrativeMode,
    preset: TargetDurationPreset,
    context_notes: str = "",
) -> dict[str, Any]:
    ws = ROOT / "workspace"
    audit_root = ws / "viralls" / "_v552_audit"
    audit_root.mkdir(parents=True, exist_ok=True)
    slug = f"_v552_{case_key}"
    pdir = ws / "viralls" / slug
    if pdir.exists():
        shutil.rmtree(pdir / "build", ignore_errors=True)
    pdir.mkdir(parents=True, exist_ok=True)
    settings = load_settings()

    print(
        f"\n==================== V5.5.2 CASE {case_key.upper()} ({narrative_mode}, {preset}) ===================="
    )
    ing = ingest_source(
        url,
        pdir,
        workspace_dir=ws,
        target_duration_preset=preset,
        context_notes=context_notes,
    )
    print(f"[{case_key}] selected_story_chapter={ing.selected_story_chapter!r}")
    print(
        f"[{case_key}] selected_segments={[s.model_dump() for s in ing.selected_segments]}"
    )

    script_res = generate_viralls_script(
        ing.source_path,
        ing.source_meta,
        tone=tone,
        narrative_mode=narrative_mode,
        validate_blueprint_retry=True,
        transcript=ing.transcript,
        contact_sheet_path=pdir / "contact_sheet.jpg",
        context_notes=context_notes,
        callout_reveal_mode="off",
        mute_source_on_vo=True,
        target_duration_preset=preset,
        director_model="gemini-3.6-flash",
        workspace_dir=ws,
        allow_offline_fallback=False,
    )
    assert not script_res.used_fallback
    assert script_res.story_blueprint is not None, (
        f"[{case_key}] Thiếu story_blueprint!"
    )

    bp_check = validate_viral_blueprint(
        {
            "story_blueprint": script_res.story_blueprint.model_dump(),
            "beats": [b.model_dump() for b in script_res.beats],
        },
        narrative_mode=narrative_mode,
        transcript=ing.transcript,
        duration_sec=ing.source_meta.duration_sec,
        target_duration_preset=preset,
    )
    print(f"[{case_key}] blueprint_check={bp_check}")

    resolved_beats = list(script_res.beats)
    wiki_credits = []
    if any(b.visual_source == "wikimedia_photo" for b in resolved_beats):
        resolved_beats, wiki_credits = resolve_viralls_wikimedia_broll(
            resolved_beats,
            settings.library_dir,
            source_path=ing.source_path,
            shots=script_res.shots or ing.source_meta.shots,
        )

    proj = VirallsProject(
        slug=slug,
        source=ing.source_meta.model_copy(
            update={
                "context_notes": context_notes,
                "shots": script_res.shots or ing.source_meta.shots,
                "banned_shot_ids": script_res.banned_shot_ids,
            }
        ),
        style=VirallsStyle(
            narrative_tone=tone,  # type: ignore[arg-type]
            narrative_mode=narrative_mode,
            frame_layout="smart_blur",
            headline_text=script_res.headline_text,
            credit_label=ing.source_meta.default_credit_label(),
            voice_id="adam_bua",
            bgm_track="auto",
            mute_source_on_vo=True,
            callout_reveal_mode="off",
            target_duration_preset=preset,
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
            story_blueprint=script_res.story_blueprint,
        ),
    )
    save_viralls_project(ws, proj)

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
    assert res.integrated_lufs is not None and -15.0 <= res.integrated_lufs <= -13.0, (
        res.integrated_lufs
    )
    assert stats["render_peak_cpu"] <= 40.0, stats
    assert stats["render_peak_rss_mb"] <= 650.0, stats

    latest_proj = load_viralls_project(ws, slug)
    wav_durs: dict[str, float] = {}
    for b in latest_proj.beats:
        wp = pdir / "build" / "tts" / f"voice_{b.id}.wav"
        if wp.is_file():
            with wave.open(str(wp), "rb") as wf:
                wav_durs[b.id] = wf.getnframes() / float(max(1, wf.getframerate()))
    plan = build_timelock_plan(
        latest_proj.beats,
        latest_proj.source.duration_sec,
        wav_durs,
        shots=latest_proj.source.shots,
        banned_shot_ids=latest_proj.source.banned_shot_ids,
        selected_segments=latest_proj.source.selected_segments,
    )

    timing_file = pdir / "build" / "viralls_timing.json"
    t_data = json.loads(timing_file.read_text(encoding="utf-8"))
    words = [KaraokeWord(**w) for w in t_data.get("words", [])]
    phrases = chunk_karaoke_words(words)
    orphan_chunks = [[w.text for w in p.words] for p in phrases if len(p.words) <= 1]
    karaoke_cov = compute_karaoke_word_coverage(plan, phrases)
    max_hold_s = compute_max_visual_cluster_hold_s(plan, latest_proj.source.shots)

    shot_map = {s.shot_id.upper(): s for s in latest_proj.source.shots}
    burned_banned_set = {x.upper() for x in script_res.burned_in_text_banned_ids}
    meme_banned_set = {x.upper() for x in script_res.off_topic_meme_banned_ids}

    used_shot_ids_all: list[str] = []
    used_cluster_ids_all: list[str] = []
    bright_white_beats = 0
    burned_used: list[str] = []
    meme_used: list[str] = []
    white_logo_shots: list[str] = []
    silent_dead_beats: list[str] = []
    leak_beats: list[tuple[str, str, str | None]] = []

    for b in plan.beats:
        if (
            not (b.voice or "").strip()
            and b.orig_audio_mode == "mute"
            and b.evidence_mode != "sfx_evidence"
        ):
            silent_dead_beats.append(b.beat_id)
        if b.orig_audio_mode == "pause_listen":
            for sid in b.shot_ids:
                sh = shot_map.get(sid.upper())
                if sh and sh.audio_tag != "clean_action":
                    leak_beats.append((b.beat_id, sid, sh.audio_tag))

        sids_in_beat: list[str] = list(b.shot_ids)
        if b.broll_segments:
            for seg in b.broll_segments:
                if seg.shot_clip and seg.shot_clip.shot_id:
                    sids_in_beat.append(seg.shot_clip.shot_id)
        beat_clusters: set[str] = set()
        for sid in dict.fromkeys(sids_in_beat):
            sid_u = sid.upper()
            used_shot_ids_all.append(sid_u)
            if sid_u in burned_banned_set:
                burned_used.append(sid_u)
            if sid_u in meme_banned_set:
                meme_used.append(sid_u)
            sh = shot_map.get(sid_u)
            if sh:
                cid = (sh.visual_cluster_id or sid_u).upper()
                beat_clusters.add(cid)
                used_cluster_ids_all.append(cid)
                tile = _sample_shot_mid_tile(ing.source_path, sh.mid, 160, 90)
                if is_white_logo_slide_tile(tile):
                    white_logo_shots.append(sid_u)
                tile.close()
        if "BRIGHT_WHITE_GRAPHIC" in beat_clusters:
            bright_white_beats += 1

    rep_shot_ids = len(used_shot_ids_all) - len(set(used_shot_ids_all))
    rep_cluster_ids = len(used_cluster_ids_all) - len(set(used_cluster_ids_all))

    seen_series: set[tuple[str, str]] = set()
    seen_burst_stems: set[str] = set()
    series_dups = 0
    for wc in latest_proj.wikimedia_credits:
        stem, norm_art, has_burst = normalize_wikimedia_series_key(wc.title, wc.artist)
        if (norm_art and stem and (stem, norm_art) in seen_series) or (
            has_burst and stem and stem in seen_burst_stems
        ):
            series_dups += 1
        if norm_art and stem:
            seen_series.add((stem, norm_art))
        if has_burst and stem:
            seen_burst_stems.add(stem)

    wiki_motions = list(res.wiki_motions_used)
    consec_same_motion = sum(
        1
        for idx_m in range(1, len(wiki_motions))
        if wiki_motions[idx_m] == wiki_motions[idx_m - 1]
    )
    wiki_broll_beats = sum(
        1 for b in plan.beats if b.visual_source == "wikimedia_photo"
    )

    assert bp_check["closing_payoff_beats"] == 1, bp_check
    assert bp_check["twist_reveal_beats"] >= 1, bp_check
    assert bp_check["dangling_anaphora_count"] == 0, bp_check
    assert bp_check["early_spoiler_violation"] == 0, bp_check
    assert len(burned_used) == 0, burned_used
    assert len(meme_used) == 0, meme_used
    assert rep_shot_ids == 0, used_shot_ids_all
    assert rep_cluster_ids == 0, used_cluster_ids_all
    assert bright_white_beats <= 1, bright_white_beats
    assert series_dups == 0, latest_proj.wikimedia_credits
    assert consec_same_motion == 0, wiki_motions
    if case_key == "twist":
        assert wiki_broll_beats == 0, wiki_broll_beats
    assert max_hold_s <= 4.5, f"max_visual_cluster_hold_s={max_hold_s} > 4.5"
    assert karaoke_cov == 1.0, karaoke_cov
    assert len(orphan_chunks) == 0, orphan_chunks
    assert len(leak_beats) == 0, leak_beats
    assert len(silent_dead_beats) == 0, silent_dead_beats
    assert len(white_logo_shots) == 0, white_logo_shots

    out_mp4 = audit_root / f"v552_{case_key}_final.mp4"
    shutil.copy2(res.output_path, out_mp4)
    grid_png = audit_root / f"v552_{case_key}_audit_grid.png"
    probe = _probe_av_streams(out_mp4)
    v_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    v_dur = float(v_stream["duration"])
    a_dur = float(a_stream["duration"])
    drift_ms = round(abs(v_dur - a_dur) * 1000.0, 2)
    assert v_stream["width"] == 1080 and v_stream["height"] == 1920
    assert v_stream["r_frame_rate"] == "60/1"
    assert v_stream["pix_fmt"] == "yuv420p"
    assert int(a_stream["sample_rate"]) == 48000
    assert drift_ms <= 50.0, drift_ms
    _build_audit_grid(out_mp4, grid_png, dur=v_dur, n_frames=24)

    orig_beat_map = {b.id: b for b in latest_proj.beats}
    beat_rows = []
    for lb in plan.beats:
        ob = orig_beat_map.get(lb.beat_id)
        segs_dump = [s.model_dump(mode="json") for s in lb.broll_segments]
        wiki_files: list[str] = []
        if lb.broll_image_path:
            wiki_files.append(Path(lb.broll_image_path).name)
        for seg in lb.broll_segments:
            if seg.image_path and Path(seg.image_path).name not in wiki_files:
                wiki_files.append(Path(seg.image_path).name)
        beat_rows.append(
            {
                "beat_id": lb.beat_id,
                "slot_type": ob.slot_type if ob else lb.slot_type,
                "beat_role": lb.beat_role,
                "fact_ids": list(ob.fact_ids) if ob else [],
                "voice": lb.voice,
                "visual_source": lb.visual_source,
                "shot_ids": lb.shot_ids,
                "wikimedia_files": wiki_files,
                "broll_segments": segs_dump,
                "timeline_start": lb.timeline_start,
                "timeline_end": lb.timeline_end,
                "duration_sec": lb.duration_sec,
            }
        )

    report = {
        "case": case_key,
        "source_url": url,
        "output_mp4": str(out_mp4),
        "audit_grid_png": str(grid_png),
        "director_model_requested": "gemini-3.6-flash",
        "director_model_used": script_res.director_model_used,
        "selected_story_chapter": ing.selected_story_chapter,
        "selected_segments": [s.model_dump() for s in ing.selected_segments],
        "story_blueprint": script_res.story_blueprint.model_dump(),
        "blueprint_validation": bp_check,
        "closing_payoff_beats": bp_check["closing_payoff_beats"],
        "twist_reveal_beats": bp_check["twist_reveal_beats"],
        "dangling_anaphora_count": bp_check["dangling_anaphora_count"],
        "early_spoiler_violation": bp_check["early_spoiler_violation"],
        "closing_overlap_ratio": bp_check.get("closing_overlap_ratio", 0.0),
        "burned_in_text_banned_ids": script_res.burned_in_text_banned_ids,
        "off_topic_meme_banned_ids": script_res.off_topic_meme_banned_ids,
        "burned_in_text_conflict_shots_used": len(burned_used),
        "off_topic_meme_shots_used": len(meme_used),
        "repeated_shot_ids": rep_shot_ids,
        "repeated_visual_cluster_beats": rep_cluster_ids,
        "bright_white_graphic_beats": bright_white_beats,
        "wikimedia_series_duplicates": series_dups,
        "wiki_motions_used": wiki_motions,
        "consecutive_same_motion": consec_same_motion,
        "max_visual_cluster_hold_s": max_hold_s,
        "karaoke_word_coverage": karaoke_cov,
        "orphan_single_word_chunks": len(orphan_chunks),
        "source_voice_leak_events": len(leak_beats),
        "silent_dead_beats": len(silent_dead_beats),
        "white_logo_slides_used": len(white_logo_shots),
        "wikimedia_broll_beats": wiki_broll_beats,
        "wikimedia_credits": [c.model_dump() for c in latest_proj.wikimedia_credits],
        "ffprobe": {
            "width": v_stream["width"],
            "height": v_stream["height"],
            "r_frame_rate": v_stream["r_frame_rate"],
            "pix_fmt": v_stream["pix_fmt"],
            "sample_rate": int(a_stream["sample_rate"]),
            "video_dur": round(v_dur, 3),
            "audio_dur": round(a_dur, 3),
            "drift_ms": drift_ms,
        },
        "integrated_lufs": res.integrated_lufs,
        "alignment_source": res.alignment_source,
        "resources": stats,
        "three_act_stats": compute_three_act_stats(plan.beats, preset),
        "beats": beat_rows,
    }
    rep_path = audit_root / f"v552_{case_key}_report.json"
    rep_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[{case_key}] PASS! Report saved -> {rep_path}")
    return report


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(
        description="Run V5.5.2 audit cases (single-pass)."
    )
    parser.add_argument("--only", choices=["ferrari", "twist"], default=None)
    args = parser.parse_args()

    if args.only in (None, "ferrari"):
        _run_case(
            case_key="ferrari",
            url="https://www.youtube.com/watch?v=Htvag0BKfHU",
            tone="myth_reveal",
            narrative_mode="truth_decode",
            preset="standard_65s",
        )
    if args.only in (None, "twist"):
        _run_case(
            case_key="twist",
            url="https://www.youtube.com/watch?v=haMsryafUBQ",
            tone="shock_twist",
            narrative_mode="plot_twist_misdirect",
            preset="short_30s",
        )


if __name__ == "__main__":
    main()
