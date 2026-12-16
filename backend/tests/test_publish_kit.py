"""Kiểm thử module dùng chung Publish Kit Pro (`backend/hbt/shared/publish_kit.py`)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from hbt.shared.publish_kit import (
    PUBLISH_KIT_MODEL,
    PublishKit,
    build_publish_kit,
    format_publish_txt,
    write_publish_kit,
)


def test_offline_publish_kit_constraints_and_clean_style() -> None:
    kit = build_publish_kit(
        "Vì sao Đấu trường La Mã SỐC vẫn đứng vững sau 2000 năm?",
        [
            "Đấu trường La Mã được xây bằng bê tông tro núi lửa có khả năng tự hàn gắn vết nứt.",
            "Hệ thống cổng vòm giúp phân tán trọng lực đồng đều suốt gần hai thiên niên kỷ.",
        ],
        topic="history",
        series="Vì Sao Lịch Sử",
        use_llm=False,
    )
    assert kit.source == "offline_fallback"
    assert kit.model is None
    assert len(kit.titles) == 3
    assert len({t.lower() for t in kit.titles}) == 3
    for t in kit.titles:
        assert len(t) <= 65
        assert "SỐC" not in t.upper()
        assert "KHÔNG THỂ TIN NỔI" not in t.upper()

    assert len(kit.description) >= 30
    assert "Theo dõi" in kit.description
    assert 5 <= len(kit.hashtags) <= 8
    assert all(tag.startswith("#") for tag in kit.hashtags)
    assert len(kit.pinned_comment) >= 15
    hook_words = kit.thumbnail_hook.split()
    assert 4 <= len(hook_words) <= 6


def test_gemini_publish_kit_uses_3_1_flash_lite_and_sanitizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_requests: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_requests.append(req)
        payload = {
            "titles": [
                (
                    "SỐC: Bí mật bê tông tự phục hồi của người La Mã cổ đại "
                    "cực dài vượt ngưỡng 65 ký tự"
                ),
                "Vì sao bê tông La Mã bền hơn hiện đại?",
                "BÍ MẬT ĐẤU TRƯỜNG LA MÃ - KHÔNG THỂ TIN NỔI!!!",
            ],
            "description": (
                "SỐC: Người La Mã pha tro núi lửa vào vữa giúp vết nứt tự lấp đầy "
                "khi gặp nước biển. "
                "Theo dõi Hay Biết Tuốt để khám phá thêm các bí ẩn kiến trúc cổ đại."
            ),
            "hashtags": ["#lichsu", "#lama", "#kientruc", "#khoahoc", "#haybiettuot", "#lama"],
            "pinned_comment": "Bạn ấn tượng nhất với kỹ thuật xây dựng cổ đại nào?",
            "thumbnail_hook": "Bê tông tự chữa lành cực hay",
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
        )

    kit = build_publish_kit(
        "Vì sao Đấu trường La Mã bền vững?",
        ["Bê tông tro núi lửa tự hàn gắn vết nứt theo thời gian."],
        topic="history",
        use_llm=True,
        api_key="AIzaSyTestPublishKitKey1234567890123",
        timeout=10.0,
        transport=httpx.MockTransport(handler),
    )

    assert len(captured_requests) == 1
    assert f"/{PUBLISH_KIT_MODEL}:generateContent" in str(captured_requests[0].url)
    assert kit.source == "gemini"
    assert kit.model == PUBLISH_KIT_MODEL
    assert len(kit.titles) == 3
    for t in kit.titles:
        assert len(t) <= 65
        assert "SỐC" not in t.upper()
        assert "KHÔNG THỂ TIN NỔI" not in t.upper()
    assert 5 <= len(kit.hashtags) <= 8
    assert len(kit.hashtags) == len(set(kit.hashtags))
    assert 4 <= len(kit.thumbnail_hook.split()) <= 6


def test_publish_kit_offline_fallback_on_timeout_and_write_files(tmp_path: Path) -> None:
    def timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    kit = build_publish_kit(
        "Vì sao bầu trời có màu xanh?",
        ["Ánh sáng xanh lam bị tán xạ mạnh hơn trong khí quyển Trái Đất."],
        topic="science",
        use_llm=True,
        api_key="AIzaSyTestPublishKitKey1234567890123",
        timeout=10.0,
        transport=httpx.MockTransport(timeout_handler),
    )
    assert kit.source == "offline_fallback"
    assert len(kit.titles) == 3

    txt_path, json_path = write_publish_kit(
        tmp_path,
        kit,
        title="Vì sao bầu trời có màu xanh?",
        series="Vì Sao Khoa Học",
        music_credit="chill-hop.mp3",
    )
    assert txt_path.is_file()
    assert json_path.is_file()

    txt = txt_path.read_text(encoding="utf-8")
    # Giữ tương thích ngược 100% với Asset Hub / media_index.py
    assert "[TikTok]" in txt
    assert "[YouTube Shorts]" in txt
    assert "Title: " in txt
    assert "Description: " in txt
    # Đủ các khối Publish Kit Pro
    assert "[Tiêu đề A/B/C High-CTR]" in txt
    assert "A: " in txt and "B: " in txt and "C: " in txt
    assert "[Mô tả SEO]" in txt
    assert "[Hashtag]" in txt
    assert "[Bình luận ghim]" in txt
    assert "[Thumbnail Hook]" in txt

    reloaded = PublishKit.from_dict(json.loads(json_path.read_text(encoding="utf-8")))
    assert reloaded.titles == kit.titles
    assert reloaded.thumbnail_hook == kit.thumbnail_hook
    core_txt = format_publish_txt(reloaded, title="x", series="s")
    assert core_txt
    assert "[Nguồn & Bản quyền]" not in core_txt


def test_publish_kit_source_attribution_and_viralls_references(tmp_path: Path) -> None:
    kit = build_publish_kit(
        "Bí mật đằng sau cây gỗ lạ",
        ["Họ nhai những que cây Miswak giúp làm sạch răng tự nhiên."],
        topic="fun",
        engine="viralls",
        source_credit="Credit: @BảnTinMeoMeo",
        source_url="https://www.youtube.com/watch?v=haMsryafUBQ",
        source_title="Anh Chàng Này Đang Làm Gì Với Cái Cây",
        source_platform="youtube",
        references=["Tài liệu Miswak nha khoa"],
        use_llm=False,
    )
    assert len(kit.titles) == 3
    assert len({t.lower() for t in kit.titles}) == 3
    assert kit.source_credit == "Credit: @BảnTinMeoMeo"
    assert kit.source_url == "https://www.youtube.com/watch?v=haMsryafUBQ"
    assert any("BảnTinMeoMeo" in r for r in kit.references)

    txt_path, json_path = write_publish_kit(tmp_path / "v", kit, title="Bí mật cây gỗ")
    txt = txt_path.read_text(encoding="utf-8")
    assert "[Nguồn & Bản quyền]" in txt
    assert "Credit: @BảnTinMeoMeo" in txt
    assert "Credit: Credit:" not in txt
    assert "https://www.youtube.com/watch?v=haMsryafUBQ" in txt
    assert "References:" in txt
    reloaded = PublishKit.from_dict(json.loads(json_path.read_text(encoding="utf-8")))
    assert reloaded.source_url == kit.source_url
    assert reloaded.references == kit.references
