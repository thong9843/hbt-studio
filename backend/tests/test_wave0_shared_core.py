"""Wave 0 regression & invariant tests cho tầng lõi `hbt.shared` và bộ đo kiểm thật."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from hbt.core import tts_pipeline
from hbt.pipeline import cancel as legacy_cancel
from hbt.pipeline import ffutil as legacy_ffutil
from hbt.postv import voice as legacy_postv_voice
from hbt.postv import voice_normalize as legacy_postv_norm
from hbt.shared import audio_mix, cancel, ffmpeg_utils, media_library, tts, tts_pronunciation
from hbt.shared.llm.gemini import resolve_gemini_key_pool
from hbt.viralls.contracts import MediaBeatSpec, MediaSubClip
from hbt.viralls.director.blueprint import parse_story_blueprint, resolve_viralls_director_model
from hbt.viralls.media.media_planner import count_foreign_brand_broll
from hbt.viralls.models import DEFAULT_VIRALLS_DIRECTOR_MODEL, WikimediaCredit


def _write_test_wav(path: Path, *, sr: int = 44100, dur_s: float = 1.5, amp: float = 0.25) -> None:
    t = np.linspace(0.0, dur_s, int(sr * dur_s), endpoint=False, dtype=np.float32)
    wave_f = amp * np.sin(2.0 * np.pi * 440.0 * t)
    stereo = np.stack([wave_f, wave_f], axis=1)
    pcm = np.clip(stereo * 32767.0, -32767.0, 32767.0).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def test_wave0_reexport_shims_identity() -> None:
    assert legacy_cancel.CancelToken is cancel.CancelToken
    assert legacy_cancel.RenderCancelled is cancel.RenderCancelled
    assert legacy_ffutil.run_ffmpeg is ffmpeg_utils.run_ffmpeg
    assert legacy_ffutil.probe is ffmpeg_utils.probe
    assert legacy_ffutil.media_duration is ffmpeg_utils.media_duration
    assert legacy_postv_voice.VoiceProvider is tts.VoiceProvider
    assert legacy_postv_voice.FakeVoice is tts.FakeVoice
    assert legacy_postv_voice.join_wavs is tts.join_wavs
    assert legacy_postv_norm.normalize_postv_voice is tts_pronunciation.normalize_postv_voice
    assert tts_pipeline.VoiceProvider is tts.VoiceProvider
    assert hasattr(tts_pipeline, "synthesize_script_segments")


def test_wave0_process_tree_profiler_extract_frame_and_pipe_writer(tmp_path: Path) -> None:
    # 1. ProcessTreeProfiler đo được RSS tiến trình con thật (> 0)
    profiler = ffmpeg_utils.ProcessTreeProfiler(root_pid=None)
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; buf = bytearray(12 * 1024 * 1024); time.sleep(0.6); _ = len(buf)",
        ]
    )
    try:
        profiler.track_proc(child)
        time.sleep(0.2)
        rss_mb, cpu_pct = profiler.sample()
        assert cpu_pct >= 0.0
        assert rss_mb > 0.0
        assert profiler.peak_rss_mb >= rss_mb
        assert profiler.peak_children_count >= 1
    finally:
        child.wait(timeout=5)

    # 1b. Bộ đọc `/proc/<pid>/stat` (Linux CI không cài psutil): comm có ngoặc & cây con
    proc_dir = tmp_path / "proc"
    (proc_dir / "100").mkdir(parents=True)
    (proc_dir / "101").mkdir(parents=True)
    (proc_dir / "100" / "stat").write_text(
        "100 (python (main)) S 1 1 1 0 -1 0 0 0 0 0 50 10 0 0 20 0 1 0 1000 0 2048\n",
        encoding="utf-8",
    )
    (proc_dir / "101" / "stat").write_text(
        "101 (ffmpeg worker) S 100 1 1 0 -1 0 0 0 0 0 150 50 0 0 20 0 1 0 1000 0 4096\n",
        encoding="utf-8",
    )
    sysconf = getattr(__import__("os"), "sysconf", None)
    pg_sz = int(sysconf("SC_PAGESIZE")) if callable(sysconf) else 4096
    hz = max(1, int(sysconf("SC_CLK_TCK")) if callable(sysconf) else 100)
    proc_snap = ffmpeg_utils._sample_linux_proc_tree(100, proc_root=proc_dir)
    assert set(proc_snap.keys()) == {100, 101}
    assert proc_snap[100][0] == "python (main)"
    assert abs(proc_snap[101][1] - (4096 * pg_sz) / (1024.0 * 1024.0)) < 1e-6
    assert abs(proc_snap[101][2] - (200.0 / float(hz))) < 1e-6

    # 2. extract_frame_rgb trên MP4 lavfi thật
    mp4 = tmp_path / "lavfi.mp4"
    ffmpeg_utils.run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "color=c=0x112233:s=320x180:d=1.0:r=30",
            "-pix_fmt",
            "yuv420p",
            str(mp4),
        ]
    )
    rgb = ffmpeg_utils.extract_frame_rgb(mp4, 0.3, width=160, height=90, scale_mode="crop")
    assert rgb is not None
    assert rgb.shape == (90, 160, 3)

    # 3. AsyncPipeWriter ghi đủ byte và đóng sạch
    sink = io.BytesIO()
    writer = ffmpeg_utils.AsyncPipeWriter(sink, max_buffered=2)
    writer.write(b"abc")
    writer.write(b"12345")
    writer.finish()
    assert sink.getvalue() == b"abc12345"


def test_wave0_tts_pronunciation_external_lexicon_and_chat_tts() -> None:
    spoken_auto = tts_pronunciation.normalize_tts_text("Siêu xe Lamborghini chạy 50km")
    assert "lam bô ghi ni" in spoken_auto

    spoken_no_domain = tts_pronunciation.normalize_tts_text(
        "Siêu xe Lamborghini", domain_lexicons=()
    )
    assert "lam bô ghi ni" not in spoken_no_domain

    assert "50 nghìn" in tts_pronunciation.normalize_chat_tts("giá 50k nhé 😂")
    assert "😂" not in tts_pronunciation.EMOJI_REGEX.sub("", "ok 😂🔥")


def test_wave0_audio_mix_48k_standards(tmp_path: Path) -> None:
    src_bgm = tmp_path / "bgm_src.wav"
    _write_test_wav(src_bgm, sr=44100, dur_s=2.0, amp=0.35)

    bgm_48k = tmp_path / "bgm_48k.wav"
    built = audio_mix.render_smart_bgm_wav([src_bgm], 1.5, bgm_48k)
    assert built is not None and built.is_file()
    with wave.open(str(built), "rb") as wf:
        assert wf.getframerate() == 48000
        assert wf.getnchannels() == 2

    bgm_lufs = audio_mix.measure_loudness_lufs(built)
    assert bgm_lufs is not None
    assert -30.5 <= float(bgm_lufs["input_i"]) <= -23.5

    raw_mix = tmp_path / "raw_mix.wav"
    _write_test_wav(raw_mix, sr=48000, dur_s=1.5, amp=0.05)
    master = tmp_path / "master.wav"
    lufs = audio_mix.master_loudnorm_48k(raw_mix, master, total_dur=1.5)
    assert lufs is not None
    assert -15.5 <= float(lufs) <= -12.5
    with wave.open(str(master), "rb") as wf:
        assert wf.getframerate() == 48000

    outro_wav = tmp_path / "outro_48k.wav"
    work = tmp_path / "outro_work"
    _write_test_wav(src_bgm, sr=44100, dur_s=1.2, amp=0.25)
    out_lufs = audio_mix.build_outro_audio_48k(src_bgm, outro_wav, work, duration_s=1.5)
    assert out_lufs is not None and outro_wav.is_file()
    with wave.open(str(outro_wav), "rb") as wf:
        assert wf.getframerate() == 48000


def test_wave0_gemini_key_pool_and_viralls_model_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GEMINI_API_KEY=AIzaSyFirstKey123456789012345678\n"
        "GEMINI_API_KEYS=AIzaSySecondKey12345678901234567,AIzaSyFirstKey123456789012345678\n",
        encoding="utf-8",
    )
    pool_env = resolve_gemini_key_pool(env_file=env_file)
    assert pool_env == [
        "AIzaSyFirstKey123456789012345678",
        "AIzaSySecondKey12345678901234567",
    ]
    pool_explicit = resolve_gemini_key_pool(
        "AIzaSyExplicitA12345678901234567,AIzaSyExplicitA12345678901234567,AIzaSyExplicitB12345678901234567"
    )
    assert pool_explicit == [
        "AIzaSyExplicitA12345678901234567",
        "AIzaSyExplicitB12345678901234567",
    ]
    assert DEFAULT_VIRALLS_DIRECTOR_MODEL == "gemini-3.5-flash-lite"
    assert resolve_viralls_director_model("gemini-3.6-flash")[0] == "gemini-3.5-flash-lite"


def test_wave0_media_library_schema_normalization(tmp_path: Path) -> None:
    memes_dir = tmp_path / "memes"
    memes_dir.mkdir(parents=True)
    # 1. Dạng {"memes": [...]} với field cũ duration & poster_url
    (memes_dir / "index.json").write_text(
        json.dumps(
            {
                "memes": [
                    {
                        "id": "cat_shock",
                        "file": "cat_shock.mp4",
                        "duration": 1.8,
                        "poster_url": "thumbs/cat.jpg",
                        "tags": ["shock"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rows = media_library.load_media_index(memes_dir, kind="meme")
    assert len(rows) == 1
    assert rows[0]["duration_sec"] == 1.8
    assert rows[0]["thumb"] == "thumbs/cat.jpg"

    # 2. Dạng dict theo tag legacy {"laugh": [...]}
    stickers_dir = tmp_path / "stickers"
    stickers_dir.mkdir(parents=True)
    (stickers_dir / "index.json").write_text(
        json.dumps({"laugh": ["haha.webp", {"id": "lol", "file": "lol.png"}]}),
        encoding="utf-8",
    )
    st_rows = media_library.load_media_index(stickers_dir, kind="sticker")
    assert {r["file"] for r in st_rows} == {"haha.webp", "lol.png"}
    assert all(r["kind"] == "sticker" for r in st_rows)


def test_wave0_anti_fake_green_metrics(tmp_path: Path) -> None:
    foreign_sub = MediaSubClip(
        visual_source="wikimedia_photo",
        shot_id="",
        src_start=0.0,
        src_end=2.0,
        speed_factor=1.0,
        image_path=str(tmp_path / "ferrari_f40.jpg"),
        timeline_dur=2.0,
        motion_style="smooth_push_in",
        visual_cluster_id="WIKI_FERRARI",
    )
    beat_foreign = MediaBeatSpec(
        beat_id="b1",
        beat_index=0,
        slot_type="escalation_fact",
        beat_role="context",
        intensity=3,
        timeline_start=0.0,
        timeline_end=2.0,
        duration_sec=2.0,
        voice_dur_sec=1.8,
        visual_source="wikimedia_photo",
        subclips=(foreign_sub,),
        wikimedia_credit=WikimediaCredit(
            beat_id="b1",
            title="File:Ferrari F40 coupe.jpg",
            url="https://commons.wikimedia.org/wiki/File:Ferrari_F40_coupe.jpg",
            artist="Tester",
            license="CC-BY-4.0",
        ),
    )
    assert count_foreign_brand_broll([beat_foreign], "Honda CR-V") == 1
    assert count_foreign_brand_broll([beat_foreign], "Ferrari F40") == 0

    bp = parse_story_blueprint(
        {
            "narrative_mode": "truth_decode",
            "central_subject": "Honda CR-V",
            "verified_facts": [
                "F1",
                "fact 2",
                "Động cơ tăng áp 1.5L cho công suất 188 mã lực.",
            ],
            "real_truth_payoff": "Khoang cabin rộng nhất phân khúc",
            "closing_punch": "Đắt nhưng giữ giá",
        }
    )
    assert bp is not None
    assert [f.fact for f in bp.verified_facts] == ["Động cơ tăng áp 1.5L cho công suất 188 mã lực."]

    import importlib.util

    audit_path = Path(__file__).resolve().parents[2] / "scripts" / "viralls_audit.py"
    spec = importlib.util.spec_from_file_location("viralls_audit", audit_path)
    assert spec is not None and spec.loader is not None
    audit_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit_mod)

    bdir = tmp_path / "build"
    _write_test_wav(bdir / "pause_b1.wav", sr=48000, dur_s=0.5, amp=0.2)
    fake_proj = SimpleNamespace(beats=[SimpleNamespace(id="b1", orig_audio_mode="mute")])
    assert (
        audit_mod.measure_source_voice_leak_events(tmp_path / "missing.mp4", fake_proj, bdir) >= 1
    )


def test_wave0_static_architecture_invariants() -> None:
    hbt_root = Path(__file__).resolve().parents[1] / "hbt"

    for py in (hbt_root / "shared").rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        assert "hbt.pipeline" not in src, f"Reverse dependency in {py}"
        assert "hbt.postv" not in src, f"Reverse dependency in {py}"

    for py in (hbt_root / "postv").rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        assert "hbt.chatting" not in src, f"Cross-engine dependency in {py}"

    for py in (hbt_root / "stickv").rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        assert "hbt.core.audio" not in src, f"Cross-engine dependency in {py}"

    for py in hbt_root.rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        assert "PYTEST_CURRENT_TEST" not in src, f"PYTEST_CURRENT_TEST left in {py}"
        assert "assert_called" not in src, f"assert_called left in {py}"
