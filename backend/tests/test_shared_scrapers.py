"""Kiểm thử helper bóc tách & tải video/GIF/ảnh dùng chung tại `hbt.shared.scrapers`."""

from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

from PIL import Image

from hbt.shared.scrapers import (
    download_media_assets,
    extract_best_video_url,
    extract_dash_video_url,
    extract_reddit_media_urls,
    extract_threads_node_media,
    is_dynamic_media_path,
    merge_dom_video_urls,
)


def test_extract_best_video_url_and_dash_manifest():
    versions = [
        {"url": "https://cdn.example/v_low.mp4", "width": 480, "height": 854},
        {"url": "https://cdn.example/v_hd.mp4", "width": 1080, "height": 1920},
        {"url": "https://cdn.example/v_4k.mp4", "width": 2160, "height": 3840},
        {"url": "https://cdn.example/t51.2885-19/avatar.mp4", "width": 1080, "height": 1920},
    ]
    assert extract_best_video_url(versions) == "https://cdn.example/v_hd.mp4"
    assert extract_best_video_url([]) is None

    dash = (
        "<MPD><Period><AdaptationSet><Representation>"
        "<BaseURL>https://video.cdn.example/dash_720p.mp4?a=1&amp;b=2</BaseURL>"
        "</Representation></AdaptationSet></Period></MPD>"
    )
    assert extract_dash_video_url(dash) == "https://video.cdn.example/dash_720p.mp4?a=1&b=2"


def test_extract_threads_node_media_prioritizes_video_and_gif():
    node = {
        "video_versions": [{"url": "https://cdn.example/clip.mp4", "width": 720, "height": 1280}],
        "gif_url": "https://cdn.example/react.gif",
        "image_versions2": {
            "candidates": [{"url": "https://cdn.example/poster.jpg", "width": 720, "height": 1280}]
        },
    }
    urls = extract_threads_node_media(node)
    assert urls == [
        "https://cdn.example/clip.mp4",
        "https://cdn.example/react.gif",
        "https://cdn.example/poster.jpg",
    ]


def test_extract_reddit_media_urls_and_dom_merge():
    post_data = {
        "secure_media": {
            "reddit_video": {"fallback_url": "https://v.redd.it/abc/DASH_720.mp4?source=fallback"}
        },
        "media_metadata": {
            "g1": {"s": {"mp4": "https://preview.redd.it/g1.mp4?format=mp4&amp;s=123"}}
        },
        "preview": {
            "images": [{"source": {"url": "https://preview.redd.it/thumb.jpg?auto=webp&amp;s=xyz"}}]
        },
    }
    urls = extract_reddit_media_urls(post_data)
    assert urls[0] == "https://v.redd.it/abc/DASH_720.mp4?source=fallback"
    assert "https://preview.redd.it/g1.mp4?format=mp4&s=123" in urls
    assert "https://preview.redd.it/thumb.jpg?auto=webp&s=xyz" in urls

    merged = merge_dom_video_urls(
        ["https://cdn.example/poster.jpg"],
        ["blob:https://threads.net/ignored", "https://cdn.example/dom_clip.mp4"],
    )
    assert merged == ["https://cdn.example/dom_clip.mp4", "https://cdn.example/poster.jpg"]


def test_is_dynamic_media_path_and_download_fail_safe(tmp_path):
    assert is_dynamic_media_path(tmp_path / "a.mp4") is True
    assert is_dynamic_media_path(tmp_path / "b.gif") is True
    assert is_dynamic_media_path(tmp_path / "c.jpg") is False

    # Animated WebP vs static WebP
    static_webp = tmp_path / "s.webp"
    Image.new("RGB", (32, 32), (10, 20, 30)).save(static_webp, format="WEBP")
    assert is_dynamic_media_path(static_webp) is False

    anim_webp = tmp_path / "anim.webp"
    f1 = Image.new("RGB", (32, 32), (10, 20, 30))
    f2 = Image.new("RGB", (32, 32), (200, 30, 30))
    f1.save(anim_webp, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)
    assert is_dynamic_media_path(anim_webp) is True

    # Download fails gracefully on expired 403/HTML/oversize and falls back to valid poster PNG
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (50, 180, 90)).save(buf, format="PNG")
    r_bad = MagicMock(status_code=403, content=b"", headers={})
    r_html = MagicMock(
        status_code=200, content=b"<html>expired</html>", headers={"content-type": "text/html"}
    )
    r_big = MagicMock(status_code=200, content=b"0" * 500, headers={"content-type": "video/mp4"})
    r_ok = MagicMock(status_code=200, content=buf.getvalue(), headers={"content-type": "image/png"})

    with patch("httpx.Client.get", side_effect=[r_bad, r_html, r_big, r_ok]):
        saved = download_media_assets(
            [
                "https://cdn.example/expired.mp4",
                "https://cdn.example/login.mp4",
                "https://cdn.example/too_big.mp4",
                "https://cdn.example/poster.png",
            ],
            tmp_path / "dl",
            max_bytes=200,
        )
    assert len(saved) == 1 and saved[0].suffix == ".png"
