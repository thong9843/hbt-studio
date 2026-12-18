"""Kiểm thử Wave 5 Viralls (V6.2.1): cận cảnh/niên đại, phiên âm, outro 48kHz & Publish API."""

from __future__ import annotations

import json
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from hbt.config import Settings
from hbt.main import create_app
from hbt.shared.asset_director.freshness import FreshnessMemory
from hbt.shared.thumbnail_pro import COVER_9X16_SIZE, VIRALLS_3X2_SIZE
from hbt.shared.tts_pronunciation import analyze_pronunciation, normalize_tts_text
from hbt.viralls.audio.audio_builder import _pick_bgm_playlist
from hbt.viralls.contracts import AudioTrack, MediaPlan, RenderManifest, WhisperTimings
from hbt.viralls.director.blueprint import extract_era_year_hint, infer_visual_focus
from hbt.viralls.director.story_director import story_plan_from_project
from hbt.viralls.media.media_planner import build_media_plan
from hbt.viralls.media.wikimedia_filter import _passes_positive_gate
from hbt.viralls.models import (
    ShotInfo,
    SourceMeta,
    ThumbnailConfig,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
)
from hbt.viralls.pipeline import render_viralls
from hbt.viralls.preflight import PreflightReport
from hbt.viralls.storage import save_viralls_project, viralls_project_dir


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Herodotus", "hê rô đô tút"),
        ("Nineveh", "ni nơ ve"),
        ("Babylon", "ba bi lon"),
        ("Kheops", "khê ốp"),
        ("Pharaoh", "pha ra ông"),
        ("Nevada", "nê va đa"),
        ("Area 51", "khu vực năm mươi mốt"),
        ("Toyota", "tô yô ta"),
        ("Camry", "cam ri"),
        ("Honda", "hon đa"),
        ("CR-V", "xê rờ vê"),
        ("CRV", "xê rờ vê"),
        ("Hybrid", "hai bờ rít"),
        ("CVT", "xê vê tê"),
        ("Direct Shift", "đai rếch síp"),
        ("ECON", "ê con"),
        ("SUV", "ét u vê"),
        ("Sedan", "xê đan"),
        ("Turbo", "tuốc bô"),
        ("Facelift", "phây líp"),
        ("Lamborghini", "lam bô ghi ni"),
        ("Ferrari", "phê ra-ri"),
        ("Koenigsegg", "cơ ních zếch"),
        ("Miswak", "mít goắc"),
        ("250 GT", "hai trăm năm mươi gờ tê"),
        ("W16", "vê kép mười sáu"),
        ("Chiron", "si rông"),
        ("Veyron", "vây rông"),
    ],
)
def test_wave5_expanded_pronunciation_lexicons(raw: str, expected: str) -> None:
    assert normalize_tts_text(raw) == expected


def test_wave5_pronunciation_preserves_1_to_1_token_map_on_automotive_and_history() -> None:
    sent = "Toyota Camry dùng hộp số CVT Direct Shift, còn Honda CR-V có chế độ ECON và Area 51!"
    res = analyze_pronunciation(sent)
    assert len(res.display_tokens) == len(res.token_map)
    assert "Toyota" in res.display_tokens
    assert "Camry" in res.display_tokens
    assert "CR-V" in res.display_tokens
    assert "ECON" in res.display_tokens

    prev_hi = 0
    for lo, hi in res.token_map:
        assert lo < hi
        assert lo >= prev_hi
        assert hi <= len(res.spoken_syllables)
        prev_hi = hi
    assert prev_hi == len(res.spoken_syllables)


def test_wave5_infer_visual_focus_and_media_planner_detail_preference(tmp_path: Path) -> None:
    assert infer_visual_focus("Xe dùng phanh tay đạp chân gọn gàng") == "interior_detail"
    assert infer_visual_focus("Khoang máy và hộp số CVT tăng tốc mượt") == "mechanical_detail"
    assert infer_visual_focus("Cốp sau gập ghế chở đồ rộng rãi") == "cargo_space"
    assert (
        infer_visual_focus("Người dẫn ngồi cabin bình luận", is_talking_head_cabin=True)
        == "talking_head_cabin"
    )

    src = tmp_path / "source.mp4"
    src.write_bytes(b"fake-video")
    shots = [
        ShotInfo(
            shot_id="S01",
            start=0.0,
            end=4.0,
            mid=2.0,
            source_transcript="Ngoại thất form xe nhìn từ xa",
        ),
        ShotInfo(
            shot_id="S02",
            start=4.0,
            end=8.0,
            mid=6.0,
            source_transcript="Chạy thử ngoài đường cao tốc",
        ),
        ShotInfo(
            shot_id="S03",
            start=8.0,
            end=12.0,
            mid=10.0,
            source_transcript="Ngoại thất đầu xe ban ngày",
        ),
        ShotInfo(
            shot_id="S04",
            start=12.0,
            end=16.0,
            mid=14.0,
            source_transcript="Đạp phanh tay đạp chân làm bệ trung tâm gọn",
        ),
        ShotInfo(
            shot_id="S05",
            start=16.0,
            end=22.0,
            mid=19.0,
            source_transcript="Mở khoang máy động cơ 2.4 lít",
        ),
    ]
    proj = VirallsProject(
        slug="crv-detail-pref",
        source=SourceMeta(
            original_title="Sự thật về Honda CR-V 10 năm tuổi",
            duration_sec=22.0,
            shots=shots,
        ),
        style=VirallsStyle(headline_text="HONDA CR-V 10 NĂM TUỔI", narrative_mode="truth_decode"),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                slot_type="hook_bait",
                src_start=0.0,
                src_end=4.0,
                voice="Tầm bốn trăm triệu có nên chọn SUV mười năm tuổi?",
                visual_intent="Ngoại thất xe trên đường",
                shot_ids=["S01"],
            ),
            VirallsBeat(
                id="b02",
                beat_role="tension",
                slot_type="tension_clue",
                src_start=8.0,
                src_end=16.0,
                voice="Xe dùng phanh tay đạp chân giúp bệ trung tâm rất gọn.",
                visual_intent="Cận cảnh phanh tay đạp chân nội thất",
                shot_ids=["S03"],
            ),
            VirallsBeat(
                id="b03",
                beat_role="payoff",
                slot_type="closing_payoff",
                src_start=16.0,
                src_end=22.0,
                voice="Phù hợp gia đình thích bền chắc, cân nhắc khi đi phố nhiều.",
                visual_intent="Khoang máy động cơ vận hành",
                shot_ids=["S05"],
            ),
        ],
    )
    plan_in = story_plan_from_project(proj)
    assert plan_in.era_year_hint == 2015
    assert plan_in.beats[1].visual_focus == "interior_detail"

    with (
        patch("hbt.viralls.media.media_planner.probe_media_info") as m_probe,
        patch(
            "hbt.viralls.media.media_planner._analyze_source_shots",
            return_value=(
                {s.shot_id: f"G{idx + 1:02d}" for idx, s in enumerate(shots)},
                {s.shot_id: False for s in shots},
            ),
        ),
    ):
        m_probe.return_value = SimpleNamespace(width=1920, height=1080, duration_s=22.0)
        mplan = build_media_plan(
            plan_in,
            proj,
            src,
            {"b01": 2.4, "b02": 2.5, "b03": 2.4},
            tmp_path / "library",
            allow_online_assets=False,
        )

    assert mplan.monotonic_timeline_violations == 0
    assert mplan.beats[1].subclips[0].shot_id == "S04"


def test_wave5_wikimedia_era_filter_blocks_off_generation_models() -> None:
    assert extract_era_year_hint("Honda CR-V", "Sự thật về Honda CR-V 10 năm tuổi") == 2015
    assert extract_era_year_hint("Toyota Camry 2022") == 2022

    base = {"width": 1200, "height": 800, "license": "CC-BY-SA"}
    crv_1998 = {
        **base,
        "title": "File:1998 Honda CR-V RD1 rear spare tire.jpg",
        "description": "First generation Honda CR-V 1998 with rear spare wheel",
        "url": "https://upload.wikimedia.org/wikipedia/commons/a/a1/crv_1998.jpg",
    }
    crv_2002 = {
        **base,
        "title": "File:2002 Honda CR-V 2nd gen exterior.jpg",
        "description": "Honda CR-V 2002 SUV",
        "url": "https://upload.wikimedia.org/wikipedia/commons/a/a2/crv_2002.jpg",
    }
    crv_1999_exif = {
        **base,
        "title": "File:1999 Honda CR-V Sport wagon (2015-07-24).jpg",
        "description": "Honda CR-V Sport wagon photographed 2015-07-24",
        "url": "https://upload.wikimedia.org/wikipedia/commons/a/a9/crv_1999.jpg",
    }
    crv_2015 = {
        **base,
        "title": "File:2015 Honda CR-V Touring.jpg",
        "description": "Honda CR-V 2015 SUV exterior",
        "url": "https://upload.wikimedia.org/wikipedia/commons/a/a3/crv_2015.jpg",
    }
    assert not _passes_positive_gate(
        crv_1998,
        entity="Honda CR-V",
        query="Honda CR-V 2015",
        story_subject="Honda CR-V",
        target_brands={"honda"},
        allow_vintage=False,
        era_year_hint=2015,
    )
    assert not _passes_positive_gate(
        crv_2002,
        entity="Honda CR-V",
        query="Honda CR-V 2015",
        story_subject="Honda CR-V",
        target_brands={"honda"},
        allow_vintage=False,
        era_year_hint=2015,
    )
    assert not _passes_positive_gate(
        crv_1999_exif,
        entity="Honda CR-V",
        query="Honda CR-V 2015",
        story_subject="Honda CR-V",
        target_brands={"honda"},
        allow_vintage=False,
        era_year_hint=2015,
    )
    assert _passes_positive_gate(
        crv_2015,
        entity="Honda CR-V",
        query="Honda CR-V 2015",
        story_subject="Honda CR-V",
        target_brands={"honda"},
        allow_vintage=False,
        era_year_hint=2015,
    )

    camry_1995 = {
        **base,
        "title": "File:1995 Toyota Camry XV10 sedan.jpg",
        "description": "1995 Toyota Camry XV10",
        "url": "https://upload.wikimedia.org/wikipedia/commons/b/b1/camry_1995.jpg",
    }
    camry_2022 = {
        **base,
        "title": "File:2022 Toyota Camry Hybrid XSE.jpg",
        "description": "2022 Toyota Camry sedan",
        "url": "https://upload.wikimedia.org/wikipedia/commons/b/b2/camry_2022.jpg",
    }
    assert not _passes_positive_gate(
        camry_1995,
        entity="Toyota Camry 2022",
        query="Toyota Camry 2022",
        story_subject="Toyota Camry 2022",
        target_brands={"toyota"},
        allow_vintage=False,
        era_year_hint=2022,
    )
    assert _passes_positive_gate(
        camry_2022,
        entity="Toyota Camry 2022",
        query="Toyota Camry 2022",
        story_subject="Toyota Camry 2022",
        target_brands={"toyota"},
        allow_vintage=False,
        era_year_hint=2022,
    )
    # Nếu lời beat chủ động nhắc đời cũ -> cho phép ảnh cổ
    assert _passes_positive_gate(
        camry_1995,
        entity="Toyota Camry",
        query="Toyota Camry đời cũ ngày xưa",
        story_subject="Toyota Camry",
        target_brands={"toyota"},
        allow_vintage=True,
        era_year_hint=2022,
        voice="So với thế hệ đời cũ ngày xưa...",
    )


def _write_silent_wav(path: Path, dur_s: float = 12.0, sr: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * int(sr * dur_s))
    return path


def test_wave5_bgm_freshness_rotates_consecutive_viralls_renders(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    mdir = lib / "music"
    _write_silent_wav(mdir / "drama_alpha.wav", 12.0)
    _write_silent_wav(mdir / "drama_beta.wav", 12.0)

    mem = FreshnessMemory(tmp_path / "workspace" / "asset_usage.json")
    first = _pick_bgm_playlist(
        lib, 8.0, profile="suspense_dark", preferred_track="auto", mem=mem, record_usage=True
    )
    second = _pick_bgm_playlist(
        lib, 8.0, profile="suspense_dark", preferred_track="auto", mem=mem, record_usage=True
    )
    assert first and second
    assert first[0].name != second[0].name


def test_wave5_pipeline_uses_clean_outro_and_writes_meta_json(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    lib = tmp_path / "library"
    bdir = tmp_path / "brand"
    (bdir / "outro").mkdir(parents=True, exist_ok=True)
    (bdir / "outro" / "outro_4s_60fps.mp4").write_bytes(b"outro")
    (lib / "outro").mkdir(parents=True, exist_ok=True)

    proj = VirallsProject(
        slug="wave5-meta",
        source=SourceMeta(original_title="Toyota Camry 2022", duration_sec=6.0),
        style=VirallsStyle(
            headline_text="TOYOTA CAMRY 2022",
            include_outro=True,
            narrative_mode="truth_decode",
        ),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                slot_type="hook_bait",
                src_start=0.0,
                src_end=3.0,
                voice="Vì sao Toyota Camry 2022 giữ giá tốt đến vậy?",
            )
        ],
    )
    pdir = viralls_project_dir(ws, proj.slug)
    (pdir / "build").mkdir(parents=True, exist_ok=True)
    src = pdir / "build" / "source.mp4"
    src.write_bytes(b"src")
    save_viralls_project(ws, proj)

    wav_b01 = pdir / "build" / "tts" / "voice_b01.wav"
    _write_silent_wav(wav_b01, 2.0, sr=48000)
    master_wav = pdir / "build" / "viralls_master_audio.wav"
    _write_silent_wav(master_wav, 2.2, sr=48000)

    def _fake_norm(src_outro, out_mp4, **_kw):
        Path(out_mp4).write_bytes(b"norm-outro")
        return Path(out_mp4)

    def _fake_concat(clips, out_mp4, **_kw):
        Path(out_mp4).write_bytes(b"combined-mp4")
        return Path(out_mp4)

    def _fake_outro_audio(_voice, out, _workdir, **_kw):
        _write_silent_wav(Path(out), 4.0, sr=48000)
        return -14.0

    def _fake_join(_body, _outro, out, **_kw):
        _write_silent_wav(Path(out), 6.2, sr=48000)
        return 6.2

    def _fake_mux(_raw, _wav, out_mp4, _dur):
        Path(out_mp4).write_bytes(b"final-mp4")
        return Path(out_mp4)

    fake_mplan = MediaPlan(
        source_path=src,
        source_width=1920,
        source_height=1080,
        source_duration_sec=6.0,
        total_duration_sec=2.2,
        locked_source_video_only=False,
        beats=(),
    )
    fake_atrack = AudioTrack(
        voice_full_wav=wav_b01,
        master_wav=master_wav,
        total_duration_sec=2.2,
        integrated_lufs=-14.05,
        bgm_to_voice_delta_db=-14.0,
        bgm_files=("drama_alpha.wav",),
        sfx_files=(),
        bgm_profile="suspense_dark",
        bgm_start_sec=0.0,
        used_fallback_tts=False,
        voice_wavs={"b01": wav_b01},
    )
    fake_timings = WhisperTimings(
        phrases=(),
        words=(),
        alignment_source="whisper",
        fallback_reason="",
        word_coverage=1.0,
        orphan_single_word_chunks=0,
        min_chunk_dur_s=0.5,
    )
    fake_manifest = RenderManifest(
        video_path=pdir / "build" / "viralls_raw_final.mp4",
        layout_mode="smart_blur",
        stage_rect=(0, 320, 1080, 1280),
        center_x=540,
        text_left=160,
        text_right=920,
        overlays_used=(),
        render_wall_s=1.0,
        render_fps=60.0,
        peak_cpu_pct=15.0,
        peak_rss_mb=180.0,
    )

    def _fake_stream(_m, _st, raw_mp4, **_kw):
        Path(raw_mp4).write_bytes(b"raw")
        return fake_manifest

    def _fake_thumbs(pkg_proj, _v, rdir, **_kw):
        c9 = Path(rdir) / "cover_9x16.jpg"
        y3 = Path(rdir) / "youtube_3x2.jpg"
        Image.new("RGB", (1080, 1920), (180, 20, 20)).save(c9)
        Image.new("RGB", (1080, 720), (180, 20, 20)).save(y3)
        return {"cover_9x16": c9, "youtube_3x2": y3}

    with (
        patch(
            "hbt.viralls.pipeline.synthesize_story_voices",
            return_value=({"b01": (wav_b01, 2.0)}, False),
        ),
        patch("hbt.viralls.pipeline.build_media_plan", return_value=fake_mplan),
        patch(
            "hbt.viralls.pipeline.run_viralls_preflight",
            return_value=PreflightReport(
                ok=True, storyboard_path=pdir / "preflight_contact_sheet.jpg"
            ),
        ),
        patch("hbt.viralls.pipeline.build_audio_track", return_value=fake_atrack),
        patch("hbt.viralls.pipeline.align_viralls_karaoke", return_value=fake_timings),
        patch(
            "hbt.viralls.pipeline.bake_static_backdrop",
            return_value=SimpleNamespace(callout_reticle=None, overlays_used=()),
        ),
        patch("hbt.viralls.pipeline.stream_viralls_video", side_effect=_fake_stream),
        patch("hbt.viralls.pipeline.normalize_outro_clip", side_effect=_fake_norm) as m_norm,
        patch("hbt.viralls.pipeline.concat_video_clips_copy", side_effect=_fake_concat) as m_cat,
        patch(
            "hbt.viralls.pipeline.build_outro_audio_48k", side_effect=_fake_outro_audio
        ) as m_oaud,
        patch("hbt.viralls.pipeline.join_audio_48k", side_effect=_fake_join) as m_join,
        patch("hbt.viralls.pipeline._mux_video_audio", side_effect=_fake_mux),
        patch("hbt.viralls.pipeline.generate_viralls_thumbnails", side_effect=_fake_thumbs),
        patch(
            "hbt.viralls.pipeline.probe_media_info",
            return_value=SimpleNamespace(duration_s=6.2, width=1080, height=1920),
        ),
    ):
        res = render_viralls(
            proj,
            pdir,
            mode="final",
            library_dir=lib,
            workspace_dir=ws,
            brand_dir=bdir,
            generate_packaging=True,
            use_llm_packaging=False,
        )

    assert m_norm.call_args.kwargs["trim_start_s"] == pytest.approx(0.12)
    assert m_cat.call_count == 1
    assert m_oaud.call_count == 1
    assert m_join.call_args.kwargs["crossfade_s"] == 0.0
    assert m_join.call_args.kwargs["normalize_lufs"] is True
    assert res.cover_9x16_path is not None and res.cover_9x16_path.is_file()
    assert res.youtube_3x2_path is not None and res.youtube_3x2_path.is_file()

    meta = json.loads((pdir / "renders" / "meta.json").read_text(encoding="utf-8"))
    assert meta["cover_9x16"] == "cover_9x16.jpg"
    assert meta["youtube_3x2"] == "youtube_3x2.jpg"
    assert meta["lufs"] == -14.05
    assert meta["aligner"] == "whisper"
    assert meta["include_outro"] is True
    assert isinstance(meta["publish_kit"], dict)


def test_wave5_api_publish_kit_and_thumbnail_pro_endpoints(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    app = create_app(
        Settings(
            workspace_dir=ws,
            library_dir=tmp_path / "library",
            assets_dir=tmp_path / "assets",
            whisper_model="small",
            whisper_device="cpu",
            default_fps=60,
        )
    )
    app.state.hbt.jobs._tool_check = None
    client = TestClient(app)

    proj = VirallsProject(
        slug="camry-api-test",
        source=SourceMeta(original_title="Toyota Camry 2022", duration_sec=20.0),
        style=VirallsStyle(headline_text="TOYOTA CAMRY 2022"),
        thumbnail=ThumbnailConfig(preset="editorial_hook", hook_text="SỰ THẬT CAMRY"),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                slot_type="hook_bait",
                src_start=0.0,
                src_end=4.0,
                voice="Toyota Camry 2022 có thực sự xứng đáng?",
            )
        ],
    )
    save_viralls_project(ws, proj)
    pdir = viralls_project_dir(ws, proj.slug)
    (pdir / "build").mkdir(parents=True, exist_ok=True)
    (pdir / "renders").mkdir(parents=True, exist_ok=True)
    # Ghi sẵn hero_frame & meta.json để test thumbnail-pro offline không cần FFmpeg
    arr = np.zeros((1920, 1080, 3), dtype=np.uint8)
    arr[:, :] = (40, 80, 140)
    Image.fromarray(arr, mode="RGB").save(pdir / "build" / "hero_frame.jpg", format="JPEG")
    (pdir / "renders" / "meta.json").write_text(
        json.dumps({"slug": proj.slug, "lufs": -14.0, "aligner": "whisper"}),
        encoding="utf-8",
    )

    r_get_kit = client.get(f"/api/viralls/projects/{proj.slug}/publish-kit")
    assert r_get_kit.status_code == 200
    assert r_get_kit.json()["ok"] is True
    assert "[TikTok]" in r_get_kit.json()["publish_text"]

    r_post_kit = client.post(
        f"/api/viralls/projects/{proj.slug}/publish-kit",
        json={"use_llm": False},
    )
    assert r_post_kit.status_code == 200
    assert (pdir / "renders" / "publish_kit.json").is_file()
    assert (pdir / "renders" / "publish.txt").is_file()

    r_get_thumb = client.get(f"/api/viralls/projects/{proj.slug}/thumbnail-pro")
    assert r_get_thumb.status_code == 200
    assert r_get_thumb.json()["preset"] == "editorial_hook"

    r_post_thumb = client.post(
        f"/api/viralls/projects/{proj.slug}/thumbnail-pro",
        json={"preset": "red_spotlight", "hook_text": "BÍ MẬT CAMRY"},
    )
    assert r_post_thumb.status_code == 200
    body = r_post_thumb.json()
    assert body["preset"] == "red_spotlight"
    c9 = pdir / "renders" / "cover_9x16.jpg"
    y3 = pdir / "renders" / "youtube_3x2.jpg"
    assert c9.is_file() and y3.is_file()
    with Image.open(c9) as im9, Image.open(y3) as im3:
        assert im9.size == COVER_9X16_SIZE
        assert im3.size == VIRALLS_3X2_SIZE

    meta = json.loads((pdir / "renders" / "meta.json").read_text(encoding="utf-8"))
    assert meta["cover_9x16"] == "cover_9x16.jpg"
    assert meta["youtube_3x2"] == "youtube_3x2.jpg"
    assert meta["thumbnail_preset"] == "red_spotlight"
    assert isinstance(meta["publish_kit"], dict)


def test_wave5_build_beats_enforces_monotonic_5_slot_order() -> None:
    from hbt.viralls.director.blueprint import SLOT_ORDER
    from hbt.viralls.director.story_director import _build_beats_from_merged

    raw = [
        {"id": "b01", "slot_type": "hook_bait", "beat_role": "hook", "voice": "Hook"},
        {"id": "b02", "slot_type": "setup_misdirect", "beat_role": "setup", "voice": "Setup"},
        {"id": "b03", "slot_type": "twist_reveal", "beat_role": "twist", "voice": "Early twist"},
        {"id": "b04", "slot_type": "tension_clue", "beat_role": "tension", "voice": "Clue later"},
        {"id": "b05", "slot_type": "closing_payoff", "beat_role": "payoff", "voice": "Closing"},
    ]
    beats, _hero = _build_beats_from_merged(
        raw,
        30.0,
        shots=(),
        hard_banned=set(),
        spoiler_set=set(),
        lock_source_video=False,
        narrative_mode="truth_decode",
        callout_reveal_mode="off",
        preset="short_45s",
    )
    ranks = [SLOT_ORDER[b.slot_type] for b in beats if b.slot_type]
    assert ranks == sorted(ranks)
    assert beats[0].slot_type == "hook_bait"
    assert beats[-1].slot_type == "closing_payoff"
