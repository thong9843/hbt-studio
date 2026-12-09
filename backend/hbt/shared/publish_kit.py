"""Module dùng chung tạo gói đăng kênh Publish Kit Pro cho HBT Studio (HBT Core & các động cơ khác).

Xuất đầy đủ:
- 3 phương án Tiêu đề A/B/C High-CTR (<= 65 ký tự, tiếng Việt tự nhiên, 0 clickbait rẻ tiền)
- Mô tả chuẩn SEO (2-3 câu ngắn gọn + CTA theo dõi)
- 5-8 Hashtag chọn lọc liên quan trực tiếp chủ đề
- Câu bình luận ghim (Pinned Comment) kích thích thảo luận
- Hook chữ bìa 4-6 từ (`thumbnail_hook`) dùng cho Thumbnail Pro (P4.2)
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from hbt.shared.llm.gemini import generate_structured_json

logger = logging.getLogger(__name__)

PUBLISH_KIT_MODEL = "gemini-3.1-flash-lite"
MAX_TITLE_CHARS = 65
MIN_HASHTAGS = 5
MAX_HASHTAGS = 8
HOOK_MIN_WORDS = 4
HOOK_MAX_WORDS = 6

_CLICKBAIT_RE = re.compile(
    r"(?i)\b(?:"
    r"cực\s+sốc|gây\s+sốc|sốc\s+nặng|sốc|chấn\s+động|gây\s+bão|"
    r"không\s+thể\s+tin\s+nổi|khó\s+tin\s+nổi|bạn\s+sẽ\s+bật\s+ngửa|"
    r"99%\s+người(?:\s+xem)?(?:\s+không\s+biết)?|100%\s+sự\s+thật|"
    r"xem\s+ngay\s+kẻo\s+lỡ|bắt\s+buộc\s+phải\s+xem|cảnh\s+báo\s+khẩn"
    r")\b[!?:]*",
)

_TOPIC_HASHTAGS: dict[str, tuple[str, ...]] = {
    "history": ("#lichsu", "#kienthuclichsu", "#chuyenxua", "#khampha", "#haybiettuot"),
    "science": ("#khoahoc", "#kienthucthuvi", "#khampha", "#giaithich", "#haybiettuot"),
    "mystery": ("#bian", "#giaima", "#chuyenla", "#khampha", "#haybiettuot"),
    "fun": ("#thuvi", "#meohay", "#giaitri", "#kienthuc", "#haybiettuot"),
}

_TOPIC_SERIES_DEFAULT: dict[str, str] = {
    "history": "Vì Sao Lịch Sử",
    "fun": "Vì Sao Thú Vị",
    "science": "Vì Sao Khoa Học",
    "mystery": "Vì Sao Bí Ẩn",
}

_STOPWORDS_VI = {
    "và",
    "của",
    "là",
    "có",
    "cho",
    "với",
    "những",
    "các",
    "trong",
    "một",
    "này",
    "đó",
    "khi",
    "từ",
    "để",
    "đã",
    "đang",
    "sẽ",
    "không",
    "nhưng",
    "như",
    "về",
    "tại",
    "trên",
    "dưới",
    "rất",
    "hơn",
    "nên",
    "vì",
    "sao",
    "lại",
    "thì",
    "mà",
    "ra",
    "vào",
    "bị",
    "được",
    "theo",
    "cũng",
    "nhiều",
    "mọi",
    "người",
    "video",
    "kênh",
}

PUBLISH_KIT_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "titles": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
            "description": (
                "3 tiêu đề tiếng Việt A/B/C High-CTR, mỗi tiêu đề <= 65 ký tự, 0 clickbait."
            ),
        },
        "description": {
            "type": "STRING",
            "description": "2-3 câu mô tả chuẩn SEO tóm tắt nội dung kèm lời kêu gọi theo dõi.",
        },
        "hashtags": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
            "description": "5-8 hashtag tiếng Việt/chủ đề liên quan trực tiếp, bắt đầu bằng #.",
        },
        "pinned_comment": {
            "type": "STRING",
            "description": "1 câu hỏi bình luận ghim ngắn gọn kích thích người xem trả lời.",
        },
        "thumbnail_hook": {
            "type": "STRING",
            "description": "Hook chữ bìa 4-6 từ súc tích, gợi tò mò tự nhiên.",
        },
    },
    "required": ["titles", "description", "hashtags", "pinned_comment", "thumbnail_hook"],
}


@dataclass
class PublishKit:
    """Gói metadata đăng kênh đầy đủ (High-CTR Titles, SEO Description, Hashtags, Pin, Hook)."""

    titles: list[str] = field(default_factory=list)
    description: str = ""
    hashtags: list[str] = field(default_factory=list)
    pinned_comment: str = ""
    thumbnail_hook: str = ""
    source: str = "offline_fallback"
    model: str | None = None
    source_credit: str = ""
    source_url: str = ""
    source_title: str = ""
    source_platform: str = ""
    references: list[str] = field(default_factory=list)
    wikimedia_credits: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PublishKit:
        return cls(
            titles=[str(t).strip() for t in (data.get("titles") or []) if str(t).strip()],
            description=str(data.get("description") or "").strip(),
            hashtags=[str(h).strip() for h in (data.get("hashtags") or []) if str(h).strip()],
            pinned_comment=str(data.get("pinned_comment") or "").strip(),
            thumbnail_hook=str(data.get("thumbnail_hook") or "").strip(),
            source=str(data.get("source") or "offline_fallback").strip() or "offline_fallback",
            model=(str(data["model"]).strip() if data.get("model") else None),
            source_credit=str(data.get("source_credit") or "").strip(),
            source_url=str(data.get("source_url") or "").strip(),
            source_title=str(data.get("source_title") or "").strip(),
            source_platform=str(data.get("source_platform") or "").strip(),
            references=[str(r).strip() for r in (data.get("references") or []) if str(r).strip()],
            wikimedia_credits=[
                str(w).strip() for w in (data.get("wikimedia_credits") or []) if str(w).strip()
            ],
        )


def _strip_reading_hints(text: str) -> str:
    clean = re.sub(r"\{[^}]*\}", "", text or "")
    clean = clean.replace("|", " ")
    return " ".join(clean.split()).strip()


def _clean_no_clickbait(text: str) -> str:
    cleaned = _CLICKBAIT_RE.sub("", _strip_reading_hints(text))
    cleaned = re.sub(r"[!]{2,}", "!", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -:;,")
    return cleaned


def _trim_chars_on_word(text: str, max_chars: int = MAX_TITLE_CHARS) -> str:
    s = " ".join((text or "").split()).strip()
    if len(s) <= max_chars:
        return s
    cut = s[: max_chars - 1].rsplit(" ", 1)[0].strip()
    if len(cut) < 12:
        cut = s[: max_chars - 1].strip()
    return cut.rstrip(" ,;:-")


def _slugify_vi_token(token: str) -> str:
    norm = unicodedata.normalize("NFD", token.lower())
    no_marks = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    no_marks = no_marks.replace("đ", "d")
    return re.sub(r"[^a-z0-9]", "", no_marks)


def _extract_topic_hashtags(
    title: str,
    segments_text: Sequence[str],
    topic: str,
    series: str,
) -> list[str]:
    topic_key = (topic or "science").strip().lower()
    base_tags = list(_TOPIC_HASHTAGS.get(topic_key, _TOPIC_HASHTAGS["science"]))

    # Rút trích thêm 2-3 từ khóa danh từ riêng / thực thể từ tiêu đề và lời thoại
    combined = f"{title} " + " ".join(segments_text[:3])
    clean_words = [re.sub(r"[^\w]", "", w) for w in _strip_reading_hints(combined).split()]
    keyword_tags: list[str] = []
    seen_slugs = {t.lstrip("#").lower() for t in base_tags}

    if series:
        s_slug = _slugify_vi_token(series)
        if 3 <= len(s_slug) <= 22 and s_slug not in seen_slugs:
            seen_slugs.add(s_slug)
            keyword_tags.append(f"#{s_slug}")

    # Ưu tiên ghép cụm 2 từ viết hoa hoặc từ dài có nghĩa từ tiêu đề
    title_tokens = [re.sub(r"[^\w]", "", w) for w in _strip_reading_hints(title).split()]
    for idx in range(len(title_tokens) - 1):
        w1, w2 = title_tokens[idx], title_tokens[idx + 1]
        if len(w1) >= 2 and len(w2) >= 2 and w1.lower() not in _STOPWORDS_VI:
            pair_slug = _slugify_vi_token(f"{w1}{w2}")
            if 5 <= len(pair_slug) <= 20 and pair_slug not in seen_slugs:
                seen_slugs.add(pair_slug)
                keyword_tags.append(f"#{pair_slug}")
                break

    for w in clean_words:
        if len(w) < 4 or w.lower() in _STOPWORDS_VI:
            continue
        slug = _slugify_vi_token(w)
        if 4 <= len(slug) <= 18 and slug not in seen_slugs:
            seen_slugs.add(slug)
            keyword_tags.append(f"#{slug}")
        if len(keyword_tags) >= 3:
            break

    merged = keyword_tags[:3] + base_tags
    # Bổ sung tag ngắn an toàn nếu vẫn dưới MIN_HASHTAGS
    for extra in ("#shorts", "#suthatthuvi", "#kienthucmoi"):
        if len(merged) >= MIN_HASHTAGS:
            break
        if extra not in merged:
            merged.append(extra)
    return merged[:MAX_HASHTAGS]


def _build_thumbnail_hook(title: str, segments_text: Sequence[str], topic: str) -> str:
    clean_title = _clean_no_clickbait(title)
    core = re.sub(r"(?i)^(?:vì sao|tại sao|bí ẩn|sự thật về)\s+", "", clean_title).strip(" ?!.")
    words = [w for w in core.split() if w]
    if len(words) < HOOK_MIN_WORDS and segments_text:
        first_clean = _clean_no_clickbait(segments_text[0])
        words = [w for w in first_clean.split() if w]

    if len(words) >= HOOK_MIN_WORDS:
        hook_words = words[:5] if len(words) >= 5 else words[:4]
        return " ".join(hook_words).rstrip(".,;:!?")

    fallback_by_topic = {
        "history": "Bí mật ít người biết",
        "mystery": "Sự thật đằng sau bí ẩn",
        "fun": "Điều thú vị ít ai ngờ",
        "science": "Khoa học giải mã bất ngờ",
    }
    return fallback_by_topic.get((topic or "science").lower(), "Sự thật ít người biết")


def _build_source_references(
    *,
    source_credit: str = "",
    source_url: str = "",
    source_title: str = "",
    source_platform: str = "",
    references: Sequence[str] | None = None,
) -> tuple[str, str, str, str, list[str]]:
    """Chuẩn hóa thông tin nguồn & danh sách tham chiếu không trùng lặp."""
    credit = (source_credit or "").strip()
    url = (source_url or "").strip()
    s_title = (source_title or "").strip()
    platform = (source_platform or "").strip()
    if (url or s_title or references) and not credit:
        credit = "Credit: @source"

    merged_refs: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        clean = " ".join((item or "").split()).strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            merged_refs.append(clean)

    if credit:
        _add(f"Kênh gốc: {credit.removeprefix('Credit:').strip()}")
    if s_title:
        _add(f"Clip gốc: {s_title}")
    if platform:
        _add(f"Nền tảng: {platform}")
    if url:
        _add(f"URL: {url}")
    for extra in references or ():
        _add(str(extra))
    return credit, url, s_title, platform, merged_refs


def _build_offline_publish_kit(
    title: str,
    segments_text: Sequence[str],
    *,
    topic: str = "science",
    series: str = "",
    engine: str = "core",
    source_credit: str = "",
    source_url: str = "",
    source_title: str = "",
    source_platform: str = "",
    references: Sequence[str] | None = None,
    wikimedia_credits: Sequence[str] | None = None,
) -> PublishKit:
    clean_title = _clean_no_clickbait(title) or "Kiến thức thú vị mỗi ngày"
    clean_segs = [_clean_no_clickbait(s) for s in segments_text if _clean_no_clickbait(s)]
    topic_key = (topic or "science").strip().lower()
    is_viralls = (engine or "core").strip().lower() == "viralls"
    series_name = series.strip() or (
        "Hay Biết Tuốt Viralls"
        if is_viralls
        else _TOPIC_SERIES_DEFAULT.get(topic_key, "Hay Biết Tuốt")
    )

    # 3 phương án tiêu đề A/B/C <= 65 ký tự
    core_subject = re.sub(r"(?i)^(?:vì sao|tại sao|bí ẩn|sự thật)\s+", "", clean_title).strip(
        " ?!."
    )
    if not core_subject:
        core_subject = clean_title

    if is_viralls:
        cand_a = _trim_chars_on_word(f"Sự thật đằng sau {core_subject} khiến ai cũng bất ngờ")
        cand_b = _trim_chars_on_word(f"Bạn có nhận ra điều lạ trong {core_subject}?")
        cand_c = _trim_chars_on_word(f"Giải mã chi tiết ẩn giấu của {core_subject}")
    else:
        cand_a = _trim_chars_on_word(clean_title)
        cand_b = _trim_chars_on_word(f"Giải mã: {core_subject}")
        if cand_b.lower() == cand_a.lower():
            cand_b = _trim_chars_on_word(f"Sự thật đằng sau {core_subject}")
        cand_c = _trim_chars_on_word(f"{core_subject} hoạt động ra sao?")
        if topic_key in ("history", "mystery"):
            cand_c = _trim_chars_on_word(f"Điều ít ai biết về {core_subject}")

    titles: list[str] = []
    for cand in (cand_a, cand_b, cand_c, f"Góc nhìn nhanh: {core_subject}"):
        t = _trim_chars_on_word(_clean_no_clickbait(cand))
        if t and t.lower() not in {x.lower() for x in titles}:
            titles.append(t)
        if len(titles) == 3:
            break
    while len(titles) < 3:
        titles.append(_trim_chars_on_word(f"{series_name}: {core_subject}"))

    # Mô tả chuẩn SEO 2-3 câu + CTA theo dõi
    summary_bits: list[str] = []
    if clean_segs:
        first_sent = re.split(r"[.!?]", clean_segs[0])[0].strip()
        if first_sent:
            summary_bits.append(first_sent + ".")
    if len(clean_segs) > 1:
        second_sent = re.split(r"[.!?]", clean_segs[-1])[0].strip()
        first_low = summary_bits[0].lower() if summary_bits else ""
        if second_sent and second_sent.lower() not in first_low:
            summary_bits.append(second_sent + ".")
    if not summary_bits:
        summary_bits.append(f"Cùng {series_name} tìm hiểu nhanh câu chuyện về {core_subject}.")
    cta = f"Theo dõi kênh {series_name} để không bỏ lỡ các video ngắn tiếp theo!"
    if not is_viralls:
        cta = f"Theo dõi kênh {series_name} để không bỏ lỡ các video kiến thức ngắn tiếp theo!"
    description = " ".join([*summary_bits[:2], cta]).strip()

    hashtags = _extract_topic_hashtags(clean_title, clean_segs, topic_key, series_name)

    pinned_by_topic = {
        "history": (
            f"Bạn nghĩ chi tiết nào về {core_subject} đáng chú ý nhất? Bình luận bên dưới nhé!"
        ),
        "mystery": (
            f"Theo bạn giả thuyết nào hợp lý nhất về {core_subject}? Chia sẻ góc nhìn của bạn nhé!"
        ),
        "fun": (
            f"Bạn đã từng gặp tình huống tương tự như {core_subject} chưa? Kể lại bên dưới nhé!"
        ),
        "science": (
            f"Điểm nào về {core_subject} làm bạn bất ngờ nhất? Để lại ý kiến bên dưới nhé!"
        ),
    }
    pinned_comment = pinned_by_topic.get(
        topic_key,
        f"Bạn thấy điểm nào về {core_subject} thú vị nhất? Bình luận cùng mọi người nhé!",
    )
    thumbnail_hook = _build_thumbnail_hook(clean_title, clean_segs, topic_key)
    credit, url, s_title, platform, refs = _build_source_references(
        source_credit=source_credit,
        source_url=source_url,
        source_title=source_title,
        source_platform=source_platform,
        references=references,
    )

    return PublishKit(
        titles=titles,
        description=description,
        hashtags=hashtags,
        pinned_comment=pinned_comment,
        thumbnail_hook=thumbnail_hook,
        source="offline_fallback",
        model=None,
        source_credit=credit,
        source_url=url,
        source_title=s_title,
        source_platform=platform,
        references=refs,
        wikimedia_credits=[str(w).strip() for w in (wikimedia_credits or ()) if str(w).strip()],
    )


def _normalize_hashtags(raw_tags: Sequence[str], fallback_tags: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in [*raw_tags, *fallback_tags]:
        tok = str(item or "").strip().lstrip("#")
        slug = _slugify_vi_token(tok)
        if not (2 <= len(slug) <= 24):
            continue
        tag = f"#{slug}"
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
        if len(out) >= MAX_HASHTAGS:
            break
    return out


_DANGLING_TAIL_WORDS = {
    "thế",
    "nào",
    "sao",
    "gì",
    "đâu",
    "và",
    "của",
    "cho",
    "với",
    "từ",
    "về",
    "để",
    "là",
    "bị",
    "được",
    "trong",
    "trên",
    "khi",
}


def _normalize_hook(raw_hook: str, fallback_hook: str, *, min_words: int = HOOK_MIN_WORDS) -> str:
    clean = _clean_no_clickbait(raw_hook).strip(" ?!.")
    words = [w for w in clean.split() if w]
    if min_words <= len(words) <= HOOK_MAX_WORDS:
        return " ".join(words)
    if len(words) > HOOK_MAX_WORDS:
        trimmed = words[:HOOK_MAX_WORDS]
        while len(trimmed) > min_words and trimmed[-1].lower() in _DANGLING_TAIL_WORDS:
            trimmed.pop()
        return " ".join(trimmed)
    return fallback_hook


def build_publish_kit(
    title: str,
    segments_text: Sequence[str],
    *,
    topic: str = "science",
    series: str = "",
    use_llm: bool = True,
    api_key: str | None = None,
    timeout: float = 10.0,
    transport: httpx.BaseTransport | None = None,
    engine: str = "core",
    source_credit: str = "",
    source_url: str = "",
    source_title: str = "",
    source_platform: str = "",
    references: Sequence[str] | None = None,
    wikimedia_credits: Sequence[str] | None = None,
) -> PublishKit:
    """Tạo Publish Kit Pro: thử nâng chất bằng `gemini-3.1-flash-lite` (timeout 10s),
    luôn rơi về bộ sinh tất định Offline Fallback sạch 100% khi thiếu key hoặc mất mạng.
    """
    is_viralls = (engine or "core").strip().lower() == "viralls"
    offline_kit = _build_offline_publish_kit(
        title,
        segments_text,
        topic=topic,
        series=series,
        engine=engine,
        source_credit=source_credit,
        source_url=source_url,
        source_title=source_title,
        source_platform=source_platform,
        references=references,
        wikimedia_credits=wikimedia_credits,
    )

    # Trong pytest không gọi mạng thật trừ khi test truyền mock transport hoặc api_key tường minh
    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if not use_llm or (in_pytest and transport is None and api_key is None):
        return offline_kit

    seg_preview = "\n".join(
        f"- {_strip_reading_hints(s)[:220]}" for s in segments_text[:8] if _strip_reading_hints(s)
    )
    if is_viralls:
        sys_prompt = (
            "Bạn là biên tập viên YouTube Shorts & TikTok chuyên mảng clip viral gây tò mò "
            "(Hay Biết Tuốt Viralls). Hãy tạo gói Publish Kit bằng tiếng Việt súc tích:\n"
            "- titles: đúng 3 tiêu đề A/B/C gây tò mò mạnh nhưng văn minh "
            "(A: đánh lừa nhận thức / cú lật; B: câu hỏi kích thích bấm xem; "
            "C: nhấn bí mật/chi tiết đắt giá), mỗi tiêu đề <= 65 ký tự.\n"
            "- description: 2-3 câu ngắn chuẩn SEO tóm đúng nội dung + lời kêu gọi theo dõi.\n"
            "- hashtags: 5-8 hashtag không dấu hoặc ngắn gọn liên quan trực tiếp chủ đề.\n"
            "- pinned_comment: 1 câu hỏi mở mồi tranh luận lịch sự cho người xem.\n"
            "- thumbnail_hook: 2-5 từ in đậm ngắn gọn, gợi tò mò cực mạnh cho ảnh bìa."
        )
    else:
        sys_prompt = (
            "Bạn là biên tập viên YouTube Shorts & TikTok chuyên nghiệp. "
            "Hãy tạo gói Publish Kit bằng tiếng Việt tự nhiên, súc tích, không clickbait rẻ tiền "
            "(tránh 'SỐC', 'KHÔNG THỂ TIN NỔI', '99% NGƯỜI', 'BẠN SẼ BẬT NGỬA').\n"
            "Yêu cầu:\n"
            "- titles: đúng 3 tiêu đề A/B/C khác góc tiếp cận, mỗi tiêu đề <= 65 ký tự.\n"
            "- description: 2-3 câu ngắn chuẩn SEO tóm đúng nội dung + lời kêu gọi theo dõi kênh.\n"
            "- hashtags: 5-8 hashtag không dấu hoặc ngắn gọn liên quan trực tiếp chủ đề.\n"
            "- pinned_comment: 1 câu hỏi mở khơi gợi tranh luận lịch sự cho người xem.\n"
            "- thumbnail_hook: 4-6 từ ngắn gọn, ấn tượng cho chữ bìa."
        )
    user_prompt = (
        f"Chủ đề gốc: {title}\n"
        f"Nhóm nội dung: {topic}\n"
        f"Series: {series or _TOPIC_SERIES_DEFAULT.get(topic.lower(), 'Hay Biết Tuốt')}\n"
        f"Nguồn gốc: {offline_kit.source_credit} | {offline_kit.source_url}\n"
        f"Nội dung chính:\n{seg_preview or title}"
    )

    try:
        parsed, timings = generate_structured_json(
            sys_prompt,
            user_prompt,
            model=PUBLISH_KIT_MODEL,
            models=[PUBLISH_KIT_MODEL],
            api_key=api_key,
            temperature=0.6,
            timeout=timeout,
            response_schema=PUBLISH_KIT_SCHEMA,
            max_output_tokens=700,
            transport=transport,
        )
    except Exception as exc:
        logger.info("Publish Kit dùng Offline Fallback (%s)", exc)
        return offline_kit

    raw_titles = parsed.get("titles") if isinstance(parsed.get("titles"), list) else []
    titles: list[str] = []
    for raw_t in [*raw_titles, *offline_kit.titles]:
        cleaned = _trim_chars_on_word(_clean_no_clickbait(str(raw_t or "")))
        if cleaned and cleaned.lower() not in {x.lower() for x in titles}:
            titles.append(cleaned)
        if len(titles) == 3:
            break

    desc = _clean_no_clickbait(str(parsed.get("description") or ""))
    if len(desc) < 20:
        desc = offline_kit.description

    raw_tags = parsed.get("hashtags") if isinstance(parsed.get("hashtags"), list) else []
    hashtags = _normalize_hashtags([str(t) for t in raw_tags], offline_kit.hashtags)

    pinned = _clean_no_clickbait(str(parsed.get("pinned_comment") or ""))
    if len(pinned) < 10:
        pinned = offline_kit.pinned_comment

    hook = _normalize_hook(
        str(parsed.get("thumbnail_hook") or ""),
        offline_kit.thumbnail_hook,
        min_words=2 if is_viralls else HOOK_MIN_WORDS,
    )

    return PublishKit(
        titles=titles,
        description=desc,
        hashtags=hashtags,
        pinned_comment=pinned,
        thumbnail_hook=hook,
        source="gemini",
        model=str(timings.get("model") or PUBLISH_KIT_MODEL),
        source_credit=offline_kit.source_credit,
        source_url=offline_kit.source_url,
        source_title=offline_kit.source_title,
        source_platform=offline_kit.source_platform,
        references=offline_kit.references,
        wikimedia_credits=offline_kit.wikimedia_credits,
    )


def format_publish_txt(
    kit: PublishKit,
    *,
    title: str = "",
    series: str = "",
    music_credit: str = "",
    thumbnail_lines: Sequence[str] | None = None,
) -> str:
    """Xuất nội dung `publish.txt` giữ tương thích ngược `[TikTok]` / `[YouTube Shorts]`
    (Asset Hub `/api/renders`) và bổ sung đầy đủ các khối Publish Kit Pro + Nguồn/References.
    """
    primary_title = kit.titles[0] if kit.titles else (title or "Video HBT Studio")
    tags_line = " ".join(kit.hashtags)

    tiktok_block = "\n".join(
        [
            "[TikTok]",
            primary_title,
            tags_line,
        ]
    )

    yt_desc_parts = [kit.description]
    if series:
        yt_desc_parts.append(f'Series "{series}".')
    if music_credit:
        yt_desc_parts.append(f"Nhạc: {music_credit}")
    if kit.source_credit:
        yt_desc_parts.append(kit.source_credit)
    youtube_block = "\n".join(
        [
            "[YouTube Shorts]",
            f"Title: {primary_title} #shorts",
            "Description: " + " ".join(p for p in yt_desc_parts if p),
        ]
    )

    abc_lines = ["[Tiêu đề A/B/C High-CTR]"]
    for label, cand in zip(("A", "B", "C"), kit.titles[:3], strict=False):
        abc_lines.append(f"{label}: {cand}")
    abc_block = "\n".join(abc_lines)

    seo_block = "\n".join(["[Mô tả SEO]", kit.description])
    tag_block = "\n".join(["[Hashtag]", tags_line])
    pin_block = "\n".join(["[Bình luận ghim]", kit.pinned_comment])
    hook_block = "\n".join(["[Thumbnail Hook]", kit.thumbnail_hook])

    blocks = [
        tiktok_block,
        youtube_block,
        abc_block,
        seo_block,
        tag_block,
        pin_block,
        hook_block,
    ]
    if thumbnail_lines:
        blocks.append(
            "\n".join(
                [
                    "[Thumbnail]",
                    "Dòng chữ bìa: " + " / ".join(thumbnail_lines),
                    "TikTok: cover_9x16.jpg",
                    "YouTube Shorts: youtube_3x2.jpg",
                ]
            )
        )
    if kit.source_credit or kit.source_url or kit.references or kit.wikimedia_credits:
        ref_lines = ["[Nguồn & Bản quyền]"]
        credit_clean = kit.source_credit.removeprefix("Credit:").strip() or "@source"
        ref_lines.append(f"Credit: {credit_clean}")
        if kit.source_url:
            ref_lines.append(f"Nguồn gốc / Source URL: {kit.source_url}")
        if kit.references:
            ref_lines.append("References:")
            for ref in kit.references:
                ref_lines.append(f"- {ref}")
        if kit.wikimedia_credits:
            ref_lines.append("Ảnh tư liệu:")
            for wc in kit.wikimedia_credits:
                ref_lines.append(f"- {wc}")
        ref_lines.append(
            "Lưu ý: Nội dung được biên tập, cắt dựng và thuyết minh lại nhằm mục đích "
            "giải trí / chia sẻ thông tin."
        )
        blocks.append("\n".join(ref_lines))
    return "\n\n".join(blocks) + "\n"


def write_publish_kit(
    job_dir: Path,
    kit: PublishKit,
    *,
    title: str = "",
    series: str = "",
    music_credit: str = "",
    thumbnail_lines: Sequence[str] | None = None,
) -> tuple[Path, Path]:
    """Ghi nguyên tử `publish.txt` và sidecar `publish_kit.json` vào thư mục render."""
    job_dir.mkdir(parents=True, exist_ok=True)
    publish_txt = job_dir / "publish.txt"
    publish_json = job_dir / "publish_kit.json"

    txt_content = format_publish_txt(
        kit,
        title=title,
        series=series,
        music_credit=music_credit,
        thumbnail_lines=thumbnail_lines,
    )
    tmp_txt = publish_txt.with_suffix(".txt.tmp")
    tmp_txt.write_text(txt_content, encoding="utf-8")
    os.replace(tmp_txt, publish_txt)

    tmp_json = publish_json.with_suffix(".json.tmp")
    tmp_json.write_text(
        json.dumps(kit.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_json, publish_json)

    return publish_txt, publish_json
