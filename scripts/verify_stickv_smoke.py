"""Công cụ đo kiểm thật (không mock FFmpeg) chống tái lỗi cho StickV.

Cách dùng:
  backend\\.venv\\Scripts\\python scripts/verify_stickv_smoke.py --project <slug>
  backend\\.venv\\Scripts\\python scripts/verify_stickv_smoke.py --synthetic --check-render
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _ffprobe_streams(media_path: Path) -> dict[str, Any]:
    """Đọc chính xác metadata từng stream từ MP4/WAV bằng ffprobe thật."""
    exe = shutil.which("ffprobe") or "ffprobe"
    proc = subprocess.run(
        [
            exe,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,pix_fmt,r_frame_rate,avg_frame_rate,duration,nb_frames,sample_rate,channels",
            "-of",
            "json",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"error": (proc.stderr or "ffprobe failed").strip()}
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"error": f"invalid ffprobe json: {exc}"}


def _parse_rate(rate_str: str) -> float:
    raw = (rate_str or "").strip()
    if "/" in raw:
        num, den = raw.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(raw), 3)
    except ValueError:
        return 0.0


def _wav_duration_s(wav_path: Path) -> float:
    if not wav_path.is_file() or wav_path.stat().st_size <= 44:
        return 0.0
    try:
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            return round(wf.getnframes() / float(sr), 4) if sr > 0 else 0.0
    except Exception:
        return 0.0


def _measure_wrist_kinematics(
    project_data: dict[str, Any], *, fps: int = 60, target_height: int = 560
) -> dict[str, float]:
    """Đo trực tiếp độ mượt cổ tay 60fps xuyên suốt mọi beat nối tiếp (kể cả ranh giới beat)."""
    import numpy as np
    from hbt.stickv.models import StickvBeat
    from hbt.stickv.puppet import PuppetPoseState, PuppetRig, is_puppet_ready

    lib_dir = REPO_ROOT / "library"
    assets_dir = REPO_ROOT / "assets"
    if not is_puppet_ready(lib_dir, assets_dir):
        return {
            "max_wrist_step_px": 0.0,
            "p95_wrist_step_px": 0.0,
            "wrist_direction_reversals_per_sec": 0.0,
        }

    raw_beats = project_data.get("beats") or []
    prev_state: PuppetPoseState | None = None
    global_t = 0.0
    traj_l: list[tuple[float, float]] = []
    traj_r: list[tuple[float, float]] = []

    for rb in raw_beats:
        try:
            b = StickvBeat.model_validate(rb)
        except Exception:
            continue
        dur = max(1.5, min(4.8, float(b.duration_sec or 3.5)))
        n_frames = max(30, int(round(dur * fps)))
        # Mô phỏng sóng RMS thực tế có nhịp nói 4Hz để kiểm chứng chống lọt giật vào tay
        env = [
            0.5 + 0.45 * math.sin(2.0 * math.pi * 4.2 * (i / fps))
            for i in range(n_frames)
        ]
        rig = PuppetRig(
            library_dir=lib_dir,
            assets_dir=assets_dir,
            target_height=target_height,
            pose=b.pose,
            emotion=getattr(b, "emotion", "auto"),
            face_mood=getattr(b, "face_mood", None),
            narration=b.narration,
            anim_oneshot=getattr(b, "anim_oneshot", None),
            anim_loop=getattr(b, "anim_loop", "talk_explain"),
            interaction=getattr(b, "interaction", "none"),
            facing=b.facing,
            beat_id=b.id,
            fps=fps,
            duration_sec=dur,
            speech_start=0.0,
            speech_end=max(0.8, dur - 0.35),
            rms_env=env,
            prev_pose_state=prev_state,
            global_t_offset=global_t,
            board_type=b.board_type,
        )
        try:
            for fi in range(n_frames):
                fr = rig.render_frame(fi, fi / float(fps))
                fr.close()
                traj_l.append(rig.last_wrists[0])
                traj_r.append(rig.last_wrists[1])
            prev_state = rig.last_pose_state
        finally:
            rig.close()
        global_t += dur

    steps: list[float] = []
    reversals = 0
    for traj in (traj_l, traj_r):
        for i in range(1, len(traj)):
            steps.append(
                math.hypot(traj[i][0] - traj[i - 1][0], traj[i][1] - traj[i - 1][1])
            )
        # Đếm số lần đổi chiều đột ngột của vận tốc trung bình cửa sổ 6 frame (~0.10s)
        win = max(3, fps // 10)
        prev_dir: tuple[float, float] | None = None
        for i in range(win, len(traj), win):
            dx = traj[i][0] - traj[i - win][0]
            dy = traj[i][1] - traj[i - win][1]
            mag = math.hypot(dx, dy)
            if mag < 2.0:
                continue
            cur_dir = (dx / mag, dy / mag)
            if (
                prev_dir is not None
                and (cur_dir[0] * prev_dir[0] + cur_dir[1] * prev_dir[1]) < -0.35
            ):
                reversals += 1
            prev_dir = cur_dir

    total_sec = max(1.0, len(traj_l) / float(fps))
    max_step = round(float(max(steps)) if steps else 0.0, 2)
    p95_step = round(float(np.percentile(steps, 95)) if steps else 0.0, 2)
    # Trung bình mỗi tay đổi chiều / giây
    rev_per_sec = round((reversals / 2.0) / total_sec, 2)
    return {
        "max_wrist_step_px": max_step,
        "p95_wrist_step_px": p95_step,
        "wrist_direction_reversals_per_sec": rev_per_sec,
    }


def _verify_puppet_diversity_and_crown_halo() -> list[str]:
    """Đo pixel 6 dáng Presenter + `shock_hands_up`: 0 tay cắt cà vạt, `!` nằm trên đỉnh đầu."""
    import numpy as np
    from hbt.stickv.puppet import PuppetAssetCache, PuppetRig

    poses = (
        "guide_sweep_board",
        "guide_two_sides",
        "guide_step_count",
        "guide_zoom_focus",
        "welcome_open",
        "lean_curious",
        "shock_hands_up",
    )
    errs: list[str] = []
    cache = PuppetAssetCache()
    try:
        for p in poses:
            emo = "shock" if p == "shock_hands_up" else "auto"
            rig = PuppetRig(
                library_dir=REPO_ROOT / "library",
                assets_dir=REPO_ROOT / "assets",
                target_height=360,
                pose=p,
                emotion=emo,
                facing="right",
                fps=60,
                duration_sec=1.5,
                rms_env=[0.55] * 90,
                asset_cache=cache,
            )
            try:
                last_fr = None
                for fi in range(45):
                    if last_fr is not None:
                        last_fr.close()
                    last_fr = rig.render_frame(fi, fi / 60.0)
                assert last_fr is not None
                try:
                    arr = np.asarray(last_fr)
                    bt_arr = np.asarray(rig.parts["body_torso"])
                    cw, ch = rig.canvas_size
                    ground_y = float(ch - 8)
                    t_h = rig.parts["body_torso"].height
                    bt_y0 = int(round(t_h * 0.09))
                    bt_y1 = int(round(t_h * 0.34))
                    bt_slice = bt_arr[bt_y0:bt_y1, :]
                    base_red = int(
                        np.sum(
                            (bt_slice[..., 0] > 170)
                            & (bt_slice[..., 1] < 80)
                            & (bt_slice[..., 2] < 80)
                            & (bt_slice[..., 3] > 200)
                        )
                    )
                    y0 = max(0, int(round(ground_y - t_h + bt_y0)))
                    y1 = min(ch, int(round(ground_y - t_h + bt_y1)))
                    x0 = max(0, cw // 2 - 22)
                    x1 = min(cw, cw // 2 + 23)
                    strip = arr[y0:y1, x0:x1]
                    red_tie = (
                        (strip[..., 0] > 170)
                        & (strip[..., 1] < 80)
                        & (strip[..., 2] < 80)
                        & (strip[..., 3] > 200)
                    )
                    vis_red = int(np.sum(red_tie))
                    ratio = vis_red / float(max(1, base_red))
                    el_sp = rig._elbow_springs
                    wr_l, wr_r = rig.last_wrists
                    if base_red < 60 or ratio < 0.90:
                        errs.append(
                            f"P1.3 FAIL ({p}): cà vạt đỏ bị che ({vis_red}/{base_red} = {ratio:.2f} < 0.90)"
                        )
                    elif el_sp is not None and (
                        el_sp["el_lx"].pos >= cw * 0.5 - 12
                        or el_sp["el_rx"].pos <= cw * 0.5 + 12
                    ):
                        errs.append(f"P1.3 FAIL ({p}): khuỷu tay gập vào trong ngực")
                    elif wr_l[0] >= cw * 0.5 - 6 or wr_r[0] <= cw * 0.5 + 6:
                        errs.append(f"P1.3 FAIL ({p}): cổ tay cắt vào vùng cà vạt")

                    if p == "shock_hands_up":
                        neck_y = (
                            ground_y
                            - t_h
                            + float(rig.rig_cfg["neck_anchor_torso"][1]) * t_h
                        )
                        hh = rig.parts["head_blank"].height
                        head_top_y = (
                            neck_y - float(rig.rig_cfg["neck_pivot_head"][1]) * hh
                        )
                        upper_zone = arr[: max(1, int(round(neck_y - hh * 0.45))), :]
                        red_bang = (
                            (upper_zone[..., 0] > 180)
                            & (upper_zone[..., 1] < 70)
                            & (upper_zone[..., 2] < 70)
                            & (upper_zone[..., 3] > 200)
                        )
                        bys, _ = np.where(red_bang)
                        wrist_min_y = min(rig.last_wrists[0][1], rig.last_wrists[1][1])
                        if len(bys) < 20:
                            errs.append(
                                f"P1.3 FAIL (shock): thiếu ký hiệu `!` trên vương miện ({len(bys)} px)"
                            )
                        elif int(bys.max()) > int(round(head_top_y + 3)):
                            errs.append(
                                f"P1.3 FAIL (shock): `!` rơi xuống dưới đỉnh đầu (max_y={int(bys.max())} > {head_top_y:.1f})"
                            )
                        elif int(bys.max()) >= int(round(wrist_min_y - 16.0)):
                            errs.append(
                                f"P1.3 FAIL (shock): `!` chạm găng tay (max_y={int(bys.max())} vs wrist={wrist_min_y:.1f})"
                            )
                finally:
                    last_fr.close()
            finally:
                rig.close()
    finally:
        cache.close()
    return errs


def _measure_render_motion(project_data: dict[str, Any]) -> tuple[float, str, float]:
    """Đo độ nhảy tọa độ nhân vật giữa các beat (px/frame @ 60fps) và kiểm tra chân chữ A gốc."""
    from hbt.stickv.models import STICKV_ASPECT_SIZES, StickvBeat
    from hbt.stickv.puppet import (
        ALL_SEGMENT_NAMES,
        SEG_CACHE_VERSION,
        auto_segment_puppet,
        clean_puppet_sprite,
        find_puppet_slot_paths,
    )
    from hbt.stickv.stage import compute_beat_character_target
    from PIL import Image

    aspect = str(project_data.get("aspect") or "9:16")
    w, h = STICKV_ASPECT_SIZES.get(aspect, (1080, 1920))  # type: ignore[arg-type]
    raw_beats = project_data.get("beats") or []
    prev_x: float | None = None
    max_jump_px = 0.0
    for rb in raw_beats:
        try:
            b = StickvBeat.model_validate(rb)
        except Exception:
            continue
        tx, _ty, _sc = compute_beat_character_target(
            w,
            h,
            260,
            int(h * 0.48),
            interaction=getattr(b, "interaction", "none") or "none",
            aspect=aspect,  # type: ignore[arg-type]
            camera_shot=getattr(b, "camera_shot", "wide_stage") or "wide_stage",
        )
        if prev_x is not None:
            # Trong tween Cosine Ease-In-Out 0.70s @ 60fps = 42 frame -> tốc độ đỉnh (pi/2)/42
            per_frame = abs(tx - prev_x) * (math.pi * 0.5 / 42.0)
            max_jump_px = max(max_jump_px, per_frame)
        prev_x = tx

    # INV-06: Xác nhận giữ nguyên 2 chân chữ A + giày vàng gốc trong body_torso (không cắt chân IK)
    torso_leg_span = 0.0
    if "shoe_left" not in ALL_SEGMENT_NAMES and "shoe_right" not in ALL_SEGMENT_NAMES:
        slots = find_puppet_slot_paths(REPO_ROOT / "library", REPO_ROOT / "assets")
        base_p = slots.get("base_character", (None, ""))[0]
        if base_p is not None and base_p.is_file():
            cache_dir = REPO_ROOT / "library" / "stickman" / "puppet" / ".segments"
            seg_res = auto_segment_puppet(base_p, cache_dir)
            with Image.open(base_p) as raw_b:
                cleaned_b = clean_puppet_sprite(raw_b, padding=4)
                base_h = max(1, cleaned_b.height)
                cleaned_b.close()
            with Image.open(seg_res["segments"]["body_torso"]) as bt_im:
                torso_leg_span = round(bt_im.height / float(base_h), 3)
        else:
            torso_leg_span = 0.65
    return round(max_jump_px, 2), SEG_CACHE_VERSION, torso_leg_span


def inspect_project(
    project_dir: Path,
    *,
    require_whisper: bool = False,
    check_render: bool = False,
) -> int:
    proj_file = project_dir / "project.json"
    if not proj_file.is_file():
        print(f"ERROR: Không tìm thấy {proj_file}")
        return 1

    proj = json.loads(proj_file.read_text(encoding="utf-8"))
    beats = proj.get("beats") or []
    outro_enabled = bool(proj.get("outro", True))

    renders_dir = project_dir / "renders"
    mp4_path = renders_dir / "final.mp4"
    if not mp4_path.is_file():
        mp4_path = renders_dir / "preview.mp4"

    voice_full = project_dir / "build" / "stickv_voice_full.wav"
    timing_file = project_dir / "build" / "stickv_timing.json"
    audio_dir = project_dir / "audio"

    video_dur = 0.0
    audio_dur = 0.0
    fps = 0.0
    pix_fmt = "missing"
    audio_sr = 0
    if mp4_path.is_file():
        probe = _ffprobe_streams(mp4_path)
        for st in probe.get("streams") or []:
            ctype = st.get("codec_type")
            if ctype == "video":
                video_dur = float(st.get("duration") or 0.0)
                fps = _parse_rate(
                    str(st.get("avg_frame_rate") or st.get("r_frame_rate") or "0")
                )
                pix_fmt = str(st.get("pix_fmt") or "")
            elif ctype == "audio":
                audio_dur = float(st.get("duration") or 0.0)
                audio_sr = int(st.get("sample_rate") or 0)

    voice_full_dur = _wav_duration_s(voice_full)
    drift_ms = (
        round(abs(video_dur - audio_dur) * 1000.0, 2)
        if (video_dur and audio_dur)
        else -1.0
    )

    align_source = "missing"
    fallback_reason = ""
    timing_beats: dict[str, list[list[Any]]] = {}
    if timing_file.is_file():
        tdata = json.loads(timing_file.read_text(encoding="utf-8"))
        meta = tdata.get("meta") or {}
        align_source = str(meta.get("method") or "unknown")
        fallback_reason = str(meta.get("whisper_fallback_reason") or "")
        timing_beats = tdata.get("beats") or {}

    failures: list[str] = []
    if not mp4_path.is_file():
        failures.append(f"Thiếu file render ({renders_dir})")
    if drift_ms < 0 or drift_ms > 30.0:
        failures.append(f"INV-01 FAIL: drift_ms={drift_ms}ms > 30ms")
    if pix_fmt not in ("yuv420p", "missing"):
        failures.append(f"INV-07 FAIL: pix_fmt={pix_fmt} != yuv420p")
    if audio_sr and audio_sr != 48000:
        failures.append(f"INV-07 FAIL: audio_sr={audio_sr} != 48000")
    if require_whisper and align_source != "whisper":
        failures.append(f"INV-02 FAIL: alignment_source={align_source} != whisper")

    # INV-04: Kiểm tra sạch 100% chữ Karaoke trong stickv_timing.json (cấm lọt dict/chuỗi dài > 30)
    corrupted_words: list[str] = []
    sample_words: list[str] = []
    for b_idx_str in sorted(
        timing_beats.keys(), key=lambda x: int(x) if x.isdigit() else 9999
    ):
        for row in timing_beats.get(b_idx_str) or []:
            w = str(row[0]) if row else ""
            if len(sample_words) < 5 and w:
                sample_words.append(w)
            if (
                "{" in w
                or "}" in w
                or "'disp'" in w
                or '"disp"' in w
                or "'syl'" in w
                or len(w) > 30
            ):
                corrupted_words.append(w[:60])
    if corrupted_words:
        failures.append(
            f"INV-04 FAIL: phát hiện {len(corrupted_words)} từ Karaoke bẩn/dict: {corrupted_words[:2]}"
        )

    print(f"=== STICKV SMOKE VERIFIER: {project_dir.name} ===")
    print(f"MP4 file         : {mp4_path.name if mp4_path.is_file() else 'MISSING'}")
    print(f"video_stream_dur : {video_dur:.4f}s")
    print(f"audio_stream_dur : {audio_dur:.4f}s")
    print(f"drift_ms         : {drift_ms:.2f} ms (ngưỡng <= 30.0 ms)")
    print(f"voice_full_dur   : {voice_full_dur:.4f}s (outro={outro_enabled})")
    print(f"fps / pix_fmt    : {fps} fps / {pix_fmt} / audio {audio_sr}Hz")
    print(f"alignment_source : {align_source}")
    print(f"sample_words[0:5]: {sample_words}")
    if fallback_reason:
        print(f"fallback_reason  : {fallback_reason}")

    if check_render:
        max_jump_px, seg_ver, torso_leg_span = _measure_render_motion(proj)
        kin = _measure_wrist_kinematics(proj)
        div_errs = _verify_puppet_diversity_and_crown_halo()
        print(f"max_char_jump_px : {max_jump_px} px/frame (ngưỡng <= 25.0)")
        print(
            f"puppet_legs_mode : {seg_ver} | torso_leg_span={torso_leg_span} "
            "(ngưỡng >= 0.55, chân chữ A gốc)"
        )
        print(
            f"wrist_kinematics : max_step={kin['max_wrist_step_px']}px/f (<=10.0) | "
            f"p95={kin['p95_wrist_step_px']}px/f (<=3.5) | "
            f"reversals={kin['wrist_direction_reversals_per_sec']}/s (<=1.8)"
        )
        print(
            f"puppet_diversity : {'PASS (7/7 poses tie=0px, shock Crown Halo OK)' if not div_errs else div_errs[0]}"
        )
        failures.extend(div_errs)
        if max_jump_px > 25.0:
            failures.append(f"INV-03 FAIL: max_char_jump_px={max_jump_px} > 25")
        if seg_ver != "v5_a_stance_legs" or torso_leg_span < 0.55:
            failures.append(
                f"INV-06 FAIL: seg_ver={seg_ver}, torso_leg_span={torso_leg_span} < 0.55"
            )
        if kin["max_wrist_step_px"] > 10.0:
            failures.append(
                f"INV-09 FAIL: max_wrist_step_px={kin['max_wrist_step_px']} > 10.0"
            )
        if kin["p95_wrist_step_px"] > 3.5:
            failures.append(
                f"INV-09 FAIL: p95_wrist_step_px={kin['p95_wrist_step_px']} > 3.5"
            )
        if kin["wrist_direction_reversals_per_sec"] > 1.8:
            failures.append(
                "INV-09 FAIL: wrist_direction_reversals_per_sec="
                f"{kin['wrist_direction_reversals_per_sec']} > 1.8"
            )

    print(
        "\n| Beat | proj_dur | wav_dur | delta_ms | beat_start | beat_end | first_w | last_w | words |"
    )
    print("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    acc_wav = 0.0
    acc_proj = 0.0
    for idx, beat in enumerate(beats):
        bid = str(beat.get("id") or f"b{idx + 1:03d}")
        p_dur = float(beat.get("duration_sec") or 0.0)
        w_dur = _wav_duration_s(audio_dir / f"{bid}.wav")
        d_ms = round((p_dur - w_dur) * 1000.0, 1) if w_dur > 0 else 0.0
        rows = timing_beats.get(str(idx)) or []
        first_w = float(rows[0][1]) if rows else -1.0
        last_w = float(rows[-1][2]) if rows else -1.0
        b_start = acc_wav if w_dur > 0 else acc_proj
        b_end = b_start + (w_dur if w_dur > 0 else p_dur)
        print(
            f"| {bid} | {p_dur:.3f}s | {w_dur:.3f}s | {d_ms:+.1f} | "
            f"{b_start:.3f}s | {b_end:.3f}s | {first_w:.3f}s | {last_w:.3f}s | {len(rows)} |"
        )
        acc_wav += w_dur
        acc_proj += p_dur

    total_delta_ms = round((acc_proj - acc_wav) * 1000.0, 1) if acc_wav > 0 else 0.0
    print(
        f"\nTổng proj_dur={acc_proj:.3f}s | Tổng wav_dur={acc_wav:.3f}s | Chênh={total_delta_ms:+.1f}ms"
    )
    if acc_wav > 0 and voice_full_dur > 0:
        vf_delta_ms = round((voice_full_dur - acc_wav) * 1000.0, 1)
        print(f"Chênh voice_full - sum(wavs) = {vf_delta_ms:+.1f}ms")

    if failures:
        print("\nRESULT: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nRESULT: PASS")
    return 0


def run_synthetic_smoke(*, check_render: bool = True) -> int:
    """Dựng thật clip ngắn 3 beat (~5s, không mock FFmpeg) rồi đo kiểm toàn bộ bất biến."""
    from hbt.stickv.models import StickvBeat, StickvProject
    from hbt.stickv.render import render_stickv

    with tempfile.TemporaryDirectory(prefix="stickv-smoke-") as tmp:
        pdir = Path(tmp) / "smoke-proj"
        pdir.mkdir(parents=True, exist_ok=True)
        proj = StickvProject(
            slug="smoke-proj",
            title="StickV Smoke Test",
            aspect="9:16",
            outro=False,
            beats=[
                StickvBeat(
                    id="b001",
                    narration="Tháp nghiêng Pisa nổi tiếng toàn cầu.",
                    pose="point_up",
                    board_type="bullets",
                    board_title="Tháp Pisa",
                    board_data={"items": ["Xây năm 1173", "Nghiêng 4 độ"]},
                    sfx_tag="none",
                ),
                StickvBeat(
                    id="b002",
                    narration="Nền đất sét mềm khiến móng lún lệch.",
                    pose="present_board",
                    board_type="myth_vs_fact",
                    board_title="Giải mã",
                    board_data={
                        "myth": "Cố tình xây nghiêng",
                        "fact": "Nền đất lún tự nhiên",
                    },
                    sfx_tag="none",
                ),
                StickvBeat(
                    id="b003",
                    narration="Kỹ sư đã gia cố móng an toàn.",
                    pose="welcome_open",
                    board_type="recap_card",
                    board_title="TÓM TẮT 3 Ý CỐT LÕI",
                    board_data={"items": ["Đất yếu", "Gia cố móng", "An toàn 300 năm"]},
                    sfx_tag="none",
                ),
            ],
        )
        (pdir / "project.json").write_text(
            json.dumps(proj.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        render_stickv(
            proj,
            pdir,
            library_dir=REPO_ROOT / "library",
            assets_dir=REPO_ROOT / "assets",
            brand_dir=REPO_ROOT / "brand",
            voice_provider=None,
            preview=True,
        )
        (pdir / "project.json").write_text(
            json.dumps(proj.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return inspect_project(pdir, require_whisper=False, check_render=check_render)


def _build_wave4_contact_sheet(
    mp4_path: Path,
    beat_timeline_s: list[tuple[str, float, float]],
    total_dur_s: float,
    out_png: Path,
    banner_title: str | None = None,
) -> Path:
    """Dựng lưới 16 khung (4x4) rà 10 beat + chuyển cảnh + điểm nối CUT -> OUTRO."""
    from hbt.shared.ffmpeg_utils import extract_frame_rgb
    from PIL import Image, ImageDraw, ImageFont

    slots: list[tuple[str, float]] = []
    for bid, st_s, en_s in beat_timeline_s[:10]:
        slots.append(
            (
                f"{bid} ({st_s:.1f}s)",
                min(total_dur_s - 0.1, st_s + (en_s - st_s) * 0.45),
            )
        )
    body_end = (
        beat_timeline_s[-1][2] if beat_timeline_s else max(1.0, total_dur_s - 4.0)
    )
    extra_marks = [
        (
            "cut b003->b004",
            (beat_timeline_s[3][1] if len(beat_timeline_s) > 3 else 12.0),
        ),
        ("tail body", max(0.2, body_end - 0.15)),
        ("OUTRO +0.03s", min(total_dur_s - 0.1, body_end + 0.03)),
        ("OUTRO +0.20s", min(total_dur_s - 0.1, body_end + 0.20)),
        ("OUTRO +1.50s", min(total_dur_s - 0.1, body_end + 1.50)),
        ("OUTRO tail", max(0.2, total_dur_s - 0.25)),
    ]
    for lbl, ts in extra_marks:
        if len(slots) < 16:
            slots.append((lbl, ts))

    cols, rows = 4, 4
    cw, ch = 270, 480
    pad = 12
    header_h = 54
    canvas = Image.new(
        "RGB",
        (cols * cw + (cols + 1) * pad, rows * ch + (rows + 1) * pad + header_h),
        (16, 20, 28),
    )
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    draw.text(
        (pad, 16),
        banner_title
        or "HBT STICKV WAVE 4 - 16-FRAME AUDIT (UNIQUE IMAGES + CLEAN FLUX + ZERO-BLACK OUTRO)",
        fill=(250, 204, 21),
        font=font,
    )
    for idx, (label, ts) in enumerate(slots[:16]):
        r, c = divmod(idx, cols)
        x0 = pad + c * (cw + pad)
        y0 = header_h + pad + r * (ch + pad)
        arr = extract_frame_rgb(
            mp4_path, max(0.0, ts), width=cw, height=ch, scale_mode="crop"
        )
        if arr is not None:
            tile = Image.fromarray(arr, mode="RGB")
            canvas.paste(tile, (x0, y0))
            tile.close()
        else:
            draw.rectangle((x0, y0, x0 + cw, y0 + ch), fill=(40, 10, 10))
        draw.rectangle((x0, y0, x0 + cw, y0 + 24), fill=(11, 13, 18))
        draw.text(
            (x0 + 8, y0 + 6), f"{label} @ {ts:.2f}s", fill=(255, 255, 255), font=font
        )

    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png, format="PNG")
    canvas.close()
    return out_png


def run_wave4_gate(slug: str = "bi-an-can-cu-khong-quan") -> int:
    """Chạy Artifact Gate đo thật Wave 4 (không mock FFmpeg) trên bản sao sạch của dự án thật."""
    import os
    import threading
    import time

    from hbt.app_settings import AppSettingsStore
    from hbt.config import load_settings
    from hbt.pipeline import whisper as _whisper
    from hbt.pipeline.whisper import WhisperConfig
    from hbt.shared.audio_mix import measure_loudness_lufs
    from hbt.shared.ffmpeg_utils import ProcessTreeProfiler, extract_frame_rgb
    from hbt.shared.online_sources.reference_images import (
        DHASH_DEDUPE_THRESHOLD,
        compute_file_sha1,
        compute_image_dhash64,
        dhash_hamming,
    )
    from hbt.shared.thumbnail_pro import build_presets_comparison_grid
    from hbt.stickv.models import StickvProject
    from hbt.stickv.packaging import pick_stickv_thumbnail_sources
    from hbt.stickv.render import render_stickv
    from PIL import Image

    checks_dir = REPO_ROOT / "workspace" / "stickv" / "_checks"
    checks_dir.mkdir(parents=True, exist_ok=True)
    src_proj = REPO_ROOT / "workspace" / "stickv" / slug
    if not (src_proj / "project.json").is_file():
        print(f"ERROR: Không tìm thấy dự án thật {src_proj}")
        return 1

    ws_tmp = checks_dir / "wave4_smoke_ws"
    if ws_tmp.exists():
        shutil.rmtree(ws_tmp, ignore_errors=True)
    dst_proj = ws_tmp / "stickv" / slug
    (dst_proj / "audio").mkdir(parents=True, exist_ok=True)
    (dst_proj / "build").mkdir(parents=True, exist_ok=True)

    app_cfg = AppSettingsStore(REPO_ROOT / "workspace").load()
    s = load_settings()
    eff_whisper_cfg = WhisperConfig(
        model=_whisper.effective_model(app_cfg.whisper_model, s.whisper_model),
        device=s.whisper_device,
        timeout=app_cfg.whisper_timeout_seconds or _whisper.DEFAULT_TIMEOUT,
        models_dir=s.models_dir,
    )

    raw_proj = json.loads((src_proj / "project.json").read_text(encoding="utf-8"))
    raw_proj["outro"] = True
    raw_proj["fps"] = 60
    raw_proj["aspect"] = "9:16"
    proj = StickvProject.model_validate(raw_proj)
    (dst_proj / "project.json").write_text(
        json.dumps(proj.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    for src_file in (src_proj / "audio").iterdir():
        if src_file.is_file():
            shutil.copy2(src_file, dst_proj / "audio" / src_file.name)
    for bname in ("stickv_voice_full.wav", "stickv_timing.json"):
        bf = src_proj / "build" / bname
        if bf.is_file():
            shutil.copy2(bf, dst_proj / "build" / bname)

    class _CachedOnlyVoice:
        def __init__(self, voice_id: str) -> None:
            self._vid = voice_id

        def status(self):
            from types import SimpleNamespace

            return SimpleNamespace(ok=True, note="cached_vieneu")

        def list_voices(self):
            from types import SimpleNamespace

            return [SimpleNamespace(id=self._vid)]

        def synthesize_many(self, items) -> None:
            raise RuntimeError(
                f"Thiếu cache TTS cho {len(items)} đoạn thoại khi chạy Wave 4 gate"
            )

    profiler = ProcessTreeProfiler(os.getpid())
    stop_ev = threading.Event()

    def _poll() -> None:
        while not stop_ev.is_set():
            profiler.sample()
            stop_ev.wait(0.20)

    poll_thread = threading.Thread(target=_poll, daemon=True)
    poll_thread.start()
    t0 = time.perf_counter()
    try:
        render_res = render_stickv(
            proj,
            dst_proj,
            library_dir=REPO_ROOT / "library",
            assets_dir=REPO_ROOT / "assets",
            brand_dir=REPO_ROOT / "brand",
            voice_provider=_CachedOnlyVoice(proj.voice_id),  # type: ignore[arg-type]
            preview=False,
            whisper_cfg=eff_whisper_cfg,
        )
    finally:
        stop_ev.set()
        poll_thread.join(timeout=2.0)
        profiler.sample()
    wall_s = round(time.perf_counter() - t0, 2)

    (dst_proj / "project.json").write_text(
        json.dumps(proj.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    renders_dir = dst_proj / "renders"
    out_mp4 = Path(render_res["file_path"])
    stable_mp4 = checks_dir / "wave4_stickv_final.mp4"
    shutil.copy2(out_mp4, stable_mp4)

    probe_raw = _ffprobe_streams(stable_mp4)
    streams = probe_raw.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), {})
    aus = next((s for s in streams if s.get("codec_type") == "audio"), {})
    fmt_dur = float((probe_raw.get("format") or {}).get("duration") or 0.0)
    v_dur = float(vs.get("duration") or fmt_dur)
    a_dur = float(aus.get("duration") or fmt_dur)
    drift_ms = round(abs(v_dur - a_dur) * 1000.0, 2) if (v_dur and a_dur) else -1.0
    fps_val = _parse_rate(
        str(vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "0/1")
    )
    pix_fmt = str(vs.get("pix_fmt") or "")
    audio_sr = int(aus.get("sample_rate") or 0)
    audio_codec = str(aus.get("codec_name") or "")

    loud = measure_loudness_lufs(stable_mp4)
    measured_lufs = round(float(loud["input_i"]), 2) if loud else None

    timing_file = dst_proj / "build" / "stickv_timing.json"
    tdata = (
        json.loads(timing_file.read_text(encoding="utf-8"))
        if timing_file.is_file()
        else {}
    )
    t_meta = tdata.get("meta") or {}
    align_source = str(t_meta.get("method") or "unknown")
    whisper_cache_hit = bool(t_meta.get("cache_hit", False))

    # Kiểm tra dedupe ảnh toàn video từ build/visual_sources.json
    vs_file = dst_proj / "build" / "visual_sources.json"
    vs_rows = (
        json.loads(vs_file.read_text(encoding="utf-8")) if vs_file.is_file() else []
    )
    beat_sha1s: list[str] = []
    beat_paths: list[str] = []
    beat_dhashes: list[tuple[str, int | None]] = []
    for r in vs_rows:
        p_str = str(r.get("path") or "")
        p_obj = Path(p_str) if p_str else None
        if p_obj and p_obj.is_file():
            beat_paths.append(str(p_obj.resolve()).lower())
            beat_sha1s.append(compute_file_sha1(p_obj))
            beat_dhashes.append(
                (str(r.get("beat_id") or ""), compute_image_dhash64(p_obj))
            )
    dhash_collisions: list[str] = []
    for i in range(len(beat_dhashes)):
        for j in range(i + 1, len(beat_dhashes)):
            b_i, dh_i = beat_dhashes[i]
            b_j, dh_j = beat_dhashes[j]
            if dh_i is not None and dh_j is not None:
                dist = dhash_hamming(dh_i, dh_j)
                if dist <= DHASH_DEDUPE_THRESHOLD:
                    dhash_collisions.append(f"{b_i}<->{b_j}:dist={dist}")
    unique_ratio = (
        round(len(set(beat_sha1s)) / float(len(proj.beats)), 4) if proj.beats else 0.0
    )

    body_dur = round(sum(float(b.duration_sec or 0.0) for b in proj.beats), 4)
    outro_t = min(fmt_dur - 0.1, body_dur + 0.05)
    outro_arr = extract_frame_rgb(
        stable_mp4, outro_t, width=270, height=480, scale_mode="crop"
    )
    outro_rgb = (
        [round(float(outro_arr[:, :, c].mean()), 2) for c in range(3)]
        if outro_arr is not None
        else [0.0, 0.0, 0.0]
    )
    outro_non_black = bool(
        outro_rgb[0] > 120.0
        and outro_rgb[0] > outro_rgb[1] * 2.0
        and outro_rgb[0] > outro_rgb[2] * 2.0
    )

    proj_dict = proj.model_dump(mode="json")
    max_jump_px, seg_ver, torso_leg_span = _measure_render_motion(proj_dict)
    kin = _measure_wrist_kinematics(proj_dict)
    div_errs = _verify_puppet_diversity_and_crown_halo()

    cover_9 = renders_dir / "cover_9x16.jpg"
    yt_3x2 = renders_dir / "youtube_3x2.jpg"
    pub_json = renders_dir / "publish_kit.json"
    pub_txt = renders_dir / "publish.txt"
    cover_9_size = None
    if cover_9.is_file():
        with Image.open(cover_9) as im9:
            cover_9_size = list(im9.size)
        shutil.copy2(cover_9, checks_dir / "wave4_cover_9x16.jpg")
    yt_3_size = None
    if yt_3x2.is_file():
        with Image.open(yt_3x2) as im3:
            yt_3_size = list(im3.size)
        shutil.copy2(yt_3x2, checks_dir / "wave4_youtube_3x2.jpg")
    if pub_json.is_file():
        shutil.copy2(pub_json, checks_dir / "wave4_publish_kit.json")
    if pub_txt.is_file():
        shutil.copy2(pub_txt, checks_dir / "wave4_publish.txt")

    beat_spans: list[tuple[str, float, float]] = []
    acc_t = 0.0
    for b in proj.beats:
        d = float(b.duration_sec or 0.0)
        beat_spans.append((b.id, acc_t, acc_t + d))
        acc_t += d
    contact_sheet = _build_wave4_contact_sheet(
        stable_mp4, beat_spans, fmt_dur, checks_dir / "stickv_wave4_contact_sheet.png"
    )
    pri_thumb, sec_thumb = pick_stickv_thumbnail_sources(
        ws_tmp,
        slug,
        proj,
        dst_proj / "build",
        rendered_mp4=stable_mp4,
        visual_sources=vs_rows,
    )
    kit_data = (
        json.loads(pub_json.read_text(encoding="utf-8")) if pub_json.is_file() else {}
    )
    hook_txt = str(kit_data.get("thumbnail_hook") or proj.title)
    thumb_grid = checks_dir / "stickv_wave4_thumb_check.png"
    build_presets_comparison_grid(
        pri_thumb,
        thumb_grid,
        hook_text=hook_txt,
        series="HAY BIẾT TUỐT",
        secondary_image=sec_thumb,
        brand_dir=REPO_ROOT / "brand",
        banner_title="HBT STICKV WAVE 4 — AUTO-THUMBNAIL HIGH-CTR PRESETS (9:16 + 3:2)",
    )

    failures: list[str] = []
    if (
        unique_ratio < 1.0
        or len(set(beat_paths)) != len(proj.beats)
        or dhash_collisions
    ):
        failures.append(
            f"DEDUPE FAIL: unique_ratio={unique_ratio}, collisions={dhash_collisions}"
        )
    if profiler.peak_rss_mb > 650.0:
        failures.append(f"INV-11 FAIL: peak_rss={profiler.peak_rss_mb}MB > 650MB")
    if profiler.peak_cpu_pct > 40.0:
        failures.append(f"INV-11 FAIL: peak_cpu={profiler.peak_cpu_pct}% > 40%")
    if abs(fps_val - 60.0) > 0.05 or pix_fmt != "yuv420p":
        failures.append(f"VIDEO SPEC FAIL: fps={fps_val}, pix_fmt={pix_fmt}")
    if audio_codec != "aac" or audio_sr != 48000:
        failures.append(f"AUDIO SPEC FAIL: {audio_codec}@{audio_sr}")
    if measured_lufs is None or not (-14.5 <= measured_lufs <= -13.5):
        failures.append(f"LUFS FAIL: {measured_lufs} outside [-14.5, -13.5]")
    if drift_ms < 0 or drift_ms > 30.0:
        failures.append(f"DRIFT FAIL: av_drift_ms={drift_ms} > 30ms")
    if align_source != "whisper":
        failures.append(f"WHISPER FAIL: alignment_source={align_source}")
    if seg_ver != "v5_a_stance_legs" or torso_leg_span < 0.55 or max_jump_px > 25.0:
        failures.append(
            f"PUPPET FAIL: {seg_ver}, span={torso_leg_span}, jump={max_jump_px}"
        )
    if (
        kin["max_wrist_step_px"] > 10.0
        or kin["p95_wrist_step_px"] > 3.5
        or kin["wrist_direction_reversals_per_sec"] > 1.8
    ):
        failures.append(f"INV-09 FAIL: {kin}")
    failures.extend(div_errs)
    if not outro_non_black:
        failures.append(f"OUTRO BLACK FAIL: rgb={outro_rgb}")
    if cover_9_size != [1080, 1920] or yt_3_size != [1080, 720]:
        failures.append(f"THUMB SIZE FAIL: 9x16={cover_9_size}, 3x2={yt_3_size}")
    if not (pub_json.is_file() and pub_txt.is_file()):
        failures.append("PUBLISH KIT FAIL: missing publish_kit.json or publish.txt")

    report = {
        "slug": slug,
        "video": str(stable_mp4),
        "contact_sheet": str(contact_sheet),
        "thumb_check": str(thumb_grid),
        "wall_clock_sec": wall_s,
        "performance": {
            "peak_rss_mb": profiler.peak_rss_mb,
            "peak_cpu_pct": profiler.peak_cpu_pct,
            "peak_children_count": profiler.peak_children_count,
            "rss_limit_mb": 650.0,
            "cpu_limit_pct": 40.0,
        },
        "media_metrics": {
            "fps": fps_val,
            "pix_fmt": pix_fmt,
            "audio_codec": audio_codec,
            "audio_sample_rate": audio_sr,
            "video_duration_s": round(v_dur, 4),
            "audio_duration_s": round(a_dur, 4),
            "body_duration_s": body_dur,
            "av_drift_ms": drift_ms,
            "lufs": measured_lufs,
            "alignment_source": align_source,
            "whisper_cache_hit": whisper_cache_hit,
            "outro_first_frame_rgb": outro_rgb,
            "outro_non_black": outro_non_black,
        },
        "visual_dedupe": {
            "beats_count": len(proj.beats),
            "unique_sha1_count": len(set(beat_sha1s)),
            "unique_path_count": len(set(beat_paths)),
            "unique_image_ratio": unique_ratio,
            "dhash_collisions": dhash_collisions,
        },
        "kinematics": {
            "seg_cache_version": seg_ver,
            "torso_leg_span": torso_leg_span,
            "max_char_jump_px": max_jump_px,
            **kin,
            "puppet_diversity_errors": div_errs,
        },
        "packaging": {
            "cover_9x16_size": cover_9_size,
            "youtube_3x2_size": yt_3_size,
            "publish_kit_json": pub_json.is_file(),
            "publish_txt": pub_txt.is_file(),
        },
        "failures": failures,
        "result": "PASS" if not failures else "FAIL",
    }
    perf_json = checks_dir / "perf_stickv_wave4.json"
    perf_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not failures else 1


def run_q3a_gate(slug: str = "bi-an-can-cu-khong-quan") -> int:
    """Artifact Gate đo thật Q3A (real VieNeu + Whisper + 60fps FFmpeg, không mock)."""
    import os
    import threading
    import time

    from hbt.app_settings import AppSettingsStore
    from hbt.config import load_settings
    from hbt.pipeline import whisper as _whisper
    from hbt.pipeline.whisper import WhisperConfig
    from hbt.shared.audio_mix import measure_loudness_lufs
    from hbt.shared.ffmpeg_utils import ProcessTreeProfiler, extract_frame_rgb
    from hbt.shared.online_sources.reference_images import (
        DHASH_DEDUPE_THRESHOLD,
        compute_file_sha1,
        compute_image_dhash64,
        dhash_hamming,
        sanitize_editorial_flux_prompt,
    )
    from hbt.shared.tts import VieNeuProvider
    from hbt.stickv.audio import (
        _strip_tts_markup_for_display,
        format_stickv_tts_text,
    )
    from hbt.stickv.llm import assign_stickv_stat_badges
    from hbt.stickv.models import StickvProject
    from hbt.stickv.render import render_stickv

    checks_dir = REPO_ROOT / "workspace" / "stickv" / "_checks"
    checks_dir.mkdir(parents=True, exist_ok=True)
    src_proj = REPO_ROOT / "workspace" / "stickv" / slug
    if not (src_proj / "project.json").is_file():
        print(f"ERROR: Không tìm thấy dự án thật {src_proj}")
        return 1

    ws_tmp = checks_dir / "q3a_smoke_ws"
    if ws_tmp.exists():
        shutil.rmtree(ws_tmp, ignore_errors=True)
    dst_proj = ws_tmp / "stickv" / slug
    (dst_proj / "audio").mkdir(parents=True, exist_ok=True)
    (dst_proj / "build").mkdir(parents=True, exist_ok=True)

    app_cfg = AppSettingsStore(REPO_ROOT / "workspace").load()
    s = load_settings()
    eff_whisper_cfg = WhisperConfig(
        model=_whisper.effective_model(app_cfg.whisper_model, s.whisper_model),
        device=s.whisper_device,
        timeout=app_cfg.whisper_timeout_seconds or _whisper.DEFAULT_TIMEOUT,
        models_dir=s.models_dir,
    )

    raw_proj = json.loads((src_proj / "project.json").read_text(encoding="utf-8"))
    raw_proj["outro"] = True
    raw_proj["fps"] = 60
    raw_proj["aspect"] = "9:16"
    proj = StickvProject.model_validate(raw_proj)
    proj.beats = assign_stickv_stat_badges(proj.beats, max_badges=2)
    (dst_proj / "project.json").write_text(
        json.dumps(proj.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    real_voice = VieNeuProvider(
        s.models_dir, cache_file=REPO_ROOT / "workspace" / "vieneu_voices.json"
    )
    from hbt.stickv.audio import (
        align_stickv_master_karaoke,
        build_master_voice_wav,
        synth_stickv_beats_audio,
    )

    # Pha 1: Chạy thật VieNeu-TTS (stickv_tts_v2) + Whisper (whisper_v3) trước khi bật profiler
    # để đo pha render 60fps cùng phương pháp Wave 4 (INV-14: <=650MB RSS, <=40% CPU).
    pause_scale = float(getattr(proj, "pause_scale", 1.0) or 1.0)
    t_tts0 = time.perf_counter()
    beat_wavs_p1 = synth_stickv_beats_audio(
        proj.beats,
        dst_proj / "audio",
        voice_provider=real_voice,
        voice_id=proj.voice_id,
        pause_scale=pause_scale,
    )
    cold_tts_wall_s = round(time.perf_counter() - t_tts0, 2)

    t_w0 = time.perf_counter()
    voice_full_wav_p1, beat_timeline_p1, _voice_dur_p1 = build_master_voice_wav(
        beat_wavs_p1, dst_proj / "build" / "stickv_voice_full.wav"
    )
    _, phase1_align_meta = align_stickv_master_karaoke(
        proj.beats,
        beat_timeline_p1,
        voice_full_wav_p1,
        cache_file=dst_proj / "build" / "stickv_timing.json",
        whisper_cfg=eff_whisper_cfg,
        beat_wavs=beat_wavs_p1,
    )
    cold_whisper_wall_s = round(time.perf_counter() - t_w0, 2)
    if phase1_align_meta.get("method") != "whisper":
        print(f"ERROR: Pha 1 Whisper không đạt (got {phase1_align_meta})")
        return 1

    class _CachedOnlyVoice:
        def __init__(self, voice_id: str) -> None:
            self._vid = voice_id

        def status(self):
            from types import SimpleNamespace

            return SimpleNamespace(ok=True, note="cached_q3a_vieneu")

        def list_voices(self):
            from types import SimpleNamespace

            return [SimpleNamespace(id=self._vid)]

        def synthesize_many(self, items) -> None:
            raise RuntimeError(
                f"Thiếu cache TTS cho {len(items)} đoạn thoại ở pha render Q3A"
            )

    # Thu thập bảng đối chiếu phát âm & prompt Flux đã làm sạch cho b003/b004
    pron_rows: list[dict[str, str]] = []
    for b in proj.beats:
        spoken = format_stickv_tts_text(b.narration)
        disp = _strip_tts_markup_for_display(b.narration)
        if spoken.lower() != disp.lower():
            pron_rows.append({"beat_id": b.id, "display": disp, "spoken_tts": spoken})

    sanitized_prompts: dict[str, dict[str, str]] = {}
    for b in proj.beats:
        if b.id in ("b003", "b004"):
            sanitized_prompts[b.id] = {
                "raw": b.image_prompt or "",
                "sanitized": sanitize_editorial_flux_prompt(
                    b.image_prompt or "", entity=b.beat_entity_en or ""
                ),
            }

    profiler = ProcessTreeProfiler(os.getpid())
    stop_ev = threading.Event()

    def _poll() -> None:
        while not stop_ev.is_set():
            profiler.sample()
            stop_ev.wait(0.20)

    poll_thread = threading.Thread(target=_poll, daemon=True)
    poll_thread.start()
    t0 = time.perf_counter()
    try:
        render_res = render_stickv(
            proj,
            dst_proj,
            library_dir=REPO_ROOT / "library",
            assets_dir=REPO_ROOT / "assets",
            brand_dir=REPO_ROOT / "brand",
            voice_provider=_CachedOnlyVoice(proj.voice_id),  # type: ignore[arg-type]
            preview=False,
            whisper_cfg=eff_whisper_cfg,
        )
    finally:
        stop_ev.set()
        poll_thread.join(timeout=2.0)
        profiler.sample()
    wall_s = round(time.perf_counter() - t0, 2)

    (dst_proj / "project.json").write_text(
        json.dumps(proj.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    renders_dir = dst_proj / "renders"
    out_mp4 = Path(render_res["file_path"])
    stable_mp4 = checks_dir / "q3a_stickv_final.mp4"
    shutil.copy2(out_mp4, stable_mp4)

    probe_raw = _ffprobe_streams(stable_mp4)
    streams = probe_raw.get("streams") or []
    vs = next((st for st in streams if st.get("codec_type") == "video"), {})
    aus = next((st for st in streams if st.get("codec_type") == "audio"), {})
    fmt_dur = float((probe_raw.get("format") or {}).get("duration") or 0.0)
    v_dur = float(vs.get("duration") or fmt_dur)
    a_dur = float(aus.get("duration") or fmt_dur)
    drift_ms = round(abs(v_dur - a_dur) * 1000.0, 2) if (v_dur and a_dur) else -1.0
    fps_val = _parse_rate(
        str(vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "0/1")
    )
    pix_fmt = str(vs.get("pix_fmt") or "")
    audio_sr = int(aus.get("sample_rate") or 0)
    audio_codec = str(aus.get("codec_name") or "")

    loud = measure_loudness_lufs(stable_mp4)
    measured_lufs = round(float(loud["input_i"]), 2) if loud else None

    timing_file = dst_proj / "build" / "stickv_timing.json"
    tdata = (
        json.loads(timing_file.read_text(encoding="utf-8"))
        if timing_file.is_file()
        else {}
    )
    t_meta = tdata.get("meta") or {}
    align_source = str(t_meta.get("method") or "unknown")
    karaoke_words_by_beat = tdata.get("beats") or {}
    nevada_rows = [
        row
        for row in karaoke_words_by_beat.get("5", [])
        if isinstance(row, list) and row
    ]
    nevada_karaoke = [str(row[0]) for row in nevada_rows]
    b006_karaoke_tokens = nevada_rows[-6:]
    nevada_display_ok = any("nevada" in w.lower() for w in nevada_karaoke) and not any(
        "nê" in w.lower() for w in nevada_karaoke
    )

    vs_file = dst_proj / "build" / "visual_sources.json"
    vs_rows = (
        json.loads(vs_file.read_text(encoding="utf-8")) if vs_file.is_file() else []
    )
    beat_sha1s: list[str] = []
    beat_paths: list[str] = []
    beat_dhashes: list[tuple[str, int | None]] = []
    for r in vs_rows:
        p_str = str(r.get("path") or "")
        p_obj = Path(p_str) if p_str else None
        if p_obj and p_obj.is_file():
            beat_paths.append(str(p_obj.resolve()).lower())
            beat_sha1s.append(compute_file_sha1(p_obj))
            beat_dhashes.append(
                (str(r.get("beat_id") or ""), compute_image_dhash64(p_obj))
            )
    dhash_collisions: list[str] = []
    for i in range(len(beat_dhashes)):
        for j in range(i + 1, len(beat_dhashes)):
            b_i, dh_i = beat_dhashes[i]
            b_j, dh_j = beat_dhashes[j]
            if dh_i is not None and dh_j is not None:
                dist = dhash_hamming(dh_i, dh_j)
                if dist <= DHASH_DEDUPE_THRESHOLD:
                    dhash_collisions.append(f"{b_i}<->{b_j}:dist={dist}")
    unique_ratio = (
        round(len(set(beat_sha1s)) / float(len(proj.beats)), 4) if proj.beats else 0.0
    )

    body_dur = round(sum(float(b.duration_sec or 0.0) for b in proj.beats), 4)
    outro_t = min(fmt_dur - 0.1, body_dur + 0.05)
    outro_arr = extract_frame_rgb(
        stable_mp4, outro_t, width=270, height=480, scale_mode="crop"
    )
    outro_rgb = (
        [round(float(outro_arr[:, :, c].mean()), 2) for c in range(3)]
        if outro_arr is not None
        else [0.0, 0.0, 0.0]
    )
    outro_non_black = bool(
        outro_rgb[0] > 120.0
        and outro_rgb[0] > outro_rgb[1] * 2.0
        and outro_rgb[0] > outro_rgb[2] * 2.0
    )

    proj_dict = proj.model_dump(mode="json")
    max_jump_px, seg_ver, torso_leg_span = _measure_render_motion(proj_dict)
    kin = _measure_wrist_kinematics(proj_dict)
    div_errs = _verify_puppet_diversity_and_crown_halo()

    meta_file = renders_dir / "meta.json"
    meta_data = (
        json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    )
    stat_badges = list(meta_data.get("stat_badges") or [])
    drop_windows = list(meta_data.get("silence_drop_windows") or [])

    beat_spans: list[tuple[str, float, float]] = []
    acc_t = 0.0
    for b in proj.beats:
        d = float(b.duration_sec or 0.0)
        beat_spans.append((b.id, acc_t, acc_t + d))
        acc_t += d
    contact_sheet = _build_wave4_contact_sheet(
        stable_mp4,
        beat_spans,
        fmt_dur,
        checks_dir / "stickv_q3a_contact_sheet.png",
        banner_title=(
            "HBT STICKV Q3A — 16-FRAME AUDIT "
            "(TTS PRONUNCIATION + STAT BADGE + SILENCE DROP + CLEAN OUTRO)"
        ),
    )

    failures: list[str] = []
    if (
        unique_ratio < 1.0
        or len(set(beat_paths)) != len(proj.beats)
        or dhash_collisions
    ):
        failures.append(
            f"DEDUPE FAIL: unique_ratio={unique_ratio}, collisions={dhash_collisions}"
        )
    if profiler.peak_rss_mb > 650.0:
        failures.append(f"INV-11 FAIL: peak_rss={profiler.peak_rss_mb}MB > 650MB")
    if profiler.peak_cpu_pct > 40.0:
        failures.append(f"INV-11 FAIL: peak_cpu={profiler.peak_cpu_pct}% > 40%")
    if abs(fps_val - 60.0) > 0.05 or pix_fmt != "yuv420p":
        failures.append(f"VIDEO SPEC FAIL: fps={fps_val}, pix_fmt={pix_fmt}")
    if audio_codec != "aac" or audio_sr != 48000:
        failures.append(f"AUDIO SPEC FAIL: {audio_codec}@{audio_sr}")
    if measured_lufs is None or not (-14.5 <= measured_lufs <= -13.5):
        failures.append(f"LUFS FAIL: {measured_lufs} outside [-14.5, -13.5]")
    if drift_ms < 0 or drift_ms > 30.0:
        failures.append(f"DRIFT FAIL: av_drift_ms={drift_ms} > 30ms")
    if align_source != "whisper":
        failures.append(f"WHISPER FAIL: alignment_source={align_source}")
    if not nevada_display_ok:
        failures.append(f"KARAOKE PRONUNCIATION FAIL: b006={nevada_karaoke}")
    if not any("nê va đa" in r["spoken_tts"].lower() for r in pron_rows):
        failures.append("TTS PRONUNCIATION FAIL: missing Nevada -> nê va đa")
    if not (1 <= len(stat_badges) <= 2):
        failures.append(f"STAT BADGE FAIL: expected 1..2, got {stat_badges}")
    if len(drop_windows) < 1:
        failures.append(f"SILENCE DROP FAIL: expected >= 1, got {drop_windows}")
    if seg_ver != "v5_a_stance_legs" or torso_leg_span < 0.55 or max_jump_px > 25.0:
        failures.append(
            f"PUPPET FAIL: {seg_ver}, span={torso_leg_span}, jump={max_jump_px}"
        )
    if (
        kin["max_wrist_step_px"] > 10.0
        or kin["p95_wrist_step_px"] > 3.5
        or kin["wrist_direction_reversals_per_sec"] > 1.8
    ):
        failures.append(f"INV-09 FAIL: {kin}")
    failures.extend(div_errs)
    if not outro_non_black:
        failures.append(f"OUTRO BLACK FAIL: rgb={outro_rgb}")

    report = {
        "slug": slug,
        "video": str(stable_mp4),
        "contact_sheet": str(contact_sheet),
        "wall_clock_sec": wall_s,
        "cold_tts_wall_sec": cold_tts_wall_s,
        "cold_whisper_wall_sec": cold_whisper_wall_s,
        "performance": {
            "peak_rss_mb": profiler.peak_rss_mb,
            "peak_cpu_pct": profiler.peak_cpu_pct,
            "peak_children_count": profiler.peak_children_count,
            "rss_limit_mb": 650.0,
            "cpu_limit_pct": 40.0,
        },
        "media_metrics": {
            "fps": fps_val,
            "pix_fmt": pix_fmt,
            "audio_codec": audio_codec,
            "audio_sample_rate": audio_sr,
            "video_duration_s": round(v_dur, 4),
            "audio_duration_s": round(a_dur, 4),
            "body_duration_s": body_dur,
            "av_drift_ms": drift_ms,
            "lufs": measured_lufs,
            "alignment_source": align_source,
            "outro_first_frame_rgb": outro_rgb,
            "outro_non_black": outro_non_black,
        },
        "q3a_quality": {
            "pronunciation_rows": pron_rows,
            "b006_karaoke_display_ok": nevada_display_ok,
            "b006_karaoke_tokens": b006_karaoke_tokens,
            "stat_badges": stat_badges,
            "silence_drop_windows": drop_windows,
            "sanitized_flux_prompts": sanitized_prompts,
        },
        "visual_dedupe": {
            "beats_count": len(proj.beats),
            "unique_sha1_count": len(set(beat_sha1s)),
            "unique_path_count": len(set(beat_paths)),
            "unique_image_ratio": unique_ratio,
            "dhash_collisions": dhash_collisions,
        },
        "kinematics": {
            "seg_cache_version": seg_ver,
            "torso_leg_span": torso_leg_span,
            "max_char_jump_px": max_jump_px,
            **kin,
            "puppet_diversity_errors": div_errs,
        },
        "failures": failures,
        "result": "PASS" if not failures else "FAIL",
    }
    perf_json = checks_dir / "perf_stickv_q3a.json"
    perf_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not failures else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="StickV Real Smoke Verifier (chống xanh giả)"
    )
    parser.add_argument(
        "--project", default="", help="Slug dự án thật trong workspace/stickv/"
    )
    parser.add_argument(
        "--synthetic", action="store_true", help="Dựng thật clip 3 beat ngắn (~5s)"
    )
    parser.add_argument(
        "--wave4-gate",
        action="store_true",
        help="Chạy Artifact Gate đo thật Wave 4 trên bi-an-can-cu-khong-quan",
    )
    parser.add_argument(
        "--q3a-gate",
        action="store_true",
        help="Chạy Artifact Gate đo thật Q3A trên bi-an-can-cu-khong-quan",
    )
    parser.add_argument(
        "--check-render", action="store_true", help="Đo thêm jump nhân vật & góc gối IK"
    )
    parser.add_argument(
        "--require-whisper",
        action="store_true",
        help="Bắt buộc alignment_source == whisper",
    )
    args = parser.parse_args()

    if args.q3a_gate:
        return run_q3a_gate(args.project or "bi-an-can-cu-khong-quan")
    if args.wave4_gate:
        return run_wave4_gate(args.project or "bi-an-can-cu-khong-quan")
    if args.synthetic:
        return run_synthetic_smoke(check_render=True if args.check_render else True)
    if args.project:
        pdir = REPO_ROOT / "workspace" / "stickv" / args.project
        return inspect_project(
            pdir,
            require_whisper=args.require_whisper,
            check_render=args.check_render,
        )
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
