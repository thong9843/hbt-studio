"""Chuẩn hóa chữ viết tắt & teen-code tiếng Việt cho đầu vào giọng đọc VieNeu-TTS (PostV).

Nguyên tắc: KHÔNG bao giờ thay đổi `text` hiển thị trên thẻ bài gốc; chỉ chuẩn hóa lời đọc
(`voice`) bằng bảng ánh xạ ranh giới từ Unicode + bộ bảo vệ số/đơn vị/thứ ngày/URL/@/#.
"""

from __future__ import annotations

import re
import unicodedata

# Nhóm viết tắt chắc chắn (không nhập nhằng nghĩa theo ngữ cảnh)
VI_UNAMBIGUOUS_ABBREVIATIONS: dict[str, str] = {
    "mng": "mọi người",
    "mn": "mọi người",
    "k": "không",
    "ko": "không",
    "kh": "không",
    "khg": "không",
    "hk": "không",
    "khum": "không",
    "dc": "được",
    "đc": "được",
    "vs": "với",
    "trc": "trước",
    "cx": "cũng",
    "j": "gì",
    "ngta": "người ta",
    "nhma": "nhưng mà",
    "nma": "nhưng mà",
    "ny": "người yêu",
    "ck": "chồng",
    "vk": "vợ",
    "ntn": "như thế nào",
    "tks": "cảm ơn",
    "ths": "cảm ơn",
    "đag": "đang",
    "đg": "đang",
    "bth": "bình thường",
    "bh": "bây giờ",
    "bjo": "bây giờ",
    "ng": "người",
    "thik": "thích",
}

# Đại từ mặc định khi chạy offline (không có LLM chỉnh ngữ cảnh)
VI_OFFLINE_PRONOUNS: dict[str, str] = {
    "t": "tao",
    "m": "mày",
}

# Tập token kích hoạt Tầng 2 LLM (gồm cả viết tắt phụ thuộc ngữ cảnh như r/e/a/c)
VI_LLM_CONTEXTUAL_TOKENS: frozenset[str] = frozenset(
    {
        *VI_UNAMBIGUOUS_ABBREVIATIONS.keys(),
        *VI_OFFLINE_PRONOUNS.keys(),
        "r",
        "e",
        "a",
        "c",
        "mk",
        "mik",
        "cty",
        "đt",
        "sdt",
        "gđ",
        "gd",
        "nv",
        "sv",
        "hs",
    }
)

# Regex nhận diện URL, emoji, emoticon (dùng chung cho strip_voice_noise)
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)

EMOTICON_RE = re.compile(
    r"(?:=+\)+|=+\(+|:\)+|:\(+|:D+|:d+|:v+|:V+|\^\^|-_-|T_T|x_x|xD+|XD+|\._\.|;-\;|>\.<|>_<|@@)",
    re.IGNORECASE,
)

EMOJI_RE = re.compile(
    r"[\U00010000-\U0010ffff\u2600-\u26ff\u2700-\u27bf\ufe00-\ufe0f]",
    flags=re.UNICODE,
)

# Các vùng được giữ nguyên tuyệt đối (không bung viết tắt bên trong)
_PROTECTED_SPAN_RE = re.compile(
    r"("
    r"https?://\S+|www\.\S+"
    r"|(?<!\w)[@#][\w.\-]+"
    r"|(?<!\w)[^\W\d_]{1,4}(?:\.[A-Za-zÀ-ỹ0-9]{1,6})+(?!\w)"
    r"|(?<!\w)[A-Za-zÀ-ỹ0-9]+(?:[-/&+][A-Za-zÀ-ỹ0-9]+)+(?!\w)"
    r"|(?<!\w)[A-Za-z]+['’][A-Za-z]+(?!\w)"
    r"|(?<!\w)\d+(?:[.,]\d+)?[ \t]+(?:k|m|t)(?!\w)"
    r")",
    re.IGNORECASE | re.UNICODE,
)

# Chặn thay thế chữ cái in hoa đơn lẻ đứng sau nhãn kỹ thuật / kích cỡ / dinh dưỡng
_UPPER_LABEL_PREFIXES = frozenset(
    {
        "vitamin",
        "size",
        "cỡ",
        "hạng",
        "loại",
        "chữ",
        "cái",
        "phím",
        "nút",
        "ctrl",
        "alt",
        "shift",
        "cmd",
        "độ",
        "ngữ",
    }
)

_R_BLOCKED_PREV = _UPPER_LABEL_PREFIXES | frozenset(
    {
        "trình",
        "mục",
        "kính",
        "trở",
        "grade",
        "class",
        "studio",
        "script",
        "language",
        "bán",
        "góc",
        "điểm",
        "hàm",
        "biến",
        "trục",
        "nhóm",
        "kiểu",
        "mẫu",
    }
)

_R_AFTER_VERBS = frozenset(
    {
        "xong",
        "đi",
        "về",
        "ăn",
        "uống",
        "ngủ",
        "làm",
        "biết",
        "hiểu",
        "thấy",
        "nghe",
        "nói",
        "bảo",
        "kể",
        "hỏi",
        "mua",
        "bán",
        "gửi",
        "nhắn",
        "gọi",
        "đến",
        "tới",
        "hết",
        "đủ",
        "được",
        "có",
        "mất",
        "quên",
        "nhớ",
        "học",
        "thi",
        "đậu",
        "rớt",
        "nghỉ",
        "bỏ",
        "chạy",
        "xem",
        "đọc",
        "viết",
        "chơi",
        "thắng",
        "thua",
        "chết",
        "toang",
        "ổn",
        "ok",
        "oke",
        "muộn",
        "trễ",
        "lâu",
        "quá",
        "lắm",
        "đã",
        "sắp",
        "bị",
        "ra",
        "vào",
        "lên",
        "xuống",
        "trả",
        "nhận",
        "đổi",
        "sửa",
        "cưới",
        "tắt",
        "mở",
        "bật",
        "gặp",
        "chọn",
        "tìm",
        "xin",
        "cho",
        "lấy",
        "giữ",
        "mang",
        "đem",
        "đặt",
        "cắt",
        "chia",
        "kết",
        "bắt",
        "dừng",
        "thôi",
        "thường",
    }
)

_R_CLAUSE_FOLLOWERS = frozenset(
    {
        "nhé",
        "nha",
        "nè",
        "à",
        "ạ",
        "hả",
        "chứ",
        "mà",
        "đấy",
        "đó",
        "đây",
        "đâu",
        "kìa",
        "luôn",
        "thôi",
        "vậy",
        "ha",
        "hen",
        "ơi",
        "nữa",
        "nhỉ",
        "nhưng",
        "nên",
        "thì",
        "á",
        "sao",
    }
)

_R_TOKEN_RE = re.compile(r"(?<!\w)(r)(?!\w)", re.IGNORECASE | re.UNICODE)
_PREV_WORD_RE = re.compile(r"(\w+)[ \t]+$", re.UNICODE)
_NEXT_WORD_RE = re.compile(r"^[ \t]+(\w+)", re.UNICODE)
_CLAUSE_END_AFTER_RE = re.compile(r'^(?:[ \t]*(?:\n|$|[.,!?;:…)\]"”’\']))', re.UNICODE)
_MATH_AFTER_RE = re.compile(r"^[ \t]*[=<>+\-*/]")


def _compile_token_pattern(keys: dict[str, str] | frozenset[str]) -> re.Pattern[str]:
    ordered = sorted(keys, key=len, reverse=True)
    return re.compile(
        r"(?<!\w)(" + "|".join(re.escape(k) for k in ordered) + r")(?!\w)",
        re.IGNORECASE | re.UNICODE,
    )


_OFFLINE_FULL_MAP: dict[str, str] = {**VI_UNAMBIGUOUS_ABBREVIATIONS, **VI_OFFLINE_PRONOUNS}
_PASS1_WITH_PRONOUNS_RE = _compile_token_pattern(_OFFLINE_FULL_MAP)
_PASS1_NO_PRONOUNS_RE = _compile_token_pattern(VI_UNAMBIGUOUS_ABBREVIATIONS)
_DETECT_ABBREV_RE = _compile_token_pattern(VI_LLM_CONTEXTUAL_TOKENS)


def _match_case(src: str, repl: str) -> str:
    """Giữ kiểu chữ hoa: MNG -> MỌI NGƯỜI; chữ cái đầu hoa (K/T/Mng) -> Không/Tao/Mọi người."""
    if len(src) > 1 and src.isupper():
        return repl.upper()
    if src and src[0].isupper():
        return repl[0].upper() + repl[1:]
    return repl


def strip_voice_noise(text: str) -> str:
    """Loại URL, emoji, emoticon và dấu cũ `{ } [ ] |` trước khi chuẩn hóa hoặc gửi LLM."""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = URL_RE.sub(" ", t)
    t = EMOJI_RE.sub(" ", t)
    t = EMOTICON_RE.sub(" ", t)
    t = re.sub(r"[{}\[\]|]", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t)
    return t.strip()


def _expand_contextual_r(chunk: str, *, is_last_chunk: bool) -> str:
    def _replace(match: re.Match[str]) -> str:
        src = match.group(0)
        before = chunk[: match.start()]
        after = chunk[match.end() :]

        if _MATH_AFTER_RE.match(after):
            return src

        prev_m = _PREV_WORD_RE.search(before)
        if prev_m is None:
            return src
        prev_word = prev_m.group(1)
        prev_lower = prev_word.casefold()
        if prev_word.isdigit() or prev_lower in _R_BLOCKED_PREV:
            return src
        if src == "R" and not (len(prev_word) > 1 and prev_word.isupper()):
            return src

        at_clause_end = False
        if not after:
            at_clause_end = is_last_chunk
        elif _CLAUSE_END_AFTER_RE.match(after):
            at_clause_end = True
        else:
            next_m = _NEXT_WORD_RE.match(after)
            if next_m and next_m.group(1).casefold() in _R_CLAUSE_FOLLOWERS:
                at_clause_end = True

        if at_clause_end or prev_lower in _R_AFTER_VERBS:
            if src == "R" and len(prev_word) > 1 and prev_word.isupper():
                return "RỒI"
            return _match_case(src, "rồi")
        return src

    return _R_TOKEN_RE.sub(_replace, chunk)


def normalize_postv_voice(text: str, *, expand_offline_pronouns: bool = True) -> str:
    """Bung viết tắt/teen-code tiếng Việt cho VieNeu-TTS với ranh giới từ Unicode & guard."""
    if not text:
        return ""
    nfc = unicodedata.normalize("NFC", text)
    mapping = _OFFLINE_FULL_MAP if expand_offline_pronouns else VI_UNAMBIGUOUS_ABBREVIATIONS
    pass1_re = _PASS1_WITH_PRONOUNS_RE if expand_offline_pronouns else _PASS1_NO_PRONOUNS_RE

    parts = _PROTECTED_SPAN_RE.split(nfc)
    out: list[str] = []
    last_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        if not part:
            continue
        if idx % 2 == 1:
            out.append(part)
            continue

        def _replace_pass1(match: re.Match[str], _src_chunk: str = part) -> str:
            src = match.group(0)
            if len(src) == 1 and src.isupper():
                prev_m = _PREV_WORD_RE.search(_src_chunk[: match.start()])
                if prev_m and prev_m.group(1).casefold() in _UPPER_LABEL_PREFIXES:
                    return src
            repl = mapping.get(src.casefold(), src)
            return _match_case(src, repl)

        expanded = pass1_re.sub(_replace_pass1, part)
        expanded = _expand_contextual_r(expanded, is_last_chunk=(idx == last_idx))
        out.append(expanded)

    return "".join(out)


def has_vietnamese_abbreviations(text: str) -> bool:
    """Kiểm tra nhanh lời thoại có token viết tắt/teen-code ngoài vùng bảo vệ hay không."""
    if not text:
        return False
    parts = _PROTECTED_SPAN_RE.split(unicodedata.normalize("NFC", text))
    return any(
        _DETECT_ABBREV_RE.search(part) for idx, part in enumerate(parts) if idx % 2 == 0 and part
    )


__all__ = [
    "EMOJI_RE",
    "EMOTICON_RE",
    "URL_RE",
    "VI_LLM_CONTEXTUAL_TOKENS",
    "VI_OFFLINE_PRONOUNS",
    "VI_UNAMBIGUOUS_ABBREVIATIONS",
    "has_vietnamese_abbreviations",
    "normalize_postv_voice",
    "strip_voice_noise",
]
