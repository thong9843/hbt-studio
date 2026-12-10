"""Chuẩn hóa phiên âm tiếng Việt cho luồng đọc VieNeu-TTS (giữ nguyên chữ Karaoke)."""

from __future__ import annotations

import re

from hbt.postv.voice_normalize import normalize_postv_voice, strip_voice_noise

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

_BRAND_PHONETIC_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])twin[- ]turbo(?![A-Za-z0-9À-ỹ])", re.I), "tuốc bô kép"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])liberty\s+walk(?![A-Za-z0-9À-ỹ])", re.I), "li bơ ti guốc"),
    (
        re.compile(r"(?<![A-Za-z0-9À-ỹ])la\s+voiture\s+noire(?![A-Za-z0-9À-ỹ])", re.I),
        "la voa tua noa",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9À-ỹ])top\s+speed\s+key(?![A-Za-z0-9À-ỹ])", re.I),
        "tóp xơ pít ki",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9À-ỹ])aston\s+martin(?![A-Za-z0-9À-ỹ])", re.I),
        "át tơn mác tin",
    ),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])volkswagen(?![A-Za-z0-9À-ỹ])", re.I), "vôn xơ va ghen"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])n[üu]rburgring(?![A-Za-z0-9À-ỹ])", re.I), "nua bớc rinh"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])koenigsegg(?![A-Za-z0-9À-ỹ])", re.I), "cơ ních zếch"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])lamborghini(?![A-Za-z0-9À-ỹ])", re.I), "lam bo gi ni"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])tourbillon(?![A-Za-z0-9À-ỹ])", re.I), "tua bi ông"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])hypercar(?![A-Za-z0-9À-ỹ])", re.I), "hai pơ ca"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])supercar(?![A-Za-z0-9À-ỹ])", re.I), "siêu xe"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])gt-?r(?![A-Za-z0-9À-ỹ])", re.I), "gờ tê e rờ"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])w-?16(?![A-Za-z0-9À-ỹ])", re.I), "vê kép mười sáu"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])mistral(?![A-Za-z0-9À-ỹ])", re.I), "mít tờ ran"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])chiron(?![A-Za-z0-9À-ỹ])", re.I), "si rông"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])veyron(?![A-Za-z0-9À-ỹ])", re.I), "vây rông"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])bugatti(?![A-Za-z0-9À-ỹ])", re.I), "bu ga ti"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])rimac(?![A-Za-z0-9À-ỹ])", re.I), "ri mắc"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])motorex(?![A-Za-z0-9À-ỹ])", re.I), "mô tô rếch"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])nissan(?![A-Za-z0-9À-ỹ])", re.I), "nít san"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])skyline(?![A-Za-z0-9À-ỹ])", re.I), "xì cai lai"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])scandal(?![A-Za-z0-9À-ỹ])", re.I), "xì ken đồ"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])ferrari(?![A-Za-z0-9À-ỹ])", re.I), "phe ra ri"),
    (re.compile(r"(?<![A-Za-z0-9À-ỹ])maranello(?![A-Za-z0-9À-ỹ])", re.I), "ma ra ne lô"),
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
_PLACEHOLDER_RE = re.compile(r"VTKPH(\d+)VTK", re.I)


def _int_to_vi(n: int) -> str:
    if n < 0:
        return f"âm {_int_to_vi(-n)}"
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
        return f"{head} {_int_to_vi(rem)}"
    return str(n)


def _decimal_to_vi(raw: str) -> str:
    clean = raw.strip().replace(",", ".")
    if "." not in clean:
        return _int_to_vi(int(clean)) if clean.isdigit() else raw
    left_s, right_s = clean.split(".", 1)
    left_txt = _int_to_vi(int(left_s)) if left_s.isdigit() else left_s
    if len(right_s) == 1 and right_s.isdigit():
        right_txt = _DIGITS_VI[int(right_s)]
    elif right_s.isdigit() and len(right_s) <= 2:
        right_txt = _int_to_vi(int(right_s))
    else:
        right_txt = " ".join(_DIGITS_VI[int(ch)] if ch.isdigit() else ch for ch in right_s)
    return f"{left_txt} chấm {right_txt}"


def normalize_viralls_tts_text(text: str) -> str:
    """Chuyển từ khóa xe/kỹ thuật/viết tắt thành phiên âm chuẩn cho VieNeu-TTS."""
    cleaned = strip_voice_noise(text or "")
    if not cleaned:
        return ""

    slots: list[str] = []

    def _hold(phonetic: str) -> str:
        idx = len(slots)
        slots.append(phonetic)
        return f"VTKPH{idx}VTK"

    masked = cleaned
    # 1. Cụm động cơ + dung tích (vd: V6 3.8L -> vê sáu, ba chấm tám lít)
    masked = _ENGINE_LITRE_RE.sub(
        lambda m: _hold(
            f"{_LETTER_PHONETIC_VI.get(m.group(1).upper(), m.group(1))} "
            f"{_int_to_vi(int(m.group(2)))}, {_decimal_to_vi(m.group(3))} lít"
        ),
        masked,
    )
    masked = _DEC_LITRE_RE.sub(lambda m: _hold(f"{_decimal_to_vi(m.group(1))} lít"), masked)

    # 2. Từ điển thương hiệu / thuật ngữ xe & kỹ thuật
    for pattern, spoken in _BRAND_PHONETIC_RULES:
        masked = pattern.sub(lambda _m, s=spoken: _hold(s), masked)

    # 3. Đơn vị & tiền tệ (giữ nguyên số trước km/h, mph, HP, Nm để Tầng 1 TTS đọc tự nhiên)
    masked = _KMH_RE.sub(lambda _m: _hold("ki lô mét trên giờ"), masked)
    masked = _MPH_RE.sub(lambda _m: _hold("dặm trên giờ"), masked)
    masked = _USD_RE.sub(lambda _m: _hold("đô la Mỹ"), masked)
    masked = _HP_RE.sub(lambda m: f"{m.group(1)} {_hold('mã lực')}", masked)
    masked = _NM_RE.sub(lambda m: f"{m.group(1)} {_hold('niu tơn mét')}", masked)

    # 4. Mã chữ + số kiểu R35, R34, RB26, RB26DETT, VR38, F1, S15, GT3 (đọc 'R' -> 'e rờ')
    def _spell_tech_code(m: re.Match[str]) -> str:
        letters = " ".join(_LETTER_PHONETIC_VI.get(ch, ch) for ch in m.group(1))
        num_txt = _int_to_vi(int(m.group(2)))
        suffix = m.group(3) or ""
        if suffix:
            suf_letters = " ".join(_LETTER_PHONETIC_VI.get(ch, ch) for ch in suffix)
            return _hold(f"{letters} {num_txt} {suf_letters}")
        return _hold(f"{letters} {num_txt}")

    masked = _TECH_CODE_RE.sub(_spell_tech_code, masked)

    # Chạy Tầng 1 PostV voice normalize khi toàn bộ token nhạy cảm đã được bọc an toàn
    post_norm = normalize_postv_voice(masked).strip()

    def _restore(m: re.Match[str]) -> str:
        idx = int(m.group(1))
        return slots[idx] if 0 <= idx < len(slots) else m.group(0)

    restored = _PLACEHOLDER_RE.sub(_restore, post_norm)
    restored = re.sub(r"\s+([,.;:!?])", r"\1", restored)
    return " ".join(restored.split()).strip()
