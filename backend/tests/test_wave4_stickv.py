"""Kiểm thử Wave 4 (StickV): dedupe toàn video, Flux sạch chữ, audio 48kHz/outro & packaging."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path
from unittest.mock import patch

import httpx
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from hbt.config import Settings
from hbt.main import create_app
from hbt.shared.online_sources.reference_images import (
    clear_reference_image_cache,
    normalize_wikimedia_series_key,
    sanitize_editorial_flux_prompt,
)
from hbt.stickv.audio import auto_resolve_mood_bgm, mix_stickv_audio
from hbt.stickv.llm import _NO_TEXT_IMAGE_DIRECTIVE
from hbt.stickv.models import StickvBeat
from hbt.stickv.packaging import (
    build_stickv_publish_kit,
    generate_stickv_thumbnails,
    pick_stickv_thumbnail_sources,
)
from hbt.stickv.render import (
    _new_used_visuals_tracker,
    _resolve_beat_visual_image,
    render_stickv,
)
from hbt.stickv.storage import create_stickv_project, stickv_project_dir


def _pattern_jpg_bytes(seed: int, size: tuple[int, int] = (640, 480)) -> bytes:
    """Sinh ảnh JPEG có kết cấu phân biệt dHash rõ ràng theo `seed`."""
    rng = np.random.default_rng(seed)
    w, h = size
    base = np.zeros((h, w, 3), dtype=np.uint8)
    base[..., 0] = int(40 + (seed * 53) % 180)
    base[..., 1] = int(60 + (seed * 97) % 160)
    base[..., 2] = int(80 + (seed * 37) % 150)
    im = Image.fromarray(base, mode="RGB")
    draw = ImageDraw.Draw(im)
    for k in range(6):
        x0 = int(rng.integers(20, w - 120))
        y0 = int(rng.integers(20, h - 120))
        x1 = x0 + int(rng.integers(60, 140))
        y1 = y0 + int(rng.integers(60, 140))
        col = tuple(int(c) for c in rng.integers(10, 245, size=3))
        if (seed + k) % 2 == 0:
            draw.rectangle((x0, y0, x1, y1), fill=col)
        else:
            draw.ellipse((x0, y0, x1, y1), fill=col)
    buf = io.BytesIO()
    try:
        im.save(buf, format="JPEG", quality=92)
    finally:
        im.close()
    return buf.getvalue()


def _write_silent_wav(path: Path, *, sr: int = 48000, duration_s: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = max(1, int(round(sr * duration_s)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00\x00\x00" * n)
    return path


def test_full_video_image_dedupe_prevents_non_adjacent_and_burst_collisions(
    tmp_path: Path, monkeypatch
) -> None:
    """b001 & b004 (cách xa nhau) trùng URL / seri / SHA-1 / dHash -> b004 phải đổi ảnh khác."""
    clear_reference_image_cache()
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    pdir = ws / "stickv" / "area-51-demo"
    pdir.mkdir(parents=True, exist_ok=True)
    lib.mkdir(parents=True, exist_ok=True)

    stem_a, art_a, burst_a = normalize_wikimedia_series_key(
        "File:Area_51_Gate_DSC_0012.jpg", "U.S. Air Force"
    )
    stem_b, art_b, burst_b = normalize_wikimedia_series_key(
        "File:Area_51_Gate_DSC_0013.jpg", "U.S. Air Force"
    )
    assert stem_a == stem_b and art_a == art_b and burst_a and burst_b

    img1_bytes = _pattern_jpg_bytes(101)
    img2_bytes = _pattern_jpg_bytes(202)
    img3_bytes = _pattern_jpg_bytes(303)
    img4_bytes = _pattern_jpg_bytes(404)

    pages_b001 = {
        "1": {
            "pageid": 1,
            "title": "File:Area_51_aerial_desert_DSC_0012.jpg",
            "imageinfo": [
                {
                    "url": "https://img.test/area51_gate_12.jpg",
                    "width": 1200,
                    "height": 800,
                    "mime": "image/jpeg",
                    "extmetadata": {"Artist": {"value": "U.S. Air Force"}},
                }
            ],
        }
    }
    pages_b002 = {
        "2": {
            "pageid": 2,
            "title": "File:Lockheed_U2_spy_plane_dragon_lady.jpg",
            "imageinfo": [
                {
                    "url": "https://img.test/u2.jpg",
                    "width": 1200,
                    "height": 800,
                    "mime": "image/jpeg",
                }
            ],
        }
    }
    pages_b003 = {
        "3": {
            "pageid": 3,
            "title": "File:Nevada_dry_lake_Groom_Lake.jpg",
            "imageinfo": [
                {
                    "url": "https://img.test/desert.jpg",
                    "width": 1200,
                    "height": 800,
                    "mime": "image/jpeg",
                }
            ],
        }
    }
    pages_b004 = {
        "4": {
            "pageid": 4,
            "title": "File:Area_51_aerial_desert_DSC_0013.jpg",
            "imageinfo": [
                {
                    "url": "https://img.test/area51_gate_12.jpg",
                    "width": 1200,
                    "height": 800,
                    "mime": "image/jpeg",
                    "extmetadata": {"Artist": {"value": "U.S. Air Force"}},
                }
            ],
        },
        "5": {
            "pageid": 5,
            "title": "File:Area_51_border_warning_fence_Nevada.jpg",
            "imageinfo": [
                {
                    "url": "https://img.test/area51_fence_clean.jpg",
                    "width": 1200,
                    "height": 800,
                    "mime": "image/jpeg",
                    "extmetadata": {"Artist": {"value": "Nevada Archive"}},
                }
            ],
        },
    }

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "commons.wikimedia.org" in u:
            gsr = req.url.params.get("gsrsearch", "").lower()
            if "aerial" in gsr:
                return httpx.Response(200, json={"query": {"pages": pages_b001}})
            if "lockheed" in gsr:
                return httpx.Response(200, json={"query": {"pages": pages_b002}})
            if "dry lake" in gsr:
                return httpx.Response(200, json={"query": {"pages": pages_b003}})
            return httpx.Response(200, json={"query": {"pages": pages_b004}})
        if "area51_gate_12" in u:
            return httpx.Response(200, content=img1_bytes)
        if "u2.jpg" in u:
            return httpx.Response(200, content=img2_bytes)
        if "desert.jpg" in u:
            return httpx.Response(200, content=img3_bytes)
        if "area51_fence_clean" in u:
            return httpx.Response(200, content=img4_bytes)
        return httpx.Response(404)

    real_client_cls = httpx.Client
    monkeypatch.setattr(
        "hbt.shared.online_sources.reference_images.httpx.Client",
        lambda *a, **kw: (
            real_client_cls(transport=httpx.MockTransport(handler))
            if not kw.get("transport")
            else real_client_cls(*a, **kw)
        ),
    )

    beats = [
        StickvBeat(
            id="b001",
            narration="Khu vực 51 trên bản đồ sa mạc Nevada.",
            prop_query="Area 51 aerial desert",
            beat_entity_en="Area 51",
            visual_mode="real_photo",
        ),
        StickvBeat(
            id="b002",
            narration="Máy bay do thám Lockheed U-2 từng thử nghiệm tại đây.",
            prop_query="Lockheed U-2 spy plane",
            beat_entity_en="Lockheed U-2",
            visual_mode="real_photo",
        ),
        StickvBeat(
            id="b003",
            narration="Hồ muối khô rộng lớn giữa sa mạc Nevada.",
            prop_query="Nevada dry lake Groom Lake",
            beat_entity_en="Groom Lake",
            visual_mode="real_photo",
        ),
        StickvBeat(
            id="b004",
            narration="Hàng rào cảnh báo khu vực 51 canh phòng nghiêm ngặt.",
            prop_query="Area 51 border warning fence",
            beat_entity_en="Area 51 border",
            visual_mode="real_photo",
        ),
    ]

    tracker = _new_used_visuals_tracker()
    vs_log: list[dict] = []
    for b in beats:
        img, _src = _resolve_beat_visual_image(
            b,
            project_dir=pdir,
            library_dir=lib,
            accent=(217, 35, 46, 255),
            primary_entity_en="Area 51",
            ai_photo_budget=[10],
            visual_sources_log=vs_log,
            used_visuals=tracker,
        )
        assert img is not None
        img.close()

    assert len(vs_log) == 4
    hashes = {row["sha1"] for row in vs_log}
    paths = {Path(row["path"]).resolve() for row in vs_log}
    assert len(hashes) == 4
    assert len(paths) == 4
    assert vs_log[0]["sha1"] != vs_log[3]["sha1"]


def test_clean_flux_prompt_forbids_stamp_lettering_and_text() -> None:
    """Chỉ thị Flux 2D mới chặn triệt để chữ, con dấu văn bản và emblem text."""
    for token in (
        "no text",
        "no letters",
        "no typography",
        "no stamp lettering",
        "clean symbolic visual only",
    ):
        assert token in _NO_TEXT_IMAGE_DIRECTIVE.lower()

    cleaned = sanitize_editorial_flux_prompt(
        "A stack of official documents with red top secret stamps on a wooden desk",
        entity="CIA declassified documents",
    )
    low = cleaned.lower()
    assert "top secret stamp" not in low
    assert "wax seal emblem" in low
    assert "no text" in low and "no letters" in low and "no stamp lettering" in low


def test_stickv_audio_freshness_memory_and_48khz_two_pass(tmp_path: Path) -> None:
    """BGM FreshnessMemory tránh lặp bài chính; mix_stickv_audio đi qua master_loudnorm_48k."""
    lib = tmp_path / "library"
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    music_dir = lib / "music"
    music_dir.mkdir(parents=True, exist_ok=True)
    m1 = _write_silent_wav(music_dir / "lofi_chill_01.wav", sr=48000, duration_s=5.0)
    m2 = _write_silent_wav(music_dir / "lofi_chill_02.wav", sr=48000, duration_s=5.0)

    first = auto_resolve_mood_bgm(
        lib, 6.0, "curious_science", workspace_dir=ws, record_freshness=True
    )
    second = auto_resolve_mood_bgm(
        lib, 6.0, "curious_science", workspace_dir=ws, record_freshness=True
    )
    assert len(first) >= 1 and len(second) >= 1
    assert first[0].name != second[0].name
    assert {first[0].name, second[0].name} == {m1.name, m2.name}

    b1 = _write_silent_wav(tmp_path / "b1.wav", sr=24000, duration_s=1.2)
    out_wav = tmp_path / "mixed.wav"
    lufs_box: dict[str, float | None] = {}

    def fake_run_ff(cmd, *a, **kw):
        Path(cmd[-1]).parent.mkdir(parents=True, exist_ok=True)
        _write_silent_wav(Path(cmd[-1]), sr=48000, duration_s=1.2)

    with (
        patch("hbt.stickv.audio.run_ffmpeg", side_effect=fake_run_ff),
        patch(
            "hbt.stickv.audio.master_loudnorm_48k",
            side_effect=lambda _r, o, **_k: (
                _write_silent_wav(o, sr=48000, duration_s=1.2),
                -14.02,
            )[1],
        ) as mock_ln,
    ):
        mix_stickv_audio(
            beats=[StickvBeat(id="b1", narration="Xin chào.")],
            beat_wavs=[(b1, 1.2)],
            topic="science",
            library_dir=lib,
            assets_dir=tmp_path / "assets",
            out_wav=out_wav,
            music_mood="curious_science",
            workspace_dir=ws,
            record_freshness=True,
            lufs_out=lufs_box,
        )
    assert mock_ln.called
    assert lufs_box.get("lufs") == -14.02


def test_stickv_packaging_final_vs_preview_and_custom_cover_and_16_9(
    tmp_path: Path, monkeypatch
) -> None:
    """Bản đẹp xuất đủ Publish Kit + 2 bìa (16:9 & custom_cover); preview bỏ qua bìa & outro."""
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    assets = tmp_path / "assets"
    brand = tmp_path / "brand"
    ws.mkdir()
    lib.mkdir()
    assets.mkdir()
    brand.mkdir()
    monkeypatch.setenv("STICKV_FAKE_LLM", "1")

    # 1. Test 16:9 + custom_cover packaging helper
    proj169 = create_stickv_project(
        ws,
        title="Bí ẩn đại dương sâu",
        aspect="16:9",
        domain="cosmos_mystery",
        beats=[
            StickvBeat(id="b001", narration="Đại dương sâu hơn cả đỉnh Everest.", emotion="shock"),
            StickvBeat(id="b002", narration="Áp suất cực lớn ở đáy rãnh Mariana."),
        ],
    )
    pdir169 = stickv_project_dir(ws, proj169.slug)
    custom_jpg = pdir169 / "media" / "hero_cover.jpg"
    custom_jpg.parent.mkdir(parents=True, exist_ok=True)
    custom_jpg.write_bytes(_pattern_jpg_bytes(77, size=(1280, 720)))
    proj169 = proj169.model_copy(update={"custom_cover": "media/hero_cover.jpg"})

    pri, _sec = pick_stickv_thumbnail_sources(ws, proj169.slug, proj169, pdir169 / "build")
    assert pri.resolve() == custom_jpg.resolve()

    kit = build_stickv_publish_kit(proj169, use_llm=False)
    thumb_res = generate_stickv_thumbnails(
        ws,
        proj169.slug,
        proj169,
        brand,
        pdir169 / "renders",
        preset="split_contrast",
        publish_kit=kit,
    )
    assert thumb_res.cover_9x16.is_file() and thumb_res.youtube_3x2.is_file()
    with Image.open(thumb_res.cover_9x16) as im9, Image.open(thumb_res.youtube_3x2) as im3:
        assert im9.size == (1080, 1920)
        assert im3.size == (1080, 720)

    # 2. Test render_stickv final vs preview
    proj = create_stickv_project(
        ws,
        title="Bí ẩn Kim Tự Tháp",
        beats=[StickvBeat(id="b001", narration="Sự thật gây tò mò.", emotion="curious")],
    )
    pdir = stickv_project_dir(ws, proj.slug)

    def fake_synth(beats, audio_dir, **_kw):
        audio_dir.mkdir(parents=True, exist_ok=True)
        out = []
        for b in beats:
            wp = _write_silent_wav(audio_dir / f"{b.id}.wav", sr=24000, duration_s=1.5)
            out.append((wp, 1.5))
        return out

    def fake_mix(*, out_wav: Path, lufs_out=None, **_kw):
        _write_silent_wav(out_wav, sr=48000, duration_s=1.5)
        if lufs_out is not None:
            lufs_out["lufs"] = -14.01
        return out_wav

    def fake_stream_chunk(**kw):
        out_mp4 = kw["out_mp4"]
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(b"fake-chunk")
        return 60, 1.5, None

    def fake_ff(cmd, *a, **kw):
        out_f = Path(cmd[-1])
        out_f.parent.mkdir(parents=True, exist_ok=True)
        out_f.write_bytes(b"fake-video")

    with (
        patch("hbt.stickv.render.synth_stickv_beats_audio", side_effect=fake_synth),
        patch("hbt.stickv.render.mix_stickv_audio", side_effect=fake_mix),
        patch(
            "hbt.stickv.render.align_stickv_master_karaoke",
            return_value=({0: [("Sự", 0.2, 0.5)]}, {"method": "whisper"}),
        ),
        patch("hbt.stickv.render._stream_chunk_frames_to_ffmpeg", side_effect=fake_stream_chunk),
        patch("hbt.stickv.render._resolve_beat_visual_image", return_value=(None, "iconify")),
        patch("hbt.stickv.render.run_ffmpeg", side_effect=fake_ff),
        patch("hbt.stickv.render.media_duration", return_value=1.5),
        patch("hbt.stickv.render.measure_audio_duration", return_value=1.5),
        patch("hbt.stickv.render.measure_loudness_lufs", return_value={"input_i": -14.04}),
    ):
        # Preview: bỏ qua bìa & outro
        res_prev = render_stickv(
            proj,
            pdir,
            library_dir=lib,
            assets_dir=assets,
            brand_dir=brand,
            preview=True,
        )
        assert res_prev["preview"] is True
        assert not (pdir / "renders" / "cover_9x16.jpg").exists()
        assert not (pdir / "renders" / "youtube_3x2.jpg").exists()

        # Final: đủ publish.txt + publish_kit.json + cover_9x16.jpg + youtube_3x2.jpg + meta.json
        res_fin = render_stickv(
            proj,
            pdir,
            library_dir=lib,
            assets_dir=assets,
            brand_dir=brand,
            preview=False,
        )
        assert res_fin["aligner"] == "whisper"
        assert res_fin["lufs"] == -14.04
        renders_dir = pdir / "renders"
        assert (renders_dir / "publish.txt").is_file()
        assert (renders_dir / "publish_kit.json").is_file()
        assert (renders_dir / "cover_9x16.jpg").is_file()
        assert (renders_dir / "youtube_3x2.jpg").is_file()
        meta = json.loads((renders_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta["cover_9x16"] == "cover_9x16.jpg"
        assert meta["youtube_3x2"] == "youtube_3x2.jpg"
        assert meta["lufs"] == -14.04
        assert meta["aligner"] == "whisper"
        assert "publish_kit" in meta

    # Silent track trả input_i=-inf -> phải được chuẩn hóa thành None (hợp lệ JSON allow_nan=False)
    with (
        patch("hbt.stickv.render.synth_stickv_beats_audio", side_effect=fake_synth),
        patch(
            "hbt.stickv.render.mix_stickv_audio",
            side_effect=lambda *, out_wav, lufs_out=None, **_k: (
                _write_silent_wav(out_wav, sr=48000, duration_s=1.5),
                lufs_out.__setitem__("lufs", None) if lufs_out is not None else None,
                out_wav,
            )[-1],
        ),
        patch(
            "hbt.stickv.render.align_stickv_master_karaoke",
            return_value=({0: [("Sự", 0.2, 0.5)]}, {"method": "rms20_vn"}),
        ),
        patch("hbt.stickv.render._stream_chunk_frames_to_ffmpeg", side_effect=fake_stream_chunk),
        patch("hbt.stickv.render._resolve_beat_visual_image", return_value=(None, "iconify")),
        patch("hbt.stickv.render.run_ffmpeg", side_effect=fake_ff),
        patch("hbt.stickv.render.media_duration", return_value=1.5),
        patch("hbt.stickv.render.measure_audio_duration", return_value=1.5),
        patch("hbt.stickv.render.measure_loudness_lufs", return_value={"input_i": float("-inf")}),
    ):
        res_silent = render_stickv(
            proj,
            pdir,
            library_dir=lib,
            assets_dir=assets,
            brand_dir=brand,
            preview=False,
        )
        assert res_silent["lufs"] is None
        silent_meta_raw = (pdir / "renders" / "meta.json").read_text(encoding="utf-8")
        silent_meta = json.loads(silent_meta_raw)
        assert silent_meta["lufs"] is None
        json.dumps(silent_meta, allow_nan=False)


def test_stickv_api_publish_kit_and_thumbnail_pro_endpoints(tmp_path: Path, monkeypatch) -> None:
    """API /api/stickv/{slug}/publish-kit và thumbnail-pro (3 preset + renders static)."""
    monkeypatch.setenv("STICKV_FAKE_LLM", "1")
    app = create_app(
        Settings(
            workspace_dir=tmp_path / "workspace",
            library_dir=tmp_path / "library",
            assets_dir=tmp_path / "assets",
            whisper_model="small",
            whisper_device="cpu",
            default_fps=60,
        )
    )
    client = TestClient(app)

    r_create = client.post(
        "/api/stickv",
        json={
            "title": "Bí ẩn Sao Hỏa",
            "topic": "science",
            "domain": "cosmos_mystery",
            "beats": [
                {
                    "id": "b001",
                    "narration": "Sao Hỏa từng có đại dương cổ đại.",
                    "emotion": "curious",
                }
            ],
        },
    )
    assert r_create.status_code == 201
    slug = r_create.json()["project"]["slug"]

    r_pk_get = client.get(f"/api/stickv/{slug}/publish-kit")
    assert r_pk_get.status_code == 200
    assert len(r_pk_get.json()["publish_kit"]["titles"]) == 3

    r_pk_post = client.post(f"/api/stickv/{slug}/publish-kit", json={"use_llm": False})
    assert r_pk_post.status_code == 200
    assert "[TikTok]" in r_pk_post.json()["publish_text"]

    r_tp_get = client.get(f"/api/stickv/{slug}/thumbnail-pro")
    assert r_tp_get.status_code == 200
    assert r_tp_get.json()["preset"] == "editorial_hook"
    assert set(r_tp_get.json()["presets"]) == {"editorial_hook", "red_spotlight", "split_contrast"}

    r_tp_post = client.post(
        f"/api/stickv/{slug}/thumbnail-pro",
        json={"preset": "red_spotlight", "hook_text": "BÍ ẨN SAO HỎA"},
    )
    assert r_tp_post.status_code == 200
    body = r_tp_post.json()
    assert body["preset"] == "red_spotlight"
    assert client.get(body["cover_9x16_url"]).status_code == 200
    assert client.get(body["youtube_3x2_url"]).status_code == 200
    assert client.get(f"/api/stickv/{slug}/renders/publish.txt").status_code == 200
    assert client.get(f"/api/stickv/{slug}/renders/publish_kit.json").status_code == 200
    assert (
        client.get(f"/api/stickv/{slug}").json()["project"]["thumbnail_preset"] == "red_spotlight"
    )
