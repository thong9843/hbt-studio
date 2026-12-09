"""Channel Radar (yt-dlp --flat-playlist) và Smart Ingest (<=90s / --download-sections)."""

from __future__ import annotations

import html
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from hbt.config import load_settings
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.pipeline.whisper import WhisperConfig, WhisperFailed, is_installed, run_whisper
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.shared.llm.gemini import GeminiClientError, generate_structured_json
from hbt.viralls.audio_evidence import analyze_shot_audio_highlights
from hbt.viralls.models import (
    DEFAULT_SOURCE_CACHE_MAX_BYTES,
    VIRALLS_AI_MODEL,
    IngestResult,
    SelectedSegment,
    ShotInfo,
    SourceMeta,
    TargetDurationPreset,
    ViralCandidate,
)
from hbt.viralls.storage import cleanup_source_cache

logger = logging.getLogger(__name__)

YTDLP_FORMAT_H264_1080P = (
    "bestvideo[height<=1080][vcodec^=avc1]+bestaudio[ext=m4a]/"
    "best[height<=1080][ext=mp4]/best[height<=1080]"
)
SHORT_CLIP_MAX_SEC = 90.0
SECTION_MIN_SEC = 45.0
SECTION_MAX_SEC = 90.0


def _yt_dlp_base_cmd() -> list[str]:
    """Ưu tiên `python -m yt_dlp` trong venv hiện tại, fallback sang binary `yt-dlp`."""
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    raise RuntimeError(
        "Chưa cài `yt-dlp` trong backend/.venv. "
        "Chạy: backend/.venv/Scripts/python -m pip install yt-dlp"
    )


def _run_yt_dlp(args: list[str], *, timeout: float = 180.0) -> str:
    """Chạy `yt-dlp` ở mức ưu tiên thấp trên Windows và trả stdout UTF-8."""
    cmd = [*_yt_dlp_base_cmd(), *args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        tail = "\n".join(detail.splitlines()[-10:])
        raise RuntimeError(f"yt-dlp lỗi (mã {proc.returncode}): {tail}")
    return proc.stdout


def _normalize_radar_target(target: str, limit: int) -> str:
    """Chuẩn hóa URL kênh / `@handle` / từ khóa tìm kiếm thành đầu vào cho `yt-dlp`."""
    clean = (target or "").strip()
    if not clean:
        raise ValueError("Thiếu URL kênh, @handle hoặc từ khóa tìm kiếm")
    if re.match(r"^https?://", clean, re.IGNORECASE):
        return clean
    if clean.startswith("@"):
        handle = clean.split("/", 1)[0].strip()
        return f"https://www.youtube.com/{handle}/shorts"
    return f"ytsearch{max(1, int(limit))}:{clean}"


def _pick_thumbnail_url(entry: dict[str, Any]) -> str:
    thumb = str(entry.get("thumbnail") or "").strip()
    if thumb:
        return thumb
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list):
        for item in reversed(thumbs):
            if isinstance(item, dict) and item.get("url"):
                return str(item["url"]).strip()
    return ""


def _flatten_entries(raw_entries: Any) -> list[dict[str, Any]]:
    """Làm phẳng cây `entries` (kênh YouTube đôi khi lồng tab Shorts/Videos)."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw_entries, list):
        return out
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        nested = item.get("entries")
        if isinstance(nested, list) and nested:
            out.extend(_flatten_entries(nested))
        else:
            out.append(item)
    return out


def _parse_flat_playlist_entries(payload: dict[str, Any], limit: int) -> list[ViralCandidate]:
    """Chuyển JSON từ `yt-dlp --flat-playlist --dump-single-json` thành `ViralCandidate`."""
    channel_fallback = str(
        payload.get("channel") or payload.get("uploader") or payload.get("title") or ""
    ).strip()
    candidates: list[ViralCandidate] = []
    for entry in _flatten_entries(payload.get("entries")):
        vid = str(entry.get("id") or "").strip()
        raw_url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
        if raw_url and not re.match(r"^https?://", raw_url, re.IGNORECASE) and vid:
            raw_url = f"https://www.youtube.com/watch?v={vid}"
        elif not raw_url and vid:
            raw_url = f"https://www.youtube.com/watch?v={vid}"
        if not raw_url:
            continue
        title = str(entry.get("title") or vid or "Clip không tiêu đề").strip()
        if title in ("[Deleted video]", "[Private video]"):
            continue
        channel = str(
            entry.get("channel") or entry.get("uploader") or channel_fallback or ""
        ).strip()
        try:
            dur = max(0.0, float(entry.get("duration") or 0.0))
        except (TypeError, ValueError):
            dur = 0.0
        try:
            views = max(0, int(entry.get("view_count") or 0))
        except (TypeError, ValueError):
            views = 0

        candidates.append(
            ViralCandidate(
                video_id=vid or raw_url,
                url=raw_url,
                title=title,
                channel=channel,
                duration_sec=round(dur, 2),
                view_count=views,
                thumbnail=_pick_thumbnail_url(entry),
            )
        )
        if len(candidates) >= max(1, int(limit)):
            break
    return candidates


def _rank_candidates_offline(
    candidates: list[ViralCandidate], top_k: int = 5
) -> list[ViralCandidate]:
    """Fallback tất định khi offline: ưu tiên `view_count` và clip ngắn 15–90s."""
    if not candidates:
        return []
    max_views = max((c.view_count for c in candidates), default=1) or 1

    def _score(cand: ViralCandidate) -> tuple[float, int]:
        view_ratio = cand.view_count / max_views
        dur = cand.duration_sec
        dur_bonus = 0.25 if 15.0 <= dur <= 90.0 else (0.10 if 0.0 < dur < 15.0 else 0.0)
        return (view_ratio + dur_bonus, cand.view_count)

    ordered = sorted(candidates, key=_score, reverse=True)[: max(1, int(top_k))]
    out: list[ViralCandidate] = []
    for idx, cand in enumerate(ordered):
        view_ratio = cand.view_count / max_views
        dur_bonus = 18 if 15.0 <= cand.duration_sec <= 90.0 else 5
        score = max(35, min(99, int(round(45 + view_ratio * 35 + dur_bonus - idx * 2))))
        reason = (
            f"{cand.view_count:,} lượt xem, thời lượng {cand.duration_sec:.0f}s phù hợp Shorts"
            if cand.view_count > 0
            else f"Thời lượng {cand.duration_sec:.0f}s phù hợp cắt dựng nhanh"
        )
        out.append(
            cand.model_copy(
                update={
                    "viral_score": score,
                    "curiosity_hook": cand.curiosity_hook or cand.title[:60],
                    "reason": cand.reason or reason,
                }
            )
        )
    return out


def scan_channel_or_search(
    target: str,
    limit: int = 25,
    *,
    top_k: int = 5,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[ViralCandidate]:
    """Quét kênh / `@handle` / từ khóa bằng `--flat-playlist` (0 MB video) và chấm Top 5."""
    normalized = _normalize_radar_target(target, limit)
    base_args = [
        "--flat-playlist",
        "--dump-single-json",
        "--playlist-end",
        str(max(1, int(limit))),
        "--no-warnings",
        "--ignore-errors",
    ]
    raw_out = _run_yt_dlp([*base_args, normalized], timeout=60.0)
    payload = json.loads(raw_out or "{}")
    candidates = _parse_flat_playlist_entries(payload, limit)

    # Nếu @handle ở tab /shorts không có video, thử fallback sang /videos
    if not candidates and target.strip().startswith("@") and normalized.endswith("/shorts"):
        alt_url = normalized[: -len("/shorts")] + "/videos"
        raw_alt = _run_yt_dlp([*base_args, alt_url], timeout=60.0)
        candidates = _parse_flat_playlist_entries(json.loads(raw_alt or "{}"), limit)

    if not candidates:
        return []

    items_for_ai = [
        {
            "video_id": c.video_id,
            "title": c.title,
            "channel": c.channel,
            "duration_sec": c.duration_sec,
            "view_count": c.view_count,
        }
        for c in candidates
    ]
    system_prompt = (
        "Bạn là biên tập viên kênh Shorts/TikTok viral tiếng Việt (Hay Biết Tuốt). "
        "Hãy chấm điểm tiềm năng gây tò mò / sốc / cú lật và chọn ra tối đa "
        f"{top_k} video hấp dẫn nhất từ danh sách metadata bên dưới."
    )
    user_prompt = (
        f"Danh sách ứng viên ({len(items_for_ai)} clip):\n"
        f"{json.dumps(items_for_ai, ensure_ascii=False)}\n\n"
        "Trả về JSON đúng cấu trúc:\n"
        '{"ranked": [{"video_id": "...", "viral_score": 1..100, '
        '"curiosity_hook": "câu hook tiếng Việt <= 12 từ", '
        '"reason": "lý do ngắn gọn vì sao clip này hút view"}]}\n'
        f"Chỉ giữ lại tối đa {top_k} mục có điểm cao nhất."
    )
    try:
        parsed, _ = generate_structured_json(
            system_prompt,
            user_prompt,
            model=VIRALLS_AI_MODEL,
            models=[VIRALLS_AI_MODEL],
            api_key=api_key,
            temperature=0.35,
            timeout=25.0,
            transport=transport,
        )
        by_id = {c.video_id: c for c in candidates}
        ranked: list[ViralCandidate] = []
        seen: set[str] = set()
        for row in parsed.get("ranked") or []:
            if not isinstance(row, dict):
                continue
            vid = str(row.get("video_id") or "").strip()
            if vid not in by_id or vid in seen:
                continue
            seen.add(vid)
            try:
                score = max(1, min(100, int(row.get("viral_score") or 70)))
            except (TypeError, ValueError):
                score = 70
            ranked.append(
                by_id[vid].model_copy(
                    update={
                        "viral_score": score,
                        "curiosity_hook": str(row.get("curiosity_hook") or "").strip()
                        or by_id[vid].title[:60],
                        "reason": str(row.get("reason") or "").strip()
                        or "Được AI đề xuất từ Channel Radar",
                    }
                )
            )
            if len(ranked) >= max(1, int(top_k)):
                break
        if ranked:
            ranked.sort(key=lambda item: item.viral_score, reverse=True)
            return ranked
    except (GeminiClientError, Exception) as exc:
        logger.info("Channel Radar dùng fallback offline (%s)", exc)

    return _rank_candidates_offline(candidates, top_k=top_k)


def _extract_channel_handle(meta: dict[str, Any]) -> str:
    uploader_id = str(meta.get("uploader_id") or "").strip()
    if uploader_id.startswith("@"):
        return uploader_id
    for key in ("channel_url", "uploader_url"):
        raw = str(meta.get(key) or "")
        match = re.search(r"/@([A-Za-z0-9_.-]+)", raw)
        if match:
            return f"@{match.group(1)}"
    if uploader_id and not uploader_id.startswith("UC"):
        return f"@{uploader_id}"
    return ""


_TIMESTAMP_TAG_RE = re.compile(r"\[\d+(?::\d+)?(?:\.\d+)?s?\]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _count_transcript_words(text: str) -> int:
    """Đếm số từ thật trong transcript (loại nhãn thời gian `[MM:SS.s]`)."""
    no_tags = _TIMESTAMP_TAG_RE.sub(" ", text or "")
    return len(re.findall(r"[^\W_]+", no_tags))


def _format_syllables_transcript(syllables: Sequence[tuple[str, float, float]]) -> str:
    """Gom chuỗi âm tiết Whisper thành các dòng `[MM:SS.s] câu thoại` gọn cho LLM."""
    if not syllables:
        return ""
    lines: list[str] = []
    chunk_words: list[str] = []
    chunk_start = float(syllables[0][1])
    prev_end = chunk_start

    for word, st, en in syllables:
        clean_w = str(word or "").strip()
        if not clean_w:
            continue
        if chunk_words and (
            (st - prev_end) > 0.75 or (en - chunk_start) >= 4.2 or len(chunk_words) >= 14
        ):
            mins = int(chunk_start // 60)
            rem = chunk_start - mins * 60
            lines.append(f"[{mins:02d}:{rem:04.1f}] {' '.join(chunk_words)}")
            chunk_words = []
            chunk_start = float(st)
        if not chunk_words:
            chunk_start = float(st)
        chunk_words.append(clean_w)
        prev_end = float(en)

    if chunk_words:
        mins = int(chunk_start // 60)
        rem = chunk_start - mins * 60
        lines.append(f"[{mins:02d}:{rem:04.1f}] {' '.join(chunk_words)}")
    return "\n".join(lines[:100])


def extract_source_transcript_whisper(
    source_path: Path,
    *,
    models_dir: Path | None = None,
    timeout_s: int = 90,
) -> str:
    """Bóc lời thoại nguồn bằng Whisper local khi yt-dlp không lấy được phụ đề."""
    src = Path(source_path)
    if not src.is_file() or not is_installed():
        return ""
    resolved_models = Path(models_dir) if models_dir is not None else load_settings().models_dir
    try:
        with tempfile.TemporaryDirectory(prefix="viralls_whisper_src_") as tmp:
            wav_path = Path(tmp) / "source_16k.wav"
            run_ffmpeg_low_prio(
                [
                    *FFMPEG_RESOURCE_CLAMP,
                    "-i",
                    str(src),
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-c:a",
                    "pcm_s16le",
                    str(wav_path),
                ],
                timeout=45.0,
            )
            if not wav_path.is_file() or wav_path.stat().st_size < 1600:
                return ""
            cfg = WhisperConfig(
                model="small",
                device="cpu",
                timeout=max(20, int(timeout_s)),
                models_dir=resolved_models,
            )
            wrun = run_whisper(wav_path, "", cfg, log=lambda msg: logger.debug("%s", msg))
            return _format_syllables_transcript(wrun.syllables)
    except (WhisperFailed, Exception) as exc:
        logger.info("Không bóc được transcript Whisper cho %s (%s)", src.name, exc)
        return ""


def _trim_snippet_words(text: str, max_chars: int = 600) -> str:
    clean = " ".join(html.unescape(_HTML_TAG_RE.sub(" ", text or "")).split()).strip()
    if len(clean) <= max_chars:
        return clean
    cut = clean[: max_chars - 1].rsplit(" ", 1)[0].strip()
    return cut if len(cut) >= max_chars // 2 else clean[: max_chars - 1].strip()


def _extract_meta_content(page_html: str, *names: str) -> str:
    for name in names:
        esc = re.escape(name)
        m = re.search(
            rf'<meta[^>]+(?:property|name)=["\']{esc}["\'][^>]+content=["\'](.*?)["\']',
            page_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not m:
            m = re.search(
                rf'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:property|name)=["\']{esc}["\']',
                page_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def fetch_reference_snippets(
    urls: Sequence[str],
    *,
    timeout: float = 4.0,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Lấy tiêu đề / og:description gọn (<= 600 ký tự/link, chỉ http/https) cho AI Vision."""
    clean_urls: list[str] = []
    seen: set[str] = set()
    for raw in urls or ():
        u = str(raw or "").strip()
        if not u or u in seen:
            continue
        if not re.match(r"^https?://", u, re.IGNORECASE):
            continue
        seen.add(u)
        clean_urls.append(u)
        if len(clean_urls) >= 5:
            break

    if not clean_urls:
        return ""

    blocks: list[str] = []
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (compatible; HBT-Studio/1.0)"},
        transport=transport,
    ) as client:
        for u in clean_urls:
            title_txt = ""
            desc_txt = ""
            try:
                resp = client.get(u)
                if resp.status_code < 400:
                    raw_html = resp.text[:250_000]
                    og_title = _extract_meta_content(raw_html, "og:title", "twitter:title")
                    m_title = re.search(
                        r"<title[^>]*>(.*?)</title>", raw_html, flags=re.IGNORECASE | re.DOTALL
                    )
                    title_txt = og_title or (m_title.group(1).strip() if m_title else "")
                    desc_txt = _extract_meta_content(
                        raw_html, "og:description", "description", "twitter:description"
                    )
            except Exception:
                pass
            combined = " — ".join(p for p in (title_txt, desc_txt) if p)
            snippet = _trim_snippet_words(combined, 600) if combined else ""
            if snippet:
                blocks.append(f"- {u}: {snippet}")
            else:
                blocks.append(f"- Link tham khảo: {u}")
    return "\n".join(blocks)


_SEGMENT_PRESET_BUDGETS: dict[TargetDurationPreset, dict[str, Any]] = {
    "short_30s": {
        "seg_count_label": "3–4",
        "seg_len_label": "8–12",
        "min_total_s": 35.0,
        "target_total_label": "38–48",
        "max_total_s": 52.0,
        "n_fallback": 3,
        "seg_len_fallback": 12.0,
    },
    "short_45s": {
        "seg_count_label": "5–6",
        "seg_len_label": "10–18",
        "min_total_s": 65.0,
        "target_total_label": "70–90",
        "max_total_s": 105.0,
        "n_fallback": 5,
        "seg_len_fallback": 15.0,
    },
    "standard_65s": {
        "seg_count_label": "6–7",
        "seg_len_label": "12–20",
        "min_total_s": 90.0,
        "target_total_label": "95–120",
        "max_total_s": 135.0,
        "n_fallback": 6,
        "seg_len_fallback": 17.0,
    },
    "story_100s": {
        "seg_count_label": "7–8",
        "seg_len_label": "14–22",
        "min_total_s": 115.0,
        "target_total_label": "120–145",
        "max_total_s": 155.0,
        "n_fallback": 7,
        "seg_len_fallback": 19.0,
    },
    "deep_180s": {
        "seg_count_label": "10–12",
        "seg_len_label": "14–22",
        "min_total_s": 175.0,
        "target_total_label": "180–215",
        "max_total_s": 225.0,
        "n_fallback": 10,
        "seg_len_fallback": 19.0,
    },
}


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _find_chapter_for_time(t_sec: float, chapters: Sequence[dict[str, Any]]) -> str:
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        st = float(ch.get("start_time") or 0.0)
        en = float(ch.get("end_time") or st)
        if st - 0.5 <= t_sec <= en + 0.5:
            title = str(ch.get("title") or "").strip()
            if title:
                return title
    return ""


def _extract_transcript_entries_from_meta(meta: dict[str, Any]) -> list[tuple[float, str]]:
    """Trích toàn bộ câu phụ đề kèm mốc giây phủ suốt 100% thời lượng (không cắt ở dòng 80)."""
    for bucket_key in ("subtitles", "automatic_captions"):
        bucket = meta.get(bucket_key)
        if not isinstance(bucket, dict):
            continue
        ordered_langs: list[str] = [
            k
            for k in bucket
            if k in ("vi", "vi-orig", "vi-VN", "en", "en-orig", "en-US")
            or k.startswith(("vi-", "en-"))
        ]
        # Ưu tiên tiếng Việt trước tiếng Anh; tuyệt đối không tải phụ đề ngôn ngữ lạ (ne, new...)
        ordered_langs.sort(key=lambda x: (0 if x.startswith("vi") else 1, x))
        for lang in ordered_langs:
            tracks = bucket.get(lang)
            if not isinstance(tracks, list):
                continue
            json3_track = next(
                (
                    t
                    for t in tracks
                    if isinstance(t, dict) and t.get("ext") == "json3" and t.get("url")
                ),
                None,
            )
            if not json3_track:
                continue
            try:
                with httpx.Client(timeout=10.0) as client:
                    resp = client.get(str(json3_track["url"]))
                if resp.status_code != 200 or len(resp.content) > 2_500_000:
                    continue
                data = resp.json()
                entries: list[tuple[float, str]] = []
                cur_t: float | None = None
                cur_buf: list[str] = []
                for ev in data.get("events") or []:
                    segs = ev.get("segs") or []
                    txt = "".join(str(s.get("utf8") or "") for s in segs)
                    txt = " ".join(txt.split()).strip()
                    if not txt:
                        continue
                    t_s = max(0.0, float(ev.get("tStartMs") or 0.0) / 1000.0)
                    if cur_t is None:
                        cur_t = t_s
                    cur_buf.append(txt)
                    joined = " ".join(cur_buf)
                    if len(joined) >= 115 or (t_s - cur_t) >= 8.0:
                        entries.append((round(cur_t, 2), joined))
                        cur_t = None
                        cur_buf = []
                if cur_t is not None and cur_buf:
                    entries.append((round(cur_t, 2), " ".join(cur_buf)))
                if entries:
                    return entries
            except Exception:
                continue
    return []


def _summarize_transcript_across_timeline(
    entries: Sequence[tuple[float, str]],
    duration_sec: float,
    *,
    max_chars: int = 4500,
) -> str:
    """Rút gọn transcript chia đều từ 0% đến 96% thời lượng (tránh thiên lệch 2 phút đầu)."""
    if not entries:
        return ""
    dur = max(1.0, float(duration_sec or entries[-1][0] or 1.0))
    if len(entries) <= 36:
        lines = [f"[{_fmt_mmss(t)}] {txt}" for t, txt in entries]
        return "\n".join(lines)[:max_chars]

    bins = min(30, max(8, len(entries) // 3))
    per_bin_cap = max(160, (max_chars // bins) - 10)
    picked: list[str] = []
    for b in range(bins):
        lo = (b / bins) * dur
        hi = ((b + 1) / bins) * dur
        chunk = [e for e in entries if lo <= e[0] < hi] or (
            [
                entries[
                    min(len(entries) - 1, int(round((b / max(1, bins - 1)) * (len(entries) - 1))))
                ]
            ]
        )
        t0 = chunk[0][0]
        merged = " ".join(txt for _, txt in chunk[:4])
        if len(merged) > per_bin_cap:
            merged = merged[:per_bin_cap].rsplit(" ", 1)[0].strip()
        if merged:
            picked.append(f"[{_fmt_mmss(t0)}] {merged}")
    return "\n".join(picked)[:max_chars]


def attach_shot_transcripts(
    shots: Sequence[ShotInfo],
    transcript: str,
    *,
    selected_segments: Sequence[SelectedSegment] = (),
) -> list[ShotInfo]:
    """Ánh xạ lời thoại nguồn theo mốc giây cục bộ vào từng shot (`source_transcript`)."""
    if not shots:
        return []
    broll_spans = [
        (float(seg.local_start), float(seg.local_end))
        for seg in (selected_segments or ())
        if getattr(seg, "is_broll_supplement", False)
    ]
    raw_lines = (transcript or "").splitlines()
    entries: list[tuple[float, str]] = []
    time_re = re.compile(r"^\s*\[(?:(\d+):)?(\d+(?:\.\d+)?)s?\]\s*(.*)$")
    for line in raw_lines:
        m = time_re.match(line)
        if not m:
            continue
        mins = int(m.group(1) or 0)
        secs = float(m.group(2))
        t_val = max(0.0, mins * 60.0 + secs)
        body = re.sub(r"\[[^\]]+\]", " ", m.group(3) or "").strip()
        if body:
            entries.append((t_val, body))

    if not entries and not broll_spans:
        return list(shots)

    entries.sort(key=lambda r: r[0])
    spans: list[tuple[float, float, str]] = []
    for idx, (t0, body) in enumerate(entries):
        est = max(1.2, min(6.5, len(body.split()) / 2.5))
        t1 = t0 + est
        if idx + 1 < len(entries) and entries[idx + 1][0] > t0:
            t1 = min(t1, entries[idx + 1][0])
        spans.append((t0, max(t0 + 0.2, t1), body))

    out: list[ShotInfo] = []
    for sh in shots:
        if any(bs <= sh.mid <= be for bs, be in broll_spans):
            out.append(
                sh.model_copy(update={"source_transcript": "[B-ROLL MINH HỌA CÙNG CHỦ THỂ]"})
            )
            continue
        matched: list[str] = []
        s_lo = max(0.0, sh.start - 0.5)
        s_hi = sh.end + 0.5
        for t0, t1, body in spans:
            if t1 >= s_lo and t0 <= s_hi and body not in matched:
                matched.append(body)
        joined = " ".join(matched).strip()
        if len(joined) > 160:
            joined = joined[:157].rsplit(" ", 1)[0].strip() + "..."
        out.append(sh.model_copy(update={"source_transcript": joined}))
    return out


def _remap_transcript_to_segments(
    entries: Sequence[tuple[float, str]],
    segments: Sequence[SelectedSegment],
) -> str:
    """Ánh xạ transcript gốc sang mốc thời gian cục bộ của từng khúc trong `source.mp4`."""
    if not segments:
        return ""
    lines: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        ch_part = f" | {seg.chapter_title}" if seg.chapter_title else ""
        lines.append(
            f"[PHÂN ĐOẠN {idx}: {seg.local_start:.1f}s..{seg.local_end:.1f}s "
            f"| Gốc {_fmt_mmss(seg.orig_start)}–{_fmt_mmss(seg.orig_end)}{ch_part}]"
        )
        seg_local_dur = max(0.2, seg.local_end - seg.local_start)
        matched = [
            (t, txt) for t, txt in entries if (seg.orig_start - 1.5) <= t <= (seg.orig_end + 1.5)
        ]
        if matched:
            for t_orig, txt in matched[:14]:
                t_loc = seg.local_start + max(0.0, min(seg_local_dur, t_orig - seg.orig_start))
                lines.append(f"[{t_loc:.1f}s] {txt}")
        elif seg.reason:
            lines.append(f"[{seg.local_start:.1f}s] {seg.reason}")
    return "\n".join(lines)[:7500]


def _extract_transcript_from_meta(meta: dict[str, Any]) -> str:
    """Trích văn bản phụ đề/transcript phủ đều cả video (hoặc description làm fallback)."""
    entries = _extract_transcript_entries_from_meta(meta)
    if entries:
        dur = max(0.0, float(meta.get("duration") or entries[-1][0] or 0.0))
        return _summarize_transcript_across_timeline(entries, dur, max_chars=3600)
    desc = str(meta.get("description") or "").strip()
    return desc[:1200]


def _clamp_section_window(
    start: float,
    end: float,
    duration_sec: float,
) -> tuple[float, float]:
    """Kẹp khoảng cắt `[start, end]` vào `[0, duration_sec]` và bảo đảm dài `45..90s` nếu đủ."""
    dur = max(0.0, float(duration_sec))
    if dur <= 0.0:
        s = max(0.0, float(start))
        e = max(s + 1.0, float(end))
        return (round(s, 2), round(e, 2))
    if dur <= SECTION_MIN_SEC:
        return (0.0, round(dur, 2))

    s = max(0.0, min(float(start), dur - SECTION_MIN_SEC))
    e = max(s + SECTION_MIN_SEC, min(float(end), dur))
    if e - s > SECTION_MAX_SEC:
        e = s + SECTION_MAX_SEC
    if e > dur:
        e = dur
        s = max(0.0, e - SECTION_MAX_SEC)
    return (round(s, 2), round(e, 2))


def _normalize_selected_segments(
    raw_segments: Sequence[dict[str, Any]],
    chapters: Sequence[dict[str, Any]],
    duration_sec: float,
    *,
    max_total_s: float,
    max_seg_len: float = 24.0,
) -> list[SelectedSegment]:
    """Chuẩn hóa danh sách phân đoạn: tăng dần, không chồng chéo, không vượt trần tải."""
    dur = max(1.0, float(duration_sec))
    min_seg_len = min(8.0, dur)
    max_seg_len = max(min_seg_len, float(max_seg_len))
    parsed: list[tuple[float, float, str, str, bool]] = []
    for item in raw_segments:
        if not isinstance(item, dict):
            continue
        try:
            st = float(item.get("orig_start", item.get("start", 0.0)) or 0.0)
            en = float(item.get("orig_end", item.get("end", st + 15.0)) or (st + 15.0))
        except (TypeError, ValueError):
            continue
        st = max(0.0, min(st, max(0.0, dur - min_seg_len)))
        en = max(st + min_seg_len, min(en, dur))
        if en - st > max_seg_len:
            en = st + max_seg_len
        ch_title = (
            _find_chapter_for_time((st + en) / 2.0, chapters)
            or str(item.get("chapter_title") or "").strip()
        )
        reason = str(item.get("reason") or "").strip()
        is_broll = bool(item.get("is_broll_supplement", False))
        parsed.append((round(st, 2), round(en, 2), ch_title, reason, is_broll))

    if not parsed:
        return []

    parsed.sort(key=lambda row: row[0])
    non_overlapping: list[tuple[float, float, str, str, bool]] = []
    for st, en, ch_title, reason, is_broll in parsed:
        if non_overlapping:
            prev_end = non_overlapping[-1][1]
            if st < prev_end + 0.5:
                st = round(prev_end + 0.5, 2)
            if en - st < min_seg_len:
                en = round(min(dur, st + min_seg_len), 2)
            if en - st < 4.0 or st >= dur:
                continue
        non_overlapping.append((st, en, ch_title, reason, is_broll))
        if len(non_overlapping) >= 8:
            break

    # Nếu tổng thời lượng vượt trần preset, thu gọn từng phân đoạn giữ >= 10s
    total = sum(row[1] - row[0] for row in non_overlapping)
    if total > max_total_s and non_overlapping:
        ratio = max(0.55, max_total_s / total)
        trimmed: list[tuple[float, float, str, str, bool]] = []
        for st, en, ch_title, reason, is_broll in non_overlapping:
            span = max(min(10.0, dur), round((en - st) * ratio, 2))
            trimmed.append((st, round(min(dur, st + span), 2), ch_title, reason, is_broll))
        non_overlapping = trimmed

    out: list[SelectedSegment] = []
    cursor = 0.0
    for st, en, ch_title, reason, is_broll in non_overlapping:
        span = max(0.5, en - st)
        out.append(
            SelectedSegment(
                orig_start=st,
                orig_end=en,
                local_start=round(cursor, 3),
                local_end=round(cursor + span, 3),
                chapter_title=ch_title,
                reason=reason,
                is_broll_supplement=is_broll,
            )
        )
        cursor += span
    return out


_SPONSOR_OUTRO_RE = re.compile(
    r"(?i)\b(sponsor|outro|merch|subscribe|promo|advert|"
    r"ad read|patreon|giveaway|credit|ending|thanks)\b"
)
_INTRO_CHAPTER_RE = re.compile(r"(?i)^(?:intro|mở đầu|giới thiệu|prologue|teaser)\b")
_LISTICLE_TITLE_RE = re.compile(
    r"(?i)(?:top\s+\d+|\b\d+\s+(?:sự thật|điều|bí mật|fact|facts|thing|things|reason|reasons|"
    r"secret|secrets|myth|myths)\b|tổng hợp\s+\d+)"
)
_STORY_APPEAL_RE = re.compile(
    r"(?i)(?:việt nam|hà nội|sài gòn|tỷ|triệu|giá|scandal|thảm họa|phá sản|hồi sinh|"
    r"sai lầm|sự cố|kỷ lục|đối đầu|bí mật|khách vip|bị|lỗi|tự chế|chiron|veyron|bugatti)"
)
_PTS_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


def _match_chapter_for_notes(
    chapters: Sequence[dict[str, Any]],
    context_notes: str,
) -> dict[str, Any] | None:
    notes = (context_notes or "").strip().lower()
    if not notes:
        return None
    note_tokens = {tok for tok in re.findall(r"[^\W_]+", notes) if len(tok) >= 3}
    best_ch: dict[str, Any] | None = None
    best_score = 0
    for ch in chapters:
        title = str(ch.get("title") or "").strip().lower()
        if not title:
            continue
        if title in notes:
            return ch
        ch_tokens = {tok for tok in re.findall(r"[^\W_]+", title) if len(tok) >= 3}
        hits = len(note_tokens & ch_tokens)
        if hits >= 2 or (hits >= 1 and len(ch_tokens) <= 2):
            if hits > best_score:
                best_score = hits
                best_ch = ch
    return best_ch


def detect_multi_topic_source(
    meta: dict[str, Any],
    duration_sec: float,
    context_notes: str = "",
) -> dict[str, Any]:
    """Nhận diện video dài dạng Listicle/nhiều chương rời rạc để khóa đúng 1 góc truyện."""
    chapters = [c for c in (meta.get("chapters") or []) if isinstance(c, dict)]
    content_chapters = [
        c
        for c in chapters
        if not _is_sponsor_or_outro_chapter(str(c.get("title") or ""))
        and not _INTRO_CHAPTER_RE.search(str(c.get("title") or "").strip())
        and (float(c.get("end_time") or 0.0) - float(c.get("start_time") or 0.0)) >= 8.0
    ]
    title = str(meta.get("title") or "").strip()
    matched_ch = _match_chapter_for_notes(content_chapters, context_notes)
    is_listicle_title = bool(_LISTICLE_TITLE_RE.search(title))
    is_chapterless_listicle = (
        is_listicle_title and not content_chapters and float(duration_sec) > 180.0
    )
    many_chapters = len(content_chapters) >= 8 and float(duration_sec) > 300.0
    context_targeted = matched_ch is not None and len(content_chapters) >= 4
    is_multi = (
        (is_listicle_title and len(content_chapters) >= 3)
        or is_chapterless_listicle
        or many_chapters
        or context_targeted
    )

    reason = ""
    if is_chapterless_listicle:
        reason = "chapterless_listicle_title"
    elif is_listicle_title:
        reason = "listicle_title"
    elif many_chapters:
        reason = "many_chapters"
    elif context_targeted:
        reason = "context_notes_chapter"

    return {
        "is_multi_topic": is_multi,
        "is_chapterless_listicle": is_chapterless_listicle,
        "reason": reason,
        "chapters": content_chapters,
        "matched_chapter": matched_ch,
    }


def _pick_single_focus_chapter(
    meta: dict[str, Any],
    content_chapters: Sequence[dict[str, Any]],
    heatmap: Sequence[dict[str, Any]],
    duration_sec: float,
    *,
    context_notes: str = "",
    preferred_title: str = "",
) -> dict[str, Any] | None:
    if not content_chapters:
        return None
    if context_notes.strip():
        matched = _match_chapter_for_notes(content_chapters, context_notes)
        if matched is not None:
            return matched
    if preferred_title.strip():
        pref_low = preferred_title.strip().lower()
        for ch in content_chapters:
            t_low = str(ch.get("title") or "").strip().lower()
            if t_low and (pref_low == t_low or pref_low in t_low or t_low in pref_low):
                return ch

    best_ch = content_chapters[-1]
    best_score = -1e9
    dur = max(1.0, float(duration_sec))
    for ch in content_chapters:
        st = float(ch.get("start_time") or 0.0)
        en = float(ch.get("end_time") or st)
        span = max(1.0, en - st)
        title = str(ch.get("title") or "").strip()
        heat_max = max(
            (
                float(h.get("value") or 0.0)
                for h in heatmap
                if st <= float(h.get("start_time") or 0.0) <= en
            ),
            default=0.0,
        )
        appeal_hits = len(_STORY_APPEAL_RE.findall(title))
        # Ưu tiên chương có đất kể >= 35s, có cao trào/liên hệ VN/số liệu rõ ràng
        len_score = min(3.0, span / 35.0)
        pos_bonus = 0.6 if (st / dur) >= 0.45 else 0.0
        score = appeal_hits * 2.5 + heat_max * 2.0 + len_score + pos_bonus
        if "việt nam" in title.lower():
            score += 3.0
        if score > best_score:
            best_score = score
            best_ch = ch
    _ = meta
    return best_ch


_BROLL_CHAPTER_RE = re.compile(
    r"(?i)(?:thiết kế|động cơ|w16|kỷ lục|tốc độ|chiron|veyron|mistral|tourbillon|chế tạo|"
    r"sản xuất|nội thất|công nghệ|đường đua|thử nghiệm|design|engine|speed|record|factory|"
    r"build|test|hypercar|siêu xe)"
)


def _select_broll_supplement_segments(
    chosen_ch: dict[str, Any],
    all_chapters: Sequence[dict[str, Any]],
    heatmap: Sequence[dict[str, Any]],
    duration_sec: float,
    *,
    target_extra_s: float = 30.0,
) -> list[dict[str, Any]]:
    """Trích 2–3 lát B-roll sạch (25–35s) từ các chương giàu hình ảnh cùng chủ thể xe."""
    chosen_title = str(chosen_ch.get("title") or "").strip()
    ch_st = max(0.0, float(chosen_ch.get("start_time") or 0.0))
    ch_en = min(float(duration_sec), max(ch_st + 1.0, float(chosen_ch.get("end_time") or ch_st)))

    cands: list[tuple[tuple[float, float, float], dict[str, Any], float, float]] = []
    for c in all_chapters:
        c_title = str(c.get("title") or "").strip()
        if (
            not c_title
            or _is_sponsor_or_outro_chapter(c_title)
            or _INTRO_CHAPTER_RE.search(c_title)
        ):
            continue
        s0 = max(0.0, float(c.get("start_time") or 0.0))
        e0 = min(float(duration_sec), float(c.get("end_time") or s0))
        if abs(s0 - ch_st) < 1.0 and abs(e0 - ch_en) < 1.0:
            continue
        if (e0 - s0) < 20.0:
            continue
        vis_score = 2.0 if _BROLL_CHAPTER_RE.search(c_title) else 0.0
        peak = max(
            (
                float(h.get("value") or 0.0)
                for h in heatmap
                if s0 <= float(h.get("start_time") or 0.0) <= e0
            ),
            default=0.0,
        )
        cands.append(((vis_score, peak, e0 - s0), c, s0, e0))

    if not cands:
        return []
    cands.sort(key=lambda row: row[0], reverse=True)
    picked = cands[:3] if len(cands) >= 3 else cands[:2]
    slice_len = min(13.5, max(9.5, target_extra_s / max(1, len(picked))))

    out: list[dict[str, Any]] = []
    for _, ch_obj, s0, e0 in picked:
        c_title = str(ch_obj.get("title") or "").strip()
        safe_s = round(s0 + (3.6 if (e0 - s0) >= 28.0 else 1.5), 2)
        safe_e = round(e0 - (3.0 if (e0 - s0) >= 35.0 else 0.5), 2)
        if safe_e - safe_s < slice_len:
            safe_s = round(s0 + 1.5, 2)
            safe_e = round(min(float(duration_sec), e0), 2)
        mid_t = (safe_s + safe_e) / 2.0
        seg_s = round(max(safe_s, mid_t - slice_len * 0.5), 2)
        seg_e = round(min(safe_e, seg_s + slice_len), 2)
        if seg_e - seg_s >= 8.0:
            out.append(
                {
                    "orig_start": seg_s,
                    "orig_end": seg_e,
                    "chapter_title": c_title,
                    "reason": f"B-roll bổ sung cùng chủ thể ({c_title}) cho {chosen_title}",
                    "is_broll_supplement": True,
                }
            )
    return out


def _build_single_story_segments_for_chapter(
    chosen_ch: dict[str, Any],
    all_chapters: Sequence[dict[str, Any]],
    heatmap: Sequence[dict[str, Any]],
    duration_sec: float,
    *,
    max_total_s: float,
) -> list[SelectedSegment]:
    """Trích liền mạch chương ngắn <=150s (không đục lỗ giữa) hoặc 2–3 đoạn cho chương dài."""
    dur = max(1.0, float(duration_sec))
    ch_title = str(chosen_ch.get("title") or "").strip()
    raw_st = max(0.0, float(chosen_ch.get("start_time") or 0.0))
    raw_en = min(dur, max(raw_st + 8.0, float(chosen_ch.get("end_time") or (raw_st + 40.0))))
    raw_span = raw_en - raw_st
    at_video_tail = raw_en >= dur - 8.0

    # Chương ngắn <= 150s: bỏ 4s bumper đầu chương + 9s outro cuối video -> trích 1 khúc liền mạch
    if raw_span <= 150.0:
        ch_st = round(raw_st + (4.0 if raw_span >= 35.0 else 0.0), 2)
        if at_video_tail and raw_span >= 45.0:
            end_trim = 9.0
        elif raw_span >= 45.0:
            end_trim = 3.0
        else:
            end_trim = 0.0
        ch_en = round(raw_en - end_trim, 2)
        if ch_en - ch_st < 10.0:
            ch_st, ch_en = raw_st, raw_en
        ch_span = ch_en - ch_st
        raw: list[dict[str, Any]] = [
            {
                "orig_start": round(ch_st, 2),
                "orig_end": round(ch_en, 2),
                "chapter_title": ch_title,
                "reason": f"Trích liền mạch 1 câu chuyện: {ch_title}",
                "is_broll_supplement": False,
            }
        ]
        eff_max_total = max(max_total_s, ch_span + 35.0)
        if ch_span < 34.0 and max_total_s >= 60.0:
            opener_max = max(8.0, min(11.0, ch_span * 0.22))
            open_st = 4.0 if ch_st > 16.0 else 0.0
            if open_st + opener_max < raw_st - 1.0:
                raw.insert(
                    0,
                    {
                        "orig_start": round(open_st, 2),
                        "orig_end": round(open_st + opener_max, 2),
                        "chapter_title": ch_title,
                        "reason": f"B-roll mở màn cho câu chuyện {ch_title}",
                        "is_broll_supplement": True,
                    },
                )
        elif ch_span < 55.0 and max_total_s >= 75.0:
            broll_rows = _select_broll_supplement_segments(
                chosen_ch, all_chapters, heatmap, dur, target_extra_s=24.0
            )
            if broll_rows:
                raw.extend(broll_rows)
        return _normalize_selected_segments(
            raw,
            all_chapters,
            dur,
            max_total_s=eff_max_total,
            max_seg_len=max(48.0, ch_span + 2.0),
        )

    # Né bumper tiêu đề chương đầu/cuối (~3s đen đặc) khi chương đủ dài
    ch_st = round(raw_st + (3.2 if raw_span >= 35.0 else 0.0), 2)
    ch_en = round(raw_en - (4.0 if raw_span >= 45.0 else 0.0), 2)
    if ch_en - ch_st < 10.0:
        ch_st, ch_en = raw_st, raw_en
    ch_span = ch_en - ch_st

    raw = []
    target_cov = min(ch_span, max(54.0, min(92.0, max_total_s * 0.85)))
    n_slices = 2 if target_cov <= 64.0 else 3
    slice_len = min(34.0, max(16.0, target_cov / n_slices))
    peak_h = max(
        (h for h in heatmap if ch_st <= float(h.get("start_time") or 0.0) <= ch_en),
        key=lambda h: float(h.get("value") or 0.0),
        default=None,
    )
    anchors = [ch_st]
    if n_slices == 3:
        mid_t = (
            float(peak_h.get("start_time") or (ch_st + ch_span * 0.45)) - slice_len * 0.4
            if peak_h is not None
            else (ch_st + (ch_span - slice_len) * 0.48)
        )
        anchors.append(max(ch_st + slice_len + 1.0, min(ch_en - slice_len * 2, mid_t)))
    anchors.append(max(ch_st + slice_len + 1.0, ch_en - slice_len))
    for st_a in anchors:
        s0 = round(max(ch_st, min(ch_en - 8.0, st_a)), 2)
        e0 = round(min(ch_en, s0 + slice_len), 2)
        if e0 - s0 >= 8.0:
            raw.append(
                {
                    "orig_start": s0,
                    "orig_end": e0,
                    "chapter_title": ch_title,
                    "reason": f"Trọng tâm 1 câu chuyện: {ch_title}",
                    "is_broll_supplement": False,
                }
            )

    eff_max_total = max_total_s
    if max_total_s >= 75.0:
        broll_rows = _select_broll_supplement_segments(
            chosen_ch, all_chapters, heatmap, dur, target_extra_s=30.0
        )
        if broll_rows:
            raw.extend(broll_rows)
            eff_max_total = max(max_total_s, 128.0)

    return _normalize_selected_segments(
        raw, all_chapters, dur, max_total_s=eff_max_total, max_seg_len=48.0
    )


def _enforce_single_chapter_segments(
    segments: Sequence[SelectedSegment],
    chosen_ch: dict[str, Any],
    all_chapters: Sequence[dict[str, Any]],
    heatmap: Sequence[dict[str, Any]],
    duration_sec: float,
    *,
    max_total_s: float,
) -> list[SelectedSegment]:
    """Khóa >=80% mạch chính trong 1 chương & không đục lỗ chương ngắn <=150s."""
    ch_title = str(chosen_ch.get("title") or "").strip()
    ch_st = max(0.0, float(chosen_ch.get("start_time") or 0.0))
    ch_en = min(
        max(1.0, float(duration_sec)),
        max(ch_st + 8.0, float(chosen_ch.get("end_time") or (ch_st + 40.0))),
    )
    ch_span = ch_en - ch_st
    eff_st = ch_st + (2.5 if ch_span >= 35.0 else 0.0)
    primary_segs = [s for s in segments if not getattr(s, "is_broll_supplement", False)]
    total_dur = sum(max(0.0, s.orig_end - s.orig_start) for s in primary_segs)
    in_ch_dur = sum(
        max(0.0, min(s.orig_end, ch_en + 1.5) - max(s.orig_start, ch_st - 1.5))
        for s in primary_segs
    )

    if ch_span <= 150.0:
        has_internal_gap = any(
            primary_segs[i + 1].orig_start - primary_segs[i].orig_end > 2.0
            for i in range(len(primary_segs) - 1)
        )
        expected_body = max(10.0, ch_span - (13.0 if ch_en >= float(duration_sec) - 8.0 else 7.0))
        if (
            not primary_segs
            or has_internal_gap
            or (in_ch_dur / max(1.0, total_dur)) < 0.80
            or in_ch_dur < expected_body * 0.80
        ):
            return _build_single_story_segments_for_chapter(
                chosen_ch,
                all_chapters,
                heatmap,
                duration_sec,
                max_total_s=max_total_s,
            )

    long_chapter_covered = ch_span <= 70.0 or (
        bool(primary_segs)
        and total_dur >= min(74.0, ch_span * 0.58)
        and primary_segs[0].orig_start >= eff_st - 0.2
        and primary_segs[-1].orig_end >= ch_st + ch_span * 0.72
    )
    if (
        primary_segs
        and total_dur >= 18.0
        and (in_ch_dur / total_dur) >= 0.80
        and long_chapter_covered
    ):
        has_broll = any(getattr(s, "is_broll_supplement", False) for s in segments)
        if not has_broll and max_total_s >= 75.0 and ch_span > 150.0:
            broll_rows = _select_broll_supplement_segments(
                chosen_ch, all_chapters, heatmap, duration_sec, target_extra_s=30.0
            )
            if broll_rows:
                combined = [
                    {
                        "orig_start": s.orig_start,
                        "orig_end": s.orig_end,
                        "chapter_title": ch_title or s.chapter_title,
                        "reason": s.reason,
                        "is_broll_supplement": False,
                    }
                    for s in primary_segs
                ] + broll_rows
                return _normalize_selected_segments(
                    combined,
                    all_chapters,
                    duration_sec,
                    max_total_s=max(max_total_s, 128.0),
                    max_seg_len=48.0,
                )
        return [
            s.model_copy(
                update={
                    "chapter_title": (ch_title if not s.is_broll_supplement else s.chapter_title)
                    or s.chapter_title
                }
            )
            for s in segments
        ]
    return _build_single_story_segments_for_chapter(
        chosen_ch,
        all_chapters,
        heatmap,
        duration_sec,
        max_total_s=max_total_s,
    )


def _is_sponsor_or_outro_chapter(title: str) -> bool:
    return bool(_SPONSOR_OUTRO_RE.search((title or "").strip()))


def _main_content_end_sec(chapters: Sequence[dict[str, Any]], duration_sec: float) -> float:
    """Xác định điểm kết thúc nội dung chính (bỏ sponsor/outro cuối video nếu có)."""
    dur = max(1.0, float(duration_sec))
    non_sponsor = [
        c
        for c in chapters
        if isinstance(c, dict) and not _is_sponsor_or_outro_chapter(str(c.get("title") or ""))
    ]
    if non_sponsor:
        last_end = max(float(c.get("end_time") or 0.0) for c in non_sponsor)
        if last_end > dur * 0.50:
            return round(min(dur, last_end), 2)
    return round(dur * 0.96, 2)


def _extract_climax_transcript_block(
    entries: Sequence[tuple[float, str]],
    chapters: Sequence[dict[str, Any]],
    duration_sec: float,
    *,
    max_chars: int = 8000,
) -> str:
    """Trích nguyên văn transcript vùng 75%→95% (chương kết thúc chính, không gom thô)."""
    if not entries:
        return ""
    main_end = _main_content_end_sec(chapters, duration_sec)
    non_sponsor = [
        c
        for c in chapters
        if isinstance(c, dict) and not _is_sponsor_or_outro_chapter(str(c.get("title") or ""))
    ]
    lo = main_end * 0.75
    if len(non_sponsor) >= 2:
        ch_start = float(non_sponsor[-2].get("start_time") or lo)
        lo = max(main_end * 0.68, min(lo, ch_start))
    elif len(non_sponsor) == 1:
        ch_start = float(non_sponsor[-1].get("start_time") or lo)
        lo = max(main_end * 0.68, min(lo, ch_start))

    lines = [
        f"[{_fmt_mmss(t)}] {txt}"
        for t, txt in entries
        if (lo - 1.0) <= t <= (main_end + 1.0) and txt.strip()
    ]
    if not lines:
        tail_n = max(6, len(entries) // 4)
        lines = [f"[{_fmt_mmss(t)}] {txt}" for t, txt in entries[-tail_n:] if txt.strip()]
    return "\n".join(lines)[:max_chars]


def _parse_climax_facts(
    raw_facts: Any,
    entries: Sequence[tuple[float, str]],
    main_end: float,
) -> tuple[list[str], list[float]]:
    """Chuẩn hóa danh sách sự kiện cao trào + mốc giây gốc trong vùng kết thúc."""
    facts: list[str] = []
    timestamps: list[float] = []
    min_climax_t = max(0.0, main_end * 0.70)

    if isinstance(raw_facts, list):
        for item in raw_facts:
            if not isinstance(item, dict):
                continue
            raw_t = item.get("timestamp_sec", item.get("time_sec", item.get("timestamp")))
            ts: float | None = None
            if isinstance(raw_t, (int, float)):
                ts = float(raw_t)
            elif isinstance(raw_t, str):
                m = re.match(r"^\s*(\d+):(\d+(?:\.\d+)?)\s*$", raw_t)
                if m:
                    ts = int(m.group(1)) * 60.0 + float(m.group(2))
                else:
                    try:
                        ts = float(raw_t.rstrip("sS").strip())
                    except ValueError:
                        ts = None
            desc = " ".join(str(item.get("fact") or item.get("description") or "").split()).strip()
            if ts is None or not desc:
                continue
            ts = max(0.0, min(ts, main_end))
            facts.append(f"[{_fmt_mmss(ts)}] {desc}")
            if ts >= min_climax_t:
                timestamps.append(round(ts, 2))

    if not timestamps and entries:
        climax_entries = [e for e in entries if main_end * 0.82 <= e[0] <= main_end]
        for t_orig, txt in climax_entries[-3:]:
            timestamps.append(round(t_orig, 2))
            facts.append(f"[{_fmt_mmss(t_orig)}] {txt[:120]}")

    return facts[:6], sorted(timestamps)


def _enforce_climax_tail_segments(
    segments: list[SelectedSegment],
    climax_timestamps: Sequence[float],
    chapters: Sequence[dict[str, Any]],
    duration_sec: float,
    *,
    max_total_s: float,
) -> list[SelectedSegment]:
    """Khóa cứng >= 2 phân đoạn cuối (~30–40s) phủ đúng vùng `climax_facts`."""
    if len(segments) < 2 or duration_sec <= SHORT_CLIP_MAX_SEC:
        return segments

    main_end = _main_content_end_sec(chapters, duration_sec)
    climax_floor = max(main_end * 0.74, main_end - 220.0)
    if climax_timestamps:
        c_lo = max(climax_floor, min(climax_timestamps) - 4.0)
        c_hi = min(main_end, max(climax_timestamps) + 8.0)
    else:
        c_lo = max(0.0, main_end * 0.80)
        c_hi = min(main_end, main_end * 0.98)

    if c_hi - c_lo < 30.0:
        c_lo = max(climax_floor, c_hi - 34.0)
        if c_hi - c_lo < 30.0:
            c_hi = min(main_end, c_lo + 34.0)

    # Kiểm tra 2 phân đoạn cuối đã phủ vùng cao trào chưa (>=24s trong vùng và chạm mốc climax)
    tail_two = segments[-2:]
    tail_climax_cov = sum(
        max(0.0, min(s.orig_end, c_hi) - max(s.orig_start, c_lo)) for s in tail_two
    )
    covers_ts = not climax_timestamps or (
        any(s.orig_start - 3.0 <= climax_timestamps[0] <= s.orig_end + 3.0 for s in tail_two)
        and any(s.orig_start - 3.0 <= climax_timestamps[-1] <= s.orig_end + 3.0 for s in tail_two)
    )
    if tail_climax_cov >= 24.0 and tail_two[-1].orig_end >= c_lo + 20.0 and covers_ts:
        return segments

    if c_hi - c_lo <= 38.0:
        span = max(28.0, min(38.0, c_hi - c_lo))
        mid = c_lo + span * 0.48
        s1_s, s1_e = round(c_lo, 2), round(min(main_end, mid), 2)
        s2_s = round(min(main_end - 8.0, mid + 0.5), 2)
        s2_e = round(min(main_end, c_lo + span + 0.5), 2)
    else:
        t_first = climax_timestamps[0]
        t_last = climax_timestamps[-1]
        s1_s = round(max(climax_floor, t_first - 4.0), 2)
        s1_e = round(min(main_end - 12.0, s1_s + 17.5), 2)
        s2_s = round(max(s1_e + 1.0, min(main_end - 16.0, t_last - 12.0)), 2)
        s2_e = round(min(main_end, max(s2_s + 14.0, t_last + 6.0)), 2)

    tail_raw = [
        {
            "orig_start": s1_s,
            "orig_end": s1_e,
            "chapter_title": _find_chapter_for_time((s1_s + s1_e) / 2.0, chapters),
            "reason": "Cao trào sự cố thực tế (1/2)",
        },
        {
            "orig_start": s2_s,
            "orig_end": s2_e,
            "chapter_title": _find_chapter_for_time((s2_s + s2_e) / 2.0, chapters),
            "reason": "Kết cục & bằng chứng lỗi thực tế (2/2)",
        },
    ]

    prefix_raw = [
        {
            "orig_start": s.orig_start,
            "orig_end": s.orig_end,
            "chapter_title": s.chapter_title,
            "reason": s.reason,
        }
        for s in segments[:-2]
        if s.orig_end < c_lo - 0.5
    ]
    tail_dur = sum(float(r["orig_end"]) - float(r["orig_start"]) for r in tail_raw)
    prefix_cap = max(25.0, max_total_s - tail_dur - 1.0)
    prefix_norm = _normalize_selected_segments(
        prefix_raw, chapters, c_lo - 0.5, max_total_s=prefix_cap
    )
    combined_raw = [
        {
            "orig_start": s.orig_start,
            "orig_end": s.orig_end,
            "chapter_title": s.chapter_title,
            "reason": s.reason,
        }
        for s in prefix_norm
    ] + tail_raw
    return _normalize_selected_segments(
        combined_raw, chapters, duration_sec, max_total_s=max(max_total_s, tail_dur + 30.0)
    )


def _fallback_story_segments(
    meta: dict[str, Any],
    duration_sec: float,
    target_duration_preset: TargetDurationPreset = "standard_65s",
) -> list[SelectedSegment]:
    """Fallback tất định trải đều từ mở đầu tới vùng 75%→95% kết cục thực tế."""
    dur = max(1.0, float(duration_sec))
    if dur <= SHORT_CLIP_MAX_SEC:
        return [
            SelectedSegment(
                orig_start=0.0, orig_end=round(dur, 2), local_start=0.0, local_end=round(dur, 2)
            )
        ]

    cfg = _SEGMENT_PRESET_BUDGETS.get(
        target_duration_preset, _SEGMENT_PRESET_BUDGETS["standard_65s"]
    )
    n_target = int(cfg["n_fallback"])
    seg_len = float(cfg["seg_len_fallback"])
    all_chapters = [c for c in (meta.get("chapters") or []) if isinstance(c, dict)]
    main_end = _main_content_end_sec(all_chapters, dur)
    raw_chapters = [
        c for c in all_chapters if not _is_sponsor_or_outro_chapter(str(c.get("title") or ""))
    ]

    candidates: list[dict[str, Any]] = []
    if len(raw_chapters) >= 2:
        total_ch = len(raw_chapters)
        if total_ch <= n_target:
            chosen_idxs = list(range(total_ch))
        else:
            chosen_idxs = [0]
            mid_slots = max(1, n_target - 3)
            for m in range(1, mid_slots + 1):
                idx = int(round((m / (mid_slots + 1)) * max(1, total_ch - 2)))
                if 0 < idx < total_ch - 2 and idx not in chosen_idxs:
                    chosen_idxs.append(idx)
            for end_idx in (total_ch - 2, total_ch - 1):
                if end_idx >= 0 and end_idx not in chosen_idxs:
                    chosen_idxs.append(end_idx)
            chosen_idxs = sorted(chosen_idxs)[:n_target]
        for idx in chosen_idxs:
            ch = raw_chapters[idx]
            st = max(0.0, float(ch.get("start_time") or 0.0))
            en_ch = float(ch.get("end_time") or (st + seg_len))
            ch_span = max(8.0, en_ch - st)
            take = min(seg_len, ch_span)
            # Với 2 chapter cuối, lấy sâu vào giữa-cuối chapter để không dừng ở đoạn dạo
            is_last_two = idx >= total_ch - 2
            offset_ratio = 0.45 if is_last_two else 0.30
            offset = max(0.0, (ch_span - take) * offset_ratio) if ch_span > take + 4.0 else 0.0
            s0 = round(st + offset, 2)
            e0 = round(min(main_end, s0 + take), 2)
            candidates.append(
                {
                    "orig_start": s0,
                    "orig_end": e0,
                    "chapter_title": str(ch.get("title") or "").strip(),
                    "reason": f"Trích đều chapter {idx + 1}/{total_ch}",
                }
            )
    else:
        if n_target <= 1:
            anchors = [0.5]
        else:
            anchors = [0.03 + (0.90 * i) / (n_target - 1) for i in range(n_target)]
        for ratio in anchors:
            s0 = round(max(0.0, min(main_end - seg_len, main_end * ratio)), 2)
            e0 = round(min(main_end, s0 + seg_len), 2)
            candidates.append({"orig_start": s0, "orig_end": e0, "reason": "Trích đều theo mốc"})

    return _normalize_selected_segments(
        candidates, all_chapters, dur, max_total_s=float(cfg["max_total_s"])
    )


def _fallback_highlight_section(meta: dict[str, Any], duration_sec: float) -> tuple[float, float]:
    """Tương thích ngược cho unit test: trả về khoảng đầu tiên nếu được gọi trực tiếp."""
    segs = _fallback_story_segments(meta, duration_sec)
    if segs:
        return _clamp_section_window(segs[0].orig_start, segs[0].orig_end, duration_sec)
    return _clamp_section_window(0.0, min(60.0, duration_sec), duration_sec)


def select_story_segments_detailed(
    meta: dict[str, Any],
    duration_sec: float,
    transcript_entries: Sequence[tuple[float, str]] = (),
    *,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    context_notes: str = "",
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[list[SelectedSegment], list[str], str]:
    """Pha 1 (0 MB): Khóa 1 câu chuyện nếu video Listicle, hoặc trích đa đoạn theo cao trào."""
    dur = max(0.0, float(duration_sec))
    if dur <= SHORT_CLIP_MAX_SEC:
        return (
            [
                SelectedSegment(
                    orig_start=0.0,
                    orig_end=round(dur, 2),
                    local_start=0.0,
                    local_end=round(dur, 2),
                )
            ],
            [],
            "",
        )

    cfg = _SEGMENT_PRESET_BUDGETS.get(
        target_duration_preset, _SEGMENT_PRESET_BUDGETS["standard_65s"]
    )
    chapters = [c for c in (meta.get("chapters") or []) if isinstance(c, dict)]
    heatmap = [h for h in (meta.get("heatmap") or []) if isinstance(h, dict)]
    top_heat = sorted(heatmap, key=lambda h: float(h.get("value") or 0.0), reverse=True)[:10]
    entries = list(transcript_entries) or _extract_transcript_entries_from_meta(meta)
    main_end = _main_content_end_sec(chapters, dur)
    multi_info = detect_multi_topic_source(meta, dur, context_notes=context_notes)
    is_multi_topic = bool(multi_info["is_multi_topic"])
    is_chapterless_listicle = bool(multi_info.get("is_chapterless_listicle"))
    content_chapters: list[dict[str, Any]] = list(multi_info["chapters"] or [])

    if is_multi_topic and content_chapters:
        ch_lines = []
        for c in content_chapters[:35]:
            c_start = float(c.get("start_time") or 0.0)
            c_end = float(c.get("end_time") or 0.0)
            c_dur = max(0.0, c_end - c_start)
            ch_lines.append(
                f"- [{_fmt_mmss(c_start)}–{_fmt_mmss(c_end)}] ({c_dur:.0f}s) {c.get('title', '')}"
            )
        full_outline = _summarize_transcript_across_timeline(entries, main_end, max_chars=6500)
        system_prompt = (
            "Bạn là đạo diễn biên tập video dài dạng Listicle/Top-facts thành Reels 1 chủ đề.\n"
            "LUẬT BẮT BUỘC: Video gốc gồm nhiều mục rời rạc -> TUYỆT ĐỐI KHÔNG bốc mỗi chương "
            "1 câu thành nồi lẩu! Chỉ được chọn ĐÚNG 1 CHƯƠNG / 1 CÂU CHUYỆN ĐẮT GIÁ NHẤT "
            "và trích toàn bộ phân đoạn từ chính chương đó."
        )
        notes_part = (
            f"- Ghi chú người dùng ưu tiên: {context_notes.strip()[:500]}\n"
            if context_notes.strip()
            else ""
        )
        user_prompt = (
            f"Tiêu đề: {meta.get('title', '')}\n"
            f"Tổng thời lượng: {dur:.1f}s ({_fmt_mmss(dur)}), gói `{target_duration_preset}` "
            f"(tổng tải <= {int(cfg['max_total_s'])}s).\n"
            f"{notes_part}"
            f"Danh sách các CHƯƠNG NỘI DUNG ({len(content_chapters)}):\n"
            + "\n".join(ch_lines)
            + f"\nTop Heatmap: {json.dumps(top_heat, ensure_ascii=False)}\n"
            f"Tóm tắt lời thoại theo mốc:\n{full_outline or '(không có)'}\n\n"
            "YÊU CẦU:\n"
            "1. Chọn ĐÚNG 1 chương hấp dẫn nhất làm `selected_story_chapter` "
            "(nếu có Ghi chú người dùng khớp chủ đề nào -> ưu tiên chọn chương đó; "
            "nếu là video xe/công nghệ -> ưu tiên câu chuyện có cao trào, liên hệ Việt Nam "
            "hoặc con số sốc nhất).\n"
            "2. Rút 3–4 chi tiết/con số thực tế TỪ ĐÚNG CHƯƠNG ĐÓ vào `climax_facts`.\n"
            "3. Trích 1–3 phân đoạn nằm TRỌN BÊN TRONG `[start_time, end_time]` của đúng "
            "`selected_story_chapter` (chiếm >= 80% thời lượng tải).\n\n"
            "Trả về ĐÚNG JSON object:\n"
            '{"selected_story_chapter": "Tên chapter chính xác", '
            '"climax_facts": [{"timestamp_sec": 1110.0, "fact": "Số liệu cụ thể"}], '
            '"segments": [{"orig_start": 1100.0, "orig_end": 1138.0, '
            '"chapter_title": "Tên chapter", "reason": "..."}]}'
        )
    elif is_chapterless_listicle and entries:
        full_outline = _summarize_transcript_across_timeline(entries, main_end, max_chars=9000)
        notes_part = (
            f"- Ghi chú người dùng ưu tiên: {context_notes.strip()[:500]}\n"
            if context_notes.strip()
            else ""
        )
        system_prompt = (
            "Bạn là đạo diễn biên tập video dài dạng Listicle KHÔNG CÓ CHAPTER "
            "thành Shorts 1 CHỦ ĐỀ.\n"
            "CẤM TUYỆT ĐỐI nhặt nhiều mẩu sự thật rời rạc rải rác khắp video thành nồi lẩu!\n"
            "Chỉ được chọn ĐÚNG 1 CÂU CHUYỆN / SỰ THẬT ĐẮT GIÁ NHẤT có mở-thân-kết rõ ràng "
            "và trả về 1 KHÚC LIỀN MẠCH duy nhất (45–90s) chứa trọn câu chuyện đó."
        )
        user_prompt = (
            f"Tiêu đề: {meta.get('title', '')}\n"
            f"Tổng thời lượng: {dur:.1f}s ({_fmt_mmss(dur)}), gói `{target_duration_preset}` "
            f"(trích 1 khúc liền mạch 45–{int(min(95.0, float(cfg['max_total_s'])))}s).\n"
            f"{notes_part}"
            f"Top Heatmap: {json.dumps(top_heat, ensure_ascii=False)}\n"
            f"Mục lục transcript theo mốc giây:\n{full_outline}\n\n"
            "YÊU CẦU:\n"
            "1. Chọn ĐÚNG 1 câu chuyện sâu nhất (có nguyên nhân, con số/tên dòng xe "
            "hoặc sự cố cụ thể, "
            "hệ quả rõ ràng) làm `selected_story_chapter`.\n"
            "2. Rút 2–4 chi tiết thật TỪ CHÍNH KHÚC ĐÓ vào `climax_facts`.\n"
            "3. Trả về ĐÚNG 1 đoạn liền mạch `[orig_start, orig_end]` (dài 45–90s) bao trọn "
            "câu chuyện ấy (KHÔNG ghép nhiều khúc ở nhiều mốc xa nhau).\n\n"
            "Trả về ĐÚNG JSON object:\n"
            '{"selected_story_chapter": "Tên 1 câu chuyện duy nhất", '
            '"climax_facts": [{"timestamp_sec": 2005.0, "fact": "Số liệu cụ thể"}], '
            '"segments": [{"orig_start": 1975.0, "orig_end": 2045.0, '
            '"chapter_title": "Tên câu chuyện", "reason": "..."}]}'
        )
    else:
        early_entries = [e for e in entries if e[0] < main_end * 0.75] or entries
        transcript_outline = _summarize_transcript_across_timeline(
            early_entries, max(1.0, main_end * 0.75), max_chars=4200
        )
        climax_transcript = _extract_climax_transcript_block(entries, chapters, dur, max_chars=8000)
        chap_lines = [
            f"- [{_fmt_mmss(float(c.get('start_time') or 0.0))}–"
            f"{_fmt_mmss(float(c.get('end_time') or 0.0))}] {c.get('title', '')}"
            for c in chapters[:40]
        ]

        system_prompt = (
            "Bạn là đạo diễn biên tập video dài thành Reels/Shorts tóm tắt trọn vẹn câu chuyện. "
            "BẮT BUỘC đọc kỹ toàn văn phần KẾT CỤC THỰC TẾ (75%→95% video), rút ra "
            "`climax_facts` cụ thể (tên lỗi, con số, thời điểm) rồi khóa 2 phân đoạn cuối."
        )
        user_prompt = (
            f"Tiêu đề: {meta.get('title', '')}\n"
            f"Tổng thời lượng video gốc: {dur:.1f}s ({_fmt_mmss(dur)}), "
            f"kết nội dung chính (trước outro/sponsor): ~{_fmt_mmss(main_end)}\n"
            f"Gói thời lượng đích: `{target_duration_preset}` — chọn **{cfg['seg_count_label']} "
            f"phân đoạn** (mỗi đoạn {cfg['seg_len_label']}s, tổng tải mục tiêu "
            f"{cfg['target_total_label']}s <= {int(cfg['max_total_s'])}s).\n\n"
            "LUẬT PHÂN BỔ BẮT BUỘC:\n"
            "1. Trước tiên liệt kê 3–5 sự cố/con số/bằng chứng đắt giá nhất trong phần KẾT "
            "75%→95% vào `climax_facts` kèm đúng `timestamp_sec` (bỏ qua sponsor/outro).\n"
            "2. Chia phân đoạn theo đúng trình tự thời gian, không chồng chéo:\n"
            "   - Mở đầu / Hook (0–15% video)\n"
            "   - Nhân vật & Bối cảnh chính (15–45% video)\n"
            "   - Xung đột / Đấu khẩu / Cao trào giữa truyện (45–75% video)\n"
            "   - **2 phân đoạn CUỐI CÙNG (~30–40s tổng cộng) BẮT BUỘC phải bao trùm đúng "
            "các `timestamp_sec` trong `climax_facts`** — tuyệt đối không dừng ở đoạn dạo cảnh!\n"
            "   - Ưu tiên các khúc giàu B-roll / cảnh hành động / sản phẩm / động cơ / "
            "bằng chứng thực tế,\n"
            "     tránh cắt vào đoạn host ngồi nói chuyện dài trước micro trong phòng thu.\n"
            f"3. Chapters ({len(chapters)}):\n"
            + ("\n".join(chap_lines) if chap_lines else "(không có chapter)")
            + f"\n4. Top Heatmap: {json.dumps(top_heat, ensure_ascii=False)}\n"
            + f"5. Tóm tắt phần mở–giữa (0%→75%):\n{transcript_outline or '(không có)'}\n\n"
            + "6. TOÀN VĂN PHẦN KẾT (75%→95% — ĐỌC KỸ ĐỂ LẤY `climax_facts`):\n"
            + (climax_transcript or "(không có)")
            + "\n\nTrả về ĐÚNG JSON object:\n"
            '{"climax_facts": [{"timestamp_sec": 1298.0, "fact": "Tên lỗi + con số cụ thể"}], '
            '"segments": [{"orig_start": 12.0, "orig_end": 28.0, '
            '"chapter_title": "...", "reason": "..."}]}'
        )
    for attempt in range(2):
        if is_chapterless_listicle and not entries:
            break
        try:
            parsed, _ = generate_structured_json(
                system_prompt,
                user_prompt,
                model=VIRALLS_AI_MODEL,
                models=[VIRALLS_AI_MODEL],
                api_key=api_key,
                temperature=0.2,
                timeout=35.0,
                transport=transport,
            )
            raw_facts = parsed.get("climax_facts")
            has_explicit_facts = isinstance(raw_facts, list) and len(raw_facts) > 0
            climax_facts, climax_ts = _parse_climax_facts(raw_facts, entries, main_end)
            raw_list = parsed.get("segments")
            if is_multi_topic and content_chapters:
                ai_ch_title = str(parsed.get("selected_story_chapter") or "").strip()
                chosen_ch = _pick_single_focus_chapter(
                    meta,
                    content_chapters,
                    heatmap,
                    dur,
                    context_notes=context_notes,
                    preferred_title=ai_ch_title,
                )
                if chosen_ch is not None:
                    chosen_title = str(chosen_ch.get("title") or "").strip() or ai_ch_title
                    norm_segs = (
                        _normalize_selected_segments(
                            raw_list,
                            chapters,
                            dur,
                            max_total_s=float(cfg["max_total_s"]),
                            max_seg_len=48.0,
                        )
                        if isinstance(raw_list, list) and raw_list
                        else []
                    )
                    locked_segs = _enforce_single_chapter_segments(
                        norm_segs,
                        chosen_ch,
                        chapters,
                        heatmap,
                        dur,
                        max_total_s=float(cfg["max_total_s"]),
                    )
                    ch_s = float(chosen_ch.get("start_time") or 0.0)
                    ch_e = float(chosen_ch.get("end_time") or dur)
                    ch_facts = [
                        f"[{_fmt_mmss(t_orig)}] {txt[:140]}"
                        for t_orig, txt in entries
                        if ch_s - 1.0 <= t_orig <= ch_e + 1.0 and txt.strip()
                    ][:5] or climax_facts
                    return locked_segs, ch_facts, chosen_title

            if is_chapterless_listicle and isinstance(raw_list, list) and raw_list:
                ai_ch_title = str(parsed.get("selected_story_chapter") or "").strip()
                best_row = max(
                    (r for r in raw_list if isinstance(r, dict)),
                    key=lambda r: (
                        float(r.get("orig_end") or 0.0) - float(r.get("orig_start") or 0.0)
                    ),
                    default=None,
                )
                if best_row is not None:
                    s0 = max(0.0, float(best_row.get("orig_start") or 0.0))
                    e0 = min(main_end, float(best_row.get("orig_end") or (s0 + 60.0)))
                    max_single = min(95.0, max(55.0, float(cfg["max_total_s"])))
                    if e0 - s0 > max_single:
                        e0 = round(s0 + max_single, 2)
                    elif e0 - s0 < 40.0:
                        e0 = round(min(main_end, s0 + 55.0), 2)
                        if e0 - s0 < 40.0:
                            s0 = round(max(0.0, e0 - 55.0), 2)
                    if e0 - s0 >= 15.0:
                        seg = SelectedSegment(
                            orig_start=round(s0, 2),
                            orig_end=round(e0, 2),
                            local_start=0.0,
                            local_end=round(e0 - s0, 2),
                            chapter_title=ai_ch_title or str(best_row.get("chapter_title") or ""),
                            reason=str(best_row.get("reason") or f"1 câu chuyện: {ai_ch_title}"),
                        )
                        scoped_facts = [
                            f"[{_fmt_mmss(t_orig)}] {txt[:140]}"
                            for t_orig, txt in entries
                            if (seg.orig_start - 2.0) <= t_orig <= (seg.orig_end + 2.0)
                            and txt.strip()
                        ][:5]
                        scoped_facts = scoped_facts or [
                            f
                            for f in climax_facts
                            if any(seg.orig_start <= ts <= seg.orig_end for ts in climax_ts)
                        ]
                        return [seg], scoped_facts or climax_facts, ai_ch_title

            if isinstance(raw_list, list) and raw_list:
                normalized = _normalize_selected_segments(
                    raw_list,
                    chapters,
                    dur,
                    max_total_s=float(cfg["max_total_s"]),
                )
                if normalized:
                    needs_enforce = bool(has_explicit_facts and climax_ts) or (
                        normalized[-1].orig_end < main_end * 0.78
                    )
                    enforced = (
                        _enforce_climax_tail_segments(
                            normalized,
                            climax_ts,
                            chapters,
                            dur,
                            max_total_s=float(cfg["max_total_s"]),
                        )
                        if needs_enforce
                        else normalized
                    )
                    return enforced, climax_facts, ""
            # Tương thích ngược nếu mock cũ trả single-section JSON {"section_start", "section_end"}
            if "section_start" in parsed or "section_end" in parsed:
                raw_start = float(parsed.get("section_start") or 0.0)
                raw_end = float(parsed.get("section_end") or (raw_start + 60.0))
                if raw_end <= raw_start:
                    raw_end = raw_start + 60.0
                s, e = _clamp_section_window(raw_start, raw_end, dur)
                return (
                    [
                        SelectedSegment(
                            orig_start=s,
                            orig_end=e,
                            local_start=0.0,
                            local_end=round(e - s, 2),
                            chapter_title=_find_chapter_for_time((s + e) / 2.0, chapters),
                            reason=str(parsed.get("reason") or ""),
                        )
                    ],
                    climax_facts,
                    "",
                )
            break
        except (GeminiClientError, Exception) as exc:
            if (
                attempt == 0
                and isinstance(exc, GeminiClientError)
                and exc.status_code in (429, 500, 502, 503, 504)
            ):
                import time

                time.sleep(1.5)
                continue
            logger.info("Chọn đa phân đoạn dùng fallback chapters (%s)", exc)
            break

    if is_multi_topic and content_chapters:
        chosen_ch = _pick_single_focus_chapter(
            meta,
            content_chapters,
            heatmap,
            dur,
            context_notes=context_notes,
        )
        if chosen_ch is not None:
            chosen_title = str(chosen_ch.get("title") or "").strip()
            ch_segs = _build_single_story_segments_for_chapter(
                chosen_ch,
                chapters,
                heatmap,
                dur,
                max_total_s=float(cfg["max_total_s"]),
            )
            ch_s = float(chosen_ch.get("start_time") or 0.0)
            ch_e = float(chosen_ch.get("end_time") or dur)
            ch_facts = [
                f"[{_fmt_mmss(t_orig)}] {txt[:140]}"
                for t_orig, txt in entries
                if ch_s - 1.0 <= t_orig <= ch_e + 1.0 and txt.strip()
            ][:5]
            return ch_segs, ch_facts, chosen_title

    if is_chapterless_listicle:
        span_w = min(80.0, max(52.0, float(cfg["max_total_s"]) * 0.78))
        if entries:
            best_s = max(0.0, main_end * 0.60)
            best_sc = -1.0
            for t_anchor, _txt in entries:
                if t_anchor < main_end * 0.08 or t_anchor > main_end - 25.0:
                    continue
                w_end = min(main_end, t_anchor + span_w)
                window_txt = " ".join(txt for t0, txt in entries if t_anchor <= t0 <= w_end)
                hits = len(_STORY_APPEAL_RE.findall(window_txt))
                heat_v = max(
                    (
                        float(h.get("value") or 0.0)
                        for h in heatmap
                        if t_anchor <= float(h.get("start_time") or 0.0) <= w_end
                    ),
                    default=0.0,
                )
                sc = hits * 1.5 + heat_v * 3.0 + min(2.0, len(window_txt.split()) / 80.0)
                if sc > best_sc:
                    best_sc = sc
                    best_s = t_anchor
            seg_e = round(min(main_end, best_s + span_w), 2)
            seg_s = round(max(0.0, seg_e - span_w), 2)
        elif top_heat:
            # Không có sẵn phụ đề từ metadata -> khóa thẳng 1 khúc 68–75s quanh đỉnh Heatmap #1
            pk_st = float(top_heat[0].get("start_time") or (main_end * 0.70))
            pk_en = float(top_heat[0].get("end_time") or (pk_st + 24.0))
            pk_mid = (pk_st + pk_en) / 2.0
            seg_s = round(max(0.0, min(main_end - span_w, pk_mid - span_w * 0.45)), 2)
            seg_e = round(min(main_end, seg_s + span_w), 2)
        else:
            seg_e = round(min(main_end, main_end * 0.94), 2)
            seg_s = round(max(0.0, seg_e - span_w), 2)

        ch_label = f"{str(meta.get('title') or '').strip()} · Tâm điểm {_fmt_mmss(seg_s)}"
        seg = SelectedSegment(
            orig_start=seg_s,
            orig_end=seg_e,
            local_start=0.0,
            local_end=round(seg_e - seg_s, 2),
            chapter_title=ch_label,
            reason="Khóa 1 mạch câu chuyện liền mạch từ Listicle không chapter",
        )
        scoped_facts = [
            f"[{_fmt_mmss(t_orig)}] {txt[:140]}"
            for t_orig, txt in entries
            if (seg_s - 2.0) <= t_orig <= (seg_e + 2.0) and txt.strip()
        ][:5]
        return [seg], scoped_facts, ch_label

    fb_facts, _ = _parse_climax_facts([], entries, main_end)
    return _fallback_story_segments(meta, dur, target_duration_preset), fb_facts, ""


def select_story_segments_with_climax(
    meta: dict[str, Any],
    duration_sec: float,
    transcript_entries: Sequence[tuple[float, str]] = (),
    *,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[list[SelectedSegment], list[str]]:
    """Pha 1 (0 MB): Đọc sâu vùng kết hoặc khóa 1 góc truyện Listicle + `climax_facts`."""
    segs, facts, _ = select_story_segments_detailed(
        meta,
        duration_sec,
        transcript_entries,
        target_duration_preset=target_duration_preset,
        api_key=api_key,
        transport=transport,
    )
    return segs, facts


def select_story_segments(
    meta: dict[str, Any],
    duration_sec: float,
    transcript_entries: Sequence[tuple[float, str]] = (),
    *,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[SelectedSegment]:
    """Pha 1 (0 MB): Chọn 5–8 phân đoạn trải đều 0%→95% để ghép `build/source.mp4`."""
    segs, _ = select_story_segments_with_climax(
        meta,
        duration_sec,
        transcript_entries,
        target_duration_preset=target_duration_preset,
        api_key=api_key,
        transport=transport,
    )
    return segs


def detect_shots(
    source_path: Path,
    *,
    scene_threshold: float = 0.18,
    min_shot_s: float = 0.45,
    max_shot_s: float = 10.0,
) -> list[ShotInfo]:
    """Phát hiện ranh giới chuyển cảnh bằng FFmpeg `select='gt(scene,0.18)',showinfo`."""
    src = Path(source_path)
    if not src.is_file():
        return []
    info = probe_media_info(src)
    dur = float(info.duration_s or 0.0)
    if dur <= 0.0:
        return []

    cuts: list[float] = []
    try:
        proc = subprocess.run(
            [
                ffmpeg_exe(),
                "-hide_banner",
                "-nostats",
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(src),
                "-vf",
                f"select='gt(scene,{scene_threshold:.2f})',showinfo",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90.0,
            check=False,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
        )
        raw_log = (proc.stderr or "") + "\n" + (proc.stdout or "")
        for m in _PTS_TIME_RE.finditer(raw_log):
            t_val = float(m.group(1))
            if 0.05 < t_val < dur - 0.05:
                cuts.append(round(t_val, 3))
    except Exception as exc:
        logger.warning("detect_shots FFmpeg lỗi (%s), dùng shot đều 4s", exc)

    boundaries = [0.0]
    for c in sorted(set(cuts)):
        if c - boundaries[-1] >= 0.05:
            boundaries.append(c)
    if dur - boundaries[-1] >= 0.05:
        boundaries.append(round(dur, 3))
    else:
        boundaries[-1] = round(dur, 3)

    if len(boundaries) < 2:
        boundaries = [0.0, round(dur, 3)]

    intervals: list[list[float]] = [
        [boundaries[i], boundaries[i + 1]] for i in range(len(boundaries) - 1)
    ]

    # Gộp micro-shot < 0.45s vào shot lân cận
    merged: list[list[float]] = []
    for st, en in intervals:
        if en - st < min_shot_s and merged:
            merged[-1][1] = en
        elif en - st < min_shot_s and len(intervals) > 1:
            merged.append([st, en])
        else:
            if merged and (merged[-1][1] - merged[-1][0]) < min_shot_s:
                merged[-1][1] = en
            else:
                merged.append([st, en])

    if len(merged) >= 2 and (merged[-1][1] - merged[-1][0]) < min_shot_s:
        merged[-2][1] = merged[-1][1]
        merged.pop()

    # Chia nhỏ shot quá dài > max_shot_s thành các sub-shot ~5s
    final_spans: list[tuple[float, float]] = []
    for st, en in merged:
        span = max(0.05, en - st)
        if span > max_shot_s:
            parts = max(2, math.ceil(span / 5.0))
            step = span / parts
            for p in range(parts):
                p_st = round(st + p * step, 3)
                p_en = round(en if p == parts - 1 else (st + (p + 1) * step), 3)
                if p_en > p_st:
                    final_spans.append((p_st, p_en))
        else:
            final_spans.append((round(st, 3), round(en, 3)))

    shots: list[ShotInfo] = []
    for idx, (st, en) in enumerate(final_spans, start=1):
        shots.append(
            ShotInfo(
                shot_id=f"S{idx:02d}",
                start=round(st, 3),
                end=round(en, 3),
                mid=round((st + en) / 2.0, 3),
            )
        )
    return shots


def _select_highlight_section(
    meta: dict[str, Any],
    duration_sec: float,
    transcript: str = "",
    *,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[float, float]:
    """Wrapper tương thích ngược trả `(start, end)` của phân đoạn đầu tiên."""
    _ = transcript
    segs = select_story_segments(
        meta,
        duration_sec,
        (),
        api_key=api_key,
        transport=transport,
    )
    if segs:
        return (segs[0].orig_start, segs[0].orig_end)
    return _fallback_highlight_section(meta, duration_sec)


def _build_download_command(
    url: str,
    out_path: Path,
    *,
    section: tuple[float, float] | None = None,
) -> list[str]:
    """Tạo đối số `yt-dlp` tải `<=1080p` H.264/MP4 (hỗ trợ `--download-sections`)."""
    args = [
        "-f",
        YTDLP_FORMAT_H264_1080P,
        "--merge-output-format",
        "mp4",
        "--no-playlist",
        "--force-overwrites",
        "--no-warnings",
    ]
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        args.extend(["--ffmpeg-location", str(Path(ffmpeg_bin).parent)])
    if section is not None:
        start_s, end_s = section
        args.extend(
            [
                "--download-sections",
                f"*{start_s:.2f}-{end_s:.2f}",
                "--force-keyframes-at-cuts",
                "--postprocessor-args",
                "ffmpeg:-threads 2 -filter_threads 2",
            ]
        )
    args.extend(["-o", str(out_path), url])
    return args


def _resolve_workspace_root(dest_dir: Path, workspace_dir: Path | None) -> Path | None:
    if workspace_dir is not None:
        return Path(workspace_dir)
    if dest_dir.parent.name == "viralls":
        return dest_dir.parent.parent
    return None


def _download_and_stitch_segments(
    url: str,
    segments: Sequence[SelectedSegment],
    build_dir: Path,
    source_path: Path,
) -> tuple[Path, list[SelectedSegment]]:
    """Tải từng phân đoạn gọn <=1080p, chuẩn hóa đồng nhất timebase/fps/audio rồi ghép sạch."""
    seg_dir = build_dir / "_segs"
    if seg_dir.exists():
        shutil.rmtree(seg_dir, ignore_errors=True)
    seg_dir.mkdir(parents=True, exist_ok=True)

    norm_files: list[Path] = []
    final_segments: list[SelectedSegment] = []
    cursor = 0.0

    try:
        for idx, seg in enumerate(segments):
            raw_out = seg_dir / f"raw_{idx:02d}.mp4"
            dl_args = _build_download_command(
                url,
                raw_out,
                section=(seg.orig_start, seg.orig_end),
            )
            _run_yt_dlp(dl_args, timeout=180.0)
            actual_raw = raw_out
            if not actual_raw.is_file():
                for ext in (".mkv", ".webm"):
                    cand = seg_dir / f"raw_{idx:02d}{ext}"
                    if cand.is_file():
                        actual_raw = cand
                        break
            if not actual_raw.is_file():
                continue

            norm_out = seg_dir / f"seg_{idx:02d}.mp4"
            run_ffmpeg_low_prio(
                [
                    *FFMPEG_RESOURCE_CLAMP,
                    "-i",
                    str(actual_raw),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-vf",
                    "scale='min(1920,iw)':-2:flags=bilinear,fps=30,format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "21",
                    "-threads",
                    "2",
                    "-x264-params",
                    "threads=2:lookahead_threads=1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-movflags",
                    "+faststart",
                    str(norm_out),
                ],
                timeout=120.0,
            )
            actual_raw.unlink(missing_ok=True)

            info = probe_media_info(norm_out)
            seg_dur = (
                info.duration_s
                if info.duration_s > 0.0
                else max(0.5, seg.orig_end - seg.orig_start)
            )
            norm_files.append(norm_out)
            final_segments.append(
                SelectedSegment(
                    orig_start=seg.orig_start,
                    orig_end=seg.orig_end,
                    local_start=round(cursor, 3),
                    local_end=round(cursor + seg_dur, 3),
                    chapter_title=seg.chapter_title,
                    reason=seg.reason,
                    is_broll_supplement=seg.is_broll_supplement,
                )
            )
            cursor += seg_dur

        if not norm_files:
            raise RuntimeError("Không tải/chuẩn hóa được phân đoạn nào từ video nguồn dài")

        if len(norm_files) == 1:
            shutil.move(str(norm_files[0]), str(source_path))
        else:
            concat_txt = seg_dir / "concat.txt"
            concat_lines = [f"file '{p.resolve().as_posix()}'" for p in norm_files]
            concat_txt.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
            tmp_out = source_path.with_name("source.concat.tmp.mp4")
            try:
                run_ffmpeg_low_prio(
                    [
                        *FFMPEG_RESOURCE_CLAMP,
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        str(concat_txt),
                        "-c",
                        "copy",
                        "-movflags",
                        "+faststart",
                        str(tmp_out),
                    ],
                    timeout=90.0,
                )
                os.replace(tmp_out, source_path)
            finally:
                tmp_out.unlink(missing_ok=True)
    finally:
        shutil.rmtree(seg_dir, ignore_errors=True)

    return source_path, final_segments


def ingest_source(
    url: str,
    dest_dir: Path,
    section_start: float | None = None,
    section_end: float | None = None,
    *,
    workspace_dir: Path | None = None,
    cache_max_bytes: int = DEFAULT_SOURCE_CACHE_MAX_BYTES,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
    enable_whisper_transcript: bool | None = None,
    target_duration_preset: TargetDurationPreset = "standard_65s",
    context_notes: str = "",
) -> IngestResult:
    """Probe metadata 0 MB rồi tải `<=90s` hoặc trích ghép đa phân đoạn khi video `>90s`."""
    clean_url = (url or "").strip()
    if not clean_url:
        raise ValueError("Thiếu URL video nguồn")

    dest = Path(dest_dir)
    build_dir = dest / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    source_path = build_dir / "source.mp4"

    # Bước 1: Probe metadata miễn phí (0 MB video)
    raw_meta = _run_yt_dlp(
        ["--dump-single-json", "--skip-download", "--no-playlist", "--no-warnings", clean_url],
        timeout=60.0,
    )
    meta = json.loads(raw_meta or "{}")

    duration_sec = max(0.0, float(meta.get("duration") or 0.0))
    chapters = [c for c in (meta.get("chapters") or []) if isinstance(c, dict)]
    heatmap = [h for h in (meta.get("heatmap") or []) if isinstance(h, dict)]
    transcript_entries = _extract_transcript_entries_from_meta(meta)
    has_caption_entries = bool(transcript_entries)
    desc_fallback = str(meta.get("description") or "").strip()[:1200]
    transcript = (
        _summarize_transcript_across_timeline(transcript_entries, duration_sec, max_chars=3600)
        if transcript_entries
        else ""
    )

    selected_section: tuple[float, float] | None = None
    selected_segments: list[SelectedSegment] = []
    selected_story_chapter = ""
    climax_facts: list[str] = []

    if section_start is not None or section_end is not None:
        s = max(0.0, float(section_start or 0.0))
        e = float(section_end if section_end is not None else (duration_sec or s + 60.0))
        if duration_sec > 0.0:
            e = min(e, duration_sec)
        if e <= s:
            e = min(duration_sec, s + 45.0) if duration_sec > s else s + 45.0
        selected_section = (round(s, 2), round(e, 2))
        selected_segments = [
            SelectedSegment(
                orig_start=selected_section[0],
                orig_end=selected_section[1],
                local_start=0.0,
                local_end=round(selected_section[1] - selected_section[0], 2),
                chapter_title=_find_chapter_for_time(
                    (selected_section[0] + selected_section[1]) / 2.0, chapters
                ),
            )
        ]
    elif duration_sec > SHORT_CLIP_MAX_SEC:
        selected_segments, climax_facts, selected_story_chapter = select_story_segments_detailed(
            meta,
            duration_sec,
            transcript_entries,
            target_duration_preset=target_duration_preset,
            context_notes=context_notes,
            api_key=api_key,
            transport=transport,
        )
        if len(selected_segments) == 1:
            selected_section = (selected_segments[0].orig_start, selected_segments[0].orig_end)

    # Bước 2: Tải 1 khúc (<=90s hoặc single section) HOẶC ghép nhiều phân đoạn trải đều
    if len(selected_segments) >= 2:
        source_path, selected_segments = _download_and_stitch_segments(
            clean_url,
            selected_segments,
            build_dir,
            source_path,
        )
        if transcript_entries:
            transcript = _remap_transcript_to_segments(transcript_entries, selected_segments)
        else:
            # Sẽ trích Whisper trên `source.mp4` đã ghép ở dưới, kèm map phân đoạn
            transcript = ""
    else:
        dl_args = _build_download_command(clean_url, source_path, section=selected_section)
        _run_yt_dlp(dl_args, timeout=240.0)

        if not source_path.is_file():
            for alt_ext in (".mkv", ".webm"):
                alt_file = build_dir / f"source{alt_ext}"
                if alt_file.is_file():
                    source_path = alt_file
                    break
        if selected_segments and transcript_entries:
            transcript = _remap_transcript_to_segments(transcript_entries, selected_segments)

    probed = probe_media_info(source_path) if source_path.is_file() else None
    actual_dur = (
        probed.duration_s
        if (probed is not None and probed.duration_s > 0.0)
        else (
            round(selected_segments[-1].local_end, 3)
            if selected_segments
            else (
                round(selected_section[1] - selected_section[0], 3)
                if selected_section is not None
                else round(duration_sec, 3)
            )
        )
    )

    use_whisper = (
        enable_whisper_transcript
        if enable_whisper_transcript is not None
        else (not bool(os.environ.get("PYTEST_CURRENT_TEST")))
    )
    need_whisper = not has_caption_entries or len(transcript.strip()) < 40
    if need_whisper and use_whisper and source_path.is_file():
        whisper_txt = extract_source_transcript_whisper(source_path)
        if whisper_txt.strip():
            transcript = whisper_txt
    if not transcript.strip() and desc_fallback:
        transcript = desc_fallback

    has_speech = _count_transcript_words(transcript) >= 6
    detected_shots = detect_shots(source_path) if source_path.is_file() else []
    if detected_shots and source_path.is_file():
        detected_shots = analyze_shot_audio_highlights(
            source_path, detected_shots, transcript=transcript
        )
        detected_shots = attach_shot_transcripts(
            detected_shots, transcript, selected_segments=selected_segments
        )

    source_meta = SourceMeta(
        url=str(meta.get("webpage_url") or clean_url),
        platform=str(meta.get("extractor_key") or "youtube").lower(),
        video_id=str(meta.get("id") or ""),
        channel_name=str(meta.get("channel") or meta.get("uploader") or "").strip(),
        channel_handle=_extract_channel_handle(meta),
        original_title=str(meta.get("title") or "").strip(),
        duration_sec=actual_dur,
        original_duration_sec=round(duration_sec, 3),
        section_start=selected_section[0] if selected_section else None,
        section_end=selected_section[1] if selected_section else None,
        selected_segments=selected_segments,
        selected_story_chapter=selected_story_chapter,
        shots=detected_shots,
        climax_facts=climax_facts,
        auto_cleanup_source=True,
        transcript=transcript,
        source_has_speech=has_speech,
    )

    ws_root = _resolve_workspace_root(dest, workspace_dir)
    evicted: list[str] = []
    if ws_root is not None:
        removed = cleanup_source_cache(
            ws_root,
            max_bytes=cache_max_bytes,
            preserve_paths={source_path},
        )
        evicted = [str(p) for p in removed]

    return IngestResult(
        source_path=source_path,
        source_meta=source_meta,
        transcript=transcript,
        chapters=chapters,
        heatmap=heatmap,
        downloaded_section=selected_section,
        selected_segments=selected_segments,
        selected_story_chapter=selected_story_chapter,
        climax_facts=climax_facts,
        shots=detected_shots,
        evicted_cache_files=evicted,
    )
