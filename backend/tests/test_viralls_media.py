"""Unit test Tầng 2 Media: lọc dương tính Wikimedia, chống lặp shot/cluster & trần 4.5s."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.viralls.director.story_director import story_plan_from_project
from hbt.viralls.media.media_planner import (
    MAX_TALKING_HEAD_CABIN_RATIO,
    MAX_VISUAL_CLUSTER_HOLD_S,
    build_media_plan,
)
from hbt.viralls.media.wikimedia_filter import (
    _has_foreign_brand_cooccurrence,
    normalize_wikimedia_series_key,
    resolve_wikimedia_for_beat,
    subject_matches_candidate,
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


def test_wikimedia_subject_lock_rejects_vintage_and_generic_gauges(tmp_path: Path) -> None:
    assert subject_matches_candidate("Honda CR-V", "File:Honda CR-V Touring 2020.jpg") is True
    assert subject_matches_candidate("Honda CR-V", "File:1968 Vintage Convertible.jpg") is False
    img_bytes = _make_photo_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        if "commons.wikimedia.org" in str(req.url):
            pages = {
                "1": {
                    "title": "File:1968 old convertible classic car.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/vintage68.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:V68",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}},
                        }
                    ],
                },
                "2": {
                    "title": "File:Generic car speedometer dashboard gauge.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/gauge.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Gauge",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}},
                        }
                    ],
                },
                "3": {
                    "title": "File:Honda CR-V front 2015.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/honda_crv_real.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:CRV",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}},
                        }
                    ],
                },
            }
            return httpx.Response(200, json={"query": {"pages": pages}})
        return httpx.Response(200, content=img_bytes)

    res = resolve_wikimedia_for_beat(
        beat_id="b01",
        entity="Honda CR-V",
        query="car dashboard speedometer",
        voice="So sánh Honda CR-V 2014.",
        story_subject="Honda CR-V",
        cache_dir=tmp_path / "wiki",
        seen_hashes=[],
        used_urls=set(),
        used_series=set(),
        transport=httpx.MockTransport(handler),
    )
    assert res is not None
    _p, cred = res
    assert "honda_crv_real" in cred.url


def test_talking_head_cabin_cap_and_pause_listen_monotonic(tmp_path: Path) -> None:
    src = _make_video(tmp_path / "cabin169.mp4", width=640, height=360, duration=20.0)
    shots = [
        ShotInfo(
            shot_id="S01",
            start=0.0,
            end=4.0,
            mid=2.0,
            visual_cluster_id="TH1",
            is_talking_head_cabin=True,
        ),
        ShotInfo(
            shot_id="S02",
            start=4.0,
            end=8.0,
            mid=6.0,
            visual_cluster_id="TH2",
            is_talking_head_cabin=True,
        ),
        ShotInfo(shot_id="S03", start=8.0, end=12.0, mid=10.0, visual_cluster_id="EXT1"),
        ShotInfo(shot_id="S04", start=12.0, end=15.0, mid=13.5, visual_cluster_id="QUOTE1"),
        ShotInfo(shot_id="S05", start=15.0, end=19.5, mid=17.2, visual_cluster_id="EXT2"),
    ]
    proj = VirallsProject(
        slug="cabin-cap",
        source=SourceMeta(
            url="https://youtube.com/watch?v=crv",
            duration_sec=20.0,
            shots=shots,
            talking_head_cabin_shot_ids=["S01", "S02"],
        ),
        style=VirallsStyle(narrative_mode="truth_decode", target_duration_preset="short_45s"),
        script_meta=ScriptMeta(
            central_subject="Honda CR-V",
            talking_head_cabin_shot_ids=["S01", "S02"],
        ),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                shot_ids=["S01"],
                src_start=0.0,
                src_end=4.0,
                voice="Beat 1.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="setup_misdirect",
                beat_role="setup",
                shot_ids=["S02"],
                src_start=4.0,
                src_end=8.0,
                voice="Beat 2.",
            ),
            VirallsBeat(
                id="b03",
                slot_type="tension_clue",
                beat_role="evidence",
                shot_ids=["S04"],
                src_start=12.0,
                src_end=15.0,
                voice="",
                orig_audio_mode="pause_listen",
            ),
            VirallsBeat(
                id="b04",
                slot_type="closing_payoff",
                beat_role="payoff",
                shot_ids=["S05"],
                src_start=15.0,
                src_end=19.5,
                voice="Beat 4.",
            ),
        ],
    )
    sp = story_plan_from_project(proj)
    plan = build_media_plan(
        sp,
        proj,
        src,
        voice_durations={"b01": 2.0, "b02": 2.2, "b04": 2.2},
        library_dir=tmp_path / "lib",
        allow_online_assets=False,
    )
    assert plan.talking_head_cabin_ratio <= MAX_TALKING_HEAD_CABIN_RATIO
    assert plan.monotonic_timeline_violations == 0
    # b01 + b02 cannot both take talking_head_cabin consecutively
    th_flags = [sc.is_talking_head_cabin for mb in plan.beats for sc in mb.subclips]
    assert not any(a and b for a, b in zip(th_flags, th_flags[1:], strict=False))
    # pause_listen beat preserved cleanly
    assert plan.beats[2].orig_audio_mode == "pause_listen"
    assert plan.beats[2].subclips[0].src_start >= 12.0 - 0.05


def test_preassigned_wikimedia_photo_not_duplicated_by_fallback(tmp_path: Path) -> None:
    src = _make_video(tmp_path / "camry169.mp4", width=640, height=360, duration=4.0)
    pre_img = tmp_path / "camry_2017_se.jpg"
    pre_img.write_bytes(_make_photo_bytes())
    shots = [ShotInfo(shot_id="S01", start=0.0, end=3.5, mid=1.75, visual_cluster_id="C1")]
    proj = VirallsProject(
        slug="wiki-dedup",
        source=SourceMeta(url="https://youtube.com/watch?v=cam", duration_sec=4.0, shots=shots),
        style=VirallsStyle(narrative_mode="truth_decode", target_duration_preset="short_30s"),
        script_meta=ScriptMeta(central_subject="Toyota Camry"),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                visual_source="wikimedia_photo",
                broll_image_path=str(pre_img),
                broll_url="https://upload.example.org/camry_1.jpg",
                broll_credit="2017 Toyota Camry SE, front right.jpg (CC BY 4.0)",
                src_start=0.0,
                src_end=1.5,
                voice="Toyota Camry nổi tiếng bền bỉ.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="closing_payoff",
                beat_role="payoff",
                visual_source="wikimedia_photo",
                broll_entity_en="Toyota Camry",
                broll_query="Toyota Camry exterior",
                src_start=1.5,
                src_end=3.5,
                voice="Mẫu Toyota Camry này đáng cân nhắc.",
            ),
        ],
    )
    img2 = Image.new("RGB", (640, 400), (20, 120, 45))
    d2 = ImageDraw.Draw(img2)
    d2.rectangle((80, 40, 560, 360), fill=(230, 210, 40))
    buf2 = io.BytesIO()
    img2.save(buf2, format="JPEG", quality=90)
    img2.close()
    bytes_alt = buf2.getvalue()

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "commons.wikimedia.org" in u:
            pages = {
                "1": {
                    "title": "File:2017 Toyota Camry SE, front right.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/camry_1.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:C1",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}},
                        }
                    ],
                },
                "2": {
                    "title": "File:Toyota Camry LE sedan 2022 rear.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.example.org/camry_2.jpg",
                            "mime": "image/jpeg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:C2",
                            "width": 1200,
                            "height": 800,
                            "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}},
                        }
                    ],
                },
            }
            return httpx.Response(200, json={"query": {"pages": pages}})
        return httpx.Response(200, content=bytes_alt if "camry_2" in u else _make_photo_bytes())

    sp = story_plan_from_project(proj)
    plan = build_media_plan(
        sp,
        proj,
        src,
        voice_durations={"b01": 1.6, "b02": 1.6},
        library_dir=tmp_path / "lib",
        allow_online_assets=True,
        transport=httpx.MockTransport(handler),
    )
    img_paths = [sc.image_path for mb in plan.beats for sc in mb.subclips if sc.image_path]
    assert len(img_paths) == 2
    assert img_paths[0] != img_paths[1]
    assert plan.zoom_snapback_events == 0

    # Camera shutter codes (e.g. 1X7A1956 / 1X7A1957) must collapse into the same series key
    k1 = normalize_wikimedia_series_key(
        "Honda CR-V (6th generation) hybrid 1X7A1956.jpg", "Alexander-93"
    )
    k2 = normalize_wikimedia_series_key(
        "Honda CR-V (6th generation) hybrid 1X7A1957.jpg", "Alexander-93"
    )
    assert k1[:2] == k2[:2] and k1[2] is True and k2[2] is True

    # Preceding narration beat must never steal a future pause_listen beat's shot/cluster
    src2 = _make_video(tmp_path / "pause_res.mp4", width=640, height=360, duration=14.0)
    shots2 = [
        ShotInfo(shot_id="S01", start=0.0, end=3.0, mid=1.5, visual_cluster_id="E1"),
        ShotInfo(shot_id="S02", start=3.0, end=8.0, mid=5.5, visual_cluster_id="Q_CLUST"),
        ShotInfo(shot_id="S03", start=8.0, end=13.5, mid=10.5, visual_cluster_id="E2"),
    ]
    proj2 = VirallsProject(
        slug="pause-reserve",
        source=SourceMeta(url="https://youtube.com/watch?v=res", duration_sec=14.0, shots=shots2),
        style=VirallsStyle(narrative_mode="truth_decode", target_duration_preset="short_30s"),
        beats=[
            VirallsBeat(
                id="b01",
                slot_type="hook_bait",
                beat_role="hook",
                shot_ids=["S01"],
                src_start=0.0,
                src_end=3.0,
                voice="Mở đầu.",
            ),
            VirallsBeat(
                id="b02",
                slot_type="tension_clue",
                beat_role="evidence",
                shot_ids=["S02"],
                src_start=4.0,
                src_end=7.0,
                voice="",
                orig_audio_mode="pause_listen",
            ),
            VirallsBeat(
                id="b03",
                slot_type="closing_payoff",
                beat_role="payoff",
                shot_ids=["S03"],
                src_start=8.0,
                src_end=13.5,
                voice="Kết.",
            ),
        ],
    )
    plan2 = build_media_plan(
        story_plan_from_project(proj2),
        proj2,
        src2,
        voice_durations={"b01": 4.0, "b03": 2.0},
        library_dir=tmp_path / "lib2",
        allow_online_assets=False,
    )
    assert plan2.zoom_snapback_events == 0
    assert plan2.max_visual_cluster_hold_s <= MAX_VISUAL_CLUSTER_HOLD_S
    assert (
        plan2.beats[0].subclips[-1].visual_cluster_id
        != plan2.beats[1].subclips[0].visual_cluster_id
    )
