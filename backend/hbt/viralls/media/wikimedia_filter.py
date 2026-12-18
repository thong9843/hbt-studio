"""Bộ lọc DƯƠNG TÍNH ảnh chụp thật Wikimedia Commons (khớp thực thể, dHash & series)."""

from __future__ import annotations

import hashlib
import logging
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
    is_junk_reference_candidate,
    is_text_heavy_document_image,
    score_candidate_relevance,
    search_wikimedia_images,
)
from hbt.viralls.director.blueprint import (
    extract_era_year_info,
    fold_plain_vi,
)
from hbt.viralls.director.story_director import (
    compute_tile_dhash64,
    dhash_hamming,
    sample_shot_mid_tile,
)
from hbt.viralls.models import ShotInfo, VirallsBeat, WikimediaCredit

logger = logging.getLogger(__name__)

MIN_W = 640
MIN_ASPECT = 0.85
MAX_ASPECT = 2.40
MIN_CHROMA = 6.0
DHASH_THRESHOLD = 12

FOREIGN_BRAND_TOKENS: tuple[str, ...] = (
    "ferrari",
    "lamborghini",
    "bugatti",
    "porsche",
    "koenigsegg",
    "mclaren",
    "toyota",
    "honda",
    "nissan",
    "bmw",
    "mercedes",
    "ford",
    "chevrolet",
    "audi",
    "maserati",
    "rimac",
    "aston martin",
    "volkswagen",
    "pagani",
    "lotus",
)

_NON_PHOTO_RE = re.compile(
    r"(?i)\b(?:svg|vector|illustration|drawing|sketch|cartoon|3d\s*render|cgi|"
    r"blueprint|diagram|logo|engraving|painting|comic|anime|clipart|icon)\b"
)
_VINTAGE_RE = re.compile(
    r"(?i)\b(?:19[5-8]\d|512\s*bb|250\s*gto|275\s*gtb|308\s*gtb|328\s*gtb|"
    r"testarossa|dino\s*246|daytona\s*365|countach|miura|museum|vintage|classic|classical|antique|oldtimer)\b"
)
_JUNK_VEHICLE_RE = re.compile(
    r"(?i)\b(?:convertible|roadster|cabriolet|pickup\s+truck|old\s+truck|"
    r"rusty|abandoned|wreck|junkyard|scrap|tractor)\b"
)
_GENERIC_INTERIOR_RE = re.compile(
    r"(?i)\b(?:dashboard|speedometer|odometer|tachometer|steering\s+wheel|"
    r"instrument\s+cluster|engine\s+bay|gear\s+stick|shifter|gauge)\b"
)
_PRE_2000_YEAR_RE = re.compile(r"\b19\d\d\b")
_MODERN_HINT_RE = re.compile(
    r"(?i)\b(?:458|488|f8|sf90|296|purosangue|chiron|veyron|mistral|"
    r"tourbillon|aventador|huracan|revuelto|20[0-2]\d)\b"
)
_EXIF_DATE_RE = re.compile(r"\b(?:\d{4}[-_]\d{2}[-_]\d{2}|\d{2}[-_]\d{2}[-_]\d{4})\b")
_ERA_CAND_YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-2]\d)\b")
_CRV_OLD_GEN_RE = re.compile(
    r"(?i)\b(?:rd[1-9]|1st\s+gen(?:eration)?|first\s+generation|"
    r"2nd\s+gen(?:eration)?|second\s+generation|mark\s*[i12]|mk\s*[12]|"
    r"spare\s+tire|spare\s+wheel|tailgate\s+spare|rear\s+spare)\b"
)
_CAMRY_OLD_GEN_RE = re.compile(
    r"(?i)\b(?:xv[1-5]0|v[1-4]0|acv[34]0|gsv40|ahv40|asv50|avv50|classical|"
    r"[1-7](?:st|nd|rd|th)\s+gen(?:eration)?|"
    r"first\s+generation|second\s+generation|third\s+generation|"
    r"fourth\s+generation|fifth\s+generation|sixth\s+generation|seventh\s+generation)\b"
)
_OLD_CHASSIS_ANY_RE = re.compile(r"(?i)\b(?:xv[1-4]0|rd[1-8]|acv40|gsv40)\b")
_VINTAGE_REQUEST_TOKENS: tuple[str, ...] = (
    "doi cu",
    "doi dau",
    "ngay xua",
    "the he dau",
    "the he truoc",
    "co dien",
    "vintage",
    "classic",
)
_BURST_SUFFIX_RE = re.compile(
    r"(?:\(\d{4,}\)|[\s_.-]+(?:[A-Za-z0-9]{0,4}[A-Za-z][A-Za-z0-9]{0,2}\d{3,6}|\d{5,})"
    r"|[\s_.-](?!19\d\d\b|20\d\d\b)\d{1,3}|[\s_-][A-Za-z])$"
)
_SUBJ_GENERIC_WORDS = frozenset(
    {"car", "suv", "sedan", "auto", "vehicle", "supercar", "review", "photo", "image"}
)


def _compact_alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def extract_subject_tokens(story_subject: str) -> tuple[set[str], list[str]]:
    """Tách `(brands, model_tokens)` chuẩn hóa từ `central_subject` (vd Honda CR-V -> crv)."""
    low = (story_subject or "").lower()
    brands = {
        b
        for b in FOREIGN_BRAND_TOKENS
        if re.search(rf"(?<![a-z0-9]){re.escape(b)}(?![a-z0-9])", low)
    }
    models: list[str] = []
    # Giữ cụm có gạch nối trước (vd CR-V -> crv)
    for raw_tok in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)+|[a-z0-9]+", low):
        comp = _compact_alnum(raw_tok)
        if not comp or len(comp) < 2:
            continue
        if comp in brands or comp in _SUBJ_GENERIC_WORDS:
            continue
        if re.fullmatch(r"(?:19|20)\d\d", comp):
            continue
        if comp not in models:
            models.append(comp)
    return brands, models


def subject_matches_candidate(story_subject: str, text: str) -> bool:
    """Kiểm tra `text` (title + description) có khớp đúng hãng + mẫu thực thể chính hay không."""
    if not (story_subject or "").strip():
        return True
    brands, models = extract_subject_tokens(story_subject)
    low = (text or "").lower()
    compact = _compact_alnum(text)
    if brands and not any(
        re.search(rf"(?<![a-z0-9]){re.escape(b)}(?![a-z0-9])", low) for b in brands
    ):
        return False
    if models:
        return any(m in compact for m in models)
    return True


def normalize_wikimedia_series_key(title: str, artist: str = "") -> tuple[str, str, bool]:
    """Chuẩn hóa `(stem, artist, is_burst)` để khử các ảnh chụp liên thanh cùng khoảnh khắc."""
    raw_t = re.sub(r"^file:", "", (title or "").strip(), flags=re.I)
    base_t = re.sub(r"\.(?:jpe?g|png|webp|gif)$", "", raw_t, flags=re.I).strip()
    has_burst = bool(_BURST_SUFFIX_RE.search(base_t) or re.search(r"\(\d{4,}\)", base_t))
    stripped = _BURST_SUFFIX_RE.sub("", re.sub(r"\(\d{4,}\)", " ", base_t).strip()).strip()
    stripped = re.sub(r"\.\d{1,2}$", "", stripped).strip()
    stem = " ".join(re.sub(r"[^a-z0-9]+", " ", stripped.lower()).split())
    raw_a = re.split(
        r"\bfrom\b|http", re.sub(r"<[^>]+>", " ", artist or ""), maxsplit=1, flags=re.I
    )[0]
    return stem, " ".join(re.sub(r"[^a-z0-9]+", " ", raw_a.lower()).split()), has_burst


def _has_foreign_brand_cooccurrence(
    cand_hay: str,
    *,
    target_brands: set[str],
) -> bool:
    """Chặn ảnh mang hãng đối thủ/lạ không nằm trong ngữ cảnh (vd `Ford GT1 vs Ferrari`)."""
    low = (cand_hay or "").lower()
    for brand in FOREIGN_BRAND_TOKENS:
        if brand in target_brands:
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(brand)}(?![a-z0-9])", low):
            return True
    return False


def _narration_requests_vintage(voice: str = "", query: str = "") -> bool:
    folded = f" {fold_plain_vi(f'{voice} {query}')} "
    if any(f" {tok} " in folded for tok in _VINTAGE_REQUEST_TOKENS):
        return True
    return bool(re.search(r"\b19[5-9]\d\b", f"{voice} {query}"))


def _extract_model_years(haystack: str) -> list[int]:
    """Rút các năm đời xe từ tiêu đề/mô tả sau khi loại bỏ ngày chụp EXIF `YYYY-MM-DD`."""
    cleaned = _EXIF_DATE_RE.sub(" ", haystack or "")
    return [int(y) for y in _ERA_CAND_YEAR_RE.findall(cleaned)]


def _era_mismatch_blocked(
    haystack: str,
    *,
    era_year_hint: int | None,
    story_subject: str,
    voice: str = "",
    query: str = "",
    explicit_model_year: bool | None = None,
) -> bool:
    """Chặn ảnh Wikimedia lệch thế hệ/niên đại (`[y-4, y+3]` đời cụ thể; `[y-3, y+4]` theo tuổi)."""
    if era_year_hint is None or _narration_requests_vintage(voice, query):
        return False
    is_explicit = (
        explicit_model_year
        if explicit_model_year is not None
        else bool(re.search(r"\b20(?:0[7-9]|[12]\d)\b", story_subject or ""))
    )
    cand_years = _extract_model_years(haystack)
    if cand_years:
        lo_tol, hi_tol = (4, 3) if is_explicit else (3, 4)
        if min(cand_years) < era_year_hint - lo_tol or max(cand_years) < era_year_hint - lo_tol:
            return True
        if min(cand_years) > era_year_hint + hi_tol:
            return True
    hay_str = haystack or ""
    if era_year_hint >= 2012 and _OLD_CHASSIS_ANY_RE.search(hay_str):
        return True
    subj_low = (story_subject or "").lower()
    if era_year_hint >= 2012 and ("cr-v" in subj_low or "crv" in subj_low):
        if _CRV_OLD_GEN_RE.search(hay_str):
            return True
    if era_year_hint >= 2018 and "camry" in subj_low:
        if _CAMRY_OLD_GEN_RE.search(hay_str):
            return True
    return False


def _era_score_adjustment(
    cand: dict[str, Any],
    era_year_hint: int | None,
    *,
    explicit_model_year: bool = False,
) -> float:
    if era_year_hint is None:
        return 0.0
    hay = f"{cand.get('title', '')} {cand.get('description', '')}"
    cand_years = _extract_model_years(hay)
    if not cand_years:
        return -0.20 if explicit_model_year else -0.10
    best_dist = min(abs(y - era_year_hint) for y in cand_years)
    if best_dist <= 3:
        return 0.35 if explicit_model_year else 0.25
    return 0.0


def _passes_positive_gate(
    cand: dict[str, Any],
    *,
    entity: str,
    query: str,
    story_subject: str,
    target_brands: set[str],
    allow_vintage: bool,
    era_year_hint: int | None = None,
    voice: str = "",
    explicit_model_year: bool | None = None,
) -> bool:
    title = str(cand.get("title") or "")
    desc = str(cand.get("description") or "")
    url = str(cand.get("url") or "")
    hay = f"{title} {desc}".lower()
    subj_low = (story_subject or entity or "").lower()
    if is_junk_reference_candidate(cand) or _NON_PHOTO_RE.search(f"{hay} {url}"):
        return False
    if not url.lower().split("?", 1)[0].endswith((".jpg", ".jpeg", ".png", ".webp")):
        return False
    w, h = int(cand.get("width") or 0), int(cand.get("height") or 0)
    if w < MIN_W or h < 360:
        return False
    asp = w / max(1, h)
    if not (MIN_ASPECT <= asp <= MAX_ASPECT):
        return False
    if _has_foreign_brand_cooccurrence(hay, target_brands=target_brands):
        return False
    if not allow_vintage:
        if _VINTAGE_RE.search(hay) and not _MODERN_HINT_RE.search(hay):
            return False
        if re.search(r"\b20\d\d\b", subj_low) and _PRE_2000_YEAR_RE.search(hay):
            return False
        if _JUNK_VEHICLE_RE.search(hay) and not _JUNK_VEHICLE_RE.search(subj_low):
            return False
    if _era_mismatch_blocked(
        hay,
        era_year_hint=era_year_hint,
        story_subject=story_subject or entity,
        voice=voice,
        query=query,
        explicit_model_year=explicit_model_year,
    ):
        return False
    # Chặn ảnh đồng hồ/vô-lăng/khoang máy chung chung trừ khi tiêu đề file ghi đích danh mẫu xe
    if _GENERIC_INTERIOR_RE.search(hay):
        _b, models = extract_subject_tokens(story_subject or entity)
        title_comp = _compact_alnum(title)
        if not models or not any(m in title_comp for m in models):
            return False
    # Khóa thực thể chính (Subject-Lock): ảnh bắt buộc chứa đúng hãng & dòng thực thể
    if story_subject.strip() and not subject_matches_candidate(story_subject, f"{title} {desc}"):
        return False
    rel = score_candidate_relevance(cand, query or entity, entity)
    return rel >= 0.35 or (bool(entity) and all(t in hay for t in entity.lower().split()[:2]))


def _fetch_and_validate_image(
    url: str,
    dest_path: Path,
    *,
    seen_hashes: list[int],
    transport: httpx.BaseTransport | None = None,
) -> int | None:
    headers = {"User-Agent": WIKIMEDIA_USER_AGENT}
    with httpx.Client(
        timeout=12.0, follow_redirects=True, headers=headers, transport=transport
    ) as client:
        resp = client.get(url)
        if resp.status_code != 200 or len(resp.content) < 4096:
            return None
        raw_bytes = resp.content
    with Image.open(BytesIO(raw_bytes)) as im:
        rgb = im.convert("RGB")
        try:
            if rgb.width < MIN_W or is_text_heavy_document_image(rgb):
                return None
            small = rgb.resize((96, 96), Image.Resampling.BILINEAR)
            arr = np.asarray(small, dtype=np.float32)
            small.close()
            if float(np.mean(np.max(arr, axis=2) - np.min(arr, axis=2))) < MIN_CHROMA:
                return None
            dh = compute_tile_dhash64(rgb)
            if any(dhash_hamming(dh, prev) <= DHASH_THRESHOLD for prev in seen_hashes):
                return None
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            rgb.save(dest_path, format="JPEG", quality=92, optimize=True)
            return dh
        finally:
            rgb.close()


def resolve_wikimedia_for_beat(
    *,
    beat_id: str,
    entity: str,
    query: str,
    voice: str,
    story_subject: str,
    cache_dir: Path,
    seen_hashes: list[int],
    used_urls: set[str],
    used_series: set[tuple[str, str]],
    transport: httpx.BaseTransport | None = None,
    era_year_hint: int | None = None,
    explicit_model_year: bool | None = None,
) -> tuple[Path, WikimediaCredit] | None:
    """Tìm đúng 1 ảnh Wikimedia chụp thật khớp dương tính thực thể cho 1 beat."""
    raw_q = (query or entity or story_subject).strip()
    if not raw_q:
        return None
    subj_clean = (story_subject or "").strip()
    inf_era, inf_explicit = extract_era_year_info(subj_clean, raw_q, voice)
    eff_era = era_year_hint if era_year_hint is not None else inf_era
    eff_explicit = (
        explicit_model_year
        if explicit_model_year is not None
        else (inf_explicit or bool(re.search(r"\b20(?:0[7-9]|[12]\d)\b", subj_clean)))
    )
    if subj_clean and not subject_matches_candidate(subj_clean, raw_q):
        q = f"{subj_clean} {raw_q}".strip()
    else:
        q = raw_q
    ctx = f"{story_subject} {voice} {entity} {q}".lower()
    target_brands = {b for b in FOREIGN_BRAND_TOKENS if b in ctx}
    allow_vintage = bool(
        _VINTAGE_RE.search(ctx) or _JUNK_VEHICLE_RE.search(subj_clean)
    ) or _narration_requests_vintage(voice, raw_q)

    http = httpx.Client(timeout=8.0, follow_redirects=True, transport=transport)
    try:
        cands: list[dict[str, Any]] = []
        if eff_explicit and eff_era is not None and str(eff_era) not in q:
            cands = search_wikimedia_images(f"{q} {eff_era}", limit=12, client=http)
        if not cands:
            cands = search_wikimedia_images(q, limit=12, client=http)
        if not cands and subj_clean and subj_clean.lower() != q.lower():
            cands = search_wikimedia_images(subj_clean, limit=12, client=http)
        if not cands and entity and entity != q:
            cands = search_wikimedia_images(entity, limit=12, client=http)
    finally:
        http.close()

    scored = sorted(
        (
            c
            for c in cands
            if _passes_positive_gate(
                c,
                entity=entity or subj_clean,
                query=q,
                story_subject=subj_clean,
                target_brands=target_brands,
                allow_vintage=allow_vintage,
                era_year_hint=eff_era,
                voice=voice,
                explicit_model_year=eff_explicit,
            )
        ),
        key=lambda c: (
            score_candidate_relevance(c, q, entity or subj_clean)
            + _era_score_adjustment(c, eff_era, explicit_model_year=eff_explicit)
        ),
        reverse=True,
    )
    for cand in scored:
        url = str(cand.get("url") or "").strip()
        if not url or url in used_urls:
            continue
        title = str(cand.get("title") or "")
        artist = str(cand.get("artist") or "")
        stem, norm_a, _ = normalize_wikimedia_series_key(title, artist)
        if stem and (stem, norm_a) in used_series:
            continue
        h_hex = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
        dest = cache_dir / f"wiki_{beat_id}_{h_hex}.jpg"
        try:
            dh = _fetch_and_validate_image(url, dest, seen_hashes=seen_hashes, transport=transport)
        except Exception:
            dh = None
        if dh is None:
            continue
        seen_hashes.append(dh)
        used_urls.add(url)
        if stem:
            used_series.add((stem, norm_a))
        credit = WikimediaCredit(
            beat_id=beat_id,
            title=title or entity or q,
            url=str(cand.get("page_url") or url),
            artist=artist or "Wikimedia Commons",
            license=str(cand.get("license") or "CC"),
            local_path=str(dest),
        )
        return dest, credit
    return None


def resolve_wikimedia_for_beats(
    beats: Sequence[VirallsBeat],
    library_dir: Path,
    *,
    source_path: Path | None = None,
    shots: Sequence[ShotInfo] = (),
    story_subject: str = "",
    era_year_hint: int | None = None,
    explicit_model_year: bool | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[list[VirallsBeat], list[WikimediaCredit]]:
    """Cấp ảnh Wikimedia dương tính cho các `VirallsBeat(visual_source='wikimedia_photo')`."""
    cache_dir = Path(library_dir) / "reference_images" / "viralls"
    seen_hashes: list[int] = []
    if source_path is not None and Path(source_path).is_file() and shots:
        for sh in shots[:30]:
            t = sample_shot_mid_tile(Path(source_path), sh.mid, 120, 90)
            try:
                seen_hashes.append(compute_tile_dhash64(t))
            finally:
                t.close()

    used_urls: set[str] = set()
    used_series: set[tuple[str, str]] = set()
    credits: list[WikimediaCredit] = []
    out: list[VirallsBeat] = []
    for b in beats:
        if b.visual_source != "wikimedia_photo":
            out.append(b)
            continue
        if b.broll_image_path and Path(b.broll_image_path).is_file():
            out.append(b)
            continue
        res = resolve_wikimedia_for_beat(
            beat_id=b.id,
            entity=b.broll_entity_en,
            query=b.broll_query,
            voice=b.voice,
            story_subject=story_subject,
            cache_dir=cache_dir,
            seen_hashes=seen_hashes,
            used_urls=used_urls,
            used_series=used_series,
            transport=transport,
            era_year_hint=era_year_hint,
            explicit_model_year=explicit_model_year,
        )
        if res is not None:
            dest, cred = res
            credits.append(cred)
            out.append(
                b.model_copy(
                    update={
                        "broll_image_path": str(dest),
                        "broll_credit": f"{cred.title} ({cred.license})",
                        "broll_url": cred.url,
                    }
                )
            )
        else:
            out.append(b.model_copy(update={"visual_source": "source_video"}))
    return out, credits
