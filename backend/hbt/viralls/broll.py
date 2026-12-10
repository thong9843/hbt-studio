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
    _compute_tile_color_hist,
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
_VINTAGE_ERA_RE = re.compile(
    r"(?i)\b(?:19[5-8]\d|512\s*bb|250\s*gto|250\s*gt|275\s*gtb|308\s*gtb|328\s*gtb|"
    r"testarossa|dino\s*246|daytona\s*365|countach|miura|museum|vintage|classic|"
    r"antique|oldtimer|historic)\b"
)
_NON_SUBJECT_NOISE_RE = re.compile(
    r"(?i)\b(?:church|cathedral|chapel|abbey|mosque|temple|monastery|bridge|river|"
    r"railway|station|hayabusa|motorcycle|motorbike|chopper|bicycle|bachelors?\s+walk|"
    r"piazza|preziuso|fonatna|fontana|watch|timepiece|fountain|square|monument)\b"
)
_AUTO_MODEL_HINT_RE = re.compile(
    r"(?i)\b(?:458|488|360|550|maranello|supercar|sportscar|aventador|huracan|"
    r"veyron|chiron|f12|laferrari)\b"
)
_AUTO_BRANDS: tuple[str, ...] = (
    "ferrari",
    "bugatti",
    "lamborghini",
    "porsche",
    "toyota",
    "honda",
    "bmw",
    "mercedes",
    "mclaren",
    "ford",
    "chevrolet",
    "nissan",
    "audi",
    "maserati",
)

_BURST_NUM_SUFFIX_RE = re.compile(
    r"(?:\(\d{4,}\)|[\s_.-](?!19\d\d\b|20\d\d\b)\d{1,3}|[\s_-][A-Za-z])$"
)


def normalize_wikimedia_series_key(title: str, artist: str = "") -> tuple[str, str, bool]:
    """Chuẩn hóa cặp `(stem, artist, is_burst)` để khử ảnh chụp liên thanh cùng khoảnh khắc."""
    raw_t = re.sub(r"^file:", "", (title or "").strip(), flags=re.I)
    base_t = re.sub(r"\.(?:jpe?g|png|webp|gif)$", "", raw_t, flags=re.I).strip()
    has_burst = bool(_BURST_NUM_SUFFIX_RE.search(base_t) or re.search(r"\(\d{4,}\)", base_t))
    stripped = re.sub(r"\(\d{4,}\)", " ", base_t)
    stripped = _BURST_NUM_SUFFIX_RE.sub("", stripped.strip()).strip()
    # Trường hợp chuỗi như "... in 2018.01" -> bỏ nốt ".01"
    stripped = re.sub(r"\.\d{1,2}$", "", stripped).strip()
    stem = " ".join(re.sub(r"[^a-z0-9]+", " ", stripped.lower()).split())

    raw_a = re.sub(r"<[^>]+>", " ", artist or "")
    raw_a = re.split(r"\bfrom\b|http", raw_a, maxsplit=1, flags=re.I)[0]
    norm_artist = " ".join(re.sub(r"[^a-z0-9]+", " ", raw_a.lower()).split())
    return stem, norm_artist, has_burst


def _infer_requested_color(voice: str, query: str = "", entity: str = "") -> str | None:
    """Suy ra 1 màu xe chủ đạo nếu lời beat nêu đích danh (tránh xe đỏ khi nói sơn xanh)."""
    v_low = (voice or "").lower()
    hits_v: list[str] = []
    if any(k in v_low for k in ("màu xanh", "xanh dương", "xanh neon", "xanh biển", "xanh ngọc")):
        hits_v.append("blue")
    if any(k in v_low for k in ("màu trắng", "trắng tinh", "sơn trắng")):
        hits_v.append("white")
    if any(k in v_low for k in ("màu đỏ", "sơn đỏ")):
        hits_v.append("red")
    if len(hits_v) == 1:
        return hits_v[0]
    if len(hits_v) > 1:
        return None
    q_low = f"{query} {entity}".lower()
    hits_q: list[str] = []
    if re.search(r"\b(?:blue|neon blue|light blue|cyan)\b", q_low):
        hits_q.append("blue")
    if re.search(r"\b(?:white|pearl white)\b", q_low):
        hits_q.append("white")
    if re.search(r"\b(?:red|rosso)\b", q_low):
        hits_q.append("red")
    return hits_q[0] if len(hits_q) == 1 else None


def _is_image_color_compatible(img: Image.Image, req_color: str | None) -> bool:
    """Kiểm nhanh histogram pixel: chặn ảnh xe đỏ rực khi beat đang nói màu xanh / trắng."""
    if not req_color:
        return True
    small = img.convert("RGB").resize((96, 64), Image.Resampling.BILINEAR)
    try:
        arr = np.asarray(small, dtype=np.int16)
    finally:
        small.close()
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    red_frac = float(((r > 135) & (r - g > 45) & (r - b > 45)).mean())
    blue_frac = float(((b > 115) & (b - r > 30)).mean())
    if req_color == "blue":
        return not (red_frac > 0.08 and red_frac > blue_frac * 2.0)
    if req_color == "white":
        return red_frac <= 0.14
    return True


def _has_person_name_match(entity_or_query: str, cand_blob: str) -> bool:
    for phrase in re.findall(r"\b[A-Z][a-z]{2,}\s+[A-Z][a-z]{2,}\b", entity_or_query or ""):
        toks = [t.lower() for t in phrase.split()]
        if any(t in _AUTO_BRANDS or t in ("liberty", "walk") for t in toks):
            continue
        if all(re.search(rf"\b{re.escape(t)}\b", cand_blob) for t in toks):
            return True
    return False


def _is_era_and_brand_compatible(
    cand: dict[str, Any],
    query: str,
    entity: str = "",
    voice: str = "",
) -> bool:
    """Chặn ảnh xe cổ thập niên 50–80, ảnh nhà thờ/sông/xe máy lạc đề & hãng xe đối thủ."""
    req_ctx = f"{query} {entity} {voice}".lower()
    cand_blob = f"{cand.get('title') or ''} {cand.get('metadata_text') or ''}".lower()
    if _VINTAGE_ERA_RE.search(cand_blob) and not _VINTAGE_ERA_RE.search(req_ctx):
        return False
    if _NON_SUBJECT_NOISE_RE.search(cand_blob) and not _NON_SUBJECT_NOISE_RE.search(req_ctx):
        return False
    req_brand_ctx = f"{query} {entity}".lower()
    voice_brands = {b for b in _AUTO_BRANDS if b in (voice or "").lower()}
    req_brands = voice_brands or {b for b in _AUTO_BRANDS if b in req_brand_ctx}
    if req_brands:
        cand_brands = {b for b in _AUTO_BRANDS if b in cand_blob}
        if cand_brands and not (cand_brands & req_brands):
            return False
        has_target_brand = bool(cand_brands & req_brands)
        has_model = bool(_AUTO_MODEL_HINT_RE.search(cand_blob))
        has_person = False if voice_brands else _has_person_name_match(entity or query, cand_blob)
        if not (has_target_brand or has_model or has_person):
            return False
    req_color = _infer_requested_color(voice, query, entity)
    if req_color == "blue" and re.search(r"\b(?:red|rosso|yellow|giallo|white)\b", cand_blob):
        return False
    if req_color == "white" and re.search(r"\b(?:red|rosso|yellow|giallo|blue)\b", cand_blob):
        return False
    return True


def _is_real_photo_candidate(
    cand: dict[str, Any],
    query: str,
    *,
    entity: str = "",
    voice: str = "",
) -> bool:
    """Chỉ chấp nhận ảnh chụp thực tế đúng kỷ nguyên từ Wikimedia (0 SVG/cartoon/xe cổ lạc đề)."""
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
    if not _is_era_and_brand_compatible(cand, query, entity=entity, voice=voice):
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


def _build_queries_for_beat(
    query: str, entity: str, voice: str, *, include_brand_year: bool = False
) -> list[str]:
    queries: list[str] = []
    if query:
        queries.append(query)
    if entity and entity.lower() != query.lower():
        queries.append(entity)
    req_color = _infer_requested_color(voice, query, entity)
    if req_color and queries and req_color not in queries[0].lower():
        queries.insert(0, f"{req_color} {queries[0]}")
    if entity and len(entity.split()) >= 3:
        two_tok = " ".join(entity.split()[:2])
        if two_tok.lower() not in {q.lower() for q in queries}:
            queries.append(two_tok)
    if include_brand_year:
        combo_low = f"{query} {entity}".lower()
        for brand in sorted(_AUTO_BRANDS):
            if brand in combo_low:
                for cand_q in (f"{brand} supercar", brand):
                    if cand_q.lower() not in {q.lower() for q in queries}:
                        queries.append(cand_q)
    return queries


def _resolve_single_wikimedia_image(
    queries: Sequence[str],
    entity: str,
    voice: str,
    ref_dir: Path,
    http: httpx.Client,
    known_dhashes: list[int],
    seen_urls: set[str],
    seen_titles: set[str],
    *,
    seen_series_keys: set[tuple[str, str]] | None = None,
    seen_burst_stems: set[str] | None = None,
    known_hists: list[tuple[int, np.ndarray]] | None = None,
    last_series_ref: list[tuple[str, str]] | None = None,
    min_width: int = VIRALLS_BROLL_MIN_WIDTH,
    min_aspect: float = VIRALLS_BROLL_MIN_ASPECT,
    max_aspect: float = VIRALLS_BROLL_MAX_ASPECT,
) -> tuple[Path, dict[str, Any]] | None:
    """Tìm, tải và kiểm định ảnh thật Wikimedia (khử trùng dHash, histogram & ảnh liên thanh)."""
    req_color = _infer_requested_color(voice, queries[0] if queries else "", entity)
    scored: list[tuple[float, dict[str, Any]]] = []
    for q_idx, q in enumerate(queries):
        cand_urls_seen: set[str] = set()
        use_entity = entity if q_idx == 0 else ""
        hits = search_wikimedia_images(q, limit=12, client=http)
        for cand in hits:
            u = str(cand.get("url") or "").strip()
            t_low = str(cand.get("title") or "").strip().lower()
            if not u or u in seen_urls or u in cand_urls_seen or t_low in seen_titles:
                continue
            cand_urls_seen.add(u)
            stem, norm_artist, has_burst = normalize_wikimedia_series_key(
                str(cand.get("title") or ""), str(cand.get("artist") or "")
            )
            if seen_series_keys is not None and norm_artist:
                if (stem, norm_artist) in seen_series_keys:
                    continue
                cur_w = set(stem.split())
                if cur_w and any(
                    prev_art == norm_artist
                    and (prev_w := set(prev_stem.split()))
                    and (len(prev_w & cur_w) / float(min(len(prev_w), len(cur_w)))) >= 0.5
                    for prev_stem, prev_art in seen_series_keys
                ):
                    continue
            if seen_burst_stems is not None and has_burst and stem and stem in seen_burst_stems:
                continue
            if not _is_real_photo_candidate(cand, q, entity=entity, voice=voice):
                continue
            sc = score_candidate_relevance(cand, q, primary_entity_en=use_entity)
            if sc >= 0.45:
                scored.append((sc + (0.08 if q_idx == 0 else 0.0), cand))
        if scored:
            break

    scored.sort(key=lambda row: row[0], reverse=True)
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
                    if not _is_color_photograph(raw) or not _is_image_color_compatible(
                        raw, req_color
                    ):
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
                if not _is_color_photograph(saved_im) or not _is_image_color_compatible(
                    saved_im, req_color
                ):
                    continue
                dhash = _compute_tile_dhash64(saved_im)
                if any(
                    _dhash_hamming(dhash, prev) <= VIRALLS_BROLL_DHASH_THRESHOLD
                    for prev in known_dhashes
                ):
                    continue
                c_hist = _compute_tile_color_hist(saved_im)
                if known_hists is not None and any(
                    _dhash_hamming(dhash, prev_d) <= 16
                    and float(np.minimum(c_hist, prev_h).sum()) >= 0.85
                    for prev_d, prev_h in known_hists
                ):
                    continue
                known_dhashes.append(dhash)
                if known_hists is not None:
                    known_hists.append((dhash, c_hist))

            seen_urls.add(url)
            seen_titles.add(str(cand.get("title") or "").strip().lower())
            stem, norm_artist, has_burst = normalize_wikimedia_series_key(
                str(cand.get("title") or ""), str(cand.get("artist") or "")
            )
            if seen_series_keys is not None and norm_artist and stem:
                seen_series_keys.add((stem, norm_artist))
            if seen_burst_stems is not None and has_burst and stem:
                seen_burst_stems.add(stem)
            if last_series_ref is not None:
                last_series_ref.append((stem, norm_artist))
            return dest, cand
        except Exception as exc:
            logger.debug("Bỏ qua ảnh Wikimedia %s (%s)", url, exc)
            continue
    return None


def _needs_secondary_wikimedia(beat: VirallsBeat) -> bool:
    words_n = len((beat.voice or "").split())
    return words_n >= 12 or beat.slot_type == "closing_payoff" or beat.beat_role == "outro"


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
    seen_series_keys: set[tuple[str, str]] = set()
    seen_burst_stems: set[str] = set()
    known_hists: list[tuple[int, np.ndarray]] = []
    last_series_ref: list[tuple[str, str]] = []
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

            query = (beat.broll_query or beat.broll_entity_en or "").strip()
            entity = (beat.broll_entity_en or "").strip()
            queries = _build_queries_for_beat(query, entity, beat.voice or "")

            # Nếu beat đã có sẵn ảnh cache hợp lệ trên đĩa -> kiểm tra dHash & giữ nguyên
            resolved_path: Path | None = None
            resolved_cand: dict[str, Any] | None = None
            reused_existing = False
            if beat.broll_image_path and Path(beat.broll_image_path).is_file():
                try:
                    with Image.open(beat.broll_image_path) as existing:
                        h_val = _compute_tile_dhash64(existing)
                    if not any(
                        _dhash_hamming(h_val, prev) <= VIRALLS_BROLL_DHASH_THRESHOLD
                        for prev in known_dhashes
                    ):
                        known_dhashes.append(h_val)
                        reused_existing = True
                        resolved_path = Path(beat.broll_image_path)
                        if beat.broll_url:
                            seen_urls.add(beat.broll_url.strip())
                except Exception:
                    reused_existing = False

            if not reused_existing:
                if not queries:
                    out_beats.append(beat.model_copy(update={"visual_source": "source_video"}))
                    continue
                picked = _resolve_single_wikimedia_image(
                    queries,
                    entity,
                    beat.voice or "",
                    ref_dir,
                    http,
                    known_dhashes,
                    seen_urls,
                    seen_titles,
                    seen_series_keys=seen_series_keys,
                    seen_burst_stems=seen_burst_stems,
                    known_hists=known_hists,
                    last_series_ref=last_series_ref,
                    min_width=min_width,
                    min_aspect=min_aspect,
                    max_aspect=max_aspect,
                )
                if picked is None:
                    out_beats.append(beat.model_copy(update={"visual_source": "source_video"}))
                    continue
                resolved_path, resolved_cand = picked

            if reused_existing and resolved_path is not None:
                credits.append(
                    WikimediaCredit(
                        beat_id=beat.id,
                        title=beat.broll_credit or resolved_path.name,
                        url=beat.broll_url,
                        local_path=str(resolved_path),
                    )
                )
                updated_beat = beat
            else:
                assert resolved_path is not None and resolved_cand is not None
                credit_txt = _format_wikimedia_credit_label(resolved_cand)
                src_url = str(
                    resolved_cand.get("description_url") or resolved_cand.get("url") or ""
                ).strip()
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
                updated_beat = beat.model_copy(
                    update={
                        "visual_source": "wikimedia_photo",
                        "shot_ids": [],
                        "focus_shot_id": None,
                        "broll_image_path": str(resolved_path),
                        "broll_credit": credit_txt,
                        "broll_url": src_url,
                    }
                )

            # Tải thêm ảnh thứ 2 khác hẳn cho beat dài / beat cuối để khóa trần <= 4.5s
            sec_path = updated_beat.broll_secondary_image_path
            if (
                _needs_secondary_wikimedia(updated_beat)
                and not (sec_path and Path(sec_path).is_file())
                and queries
            ):
                sec_picked = _resolve_single_wikimedia_image(
                    queries,
                    entity,
                    updated_beat.voice or "",
                    ref_dir,
                    http,
                    known_dhashes,
                    seen_urls,
                    seen_titles,
                    seen_series_keys=seen_series_keys,
                    seen_burst_stems=seen_burst_stems,
                    known_hists=known_hists,
                    last_series_ref=last_series_ref,
                    min_width=min_width,
                    min_aspect=min_aspect,
                    max_aspect=max_aspect,
                )
                if sec_picked is not None:
                    sec_dest, sec_cand = sec_picked
                    sec_credit = _format_wikimedia_credit_label(sec_cand)
                    sec_url = str(
                        sec_cand.get("description_url") or sec_cand.get("url") or ""
                    ).strip()
                    credits.append(
                        WikimediaCredit(
                            beat_id=f"{updated_beat.id}_b",
                            title=str(sec_cand.get("title") or ""),
                            url=sec_url,
                            artist=str(sec_cand.get("artist") or ""),
                            license=str(sec_cand.get("license") or ""),
                            local_path=str(sec_dest),
                        )
                    )
                    updated_beat = updated_beat.model_copy(
                        update={
                            "broll_secondary_image_path": str(sec_dest),
                            "broll_secondary_credit": sec_credit,
                            "broll_secondary_url": sec_url,
                        }
                    )

            broll_used += 1
            out_beats.append(updated_beat)
    finally:
        if own_client:
            http.close()

    return out_beats, credits


def resolve_secondary_wikimedia_for_long_beats(
    beats: Sequence[VirallsBeat],
    voice_durations: dict[str, float],
    library_dir: Path,
    *,
    source_path: Path | None = None,
    shots: Sequence[ShotInfo] = (),
    banned_shot_ids: Sequence[str] = (),
    max_hold_s: float = 4.5,
    client: httpx.Client | None = None,
) -> tuple[list[VirallsBeat], list[WikimediaCredit]]:
    """Tải bổ sung ảnh Wikimedia cho beat > 4.5s sau TTS hoặc beat nguồn cạn shot sạch."""
    if not beats:
        return [], []
    last_voiced_idx = max(
        (
            i
            for i, b in enumerate(beats)
            if b.orig_audio_mode != "pause_listen" and (b.voice or "").strip()
        ),
        default=-1,
    )
    banned_u = {str(x).strip().upper() for x in banned_shot_ids if str(x).strip()}
    clean_clusters_avail = len(
        {
            (s.visual_cluster_id or s.shot_id).strip().upper()
            for s in shots
            if s.shot_id.upper() not in banned_u
        }
    )
    need_primary_split: list[int] = []
    need_secondary_split: list[int] = []
    src_beats_seen = 0
    for i, b in enumerate(beats):
        if b.orig_audio_mode == "pause_listen" or not (b.voice or "").strip():
            continue
        pad = 0.42 if i == last_voiced_idx else 0.16
        est_dur = float(voice_durations.get(b.id, 0.0)) + pad
        has_prim = bool(b.broll_image_path and Path(b.broll_image_path).is_file())
        has_sec = bool(
            b.broll_secondary_image_path and Path(b.broll_secondary_image_path).is_file()
        )
        is_src = b.visual_source != "wikimedia_photo"
        if is_src:
            src_beats_seen += 1
        # Nếu video gốc cạn cụm cảnh sạch so với số beat source_video -> chèn ảnh Wikimedia
        scarcity_shortfall = bool(
            shots and is_src and not has_prim and src_beats_seen > clean_clusters_avail
        )
        if est_dur > max_hold_s:
            if not has_prim:
                need_primary_split.append(i)
            if not has_sec:
                need_secondary_split.append(i)
        elif scarcity_shortfall:
            need_primary_split.append(i)

    if not need_primary_split and not need_secondary_split:
        return list(beats), []

    ref_dir = Path(library_dir) / "reference_images"
    ref_dir.mkdir(parents=True, exist_ok=True)
    known_dhashes = _collect_source_shot_dhashes(source_path, beats, shots)
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    seen_series_keys: set[tuple[str, str]] = set()
    seen_burst_stems: set[str] = set()
    known_hists: list[tuple[int, np.ndarray]] = []
    last_series_ref: list[tuple[str, str]] = []
    for b in beats:
        for u in (b.broll_url, b.broll_secondary_url):
            if u:
                seen_urls.add(u.strip())
        for cr in (b.broll_credit, b.broll_secondary_credit):
            if cr and " — " in cr:
                cr_title, cr_rest = cr.split(" — ", 1)
                cr_artist = cr_rest.split("(", 1)[0].split("|", 1)[0].strip()
                c_stem, c_art, c_burst = normalize_wikimedia_series_key(cr_title, cr_artist)
                if c_art and c_stem:
                    seen_series_keys.add((c_stem, c_art))
                if c_burst and c_stem:
                    seen_burst_stems.add(c_stem)
        for p in (b.broll_image_path, b.broll_secondary_image_path):
            if p and Path(p).is_file():
                try:
                    with Image.open(p) as im:
                        dh = _compute_tile_dhash64(im)
                        known_dhashes.append(dh)
                        known_hists.append((dh, _compute_tile_color_hist(im)))
                except Exception:
                    pass

    own_client = client is None
    http = client if client is not None else httpx.Client(timeout=10.0, follow_redirects=True)
    extra_credits: list[WikimediaCredit] = []
    out = list(beats)
    try:
        for is_sec, idxs in (
            (False, need_primary_split),
            (True, need_secondary_split),
        ):
            for i in idxs:
                b = out[i]
                query = (b.broll_query or b.broll_entity_en or "").strip()
                entity = (b.broll_entity_en or "").strip()
                queries = _build_queries_for_beat(
                    query, entity, b.voice or "", include_brand_year=True
                )
                if not queries:
                    continue
                picked = _resolve_single_wikimedia_image(
                    queries,
                    entity,
                    b.voice or "",
                    ref_dir,
                    http,
                    known_dhashes,
                    seen_urls,
                    seen_titles,
                    seen_series_keys=seen_series_keys,
                    seen_burst_stems=seen_burst_stems,
                    known_hists=known_hists,
                    last_series_ref=last_series_ref,
                )
                if picked is None:
                    continue
                dest, cand = picked
                cr_lbl = _format_wikimedia_credit_label(cand)
                cr_url = str(cand.get("description_url") or cand.get("url") or "").strip()
                extra_credits.append(
                    WikimediaCredit(
                        beat_id=f"{b.id}_b" if is_sec else b.id,
                        title=str(cand.get("title") or ""),
                        url=cr_url,
                        artist=str(cand.get("artist") or ""),
                        license=str(cand.get("license") or ""),
                        local_path=str(dest),
                    )
                )
                if is_sec:
                    out[i] = b.model_copy(
                        update={
                            "broll_secondary_image_path": str(dest),
                            "broll_secondary_credit": cr_lbl,
                            "broll_secondary_url": cr_url,
                        }
                    )
                else:
                    out[i] = b.model_copy(
                        update={
                            "broll_image_path": str(dest),
                            "broll_credit": cr_lbl,
                            "broll_url": cr_url,
                        }
                    )
    finally:
        if own_client:
            http.close()
    return out, extra_credits
