"""Unit tests offline cho Q3B Chatting: bìa split_contrast, prompt đời thực & TTS teen-code."""

from __future__ import annotations

import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from hbt.chatting.llm import sanitize_chat_raw
from hbt.chatting.models import Character, ChatDoc, Message
from hbt.chatting.packaging import (
    DEFAULT_CHATTING_THUMBNAIL_PRESET,
    build_chatting_publish_kit,
    refine_chatting_thumbnail_hook,
)
from hbt.chatting.prompt import SYSTEM_PROMPT
from hbt.chatting.store import save_chat, save_source
from hbt.chatting.voice import (
    CHAT_TTS_CACHE_VERSION,
    prepare_chat_tts_text,
    synthesize_chat_voices,
    text_hash,
)
from hbt.main import create_app


def _make_doc(*, preset: str | None = None, title: str = "Miếu hoang chết máy") -> ChatDoc:
    kwargs: dict = {
        "title": title,
        "platform": "messenger",
        "characters": [
            Character(id="me", name="Trang", side="right", gender="female"),
            Character(id="linh", name="Linh", side="left", gender="female"),
        ],
        "messages": [
            Message(
                from_="linh",
                text="Ủa mng ơi 2h sáng nyc nhắn đòi 4.500k thật hả?",
                beat_role="setup",
            ),
            Message(from_="me", text="Thôi đi b ơi, cx đc đó nhma cẩn thận nha", beat_role="build"),
            Message(from_="linh", text="Ngta bảo mai ck lại luôn nè", beat_role="build"),
            Message(from_="linh", text="Ko biết có nên rep ib ko nữa", beat_role="build"),
            Message(
                from_="me",
                text="Đòi lại ngay đi, đừng tin lời người yêu cũ!",
                beat_role="twist",
                intensity=5,
                sticker="soc",
            ),
            Message(
                from_="linh",
                text="Sáng nay ổng chạy chiếc CR-V qua tận nhà",
                beat_role="turn",
                intensity=4,
            ),
            Message(from_="me", text="Rồi sao nữa, kể lẹ đi bà!", beat_role="build"),
            Message(
                from_="linh",
                text="Đem trả đủ tiền kèm hộp trà sữa luôn haha",
                beat_role="punchline",
                intensity=5,
            ),
        ],
    }
    if preset is not None:
        kwargs["thumbnail_preset"] = preset
    return ChatDoc(**kwargs)


def test_default_thumbnail_preset_split_contrast_and_legacy_compat(
    tmp_path: Path, monkeypatch
) -> None:
    doc = _make_doc()
    assert DEFAULT_CHATTING_THUMBNAIL_PRESET == "split_contrast"
    assert doc.thumbnail_preset == "split_contrast"

    # Legacy chat.json đặt rõ editorial_hook vẫn đọc đúng giá trị cũ
    legacy_payload = doc.model_dump(by_alias=True)
    legacy_payload["thumbnail_preset"] = "editorial_hook"
    legacy_doc = ChatDoc.model_validate(legacy_payload)
    assert legacy_doc.thumbnail_preset == "editorial_hook"

    # Hook 4-6 từ, bỏ clickbait rẻ tiền và giữ độ tò mò
    hook_short = refine_chatting_thumbnail_hook(_make_doc(title="Chết máy"), "Chết máy")
    assert 4 <= len(hook_short.split()) <= 6
    hook_cb = refine_chatting_thumbnail_hook(doc, "Cực sốc chấn động không thể tin nổi")
    assert "cực sốc" not in hook_cb.lower()
    assert 4 <= len(hook_cb.split()) <= 6
    kit = build_chatting_publish_kit(doc, use_llm=False)
    assert 4 <= len(kit.thumbnail_hook.split()) <= 6

    # API thumbnail-pro mặc định trả split_contrast và đổi qua lại cả 3 preset được
    ws = tmp_path / "workspace"
    monkeypatch.setenv("WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("CHATTING_FAKE_LLM", "1")
    app = create_app()
    client = TestClient(app)
    slug = "chat-q3b-api"
    save_chat(ws, slug, doc)
    save_source(ws, slug, {"title": doc.title, "body": "Câu chuyện test Q3B"})

    r_get = client.get(f"/api/chatting/{slug}/thumbnail-pro")
    assert r_get.status_code == 200
    assert r_get.json()["preset"] == "split_contrast"
    assert set(r_get.json()["presets"]) == {"editorial_hook", "red_spotlight", "split_contrast"}

    for preset in ("split_contrast", "editorial_hook", "red_spotlight"):
        r_post = client.post(
            f"/api/chatting/{slug}/thumbnail-pro",
            json={"preset": preset},
        )
        assert r_post.status_code == 200
        assert r_post.json()["preset"] == preset


def test_prompt_enforces_short_bubbles_and_natural_double_texting() -> None:
    assert "Bạn là biên kịch video ngắn tiếng Việt" in SYSTEM_PROMPT
    assert "me" in SYSTEM_PROMPT
    assert "emotion_cue" in SYSTEM_PROMPT
    assert "5–14 từ" in SYSTEM_PROMPT
    assert "double-texting" in SYSTEM_PROMPT.lower()
    assert "CẤM TUYỆT ĐỐI" in SYSTEM_PROMPT

    # sanitize_chat_raw giữ nguyên double-texting & beat_role hợp lệ
    raw = {
        "title": "Hỏi dồn lúc nửa đêm",
        "characters": [
            {"id": "me", "name": "Tôi", "side": "right", "gender": "male"},
            {"id": "a", "name": "Nam", "side": "left", "gender": "male"},
        ],
        "messages": [
            {"from": "a", "text": "Ông còn thức không?", "beat_role": "setup", "intensity": 2},
            {"from": "a", "text": "Trả lời lẹ đi!", "beat_role": "setup", "intensity": 2},
            {"from": "me", "text": "Gì vậy ông?", "beat_role": "build", "intensity": 2},
            {"from": "a", "text": "Xe ông bị kéo rồi!", "beat_role": "twist", "intensity": 5},
            {"from": "a", "text": "Thật luôn đó!", "beat_role": "turn", "intensity": 4},
            {"from": "me", "text": "Ủa đùa hả trời?", "beat_role": "build", "intensity": 3},
            {
                "from": "a",
                "text": "Đùa thôi sinh nhật vui vẻ!",
                "beat_role": "punchline",
                "intensity": 5,
            },
            {"from": "me", "text": "Làm đứng tim luôn á!", "beat_role": "outro", "intensity": 3},
        ],
    }
    clean = sanitize_chat_raw(raw)
    assert clean["messages"][0]["from"] == clean["messages"][1]["from"] == "a"
    assert clean["messages"][3]["beat_role"] == "twist"
    assert clean["messages"][6]["beat_role"] == "punchline"


@pytest.mark.parametrize(
    ("raw", "expected_sub"),
    [
        ("mng ơi", "mọi người"),
        ("mn nghe nè", "mọi người"),
        ("cx vui", "cũng vui"),
        ("ngta nói", "người ta nói"),
        ("nta bảo", "người ta bảo"),
        ("đc rồi", "được rồi"),
        ("dc thôi", "được thôi"),
        ("ko sao", "không sao"),
        ("k biết", "không biết"),
        ("kh ổn", "không ổn"),
        ("bận cv", "công việc"),
        ("gặp ny", "người yêu"),
        ("nyc nhắn", "người yêu cũ"),
        ("ib liền", "nhắn riêng"),
        ("rep nhanh", "trả lời nhanh"),
        ("trl gấp", "trả lời gấp"),
        ("mất đt", "điện thoại"),
        ("cho sđt", "số điện thoại"),
        ("ck rồi", "chuyển khoản rồi"),
        ("làm ntn", "như thế nào"),
        ("đi vs tôi", "với tôi"),
        ("nhma lạ lắm", "nhưng mà lạ lắm"),
        ("sợ vkl", "quá trời"),
        ("2h sáng", "hai giờ sáng"),
        ("4.500", "bốn nghìn năm trăm"),
        ("4.500k", "bốn nghìn năm trăm nghìn"),
        ("sa mạc Nevada", "nê va đa"),
        ("xe Honda CR-V", "xê rờ vê"),
        ("chiếc Camry", "cam ri"),
    ],
)
def test_prepare_chat_tts_text_expands_teencode_time_and_shared_pronunciation(
    raw: str, expected_sub: str
) -> None:
    out = prepare_chat_tts_text(raw).lower()
    assert expected_sub in out


def test_prepare_chat_tts_text_no_substring_corruption_and_display_intact(tmp_path: Path) -> None:
    # Không biến đổi chữ con trong từ thường (report, karaoke, koko, cvm)
    clean_words = prepare_chat_tts_text("report karaoke koko cvm").lower()
    assert "report" in clean_words
    assert "karaoke" in clean_words
    assert "koko" in clean_words
    assert "cvm" in clean_words
    assert "trả lời" not in clean_words
    assert "công việc" not in clean_words

    # display_text giữ nguyên 100% văn bản gốc, synthesize_chat_voices gửi bản đã bung
    doc = _make_doc()
    assert doc.messages[0].display_text == "Ủa mng ơi 2h sáng nyc nhắn đòi 4.500k thật hả?"
    assert doc.messages[1].display_text == "Thôi đi b ơi, cx đc đó nhma cẩn thận nha"

    seen: list[str] = []

    class _FakeVoice:
        def status(self):
            return SimpleNamespace(ok=True, note="mock")

        def synthesize_many(self, items) -> None:
            for it in items:
                seen.append(it.text)
                it.out.parent.mkdir(parents=True, exist_ok=True)
                with wave.open(str(it.out), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(24000)
                    wf.writeframes(b"\x00\x00" * 2400)

    ws = tmp_path / "ws"
    synthesize_chat_voices(ws, "chat-q3b-tts", doc, _FakeVoice())
    joined = " | ".join(seen).lower()
    assert "mọi người" in joined
    assert "hai giờ sáng" in joined
    assert "người yêu cũ" in joined
    assert "bốn nghìn năm trăm nghìn" in joined
    assert "xê rờ vê" in joined
    assert "bạn ơi" in joined
    assert "nhưng mà" in joined
    assert CHAT_TTS_CACHE_VERSION == "chat_tts_v2"
    assert text_hash("Trúc Ly", "abc") != text_hash("Mai Anh", "abc")
