"""Kiểm thử toàn diện đợt Nâng cấp HBT Core (Nhiệm vụ 1 & Nhiệm vụ 2).

Bao gồm:
1. VieNeu-TTS tự động sinh giọng từng phân đoạn, tính mốc micro-giây chính xác và bắn SSE
   `{step: "voice", current, total, percent}`.
2. Nhạc nền BGM thông minh quét `library/music/` theo `topic` (`history / fun / science / mystery`)
   và nối dài bằng `acrossfade=d=2.0`.
3. Âm thanh hiệu ứng SFX quét `library/sfx/` (whoosh, pop) tự động chèn khi chuyển thẻ kem.
4. Kẹp chuẩn tài nguyên FFmpeg (`-threads 2`, `-filter_threads 2`, `-preset veryfast`, `-crf 22`,
   `-max_muxing_queue_size 512`) và giải phóng RAM Pillow (`.close()` + `gc.collect()`).
5. Chế độ V1 (Bán tự động / JSON Thủ công, 0 token, offline 100%) & Chế độ V2 (1-Click Prompt
   tích hợp Gemini 1.5 Flash API kèm cơ chế tự động fallback về V1 khi lỗi/hết quota).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from hbt.config import REPO_ROOT
from hbt.core.audio import (
    build_acrossfade_filter_graph,
    build_topic_bgm_playlist,
    resolve_sfx_file,
    scan_music_by_topic,
    scan_sfx_library,
)
from hbt.core.gemini_client import (
    AVAILABLE_GEMINI_MODELS,
    BACKEND_DIR,
    GEMINI_ENDPOINT,
    MODELS,
    SYSTEM_PROMPT,
    GeminiClientError,
    build_gemini_headers,
    build_gemini_payload,
    build_gemini_url,
    generate_script_from_prompt,
    is_valid_gemini_api_key,
    load_gemini_api_key,
    resolve_candidate_env_paths,
)
from hbt.core.gemini_client import (
    REPO_ROOT as GEMINI_REPO_ROOT,
)
from hbt.core.models import HbtCoreScript, HbtCoreSegment
from hbt.core.render import (
    FFMPEG_ENCODE_CLAMP,
    FFMPEG_RESOURCE_CLAMP,
    build_core_scene_layers_safe,
    render_hbt_core_auto,
)
from hbt.core.tts_pipeline import synthesize_script_segments
from hbt.core.voice import synthesize_core_segments
from tests.test_api import client  # noqa: F401


# ---------------------------------------------------------------------------
# 1. Kiểm thử VieNeu-TTS phân đoạn + mốc micro-giây + SSE {step: "voice", current, total, percent}
# ---------------------------------------------------------------------------
def test_vieneu_segment_voice_microseconds_and_sse(tmp_path: Path) -> None:
    segments = [
        HbtCoreSegment(
            order=1,
            text="Vì sao bầu trời lại có màu xanh vào ban ngày?",
            image="a.png",
            sfx="whoosh",
        ),
        HbtCoreSegment(
            order=2,
            text="Ánh sáng mặt trời bị tán xạ Rayleigh trong khí quyển.",
            image="b.png",
            sfx="pop",
        ),
        HbtCoreSegment(
            order=3,
            text="Bước sóng ngắn màu xanh lam tán xạ mạnh hơn màu đỏ.",
            image="c.png",
            sfx="whoosh",
        ),
    ]
    sse_events: list[dict[str, Any]] = []

    combined_wav, timings = synthesize_core_segments(
        segments,
        tmp_path,
        voice_provider=None,
        on_sse_event=lambda ev: sse_events.append(ev),
    )

    assert combined_wav.is_file()
    assert combined_wav.stat().st_size > 1000
    assert len(timings) == 3

    # Kiểm tra sự kiện SSE {step: "voice", current, total, percent}
    assert len(sse_events) == 3
    assert sse_events[0]["step"] == "voice"
    assert sse_events[0]["current"] == 1
    assert sse_events[0]["total"] == 3
    assert sse_events[0]["percent"] == 33

    assert sse_events[2]["step"] == "voice"
    assert sse_events[2]["current"] == 3
    assert sse_events[2]["total"] == 3
    assert sse_events[2]["percent"] == 100

    # Kiểm tra mốc micro-giây chính xác và liên tục (kèm đệm đầu 0.15s)
    from hbt.core.voice import LEAD_PAD_US

    assert timings[0].start_us == LEAD_PAD_US
    assert timings[0].duration_us > 1_000_000  # > 1 giây
    assert timings[0].end_us == timings[0].start_us + timings[0].duration_us
    assert timings[1].start_us > timings[0].end_us  # cách nhau khoảng nghỉ SEGMENT_GAP_US
    assert timings[2].start_us > timings[1].end_us


# ---------------------------------------------------------------------------
# 2. Kiểm thử BGM thông minh theo topic & acrossfade=d=2.0 + SFX từ library/sfx/
# ---------------------------------------------------------------------------
def test_smart_bgm_acrossfade_and_sfx_scanning() -> None:
    lib_dir = REPO_ROOT / "library"
    for topic in ("history", "fun", "science", "mystery"):
        tracks = scan_music_by_topic(lib_dir, topic=topic, seed=42)
        assert len(tracks) > 0, f"Phải quét được nhạc cho chủ đề {topic}"

    playlist = build_topic_bgm_playlist(lib_dir, target_duration_s=180.0, topic="history", seed=7)
    assert len(playlist) >= 2

    fc, out_label = build_acrossfade_filter_graph(len(playlist), target_duration_s=180.0)
    assert "acrossfade=d=2.0" in fc
    assert out_label == "[bgm]"

    sfx_list = scan_sfx_library(lib_dir)
    assert len(sfx_list) > 0
    whoosh_path = resolve_sfx_file(lib_dir, "whoosh")
    pop_path = resolve_sfx_file(lib_dir, "pop")
    assert whoosh_path is not None and whoosh_path.is_file()
    assert pop_path is not None and pop_path.is_file()


# ---------------------------------------------------------------------------
# 3. Kiểm thử kẹp tài nguyên FFmpeg & quản lý RAM Pillow (.close() + gc.collect())
# ---------------------------------------------------------------------------
def test_ffmpeg_clamping_flags_and_pillow_gc_collect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "-threads" in FFMPEG_RESOURCE_CLAMP
    assert "2" in FFMPEG_RESOURCE_CLAMP
    assert "-filter_threads" in FFMPEG_RESOURCE_CLAMP
    assert "-preset" in FFMPEG_ENCODE_CLAMP
    assert "veryfast" in FFMPEG_ENCODE_CLAMP
    assert "-crf" in FFMPEG_ENCODE_CLAMP
    assert "22" in FFMPEG_ENCODE_CLAMP
    assert "-max_muxing_queue_size" in FFMPEG_ENCODE_CLAMP
    assert "512" in FFMPEG_ENCODE_CLAMP

    import gc

    from PIL import Image

    gc_calls = 0
    orig_collect = gc.collect

    def tracked_collect(*args: Any, **kwargs: Any) -> int:
        nonlocal gc_calls
        gc_calls += 1
        return orig_collect(*args, **kwargs)

    monkeypatch.setattr(gc, "collect", tracked_collect)

    src_img = tmp_path / "src.png"
    im = Image.new("RGB", (600, 800), (80, 120, 160))
    im.save(src_img)
    im.close()

    base_out = tmp_path / "base.png"
    card_out = tmp_path / "card.png"
    build_core_scene_layers_safe(
        {
            "card": {
                "y": "top",
                "lines": [{"text": "Thẻ kem kiểm thử", "size": "m", "color": "ink"}],
            },
            "voice": "Lời thoại kiểm thử giải phóng bộ nhớ Pillow.",
        },
        src_img,
        base_out,
        card_out,
        {"primary": "#8B261D", "accent": "#E6A100"},
    )
    assert base_out.is_file()
    assert card_out.is_file()
    assert gc_calls >= 1


# ---------------------------------------------------------------------------
# 4. Kiểm thử Gemini Client (Chế độ V2): Payload chuẩn chống lỗi 400, đọc .env, Fallback V1
# ---------------------------------------------------------------------------
def test_gemini_client_payload_and_env_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text('GEMINI_API_KEY="AIzaSyTestKey12345678901234567890"\n', encoding="utf-8")

    # Kiểm tra danh sách đường dẫn đa tầng (Multi-path Resolver chỉ đọc từ .env)
    cands = resolve_candidate_env_paths()
    assert cands == [
        Path(GEMINI_REPO_ROOT) / ".env",
        Path(BACKEND_DIR) / ".env",
    ]

    key = load_gemini_api_key(env_file=env_file)
    assert key == "AIzaSyTestKey12345678901234567890"
    assert is_valid_gemini_api_key(key) is True
    captured = capsys.readouterr().out
    assert "[GEMINI_CONFIG] Đã tìm thấy GEMINI_API_KEY: True" in captured

    # Kiểm tra key hợp lệ chuẩn mới AQ... (chuỗi giả lập kiểm thử)
    assert is_valid_gemini_api_key("AQ.MockSampleTestKey12345678901234567890") is True
    # Key ngắn < 30 hoặc prefix sai hoặc rỗng -> không gửi request, bật fallback_v1=True ngay
    assert is_valid_gemini_api_key("") is False
    assert is_valid_gemini_api_key("AIzaSyTooShort") is False
    assert is_valid_gemini_api_key("invalid-key-without-prefix-1234567890") is False
    with pytest.raises(GeminiClientError) as invalid_exc:
        generate_script_from_prompt(
            "Làm video vì sao về Đấu trường La Mã",
            api_key="invalid-key-without-prefix-1234567890",
        )
    assert invalid_exc.value.fallback_v1 is True

    # Nếu file .env chỉ chứa key mẫu placeholder, tự động trả về rỗng và bật fallback_v1=True
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    placeholder_env = tmp_path / "placeholder.env"
    placeholder_env.write_text("GEMINI_API_KEY=AIzaSy_your_gemini_api_key_here\n", encoding="utf-8")
    empty_key = load_gemini_api_key(env_file=placeholder_env)
    assert empty_key == ""
    with pytest.raises(GeminiClientError) as exc_info:
        generate_script_from_prompt(
            "Làm video vì sao về Đấu trường La Mã",
            env_file=placeholder_env,
        )
    assert exc_info.value.fallback_v1 is True

    user_prompt = "Làm video vì sao về Đấu trường La Mã"
    payload = build_gemini_payload(user_prompt, system_prompt=SYSTEM_PROMPT)
    assert payload == {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": SYSTEM_PROMPT + "\n\n" + user_prompt}],
            }
        ],
        "generationConfig": {
            "temperature": 0.7,
            "responseMimeType": "application/json",
        },
    }


def test_gemini_client_success_and_error_fallback(tmp_path: Path) -> None:
    captured_requests: list[httpx.Request] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        mock_script = {
            "title": "Vì sao Đấu trường La Mã bền vững?",
            "topic": "history",
            "segments": [
                {
                    "order": 1,
                    "text": "Đấu trường La Mã được xây bằng bê tông núi lửa đặc biệt.",
                    "image": "scene-01.png",
                    "sfx": "whoosh",
                },
                {
                    "order": 2,
                    "text": "Cấu trúc vòm giúp phân tán trọng lực đồng đều.",
                    "image": "scene-02.png",
                    "sfx": "pop",
                },
            ],
        }
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(mock_script, ensure_ascii=False)}]}}
                ]
            },
        )

    transport = httpx.MockTransport(mock_handler)
    script = generate_script_from_prompt(
        "Làm video vì sao về Đấu trường La Mã",
        api_key="AIzaSyTestKeyXyz12345678901234567890",
        transport=transport,
    )
    assert script.title == "Vì sao Đấu trường La Mã bền vững?"
    assert script.topic == "history"
    assert len(script.segments) == 2
    assert str(captured_requests[0].url) == GEMINI_ENDPOINT
    assert "?key=" not in str(captured_requests[0].url)
    assert (
        captured_requests[0].headers.get("x-goog-api-key") == "AIzaSyTestKeyXyz12345678901234567890"
    )
    assert captured_requests[0].headers.get("content-type") == "application/json"

    # Kiểm thử lỗi Quota 429 -> ném GeminiClientError có fallback_v1=True
    quota_transport = httpx.MockTransport(
        lambda req: httpx.Response(429, json={"error": {"message": "Resource exhausted"}})
    )
    with pytest.raises(GeminiClientError) as exc_info:
        generate_script_from_prompt(
            "Làm video vì sao về Đấu trường La Mã",
            api_key="AIzaSyTestKeyXyz12345678901234567890",
            transport=quota_transport,
        )
    assert exc_info.value.fallback_v1 is True
    assert exc_info.value.status_code == 429


def test_gemini_client_url_normalization_and_404_model_fallback() -> None:
    # 1. Đảm bảo URL endpoint sạch (không gắn ?key=), không lặp "models/models/..."
    # và danh sách model chỉ gồm các dòng Gemini thế hệ mới (không còn 1.x / 2.0-*)
    assert MODELS == [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.6-flash",
        "gemini-3.8-flash",
    ]
    assert [m["id"] for m in AVAILABLE_GEMINI_MODELS] == MODELS
    url1 = build_gemini_url("gemini-3.8-flash")
    url2 = build_gemini_url("models/gemini-3.8-flash")
    url3 = build_gemini_url("models/models/gemini-3.5-flash-lite")
    assert (
        url1
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"
    )
    assert url2 == url1
    assert "?key=" not in url1
    assert "models/models/" not in url3
    assert (
        url3
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    )
    assert build_gemini_headers("  AIzaSyHeaderKey  ") == {
        "Content-Type": "application/json",
        "x-goog-api-key": "AIzaSyHeaderKey",
    }

    # 2. Nếu người dùng chọn `model_name="gemini-3.5-flash-lite"`, ưu tiên gọi model này trước;
    # nếu model này và model fallback kế tiếp gặp lỗi (404/429), tự động chuyển tuần tự sang model
    # kế tiếp (gemini-3.6-flash) và nhận status_code == 200.
    called_urls: list[str] = []
    statuses: list[int] = []
    sent_headers: list[str] = []

    def fallback_error_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        called_urls.append(url_str)
        sent_headers.append(request.headers.get("x-goog-api-key", ""))
        if len(called_urls) == 1:
            resp = httpx.Response(
                404,
                json={"error": {"message": "model is not found"}},
            )
            statuses.append(resp.status_code)
            return resp
        if len(called_urls) == 2:
            resp = httpx.Response(
                429,
                json={"error": {"message": "temporary quota exceeded"}},
            )
            statuses.append(resp.status_code)
            return resp

        mock_script = {
            "title": "Vì sao Đấu trường La Mã vĩ đại?",
            "topic": "history",
            "segments": [
                {
                    "order": 1,
                    "text": "Đấu trường La Mã là biểu tượng kiến trúc cổ đại.",
                    "image": "scene-01.png",
                    "sfx": "whoosh",
                }
            ],
        }
        resp = httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(mock_script, ensure_ascii=False)}]}}
                ]
            },
        )
        statuses.append(resp.status_code)
        return resp

    script = generate_script_from_prompt(
        "Làm video vì sao về Đấu trường La Mã",
        model_name="gemini-3.5-flash-lite",
        api_key="AIzaSyFallbackTestKey1234567890123",
        transport=httpx.MockTransport(fallback_error_handler),
    )
    assert statuses == [404, 429, 200]
    assert statuses[-1] == 200
    assert len(called_urls) == 3
    assert all(h == "AIzaSyFallbackTestKey1234567890123" for h in sent_headers)
    assert (
        called_urls[0]
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    )
    assert (
        called_urls[1]
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent"
    )
    assert (
        called_urls[2]
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent"
    )
    assert script.title == "Vì sao Đấu trường La Mã vĩ đại?"


# ---------------------------------------------------------------------------
# 5. Kiểm thử API V1 & V2 và toàn bộ pipeline dựng video tự động
# ---------------------------------------------------------------------------
def test_hbt_core_v1_and_v2_api_endpoints(
    client: Any,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. GET /api/hbt-core/assets & GET /api/hbt/core/models
    models_res = client.get("/api/hbt/core/models")
    assert models_res.status_code == 200
    models_data = models_res.json()
    assert models_data["default"] == "gemini-3.1-flash-lite"
    assert [m["id"] for m in models_data["models"]] == [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.6-flash",
        "gemini-3.8-flash",
    ]

    assets_res = client.get("/api/hbt-core/assets")
    assert assets_res.status_code == 200
    assets_data = assets_res.json()
    assert set(assets_data["topics"]) == {"history", "fun", "science", "mystery"}
    assert "whoosh" in assets_data["sfx_presets"]

    # 2. POST /api/hbt-core/v1/check (Offline 100%, 0 token)
    v1_payload = {
        "title": "Bí ẩn vùng tam giác Бермуда",
        "topic": "mystery",
        "segments": [
            {
                "order": 1,
                "text": "Nhiều tàu thuyền và máy bay từng biến mất bí ẩn tại vùng biển này.",
                "image": "scene-01.png",
                "sfx": "whoosh",
            },
            {
                "order": 2,
                "text": "Các nhà khoa học giải thích bằng dòng hải lưu mạnh và thời tiết cực đoan.",
                "image": "scene-02.png",
                "sfx": "pop",
            },
        ],
    }
    check_res = client.post("/api/hbt-core/v1/check", json={"script": json.dumps(v1_payload)})
    assert check_res.status_code == 200
    assert check_res.json()["ok"] is True
    assert check_res.json()["segments_count"] == 2

    # 3. POST /api/hbt-core/v2/prompt khi thiếu key / lỗi API -> trả về fallback_v1=True
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("hbt.core.gemini_client.load_gemini_api_key", lambda env_file=None: "")
    v2_fail_res = client.post(
        "/api/hbt-core/v2/prompt",
        json={"prompt": "Làm video vì sao về Đấu trường La Mã", "auto_render": False},
    )
    assert v2_fail_res.status_code == 401
    v2_fail_json = v2_fail_res.json()
    assert v2_fail_json["success"] is False
    assert v2_fail_json["fallback_v1"] is True
    assert "error" in v2_fail_json
    assert "message" in v2_fail_json

    # 3b. POST /api/hbt-core/v2/prompt khi xảy ra ngoại lệ bất ngờ -> KHÔNG crash 500,
    # trả JSON có cấu trúc fallback_v1=True
    def _raise_unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("Simulated unexpected crash in V2")

    monkeypatch.setattr("hbt.api.core.generate_script_from_prompt", _raise_unexpected)
    v2_exc_res = client.post(
        "/api/hbt-core/v2/prompt",
        json={"prompt": "Làm video vì sao về Đấu trường La Mã", "auto_render": False},
    )
    assert v2_exc_res.status_code != 500
    v2_exc_json = v2_exc_res.json()
    assert v2_exc_json["success"] is False
    assert v2_exc_json["fallback_v1"] is True
    assert "Simulated unexpected crash in V2" in v2_exc_json["error"]
    assert "Chế độ V1" in v2_exc_json["message"]

    # 4. POST /api/hbt-core/v2/prompt thành công khi mock Gemini và truyền selectedModel
    captured_models: list[str | None] = []

    def _mock_gemini_ok(
        prompt: str, topic_hint: str | None = None, model_name: str | None = None
    ) -> HbtCoreScript:
        captured_models.append(model_name)
        return HbtCoreScript.model_validate(v1_payload)

    monkeypatch.setattr("hbt.api.core.generate_script_from_prompt", _mock_gemini_ok)
    v2_ok_res = client.post(
        "/api/hbt-core/v2/prompt",
        json={
            "prompt": "Làm video vì sao về vùng tam giác Bermuda",
            "selectedModel": "gemini-3.6-flash",
            "auto_render": False,
        },
    )
    assert v2_ok_res.status_code == 200
    assert captured_models == ["gemini-3.6-flash"]
    v2_data = v2_ok_res.json()
    assert v2_data["ok"] is True
    assert v2_data["mode"] == "v2"
    assert v2_data["script"]["title"] == "Bí ẩn vùng tam giác Бермуда"


def test_hbt_core_full_auto_render_pipeline(tmp_path: Path) -> None:
    project_dir = tmp_path / "projects" / "dau-truong-la-ma"
    project_dir.mkdir(parents=True, exist_ok=True)

    script = HbtCoreScript(
        title="Vì sao Đấu trường La Mã bền vững?",
        topic="history",
        segments=[
            HbtCoreSegment(
                order=1,
                text="Đấu trường La Mã được xây dựng bằng bê tông tro núi lửa siêu bền.",
                image="scene-01.png",
                sfx="whoosh",
            ),
            HbtCoreSegment(
                order=2,
                text="Hệ thống cổng vòm phân tán lực giúp đứng vững qua nhiều thế kỷ.",
                image="scene-02.png",
                sfx="pop",
            ),
        ],
    )

    events: list[tuple[float, str, str, dict[str, Any]]] = []

    def on_progress(pct: float, step: str, msg: str, **extra: Any) -> None:
        events.append((pct, step, msg, extra))

    res = render_hbt_core_auto(
        project_dir=project_dir,
        script=script,
        preview=True,
        fps=30,
        progress=on_progress,
    )

    assert res.video.is_file()
    assert res.video.stat().st_size > 1000
    assert res.publish.is_file()
    assert res.publish_kit
    assert len(res.publish_kit["titles"]) == 3
    assert res.cover_9x16 is not None and res.cover_9x16.is_file()
    assert res.youtube_3x2 is not None and res.youtube_3x2.is_file()
    assert res.thumbnail_preset == "editorial_hook"
    from PIL import Image

    with Image.open(res.cover_9x16) as im9:
        assert im9.size == (1080, 1920)
    with Image.open(res.youtube_3x2) as im3:
        assert im3.size == (1080, 720)
    pub_txt = res.publish.read_text(encoding="utf-8")
    assert "[Tiêu đề A/B/C High-CTR]" in pub_txt
    assert "[Bình luận ghim]" in pub_txt
    assert "[Thumbnail Hook]" in pub_txt
    assert (res.job_dir / "publish_kit.json").is_file()
    assert len(res.timings) == 2
    assert len(res.bgm_tracks) >= 1
    assert len(res.sfx_used) == 2

    # Đảm bảo đã tạo audio/segment_1.wav .. audio/segment_2.wav và bắn SSE step="voice"
    assert (project_dir / "audio" / "segment_1.wav").is_file()
    assert (project_dir / "audio" / "segment_2.wav").is_file()
    voice_events = [ev for ev in events if ev[1] == "voice"]
    assert len(voice_events) == 2
    assert voice_events[0][3]["current"] == 1
    assert voice_events[0][3]["total"] == 2
    assert voice_events[1][3]["percent"] == 100


def test_hay_biet_tot_schema_markdown_cleanup_no_word_limit_and_tts_pipeline(
    tmp_path: Path,
) -> None:
    # 1. Kiểm tra SYSTEM_PROMPT theo nhịp điệu Hay Biết Tuốt & Schema chuẩn ComfyUI
    assert "total_segments" in SYSTEM_PROMPT
    assert "image_prompt" in SYSTEM_PROMPT
    assert "sticker" in SYSTEM_PROMPT
    assert "Nhưng khoan đã..." in SYSTEM_PROMPT
    assert "Theo dõi Hay Biết Tuốt trên TikTok và YouTube nhé" in SYSTEM_PROMPT
    assert "18 đến 40 từ" not in SYSTEM_PROMPT

    # 2. Gemini trả về JSON bọc markdown ```json ... ``` với lời thoại > 800 từ (gỡ giới hạn 750 từ)
    long_text = " ".join(["Kiến thức thú vị chuẩn Hay Biết Tuốt không giới hạn."] * 100)
    assert len(long_text.split()) > 750

    markdown_wrapped = (
        "```json\n"
        + json.dumps(
            {
                "topic": "Vì sao Đấu trường La Mã vẫn bền vững?",
                "total_segments": 6,
                "segments": [
                    {
                        "id": 1,
                        "title": "BÍ MẬT ĐẤU TRƯỜNG LA MÃ",
                        "text": long_text,
                        "sticker": "shock",
                        "image_prompt": (
                            "Cinematic shot of ancient Roman Colosseum under dramatic "
                            "golden hour sunlight, 9:16 vertical framing"
                        ),
                    },
                    {
                        "id": 2,
                        "title": "NHƯNG KHOAN ĐÃ...",
                        "text": "Nhưng khoan đã, nhiều người nghĩ đó là nhờ đá hoa cương!",
                        "sticker": "think",
                        "image_prompt": (
                            "Macro shot of volcanic ash concrete crumbling and self-healing "
                            "in ancient Rome, ultra realistic, 9:16 vertical framing"
                        ),
                    },
                ],
            },
            ensure_ascii=False,
        )
        + "\n```"
    )

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": markdown_wrapped}]}}]},
        )
    )
    script = generate_script_from_prompt(
        "Làm video về Đấu trường La Mã",
        api_key="AIzaSyTestKeyHayBietTot1234567890",
        transport=transport,
    )
    assert script.topic == "Vì sao Đấu trường La Mã vẫn bền vững?"
    assert script.total_segments == 2
    assert script.segments[0].id == 1
    assert script.segments[0].title == "BÍ MẬT ĐẤU TRƯỜNG LA MÃ"
    assert script.segments[0].sticker == "shock"
    assert "9:16 vertical framing" in script.segments[0].image_prompt
    assert len(script.segments[0].text.split()) > 750

    # 3. Kiểm thử pipeline async synthesize_script_segments -> sinh audio/segment_X.wav + duration
    enriched = asyncio.run(
        synthesize_script_segments(
            script.segments,
            voice_id="vienneu_default",
            output_dir=tmp_path,
        )
    )
    assert len(enriched) == 2
    assert Path(enriched[0]["audio_path"]).name == "segment_1.wav"
    assert Path(enriched[1]["audio_path"]).name == "segment_2.wav"
    assert Path(enriched[0]["audio_path"]).is_file()
    assert Path(enriched[1]["audio_path"]).is_file()
    assert enriched[0]["duration"] > 1.0
    assert enriched[0]["start_time"] == 0.0
    assert enriched[0]["end_time"] == enriched[0]["duration"]
    assert enriched[1]["start_time"] > enriched[0]["end_time"]
    assert enriched[1]["end_time"] > enriched[1]["start_time"]


def test_core_voice_lead_gap_tail_padding_and_karaoke_phrases(tmp_path: Path) -> None:
    from hbt.core.models import HbtCoreSegment
    from hbt.core.render import build_core_karaoke_phrases
    from hbt.core.voice import (
        LEAD_PAD_US,
        SEGMENT_GAP_US,
        TAIL_PAD_US,
        synthesize_core_segments,
        wav_duration_us,
    )

    segs = [
        HbtCoreSegment(
            order=1,
            title="VỰC MARIANA",
            text=(
                "Bạn có biết vực Mariana sâu hơn cả đỉnh Everest rất nhiều không, "
                "thật đáng kinh ngạc!"
            ),
            image="scene-01.png",
            sfx="whoosh",
        ),
        HbtCoreSegment(
            order=2,
            title="ÁP SUẤT KHỔNG LỒ",
            text=(
                "Ở độ sâu mười một nghìn mét | áp suất nước nghiền nát "
                "gần như mọi tàu ngầm thông thường."
            ),
            image="scene-02.png",
            sfx="pop",
        ),
    ]
    combined, timings = synthesize_core_segments(segs, tmp_path, voice_provider=None)
    assert len(timings) == 2
    assert timings[0].start_us == LEAD_PAD_US
    assert timings[1].start_us - timings[0].end_us == SEGMENT_GAP_US
    total_us = wav_duration_us(combined)
    assert total_us - timings[-1].end_us == TAIL_PAD_US

    phrases = build_core_karaoke_phrases(segs, timings)
    assert len(phrases) >= 4
    for p in phrases:
        assert 1 <= len(p.words) <= 7
        assert p.end > p.start


def test_core_ken_burns_4_modes_and_xfade_and_loudnorm_ducking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    from hbt.core import render as core_render
    from hbt.pipeline.ffutil import probe

    kb_results = [
        core_render.build_ken_burns_filter(i, 120, width=1080, height=1920, fps=60)
        for i in range(1, 5)
    ]
    assert [m for m, _ in kb_results] == ["zoom_in", "zoom_out", "pan_right", "pan_left"]
    for _, zp in kb_results:
        assert "cos(PI*on/119)" in zp
        assert ":fps=60" in zp

    punch_mode, punch_zp = core_render.build_ken_burns_filter(1, 120, punch=True)
    assert punch_mode == "punch"
    assert "cos(PI*on/119)" in punch_zp
    assert ":fps=60" in punch_zp

    fc, out_lbl, total_dur = core_render.build_xfade_filter(
        [4.45, 5.45, 3.45, 4.45, 3.0], transition_s=0.45, fps=60
    )
    assert out_lbl == "[vbody]"
    assert "fps=60,format=yuv420p,settb=AVTB" in fc
    for tr in ("fade", "smoothleft", "smoothright", "dissolve"):
        assert f"transition={tr}:duration=0.450" in fc
    assert abs(total_dur - 19.0) < 0.01

    # Kiểm chứng filtergraph render 1080x1920 trực tiếp (bỏ zoom 4x) ở 60fps
    base_png = tmp_path / "base.png"
    card_png = tmp_path / "card.png"
    Image.new("RGB", (1080, 1920), (35, 65, 110)).save(base_png)
    Image.new("RGBA", (1080, 1920), (0, 0, 0, 0)).save(card_png)

    captured_clip_cmd: list[Any] = []
    real_run_ffmpeg = core_render.run_ffmpeg

    def _spy_ffmpeg(args: list[Any]) -> None:
        captured_clip_cmd.extend(args)
        real_run_ffmpeg(args)

    monkeypatch.setattr(core_render, "run_ffmpeg", _spy_ffmpeg)
    real_clip = tmp_path / "clip_60fps.mp4"
    core_render.render_core_segment_clip(
        base_png,
        card_png,
        0.8,
        1,
        real_clip,
        fps=60,
        width=1080,
        height=1920,
    )
    clip_fc = str(captured_clip_cmd[captured_clip_cmd.index("-filter_complex") + 1])
    assert "scale=4320:7680" not in clip_fc
    assert "scale=2160:3840:flags=lanczos" in clip_fc
    assert ":s=1080x1920:fps=60" in clip_fc
    assert "cos(PI*on/" in clip_fc

    # Kiểm chứng thật bằng ffprobe: tốc độ khung hình đầu ra đúng 60/1
    info = probe(real_clip)
    v_stream = next(s for s in info.get("streams", []) if s.get("codec_type") == "video")
    assert v_stream.get("r_frame_rate") == "60/1"

    from hbt.shared import audio_mix as _shared_audio_mix

    captured_cmds: list[list[Any]] = []

    def _spy_audio_ffmpeg(args: list[Any], **_kw: Any) -> None:
        captured_cmds.append(list(args))
        Path(args[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(args[-1]).write_bytes(b"RIFF")

    monkeypatch.setattr(_shared_audio_mix, "run_ffmpeg_low_prio", _spy_audio_ffmpeg)
    monkeypatch.setattr(_shared_audio_mix, "measure_loudness_lufs", lambda *_a, **_kw: None)
    voice_f = tmp_path / "v.wav"
    bgm_f = tmp_path / "b.wav"
    voice_f.write_bytes(b"RIFF")
    bgm_f.write_bytes(b"RIFF")
    core_render.mix_core_audio_track(voice_f, bgm_f, [], 10.0, tmp_path / "out.wav")
    all_fc = "\n".join(
        str(cmd[cmd.index("-filter_complex") + 1])
        for cmd in captured_cmds
        if "-filter_complex" in cmd
    )
    all_af = "\n".join(str(cmd[cmd.index("-af") + 1]) for cmd in captured_cmds if "-af" in cmd)
    assert "loudnorm=I=-27" not in all_fc
    assert "sidechaincompress=" in all_fc
    assert "loudnorm=I=-14" in all_af


def test_core_prepare_3_phase_endpoint_without_and_with_cloudflare(
    client,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hbt_state = client.app.state.hbt
    monkeypatch.setattr(hbt_state.jobs, "voice", None)
    monkeypatch.setattr(
        "hbt.app_settings.resolve_cloudflare_config",
        lambda _ws=None: ("", "", "@cf/black-forest-labs/flux-2-klein-4b"),
    )

    script_payload = {
        "title": "Bí ẩn Vực Mariana",
        "topic": "science",
        "segments": [
            {"id": 1, "title": "CẢNH 1", "text": "Vực Mariana là nơi sâu nhất đại dương."},
            {"id": 2, "title": "CẢNH 2", "text": "Áp suất dưới đáy lớn gấp nghìn lần mặt biển."},
        ],
    }

    # 1. Không có Cloudflare key: hoàn tất pha 1 + pha 2 kèm cảnh báo nhẹ
    r1 = client.post("/api/hbt-core/_new/prepare", json={"script": script_payload})
    assert r1.status_code == 202
    data1 = r1.json()
    slug1, job_id1 = data1["slug"], data1["job_id"]
    job1 = hbt_state.jobs.get(job_id1)
    assert job1.wait(timeout=15)
    assert job1.status == "done"
    assert job1.output is not None
    assert job1.output["missing_cloudflare_key"] is True
    assert job1.output["generated_images"] == 0
    saved1 = client.get(f"/api/projects/{slug1}/core-script").json()["script"]
    assert saved1["segments"][0]["duration"] > 0.5
    assert saved1["segments"][0]["audio_path"] == "audio/segment_1.wav"

    # 2. Có Cloudflare key (mock vẽ ảnh): hoàn tất đủ 3 pha
    monkeypatch.setattr(
        "hbt.app_settings.resolve_cloudflare_config",
        lambda _ws=None: ("acc-test-123", "tok-test-456", "@cf/black-forest-labs/flux-2-klein-4b"),
    )

    def _fake_gen(_prompt: str, dest: Path, **_kw: Any) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\x89PNG\r\n\x1a\n")
        return dest

    monkeypatch.setattr("hbt.shared.image_gen.cloudflare_flux.generate_scene_image", _fake_gen)
    r2 = client.post(
        f"/api/hbt-core/{slug1}/prepare",
        json={"script": script_payload, "overwrite_images": True},
    )
    assert r2.status_code == 202
    job2 = hbt_state.jobs.get(r2.json()["job_id"])
    assert job2.wait(timeout=15)
    assert job2.status == "done"
    assert job2.output is not None
    assert job2.output["missing_cloudflare_key"] is False
    assert job2.output["generated_images"] == 2


def test_core_whisper_timeline_xfade_sync_number_weights_and_cream_card_bounds(
    tmp_path: Path,
) -> None:
    from PIL import Image, ImageDraw

    from hbt.core.models import HbtCoreSegment
    from hbt.core.render import (
        XFADE_DURATION_S,
        build_core_karaoke_phrases,
        compute_scene_timeline,
        layout_cream_card_lines,
        token_spoken_weight,
    )
    from hbt.core.voice import (
        LEAD_PAD_US,
        build_core_voice_full_wav,
        synthesize_core_segments,
    )
    from hbt.pipeline.text import parse_voice
    from hbt.pipeline.visual import font

    # 1. Trọng số âm tiết cho số và từ viết tắt (2014, Boeing 777, ACARS, MH370)
    toks = parse_voice("Năm 2014 chiếc Boeing 777 mang số hiệu MH370 tắt hệ thống ACARS.")
    w_by_disp = {str(t["disp"]).rstrip("."): token_spoken_weight(t) for t in toks}
    assert w_by_disp["2014"] >= 4.0
    assert w_by_disp["777"] >= 3.0
    assert w_by_disp["MH370"] >= 4.5
    assert w_by_disp["ACARS"] >= 4.5
    assert w_by_disp["Năm"] < w_by_disp["2014"]

    # 2. Mốc Karaoke khớp đúng timeline đã trừ xfade (0.45s) & ghép core_voice_full.wav
    segs = [
        HbtCoreSegment(
            order=1,
            title="CHUYẾN BAY MH370 NĂM 2014",
            text="Năm 2014 chuyến bay MH370 biến mất khỏi radar không để lại dấu vết.",
            image="scene-01.png",
            sfx="whoosh",
        ),
        HbtCoreSegment(
            order=2,
            title="HỆ THỐNG ACARS BỊ TẮT",
            text="Hệ thống ACARS trên chiếc Boeing 777 ngừng phát tín hiệu giữa biển Đông.",
            image="scene-02.png",
            sfx="pop",
        ),
    ]
    _, timings = synthesize_core_segments(segs, tmp_path, voice_provider=None)
    total_dur = timings[-1].end_s + 1.0
    scene_starts, clip_durs, body_dur = compute_scene_timeline(
        timings, total_dur, transition_s=XFADE_DURATION_S
    )
    assert scene_starts[0] == 0.0
    assert abs(scene_starts[1] - timings[1].start_s) < 0.01
    assert abs(body_dur - total_dur) < 0.02
    assert len(clip_durs) == 2

    voice_full = build_core_voice_full_wav(
        timings, scene_starts, body_dur, tmp_path / "core_voice_full.wav"
    )
    assert voice_full.is_file()
    phrases = build_core_karaoke_phrases(
        segs,
        timings,
        voice_full_wav=voice_full,
        scene_starts=scene_starts,
    )
    assert phrases
    # Cụm đầu bắt đầu sau đệm đầu (0.15s) + khoảng lặng đầu của wav, cụm cảnh 2 khớp scene_starts[1]
    assert phrases[0].start >= (LEAD_PAD_US / 1_000_000) - 0.02
    scene2_phrases = [p for p in phrases if p.scene == 1]
    assert scene2_phrases
    assert scene2_phrases[0].start >= scene_starts[1] - 0.02
    assert all(1 <= len(p.words) <= 7 for p in phrases)

    # 3. Thẻ kem tự động hạ cỡ chữ và không tràn biên max_text_width=888 kể cả tiêu đề rất dài
    long_title = (
        "BÍ ẨN CHUYẾN BAY MH370 BOEING 777 NĂM 2014 TẮT HỆ THỐNG ACARS "
        "VÀ BIẾN MẤT KHÔNG DẤU VẾT TRÊN ẤN ĐỘ DƯƠNG"
    )
    lines, eff_sz = layout_cream_card_lines(long_title, max_text_width=888, start_size=62)
    assert 1 <= len(lines) <= 3
    assert 36 <= eff_sz <= 62
    scratch = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    try:
        draw = ImageDraw.Draw(scratch)
        fnt = font("ExtraBold" if eff_sz >= 70 else "Bold", eff_sz)
        for ln in lines:
            assert draw.textlength(ln, font=fnt) <= 888
    finally:
        scratch.close()


def test_core_bgm_freshness_no_repeat_and_single_track_rotation(tmp_path: Path) -> None:
    from hbt.shared.asset_director.freshness import FreshnessMemory

    lib_dir = tmp_path / "library"
    music_dir = lib_dir / "music"
    music_dir.mkdir(parents=True)
    for name in ("drama-track-one.mp3", "drama-track-two.mp3"):
        (music_dir / name).write_bytes(b"ID3")

    mem = FreshnessMemory(tmp_path / "workspace" / "asset_usage.json")
    p1 = build_topic_bgm_playlist(
        lib_dir,
        20.0,
        topic="history",
        seed="same-seed",
        freshness_memory=mem,
        record_usage=True,
    )
    p2 = build_topic_bgm_playlist(
        lib_dir,
        20.0,
        topic="history",
        seed="same-seed",
        freshness_memory=mem,
        record_usage=True,
    )
    assert len(p1) >= 1 and len(p2) >= 1
    assert p1[0].name != p2[0].name

    # Khi kho chỉ có 1 bài khớp mood, xoay vòng an toàn không lỗi
    single_lib = tmp_path / "single_lib"
    (single_lib / "music").mkdir(parents=True)
    (single_lib / "music" / "only-drama.mp3").write_bytes(b"ID3")
    mem_single = FreshnessMemory(tmp_path / "ws_single" / "asset_usage.json")
    s1 = build_topic_bgm_playlist(
        single_lib, 15.0, topic="history", freshness_memory=mem_single, record_usage=True
    )
    s2 = build_topic_bgm_playlist(
        single_lib, 15.0, topic="history", freshness_memory=mem_single, record_usage=True
    )
    assert s1[0].name == "only-drama.mp3"
    assert s2[0].name == "only-drama.mp3"


def test_core_audio_director_silence_tightening_and_punch_ducking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import wave

    from hbt.core import render as core_render
    from hbt.core.audio import compute_punch_duck_windows, tighten_core_voice_timings
    from hbt.core.voice import LEAD_PAD_US, synthesize_core_segments

    segs = [
        HbtCoreSegment(
            order=1,
            text="Mở đầu nhanh về một hiện tượng thiên văn kỳ lạ.",
            sfx="whoosh",
        ),
        HbtCoreSegment(
            order=2,
            text="Nhưng khoan đã, sự thật đằng sau hoàn toàn ngược lại!",
            sticker="shock",
            punch=True,
            sfx="impact",
        ),
    ]
    _, raw_timings = synthesize_core_segments(segs, tmp_path, voice_provider=None)
    # Chèn thêm 0.6s khoảng lặng chết vào đầu/cuối seg 1 để kiểm chứng siết ranh giới
    seg1_wav = Path(raw_timings[0].wav_path)
    with wave.open(str(seg1_wav), "rb") as wf:
        params = wf.getparams()
        frames = wf.readframes(wf.getnframes())
    pad = b"\x00\x00" * int(params.framerate * 0.6)
    with wave.open(str(seg1_wav), "wb") as wf:
        wf.setparams(params)
        wf.writeframes(pad + frames + pad)

    tightened = tighten_core_voice_timings(raw_timings, tmp_path / "trimmed")
    assert len(tightened) == 2
    assert tightened[0].start_us == LEAD_PAD_US
    assert tightened[0].duration_s < (len(frames) / 2 + params.framerate * 1.2) / params.framerate
    assert tightened[1].start_us > tightened[0].end_us

    ducks = compute_punch_duck_windows(segs, [0.0, tightened[1].start_s])
    assert len(ducks) == 1
    assert 0.2 <= ducks[0][1] - ducks[0][0] <= 0.35

    from hbt.shared import audio_mix as _shared_audio_mix

    captured_cmds: list[list[Any]] = []

    def _spy_audio_ffmpeg(args: list[Any], **_kw: Any) -> None:
        captured_cmds.append(list(args))
        Path(args[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(args[-1]).write_bytes(b"RIFF")

    monkeypatch.setattr(_shared_audio_mix, "run_ffmpeg_low_prio", _spy_audio_ffmpeg)
    monkeypatch.setattr(_shared_audio_mix, "measure_loudness_lufs", lambda *_a, **_kw: None)
    v_f = tmp_path / "v.wav"
    b_f = tmp_path / "b.wav"
    v_f.write_bytes(b"RIFF")
    b_f.write_bytes(b"RIFF")
    core_render.mix_core_audio_track(
        v_f,
        b_f,
        [],
        8.0,
        tmp_path / "mixed.wav",
        punch_duck_windows=ducks,
    )
    fc_str = str(captured_cmds[0][captured_cmds[0].index("-filter_complex") + 1])
    af_str = str(captured_cmds[-1][captured_cmds[-1].index("-af") + 1])
    assert "between(t," in fc_str
    assert ",0.18,1.0)" in fc_str
    assert "loudnorm=I=-14" in af_str


def test_core_publish_kit_api_endpoints(client: Any) -> None:  # noqa: F811
    slug = client.app.state.hbt.storage.create(
        title="Vì sao đại dương có muối?",
        series="Vì Sao Khoa Học",
        scene_count=3,
    ).slug
    get_res = client.get(f"/api/hbt-core/{slug}/publish-kit")
    assert get_res.status_code == 200
    get_data = get_res.json()
    assert get_data["ok"] is True
    assert len(get_data["publish_kit"]["titles"]) == 3
    assert "[Tiêu đề A/B/C High-CTR]" in get_data["publish_text"]

    post_res = client.post(
        f"/api/hbt-core/{slug}/publish-kit",
        json={"use_llm": False},
    )
    assert post_res.status_code == 200
    post_data = post_res.json()
    assert post_data["ok"] is True
    assert 5 <= len(post_data["publish_kit"]["hashtags"]) <= 8
    assert 4 <= len(post_data["publish_kit"]["thumbnail_hook"].split()) <= 6


def test_core_scene_role_micro_zoom_and_thumbnail_pro_api(client: Any) -> None:  # noqa: F811
    from hbt.core.render import build_ken_burns_filter, infer_core_scene_role

    segs = [
        HbtCoreSegment(order=1, text="Mở đầu cuốn hút về kỳ quan cổ đại."),
        HbtCoreSegment(order=2, text="Giải thích chi tiết nguyên lý tự nhiên."),
        HbtCoreSegment(
            order=3,
            text="Nhưng khoan đã, sự thật còn bất ngờ hơn!",
            punch=True,
            sfx="impact",
        ),
        HbtCoreSegment(order=4, text="Theo dõi kênh để khám phá thêm nhé."),
    ]
    roles = [infer_core_scene_role(s, i, len(segs)) for i, s in enumerate(segs, start=1)]
    assert roles == ["hook", "explain", "punch", "cta"]

    m_hook, z_hook = build_ken_burns_filter(1, 180, scene_role="hook")
    m_exp, z_exp = build_ken_burns_filter(2, 180, scene_role="explain")
    m_punch, z_punch = build_ken_burns_filter(3, 180, scene_role="punch")
    m_cta, z_cta = build_ken_burns_filter(4, 180, scene_role="cta")

    assert m_hook == "micro_zoom_hook"
    assert "1.00+0.06*" in z_hook
    assert m_exp in ("pan_right", "zoom_out", "pan_left")
    assert m_punch == "micro_zoom_punch"
    assert "1.00+0.06*" in z_punch
    assert m_cta == "calm_cta"
    assert "1.00+0.02*" in z_cta

    slug = client.app.state.hbt.storage.create(
        title="Vì sao bê tông La Mã tự lành?",
        series="Vì Sao Lịch Sử",
        scene_count=3,
    ).slug

    get_res = client.get(f"/api/hbt-core/{slug}/thumbnail-pro")
    assert get_res.status_code == 200
    get_data = get_res.json()
    assert get_data["ok"] is True
    assert get_data["preset"] == "editorial_hook"
    assert set(get_data["presets"]) == {"editorial_hook", "red_spotlight", "split_contrast"}

    post_res = client.post(
        f"/api/hbt-core/{slug}/thumbnail-pro",
        json={"preset": "red_spotlight", "hook_text": "Bê tông tự lành 2000 năm"},
    )
    assert post_res.status_code == 200
    post_data = post_res.json()
    assert post_data["ok"] is True
    assert post_data["preset"] == "red_spotlight"
    assert post_data["cover_9x16"].endswith("cover_9x16.jpg")
    assert post_data["youtube_3x2"].endswith("youtube_3x2.jpg")
    ty0, ty1 = post_data["text_bbox_9x16"][1], post_data["text_bbox_9x16"][3]
    assert 580 <= ty0 < ty1 <= 1360

    get_after = client.get(f"/api/hbt-core/{slug}/thumbnail-pro").json()
    assert get_after["preset"] == "red_spotlight"
    assert get_after["cover_9x16_url"] is not None
    assert get_after["youtube_3x2_url"] is not None
