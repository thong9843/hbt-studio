"""Kiểm thử Wave 2 PostV (100% mocked, không gọi mạng trong CI)."""

from __future__ import annotations

import json
import shutil
import wave
from pathlib import Path

import pytest
from PIL import Image

from hbt.config import Settings
from hbt.pipeline.render import RenderOptions
from hbt.postv import audio as postv_audio
from hbt.postv import cardfx
from hbt.postv import render as R
from hbt.sensitive import SensitiveWords
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP
from hbt.shared.publish_kit import PublishKit
from tests.helpers import write_wav
from tests.test_api import client  # noqa: F401


def _dummy_asset(tmp_path: Path) -> cardfx.CardAsset:
    p0 = tmp_path / "card_00.png"
    p1 = tmp_path / "card_01.png"
    Image.new("RGBA", (200, 120), (255, 255, 255, 255)).save(p0)
    Image.new("RGBA", (200, 120), (250, 250, 250, 255)).save(p1)
    return cardfx.CardAsset(states=[(p0, 0.0), (p1, 0.3)], x=72, y=282, w=200, h=120)


def test_plan_compose_chunks_splits_at_events_and_caps_max_duration(tmp_path: Path) -> None:
    asset = _dummy_asset(tmp_path)
    cards = [
        (
            tmp_path / "c0.ffconcat",
            asset,
            cardfx.CardSpan("post", None, 0.0, 10.0),
            {"seconds": 10.0},
        ),
        (
            tmp_path / "c1.ffconcat",
            asset,
            cardfx.CardSpan("comment", "c1", 10.0, 20.0),
            {"seconds": 10.0},
        ),
    ]
    memes = [(tmp_path / "m.mp4", 13.5, 2.5, "bottom_right", 0.0, False)]
    chunks = R._plan_compose_chunks(frames=1200, fps=60, cards=cards, memes=memes)

    assert chunks[0][0] == 0
    assert chunks[-1][1] == 1200
    assert sum(b - a for a, b in chunks) == 1200
    for a, b in chunks:
        assert (b - a) / 60.0 <= R.POSTV_CHUNK_MAX_S + 1e-6
    starts = {a for a, _ in chunks}
    assert 600 in starts
    assert round(13.5 * 60) in starts


def test_compose_postv_chunked_uses_clamps_outro_trim_and_copy_mux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_cmds: list[list[str]] = []
    outro_calls: list[dict] = []
    concat_calls: list[list[Path]] = []

    def fake_run(cmd, total, on_frac, partial):
        captured_cmds.append([str(a) for a in cmd])
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"mp4")

    def fake_norm_outro(src, out_mp4, **kwargs):
        outro_calls.append({"src": src, "out_mp4": out_mp4, **kwargs})
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(b"outro")
        return out_mp4

    def fake_concat(clips, out_mp4, **kwargs):
        concat_calls.append(list(clips))
        out_mp4.write_bytes(b"video_only")
        return out_mp4

    monkeypatch.setattr(R, "_run_with_progress", fake_run)
    monkeypatch.setattr(R, "normalize_outro_clip", fake_norm_outro)
    monkeypatch.setattr(R, "concat_video_clips_copy", fake_concat)
    monkeypatch.setattr(R, "_probe_video_dur_safe", lambda _p, default=3.0: 12.0)

    asset = _dummy_asset(tmp_path)
    span0 = cardfx.CardSpan("post", None, 0.0, 4.0, True, True)
    span1 = cardfx.CardSpan("comment", "c1", 4.0, 8.0, False, False)
    tpl = {
        "anim": {
            "smooth": {"in": 0.3, "change": 0.25, "out": 0.25, "slide": 24},
            "bounce": {"duration": 0.3},
        }
    }
    t0 = cardfx.card_timing(span0, tpl, "smooth", 8.0)
    t1 = cardfx.card_timing(span1, tpl, "smooth", 8.0)
    cards = [
        (tmp_path / "c0.ffconcat", asset, span0, t0),
        (tmp_path / "c1.ffconcat", asset, span1, t1),
    ]

    bg = tmp_path / "bg.mp4"
    aud = tmp_path / "aud.wav"
    outro = tmp_path / "outro_4s_60fps.mp4"
    cap = tmp_path / "cap.ffconcat"
    out = tmp_path / "out.mp4"
    for f in (bg, aud, outro):
        f.write_bytes(b"x")
    p_cap = tmp_path / "cap0.png"
    Image.new("RGBA", (100, 40), (0, 0, 0, 0)).save(p_cap)
    cap.write_text(
        f"ffconcat version 1.0\nfile '{p_cap.as_posix()}'\nduration 8.000000\n"
        f"file '{p_cap.as_posix()}'\n",
        encoding="utf-8",
    )

    R.compose_postv(
        bg=bg,
        caption_concat=cap,
        caption_y=1220,
        cards=cards,
        tpl={"card": {"x": 72, "top": 282, "w": 936}},
        fps=60,
        width=1080,
        height=1920,
        frames=480,
        outro_clip=outro,
        audio_wav=aud,
        out_seconds=12.0,
        preset="veryfast",
        crf=22,
        audio_bitrate="192k",
        out=out,
        on_frac=lambda _f: None,
    )

    assert len(outro_calls) == 1
    assert outro_calls[0]["trim_start_s"] == pytest.approx(0.12)
    assert outro_calls[0]["duration_s"] == pytest.approx(4.0)
    assert len(concat_calls) == 1 and len(concat_calls[0]) == 3

    # 2 chunk commands + 1 final mux command
    assert len(captured_cmds) == 3
    for chunk_cmd in captured_cmds[:2]:
        for tok in FFMPEG_RESOURCE_CLAMP:
            assert tok in chunk_cmd
        x264_p = chunk_cmd[chunk_cmd.index("-x264-params") + 1]
        assert x264_p.startswith("threads=2:lookahead_threads=1")
        assert chunk_cmd[chunk_cmd.index("-video_track_timescale") + 1] == "15360"
        assert "-an" in chunk_cmd

    mux_cmd = captured_cmds[-1]
    assert mux_cmd[mux_cmd.index("-c:v") + 1] == "copy"
    assert mux_cmd[mux_cmd.index("-ar") + 1] == "48000"
    assert "aresample=48000" in mux_cmd[mux_cmd.index("-af") + 1]
    assert "-shortest" not in mux_cmd


def _setup_mocked_postv_project(tmp_path: Path):
    ws = tmp_path / "workspace"
    pdir = ws / "projects" / "demo-wave2"
    pdir.mkdir(parents=True)
    (pdir / "media").mkdir()
    img_path = pdir / "media" / "hero.png"
    Image.new("RGB", (800, 1000), (45, 90, 140)).save(img_path)
    write_wav(
        pdir / "voice.wav",
        [("gap", 0.2), ("tone", 1.0), ("gap", 0.6), ("tone", 1.0), ("gap", 0.3)],
    )

    project = {
        "version": 1,
        "kind": "postv",
        "slug": "demo-wave2",
        "title": "Bài viết Wave 2",
        "series": "Hay Biết Tuốt",
        "source": {"url": "https://www.threads.net/@tacgia/post/W2", "note": ""},
        "post": {
            "handle": "tacgia",
            "age": "1 giờ",
            "text": "Đoạn nội dung bài viết có từ nhạy cảm đéo ở cuối.",
            "likes": 500,
            "media": ["media/hero.png"],
        },
        "comments": [
            {"id": "c1", "handle": "ban_doc", "text": "Bình luận thử nghiệm", "likes": 40}
        ],
        "segments": [
            {"role": "post", "voice": "Đoạn nội dung bài viết hay."},
            {"role": "comment", "ref": "c1", "voice": "Thằng đó đéo biết gì."},
        ],
        "voice": {"engine": "file", "file": "voice.wav"},
        "settings": {"fps": 60, "aligner": "silence", "outro": False, "captions": True},
        "publish": {"hook": "Xin chào", "hashtags": ["demo"]},
    }
    (pdir / "project.json").write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")

    lib = tmp_path / "library"
    (lib / "backgrounds").mkdir(parents=True)
    (lib / "backgrounds" / "index.json").write_text(
        json.dumps(
            [
                {
                    "id": "bg1",
                    "title": "Parkour 01",
                    "file": "bg1.mp4",
                    "duration": 20.0,
                    "width": 1080,
                    "height": 1920,
                    "fps": 60,
                }
            ]
        ),
        encoding="utf-8",
    )
    (lib / "backgrounds" / "bg1.mp4").write_bytes(b"bg")
    (lib / "outro").mkdir(parents=True)
    write_wav(lib / "outro" / "voice.wav", [("tone", 2.0, 0.4)])
    brand = tmp_path / "brand"
    (brand / "outro").mkdir(parents=True)
    (brand / "outro" / "outro_4s_60fps.mp4").write_bytes(b"outro")
    Image.new("RGBA", (64, 64), (255, 255, 255, 255)).save(brand / "hbt-logo-mark.png")
    return ws, pdir, lib, brand


def test_render_postv_wires_publish_kit_thumbnail_pro_censor_and_db_in_final_vs_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, pdir, lib, brand = _setup_mocked_postv_project(tmp_path)
    assets_dir = tmp_path / "assets"

    settings = Settings(
        workspace_dir=ws,
        library_dir=lib,
        assets_dir=assets_dir,
        models_dir=tmp_path / "models",
        whisper_model="small",
        whisper_device="cpu",
        default_fps=60,
    )
    monkeypatch.setattr(R, "load_settings", lambda: settings)
    monkeypatch.setattr(R, "media_duration", lambda _p: 6.0)
    monkeypatch.setattr(
        R,
        "probe",
        lambda _p: {
            "streams": [
                {"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "60/1"},
                {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000"},
            ],
            "format": {"duration": "6.0"},
        },
    )
    monkeypatch.setattr(R, "measure_loudness_lufs", lambda _p: {"input_i": -14.05})
    monkeypatch.setattr(
        R.bgbuild,
        "build_background",
        lambda *a, **kw: Path(a[6]).write_bytes(b"bg"),
    )
    monkeypatch.setattr(R._postv_audio, "prep_postv_voice_48k", lambda s, d: shutil.copy2(s, d))

    mix_calls: list[dict] = []
    monkeypatch.setattr(R.censorfx, "mute_voice", lambda _s, d, _w: Path(d).write_bytes(b"muted"))
    bleep_file = pdir / "build" / "bleep_0.wav"
    monkeypatch.setattr(
        R.censorfx,
        "bleep_sfx",
        lambda windows, _bd: [(bleep_file, w.start, 0.35) for w in windows],
    )

    def fake_mix(voice_wav, bgm_wav, total_duration, out_wav, **kwargs):
        mix_calls.append({"voice_wav": voice_wav, "sfx": kwargs.get("sfx", [])})
        Path(out_wav).write_bytes(b"mix")
        return -14.0

    monkeypatch.setattr(R._postv_audio, "mix_postv_audio_48k", fake_mix)
    monkeypatch.setattr(
        R._postv_audio,
        "trim_postv_preview_audio_48k",
        lambda _s, _sec, d: Path(d).write_bytes(b"prev"),
    )
    monkeypatch.setattr(
        R,
        "compose_postv",
        lambda **kw: (
            kw["out"].write_bytes(b"mp4"),
            kw["out"].with_name("compose.txt").write_text("ok", encoding="utf-8"),
        ),
    )

    kit_calls: list[bool] = []

    def fake_build_kit(project, **kwargs):
        kit_calls.append(bool(kwargs.get("use_llm")))
        return PublishKit(
            titles=["Tiêu đề A", "Tiêu đề B", "Tiêu đề C"],
            description="Mô tả ngắn gọn chuẩn SEO. Theo dõi kênh ngay!",
            hashtags=["#postv", "#threads", "#thuvi", "#giaitri", "#haybiettuot"],
            pinned_comment="Bạn thấy sao về câu chuyện này?",
            thumbnail_hook="Sự thật ít ai ngờ",
            source="offline_fallback",
            source_credit="Credit: @tacgia",
            source_url="https://www.threads.net/@tacgia/post/W2",
        )

    monkeypatch.setattr(R.publish, "build_postv_publish_kit", fake_build_kit)
    words = SensitiveWords.model_validate(
        {"categories": [{"id": "tuc", "label": "Tục", "level": "block", "words": ["đéo"]}]}
    )

    # 1. Xem nhanh 10s (preview=True, preview_seconds=5.0) -> bỏ qua Thumbnail Pro
    monkeypatch.setattr(
        R,
        "probe",
        lambda _p: {
            "streams": [
                {"codec_type": "video", "width": 540, "height": 960, "r_frame_rate": "30/1"},
                {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000"},
            ],
            "format": {"duration": "5.0"},
        },
    )
    res_prev = R.render_postv(
        pdir,
        RenderOptions(
            preview=True, preview_seconds=5.0, library_dir=lib, brand_dir=brand, job_id="j-prev"
        ),
        censor_words=words,
    )
    assert res_prev.cover is None and res_prev.youtube_cover is None
    assert kit_calls[-1] is False
    assert (res_prev.job_dir / "publish_kit.json").is_file()

    # 2. Bản đẹp (final) -> Thumbnail Pro, Publish Kit Pro, bíp 1kHz + làm mờ, meta & studio.db
    monkeypatch.setattr(
        R,
        "probe",
        lambda _p: {
            "streams": [
                {"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "60/1"},
                {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000"},
            ],
            "format": {"duration": "6.0"},
        },
    )
    res_final = R.render_postv(
        pdir,
        RenderOptions(preview=False, fps=60, library_dir=lib, brand_dir=brand, job_id="j-final"),
        censor_words=words,
        thumbnail_preset="red_spotlight",
    )
    assert kit_calls[-1] is True
    assert res_final.cover is not None and res_final.cover.is_file()
    assert res_final.youtube_cover is not None and res_final.youtube_cover.is_file()
    with Image.open(res_final.cover) as c9:
        assert c9.size == (1080, 1920)
    with Image.open(res_final.youtube_cover) as y3:
        assert y3.size == (1080, 720)

    pub_txt = res_final.publish.read_text(encoding="utf-8")
    assert "Nguồn: https://www.threads.net/@tacgia/post/W2" in pub_txt
    assert "[TikTok]" in pub_txt and "[YouTube Shorts]" in pub_txt and "[Ghi công]" in pub_txt
    assert (res_final.job_dir / "publish_kit.json").is_file()

    meta = json.loads((res_final.job_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["cover_9x16"] == "cover_9x16.jpg"
    assert meta["youtube_3x2"] == "youtube_3x2.jpg"
    assert meta["lufs"] == -14.05
    assert meta["aligner"] == "silence"
    assert meta["thumbnail_preset"] == "red_spotlight"

    # Kiểm tra che từ nhạy cảm (bíp 1 kHz + giọng muted + SRT ***)
    assert mix_calls[-1]["voice_wav"].name == "voice_censored.wav"
    assert any(
        p == bleep_file and vol == pytest.approx(0.35) for p, _at, vol in mix_calls[-1]["sfx"]
    )
    assert "***" in res_final.srt.read_text(encoding="utf-8")

    # Kiểm tra đồng bộ studio.db
    from hbt.shared.db.media_index import list_renders

    rows = list_renders(engine="postv", db_path=ws / "studio.db")
    assert len(rows) == 1 and rows[0]["slug"] == "demo-wave2"
    assert rows[0]["cover_path"].endswith("cover_9x16.jpg")


def test_postv_api_thumbnail_pro_and_publish_kit_presets_and_custom_cover(client) -> None:  # noqa: F811
    r = client.post("/api/projects", json={"title": "PostV API Pro", "kind": "postv"})
    assert r.status_code == 201
    slug = r.json()["slug"]
    proj = client.get(f"/api/projects/{slug}").json()
    proj["post"]["text"] = "Bài viết thú vị kiểm tra API Publish Kit và Thumbnail Pro."
    proj["post"]["handle"] = "tacgia_api"
    proj["thumbnail"] = {"scene": 1, "lines": ["TIÊU ĐỀ", "TỰ CHỌN"]}
    assert client.put(f"/api/projects/{slug}", json=proj).status_code == 200

    # Tải ảnh bìa riêng lên để kiểm tra giữ tương thích ngược
    buf_path = client.tmp / "custom_cover.png"
    Image.new("RGB", (1080, 1920), (30, 80, 120)).save(buf_path)
    up = client.post(
        f"/api/projects/{slug}/assets",
        data={"kind": "cover"},
        files={"file": ("cover.png", buf_path.read_bytes(), "image/png")},
    )
    assert up.status_code == 200

    pk = client.post(f"/api/projects/{slug}/postv/publish-kit", json={"use_llm": False})
    assert pk.status_code == 200, pk.text
    pk_data = pk.json()
    assert len(pk_data["publish_kit"]["titles"]) == 3
    assert "[TikTok]" in pk_data["publish_text"]

    for preset in ("editorial_hook", "red_spotlight", "split_contrast"):
        th = client.post(
            f"/api/projects/{slug}/postv/thumbnail-pro",
            json={"preset": preset},
        )
        assert th.status_code == 200, th.text
        body = th.json()
        assert body["preset"] == preset
        assert body["cover_9x16_url"].startswith("/api/files/")
        assert body["youtube_3x2_url"].startswith("/api/files/")

    got_th = client.get(f"/api/projects/{slug}/postv/thumbnail-pro")
    assert got_th.status_code == 200
    assert got_th.json()["preset"] == "split_contrast"
    assert got_th.json()["cover_9x16_url"] is not None


def test_pick_default_bgm_freshness_memory_avoids_consecutive_repeat(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    ws = tmp_path / "workspace"
    mdir = lib / "music"
    mdir.mkdir(parents=True)
    ws.mkdir(parents=True)
    for name in ("track_a.wav", "track_b.wav"):
        with wave.open(str(mdir / name), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 16000)

    first = postv_audio.pick_default_bgm(lib, workspace_dir=ws, record_usage=True)
    second = postv_audio.pick_default_bgm(lib, workspace_dir=ws, record_usage=True)
    assert first is not None and second is not None
    assert first.path.name != second.path.name
