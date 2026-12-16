"""Unit tests cho Wave 3 Chatting (100% mock FFmpeg & mạng trong CI)."""

from __future__ import annotations

import inspect
import json
import wave
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from hbt.chatting.audio import mix_voice_and_bgm_playlist
from hbt.chatting.models import Character, ChatDoc, Message
from hbt.chatting.packaging import pick_peak_message_index, resolve_chatting_thumbnail_sources
from hbt.chatting.radar import discover_chat_ideas, fetch_reddit_hot_candidates
from hbt.chatting.render import render_chat_video
from hbt.chatting.store import save_chat, save_source
from hbt.chatting.voice import synthesize_chat_voices
from hbt.main import create_app
from hbt.postv.voice import FileVoice, VoiceStatus


def _make_wav(path: Path, dur_s: float = 1.0, rate: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(dur_s * rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x20\x00" * frames)


def _sample_chat_doc(*, custom_cover: str | None = None, outro: bool = True) -> ChatDoc:
    chars = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="linh", name="Linh", side="left"),
    ]
    msgs = [
        Message(from_="linh", text="Alo bà ơi, nay tôi gặp chuyện cực căng!", beat_role="setup"),
        Message(from_="me", text="Chuyện gì mà gấp thế?", beat_role="setup"),
        Message(from_="linh", text="Sếp vừa nhắn hỏi báo cáo tháng trước!", beat_role="build"),
        Message(
            from_="linh",
            text="Mà thực ra tui gửi nhầm file karaoke cho sếp rồi hu hu",
            beat_role="twist",
            intensity=5,
            sticker="soc",
        ),
        Message(from_="me", text="Ủa trời đất ơi, thật luôn hả?", beat_role="turn", intensity=4),
        Message(from_="linh", text="Thật chứ đùa đâu bà ơi!", beat_role="build"),
        Message(from_="me", text="Rồi sếp rep sao chưa?", beat_role="build"),
        Message(
            from_="linh",
            text="Sếp bảo giọng ổn đấy cuối tuần đi tăng ca nhé haha!",
            beat_role="punchline",
            intensity=5,
            sticker="cuoi",
        ),
    ]
    return ChatDoc(
        title="Gửi nhầm file karaoke cho sếp",
        platform="messenger",
        music="track_a",
        music_mood="vui_nhon",
        outro=outro,
        custom_cover=custom_cover,
        characters=chars,
        messages=msgs,
    )


class _SilentVoice(FileVoice):
    def status(self) -> VoiceStatus:
        return VoiceStatus(installed=False, weights=False, note="mocked")


def test_freshness_memory_rotates_bgm_across_consecutive_chatting_renders(
    tmp_path: Path, monkeypatch
):
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    (lib / "music").mkdir(parents=True)
    for name in ("track_a.wav", "track_b.wav"):
        _make_wav(lib / "music" / name, dur_s=5.0, rate=48000)

    voice_wav = tmp_path / "voice.wav"
    _make_wav(voice_wav, dur_s=3.0, rate=24000)

    picked: list[str] = []

    def _fake_render_bgm(playlist, total_duration, out_wav, **_kw):
        _make_wav(out_wav, dur_s=total_duration, rate=48000)
        return out_wav

    def _fake_mix(voice_wav, bgm_wav, out_wav, **_kw):
        _make_wav(out_wav, dur_s=3.0, rate=48000)
        return -14.0

    monkeypatch.setattr("hbt.chatting.audio.media_duration", lambda p: 5.0)
    monkeypatch.setattr("hbt.chatting.audio.render_bgm_playlist_wav", _fake_render_bgm)
    monkeypatch.setattr("hbt.chatting.audio.mix_voice_with_bgm_ducking", _fake_mix)

    info1: dict = {}
    mix_voice_and_bgm_playlist(
        voice_wav,
        lib,
        "track_a",
        3.0,
        tmp_path / "out1.wav",
        tmp_path,
        workspace_dir=ws,
        mood="vui_nhon",
        seed=7,
        out_info=info1,
    )
    picked.append(str(info1["bgm_track"]))

    info2: dict = {}
    mix_voice_and_bgm_playlist(
        voice_wav,
        lib,
        "track_a",
        3.0,
        tmp_path / "out2.wav",
        tmp_path,
        workspace_dir=ws,
        mood="vui_nhon",
        seed=7,
        out_info=info2,
    )
    picked.append(str(info2["bgm_track"]))

    assert picked == ["track_a.wav", "track_b.wav"]
    assert info1["lufs"] == -14.0


def test_render_chat_video_preserves_sfx_gains():
    from hbt.chatting import render as chat_render

    src = inspect.getsource(chat_render)
    assert "-8.0" in src
    assert "-5.5" in src
    assert "-7.0" in src


def test_render_final_wires_clean_outro_publish_kit_and_thumbnail_pro(tmp_path: Path, monkeypatch):
    from hbt.shared.ffmpeg_utils import MediaInfo

    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    brand = tmp_path / "brand"
    (lib / "backgrounds").mkdir(parents=True)
    (lib / "music").mkdir(parents=True)
    (lib / "sfx").mkdir(parents=True)
    (brand / "outro").mkdir(parents=True)
    outro_src = brand / "outro" / "outro_4s_60fps.mp4"
    outro_src.write_bytes(b"fake-outro-mp4")

    slug = "chat-wave3-unit"
    doc = _sample_chat_doc()
    save_chat(ws, slug, doc)
    save_source(
        ws,
        slug,
        {
            "title": doc.title,
            "body": "Nội dung gốc Reddit",
            "source_url": "https://www.reddit.com/r/AITAH/comments/abc123/test/",
        },
    )

    # Pre-seed cached TTS wavs so synthesize_chat_voices uses zero external TTS
    synthesize_chat_voices(ws, slug, doc, _SilentVoice())

    calls: list[tuple[str, dict]] = []

    def _fake_ffmpeg(args, **_kw):
        out_p = Path(str(args[-1]))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(b"mock-mp4-" + b"x" * 2048)

    def _fake_concat(clips, out_mp4, **_kw):
        Path(out_mp4).write_bytes(b"mock-concat-mp4-" + b"x" * 2048)
        calls.append(("concat", {"n": len(clips)}))
        return Path(out_mp4)

    def _fake_norm_outro(src, out_mp4, **kw):
        calls.append(("normalize_outro_clip", kw))
        Path(out_mp4).write_bytes(b"mock-norm-outro")
        return Path(out_mp4)

    def _fake_outro_audio(_voice, out, _wdir, **kw):
        calls.append(("build_outro_audio_48k", kw))
        _make_wav(Path(out), dur_s=4.0, rate=48000)
        return -14.0

    def _fake_join_audio(body, outro, out, **kw):
        calls.append(("join_audio_48k", kw))
        _make_wav(Path(out), dur_s=24.0, rate=48000)
        return 24.0

    def _fake_extract(video, ts, *, width=1080, height=1920, **_kw):
        import numpy as np

        arr = np.zeros((height, width, 3), dtype=np.uint8)
        arr[:, :] = (42, 68, 128)
        return arr

    monkeypatch.setattr("hbt.chatting.render.run_ffmpeg_low_prio", _fake_ffmpeg)
    monkeypatch.setattr("hbt.chatting.render.concat_video_clips_copy", _fake_concat)
    monkeypatch.setattr("hbt.chatting.render.normalize_outro_clip", _fake_norm_outro)
    monkeypatch.setattr("hbt.chatting.render.build_outro_audio_48k", _fake_outro_audio)
    monkeypatch.setattr("hbt.chatting.render.join_audio_48k", _fake_join_audio)

    def _fake_mix_bgm(*a, **kw):
        target = Path(kw.get("out_wav") if "out_wav" in kw else a[4])
        _make_wav(target, dur_s=20.0, rate=48000)
        if isinstance(kw.get("out_info"), dict):
            kw["out_info"]["lufs"] = -14.0
            kw["out_info"]["bgm_track"] = "track_a.wav"
        return target

    monkeypatch.setattr("hbt.chatting.render.mix_voice_and_bgm_playlist", _fake_mix_bgm)
    monkeypatch.setattr(
        "hbt.chatting.render.probe_media_info",
        lambda p: MediaInfo(duration_s=20.0, width=1080, height=1920),
    )
    monkeypatch.setattr(
        "hbt.chatting.render.measure_loudness_lufs",
        lambda _p: {"input_i": -14.05, "input_tp": -1.5},
    )
    monkeypatch.setattr("hbt.chatting.packaging.extract_frame_rgb", _fake_extract)

    out_mp4 = render_chat_video(
        ws,
        slug,
        doc,
        _SilentVoice(),
        lib,
        brand,
        preview=False,
        outro=True,
        use_llm_publish_kit=False,
    )

    renders_dir = out_mp4.parent
    assert out_mp4.is_file()
    assert any(c[0] == "normalize_outro_clip" and c[1].get("trim_start_s") == 0.12 for c in calls)
    assert any(c[0] == "build_outro_audio_48k" for c in calls)
    assert any(c[0] == "join_audio_48k" and c[1].get("crossfade_s") == 0.0 for c in calls)

    pub_txt = renders_dir / "publish.txt"
    pub_json = renders_dir / "publish_kit.json"
    c9 = renders_dir / "cover_9x16.jpg"
    y3 = renders_dir / "youtube_3x2.jpg"
    meta_file = renders_dir / "meta.json"
    assert pub_txt.is_file()
    assert "[TikTok]" in pub_txt.read_text(encoding="utf-8")
    assert "[YouTube Shorts]" in pub_txt.read_text(encoding="utf-8")
    assert pub_json.is_file()
    kit_payload = json.loads(pub_json.read_text(encoding="utf-8"))
    assert len(kit_payload["titles"]) == 3
    assert c9.is_file()
    assert y3.is_file()
    with Image.open(c9) as im9:
        assert im9.size == (1080, 1920)
    with Image.open(y3) as im3:
        assert im3.size == (1080, 720)
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["outro"] is True
    assert meta["lufs"] == -14.05
    assert meta["cover_9x16"] == "cover_9x16.jpg"
    assert meta["youtube_3x2"] == "youtube_3x2.jpg"

    # Preview phai bo qua outro va khong tao anh bia moi
    c9.unlink()
    y3.unlink()
    render_chat_video(
        ws,
        slug,
        doc,
        _SilentVoice(),
        lib,
        brand,
        preview=True,
        use_llm_publish_kit=False,
    )
    assert not c9.exists()
    assert not y3.exists()


def test_custom_cover_priority_and_peak_index(tmp_path: Path):
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    slug = "chat-custom-cover"
    proj_dir = ws / "chatting" / slug
    media_dir = proj_dir / "media"
    media_dir.mkdir(parents=True)
    custom_img = media_dir / "custom_cover.jpg"
    Image.new("RGB", (1080, 1920), (200, 40, 40)).save(custom_img)

    doc = _sample_chat_doc(custom_cover="media/custom_cover.jpg")
    save_chat(ws, slug, doc)

    assert pick_peak_message_index(doc) in (3, 7)
    primary, secondary = resolve_chatting_thumbnail_sources(ws, slug, doc, lib, proj_dir / "build")
    assert primary.resolve() == custom_img.resolve()
    assert secondary is not None and secondary.is_file()


def test_radar_reddit_parser_and_offline_topic_fallback():
    sample_reddit = {
        "data": {
            "children": [
                {
                    "data": {
                        "id": "nsfw1",
                        "over_18": True,
                        "stickied": False,
                        "author": "user1",
                        "title": "Adult thread that should be filtered out completely",
                        "selftext": "Too explicit for short video.",
                        "subreddit": "confessions",
                    }
                },
                {
                    "data": {
                        "id": "short1",
                        "over_18": False,
                        "stickied": False,
                        "author": "AutoModerator",
                        "title": "Rules post",
                        "selftext": "Short body",
                        "subreddit": "AITAH",
                    }
                },
                {
                    "data": {
                        "id": "good1",
                        "over_18": False,
                        "stickied": False,
                        "author": "coworker_throwaway",
                        "title": "AITAH for refusing to cover my boss shift on Sunday night?",
                        "selftext": (
                            "My manager texted me at 11 PM expecting me to open the store "
                            "even though I was already out of town."
                        ),
                        "subreddit": "AITAH",
                        "permalink": "/r/AITAH/comments/good1/boss_shift/",
                        "ups": 420,
                        "num_comments": 85,
                    }
                },
            ]
        }
    }
    mock_reddit = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=sample_reddit))
    )
    cands = fetch_reddit_hot_candidates(client=mock_reddit, limit=15)
    assert len(cands) == 1
    assert cands[0]["id"] == "good1"
    assert "r/AITAH" in cands[0]["source_credit"]

    fake_llm_body = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "ideas": [
                                        {
                                            "title": "Sếp nhắn 11h đêm đòi trực thay",
                                            "hook": (
                                                "11h đêm sếp nhắn ngọt như mía lùi rồi chốt ca 6h"
                                            ),
                                            "premise": (
                                                "Nhân viên đang về quê thì sếp nhắn nhờ mở cửa"
                                                " hàng gấp."
                                            ),
                                            "suggested_characters": ["Tôi", "Sếp Minh"],
                                            "platform_hint": "messenger",
                                            "source_index": 0,
                                        }
                                    ]
                                },
                                ensure_ascii=False,
                            )
                        }
                    ]
                }
            }
        ]
    }
    mock_llm = httpx.MockTransport(lambda _req: httpx.Response(200, json=fake_llm_body))
    res = discover_chat_ideas(
        source="reddit",
        use_llm=True,
        reddit_client=httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=sample_reddit))
        ),
        llm_transport=mock_llm,
    )
    assert res["ok"] is True
    assert res["fallback"] is False
    assert len(res["ideas"]) == 1
    assert "AITAH" in res["ideas"][0]["source_credit"]

    # Offline fallback theo chu de
    res_off = discover_chat_ideas(source="topic", topic_hint="cong_so", use_llm=False)
    assert res_off["ok"] is True
    assert res_off["fallback"] is True
    assert len(res_off["ideas"]) == 5


def test_wave3_chatting_api_endpoints(tmp_path: Path, monkeypatch):
    ws = tmp_path / "workspace"
    monkeypatch.setenv("WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("CHATTING_FAKE_LLM", "1")
    app = create_app()
    client = TestClient(app)

    slug = "chat-api-wave3"
    doc = _sample_chat_doc()
    save_chat(ws, slug, doc)
    save_source(ws, slug, {"title": doc.title, "body": "Bài gốc test API"})

    # 1. Story Radar endpoint
    disc_res = client.post(
        "/api/chatting/discover",
        json={"source": "topic", "topic_hint": "tinh_cam", "limit": 5},
    )
    assert disc_res.status_code == 200
    assert len(disc_res.json()["ideas"]) == 5

    # 2. Publish Kit GET & POST
    kit_get = client.get(f"/api/chatting/{slug}/publish-kit")
    assert kit_get.status_code == 200
    assert len(kit_get.json()["publish_kit"]["titles"]) == 3

    kit_post = client.post(f"/api/chatting/{slug}/publish-kit", json={"use_llm": False})
    assert kit_post.status_code == 200
    assert (ws / "chatting" / slug / "renders" / "publish.txt").is_file()
    assert (ws / "chatting" / slug / "renders" / "publish_kit.json").is_file()

    # 3. Thumbnail Pro GET & POST across all 3 presets
    thumb_get = client.get(f"/api/chatting/{slug}/thumbnail-pro")
    assert thumb_get.status_code == 200
    assert set(thumb_get.json()["presets"]) == {
        "editorial_hook",
        "red_spotlight",
        "split_contrast",
    }

    for preset in ("editorial_hook", "red_spotlight", "split_contrast"):
        th_post = client.post(
            f"/api/chatting/{slug}/thumbnail-pro",
            json={"preset": preset, "hook_text": "Nhắn nhầm file cho sếp"},
        )
        assert th_post.status_code == 200
        payload = th_post.json()
        assert payload["preset"] == preset
        c9_res = client.get(payload["cover_9x16_url"])
        y3_res = client.get(payload["youtube_3x2_url"])
        assert c9_res.status_code == 200
        assert y3_res.status_code == 200
