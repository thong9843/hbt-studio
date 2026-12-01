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
    ingest_source,
    scan_channel_or_search,
)
from hbt.viralls.models import SourceMeta, VirallsStyle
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
