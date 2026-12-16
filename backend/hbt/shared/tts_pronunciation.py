"""Chuẩn hóa phiên âm tiếng Việt cho VieNeu-TTS + bảng ánh xạ 1-1 ngược về từ hiển thị.

Độc lập hoàn toàn với `postv/` và `stickv/` để các động cơ dùng chung qua `shared/`.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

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

_VI_ABBREV_SINGLE: dict[str, str] = {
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
    "ntn": "như thế nào",
    "đag": "đang",
    "đg": "đang",
    "bth": "bình thường",
    "bh": "bây giờ",
    "bjo": "bây giờ",
    "ng": "người",
    "thik": "thích",
    "tks": "cảm ơn",
}

# Quy tắc phiên âm cụm đa từ / thương hiệu / thuật ngữ đã kiểm chứng cho VieNeu-TTS
_BRAND_PHONETIC_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])twin[- ]turbo(?![A-Za-z0-9À-ỹ])", re.I), "tuốc bô kép"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])liberty\s+walk(?![A-Za-z0-9À-ỹ])", re.I), "li bơ ti guốc"),
    (
        re.compile(r"(?<![A-Za-z0-9À-ỹ])la\s+voiture\s+noire(?![A-Za-z0-9À-ỹ])", re.I),
        "la voa tua noa",
    ),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])top\s+speed\s+key(?![A-Za-z0-9À-ỹ])", re.I), "tóp xơ pít ki"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])aston\s+martin(?![A-Za-z0-9À-ỹ])", re.I), "át tơn mác tin"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])volkswagen(?![A-Za-z0-9À-ỹ])", re.I), "vôn xơ va ghen"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])n[üu]rburgring(?![A-Za-z0-9À-ỹ])", re.I), "nua bớc rinh"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])koenigsegg(?![A-Za-z0-9À-ỹ])", re.I), "cơ ních zếch"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])lamborghini(?![A-Za-z0-9À-ỹ])", re.I), "lam bô ghi ni"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])ferruccio(?![A-Za-z0-9À-ỹ])", re.I), "phê ru chi ô"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])maranello(?![A-Za-z0-9À-ỹ])", re.I), "ma ra ne lô"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])tourbillon(?![A-Za-z0-9À-ỹ])", re.I), "tua bi ông"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])hypercar(?![A-Za-z0-9À-ỹ])", re.I), "hai pơ ca"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])supercar(?![A-Za-z0-9À-ỹ])", re.I), "siêu xe"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])250\s+gt(?![A-Za-z0-9À-ỹ])", re.I), "hai trăm năm mươi gờ tê"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])gt-?r(?![A-Za-z0-9À-ỹ])", re.I), "gờ tê e rờ"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])w-?16(?![A-Za-z0-9À-ỹ])", re.I), "vê kép mười sáu"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])ferrari(?![A-Za-z0-9À-ỹ])", re.I), "phê ra-ri"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])bugatti(?![A-Za-z0-9À-ỹ])", re.I), "bu ga ti"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])mistral(?![A-Za-z0-9À-ỹ])", re.I), "mít tờ ran"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])chiron(?![A-Za-z0-9À-ỹ])", re.I), "si rông"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])veyron(?![A-Za-z0-9À-ỹ])", re.I), "vây rông"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])miswak(?![A-Za-z0-9À-ỹ])", re.I), "mít goắc"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])enzo(?![A-Za-z0-9À-ỹ])", re.I), "en zô"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])rimac(?![A-Za-z0-9À-ỹ])", re.I), "ri mắc"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])motorex(?![A-Za-z0-9À-ỹ])", re.I), "mô tô rếch"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])nissan(?![A-Za-z0-9À-ỹ])", re.I), "nít san"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])skyline(?![A-Za-z0-9À-ỹ])", re.I), "xì cai lai"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])scandal(?![A-Za-z0-9À-ỹ])", re.I), "xì ken đồ"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])porsche(?![A-Za-z0-9À-ỹ])", re.I), "pót sơ"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])mclaren(?![A-Za-z0-9À-ỹ])", re.I), "mắc la ren"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])godzilla(?![A-Za-z0-9À-ỹ])", re.I), "gót di la"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])toyota(?![A-Za-z0-9À-ỹ])", re.I), "tô yô ta"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])honda(?![A-Za-z0-9À-ỹ])", re.I), "hon đa"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])turbo(?![A-Za-z0-9À-ỹ])", re.I), "tuốc bô"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])piston(?![A-Za-z0-9À-ỹ])", re.I), "pít tông"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])drift(?![A-Za-z0-9À-ỹ])", re.I), "đờ ríp"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])dyno(?![A-Za-z0-9À-ỹ])", re.I), "đai nô"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])jdm(?![A-Za-z0-9À-ỹ])", re.I), "di đi em"),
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

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_EMOJI_RE = re.compile(
    r"[\U00010000-\U0010ffff\u2600-\u26ff\u2700-\u27bf\ufe00-\ufe0f]",
    flags=re.UNICODE,
)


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


def strip_voice_noise(text: str) -> str:
    """Làm sạch URL, emoji, markdown và dấu ngoặc cũ trước khi đọc/hiển thị."""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = _URL_RE.sub(" ", t)
    t = _EMOJI_RE.sub(" ", t)
    t = re.sub(r"\*\*|[{}\[\]|]", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def _spell_tech_code(m: re.Match[str]) -> str:
    letters = " ".join(_LETTER_PHONETIC_VI.get(ch, ch) for ch in m.group(1))
    num_txt = int_to_vi(int(m.group(2)))
    suffix = m.group(3) or ""
    if suffix:
        suf_letters = " ".join(_LETTER_PHONETIC_VI.get(ch, ch) for ch in suffix)
        return f"{letters} {num_txt} {suf_letters}"
    return f"{letters} {num_txt}"


def _convert_single_token_to_spoken(raw_tok: str) -> str:
    """Chuyển 1 token đơn lẻ sang chuỗi âm tiết đọc VieNeu-TTS."""
    lead_m = re.match(r"^([\"“‘'(]*)(.*?)([,.;:!?…\"”’)]*)$", raw_tok)
    core = lead_m.group(2) if lead_m else raw_tok
    trail = lead_m.group(3) if lead_m else ""
    if not core:
        return raw_tok

    low = core.casefold()
    if low in _VI_ABBREV_SINGLE:
        return _VI_ABBREV_SINGLE[low] + trail

    # Thử các quy tắc 1-token
    out = core
    out = _DEC_LITRE_RE.sub(lambda m: f"{decimal_to_vi(m.group(1))} lít", out)
    for pat, spoken in _BRAND_PHONETIC_RULES:
        out = pat.sub(spoken, out)
    out = _KMH_RE.sub("ki lô mét trên giờ", out)
    out = _MPH_RE.sub("dặm trên giờ", out)
    out = _USD_RE.sub("đô la Mỹ", out)
    out = _HP_RE.sub(lambda m: f"{m.group(1)} mã lực", out)
    out = _NM_RE.sub(lambda m: f"{m.group(1)} niu tơn mét", out)
    out = _TECH_CODE_RE.sub(_spell_tech_code, out)

    if out == core and re.fullmatch(r"\d{1,4}", core):
        out = int_to_vi(int(core))
    elif out == core and re.fullmatch(r"\d+[.,]\d+", core):
        out = decimal_to_vi(core)

    return out + trail


def _split_syllables_for_whisper(spoken_piece: str) -> list[str]:
    clean = re.sub(r"[-,.;:!?…\"“”'‘’()]+", " ", spoken_piece)
    return [tok for tok in clean.split() if tok]


def analyze_pronunciation(text: str) -> PronunciationResult:
    """Phân tích câu thoại thành `(display_tokens, spoken_text, token_map)` khớp 1-1 cho Whisper."""
    cleaned = strip_voice_noise(text)
    if not cleaned:
        return PronunciationResult(
            display_tokens=(),
            spoken_tokens=(),
            spoken_syllables=(),
            spoken_text="",
            token_map=(),
        )

    # Giữ vị trí ký tự của từng display token nguyên bản trên chuỗi `cleaned`
    matches = list(re.finditer(r"\S+", cleaned))
    disp_tokens = [m.group(0) for m in matches]
    char_spans = [(m.start(), m.end()) for m in matches]

    # Tìm mọi khớp cụm đa từ ưu tiên theo độ dài / thứ tự từ điển trên `cleaned`
    multi_rules: list[tuple[re.Pattern[str], Any]] = [
        (
            _ENGINE_LITRE_RE,
            lambda m: (
                f"{_LETTER_PHONETIC_VI.get(m.group(1).upper(), m.group(1))} "
                f"{int_to_vi(int(m.group(2)))}, {decimal_to_vi(m.group(3))} lít"
            ),
        ),
        *((pat, (lambda _m, s=sp: s)) for pat, sp in _BRAND_PHONETIC_RULES),
        (_HP_RE, lambda m: f"{decimal_to_vi(m.group(1))} mã lực"),
        (_NM_RE, lambda m: f"{decimal_to_vi(m.group(1))} niu tơn mét"),
    ]

    # Đánh dấu các vùng khớp không chồng lấn trên `cleaned`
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

    # Ánh xạ mỗi token hiển thị (hoặc nhóm token nằm trong cùng cụm đa từ) sang âm tiết đọc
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

            # Bảo toàn dấu câu cuối cụm nếu có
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

        sp = _convert_single_token_to_spoken(disp_tokens[tok_idx])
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


def normalize_tts_text(text: str) -> str:
    """Trả về chuỗi lời đọc chuẩn hóa cho VieNeu-TTS."""
    return analyze_pronunciation(text).spoken_text
