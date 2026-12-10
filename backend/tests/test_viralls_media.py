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
from hbt.viralls.models import (
    ScriptMeta,
    ShotInfo,
    SourceMeta,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
)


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
    assert plan.monotonic_timeline_violations == 0
    assert plan.zoom_snapback_events == 0


def test_monotonic_forward_lock_and_global_cluster_dedup(tmp_path: Path) -> None:
    # Video 16:9 gồm 5 đoạn: S01 đỏ, S02 xanh lá, S03 đỏ (trùng S01!), S04 vàng, S05 tím
    src = tmp_path / "essay.mp4"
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
            "color=c=0xd9232e:s=320x180:d=2.0:r=15",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x16a34a:s=320x180:d=2.0:r=15",
            "-f",
            "lavfi",
            "-i",
            "color=c=0xd9232e:s=320x180:d=2.0:r=15",
            "-f",
            "lavfi",
            "-i",
            "color=c=0xfacc15:s=320x180:d=2.0:r=15",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x7c3aed:s=320x180:d=2.0:r=15",
            "-filter_complex",
            "[0:v][1:v][2:v][3:v][4:v]concat=n=5:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        check=True,
    )
    shots = [
        ShotInfo(shot_id=f"S0{i + 1}", start=i * 2.0, end=(i + 1) * 2.0, mid=i * 2.0 + 1.0)
        for i in range(5)
    ]
    # Cố tình gán preferred_shot_id đảo ngược & trùng cụm S03 <-> S01
    proj = VirallsProject(
        slug="essay-mono",
        source=SourceMeta(url="https://youtube.com/watch?v=mono", duration_sec=10.0, shots=shots),
        style=VirallsStyle(narrative_mode="truth_decode", target_duration_preset="short_30s"),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                shot_ids=["S01"],
                src_start=0.0,
                src_end=2.0,
                voice="Mở đầu câu chuyện.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="setup_misdirect",
                beat_role="setup",
                shot_ids=["S04"],
                src_start=6.0,
                src_end=8.0,
                voice="Dẫn chứng tiếp theo.",
            ),
            VirallsBeat(
                id="b03",
                slot_type="tension_clue",
                beat_role="tension",
                shot_ids=["S02"],  # Cố tình đòi tua ngược về S02!
                src_start=2.0,
                src_end=4.0,
                voice="Manh mối không thể tua ngược.",
            ),
            VirallsBeat(
                id="b04",
                slot_type="closing_payoff",
                beat_role="payoff",
                shot_ids=["S03"],  # Cố tình chọn S03 trùng màu S01!
                src_start=4.0,
                src_end=6.0,
                voice="Kết luận xuôi chiều.",
            ),
        ],
    )
    sp = story_plan_from_project(proj)
    plan = build_media_plan(
        sp,
        proj,
        src,
        voice_durations={"b01": 1.6, "b02": 1.6, "b03": 1.6, "b04": 1.6},
        library_dir=tmp_path / "lib",
        allow_online_assets=False,
    )
    assert MAX_VISUAL_CLUSTER_HOLD_S == 3.5
    assert plan.monotonic_timeline_violations == 0
    assert plan.zoom_snapback_events == 0
    assert plan.repeated_visual_cluster_beats == ()
    used_sids = [sc.shot_id for mb in plan.beats for sc in mb.subclips]
    # S03 (cùng cụm đỏ với S01) phải bị chặn hoàn toàn
    assert "S03" not in used_sids
    assert all(sc.is_static_clip for mb in plan.beats for sc in mb.subclips)

    # Ngay cả khi allow_online_assets=True, b02 không nhảy cóc tới S04 làm đói b03/b04
    plan_online_guard = build_media_plan(
        sp,
        proj,
        src,
        voice_durations={"b01": 1.6, "b02": 1.6, "b03": 1.6, "b04": 1.6},
        library_dir=tmp_path / "lib",
        allow_online_assets=True,
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    assert [mb.subclips[0].shot_id for mb in plan_online_guard.beats] == [
        "S01",
        "S02",
        "S04",
        "S05",
    ]
    assert plan_online_guard.monotonic_timeline_violations == 0


def test_twist_forward_5_slots_block_early_spoiler_and_tail_rewind(tmp_path: Path) -> None:
    src = _make_video(tmp_path / "twist24.mp4", width=360, height=640, duration=24.0)
    shots = [
        ShotInfo(shot_id=f"S{i + 1:02d}", start=i * 2.0, end=(i + 1) * 2.0, mid=i * 2.0 + 1.0)
        for i in range(12)
    ]
    proj = VirallsProject(
        slug="twist-fwd",
        source=SourceMeta(url="https://youtube.com/shorts/twist", duration_sec=24.0, shots=shots),
        style=VirallsStyle(
            narrative_mode="plot_twist_misdirect", target_duration_preset="short_30s"
        ),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                src_start=0.0,
                src_end=4.0,
                voice="Ô 1.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="setup_misdirect",
                beat_role="setup",
                src_start=4.0,
                src_end=8.0,
                voice="Ô 2.",
            ),
            VirallsBeat(
                id="b03",
                slot_type="tension_clue",
                beat_role="tension",
                src_start=10.0,
                src_end=14.0,
                voice="Ô 3.",
            ),
            VirallsBeat(
                id="b04",
                slot_type="twist_reveal",
                beat_role="twist",
                src_start=14.0,
                src_end=19.0,
                voice="Ô 4.",
            ),
            VirallsBeat(
                id="b05",
                slot_type="closing_payoff",
                beat_role="payoff",
                src_start=8.0,
                src_end=10.0,
                voice="Ô 5.",
            ),
        ],
    )
    sp = story_plan_from_project(proj)
    plan = build_media_plan(
        sp,
        proj,
        src,
        voice_durations={"b01": 2.0, "b02": 2.0, "b03": 2.0, "b04": 2.0, "b05": 2.0},
        library_dir=tmp_path / "lib",
        allow_online_assets=False,
    )
    assert plan.monotonic_timeline_violations == 0
    assert plan.zoom_snapback_events == 0
    # Ô 1–2 không vượt 40% (9.6s), Ô 5 nằm ở đoạn kết >= 18.0s (không tua ngược về giữa)
    assert plan.beats[1].subclips[-1].src_end <= 24.0 * 0.40 + 0.05
    assert plan.beats[4].subclips[0].src_start >= 24.0 * 0.78


def test_banned_off_brand_tail_routes_to_exact_model_wikimedia(tmp_path: Path) -> None:
    src = _make_video(tmp_path / "fer169.mp4", width=640, height=360, duration=8.0)
    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25, visual_cluster_id="C1"),
        ShotInfo(
            shot_id="S02",
            start=2.5,
            end=5.5,
            mid=4.0,
            visual_cluster_id="C2",
            source_transcript="Như mẫu xe điện VinFast VF 8 trên đường phố.",
        ),
    ]
    proj = VirallsProject(
        slug="fer-wiki-fb",
        source=SourceMeta(
            url="https://youtube.com/watch?v=fer",
            duration_sec=8.0,
            shots=shots,
            banned_shot_ids=["S02"],
        ),
        style=VirallsStyle(narrative_mode="truth_decode", target_duration_preset="short_30s"),
        script_meta=ScriptMeta(off_topic_brand_banned_ids=["S02"]),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                shot_ids=["S01"],
                src_start=0.0,
                src_end=2.5,
                voice="Siêu xe Ferrari kinh điển.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="closing_payoff",
                beat_role="payoff",
                shot_ids=["S02"],
                src_start=2.5,
                src_end=5.5,
                voice="Mẫu Ferrari SF90 Stradale ra đời hoàn toàn từ nội bộ.",
                broll_entity_en="ferrari showroom modern",
                broll_query="ferrari supercar showroom",
            ),
        ],
    )
    img_bytes = _make_photo_bytes()
    seen_queries: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "commons.wikimedia.org" in str(req.url):
            seen_queries.append(str(req.url))
            pages = {
                "1": {
                    "title": "File:Ferrari SF90 Stradale 2020.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/sf90_real.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:SF90",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {
                                "LicenseShortName": {"value": "CC BY 4.0"},
                                "Artist": {"value": "AutoSpot"},
                            },
                        }
                    ],
                }
            }
            return httpx.Response(200, json={"query": {"pages": pages}})
        return httpx.Response(200, content=img_bytes)

    sp = story_plan_from_project(proj)
    plan = build_media_plan(
        sp,
        proj,
        src,
        voice_durations={"b01": 1.8, "b02": 2.0},
        library_dir=tmp_path / "lib",
        allow_online_assets=True,
        transport=httpx.MockTransport(handler),
    )
    used_shots = [sc.shot_id for mb in plan.beats for sc in mb.subclips if sc.shot_id]
    assert "S02" not in used_shots
    assert plan.beats[1].subclips[0].visual_source == "wikimedia_photo"
    assert any("SF90" in q for q in seen_queries)
