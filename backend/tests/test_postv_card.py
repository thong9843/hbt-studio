"""Thẻ bài PostV vẽ bằng Pillow (docs/postv/IMPLEMENT-POSTV.md mục 6)."""

import io

import numpy as np
import pytest
from PIL import Image, ImageFont

from hbt.postv.card import (
    FONT_DIR,
    composite_preview,
    hook_text_from_post,
    load_template,
    render_card,
    render_hook,
)
from hbt.postv.censor import CensorStore, compile_censor
from hbt.sensitive import SensitiveStore
from tests.test_api import client  # noqa: F401

TPL = load_template()
GREEN = (0x38, 0xE1, 0x78, 255)


@pytest.fixture(scope="module")
def censor(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("words")
    return compile_censor(SensitiveStore(tmp).load(), CensorStore(tmp).load())


def bbox(img):
    return img.getchannel("A").getbbox()


def diff(a, b):
    """Hộp bao các điểm ảnh khác nhau (cả RGB lẫn alpha); None nếu hai ảnh giống hệt."""
    changed = np.argwhere(
        (np.asarray(a.convert("RGBA")) != np.asarray(b.convert("RGBA"))).any(axis=2)
    )
    if len(changed) == 0:
        return None
    return (*changed.min(axis=0)[::-1], *(changed.max(axis=0)[::-1] + 1))


def card(text="Hôm qua mình quên ví ở quán cà phê.", **kw):
    return render_card("user_a", "17 giờ", text, **kw)


def count_color(img, rgba):
    return int((np.asarray(img.convert("RGBA")) == np.array(rgba)).all(axis=2).sum())


# ------------------------------------------------------------------ mẫu
def test_template_fonts_exist_and_card_fits_the_canvas():
    for part in ("header", "body", "stats", "hook"):
        for key, value in TPL[part].items():
            if key.endswith("font"):
                assert (FONT_DIR / value).is_file(), (part, key, value)
    assert TPL["card"]["x"] + TPL["card"]["w"] <= TPL["canvas"]["w"]


# ------------------------------------------------------------------ thẻ bài/bình luận
def test_card_is_a_transparent_1080x1920_layer_with_the_measured_geometry():
    img, bottom = card()
    assert img.mode == "RGBA" and img.size == (1080, 1920)
    left, top, right, low = bbox(img)
    assert (left, right) == (72, 72 + 936)  # đo từ video mẫu: rộng ~87 %
    assert top == 282 and abs(low - bottom) <= 1
    assert img.getpixel((0, 0))[3] == 0  # ngoài thẻ trong suốt
    assert img.getpixel((600, top + 20))[:3] == (0xFD, 0xFD, 0xFD)  # nền thẻ


def test_card_top_can_be_moved():
    img, _ = card(top=700)
    assert bbox(img)[1] == 700


def test_header_shows_a_plain_grey_person_avatar_not_a_real_photo():
    img, _ = card()
    x = 72 + TPL["card"]["pad"]
    y = 282 + TPL["card"]["pad"]
    inner = [img.getpixel((x + dx, y + dy)) for dx in range(15, 55, 4) for dy in range(15, 55, 4)]
    greys = {px[:3] for px in inner if px[3] == 255}
    assert greys and all(abs(r - g) < 12 and abs(g - b) < 12 for r, g, b in greys)  # chỉ có màu xám
    assert img.getpixel((x, y))[:3] == (0xFD, 0xFD, 0xFD)  # góc ô avatar là nền thẻ (hình tròn)


def test_height_grows_dynamically_for_long_comments_without_truncation():
    short = bbox(card("Ngắn")[0])[3]
    mid = bbox(card("Một câu dài hơn một chút để xuống tầm bốn năm dòng. " * 3)[0])[3]
    sample = "Bình luận tâm sự rất dài chi tiết không bị cắt dấu ba chấm. " * 6
    very_long = bbox(card(sample)[0])[3]
    capped_6 = bbox(card(sample, max_lines=6)[0])[3]
    assert short < mid < very_long
    assert very_long > capped_6 + 40


def test_stats_row_and_views_line_only_appear_when_given():
    none = bbox(card()[0])[3]
    likes = bbox(card(likes=1200)[0])[3]
    full = bbox(card(likes=1200, replies=3, reposts=4, shares=5, views=185000)[0])[3]
    assert none < likes < full


def test_stats_are_drawn_in_the_row_not_hidden():
    plain, _ = card(likes=1)
    more, _ = card(likes=1, replies=2)
    assert diff(plain, more) is not None  # thêm một số liệu thì hàng số liệu đổi


def test_vietnamese_diacritics_have_glyphs_in_every_font():
    """Pillow vẽ ô vuông `.notdef` cho chữ thiếu: mọi dấu tiếng Việt phải khác ô đó."""
    letters = "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđĐ"
    for name in ("BeVietnamPro-Medium.ttf", "BeVietnamPro-Bold.ttf", "BeVietnamPro-ExtraBold.ttf"):
        font = ImageFont.truetype(str(FONT_DIR / name), 60)
        missing = bytes(font.getmask(""))
        for ch in letters:
            assert bytes(font.getmask(ch)) != missing, (name, ch)


def test_different_text_draws_different_pixels():
    assert diff(card("Cà phê")[0], card("Cà phê ệ")[0]) is not None


# ------------------------------------------------------------------ che từ
def test_censor_blurs_only_the_hit_word(censor):
    text = "Thật sự peak vcl luôn đấy"
    plain, _ = card(text)
    blurred, _ = card(text, censor=censor)
    stars, _ = card(text, censor=censor, censor_mode="stars")
    assert diff(plain, blurred) is not None and diff(blurred, stars) is not None
    # dòng đầu của chữ: nửa trái (trước từ bị che) không đổi
    x0 = 72 + TPL["card"]["pad"]
    y0 = 282 + TPL["card"]["pad"] + TPL["header"]["avatar"] + TPL["body"]["gap"]
    left = (x0, y0, x0 + 200, y0 + 56)
    assert diff(plain.crop(left), blurred.crop(left)) is None


def test_censor_without_hit_or_without_list_changes_nothing(censor):
    text = "Đọc mà thấy ấm lòng ghê"
    assert diff(card(text)[0], card(text, censor=censor)[0]) is None
    assert diff(card("peak vcl")[0], card("peak vcl", censor=None)[0]) is None


def test_censor_does_not_hit_a_different_accent(censor):
    assert diff(card("đeo kính")[0], card("đeo kính", censor=censor)[0]) is None


# ------------------------------------------------------------------ thẻ tiêu đề
def test_hook_card_is_centered_with_an_accent_pill():
    img, bottom = render_hook("Nhờ AI viết văn chê AI", "chê ai")
    assert img.size == (1080, 1920)
    left, top, right, low = bbox(img)
    assert (left, right) == (72, 72 + 936) and top == TPL["hook"]["top"] and abs(low - bottom) <= 1
    assert count_color(img, GREEN) > 2000  # ô nhấn màu xanh có thật


def test_hook_without_matching_accent_has_no_pill():
    assert count_color(render_hook("Nhờ AI viết văn chê AI", "")[0], GREEN) == 0
    assert count_color(render_hook("Nhờ AI viết văn chê AI", "không có")[0], GREEN) == 0


def test_hook_accent_is_case_insensitive_and_censor_applies(censor):
    assert count_color(render_hook("Nhờ AI viết văn CHÊ AI", "chê ai")[0], GREEN) > 2000
    a, _ = render_hook("Peak vcl luôn", "", censor=censor)
    b, _ = render_hook("Peak vcl luôn", "")
    assert diff(a, b) is not None


def test_hook_is_cut_at_max_lines():
    short = render_hook("Từ " * 10)[1]
    huge = render_hook("Rất dài " * 300)[1]
    huger = render_hook("Rất dài " * 600)[1]
    assert short < huge == huger


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Câu một. Câu hai dài hơn.", "Câu một."),
        ("Không có dấu chấm nhưng ngắn", "Không có dấu chấm nhưng ngắn"),
        ("", ""),
        ("Dòng một\nDòng hai", "Dòng một Dòng hai"),
    ],
)
def test_hook_text_from_post(text, expected):
    assert hook_text_from_post(text) == expected


def test_hook_text_from_post_cuts_long_first_sentences_at_a_word():
    out = hook_text_from_post("từ " * 40 + "hết.", limit=30)
    assert out.endswith("…") and len(out) <= 31 and " …" not in out


# ------------------------------------------------------------------ xem trước
def test_composite_preview_on_flat_colour_and_on_a_frame():
    layer, _ = card()
    flat = composite_preview(layer, None)
    assert flat.mode == "RGB" and flat.size == (1080, 1920)
    assert flat.getpixel((5, 5)) == (0x6D, 0xB3, 0x3F)
    frame = Image.new("RGB", (270, 480), (10, 20, 200))
    on_frame = composite_preview(layer, frame)
    assert on_frame.getpixel((5, 5)) == (10, 20, 200)
    assert on_frame.getpixel((600, 300)) == (0xFD, 0xFD, 0xFD)  # thẻ vẫn nằm trên nền


# ------------------------------------------------------------------ API
@pytest.fixture
def pv(client):  # noqa: F811
    r = client.post("/api/projects", json={"title": "Bài thẻ", "kind": "postv"})
    body = r.json()
    body["post"].update(handle="user_a", age="17 giờ", text="Hôm qua mình quên ví ở quán cà phê.")
    body["post"].update(likes=27600, replies=351, shares=210)
    body["comments"] = [
        {"id": "c1", "handle": "user_b", "age": "14 giờ", "text": "Peak vcl thật", "picked": True}
    ]
    assert client.put("/api/projects/bai-the", json=body).status_code == 200
    return body


def png(client, slug="bai-the", **params):  # noqa: F811
    r = client.get(f"/api/projects/{slug}/postv/card.png", params=params)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    return Image.open(io.BytesIO(r.content))


def test_api_card_defaults_and_resize(client, pv):  # noqa: F811
    full = png(client)
    assert full.size == (1080, 1920) and full.mode == "RGB"
    assert png(client, w=288).size == (288, 512)
    layer = png(client, layer="true")
    assert layer.mode == "RGBA" and layer.getpixel((0, 0))[3] == 0


def test_api_all_card_kinds(client, pv):  # noqa: F811
    hook = png(client, kind="hook", layer="true")
    post = png(client, kind="post", layer="true")
    comment = png(client, kind="comment", ref="c1", layer="true")
    assert bbox(hook)[1] == TPL["hook"]["top"] and bbox(post)[1] == bbox(comment)[1] == 282
    assert diff(post, comment) is not None


def test_api_hook_uses_saved_text_else_the_first_sentence(client, pv):  # noqa: F811
    before = png(client, kind="hook", layer="true")
    pv["hook"] = {"text": "Quên ví ở quán cà phê", "accent": "quên ví"}
    assert client.put("/api/projects/bai-the", json=pv).status_code == 200
    after = png(client, kind="hook", layer="true")
    assert diff(before, after) is not None and count_color(after, GREEN) > 1000
    assert count_color(before, GREEN) == 0


def test_api_blur_card_switch_changes_the_comment_card(client, pv):  # noqa: F811
    on = png(client, kind="comment", ref="c1", layer="true")
    pv["settings"]["censor"]["blur_card"] = False
    client.put("/api/projects/bai-the", json=pv)
    off = png(client, kind="comment", ref="c1", layer="true")
    assert diff(on, off) is not None
    pv["settings"]["censor"].update(blur_card=True, text="stars")
    client.put("/api/projects/bai-the", json=pv)
    stars = png(client, kind="comment", ref="c1", layer="true")
    assert diff(on, stars) is not None and diff(off, stars) is not None


def test_api_card_errors(client, pv):  # noqa: F811
    base = "/api/projects/bai-the/postv/card.png"
    assert client.get(base, params={"kind": "comment"}).status_code == 422
    assert client.get(base, params={"kind": "comment", "ref": "c9"}).status_code == 404
    assert client.get(base, params={"kind": "to"}).status_code == 422
    assert client.get(base, params={"w": 5}).status_code == 422
    assert client.get("/api/projects/khong-co/postv/card.png").status_code == 404
    video = client.post("/api/projects", json={"title": "Muỗi", "scene_count": 3}).json()
    assert client.get(f"/api/projects/{video['slug']}/postv/card.png").status_code == 400


# ------------------------------------------------------------------ bình luận lồng
def test_reply_card_is_indented_with_a_vertical_line():
    flat, _ = card()
    reply, bottom = card(reply=True)
    rp, c = TPL["reply"], TPL["card"]
    left, top, right, low = bbox(reply)
    assert left == c["x"] + rp["line_x"] and right == c["x"] + c["w"]
    assert top == c["top"] and abs(low - bottom) <= 1
    # đường kẻ dọc chạy hết chiều cao thẻ; giữa đường kẻ và thẻ là khoảng trong suốt
    mid = (top + low) // 2
    x_line = c["x"] + rp["line_x"] + rp["line_w"] // 2
    assert reply.getpixel((x_line, mid))[:3] == tuple(
        int(rp["line_color"][i : i + 2], 16) for i in (1, 3, 5)
    )
    assert reply.getpixel((c["x"] + rp["indent"] - 4, mid))[3] == 0
    assert bbox(flat)[0] == c["x"]  # thẻ phẳng không đổi


def test_api_card_follows_the_template_and_draws_replies_indented(client, pv):  # noqa: F811
    pv["comments"].append(
        {"id": "c2", "handle": "user_c", "text": "Đúng", "parent": "c1", "picked": True}
    )
    pv["template"] = "fixed_card"
    assert client.put("/api/projects/bai-the", json=pv).status_code == 200
    assert (
        bbox(png(client, kind="post", layer="true"))[1]
        == load_template("fixed_card")["card"]["top"]
    )
    reply = png(client, kind="comment", ref="c2", layer="true")
    flat = png(client, kind="comment", ref="c1", layer="true")
    # Cây Thread gộp thẻ cha ở trên + đường kẻ chỉ nhánh + thẻ reply sổ xuống dưới
    assert bbox(flat)[0] == 72
    assert bbox(reply)[0] == 72
    assert bbox(reply)[3] > bbox(flat)[3] + 80
    # Đường kẻ dọc nối xuống thẻ reply có màu line_color tại x_line
    x_line = 72 + TPL["reply"]["line_x"] + TPL["reply"]["line_w"] // 2
    y_conn = bbox(flat)[3] + 10
    assert reply.getpixel((x_line, y_conn))[3] > 0


def test_post_card_renders_attached_media_below_text(tmp_path):
    media_img = tmp_path / "photo.png"
    Image.new("RGB", (800, 600), (240, 100, 50)).save(media_img)

    no_media, low_no_media = render_card("user_a", "1h", "Bài viết có ảnh đính kèm.")
    with_media, low_with_media = render_card(
        "user_a", "1h", "Bài viết có ảnh đính kèm.", media_paths=[media_img]
    )
    assert low_with_media > low_no_media + 150
    assert diff(no_media, with_media) is not None
    # Góc bo tròn trên khối ảnh phải ăn khớp mịn màng với nền thẻ (không phải khung vuông thô)
    assert bbox(with_media)[0] == 72 and bbox(with_media)[2] == 72 + 936


def test_full_post_card_does_not_truncate_long_post_at_6_lines():
    from hbt.postv.card import render_project_card
    from hbt.postv.models import PostvProject

    long_lines = " ".join([f"Câu chuyện dài số {i} rất đáng đọc." for i in range(1, 22)])
    proj = PostvProject.model_validate(
        {
            "slug": "full-post",
            "title": "Full",
            "post": {"handle": "tacgia_vip", "age": "2h", "text": long_lines, "likes": 999},
        }
    )
    img_6lines, low_6 = render_card("tacgia_vip", "2h", long_lines, likes=999, max_lines=6)
    img_full_comment, low_full_comment = render_card("tacgia_vip", "2h", long_lines, likes=999)
    img_full = render_project_card(proj, "post", None, TPL, None, "blur")
    assert low_full_comment > low_6 + 40
    assert bbox(img_full)[3] > low_6 + 40
    assert diff(img_6lines, img_full) is not None

    from hbt.postv.card import render_thread_card
    from hbt.postv.models import PostvComment

    long_parent = PostvComment(
        id="p1",
        handle="cha",
        text="Bình luận cha rất dài vượt xa mức 3 dòng cũ kiểm tra co giãn chiều cao. " * 3,
    )
    long_child = PostvComment(
        id="c1",
        parent="p1",
        handle="con",
        text="Reply con cũng dài vượt quá 4 dòng cũ nhưng vẫn hiện trọn vẹn chữ. " * 3,
    )
    short_parent = PostvComment(id="p0", handle="cha", text="Ngắn.")
    short_child = PostvComment(id="c0", parent="p0", handle="con", text="Cũng ngắn.")
    _, long_thread_bottom = render_thread_card(long_parent, long_child, tpl=TPL)
    _, short_thread_bottom = render_thread_card(short_parent, short_child, tpl=TPL)
    assert long_thread_bottom > short_thread_bottom + 200


def test_card_media_respects_840x550_fit_and_comment_images(tmp_path):
    from hbt.postv.card import _build_media_block, render_project_card
    from hbt.postv.models import PostvProject

    wide_img = Image.new("RGB", (1920, 1080), (10, 120, 220))
    tall_img = Image.new("RGB", (900, 1800), (220, 90, 20))
    fit_wide = _build_media_block([wide_img], 864, 600)
    fit_tall = _build_media_block([tall_img], 864, 600)
    assert fit_wide.width <= 840 and fit_wide.height <= 550
    assert fit_tall.width <= 840 and fit_tall.height <= 550
    # Giữ nguyên aspect ratio 16:9 và 1:2
    assert fit_wide.width / fit_wide.height == pytest.approx(16 / 9, abs=0.05)
    assert fit_tall.height / fit_tall.width == pytest.approx(2.0, abs=0.05)

    # Ảnh đính kèm ngay trên bình luận và lưu trong workspace/projects/<slug>/media/
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    c_img = media_dir / "c1_01.png"
    tall_img.save(c_img)
    proj = PostvProject.model_validate(
        {
            "slug": "cmt-img",
            "title": "CmtImg",
            "post": {"handle": "author", "text": "Bài gốc"},
            "comments": [
                {
                    "id": "c1",
                    "handle": "viewer",
                    "text": "Kèm ảnh minh hoạ đây nè!",
                    "media": ["media/c1_01.png"],
                }
            ],
        }
    )
    c_card = render_project_card(proj, "comment", "c1", TPL, None, "blur", project_dir=tmp_path)
    c_no_img, low_no_img = render_card("viewer", "", "Kèm ảnh minh hoạ đây nè!")
    assert bbox(c_card)[3] > low_no_img + 150
    assert diff(c_no_img, c_card) is not None


def test_single_hero_image_ignores_grid_even_with_four_media_files(tmp_path):
    from hbt.postv.card import _build_media_block

    im1 = Image.new("RGB", (1200, 800), (240, 120, 30))
    im2 = Image.new("RGB", (800, 800), (220, 20, 20))
    im3 = Image.new("RGB", (800, 800), (20, 200, 40))
    im4 = Image.new("RGB", (800, 800), (30, 80, 240))
    block_one = _build_media_block([im1], 864, 550)
    block_four = _build_media_block([im1, im2, im3, im4], 864, 550)
    assert block_one is not None and block_four is not None
    assert block_one.size == block_four.size
    assert diff(block_one, block_four) is None
    assert count_color(block_four, (220, 20, 20, 255)) == 0
    assert count_color(block_four, (20, 200, 40, 255)) == 0
    assert count_color(block_four, (30, 80, 240, 255)) == 0

    paths = [tmp_path / f"img_{i}.png" for i in range(1, 5)]
    for im, p in zip((im1, im2, im3, im4), paths, strict=True):
        im.save(p)
    single_card, single_low = render_card(
        "user_a", "1h", "Một ảnh trọng tâm.", media_paths=[paths[0]]
    )
    four_card, four_low = render_card("user_a", "1h", "Một ảnh trọng tâm.", media_paths=paths)
    assert single_low == four_low
    assert diff(single_card, four_card) is None

    # Nếu ảnh đầu bị thiếu thì rơi về ảnh hợp lệ đầu tiên thay vì chia lưới
    fallback_card, _ = render_card(
        "user_a", "1h", "Một ảnh trọng tâm.", media_paths=[tmp_path / "missing.png", *paths[1:]]
    )
    second_only, _ = render_card("user_a", "1h", "Một ảnh trọng tâm.", media_paths=[paths[1]])
    assert diff(fallback_card, second_only) is None


def test_card_uses_shared_font_cache_not_direct_truetype():
    from pathlib import Path

    from hbt.postv import card as card_mod

    f1 = card_mod._font("BeVietnamPro-Bold.ttf", 38)
    f2 = card_mod._font("BeVietnamPro-Bold.ttf", 38)
    assert f1 is f2
    card_src = Path(card_mod.__file__).read_text(encoding="utf-8")
    assert "ImageFont.truetype(" not in card_src


def test_threads_og_image_is_fallback_only_when_content_images_exist():
    import json

    from hbt.postv.threads import _extract_post_media_urls_from_blobs

    blob = json.dumps(
        {
            "carousel_media": [
                {
                    "image_versions2": {
                        "candidates": [
                            {
                                "url": "https://scontent.cdninstagram.com/v/hero_hd.jpg?stp=dst-jpg",
                                "width": 1080,
                                "height": 1350,
                            }
                        ]
                    }
                },
                {
                    "image_versions2": {
                        "candidates": [
                            {
                                "url": "https://scontent.cdninstagram.com/v/hero_hd.jpg?stp=s640",
                                "width": 640,
                                "height": 800,
                            },
                            {
                                "url": "https://scontent.cdninstagram.com/v/second_hd.jpg",
                                "width": 1080,
                                "height": 1080,
                            },
                        ]
                    }
                },
            ]
        }
    )
    og_thumb = "https://scontent.cdninstagram.com/v/og_thumb.jpg"
    urls = _extract_post_media_urls_from_blobs([blob], og_img=og_thumb)
    assert urls == [
        "https://scontent.cdninstagram.com/v/hero_hd.jpg?stp=dst-jpg",
        "https://scontent.cdninstagram.com/v/second_hd.jpg",
    ]
    assert og_thumb not in urls

    # Fallback khi bài không trích được ảnh nội dung thật từ JSON, đồng thời bỏ qua logo tĩnh
    assert _extract_post_media_urls_from_blobs([], og_img=og_thumb) == [og_thumb]
    assert (
        _extract_post_media_urls_from_blobs(
            [], og_img="https://static.cdninstagram.com/rsrc.php/v3/threads_logo.png"
        )
        == []
    )


def test_dynamic_video_and_gif_media_punch_rounded_alpha_hole(tmp_path):
    from hbt.postv.card import render_project_card_with_media
    from hbt.postv.models import PostvProject

    gif_path = tmp_path / "anim.gif"
    f1 = Image.new("RGB", (640, 360), (240, 60, 40))
    f2 = Image.new("RGB", (640, 360), (40, 120, 240))
    f1.save(gif_path, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)

    proj = PostvProject.model_validate(
        {
            "slug": "vid-card",
            "title": "VidCard",
            "post": {
                "handle": "tacgia",
                "text": "Bài viết có video/GIF chạy trong ô bo góc 16px.",
                "likes": 120,
                "media": [str(gif_path)],
            },
        }
    )
    card_img, hole = render_project_card_with_media(proj, "post", None, TPL, None, "blur")
    assert hole is not None
    assert hole.path == gif_path
    assert hole.radius == 16 and hole.w <= 840 and hole.h <= 550
    assert hole.w % 2 == 0 and hole.h % 2 == 0
    # Tâm lỗ trong suốt hoàn toàn (alpha == 0), góc ngoài hộp media vẫn trắng đục (alpha == 255)
    assert card_img.getpixel((hole.x + hole.w // 2, hole.y + hole.h // 2))[3] == 0
    assert card_img.getpixel((hole.x + 1, hole.y + 1))[3] == 255

    # File .mp4 không bị mở nhầm bằng PIL.Image.open mà vẫn đục lỗ chuẩn
    mp4_path = tmp_path / "clip.mp4"
    mp4_path.write_bytes(b"not-a-real-mp4-header")
    proj.post.media = [str(mp4_path)]
    card_mp4, hole_mp4 = render_project_card_with_media(proj, "post", None, TPL, None, "blur")
    assert hole_mp4 is not None and hole_mp4.path == mp4_path
    assert card_mp4.getpixel((hole_mp4.x + hole_mp4.w // 2, hole_mp4.y + hole_mp4.h // 2))[3] == 0
