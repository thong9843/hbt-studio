"""AI Vision Director: Contact Sheet có mốc giây, Gemini 3.1 Flash Lite & PacingGovernor."""

from __future__ import annotations

import base64
import json
import logging
import math
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw

from hbt.postv.voice_normalize import normalize_postv_voice, strip_voice_noise
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, probe_media_info, run_ffmpeg_low_prio
from hbt.shared.llm.gemini import (
    GeminiClientError,
    _extract_json_text,
    build_gemini_headers,
    build_gemini_url,
    is_valid_gemini_api_key,
    load_gemini_api_key,
)
from hbt.shared.pillow_utils import load_cached_font
from hbt.viralls.models import (
    MAX_FREEZE_CALLOUT_BEATS,
    MAX_INTENSITY_FIVE_BEATS,
    STRONG_IMPACT_FX,
    VIRALLS_AI_MODEL,
    BeatRole,
    ContactSheetMeta,
    ImpactFx,
    OrigAudioMode,
    SourceMeta,
    ThumbnailConfig,
    VirallsBeat,
    VirallsScriptResult,
)

logger = logging.getLogger(__name__)

_FONT_BOLD = Path(__file__).resolve().parents[1] / "fonts" / "BeVietnamPro-Bold.ttf"
_VALID_BEAT_ROLES: frozenset[str] = frozenset(
    {"hook", "setup", "build", "tension", "impact", "twist", "payoff", "reaction", "outro"}
)
_VALID_AUDIO_MODES: frozenset[str] = frozenset({"mute", "low", "pause_listen"})
_VALID_IMPACT_FX: frozenset[str] = frozenset(
    {"none", "slow_push_in", "punch_zoom_shake", "freeze_red_callout", "slow_mo_twist"}
)

_TONE_GUIDES: dict[str, str] = {
    "shock_twist": (
        "Giọng kể lố hài hước, nhịp nhanh, đảo 2.0–3.0s cao trào nhất lên làm Beat 1 (hook), "
        "dồn kịch tính rồi tung cú lật bất ngờ."
    ),
    "myth_reveal": (
        "Giọng giải mã bí mật đằng sau clip, đặt câu hỏi nghi vấn ngay Beat 1 "
        "rồi bóc tách từng chi tiết."
    ),
    "dramatic_narration": (
        "Giọng tường thuật kịch tính như phim tài liệu ngắn, nhấn mạnh bước ngoặt cảm xúc."
    ),
}


def _format_timestamp_badge(seconds: float) -> str:
    """Định dạng nhãn mốc giây `[MM:SS.s]` để AI Vision đọc chính xác tuyệt đối."""
    sec = max(0.0, float(seconds))
    mins = int(sec // 60)
    rem = sec - mins * 60
    return f"[{mins:02d}:{rem:04.1f}]"


def extract_timestamped_contact_sheet(
    video_path: Path,
    out_path: Path,
    max_frames: int = 24,
) -> ContactSheetMeta:
    """Rút đều 16–24 khung hình, vẽ nhãn `[MM:SS.s]` góc trên-trái và ghép ảnh lưới `<= 1600px`."""
    src = Path(video_path)
    if not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy video nguồn: {src}")

    info = probe_media_info(src)
    duration_sec = info.duration_s if info.duration_s > 0.0 else 5.0
    cap = max(1, min(24, int(max_frames)))
    if cap >= 16:
        frame_count = min(cap, max(16, min(24, int(round(duration_sec)))))
    else:
        frame_count = cap

    cols = 6 if frame_count > 16 else 4
    tile_w = 240 if cols == 6 else 320  # 6*240=1440px <= 1600px; 4*320=1280px <= 1600px
    rows = max(1, math.ceil(frame_count / cols))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="viralls_cs_") as tmp:
        tmp_dir = Path(tmp)
        fps_val = frame_count / max(duration_sec, 0.25)
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(src),
                "-vf",
                f"fps={fps_val:.5f}:start_time=0,scale={tile_w}:-2:flags=lanczos",
                "-frames:v",
                str(frame_count),
                str(tmp_dir / "frame_%03d.png"),
            ],
            timeout=90.0,
        )
        extracted = sorted(tmp_dir.glob("frame_*.png"))
        if not extracted:
            raise RuntimeError(f"FFmpeg không trích được khung hình nào từ {src}")

        actual_count = len(extracted)
        rows = max(1, math.ceil(actual_count / cols))
        with Image.open(extracted[0]) as sample:
            tile_h = max(64, sample.height)

        sheet_w = cols * tile_w
        sheet_h = rows * tile_h
        canvas = Image.new("RGB", (sheet_w, sheet_h), (11, 13, 18))
        font = load_cached_font(_FONT_BOLD if _FONT_BOLD.is_file() else None, 15)

        timestamps: list[float] = []
        denom = max(1, actual_count - 1)
        for idx, frame_file in enumerate(extracted):
            ts = round((idx / denom) * duration_sec if actual_count > 1 else 0.0, 2)
            timestamps.append(ts)
            badge = _format_timestamp_badge(ts)

            with Image.open(frame_file) as im:
                tile = im.convert("RGB")
                if tile.size != (tile_w, tile_h):
                    tile = tile.resize((tile_w, tile_h), Image.Resampling.LANCZOS)

                draw = ImageDraw.Draw(tile)
                bbox = draw.textbbox((0, 0), badge, font=font)
                tw = max(1, bbox[2] - bbox[0])
                th = max(1, bbox[3] - bbox[1])
                pad_x, pad_y = 6, 4
                draw.rounded_rectangle(
                    (6, 6, 6 + tw + pad_x * 2, 6 + th + pad_y * 2),
                    radius=5,
                    fill=(11, 13, 18),
                    outline=(250, 204, 21),
                    width=1,
                )
                draw.text((6 + pad_x, 6 + pad_y - 1), badge, font=font, fill=(250, 204, 21))

                col_i = idx % cols
                row_i = idx // cols
                canvas.paste(tile, (col_i * tile_w, row_i * tile_h))

        canvas.save(out, format="JPEG", quality=85, optimize=True)
        canvas.close()

    return ContactSheetMeta(
        image_path=out,
        width=sheet_w,
        height=sheet_h,
        cols=cols,
        rows=rows,
        frame_count=actual_count,
        duration_sec=round(duration_sec, 3),
        timestamps_sec=timestamps,
    )


def _normalize_beat_voice(voice: str, audio_mode: OrigAudioMode) -> str:
    if audio_mode == "pause_listen":
        return ""
    cleaned = strip_voice_noise(voice or "")
    return normalize_postv_voice(cleaned).strip()


def _clamp_beat_span(src_start: float, src_end: float, duration_sec: float) -> tuple[float, float]:
    """Kẹp `[src_start, src_end]` trong `[0.0, duration_sec]` với độ dài tối thiểu `0.8s`."""
    dur = max(0.1, float(duration_sec))
    min_len = min(0.8, dur)

    s = float(src_start)
    e = float(src_end)
    if e < s:
        s, e = e, s

    s = max(0.0, min(s, max(0.0, dur - min_len)))
    e = max(s + min_len, min(e, dur))
    if e > dur:
        e = dur
        s = max(0.0, e - min_len)
    return (round(s, 2), round(e, 2))


def sanitize_viralls_beats(
    beats: Sequence[VirallsBeat | dict[str, Any]],
    duration_sec: float,
    *,
    hero_beat_id: str | None = None,
) -> tuple[list[VirallsBeat], str]:
    """Hậu kiểm bắt buộc: kẹp biên giây, chuẩn hóa tiếng Việt & khóa trần PacingGovernor."""
    dur = max(0.1, float(duration_sec))
    cleaned: list[VirallsBeat] = []

    for idx, raw in enumerate(beats):
        data = raw.model_dump() if isinstance(raw, VirallsBeat) else dict(raw)
        bid = str(data.get("id") or f"b{idx + 1:02d}").strip() or f"b{idx + 1:02d}"

        role_raw = str(data.get("beat_role") or ("hook" if idx == 0 else "build")).strip().lower()
        role: BeatRole = role_raw if role_raw in _VALID_BEAT_ROLES else "build"  # type: ignore[assignment]

        try:
            intensity = max(1, min(5, int(data.get("intensity") or 2)))
        except (TypeError, ValueError):
            intensity = 2

        mode_raw = str(data.get("orig_audio_mode") or "mute").strip().lower()
        audio_mode: OrigAudioMode = (
            mode_raw if mode_raw in _VALID_AUDIO_MODES else "mute"  # type: ignore[assignment]
        )

        fx_raw = str(data.get("impact_fx") or "none").strip().lower()
        impact_fx: ImpactFx = fx_raw if fx_raw in _VALID_IMPACT_FX else "none"  # type: ignore[assignment]

        s, e = _clamp_beat_span(
            float(data.get("src_start") or 0.0),
            float(data.get("src_end") or min(dur, 2.0)),
            dur,
        )
        voice = _normalize_beat_voice(str(data.get("voice") or ""), audio_mode)

        try:
            offset_ratio = max(0.0, min(1.0, float(data.get("impact_offset_ratio") or 0.65)))
        except (TypeError, ValueError):
            offset_ratio = 0.65

        callout = str(data.get("callout_text") or "").strip() or None
        if impact_fx != "freeze_red_callout":
            callout = None if impact_fx == "none" else callout

        sfx_query = str(data.get("sfx_query") or "").strip() or None
        cleaned.append(
            VirallsBeat(
                id=bid,
                beat_role=role,
                intensity=intensity,
                src_start=s,
                src_end=e,
                voice=voice,
                orig_audio_mode=audio_mode,
                impact_fx=impact_fx,
                impact_offset_ratio=round(offset_ratio, 2),
                focus_xy=data.get("focus_xy") or (0.5, 0.5),
                callout_text=callout,
                sfx_query=sfx_query,
            )
        )

    if not cleaned:
        return [], ""

    # 1. Trần PacingGovernor: tối đa 1 beat `freeze_red_callout` (ưu tiên climax/twist/impact)
    freeze_indices = [i for i, b in enumerate(cleaned) if b.impact_fx == "freeze_red_callout"]
    if len(freeze_indices) > MAX_FREEZE_CALLOUT_BEATS:

        def _freeze_priority(i: int) -> tuple[int, int, int]:
            b = cleaned[i]
            role_score = (
                2
                if b.beat_role in ("impact", "twist", "payoff")
                else (1 if b.beat_role == "hook" else 0)
            )
            return (role_score, b.intensity, -i)

        keep_freeze = max(freeze_indices, key=_freeze_priority)
        for i in freeze_indices:
            if i != keep_freeze:
                cleaned[i] = cleaned[i].model_copy(
                    update={"impact_fx": "slow_push_in", "callout_text": None}
                )

    # 2. Cấm 2 beat liên tiếp cùng có `impact_fx` mạnh (`punch_zoom_shake` / `freeze_red_callout`)
    for i in range(1, len(cleaned)):
        prev_fx = cleaned[i - 1].impact_fx
        curr_fx = cleaned[i].impact_fx
        if prev_fx in STRONG_IMPACT_FX and curr_fx in STRONG_IMPACT_FX:
            if curr_fx == "freeze_red_callout" and prev_fx != "freeze_red_callout":
                cleaned[i - 1] = cleaned[i - 1].model_copy(update={"impact_fx": "slow_push_in"})
            else:
                cleaned[i] = cleaned[i].model_copy(
                    update={"impact_fx": "slow_push_in", "callout_text": None}
                )

    # 3. Trần PacingGovernor: tối đa 2 beat `intensity == 5` (ưu tiên hook + climax/freeze)
    five_indices = [i for i, b in enumerate(cleaned) if b.intensity == 5]
    if len(five_indices) > MAX_INTENSITY_FIVE_BEATS:

        def _five_priority(i: int) -> tuple[int, int, int, int]:
            b = cleaned[i]
            is_freeze = 1 if b.impact_fx == "freeze_red_callout" else 0
            is_climax = 1 if b.beat_role in ("hook", "impact", "twist", "payoff") else 0
            is_strong = 1 if b.impact_fx in STRONG_IMPACT_FX else 0
            return (is_freeze, is_climax, is_strong, -i)

        keep_five = set(
            sorted(five_indices, key=_five_priority, reverse=True)[:MAX_INTENSITY_FIVE_BEATS]
        )
        for i in five_indices:
            if i not in keep_five:
                cleaned[i] = cleaned[i].model_copy(update={"intensity": 4})

    # 4. Bảo đảm `hero_beat_id` trỏ đúng vào 1 beat hợp lệ
    id_set = {b.id for b in cleaned}
    resolved_hero = (hero_beat_id or "").strip()
    if resolved_hero not in id_set:
        freeze_beat = next((b for b in cleaned if b.impact_fx == "freeze_red_callout"), None)
        if freeze_beat is not None:
            resolved_hero = freeze_beat.id
        else:
            climax_beat = max(
                cleaned,
                key=lambda b: (
                    1 if b.beat_role in ("impact", "twist", "payoff") else 0,
                    b.intensity,
                ),
            )
            resolved_hero = climax_beat.id

    return cleaned, resolved_hero


def _ensure_beat_count_5_to_10(
    beats: list[VirallsBeat],
    duration_sec: float,
) -> list[VirallsBeat]:
    """Đảm bảo danh sách beat nằm trong `[5, 10]` không làm méo mốc giây."""
    if not beats:
        return []
    out = list(beats[:10])
    while len(out) < 5 and len(out) > 0:
        longest_idx = max(range(len(out)), key=lambda i: out[i].src_end - out[i].src_start)
        target = out[longest_idx]
        span = target.src_end - target.src_start
        if span < 1.6 and duration_sec >= 4.0:
            # Nếu beat hiện tại quá hẹp, mở rộng nhẹ sang phần còn lại của clip rồi chia đôi
            break
        mid = round((target.src_start + target.src_end) / 2.0, 2)
        first = target.model_copy(update={"src_end": mid})
        second = target.model_copy(
            update={
                "id": f"b{len(out) + 1:02d}",
                "beat_role": "build",
                "src_start": mid,
                "impact_fx": "none",
                "intensity": min(3, target.intensity),
            }
        )
        out[longest_idx : longest_idx + 1] = [first, second]
    # Đánh lại id gọn gàng nếu thiếu
    if len(out) < 5:
        step = round(max(0.8, duration_sec / 5.0), 2)
        rebuilt: list[VirallsBeat] = []
        roles: tuple[BeatRole, ...] = ("hook", "setup", "build", "impact", "payoff")
        for i in range(5):
            src = out[i] if i < len(out) else out[-1]
            s = round(min(max(0.0, duration_sec - 0.8), i * step), 2)
            e = round(min(duration_sec, max(s + 0.8, (i + 1) * step)), 2)
            rebuilt.append(
                src.model_copy(
                    update={
                        "id": f"b{i + 1:02d}",
                        "beat_role": roles[i],
                        "src_start": s,
                        "src_end": e,
                        "impact_fx": "punch_zoom_shake"
                        if i == 0
                        else ("freeze_red_callout" if i == 3 else "none"),
                        "intensity": 5 if i in (0, 3) else 3,
                    }
                )
            )
        return rebuilt
    return out


def _offline_fallback_script(
    source_meta: SourceMeta,
    duration_sec: float,
    tone: str,
) -> dict[str, Any]:
    """Fallback cục bộ khi thiếu API key hoặc tắt gọi mạng (chỉ dùng khi được cho phép)."""
    title = (source_meta.original_title or "KHOẢNH KHẮC KHÓ TIN").strip()
    dur = max(4.0, duration_sec)
    seg = dur / 5.0
    beats = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 5,
            "src_start": round(max(0.0, dur * 0.60), 2),
            "src_end": round(min(dur, max(dur * 0.60 + 1.8, dur * 0.85)), 2),
            "voice": "Khoan đã, bạn có chắc mình vừa nhìn thấy đúng thứ diễn ra ở đây không?",
            "orig_audio_mode": "mute",
            "impact_fx": "punch_zoom_shake",
            "focus_xy": [0.5, 0.45],
            "sfx_query": "vine boom",
        },
        {
            "id": "b02",
            "beat_role": "setup",
            "intensity": 2,
            "src_start": 0.0,
            "src_end": round(seg, 2),
            "voice": f"Ban đầu mọi thứ trong {title[:40]} trông hoàn toàn bình thường.",
            "orig_audio_mode": "low",
            "impact_fx": "none",
            "focus_xy": [0.5, 0.5],
        },
        {
            "id": "b03",
            "beat_role": "build",
            "intensity": 3,
            "src_start": round(seg, 2),
            "src_end": round(seg * 2.5, 2),
            "voice": "Nhưng chỉ vài giây sau, chi tiết quan trọng bắt đầu lộ rõ.",
            "orig_audio_mode": "low",
            "impact_fx": "slow_push_in",
            "focus_xy": [0.52, 0.46],
        },
        {
            "id": "b04",
            "beat_role": "impact",
            "intensity": 5,
            "src_start": round(seg * 2.5, 2),
            "src_end": round(seg * 4.0, 2),
            "voice": "Và đây chính là khoảnh khắc khiến cả cộng đồng phải soi đi soi lại.",
            "orig_audio_mode": "mute",
            "impact_fx": "freeze_red_callout",
            "focus_xy": [0.54, 0.44],
            "callout_text": "ĐIỂM MẤU CHỐT",
            "sfx_query": "whoosh impact",
        },
        {
            "id": "b05",
            "beat_role": "payoff",
            "intensity": 3,
            "src_start": round(seg * 4.0, 2),
            "src_end": round(dur, 2),
            "voice": f"Còn bạn nghĩ sao về tình huống kiểu {tone} này, bình luận bên dưới nhé.",
            "orig_audio_mode": "low",
            "impact_fx": "none",
            "focus_xy": [0.5, 0.5],
        },
    ]
    return {
        "headline_text": title[:48].upper() or "SỰ THẬT ĐẰNG SAU VIDEO NÀY",
        "thumbnail_hook": "SỰ THẬT KHÓ TIN",
        "hero_beat_id": "b04",
        "beats": beats,
    }


def _call_gemini_vision_director(
    contact_sheet_path: Path,
    source_meta: SourceMeta,
    duration_sec: float,
    tone: str,
    transcript: str,
    *,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Gửi đúng 1 request Multimodal Vision lên `gemini-3.1-flash-lite`."""
    key = (api_key or "").strip() or load_gemini_api_key()
    if not is_valid_gemini_api_key(key):
        raise GeminiClientError(
            "Chưa cấu hình hoặc GEMINI_API_KEY không hợp lệ trong .env.",
            status_code=401,
            reason="invalid_or_missing_api_key",
        )

    image_b64 = base64.b64encode(contact_sheet_path.read_bytes()).decode("ascii")
    tone_guide = _TONE_GUIDES.get(tone, _TONE_GUIDES["shock_twist"])

    prompt = (
        "Bạn là AI Vision Director cho kênh video ngắn tiếng Việt Hay Biết Tuốt (HBT).\n"
        "Ảnh đính kèm là Contact Sheet trích đều từ video nguồn, mỗi khung hình có nhãn "
        "mốc giây `[MM:SS.s]` ở góc trên-trái.\n"
        f"- Tiêu đề gốc: {source_meta.original_title or 'Không rõ'}\n"
        f"- Kênh gốc: {source_meta.channel_name or source_meta.channel_handle or 'Không rõ'}\n"
        f"- Thời lượng video nguồn: {duration_sec:.2f} giây "
        f"(mọi `src_start`, `src_end` BẮT BUỘC nằm trong [0.0, {duration_sec:.2f}])\n"
        f"- Giọng điệu ({tone}): {tone_guide}\n"
        f"- Transcript / mô tả gốc: {transcript[:1200] if transcript else '(không có)'}\n\n"
        "YÊU CẦU:\n"
        "1. Chia kịch bản thành **5 đến 10 beats** có mốc `[src_start, src_end]` thật đọc "
        "từ nhãn `[MM:SS.s]` trên ảnh (độ dài mỗi beat >= 0.8s).\n"
        "2. Cho phép đảo `2.0–3.0s` cao trào nhất lên làm Beat 1 "
        '(`beat_role: "hook"`) để câu giữ chân 3 giây đầu.\n'
        '3. Có thể chèn tối đa 1 beat `orig_audio_mode: "pause_listen"` '
        '(để `voice: ""`) nếu có khoảnh khắc âm thanh/thoại gốc đắt giá.\n'
        "4. Chọn chính xác `focus_xy` `[x, y]` trong `[0.0, 1.0]` "
        "trỏ vào tâm vật thể/nhân vật chính.\n"
        "5. Luật PacingGovernor: tối đa 2 beat `intensity == 5`, tối đa 1 beat "
        '`impact_fx == "freeze_red_callout"`, không đặt 2 beat `impact_fx` mạnh liên tiếp.\n'
        "6. Trả về đúng JSON object:\n"
        "{\n"
        '  "headline_text": "TIÊU ĐỀ IN HOA NGẮN GỌN <= 55 KÝ TỰ",\n'
        '  "thumbnail_hook": "2-5 TỪ CLICKBAIT SẠCH (VD: SỰ THẬT BUGATTI)",\n'
        '  "hero_beat_id": "b04",\n'
        '  "beats": [\n'
        "    {\n"
        '      "id": "b01",\n'
        '      "beat_role": "hook|setup|build|tension|impact|twist|payoff|reaction|outro",\n'
        '      "intensity": 1..5,\n'
        '      "src_start": 0.0,\n'
        '      "src_end": 2.5,\n'
        '      "voice": "Lời thuyết minh tiếng Việt tự nhiên, không viết tắt",\n'
        '      "orig_audio_mode": "mute|low|pause_listen",\n'
        '      "impact_fx": "none|slow_push_in|punch_zoom_shake|'
        'freeze_red_callout|slow_mo_twist",\n'
        '      "impact_offset_ratio": 0.65,\n'
        '      "focus_xy": [0.5, 0.5],\n'
        '      "callout_text": "CHỮ NGẮN KHI KHOANH ĐỎ HOẶC null",\n'
        '      "sfx_query": "tên SFX tiếng Anh ngắn hoặc null"\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": "image/jpeg", "data": image_b64}},
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.45,
            "responseMimeType": "application/json",
        },
    }

    url = build_gemini_url(VIRALLS_AI_MODEL)
    headers = build_gemini_headers(key)
    with httpx.Client(timeout=45.0, transport=transport) as client:
        resp = client.post(url, json=payload, headers=headers)

    if resp.status_code >= 400:
        raise GeminiClientError(
            f"Gemini Vision trả HTTP {resp.status_code}: {resp.text[:240]}",
            status_code=resp.status_code,
            reason="http_error",
        )

    data = resp.json()
    candidates = data.get("candidates") or []
    parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
    raw_text = "".join(str(p.get("text", "")) for p in parts).strip()
    if not raw_text:
        raise GeminiClientError(
            "Gemini Vision không trả nội dung văn bản", reason="invalid_response"
        )

    parsed = json.loads(_extract_json_text(raw_text))
    if not isinstance(parsed, dict):
        raise GeminiClientError("Gemini Vision không trả JSON object", reason="invalid_response")
    return parsed


def generate_viralls_script(
    source_path: Path,
    source_meta: SourceMeta,
    tone: str = "shock_twist",
    transcript: str = "",
    *,
    contact_sheet_path: Path | None = None,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
    allow_offline_fallback: bool = False,
) -> VirallsScriptResult:
    """Trích Contact Sheet -> 1 lượt Gemini 3.1 Flash Lite Vision -> `sanitize_viralls_beats`."""
    src = Path(source_path)
    default_cs = (
        src.parent.parent / "contact_sheet.jpg"
        if src.parent.name == "build"
        else src.with_name("contact_sheet.jpg")
    )
    cs_path = Path(contact_sheet_path) if contact_sheet_path is not None else default_cs
    cs_meta = extract_timestamped_contact_sheet(src, cs_path, max_frames=24)

    duration_sec = cs_meta.duration_sec or source_meta.duration_sec or 5.0
    used_fallback = False
    try:
        raw_script = _call_gemini_vision_director(
            cs_meta.image_path,
            source_meta,
            duration_sec,
            tone,
            transcript,
            api_key=api_key,
            transport=transport,
        )
    except Exception:
        if not allow_offline_fallback:
            raise
        used_fallback = True
        raw_script = _offline_fallback_script(source_meta, duration_sec, tone)

    raw_beats = raw_script.get("beats") or []
    sanitized, resolved_hero = sanitize_viralls_beats(
        raw_beats,
        duration_sec,
        hero_beat_id=str(raw_script.get("hero_beat_id") or ""),
    )
    bounded = _ensure_beat_count_5_to_10(sanitized, duration_sec)
    final_beats, final_hero = sanitize_viralls_beats(
        bounded,
        duration_sec,
        hero_beat_id=resolved_hero,
    )

    headline = (
        str(raw_script.get("headline_text") or source_meta.original_title or "VIDEO VIRALLS")
        .strip()
        .upper()
    )
    hook_words = str(raw_script.get("thumbnail_hook") or "SỰ THẬT BẤT NGỜ").strip().upper().split()
    if len(hook_words) < 2:
        hook_words = ["SỰ", "THẬT", "BẤT", "NGỜ"]
    thumbnail_hook = " ".join(hook_words[:5])

    hero_beat = next(
        (b for b in final_beats if b.id == final_hero), final_beats[0] if final_beats else None
    )
    hero_focus = hero_beat.focus_xy if hero_beat is not None else (0.5, 0.5)

    thumb_cfg = ThumbnailConfig(
        preset="red_spotlight",
        hook_text=thumbnail_hook,
        hero_beat_id=final_hero,
        focus_xy=hero_focus,
    )

    return VirallsScriptResult(
        headline_text=headline,
        thumbnail_hook=thumbnail_hook,
        hero_beat_id=final_hero,
        beats=final_beats,
        thumbnail=thumb_cfg,
        contact_sheet=cs_meta,
        model=VIRALLS_AI_MODEL,
        used_fallback=used_fallback,
    )
