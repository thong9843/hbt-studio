"""Wave 1 unit & invariant tests cho GD1-HBT (core/ + pipeline/ + runners/core_runner)."""

from __future__ import annotations

import json
import math
import wave
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from hbt.core.models import HbtCoreScript, HbtCoreSegment
from hbt.core.render import (
    CoreImageItemSpec,
    generate_core_scene_images,
    render_hbt_core_auto,
)
from hbt.core.voice import sync_wavs_to_audio_folder
from hbt.shared.audio_mix import join_audio_48k
from hbt.shared.ffmpeg_utils import (
    FFMPEG_ENCODE_CLAMP,
    concat_video_clips_copy,
    extract_frame_rgb,
    normalize_outro_clip,
    probe,
    resolve_outro_clip,
    run_ffmpeg_low_prio,
)
from hbt.shared.publish_kit import build_publish_kit, write_publish_kit
from hbt.shared.tts import FakeVoice


def _write_test_wav(path: Path, *, sr: int = 48000, dur_s: float = 1.0, amp: float = 0.2) -> None:
    t = np.linspace(0.0, dur_s, int(sr * dur_s), endpoint=False, dtype=np.float32)
    sig = amp * np.sin(2.0 * math.pi * 440.0 * t)
    pcm = np.clip(np.stack([sig, sig], axis=1) * 32767.0, -32767.0, 32767.0).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def test_wave1_outro_selection_concat_copy_and_join_audio_48k(tmp_path: Path) -> None:
    bdir = tmp_path / "brand"
    (bdir / "outro").mkdir(parents=True)
    (bdir / "outro" / "outro_4s_50fps.mp4").write_bytes(b"50")
    p60 = bdir / "outro" / "outro_4s_60fps.mp4"
    p60.write_bytes(b"60")
    assert resolve_outro_clip(bdir, fps=60) == p60

    c1 = tmp_path / "c1.mp4"
    c2 = tmp_path / "c2.mp4"
    for cp, col in ((c1, "0x112233"), (c2, "0x334455")):
        run_ffmpeg_low_prio(
            [
                "-f",
                "lavfi",
                "-i",
                f"color=c={col}:s=1080x1920:d=1.0:r=60",
                *FFMPEG_ENCODE_CLAMP,
                "-profile:v",
                "high",
                "-level",
                "4.1",
                "-pix_fmt",
                "yuv420p",
                "-video_track_timescale",
                "15360",
                "-an",
                str(cp),
            ]
        )
    joined = tmp_path / "joined.mp4"
    concat_video_clips_copy([c1, c2], joined, workdir=tmp_path)
    info = probe(joined)
    vs = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (int(vs["width"]), int(vs["height"])) == (1080, 1920)
    assert vs["r_frame_rate"] == "60/1"
    assert abs(float(info["format"]["duration"]) - 2.0) < 0.08

    w1 = tmp_path / "w1.wav"
    w2 = tmp_path / "w2.wav"
    _write_test_wav(w1, sr=48000, dur_s=1.0, amp=0.2)
    _write_test_wav(w2, sr=48000, dur_s=0.5, amp=0.2)
    w_out = tmp_path / "joined.wav"
    dur = join_audio_48k(w1, w2, w_out, crossfade_s=0.0)
    assert abs(dur - 1.5) < 0.05
    with wave.open(str(w_out), "rb") as wf:
        assert wf.getframerate() == 48000
        assert wf.getnchannels() == 2


def test_wave1_render_real_aligner_lufs_and_core_runner_metadata(tmp_path: Path) -> None:
    pdir = tmp_path / "proj"
    (pdir / "images").mkdir(parents=True)
    for i in range(1, 3):
        Image.new("RGB", (640, 960), (20 * i, 50, 90)).save(pdir / "images" / f"scene-{i:02d}.png")

    script = HbtCoreScript(
        title="Vì sao đại dương lại mặn?",
        topic="science",
        segments=[
            HbtCoreSegment(order=1, text="Nước mưa hòa tan muối khoáng từ đất đá trên cạn."),
            HbtCoreSegment(order=2, text="Suốt hàng tỷ năm, muối tích tụ khiến biển mặn dần."),
        ],
    )
    res = render_hbt_core_auto(
        project_dir=pdir,
        script=script,
        voice_provider=FakeVoice(),
        library_dir=tmp_path / "lib",
        brand_dir=tmp_path / "brand",
        fps=60,
        preview=False,
    )
    meta = json.loads((res.job_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["aligner"] != "vieneu_microsecond"
    assert meta["alignment_source"] == "rms_syllable"
    assert res.aligner == "rms_syllable"
    assert isinstance(meta["lufs"], float)
    assert meta["srt"] == "captions.srt"
    assert (res.job_dir / "captions.srt").is_file()
    assert (res.job_dir / "cover_9x16.jpg").is_file()
    assert (res.job_dir / "youtube_3x2.jpg").is_file()
    assert (res.job_dir / "publish_kit.json").is_file()

    # Kiểm tra outro thật sau chuẩn hóa 60fps: đúng 4.0s và frame 0 nền đỏ không đen
    brand_outro = resolve_outro_clip(Path(__file__).resolve().parents[2] / "brand", fps=60)
    assert brand_outro is not None
    outro_norm = tmp_path / "outro_norm.mp4"
    normalize_outro_clip(brand_outro, outro_norm, width=1080, height=1920, fps=60)
    outro_info = probe(outro_norm)
    assert abs(float(outro_info["format"]["duration"]) - 4.0) < 0.05
    f0 = extract_frame_rgb(outro_norm, 0.0, width=270, height=480)
    assert f0 is not None
    assert float(f0[:, :, 0].mean()) > 100.0

    # Kiểm tra shared publish_kit fallback xuất đủ 3 tiêu đề
    kit = build_publish_kit("Kiểm tra Publish", ["Nội dung kiểm thử 1."], use_llm=False)
    pub_txt, pub_kit = write_publish_kit(tmp_path / "kit_out", kit)
    assert pub_txt.is_file() and pub_kit.is_file()
    kit_data = json.loads(pub_kit.read_text(encoding="utf-8"))
    assert len(kit_data["titles"]) == 3


def test_wave1_shared_flux_helper_and_sync_wavs(tmp_path: Path, monkeypatch: Any) -> None:
    from hbt.shared.image_gen import cloudflare_flux

    pdir = tmp_path / "flux_proj"
    (pdir / "images").mkdir(parents=True)
    calls: list[tuple[str, str | None]] = []

    def _fake_gen(prompt: str, dest: Path, *, reference_image: Path | None = None, **_kw: Any):
        calls.append((dest.name, reference_image.name if reference_image else None))
        dest.write_bytes(b"PNG")
        return dest

    monkeypatch.setattr(cloudflare_flux, "generate_scene_image", _fake_gen)
    res = generate_core_scene_images(
        [
            CoreImageItemSpec(prompt="Scene 1", fallback_context="S1"),
            CoreImageItemSpec(prompt="Scene 2", fallback_context="S2"),
        ],
        project_dir=pdir,
        account_id="acc",
        api_token="tok",
        model="m",
        seed=42,
    )
    assert res.generated == 2
    assert calls == [("scene-01.png", None), ("scene-02.png", "scene-01.png")]

    src_wav = tmp_path / "raw_seg.wav"
    _write_test_wav(src_wav, sr=24000, dur_s=0.4)
    synced = sync_wavs_to_audio_folder([(1, src_wav)], pdir)
    assert synced == [pdir / "audio" / "segment_1.wav"]
    assert synced[0].is_file()
