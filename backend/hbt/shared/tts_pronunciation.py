"""Chuẩn hóa phát âm, viết tắt tiếng Việt & EMOJI_REGEX dùng chung cho VieNeu-TTS.

Tập trung toàn bộ quy tắc tiếng Việt (PostV, Chatting, Viralls) vào một nơi duy nhất;
từ điển chuyên ngành (ô tô/siêu xe) được nạp động từ `backend/hbt/shared/lexicons/*.json`.
"""

from __future__ import annotations

import functools
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LEXICONS_DIR = Path(__file__).resolve().with_name("lexicons")

_DIGITS_VI = (
    "không",
    "một",
    "hai",
    "ba",
    "bốn",
    "năm",
    "sáu",
    "bảy",
    "tám",
    "chín",
)

_LETTER_PHONETIC_VI: dict[str, str] = {
    "A": "a",
    "B": "bê",
    "C": "xê",
    "D": "đê",
    "E": "e",
    "F": "ép",
    "G": "gờ",
    "H": "hát",
    "I": "i",
    "J": "di",
    "K": "ca",
    "L": "e lờ",
    "M": "em mờ",
    "N": "en nờ",
    "O": "o",
    "P": "pê",
    "Q": "quy",
    "R": "e rờ",
    "S": "ét",
    "T": "tê",
    "U": "u",
    "V": "vê",
    "W": "vê kép",
    "X": "ích",
    "Y": "i dài",
    "Z": "dét",
}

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

URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)

EMOTICON_RE = re.compile(
    r"(?:=+\)+|=+\(+|:\)+|:\(+|:D+|:d+|:v+|:V+|\^\^|-_-|T_T|x_x|xD+|XD+|\._\.|;-\;|>\.<|>_<|@@)",
    re.IGNORECASE,
)

EMOJI_RE = re.compile(
    r"[\U00010000-\U0010ffff\u2600-\u26ff\u2700-\u27bf\ufe00-\ufe0f]",
    flags=re.UNICODE,
)

# Regex đầy đủ hỗ trợ emoji ghép ZWJ & skin-tone (dùng chung cho Pillow draw & clean_spoken_text)
EMOJI_REGEX = re.compile(
    r"(\u00a9|\u00ae|[\u2000-\u3300]|\ud83c[\ud000-\udfff]|\ud83d[\ud000-\udfff]|\ud83e[\ud000-\udfff]|[\U00010000-\U0010ffff])"
    r"(?:[\ufe00-\ufe0f]|[\U0001F3FB-\U0001F3FF]|\u200d(?:\u00a9|\u00ae|[\u2000-\u3300]|\ud83c[\ud000-\udfff]|\ud83d[\ud000-\udfff]|\ud83e[\ud000-\udfff]|[\U00010000-\U0010ffff])(?:[\ufe00-\ufe0f]|[\U0001F3FB-\U0001F3FF])?)*",
    re.UNICODE,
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

_CHAT_SLANG_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(\d{1,2})h(\d{1,2})\b", re.IGNORECASE), r"\1 giờ \2"),
    (re.compile(r"\b(\d{1,2})h\b", re.IGNORECASE), r"\1 giờ"),
    (re.compile(r"\b(\d+)p\b", re.IGNORECASE), r"\1 phút"),
    (re.compile(r"\b(\d+)k\b", re.IGNORECASE), r"\1 nghìn"),
    (re.compile(r"\brep\b", re.IGNORECASE), "rép"),
    (re.compile(r"\bcrush\b", re.IGNORECASE), "cờ rớt"),
    (re.compile(r"\b(?:inbox|ib)\b", re.IGNORECASE), "in bốc"),
    (re.compile(r"\bfb\b", re.IGNORECASE), "phây búc"),
)

_ENGINE_LITRE_RE = re.compile(
    r"(?<![A-Za-z0-9À-ỹ])([VvIiWw])(\d{1,2})\s+(\d+(?:[.,]\d+)?)\s*[Ll](?![A-Za-z0-9À-ỹ])"
)
_DEC_LITRE_RE = re.compile(r"(?<![A-Za-z0-9À-ỹ])(\d+[.,]\d+)\s*[Ll](?![A-Za-z0-9À-ỹ])")
_KMH_RE = re.compile(r"(?<![A-Za-z0-9À-ỹ])km/h(?![A-Za-z0-9À-ỹ])", re.I)
_MPH_RE = re.compile(r"(?<![A-Za-z0-9À-ỹ])mph(?![A-Za-z0-9À-ỹ])", re.I)
_USD_RE = re.compile(r"(?<![A-Za-z0-9À-ỹ])usd(?![A-Za-z0-9À-ỹ])", re.I)
_HP_RE = re.compile(r"(?<![A-Za-z0-9À-ỹ])(\d+(?:[.,]\d+)?)\s*hp(?![A-Za-z0-9À-ỹ])", re.I)
_NM_RE = re.compile(r"(?<![A-Za-z0-9À-ỹ])(\d+(?:[.,]\d+)?)\s*nm(?![A-Za-z0-9À-ỹ])", re.I)
_TECH_CODE_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹ0-9])([A-Z]{1,3})-?(\d{1,3})([A-Z]{1,5})?(?![A-Za-zÀ-ỹ0-9])"
)


@functools.lru_cache(maxsize=16)
def load_domain_lexicon(
    name: str,
    *,
    lexicons_dir: Path | None = None,
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Nạp bảng phiên âm chuyên ngành từ `shared/lexicons/<name>.json`."""
    base = lexicons_dir or LEXICONS_DIR
    path = base / f"{name}.json"
    if not path.is_file():
        return ()
    raw = json.loads(path.read_text(encoding="utf-8"))
    rules: list[tuple[re.Pattern[str], str]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            pat = str(item.get("pattern") or "").strip()
            spoken = str(item.get("spoken") or "").strip()
            if pat and spoken:
                rules.append((re.compile(pat, re.I), spoken))
    return tuple(rules)


@functools.lru_cache(maxsize=4)
def load_all_domain_lexicons(
    lexicons_dir: Path | None = None,
) -> tuple[tuple[re.Pattern[str], str], ...]:
    base = lexicons_dir or LEXICONS_DIR
    if not base.is_dir():
        return ()
    out: list[tuple[re.Pattern[str], str]] = []
    for p in sorted(base.glob("*.json")):
        out.extend(load_domain_lexicon(p.stem, lexicons_dir=base))
    return tuple(out)


def _resolve_domain_rules(
    domain_lexicons: Sequence[str] | None = None,
) -> tuple[tuple[re.Pattern[str], str], ...]:
    if domain_lexicons is None:
        return load_all_domain_lexicons()
    out: list[tuple[re.Pattern[str], str]] = []
    for name in domain_lexicons:
        out.extend(load_domain_lexicon(name))
    return tuple(out)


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
    if len(src) > 1 and src.isupper():
        return repl.upper()
    if src and src[0].isupper():
        return repl[0].upper() + repl[1:]
    return repl


def strip_voice_noise(text: str) -> str:
    """Loại URL, emoji, emoticon, markdown `**` và dấu ngoặc cũ `{ } [ ] |` trước khi đọc."""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = URL_RE.sub(" ", t)
    t = EMOJI_RE.sub(" ", t)
    t = EMOTICON_RE.sub(" ", t)
    t = re.sub(r"\*\*|[{}\[\]|]", " ", t)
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


def normalize_vietnamese_voice(text: str, *, expand_offline_pronouns: bool = True) -> str:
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


def normalize_postv_voice(text: str, *, expand_offline_pronouns: bool = True) -> str:
    """Alias tương thích ngược cho `normalize_vietnamese_voice`."""
    return normalize_vietnamese_voice(text, expand_offline_pronouns=expand_offline_pronouns)


def has_vietnamese_abbreviations(text: str) -> bool:
    """Kiểm tra nhanh lời thoại có token viết tắt/teen-code ngoài vùng bảo vệ hay không."""
    if not text:
        return False
    parts = _PROTECTED_SPAN_RE.split(unicodedata.normalize("NFC", text))
    return any(
        _DETECT_ABBREV_RE.search(part) for idx, part in enumerate(parts) if idx % 2 == 0 and part
    )


def normalize_chat_tts(text: str) -> str:
    """Chuẩn hóa giờ & từ lóng hội thoại (`2h`->`2 giờ`, `50k`->`50 nghìn`) cho Chatting."""
    s = (text or "").strip()
    if not s:
        return ""
    for pat, repl in _CHAT_SLANG_RULES:
        s = pat.sub(repl, s)
    return re.sub(r"\s+", " ", s).strip()


@dataclass(frozen=True)
class PronunciationResult:
    """Kết quả chuẩn hóa kèm ánh xạ 1-1 giữa từ hiển thị Karaoke và âm tiết TTS/Whisper."""

    display_tokens: tuple[str, ...]
    spoken_tokens: tuple[str, ...]
    spoken_syllables: tuple[str, ...]
    spoken_text: str
    token_map: tuple[tuple[int, int], ...]


def int_to_vi(n: int) -> str:
    """Đọc số nguyên thành chữ tiếng Việt tự nhiên cho VieNeu-TTS."""
    if n < 0:
        return f"âm {int_to_vi(-n)}"
    if n < 10:
        return _DIGITS_VI[n]
    if n < 20:
        unit = n % 10
        if unit == 0:
            return "mười"
        if unit == 5:
            return "mười lăm"
        return f"mười {_DIGITS_VI[unit]}"
    if n < 100:
        ten, unit = divmod(n, 10)
        head = f"{_DIGITS_VI[ten]} mươi"
        if unit == 0:
            return head
        if unit == 1:
            return f"{head} mốt"
        if unit == 4:
            return f"{head} tư"
        if unit == 5:
            return f"{head} lăm"
        return f"{head} {_DIGITS_VI[unit]}"
    if n < 1000:
        hund, rem = divmod(n, 100)
        head = f"{_DIGITS_VI[hund]} trăm"
        if rem == 0:
            return head
        if rem < 10:
            return f"{head} lẻ {_DIGITS_VI[rem]}"
        return f"{head} {int_to_vi(rem)}"
    if n < 1_000_000:
        th, rem = divmod(n, 1000)
        head = f"{int_to_vi(th)} nghìn"
        if rem == 0:
            return head
        if rem < 100:
            return f"{head} không trăm {int_to_vi(rem)}"
        return f"{head} {int_to_vi(rem)}"
    return str(n)


def decimal_to_vi(raw: str) -> str:
    """Đọc số thập phân (vd `3.8` -> `ba chấm tám`)."""
    clean = raw.strip().replace(",", ".")
    if "." not in clean:
        return int_to_vi(int(clean)) if clean.isdigit() else raw
    left_s, right_s = clean.split(".", 1)
    left_txt = int_to_vi(int(left_s)) if left_s.isdigit() else left_s
    if len(right_s) == 1 and right_s.isdigit():
        right_txt = _DIGITS_VI[int(right_s)]
    elif right_s.isdigit() and len(right_s) <= 2:
        right_txt = int_to_vi(int(right_s))
    else:
        right_txt = " ".join(_DIGITS_VI[int(ch)] if ch.isdigit() else ch for ch in right_s)
    return f"{left_txt} chấm {right_txt}"


def _spell_tech_code(m: re.Match[str]) -> str:
    letters = " ".join(_LETTER_PHONETIC_VI.get(ch, ch) for ch in m.group(1))
    num_txt = int_to_vi(int(m.group(2)))
    suffix = m.group(3) or ""
    if suffix:
        suf_letters = " ".join(_LETTER_PHONETIC_VI.get(ch, ch) for ch in suffix)
        return f"{letters} {num_txt} {suf_letters}"
    return f"{letters} {num_txt}"


def _convert_single_token_to_spoken(
    raw_tok: str, domain_rules: tuple[tuple[re.Pattern[str], str], ...]
) -> str:
    lead_m = re.match(r"^([\"“‘'(]*)(.*?)([,.;:!?…\"”’)]*)$", raw_tok)
    core = lead_m.group(2) if lead_m else raw_tok
    trail = lead_m.group(3) if lead_m else ""
    if not core:
        return raw_tok

    low = core.casefold()
    if low in VI_UNAMBIGUOUS_ABBREVIATIONS:
        return VI_UNAMBIGUOUS_ABBREVIATIONS[low] + trail

    out = core
    out = _DEC_LITRE_RE.sub(lambda m: f"{decimal_to_vi(m.group(1))} lít", out)
    for pat, spoken in domain_rules:
        out = pat.sub(spoken, out)
    out = _KMH_RE.sub("ki lô mét trên giờ", out)
    out = _MPH_RE.sub("dặm trên giờ", out)
    out = _USD_RE.sub("đô la Mỹ", out)
    out = _HP_RE.sub(lambda m: f"{m.group(1)} mã lực", out)
    out = _NM_RE.sub(lambda m: f"{m.group(1)} niu tơn mét", out)
    out = _TECH_CODE_RE.sub(_spell_tech_code, out)

    if out == core and re.fullmatch(r"\d{1,4}", core):
        out = int_to_vi(int(core))
    elif out == core and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", core):
        out = int_to_vi(int(core.replace(".", "")))
    elif out == core and re.fullmatch(r"\d+[.,]\d+", core):
        out = decimal_to_vi(core)

    return out + trail


def _split_syllables_for_whisper(spoken_piece: str) -> list[str]:
    clean = re.sub(r"[-,.;:!?…\"“”'‘’()]+", " ", spoken_piece)
    return [tok for tok in clean.split() if tok]


def analyze_pronunciation(
    text: str,
    *,
    domain_lexicons: Sequence[str] | None = None,
) -> PronunciationResult:
    """Phân tích câu thoại thành `(display_tokens, spoken_text, token_map)` khớp 1-1 cho Whisper."""
    cleaned = re.sub(r"\s+", " ", strip_voice_noise(text)).strip()
    if not cleaned:
        return PronunciationResult(
            display_tokens=(),
            spoken_tokens=(),
            spoken_syllables=(),
            spoken_text="",
            token_map=(),
        )

    domain_rules = (
        _resolve_domain_rules(tuple(domain_lexicons))
        if domain_lexicons is not None
        else _resolve_domain_rules(None)
    )
    matches = list(re.finditer(r"\S+", cleaned))
    disp_tokens = [m.group(0) for m in matches]
    char_spans = [(m.start(), m.end()) for m in matches]

    multi_rules: list[tuple[re.Pattern[str], Any]] = [
        (
            _ENGINE_LITRE_RE,
            lambda m: (
                f"{_LETTER_PHONETIC_VI.get(m.group(1).upper(), m.group(1))} "
                f"{int_to_vi(int(m.group(2)))}, {decimal_to_vi(m.group(3))} lít"
            ),
        ),
        *((pat, (lambda _m, s=sp: s)) for pat, sp in domain_rules),
        (_HP_RE, lambda m: f"{decimal_to_vi(m.group(1))} mã lực"),
        (_NM_RE, lambda m: f"{decimal_to_vi(m.group(1))} niu tơn mét"),
    ]

    occupied = [False] * len(cleaned)
    span_repls: list[tuple[int, int, str]] = []
    for pat, fn in multi_rules:
        for m in pat.finditer(cleaned):
            s0, e0 = m.start(), m.end()
            if any(occupied[s0:e0]):
                continue
            for k in range(s0, e0):
                occupied[k] = True
            span_repls.append((s0, e0, fn(m)))
    span_repls.sort(key=lambda x: x[0])

    spoken_tokens: list[str] = []
    spoken_syllables: list[str] = []
    token_map: list[tuple[int, int]] = []
    spoken_chunks_for_text: list[str] = []

    tok_idx = 0
    repl_idx = 0
    n_toks = len(disp_tokens)
    while tok_idx < n_toks:
        ts, te = char_spans[tok_idx]
        while repl_idx < len(span_repls) and span_repls[repl_idx][1] <= ts:
            repl_idx += 1

        if (
            repl_idx < len(span_repls)
            and span_repls[repl_idx][0] < te
            and span_repls[repl_idx][1] > ts
        ):
            rs, re_end, r_spoken = span_repls[repl_idx]
            group_end = tok_idx + 1
            while group_end < n_toks and char_spans[group_end][0] < re_end:
                group_end += 1

            last_raw = disp_tokens[group_end - 1]
            trail_m = re.search(r"([,.;:!?…\"”’)]+)$", last_raw)
            trail = trail_m.group(1) if trail_m else ""
            spoken_full = r_spoken + trail
            syls = _split_syllables_for_whisper(r_spoken) or [r_spoken]

            base_syl_idx = len(spoken_syllables)
            spoken_syllables.extend(syls)
            spoken_chunks_for_text.append(spoken_full)

            k_cnt = group_end - tok_idx
            total_s = len(syls)
            for j in range(k_cnt):
                lo = base_syl_idx + (j * total_s) // k_cnt
                hi = base_syl_idx + ((j + 1) * total_s) // k_cnt
                if hi <= lo:
                    lo = min(base_syl_idx + total_s - 1, lo)
                    hi = lo + 1
                sub_syl = " ".join(spoken_syllables[lo:hi])
                spoken_tokens.append(sub_syl + (trail if j == k_cnt - 1 else ""))
                token_map.append((lo, hi))
            tok_idx = group_end
            repl_idx += 1
            continue

        sp = _convert_single_token_to_spoken(disp_tokens[tok_idx], domain_rules)
        syls = _split_syllables_for_whisper(sp)
        if not syls:
            syls = [re.sub(r"[,.;:!?…]+$", "", disp_tokens[tok_idx]) or "_"]
        base_syl_idx = len(spoken_syllables)
        spoken_syllables.extend(syls)
        spoken_tokens.append(sp)
        spoken_chunks_for_text.append(sp)
        token_map.append((base_syl_idx, base_syl_idx + len(syls)))
        tok_idx += 1

    spoken_text = re.sub(r"\s+([,.;:!?])", r"\1", " ".join(spoken_chunks_for_text)).strip()
    return PronunciationResult(
        display_tokens=tuple(disp_tokens),
        spoken_tokens=tuple(spoken_tokens),
        spoken_syllables=tuple(spoken_syllables),
        spoken_text=spoken_text,
        token_map=tuple(token_map),
    )


def normalize_tts_text(
    text: str,
    *,
    domain_lexicons: Sequence[str] | None = None,
) -> str:
    """Trả về chuỗi lời đọc chuẩn hóa cho VieNeu-TTS."""
    return analyze_pronunciation(text, domain_lexicons=domain_lexicons).spoken_text


__all__ = [
    "EMOJI_RE",
    "EMOJI_REGEX",
    "EMOTICON_RE",
    "LEXICONS_DIR",
    "PronunciationResult",
    "URL_RE",
    "VI_LLM_CONTEXTUAL_TOKENS",
    "VI_OFFLINE_PRONOUNS",
    "VI_UNAMBIGUOUS_ABBREVIATIONS",
    "analyze_pronunciation",
    "decimal_to_vi",
    "has_vietnamese_abbreviations",
    "int_to_vi",
    "load_all_domain_lexicons",
    "load_domain_lexicon",
    "normalize_chat_tts",
    "normalize_postv_voice",
    "normalize_tts_text",
    "normalize_vietnamese_voice",
    "strip_voice_noise",
]
