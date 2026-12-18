"""Quy tắc cứng TruthAnchor 5 Ô, anti-spoiler, anaphora & khóa tỷ lệ nguồn ngắn/dọc."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Any

from hbt.viralls.models import (
    DEFAULT_VIRALLS_DIRECTOR_MODEL,
    VIRALLS_DIRECTOR_MODELS,
    NarrativeMode,
    StoryBlueprint,
    TargetDurationPreset,
    VerifiedFact,
    ViralSlotType,
)

DURATION_PRESET_CONFIG: dict[TargetDurationPreset, dict[str, Any]] = {
    "short_30s": {
        "min_beats": 4,
        "max_beats": 6,
        "target_sec": "26–35",
        "max_dur_sec": 38.0,
        "target_words": "65–95",
        "min_act3_beats": 2,
        "max_intensity_5": 1,
        "max_freeze": 1,
    },
    "short_45s": {
        "min_beats": 6,
        "max_beats": 9,
        "target_sec": "40–55",
        "max_dur_sec": 56.0,
        "target_words": "115–155",
        "min_act3_beats": 2,
        "max_intensity_5": 2,
        "max_freeze": 1,
    },
    "standard_65s": {
        "min_beats": 14,
        "max_beats": 17,
        "target_sec": "63–75",
        "max_dur_sec": 78.0,
        "target_words": "200–245",
        "min_act3_beats": 3,
        "max_intensity_5": 3,
        "max_freeze": 2,
    },
    "story_100s": {
        "min_beats": 12,
        "max_beats": 16,
        "target_sec": "90–115",
        "max_dur_sec": 120.0,
        "target_words": "260–340",
        "min_act3_beats": 3,
        "max_intensity_5": 4,
        "max_freeze": 2,
    },
    "deep_180s": {
        "min_beats": 16,
        "max_beats": 22,
        "target_sec": "140–175",
        "max_dur_sec": 185.0,
        "target_words": "420–530",
        "min_act3_beats": 3,
        "max_intensity_5": 5,
        "max_freeze": 3,
    },
}

_DENSITY_CAP_CFG: dict[str, Any] = {
    "min_beats": 5,
    "max_beats": 7,
    "target_sec": "35–48",
    "max_dur_sec": 50.0,
    "target_words": "95–135",
    "min_act3_beats": 2,
    "max_intensity_5": 2,
    "max_freeze": 1,
}

ACT1_ROLES: frozenset[str] = frozenset({"hook", "setup"})
ACT2_ROLES: frozenset[str] = frozenset({"build", "tension", "evidence", "reaction"})
ACT3_ROLES: frozenset[str] = frozenset({"twist", "impact", "payoff", "outro"})

SLOT_ORDER: dict[ViralSlotType, int] = {
    "hook_bait": 0,
    "setup_misdirect": 1,
    "tension_clue": 2,
    "twist_reveal": 3,
    "closing_payoff": 4,
}

_FORWARD_SLOT_RANGES: dict[ViralSlotType, tuple[float, float]] = {
    "hook_bait": (0.00, 0.22),
    "setup_misdirect": (0.22, 0.40),
    "tension_clue": (0.42, 0.60),
    "twist_reveal": (0.60, 0.80),
    "closing_payoff": (0.80, 1.00),
}


def compute_forward_slot_windows(
    slot_types: Sequence[ViralSlotType],
    src_dur: float,
    *,
    narrative_mode: str = "",
    weights: Sequence[float] | None = None,
) -> list[tuple[float, float]]:
    """Chia dòng thời gian gốc `[0, src_dur]` 1 chiều xuôi khớp 5 ô (chặn spoil trước Ô 4)."""
    n = len(slot_types)
    if n == 0:
        return []
    dur = max(0.5, float(src_dur))
    w_list = [
        max(0.1, float(weights[i])) if weights and i < len(weights) else 1.0 for i in range(n)
    ]

    if narrative_mode == "plot_twist_misdirect" and dur >= 8.0:
        by_slot: dict[ViralSlotType, list[int]] = {}
        for idx, sl in enumerate(slot_types):
            by_slot.setdefault(sl, []).append(idx)
        windows: list[tuple[float, float]] = [(0.0, dur)] * n
        for sl, idxs in by_slot.items():
            lo_r, hi_r = _FORWARD_SLOT_RANGES.get(sl, (0.0, 1.0))
            lo_s, hi_s = round(lo_r * dur, 3), round(hi_r * dur, 3)
            tot_w = sum(w_list[i] for i in idxs) or float(len(idxs))
            cur = lo_s
            for pos, idx in enumerate(idxs):
                end = (
                    hi_s
                    if pos == len(idxs) - 1
                    else round(cur + (hi_s - lo_s) * (w_list[idx] / tot_w), 3)
                )
                windows[idx] = (cur, max(cur + 0.1, end))
                cur = windows[idx][1]
        return windows

    tot_w = sum(w_list) or float(n)
    out: list[tuple[float, float]] = []
    cur = 0.0
    for i in range(n):
        end = dur if i == n - 1 else round(cur + dur * (w_list[i] / tot_w), 3)
        out.append((round(cur, 3), round(max(cur + 0.1, end), 3)))
        cur = out[-1][1]
    return out


_EMPTY_MORALIZING_RE = re.compile(
    r"(?i)(?:cú\s+ngã\s+đau\s+đớn|không\s+hề\s+bất\s+bại|không\s+ai\s+bất\s+bại|"
    r"bài\s+học\s+đắt\s+giá|giáng\s+đòn\s+mạnh\s+vào\s+uy\s+tín|nhìn\s+lại\s+toàn\s+bộ\s+sự\s+việc|"
    r"đến\s+cuối\s+cùng[,:\s]+câu\s+trả\s+lời\s+đã\s+rõ|"
    r"mắc\s+sai\s+lầm\s+nghiêm\s+trọng\s+như\s+bất\s+kỳ|bài\s+học\s+nhớ\s+đời|"
    r"không\s+gì\s+là\s+hoàn\s+hảo\s+tuyệt\s+đối)"
)
_ANAPHORA_PHRASE_RE = re.compile(
    r"(?i)\b(?:sự\s+cố|lỗi|vụ|chiếc|cơ\s+chế|chi\s+tiết|bí\s+mật|"
    r"hiện\s+tượng|thiết\s+kế|hệ\s+thống)\s+([^.,!?;:]{2,36}?)\s+(?:này|ấy|đó)\b"
)
_PREMATURE_REVEAL_RE = re.compile(
    r"(?i)\b(?:hóa\s+ra|thực\s+chất|thực\s+tế|thật\s+ra|sự\s+thật\s+là)\b"
)
_ANAPHORA_STOPWORDS = frozenset(
    {
        "cua",
        "ve",
        "nay",
        "ay",
        "do",
        "rat",
        "cuc",
        "ky",
        "nghiem",
        "trong",
        "lich",
        "su",
        "dau",
        "don",
        "nguy",
        "hiem",
        "la",
        "thu",
        "vi",
        "bi",
        "an",
        "bat",
        "ngo",
    }
)
_SPOILER_STOPWORDS = frozenset(
    {
        "su",
        "that",
        "la",
        "hoa",
        "ra",
        "chi",
        "vi",
        "do",
        "khien",
        "bi",
        "duoc",
        "nhung",
        "va",
        "cua",
        "trong",
        "mot",
        "chiec",
        "xe",
        "hang",
        "nguoi",
        "khi",
        "sau",
        "nay",
        "ay",
        "tu",
        "cho",
        "toi",
        "tren",
        "tai",
        "den",
        "o",
        "thuc",
        "chat",
        "bang",
    }
)


def fold_plain_vi(text: str) -> str:
    """Đưa chuỗi tiếng Việt về dạng không dấu chữ thường để so khớp từ khóa."""
    s = (text or "").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


DETAIL_VISUAL_FOCUSES: frozenset[str] = frozenset(
    {"interior_detail", "mechanical_detail", "cargo_space"}
)

_VISUAL_FOCUS_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "interior_detail",
        (
            "phanh tay",
            "phanh chan",
            "dap chan",
            "vo lang",
            "bang dong ho",
            "dong ho",
            "man hinh",
            "tap lo",
            "be trung tam",
            "can so",
            "noi that",
            "hang ghe",
            "ghe sau",
            "dieu hoa",
            "nut bam",
            "dashboard",
            "steering",
            "handbrake",
            "parking brake",
            "interior",
            "cockpit",
            "gauge",
            "infotainment",
        ),
    ),
    (
        "mechanical_detail",
        (
            "khoang may",
            "dong co",
            "hop so",
            "cvt",
            "direct shift",
            "hybrid",
            "turbo",
            "khung gam",
            "he thong treo",
            "giam xoc",
            "phanh dia",
            "may xang",
            "may dau",
            "engine",
            "transmission",
            "suspension",
            "chassis",
            "underhood",
            "powertrain",
        ),
    ),
    (
        "cargo_space",
        (
            "cop xe",
            "cop sau",
            "khoang hanh ly",
            "gap ghe",
            "cho do",
            "do dac",
            "trunk",
            "cargo",
            "boot space",
            "luggage",
        ),
    ),
    (
        "exterior_action",
        (
            "ngoai that",
            "form",
            "kieu dang",
            "mat ca lang",
            "den pha",
            "den hau",
            "mam xe",
            "la zang",
            "lan banh",
            "chay thu",
            "tang toc",
            "bam duong",
            "vao cua",
            "exterior",
            "headlight",
            "wheel",
            "driving",
        ),
    ),
)

_EXPLICIT_ERA_YEAR_RE = re.compile(r"\b(20(?:0[7-9]|[12]\d))\b")
_AGE_YEARS_RE = re.compile(r"(?:(\d{1,2})\s*nam\s*tuoi|(?:sau|duoc|hon)\s*(\d{1,2})\s*nam)")


def infer_visual_focus(text: str, *, is_talking_head_cabin: bool = False) -> str:
    """Phân loại nhẹ trọng tâm góc quay (`interior_detail`/`mechanical_detail`...) từ text."""
    folded = f" {fold_plain_vi(text)} "
    best_focus = "general"
    best_hits = 0
    for focus, keywords in _VISUAL_FOCUS_RULES:
        hits = sum(1 for kw in keywords if f" {kw} " in folded)
        if hits > best_hits:
            best_hits = hits
            best_focus = focus
    if best_hits > 0:
        return best_focus
    if is_talking_head_cabin:
        return "talking_head_cabin"
    return "general"


def extract_era_year_info(*texts: str, reference_year: int = 2025) -> tuple[int | None, bool]:
    """Trả về `(era_year_hint, is_explicit_model_year)` từ năm đời xe hoặc tuổi xe."""
    for txt in texts:
        m = _EXPLICIT_ERA_YEAR_RE.search(txt or "")
        if m:
            yr = int(m.group(1))
            if 2007 <= yr <= reference_year + 2:
                return yr, True
    for txt in texts:
        folded = fold_plain_vi(txt or "")
        m_age = _AGE_YEARS_RE.search(folded)
        if m_age:
            raw_age = m_age.group(1) or m_age.group(2)
            age = int(raw_age)
            if 1 <= age <= 25:
                return reference_year - age, False
    return None, False


def extract_era_year_hint(*texts: str, reference_year: int = 2025) -> int | None:
    """Suy ra năm đời sản phẩm mục tiêu từ tên thực thể hoặc tuổi xe (vd `10 năm tuổi` -> 2015)."""
    yr, _is_explicit = extract_era_year_info(*texts, reference_year=reference_year)
    return yr


def resolve_viralls_director_model(requested: str | None = None) -> list[str]:
    """Trả về chuỗi model Director (`3.5 -> 3.1`; ánh xạ `3.6-flash` lỗi, cấm 2.x)."""
    clean = str(requested or "").strip()
    while clean.startswith("models/"):
        clean = clean[len("models/") :].strip()
    if clean == "gemini-3.6-flash" or clean not in VIRALLS_DIRECTOR_MODELS:
        clean = DEFAULT_VIRALLS_DIRECTOR_MODEL
    return list(VIRALLS_DIRECTOR_MODELS[VIRALLS_DIRECTOR_MODELS.index(clean) :])


def should_lock_source_video_only(
    *,
    source_duration_sec: float,
    src_aspect: float | None = None,
    narrative_mode: NarrativeMode | str = "",
    original_duration_sec: float = 0.0,
    selected_story_chapter: str = "",
) -> bool:
    """Khóa 100% `source_video` cho clip dọc 9:16 hoặc clip ngắn <= 90s (`plot_twist_misdirect`)."""
    if (selected_story_chapter or "").strip():
        return False
    eff_mode = str(narrative_mode or "").strip().lower()
    is_vertical = src_aspect is not None and 0.0 < float(src_aspect) < 0.9
    eff_orig_dur = float(original_duration_sec or source_duration_sec or 0.0)
    is_short = 0.0 < eff_orig_dur <= 90.0
    if is_vertical and (is_short or eff_mode == "plot_twist_misdirect"):
        return True
    return is_short and eff_mode == "plot_twist_misdirect"


def filter_chapter_transcript(transcript: str) -> str:
    """Lọc bỏ dòng `[B-ROLL]` chương phụ khỏi transcript câu chuyện chính."""
    if not (transcript or "").strip():
        return ""
    return "\n".join(ln for ln in transcript.splitlines() if "[B-ROLL" not in ln.upper()).strip()


def compute_density_capped_preset(
    transcript: str,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    verified_facts_count: int | None = None,
) -> tuple[TargetDurationPreset, dict[str, Any], bool]:
    """Khóa Data Density Cap về 5–7 beat nếu nguồn dữ kiện mỏng."""
    base_cfg = DURATION_PRESET_CONFIG.get(
        target_duration_preset, DURATION_PRESET_CONFIG["standard_65s"]
    )
    if target_duration_preset == "short_30s":
        return target_duration_preset, dict(base_cfg), False

    clean = filter_chapter_transcript(transcript) or transcript or ""
    stripped = re.sub(r"\[[^\]]+\]", " ", clean)
    real_words = len(re.findall(r"[^\W_]+", stripped))
    thin_transcript = 0 < real_words < 120
    thin_facts = (
        verified_facts_count is not None
        and verified_facts_count <= 3
        and (real_words == 0 or real_words < 180)
    )
    if thin_transcript or thin_facts:
        return "short_45s", dict(_DENSITY_CAP_CFG), True
    return target_duration_preset, dict(base_cfg), False


def infer_slot_type(beat: Any, index: int, total: int) -> ViralSlotType:
    """Suy ra `slot_type` trong 5 ô chuẩn khi dữ liệu thô chưa ghi rõ."""
    raw = (
        beat.get("slot_type") if isinstance(beat, dict) else getattr(beat, "slot_type", None)
    ) or ""
    clean = str(raw).strip().lower()
    if clean in SLOT_ORDER:
        return clean  # type: ignore[return-value]
    role = str(
        (beat.get("beat_role") if isinstance(beat, dict) else getattr(beat, "beat_role", "")) or ""
    ).lower()
    if index == 0 or role == "hook":
        return "hook_bait"
    if index == total - 1 or role in ("payoff", "outro"):
        return "closing_payoff"
    if role == "setup":
        return "setup_misdirect"
    if role in ("twist", "impact") or index >= max(2, int(total * 0.65)):
        return "twist_reveal"
    return "tension_clue"


def detect_dangling_anaphora(beats: Sequence[Any]) -> list[str]:
    """Bắt cụm chỉ định mù (`sự cố X này`) chưa giới thiệu ở beat trước."""
    prior_tokens: set[str] = set()
    issues: list[str] = []
    for idx, b in enumerate(beats):
        orig_m = str(
            (b.get("orig_audio_mode") if isinstance(b, dict) else getattr(b, "orig_audio_mode", ""))
            or ""
        ).lower()
        if orig_m == "pause_listen":
            continue
        bid = str(
            (b.get("id") if isinstance(b, dict) else getattr(b, "id", "")) or f"b{idx + 1:02d}"
        )
        voice = str(
            (b.get("voice") if isinstance(b, dict) else getattr(b, "voice", "")) or ""
        ).strip()
        if not voice:
            continue
        voice_fold = set(fold_plain_vi(voice).split())
        has_inline = bool(
            re.search(r"(?i)(?:này|ấy|đó)[^.!?]{0,20}\b(?:vì|do|bởi|bắt nguồn|xảy ra khi)\b", voice)
        )
        for m in _ANAPHORA_PHRASE_RE.finditer(voice):
            core = [
                t
                for t in fold_plain_vi(m.group(1) or "").split()
                if len(t) >= 3 and t not in _ANAPHORA_STOPWORDS
            ]
            if core and not any(t in prior_tokens for t in core) and not has_inline:
                issues.append(f"{bid}: '{m.group(0).strip()}'")
        prior_tokens.update(t for t in voice_fold if len(t) >= 3)
    return issues


def detect_early_spoiler(
    blueprint: StoryBlueprint | dict[str, Any] | None,
    beats: Sequence[Any],
) -> list[str]:
    """Bắt lỗi spoil sớm `real_truth_payoff` ở Ô 1 (`hook_bait`) & Ô 2 (`setup_misdirect`)."""
    if not blueprint or not beats:
        return []
    bp = blueprint if isinstance(blueprint, dict) else blueprint.model_dump()
    if str(bp.get("narrative_mode") or "").strip().lower() != "plot_twist_misdirect":
        return []
    payoff = str(bp.get("real_truth_payoff") or "").strip()
    if not payoff:
        return []
    setup_tokens = set(
        fold_plain_vi(
            f"{bp.get('central_subject', '')} {bp.get('false_expectation_setup', '')}"
        ).split()
    )
    payoff_tokens = [
        t
        for t in dict.fromkeys(fold_plain_vi(payoff).split())
        if len(t) >= 3 and t not in _SPOILER_STOPWORDS and t not in setup_tokens
    ]
    if not payoff_tokens:
        return []

    leaked_all: list[str] = []
    for idx_b, b in enumerate(beats):
        if infer_slot_type(b, idx_b, len(beats)) not in ("hook_bait", "setup_misdirect"):
            continue
        b_orig = str(
            (b.get("orig_audio_mode") if isinstance(b, dict) else getattr(b, "orig_audio_mode", ""))
            or ""
        ).lower()
        if b_orig == "pause_listen":
            continue
        b_voice = str((b.get("voice") if isinstance(b, dict) else getattr(b, "voice", "")) or "")
        m_rev = _PREMATURE_REVEAL_RE.search(b_voice)
        if m_rev:
            phrase = m_rev.group(0).strip().lower()
            if phrase not in leaked_all:
                leaked_all.append(phrase)
        b_tokens = set(fold_plain_vi(b_voice).split())
        leaked = [t for t in payoff_tokens if t in b_tokens]
        threshold = 1 if len(payoff_tokens) <= 2 else 2
        if len(leaked) >= threshold or (leaked and m_rev is not None):
            for t in leaked:
                if t not in leaked_all:
                    leaked_all.append(t)
    return leaked_all


def parse_story_blueprint(
    raw_obj: Any, fallback_mode: NarrativeMode = "plot_twist_misdirect"
) -> StoryBlueprint | None:
    """Parse `story_blueprint` từ JSON Gemini thành `StoryBlueprint` sạch."""
    if isinstance(raw_obj, StoryBlueprint):
        return raw_obj
    if not isinstance(raw_obj, dict):
        return None
    mode_raw = str(raw_obj.get("narrative_mode") or fallback_mode).strip().lower()
    mode: NarrativeMode = (
        mode_raw  # type: ignore[assignment]
        if mode_raw in ("plot_twist_misdirect", "truth_decode")
        else fallback_mode
    )

    def _is_meaningful_fact(text: str) -> bool:
        cleaned = " ".join(str(text or "").split()).strip()
        if len(cleaned) < 8:
            return False
        if re.fullmatch(r"(?:f(?:act)?[\s_-]*\d+|id[\s_-]*\d+)", cleaned, flags=re.I):
            return False
        return len(re.findall(r"[A-Za-zÀ-ỹ0-9]{2,}", cleaned)) >= 2

    facts: list[VerifiedFact] = []
    for i, row in enumerate(raw_obj.get("verified_facts") or ()):
        if isinstance(row, VerifiedFact):
            if _is_meaningful_fact(row.fact):
                facts.append(row)
        elif isinstance(row, dict):
            ftext = (
                row.get("fact") or row.get("claim") or row.get("statement") or row.get("text") or ""
            )
            if _is_meaningful_fact(str(ftext)):
                ev = row.get("source_evidence") or row.get("evidence") or ""
                facts.append(
                    VerifiedFact(
                        id=str(row.get("id") or f"F{i + 1}").strip() or f"F{i + 1}",
                        fact=" ".join(str(ftext).split()).strip(),
                        source_evidence=" ".join(str(ev).split()).strip(),
                    )
                )
        elif isinstance(row, str) and _is_meaningful_fact(row):
            facts.append(VerifiedFact(id=f"F{i + 1}", fact=" ".join(row.split()).strip()))
    bp = StoryBlueprint(
        narrative_mode=mode,
        central_subject=" ".join(str(raw_obj.get("central_subject") or "").split()).strip(),
        false_expectation_setup=" ".join(
            str(raw_obj.get("false_expectation_setup") or "").split()
        ).strip(),
        verified_facts=facts,
        real_truth_payoff=" ".join(str(raw_obj.get("real_truth_payoff") or "").split()).strip(),
        closing_punch=" ".join(str(raw_obj.get("closing_punch") or "").split()).strip(),
    )
    if not any([bp.central_subject, bp.real_truth_payoff, bp.closing_punch, bp.verified_facts]):
        return None
    return bp


def validate_viral_blueprint(
    raw_script: dict[str, Any],
    *,
    narrative_mode: NarrativeMode = "plot_twist_misdirect",
    transcript: str = "",
    duration_sec: float = 0.0,
    target_duration_preset: TargetDurationPreset = "standard_65s",
) -> dict[str, Any]:
    """Kiểm định cứng TruthAnchor + 5 Ô + Anaphora + Early-Spoiler + Anti-Moralizing."""
    _ = duration_sec
    issues: list[str] = []
    bp = parse_story_blueprint(raw_script.get("story_blueprint"), fallback_mode=narrative_mode)
    beats = [b for b in (raw_script.get("beats") or []) if isinstance(b, dict)]

    if bp is None:
        issues.append("Thiếu khối `story_blueprint` (TruthAnchor) ở đầu JSON.")
        facts_cnt: int | None = None
    else:
        facts_cnt = len(bp.verified_facts)
        if not bp.central_subject:
            issues.append("`story_blueprint.central_subject` bị rỗng.")
        if facts_cnt < 2:
            issues.append("`story_blueprint.verified_facts` cần tối thiểu 2 sự kiện thật.")
        if not bp.real_truth_payoff:
            issues.append("`story_blueprint.real_truth_payoff` bị rỗng.")
        if not bp.closing_punch:
            issues.append("`story_blueprint.closing_punch` bị rỗng.")
        if narrative_mode == "plot_twist_misdirect" and not bp.false_expectation_setup:
            issues.append("`plot_twist_misdirect` bắt buộc điền `false_expectation_setup`.")

    _eff_preset, _cap_cfg, density_capped = compute_density_capped_preset(
        transcript, target_duration_preset, verified_facts_count=facts_cnt
    )
    if density_capped and len(beats) > 7:
        issues.append(f"Data Density Cap: nguồn mỏng chỉ cho 5–7 beat, đang có {len(beats)} beat.")

    slots: list[ViralSlotType] = []
    hook_n = twist_n = close_n = 0
    order_valid = True
    prev_rank = -1
    moralizing_hits: list[str] = []

    for i, b in enumerate(beats):
        sl = infer_slot_type(b, i, len(beats))
        slots.append(sl)
        rank = SLOT_ORDER[sl]
        if rank < prev_rank:
            order_valid = False
        prev_rank = rank
        hook_n += int(sl == "hook_bait")
        twist_n += int(sl == "twist_reveal")
        close_n += int(sl == "closing_payoff")

        voice = str(b.get("voice") or "").strip()
        orig_mode_b = str(b.get("orig_audio_mode") or "").strip().lower()
        if orig_mode_b == "pause_listen" and not voice:
            continue
        if re.match(r"(?i)^\s*(?:giọng|tông\s+giọng|nhịp\s+đọc|âm\s+hưởng)\b", voice):
            issues.append(
                f"{b.get('id', f'b{i + 1}')} viết chú thích tông giọng thay lời bình: '{voice}'."
            )
        elif len(voice.split()) < 5:
            issues.append(f"{b.get('id', f'b{i + 1}')} `voice` quá ngắn (<5 từ): '{voice}'.")
        if sl in ("setup_misdirect", "tension_clue", "twist_reveal", "closing_payoff"):
            if not str(b.get("visual_intent") or "").strip():
                issues.append(f"{b.get('id', f'b{i + 1}')} thiếu `visual_intent`.")
            if sl in ("tension_clue", "twist_reveal") and not (b.get("fact_ids") or []):
                issues.append(f"{b.get('id', f'b{i + 1}')} ({sl}) phải gắn `fact_ids` thật.")
        if sl in ("twist_reveal", "closing_payoff") and _EMPTY_MORALIZING_RE.search(voice):
            moralizing_hits.append(str(b.get("id") or f"b{i + 1:02d}"))
        if sl == "closing_payoff" and len(voice.split()) > 16:
            issues.append(f"Ô 5 `closing_payoff` ({len(voice.split())} từ) quá dài (>16 từ).")

    if not order_valid:
        issues.append(f"Thứ tự 5 ô `slot_type` bị đảo lộn: {slots}.")
    if hook_n != 1:
        issues.append(f"Ô 1 `hook_bait` phải có đúng 1 beat (đang có {hook_n}).")
    if twist_n < 1:
        issues.append("Ô 4 `twist_reveal` bắt buộc có >= 1 beat lật bài/giải mã.")
    if close_n != 1:
        issues.append(f"Ô 5 `closing_payoff` phải có đúng 1 beat duy nhất (đang có {close_n}).")
    if moralizing_hits:
        issues.append(f"Chứa văn đạo lý rỗng ở {moralizing_hits}.")

    anaphora = detect_dangling_anaphora(beats)
    if anaphora:
        issues.append(f"Dangling anaphora: {anaphora}.")
    early_spoilers = detect_early_spoiler(bp, beats)
    if early_spoilers:
        issues.append(f"Spoil sớm `real_truth_payoff` ngay Ô 1–2: {early_spoilers}.")

    closing_overlap_ratio = 0.0
    if len(beats) >= 2:
        last_t = {
            t
            for t in fold_plain_vi(str(beats[-1].get("voice") or "")).split()
            if len(t) >= 3 and t not in _SPOILER_STOPWORDS
        }
        prev_t = {
            t
            for t in fold_plain_vi(str(beats[-2].get("voice") or "")).split()
            if len(t) >= 3 and t not in _SPOILER_STOPWORDS
        }
        if len(last_t) >= 3 and len(prev_t) >= 3:
            closing_overlap_ratio = round(
                len(last_t & prev_t) / float(min(len(last_t), len(prev_t))), 3
            )
            if closing_overlap_ratio >= 0.60:
                issues.append(
                    f"Ô 5 `closing_payoff` lặp ý ({closing_overlap_ratio:.0%}) với beat liền trước."
                )

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "hook_bait_beats": hook_n,
        "twist_reveal_beats": twist_n,
        "closing_payoff_beats": close_n,
        "dangling_anaphora_count": len(anaphora),
        "dangling_anaphora_details": anaphora,
        "early_spoiler_violation": len(early_spoilers),
        "early_spoiler_terms": early_spoilers,
        "empty_moralizing_hits": moralizing_hits,
        "closing_overlap_ratio": closing_overlap_ratio,
        "slot_order_valid": order_valid,
        "density_capped": density_capped,
    }


def compute_three_act_stats(
    beats: Sequence[Any], preset: TargetDurationPreset = "standard_65s"
) -> dict[str, Any]:
    """Đo tỷ lệ phân bổ 3 hồi (Act 1 / Act 2 / Act 3) trên danh sách beat."""
    cfg = DURATION_PRESET_CONFIG.get(preset, DURATION_PRESET_CONFIG["standard_65s"])
    a1 = a2 = a3 = 0
    for b in beats:
        role = str(
            (b.get("beat_role") if isinstance(b, dict) else getattr(b, "beat_role", "")) or "build"
        ).lower()
        if role in ACT1_ROLES:
            a1 += 1
        elif role in ACT3_ROLES:
            a3 += 1
        else:
            a2 += 1
    total = max(1, len(beats))
    return {
        "act1": a1,
        "act2": a2,
        "act3": a3,
        "total": len(beats),
        "act1_pct": round(a1 * 100.0 / total, 1),
        "act2_pct": round(a2 * 100.0 / total, 1),
        "act3_pct": round(a3 * 100.0 / total, 1),
        "min_act3_beats": int(cfg.get("min_act3_beats", 2)),
    }
