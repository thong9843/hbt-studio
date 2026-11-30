"""Kiểm chứng hồi quy thật 60fps + đo tài nguyên CPU/RAM cho Chatting (INV-15).

Cách dùng:
  backend\\.venv\\Scripts\\python scripts/verify_chatting_smoke.py --render-samples
  backend\\.venv\\Scripts\\python scripts/verify_chatting_smoke.py \\
    --messenger-video <path.mp4> --instagram-video <path.mp4>
"""

from __future__ import annotations

import argparse
import gc
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageStat

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for p in (BACKEND_DIR, SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from benchmark_render_resources import ResourceMonitor
from hbt.chatting.draw import CANVAS_HEIGHT, CANVAS_WIDTH, ChatFrameRenderer
from hbt.chatting.models import Character, ChatDoc, Message
from hbt.chatting.render import (
    cubic_ease_out,
    render_chat_video,
    spring_scale_curve,
    step_critically_damped_spring,
)
from hbt.chatting.themes import get_theme
from hbt.config import BRAND_DIR, load_settings
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.postv.voice import FileVoice, VoiceStatus


class CachedOrSilentVoice(FileVoice):
    """Dùng WAV VieNeu đã cache sẵn; fallback tạo silence đúng độ dài ước lượng nếu thiếu."""

    def status(self) -> VoiceStatus:
        return VoiceStatus(installed=False, weights=False, note="cached_only")


def _ffprobe_video(mp4_path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,pix_fmt,sample_rate",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(mp4_path),
    ]
    pr = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(pr.stdout)
    streams = data.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), {})
    dur = float((data.get("format") or {}).get("duration") or 0.0)

    def _parse_rate(raw: str | None) -> float:
        if not raw or "/" not in raw:
            return float(raw or 0.0)
        num, den = raw.split("/", 1)
        return float(num) / max(1.0, float(den))

    fps = _parse_rate(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate"))
    return {
        "duration": round(dur, 3),
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "fps": round(fps, 3),
        "pix_fmt": v_stream.get("pix_fmt"),
        "sample_rate": int(a_stream.get("sample_rate") or 0),
    }


def _extract_frame(mp4_path: Path, timestamp_s: float, out_png: Path) -> Image.Image:
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-ss",
        f"{max(0.0, timestamp_s):.3f}",
        "-i",
        str(mp4_path),
        "-frames:v",
        "1",
        str(out_png),
    ]
    subprocess.run(cmd, check=True)
    with Image.open(out_png) as im:
        return im.convert("RGB")


def _mean_abs_diff(
    img_a: Image.Image, img_b: Image.Image, box: tuple[int, int, int, int]
) -> float:
    ca = img_a.crop(box)
    cb = img_b.crop(box)
    diff = ImageChops.difference(ca, cb)
    stat = ImageStat.Stat(diff)
    ca.close()
    cb.close()
    diff.close()
    return sum(stat.mean) / float(len(stat.mean))


def verify_rendered_mp4(mp4_path: Path, label: str) -> dict[str, Any]:
    """Đo thật ffprobe + kiểm pixel MP4 (0 revert trang 1, +1.2s đệm cuối, chuẩn yuv420p/48kHz)."""
    if not mp4_path.is_file():
        raise FileNotFoundError(f"Không tìm thấy video {label}: {mp4_path}")

    info = _ffprobe_video(mp4_path)
    errors: list[str] = []
    if abs(info["fps"] - 60.0) > 0.05:
        errors.append(f"{label}: fps={info['fps']} != 60.0")
    if info["pix_fmt"] != "yuv420p":
        errors.append(f"{label}: pix_fmt={info['pix_fmt']} != yuv420p")
    if info["sample_rate"] != 48000:
        errors.append(f"{label}: sample_rate={info['sample_rate']} != 48000")
    if info["duration"] < 45.0:
        errors.append(f"{label}: duration={info['duration']}s < 45.0s")

    dur = info["duration"]
    # Vùng viewport bên trong khung chat 936px (x=72..1008, y=280..1348)
    viewport_box = (110, 300, 970, 1320)
    # Vùng toàn bộ khung chat (kiểm tra giữ tĩnh +1.2s cuối)
    card_box = (80, 170, 1000, 1430)

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        early_ref = _extract_frame(mp4_path, min(4.2, dur * 0.1), tdir / "early.png")
        sample_ts = [t for t in range(18, int(dur) - 2, 4)]
        min_diff_vs_early = 999.0
        reverted_ts: list[float] = []
        for idx, ts in enumerate(sample_ts):
            fr = _extract_frame(mp4_path, float(ts), tdir / f"s_{idx}.png")
            d = _mean_abs_diff(early_ref, fr, viewport_box)
            fr.close()
            min_diff_vs_early = min(min_diff_vs_early, d)
            if d < 2.5:
                reverted_ts.append(float(ts))
        early_ref.close()

        tail_a = _extract_frame(mp4_path, max(0.0, dur - 1.12), tdir / "tail_a.png")
        tail_b = _extract_frame(mp4_path, max(0.0, dur - 0.12), tdir / "tail_b.png")
        end_hold_diff = _mean_abs_diff(tail_a, tail_b, card_box)
        tail_a.close()
        tail_b.close()

    if reverted_ts:
        errors.append(
            f"{label}: phát hiện khung chớp ngược trang 1 tại t={reverted_ts}"
        )
    if end_hold_diff > 2.0:
        errors.append(
            f"{label}: đệm cuối +1.2s chưa tĩnh (diff={end_hold_diff:.2f} > 2.0)"
        )

    return {
        **info,
        "min_diff_vs_page1": round(min_diff_vs_early, 2),
        "reverted_frames": len(reverted_ts),
        "end_hold_card_diff": round(end_hold_diff, 3),
        "errors": errors,
    }


def verify_renderer_invariants_and_build_strip(out_png: Path) -> dict[str, Any]:
    """Kiểm tra 0% box-shadow + Bubble Cache + xuất chatting_scroll_check.png (2x6)."""
    chars = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh Drama", side="left"),
    ]
    base_msgs = [
        Message(
            from_="a", text="Alo bà ơi, nay tôi thấy crush ông đi ăn với ai lạ lắm!"
        ),
        Message(
            from_="me", text="Ủa thật hả? Bà chụp lén được không hay nhìn nhầm rồi?"
        ),
        Message(
            from_="a", text="Không nhầm đâu, ngồi ngay bàn góc quán trà sữa đầu ngõ."
        ),
        Message(from_="me", text="Khoan đã, áo khoác màu đen mũ lưỡi trai đúng không?"),
        Message(from_="a", text="Chuẩn luôn! Còn gọi hai ly trà đào size lớn nữa cơ."),
        Message(
            from_="me",
            text="Thôi chết rồi, đó là... anh họ tui mới từ quê lên đó bà nội!",
        ),
        Message(
            from_="a", text="Ủa thiệt luôn hả? Làm tui hết hồn tưởng có biến căng chứ!"
        ),
        Message(
            from_="me",
            text="Lần sau soi kỹ trước khi báo động đỏ giùm cái nha trời ơi 😂",
        ),
        Message(
            from_="a",
            text="Rồi rồi xin lỗi được chưa, mai tui bao trà sữa chuộc lỗi liền!",
        ),
    ]
    # Tin mới thứ 10 vượt trần viewport -> kích hoạt cả pop-in 0.78->1.0 lẫn cuộn đẩy mượt
    new_msg = Message(
        from_="me",
        text="Nhớ đó nha, không bùng kèo đâu, đúng 2 giờ chiều mai có mặt trước cổng!",
    )
    all_msgs = [*base_msgs, new_msg]

    scales = spring_scale_curve(16)
    pick_indices = [0, 2, 5, 8, 11, 15]
    strip_results: dict[str, Any] = {}

    tile_w, tile_h = 300, 410
    label_h = 32
    pad_x, pad_y = 18, 22
    header_h = 46
    cols = 6
    rows = 2
    sheet_w = pad_x + cols * (tile_w + pad_x)
    sheet_h = pad_y + rows * (header_h + tile_h + label_h + pad_y)
    sheet = Image.new("RGBA", (sheet_w, sheet_h), (18, 20, 28, 255))
    sdraw = ImageDraw.Draw(sheet)

    for row_idx, (plat, title_label) in enumerate(
        (
            ("messenger", "Messenger iOS (Flat + Scroll + Scale 0.78->1.0)"),
            (
                "instagram",
                "Instagram DM iOS (Gradient + Border + Scroll + Scale 0.78->1.0)",
            ),
        )
    ):
        theme = get_theme(plat)
        renderer = ChatFrameRenderer(theme, chars)
        try:
            prev_h = renderer.compute_card_height(base_msgs)
            target_h = max(prev_h, renderer.compute_card_height(all_msgs))
            prev_scroll = renderer.compute_target_scroll_y(
                base_msgs, card_height=prev_h
            )
            target_scroll = max(
                prev_scroll,
                renderer.compute_target_scroll_y(all_msgs, card_height=target_h),
            )
            assert target_scroll > prev_scroll, (
                f"{plat}: scroll không tăng khi vượt viewport"
            )

            # Chạy đủ 16 sub-frames 60fps để thu cache stats thật + chọn 6 khung đại diện
            cur_scroll = prev_scroll
            scroll_vel = 0.0
            dt = 0.26 / float(len(scales))
            row_frames: dict[int, tuple[Image.Image, float, float]] = {}

            for k, sc in enumerate(scales):
                p = (k + 1) / float(len(scales))
                op = 0.35 + 0.65 * cubic_ease_out(min(1.0, p / 0.35))
                cur_scroll, scroll_vel = step_critically_damped_spring(
                    cur_scroll, scroll_vel, target_scroll, dt
                )
                frame = renderer.render_chat_view(
                    visible_messages=all_msgs,
                    scale_last_msg=sc,
                    last_msg_opacity=op,
                    scroll_offset_override=cur_scroll,
                    frame_height_override=target_h,
                )
                # Kiểm tra 0% box-shadow ở rìa ngoài card
                fx = (CANVAS_WIDTH - theme.frame_width) // 2
                alpha = frame.getchannel("A")
                assert alpha.getpixel((fx - 6, theme.top_y + target_h // 2)) == 0
                assert (
                    alpha.getpixel(
                        (fx + theme.frame_width + 6, theme.top_y + target_h // 2)
                    )
                    == 0
                )
                assert (
                    alpha.getpixel(
                        (fx + theme.frame_width // 2, theme.top_y + target_h + 6)
                    )
                    == 0
                )

                if k in pick_indices:
                    row_frames[k] = (frame, sc, cur_scroll)
                else:
                    frame.close()

            stats = renderer.cache_stats()
            assert stats["hit_rate"] >= 0.85, f"{plat}: hit_rate={stats['hit_rate']}"
            strip_results[plat] = {
                "prev_scroll_y": round(prev_scroll, 1),
                "target_scroll_y": round(target_scroll, 1),
                "cache": stats,
            }

            row_y = pad_y + row_idx * (header_h + tile_h + label_h + pad_y)
            sdraw.text(
                (pad_x, row_y + 10),
                title_label,
                fill=(240, 244, 250, 255),
                font=renderer.font_input,
            )

            crop_box = (
                (CANVAS_WIDTH - theme.frame_width) // 2 - 20,
                theme.top_y - 16,
                (CANVAS_WIDTH + theme.frame_width) // 2 + 20,
                theme.top_y + target_h + 16,
            )
            for col_i, k in enumerate(pick_indices):
                fr, sc, sy = row_frames[k]
                cropped = fr.crop(crop_box)
                # Đặt lên nền tối để kiểm rõ khung phẳng 0 shadow
                bg_tile = Image.new("RGBA", cropped.size, (28, 32, 44, 255))
                bg_tile.alpha_composite(cropped)
                scaled = bg_tile.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                tx = pad_x + col_i * (tile_w + pad_x)
                ty = row_y + header_h
                sheet.alpha_composite(scaled, (tx, ty))
                sdraw.text(
                    (tx + 8, ty + tile_h + 6),
                    f"f{k + 1:02d} sc={sc:.2f} y={sy:.0f}",
                    fill=(255, 220, 120, 255),
                    font=renderer.font_seen,
                )
                scaled.close()
                bg_tile.close()
                cropped.close()
                fr.close()
        finally:
            renderer.close()

    out_png.parent.mkdir(parents=True, exist_ok=True)
    sheet.convert("RGB").save(out_png, format="PNG")
    sheet.close()
    return strip_results


def _render_with_monitor(slug: str, out_dir: Path) -> tuple[Path, dict[str, Any]]:
    settings = load_settings()
    proj_dir = settings.workspace_dir / "chatting" / slug
    doc = ChatDoc.model_validate_json(
        (proj_dir / "chat.json").read_text(encoding="utf-8")
    )
    mon = ResourceMonitor(proj_dir / "build")
    mon.start()
    try:
        out_mp4 = render_chat_video(
            workspace_dir=settings.workspace_dir,
            slug=slug,
            doc=doc,
            voice_provider=CachedOrSilentVoice(),
            library_dir=settings.library_dir,
            brand_dir=BRAND_DIR,
            preview=False,
            progress=mon.record_phase,
        )
    finally:
        perf = mon.stop()
    return out_mp4, perf


def _build_media_bubble_check_assets(proj_dir: Path) -> tuple[Path, Path]:
    """Tạo ảnh tĩnh bo góc và clip MP4 chuyển động thật trong `proj_dir/media/`."""
    media_dir = proj_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    static_img = media_dir / "sample_photo.png"
    img = Image.new("RGB", (960, 540), (28, 78, 216))
    dr = ImageDraw.Draw(img)
    dr.rectangle((40, 40, 920, 500), fill=(37, 99, 235), outline=(255, 255, 255), width=8)
    dr.ellipse((360, 150, 600, 390), fill=(250, 204, 21))
    img.save(static_img, format="PNG")
    img.close()

    vid_clip = media_dir / "sample_clip.mp4"
    # Tạo clip 2.8s @ 30fps (84 frames) bằng Pillow để đảm bảo chuyển động thật giữa mọi khung
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        n_frames = 84
        for idx in range(n_frames):
            fr = Image.new("RGB", (520, 300), (22, 32, 52))
            fdr = ImageDraw.Draw(fr)
            bx = 24 + int((idx / float(n_frames - 1)) * 360)
            fdr.rounded_rectangle([(bx, 55), (bx + 110, 215)], radius=18, fill=(34, 197, 94))
            fdr.rectangle([(24, 248), (496, 266)], fill=(51, 65, 85))
            fdr.rectangle([(24, 248), (24 + int((idx / float(n_frames - 1)) * 472), 266)], fill=(250, 204, 21))
            fr.save(tdir / f"f_{idx:03d}.png", format="PNG")
            fr.close()

        subprocess.run(
            [
                ffmpeg_exe(),
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-framerate",
                "30",
                "-i",
                str(tdir / "f_%03d.png"),
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(vid_clip),
            ],
            check=True,
        )
    return static_img, vid_clip


def run_media_bubble_gate(out_dir: Path, rss_limit: float, cpu_limit: float) -> dict[str, Any]:
    """Dựng 1 video Chatting 60fps thật có bong bóng ảnh + video đang phát mượt & xuất strip."""
    from hbt.chatting.timeline import build_timeline
    from hbt.chatting.voice import synthesize_chat_voices

    settings = load_settings()
    ws_tmp = out_dir / "_media_gate_ws"
    slug = "media-bubble-gate"
    proj_dir = ws_tmp / "chatting" / slug
    proj_dir.mkdir(parents=True, exist_ok=True)
    _build_media_bubble_check_assets(proj_dir)

    chars = [
        Character(id="me", name="Tôi", side="right"),
        Character(id="a", name="Linh", side="left"),
    ]
    msgs = [
        Message(from_="a", text="Alo bà ơi xem cái ảnh tui vừa chụp ngoài quán trà sữa nè!"),
        Message(from_="me", text="Đâu gửi qua xem thử coi sao mà khen dữ vậy trời?"),
        Message(
            from_="a",
            text="Đây nè nhìn màu nắng chiều xịn cực kỳ luôn á.",
            media_type="image",
            media_path="media/sample_photo.png",
        ),
        Message(from_="me", text="Ờ công nhận đẹp thật, mà nãy quay được clip chưa?"),
        Message(
            from_="a",
            text="Có luôn clip quay trực tiếp ngay tại bàn nè bà coi đi!",
            media_type="video",
            media_path="media/sample_clip.mp4",
        ),
        Message(from_="me", text="Trời đất ơi nhìn mượt dữ vậy luôn hả!"),
        Message(from_="a", text="Tất nhiên rồi tui canh góc mãi mới quay được đoạn này đó."),
        Message(from_="me", text="Chiều mai rủ thêm cả nhóm ra đúng góc đó quay tiếp đi."),
        Message(from_="a", text="Ok chốt kèo luôn nha, đúng năm giờ chiều có mặt trước cổng."),
        Message(from_="me", text="Nhớ sạc đầy pin điện thoại đừng để hết pin giữa chừng nữa nha."),
        Message(from_="a", text="Yên tâm đi tui mang luôn hai cục sạc dự phòng theo rồi nè!"),
        Message(from_="me", text="Ok bạn tui, mai gặp ở quán đầu ngõ nhé!"),
    ]
    doc = ChatDoc(
        title="Media Bubble 60fps Check",
        platform="messenger",
        characters=chars,
        messages=msgs,
    )
    (proj_dir / "chat.json").write_text(doc.model_dump_json(indent=2), encoding="utf-8")

    # Tính mốc thời gian để đo frame_diff ngay bên trong vùng bong bóng video
    voice_durs = synthesize_chat_voices(ws_tmp, slug, doc, CachedOrSilentVoice())
    tl = build_timeline(doc, voice_durs, library_dir=settings.library_dir)
    # Tìm state khi tin nhắn #4 (clip video) bắt đầu pop-in, đứng giữ phát và khi cuộn lên
    pop_vid_state = next(
        (s for s in tl.states if s.visible_count == 5 and not s.show_typing and s.scale_last_msg < 1.0),
        tl.states[3],
    )
    vid_state = next(
        (s for s in tl.states if s.visible_count == 5 and not s.show_typing and s.scale_last_msg >= 1.0),
        tl.states[4],
    )
    scroll_state = next(
        (s for s in tl.states if s.visible_count == 7 and not s.show_typing and s.scale_last_msg >= 1.0),
        tl.states[-2],
    )

    renderer = ChatFrameRenderer(get_theme("messenger"), chars, project_dir=proj_dir)
    try:
        vis_msgs = doc.messages[: vid_state.visible_count]
        ch = renderer.compute_card_height(vis_msgs)
        sy = renderer.compute_target_scroll_y(vis_msgs, card_height=ch)
        vid_rects = renderer.compute_video_media_rects(vis_msgs, sy, card_height=ch)
        assert vid_rects, "Không tìm thấy khung bong bóng video để kiểm tra pixel diff"
        _, _, vx, vy, vw, vh = vid_rects[0]
        video_box = (vx + 12, vy + 12, vx + vw - 12, vy + vh - 12)
        fx = (CANVAS_WIDTH - renderer.theme.frame_width) // 2
        max_bot = min(CANVAS_HEIGHT, renderer.theme.top_y + renderer.theme.frame_max_height + 16)
        card_box_check = (fx - 24, renderer.theme.top_y - 16, fx + renderer.theme.frame_width + 24, max_bot)
    finally:
        renderer.close()

    mon = ResourceMonitor(proj_dir / "build")
    mon.start()
    try:
        out_mp4 = render_chat_video(
            workspace_dir=ws_tmp,
            slug=slug,
            doc=doc,
            voice_provider=CachedOrSilentVoice(),
            library_dir=settings.library_dir,
            brand_dir=BRAND_DIR,
            preview=False,
            progress=mon.record_phase,
        )
    finally:
        perf = mon.stop()

    stable_mp4 = out_dir / "media_bubble_60fps_check.mp4"
    shutil.copyfile(out_mp4, stable_mp4)
    mp4_check = verify_rendered_mp4(stable_mp4, "media_bubble")
    errors = list(mp4_check["errors"])

    # Đo frame_diff bên trong vùng video bubble & xuất strip 6 frame liên tiếp từ MP4 thật
    t_v0 = vid_state.start_time + 0.35
    t_v1 = vid_state.start_time + min(1.35, max(0.7, vid_state.duration - 0.15))
    strip_png = out_dir / "chatting_media_bubble_check.png"
    sample_timestamps = [
        pop_vid_state.start_time + 0.08,
        vid_state.start_time + 0.35,
        vid_state.start_time + 0.85,
        vid_state.start_time + 1.35,
        scroll_state.start_time + 0.12,
        scroll_state.start_time + 0.65,
    ]
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        va = _extract_frame(stable_mp4, t_v0, tdir / "va.png")
        vb = _extract_frame(stable_mp4, t_v1, tdir / "vb.png")
        v_diff = _mean_abs_diff(va, vb, video_box)
        va.close()
        vb.close()
        if v_diff <= 0.5:
            errors.append(
                f"media_bubble: vùng bong bóng video đứng yên (diff={v_diff:.3f} <= 0.5)"
            )

        # Kiểm tra 0% box-shadow ngay ngoài viền card từ frame render thật
        # Dùng 3x2 grid (6 frame liên tiếp) từ MP4 thật showing both image + video bubbles + scroll
        tile_w, tile_h = 310, 440
        pad_x, pad_y, label_h = 18, 18, 28
        sheet = Image.new("RGB", (pad_x + 6 * (tile_w + pad_x), 70 + tile_h + label_h + pad_y), (18, 20, 28))
        sd = ImageDraw.Draw(sheet)
        sd.text(
            (pad_x, 18),
            f"P2.3 Media Bubbles 60fps (Image + Video Diff={v_diff:.2f}) | RSS={perf['metrics']['peak_rss_mb']}MB | CPU={perf['metrics']['peak_cpu_pct_machine']}%",
            fill=(240, 244, 250),
        )
        for idx, ts in enumerate(sample_timestamps):
            fr = _extract_frame(stable_mp4, ts, tdir / f"st_{idx}.png")
            cropped = fr.crop(card_box_check).resize((tile_w, tile_h), Image.Resampling.LANCZOS)
            tx = pad_x + idx * (tile_w + pad_x)
            ty = 56
            sheet.paste(cropped, (tx, ty))
            sd.text((tx + 6, ty + tile_h + 6), f"t={ts:.2f}s", fill=(255, 220, 120))
            cropped.close()
            fr.close()
        sheet.save(strip_png, format="PNG")
        sheet.close()

    m = perf["metrics"]
    if m["peak_rss_mb"] > rss_limit:
        errors.append(f"media_bubble: peak_rss={m['peak_rss_mb']}MB > {rss_limit}MB")
    if m["peak_cpu_pct_machine"] > cpu_limit:
        errors.append(f"media_bubble: peak_cpu={m['peak_cpu_pct_machine']}% > {cpu_limit}%")

    return {
        "video": str(stable_mp4),
        "strip": str(strip_png),
        "video_bubble_diff": round(v_diff, 3),
        "ffprobe_pixel": mp4_check,
        "performance": {
            **m,
            "peak_single_process_mb_by_exe": perf.get("peak_single_process_mb_by_exe", {}),
        },
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Smoke & Resource Gate cho Chatting P2.1 (INV-15)"
    )
    parser.add_argument("--render-samples", action="store_true")
    parser.add_argument("--render-media-bubble", action="store_true")
    parser.add_argument("--messenger-slug", default="chat-e27242")
    parser.add_argument("--instagram-slug", default="chat-b81df5")
    parser.add_argument("--messenger-video", type=Path, default=None)
    parser.add_argument("--instagram-video", type=Path, default=None)
    parser.add_argument(
        "--out-dir", type=Path, default=Path("workspace/chatting/_checks")
    )
    parser.add_argument("--rss-limit", type=float, default=480.0)
    parser.add_argument("--cpu-limit", type=float, default=35.0)
    args = parser.parse_args()

    out_dir = (
        REPO_ROOT / args.out_dir if not args.out_dir.is_absolute() else args.out_dir
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    strip_png = out_dir / "chatting_scroll_check.png"
    strip_info = verify_renderer_invariants_and_build_strip(strip_png)
    print(f"[STRIP] Đã xuất {strip_png}: {json.dumps(strip_info, ensure_ascii=False)}")

    perf_reports: dict[str, Any] = {}
    msg_mp4 = args.messenger_video
    ig_mp4 = args.instagram_video

    if args.render_samples:
        gc.collect()
        msg_mp4, msg_perf = _render_with_monitor(args.messenger_slug, out_dir)
        perf_reports["messenger"] = {
            "slug": args.messenger_slug,
            "video": str(msg_mp4),
            **msg_perf["metrics"],
            "peak_rss_context": msg_perf.get("peak_rss_context", {}),
            "peak_single_process_mb_by_exe": msg_perf.get(
                "peak_single_process_mb_by_exe", {}
            ),
        }
        print(
            f"[BENCH messenger] wall={msg_perf['metrics']['wall_clock_sec']}s | "
            f"peak_rss={msg_perf['metrics']['peak_rss_mb']}MB | "
            f"peak_cpu={msg_perf['metrics']['peak_cpu_pct_machine']}%"
        )

        gc.collect()
        ig_mp4, ig_perf = _render_with_monitor(args.instagram_slug, out_dir)
        perf_reports["instagram"] = {
            "slug": args.instagram_slug,
            "video": str(ig_mp4),
            **ig_perf["metrics"],
            "peak_rss_context": ig_perf.get("peak_rss_context", {}),
            "peak_single_process_mb_by_exe": ig_perf.get(
                "peak_single_process_mb_by_exe", {}
            ),
        }
        print(
            f"[BENCH instagram] wall={ig_perf['metrics']['wall_clock_sec']}s | "
            f"peak_rss={ig_perf['metrics']['peak_rss_mb']}MB | "
            f"peak_cpu={ig_perf['metrics']['peak_cpu_pct_machine']}%"
        )

    errors: list[str] = []
    video_checks: dict[str, Any] = {}

    for name, mp4 in (("messenger", msg_mp4), ("instagram", ig_mp4)):
        if mp4 is not None:
            res = verify_rendered_mp4(mp4, name)
            video_checks[name] = res
            errors.extend(res["errors"])
            print(f"[FFPROBE/PIXEL {name}] {json.dumps(res, ensure_ascii=False)}")

    media_gate_report: dict[str, Any] | None = None
    if args.render_media_bubble:
        gc.collect()
        media_gate_report = run_media_bubble_gate(out_dir, args.rss_limit, args.cpu_limit)
        errors.extend(media_gate_report["errors"])
        print(f"[MEDIA BUBBLE GATE] {json.dumps(media_gate_report, ensure_ascii=False)}")

    for name, p in perf_reports.items():
        if p["peak_rss_mb"] > args.rss_limit:
            errors.append(f"{name}: peak_rss={p['peak_rss_mb']}MB > {args.rss_limit}MB")
        if p["peak_cpu_pct_machine"] > args.cpu_limit:
            errors.append(
                f"{name}: peak_cpu={p['peak_cpu_pct_machine']}% > {args.cpu_limit}%"
            )

    report = {
        "strip_check": str(strip_png),
        "strip_info": strip_info,
        "performance": perf_reports,
        "video_checks": video_checks,
        "media_bubble_gate": media_gate_report,
        "errors": errors,
        "passed": len(errors) == 0,
    }
    report_path = out_dir / "perf_p2_1.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if errors:
        print("[FAIL]", "; ".join(errors))
        return 1
    print(f"[PASS] Toàn bộ kiểm chứng Chatting P2.1 đạt chuẩn -> {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
