"""Bộ dựng video Chatting theo §8:
- Vẽ trạng thái PNG qua Pillow
- Ghi ffconcat
- Trộn giọng (-14 LUFS) và nhạc (-27 LUFS ducking)
- Một lệnh FFmpeg (60 fps 1080x1920 hoặc 30 fps 540x960 xem nhanh)
"""

from __future__ import annotations

import gc
import json
import logging
import math
import shutil
import struct
import time
import wave
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageSequence

from hbt.chatting.audio import (
    build_outro_audio_48k,
    join_audio_48k,
    measure_loudness_lufs,
    mix_voice_and_bgm_playlist,
)
from hbt.chatting.draw import ChatFrameRenderer, compute_meme_rect
from hbt.chatting.models import ChatDoc, Message
from hbt.chatting.packaging import (
    build_chatting_publish_kit,
    generate_chatting_thumbnails,
    pick_peak_message_index,
    write_chatting_publish_kit,
)
from hbt.chatting.sources import is_scene_transition
from hbt.chatting.stickers import (
    SUPPORTED_IMAGE_EXTS,
    extract_meme_audio,
    find_meme_by_emojis,
    get_meme_metadata,
    load_sticker_or_meme_image,
    pick_sticker,
    resolve_meme_or_sticker_path,
    resolve_sfx_path,
)
from hbt.chatting.store import load_source
from hbt.chatting.themes import get_theme
from hbt.chatting.timeline import MAX_VIDEO_DURATION_S, build_timeline
from hbt.chatting.voice import synthesize_chat_voices
from hbt.pipeline.ffutil import media_duration
from hbt.shared.ffmpeg_utils import (
    FFMPEG_ENCODE_CLAMP,
    FFMPEG_RESOURCE_CLAMP,
    concat_video_clips_copy,
    normalize_outro_clip,
    probe_media_info,
    resolve_outro_clip,
    run_ffmpeg_low_prio,
)
from hbt.shared.pipeline.aspect import AspectMode, build_aspect_filter
from hbt.shared.tts import VoiceProvider

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, str], None]


def cubic_ease_out(t: float) -> float:
    """Hàm nội suy Cubic Ease-Out 1 - (1 - t)^3 cho chuyển động 60fps dịu mắt."""
    tc = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - tc) ** 3


def cosine_ease_in_out(t: float) -> float:
    """Hàm nội suy Cosine Ease-In-Out mượt mà cho co giãn khung chat."""
    tc = max(0.0, min(1.0, t))
    return 0.5 * (1.0 - math.cos(math.pi * tc))


def spring_scale_curve(num_frames: int = 16) -> list[float]:
    """Đường cong Spring Easing iOS 60fps (0.78 -> 0.99 -> 1.02 -> 1.00) trong ~0.26s."""
    if num_frames <= 1:
        return [1.0]
    anchors = [
        (0.00, 0.78),
        (0.45, 0.99),
        (0.68, 1.02),
        (1.00, 1.00),
    ]
    out: list[float] = []
    for k in range(num_frames):
        t = k / float(num_frames - 1)
        val = 1.0
        for j in range(len(anchors) - 1):
            t0, v0 = anchors[j]
            t1, v1 = anchors[j + 1]
            if t0 <= t <= t1:
                local_t = (t - t0) / (t1 - t0) if t1 > t0 else 1.0
                smooth = local_t * local_t * (3.0 - 2.0 * local_t)
                val = v0 + (v1 - v0) * smooth
                break
        out.append(round(val, 4))
    return out


def _predecode_media_bubble_frames(
    mpath: Path,
    mw: int,
    mh: int,
    out_dir: Path,
    *,
    max_duration_s: float = 3.0,
    target_fps: int = 30,
) -> list[Path]:
    """Giải mã sẵn clip/GIF đính kèm trong bong bóng (<=3s @ 30fps, thu gọn theo khung)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    max_frames = max(1, int(round(max_duration_s * target_fps)))
    ext = mpath.suffix.lower()

    if ext in {".gif", ".webp"}:
        paths: list[Path] = []
        try:
            with Image.open(mpath) as im:
                for idx, raw_frame in enumerate(ImageSequence.Iterator(im)):
                    if idx >= max_frames:
                        break
                    rgba = raw_frame.convert("RGBA")
                    resized = rgba.resize((mw, mh), Image.Resampling.LANCZOS)
                    rgba.close()
                    fpath = out_dir / f"f_{idx:03d}.png"
                    resized.save(fpath, format="PNG", compress_level=1)
                    resized.close()
                    paths.append(fpath)
        except Exception as e:
            logger.warning("Không giải mã được GIF/WebP %s: %s", mpath, e)
            return []
        return paths

    try:
        run_ffmpeg_low_prio(
            [
                "-threads",
                "1",
                "-t",
                f"{max_duration_s:.2f}",
                "-i",
                str(mpath),
                "-vf",
                (
                    f"fps={target_fps},scale={mw}:{mh}:force_original_aspect_ratio=increase,"
                    f"crop={mw}:{mh}"
                ),
                "-q:v",
                "3",
                str(out_dir / "f_%03d.jpg"),
            ]
        )
    except Exception as e:
        logger.warning("Không giải mã được video media bubble %s: %s", mpath, e)
        return []
    return sorted(out_dir.glob("f_*.jpg"))


def step_critically_damped_spring(
    pos: float,
    vel: float,
    target: float,
    dt: float,
    omega: float = 13.0,
) -> tuple[float, float]:
    """Lò xo giảm chấn tới hạn (zeta = 1.0) cho cuộn dọc 60fps đơn điệu không giật ngược."""
    if dt <= 0.0:
        return pos, vel
    diff = pos - target
    exp_term = math.exp(-omega * dt)
    new_pos = target + (diff + (vel + omega * diff) * dt) * exp_term
    new_vel = (vel - (vel + omega * diff) * omega * dt) * exp_term
    if target >= pos:
        new_pos = max(pos, min(target, new_pos))
    else:
        new_pos = min(pos, max(target, new_pos))
    if abs(target - new_pos) < 0.05 and abs(new_vel) < 0.5:
        return target, 0.0
    return new_pos, new_vel


def assemble_voice_track(
    audio_events: list[tuple[float, Path, float] | tuple[float, Path, float, float]],
    total_duration: float,
    out_wav: Path,
    sample_rate: int = 24000,
) -> None:
    """Tạo track âm thanh tổng hợp (giọng nói + SFX + meme) với hỗ trợ gain_db từng lớp."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    total_samples = int(total_duration * sample_rate)
    buffer = bytearray(total_samples * 2)  # 16-bit mono

    for ev in audio_events:
        start_time = ev[0]
        audio_path = ev[1]
        gain_db = float(ev[3]) if len(ev) >= 4 else 0.0
        gain_lin = 10.0 ** (gain_db / 20.0) if gain_db != 0.0 else 1.0
        if not audio_path.is_file():
            continue
        try:
            raw_data = b""
            # Nếu là file wav chuẩn
            if audio_path.suffix.lower() == ".wav":
                try:
                    with wave.open(str(audio_path), "rb") as wf:
                        channels = wf.getnchannels()
                        rate = wf.getframerate()
                        sampwidth = wf.getsampwidth()
                        if rate == sample_rate and channels == 1 and sampwidth == 2:
                            raw_data = wf.readframes(wf.getnframes())
                except Exception:
                    raw_data = b""

            # Nếu chưa có raw_data hoặc là file mp3/cần resample: dùng ffmpeg convert sang mono wav
            if not raw_data:
                tmp_resampled = out_wav.parent / f"tmp_{time.time_ns()}_{audio_path.stem}.wav"
                run_ffmpeg_low_prio(
                    [
                        *FFMPEG_RESOURCE_CLAMP,
                        "-i",
                        str(audio_path),
                        "-ac",
                        "1",
                        "-ar",
                        str(sample_rate),
                        "-c:a",
                        "pcm_s16le",
                        str(tmp_resampled),
                    ]
                )
                if tmp_resampled.is_file():
                    with wave.open(str(tmp_resampled), "rb") as rwf:
                        raw_data = rwf.readframes(rwf.getnframes())
                    try:
                        tmp_resampled.unlink(missing_ok=True)
                    except Exception:
                        pass

            start_idx = int(start_time * sample_rate) * 2
            end_idx = min(len(buffer), start_idx + len(raw_data))
            copy_len = end_idx - start_idx
            if copy_len > 0 and start_idx < len(buffer):
                # Cộng dồn mẫu PCM 16-bit kèm hệ số gain_lin chống lấn át giọng đọc
                for k in range(0, copy_len, 2):
                    cur_val = struct.unpack_from("<h", buffer, start_idx + k)[0]
                    add_raw = struct.unpack_from("<h", raw_data, k)[0]
                    add_val = int(round(add_raw * gain_lin)) if gain_lin != 1.0 else add_raw
                    mixed = max(-32768, min(32767, cur_val + add_val))
                    struct.pack_into("<h", buffer, start_idx + k, mixed)
        except Exception as e:
            logger.warning("Không trộn được âm thanh %s: %s", audio_path, e)

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(buffer)


def pick_sfx_file(library_dir: Path, kind: str) -> Path | None:
    """Lấy file hiệu ứng âm thanh từ library/sfx/ (pop, typing, ding)."""
    sfx_dir = library_dir / "sfx"
    if not sfx_dir.is_dir():
        return None
    if kind == "pop":
        cand = sfx_dir / "dragon-studio-pop-402324.mp3"
        if cand.is_file():
            return cand
        cand_list = sorted(sfx_dir.glob("*pop*.mp3"))
        return cand_list[0] if cand_list else None
    if kind == "typing":
        cand = sfx_dir / "universfield-fast-swoosh-383967.mp3"
        if cand.is_file():
            return cand
        cand_list = sorted(sfx_dir.glob("*swoosh*.mp3"))
        return cand_list[0] if cand_list else None
    if kind == "ding":
        cand = sfx_dir / "freesound_community-snd_fragment_retrievewav-14728.mp3"
        if cand.is_file():
            return cand
        return None
    return None


def pick_background_clip(library_dir: Path, bg_name: str | None) -> Path | None:
    """Chọn clip gameplay từ library/backgrounds/."""
    bg_dir = library_dir / "backgrounds"
    if not bg_dir.is_dir():
        return None

    if bg_name:
        candidate = bg_dir / bg_name
        if candidate.is_file():
            return candidate
        candidate_mp4 = bg_dir / f"{bg_name}.mp4"
        if candidate_mp4.is_file():
            return candidate_mp4

    # Chọn file mp4 đầu tiên có sẵn
    mp4s = sorted(bg_dir.glob("*.mp4"))
    return mp4s[0] if mp4s else None


def pick_music_file(library_dir: Path, music_name: str | None) -> Path | None:
    """Chọn file nhạc từ library/music/."""
    music_dir = library_dir / "music"
    if not music_dir.is_dir():
        return None

    if music_name:
        for ext in (".mp3", ".wav", ".m4a"):
            cand = music_dir / f"{music_name}{ext}"
            if cand.is_file():
                return cand

    mp3s = sorted(music_dir.glob("*.mp3"))
    return mp3s[0] if mp3s else None


def render_chat_video(
    workspace_dir: Path,
    slug: str,
    doc: ChatDoc,
    voice_provider: VoiceProvider,
    library_dir: Path,
    brand_dir: Path,
    preview: bool = False,
    progress: ProgressCallback | None = None,
    aspect_mode: AspectMode | None = None,
    outro: bool | None = None,
    thumbnail_preset: str | None = None,
    use_llm_publish_kit: bool = True,
) -> Path:
    """Dựng video Chatting (preview 540x960 30fps hoặc full 1080x1920 60fps)."""
    effective_aspect: AspectMode = "fit" if aspect_mode is None else aspect_mode

    def tick(pct: int, msg: str) -> None:
        if progress:
            progress(pct, msg)

    tick(5, "Chuẩn bị")
    project_dir = workspace_dir / "chatting" / slug
    build_dir = project_dir / "build"
    renders_dir = project_dir / "renders"
    frames_dir = build_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    renders_dir.mkdir(parents=True, exist_ok=True)

    # 1. Sinh giọng cho các tin nhắn (10-30%)
    tick(10, "Sinh giọng đọc tin nhắn")
    voice_durations = synthesize_chat_voices(workspace_dir, slug, doc, voice_provider)
    tick(30, "Đã sinh giọng")

    # 2. Xây dựng timeline (30-35%), hỗ trợ tối đa 300.0s (5 phút)
    tick(32, "Lập mốc thời gian")
    max_dur_cap = float(getattr(doc, "target_duration_s", None) or MAX_VIDEO_DURATION_S)
    timeline = build_timeline(
        doc,
        voice_durations,
        library_dir=library_dir,
        max_duration=min(MAX_VIDEO_DURATION_S, max_dur_cap),
    )

    target_duration = (
        min(10.0, timeline.total_duration)
        if preview
        else min(MAX_VIDEO_DURATION_S, timeline.total_duration)
    )
    fps = 30 if preview else 60
    width = 540 if preview else 1080
    height = 960 if preview else 1920

    # 3. Vẽ các khung hình Pillow theo từng phân đoạn (Chunked Concat) để tối ưu RAM (35-60%)
    tick(35, "Vẽ giao diện chat theo phân đoạn")
    theme = get_theme(doc.platform)
    bg_file = pick_background_clip(library_dir, doc.background.name)
    bg_info = probe_media_info(bg_file) if (bg_file and bg_file.is_file()) else None
    bg_dur = (
        bg_info.duration_s
        if (bg_info and bg_info.duration_s > 0)
        else (media_duration(bg_file) if (bg_file and bg_file.is_file()) else None)
    )
    bg_matches_target = bool(bg_info and bg_info.width == width and bg_info.height == height)

    # Nạp ảnh avatar nếu có
    avatar_images: dict[str, Image.Image] = {}
    for c in doc.characters:
        if c.avatar:
            av_path = project_dir / c.avatar
            if av_path.is_file():
                try:
                    avatar_images[c.id] = Image.open(av_path).convert("RGBA")
                except Exception:
                    pass

    renderer = ChatFrameRenderer(theme, doc.characters, avatar_images, project_dir=project_dir)
    coord_scale = width / 1080.0
    msg_appear_time: dict[int, float] = {}

    from hbt.app_settings import AppSettingsStore
    from hbt.shared.pipeline.watermark import render_watermark_png

    wm_cfg = AppSettingsStore(workspace_dir).load().watermark
    wm_img: Image.Image | None = None
    if wm_cfg.enabled:
        wm_png = build_dir / "watermark_1080.png"
        render_watermark_png(wm_png, wm_cfg, width=1080, height=1920, brand_dir=brand_dir)
        if wm_png.is_file():
            try:
                with Image.open(wm_png) as raw_wm:
                    wm_img = raw_wm.convert("RGBA")
            except Exception:
                wm_img = None

    active_states = [s for s in timeline.states if s.start_time < target_duration]
    total_states = max(1, len(active_states))

    # Bộ nhớ theo phiên video: ưu tiên `msg.meme_id` từ Smart Asset Director, fallback xoay vòng
    used_memes: set[str] = set()
    state_meme_files: dict[int, Path] = {}
    for st_idx, st in enumerate(active_states):
        if st.active_sticker:
            chosen: Path | None = None
            if st.visible_count > 0:
                cur_msg = doc.messages[st.visible_count - 1]
                chosen = resolve_meme_or_sticker_path(
                    library_dir, getattr(cur_msg, "meme_id", None)
                )
                if chosen is not None:
                    used_memes.add(chosen.name)
                else:
                    msg_text = getattr(cur_msg, "display_text", None) or cur_msg.text
                    chosen = find_meme_by_emojis(library_dir, msg_text, used_memes=used_memes)
            if chosen is None:
                chosen = pick_sticker(
                    library_dir, st.active_sticker, doc.background.seed, used_memes=used_memes
                )
            if chosen is not None and chosen.is_file():
                state_meme_files[st_idx] = chosen

    chunk_size = 15  # Xử lý tối đa 15 state mỗi chunk để giữ RAM ổn định trên 16GB
    chunk_files: list[Path] = []
    frame_counter = 0
    current_scroll_y: float = 0.0
    scroll_vel: float = 0.0
    current_card_h: int = 340
    acc_time: float = 0.0

    chunk_concat_lines: list[str] = []
    chunk_pngs: list[Path] = []
    last_chunk_fname = ""
    chunk_snapped_dur: float = 0.0
    chunk_vmedia_frames: dict[int, list[Path]] = {}
    chunk_vmedia_dirs: list[Path] = []
    active_chunk_tag = 0

    def _visible_video_msg_indices(
        v_msgs: list[Message], scroll_y: float | None, card_h: int | None
    ) -> list[int]:
        if not any(getattr(m, "media_type", None) == "video" for m in v_msgs):
            return []
        items, content_h, _ = renderer._compute_layout(v_msgs)
        actual_h = (
            card_h
            if card_h is not None
            else min(
                renderer.theme.frame_max_height,
                max(340, renderer.theme.header_height + content_h + renderer.theme.footer_height),
            )
        )
        vp_h = renderer.viewport_height(actual_h)
        sc_y = max(0.0, float(scroll_y if scroll_y is not None else (content_h - vp_h)))
        vis: list[int] = []
        for it in items:
            if it.kind != "message":
                continue
            m = v_msgs[it.msg_idx]
            if getattr(m, "media_type", None) != "video":
                continue
            vy = it.y_top - sc_y
            if (vy + it.height) >= -40 and vy <= vp_h + 40:
                vis.append(it.msg_idx)
        return vis

    def _get_vmedia_frames(msg_idx: int) -> list[Path]:
        if msg_idx in chunk_vmedia_frames:
            return chunk_vmedia_frames[msg_idx]
        msg = doc.messages[msg_idx]
        mpath = renderer._resolve_media_path(msg)
        msize = renderer.resolve_message_media_size(msg)
        if mpath is None or msize is None:
            chunk_vmedia_frames[msg_idx] = []
            return []
        vdir = frames_dir / f"vmedia_{active_chunk_tag:03d}_{msg_idx:03d}"
        chunk_vmedia_dirs.append(vdir)
        frames = _predecode_media_bubble_frames(mpath, msize[0], msize[1], vdir)
        chunk_vmedia_frames[msg_idx] = frames
        return frames

    def snap_dur(raw_d: float) -> float:
        """Khóa mốc frame tích lũy `round(acc_t * fps)` để không rơi/lặp frame."""
        nonlocal acc_time
        t_start = round(acc_time * fps) / float(fps)
        acc_time += max(1.0 / float(fps), raw_d)
        t_end = round(acc_time * fps) / float(fps)
        return max(1.0 / float(fps), round(t_end - t_start, 5))

    def save_subframe(
        v_msgs: list[Message],
        s_typing: bool = False,
        t_char_id: str | None = None,
        t_pulse: int = 0,
        s_img: Image.Image | None = None,
        s_right: bool = False,
        scale_msg: float = 1.0,
        s_seen: bool = True,
        s_scroll: float | None = None,
        is_cutin: bool = False,
        dur: float = 0.05,
        msg_opacity: float = 1.0,
        msg_offset_y: float = 0.0,
        typing_opacity: float = 1.0,
        meme_opacity: float = 1.0,
        meme_scale: float = 1.0,
        frame_h_override: int | None = None,
        t_media_s: float | None = None,
    ) -> None:
        nonlocal frame_counter, last_chunk_fname, chunk_snapped_dur
        fname = f"frame_{frame_counter:05d}.png"
        fpath = frames_dir / fname

        media_overrides: dict[int, Image.Image] = {}
        if t_media_s is not None:
            for midx in _visible_video_msg_indices(v_msgs, s_scroll, frame_h_override):
                vpaths = _get_vmedia_frames(midx)
                if not vpaths:
                    continue
                t0_m = msg_appear_time.get(midx, t_media_s)
                local_t = max(0.0, t_media_s - t0_m)
                fidx = int(local_t * 30.0) % len(vpaths)
                try:
                    with Image.open(vpaths[fidx]) as raw_v:
                        media_overrides[midx] = raw_v.convert("RGBA")
                except Exception:
                    pass

        try:
            img = renderer.render_chat_view(
                visible_messages=v_msgs,
                show_typing=s_typing,
                typing_char_id=t_char_id,
                typing_pulse_step=t_pulse,
                active_sticker_img=s_img,
                sticker_from_right=s_right,
                scale_last_msg=scale_msg,
                show_seen=s_seen,
                scroll_offset_override=s_scroll,
                is_meme_cutin=is_cutin,
                last_msg_opacity=msg_opacity,
                last_msg_offset_y=msg_offset_y,
                typing_opacity=typing_opacity,
                meme_opacity=meme_opacity,
                meme_scale=meme_scale,
                frame_height_override=frame_h_override,
                media_frame_overrides=media_overrides or None,
            )
        finally:
            for ov in media_overrides.values():
                ov.close()
        if wm_img is not None and not is_cutin:
            img.alpha_composite(wm_img)
        img.save(fpath, format="PNG", compress_level=1)
        img.close()

        snapped = snap_dur(dur)
        chunk_snapped_dur += snapped
        chunk_pngs.append(fpath)
        chunk_concat_lines.append(f"file '{fname}'\n")
        chunk_concat_lines.append(f"duration {snapped:.5f}\n")
        last_chunk_fname = fname
        frame_counter += 1

    try:
        for chunk_idx in range(0, len(active_states), chunk_size):
            active_chunk_tag = chunk_idx // chunk_size
            chunk_vmedia_frames.clear()
            chunk_vmedia_dirs.clear()
            chunk_states = active_states[chunk_idx : chunk_idx + chunk_size]
            chunk_concat_lines.clear()
            chunk_concat_lines.append("ffconcat version 1.0\n")
            chunk_pngs.clear()
            last_chunk_fname = ""
            chunk_start_time = chunk_states[0].start_time
            chunk_snapped_dur = 0.0
            chunk_meme_clips: list[tuple[Path, float, float, float, int, int, int, int]] = []

            for local_i, state in enumerate(chunk_states):
                global_i = chunk_idx + local_i
                is_final_state = global_i == len(active_states) - 1
                stk_img = None
                stk_file = state_meme_files.get(global_i) if state.active_sticker else None
                if stk_file and stk_file.is_file():
                    # Ảnh/WebP/GIF vẽ bằng Pillow; video .mp4/.webm ghép colorkey ngay trong chunk
                    if not state.is_meme_cutin or stk_file.suffix.lower() in SUPPORTED_IMAGE_EXTS:
                        try:
                            stk_img = load_sticker_or_meme_image(stk_file)
                        except Exception:
                            pass

                visible_msgs = doc.messages[: state.visible_count]
                if not state.show_typing and state.visible_count > 0:
                    for vis_i in range(state.visible_count):
                        if vis_i not in msg_appear_time:
                            msg_appear_time[vis_i] = state.start_time
                frame_dur = min(state.duration, max(0.01, target_duration - state.start_time))
                state_local_start = chunk_snapped_dur

                stk_for_layout = stk_img if not state.is_meme_cutin else None
                natural_card_h = renderer.compute_card_height(
                    visible_msgs,
                    show_typing=state.show_typing,
                    active_sticker_img=stk_for_layout,
                    show_seen=state.show_seen,
                )
                target_card_h = max(current_card_h, natural_card_h)
                target_scroll_y = max(
                    current_scroll_y,
                    renderer.compute_target_scroll_y(
                        visible_msgs,
                        show_typing=state.show_typing,
                        active_sticker_img=stk_for_layout,
                        show_seen=state.show_seen,
                        card_height=target_card_h,
                    ),
                )

                if (
                    state.is_meme_cutin
                    and stk_file is not None
                    and stk_file.is_file()
                    and stk_file.suffix.lower() in (".mp4", ".mov", ".webm")
                ):
                    meta = get_meme_metadata(library_dir, stk_file.name)
                    ss_start = float(meta.get("start_time", 0.0))
                    m_dur = min(frame_dur, max(0.5, target_duration - state.start_time))
                    card_bot = renderer.theme.top_y + target_card_h
                    mx, my, mw, mh = compute_meme_rect(card_bot, 720, 480)
                    sx = int(round(mx * coord_scale))
                    sy = int(round(my * coord_scale))
                    sw = max(64, (int(round(mw * coord_scale)) // 2) * 2)
                    sh = max(64, (int(round(mh * coord_scale)) // 2) * 2)
                    chunk_meme_clips.append(
                        (stk_file, state_local_start, m_dur, ss_start, sx, sy, sw, sh)
                    )

                # 1. Typing 60fps: trượt cuộn lò xo mượt + sóng 3 chấm dịu
                if state.show_typing:
                    num_sub = max(12, int(round(frame_dur * fps)))
                    sub_dur = frame_dur / float(num_sub)
                    fade_in_s = min(0.14, frame_dur * 0.25)
                    fade_out_s = min(0.12, frame_dur * 0.22)
                    start_card_h = current_card_h
                    for k in range(num_sub):
                        t_local = (k + 0.5) * sub_dur
                        if t_local < fade_in_s:
                            t_op = cubic_ease_out(t_local / max(0.01, fade_in_s))
                        elif t_local > (frame_dur - fade_out_s):
                            t_op = cubic_ease_out((frame_dur - t_local) / max(0.01, fade_out_s))
                        else:
                            t_op = 1.0
                        p_h = cubic_ease_out((k + 1) / float(num_sub))
                        cur_h = max(
                            current_card_h,
                            int(round(start_card_h + (target_card_h - start_card_h) * p_h)),
                        )
                        current_scroll_y, scroll_vel = step_critically_damped_spring(
                            current_scroll_y, scroll_vel, target_scroll_y, sub_dur
                        )
                        save_subframe(
                            v_msgs=visible_msgs,
                            s_typing=True,
                            t_char_id=state.typing_char_id,
                            t_pulse=k,
                            s_img=None,
                            s_right=state.sticker_from_right,
                            scale_msg=1.0,
                            s_seen=state.show_seen,
                            s_scroll=current_scroll_y,
                            dur=sub_dur,
                            typing_opacity=t_op,
                            frame_h_override=cur_h,
                            t_media_s=state.start_time + t_local,
                        )
                    current_card_h = target_card_h

                # 2. Pop-in chuẩn iOS 60fps: scale 0.78 -> 1.02 -> 1.0 neo góc dưới + cuộn lò xo
                elif state.scale_last_msg < 1.0:
                    num_sub = max(10, int(round(frame_dur * fps)))
                    sub_dur = frame_dur / float(num_sub)
                    scales = spring_scale_curve(num_sub)
                    start_card_h = current_card_h
                    for k in range(num_sub):
                        p = (k + 1) / float(num_sub)
                        sc = scales[k]
                        op = 0.35 + 0.65 * cubic_ease_out(min(1.0, p / 0.35))
                        cur_h = max(
                            current_card_h,
                            int(
                                round(
                                    start_card_h
                                    + (target_card_h - start_card_h) * cubic_ease_out(p)
                                )
                            ),
                        )
                        current_scroll_y, scroll_vel = step_critically_damped_spring(
                            current_scroll_y, scroll_vel, target_scroll_y, sub_dur
                        )
                        save_subframe(
                            v_msgs=visible_msgs,
                            s_typing=False,
                            s_img=None,
                            s_right=state.sticker_from_right,
                            scale_msg=sc,
                            s_seen=state.show_seen,
                            s_scroll=current_scroll_y,
                            dur=sub_dur,
                            msg_opacity=op,
                            msg_offset_y=0.0,
                            frame_h_override=cur_h,
                            t_media_s=state.start_time + (k + 0.5) * sub_dur,
                        )
                    current_card_h = target_card_h

                # 3. Meme/Sticker cut-in: fade-in + scale 0.94->1.0 (0.28s), hold, fade-out (0.25s)
                elif state.is_meme_cutin and stk_img is not None:
                    current_card_h = target_card_h
                    in_d = min(0.28, frame_dur * 0.35)
                    out_d = min(0.25, frame_dur * 0.30)
                    hold_d = max(0.0, frame_dur - in_d - out_d)
                    n_in = max(6, int(round(in_d * fps)))
                    in_sub = in_d / float(n_in)
                    for k in range(n_in):
                        current_scroll_y, scroll_vel = step_critically_damped_spring(
                            current_scroll_y, scroll_vel, target_scroll_y, in_sub
                        )
                        ease = cubic_ease_out((k + 1) / float(n_in))
                        save_subframe(
                            v_msgs=visible_msgs,
                            s_img=stk_img,
                            s_right=state.sticker_from_right,
                            s_seen=state.show_seen,
                            s_scroll=current_scroll_y,
                            is_cutin=True,
                            dur=in_sub,
                            meme_opacity=ease,
                            meme_scale=0.94 + 0.06 * ease,
                            frame_h_override=target_card_h,
                            t_media_s=state.start_time + (k + 0.5) * in_sub,
                        )
                    current_scroll_y = target_scroll_y
                    scroll_vel = 0.0
                    if hold_d > 0.01:
                        vis_vid_hold = _visible_video_msg_indices(
                            visible_msgs, current_scroll_y, target_card_h
                        )
                        if vis_vid_hold:
                            n_hold = max(1, int(round(hold_d * 30.0)))
                            h_sub = hold_d / float(n_hold)
                            for k in range(n_hold):
                                save_subframe(
                                    v_msgs=visible_msgs,
                                    s_img=stk_img,
                                    s_right=state.sticker_from_right,
                                    s_seen=state.show_seen,
                                    s_scroll=current_scroll_y,
                                    is_cutin=True,
                                    dur=h_sub,
                                    meme_opacity=1.0,
                                    meme_scale=1.0,
                                    frame_h_override=target_card_h,
                                    t_media_s=state.start_time + in_d + (k + 0.5) * h_sub,
                                )
                        else:
                            save_subframe(
                                v_msgs=visible_msgs,
                                s_img=stk_img,
                                s_right=state.sticker_from_right,
                                s_seen=state.show_seen,
                                s_scroll=current_scroll_y,
                                is_cutin=True,
                                dur=hold_d,
                                meme_opacity=1.0,
                                meme_scale=1.0,
                                frame_h_override=target_card_h,
                            )
                    n_out = max(6, int(round(out_d * fps)))
                    out_sub = out_d / float(n_out)
                    for k in range(n_out):
                        ease_out = 1.0 - cubic_ease_out((k + 1) / float(n_out))
                        save_subframe(
                            v_msgs=visible_msgs,
                            s_img=stk_img,
                            s_right=state.sticker_from_right,
                            s_seen=state.show_seen,
                            s_scroll=current_scroll_y,
                            is_cutin=True,
                            dur=out_sub,
                            meme_opacity=max(0.0, ease_out),
                            meme_scale=1.0,
                            frame_h_override=target_card_h,
                            t_media_s=state.start_time + in_d + hold_d + (k + 0.5) * out_sub,
                        )

                # 4. Đọc thoại / đệm cuối +1.2s: hoàn tất cuộn rồi giữ tĩnh (hoặc phát 30fps)
                else:
                    remain_dur = frame_dur
                    settle_elapsed = 0.0
                    need_settle = (
                        abs(target_scroll_y - current_scroll_y) > 0.5
                        or target_card_h > current_card_h
                    )
                    if need_settle and remain_dur > (2.0 / float(fps)):
                        settle_window = min(remain_dur * 0.8, 0.32)
                        n_settle = max(1, int(round(settle_window * fps)))
                        s_sub = settle_window / float(n_settle)
                        start_card_h = current_card_h
                        for k in range(n_settle):
                            p_s = cubic_ease_out((k + 1) / float(n_settle))
                            cur_h = max(
                                current_card_h,
                                int(round(start_card_h + (target_card_h - start_card_h) * p_s)),
                            )
                            current_scroll_y, scroll_vel = step_critically_damped_spring(
                                current_scroll_y, scroll_vel, target_scroll_y, s_sub
                            )
                            save_subframe(
                                v_msgs=visible_msgs,
                                s_typing=False,
                                s_img=stk_img,
                                s_right=state.sticker_from_right,
                                scale_msg=1.0,
                                s_seen=state.show_seen,
                                s_scroll=current_scroll_y,
                                is_cutin=bool(state.is_meme_cutin and stk_img is not None),
                                dur=s_sub,
                                frame_h_override=cur_h,
                                t_media_s=state.start_time + settle_elapsed + 0.5 * s_sub,
                            )
                            remain_dur -= s_sub
                            settle_elapsed += s_sub
                            if (
                                abs(target_scroll_y - current_scroll_y) <= 0.4
                                and cur_h >= target_card_h
                            ):
                                break

                    current_scroll_y = target_scroll_y
                    scroll_vel = 0.0
                    current_card_h = target_card_h
                    if remain_dur > 1e-3:
                        has_vis_vid = not is_final_state and bool(
                            _visible_video_msg_indices(
                                visible_msgs, current_scroll_y, current_card_h
                            )
                        )
                        if has_vis_vid and remain_dur > (2.0 / 30.0):
                            n_vsub = max(1, int(round(remain_dur * 30.0)))
                            v_sub = remain_dur / float(n_vsub)
                            for k in range(n_vsub):
                                save_subframe(
                                    v_msgs=visible_msgs,
                                    s_typing=False,
                                    t_char_id=None,
                                    t_pulse=0,
                                    s_img=stk_img,
                                    s_right=state.sticker_from_right,
                                    scale_msg=1.0,
                                    s_seen=state.show_seen,
                                    s_scroll=current_scroll_y,
                                    is_cutin=bool(state.is_meme_cutin and stk_img is not None),
                                    dur=v_sub,
                                    frame_h_override=current_card_h,
                                    t_media_s=state.start_time + settle_elapsed + (k + 0.5) * v_sub,
                                )
                        else:
                            save_subframe(
                                v_msgs=visible_msgs,
                                s_typing=False,
                                t_char_id=None,
                                t_pulse=0,
                                s_img=stk_img,
                                s_right=state.sticker_from_right,
                                scale_msg=1.0,
                                s_seen=state.show_seen,
                                s_scroll=current_scroll_y,
                                is_cutin=bool(state.is_meme_cutin and stk_img is not None),
                                dur=max(1.0 / float(fps), remain_dur),
                                frame_h_override=current_card_h,
                                t_media_s=(
                                    state.start_time + settle_elapsed
                                    if is_final_state
                                    else state.start_time + settle_elapsed + 0.5 * remain_dur
                                ),
                            )

                pct = 35 + int(25 * (global_i + 1) / total_states)
                tick(pct, f"Vẽ & nén phân đoạn {global_i + 1}/{total_states}")
                if stk_img is not None:
                    stk_img.close()

            # Kết thúc chunk concat
            if last_chunk_fname:
                chunk_concat_lines.append(f"file '{last_chunk_fname}'\n")
            chunk_concat_file = frames_dir / f"chunk_{chunk_idx // chunk_size:03d}.ffconcat"
            chunk_concat_file.write_text("".join(chunk_concat_lines), encoding="utf-8")

            chunk_mp4 = frames_dir / f"chunk_{chunk_idx // chunk_size:03d}.mp4"
            pre_meme_files: list[Path] = []
            resolved_chunk_memes: list[tuple[Path, float, float, float, int, int, int, int]] = []
            for mk, (m_path, m_start, m_dur, ss_start, mx, my, mw, mh) in enumerate(
                chunk_meme_clips
            ):
                m_info = probe_media_info(m_path)
                if max(m_info.width, m_info.height) > 960:
                    pre_mp4 = frames_dir / f"meme_pre_{chunk_idx // chunk_size:03d}_{mk}.mp4"
                    run_ffmpeg_low_prio(
                        [
                            "-threads",
                            "1",
                            "-ss",
                            f"{ss_start:.2f}",
                            "-t",
                            f"{m_dur:.2f}",
                            "-i",
                            str(m_path),
                            "-vf",
                            f"scale={mw}:{mh}:force_original_aspect_ratio=decrease:force_divisible_by=2",
                            "-c:v",
                            "libx264",
                            "-preset",
                            "ultrafast",
                            "-crf",
                            "18",
                            "-threads",
                            "1",
                            "-x264-params",
                            "threads=1:sync-lookahead=0",
                            "-pix_fmt",
                            "yuv420p",
                            "-an",
                            str(pre_mp4),
                        ]
                    )
                    pre_meme_files.append(pre_mp4)
                    resolved_chunk_memes.append((pre_mp4, m_start, m_dur, 0.0, mx, my, mw, mh))
                else:
                    resolved_chunk_memes.append((m_path, m_start, m_dur, ss_start, mx, my, mw, mh))

            chunk_cmd: list[str] = [
                "-filter_threads",
                "1",
                "-filter_complex_threads",
                "1",
            ]
            if bg_file and bg_file.is_file():
                bg_offset = (chunk_start_time % bg_dur) if (bg_dur and bg_dur > 0) else 0.0
                chunk_cmd.extend(
                    [
                        "-threads",
                        "1",
                        "-stream_loop",
                        "-1",
                        "-ss",
                        f"{bg_offset:.3f}",
                        "-i",
                        str(bg_file),
                    ]
                )
            else:
                chunk_cmd.extend(
                    ["-f", "lavfi", "-i", f"color=c=#1A1A24:s={width}x{height}:r={fps}"]
                )

            chunk_cmd.extend(
                ["-threads", "1", "-f", "concat", "-safe", "0", "-i", str(chunk_concat_file)]
            )
            fg_step = (
                "[1:v]null[fg]"
                if (width == 1080 and height == 1920)
                else f"[1:v]scale={width}:{height}[fg]"
            )
            if bg_file and bg_file.is_file() and bg_matches_target:
                filter_parts_chunk: list[str] = [
                    f"[0:v]setsar=1,fps={fps}[bg]",
                    fg_step,
                    "[bg][fg]overlay=0:0[v0]",
                ]
            else:
                bg_aspect = build_aspect_filter(
                    effective_aspect,
                    width=width,
                    height=height,
                    input_label="0:v",
                    output_label="bg_norm",
                )
                filter_parts_chunk = [
                    bg_aspect,
                    f"[bg_norm]fps={fps}[bg]",
                    fg_step,
                    "[bg][fg]overlay=0:0[v0]",
                ]
            prev_cv = "v0"
            next_c_inp = 2
            for mk, (m_path, m_start, m_dur, ss_start, mx, my, mw, mh) in enumerate(
                resolved_chunk_memes
            ):
                chunk_cmd.extend(
                    [
                        "-threads",
                        "1",
                        "-ss",
                        f"{ss_start:.2f}",
                        "-t",
                        f"{m_dur:.2f}",
                        "-i",
                        str(m_path),
                    ]
                )
                fade_in = min(0.28, m_dur * 0.3)
                fade_out = min(0.25, m_dur * 0.28)
                fade_out_st = max(0.0, m_dur - fade_out)
                # Scale xuống kích thước hiển thị TRƯỚC khi colorkey (tránh xử lý 4K RGBA)
                filter_parts_chunk.append(
                    f"[{next_c_inp}:v]scale={mw}:{mh}:force_original_aspect_ratio=decrease:flags=bilinear,"
                    f"format=rgba,colorkey=0x00FF00:0.3:0.1,"
                    f"fade=t=in:st=0:d={fade_in:.3f}:alpha=1,"
                    f"fade=t=out:st={fade_out_st:.3f}:d={fade_out:.3f}:alpha=1,"
                    f"setpts=PTS-STARTPTS+{m_start:.4f}/TB[m{mk}]"
                )
                next_cv = f"v{mk + 1}"
                filter_parts_chunk.append(
                    f"[{prev_cv}][m{mk}]overlay=x={mx}+({mw}-w)/2:y={my}+({mh}-h)/2:"
                    f"enable='between(t,{m_start:.4f},{m_start + m_dur:.4f})'"
                    f":eof_action=pass[{next_cv}]"
                )
                prev_cv = next_cv
                next_c_inp += 1

            chunk_filter = ";".join(filter_parts_chunk)
            chunk_cmd.extend(
                [
                    "-filter_complex",
                    chunk_filter,
                    "-map",
                    f"[{prev_cv}]",
                    *FFMPEG_ENCODE_CLAMP,
                    "-profile:v",
                    "high",
                    "-level",
                    "4.1",
                    "-pix_fmt",
                    "yuv420p",
                    "-video_track_timescale",
                    "15360",
                    "-x264-params",
                    "threads=2:lookahead_threads=1:rc-lookahead=10:sync-lookahead=0",
                    "-r",
                    str(fps),
                    "-an",
                    "-t",
                    f"{chunk_snapped_dur:.3f}",
                    str(chunk_mp4),
                ]
            )
            gc.collect()
            run_ffmpeg_low_prio(chunk_cmd)
            chunk_files.append(chunk_mp4)
            for pm in pre_meme_files:
                pm.unlink(missing_ok=True)

            # Dọn dẹp ngay toàn bộ PNG tạm, ffconcat và thư mục frame clip của chunk vừa xử lý
            for p in chunk_pngs:
                p.unlink(missing_ok=True)
            chunk_concat_file.unlink(missing_ok=True)
            for vdir in chunk_vmedia_dirs:
                shutil.rmtree(vdir, ignore_errors=True)
            chunk_vmedia_frames.clear()
            chunk_vmedia_dirs.clear()
            gc.collect()
    finally:
        for vdir in chunk_vmedia_dirs:
            shutil.rmtree(vdir, ignore_errors=True)
        renderer.close()

    body_video_mp4 = frames_dir / "body_video.mp4"
    concat_video_clips_copy(chunk_files, body_video_mp4, workdir=frames_dir)
    probed_body = probe_media_info(body_video_mp4)
    actual_body_dur = probed_body.duration_s if probed_body.duration_s > 0.5 else target_duration

    # 4. Trộn âm thanh và SFX (60-75%)
    tick(60, "Trộn âm thanh và nhạc nền")
    voice_mix_wav = build_dir / "voice_mix.wav"
    event_tuples: list[tuple[float, Path, float] | tuple[float, Path, float, float]] = [
        (e.start_time, e.wav_path, e.duration, 0.0) for e in timeline.audio_events
    ]

    # Kích hoạt âm thanh SFX từ library/sfx/ với gain dịu tai (không gắt, không át giọng VieNeu)
    sfx_pop = pick_sfx_file(library_dir, "pop")
    sfx_typing = pick_sfx_file(library_dir, "typing")
    sfx_ding = pick_sfx_file(library_dir, "ding")
    char_sides = {c.id: c.side for c in doc.characters}

    for st_idx, state in enumerate(active_states):
        if state.show_typing and sfx_typing:
            event_tuples.append((state.start_time, sfx_typing, 0.4, -7.0))
        elif state.scale_last_msg < 1.0:
            if state.visible_count > 0:
                last_m = doc.messages[state.visible_count - 1]
                if not is_scene_transition(last_m.text):
                    if sfx_pop:
                        pop_gain = -5.5 if char_sides.get(last_m.from_) == "left" else -4.0
                        event_tuples.append((state.start_time, sfx_pop, 0.3, pop_gain))
                    # Trộn thêm SFX điểm nhấn nếu tin nhắn có `sfx_id` (-16 LUFS đã chuẩn hóa)
                    if getattr(last_m, "sfx_id", None):
                        punch_sfx = resolve_sfx_path(library_dir, last_m.sfx_id)
                        if punch_sfx is not None and punch_sfx.is_file():
                            event_tuples.append((state.start_time, punch_sfx, 1.8, -5.0))
        elif state.active_sticker:
            meme_audio_played = False
            if state.is_meme_cutin:
                stk_file = state_meme_files.get(st_idx)
                if stk_file and stk_file.is_file():
                    meta = get_meme_metadata(library_dir, stk_file.name)
                    st_time = float(meta.get("start_time", 0.0))
                    meme_wav = build_dir / f"meme_{stk_file.stem}_s{int(st_time * 10)}.wav"
                    if not (meme_wav.is_file() and meme_wav.stat().st_size > 1000):
                        extract_meme_audio(
                            stk_file,
                            meme_wav,
                            start_time=st_time,
                            max_duration=state.duration,
                        )
                    if meme_wav.is_file() and meme_wav.stat().st_size > 1000:
                        # Giảm audio gốc của clip meme xuống -8dB so với giọng VieNeu
                        event_tuples.append((state.start_time, meme_wav, state.duration, -8.0))
                        meme_audio_played = True
            if not meme_audio_played and sfx_ding:
                event_tuples.append((state.start_time, sfx_ding, 0.5, -6.0))

    assemble_voice_track(event_tuples, actual_body_dur, voice_mix_wav)

    body_audio_wav = build_dir / "body_audio_48k.wav"
    audio_info: dict[str, object] = {}
    mix_voice_and_bgm_playlist(
        voice_mix_wav=voice_mix_wav,
        library_dir=library_dir,
        music_name=doc.music,
        total_duration=actual_body_dur,
        out_wav=body_audio_wav,
        workdir=build_dir,
        workspace_dir=workspace_dir,
        mood=getattr(doc, "music_mood", None),
        seed=doc.background.seed,
        record_freshness=(not preview),
        out_info=audio_info,
    )

    # 5. Ghép Outro 4s sạch frame đen (chỉ bản đẹp) + Mux AAC 48kHz (75-92%)
    tick(75, "Ghép Outro và xuất MP4 48kHz")
    want_outro = (not preview) and (getattr(doc, "outro", True) if outro is None else bool(outro))
    outro_src = (
        resolve_outro_clip(brand_dir, fps=fps) if (want_outro and brand_dir is not None) else None
    )
    outro_norm_mp4 = frames_dir / "outro_norm.mp4"
    full_video_mp4 = frames_dir / "full_video.mp4"
    outro_audio_wav = build_dir / "outro_audio_48k.wav"
    final_audio = build_dir / "final_audio.wav"
    outro_applied = False

    if outro_src is not None:
        normalize_outro_clip(
            outro_src,
            outro_norm_mp4,
            width=width,
            height=height,
            fps=fps,
            trim_start_s=0.12,
        )
        probed_outro = probe_media_info(outro_norm_mp4)
        outro_dur = probed_outro.duration_s if probed_outro.duration_s > 0.5 else 4.0
        concat_video_clips_copy(
            [body_video_mp4, outro_norm_mp4],
            full_video_mp4,
            workdir=frames_dir,
        )
        outro_voice_cand = Path(brand_dir) / "outro_voice.wav"
        build_outro_audio_48k(
            outro_voice_cand if outro_voice_cand.is_file() else None,
            outro_audio_wav,
            build_dir,
            duration_s=outro_dur,
        )
        join_audio_48k(
            body_audio_wav,
            outro_audio_wav,
            final_audio,
            crossfade_s=0.0,
            normalize_lufs=True,
        )
        video_src_for_mux = full_video_mp4
        probed_full = probe_media_info(full_video_mp4)
        final_dur = (
            probed_full.duration_s
            if probed_full.duration_s > 0.5
            else round(actual_body_dur + outro_dur, 3)
        )
        outro_applied = True
    else:
        video_src_for_mux = body_video_mp4
        final_audio = body_audio_wav
        final_dur = actual_body_dur

    render_id = int(time.time())
    out_mp4 = renders_dir / f"render_{render_id}.mp4"

    cmd: list[str] = [
        "-threads",
        "1",
        "-i",
        str(video_src_for_mux),
        "-i",
        str(final_audio),
        "-threads",
        "2",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-af",
        f"aresample=48000,apad,atrim=0:{final_dur:.6f}",
        "-max_muxing_queue_size",
        "512",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]

    run_ffmpeg_low_prio(cmd)

    # Dọn dẹp phân đoạn video tạm và giải phóng tài nguyên
    for cf in chunk_files:
        cf.unlink(missing_ok=True)
    for tmp_p in (
        body_video_mp4,
        outro_norm_mp4,
        full_video_mp4,
        voice_mix_wav,
        body_audio_wav,
        outro_audio_wav,
        final_audio,
    ):
        tmp_p.unlink(missing_ok=True)
    for av in avatar_images.values():
        av.close()
    avatar_images.clear()
    if wm_img is not None:
        wm_img.close()
    gc.collect()

    loud_stats = measure_loudness_lufs(out_mp4)
    measured_lufs = (
        round(float(loud_stats["input_i"]), 2)
        if loud_stats
        else (audio_info.get("lufs") if isinstance(audio_info.get("lufs"), float) else None)
    )

    cover_9x16_name: str | None = None
    youtube_3x2_name: str | None = None
    publish_txt_name: str | None = None
    publish_kit_dict: dict[str, object] | None = None
    used_preset = thumbnail_preset or getattr(doc, "thumbnail_preset", None) or "split_contrast"

    if not preview:
        tick(92, "Tạo Publish Kit Pro & Ảnh bìa High-CTR")
        source_data = load_source(workspace_dir, slug)
        try:
            kit = build_chatting_publish_kit(
                doc,
                source_data,
                use_llm=use_llm_publish_kit,
            )
            pub_txt_path, _ = write_chatting_publish_kit(renders_dir, doc, kit, source_data)
            publish_txt_name = pub_txt_path.name
            publish_kit_dict = kit.to_dict()
        except Exception as exc:
            logger.warning("Không tạo được Publish Kit cho %s: %s", slug, exc)
            kit = None

        try:
            peak_msg_idx = pick_peak_message_index(doc)
            peak_state = next(
                (
                    st
                    for st in active_states
                    if not st.show_typing and st.visible_count >= (peak_msg_idx + 1)
                ),
                None,
            )
            peak_t = (
                min(max(0.8, peak_state.start_time + 0.35), max(1.0, actual_body_dur - 1.5))
                if peak_state is not None
                else min(max(1.0, actual_body_dur * 0.55), max(1.0, actual_body_dur - 1.5))
            )
            thumb_res = generate_chatting_thumbnails(
                workspace_dir,
                slug,
                doc,
                library_dir,
                brand_dir,
                renders_dir,
                preset=used_preset,
                rendered_mp4=out_mp4,
                peak_time_s=peak_t,
                publish_kit=kit,
            )
            cover_9x16_name = thumb_res.cover_9x16.name
            youtube_3x2_name = thumb_res.youtube_3x2.name
            used_preset = thumb_res.preset
        except Exception as exc:
            logger.warning("Không tạo được Thumbnail Pro cho %s: %s", slug, exc)

    # Lưu metadata của lần render (đồng bộ cho API & media_index studio.db)
    meta = {
        "id": render_id,
        "slug": slug,
        "engine": "chatting",
        "title": doc.title,
        "preview": preview,
        "fps": fps,
        "width": width,
        "height": height,
        "duration": final_dur,
        "body_duration": actual_body_dur,
        "outro": outro_applied,
        "lufs": measured_lufs,
        "bgm_track": audio_info.get("bgm_track"),
        "cover_9x16": cover_9x16_name,
        "youtube_3x2": youtube_3x2_name,
        "thumbnail_preset": used_preset,
        "publish_txt": publish_txt_name,
        "publish_kit": publish_kit_dict,
        "created_at": time.time(),
        "video_file": out_mp4.name,
    }
    meta_file = renders_dir / f"render_{render_id}.json"
    meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    sidecar_meta = renders_dir / "meta.json"
    if not preview or not sidecar_meta.is_file():
        sidecar_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # Nếu preview: sao chép làm preview.mp4 mặc định
    if preview:
        shutil.copyfile(out_mp4, project_dir / "preview.mp4")

    tick(100, "Hoàn thành")
    return out_mp4
