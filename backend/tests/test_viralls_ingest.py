"""Unit test (mock hoàn toàn, 0 gọi mạng) cho Channel Radar, Smart Ingest & LRU Cache Viralls."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from hbt.viralls.ingest import (
    _build_download_command,
    _normalize_radar_target,
    _remap_transcript_to_segments,
    _summarize_transcript_across_timeline,
    detect_shots,
    ingest_source,
    scan_channel_or_search,
    select_story_segments,
    select_story_segments_with_climax,
)
from hbt.viralls.models import SelectedSegment, SourceMeta, VirallsStyle
from hbt.viralls.storage import (
    cleanup_source_cache,
    create_viralls_project,
    load_viralls_project,
)


def test_normalize_radar_target() -> None:
    assert (
        _normalize_radar_target("@MartiniOfficial", 25)
        == "https://www.youtube.com/@MartiniOfficial/shorts"
    )
    assert (
        _normalize_radar_target("https://youtube.com/@abc/videos", 10)
        == "https://youtube.com/@abc/videos"
    )
    assert _normalize_radar_target("sự thật bugatti", 15) == "ytsearch15:sự thật bugatti"


def test_scan_channel_or_search_with_gemini_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    playlist_payload = {
        "channel": "Martini Official",
        "entries": [
            {
                "id": "v1",
                "url": "v1",
                "title": "Bí mật bên dưới Bugatti",
                "duration": 42,
                "view_count": 900_000,
                "thumbnail": "https://img.example/1.jpg",
            },
            {
                "id": "v2",
                "webpage_url": "https://www.youtube.com/shorts/v2",
                "title": "Clip dài 5 phút",
                "duration": 310,
                "view_count": 50_000,
            },
            {
                "id": "v3",
                "url": "https://www.youtube.com/shorts/v3",
                "title": "Cú lật ở giây cuối",
                "duration": 28,
                "view_count": 1_200_000,
            },
        ],
    }

    seen_calls: list[list[str]] = []

    def fake_run_yt_dlp(args: list[str], *, timeout: float = 180.0) -> str:
        _ = timeout
        seen_calls.append(args)
        return json.dumps(playlist_payload)

    monkeypatch.setattr("hbt.viralls.ingest._run_yt_dlp", fake_run_yt_dlp)

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        body = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "ranked": [
                                            {
                                                "video_id": "v3",
                                                "viral_score": 96,
                                                "curiosity_hook": "Cú lật giây cuối khó tin",
                                                "reason": "Tỉ lệ giữ chân cao",
                                            },
                                            {
                                                "video_id": "v1",
                                                "viral_score": 88,
                                                "curiosity_hook": "Sự thật dưới nắp capo",
                                                "reason": "Gây tò mò mạnh",
                                            },
                                        ]
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
        return httpx.Response(200, json=body)

    results = scan_channel_or_search(
        "@MartiniOfficial",
        limit=25,
        top_k=5,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
    )

    assert seen_calls and "--flat-playlist" in seen_calls[0]
    assert "--dump-single-json" in seen_calls[0]
    assert any("gemini-3.1-flash-lite:generateContent" in u for u in requested_urls)
    assert [c.video_id for c in results] == ["v3", "v1"]
    assert results[0].viral_score == 96
    assert results[0].url == "https://www.youtube.com/shorts/v3"
    assert results[1].url == "https://www.youtube.com/watch?v=v1"


def test_scan_channel_offline_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    playlist_payload = {
        "entries": [
            {"id": "long1", "title": "Long", "duration": 400, "view_count": 100_000},
            {"id": "short_top", "title": "Short Top", "duration": 35, "view_count": 800_000},
            {"id": "short_mid", "title": "Short Mid", "duration": 50, "view_count": 200_000},
        ]
    }
    monkeypatch.setattr(
        "hbt.viralls.ingest._run_yt_dlp",
        lambda args, timeout=180.0: json.dumps(playlist_payload),
    )

    results = scan_channel_or_search("test keyword", limit=10, top_k=2, api_key="")
    assert len(results) == 2
    assert results[0].video_id == "short_top"
    assert results[0].viral_score >= results[1].viral_score


def test_ingest_source_short_and_long_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "workspace"

    # Case 1: Video <= 90s -> tải trực tiếp, KHÔNG dùng --download-sections
    short_meta = {
        "id": "short123",
        "title": "Video ngắn 40s",
        "channel": "HBT Source",
        "uploader_id": "@hbtsource",
        "extractor_key": "Youtube",
        "webpage_url": "https://youtube.com/shorts/short123",
        "duration": 40.0,
    }
    short_calls: list[list[str]] = []

    def fake_short_ytdlp(args: list[str], *, timeout: float = 180.0) -> str:
        _ = timeout
        short_calls.append(args)
        if "--skip-download" in args:
            return json.dumps(short_meta)
        out_idx = args.index("-o") + 1
        Path(args[out_idx]).write_bytes(b"fake-mp4-short")
        return ""

    monkeypatch.setattr("hbt.viralls.ingest._run_yt_dlp", fake_short_ytdlp)
    res_short = ingest_source(
        "https://youtube.com/shorts/short123",
        ws / "viralls" / "short-proj",
        workspace_dir=ws,
    )
    assert res_short.downloaded_section is None
    assert res_short.source_meta.default_credit_label() == "Credit: @hbtsource"
    assert all("--download-sections" not in c for c in short_calls)

    # Case 2: Video > 90s -> Pha 1 chọn section 45-90s, Pha 2 tải bằng --download-sections
    long_meta = {
        "id": "long456",
        "title": "Podcast dài 10 phút",
        "channel": "Tech Channel",
        "channel_url": "https://www.youtube.com/@TechChan",
        "extractor_key": "Youtube",
        "webpage_url": "https://www.youtube.com/watch?v=long456",
        "duration": 600.0,
        "chapters": [{"start_time": 120.0, "end_time": 210.0, "title": "Cú lật"}],
        "heatmap": [{"start_time": 140.0, "end_time": 175.0, "value": 0.99}],
    }
    long_calls: list[list[str]] = []

    def fake_long_ytdlp(args: list[str], *, timeout: float = 180.0) -> str:
        _ = timeout
        long_calls.append(args)
        if "--skip-download" in args:
            return json.dumps(long_meta)
        out_idx = args.index("-o") + 1
        Path(args[out_idx]).write_bytes(b"fake-mp4-section")
        return ""

    monkeypatch.setattr("hbt.viralls.ingest._run_yt_dlp", fake_long_ytdlp)

    def gemini_section_handler(request: httpx.Request) -> httpx.Response:
        assert "gemini-3.1-flash-lite:generateContent" in str(request.url)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "section_start": 135.0,
                                            "section_end": 195.0,
                                            "reason": "Đoạn cao trào nhất theo heatmap",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    res_long = ingest_source(
        "https://www.youtube.com/watch?v=long456",
        ws / "viralls" / "long-proj",
        workspace_dir=ws,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(gemini_section_handler),
    )
    assert res_long.downloaded_section == (135.0, 195.0)
    assert res_long.source_meta.channel_handle == "@TechChan"
    dl_cmd = long_calls[1]
    assert "--download-sections" in dl_cmd
    sec_arg = dl_cmd[dl_cmd.index("--download-sections") + 1]
    assert sec_arg == "*135.00-195.00"


def test_build_download_command_format_and_section(tmp_path: Path) -> None:
    cmd = _build_download_command(
        "https://youtube.com/watch?v=abc",
        tmp_path / "source.mp4",
        section=(10.5, 70.5),
    )
    assert "avc1" in cmd[cmd.index("-f") + 1]
    assert "--download-sections" in cmd
    assert "*10.50-70.50" in cmd


def test_cleanup_source_cache_lru_preserves_project_and_renders(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    slugs = ("oldest-clip", "middle-clip", "newest-clip")
    sources: list[Path] = []
    for idx, slug in enumerate(slugs):
        proj = create_viralls_project(
            ws,
            title=slug,
            slug=slug,
            source=SourceMeta(channel_handle=f"@{slug}"),
            style=VirallsStyle(headline_text=slug.upper(), credit_label=f"Credit: @{slug}"),
        )
        pdir = ws / "viralls" / proj.slug
        bdir = pdir / "build"
        rdir = pdir / "renders"
        bdir.mkdir(parents=True, exist_ok=True)
        rdir.mkdir(parents=True, exist_ok=True)

        src_file = bdir / "source.mp4"
        src_file.write_bytes(b"x" * 1000)
        (rdir / "final.mp4").write_bytes(b"rendered-output")
        mtime = 1_700_000_000 + idx * 100
        os.utime(src_file, (mtime, mtime))
        sources.append(src_file)

    # Trần 2000 bytes -> tổng 3000 bytes phải xóa đúng file cũ nhất (`oldest-clip/build/source.mp4`)
    removed = cleanup_source_cache(ws, max_bytes=2000)
    assert removed == [sources[0]]
    assert not sources[0].exists()
    assert sources[1].exists()
    assert sources[2].exists()

    # Tuyệt đối không đụng vào project.json hay renders/final.mp4
    assert (ws / "viralls" / "oldest-clip" / "renders" / "final.mp4").is_file()
    assert load_viralls_project(ws, "oldest-clip").style.credit_label == "Credit: @oldest-clip"


def test_v5_multi_segment_selection_fallback_and_transcript_remap() -> None:
    dur = 1500.0  # video dài 25 phút
    chapters = [
        {"start_time": 0.0, "end_time": 120.0, "title": "Intro & Top List"},
        {"start_time": 120.0, "end_time": 420.0, "title": "Steve Hamilton"},
        {"start_time": 420.0, "end_time": 750.0, "title": "Ordering Jesko"},
        {"start_time": 750.0, "end_time": 1000.0, "title": "Thanos CEO Clash"},
        {"start_time": 1000.0, "end_time": 1220.0, "title": "Regera Delivery Fail"},
        {"start_time": 1220.0, "end_time": 1500.0, "title": "Jesko Hydraulic Leak"},
    ]
    entries = [(float(m * 30), f"Lời kể phút {m}") for m in range(48)]
    outline = _summarize_transcript_across_timeline(entries, dur, max_chars=2500)
    assert "phút 0" in outline
    assert "phút 45" in outline or "phút 44" in outline or "phút 46" in outline

    # Offline fallback bắt buộc trải đều và giữ 2 chapter cuối (> 1000s)
    fb_segs = select_story_segments(
        {"title": "25m Drama", "chapters": chapters},
        dur,
        entries,
        target_duration_preset="standard_65s",
        api_key="",
    )
    assert 5 <= len(fb_segs) <= 7
    assert fb_segs[0].orig_start < 120.0
    assert any(750.0 <= s.orig_start < 1000.0 for s in fb_segs)
    assert any(s.orig_start >= 1200.0 for s in fb_segs)

    # AI mock multi-segment trả về 6 khúc
    def ai_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        segs = [
            {"orig_start": 10.0, "orig_end": 26.0, "chapter_title": "Intro"},
            {"orig_start": 140.0, "orig_end": 156.0, "chapter_title": "Steve"},
            {"orig_start": 768.0, "orig_end": 786.0, "chapter_title": "Thanos"},
            {"orig_start": 1020.0, "orig_end": 1038.0, "chapter_title": "Regera"},
            {"orig_start": 1240.0, "orig_end": 1260.0, "chapter_title": "Jesko"},
        ]
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps({"segments": segs})}]}}]
            },
        )

    ai_segs = select_story_segments(
        {"title": "25m Drama", "chapters": chapters},
        dur,
        entries,
        target_duration_preset="standard_65s",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(ai_handler),
    )
    assert len(ai_segs) == 5
    assert isinstance(ai_segs[0], SelectedSegment)
    assert ai_segs[-1].orig_start >= 1200.0
    remapped = _remap_transcript_to_segments([(1245.0, "Xe mới rò dầu thủy lực")], ai_segs)
    assert "Jesko" in remapped
    assert "rò dầu thủy lực" in remapped


def test_v51_detect_shots_merge_split_and_climax_enforcement(tmp_path: Path) -> None:
    from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio

    # 1. detect_shots: đoạn 11.0s (> 10s) tự chia sub-shot <= 10s; đổi màu ở 11.0s cắt ranh giới
    clip = tmp_path / "shots.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-f",
            "lavfi",
            "-i",
            "color=c=0x102030:size=320x180:rate=15:duration=11.0",
            "-f",
            "lavfi",
            "-i",
            "color=c=0xF0A010:size=320x180:rate=15:duration=2.0",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        timeout=30.0,
    )
    shots = detect_shots(clip)
    assert len(shots) >= 3
    assert shots[0].shot_id == "S01"
    assert all((s.end - s.start) >= 0.45 for s in shots)
    assert all((s.end - s.start) <= 10.0 for s in shots)

    # 2. Climax enforcement: ép 2 khúc cuối vào vùng climax nếu Gemini bỏ sót timestamp
    dur = 1500.0
    chapters = [
        {"start_time": 0.0, "end_time": 200.0, "title": "Intro"},
        {"start_time": 200.0, "end_time": 1150.0, "title": "Middle"},
        {"start_time": 1150.0, "end_time": 1440.0, "title": "Disaster Delivery"},
        {"start_time": 1440.0, "end_time": 1500.0, "title": "Sponsor Outro"},
    ]
    entries = [(1298.0, "Regera hỏng điện sau 6 km"), (1360.0, "Jesko rò dầu thủy lực")]

    def lazy_climax_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        payload = {
            "climax_facts": [
                {"timestamp_sec": 1298.0, "fact": "Regera hỏng điện sau 6 km"},
                {"timestamp_sec": 1360.0, "fact": "Jesko rò dầu phanh giới hạn 93 mph"},
            ],
            "segments": [
                {"orig_start": 10.0, "orig_end": 28.0, "chapter_title": "Intro"},
                {"orig_start": 400.0, "orig_end": 418.0, "chapter_title": "Middle"},
                {"orig_start": 700.0, "orig_end": 718.0, "chapter_title": "Middle"},
                # Cố tình dừng sớm ở 1245s (bỏ sót 1298 & 1360)
                {"orig_start": 1180.0, "orig_end": 1198.0, "chapter_title": "Party"},
                {"orig_start": 1225.0, "orig_end": 1245.0, "chapter_title": "Arrival"},
            ],
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
        )

    segs, facts = select_story_segments_with_climax(
        {"title": "25m Supercar", "chapters": chapters},
        dur,
        entries,
        target_duration_preset="standard_65s",
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(lazy_climax_handler),
    )
    assert len(facts) == 2
    assert any(s.orig_start - 3.0 <= 1298.0 <= s.orig_end + 3.0 for s in segs[-2:])
    assert any(s.orig_start - 3.0 <= 1360.0 <= s.orig_end + 3.0 for s in segs[-2:])


def test_v54_listicle_single_story_chapter_lock_and_shot_transcripts() -> None:
    from hbt.viralls.ingest import (
        attach_shot_transcripts,
        detect_multi_topic_source,
        select_story_segments_detailed,
    )
    from hbt.viralls.models import ShotInfo

    chapters = [
        {"start_time": 0.0, "end_time": 25.0, "title": "Intro"},
        {"start_time": 25.0, "end_time": 200.0, "title": "Suýt phá sản, được Volkswagen hồi sinh"},
        {"start_time": 200.0, "end_time": 420.0, "title": "Động cơ W16 huyền thoại"},
        {"start_time": 420.0, "end_time": 650.0, "title": "Top speed Key"},
        {"start_time": 650.0, "end_time": 900.0, "title": "Cr7, Benzema - Khách Vip"},
        {"start_time": 900.0, "end_time": 1160.0, "title": "Bugatti tại Việt Nam"},
    ]
    meta = {"title": "15 SỰ THẬT THÚ VỊ - BUGATTI", "chapters": chapters}
    det = detect_multi_topic_source(meta, 1160.0, context_notes="tập trung Bugatti tại Việt Nam")
    assert det["is_multi_topic"] is True
    assert det["matched_chapter"]["title"] == "Bugatti tại Việt Nam"

    entries = [
        (30.0, "Volkswagen mua lại Bugatti"),
        (920.0, "Bugatti Veyron giá 40 tỷ của ông Vũ"),
        (1060.0, "Nhết TV chế Chiron tốn 600 triệu"),
    ]
    segs, facts, chosen_ch = select_story_segments_detailed(
        meta,
        1160.0,
        entries,
        target_duration_preset="standard_65s",
        context_notes="Bugatti tại Việt Nam",
        api_key="",
    )
    assert chosen_ch == "Bugatti tại Việt Nam"
    assert segs
    primary_segs = [s for s in segs if not s.is_broll_supplement]
    broll_segs = [s for s in segs if s.is_broll_supplement]
    assert primary_segs
    assert all(900.0 <= s.orig_start and s.orig_end <= 1160.0 for s in primary_segs)
    assert len(broll_segs) >= 2
    assert any("Nhết TV" in f or "ông Vũ" in f for f in facts)

    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25),
        ShotInfo(shot_id="S02", start=2.5, end=5.5, mid=4.0),
    ]
    attached = attach_shot_transcripts(
        shots, "[0.2s] Bugatti Veyron giá 40 tỷ\n[3.0s] Nhết TV chế khung thép mất 365 ngày"
    )
    assert "Veyron" in attached[0].source_transcript
    assert "Nhết TV" in attached[1].source_transcript

    # Shot nằm trong B-roll supplement phải được gắn nhãn [B-ROLL...] tránh trộn lời chương lạ
    broll_attached = attach_shot_transcripts(
        shots,
        "[0.2s] Câu thoại chương lạ\n[3.0s] Nhết TV chế khung thép",
        selected_segments=[
            SelectedSegment(
                orig_start=200.0,
                orig_end=212.0,
                local_start=0.0,
                local_end=2.6,
                chapter_title="Động cơ W16",
                is_broll_supplement=True,
            )
        ],
    )
    assert "B-ROLL" in broll_attached[0].source_transcript
    assert "Nhết TV" in broll_attached[1].source_transcript


def test_v55_short_chapter_continuous_ingest_no_mid_hole() -> None:
    from hbt.viralls.ingest import select_story_segments_detailed

    chapters = [
        {"start_time": 0.0, "end_time": 40.0, "title": "Intro"},
        {"start_time": 40.0, "end_time": 320.0, "title": "Thiết kế sang trọng"},
        {"start_time": 320.0, "end_time": 720.0, "title": "Động cơ W16"},
        {"start_time": 720.0, "end_time": 1061.0, "title": "Siêu xe đắt nhất"},
        {"start_time": 1061.0, "end_time": 1196.0, "title": "Bugatti tại Việt Nam"},
    ]
    meta = {"title": "15 SỰ THẬT THÚ VỊ - BUGATTI", "chapters": chapters}
    entries = [
        (1070.0, "Bugatti Veyron giá 40 tỷ của Minh Nhựa rồi về tay ông Vũ"),
        (1142.0, "Nhết TV hoàn thiện xe Chiron tự chế và lăn bánh ngoài phố"),
    ]
    segs, _facts, chosen_ch = select_story_segments_detailed(
        meta,
        1196.0,
        entries,
        target_duration_preset="standard_65s",
        context_notes="Bugatti tại Việt Nam",
        api_key="",
    )
    assert chosen_ch == "Bugatti tại Việt Nam"
    primary = [s for s in segs if not s.is_broll_supplement]
    assert len(primary) == 1
    seg = primary[0]
    assert 1064.0 <= seg.orig_start <= 1066.0
    assert 1185.0 <= seg.orig_end <= 1189.0
    # Cảnh xe chế hoàn thiện lăn bánh tại 1142s nằm trọn bên trong, 0 lỗ hổng giữa!
    assert seg.orig_start <= 1142.0 <= seg.orig_end


def test_v551_chapterless_listicle_locks_single_story() -> None:
    from hbt.viralls.ingest import detect_multi_topic_source, select_story_segments_detailed

    meta = {"title": "101 SỰ THẬT THÚ VỊ VỀ FERRARI", "chapters": []}
    info = detect_multi_topic_source(meta, 2400.0)
    assert info["is_multi_topic"] is True
    assert info["is_chapterless_listicle"] is True

    entries = [
        (30.0, "Fact 1 về logo ngựa chồm Ferrari"),
        (900.0, "Fact 40 về phim Cars hoạt hình"),
        (2005.0, "Fact 83 năm 2022 Ferrari triệu hồi 23.000 xe tại Mỹ vì lỗi nắp dầu phanh"),
        (2035.0, "Nắp bình dầu phanh không thoát khí gây mất áp suất nguy hiểm khi chạy"),
    ]
    segs, facts, title = select_story_segments_detailed(
        meta,
        2400.0,
        entries,
        target_duration_preset="standard_65s",
        api_key="",
    )
    assert len(segs) == 1
    assert segs[0].orig_end - segs[0].orig_start <= 90.0
    assert facts and any("phanh" in f.lower() or "ferrari" in f.lower() for f in facts)
    assert isinstance(title, str)
