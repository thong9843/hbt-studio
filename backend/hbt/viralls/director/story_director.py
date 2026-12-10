"""Tầng 1 — Director 2-Pass Gemini (3.6 -> 3.5 -> 3.1) xuất `StoryPlan` bất biến."""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image, ImageDraw

from hbt.config import REPO_ROOT, _read_env_file
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.shared.llm.gemini import (
    GeminiClientError,
    _extract_json_text,
    build_gemini_headers,
    build_gemini_url,
    is_valid_gemini_api_key,
    load_gemini_api_key,
)
from hbt.shared.pillow_utils import load_cached_font
from hbt.shared.tts_pronunciation import analyze_pronunciation, strip_voice_noise
from hbt.viralls.contracts import StoryBeatSpec, StoryPlan
from hbt.viralls.director.blueprint import (
    compute_density_capped_preset,
    filter_chapter_transcript,
    infer_slot_type,
    parse_story_blueprint,
    resolve_viralls_director_model,
    should_lock_source_video_only,
    validate_viral_blueprint,
)
from hbt.viralls.director.ingest import (
    analyze_shot_audio_highlights,
    attach_shot_transcripts,
    detect_shots,
    fetch_reference_snippets,
)
from hbt.viralls.models import (
    DEFAULT_VIRALLS_DIRECTOR_MODEL,
    STRONG_IMPACT_FX,
    BeatRole,
    CalloutRevealMode,
    ContactSheetMeta,
    EvidenceMode,
    ImpactFx,
    NarrativeMode,
    OrigAudioMode,
    ShotInfo,
    SourceMeta,
    TargetDurationPreset,
    ThumbnailConfig,
    VirallsBeat,
    VirallsDirectorModel,
    VirallsProject,
    VirallsScriptResult,
    VisualSource,
    default_narrative_mode_for_tone,
    pacing_budget_for_beats,
)

logger = logging.getLogger(__name__)
_FONT_BOLD = Path(__file__).resolve().parents[2] / "fonts" / "BeVietnamPro-Bold.ttf"

_VALID_BEAT_ROLES: frozenset[str] = frozenset(
    {
        "hook",
        "setup",
        "build",
        "tension",
        "evidence",
        "impact",
        "twist",
        "payoff",
        "reaction",
        "outro",
    }
)
_VALID_EVIDENCE_MODES: frozenset[str] = frozenset({"none", "source_audio", "sfx_evidence"})
_VALID_AUDIO_MODES: frozenset[str] = frozenset({"mute", "low", "pause_listen"})
_VALID_IMPACT_FX: frozenset[str] = frozenset(
    {"none", "slow_push_in", "punch_zoom_shake", "freeze_red_callout", "slow_mo_twist"}
)
_FORBIDDEN_TECH_TOKEN_RE = re.compile(
    r"(?i)\b(?:myth_reveal|shock_twist|dramatic_narration|smart_blur|headline_frame|"
    r"freeze_red_callout|punch_zoom_shake|slow_push_in|slow_mo_twist|tease_then_reveal|"
    r"direct_highlight|pause_listen)\b"
)
_PRE_TWIST_SLOTS: frozenset[str] = frozenset({"hook_bait", "setup_misdirect", "tension_clue"})
_TONE_GUIDES: dict[str, str] = {
    "shock_twist": "Giọng kể lố hài hước, nhịp nhanh, cài bẫy nửa đầu rồi tung cú lật bất ngờ.",
    "myth_reveal": "Giọng giải mã bí mật, đặt nghi vấn ngay Beat 1 rồi bóc tách từng bằng chứng.",
    "dramatic_narration": "Giọng tường thuật kịch tính như phim tài liệu ngắn, nhấn bước ngoặt.",
}
_OFF_BRAND_TOKENS: tuple[str, ...] = (
    "vinfast",
    "vf8",
    "vf 8",
    "vf9",
    "vf 9",
    "tesla",
    "byd",
    "hyundai",
    "kia",
    "mazda",
    "subaru",
    "nissan",
    "ford",
    "toyota",
    "honda",
    "bmw",
    "mercedes",
    "audi",
    "porsche",
    "lamborghini",
    "bugatti",
    "ferrari",
    "mclaren",
    "koenigsegg",
    "pagani",
    "maserati",
)


def detect_off_brand_transcript_shots(
    shots: Sequence[ShotInfo],
    story_text: str,
) -> list[str]:
    """Bắt tất cả shot có transcript nhắc thương hiệu lạ không xuất hiện trong `story_text`."""
    if not shots:
        return []
    story_low = (story_text or "").lower()
    off_idxs: set[int] = set()
    for idx, sh in enumerate(shots):
        tr = (sh.source_transcript or "").lower()
        if not tr:
            continue
        for brand in _OFF_BRAND_TOKENS:
            if re.search(rf"(?<![a-z0-9]){re.escape(brand)}(?![a-z0-9])", tr) and not re.search(
                rf"(?<![a-z0-9]){re.escape(brand)}(?![a-z0-9])", story_low
            ):
                off_idxs.add(idx)
                break
    # Lan sang shot liền kề (±2) nếu cùng nhắc 'xe điện' lệch chủ đề với brand vừa bắt
    if off_idxs and "xe điện" not in story_low:
        for idx, sh in enumerate(shots):
            if "xe điện" in (sh.source_transcript or "").lower() and any(
                abs(idx - oi) <= 2 for oi in off_idxs
            ):
                off_idxs.add(idx)
    return [shots[i].shot_id.upper() for i in sorted(off_idxs)]


def _clean_text(text: str, max_chars: int = 240) -> str:
    cleaned = _FORBIDDEN_TECH_TOKEN_RE.sub("", strip_voice_noise(text or ""))
    cleaned = " ".join(re.sub(r"\s+([,.;:!?])", r"\1", cleaned).split()).strip(" -:;,")
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1].rsplit(" ", 1)[0].strip()
    return (cut if len(cut) >= max(8, max_chars // 3) else cleaned[:max_chars]).rstrip(" ,;:-")


def compute_tile_dhash64(img: Image.Image) -> int:
    """Tính dHash 64-bit phục vụ khử trùng lặp hình ảnh toàn cục."""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    try:
        arr = np.asarray(small, dtype=np.int16)
    finally:
        small.close()
    bits = (arr[:, 1:] > arr[:, :-1]).flatten()
    val = 0
    for b in bits:
        val = (val << 1) | int(bool(b))
    return val


def dhash_hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def is_white_logo_slide_tile(img: Image.Image) -> bool:
    """Nhận diện slide nền trắng tinh / màn đen rỗng."""
    small = img.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
    try:
        arr = np.asarray(small, dtype=np.float32)
    finally:
        small.close()
    luma = np.mean(arr, axis=2)
    chroma = np.max(arr, axis=2) - np.min(arr, axis=2)
    mean_luma = float(np.mean(luma))
    if (
        float(np.mean(luma > 225.0)) >= 0.72
        and mean_luma >= 200.0
        and float(np.mean(chroma)) < 34.0
    ):
        return True
    return mean_luma <= 14.0 and float(np.std(luma)) <= 12.0


def sample_shot_mid_tile(
    source_path: Path, t_sec: float, w: int = 240, h: int = 160
) -> Image.Image:
    """Trích 1 khung JPEG/RGB từ `source_path` tại `t_sec` bằng FFmpeg (clamp 1 thread)."""
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{max(0.0, float(t_sec)):.3f}",
        "-i",
        str(source_path),
        "-frames:v",
        "1",
        "-vf",
        (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x0B0D12"
        ),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    exp = w * h * 3
    try:
        pr = subprocess.run(
            cmd, capture_output=True, timeout=8.0, creationflags=WINDOWS_LOW_PRIO_FLAGS, check=False
        )
        if pr.returncode == 0 and len(pr.stdout) >= exp:
            return Image.frombytes("RGB", (w, h), pr.stdout[:exp])
    except Exception:
        pass
    return Image.new("RGB", (w, h), (18, 22, 30))


def dedupe_visual_shots(
    source_path: Path | None, shots: Sequence[ShotInfo], *, dhash_threshold: int = 10
) -> list[ShotInfo]:
    """Gán `visual_cluster_id` cho các shot trùng lặp dHash."""
    if not shots:
        return []
    tiles: list[Image.Image | None] = []
    if source_path is not None and Path(source_path).is_file():
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            tiles = list(
                pool.map(lambda s: sample_shot_mid_tile(Path(source_path), s.mid, 160, 120), shots)
            )
    else:
        tiles = [None] * len(shots)

    clusters: list[int] = []
    out: list[ShotInfo] = []
    try:
        for idx, (sh, tile) in enumerate(zip(shots, tiles, strict=True)):
            if tile is None:
                out.append(
                    sh.model_copy(
                        update={"visual_cluster_id": sh.visual_cluster_id or f"C{idx + 1:02d}"}
                    )
                )
                continue
            dh = compute_tile_dhash64(tile)
            cid = next(
                (
                    f"C{ci + 1:02d}"
                    for ci, ref in enumerate(clusters)
                    if dhash_hamming(dh, ref) <= dhash_threshold
                ),
                None,
            )
            if cid is None:
                clusters.append(dh)
                cid = f"C{len(clusters):02d}"
            out.append(sh.model_copy(update={"visual_cluster_id": cid}))
    finally:
        for t in tiles:
            if t is not None:
                t.close()
    return out


def extract_timestamped_contact_sheet(
    video_path: Path, out_path: Path, max_frames: int = 24
) -> ContactSheetMeta:
    """Rút đều 16–24 khung hình, vẽ nhãn `[XX.Xs]` và ghép ảnh lưới <= 1600px."""
    src = Path(video_path)
    dur = probe_media_info(src).duration_s or 5.0
    count = (
        min(max(1, min(36, int(max_frames))), max(16, int(round(dur))))
        if max_frames >= 16
        else max_frames
    )
    cols = 6 if count > 16 else 4
    tile_w = 240 if cols == 6 else 320
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="viralls_cs_") as tmp:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(src),
                "-vf",
                f"fps={count / max(dur, 0.25):.5f}:start_time=0,scale={tile_w}:-2:flags=lanczos",
                "-frames:v",
                str(count),
                str(Path(tmp) / "f_%03d.png"),
            ],
            timeout=90.0,
        )
        frames = sorted(Path(tmp).glob("f_*.png"))
        if not frames:
            raise RuntimeError(f"Không trích được khung từ {src}")
        with Image.open(frames[0]) as s0:
            tile_h = max(64, s0.height)
        rows = max(1, math.ceil(len(frames) / cols))
        canvas = Image.new("RGB", (cols * tile_w, rows * tile_h), (11, 13, 18))
        font = load_cached_font(_FONT_BOLD if _FONT_BOLD.is_file() else None, 15)
        timestamps: list[float] = []
        for idx, fp in enumerate(frames):
            ts = round((idx / max(1, len(frames) - 1)) * dur if len(frames) > 1 else 0.0, 2)
            timestamps.append(ts)
            with Image.open(fp) as im:
                tile = im.convert("RGB")
                if tile.size != (tile_w, tile_h):
                    tile = tile.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                d = ImageDraw.Draw(tile)
                badge = f"[{ts:.1f}s]"
                bx = d.textbbox((0, 0), badge, font=font)
                d.rounded_rectangle(
                    (6, 6, 18 + bx[2] - bx[0], 14 + bx[3] - bx[1]),
                    radius=5,
                    fill=(11, 13, 18),
                    outline=(250, 204, 21),
                    width=1,
                )
                d.text((12, 9), badge, font=font, fill=(250, 204, 21))
                canvas.paste(tile, ((idx % cols) * tile_w, (idx // cols) * tile_h))
                tile.close()
        canvas.save(out, format="JPEG", quality=85, optimize=True)
        canvas.close()
    return ContactSheetMeta(
        image_path=out,
        width=cols * tile_w,
        height=rows * tile_h,
        cols=cols,
        rows=rows,
        frame_count=len(timestamps),
        duration_sec=round(dur, 3),
        timestamps_sec=timestamps,
    )


def extract_shot_contact_sheet(
    video_path: Path, shots: Sequence[ShotInfo], out_path: Path, *, max_per_page: int = 36
) -> ContactSheetMeta:
    """Rút đúng 1 khung giữa mỗi shot có nhãn `[Sxx · start-end]`, tự gán `visual_cluster_id`."""
    src = Path(video_path)
    dur = probe_media_info(src).duration_s or (shots[-1].end if shots else 5.0)
    if not shots:
        return extract_timestamped_contact_sheet(src, out_path)
    info = probe_media_info(src)
    tile_w = 240
    tile_h = max(
        120, min(320, int(round(tile_w * ((info.height or 9) / max(1, info.width or 16)))))
    )
    tile_h += tile_h % 2
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        tiles = list(pool.map(lambda s: sample_shot_mid_tile(src, s.mid, tile_w, tile_h), shots))

    clusters: list[int] = []
    shot_clusters: dict[str, str] = {}
    auto_banned: list[str] = []
    for sh, tile in zip(shots, tiles, strict=True):
        dh = compute_tile_dhash64(tile)
        cid = next(
            (f"C{ci + 1:02d}" for ci, ref in enumerate(clusters) if dhash_hamming(dh, ref) <= 10),
            None,
        )
        if cid is None:
            clusters.append(dh)
            cid = f"C{len(clusters):02d}"
        shot_clusters[sh.shot_id] = cid
        if is_white_logo_slide_tile(tile):
            auto_banned.append(sh.shot_id)

    font = load_cached_font(_FONT_BOLD if _FONT_BOLD.is_file() else None, 13)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    pages: list[Path] = []
    w0 = h0 = cols0 = rows0 = 0
    for p_idx in range(math.ceil(len(shots) / max_per_page)):
        sub_s = shots[p_idx * max_per_page : (p_idx + 1) * max_per_page]
        sub_t = tiles[p_idx * max_per_page : (p_idx + 1) * max_per_page]
        cols = min(6, max(2, len(sub_s)))
        rows = max(1, math.ceil(len(sub_s) / cols))
        sheet = Image.new("RGB", (cols * tile_w, rows * tile_h), (11, 13, 18))
        for i, (sh, tile) in enumerate(zip(sub_s, sub_t, strict=True)):
            d = ImageDraw.Draw(tile)
            lbl = f"[{sh.shot_id} · {sh.start:.1f}-{sh.end:.1f}s]"
            bx = d.textbbox((0, 0), lbl, font=font)
            d.rounded_rectangle(
                (4, 4, 14 + bx[2] - bx[0], 10 + bx[3] - bx[1]),
                radius=4,
                fill=(11, 13, 18),
                outline=(250, 204, 21),
                width=1,
            )
            d.text((9, 6), lbl, font=font, fill=(250, 204, 21))
            sheet.paste(tile, ((i % cols) * tile_w, (i // cols) * tile_h))
        dest_p = out if p_idx == 0 else out.with_name(f"{out.stem}_p{p_idx + 1}{out.suffix}")
        sheet.save(dest_p, format="JPEG", quality=84, optimize=True)
        if p_idx == 0:
            w0, h0, cols0, rows0 = sheet.width, sheet.height, cols, rows
        sheet.close()
        pages.append(dest_p)
    for t in tiles:
        t.close()
    return ContactSheetMeta(
        image_path=pages[0],
        extra_image_paths=pages[1:],
        width=w0,
        height=h0,
        cols=cols0,
        rows=rows0,
        frame_count=len(shots),
        duration_sec=round(dur, 3),
        timestamps_sec=[round(s.mid, 2) for s in shots],
        shot_ids=[s.shot_id for s in shots],
        shot_clusters=shot_clusters,
        auto_banned_shot_ids=auto_banned,
    )


def _resolve_key_pool(api_key: str | None = None, workspace_dir: Path | None = None) -> list[str]:
    cands: list[str] = []
    if api_key is not None:
        cands.extend(re.split(r"[\s,;]+", api_key.strip()))
        if not any(is_valid_gemini_api_key(c) for c in cands):
            return []
    else:
        if loaded := load_gemini_api_key():
            cands.append(loaded)
        env_map = _read_env_file(REPO_ROOT / ".env")
        for sm in (os.environ, env_map):
            for k in (
                "GEMINI_API_KEYS",
                "GEMINI_API_KEY",
                *(f"GEMINI_API_KEY_{i}" for i in range(1, 10)),
            ):
                cands.extend(re.split(r"[\s,;]+", str(sm.get(k, "")).strip()))
        if workspace_dir and (Path(workspace_dir) / "settings" / "app.json").is_file():
            try:
                cfg = json.loads(
                    (Path(workspace_dir) / "settings" / "app.json").read_text(encoding="utf-8")
                )
                if isinstance(cfg, dict):
                    for k in ("gemini_api_keys", "gemini_api_key"):
                        v = cfg.get(k)
                        cands.extend(
                            v if isinstance(v, list) else re.split(r"[\s,;]+", str(v or ""))
                        )
            except Exception:
                pass
    seen: set[str] = set()
    return [
        c
        for c in (x.strip().strip("\"'") for x in cands)
        if c and c not in seen and is_valid_gemini_api_key(c) and not seen.add(c)
    ]  # type: ignore[func-returns-value]


def _post_gemini_raw_with_fallback(
    payload: dict[str, Any],
    *,
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 60.0,
) -> tuple[str, str]:
    keys = _resolve_key_pool(api_key=api_key, workspace_dir=workspace_dir)
    if not keys:
        raise GeminiClientError(
            "Thiếu GEMINI_API_KEY hợp lệ trong .env.",
            status_code=401,
            reason="invalid_or_missing_api_key",
        )
    last_exc: Exception | None = None
    with httpx.Client(timeout=timeout, transport=transport) as client:
        for model_id in resolve_viralls_director_model(director_model):
            url = build_gemini_url(model_id)
            for key in keys:
                headers = build_gemini_headers(key)
                for attempt in range(2):
                    try:
                        resp = client.post(url, json=payload, headers=headers)
                    except (httpx.TimeoutException, httpx.RequestError) as exc:
                        last_exc = GeminiClientError(
                            f"Gemini ({model_id}) {exc}", reason="network_error"
                        )
                        if attempt == 0:
                            time.sleep(0.5)
                            continue
                        break
                    if resp.status_code >= 400:
                        last_exc = GeminiClientError(
                            f"Gemini ({model_id}) HTTP {resp.status_code}: {resp.text[:180]}",
                            status_code=resp.status_code,
                            reason="http_error",
                        )
                        if resp.status_code in (500, 502, 503, 504) and attempt == 0:
                            time.sleep(0.5)
                            continue
                        break
                    try:
                        parts = (
                            (resp.json().get("candidates") or [{}])[0]
                            .get("content", {})
                            .get("parts", [])
                        )
                        raw_txt = "".join(str(p.get("text", "")) for p in parts).strip()
                        if raw_txt:
                            return raw_txt, model_id
                    except Exception as exc:
                        last_exc = (
                            exc
                            if isinstance(exc, GeminiClientError)
                            else GeminiClientError(
                                f"Phản hồi lỗi: {exc}", reason="invalid_response"
                            )
                        )
                        if attempt == 0:
                            time.sleep(0.5)
                            continue
                        break
    assert last_exc is not None
    raise last_exc


def _post_gemini_with_fallback(
    payload: dict[str, Any],
    *,
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 60.0,
) -> tuple[dict[str, Any], str]:
    last_exc: Exception | None = None
    for attempt in range(2):
        raw_txt, model_id = _post_gemini_raw_with_fallback(
            payload,
            director_model=director_model,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
            timeout=timeout,
        )
        try:
            parsed = json.loads(_extract_json_text(raw_txt))
            if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
                parsed = parsed[0]
            if isinstance(parsed, dict):
                return parsed, model_id
        except Exception as exc:
            last_exc = (
                exc
                if isinstance(exc, GeminiClientError)
                else GeminiClientError(f"JSON lỗi: {exc}", reason="invalid_response")
            )
            if attempt == 0:
                time.sleep(0.3)
                continue
    assert last_exc is not None
    raise last_exc


def _post_gemini_text_with_fallback(
    prompt: str,
    *,
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    temperature: float = 0.65,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 55.0,
) -> tuple[str, str]:
    raw_txt, model_id = _post_gemini_raw_with_fallback(
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature},
        },
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=timeout,
    )
    clean_lines = [
        re.sub(r"^\s*(?:[-*•]+|\d+[.)]|\*\*[^*]+:\*\*)\s*", "", ln).replace("**", "").strip()
        for ln in raw_txt.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    return " ".join(clean_lines).strip(), model_id


def _encode_cs_b64(path: Path) -> str:
    raw = path.read_bytes()
    if len(raw) <= 550_000:
        return base64.b64encode(raw).decode("ascii")
    with Image.open(io.BytesIO(raw)) as im:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=75, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")


_PROSE_WORD_BUDGETS: dict[TargetDurationPreset, str] = {
    "short_30s": "65–85",
    "short_45s": "95–120",
    "standard_65s": "110–135",
    "story_100s": "150–185",
    "deep_180s": "210–255",
}


def extract_clean_facts(
    source_meta: SourceMeta,
    duration_sec: float,
    transcript: str,
    *,
    topic_prompt: str = "",
    story_angle: str = "",
    context_notes: str = "",
    reference_snippets: str = "",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    """Bước A: Rút sự thật, chuẩn hóa thực thể chính & dọn lỗi chính tả auto-caption (0 bịa)."""
    clean_tr = filter_chapter_transcript(transcript) or transcript
    climax_txt = (
        "\n".join(f"- {f}" for f in (source_meta.climax_facts or [])) or "(chưa có climax tóm tắt)"
    )
    user_focus = (
        story_angle
        or source_meta.story_angle
        or topic_prompt
        or source_meta.topic_prompt
        or context_notes
    ).strip()
    angle_txt = (story_angle or source_meta.story_angle or "(tự chọn góc đắt nhất)").strip()
    topic_txt = (topic_prompt or source_meta.topic_prompt or "(không)").strip()
    prompt = (
        "Bạn là Chuyên gia Kiểm chứng Sự thật & Chuẩn hóa Thực thể (Bước A/3).\n"
        f"- Chủ đề / Câu chat: {topic_txt}\n"
        f"- Góc khai thác chính: {angle_txt}\n"
        f"- Tiêu đề nguồn: {source_meta.original_title or 'Không rõ'} (dài {duration_sec:.1f}s)\n"
        f"- Ghi chú bối cảnh: {context_notes[:800] or '(không)'}\n"
        f"- Tham khảo thêm: {reference_snippets[:1000] or '(không)'}\n"
        f"- Climax tóm tắt:\n{climax_txt}\n"
        f"- Phụ đề thô từ video nguồn:\n{clean_tr[:6500] or '(không có phụ đề)'}\n\n"
        "NHIỆM VỤ BẮT BUỘC:\n"
        "1) Dọn lỗi chính tả ASR phổ biến (vd 'đề và' -> giữ tua/mở vòng tua/số S, "
        "'icon' -> chế độ ECON, 'philip' -> facelift, 'vô cấp' -> CVT); "
        "CẤM TUYỆT ĐỐI BỊA ĐẶT tính năng hoặc thông số không tồn tại ngoài đời "
        "nếu từ khóa ASR bị nhiễu không chắc chắn — bỏ qua chi tiết mờ.\n"
        "2) Xác định `central_subject`: tên thực thể chính chuẩn xác bằng tiếng Anh/quốc tế "
        "để tìm ảnh thật (vd 'Honda CR-V', 'Toyota Camry 2022').\n"
        f"3) Đề xuất 1 `core_thesis` sắc nét gắn với "
        f"'{user_focus or source_meta.original_title}', "
        "4–5 `verified_facts` đắt giá nhất (kèm `timestamp_sec`), "
        "1–2 `tradeoffs_or_twist` (mặt trái/đánh đổi thật), "
        "và 0–2 `punchy_quote_candidates` (câu nói đắt giá có thật trong nguồn, "
        "kèm `start_sec`, `end_sec` dài 2.5–3.5s, `lead_in_hint`).\n"
        'Trả JSON object: {"central_subject":"...","core_thesis":"...",'
        '"false_expectation_setup":"...",'
        '"verified_facts":[{"id":"F1","fact":"...","timestamp_sec":0.0,"source_evidence":"00:12"}],'
        '"tradeoffs_or_twist":["..."],'
        '"punchy_quote_candidates":[{"quote":"...","start_sec":0.0,"end_sec":3.0,"lead_in_hint":"..."}]}'
    )
    return _post_gemini_with_fallback(
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        },
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=50.0,
    )


def draft_spoken_narrative(
    clean_facts: dict[str, Any],
    duration_sec: float,
    *,
    tone: str = "shock_twist",
    narrative_mode: NarrativeMode = "truth_decode",
    target_duration_preset: TargetDurationPreset = "standard_65s",
    topic_prompt: str = "",
    story_angle: str = "",
    context_notes: str = "",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, str]:
    """Bước B: Viết văn nói kể chuyện thuần túy tiếng Việt (0 JSON, 0 schema ràng buộc)."""
    _ = duration_sec
    word_budget = _PROSE_WORD_BUDGETS.get(target_duration_preset, "105–135")
    facts_txt = "\n".join(
        f"- {f.get('fact', '')}"
        for f in (clean_facts.get("verified_facts") or [])
        if isinstance(f, dict)
    )
    twists_txt = "\n".join(f"- {t}" for t in (clean_facts.get("tradeoffs_or_twist") or []) if t)
    quotes_txt = "\n".join(
        f'- "{q.get("quote", "")}" ({q.get("lead_in_hint", "")})'
        for q in (clean_facts.get("punchy_quote_candidates") or [])[:1]
        if isinstance(q, dict) and q.get("quote")
    )
    focus_lbl = (story_angle or topic_prompt or context_notes or "(tự nhiên)").strip()
    tone_guide = _TONE_GUIDES.get(tone, _TONE_GUIDES["shock_twist"])
    prompt = (
        "Bạn là Reviewer & Người kể chuyện Short Video (Bước B/3).\n"
        f"Viết 1 đoạn văn nói tiếng Việt liền mạch ({word_budget} từ) để đọc thành tiếng "
        "(KHÔNG trả JSON, KHÔNG gạch đầu dòng, KHÔNG tiêu đề, KHÔNG chú thích tông giọng).\n"
        f"- Thực thể chính: {clean_facts.get('central_subject', '')}\n"
        f"- Luận điểm trung tâm: {clean_facts.get('core_thesis', '')}\n"
        f"- Chủ đề / Góc khai thác: {focus_lbl}\n"
        f"- Giọng kể ({tone} / {narrative_mode}): {tone_guide}\n"
        f"- Dữ kiện đã kiểm chứng:\n{facts_txt or '(không)'}\n"
        f"- Mặt trái / Đánh đổi:\n{twists_txt or '(không)'}\n"
        + (
            f"- Câu trích dẫn gốc đắt giá (nên có câu dẫn mồi trước nó):\n{quotes_txt}\n"
            if quotes_txt
            else ""
        )
        + "\nCẤU TRÚC KỂ CHUYỆN TỰ NHIÊN BẮT BUỘC:\n"
        "1) Mở bài (1–2 câu): Đặt thẳng bài toán hoặc nghịch lý khiến người xem khựng lại.\n"
        "2) Thân bài (2–3 câu): Chỉ chọn 1–2 bằng chứng đắt giá nhất có cầu nối cảm xúc tự nhiên "
        "(CẤM liệt kê > 3 thông số kỹ thuật rời rạc kiểu đọc brochure!).\n"
        "3) Cú lật / Mặt trái (1–2 câu): Chỉ rõ cái giá phải trả hoặc góc ít người để ý.\n"
        "4) Chốt hạ (1 câu): Kết luận dứt khoát AI NÊN CHỌN và AI NÊN CÂN NHẮC/TRÁNH "
        "(CẤM sáo ngữ rỗng như 'bóc trần sự thật', 'cú ngã đau đớn', 'bài học đắt giá')."
    )
    return _post_gemini_text_with_fallback(
        prompt,
        director_model=director_model,
        temperature=0.65,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=50.0,
    )


def segment_to_story_plan(
    clean_facts: dict[str, Any],
    spoken_narrative: str,
    source_meta: SourceMeta,
    duration_sec: float,
    *,
    narrative_mode: NarrativeMode,
    tone: str = "shock_twist",
    target_duration_preset: TargetDurationPreset = "standard_65s",
    callout_reveal_mode: CalloutRevealMode = "off",
    director_model: str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    extra_feedback: str = "",
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    """Bước C: Chia văn nói đã chốt sang `TruthAnchor` beats + query ảnh khóa thực thể chính."""
    _eff_p, cfg, _capped = compute_density_capped_preset(spoken_narrative, target_duration_preset)
    subject = str(clean_facts.get("central_subject") or source_meta.original_title or "").strip()
    verified_json = json.dumps(clean_facts.get("verified_facts") or [], ensure_ascii=False)
    tw_json = json.dumps(clean_facts.get("tradeoffs_or_twist") or [], ensure_ascii=False)
    prompt = (
        f"Đạo diễn Phân cảnh Bước C/3 ({tone} | {narrative_mode} | {target_duration_preset}).\n"
        f"- Thực thể chính khóa Wikimedia (`central_subject`): `{subject}`\n"
        f"- Luận điểm chính: {clean_facts.get('core_thesis', '')}\n"
        f"- Verified facts: {verified_json}\n"
        f"- Mặt trái / Đánh đổi: {tw_json}\n"
        "- VĂN NÓI ĐÃ CHỐT (CHỈ chia nguyên văn hoặc biên tập nhẹ cho vừa 10–18 từ/beat, "
        "giữ đúng mạch hook -> chứng cứ -> lật -> chốt AI NÊN CHỌN/TRÁNH):\n"
        f'"""{spoken_narrative}"""\n\n'
        "LUẬT BẮT BUỘC:\n"
        f"1) Lập `story_blueprint`: `narrative_mode`, `central_subject` (`{subject}`), "
        "`false_expectation_setup`, `verified_facts`, `real_truth_payoff`, `closing_punch`.\n"
        f"2) Chia {cfg['min_beats']}–{cfg['max_beats']} beats (tối thiểu 5 beats), tuần tự 5 ô: "
        "`hook_bait` == 1 -> `setup_misdirect` >= 1 -> `tension_clue` >= 1 -> "
        "`twist_reveal` >= 1 -> `closing_payoff` == 1.\n"
        "3) `closing_payoff.voice` <= 16 từ, chốt rõ ai nên chọn / tránh; "
        "`tension_clue` và `twist_reveal` gắn `fact_ids` thật.\n"
        f"4) Mọi `broll_entity_en` và `broll_query` dùng ảnh tư liệu PHẢI chứa `{subject}` "
        "(cấm query chung chung như 'car gauge', 'old car').\n"
        f"5) Tối đa {cfg['max_intensity_5']} beat intensity=5"
        + (", KHÔNG dùng `freeze_red_callout`." if callout_reveal_mode == "off" else ".")
        + "\nTrả JSON gồm `story_blueprint`, `headline_text` (<=54 ký tự), `thumbnail_hook`, "
        "`hero_beat_id`, `beats` (id, slot_type, beat_role, fact_ids, intensity, voice, "
        "visual_intent, broll_entity_en, broll_query, impact_fx, sfx_query)."
    )
    if extra_feedback:
        prompt = f"{prompt}\n\nSỬA LẠI NGAY:\n{extra_feedback}"
    return _post_gemini_with_fallback(
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
        },
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=55.0,
    )


def _maybe_insert_pause_listen_quote(
    beats: list[VirallsBeat],
    clean_facts: dict[str, Any],
    source_meta: SourceMeta,
    duration_sec: float,
    *,
    shots: Sequence[ShotInfo],
    hard_banned: set[str],
    hero_beat_id: str,
) -> tuple[list[VirallsBeat], str]:
    """Cài tối đa 1 beat dẫn chứng gốc `pause_listen` (2.5–3.5s) khi nguồn có câu nói đắt giá."""
    if not beats or not source_meta.source_has_speech or duration_sec < 12.0:
        return beats, hero_beat_id
    if any(b.orig_audio_mode == "pause_listen" for b in beats):
        return beats, hero_beat_id
    cands = [
        q
        for q in (clean_facts.get("punchy_quote_candidates") or [])
        if isinstance(q, dict) and str(q.get("quote") or "").strip()
    ]
    picked: tuple[float, float, str] | None = None
    for q in cands:
        try:
            qs = float(q.get("start_sec") or 0.0)
            qe = float(q.get("end_sec") or (qs + 3.0))
        except (TypeError, ValueError):
            continue
        if qs < 0.0 or qs >= duration_sec - 2.0:
            continue
        span = max(2.5, min(2.85, qe - qs if qe > qs else 2.8))
        qe_clamped = min(duration_sec, qs + span)
        if qe_clamped - qs >= 2.2:
            picked = (round(qs, 2), round(qe_clamped, 2), str(q.get("quote") or "").strip())
            break
    if picked is None:
        return beats, hero_beat_id
    qs, qe, q_text = picked
    mid_q = (qs + qe) / 2.0
    matched_shots = [
        s.shot_id
        for s in shots
        if s.shot_id.upper() not in hard_banned and s.start <= mid_q <= s.end
    ]
    # Đặt sau beat gần mốc quote (trước closing_payoff) để giữ xuôi chiều & thứ tự ô
    insert_at = 1
    for i, b in enumerate(beats[:-1]):
        if b.src_start <= qs + 0.05:
            insert_at = i + 1
    prev_slot = beats[insert_at - 1].slot_type or "tension_clue"
    quote_slot = "setup_misdirect" if prev_slot == "hook_bait" else prev_slot
    quote_beat = VirallsBeat(
        id="b_quote",
        beat_role="evidence",
        slot_type=quote_slot,
        intensity=3,
        src_start=qs,
        src_end=qe,
        voice="",
        orig_audio_mode="pause_listen",
        evidence_mode="source_audio",
        impact_fx="none",
        visual_source="source_video",
        shot_ids=matched_shots[:1],
        visual_intent=f"Dẫn chứng gốc: {q_text[:80]}",
    )
    updated = [*beats[:insert_at], quote_beat, *beats[insert_at:]]
    renumbered: list[VirallsBeat] = []
    new_hero = hero_beat_id
    for idx, b in enumerate(updated):
        nid = f"b{idx + 1:02d}"
        if b.id == hero_beat_id:
            new_hero = nid
        renumbered.append(b.model_copy(update={"id": nid}))
    return renumbered, new_hero


def _pass2_cast_visuals_to_beats(
    p1: dict[str, Any],
    cs_path: Path,
    dur: float,
    *,
    narrative_mode: NarrativeMode,
    lock_source_video: bool,
    extra_sheets: Sequence[Path],
    shots: Sequence[ShotInfo],
    callout_reveal_mode: CalloutRevealMode,
    director_model: str,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any], str]:
    shot_manifest = (
        "\n".join(
            f"- [SHOT {s.shot_id} | {s.start:.2f}-{s.end:.2f}s | "
            f"CLUSTER:{s.visual_cluster_id or 'C00'}"
            + (f' | "{s.source_transcript[:120]}"' if s.source_transcript else "")
            + "]"
            for s in shots
        )
        or "(không tách shot)"
    )
    p1_beats = [b for b in (p1.get("beats") or []) if isinstance(b, dict)]
    compact = [
        {
            "id": str(b.get("id") or f"b{i + 1:02d}"),
            "slot_type": infer_slot_type(b, i, len(p1_beats)),
            "voice": b.get("voice", ""),
            "visual_intent": b.get("visual_intent", ""),
            "broll_entity_en": b.get("broll_entity_en", ""),
            "broll_query": b.get("broll_query", ""),
        }
        for i, b in enumerate(p1_beats)
    ]
    prompt = (
        f"Bạn là Đạo diễn Hình ảnh (Pha 2/2). Video nguồn dài {dur:.2f}s.\n"
        f"Shots:\n{shot_manifest}\n"
        f"Beats Pha 1:\n{json.dumps(compact, ensure_ascii=False)}\n"
        "LUẬT: Liệt kê `banned_shot_ids` (slide trắng/màn lỗi), `talking_head_cabin_ids` "
        "(QUAN TRỌNG: mọi shot quay host ngồi/đứng nói trong cabin xe hoặc studio), "
        "`burned_in_text_banned_ids` (chữ lệch đề), `off_topic_meme_banned_ids` (hoạt hình/meme), "
        "`off_topic_brand_banned_ids` (QUAN TRỌNG: mọi shot hiển thị logo, biển số, mẫu xe "
        "hoặc thương hiệu KHÁC không có trong Beats Pha 1 — vd VinFast VF 8, xe điện/SUV "
        "hãng khác, hoặc đoạn tai nạn/chủ đề ngoài kịch bản được kênh gốc nhắc ké cuối clip), "
        "`spoiler_shot_ids` (lộ đáp án). "
        + (
            "KHÓA 100% `visual_source='source_video'` cho toàn bộ beat.\n"
            if lock_source_video
            else "Gán `source_video` + 1 `shot_ids` sạch không lặp, hoặc `wikimedia_photo` kèm "
            "`broll_entity_en` + `broll_query` PHẢI chứa đúng tên hãng/dòng xe thực thể chính.\n"
        )
        + ("KHÔNG dùng `freeze_red_callout`. " if callout_reveal_mode == "off" else "")
        + "Trả JSON gồm `banned_shot_ids`, `talking_head_cabin_ids`, "
        "`burned_in_text_banned_ids`, `off_topic_meme_banned_ids`, "
        "`off_topic_brand_banned_ids`, `spoiler_shot_ids`, "
        "`hero_beat_id`, `beats` "
        "(id, visual_source, shot_ids, src_start, src_end, broll_entity_en, broll_query, "
        "visual_match, orig_audio_mode, evidence_mode, impact_fx, focus_shot_id, "
        "focus_subject, focus_xy [0.0..1.0, 0.0..1.0] quanh chủ thể, mặc định [0.5, 0.5])."
    )
    parts: list[dict[str, Any]] = [{"text": prompt}]
    for p in [cs_path, *[ep for ep in extra_sheets if Path(ep).is_file()]]:
        if Path(p).is_file():
            parts.append(
                {"inlineData": {"mimeType": "image/jpeg", "data": _encode_cs_b64(Path(p))}}
            )
    return _post_gemini_with_fallback(
        {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
        },
        director_model=director_model,
        api_key=api_key,
        workspace_dir=workspace_dir,
        transport=transport,
        timeout=60.0,
    )


def _offline_fallback_script(
    source_meta: SourceMeta, duration_sec: float, tone: str, *, narrative_mode: NarrativeMode
) -> dict[str, Any]:
    dur = max(12.0, float(duration_sec or 30.0))
    title = (source_meta.original_title or "SỰ THẬT BẤT NGỜ").strip()
    slots: list[tuple[str, str, str, str]] = [
        (
            "b01",
            "hook_bait",
            "hook",
            f"Tất cả đều ngỡ {title[:32]} chỉ là một màn phô diễn bình thường.",
        ),
        (
            "b02",
            "setup_misdirect",
            "setup",
            "Nhìn thoáng qua ai cũng tin chi tiết đầu tiên chính là điểm nhấn lớn nhất.",
        ),
        (
            "b03",
            "tension_clue",
            "tension",
            "Nhưng khi soi kỹ từng khung hình, một dấu hiệu lạ bắt đầu lộ ra.",
        ),
        (
            "b04",
            "twist_reveal",
            "twist",
            "Thực tế hoàn toàn đảo ngược, chi tiết then chốt lại nằm ở khúc cuối.",
        ),
        (
            "b05",
            "closing_payoff",
            "payoff",
            "Đó mới là lý do khiến câu chuyện này gây bất ngờ đến vậy.",
        ),
    ]
    seg = dur / len(slots)
    return {
        "story_blueprint": {
            "narrative_mode": narrative_mode,
            "central_subject": title,
            "false_expectation_setup": "Ấn tượng ban đầu dễ gây hiểu nhầm.",
            "verified_facts": [{"id": "F1", "fact": title, "source_evidence": "00:00"}],
            "real_truth_payoff": "Cú đảo chiều ở đoạn kết.",
            "closing_punch": "Đừng tin vào ấn tượng đầu tiên.",
        },
        "headline_text": _clean_text(title, 54).upper() or "SỰ THẬT BẤT NGỜ",
        "thumbnail_hook": "SỰ THẬT BẤT NGỜ",
        "hero_beat_id": "b04",
        "beats": [
            {
                "id": bid,
                "slot_type": sl,
                "beat_role": role,
                "fact_ids": ["F1"],
                "intensity": 5 if sl == "twist_reveal" else 3,
                "src_start": round(i * seg, 2),
                "src_end": round(min(dur, (i + 1) * seg), 2),
                "voice": voice,
                "visual_intent": title,
                "visual_source": "source_video",
                "impact_fx": "slow_push_in" if i % 2 == 0 else "none",
                "orig_audio_mode": "mute",
                "evidence_mode": "none",
                "focus_xy": [0.5, 0.5],
            }
            for i, (bid, sl, role, voice) in enumerate(slots)
        ],
    }


def _build_beats_from_merged(
    raw_beats: Sequence[dict[str, Any]],
    dur: float,
    *,
    shots: Sequence[ShotInfo],
    hard_banned: set[str],
    spoiler_set: set[str],
    lock_source_video: bool,
    narrative_mode: NarrativeMode,
    callout_reveal_mode: CalloutRevealMode,
    preset: TargetDurationPreset,
) -> tuple[list[VirallsBeat], str]:
    shot_map = {s.shot_id.upper(): s for s in shots}
    max_i5, max_fr = pacing_budget_for_beats(len(raw_beats), preset)
    used_i5 = used_fr = 0
    out: list[VirallsBeat] = []
    n_tot = max(1, len(raw_beats))
    seg = max(1.0, dur / n_tot)

    for idx, rb in enumerate(raw_beats):
        bid = str(rb.get("id") or f"b{idx + 1:02d}").strip()
        sl = infer_slot_type(rb, idx, n_tot)
        role_raw = str(rb.get("beat_role") or "build").strip().lower()
        role: BeatRole = (
            role_raw if role_raw in _VALID_BEAT_ROLES else "build"  # type: ignore[assignment]
        )
        v_src_raw = str(rb.get("visual_source") or "source_video").strip().lower()
        v_src: VisualSource = (
            "source_video"
            if (lock_source_video or v_src_raw not in ("source_video", "wikimedia_photo"))
            else v_src_raw
        )  # type: ignore[assignment]
        raw_sids = [str(x).strip().upper() for x in (rb.get("shot_ids") or ()) if str(x).strip()]
        sids = [
            sid
            for sid in raw_sids
            if sid not in hard_banned
            and (
                not (
                    narrative_mode == "plot_twist_misdirect"
                    and sl in _PRE_TWIST_SLOTS
                    and sid in spoiler_set
                )
            )
        ]
        st = float(rb.get("src_start") if rb.get("src_start") is not None else idx * seg)
        en = float(
            rb.get("src_end") if rb.get("src_end") is not None else min(dur, (idx + 1) * seg)
        )
        if sids and sids[0] in shot_map:
            st, en = shot_map[sids[0]].start, shot_map.get(sids[-1], shot_map[sids[0]]).end
        st = max(0.0, min(st, max(0.0, dur - 0.5)))
        en = max(st + 0.5, min(dur, en))

        fx_raw = str(rb.get("impact_fx") or "none").strip().lower()
        fx: ImpactFx = fx_raw if fx_raw in _VALID_IMPACT_FX else "none"  # type: ignore[assignment]
        if callout_reveal_mode == "off" and fx == "freeze_red_callout":
            fx = "slow_push_in"
        if fx == "freeze_red_callout":
            if used_fr >= max_fr:
                fx = "punch_zoom_shake"
            else:
                used_fr += 1

        inten = max(1, min(5, int(rb.get("intensity") or 2)))
        if inten == 5:
            if used_i5 >= max_i5:
                inten = 4
            else:
                used_i5 += 1

        orig_m_raw = str(rb.get("orig_audio_mode") or "mute").strip().lower()
        orig_m: OrigAudioMode = (
            orig_m_raw if orig_m_raw in _VALID_AUDIO_MODES else "mute"  # type: ignore[assignment]
        )
        ev_raw = str(rb.get("evidence_mode") or "none").strip().lower()
        ev_m: EvidenceMode = (
            ev_raw if ev_raw in _VALID_EVIDENCE_MODES else "none"  # type: ignore[assignment]
        )
        b_entity = str(rb.get("broll_entity_en") or "").strip()
        b_query = str(rb.get("broll_query") or "").strip()
        if v_src == "wikimedia_photo" and not (b_entity or b_query):
            v_src = "source_video"

        raw_fx = rb.get("focus_xy")
        fx_pt = (0.5, 0.5)
        if isinstance(raw_fx, (list, tuple)) and len(raw_fx) == 2:
            try:
                fx_x, fx_y = float(raw_fx[0]), float(raw_fx[1])
                if fx_x > 1.5 or fx_y > 1.5:
                    fx_x, fx_y = fx_x / 1000.0, fx_y / 1000.0
                if (fx_x >= 0.92 and fx_y >= 0.92) or (fx_x <= 0.08 and fx_y <= 0.08):
                    fx_pt = (0.5, 0.5)
                else:
                    fx_pt = (
                        round(max(0.15, min(0.85, fx_x)), 3),
                        round(max(0.15, min(0.85, fx_y)), 3),
                    )
            except Exception:
                fx_pt = (0.5, 0.5)

        out.append(
            VirallsBeat(
                id=bid,
                beat_role=role,
                intensity=inten,
                src_start=round(st, 3),
                src_end=round(en, 3),
                voice=_clean_text(str(rb.get("voice") or ""), 280),
                orig_audio_mode=orig_m,
                impact_fx=fx,
                impact_offset_ratio=max(
                    0.0, min(1.0, float(rb.get("impact_offset_ratio") or 0.65))
                ),
                focus_xy=fx_pt,
                callout_text="",
                sfx_query=rb.get("sfx_query"),
                shot_ids=[] if v_src == "wikimedia_photo" else sids,
                focus_shot_id=rb.get("focus_shot_id"),
                focus_subject=str(rb.get("focus_subject") or ""),
                visual_match=str(rb.get("visual_match") or ""),
                evidence_mode=ev_m,
                visual_source=v_src,
                visual_intent=str(rb.get("visual_intent") or ""),
                slot_type=sl,
                fact_ids=[str(f) for f in (rb.get("fact_ids") or ()) if str(f).strip()],
                broll_entity_en=b_entity,
                broll_query=b_query,
            )
        )
    hero_id = next(
        (b.id for b in out if b.impact_fx in STRONG_IMPACT_FX),
        out[min(len(out) - 1, max(0, len(out) // 2))].id if out else "b01",
    )
    return out, hero_id


def generate_viralls_script(
    source_path: Path,
    source_meta: SourceMeta,
    tone: str = "shock_twist",
    transcript: str = "",
    *,
    narrative_mode: NarrativeMode | None = None,
    validate_blueprint_retry: bool | None = None,
    contact_sheet_path: Path | None = None,
    context_notes: str = "",
    topic_prompt: str = "",
    story_angle: str = "",
    reference_urls: Sequence[str] = (),
    callout_reveal_mode: CalloutRevealMode = "off",
    mute_source_on_vo: bool = True,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    director_model: VirallsDirectorModel | str = DEFAULT_VIRALLS_DIRECTOR_MODEL,
    reuse_existing_contact_sheet: bool = False,
    api_key: str | None = None,
    workspace_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    reference_transport: httpx.BaseTransport | None = None,
    allow_offline_fallback: bool = False,
) -> VirallsScriptResult:
    """Chạy Đạo diễn 3 Bước tách biệt (A: Sự thật -> B: Văn nói -> C: Beats) + Casting hình ảnh."""
    _ = mute_source_on_vo
    src = Path(source_path)
    cs_path = (
        Path(contact_sheet_path)
        if contact_sheet_path
        else (
            src.parent.parent / "contact_sheet.jpg"
            if src.parent.name == "build"
            else src.with_name("contact_sheet.jpg")
        )
    )
    shots = list(source_meta.shots or [])
    if not shots and not reuse_existing_contact_sheet and src.is_file():
        shots = detect_shots(src)
    eff_tr = (transcript or source_meta.transcript or "").strip()
    if shots and any(s.audio_tag is None for s in shots) and src.is_file():
        shots = analyze_shot_audio_highlights(src, shots, transcript=eff_tr)
    if shots and eff_tr and not any(s.source_transcript for s in shots):
        shots = attach_shot_transcripts(shots, eff_tr)

    if reuse_existing_contact_sheet and cs_path.is_file():
        with Image.open(cs_path) as im:
            cw, ch = im.size
        cs_meta = ContactSheetMeta(
            image_path=cs_path,
            extra_image_paths=sorted(cs_path.parent.glob(f"{cs_path.stem}_p*{cs_path.suffix}")),
            width=cw,
            height=ch,
            cols=6 if cw >= 1400 else 4,
            rows=4,
            frame_count=len(shots) or 16,
            duration_sec=float(source_meta.duration_sec or 15.0),
            shot_ids=[s.shot_id for s in shots],
        )
    elif shots:
        cs_meta = extract_shot_contact_sheet(src, shots[:108], cs_path)
    else:
        cs_meta = extract_timestamped_contact_sheet(src, cs_path, max_frames=24)

    if shots:
        shots = (
            [
                s.model_copy(
                    update={
                        "visual_cluster_id": cs_meta.shot_clusters.get(
                            s.shot_id, s.visual_cluster_id
                        )
                    }
                )
                for s in shots
            ]
            if cs_meta.shot_clusters
            else dedupe_visual_shots(src if src.is_file() else None, shots)
        )

    dur = float(source_meta.duration_sec or cs_meta.duration_sec or 5.0)
    s_info = probe_media_info(src) if src.is_file() else None
    src_aspect = (
        (float(s_info.width) / float(s_info.height))
        if (s_info and s_info.width and s_info.height)
        else None
    )
    eff_mode: NarrativeMode = narrative_mode or default_narrative_mode_for_tone(tone)
    lock_src = should_lock_source_video_only(
        source_duration_sec=dur,
        src_aspect=src_aspect,
        narrative_mode=eff_mode,
        original_duration_sec=source_meta.original_duration_sec,
        selected_story_chapter=source_meta.selected_story_chapter,
    )
    eff_notes = (context_notes or source_meta.context_notes or "").strip()
    eff_topic = (topic_prompt or source_meta.topic_prompt or "").strip()
    eff_angle = (story_angle or source_meta.story_angle or "").strip()
    ref_snippets = fetch_reference_snippets(
        reference_urls or source_meta.reference_urls, transport=reference_transport
    )
    eff_preset, _cfg, _ = compute_density_capped_preset(eff_tr, target_duration_preset)
    model_used = resolve_viralls_director_model(director_model)[0]
    used_fb = False
    fb_reason = ""
    clean_facts: dict[str, Any] = {}
    spoken_narrative = ""

    try:
        clean_facts, m_a = extract_clean_facts(
            source_meta,
            dur,
            eff_tr,
            topic_prompt=eff_topic,
            story_angle=eff_angle,
            context_notes=eff_notes,
            reference_snippets=ref_snippets,
            director_model=str(director_model),
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        spoken_narrative, m_b = draft_spoken_narrative(
            clean_facts,
            dur,
            tone=tone,
            narrative_mode=eff_mode,
            target_duration_preset=eff_preset,
            topic_prompt=eff_topic,
            story_angle=eff_angle,
            context_notes=eff_notes,
            director_model=m_a,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        p1, m1 = segment_to_story_plan(
            clean_facts,
            spoken_narrative,
            source_meta,
            dur,
            narrative_mode=eff_mode,
            tone=tone,
            target_duration_preset=eff_preset,
            callout_reveal_mode=callout_reveal_mode,
            director_model=m_b,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
        do_val = (
            (transport is None and dur >= 15.0)
            if validate_blueprint_retry is None
            else validate_blueprint_retry
        )
        if do_val:
            chk = validate_viral_blueprint(
                p1,
                narrative_mode=eff_mode,
                transcript=spoken_narrative or eff_tr,
                duration_sec=dur,
                target_duration_preset=eff_preset,
            )
            if not chk["ok"]:
                p1_retry, m1_retry = segment_to_story_plan(
                    clean_facts,
                    spoken_narrative,
                    source_meta,
                    dur,
                    narrative_mode=eff_mode,
                    tone=tone,
                    target_duration_preset=eff_preset,
                    callout_reveal_mode=callout_reveal_mode,
                    director_model=m1,
                    extra_feedback="\n".join(f"- {x}" for x in chk["issues"]),
                    api_key=api_key,
                    workspace_dir=workspace_dir,
                    transport=transport,
                )
                chk2 = validate_viral_blueprint(
                    p1_retry,
                    narrative_mode=eff_mode,
                    transcript=spoken_narrative or eff_tr,
                    duration_sec=dur,
                    target_duration_preset=eff_preset,
                )
                if len(chk2["issues"]) <= len(chk["issues"]):
                    p1, m1 = p1_retry, m1_retry
        p2, model_used = _pass2_cast_visuals_to_beats(
            p1,
            cs_meta.image_path,
            dur,
            narrative_mode=eff_mode,
            lock_source_video=lock_src,
            extra_sheets=cs_meta.extra_image_paths,
            shots=shots,
            callout_reveal_mode=callout_reveal_mode,
            director_model=m1,
            api_key=api_key,
            workspace_dir=workspace_dir,
            transport=transport,
        )
    except Exception as exc:
        if not allow_offline_fallback:
            raise
        used_fb, fb_reason = True, str(exc)
        p1 = _offline_fallback_script(source_meta, dur, tone, narrative_mode=eff_mode)
        p2 = {}

    p1_beats = [b for b in (p1.get("beats") or []) if isinstance(b, dict)]
    p2_by_id = {
        str(b.get("id") or "").strip(): b
        for b in (p2.get("beats") or [])
        if isinstance(b, dict) and b.get("id")
    }
    merged_raw: list[dict[str, Any]] = []
    for idx, b1 in enumerate(p1_beats):
        bid = str(b1.get("id") or f"b{idx + 1:02d}").strip()
        b2 = p2_by_id.get(bid, {})
        merged_raw.append(
            {
                **b1,
                **b2,
                "id": bid,
                "slot_type": infer_slot_type(b1, idx, len(p1_beats)),
                "voice": b1.get("voice") or b2.get("voice") or "",
            }
        )

    def _upper_ids(v: Any) -> list[str]:
        return list(dict.fromkeys(str(x).strip().upper() for x in (v or ()) if str(x).strip()))

    burned = _upper_ids(p2.get("burned_in_text_banned_ids"))
    meme = _upper_ids(p2.get("off_topic_meme_banned_ids"))
    story_txt_all = " ".join(
        [
            str(p1.get("headline_text") or ""),
            *(str(b.get("voice") or "") for b in merged_raw),
        ]
    )
    off_brand = list(
        dict.fromkeys(
            [
                *_upper_ids(p2.get("off_topic_brand_banned_ids")),
                *detect_off_brand_transcript_shots(shots, story_txt_all),
            ]
        )
    )
    spoiler = _upper_ids(p2.get("spoiler_shot_ids"))
    base_ban = _upper_ids(p2.get("banned_shot_ids"))
    talking_head_ids = _upper_ids(p2.get("talking_head_cabin_ids"))
    talking_head_set = set(talking_head_ids)
    if talking_head_set and shots:
        shots = [
            s.model_copy(
                update={
                    "is_talking_head_cabin": s.is_talking_head_cabin
                    or (s.shot_id.upper() in talking_head_set)
                }
            )
            for s in shots
        ]
    auto_ban = [s.upper() for s in cs_meta.auto_banned_shot_ids]
    all_ban = list(dict.fromkeys([*base_ban, *burned, *meme, *off_brand, *auto_ban]))
    hard_ban = set(burned) | set(meme) | set(off_brand) | set(auto_ban)

    beats, fb_hero = _build_beats_from_merged(
        merged_raw,
        dur,
        shots=shots,
        hard_banned=hard_ban,
        spoiler_set=set(spoiler),
        lock_source_video=lock_src,
        narrative_mode=eff_mode,
        callout_reveal_mode=callout_reveal_mode,
        preset=eff_preset,
    )
    headline = _clean_text(
        str(
            p1.get("headline_text")
            or p2.get("headline_text")
            or source_meta.original_title
            or "SỰ THẬT BẤT NGỜ"
        ),
        56,
    ).upper()
    thumb_hook = _clean_text(str(p1.get("thumbnail_hook") or headline), 42).upper()
    hero_id = str(p2.get("hero_beat_id") or p1.get("hero_beat_id") or fb_hero)
    if hero_id not in {b.id for b in beats}:
        hero_id = fb_hero
    beats, hero_id = _maybe_insert_pause_listen_quote(
        beats,
        clean_facts,
        source_meta,
        dur,
        shots=shots,
        hard_banned=hard_ban,
        hero_beat_id=hero_id,
    )
    hero_b = next((b for b in beats if b.id == hero_id), beats[0] if beats else None)
    bp = parse_story_blueprint(p1.get("story_blueprint"), fallback_mode=eff_mode)
    central_subject = str(
        clean_facts.get("central_subject") or (bp.central_subject if bp else "") or ""
    ).strip()
    core_thesis = str(clean_facts.get("core_thesis") or "").strip()
    if central_subject and bp is not None and not bp.central_subject:
        bp = bp.model_copy(update={"central_subject": central_subject})
    if central_subject:
        subj_low = central_subject.lower()
        beats = [
            b.model_copy(
                update={
                    "broll_entity_en": b.broll_entity_en or central_subject,
                    "broll_query": (
                        b.broll_query
                        if (subj_low in b.broll_query.lower() or not b.broll_query)
                        else f"{central_subject} {b.broll_query}".strip()
                    ),
                }
            )
            if b.visual_source == "wikimedia_photo"
            else b
            for b in beats
        ]

    return VirallsScriptResult(
        headline_text=headline,
        thumbnail_hook=thumb_hook,
        hero_beat_id=hero_id,
        beats=beats,
        thumbnail=ThumbnailConfig(
            preset="red_spotlight",
            hook_text=thumb_hook,
            hero_beat_id=hero_id,
            focus_xy=hero_b.focus_xy if hero_b else (0.5, 0.5),
        ),
        contact_sheet=cs_meta,
        shots=shots,
        banned_shot_ids=all_ban,
        burned_in_text_banned_ids=burned,
        off_topic_meme_banned_ids=meme,
        off_topic_brand_banned_ids=off_brand,
        talking_head_cabin_shot_ids=talking_head_ids,
        story_blueprint=bp,
        central_subject=central_subject,
        core_thesis=core_thesis,
        spoken_narrative=spoken_narrative,
        model=model_used,
        director_model_used=model_used,
        used_fallback=used_fb,
        fallback_reason=fb_reason,
    )


def story_plan_from_project(project: VirallsProject) -> StoryPlan:
    """Chuyển `VirallsProject` thành `StoryPlan` bất biến kèm `PronunciationResult` từng beat."""
    eff_mode: NarrativeMode = project.style.narrative_mode or default_narrative_mode_for_tone(
        project.style.narrative_tone
    )
    total = len(project.beats)
    specs: list[StoryBeatSpec] = []
    for idx, b in enumerate(project.beats):
        pron = analyze_pronunciation(b.voice or "")
        specs.append(
            StoryBeatSpec(
                beat_id=b.id,
                slot_type=infer_slot_type(b, idx, total),
                beat_role=b.beat_role,
                fact_ids=tuple(b.fact_ids),
                voice=b.voice,
                spoken_text=pron.spoken_text,
                display_tokens=pron.display_tokens,
                spoken_syllables=pron.spoken_syllables,
                token_map=pron.token_map,
                intensity=b.intensity,
                preferred_shot_id=b.shot_ids[0].upper() if b.shot_ids else None,
                src_start=float(b.src_start),
                src_end=float(b.src_end),
                visual_intent=b.visual_intent,
                broll_entity_en=b.broll_entity_en,
                broll_query=b.broll_query,
                visual_source=b.visual_source,
                visual_match=b.visual_match,
                impact_fx=b.impact_fx,
                impact_offset_ratio=float(b.impact_offset_ratio),
                focus_xy=tuple(b.focus_xy),  # type: ignore[arg-type]
                callout_text=b.callout_text or "",
                sfx_query=b.sfx_query,
                orig_audio_mode=b.orig_audio_mode,
                evidence_mode=b.evidence_mode,
            )
        )
    story_txt = " ".join(
        [
            project.style.headline_text or "",
            *(b.voice or "" for b in project.beats),
        ]
    )
    det_off_brand = detect_off_brand_transcript_shots(project.source.shots, story_txt)
    hard_ban = tuple(
        dict.fromkeys(
            [
                *(s.upper() for s in project.script_meta.burned_in_text_banned_ids),
                *(s.upper() for s in project.script_meta.off_topic_meme_banned_ids),
                *(s.upper() for s in project.script_meta.off_topic_brand_banned_ids),
                *det_off_brand,
            ]
        )
    )
    all_ban = tuple(
        dict.fromkeys([*(s.upper() for s in project.source.banned_shot_ids), *hard_ban])
    )
    talking_head_ids = tuple(
        dict.fromkeys(
            [
                *(s.upper() for s in project.script_meta.talking_head_cabin_shot_ids),
                *(s.upper() for s in project.source.talking_head_cabin_shot_ids),
                *(s.shot_id.upper() for s in project.source.shots if s.is_talking_head_cabin),
            ]
        )
    )
    central_subject = (
        (project.script_meta.central_subject or "").strip()
        or (
            project.script_meta.story_blueprint.central_subject
            if project.script_meta.story_blueprint
            else ""
        )
        or ""
    ).strip()
    return StoryPlan(
        slug=project.slug,
        headline_text=project.style.headline_text,
        narrative_mode=eff_mode,
        narrative_tone=project.style.narrative_tone,
        preset=project.style.target_duration_preset,
        blueprint=project.script_meta.story_blueprint,
        beats=tuple(specs),
        banned_shot_ids=all_ban,
        hard_banned_shot_ids=hard_ban,
        spoiler_shot_ids=(),
        director_model_used=project.script_meta.director_model_used or project.style.director_model,
        central_subject=central_subject,
        talking_head_cabin_shot_ids=talking_head_ids,
    )


def normalize_updated_beats(
    beats: Sequence[VirallsBeat],
    duration_sec: float,
    *,
    hero_beat_id: str = "",
) -> tuple[list[VirallsBeat], str]:
    """Chuẩn hóa [src_start, src_end], PacingGovernor (<=2 intensity=5) và hero_beat_id."""
    dur = max(1.0, float(duration_sec or 60.0))
    out: list[VirallsBeat] = []
    high_cnt = 0
    prev_freeze = False
    for idx, b in enumerate(beats):
        bid = str(b.id or f"b{idx + 1:02d}").strip()
        s = max(0.0, min(dur - 0.5, float(b.src_start)))
        e = max(s + 0.5, min(dur, float(b.src_end)))
        inten = int(b.intensity)
        if inten >= 5:
            if high_cnt >= 2:
                inten = 4
            else:
                high_cnt += 1
        fx = b.impact_fx
        if fx == "freeze_red_callout":
            if prev_freeze:
                fx = "slow_push_in"
            else:
                prev_freeze = True
        else:
            prev_freeze = False
        out.append(
            b.model_copy(
                update={
                    "id": bid,
                    "src_start": round(s, 3),
                    "src_end": round(e, 3),
                    "intensity": inten,
                    "impact_fx": fx,
                }
            )
        )
    ids = {b.id for b in out}
    if hero_beat_id and hero_beat_id in ids:
        return out, hero_beat_id
    fallback_hero = next((b.id for b in out if b.intensity == 5), out[0].id if out else "")
    return out, fallback_hero
