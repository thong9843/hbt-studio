"""Unit tests cho chuẩn hóa chữ viết tắt / teen-code tiếng Việt (PostV VieNeu-TTS)."""

from __future__ import annotations

import unicodedata
from unittest.mock import MagicMock

import pytest

from hbt.jobs import Job
from hbt.postv import auto as auto_mod
from hbt.postv.auto_script import build_auto_script, clean_voice_text
from hbt.postv.models import PostvComment, PostvProject, PostvSegment
from hbt.postv.voice import FAKE_VOICES, build_plan
from hbt.postv.voice_normalize import has_vietnamese_abbreviations, normalize_postv_voice
from hbt.shared.llm import GeminiClientError


def test_normalize_real_slang_sentence_and_keep_card_text():
    raw = "t bảo m rồi mng k nghe đâu"
    assert normalize_postv_voice(raw) == "tao bảo mày rồi mọi người không nghe đâu"
    assert clean_voice_text(raw) == "tao bảo mày rồi mọi người không nghe đâu"

    project = PostvProject(slug="slang-post", title="Slang Post")
    project.post.text = raw
    project.comments = [
        PostvComment(id="c1", text="t cx thấy v, mng k chịu đọc trc j hết", likes=40),
    ]
    built = build_auto_script(project, style_id="ke-chuyen", comments_count=1, seed=1)

    # Giữ nguyên chữ gốc trên thẻ bài
    assert built.post.text == raw
    assert built.comments[0].text == "t cx thấy v, mng k chịu đọc trc j hết"
    # Bung chuẩn trong trường voice
    post_seg = next(s for s in built.segments if s.role == "post" and s.speaker == "post")
    cmt_seg = next(s for s in built.segments if s.role == "comment" and s.speaker == "c1")
    assert post_seg.voice == "tao bảo mày rồi mọi người không nghe đâu"
    assert "tao cũng thấy" in cmt_seg.voice
    assert "mọi người không chịu đọc trước gì hết" in cmt_seg.voice


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("mng ơi mn đi chưa", "mọi người ơi mọi người đi chưa"),
        ("k ko kh khg hk khum biết", "không không không không không không biết"),
        ("dc rồi đc luôn", "được rồi được luôn"),
        ("t đi vs m trc cx ổn", "tao đi với mày trước cũng ổn"),
        ("j vậy ngta nói nhma nma thôi", "gì vậy người ta nói nhưng mà nhưng mà thôi"),
        ("ny ck vk hỏi ntn tks ths", "người yêu chồng vợ hỏi như thế nào cảm ơn cảm ơn"),
        ("đag đg bth mà", "đang đang bình thường mà"),
    ],
)
def test_normalize_unambiguous_abbreviations_table(raw: str, expected: str):
    assert normalize_postv_voice(raw) == expected


def test_normalize_contextual_r_and_foreign_guards():
    assert normalize_postv_voice("xong r.") == "xong rồi."
    assert normalize_postv_voice("t làm đc r, m khỏi lo") == "tao làm được rồi, mày khỏi lo"
    assert normalize_postv_voice("biết r nhé") == "biết rồi nhé"
    assert normalize_postv_voice("ăn r đi ngủ") == "ăn rồi đi ngủ"
    assert normalize_postv_voice("XONG R!") == "XONG RỒI!"

    # Không đụng từ ngoại lai / thuật ngữ / ký hiệu
    assert normalize_postv_voice("học ngôn ngữ R") == "học ngôn ngữ R"
    assert normalize_postv_voice("nghe nhạc R&B và xem phim R-rated") == (
        "nghe nhạc R&B và xem phim R-rated"
    )
    assert normalize_postv_voice("R.I.P huyền thoại") == "R.I.P huyền thoại"
    assert normalize_postv_voice("cho bán kính r = 5") == "cho bán kính r = 5"
    assert normalize_postv_voice("r sao nữa") == "r sao nữa"


def test_normalize_boundary_and_unit_traps_preserved():
    trap = "mua hết 50k, cao 1m7, đi lúc 10m, hẹn t2 đến t7, 27.6K likes, @t_m_k"
    assert normalize_postv_voice(trap) == trap

    extra_traps = (
        "cách 50 m ở T.P và TP.HCM, mua 100k, nặng 10t, nghe K-pop, "
        "#mng https://example.com/k/m/t don't say I'm fine, vitamin K, size M"
    )
    assert normalize_postv_voice(extra_traps) == extra_traps


def test_normalize_unicode_vietnamese_word_boundaries_nfc_and_nfd():
    nfc_text = "không được trước mình tôi mày rồi bình thường"
    nfd_text = unicodedata.normalize("NFD", nfc_text)
    assert normalize_postv_voice(nfc_text) == nfc_text
    assert normalize_postv_voice(nfd_text) == nfc_text


def test_normalize_punctuation_and_sentence_capitalization():
    assert (
        normalize_postv_voice("K biết mng nghĩ sao, t với m đều bth.")
        == "Không biết mọi người nghĩ sao, tao với mày đều bình thường."
    )
    assert (
        normalize_postv_voice("m đi k? (mng) chờ m, còn t.")
        == "mày đi không? (mọi người) chờ mày, còn tao."
    )
    assert normalize_postv_voice("MNG ơi, K được đâu!") == "MỌI NGƯỜI ơi, Không được đâu!"


def test_normalize_is_idempotent():
    samples = [
        "t bảo m rồi mng k nghe đâu",
        "K biết mng nghĩ sao, t với m đều bth.",
        "mua hết 50k, cao 1m7, đi lúc 10m, hẹn t2 đến t7, 27.6K likes, @t_m_k",
        "xong r, về thui nhé",
    ]
    for s in samples:
        once = normalize_postv_voice(s)
        twice = normalize_postv_voice(once)
        assert once == twice


def test_layer2_llm_contextual_expansion_and_layer1_safety_net(monkeypatch):
    calls: list[dict] = []

    def fake_gen(sys_p, user_p, **kwargs):
        calls.append({"sys": sys_p, "user": user_p, **kwargs})
        # Giả lập LLM bung ngữ cảnh m->mẹ, e->em, a->anh, c->chị nhưng vẫn lọt "mng" và "k"
        return (
            {
                "segments": [
                    {"index": 0, "voice": "mẹ ơi con về r, mng k cần đợi"},
                    {"index": 1, "voice": "em hỏi anh xem chị về chưa nha"},
                ]
            },
            {"model": "gemini-3.1-flash-lite"},
        )

    monkeypatch.setattr(auto_mod, "generate_structured_json", fake_gen)

    out = auto_mod.normalize_segments_voice_with_llm(
        ["m ơi con về r, mng k cần đợi 😂", "e hỏi a xem c về chưa nha"],
        use_llm=True,
    )
    assert len(calls) == 1
    assert calls[0]["model"] == "gemini-3.1-flash-lite"
    assert "không đổi chữ trên thẻ bài gốc" in calls[0]["sys"].lower()
    assert out[0] == "mẹ ơi con về rồi, mọi người không cần đợi"
    assert out[1] == "em hỏi anh xem chị về chưa nha"


def test_layer2_llm_offline_fallback_and_skip_when_clean(monkeypatch):
    def raise_offline(*args, **kwargs):
        raise GeminiClientError("offline", status_code=401, reason="invalid_or_missing_api_key")

    monkeypatch.setattr(auto_mod, "generate_structured_json", raise_offline)

    out = auto_mod.normalize_segments_voice_with_llm(
        ["t bảo m rồi mng k nghe đâu", "mua hết 50k ở TP.HCM"],
        use_llm=True,
    )
    assert out == ["tao bảo mày rồi mọi người không nghe đâu", "mua hết 50k ở TP.HCM"]

    # Không gọi LLM nếu văn bản không có viết tắt (chỉ chứa bẫy 50k/TP.HCM)
    called = []
    monkeypatch.setattr(
        auto_mod,
        "generate_structured_json",
        lambda *a, **k: called.append(1),
    )
    assert has_vietnamese_abbreviations("mua hết 50k, cao 1m7, @t_m_k, TP.HCM") is False
    out_clean = auto_mod.normalize_segments_voice_with_llm(
        ["mua hết 50k, cao 1m7, @t_m_k, TP.HCM"],
        use_llm=True,
    )
    assert out_clean == ["mua hết 50k, cao 1m7, @t_m_k, TP.HCM"]
    assert called == []


def test_step_script_keeps_card_text_and_normalizes_voice(monkeypatch):
    proj = PostvProject(version=1, kind="postv", slug="step-norm", title="Step Norm")
    raw_post = "t bảo m rồi mng k nghe đâu 😂"
    raw_cmt = "K biết mng nghĩ sao, t với m đều bth."
    proj.post.text = raw_post
    proj.comments = [
        PostvComment(
            id="c1",
            handle="u1",
            text=raw_cmt,
            picked=True,
            lead_in="mng xem bạn này nói j nè:",
        )
    ]

    jm = MagicMock()
    jm.storage.load_any.return_value = proj
    jm.voice = None
    jm.library_dir = None

    monkeypatch.setattr(
        auto_mod,
        "generate_structured_json",
        lambda *a, **k: (
            {
                "segments": [
                    {"index": 0, "voice": "tôi bảo mày rồi mọi người không nghe đâu"},
                    {"index": 1, "voice": "mọi người xem bạn này nói gì nè:"},
                    {"index": 2, "voice": "Không biết mọi người nghĩ sao, tôi với mày đều bth."},
                ]
            },
            {"model": "gemini-3.1-flash-lite"},
        ),
    )

    job = Job("j-norm", "step-norm", False, 60, True, False, kind="postv_quick")
    auto_mod._step_script(
        jm,
        job,
        {"use_ai_voice": True, "music": "none", "background": "manual"},
        MagicMock(),
    )

    # Thẻ bài gốc không bao giờ bị sửa
    assert proj.post.text == raw_post
    assert proj.comments[0].text == raw_cmt
    # Voice được bung trọn vẹn (cả ngữ cảnh LLM lẫn chốt chặn Tầng 1 `bth` -> `bình thường`)
    assert [s.voice for s in proj.segments] == [
        "tôi bảo mày rồi mọi người không nghe đâu",
        "mọi người xem bạn này nói gì nè:",
        "Không biết mọi người nghĩ sao, tôi với mày đều bình thường.",
    ]


def test_build_plan_normalizes_manual_segments_without_mutating_project():
    proj = PostvProject(slug="manual-norm", title="Manual Norm")
    proj.post.text = "t bảo m rồi mng k nghe đâu"
    proj.segments = [
        PostvSegment(role="post", card="post", voice="t bảo m rồi mng k nghe đâu", speaker="post"),
        PostvSegment(
            role="comment",
            card="comment",
            voice="mua hết 50k, cao 1m7, hẹn t2 đến t7",
            speaker="narrator",
        ),
    ]
    plan, _ = build_plan(proj, FAKE_VOICES)
    assert plan[0].text == "tao bảo mày rồi mọi người không nghe đâu"
    assert plan[1].text == "mua hết 50k, cao 1m7, hẹn t2 đến t7"
    # Không làm đổi dữ liệu project.segments gốc khi build_plan
    assert proj.segments[0].voice == "t bảo m rồi mng k nghe đâu"
