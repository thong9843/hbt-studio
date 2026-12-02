"""Channel Radar (yt-dlp --flat-playlist) và Smart Ingest (<=90s / --download-sections)."""

from __future__ import annotations

import html
import importlib.util
import json
import logging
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
from hbt.pipeline.whisper import WhisperConfig, WhisperFailed, is_installed, run_whisper
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.shared.llm.gemini import GeminiClientError, generate_structured_json
from hbt.viralls.models import (
    DEFAULT_SOURCE_CACHE_MAX_BYTES,
    VIRALLS_AI_MODEL,
    IngestResult,
    SourceMeta,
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


def _extract_transcript_from_meta(meta: dict[str, Any]) -> str:
    """Trích văn bản phụ đề/transcript nhẹ từ metadata (hoặc description làm fallback)."""
    for bucket_key in ("subtitles", "automatic_captions"):
        bucket = meta.get(bucket_key)
        if not isinstance(bucket, dict):
            continue
        for lang in ("vi", "en", "en-orig"):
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
            if json3_track:
                try:
                    with httpx.Client(timeout=5.0) as client:
                        resp = client.get(str(json3_track["url"]))
                    if resp.status_code == 200 and len(resp.content) <= 400_000:
                        data = resp.json()
                        lines: list[str] = []
                        for ev in data.get("events") or []:
                            segs = ev.get("segs") or []
                            txt = "".join(str(s.get("utf8") or "") for s in segs).strip()
                            if not txt:
                                continue
                            start_s = float(ev.get("tStartMs") or 0.0) / 1000.0
                            lines.append(f"[{start_s:.1f}s] {txt}")
                            if len(lines) >= 80:
                                break
                        if lines:
                            return "\n".join(lines)
                except Exception:
                    pass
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


def _fallback_highlight_section(meta: dict[str, Any], duration_sec: float) -> tuple[float, float]:
    """Chọn khúc 45–90s dựa trên `heatmap` hoặc `chapters` khi chạy offline."""
    heatmap = meta.get("heatmap")
    if isinstance(heatmap, list) and heatmap:
        best = max(
            (h for h in heatmap if isinstance(h, dict)),
            key=lambda h: float(h.get("value") or 0.0),
            default=None,
        )
        if best is not None:
            peak_mid = (
                float(best.get("start_time") or 0.0) + float(best.get("end_time") or 0.0)
            ) / 2.0
            return _clamp_section_window(peak_mid - 25.0, peak_mid + 35.0, duration_sec)

    chapters = meta.get("chapters")
    if isinstance(chapters, list) and chapters:
        first = chapters[0] if isinstance(chapters[0], dict) else {}
        st = float(first.get("start_time") or 0.0)
        en = float(first.get("end_time") or (st + 60.0))
        return _clamp_section_window(st, en, duration_sec)

    return _clamp_section_window(0.0, min(60.0, duration_sec), duration_sec)


def _select_highlight_section(
    meta: dict[str, Any],
    duration_sec: float,
    transcript: str = "",
    *,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[float, float]:
    """Pha 1 (0 MB): đưa chapters/transcript/heatmap cho Gemini 3.1 Flash Lite chọn 45–90s."""
    chapters = meta.get("chapters") or []
    heatmap = meta.get("heatmap") or []
    top_heat = sorted(
        (h for h in heatmap if isinstance(h, dict)),
        key=lambda h: float(h.get("value") or 0.0),
        reverse=True,
    )[:8]

    system_prompt = (
        "Bạn là đạo diễn dựng video ngắn. Từ thông tin chapters, heatmap "
        "(điểm giữ chân cao nhất) và transcript của video dài, hãy chọn "
        "ĐÚNG 1 đoạn cao trào trọn mở–thân–kết dài 45–90 giây."
    )
    user_prompt = (
        f"Tiêu đề: {meta.get('title', '')}\n"
        f"Tổng thời lượng: {duration_sec:.1f}s\n"
        f"Chapters: {json.dumps(chapters[:15], ensure_ascii=False)}\n"
        f"Top Heatmap: {json.dumps(top_heat, ensure_ascii=False)}\n"
        f"Transcript rút gọn:\n{transcript[:2000]}\n\n"
        'Trả JSON đúng định dạng: {"section_start": 0.0, "section_end": 60.0, "reason": "..."}'
    )
    try:
        parsed, _ = generate_structured_json(
            system_prompt,
            user_prompt,
            model=VIRALLS_AI_MODEL,
            models=[VIRALLS_AI_MODEL],
            api_key=api_key,
            temperature=0.2,
            timeout=20.0,
            transport=transport,
        )
        raw_start = float(parsed.get("section_start") or 0.0)
        raw_end = float(parsed.get("section_end") or (raw_start + 60.0))
        if raw_end <= raw_start:
            raw_end = raw_start + 60.0
        return _clamp_section_window(raw_start, raw_end, duration_sec)
    except (GeminiClientError, Exception) as exc:
        logger.info("Chọn section dùng fallback heatmap/chapters (%s)", exc)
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
) -> IngestResult:
    """Probe metadata 0 MB rồi tải `<=90s` trực tiếp hoặc cắt 45–90s qua `--download-sections`."""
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
    transcript = _extract_transcript_from_meta(meta)

    selected_section: tuple[float, float] | None = None
    if section_start is not None or section_end is not None:
        s = max(0.0, float(section_start or 0.0))
        e = float(section_end if section_end is not None else (duration_sec or s + 60.0))
        if duration_sec > 0.0:
            e = min(e, duration_sec)
        if e <= s:
            e = min(duration_sec, s + 45.0) if duration_sec > s else s + 45.0
        selected_section = (round(s, 2), round(e, 2))
    elif duration_sec > SHORT_CLIP_MAX_SEC:
        selected_section = _select_highlight_section(
            meta,
            duration_sec,
            transcript,
            api_key=api_key,
            transport=transport,
        )

    # Bước 2: Tải video nguồn <= 1080p H.264/MP4
    dl_args = _build_download_command(clean_url, source_path, section=selected_section)
    _run_yt_dlp(dl_args, timeout=240.0)

    if not source_path.is_file():
        for alt_ext in (".mkv", ".webm"):
            alt_file = build_dir / f"source{alt_ext}"
            if alt_file.is_file():
                source_path = alt_file
                break

    probed = probe_media_info(source_path) if source_path.is_file() else None
    actual_dur = (
        probed.duration_s
        if (probed is not None and probed.duration_s > 0.0)
        else (
            round(selected_section[1] - selected_section[0], 3)
            if selected_section is not None
            else round(duration_sec, 3)
        )
    )

    use_whisper = (
        enable_whisper_transcript
        if enable_whisper_transcript is not None
        else (not bool(os.environ.get("PYTEST_CURRENT_TEST")))
    )
    if len(transcript.strip()) < 40 and use_whisper and source_path.is_file():
        whisper_txt = extract_source_transcript_whisper(source_path)
        if whisper_txt.strip():
            transcript = whisper_txt

    has_speech = _count_transcript_words(transcript) >= 6

    source_meta = SourceMeta(
        url=str(meta.get("webpage_url") or clean_url),
        platform=str(meta.get("extractor_key") or "youtube").lower(),
        video_id=str(meta.get("id") or ""),
        channel_name=str(meta.get("channel") or meta.get("uploader") or "").strip(),
        channel_handle=_extract_channel_handle(meta),
        original_title=str(meta.get("title") or "").strip(),
        duration_sec=actual_dur,
        section_start=selected_section[0] if selected_section else None,
        section_end=selected_section[1] if selected_section else None,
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
        evicted_cache_files=evicted,
    )
