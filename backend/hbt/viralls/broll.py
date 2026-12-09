"""Hybrid B-Roll ảnh chụp thật Wikimedia Commons cho động cơ Viralls (0% AI cartoon)."""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image

from hbt.shared.online_sources.reference_images import (
    WIKIMEDIA_USER_AGENT,
    _is_text_heavy_document_image,
    is_junk_reference_candidate,
    score_candidate_relevance,
    search_wikimedia_images,
)
from hbt.viralls.models import ShotInfo, VirallsBeat, WikimediaCredit
from hbt.viralls.vision_director import (
    _compute_tile_dhash64,
    _dhash_hamming,
    _sample_shot_mid_tile,
)

logger = logging.getLogger(__name__)

VIRALLS_BROLL_MIN_WIDTH = 640
VIRALLS_BROLL_MIN_ASPECT = 0.85
VIRALLS_BROLL_MAX_ASPECT = 2.4
VIRALLS_BROLL_MIN_CHROMA = 6.0
VIRALLS_BROLL_DHASH_THRESHOLD = 10

_NON_PHOTO_PATTERN = re.compile(
    r"(?i)\b(?:svg|vector|illustration|drawing|sketch|cartoon|3d\s*render|cgi|"
    r"blueprint|diagram|logo|engraving|painting|comic|anime|clipart|icon)\b"
)


def _is_real_photo_candidate(cand: dict[str, Any], query: str) -> bool:
    """Chỉ chấp nhận ảnh chụp thực tế từ Wikimedia (loại SVG, tranh vẽ, scan, logo)."""
    if str(cand.get("source") or "wikimedia").lower() != "wikimedia":
        return False
    title = str(cand.get("title") or "").strip()
    meta = str(cand.get("metadata_text") or "").strip()
    url = str(cand.get("url") or "").strip()
    if title.lower().endswith(".svg") or url.lower().endswith(".svg"):
        return False
    blob = f"{title} {meta}"
    if _NON_PHOTO_PATTERN.search(blob):
        return False
    if is_junk_reference_candidate(title, meta, query=query):
        return False
    w = int(cand.get("width") or 0)
    h = int(cand.get("height") or 0)
    if w > 0 and h > 0:
        if w < VIRALLS_BROLL_MIN_WIDTH:
            return False
        aspect = w / max(1.0, float(h))
        if not (VIRALLS_BROLL_MIN_ASPECT <= aspect <= VIRALLS_BROLL_MAX_ASPECT):
            return False
    return True


def _is_color_photograph(img: Image.Image) -> bool:
    """Chặn ảnh scan trắng đen / giấy chữ nghèo sắc độ."""
    if _is_text_heavy_document_image(img):
        return False
    small = img.convert("RGB").resize((128, 128), Image.Resampling.BILINEAR)
    try:
        arr = np.asarray(small, dtype=np.float32)
    finally:
        small.close()
    chroma = float(np.mean(np.max(arr, axis=2) - np.min(arr, axis=2)))
    return chroma >= VIRALLS_BROLL_MIN_CHROMA


def _collect_source_shot_dhashes(
    source_path: Path | None,
    beats: Sequence[VirallsBeat],
    shots: Sequence[ShotInfo],
) -> list[int]:
    if source_path is None or not Path(source_path).is_file() or not shots:
        return []
    shot_map = {s.shot_id.upper(): s for s in shots}
    used_sids: set[str] = set()
    for b in beats:
        if b.visual_source != "wikimedia_photo":
            for sid in b.shot_ids or ():
                if sid.upper() in shot_map:
                    used_sids.add(sid.upper())
    hashes: list[int] = []
    for sid in sorted(used_sids):
        sh = shot_map[sid]
        try:
            tile = _sample_shot_mid_tile(Path(source_path), sh.mid, 96, 64)
            try:
                hashes.append(_compute_tile_dhash64(tile))
            finally:
                tile.close()
        except Exception:
            continue
    return hashes


def _format_wikimedia_credit_label(cand: dict[str, Any]) -> str:
    title = str(cand.get("title") or "").strip()
    artist = str(cand.get("artist") or "").strip()
    lic = str(cand.get("license") or "").strip()
    url = str(cand.get("description_url") or cand.get("url") or "").strip()
    parts = [p for p in (title, artist, lic) if p]
    summary = " — ".join(parts[:2])
    if len(parts) == 3:
        summary = f"{summary} ({parts[2]})"
    if url and summary:
        return f"{summary} | {url}"
    return summary or url or "Wikimedia Commons"


def resolve_viralls_wikimedia_broll(
    beats: Sequence[VirallsBeat],
    library_dir: Path,
    *,
    source_path: Path | None = None,
    shots: Sequence[ShotInfo] = (),
    max_broll_ratio: float = 0.45,
    min_width: int = VIRALLS_BROLL_MIN_WIDTH,
    min_aspect: float = VIRALLS_BROLL_MIN_ASPECT,
    max_aspect: float = VIRALLS_BROLL_MAX_ASPECT,
    client: httpx.Client | None = None,
) -> tuple[list[VirallsBeat], list[WikimediaCredit]]:
    """Tra cứu, lọc ảnh chụp thật Wikimedia Commons và chống trùng dHash toàn cục."""
    if not beats:
        return [], []

    ref_dir = Path(library_dir) / "reference_images"
    ref_dir.mkdir(parents=True, exist_ok=True)
    max_broll = max(1, int(math.floor(len(beats) * max_broll_ratio)))

    known_dhashes = _collect_source_shot_dhashes(source_path, beats, shots)
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    credits: list[WikimediaCredit] = []
    out_beats: list[VirallsBeat] = []

    own_client = client is None
    http = client if client is not None else httpx.Client(timeout=10.0, follow_redirects=True)
    broll_used = 0

    try:
        for beat in beats:
            if beat.visual_source != "wikimedia_photo" or broll_used >= max_broll:
                if beat.visual_source == "wikimedia_photo":
                    out_beats.append(beat.model_copy(update={"visual_source": "source_video"}))
                else:
                    out_beats.append(beat)
                continue

            # Nếu beat đã có sẵn ảnh cache hợp lệ trên đĩa -> kiểm tra dHash & giữ nguyên
            if beat.broll_image_path and Path(beat.broll_image_path).is_file():
                try:
                    with Image.open(beat.broll_image_path) as existing:
                        h_val = _compute_tile_dhash64(existing)
                    if not any(
                        _dhash_hamming(h_val, prev) <= VIRALLS_BROLL_DHASH_THRESHOLD
                        for prev in known_dhashes
                    ):
                        known_dhashes.append(h_val)
                        broll_used += 1
                        credits.append(
                            WikimediaCredit(
                                beat_id=beat.id,
                                title=beat.broll_credit or Path(beat.broll_image_path).name,
                                url=beat.broll_url,
                                local_path=str(beat.broll_image_path),
                            )
                        )
                        out_beats.append(beat)
                        continue
                except Exception:
                    pass

            query = (beat.broll_query or beat.broll_entity_en or "").strip()
            entity = (beat.broll_entity_en or "").strip()
            queries: list[str] = []
            if query:
                queries.append(query)
            if entity and entity.lower() != query.lower():
                queries.append(entity)

            if not queries:
                out_beats.append(beat.model_copy(update={"visual_source": "source_video"}))
                continue

            scored: list[tuple[float, dict[str, Any]]] = []
            cand_urls_seen: set[str] = set()
            for q_idx, q in enumerate(queries):
                hits = search_wikimedia_images(q, limit=10, client=http)
                for cand in hits:
                    u = str(cand.get("url") or "").strip()
                    t_low = str(cand.get("title") or "").strip().lower()
                    if not u or u in seen_urls or u in cand_urls_seen or t_low in seen_titles:
                        continue
                    cand_urls_seen.add(u)
                    if not _is_real_photo_candidate(cand, q):
                        continue
                    sc = score_candidate_relevance(cand, q, primary_entity_en=entity)
                    if sc >= 0.45:
                        scored.append((sc + (0.08 if q_idx == 0 else 0.0), cand))
                if scored:
                    break

            scored.sort(key=lambda row: row[0], reverse=True)
            resolved_path: Path | None = None
            resolved_cand: dict[str, Any] | None = None

            for _sc, cand in scored:
                url = str(cand["url"]).strip()
                digest = hashlib.sha1(url.encode("utf-8"), usedforsecurity=False).hexdigest()[:14]
                dest = ref_dir / f"viralls_wiki_{digest}.jpg"
                try:
                    if not (dest.is_file() and dest.stat().st_size > 0):
                        resp = http.get(url, headers={"User-Agent": WIKIMEDIA_USER_AGENT})
                        resp.raise_for_status()
                        raw_bytes = resp.content
                        with Image.open(BytesIO(raw_bytes)) as raw:
                            aspect = raw.width / max(1.0, float(raw.height))
                            if raw.width < min_width or not (min_aspect <= aspect <= max_aspect):
                                continue
                            if not _is_color_photograph(raw):
                                continue
                            rgb = raw.convert("RGB")
                            try:
                                rgb.thumbnail((1600, 1200), Image.Resampling.LANCZOS)
                                rgb.save(dest, format="JPEG", quality=92)
                            finally:
                                rgb.close()

                    with Image.open(dest) as saved_im:
                        aspect = saved_im.width / max(1.0, float(saved_im.height))
                        if saved_im.width < min_width or not (min_aspect <= aspect <= max_aspect):
                            continue
                        if not _is_color_photograph(saved_im):
                            continue
                        dhash = _compute_tile_dhash64(saved_im)
                        if any(
                            _dhash_hamming(dhash, prev) <= VIRALLS_BROLL_DHASH_THRESHOLD
                            for prev in known_dhashes
                        ):
                            continue
                        known_dhashes.append(dhash)

                    resolved_path = dest
                    resolved_cand = cand
                    break
                except Exception as exc:
                    logger.debug("Bỏ qua ảnh Wikimedia %s (%s)", url, exc)
                    continue

            if resolved_path is None or resolved_cand is None:
                out_beats.append(beat.model_copy(update={"visual_source": "source_video"}))
                continue

            seen_urls.add(str(resolved_cand["url"]).strip())
            seen_titles.add(str(resolved_cand.get("title") or "").strip().lower())
            credit_txt = _format_wikimedia_credit_label(resolved_cand)
            src_url = str(
                resolved_cand.get("description_url") or resolved_cand.get("url") or ""
            ).strip()
            broll_used += 1
            credits.append(
                WikimediaCredit(
                    beat_id=beat.id,
                    title=str(resolved_cand.get("title") or ""),
                    url=src_url,
                    artist=str(resolved_cand.get("artist") or ""),
                    license=str(resolved_cand.get("license") or ""),
                    local_path=str(resolved_path),
                )
            )
            out_beats.append(
                beat.model_copy(
                    update={
                        "visual_source": "wikimedia_photo",
                        "shot_ids": [],
                        "focus_shot_id": None,
                        "broll_image_path": str(resolved_path),
                        "broll_credit": credit_txt,
                        "broll_url": src_url,
                    }
                )
            )
    finally:
        if own_client:
            http.close()

    return out_beats, credits
