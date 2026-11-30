"""Tests cho vẽ giao diện Pillow và timeline (CH2)."""

from pathlib import Path

from hbt.chatting.draw import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    ChatFrameRenderer,
    wrap_text,
)
from hbt.chatting.models import Character, ChatDoc, Message
from hbt.chatting.themes import get_theme
from hbt.chatting.timeline import build_timeline


def test_wrap_text():
    from hbt.chatting.draw import get_font

    font = get_font(40)
    text = "Đây là một câu văn dài nhằm kiểm tra tính năng xuống dòng tự động của bong bóng chat"
    lines = wrap_text(text, font, max_width=400)
    assert len(lines) > 1
    assert "Đây là" in lines[0]


def test_timeline_calculation():
    characters = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh", side="left"),
    ]
    doc = ChatDoc(
        title="Test timeline",
        characters=characters,
        messages=[
            Message(from_="a", text="Tin 1"),
            Message(from_="me", text="Tin 2"),
            Message(from_="a", text="Tin 3"),
            Message(from_="me", text="Tin 4"),
            Message(from_="a", text="Tin 5"),
            Message(from_="me", text="Tin 6"),
            Message(from_="a", text="Tin 7"),
            Message(from_="me", text="Tin 8"),
        ],
    )
    voice_durations = [(i, Path("fake.wav"), 1.5) for i in range(8)]
    timeline = build_timeline(doc, voice_durations)

    assert timeline.total_duration > 10.0
    assert len(timeline.states) > 8
    # Khung mở đầu có duration 0.4s
    assert timeline.states[0].duration == 0.4
    # Khung kết thúc giữ đệm +1.2s
    assert timeline.states[-1].duration == 1.2


def test_render_chat_frame_dimensions():
    characters = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh", side="left"),
    ]
    theme = get_theme("messenger")
    renderer = ChatFrameRenderer(theme, characters)

    messages = [
        Message(from_="a", text="Chào bạn!"),
        Message(from_="me", text="Chào Linh nha, có chuyện gì thế?"),
    ]
    img = renderer.render_chat_view(visible_messages=messages, show_typing=True)

    assert img.size == (CANVAS_WIDTH, CANVAS_HEIGHT)
    assert img.mode == "RGBA"


def test_typing_bubble_pulse():
    characters = [Character(id="a", name="Linh", side="left")]
    theme = get_theme("messenger")
    renderer = ChatFrameRenderer(theme, characters)

    b0 = renderer.draw_typing_bubble(pulse_step=0)
    b6 = renderer.draw_typing_bubble(pulse_step=6)
    assert b0.size == (128, 64)
    assert b6.size == (128, 64)
    # Hai frame pulse_step khác nhau phải có pixel khác nhau do sóng sin di chuyển
    assert b0.tobytes() != b6.tobytes()


def test_grouped_bubbles_and_content_height():
    characters = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh", side="left"),
    ]
    theme = get_theme("messenger")
    renderer = ChatFrameRenderer(theme, characters)

    # 3 tin nhắn liên tiếp cùng người gửi
    messages = [
        Message(from_="a", text="Tin 1 của Linh"),
        Message(from_="a", text="Tin 2 của Linh tiếp theo"),
        Message(from_="a", text="Tin 3 của Linh kết thúc nhóm"),
        Message(from_="me", text="Tin phản hồi của tôi"),
    ]

    h_empty = renderer.get_content_height([])
    h_msgs = renderer.get_content_height(messages)
    assert h_msgs > h_empty

    h_typing = renderer.get_content_height(messages, show_typing=True)
    assert h_typing > h_msgs

    # Render với scroll offset và scale
    img = renderer.render_chat_view(
        visible_messages=messages,
        show_typing=True,
        scale_last_msg=0.85,
        scroll_offset_override=50,
    )
    assert img.size == (CANVAS_WIDTH, CANVAS_HEIGHT)
    img.close()


def test_draw_message_with_image_and_video_media(tmp_path):
    from PIL import Image

    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True)
    img_path = media_dir / "photo.png"
    # Tạo ảnh ngang 1200x600 -> phải thu về rộng tối đa 520px, cao 260px (tỉ lệ 2:1)
    Image.new("RGB", (1200, 600), (220, 40, 80)).save(img_path)

    vid_path = media_dir / "clip.mp4"
    vid_path.write_bytes(b"dummy-mp4")

    chars = [
        Character(id="me", name="Nam", side="right"),
        Character(id="other", name="Lan", side="left"),
    ]
    renderer = ChatFrameRenderer(get_theme("messenger"), chars, project_dir=tmp_path)

    msg_img = Message(
        from_="other",
        text="Xem ảnh này đi",
        media_type="image",
        media_path="media/photo.png",
    )
    msg_vid = Message(
        from_="me",
        text="Còn đây là clip",
        media_type="video",
        media_path="media/clip.mp4",
    )

    img_size = renderer.resolve_message_media_size(msg_img)
    assert img_size == (520, 260)

    bw_img, bh_img, _ = renderer.measure_message(msg_img)
    assert bw_img >= 520 + 32
    assert bh_img > 260

    rects = renderer.compute_video_media_rects([msg_img, msg_vid], scroll_offset=0.0)
    assert len(rects) == 1
    m_idx, m_p, cx, cy, mw, mh = rects[0]
    assert m_idx == 1
    assert m_p == vid_path
    assert mw <= 520 and mh > 0 and cx >= 0 and cy >= 0

    ov_red = Image.new("RGBA", (mw, mh), (235, 30, 45, 255))
    ov_blue = Image.new("RGBA", (mw, mh), (20, 180, 95, 255))
    try:
        f_red = renderer.render_chat_view([msg_img, msg_vid], media_frame_overrides={1: ov_red})
        f_green = renderer.render_chat_view([msg_img, msg_vid], media_frame_overrides={1: ov_blue})
        assert f_red.size == (CANVAS_WIDTH, CANVAS_HEIGHT)
        center_px = (cx + mw // 2, cy + mh // 2)
        assert f_red.getpixel(center_px)[:3] == (235, 30, 45)
        assert f_green.getpixel(center_px)[:3] == (20, 180, 95)

        # Khi pop-in scale 0.82 neo góc dưới-phải, góc dưới-phải clip giữ nguyên khoảng lề phải
        f_pop = renderer.render_chat_view(
            [msg_img, msg_vid],
            scale_last_msg=0.82,
            media_frame_overrides={1: ov_red},
        )
        assert f_pop.size == (CANVAS_WIDTH, CANVAS_HEIGHT)
        f_red.close()
        f_green.close()
        f_pop.close()
    finally:
        ov_red.close()
        ov_blue.close()
        renderer.close()


def test_flat_ios_themes_zero_box_shadow_and_bubble_cache():
    from hbt.chatting.draw import get_font

    chars = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh", side="left"),
    ]
    msgs = [
        Message(from_="a", text="Chào bạn nha!"),
        Message(from_="me", text="Ok nhé bạn ơi"),
        Message(from_="a", text="Hôm nay thế nào?"),
    ]

    # Font cache dùng chung từ shared/pillow_utils
    assert get_font(40) is get_font(40)

    for plat, expected_bg in (("messenger", "#0084FF"), ("instagram", "#833AB4")):
        theme = get_theme(plat)
        assert theme.name == plat
        assert theme.bubble_right_bg == expected_bg
        if plat == "instagram":
            assert theme.bubble_right_gradient is not None
            assert theme.header_story_ring is True
            assert theme.bubble_left_border_color is not None
        else:
            assert theme.bubble_left_bg == "#E4E6EB"
            assert theme.header_story_ring is False

        renderer = ChatFrameRenderer(theme, chars)
        try:
            for _ in range(10):
                frame = renderer.render_chat_view(msgs)
                # Kiểm tra 0% box-shadow ở vòng ngoài khung chat (alpha == 0)
                fx = (CANVAS_WIDTH - theme.frame_width) // 2
                fy = theme.top_y
                card_h = renderer.compute_card_height(msgs)
                alpha_band = frame.getchannel("A")
                # Cách viền trái/phải/dưới 4..20px phải trong suốt hoàn toàn (0 shadow)
                assert alpha_band.getpixel((fx - 6, fy + card_h // 2)) == 0
                assert alpha_band.getpixel((fx + theme.frame_width + 6, fy + card_h // 2)) == 0
                assert alpha_band.getpixel((fx + theme.frame_width // 2, fy + card_h + 6)) == 0
                frame.close()

            stats = renderer.cache_stats()
            assert stats["misses"] == len(msgs)
            assert stats["hit_rate"] >= 0.85
        finally:
            renderer.close()


def test_continuous_scroll_monotonic_and_bottom_anchor_pop():
    chars = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh", side="left"),
    ]
    renderer = ChatFrameRenderer(get_theme("messenger"), chars)
    try:
        assert not hasattr(renderer, "paginate_messages")
        assert not hasattr(renderer, "build_html_state")

        long_msgs = [
            Message(
                from_="a" if i % 2 == 0 else "me",
                text=(
                    f"Tin nhắn số {i + 1} đủ dài để kiểm tra cuộn liên tục 60fps "
                    "không lật trang và không nhảy giật chiều cao hộp trắng."
                ),
            )
            for i in range(20)
        ]

        prev_h = 0
        prev_scroll = 0.0
        for count in range(1, len(long_msgs) + 1):
            sub = long_msgs[:count]
            # Kiểm tra trạng thái typing trước tin mới không làm sụt chiều cao hoặc scroll
            h_typ = renderer.compute_card_height(sub, show_typing=True)
            s_typ = renderer.compute_target_scroll_y(sub, show_typing=True, card_height=h_typ)
            assert h_typ >= prev_h
            assert s_typ >= prev_scroll

            h_msg = renderer.compute_card_height(sub, show_typing=False)
            s_msg = renderer.compute_target_scroll_y(sub, show_typing=False, card_height=h_msg)
            assert h_msg >= prev_h
            assert s_msg >= prev_scroll
            prev_h = h_msg
            prev_scroll = s_msg

        assert prev_scroll > 200.0

        # Kiểm tra tâm neo pop-in 0.78 -> 1.0 ở góc dưới-phải (right) và dưới-trái (left)
        right_pair = [Message(from_="a", text="Alo"), Message(from_="me", text="Có gì thế bạn ơi")]
        f_full_r = renderer.render_chat_view(right_pair, scale_last_msg=1.0)
        f_pop_r = renderer.render_chat_view(right_pair, scale_last_msg=0.78)
        fx = (CANVAS_WIDTH - renderer.theme.frame_width) // 2
        card_h_r = renderer.compute_card_height(right_pair)
        vp_bot_y = renderer.theme.top_y + card_h_r - renderer.theme.footer_height
        # Góc dưới-phải bong bóng phải luôn chạm sát mép phải nội dung (x = fx + frame_width - 32)
        right_anchor_x = fx + renderer.theme.frame_width - 34
        blue_ys_full = [
            y
            for y in range(renderer.theme.top_y + 120, vp_bot_y)
            if f_full_r.getpixel((right_anchor_x, y))[:3] == (0, 132, 255)
        ]
        blue_ys_pop = [
            y
            for y in range(renderer.theme.top_y + 120, vp_bot_y)
            if f_pop_r.getpixel((right_anchor_x, y))[:3] == (0, 132, 255)
        ]
        assert blue_ys_full and blue_ys_pop
        assert abs(max(blue_ys_full) - max(blue_ys_pop)) <= 4
        f_full_r.close()
        f_pop_r.close()

        left_pair = [
            Message(from_="me", text="Alo"),
            Message(from_="a", text="Nhận tin bên trái nè"),
        ]
        f_full_l = renderer.render_chat_view(left_pair, scale_last_msg=1.0)
        f_pop_l = renderer.render_chat_view(left_pair, scale_last_msg=0.78)
        left_anchor_x = fx + 24 + renderer.theme.bubble_left_avatar_size + 14 + 20
        card_h_l = renderer.compute_card_height(left_pair)
        vp_bot_y_l = renderer.theme.top_y + card_h_l - renderer.theme.footer_height
        gray_ys_full = [
            y
            for y in range(renderer.theme.top_y + 120, vp_bot_y_l)
            if f_full_l.getpixel((left_anchor_x, y))[:3] == (228, 230, 235)
        ]
        gray_ys_pop = [
            y
            for y in range(renderer.theme.top_y + 120, vp_bot_y_l)
            if f_pop_l.getpixel((left_anchor_x, y))[:3] == (228, 230, 235)
        ]
        assert gray_ys_full and gray_ys_pop
        assert abs(max(gray_ys_full) - max(gray_ys_pop)) <= 4
        f_full_l.close()
        f_pop_l.close()
    finally:
        renderer.close()


def test_meme_duration_always_under_5s(tmp_path: Path):
    from hbt.chatting.timeline import compute_meme_duration

    static_png = tmp_path / "stk.png"
    static_png.write_bytes(b"png")
    d_static = compute_meme_duration(static_png, seed=7, msg_idx=2)
    assert 0.9 <= d_static <= 1.8
    assert d_static < 5.0

    d_fallback = compute_meme_duration(None)
    assert 1.0 <= d_fallback < 5.0


def test_meme_rect_always_below_card_bottom_y():
    from hbt.chatting.draw import compute_meme_rect

    chars = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh", side="left"),
    ]
    renderer = ChatFrameRenderer(get_theme("messenger"), chars)

    # Khung chat ngắn (2 tin) -> meme nằm thoải mái dưới card_bottom_y + 24px
    short_msgs = [
        Message(from_="a", text="Alo bà ơi"),
        Message(from_="me", text="Chuyện gì thế?"),
    ]
    short_bot = renderer.compute_card_bottom_y(short_msgs)
    mx, my, mw, mh = compute_meme_rect(short_bot, 640, 480)
    assert my >= short_bot + 24
    assert my + mh <= 1640
    assert mw >= 120 and mh >= 120

    # Khung chat đầy (card_bottom_y sát 1440) -> meme vẫn nằm hẳn dưới card_bottom_y, không đè chữ
    tall_bot = 1440
    mx2, my2, mw2, mh2 = compute_meme_rect(tall_bot, 720, 720)
    assert my2 >= tall_bot
    assert my2 + mh2 <= CANVAS_HEIGHT
    assert mw2 >= 120 and mh2 >= 120
