"""Kiểm thử `shared/tts_pronunciation.py`: bảng phát âm VieNeu & ánh xạ token_map 1-1."""

from __future__ import annotations

import pytest

from hbt.shared.tts_pronunciation import analyze_pronunciation, normalize_tts_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Lamborghini", "lam bô ghi ni"),
        ("Ferrari", "phê ra-ri"),
        ("Bugatti", "bu ga ti"),
        ("Koenigsegg", "cơ ních zếch"),
        ("Miswak", "mít goắc"),
        ("Ferruccio", "phê ru chi ô"),
        ("Enzo", "en zô"),
        ("Maranello", "ma ra ne lô"),
        ("Liberty Walk", "li bơ ti guốc"),
        ("250 GT", "hai trăm năm mươi gờ tê"),
        ("W16", "vê kép mười sáu"),
        ("Chiron", "si rông"),
        ("Veyron", "vây rông"),
    ],
)
def test_verified_brand_pronunciations(raw: str, expected: str) -> None:
    assert normalize_tts_text(raw) == expected


def test_analyze_pronunciation_keeps_1_to_1_monotonic_token_map() -> None:
    sentence = "Chiếc Ferrari 250 GT và Bugatti Chiron chạy 400 km/h cùng Liberty Walk!"
    res = analyze_pronunciation(sentence)
    assert len(res.display_tokens) == len(res.token_map)
    assert "Ferrari" in res.display_tokens
    assert "250" in res.display_tokens
    assert "GT" in res.display_tokens
    assert "Lamborghini" not in res.spoken_text

    prev_hi = 0
    for lo, hi in res.token_map:
        assert lo < hi
        assert lo >= prev_hi
        assert hi <= len(res.spoken_syllables)
        prev_hi = hi
    assert prev_hi == len(res.spoken_syllables)

    sc_res = analyze_pronunciation("Ferrari Styling Center")
    assert sc_res.display_tokens[0] == "Ferrari"
    assert sc_res.spoken_syllables[:3] == ("phê", "ra", "ri")
    assert sc_res.token_map[0] == (0, 3)
