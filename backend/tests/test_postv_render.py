"""Bộ dựng video PostV (docs/postv/IMPLEMENT-POSTV.md mục 6)."""

import json

import numpy as np
import pytest
from PIL import Image

from hbt.pipeline import render as hbt_render
from hbt.pipeline.cancel import CancelToken, RenderCancelled
from hbt.pipeline.ffutil import media_duration, probe, run_ffmpeg
from hbt.pipeline.render import RenderError, RenderOptions
from hbt.postv import render as R
from hbt.postv.backgrounds import BackgroundLibrary
from hbt.postv.render import postv_outro_clip, render_postv
from hbt.sensitive import SensitiveWords
from tests.helpers import needs_ffmpeg, write_wav
from tests.test_postv_backgrounds import make_clip

LINES = [
    "Chuyện này thật khó tin.",
    "Có người đăng một bài rất lạ.",
    "Mình thấy bình luận này hay.",
    "Mình nghĩ ai cũng vậy.",
]
META = {"title": "Parkour 01", "source": "Tự quay", "license": "Tự quay", "url": "", "tags": []}


def speech(n):
    """Giọng giả: mỗi đoạn một câu dài 1,0 s, cách nhau 0,8 s (như test dựng HBT)."""
    parts = [("gap", 0.3)]
    for i in range(n):
        parts += [("tone", 1.0)] + ([("gap", 0.8)] if i < n - 1 else [])
    return parts


def body_len(n):
    """Độ dài giọng sau prep_voice: trễ 0,2 s + lời + 0,3 s lặng + đệm 1,6 s."""
    return 0.2 + 0.3 + n * 1.0 + (n - 1) * 0.8 + 0.3 + 1.6


def make_postv(tmp_path, *, n=4, lines=None, thumbnail=False, **settings):
    pdir = tmp_path / "proj"
    pdir.mkdir()
    texts = lines or LINES[:n]
    roles = ["hook", "post", "comment", "commentary", "commentary"][:n]
    write_wav(pdir / "voice.wav", [*speech(n), ("gap", 0.3)])
    project = {
        "version": 1,
        "kind": "postv",
        "slug": "demo",
        "title": "Demo",
        "series": "Loạt thử",
        "source": {"url": "https://example.test/bai", "note": ""},
        "post": {
            "handle": "nguoi_a",
            "age": "5 giờ",
            "text": "Một bài viết thử nghiệm khá dài.",
            "likes": 1200,
            "replies": 34,
            "shares": 56,
        },  # fmt: skip
        "comments": [{"id": "c1", "handle": "nguoi_b", "text": "Bình luận thử", "likes": 90}],
        "segments": [
            {"role": r, "voice": t, "ref": "c1" if r == "comment" else None}
            for r, t in zip(roles, texts, strict=True)
        ],
        "voice": {"engine": "file", "file": "voice.wav"},
        "settings": {"aligner": "silence", "outro": False, **settings},
        "publish": {"hook": "Xin chào", "hashtags": ["demo"]},
    }
    if thumbnail:
        project["thumbnail"] = {"lines": ["TIÊU ĐỀ", "THỬ"]}
    (pdir / "project.json").write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")

    brand, library = tmp_path / "brand", tmp_path / "library"
    (brand / "outro").mkdir(parents=True)
    (library / "outro").mkdir(parents=True)
    for name, fps in ((hbt_render.OUTRO_FILE, 50), (hbt_render.OUTRO_FILE_60, 60)):
        run_ffmpeg([
            "-f", "lavfi", "-i", f"color=c=red:s=270x480:r={fps}:d=4",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", brand / "outro" / name,
        ])  # fmt: skip
    Image.new("RGBA", (64, 64), (255, 255, 255, 255)).save(brand / "hbt-logo-mark.png")
    write_wav(library / "outro" / "voice.wav", [("tone", 2.65, 0.5)], freq=300)
    lib = BackgroundLibrary(library)
    lib.add(make_clip(tmp_path / "bg1.mp4", seconds=6, fps=30), "bg1.mp4", META)
    opts = RenderOptions(preview=True, library_dir=library, brand_dir=brand)
    return pdir, opts


def edit(pdir, fn):
    path = pdir / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------- không cần ffmpeg
def test_outro_clip_per_fps(tmp_path):
    brand = tmp_path
    (brand / "outro").mkdir()
    for name in (hbt_render.OUTRO_FILE, hbt_render.OUTRO_FILE_60):
        (brand / "outro" / name).write_bytes(b"x")
    assert postv_outro_clip(50, brand).name == "outro_4s_50fps.mp4"
    assert postv_outro_clip(60, brand).name == "outro_4s_60fps.mp4"
    assert postv_outro_clip(30, brand).name == "outro_4s_60fps.mp4"  # khác outro_clip_for
    assert hbt_render.outro_clip_for(30, brand).name == "outro_4s_50fps.mp4"


def test_postv_version_is_a_hash_that_follows_the_postv_code():
    assert len(R.POSTV_VERSION) == 12 and R.POSTV_VERSION != hbt_render.PIPELINE_VERSION


def test_bg_key_ignores_postv_version(tmp_path, monkeypatch):
    from hbt.postv import bgbuild

    f = tmp_path / "a.mp4"
    f.write_bytes(b"x")
    piece = bgbuild.Piece("a", f, 1.0, 7.5)
    base = bgbuild.bg_key([piece], 1080, 1920, 60, "veryfast", 12)
    monkeypatch.setattr(R, "POSTV_VERSION", "doi-ma-the-hoac-phu-de")
    assert bgbuild.bg_key([piece], 1080, 1920, 60, "veryfast", 12) == base


def test_voiced_tokens_skip_empty_segments():
    from hbt.postv.models import PostvProject

    p = PostvProject.model_validate(
        {
            "slug": "x", "title": "x",
            "segments": [
                {"role": "hook", "voice": "Một hai"},
                {"role": "post", "voice": "  "},
                {"role": "commentary", "voice": "Ba bốn năm"},
            ],
        }
    )  # fmt: skip
    tokens, scene_of, n = R.voiced_tokens(p)
    assert (len(tokens), scene_of, n) == (5, [0, 0, 1, 1, 1], 2)


@needs_ffmpeg
def test_missing_pieces_are_reported_before_any_work(tmp_path):
    pdir, opts = make_postv(tmp_path)
    edit(pdir, lambda d: d["voice"].update(file=None))
    with pytest.raises(RenderError, match="Chưa có file giọng"):
        render_postv(pdir, opts)
    edit(pdir, lambda d: d["voice"].update(file="voice.wav"))
    edit(pdir, lambda d: d.update(background={"clip_ids": ["khong-co"]}))
    with pytest.raises(RenderError, match="khong-co"):
        render_postv(pdir, opts)


@needs_ffmpeg
def test_empty_background_library_is_an_error(tmp_path):
    pdir, opts = make_postv(tmp_path)
    (opts.library_dir / "backgrounds" / "index.json").write_text("[]", encoding="utf-8")
    with pytest.raises(RenderError, match="Chưa có clip nền"):
        render_postv(pdir, opts)


@needs_ffmpeg
def test_invalid_options_are_rejected(tmp_path):
    pdir, opts = make_postv(tmp_path)
    opts.preview_seconds = 5
    opts.preview = False
    with pytest.raises(RenderError, match="preview_seconds"):
        render_postv(pdir, opts)
    opts.preview, opts.fps = False, 45
    with pytest.raises(RenderError, match="fps"):
        render_postv(pdir, opts)


# ---------------------------------------------------------------- dựng thật (ngắn)
def frames_of(video, w, h):
    import subprocess

    from hbt.pipeline.ffutil import ffmpeg_exe

    raw = subprocess.run(
        [ffmpeg_exe(), "-v", "error", "-i", str(video), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w, 3)


@needs_ffmpeg
@pytest.mark.slow
def test_preview_render_end_to_end(tmp_path):
    pdir, opts = make_postv(tmp_path)
    steps = []
    res = render_postv(pdir, opts, progress=lambda p, s, m: steps.append((p, s)))
    info = probe(res.video)
    vs = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (vs["width"], vs["height"], vs["r_frame_rate"]) == (540, 960, "30/1")
    assert any(s["codec_type"] == "audio" for s in info["streams"])
    assert res.duration == pytest.approx(body_len(4), abs=0.1)
    assert res.aligner == "silence" and (res.width, res.height, res.fps) == (540, 960, 30)
    assert res.srt.read_text(encoding="utf-8").count(" --> ") >= 4
    publish = res.publish.read_text(encoding="utf-8")
    assert "Nguồn: https://example.test/bai" in publish and "[Ghi công]" in publish
    assert "Nền: Parkour 01" in publish
    meta = json.loads((res.job_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["kind"] == "postv" and meta["background_ids"] == ["parkour-01"]
    percents = [p for p, _ in steps]
    assert percents == sorted(percents) and percents[0] == 0 and percents[-1] == 100
    assert {s for _, s in steps} >= {"Kiểm tra", "Căn chữ", "Nền", "Thẻ", "Ghép cuối", "Xong"}
    frames = frames_of(res.video, 540, 960)
    first_card = frames[int(1.0 * 30)]  # thẻ tiêu đề đã hiện: có điểm ảnh gần trắng
    assert (first_card > 240).all(axis=2).sum() > 3000


@needs_ffmpeg
@pytest.mark.slow
def test_full_render_with_outro_cover_and_cache(tmp_path):
    pdir, opts = make_postv(tmp_path, thumbnail=True, outro=True)
    opts.preview, opts.fps = False, 30
    res = render_postv(pdir, opts)
    assert (res.width, res.height, res.fps) == (1080, 1920, 30)
    assert res.duration == pytest.approx(body_len(4) + 4.0 - 0.5, abs=0.1)
    assert res.cover is not None and res.cover.is_file() and res.youtube_cover.is_file()
    assert res.lufs is not None
    # dựng lại: nền và mốc chữ dùng bản đã có
    again = render_postv(pdir, opts)
    log = again.log.read_text(encoding="utf-8")
    assert "Nền: dùng bản đã có" in log and "Mốc thời gian chữ: dùng bản đã có" in log
    assert media_duration(again.video) == pytest.approx(res.duration, abs=0.05)


@needs_ffmpeg
@pytest.mark.slow
def test_censor_mutes_voice_and_blurs_caption(tmp_path):
    lines = [*LINES[:3], "Thằng đó đéo biết gì cả."]
    pdir, opts = make_postv(tmp_path, lines=lines)
    words = SensitiveWords.model_validate(
        {"categories": [{"id": "tuc", "label": "Tục", "level": "block", "words": ["đéo"]}]}
    )
    res = render_postv(pdir, opts, censor_words=words)
    assert "đéo" not in res.srt.read_text(encoding="utf-8")
    assert "***" in res.srt.read_text(encoding="utf-8")
    assert "Che 1 khoảng" in res.log.read_text(encoding="utf-8")
    assert (pdir / "build" / "voice_censored.wav").is_file()
    edit(pdir, lambda d: d["settings"].update(censor={"enabled": False}))
    res2 = render_postv(pdir, opts, censor_words=words)
    assert "đéo" in res2.srt.read_text(encoding="utf-8")
    assert "Che 1 khoảng" not in res2.log.read_text(encoding="utf-8")


@needs_ffmpeg
@pytest.mark.slow
def test_cancel_leaves_no_video(tmp_path):
    pdir, opts = make_postv(tmp_path)
    token = CancelToken()

    def progress(pct, step, msg):
        if step == "Ghép cuối":
            token.cancel()

    with pytest.raises(RenderCancelled):
        render_postv(pdir, opts, progress=progress, cancel_token=token)
    renders = list((pdir / "renders").glob("*"))
    assert not any((d / "video.mp4").exists() or (d / "video.part.mp4").exists() for d in renders)


def test_compose_postv_caps_threads_crf_and_muxing_queue(tmp_path, monkeypatch):
    captured: list[list[str]] = []

    def fake_run(cmd, total, on_frac, partial):
        captured.append([str(a) for a in cmd])
        partial.write_bytes(b"mp4")

    monkeypatch.setattr(R, "_run_with_progress", fake_run)
    bg = tmp_path / "bg.mp4"
    cap = tmp_path / "cap.ffconcat"
    aud = tmp_path / "audio.wav"
    out = tmp_path / "out.mp4"
    bg.write_bytes(b"bg")
    cap.write_text("ffconcat version 1.0\n", encoding="utf-8")
    aud.write_bytes(b"aud")

    R.compose_postv(
        bg=bg,
        caption_concat=cap,
        caption_y=1500,
        cards=[],
        tpl={"card": {"x": 72, "top": 282, "w": 936}},
        fps=60,
        width=1080,
        height=1920,
        frames=300,
        outro_clip=None,
        audio_wav=aud,
        out_seconds=5.0,
        preset=R.POSTV_FINAL_PRESET,
        crf=R.POSTV_FINAL_CRF,
        audio_bitrate="192k",
        out=out,
        on_frac=lambda _f: None,
    )

    assert len(captured) == 1
    cmd = captured[0]
    assert R.POSTV_FINAL_PRESET == "veryfast"
    assert R.POSTV_FINAL_CRF == 22
    for flag, val in (
        ("-threads", str(R.POSTV_FFMPEG_THREADS)),
        ("-filter_threads", str(R.POSTV_FFMPEG_THREADS)),
        ("-filter_complex_threads", "1"),
        ("-max_muxing_queue_size", str(R.POSTV_MAX_MUXING_QUEUE)),
        ("-preset", "veryfast"),
        ("-crf", "22"),
    ):
        idx = cmd.index(flag)
        assert cmd[idx + 1] == val


def test_resolve_meme_file_and_pad_voice_for_manual_memes(tmp_path):
    import wave

    from hbt.postv.memes import resolve_meme_file
    from hbt.postv.timeline import pad_voice_wav_for_memes

    lib = tmp_path / "lib"
    memes_dir = lib / "memes"
    memes_dir.mkdir(parents=True)
    m_path = memes_dir / "cat-shock.mp4"
    m_path.write_bytes(b"mp4")
    (memes_dir / "index.json").write_text(
        json.dumps([{"id": "custom_cat_id", "title": "Cat Shock", "file": "cat-shock.mp4"}]),
        encoding="utf-8",
    )

    # Gán thủ công bằng id, stem hoặc tên file đều phải tìm ra đúng file
    assert resolve_meme_file(lib, "custom_cat_id") == m_path
    assert resolve_meme_file(lib, "cat-shock") == m_path
    assert resolve_meme_file(lib, "cat-shock.mp4") == m_path

    # Giả lập voice.wav sinh trước khi gắn meme (khoảng nghỉ giữa đoạn chỉ 0.25s)
    src_wav = tmp_path / "voice.wav"
    write_wav(src_wav, [("tone", 1.0), ("gap", 0.25), ("tone", 1.0)])
    times = [(0.0, 1.0), (1.25, 2.25)]
    scene_of = [0, 1]
    padded_wav = tmp_path / "padded.wav"
    out_wav, new_times, padded = pad_voice_wav_for_memes(
        src_wav, padded_wav, times, scene_of, 2, {0: 3.0}
    )
    assert padded is True and out_wav == padded_wav
    # Khoảng trống sau đoạn 0 giờ phải >= 3.0 + 0.3 = 3.3s
    assert new_times[1][0] - new_times[0][1] >= 3.3 - 0.02
    with wave.open(str(out_wav), "rb") as wf:
        dur = wf.getnframes() / wf.getframerate()
    assert dur >= 5.2


def test_compose_postv_enforces_encode_clamp_48khz_and_static_vs_video_memes(tmp_path, monkeypatch):
    import subprocess

    from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, WINDOWS_LOW_PRIO_FLAGS

    captured: list[list[str]] = []

    def fake_run(cmd, total, on_frac, partial):
        captured.append([str(a) for a in cmd])
        partial.write_bytes(b"mp4")

    bg = tmp_path / "bg.mp4"
    cap = tmp_path / "cap.ffconcat"
    aud = tmp_path / "audio.wav"
    m_vid = tmp_path / "cat.mp4"
    m_img = tmp_path / "shock.png"
    out = tmp_path / "out.mp4"
    for f in (bg, aud, m_vid):
        f.write_bytes(b"x")
    cap.write_text("ffconcat version 1.0\n", encoding="utf-8")
    Image.new("RGBA", (200, 200), (255, 0, 0, 255)).save(m_img)

    with monkeypatch.context() as mp:
        mp.setattr(R, "_run_with_progress", fake_run)
        R.compose_postv(
            bg=bg,
            caption_concat=cap,
            caption_y=1500,
            cards=[],
            tpl={"card": {"x": 72, "top": 282, "w": 936}},
            fps=60,
            width=1080,
            height=1920,
            frames=300,
            outro_clip=None,
            audio_wav=aud,
            out_seconds=5.0,
            preset="veryfast",
            crf=22,
            audio_bitrate="192k",
            out=out,
            on_frac=lambda _f: None,
            memes=[
                (m_vid, 1.0, 2.5, "center", 0.0, False),
                (m_img, 4.0, 2.0, "bottom_right", 0.0, True),
            ],
        )

    cmd = captured[0]
    for tok in FFMPEG_RESOURCE_CLAMP:
        assert tok in cmd
    x264_params = cmd[cmd.index("-x264-params") + 1]
    assert x264_params.startswith("threads=2:lookahead_threads=1")
    assert "sync-lookahead=0" in x264_params
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert cmd[cmd.index("-ar") + 1] == "48000"
    assert cmd[cmd.index("-ac") + 1] == "2"

    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "colorkey=0x00FF00:0.35:0.15" in fc
    assert (
        "[2:v]fps=60,setsar=1,scale=720:900:force_original_aspect_ratio=decrease:flags=bilinear,format=rgba,colorkey=0x00FF00:0.35:0.15"
        in fc
    )
    assert (
        "[3:v]fps=60,setsar=1,scale=420:520:force_original_aspect_ratio=decrease:flags=bilinear,format=rgba,setpts=PTS-STARTPTS+4.0000/TB[m1]"
        in fc
    )
    # Meme ảnh tĩnh dùng -loop 1, không colorkey
    img_idx = cmd.index(str(m_img))
    assert cmd[img_idx - 5 : img_idx] == ["-loop", "1", "-t", "2.00", "-i"]

    popen_kwargs: list[dict] = []

    class FakeProc:
        stdout = iter([])
        returncode = 0

        def wait(self):
            return 0

        def poll(self):
            return 0

        def kill(self):
            pass

    def fake_popen(popen_cmd, **kwargs):
        popen_kwargs.append(kwargs)
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    R._run_with_progress(["ffmpeg"], 1.0, lambda _f: None, tmp_path / "p.part.mp4")
    assert popen_kwargs[0]["creationflags"] == WINDOWS_LOW_PRIO_FLAGS


def test_resolve_segment_memes_reads_voice_field_and_supports_video_and_static_images(tmp_path):
    from hbt.postv.models import PostvProject

    lib = tmp_path / "lib"
    memes_dir = lib / "memes"
    memes_dir.mkdir(parents=True)
    vid_meme = memes_dir / "cat-shock.mp4"
    vid_meme.write_bytes(b"mp4")
    img_meme = memes_dir / "facepalm.png"
    Image.new("RGBA", (128, 128), (10, 20, 30, 255)).save(img_meme)
    (memes_dir / "index.json").write_text(
        json.dumps(
            [
                {"id": "cat-shock", "title": "Cat Shock", "file": "cat-shock.mp4", "duration": 2.8},
            ]
        ),
        encoding="utf-8",
    )

    proj = PostvProject.model_validate(
        {
            "slug": "meme-voice",
            "title": "Meme Voice",
            "post": {"handle": "tac_gia", "text": "Bài viết mẫu."},
            "comments": [{"id": "c1", "handle": "nguoi_xem", "text": "Bình luận 1"}],
            "segments": [
                {"role": "hook", "voice": "Mở đầu cực sốc."},
                {
                    "role": "post",
                    "voice": "Nội dung bài viết.",
                    "meme_id": "cat-shock",
                    "meme_pos": "center",
                },
                {
                    "role": "comment",
                    "ref": "c1",
                    "voice": "Bình luận đầu tiên.",
                    "meme_id": "facepalm",
                    "meme_pos": "bottom_right",
                },
                {"role": "commentary", "voice": "Kết thúc."},
            ],
        }
    )
    segs = R.voiced_segments(proj)
    resolved, durations = R._resolve_segment_memes(segs, proj, lib)
    assert set(resolved.keys()) == {1, 2}
    assert resolved[1][0] == vid_meme and resolved[1][3] == "center"
    assert durations[1] == pytest.approx(2.8, abs=0.01)
    assert resolved[2][0] == img_meme and resolved[2][3] == "bottom_right"
    assert resolved[2][2] == 0.0 and resolved[2][4] is True


def test_compose_postv_converts_webp_and_never_uses_loop_1_on_webp_gif_apng(tmp_path, monkeypatch):
    """Kiểm chứng `.webp` tĩnh → `.png` (`-loop 1`), `.webp` động → `.apng` (`-ignore_loop 0`),
    `.gif` dùng `-ignore_loop 0`, và KHÔNG BAO GIỜ ghép `-loop 1` với `.webp`/`.gif`/`.apng`."""
    captured: list[list[str]] = []

    def fake_run(cmd, total, on_frac, partial):
        captured.append([str(a) for a in cmd])
        partial.write_bytes(b"mp4")

    monkeypatch.setattr(R, "_run_with_progress", fake_run)

    bg = tmp_path / "bg.mp4"
    cap = tmp_path / "cap.ffconcat"
    aud = tmp_path / "audio.wav"
    out = tmp_path / "out.mp4"
    bg.write_bytes(b"bg")
    cap.write_text("ffconcat version 1.0\n", encoding="utf-8")
    aud.write_bytes(b"aud")

    static_webp = tmp_path / "static_sticker.webp"
    Image.new("RGBA", (64, 64), (200, 40, 40, 255)).save(static_webp, format="WEBP")

    anim_webp = tmp_path / "giphy_anim.webp"
    f1 = Image.new("RGBA", (64, 64), (20, 200, 40, 255))
    f2 = Image.new("RGBA", (64, 64), (40, 40, 220, 255))
    f1.save(anim_webp, format="WEBP", save_all=True, append_images=[f2], duration=80, loop=0)
    f1.close()
    f2.close()

    gif_meme = tmp_path / "dance.gif"
    g1 = Image.new("RGBA", (64, 64), (255, 220, 0, 255))
    g2 = Image.new("RGBA", (64, 64), (0, 220, 255, 255))
    g1.save(gif_meme, format="GIF", save_all=True, append_images=[g2], duration=80, loop=0)
    g1.close()
    g2.close()

    R.compose_postv(
        bg=bg,
        caption_concat=cap,
        caption_y=1500,
        cards=[],
        tpl={"card": {"x": 72, "top": 282, "w": 936}},
        fps=60,
        width=1080,
        height=1920,
        frames=360,
        outro_clip=None,
        audio_wav=aud,
        out_seconds=6.0,
        preset=R.POSTV_FINAL_PRESET,
        crf=R.POSTV_FINAL_CRF,
        audio_bitrate="192k",
        out=out,
        on_frac=lambda _f: None,
        memes=[
            (static_webp, 0.5, 1.5, "bottom_right", 0.0, True),
            (anim_webp, 2.2, 1.5, "bottom_center", 0.0, True),
            (gif_meme, 4.0, 1.5, "center", 0.0, True),
        ],
    )

    assert len(captured) == 1
    cmd = captured[0]

    # Tuyệt đối không có file .webp gốc nào đi thẳng vào lệnh ffmpeg
    assert not any(arg.lower().endswith(".webp") for arg in cmd)

    # Kiểm tra từng cặp `-i <path>`: không bao giờ đi kèm `-loop 1` với `.webp`/`.gif`/`.apng`
    input_specs: list[tuple[list[str], str]] = []
    for i, tok in enumerate(cmd):
        if tok == "-i" and i + 1 < len(cmd):
            prev_flags = cmd[max(0, i - 6) : i]
            input_specs.append((prev_flags, cmd[i + 1]))

    found_png = found_apng = found_gif = False
    for flags, path_str in input_specs:
        low = path_str.lower()
        if low.endswith((".webp", ".gif", ".apng")):
            assert "-loop" not in flags, f"Không được dùng -loop cho {path_str}: {flags}"
        if "static_sticker" in low and low.endswith(".png"):
            found_png = True
            assert "-loop" in flags and flags[flags.index("-loop") + 1] == "1"
        elif "giphy_anim" in low and low.endswith(".apng"):
            found_apng = True
            assert "-ignore_loop" in flags and flags[flags.index("-ignore_loop") + 1] == "0"
        elif low.endswith("dance.gif"):
            found_gif = True
            assert "-ignore_loop" in flags and flags[flags.index("-ignore_loop") + 1] == "0"

    assert found_png and found_apng and found_gif
    # Thư mục tạm postv_media_conv_* phải được dọn sạch hoàn toàn sau khi xong
    assert list(tmp_path.glob("postv_media_conv_*")) == []
