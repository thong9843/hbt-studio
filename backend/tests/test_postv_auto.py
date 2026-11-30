"""Kiểm thử bộ mẫu phong cách, làm sạch chữ trích và sinh kịch bản tự động PVA."""

from pathlib import Path

from hbt.postv.auto_script import (
    build_auto_script,
    clean_voice_text,
    extract_hook_text,
    filter_comments,
    load_script_styles,
    shorten_comment,
)
from hbt.postv.models import PostvComment, PostvProject


def test_load_script_styles(tmp_path: Path):
    styles = load_script_styles()
    assert len(styles) == 5
    ids = [s.id for s in styles]
    assert "ke-chuyen" in ids
    assert "hai-huoc" in ids
    assert "drama" in ids
    assert "hong" in ids
    assert "cam-dong" in ids

    # Kiểm tra nạp từ file cấu hình người dùng
    user_file = tmp_path / "postv_script_styles.json"
    cfg = (
        '[{"id": "custom", "name": "Tuỳ chỉnh", "hook": ["{text}"], "intro_post": ["Bài:"], '
        '"intro_comment": ["Hỏi:"], "commentary": ["Ý:"], "outro": ["Hết."]}]'
    )
    user_file.write_text(cfg, encoding="utf-8")
    custom = load_script_styles(tmp_path)
    assert len(custom) == 1
    assert custom[0].id == "custom"


def test_clean_voice_text():
    raw = "Hôm nay ko đi chơi dc vs bạn =)) https://example.com/link ghé qua trc nhé :D {100} |"
    cleaned = clean_voice_text(raw)
    assert "không" in cleaned
    assert "được" in cleaned
    assert "với" in cleaned
    assert "trước" in cleaned
    assert "=))" not in cleaned
    assert ":D" not in cleaned
    assert "https://" not in cleaned
    assert "{" not in cleaned
    assert "}" not in cleaned
    assert "|" not in cleaned


def test_shorten_comment():
    short = "Bình luận ngắn gọn."
    assert shorten_comment(short) == "Bình luận ngắn gọn."

    long_text = "Câu một khá dài ở đây. " + ("Câu tiếp theo nội dung dài liên tục lặp lại. " * 10)
    res = shorten_comment(long_text, max_chars=100)
    assert len(res) <= 100
    assert res.endswith(".")


def test_filter_comments():
    comments = [
        PostvComment(id="c1", text="Ngắn", likes=100),  # < 8 ký tự -> bỏ
        PostvComment(id="c2", text="Bình luận có link https://spam.com", likes=200),  # link -> bỏ
        PostvComment(id="c3", text="Bình luận hợp lệ số 1 rất hay", likes=50),
        PostvComment(id="c4", text="Bình luận hợp lệ số 2 nhiều like", likes=500),
        PostvComment(id="c5", text="Bình luận hợp lệ số 3 vừa phải", likes=150),
        PostvComment(id="c6", text="Bình luận hợp lệ số 3 vừa phải", likes=80),  # trùng -> bỏ
    ]
    picked = filter_comments(comments, max_comments=2)
    assert len(picked) == 2
    # c4 (500 likes) và c5 (150 likes) được ưu tiên
    assert picked[0].id == "c4"
    assert picked[1].id == "c5"


def test_extract_hook_text():
    text = "Hôm qua mình bỏ quên ví ở quán cà phê. May mà bạn nhân viên cất giữ hộ cẩn thận."
    hook = extract_hook_text(text, max_chars=40)
    assert hook == "Hôm qua mình bỏ quên ví ở quán cà phê"
    assert len(hook) <= 40


def test_build_auto_script():
    project = PostvProject(
        slug="demo-pva",
        title="Demo PVA",
    )
    project.post.text = (
        "Hôm qua mình bỏ quên ví ở quán cà phê. May mà bạn nhân viên cất giữ hộ cẩn thận."
    )
    project.comments = [
        PostvComment(id="c1", text="Quán ở đâu vậy bạn ơi?", likes=20),
        PostvComment(id="c2", text="Người tốt việc tốt quá chừng luôn nè!", likes=35),
    ]

    p = build_auto_script(project, style_id="ke-chuyen", comments_count=2, seed=42)
    assert len(p.segments) >= 6
    roles = [s.role for s in p.segments]
    assert roles[0] == "hook"
    assert roles[1] == "post"
    assert roles[2] == "post"
    assert "comment" in roles
    assert "commentary" in roles

    # Đoạn dẫn dùng narrator, đoạn trích dùng tác giả/bình luận
    assert p.segments[0].speaker == "narrator"
    assert p.segments[1].speaker == "narrator"
    assert p.segments[2].speaker == "post"

    # Seed giống nhau tạo ra kết quả giống nhau
    p2 = PostvProject(slug="demo-pva", title="Demo PVA")
    p2.post.text = project.post.text
    p2.comments = [c.model_copy() for c in project.comments]
    build_auto_script(p2, style_id="ke-chuyen", comments_count=2, seed=42)
    assert [s.voice for s in p.segments] == [s.voice for s in p2.segments]


def test_tier1_junk_filter_and_log_engagement_ranking():
    from hbt.postv.auto import rank_comments_tier1, score_comment

    comments = [
        PostvComment(id="j1", text="hóng", likes=500),
        PostvComment(id="j2", text=".", likes=300),
        PostvComment(id="j3", text="chấm", likes=250),
        PostvComment(id="j4", text="xin link với bạn ơi", likes=400),
        PostvComment(id="j5", text="kkk", likes=120),
        PostvComment(id="j6", text="oke", likes=90),
        PostvComment(id="j7", text="up", likes=60),
        PostvComment(id="j8", text="@minh_anh @hoang_nam", likes=200),
        PostvComment(id="j9", text="https://shopee.vn/deal-hot", likes=150),
        PostvComment(id="j10", text="😂🔥💀", likes=999),
        PostvComment(
            id="g1",
            text="Mình từng gặp tình huống y chang ở công ty cũ, xử lý khéo lắm mới êm.",
            likes=320,
            replies=28,
        ),
        PostvComment(
            id="g2",
            text="Đúng kiểu nghe xong chỉ biết đứng hình mất năm giây luôn á trời.",
            likes=450,
            replies=1,
        ),
        PostvComment(
            id="g3",
            text="Đúng kiểu nghe xong chỉ biết đứng hình mất năm giây luôn á trời.",
            likes=10,
        ),
    ]
    candidates, rejected = rank_comments_tier1(comments, top_n=10)
    cand_ids = [c.id for c in candidates]
    assert set(cand_ids) == {"g1", "g2"}
    assert len(rejected) == 11
    # g1 có replies=28 giúp điểm tổng hợp log1p(likes)*1.0 + log1p(replies)*1.4 vượt g2 (replies=1)
    assert score_comment(candidates[0]) > score_comment(candidates[1])
    assert cand_ids[0] == "g1"


def test_tier2_curate_comments_orders_story_arc_and_sanitizes_lead_ins(monkeypatch):
    from hbt.postv import auto as auto_mod

    calls: list[dict] = []

    def fake_gen(sys_p, user_p, **kwargs):
        calls.append(kwargs)
        return (
            {
                "selected": [
                    {
                        "id": "c3",
                        "lead_in": "Góc nhìn đầu tiên từ người trong cuộc:",
                        "reason": "mở bài hợp lý",
                    },
                    {
                        "id": "hallucinated-id",
                        "lead_in": "Không tồn tại",
                        "reason": "rác",
                    },
                    {
                        "id": "c1",
                        "lead_in": "Nhưng pha phản biện {gắt} này | mới đáng chú ý:",
                        "reason": "punchline",
                    },
                ]
            },
            {"model": "gemini-3.1-flash-lite"},
        )

    monkeypatch.setattr(auto_mod, "generate_structured_json", fake_gen)
    candidates = [
        PostvComment(
            id="c1", text="Phản biện siêu sắc bén ở cuối danh sách.", likes=400, replies=20
        ),
        PostvComment(id="c2", text="Ý kiến bình thường ở giữa.", likes=200, replies=5),
        PostvComment(id="c3", text="Mở góc nhìn gần gũi cho câu chuyện.", likes=150, replies=8),
    ]
    res = auto_mod.select_comments_two_tier("Bài gốc về văn phòng", candidates, target_count=3)
    assert calls[0]["model"] == "gemini-3.1-flash-lite"
    assert res.plan.tier2_used is True
    assert [c.id for c in res.selected] == ["c3", "c1"]
    assert res.selected[0].lead_in == "Góc nhìn đầu tiên từ người trong cuộc:"
    # K-33: loại sạch { } |
    assert "{" not in res.selected[1].lead_in and "|" not in res.selected[1].lead_in


def test_tier2_offline_fallback_on_missing_key_or_error(monkeypatch):
    from hbt.postv import auto as auto_mod
    from hbt.shared.llm import GeminiClientError

    def raise_offline(*args, **kwargs):
        raise GeminiClientError(
            "Thiếu GEMINI_API_KEY", status_code=401, reason="invalid_or_missing_api_key"
        )

    monkeypatch.setattr(auto_mod, "generate_structured_json", raise_offline)
    comments = [
        PostvComment(
            id="c1", text="Bình luận chất lượng top 1 rất đáng đọc.", likes=800, replies=30
        ),
        PostvComment(
            id="c2", text="Bình luận chất lượng top 2 nhiều phản hồi.", likes=300, replies=12
        ),
        PostvComment(id="c3", text="Bình luận chất lượng top 3 ổn áp.", likes=50, replies=2),
        PostvComment(id="j1", text="hóng", likes=9999),
    ]
    res = auto_mod.select_comments_two_tier("Bài gốc", comments, target_count=3, use_tier2=True)
    assert res.plan.tier2_used is False
    assert [c.id for c in res.selected] == ["c1", "c2", "c3"]
    assert res.plan.fallback_reason


def test_video_only_post_generates_voice_and_passes_render_problems():
    project = PostvProject(slug="vid-only", title="Video Only")
    project.post.text = ""
    project.post.media = ["media/post_clip.mp4"]
    project.voice.file = "voice.wav"
    project.comments = [
        PostvComment(
            id="c1",
            text="Pha xử lý quá mượt luôn á trời!",
            likes=120,
            lead_in="Cư dân mạng cũng phải trầm trồ:",
        )
    ]

    build_auto_script(project, style_id="ke-chuyen", comments_count=1, seed=1)
    assert project.render_problems() == []
    post_segs = [s for s in project.segments if s.role == "post"]
    assert all(s.voice.strip() for s in post_segs)
    assert all("{" not in s.voice and "|" not in s.voice for s in project.segments)
    assert any(s.voice == "Cư dân mạng cũng phải trầm trồ:" for s in project.segments)


def test_assign_climax_memes_uses_shared_asset_director_offline(tmp_path: Path):
    """_assign_climax_memes dùng AssetDirector: đúng trần, giãn nhịp, offline & Freshness."""
    import inspect
    import json

    from hbt.postv import auto as auto_mod
    from hbt.postv.models import PostvSegment

    src = inspect.getsource(auto_mod._assign_climax_memes)
    assert "RoundRobinMemePool" not in src
    assert "AssetDirector" in src

    lib = tmp_path / "library"
    memes_dir = lib / "memes"
    memes_dir.mkdir(parents=True)
    entries = []
    for i in range(1, 9):
        fname = f"clip-{i}.mp4"
        (memes_dir / fname).write_bytes(f"mp4-{i}".encode())
        entries.append(
            {
                "id": f"clip-{i}",
                "file": fname,
                "title": f"Clip {i}",
                "tags": ["cuoi", "soc", "reaction"],
                "source": "local",
            }
        )
    (memes_dir / "index.json").write_text(json.dumps(entries), encoding="utf-8")

    comments = [
        PostvComment(
            id=f"c{i}",
            handle=f"u{i}",
            text=f"Pha bình luận thứ {i} cực cuốn khiến ai đọc cũng bật cười 😂!",
            likes=400 - i * 15,
            replies=12 - i,
        )
        for i in range(1, 9)
    ]
    by_id = {c.id: c for c in comments}

    def _make_segs() -> list[PostvSegment]:
        segs = [
            PostvSegment(
                role="post",
                card="post",
                voice="Bài viết mở đầu trên Threads với rất nhiều tình tiết bất ngờ.",
                speaker="post",
            )
        ]
        for idx, c in enumerate(comments):
            if idx % 2 == 0:
                segs.append(
                    PostvSegment(
                        role="comment",
                        card="comment",
                        voice="Và đây là lời dẫn tiếp theo cực kỳ thú vị:",
                        ref=c.id,
                        speaker="narrator",
                    )
                )
            segs.append(
                PostvSegment(role="comment", card="comment", voice=c.text, ref=c.id, speaker=c.id)
            )
        return segs

    ws = tmp_path / "ws"
    segs1 = _make_segs()
    rep1 = auto_mod._assign_climax_memes(
        segs1, by_id, lib, workspace_dir=ws, auto_fetch_online=False
    )
    assert rep1 is not None
    assert 1 <= rep1.memes_kept <= 4
    assert segs1[0].meme_id is None
    assert all(segs1[i].speaker != "narrator" for i in rep1.kept_visual_indices)
    for a, b in zip(rep1.kept_visual_indices, rep1.kept_visual_indices[1:], strict=False):
        assert b - a >= 3

    segs2 = _make_segs()
    rep2 = auto_mod._assign_climax_memes(
        segs2, by_id, lib, workspace_dir=ws, auto_fetch_online=False
    )
    assert rep2 is not None
    memes1 = {s.meme_id for s in segs1 if s.meme_id}
    memes2 = {s.meme_id for s in segs2 if s.meme_id}
    assert memes1 and memes2
    assert memes1.isdisjoint(memes2)


def test_assign_climax_memes_empty_library_offline_safe(tmp_path: Path):
    """Khi kho memes trống và offline, _assign_climax_memes không raise lỗi."""
    from hbt.postv.auto import _assign_climax_memes
    from hbt.postv.models import PostvSegment

    lib = tmp_path / "library"
    ws = tmp_path / "ws"
    (lib / "memes").mkdir(parents=True)
    c1 = PostvComment(
        id="c1", text="Bình luận hợp lệ siêu dài để test offline an toàn 😂", likes=10
    )
    segs = [
        PostvSegment(role="post", card="post", voice="Bài viết gốc mở đầu", speaker="post"),
        PostvSegment(role="comment", card="comment", voice=c1.text, ref="c1", speaker="c1"),
    ]
    rep = _assign_climax_memes(segs, {"c1": c1}, lib, workspace_dir=ws, auto_fetch_online=False)
    assert rep is not None
    assert rep.memes_kept == 0
    assert all(s.meme_id is None for s in segs)
