"""Tầng 3 — KaraokeAlign: căn Whisper trên âm tiết phiên âm & ánh xạ 1-1 ngược về từ hiển thị."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from hbt.config import load_settings
from hbt.pipeline.render import whisper_alignment
from hbt.pipeline.text import display as clean_display_token
from hbt.pipeline.text import norm as norm_syllable
from hbt.pipeline.whisper import WhisperConfig, WhisperFailed, effective_model
from hbt.viralls.contracts import (
    KaraokePhrase,
    KaraokeWord,
    MediaBeatSpec,
    MediaPlan,
    StoryPlan,
    WhisperTimings,
)

logger = logging.getLogger(__name__)

MIN_CHUNK_DUR_S = 0.45
MIN_WORD_DUR_S = 0.14


def chunk_karaoke_words(
    words: Sequence[KaraokeWord], *, min_words: int = 2, max_words: int = 4
) -> tuple[KaraokePhrase, ...]:
    """Gom từ thành cụm 2–4 từ cân đối, 0 cụm 1 chữ mồ côi & ép `min_chunk_dur_s >= 0.45s`."""
    if not words:
        return ()
    raw_chunks: list[list[KaraokeWord]] = []
    cur: list[KaraokeWord] = []
    for w in words:
        if cur and (w.chunk_break or len(cur) >= max_words):
            raw_chunks.append(cur)
            cur = [w]
        else:
            cur.append(w)
    if cur:
        raw_chunks.append(cur)

    # Khử cụm mồ côi 1 chữ
    merged: list[list[KaraokeWord]] = []
    for ch in raw_chunks:
        if len(ch) == 1 and merged:
            if len(merged[-1]) < max_words:
                merged[-1].extend(ch)
                continue
            ch.insert(0, merged[-1].pop())
        merged.append(ch)
    if len(merged) >= 2 and len(merged[0]) < min_words and len(merged[1]) >= 3:
        merged[0].append(merged[1].pop(0))

    # Bảo đảm mọi cụm hiển thị tối thiểu MIN_CHUNK_DUR_S (0.45s) không nuốt cụm trước
    bounds: list[list[float]] = [
        [ch[0].start_s, max(ch[0].start_s + 0.10, ch[-1].end_s)] for ch in merged
    ]
    for i in range(len(bounds)):
        st, en = bounds[i]
        if en - st < MIN_CHUNK_DUR_S:
            need = MIN_CHUNK_DUR_S - (en - st)
            next_st = bounds[i + 1][0] if i + 1 < len(bounds) else 1e9
            take_right = min(need, max(0.0, next_st - en - 0.01))
            en += take_right
            need -= take_right
            if need > 0.0:
                prev_en = bounds[i - 1][1] if i > 0 else 0.0
                if i > 0 and (bounds[i - 1][1] - bounds[i - 1][0]) > MIN_CHUNK_DUR_S + need + 0.02:
                    bounds[i - 1][1] = round(bounds[i - 1][1] - need, 3)
                    st = round(st - need, 3)
                else:
                    take_left = min(need, max(0.0, st - prev_en - 0.01))
                    st = round(st - take_left, 3)
                    if en - st < MIN_CHUNK_DUR_S:
                        en = round(st + MIN_CHUNK_DUR_S, 3)
            bounds[i] = [round(st, 3), round(en, 3)]
            if i + 1 < len(bounds) and bounds[i][1] > bounds[i + 1][0]:
                bounds[i + 1][0] = round(bounds[i][1] + 0.005, 3)
                if bounds[i + 1][1] - bounds[i + 1][0] < MIN_CHUNK_DUR_S:
                    bounds[i + 1][1] = round(bounds[i + 1][0] + MIN_CHUNK_DUR_S, 3)

    phrases: list[KaraokePhrase] = []
    for p_idx, (ch, (p_st, p_en)) in enumerate(zip(merged, bounds, strict=True)):
        w_objs: list[KaraokeWord] = []
        n_w = len(ch)
        span = max(MIN_CHUNK_DUR_S, p_en - p_st)
        for wi, w in enumerate(ch):
            # Giữ mốc Whisper gốc nếu nằm gọn trong [p_st, p_en] và đủ dài, ngược lại trải mịn
            if (
                w.start_s >= p_st - 0.02
                and w.end_s <= p_en + 0.02
                and (w.end_s - w.start_s) >= MIN_WORD_DUR_S
            ):
                ws, we = max(p_st, w.start_s), min(p_en, w.end_s)
            else:
                ws = p_st + (wi / n_w) * span
                we = p_st + ((wi + 1) / n_w) * span
            if w_objs and ws < w_objs[-1].end_s:
                ws = w_objs[-1].end_s
            we = max(ws + 0.08, we)
            if wi == n_w - 1:
                we = max(we, round(p_en, 3))
            w_objs.append(
                KaraokeWord(
                    text=w.text,
                    start_s=round(ws, 3),
                    end_s=round(we, 3),
                    phrase_idx=p_idx,
                    chunk_break=(wi == 0 and w.chunk_break),
                )
            )
        if w_objs:
            if (w_objs[-1].end_s - w_objs[0].start_s) < MIN_CHUNK_DUR_S:
                last_w = w_objs[-1]
                w_objs[-1] = KaraokeWord(
                    text=last_w.text,
                    start_s=last_w.start_s,
                    end_s=round(w_objs[0].start_s + MIN_CHUNK_DUR_S, 3),
                    phrase_idx=last_w.phrase_idx,
                    chunk_break=last_w.chunk_break,
                )
        phrases.append(
            KaraokePhrase(
                phrase_idx=p_idx,
                start_s=w_objs[0].start_s,
                end_s=w_objs[-1].end_s,
                words=tuple(w_objs),
            )
        )
    return tuple(phrases)


def _fallback_beat_words(
    mb: MediaBeatSpec, display_tokens: Sequence[str], *, min_floor: float
) -> list[KaraokeWord]:
    toks = [
        clean_display_token(t).strip() for t in display_tokens if clean_display_token(t).strip()
    ]
    if not toks:
        return []
    b_st = max(mb.timeline_start, min_floor)
    b_en = max(b_st + 0.45, mb.timeline_end - 0.02)
    span = max(0.45, b_en - b_st)
    weights = [max(1.0, len(t) * 0.6) for t in toks]
    tot_w = sum(weights) or 1.0
    cur = b_st
    out: list[KaraokeWord] = []
    for i, (tok, wv) in enumerate(zip(toks, weights, strict=True)):
        dur = span * (wv / tot_w)
        en = b_en if i == len(toks) - 1 else min(b_en, cur + dur)
        out.append(
            KaraokeWord(
                text=tok,
                start_s=round(cur, 3),
                end_s=round(max(cur + 0.08, en), 3),
                chunk_break=(i == 0),
            )
        )
        cur = en
    return out


def align_viralls_karaoke(
    media_plan: MediaPlan,
    story_plan: StoryPlan,
    voice_full_wav: Path,
    build_dir: Path,
    *,
    whisper_model: str | None = None,
    require_whisper: bool = False,
) -> WhisperTimings:
    """Căn mốc Karaoke trên `spoken_syllables` bằng Whisper và ánh xạ 1-1 về `display_tokens`."""
    bdir = Path(build_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    cache_file = bdir / "viralls_timing.json"
    sb_map = {sb.beat_id: sb for sb in story_plan.beats}

    speaking: list[
        tuple[int, MediaBeatSpec, tuple[str, ...], tuple[str, ...], tuple[tuple[int, int], ...]]
    ] = []
    whisper_tokens: list[dict] = []
    scene_of: list[int] = []
    total_display_words = 0

    for mb in media_plan.beats:
        sb = sb_map.get(mb.beat_id)
        if (
            sb is None
            or mb.orig_audio_mode == "pause_listen"
            or mb.evidence_mode == "sfx_evidence"
            or not sb.display_tokens
        ):
            continue
        s_idx = len(speaking)
        speaking.append((s_idx, mb, sb.display_tokens, sb.spoken_syllables, sb.token_map))
        total_display_words += sum(1 for t in sb.display_tokens if clean_display_token(t).strip())
        for syl_i, syl in enumerate(sb.spoken_syllables):
            normed = norm_syllable(syl) or "_"
            whisper_tokens.append(
                {
                    "disp": syl,
                    "syl": [normed],
                    "chunk_start": syl_i == 0,
                    "phrase_end": syl_i == len(sb.spoken_syllables) - 1,
                    "sentence_end": syl_i == len(sb.spoken_syllables) - 1,
                }
            )
            scene_of.append(s_idx)

    if not speaking:
        return WhisperTimings(
            phrases=(),
            words=(),
            alignment_source="whisper",
            fallback_reason="",
            word_coverage=1.0,
            orphan_single_word_chunks=0,
            min_chunk_dur_s=0.0,
        )

    h = hashlib.sha256()
    if voice_full_wav.is_file():
        h.update(voice_full_wav.read_bytes())
    h.update("|".join(" ".join(d) for _, _, d, _, _ in speaking).encode("utf-8"))
    h.update("|".join(" ".join(s) for _, _, _, s, _ in speaking).encode("utf-8"))
    h.update(b"|v611_phonetic_map")
    cache_key = h.hexdigest()

    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if cached.get("cache_key") == cache_key:
                src_m = cached.get("alignment_source", "fallback")
                if not (require_whisper and src_m != "whisper"):
                    words = tuple(KaraokeWord(**w) for w in cached.get("words", []))
                    phrases = chunk_karaoke_words(words)
                    min_cd = round(min((p.end_s - p.start_s for p in phrases), default=0.0), 3)
                    orphans = sum(1 for p in phrases if len(p.words) == 1)
                    cov = round(len(words) / max(1, total_display_words), 3)
                    return WhisperTimings(
                        phrases=phrases,
                        words=words,
                        alignment_source=src_m,
                        fallback_reason=str(cached.get("whisper_fallback_reason") or ""),
                        word_coverage=cov,
                        orphan_single_word_chunks=orphans,
                        min_chunk_dur_s=min_cd,
                    )
        except Exception:
            pass

    settings = load_settings()
    words_out: list[KaraokeWord] = []
    method: Literal["whisper", "fallback"] = "fallback"
    reason = ""
    try:
        cfg = WhisperConfig(
            model=effective_model(whisper_model, settings.whisper_model),
            device=settings.whisper_device,
            timeout=120.0,
            models_dir=settings.models_dir,
        )
        aligned = whisper_alignment(
            whisper_tokens,
            scene_of,
            voice_full_wav,
            cfg,
            lambda m: logger.info("[viralls-whisper] %s", m),
        )
        if len(aligned.times) != len(whisper_tokens):
            raise WhisperFailed("Số mốc Whisper không khớp số âm tiết phiên âm")

        # Tách mốc theo từng speaking beat & ánh xạ ngược 1-1 qua token_map -> display_tokens
        per_beat_times: dict[int, list[tuple[float, float]]] = {}
        for s_idx, span in zip(scene_of, aligned.times, strict=True):
            per_beat_times.setdefault(s_idx, []).append((float(span[0]), float(span[1])))

        prev_end = 0.0
        for s_idx, mb, disp_toks, _syls, tmap in speaking:
            syl_times = per_beat_times.get(s_idx, [])
            b_st = max(mb.timeline_start, prev_end)
            b_en = max(b_st + 0.45, mb.timeline_end - 0.01)
            beat_words: list[KaraokeWord] = []
            for wi, (disp, (lo, hi)) in enumerate(zip(disp_toks, tmap, strict=True)):
                txt = clean_display_token(disp).strip()
                if not txt:
                    continue
                if lo < len(syl_times):
                    raw_s = syl_times[lo][0]
                    raw_e = syl_times[min(hi - 1, len(syl_times) - 1)][1]
                else:
                    raw_s, raw_e = b_st, b_en
                st = max(b_st, min(b_en - 0.12, raw_s))
                if beat_words and st < beat_words[-1].end_s:
                    st = beat_words[-1].end_s
                en = max(st + 0.12, min(b_en, raw_e))
                beat_words.append(
                    KaraokeWord(
                        text=txt, start_s=round(st, 3), end_s=round(en, 3), chunk_break=(wi == 0)
                    )
                )
            if beat_words:
                prev_end = beat_words[-1].end_s
                words_out.extend(beat_words)
        method = "whisper"
    except (WhisperFailed, RuntimeError, ImportError, OSError) as exc:
        if require_whisper:
            raise RuntimeError(f"Whisper alignment thất bại: {exc}") from exc
        reason = str(exc)
        logger.warning("Whisper fallback sang trọng số âm tiết (%s)", exc)
        prev_end = 0.0
        for _, mb, disp_toks, _, _ in speaking:
            bw = _fallback_beat_words(mb, disp_toks, min_floor=prev_end)
            if bw:
                prev_end = bw[-1].end_s
                words_out.extend(bw)
        method = "fallback"

    phrases = chunk_karaoke_words(words_out)
    flat_words = tuple(w for p in phrases for w in p.words)
    min_cd = round(min((p.end_s - p.start_s for p in phrases), default=0.0), 3)
    orphans = sum(1 for p in phrases if len(p.words) == 1)
    cov = round(len(flat_words) / max(1, total_display_words), 3)

    payload = {
        "cache_key": cache_key,
        "alignment_source": method,
        "whisper_fallback_reason": reason,
        "min_chunk_dur_s": min_cd,
        "word_coverage": cov,
        "words": [
            {
                "text": w.text,
                "start_s": w.start_s,
                "end_s": w.end_s,
                "phrase_idx": w.phrase_idx,
                "chunk_break": w.chunk_break,
            }
            for w in flat_words
        ],
    }
    cache_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return WhisperTimings(
        phrases=phrases,
        words=flat_words,
        alignment_source=method,
        fallback_reason=reason,
        word_coverage=cov,
        orphan_single_word_chunks=orphans,
        min_chunk_dur_s=min_cd,
    )
