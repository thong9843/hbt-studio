"""Kiểm thử Hybrid B-Roll ảnh chụp thật Wikimedia Commons (0% AI cartoon, dedupe dHash, credit)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from hbt.viralls.broll import resolve_viralls_wikimedia_broll
from hbt.viralls.models import SourceMeta, VirallsBeat, VirallsProject, VirallsStyle
from hbt.viralls.packaging import generate_viralls_publish_kit


def _jpeg_bytes(
    color_a: tuple[int, int, int],
    color_b: tuple[int, int, int],
    w: int = 800,
    h: int = 500,
) -> bytes:
    im = Image.new("RGB", (w, h), color_a)
    d = ImageDraw.Draw(im)
    d.rectangle((0, h // 2, w, h), fill=color_b)
    d.ellipse((w // 4, h // 4, w * 3 // 4, h * 3 // 4), fill=(240, 220, 90))
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=90)
    im.close()
    return buf.getvalue()


def test_v55_wikimedia_broll_real_photo_filter_dhash_dedupe_and_publish_credit(
    tmp_path: Path,
) -> None:
    photo_red_black = _jpeg_bytes((190, 20, 30), (15, 15, 20), 900, 600)
    photo_white = _jpeg_bytes((40, 120, 210), (235, 235, 240), 900, 600)
    bw_scan = _jpeg_bytes((245, 245, 245), (242, 242, 242), 900, 600)

    def wiki_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "commons.wikimedia.org/w/api.php" in url:
            gsr = request.url.params.get("gsrsearch", "")
            if "red black" in gsr:
                pages = {
                    # Bị loại vì tên chứa illustration / diagram (non-photo)
                    "1": {
                        "pageid": 1,
                        "title": "File:Bugatti Veyron diagram illustration.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/diagram.jpg",
                                "mime": "image/jpeg",
                                "width": 1000,
                                "height": 600,
                                "extmetadata": {},
                            }
                        ],
                    },
                    # Bị loại vì quá nhỏ (< 640px)
                    "2": {
                        "pageid": 2,
                        "title": "File:Bugatti Veyron small.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/small.jpg",
                                "mime": "image/jpeg",
                                "width": 500,
                                "height": 350,
                                "extmetadata": {},
                            }
                        ],
                    },
                    # Hợp lệ 100%
                    "3": {
                        "pageid": 3,
                        "title": "File:Bugatti Veyron 16.4 Red Black.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/veyron_red_black.jpg",
                                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Bugatti_Veyron_Red_Black.jpg",
                                "mime": "image/jpeg",
                                "width": 1024,
                                "height": 680,
                                "extmetadata": {
                                    "Artist": {"value": "<span>Alex CarPhoto</span>"},
                                    "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                },
                            }
                        ],
                    },
                }
            else:
                pages = {
                    # Trùng ảnh đầu tiên (dHash giống hệt) -> bỏ qua để lấy ảnh trắng sau
                    "4": {
                        "pageid": 4,
                        "title": "File:Bugatti Veyron White Duplicate.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/dup_red_black.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {},
                            }
                        ],
                    },
                    # Ảnh trắng đen nhạt -> bị chặn bởi _is_color_photograph
                    "5": {
                        "pageid": 5,
                        "title": "File:Bugatti Veyron White Scan.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/bw_scan.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {},
                            }
                        ],
                    },
                    # Hợp lệ & khác dHash
                    "6": {
                        "pageid": 6,
                        "title": "File:Bugatti Veyron White 2018.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/veyron_white.jpg",
                                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Bugatti_Veyron_White.jpg",
                                "mime": "image/jpeg",
                                "width": 1024,
                                "height": 680,
                                "extmetadata": {
                                    "Artist": {"value": "AutoSpotter"},
                                    "LicenseShortName": {"value": "CC BY 2.0"},
                                },
                            }
                        ],
                    },
                }
            return httpx.Response(200, json={"query": {"pages": pages}})

        if url.endswith("veyron_red_black.jpg") or url.endswith("dup_red_black.jpg"):
            return httpx.Response(200, content=photo_red_black)
        if url.endswith("bw_scan.jpg"):
            return httpx.Response(200, content=bw_scan)
        if url.endswith("veyron_white.jpg"):
            return httpx.Response(200, content=photo_white)
        return httpx.Response(404)

    beats = [
        VirallsBeat(id="b01", beat_role="hook", src_start=0.0, src_end=2.5, voice="Mở đầu."),
        VirallsBeat(
            id="b02",
            beat_role="setup",
            src_start=2.5,
            src_end=5.0,
            voice="Ban đầu xe có màu đen đỏ.",
            visual_source="wikimedia_photo",
            broll_entity_en="Bugatti Veyron",
            broll_query="Bugatti Veyron red black",
        ),
        VirallsBeat(
            id="b03",
            beat_role="build",
            src_start=5.0,
            src_end=7.5,
            voice="Sau đó xe sơn trắng.",
            visual_source="wikimedia_photo",
            broll_entity_en="Bugatti Veyron",
            broll_query="Bugatti Veyron white",
        ),
        # Beat 4 vượt trần 45% (5 beats * 0.45 = 2) -> phải hạ về source_video
        VirallsBeat(
            id="b04",
            beat_role="twist",
            src_start=7.5,
            src_end=10.0,
            voice="Nhóm trẻ chế xe.",
            visual_source="wikimedia_photo",
            broll_entity_en="Bugatti Chiron",
            broll_query="Bugatti Chiron",
        ),
        VirallsBeat(id="b05", beat_role="payoff", src_start=10.0, src_end=12.5, voice="Chốt."),
    ]

    with httpx.Client(transport=httpx.MockTransport(wiki_handler)) as client:
        resolved, credits = resolve_viralls_wikimedia_broll(
            beats,
            tmp_path / "library",
            client=client,
        )

    assert len(credits) == 2
    assert resolved[1].visual_source == "wikimedia_photo"
    assert resolved[2].visual_source == "wikimedia_photo"
    assert resolved[3].visual_source == "source_video"  # Bị kẹp trần <= 45% (2/5 = 40%)
    assert resolved[1].broll_image_path and Path(resolved[1].broll_image_path).is_file()
    assert resolved[2].broll_image_path and Path(resolved[2].broll_image_path).is_file()
    assert resolved[1].broll_image_path != resolved[2].broll_image_path
    assert "Alex CarPhoto" in resolved[1].broll_credit

    # Kiểm tra Publish Kit ghi rõ mục Ảnh tư liệu
    proj = VirallsProject(
        slug="wiki-broll-test",
        source=SourceMeta(
            url="https://youtube.com/watch?v=demo",
            original_title="Bugatti tại Việt Nam",
            channel_handle="@MartiniAsphalt",
        ),
        style=VirallsStyle(credit_label="Credit: @MartiniAsphalt"),
        beats=resolved,
        wikimedia_credits=credits,
    )
    pkg = generate_viralls_publish_kit(proj, tmp_path / "renders", use_llm=False)
    pub_txt = pkg["publish_txt"].read_text(encoding="utf-8")
    assert "Ảnh tư liệu:" in pub_txt
    assert "Bugatti Veyron 16.4 Red Black.jpg" in pub_txt
    assert "CC BY-SA 4.0" in pub_txt
