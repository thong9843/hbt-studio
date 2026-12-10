"""Unit test (mock hoàn toàn, 0 gọi mạng) cho Channel Radar, Smart Ingest & LRU Cache Viralls."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.viralls.director.ingest import (
    _build_dl_cmd,
    attach_shot_transcripts,
    discover_sources_for_topic,
    ingest_source,
    scan_channel_or_search,
    select_story_segments_detailed,
)
from hbt.viralls.models import SelectedSegment, ShotInfo, SourceMeta
from hbt.viralls.storage import cleanup_source_cache, create_viralls_project, load_viralls_project


def _make_tiny_mp4(path: Path, duration: float = 2.5) -> Path:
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
            f"color=c=0x112233:s=320x180:d={duration:.1f}:r=15",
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


def test_build_dl_cmd_uses_section_only_when_requested(tmp_path: Path) -> None:
    cmd_full = _build_dl_cmd("https://youtube.com/shorts/abc", tmp_path / "src.mp4")
    assert "--download-sections" not in cmd_full
    cmd_sec = _build_dl_cmd(
        "https://youtube.com/watch?v=xyz", tmp_path / "sec.mp4", section=(12.0, 72.0)
    )
    assert "--download-sections" in cmd_sec
    assert any("12.00-72.00" in a for a in cmd_sec)


def test_scan_channel_with_gemini_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    playlist_payload = {
        "entries": [
            {"id": "v1", "title": "Clip 1", "duration": 42, "view_count": 50_000},
            {"id": "v2", "title": "Clip 2", "duration": 55, "view_count": 90_000},
            {"id": "v3", "title": "Clip 3", "duration": 29, "view_count": 210_000},
        ]
    }
    seen_calls: list[list[str]] = []

    def fake_run_yt_dlp(args: list[str], *, timeout: float = 180.0) -> str:
        _ = timeout
        seen_calls.append(args)
        return json.dumps(playlist_payload)

    monkeypatch.setattr("hbt.viralls.director.ingest._run_yt_dlp", fake_run_yt_dlp)
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        ranked = [
            {"video_id": "v3", "viral_score": 96, "curiosity_hook": "Cú lật", "reason": "Mạnh"},
            {"video_id": "v1", "viral_score": 88, "curiosity_hook": "Bí mật", "reason": "Tò mò"},
        ]
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps({"ranked": ranked})}]}}]
            },
        )

    results = scan_channel_or_search(
        "@MartiniOfficial",
        limit=25,
        top_k=5,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(handler),
    )
    assert seen_calls and "--flat-playlist" in seen_calls[0]
    assert any("gemini-3.1-flash-lite:generateContent" in u for u in requested_urls)
    assert [c.video_id for c in results] == ["v3", "v1"]
    assert results[0].url == "https://www.youtube.com/watch?v=v3"


def test_ingest_source_short_and_long_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "workspace"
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

    def fake_short(args: list[str], *, timeout: float = 180.0) -> str:
        _ = timeout
        short_calls.append(args)
        if "--skip-download" in args:
            return json.dumps(short_meta)
        Path(args[args.index("-o") + 1]).write_bytes(b"fake-mp4-short")
        return ""

    monkeypatch.setattr("hbt.viralls.director.ingest._run_yt_dlp", fake_short)
    res_short = ingest_source(
        "https://youtube.com/shorts/short123",
        ws / "viralls" / "short-proj",
        workspace_dir=ws,
        enable_whisper_transcript=False,
    )
    assert res_short.downloaded_section is None
    assert res_short.source_meta.default_credit_label() == "Credit: @hbtsource"
    assert all("--download-sections" not in c for c in short_calls)

    long_meta = {
        "id": "long456",
        "title": "Podcast dài 10 phút",
        "channel": "Tech Channel",
        "channel_url": "https://www.youtube.com/@TechChan",
        "extractor_key": "Youtube",
        "webpage_url": "https://www.youtube.com/watch?v=long456",
        "duration": 600.0,
        "chapters": [{"start_time": 120.0, "end_time": 210.0, "title": "Cú lật"}],
    }
    long_calls: list[list[str]] = []

    def fake_long(args: list[str], *, timeout: float = 180.0) -> str:
        _ = timeout
        long_calls.append(args)
        if "--skip-download" in args:
            return json.dumps(long_meta)
        _make_tiny_mp4(Path(args[args.index("-o") + 1]), duration=1.5)
        return ""

    monkeypatch.setattr("hbt.viralls.director.ingest._run_yt_dlp", fake_long)
    res_long = ingest_source(
        "https://www.youtube.com/watch?v=long456",
        ws / "viralls" / "long-proj",
        workspace_dir=ws,
        enable_whisper_transcript=False,
        api_key="",
    )
    assert res_long.selected_segments and len(res_long.selected_segments) >= 1
    assert any("--download-sections" in c for c in long_calls)


def test_listicle_single_chapter_lock_and_shot_transcripts() -> None:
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
    segs, facts, chosen_ch = select_story_segments_detailed(
        meta,
        1196.0,
        entries,
        target_duration_preset="standard_65s",
        context_notes="Bugatti tại Việt Nam",
        api_key="",
    )
    assert chosen_ch == "Bugatti tại Việt Nam"
    assert isinstance(facts, list)
    primary = [s for s in segs if not s.is_broll_supplement]
    assert len(primary) == 1
    assert primary[0].orig_start <= 1142.0 <= primary[0].orig_end

    shots = [
        ShotInfo(shot_id="S01", start=0.0, end=2.5, mid=1.25),
        ShotInfo(shot_id="S02", start=2.5, end=5.5, mid=4.0),
    ]
    broll_seg = SelectedSegment(
        orig_start=200.0,
        orig_end=212.0,
        local_start=0.0,
        local_end=2.6,
        chapter_title="Động cơ W16",
        is_broll_supplement=True,
    )
    attached = attach_shot_transcripts(
        shots,
        "[0.2s] Câu thoại chương lạ\n[3.0s] Nhết TV chế khung thép",
        selected_segments=[broll_seg],
    )
    assert "B-ROLL" in attached[0].source_transcript
    assert "Nhết TV" in attached[1].source_transcript


def test_lru_cache_eviction(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    p_old = create_viralls_project(
        ws, title="Old", slug="old-proj", source=SourceMeta(url="https://youtube.com/shorts/1")
    )
    p_new = create_viralls_project(
        ws, title="New", slug="new-proj", source=SourceMeta(url="https://youtube.com/shorts/2")
    )
    s_old = ws / "viralls" / p_old.slug / "build" / "source.mp4"
    s_new = ws / "viralls" / p_new.slug / "build" / "source.mp4"
    s_old.parent.mkdir(parents=True, exist_ok=True)
    s_new.parent.mkdir(parents=True, exist_ok=True)
    s_old.write_bytes(b"x" * 1024)
    s_new.write_bytes(b"y" * 1024)
    os.utime(s_old, (1000, 1000))
    os.utime(s_new, (2000, 2000))
    removed = cleanup_source_cache(ws, max_bytes=1200)
    assert s_old in removed
    assert not s_old.exists()
    assert s_new.exists()
    assert load_viralls_project(ws, "old-proj").slug == "old-proj"


def test_discover_sources_for_topic_and_multi_window_ingest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search_payload = {
        "entries": [
            {
                "id": "cam1",
                "title": "Đánh giá chi tiết Toyota Camry 2022 sau 2 năm sử dụng",
                "channel": "AutoPro VN",
                "duration": 660,
                "view_count": 320_000,
            },
            {
                "id": "cam2",
                "title": "Short quảng cáo Camry 12s",
                "channel": "Ads",
                "duration": 12,
                "view_count": 10_000,
            },
            {
                "id": "cam3",
                "title": "Vì sao người Việt vẫn chọn Toyota Camry 2022?",
                "channel": "Xe Hay",
                "duration": 540,
                "view_count": 280_000,
            },
        ]
    }
    calls: list[list[str]] = []

    def fake_ytdlp(args: list[str], *, timeout: float = 180.0) -> str:
        _ = timeout
        calls.append(args)
        return json.dumps(search_payload)

    monkeypatch.setattr("hbt.viralls.director.ingest._run_yt_dlp", fake_ytdlp)

    def gemini_rank(_req: httpx.Request) -> httpx.Response:
        ranked = [
            {
                "video_id": "cam1",
                "viral_score": 94,
                "curiosity_hook": "Camry 2022 thực tế",
                "reason": "Review chi tiết 11 phút",
            },
            {
                "video_id": "cam3",
                "viral_score": 89,
                "curiosity_hook": "Lý do chọn Camry",
                "reason": "Phân tích sâu",
            },
        ]
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps({"ranked": ranked})}]}}]
            },
        )

    picked = discover_sources_for_topic(
        "Làm video về sự thật Toyota Camry 2022 vì sao trở nên hot",
        limit=6,
        top_k=2,
        api_key="AIzaSyTestKey123456789012345678901234",
        transport=httpx.MockTransport(gemini_rank),
    )
    assert calls and any(a.startswith("ytsearch6:") for a in calls[0])
    assert [c.video_id for c in picked] == ["cam1", "cam3"]

    # Multi-window ingest cho video review dài 660s: AI trả mỗi khúc đầu -> tự trải đều 10%-85%
    meta_long = {
        "title": "Đánh giá Honda CR-V cũ tầm 400 triệu",
        "chapters": [
            {"start_time": 0.0, "end_time": 45.0, "title": "Intro"},
            {"start_time": 45.0, "end_time": 610.0, "title": "Trải nghiệm thực tế"},
            {"start_time": 610.0, "end_time": 660.0, "title": "Outro"},
        ],
    }
    entries = [
        (120.0, "Ngoại thất Honda CR-V 2014 rất bền dáng"),
        (310.0, "Hàng ghế sau và cốp rộng vượt trội xe hạng B mới"),
        (460.0, "Mức tiêu hao nhiên liệu và bảo dưỡng CR-V 400 triệu"),
    ]
    segs, _facts, _ch = select_story_segments_detailed(
        meta_long,
        660.0,
        entries,
        target_duration_preset="short_45s",
        context_notes="So sánh mua Honda CR-V cũ tầm 400 triệu với xe hạng B mới",
        api_key="",
    )
    assert 3 <= len(segs) <= 4
    assert segs[0].orig_start >= 55.0
    assert segs[-1].orig_end <= 610.0
    assert (segs[-1].orig_start - segs[0].orig_start) >= 240.0
