"""Unit test Tầng 2 Media: lọc dương tính Wikimedia, chống lặp shot/cluster & trần 4.5s."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.viralls.director.story_director import story_plan_from_project
from hbt.viralls.media.media_planner import MAX_VISUAL_CLUSTER_HOLD_S, build_media_plan
from hbt.viralls.media.wikimedia_filter import (
    _has_foreign_brand_cooccurrence,
    normalize_wikimedia_series_key,
    resolve_wikimedia_for_beat,
)
from hbt.viralls.models import ShotInfo, SourceMeta, VirallsBeat, VirallsProject, VirallsStyle


def _make_video(path: Path, *, width: int = 360, height: int = 640, duration: float = 12.0) -> Path:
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
            f"color=c=0x1e293b:s={width}x{height}:d={duration:.1f}:r=15",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
    )
    return path


def _make_photo_bytes() -> bytes:
    im = Image.new("RGB", (640, 400), (40, 65, 95))
    d = ImageDraw.Draw(im)
    d.rectangle((60, 80, 580, 320), fill=(180, 40, 45))
    d.ellipse((140, 140, 280, 280), fill=(25, 25, 25))
    d.ellipse((360, 140, 500, 280), fill=(25, 25, 25))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    im.close()
    return buf.getvalue()


def test_wikimedia_foreign_brand_rejection_and_series_dedup(tmp_path: Path) -> None:
    assert (
        _has_foreign_brand_cooccurrence(
            "Ford GT1 vs Ferrari 458 race.jpg",
            target_brands={"ferrari"},
        )
        is True
    )
    k1 = normalize_wikimedia_series_key("Ferrari 458 Italia front 01.jpg", artist="CarSpotter")
    k2 = normalize_wikimedia_series_key("Ferrari 458 Italia front 02.jpg", artist="CarSpotter")
    assert k1[:2] == k2[:2] and k1[2] is True and k2[2] is True

    img_bytes = _make_photo_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        if "commons.wikimedia.org" in str(req.url):
            pages = {
                "1": {
                    "title": "File:Ford GT1 vs Ferrari 458.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/bad_ford.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Bad",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {
                                "LicenseShortName": {"value": "CC BY 4.0"},
                                "Artist": {"value": "A"},
                            },
                        }
                    ],
                },
                "2": {
                    "title": "File:Ferrari 458 brake reservoir.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/good_ferrari.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Good",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {
                                "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                "Artist": {"value": "EnzoPhoto"},
                            },
                        }
                    ],
                },
            }
            return httpx.Response(200, json={"query": {"pages": pages}})
        return httpx.Response(200, content=img_bytes)

    res = resolve_wikimedia_for_beat(
        beat_id="b01",
        entity="Ferrari 458",
        query="Ferrari 458 brake reservoir",
        voice="Hệ thống phanh xe Ferrari.",
        story_subject="Ferrari 458",
        cache_dir=tmp_path / "wiki",
        seen_hashes=[],
        used_urls=set(),
        used_series=set(),
        transport=httpx.MockTransport(handler),
    )
    assert res is not None
    path, credit = res
    assert path.is_file()
    assert "good_ferrari" in credit.url


def test_media_plan_locks_vertical_source_video_and_splits_long_beats(tmp_path: Path) -> None:
    src = _make_video(tmp_path / "vert.mp4", width=360, height=640, duration=15.0)
    shots = [
        ShotInfo(
            shot_id=f"S0{i}",
            start=i * 2.0,
            end=(i + 1) * 2.0,
            mid=i * 2.0 + 1.0,
            visual_cluster_id=f"C{i}",
        )
        for i in range(7)
    ]
    proj = VirallsProject(
        slug="vert-twist",
        source=SourceMeta(url="https://youtube.com/shorts/abc", duration_sec=15.0, shots=shots),
        style=VirallsStyle(
            narrative_mode="plot_twist_misdirect", target_duration_preset="short_30s"
        ),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                visual_source="wikimedia_photo",
                shot_ids=["S00"],
                src_start=0.0,
                src_end=2.0,
                voice="Mở đầu kịch tính.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="twist_reveal",
                beat_role="twist",
                visual_source="source_video",
                shot_ids=["S01"],
                src_start=2.0,
                src_end=4.0,
                voice="Cú lật không ai ngờ tới.",
            ),
            VirallsBeat(
                id="b03",
                slot_type="closing_payoff",
                beat_role="payoff",
                visual_source="source_video",
                shot_ids=["S02"],
                src_start=4.0,
                src_end=6.0,
                voice="Đoạn kết dài để kiểm tra tự chia nhỏ không vượt trần bốn phẩy năm giây.",
            ),
        ],
    )
    sp = story_plan_from_project(proj)
    plan = build_media_plan(
        sp,
        proj,
        src,
        voice_durations={"b01": 2.0, "b02": 3.0, "b03": 7.5},
        library_dir=tmp_path / "lib",
        allow_online_assets=False,
    )
    assert plan.locked_source_video_only is True
    assert len(plan.beats) == 3
    assert all(mb.visual_source == "source_video" for mb in plan.beats)
    assert len(plan.beats[-1].subclips) >= 2
    assert plan.max_visual_cluster_hold_s <= MAX_VISUAL_CLUSTER_HOLD_S
    assert plan.repeated_shot_ids == ()
    assert plan.consecutive_same_motion == 0
