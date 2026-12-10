"""Kiểm thử Hybrid B-Roll ảnh chụp thật Wikimedia Commons (0% AI cartoon, dedupe dHash, credit)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from hbt.viralls.broll import (
    _is_real_photo_candidate,
    normalize_wikimedia_series_key,
    resolve_secondary_wikimedia_for_long_beats,
    resolve_viralls_wikimedia_broll,
)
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


def test_v551_era_brand_filter_and_secondary_wikimedia_for_long_beat(tmp_path: Path) -> None:
    modern_1 = _jpeg_bytes((240, 20, 30), (20, 20, 30))
    # Tạo mẫu sọc dọc ngược hoàn toàn để dHash khác > 10 so với modern_1
    im2 = Image.new("RGB", (800, 500), (20, 45, 160))
    d2 = ImageDraw.Draw(im2)
    d2.rectangle((400, 0, 800, 500), fill=(245, 245, 250))
    d2.polygon([(50, 450), (400, 40), (750, 450)], fill=(250, 180, 40))
    buf2 = BytesIO()
    im2.save(buf2, format="JPEG", quality=90)
    im2.close()
    modern_2 = buf2.getvalue()
    vintage_512 = _jpeg_bytes((180, 30, 30), (20, 20, 20))
    toyota_sign = _jpeg_bytes((235, 235, 235), (180, 20, 20))

    def wiki_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "w/api.php" in url:
            pages = {
                "1": {
                    "pageid": 1,
                    "title": "File:Ferrari 512BB Pedersen Automotive Museum DSC 0990.jpg",
                    "imageinfo": [
                        {
                            "url": "https://img.example.org/512bb.jpg",
                            "mime": "image/jpeg",
                            "width": 1000,
                            "height": 660,
                            "extmetadata": {
                                "Artist": {"value": "Old"},
                                "LicenseShortName": {"value": "CC BY 2.0"},
                            },
                        }
                    ],
                },
                "2": {
                    "pageid": 2,
                    "title": "File:Toyota dealership Tokyo sign.jpg",
                    "imageinfo": [
                        {
                            "url": "https://img.example.org/toyota.jpg",
                            "mime": "image/jpeg",
                            "width": 1000,
                            "height": 660,
                            "extmetadata": {
                                "Artist": {"value": "Rival"},
                                "LicenseShortName": {"value": "CC BY 2.0"},
                            },
                        }
                    ],
                },
                "3": {
                    "pageid": 3,
                    "title": "File:Ferrari 488 GTB Geneva 2015.jpg",
                    "imageinfo": [
                        {
                            "url": "https://img.example.org/488gtb.jpg",
                            "mime": "image/jpeg",
                            "width": 1000,
                            "height": 660,
                            "extmetadata": {
                                "Artist": {"value": "ModernA"},
                                "LicenseShortName": {"value": "CC BY-SA 4.0"},
                            },
                        }
                    ],
                },
                "4": {
                    "pageid": 4,
                    "title": "File:Ferrari 458 Italia Rosso Corsa.jpg",
                    "imageinfo": [
                        {
                            "url": "https://img.example.org/458italia.jpg",
                            "mime": "image/jpeg",
                            "width": 1000,
                            "height": 660,
                            "extmetadata": {
                                "Artist": {"value": "ModernB"},
                                "LicenseShortName": {"value": "CC BY-SA 4.0"},
                            },
                        }
                    ],
                },
            }
            return httpx.Response(200, json={"query": {"pages": pages}})
        if url.endswith("512bb.jpg"):
            return httpx.Response(200, content=vintage_512)
        if url.endswith("toyota.jpg"):
            return httpx.Response(200, content=toyota_sign)
        if url.endswith("488gtb.jpg"):
            return httpx.Response(200, content=modern_1)
        if url.endswith("458italia.jpg"):
            return httpx.Response(200, content=modern_2)
        return httpx.Response(404)

    beats = [
        VirallsBeat(
            id="b01",
            slot_type="hook_bait",
            beat_role="hook",
            src_start=0.0,
            src_end=2.5,
            voice="Mở.",
        ),
        VirallsBeat(
            id="b02",
            slot_type="closing_payoff",
            beat_role="payoff",
            src_start=2.5,
            src_end=6.0,
            voice="Vụ triệu hồi hiện đại buộc Ferrari kiểm tra hơn 23000 xe đời 2005 đến 2022.",
            visual_source="wikimedia_photo",
            broll_entity_en="Ferrari 488 GTB",
            broll_query="Ferrari 488 GTB recall modern",
        ),
        VirallsBeat(id="b03", beat_role="build", src_start=6.0, src_end=8.0, voice="Thêm."),
    ]
    with httpx.Client(transport=httpx.MockTransport(wiki_handler)) as client:
        resolved, credits = resolve_viralls_wikimedia_broll(
            beats, tmp_path / "library", client=client
        )

    closing = resolved[1]
    assert "512bb" not in closing.broll_credit.lower()
    assert "toyota" not in closing.broll_credit.lower()
    assert closing.broll_image_path and Path(closing.broll_image_path).is_file()
    assert closing.broll_secondary_image_path and Path(closing.broll_secondary_image_path).is_file()
    assert closing.broll_image_path != closing.broll_secondary_image_path
    assert len(credits) == 2

    # Beat source_video > 4.5s (closing_payoff) chưa có ảnh -> tải đủ cả 2 tấm
    src_long_beats = [
        VirallsBeat(
            id="b99",
            slot_type="closing_payoff",
            beat_role="payoff",
            src_start=0.0,
            src_end=5.0,
            voice="Chốt hạ dài gần năm giây.",
            visual_source="source_video",
            broll_entity_en="Ferrari 488 GTB",
            broll_query="Ferrari 488 GTB",
        )
    ]
    with httpx.Client(transport=httpx.MockTransport(wiki_handler)) as client:
        sec_beats, sec_credits = resolve_secondary_wikimedia_for_long_beats(
            src_long_beats,
            {"b99": 4.6},
            tmp_path / "library_sec",
            client=client,
        )
    assert sec_beats[0].broll_image_path and Path(sec_beats[0].broll_image_path).is_file()
    assert (
        sec_beats[0].broll_secondary_image_path
        and Path(sec_beats[0].broll_secondary_image_path).is_file()
    )
    assert sec_beats[0].broll_image_path != sec_beats[0].broll_secondary_image_path
    assert len(sec_credits) == 2

    # Chặn ảnh xe máy (Hayabusa), sông cầu Dublin và nhà thờ (wooden angels) không thuộc chủ thể
    assert not _is_real_photo_candidate(
        {
            "source": "wikimedia",
            "title": "File:Custom Hayabusa blue neon.jpg",
            "width": 1000,
            "height": 700,
        },
        "Ferrari 458 Liberty Walk neon blue",
        entity="Ferrari 458 Liberty Walk",
    )
    assert not _is_real_photo_candidate(
        {
            "source": "wikimedia",
            "title": "File:Bachelors Walk, River Liffey and Liberty Hall, Dublin.jpg",
            "width": 1000,
            "height": 700,
        },
        "Ferrari 458 Liberty Walk bodykit",
        entity="Ferrari 458 Liberty Walk",
    )
    assert not _is_real_photo_candidate(
        {
            "source": "wikimedia",
            "title": "File:St Andrew's Church, Chew Stoke wooden angels.JPG",
            "width": 1000,
            "height": 700,
        },
        "wooden chewing twig fibers",
        entity="wooden chewing stick",
    )
    assert not _is_real_photo_candidate(
        {
            "source": "wikimedia",
            "title": "File:A.Preziuso-Fonatna Piazza De Ferrari 7.jpg",
            "width": 1000,
            "height": 700,
        },
        "Justin Bieber Ferrari 458",
        entity="Justin Bieber Ferrari",
    )


def test_v552_series_burst_dedup_and_brand_color_guard(tmp_path: Path) -> None:
    stem_a, art_a, burst_a = normalize_wikimedia_series_key(
        "File:Justin Bieber (6781799863).jpg", "<span>Thomas Bonte from Gent</span>"
    )
    stem_b, art_b, burst_b = normalize_wikimedia_series_key(
        "File:Justin Bieber (6781803679).jpg", "Thomas Bonte"
    )
    assert stem_a == stem_b == "justin bieber"
    assert art_a == art_b == "thomas bonte"
    assert burst_a and burst_b

    red_car = _jpeg_bytes((220, 20, 20), (190, 15, 25), 900, 600)
    im_blue = Image.new("RGB", (900, 600), (25, 110, 235))
    ImageDraw.Draw(im_blue).polygon([(100, 500), (450, 80), (800, 500)], fill=(230, 235, 240))
    b_buf = BytesIO()
    im_blue.save(b_buf, format="JPEG", quality=90)
    im_blue.close()
    blue_car = b_buf.getvalue()

    im_lambo = Image.new("RGB", (900, 600), (20, 30, 40))
    dl = ImageDraw.Draw(im_lambo)
    dl.rectangle((0, 0, 300, 600), fill=(245, 200, 30))
    dl.rectangle((600, 0, 900, 600), fill=(20, 180, 200))
    l_buf = BytesIO()
    im_lambo.save(l_buf, format="JPEG", quality=90)
    im_lambo.close()
    lambo_pic = l_buf.getvalue()

    im_jb = Image.new("RGB", (900, 600), (180, 160, 140))
    dj = ImageDraw.Draw(im_jb)
    dj.ellipse((350, 120, 550, 380), fill=(40, 45, 65))
    dj.rectangle((0, 460, 900, 600), fill=(190, 35, 45))
    j_buf = BytesIO()
    im_jb.save(j_buf, format="JPEG", quality=90)
    im_jb.close()
    jb_pic = j_buf.getvalue()

    def wiki_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "w/api.php" in url:
            gsr = request.url.params.get("gsrsearch", "").lower()
            if "justin" in gsr:
                pages = {
                    "1": {
                        "pageid": 1,
                        "title": "File:Justin Bieber (6781799863).jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/jb1.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {
                                    "Artist": {"value": "Thomas Bonte"},
                                    "LicenseShortName": {"value": "CC BY 2.0"},
                                },
                            }
                        ],
                    },
                    "2": {
                        "pageid": 2,
                        "title": "File:Justin Bieber (6781803679).jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/jb2.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {
                                    "Artist": {"value": "Thomas Bonte"},
                                    "LicenseShortName": {"value": "CC BY 2.0"},
                                },
                            }
                        ],
                    },
                }
            elif "blue" in gsr or "ferrari" in gsr:
                pages = {
                    "3": {
                        "pageid": 3,
                        "title": "File:Ferrari 458 Red Monza.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/red_f.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {
                                    "Artist": {"value": "SpotterA"},
                                    "LicenseShortName": {"value": "CC BY 2.0"},
                                },
                            }
                        ],
                    },
                    "4": {
                        "pageid": 4,
                        "title": "File:Ferrari 458 Blue Metallic.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/blue_f.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {
                                    "Artist": {"value": "SpotterB"},
                                    "LicenseShortName": {"value": "CC BY 2.0"},
                                },
                            }
                        ],
                    },
                }
            else:
                pages = {
                    "5": {
                        "pageid": 5,
                        "title": "File:Ferrari 488 Red Show.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/red_f.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {
                                    "Artist": {"value": "SpotterC"},
                                    "LicenseShortName": {"value": "CC BY 2.0"},
                                },
                            }
                        ],
                    },
                    "6": {
                        "pageid": 6,
                        "title": "File:Lamborghini Huracan Cyan.jpg",
                        "imageinfo": [
                            {
                                "url": "https://img.example.org/lambo.jpg",
                                "mime": "image/jpeg",
                                "width": 900,
                                "height": 600,
                                "extmetadata": {
                                    "Artist": {"value": "SpotterD"},
                                    "LicenseShortName": {"value": "CC BY 2.0"},
                                },
                            }
                        ],
                    },
                }
            return httpx.Response(200, json={"query": {"pages": pages}})
        if url.endswith(("jb1.jpg", "jb2.jpg")):
            return httpx.Response(200, content=jb_pic)
        if url.endswith("red_f.jpg"):
            return httpx.Response(200, content=red_car)
        if url.endswith("blue_f.jpg"):
            return httpx.Response(200, content=blue_car)
        if url.endswith("lambo.jpg"):
            return httpx.Response(200, content=lambo_pic)
        return httpx.Response(404)

    beats = [
        VirallsBeat(
            id="b01", beat_role="hook", src_start=0.0, src_end=2.5, voice="Siêu sao Justin Bieber."
        ),
        VirallsBeat(
            id="b02",
            beat_role="setup",
            src_start=2.5,
            src_end=5.0,
            voice="Bieber xuất hiện thảm đỏ.",
            visual_source="wikimedia_photo",
            broll_entity_en="Justin Bieber",
            broll_query="Justin Bieber red carpet",
        ),
        # Beat 3 cố hỏi lại series Justin Bieber -> phải bị series dedup chặn không lấy ảnh 2!
        VirallsBeat(
            id="b03",
            beat_role="build",
            src_start=5.0,
            src_end=7.5,
            voice="Bieber lại dự sự kiện.",
            visual_source="wikimedia_photo",
            broll_entity_en="Justin Bieber",
            broll_query="Justin Bieber event",
        ),
        VirallsBeat(
            id="b04",
            beat_role="evidence",
            src_start=7.5,
            src_end=10.0,
            voice="Anh đem Ferrari đi sơn lại toàn bộ sang màu xanh.",
            visual_source="wikimedia_photo",
            broll_entity_en="Ferrari 458",
            broll_query="Ferrari 458 modified",
        ),
        VirallsBeat(
            id="b05",
            beat_role="payoff",
            src_start=10.0,
            src_end=12.5,
            voice="Cuối cùng anh chạy siêu xe Lamborghini dạo phố.",
            visual_source="wikimedia_photo",
            broll_entity_en="Lamborghini Huracan",
            broll_query="Lamborghini Huracan street",
        ),
        VirallsBeat(id="b06", beat_role="outro", src_start=12.5, src_end=15.0, voice="Hết phim."),
        VirallsBeat(id="b07", beat_role="build", src_start=15.0, src_end=17.5, voice="Thêm."),
        VirallsBeat(id="b08", beat_role="build", src_start=17.5, src_end=20.0, voice="Thêm nữa."),
    ]
    with httpx.Client(transport=httpx.MockTransport(wiki_handler)) as client:
        resolved, _ = resolve_viralls_wikimedia_broll(beats, tmp_path / "lib", client=client)

    assert "6781799863" in resolved[1].broll_credit
    assert resolved[2].visual_source == "source_video"  # ảnh liên thanh cùng series bị loại
    assert "blue metallic" in resolved[3].broll_credit.lower()
    assert "lamborghini" in resolved[4].broll_credit.lower()
