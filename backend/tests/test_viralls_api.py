"""Kiểm thử API `/api/viralls/*`, PacingGovernor, Job Queue SSE, Path Traversal & Media Index."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from hbt.config import Settings
from hbt.main import create_app
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import WINDOWS_LOW_PRIO_FLAGS
from hbt.viralls.contracts import VirallsRenderResult
from hbt.viralls.models import (
    ContactSheetMeta,
    IngestResult,
    ScriptMeta,
    SourceMeta,
    ThumbnailConfig,
    ViralCandidate,
    VirallsBeat,
    VirallsProject,
    VirallsScriptResult,
    VirallsStyle,
)
from hbt.viralls.storage import save_viralls_project, viralls_project_dir


def _make_tiny_mp4(path: Path, duration: float = 4.0) -> Path:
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
            f"testsrc2=size=360x640:rate=30:duration={duration:.1f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
    )
    return path


def _make_client(tmp_path: Path) -> tuple[TestClient, Path]:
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
    return TestClient(app), ws


def test_viralls_radar_create_crud_preflight_and_traversal(tmp_path: Path) -> None:
    client, ws = _make_client(tmp_path)

    # 1. Radar trả Top 5 ứng viên
    fake_candidates = [
        ViralCandidate(
            video_id=f"vid{i}",
            url=f"https://youtube.com/shorts/vid{i}",
            title=f"Clip Hot #{i}",
            channel="@demo_channel",
            duration_sec=28.0 + i,
            view_count=150_000 + i * 1000,
            thumbnail="https://i.ytimg.com/vi/demo/hqdefault.jpg",
            viral_score=95 - i * 3,
            curiosity_hook=f"Câu mồi #{i}",
            reason="Giữ chân cao",
        )
        for i in range(5)
    ]
    with patch("hbt.api.viralls.scan_channel_or_search", return_value=fake_candidates):
        r_radar = client.post(
            "/api/viralls/radar",
            json={"query_or_handle": "@demo_channel", "limit": 20},
        )
    assert r_radar.status_code == 200
    radar_items = r_radar.json()["items"]
    assert len(radar_items) == 5
    assert radar_items[0]["viral_score"] == 95
    assert radar_items[0]["duration"] == 28.0

    # 2. Tạo dự án qua POST /api/viralls/projects (SSE Job engine='viralls')
    def fake_ingest(url: str, dest_dir: Path, **kwargs):
        src = _make_tiny_mp4(dest_dir / "build" / "source.mp4", duration=4.5)
        return IngestResult(
            source_path=src,
            source_meta=SourceMeta(
                url=url,
                platform="youtube",
                video_id="vid0",
                channel_name="Demo Channel",
                channel_handle="@demo_channel",
                original_title="Video Gốc Siêu Hot",
                duration_sec=4.5,
            ),
            transcript="Đoạn mở đầu bất ngờ.",
        )

    def fake_script(src_path: Path, src_meta: SourceMeta, **kwargs):
        cs_path = Path(
            kwargs.get("contact_sheet_path") or (src_path.parent.parent / "contact_sheet.jpg")
        )
        cs_path.write_bytes(b"fake-jpg")
        beats = [
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=0.0,
                src_end=1.8,
                voice="Cảnh này làm cả mạng xã hội chấn động.",
                impact_fx="slow_push_in",
                focus_xy=(0.48, 0.42),
            ),
            VirallsBeat(
                id="b02",
                beat_role="twist",
                intensity=5,
                src_start=1.8,
                src_end=4.2,
                voice="Và sự thật phía sau còn bất ngờ hơn.",
                impact_fx="freeze_red_callout",
                focus_xy=(0.52, 0.50),
                callout_text="CHẤN ĐỘNG",
            ),
        ]
        return VirallsScriptResult(
            headline_text="SỰ THẬT PHÍA SAU VIDEO",
            thumbnail_hook="SỰ THẬT CHẤN ĐỘNG",
            hero_beat_id="b02",
            beats=beats,
            thumbnail=ThumbnailConfig(
                preset="red_spotlight",
                hook_text="SỰ THẬT CHẤN ĐỘNG",
                hero_beat_id="b02",
                focus_xy=(0.52, 0.50),
            ),
            contact_sheet=ContactSheetMeta(
                image_path=cs_path,
                width=640,
                height=360,
                cols=2,
                rows=1,
                frame_count=2,
                duration_sec=4.5,
                timestamps_sec=[0.5, 2.5],
            ),
        )

    with (
        patch("hbt.viralls.director.ingest.ingest_source", side_effect=fake_ingest),
        patch(
            "hbt.viralls.director.story_director.generate_viralls_script", side_effect=fake_script
        ),
    ):
        r_create = client.post(
            "/api/viralls/projects",
            json={"url": "https://youtube.com/shorts/vid0", "slug": "demo-v4"},
        )
        assert r_create.status_code == 202
        job_id = r_create.json()["job_id"]
        slug = r_create.json()["slug"]
        assert slug == "demo-v4"

        deadline = time.time() + 6.0
        while time.time() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()
            if j["status"] == "done":
                break
            time.sleep(0.03)
        job_info = client.get(f"/api/jobs/{job_id}").json()
        assert job_info["status"] == "done"
        assert job_info["engine"] == "viralls"
        assert job_info["route"] == "/viralls?slug=demo-v4"

    # 3. GET /projects & GET /projects/{slug}
    r_list = client.get("/api/viralls/projects")
    assert r_list.status_code == 200
    assert len(r_list.json()["items"]) == 1
    assert r_list.json()["items"][0]["slug"] == "demo-v4"

    r_get = client.get("/api/viralls/projects/demo-v4")
    assert r_get.status_code == 200
    detail = r_get.json()
    assert detail["files"]["has_source"] is True
    assert detail["files"]["has_contact_sheet"] is True
    assert detail["files"]["has_final"] is False

    # 4. PUT /projects/{slug}: lưu focus_xy & ép PacingGovernor & từ chối credit rỗng
    proj = detail["project"]
    r_bad_credit = client.put(
        "/api/viralls/projects/demo-v4",
        json={"style": {**proj["style"], "credit_label": "   "}},
    )
    assert r_bad_credit.status_code == 422

    # Gửi 4 beats vi phạm PacingGovernor (3 beat intensity=5, 2 freeze_red_callout liên tiếp)
    bad_beats = [
        {
            **proj["beats"][0],
            "id": "b01",
            "intensity": 5,
            "impact_fx": "freeze_red_callout",
            "focus_xy": [0.35, 0.62],
        },
        {
            **proj["beats"][1],
            "id": "b02",
            "intensity": 5,
            "impact_fx": "freeze_red_callout",
            "focus_xy": [0.40, 0.55],
        },
        {**proj["beats"][0], "id": "b03", "intensity": 5, "impact_fx": "punch_zoom_shake"},
        {**proj["beats"][1], "id": "b04", "intensity": 4, "impact_fx": "slow_push_in"},
    ]
    r_put = client.put(
        "/api/viralls/projects/demo-v4",
        json={"beats": bad_beats},
    )
    assert r_put.status_code == 200
    saved_beats = r_put.json()["project"]["beats"]
    assert saved_beats[0]["focus_xy"] == [0.35, 0.62]
    assert sum(1 for b in saved_beats if b["intensity"] == 5) <= 2
    assert sum(1 for b in saved_beats if b["impact_fx"] == "freeze_red_callout") <= 1

    # 5. Preflight + Khung hình beat cho FocusPickerPreview
    r_pf = client.post("/api/viralls/projects/demo-v4/preflight")
    assert r_pf.status_code == 200
    pf_data = r_pf.json()
    assert pf_data["ok"] is True
    assert (
        pf_data["storyboard_url"]
        == "/api/viralls/projects/demo-v4/file/preflight_contact_sheet.jpg"
    )

    r_frame = client.get("/api/viralls/projects/demo-v4/beats/b01/frame.jpg")
    assert r_frame.status_code == 200
    assert r_frame.headers["content-type"] == "image/jpeg"

    # 6. GET /file/{relpath}: phục vụ hợp lệ & chặn traversal
    r_ok_file = client.get("/api/viralls/projects/demo-v4/file/preflight_contact_sheet.jpg")
    assert r_ok_file.status_code == 200
    r_trav1 = client.get("/api/viralls/projects/demo-v4/file/%2e%2e/project.json")
    assert r_trav1.status_code in (400, 422, 404)
    r_trav2 = client.get("/api/viralls/projects/demo-v4/file/..%5cproject.json")
    assert r_trav2.status_code in (400, 422, 404)

    # 7. DELETE /projects/{slug}
    r_del = client.delete("/api/viralls/projects/demo-v4")
    assert r_del.status_code == 200
    assert not (ws / "viralls" / "demo-v4").exists()


def test_viralls_render_job_packaging_and_media_index(tmp_path: Path) -> None:
    client, ws = _make_client(tmp_path)
    slug = "render-v4"
    pdir = viralls_project_dir(ws, slug)
    src = _make_tiny_mp4(pdir / "build" / "source.mp4", duration=3.0)

    proj = VirallsProject(
        slug=slug,
        source=SourceMeta(
            url="https://youtube.com/shorts/demo_r",
            channel_handle="@kenh_goc",
            original_title="Thí nghiệm nam châm cực mạnh",
            duration_sec=3.0,
        ),
        style=VirallsStyle(
            headline_text="THÍ NGHIỆM NAM CHÂM",
            credit_label="Credit: @kenh_goc",
        ),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=0.0,
                src_end=1.5,
                voice="Chuyện gì xảy ra khi thả nam châm.",
                impact_fx="freeze_red_callout",
                focus_xy=(0.5, 0.5),
            ),
            VirallsBeat(
                id="b02",
                beat_role="payoff",
                intensity=3,
                src_start=1.5,
                src_end=3.0,
                voice="Kết quả thật sự bất ngờ.",
                impact_fx="slow_push_in",
                focus_xy=(0.45, 0.55),
            ),
        ],
        thumbnail=ThumbnailConfig(
            preset="red_spotlight",
            hook_text="NAM CHÂM CỰC MẠNH",
            hero_beat_id="b01",
            focus_xy=(0.5, 0.5),
        ),
    )
    save_viralls_project(ws, proj)

    started_evt = threading.Event()
    release_evt = threading.Event()

    def fake_render_viralls(project, project_dir, **kwargs):
        on_prog = kwargs.get("on_progress")
        if on_prog:
            on_prog(52.0, "Render", "Đang dựng khung hình final (60fps)...")
        started_evt.set()
        release_evt.wait(5.0)
        rdir = Path(project_dir) / "renders"
        rdir.mkdir(parents=True, exist_ok=True)
        final_mp4 = _make_tiny_mp4(rdir / "final.mp4", duration=2.5)
        cover_9 = rdir / "cover_9x16.jpg"
        cover_3 = rdir / "youtube_3x2.jpg"
        cover_9.write_bytes(b"jpg-9x16")
        cover_3.write_bytes(b"jpg-3x2")
        pub_txt = rdir / "publish.txt"
        pub_txt.write_text(
            "THÍ NGHIỆM NAM CHÂM\nCredit: @kenh_goc\nSource: https://youtube.com/shorts/demo_r",
            encoding="utf-8",
        )
        pub_json = rdir / "publish_kit.json"
        pub_json.write_text(
            json.dumps({"titles": ["Title A", "Title B", "Title C"]}), encoding="utf-8"
        )
        return VirallsRenderResult(
            mode="final",
            output_path=final_mp4,
            master_audio_path=Path(project_dir) / "build" / "master.wav",
            width=1080,
            height=1920,
            fps=60,
            duration_sec=2.5,
            alignment_source="whisper",
            integrated_lufs=-14.0,
            cover_9x16_path=cover_9,
            youtube_3x2_path=cover_3,
            publish_txt_path=pub_txt,
            publish_kit_path=pub_json,
        )

    with patch("hbt.viralls.pipeline.render_viralls", side_effect=fake_render_viralls):
        r_ren = client.post(
            f"/api/viralls/projects/{slug}/render",
            json={"mode": "final", "generate_packaging": True},
        )
        assert r_ren.status_code == 202
        job_id = r_ren.json()["job_id"]
        assert started_evt.wait(5.0)

        active = client.get("/api/jobs").json()
        assert any(row["id"] == job_id and row["engine"] == "viralls" for row in active)
        release_evt.set()

        deadline = time.time() + 8.0
        while time.time() < deadline:
            if client.get(f"/api/jobs/{job_id}").json()["status"] == "done":
                break
            time.sleep(0.03)

    done_job = client.get(f"/api/jobs/{job_id}").json()
    assert done_job["status"] == "done"
    assert done_job["engine"] == "viralls"
    assert done_job["output"]["video"] == f"/api/viralls/projects/{slug}/file/renders/final.mp4"

    # Kiểm tra Packaging regeneration thật trên source.mp4
    r_pkg = client.post(
        f"/api/viralls/projects/{slug}/packaging",
        json={
            "hook_text": "MỚI SIÊU CUỐN",
            "preset": "split_contrast",
            "regen_publish_kit": True,
            "regen_thumbnails": True,
            "use_llm": False,
        },
    )
    assert r_pkg.status_code == 200
    pkg_data = r_pkg.json()
    assert pkg_data["project"]["thumbnail"]["preset"] == "split_contrast"
    assert pkg_data["files"]["has_publish_kit"] is True
    assert pkg_data["files"]["has_thumbnails"] is True
    assert "Credit: @kenh_goc" in pkg_data["packaging"]["publish_txt"]
    assert src.is_file()

    # Kiểm tra GET /api/renders?engine=viralls quét thấy workspace/viralls/<slug>/renders/final.mp4
    r_idx = client.get("/api/renders?engine=viralls")
    assert r_idx.status_code == 200
    items = r_idx.json()["items"]
    assert len(items) == 1
    assert items[0]["engine"] == "viralls"
    assert items[0]["slug"] == slug
    assert items[0]["cover_url"] is not None
    assert "Credit: @kenh_goc" in items[0]["publish_text"]


def test_viralls_regenerate_script_and_references_export(tmp_path: Path) -> None:
    from PIL import Image

    client, ws = _make_client(tmp_path)
    slug = "regen-demo"
    pdir = viralls_project_dir(ws, slug)
    src = _make_tiny_mp4(pdir / "build" / "source.mp4", duration=5.0)
    cs_path = pdir / "contact_sheet.jpg"
    Image.new("RGB", (64, 36), (30, 30, 30)).save(cs_path)

    proj = VirallsProject(
        slug=slug,
        source=SourceMeta(
            url="https://youtube.com/watch?v=DKXRM3C6oYw",
            channel_handle="@duoc2003",
            duration_sec=5.0,
            transcript="[0.0s] Xe showroom đang bán.",
            source_has_speech=True,
        ),
        style=VirallsStyle(credit_label="Credit: @duoc2003"),
        script_meta=ScriptMeta(
            used_fallback=True,
            model_used="offline-fallback",
            fallback_reason="HTTP 503 Timeout",
        ),
        beats=[
            VirallsBeat(
                id="b01",
                beat_role="hook",
                intensity=5,
                src_start=0.0,
                src_end=2.0,
                voice="Kịch bản fallback cũ.",
                orig_audio_mode="low",
            ),
            VirallsBeat(
                id="b02",
                beat_role="payoff",
                intensity=4,
                src_start=2.0,
                src_end=4.5,
                voice="Đoạn kết fallback cũ.",
                orig_audio_mode="mute",
            ),
        ],
    )
    save_viralls_project(ws, proj)

    seen_kwargs: dict[str, object] = {}

    def fake_regen(source_path: Path, source_meta: SourceMeta, **kwargs):
        _ = source_path
        seen_kwargs.update(kwargs)
        seen_kwargs["context_notes_meta"] = source_meta.context_notes
        return VirallsScriptResult(
            headline_text="NHÂN VIÊN SHOWROOM LÁI SIÊU XE",
            thumbnail_hook="SỰ THẬT SHOWROOM",
            hero_beat_id="b02",
            beats=[
                VirallsBeat(
                    id="b01",
                    beat_role="hook",
                    intensity=5,
                    src_start=0.0,
                    src_end=2.2,
                    voice="Nhìn kỹ người lái chiếc xe này trước khi tin.",
                    orig_audio_mode="mute",
                    impact_fx="freeze_red_callout",
                    callout_text=None,
                    focus_xy=(0.52, 0.44),
                ),
                VirallsBeat(
                    id="b02",
                    beat_role="payoff",
                    intensity=5,
                    src_start=2.2,
                    src_end=4.6,
                    voice="Hóa ra đây là nhân viên showroom quay clip quảng cáo xe.",
                    orig_audio_mode="mute",
                    impact_fx="slow_mo_twist",
                    focus_xy=(0.55, 0.48),
                ),
            ],
            thumbnail=ThumbnailConfig(
                preset="red_spotlight",
                hook_text="SỰ THẬT SHOWROOM",
                hero_beat_id="b02",
                focus_xy=(0.55, 0.48),
            ),
            contact_sheet=ContactSheetMeta(
                image_path=cs_path,
                width=640,
                height=360,
                cols=2,
                rows=1,
                frame_count=2,
                duration_sec=5.0,
                timestamps_sec=[0.5, 2.5],
            ),
            used_fallback=False,
            model="gemini-3.1-flash-lite",
            fallback_reason="",
        )

    ref_url = "https://www.tiktok.com/@duoc2003/video/123"
    with patch("hbt.api.viralls.generate_viralls_script", side_effect=fake_regen):
        r = client.post(
            f"/api/viralls/projects/{slug}/regenerate-script",
            json={
                "narrative_tone": "shock_twist",
                "context_notes": "Nhân vật là nhân viên showroom xe sang.",
                "reference_urls": [ref_url],
                "callout_reveal_mode": "tease_then_reveal",
                "mute_source_on_vo": True,
                "target_duration_preset": "story_100s",
            },
        )
    assert r.status_code == 200
    assert seen_kwargs.get("reuse_existing_contact_sheet") is True
    assert seen_kwargs.get("allow_offline_fallback") is True
    assert seen_kwargs.get("target_duration_preset") == "story_100s"
    data = r.json()
    assert data["project"]["style"]["target_duration_preset"] == "story_100s"
    assert data["project"]["script_meta"]["used_fallback"] is False
    assert data["project"]["script_meta"]["model_used"] == "gemini-3.1-flash-lite"
    assert ref_url in data["project"]["source"]["reference_urls"]
    r_pkg = client.post(
        f"/api/viralls/projects/{slug}/packaging",
        json={"regen_publish_kit": True, "regen_thumbnails": False, "use_llm": False},
    )
    assert r_pkg.status_code == 200
    assert ref_url in r_pkg.json()["packaging"]["publish_txt"]
    assert src.is_file()


def test_viralls_topic_chat_and_guided_link_create_api(tmp_path: Path) -> None:
    client, ws = _make_client(tmp_path)

    def fake_discover(topic: str, **kwargs):
        _ = topic, kwargs
        return [
            ViralCandidate(
                video_id="camry22",
                url="https://www.youtube.com/watch?v=camry22",
                title="Toyota Camry 2022 Review",
                duration_sec=480.0,
            )
        ]

    def fake_ingest(url: str, dest_dir: Path, **kwargs):
        src = _make_tiny_mp4(dest_dir / "build" / "source.mp4", duration=4.0)
        return IngestResult(
            source_path=src,
            source_meta=SourceMeta(
                url=url,
                input_mode=kwargs.get("input_mode", "guided_link"),
                topic_prompt=kwargs.get("topic_prompt", ""),
                story_angle=kwargs.get("story_angle", ""),
                video_id="camry22",
                original_title="Toyota Camry 2022 Review",
                duration_sec=4.0,
            ),
            transcript="Camry 2022 thực tế.",
        )

    def fake_script(src_path: Path, src_meta: SourceMeta, **kwargs):
        cs_path = Path(
            kwargs.get("contact_sheet_path") or (src_path.parent.parent / "contact_sheet.jpg")
        )
        cs_path.write_bytes(b"fake")
        return VirallsScriptResult(
            headline_text="SỰ THẬT TOYOTA CAMRY 2022",
            thumbnail_hook="CAMRY 2022",
            hero_beat_id="b01",
            central_subject="Toyota Camry 2022",
            core_thesis="Camry 2022 giữ giá và rộng rãi.",
            beats=[
                VirallsBeat(
                    id="b01",
                    beat_role="hook",
                    src_start=0.0,
                    src_end=3.5,
                    voice="Toyota Camry 2022 có đáng tiền?",
                )
            ],
            thumbnail=ThumbnailConfig(
                preset="red_spotlight", hook_text="CAMRY 2022", hero_beat_id="b01"
            ),
            contact_sheet=ContactSheetMeta(
                image_path=cs_path,
                width=320,
                height=180,
                cols=1,
                rows=1,
                frame_count=1,
                duration_sec=4.0,
            ),
        )

    with (
        patch("hbt.viralls.director.ingest.discover_sources_for_topic", side_effect=fake_discover),
        patch("hbt.viralls.director.ingest.ingest_source", side_effect=fake_ingest),
        patch(
            "hbt.viralls.director.story_director.generate_viralls_script", side_effect=fake_script
        ),
    ):
        r = client.post(
            "/api/viralls/projects",
            json={
                "mode": "topic_chat",
                "topic_prompt": "Sự thật Toyota Camry 2022 vì sao hot",
                "slug": "camry-chat-test",
            },
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        deadline = time.time() + 6.0
        while time.time() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()
            if j["status"] == "done":
                break
            time.sleep(0.03)
        assert client.get(f"/api/jobs/{job_id}").json()["status"] == "done"

    detail = client.get("/api/viralls/projects/camry-chat-test").json()
    assert detail["project"]["source"]["input_mode"] == "topic_chat"
    assert detail["project"]["source"]["topic_prompt"] == "Sự thật Toyota Camry 2022 vì sao hot"
    assert detail["project"]["script_meta"]["central_subject"] == "Toyota Camry 2022"
