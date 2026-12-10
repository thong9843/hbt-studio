"""Unit & Smoke test Tầng 4 Compositor (LayoutSpec 540px, BackdropBaker, KaraokeCache)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import probe_media_info
from hbt.viralls.compositor.backdrop_baker import bake_static_backdrop
from hbt.viralls.compositor.karaoke_cache import KaraokePillCache
from hbt.viralls.compositor.layout_spec import compute_layout_spec
from hbt.viralls.contracts import KaraokePhrase, KaraokeWord
from hbt.viralls.models import ShotInfo, SourceMeta, VirallsBeat, VirallsProject, VirallsStyle
from hbt.viralls.pipeline import render_viralls


class _DummyVoiceProvider:
    def status(self):
        return type("Status", (), {"ok": False, "has_ffmpeg": True})()

    def list_voices(self) -> list:
        return [type("Voice", (), {"id": "adam_bua", "label": "Adam bựa"})()]


def _make_source_mp4(path: Path, *, width: int = 640, height: int = 360, dur: float = 2.5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-threads",
            "2",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate=15:duration={dur:.1f}",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r=44100:cl=stereo:d={dur:.1f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


def test_layout_spec_540_and_karaoke_pill_centering() -> None:
    lay = compute_layout_spec(
        width=1080, height=1920, frame_layout="headline_frame", src_aspect=16 / 9
    )
    assert lay.center_x == 540
    assert lay.text_left == 160
    assert lay.text_right == 920
    assert lay.text_max_w == 760
    assert lay.headline_center_x == 540
    assert lay.karaoke_center_x == 540
    assert lay.has_headline is True

    lay_vert = compute_layout_spec(
        width=1080, height=1920, frame_layout="smart_blur", src_aspect=9 / 16
    )
    assert lay_vert.is_full_bleed is True
    assert lay_vert.stage_rect == (0, 0, 1080, 1920)
    assert lay_vert.karaoke_center_x == 540

    kcache = KaraokePillCache(lay)
    phrase = KaraokePhrase(
        phrase_idx=0,
        start_s=0.0,
        end_s=1.0,
        words=(
            KaraokeWord("Ferrari", 0.0, 0.4),
            KaraokeWord("triệu", 0.4, 0.7),
            KaraokeWord("hồi", 0.7, 1.0),
        ),
    )
    pill = kcache.get(phrase, 1)
    cx = pill.px + pill.pw / 2.0
    assert abs(cx - 540.0) <= 1.0
    assert pill.px >= lay.text_left
    assert pill.px + pill.pw <= lay.text_right


def test_backdrop_baker_and_end_to_end_render_smoke(tmp_path: Path) -> None:
    lay = compute_layout_spec(
        width=540, height=960, frame_layout="headline_frame", src_aspect=16 / 9
    )
    style = VirallsStyle(
        headline_text="SỰ THẬT FERRARI 458", narrative_mode="truth_decode", include_outro=False
    )
    bd = bake_static_backdrop(style, lay, brand_dir=tmp_path / "no_brand", topic_text="Ferrari")
    assert bd.backdrop_rgb.shape == (960, 540, 3)

    pdir = tmp_path / "workspace" / "viralls" / "smoke"
    src = _make_source_mp4(pdir / "build" / "source.mp4", width=640, height=360, dur=3.0)
    assert src.is_file()
    proj = VirallsProject(
        slug="smoke",
        source=SourceMeta(
            url="https://youtube.com/watch?v=demo",
            duration_sec=3.0,
            auto_cleanup_source=True,
            shots=[
                ShotInfo(shot_id="S01", start=0.0, end=1.5, mid=0.75, visual_cluster_id="C1"),
                ShotInfo(shot_id="S02", start=1.5, end=3.0, mid=2.25, visual_cluster_id="C2"),
            ],
        ),
        style=style,
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                shot_ids=["S01"],
                src_start=0.0,
                src_end=1.5,
                voice="Mở đầu ấn tượng.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="twist_reveal",
                beat_role="twist",
                shot_ids=["S02"],
                src_start=1.5,
                src_end=3.0,
                voice="Sự thật bất ngờ.",
            ),
        ],
    )
    res = render_viralls(
        proj,
        pdir,
        mode="final",
        voice_provider=_DummyVoiceProvider(),
        library_dir=tmp_path / "library",
        models_dir=tmp_path / "models",
        workspace_dir=tmp_path / "workspace",
        brand_dir=tmp_path / "brand",
        allow_online_assets=False,
        generate_packaging=False,
    )
    assert res.output_path.is_file()
    info = probe_media_info(res.output_path)
    assert info.width == 1080 and info.height == 1920
    assert res.layout_spec_summary["center_x"] == 540
    assert res.source_cleaned is True
    assert not src.exists()
