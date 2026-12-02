"""AI Vision Director: Contact Sheet có mốc giây, Gemini 3.1 Flash Lite & PacingGovernor."""

from __future__ import annotations

import base64
import io
import json
import logging
import math
import re
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw

from hbt.config import REPO_ROOT, _read_env_file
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
from hbt.viralls.ingest import fetch_reference_snippets
from hbt.viralls.models import (
    MAX_FREEZE_CALLOUT_BEATS,
    MAX_INTENSITY_FIVE_BEATS,
    STRONG_IMPACT_FX,
    VIRALLS_AI_MODEL,
    BeatRole,
    CalloutRevealMode,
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
_FORBIDDEN_TECH_TOKEN_RE = re.compile(
    r"(?i)\b(?:"
    r"myth_reveal|shock_twist|dramatic_narration|smart_blur|headline_frame|"
    r"freeze_red_callout|punch_zoom_shake|slow_push_in|slow_mo_twist|"
    r"tease_then_reveal|direct_highlight|pause_listen"
    r")\b"
)
_DEFAULT_CALLOUT_BANNED_RE = re.compile(r"(?i)^điểm\s*mấu\s*chốt[!.]*$")


def _trim_on_word_boundary(text: str, max_chars: int) -> str:
    """Cắt ngắn văn bản theo ranh giới từ, không bao giờ cắt ngang nửa từ."""
    clean = " ".join((text or "").split()).strip()
    if len(clean) <= max_chars:
        return clean
    cut = clean[: max_chars - 1].rsplit(" ", 1)[0].strip()
    if len(cut) < max(8, max_chars // 3):
        cut = clean[:max_chars].strip()
    return cut.rstrip(" ,;:-")


def _strip_forbidden_tech_tokens(text: str) -> str:
    """Loại bỏ hoàn toàn raw enum kỹ thuật (`myth_reveal`...) khỏi lời đọc / callout."""
    cleaned = _FORBIDDEN_TECH_TOKEN_RE.sub("", text or "")
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    return " ".join(cleaned.split()).strip(" -:;,")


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
    cleaned = strip_voice_noise(_strip_forbidden_tech_tokens(voice or ""))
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
    source_has_speech: bool = False,
    mute_source_on_vo: bool = False,
    callout_reveal_mode: CalloutRevealMode | None = None,
) -> tuple[list[VirallsBeat], str]:
    """Hậu kiểm bắt buộc: kẹp biên giây, tắt vọng tiếng gốc, lọc enum & khóa PacingGovernor."""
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
        if callout_reveal_mode == "off" and impact_fx == "freeze_red_callout":
            impact_fx = "slow_push_in"

        s, e = _clamp_beat_span(
            float(data.get("src_start") or 0.0),
            float(data.get("src_end") or min(dur, 2.0)),
            dur,
        )
        voice = _normalize_beat_voice(str(data.get("voice") or ""), audio_mode)

        # Chống vọng tiếng gốc: beat có lời đọc mặc định tắt âm nguồn
        if audio_mode == "low" and voice.strip() and (source_has_speech or mute_source_on_vo):
            audio_mode = "mute"

        try:
            offset_ratio = max(0.0, min(1.0, float(data.get("impact_offset_ratio") or 0.65)))
        except (TypeError, ValueError):
            offset_ratio = 0.65

        raw_callout = _strip_forbidden_tech_tokens(str(data.get("callout_text") or ""))
        if _DEFAULT_CALLOUT_BANNED_RE.match(raw_callout):
            raw_callout = ""
        callout: str | None = raw_callout or None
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
    *,
    callout_reveal_mode: CalloutRevealMode = "tease_then_reveal",
) -> dict[str, Any]:
    """Fallback cục bộ sạch (0 raw enum, 0 cắt nửa từ, 0 nhãn chữ thừa, 100% mute nền)."""
    _ = tone
    raw_title = (source_meta.original_title or "Câu chuyện đáng chú ý").strip()
    short_title = _trim_on_word_boundary(raw_title, 44)
    headline = _trim_on_word_boundary(raw_title, 52).upper() or "SỰ THẬT ĐẰNG SAU VIDEO NÀY"
    dur = max(4.0, duration_sec)
    seg = dur / 5.0
    use_callout = callout_reveal_mode != "off"
    beats = [
        {
            "id": "b01",
            "beat_role": "hook",
            "intensity": 5,
            "src_start": round(max(0.0, dur * 0.60), 2),
            "src_end": round(min(dur, max(dur * 0.60 + 1.8, dur * 0.85)), 2),
            "voice": f"Khoan đã, bạn có thấy điều bất thường trong {short_title} không?",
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
            "voice": "Thoạt nhìn khung cảnh mở đầu dễ khiến nhiều người hiểu nhầm.",
            "orig_audio_mode": "mute",
            "impact_fx": "none",
            "focus_xy": [0.5, 0.5],
        },
        {
            "id": "b03",
            "beat_role": "build",
            "intensity": 4,
            "src_start": round(seg, 2),
            "src_end": round(seg * 2.5, 2),
            "voice": "Hãy để ý kỹ vị trí vừa được khoanh lại trong khung hình này.",
            "orig_audio_mode": "mute",
            "impact_fx": "freeze_red_callout" if use_callout else "slow_push_in",
            "focus_xy": [0.52, 0.46],
            "callout_text": None,
            "sfx_query": "whoosh impact",
        },
        {
            "id": "b04",
            "beat_role": "twist",
            "intensity": 5,
            "src_start": round(seg * 2.5, 2),
            "src_end": round(seg * 4.0, 2),
            "voice": "Hóa ra sự thật thực tế lại khác hẳn so với suy đoán ban đầu.",
            "orig_audio_mode": "mute",
            "impact_fx": "slow_mo_twist",
            "focus_xy": [0.54, 0.44],
        },
        {
            "id": "b05",
            "beat_role": "payoff",
            "intensity": 3,
            "src_start": round(seg * 4.0, 2),
            "src_end": round(dur, 2),
            "voice": "Bạn nghĩ sao về cú bẻ lái này, để lại bình luận nhé.",
            "orig_audio_mode": "mute",
            "impact_fx": "none",
            "focus_xy": [0.5, 0.5],
        },
    ]
    return {
        "headline_text": headline,
        "thumbnail_hook": "SỰ THẬT BẤT NGỜ",
        "hero_beat_id": "b03" if use_callout else "b04",
        "beats": beats,
    }


def _resolve_viralls_gemini_key(api_key: str | None = None) -> str:
    direct = (api_key or "").strip()
    if direct:
        return direct
    loaded = load_gemini_api_key()
    if is_valid_gemini_api_key(loaded):
        return loaded
    env_fallback = _read_env_file(REPO_ROOT / ".env").get("GEMINI_API_KEY", "").strip()
    return env_fallback or loaded


def _encode_contact_sheet_b64(contact_sheet_path: Path) -> str:
    raw = contact_sheet_path.read_bytes()
    if len(raw) <= 550_000:
        return base64.b64encode(raw).decode("ascii")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=76, optimize=True)
            data = buf.getvalue()
            if len(data) <= 1_200_000:
                return base64.b64encode(data).decode("ascii")
            buf2 = io.BytesIO()
            rgb.save(buf2, format="JPEG", quality=65, optimize=True)
            return base64.b64encode(buf2.getvalue()).decode("ascii")
    except Exception:
        return base64.b64encode(raw).decode("ascii")


def _call_gemini_vision_director(
    contact_sheet_path: Path,
    source_meta: SourceMeta,
    duration_sec: float,
    tone: str,
    transcript: str,
    *,
    context_notes: str = "",
    reference_snippets: str = "",
    callout_reveal_mode: CalloutRevealMode = "tease_then_reveal",
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Gửi Multimodal Vision lên `gemini-3.1-flash-lite` (retry 1 lần khi chập chờn)."""
    key = _resolve_viralls_gemini_key(api_key)
    if not is_valid_gemini_api_key(key):
        raise GeminiClientError(
            "Chưa cấu hình hoặc GEMINI_API_KEY không hợp lệ trong .env.",
            status_code=401,
            reason="invalid_or_missing_api_key",
        )

    image_b64 = _encode_contact_sheet_b64(contact_sheet_path)
    tone_guide = _TONE_GUIDES.get(tone, _TONE_GUIDES["shock_twist"])

    if callout_reveal_mode == "tease_then_reveal":
        callout_guide = (
            "CHIẾN LƯỢC VÒNG KHOANH ĐỎ (`tease_then_reveal`):\n"
            "- Ở nửa đầu/giữa video (trong 50% đầu thời lượng, ở beat `hook` hoặc `build`): "
            "nếu trên Contact Sheet có chi tiết manh mối quan trọng (nhân vật, vật thể...), "
            'hãy đặt TỐI ĐA 1 beat `impact_fx: "freeze_red_callout"` với `"callout_text": ""` '
            "(VÒNG TRÒN ĐỎ TRƠN KHÔNG CHỮ) và `focus_xy` trỏ ĐÚNG tọa độ `[x, y]` của manh mối đó; "
            "lời đọc ở beat này chỉ gợi tò mò để người xem tự soi mà CHƯA nói đáp án ngay.\n"
            "- Ở khúc gần cuối (`twist` hoặc `payoff`, khoảng 70–90% video): "
            'BẮT BUỘC giải mã thẳng sự thật cụ thể ("hóa ra là...") gắn trực tiếp với manh mối '
            "đã khoanh trước đó, đối chiếu rõ tưởng tượng ban đầu vs. thực tế."
        )
    elif callout_reveal_mode == "direct_highlight":
        callout_guide = (
            "CHIẾN LƯỢC VÒNG KHOANH ĐỎ (`direct_highlight`):\n"
            '- Đặt TỐI ĐA 1 beat `impact_fx: "freeze_red_callout"` với `"callout_text": ""` '
            "(VÒNG TRÒN ĐỎ TRƠN KHÔNG CHỮ) tại khoảnh khắc lật mở sự thật (`impact`/`twist`), "
            "kèm `focus_xy` trỏ chính xác vào điểm mấu chốt."
        )
    else:
        callout_guide = (
            "CHIẾN LƯỢC KHUNG HÌNH (`off`): "
            "KHÔNG dùng `freeze_red_callout`; chỉ dùng `slow_push_in`, `punch_zoom_shake` "
            "hoặc `slow_mo_twist`."
        )

    prompt = (
        "Bạn là AI Vision Director cho kênh video ngắn tiếng Việt Hay Biết Tuốt (HBT).\n"
        "Ảnh đính kèm là Contact Sheet trích đều từ video nguồn, mỗi khung hình có nhãn "
        "mốc giây `[MM:SS.s]` ở góc trên-trái.\n"
        f"- Tiêu đề gốc: {source_meta.original_title or 'Không rõ'}\n"
        f"- Kênh gốc: {source_meta.channel_name or source_meta.channel_handle or 'Không rõ'}\n"
        f"- Thời lượng video nguồn: {duration_sec:.2f} giây "
        f"(mọi `src_start`, `src_end` BẮT BUỘC nằm trong [0.0, {duration_sec:.2f}])\n"
        f"- Giọng điệu ({tone}): {tone_guide}\n"
        f"- Lời thoại / Transcript nguồn:\n{transcript[:1800] if transcript else '(không có)'}\n"
        f"- Ghi chú sự thật / Ngữ cảnh bổ sung của biên tập viên:\n"
        f"{context_notes.strip()[:1200] if context_notes.strip() else '(không có)'}\n"
        f"- Thông tin trích từ link tham khảo:\n"
        f"{reference_snippets.strip()[:1500] if reference_snippets.strip() else '(không có)'}\n\n"
        f"{callout_guide}\n\n"
        "LUẬT CỨNG BẮT BUỘC:\n"
        "1. Chia kịch bản thành **5 đến 10 beats** có mốc `[src_start, src_end]` thật đọc "
        "từ nhãn `[MM:SS.s]` trên ảnh (độ dài mỗi beat >= 0.8s).\n"
        '2. Cho phép đảo `2.0–3.0s` cao trào nhất lên làm Beat 1 (`beat_role: "hook"`).\n'
        '3. MẶC ĐỊNH MỌI BEAT CÓ LỜI ĐỌC PHẢI ĐẶT `orig_audio_mode: "mute"` '
        "để tuyệt đối không vọng tiếng nguồn. "
        'Chỉ đặt `orig_audio_mode: "pause_listen"` (và `voice: ""`) nếu giữ thoại đắt giá.\n'
        "4. CẤM TUYỆT ĐỐI văn mẫu sáo rỗng như 'ban đầu mọi thứ trông hoàn toàn bình thường', "
        "'chi tiết quan trọng bắt đầu lộ rõ', 'cả cộng đồng phải soi đi soi lại', "
        "'ĐIỂM MẤU CHỐT', hay tên biến kỹ thuật tiếng Anh (`myth_reveal`, `shock_twist`...) "
        "trong `voice` hoặc `callout_text`.\n"
        "5. Luật PacingGovernor: tối đa 2 beat `intensity == 5`, tối đa 1 beat "
        '`impact_fx == "freeze_red_callout"`, không đặt 2 beat `impact_fx` mạnh liên tiếp; '
        '`callout_text` của vòng khoanh đỏ để `""` (trống, chỉ vẽ vòng đỏ trơn).\n'
        "6. Trả về đúng JSON object:\n"
        "{\n"
        '  "headline_text": "TIÊU ĐỀ IN HOA NGẮN GỌN <= 55 KÝ TỰ",\n'
        '  "thumbnail_hook": "2-5 TỪ CLICKBAIT SẠCH (VD: SỰ THẬT PHÍA SAU)",\n'
        '  "hero_beat_id": "b04",\n'
        '  "beats": [\n'
        "    {\n"
        '      "id": "b01",\n'
        '      "beat_role": "hook|setup|build|tension|impact|twist|payoff|reaction|outro",\n'
        '      "intensity": 1..5,\n'
        '      "src_start": 0.0,\n'
        '      "src_end": 2.5,\n'
        '      "voice": "Lời thuyết minh tiếng Việt cụ thể bám sát hình & sự thật",\n'
        '      "orig_audio_mode": "mute|pause_listen",\n'
        '      "impact_fx": "none|slow_push_in|punch_zoom_shake|'
        'freeze_red_callout|slow_mo_twist",\n'
        '      "impact_offset_ratio": 0.65,\n'
        '      "focus_xy": [0.5, 0.5],\n'
        '      "callout_text": "",\n'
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
    last_exc: Exception | None = None

    with httpx.Client(timeout=60.0, transport=transport) as client:
        for attempt in range(2):
            try:
                resp = client.post(url, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_exc = GeminiClientError(
                    f"Lỗi kết nối/timeout Gemini Vision ({exc.__class__.__name__}: {exc})",
                    reason="network_error",
                )
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                raise last_exc from exc

            if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(1.0)
                continue

            if resp.status_code >= 400:
                raise GeminiClientError(
                    f"Gemini Vision trả HTTP {resp.status_code}: {resp.text[:240]}",
                    status_code=resp.status_code,
                    reason="http_error",
                )

            try:
                data = resp.json()
                candidates = data.get("candidates") or []
                parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
                raw_text = "".join(str(p.get("text", "")) for p in parts).strip()
                if not raw_text:
                    raise GeminiClientError(
                        "Gemini Vision không trả nội dung văn bản", reason="invalid_response"
                    )
                parsed = json.loads(_extract_json_text(raw_text))
                if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
                    parsed = parsed[0]
                if not isinstance(parsed, dict):
                    raise GeminiClientError(
                        "Gemini Vision không trả JSON object", reason="invalid_response"
                    )
                return parsed
            except (GeminiClientError, json.JSONDecodeError, ValueError) as exc:
                last_exc = (
                    exc
                    if isinstance(exc, GeminiClientError)
                    else GeminiClientError(
                        f"Gemini Vision trả JSON lỗi ({exc})", reason="invalid_response"
                    )
                )
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                raise last_exc from exc

    assert last_exc is not None
    raise last_exc


def generate_viralls_script(
    source_path: Path,
    source_meta: SourceMeta,
    tone: str = "shock_twist",
    transcript: str = "",
    *,
    contact_sheet_path: Path | None = None,
    context_notes: str = "",
    reference_urls: Sequence[str] = (),
    callout_reveal_mode: CalloutRevealMode = "tease_then_reveal",
    mute_source_on_vo: bool = True,
    reuse_existing_contact_sheet: bool = False,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
    reference_transport: httpx.BaseTransport | None = None,
    allow_offline_fallback: bool = False,
) -> VirallsScriptResult:
    """Trích/dùng lại Contact Sheet -> Gemini 3.1 Flash Lite Vision -> `sanitize_viralls_beats`."""
    src = Path(source_path)
    default_cs = (
        src.parent.parent / "contact_sheet.jpg"
        if src.parent.name == "build"
        else src.with_name("contact_sheet.jpg")
    )
    cs_path = Path(contact_sheet_path) if contact_sheet_path is not None else default_cs
    if reuse_existing_contact_sheet and cs_path.is_file():
        with Image.open(cs_path) as existing_im:
            cs_w, cs_h = existing_im.size
        cs_meta = ContactSheetMeta(
            image_path=cs_path,
            width=cs_w,
            height=cs_h,
            cols=6 if cs_w >= 1400 else 4,
            rows=4,
            frame_count=16,
            duration_sec=round(float(source_meta.duration_sec or 15.0), 3),
            timestamps_sec=[],
        )
    else:
        cs_meta = extract_timestamped_contact_sheet(src, cs_path, max_frames=24)

    duration_sec = float(source_meta.duration_sec or cs_meta.duration_sec or 5.0)
    eff_transcript = (transcript or source_meta.transcript or "").strip()
    eff_notes = (context_notes or source_meta.context_notes or "").strip()
    eff_refs = list(reference_urls) if reference_urls else list(source_meta.reference_urls or [])
    ref_snippets = fetch_reference_snippets(eff_refs, transport=reference_transport)

    used_fallback = False
    fallback_reason = ""
    try:
        raw_script = _call_gemini_vision_director(
            cs_meta.image_path,
            source_meta,
            duration_sec,
            tone,
            eff_transcript,
            context_notes=eff_notes,
            reference_snippets=ref_snippets,
            callout_reveal_mode=callout_reveal_mode,
            api_key=api_key,
            transport=transport,
        )
    except Exception as exc:
        if not allow_offline_fallback:
            raise
        used_fallback = True
        fallback_reason = f"{exc.__class__.__name__}: {exc}"
        logger.warning("Gemini Vision Director rơi về fallback (%s)", fallback_reason)
        raw_script = _offline_fallback_script(
            source_meta, duration_sec, tone, callout_reveal_mode=callout_reveal_mode
        )

    raw_beats = raw_script.get("beats") or []
    sanitized, resolved_hero = sanitize_viralls_beats(
        raw_beats,
        duration_sec,
        hero_beat_id=str(raw_script.get("hero_beat_id") or ""),
        source_has_speech=source_meta.source_has_speech,
        mute_source_on_vo=mute_source_on_vo,
        callout_reveal_mode=callout_reveal_mode,
    )
    bounded = _ensure_beat_count_5_to_10(sanitized, duration_sec)
    final_beats, final_hero = sanitize_viralls_beats(
        bounded,
        duration_sec,
        hero_beat_id=resolved_hero,
        source_has_speech=source_meta.source_has_speech,
        mute_source_on_vo=mute_source_on_vo,
        callout_reveal_mode=callout_reveal_mode,
    )

    headline = (
        _strip_forbidden_tech_tokens(
            str(raw_script.get("headline_text") or source_meta.original_title or "VIDEO VIRALLS")
        )
        .strip()
        .upper()
    )
    hook_words = (
        _strip_forbidden_tech_tokens(str(raw_script.get("thumbnail_hook") or "SỰ THẬT BẤT NGỜ"))
        .strip()
        .upper()
        .split()
    )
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
        fallback_reason=fallback_reason,
    )
