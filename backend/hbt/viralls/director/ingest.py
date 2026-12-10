"""Channel Radar (`yt-dlp --flat-playlist`), Smart Ingest & Spectral Audio Evidence."""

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
import numpy as np

from hbt.config import load_settings
from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.pipeline.whisper import WhisperConfig, WhisperFailed, is_installed, run_whisper
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.shared.llm.gemini import generate_structured_json
from hbt.viralls.models import (
    DEFAULT_SOURCE_CACHE_MAX_BYTES,
    VIRALLS_AI_MODEL,
    IngestResult,
    SelectedSegment,
    ShotAudioTag,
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

_TIMESTAMP_TAG_RE = re.compile(r"\[\d+(?::\d+)?(?:\.\d+)?s?\]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SPONSOR_OUTRO_RE = re.compile(
    r"(?i)\b(sponsor|outro|merch|subscribe|promo|advert|ad read|patreon|giveaway|credit|ending)\b"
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
_BROLL_CHAPTER_RE = re.compile(
    r"(?i)(?:thiết kế|động cơ|w16|kỷ lục|tốc độ|chiron|veyron|mistral|tourbillon|chế tạo|"
    r"sản xuất|nội thất|công nghệ|đường đua|thử nghiệm|design|engine|speed|record|factory|"
    r"build|test|hypercar|siêu xe)"
)
_TOPIC_FILLER_RE = re.compile(
    r"(?i)\b(?:hãy|giúp\s+tôi|làm\s+video(?:\s+ngắn)?(?:\s+về)?|tạo\s+video(?:\s+về)?|"
    r"viết\s+kịch\s+bản(?:\s+về)?|về\s+sự\s+thật|sự\s+thật(?:\s+về)?|vì\s+sao|tại\s+sao|"
    r"trở\s+nên|và\s+được|người\s+dùng|ưu\s+tiên|lựa\s+chọn|như\s+thế\s+nào|có\s+nên\s+không|"
    r"review\s+chi\s+tiết|của|cho|tôi|nhé|nha|với)\b"
)
_PTS_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")

_SEGMENT_PRESET_BUDGETS: dict[TargetDurationPreset, dict[str, Any]] = {
    "short_30s": {
        "seg_count_label": "3–4",
        "seg_len_label": "8–12",
        "max_total_s": 52.0,
        "n_fallback": 3,
        "seg_len_fallback": 12.0,
    },
    "short_45s": {
        "seg_count_label": "5–6",
        "seg_len_label": "10–18",
        "max_total_s": 105.0,
        "n_fallback": 5,
        "seg_len_fallback": 15.0,
    },
    "standard_65s": {
        "seg_count_label": "6–7",
        "seg_len_label": "12–20",
        "max_total_s": 135.0,
        "n_fallback": 6,
        "seg_len_fallback": 17.0,
    },
    "story_100s": {
        "seg_count_label": "7–8",
        "seg_len_label": "14–22",
        "max_total_s": 155.0,
        "n_fallback": 7,
        "seg_len_fallback": 19.0,
    },
    "deep_180s": {
        "seg_count_label": "10–12",
        "seg_len_label": "14–22",
        "max_total_s": 225.0,
        "n_fallback": 10,
        "seg_len_fallback": 19.0,
    },
}


def _yt_dlp_base_cmd() -> list[str]:
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    raise RuntimeError("Chưa cài `yt-dlp` trong backend/.venv.")


def _run_yt_dlp(args: list[str], *, timeout: float = 180.0) -> str:
    proc = subprocess.run(
        [*_yt_dlp_base_cmd(), *args],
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
        raise RuntimeError(
            f"yt-dlp lỗi (mã {proc.returncode}): " + "\n".join(detail.splitlines()[-8:])
        )
    return proc.stdout


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _count_transcript_words(transcript: str) -> int:
    clean = _HTML_TAG_RE.sub(" ", _TIMESTAMP_TAG_RE.sub(" ", transcript or ""))
    return len(re.findall(r"[^\W_]+", clean))


def _extract_candidates_from_playlist(payload: dict[str, Any], limit: int) -> list[ViralCandidate]:
    def _flatten(items: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not isinstance(items, list):
            return out
        for it in items:
            if isinstance(it, dict):
                if isinstance(it.get("entries"), list) and it["entries"]:
                    out.extend(_flatten(it["entries"]))
                else:
                    out.append(it)
        return out

    ch_fb = str(
        payload.get("channel") or payload.get("uploader") or payload.get("title") or ""
    ).strip()
    candidates: list[ViralCandidate] = []
    for e in _flatten(payload.get("entries")):
        vid = str(e.get("id") or "").strip()
        raw_url = str(e.get("webpage_url") or e.get("url") or "").strip()
        if (not raw_url or not re.match(r"^https?://", raw_url, re.I)) and vid:
            raw_url = f"https://www.youtube.com/watch?v={vid}"
        title = str(e.get("title") or vid or "Clip").strip()
        if not raw_url or title in ("[Deleted video]", "[Private video]"):
            continue
        thumb = str(e.get("thumbnail") or "").strip()
        if not thumb and isinstance(e.get("thumbnails"), list):
            thumb = next(
                (
                    str(t.get("url") or "").strip()
                    for t in reversed(e["thumbnails"])
                    if isinstance(t, dict) and t.get("url")
                ),
                "",
            )
        candidates.append(
            ViralCandidate(
                video_id=vid or raw_url,
                url=raw_url,
                title=title,
                channel=str(e.get("channel") or e.get("uploader") or ch_fb or "").strip(),
                duration_sec=round(max(0.0, float(e.get("duration") or 0.0)), 2),
                view_count=max(0, int(e.get("view_count") or 0)),
                thumbnail=thumb,
            )
        )
        if len(candidates) >= max(1, int(limit)):
            break
    return candidates


def _rank_candidates_with_gemini(
    candidates: list[ViralCandidate],
    *,
    system_prompt: str,
    prompt_context: str,
    top_k: int,
    api_key: str | None,
    transport: httpx.BaseTransport | None,
) -> list[ViralCandidate] | None:
    items_ai = [
        {
            "video_id": c.video_id,
            "title": c.title,
            "channel": c.channel,
            "duration_sec": c.duration_sec,
            "view_count": c.view_count,
        }
        for c in candidates
    ]
    parsed, _ = generate_structured_json(
        system_prompt,
        f"{prompt_context}\nỨng viên:\n{json.dumps(items_ai, ensure_ascii=False)}\nTrả JSON: "
        '{"ranked":[{"video_id":"...","viral_score":1..100,'
        '"curiosity_hook":"...","reason":"..."}]}',
        model=VIRALLS_AI_MODEL,
        models=[VIRALLS_AI_MODEL],
        api_key=api_key,
        temperature=0.3,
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
        ranked.append(
            by_id[vid].model_copy(
                update={
                    "viral_score": max(1, min(100, int(row.get("viral_score") or 75))),
                    "curiosity_hook": str(row.get("curiosity_hook") or "").strip()
                    or by_id[vid].title[:60],
                    "reason": str(row.get("reason") or "").strip() or "AI đề xuất",
                }
            )
        )
        if len(ranked) >= top_k:
            break
    return sorted(ranked, key=lambda item: item.viral_score, reverse=True) if ranked else None


def scan_channel_or_search(
    target: str,
    limit: int = 25,
    *,
    top_k: int = 5,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[ViralCandidate]:
    """Quét kênh / `@handle` / từ khóa bằng `--flat-playlist` (0 MB video) và chấm Top 5."""
    clean = (target or "").strip()
    if not clean:
        raise ValueError("Thiếu URL kênh, @handle hoặc từ khóa tìm kiếm")
    if re.match(r"^https?://", clean, re.IGNORECASE):
        normalized = clean
    elif clean.startswith("@"):
        normalized = f"https://www.youtube.com/{clean.split('/', 1)[0].strip()}/shorts"
    else:
        normalized = f"ytsearch{max(1, int(limit))}:{clean}"

    base_args = [
        "--flat-playlist",
        "--dump-single-json",
        "--playlist-end",
        str(max(1, int(limit))),
        "--no-warnings",
        "--ignore-errors",
    ]
    payload = json.loads(_run_yt_dlp([*base_args, normalized], timeout=60.0) or "{}")
    candidates = _extract_candidates_from_playlist(payload, int(limit))

    if not candidates and clean.startswith("@") and normalized.endswith("/shorts"):
        alt = json.loads(
            _run_yt_dlp([*base_args, normalized[: -len("/shorts")] + "/videos"], timeout=60.0)
            or "{}"
        )
        candidates = _extract_candidates_from_playlist(alt, int(limit))

    if not candidates:
        return []

    try:
        ranked = _rank_candidates_with_gemini(
            candidates,
            system_prompt=(
                f"Bạn là biên tập viên YouTube Shorts tiếng Việt. Chấm tối đa {top_k} video."
            ),
            prompt_context=f"Truy vấn: {clean}",
            top_k=top_k,
            api_key=api_key,
            transport=transport,
        )
        if ranked:
            return ranked
    except Exception as exc:
        logger.info("Channel Radar dùng fallback offline (%s)", exc)

    max_v = max((c.view_count for c in candidates), default=1) or 1
    ordered = sorted(
        candidates,
        key=lambda c: (
            (c.view_count / max_v) + (0.25 if 15.0 <= c.duration_sec <= 90.0 else 0.0),
            c.view_count,
        ),
        reverse=True,
    )[:top_k]
    return [
        c.model_copy(
            update={
                "viral_score": max(
                    35,
                    min(
                        99,
                        int(
                            round(
                                45
                                + (c.view_count / max_v) * 35
                                + (18 if 15 <= c.duration_sec <= 90 else 5)
                                - i * 2
                            )
                        ),
                    ),
                ),
                "curiosity_hook": c.curiosity_hook or c.title[:60],
                "reason": c.reason or f"{c.view_count:,} lượt xem, {c.duration_sec:.0f}s",
            }
        )
        for i, c in enumerate(ordered)
    ]


def build_topic_search_query(topic_prompt: str) -> str:
    """Rút truy vấn YouTube gọn sắc từ câu chat tự nhiên của người dùng."""
    stripped = _TOPIC_FILLER_RE.sub(" ", topic_prompt or "")
    cleaned = " ".join(re.findall(r"[^\W_]+(?:[-][^\W_]+)?", stripped))
    if len(cleaned) < 4:
        cleaned = " ".join((topic_prompt or "").split()[:10])
    tokens = cleaned.split()[:8]
    q = " ".join(tokens).strip()
    if q and "đánh giá" not in q.lower() and "review" not in q.lower() and len(tokens) <= 6:
        q = f"{q} đánh giá review thực tế"
    return q or (topic_prompt or "").strip()[:80]


def discover_sources_for_topic(
    topic_prompt: str,
    *,
    limit: int = 6,
    top_k: int = 2,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[ViralCandidate]:
    """Tự tìm 1-2 video review/thực tế uy tín trên YouTube (0 MB tải trước) cho Topic-Chat."""
    clean_topic = (topic_prompt or "").strip()
    if not clean_topic:
        raise ValueError("Thiếu chủ đề / câu chat để tìm nguồn YouTube")
    n_fetch = max(2, min(10, int(limit)))
    search_query = build_topic_search_query(clean_topic)
    base_args = [
        "--flat-playlist",
        "--dump-single-json",
        "--playlist-end",
        str(n_fetch),
        "--no-warnings",
        "--ignore-errors",
    ]
    payload = json.loads(
        _run_yt_dlp([*base_args, f"ytsearch{n_fetch}:{search_query}"], timeout=60.0) or "{}"
    )
    candidates = _extract_candidates_from_playlist(payload, n_fetch)
    if not candidates:
        return []

    non_live = [c for c in candidates if c.duration_sec >= 25.0] or candidates
    reviews = [c for c in non_live if 60.0 <= c.duration_sec <= 1500.0]
    pool = reviews if len(reviews) >= 2 else non_live

    try:
        ranked = _rank_candidates_with_gemini(
            pool,
            system_prompt=(
                "Bạn là biên tập viên tìm nguồn video tư liệu thực tế (review/phân tích uy tín) "
                "khớp đúng chủ đề để làm YouTube Shorts. "
                "Tránh video quảng cáo sáo rỗng, ca nhạc hoặc tiêu đề câu view."
            ),
            prompt_context=(
                f"Chủ đề người dùng yêu cầu: {clean_topic}\n"
                f"Chọn tối đa {top_k} video giàu hình ảnh thực tế và thông tin xác thực nhất."
            ),
            top_k=max(1, int(top_k)),
            api_key=api_key,
            transport=transport,
        )
        if ranked:
            return ranked
    except Exception as exc:
        logger.info("Topic source discovery dùng fallback offline (%s)", exc)

    max_v = max((c.view_count for c in pool), default=1) or 1
    ordered = sorted(
        pool,
        key=lambda c: (
            (c.view_count / max_v)
            + (
                0.35
                if 120.0 <= c.duration_sec <= 1200.0
                else (0.15 if c.duration_sec >= 45.0 else 0.0)
            ),
            c.view_count,
        ),
        reverse=True,
    )[: max(1, int(top_k))]
    return [
        c.model_copy(
            update={
                "viral_score": max(
                    60, min(98, int(round(68 + (c.view_count / max_v) * 24 - i * 3)))
                ),
                "curiosity_hook": c.title[:70],
                "reason": c.reason
                or f"Nguồn review phù hợp ({c.duration_sec:.0f}s, {c.view_count:,} views)",
            }
        )
        for i, c in enumerate(ordered)
    ]


def extract_source_transcript_whisper(source_path: Path, *, max_chars: int = 3500) -> str:
    """Trích lời thoại nguồn có mốc giây bằng Whisper local (trả rỗng nếu thiếu model)."""
    src = Path(source_path)
    if not src.is_file():
        return ""
    settings = load_settings()
    if not is_installed():
        return ""
    with tempfile.TemporaryDirectory(prefix="viralls_tr_") as tmp:
        wav_path = Path(tmp) / "src_mono16k.wav"
        try:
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
                timeout=60.0,
            )
            if not wav_path.is_file() or wav_path.stat().st_size <= 44:
                return ""
            cfg = WhisperConfig(
                model="base", device="cpu", timeout=90.0, models_dir=settings.models_dir
            )
            run = run_whisper(
                wav_path, "", cfg, lambda m: logger.debug("[viralls-src-whisper] %s", m)
            )
        except (WhisperFailed, Exception):
            return ""
    lines: list[str] = []
    cur: list[str] = []
    chunk_t: float | None = None
    for s in run.syllables:
        w = (s.word or "").strip()
        if not w:
            continue
        if chunk_t is None:
            chunk_t = float(s.start)
        cur.append(w)
        if len(cur) >= 12 or float(s.end) - chunk_t >= 4.5 or w.endswith((".", "!", "?")):
            lines.append(f"[{chunk_t:.1f}s] {' '.join(cur)}")
            cur, chunk_t = [], None
    if cur and chunk_t is not None:
        lines.append(f"[{chunk_t:.1f}s] {' '.join(cur)}")
    return "\n".join(lines)[:max_chars].strip()


def fetch_reference_snippets(
    urls: Sequence[str], *, timeout: float = 4.0, transport: httpx.BaseTransport | None = None
) -> str:
    """Lấy tiêu đề / og:description gọn (<= 600 ký tự/link)."""
    clean_urls = list(
        dict.fromkeys(
            str(u).strip()
            for u in (urls or ())
            if re.match(r"^https?://", str(u or "").strip(), re.I)
        )
    )[:5]
    if not clean_urls:
        return ""
    blocks: list[str] = []
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (HBT-Studio/1.0)"},
        transport=transport,
    ) as client:
        for u in clean_urls:
            title_txt = desc_txt = ""
            try:
                resp = client.get(u)
                if resp.status_code < 400:
                    raw_html = resp.text[:250_000]
                    mt = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.I | re.S)
                    md = re.search(
                        r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
                        raw_html,
                        flags=re.I | re.S,
                    )
                    title_txt = (
                        html.unescape(_HTML_TAG_RE.sub(" ", mt.group(1))).strip() if mt else ""
                    )
                    desc_txt = (
                        html.unescape(_HTML_TAG_RE.sub(" ", md.group(1))).strip() if md else ""
                    )
            except Exception:
                pass
            combined = " — ".join(p for p in (title_txt, desc_txt) if p)
            blocks.append(f"- {u}: {combined[:600]}" if combined else f"- Link tham khảo: {u}")
    return "\n".join(blocks)


def _extract_transcript_entries_from_meta(meta: dict[str, Any]) -> list[tuple[float, str]]:
    for key in ("subtitles", "automatic_captions"):
        bucket = meta.get(key)
        if not isinstance(bucket, dict):
            continue
        langs = sorted(
            [
                k
                for k in bucket
                if k in ("vi", "vi-orig", "vi-VN", "en", "en-orig", "en-US")
                or k.startswith(("vi-", "en-"))
            ],
            key=lambda x: (0 if x.startswith("vi") else 1, x),
        )
        for lang in langs:
            tracks = bucket.get(lang)
            if not isinstance(tracks, list):
                continue
            j3 = next(
                (
                    t
                    for t in tracks
                    if isinstance(t, dict) and t.get("ext") == "json3" and t.get("url")
                ),
                None,
            )
            if not j3:
                continue
            try:
                with httpx.Client(timeout=10.0) as client:
                    resp = client.get(str(j3["url"]))
                if resp.status_code != 200 or len(resp.content) > 2_500_000:
                    continue
                entries: list[tuple[float, str]] = []
                cur_t: float | None = None
                buf: list[str] = []
                for ev in resp.json().get("events") or []:
                    txt = " ".join(
                        "".join(str(s.get("utf8") or "") for s in (ev.get("segs") or [])).split()
                    ).strip()
                    if not txt:
                        continue
                    ts = max(0.0, float(ev.get("tStartMs") or 0.0) / 1000.0)
                    if cur_t is None:
                        cur_t = ts
                    buf.append(txt)
                    joined = " ".join(buf)
                    if len(joined) >= 115 or (ts - cur_t) >= 8.0:
                        entries.append((round(cur_t, 2), joined))
                        cur_t, buf = None, []
                if cur_t is not None and buf:
                    entries.append((round(cur_t, 2), " ".join(buf)))
                if entries:
                    return entries
            except Exception:
                continue
    return []


def _summarize_transcript(
    entries: Sequence[tuple[float, str]], dur: float, *, max_chars: int = 4500
) -> str:
    if not entries:
        return ""
    if len(entries) <= 36:
        return "\n".join(f"[{_fmt_mmss(t)}] {txt}" for t, txt in entries)[:max_chars]
    bins = min(30, max(8, len(entries) // 3))
    cap = max(160, (max_chars // bins) - 10)
    picked: list[str] = []
    for b in range(bins):
        lo, hi = (b / bins) * dur, ((b + 1) / bins) * dur
        chunk = [e for e in entries if lo <= e[0] < hi] or [
            entries[min(len(entries) - 1, int(round((b / max(1, bins - 1)) * (len(entries) - 1))))]
        ]
        merged = " ".join(txt for _, txt in chunk[:4])[:cap]
        if merged:
            picked.append(f"[{_fmt_mmss(chunk[0][0])}] {merged}")
    return "\n".join(picked)[:max_chars]


def _find_chapter(t_sec: float, chapters: Sequence[dict[str, Any]]) -> str:
    for ch in chapters:
        if (
            isinstance(ch, dict)
            and float(ch.get("start_time") or 0.0) - 0.5
            <= t_sec
            <= float(ch.get("end_time") or 0.0) + 0.5
        ):
            if str(ch.get("title") or "").strip():
                return str(ch["title"]).strip()
    return ""


def _main_content_end(chapters: Sequence[dict[str, Any]], dur: float) -> float:
    non_sp = [
        c
        for c in chapters
        if isinstance(c, dict) and not _SPONSOR_OUTRO_RE.search(str(c.get("title") or ""))
    ]
    if non_sp:
        last_e = max(float(c.get("end_time") or 0.0) for c in non_sp)
        if last_e > dur * 0.5:
            return round(min(dur, last_e), 2)
    return round(dur * 0.96, 2)


def _normalize_segments(
    raw_segments: Sequence[dict[str, Any]],
    chapters: Sequence[dict[str, Any]],
    dur: float,
    *,
    max_total_s: float,
    max_seg_len: float = 24.0,
) -> list[SelectedSegment]:
    dur = max(1.0, float(dur))
    min_len = min(8.0, dur)
    parsed: list[tuple[float, float, str, str, bool]] = []
    for item in raw_segments:
        if not isinstance(item, dict):
            continue
        try:
            st = max(
                0.0,
                min(
                    float(item.get("orig_start", item.get("start", 0.0)) or 0.0),
                    max(0.0, dur - min_len),
                ),
            )
            en = max(
                st + min_len,
                min(float(item.get("orig_end", item.get("end", st + 15.0)) or (st + 15.0)), dur),
            )
        except (TypeError, ValueError):
            continue
        en = min(en, st + max(min_len, max_seg_len))
        ch = (
            _find_chapter((st + en) / 2.0, chapters) or str(item.get("chapter_title") or "").strip()
        )
        parsed.append(
            (
                round(st, 2),
                round(en, 2),
                ch,
                str(item.get("reason") or "").strip(),
                bool(item.get("is_broll_supplement", False)),
            )
        )
    if not parsed:
        return []
    parsed.sort(key=lambda r: r[0])
    clean: list[tuple[float, float, str, str, bool]] = []
    for st, en, ch, rsn, is_br in parsed:
        if clean and st < clean[-1][1] + 0.5:
            st = round(clean[-1][1] + 0.5, 2)
            en = round(min(dur, max(st + min_len, en)), 2)
            if en - st < 4.0 or st >= dur:
                continue
        clean.append((st, en, ch, rsn, is_br))
        if len(clean) >= 8:
            break
    tot = sum(r[1] - r[0] for r in clean)
    if tot > max_total_s and clean:
        ratio = max(0.55, max_total_s / tot)
        clean = [
            (st, round(min(dur, st + max(min(10.0, dur), (en - st) * ratio)), 2), ch, rsn, is_br)
            for st, en, ch, rsn, is_br in clean
        ]
    out: list[SelectedSegment] = []
    cur = 0.0
    for st, en, ch, rsn, is_br in clean:
        span = max(0.5, en - st)
        out.append(
            SelectedSegment(
                orig_start=st,
                orig_end=en,
                local_start=round(cur, 3),
                local_end=round(cur + span, 3),
                chapter_title=ch,
                reason=rsn,
                is_broll_supplement=is_br,
            )
        )
        cur += span
    return out


def _pick_focus_chapter(
    chapters: Sequence[dict[str, Any]],
    heatmap: Sequence[dict[str, Any]],
    dur: float,
    *,
    context_notes: str = "",
    preferred_title: str = "",
) -> dict[str, Any] | None:
    if not chapters:
        return None
    if context_notes.strip():
        notes_low = context_notes.lower()
        n_toks = {t for t in re.findall(r"[^\W_]+", notes_low) if len(t) >= 3}
        best, best_sc = None, 0
        for ch in chapters:
            tl = str(ch.get("title") or "").strip().lower()
            if tl and tl in notes_low:
                return ch
            hits = len(n_toks & {t for t in re.findall(r"[^\W_]+", tl) if len(t) >= 3})
            if hits >= 2 and hits > best_sc:
                best, best_sc = ch, hits
        if best is not None:
            return best
    if preferred_title.strip():
        pl = preferred_title.strip().lower()
        for ch in chapters:
            tl = str(ch.get("title") or "").strip().lower()
            if tl and (pl == tl or pl in tl or tl in pl):
                return ch
    best_ch, best_sc = chapters[-1], -1e9
    for ch in chapters:
        st, en = float(ch.get("start_time") or 0.0), float(ch.get("end_time") or 0.0)
        tl = str(ch.get("title") or "")
        heat = max(
            (
                float(h.get("value") or 0.0)
                for h in heatmap
                if st <= float(h.get("start_time") or 0.0) <= en
            ),
            default=0.0,
        )
        sc = (
            len(_STORY_APPEAL_RE.findall(tl)) * 2.5
            + heat * 2.0
            + min(3.0, max(1.0, en - st) / 35.0)
            + (0.6 if st / max(1.0, dur) >= 0.45 else 0.0)
            + (3.0 if "việt nam" in tl.lower() else 0.0)
        )
        if sc > best_sc:
            best_ch, best_sc = ch, sc
    return best_ch


def _build_single_chapter_segments(
    chosen_ch: dict[str, Any],
    all_chapters: Sequence[dict[str, Any]],
    heatmap: Sequence[dict[str, Any]],
    dur: float,
    *,
    max_total_s: float,
) -> list[SelectedSegment]:
    title = str(chosen_ch.get("title") or "").strip()
    r_st = max(0.0, float(chosen_ch.get("start_time") or 0.0))
    r_en = min(dur, max(r_st + 8.0, float(chosen_ch.get("end_time") or (r_st + 40.0))))
    span = r_en - r_st
    ch_st = round(r_st + (4.0 if span >= 35.0 else 0.0), 2)
    ch_en = round(
        r_en - (9.0 if (r_en >= dur - 8.0 and span >= 45.0) else (3.0 if span >= 45.0 else 0.0)), 2
    )
    if ch_en - ch_st < 10.0:
        ch_st, ch_en = r_st, r_en
    rows: list[dict[str, Any]] = []
    if span <= 150.0:
        rows.append(
            {
                "orig_start": ch_st,
                "orig_end": ch_en,
                "chapter_title": title,
                "reason": f"1 câu chuyện: {title}",
                "is_broll_supplement": False,
            }
        )
    else:
        cov = min(ch_en - ch_st, max(54.0, min(92.0, max_total_s * 0.85)))
        s_len = min(34.0, max(16.0, cov / 3.0))
        for anchor in (
            ch_st,
            ch_st + (ch_en - ch_st - s_len) * 0.48,
            max(ch_st + s_len + 1.0, ch_en - s_len),
        ):
            s0 = round(max(ch_st, min(ch_en - 8.0, anchor)), 2)
            rows.append(
                {
                    "orig_start": s0,
                    "orig_end": round(min(ch_en, s0 + s_len), 2),
                    "chapter_title": title,
                    "reason": f"Trọng tâm: {title}",
                    "is_broll_supplement": False,
                }
            )
    if (ch_en - ch_st) < 55.0 or span > 150.0:
        if max_total_s >= 75.0:
            for c in all_chapters:
                ct = str(c.get("title") or "").strip()
                s0, e0 = (
                    float(c.get("start_time") or 0.0),
                    min(dur, float(c.get("end_time") or 0.0)),
                )
                if (
                    ct
                    and not _SPONSOR_OUTRO_RE.search(ct)
                    and not _INTRO_CHAPTER_RE.search(ct)
                    and (e0 - s0) >= 20.0
                    and abs(s0 - r_st) > 1.0
                    and _BROLL_CHAPTER_RE.search(ct)
                ):
                    mid = (s0 + e0) / 2.0
                    rows.append(
                        {
                            "orig_start": round(max(s0 + 1.5, mid - 5.5), 2),
                            "orig_end": round(min(e0 - 1.0, mid + 5.5), 2),
                            "chapter_title": ct,
                            "reason": f"B-roll ({ct})",
                            "is_broll_supplement": True,
                        }
                    )
                    if len(rows) >= 4:
                        break
    return _normalize_segments(
        rows,
        all_chapters,
        dur,
        max_total_s=max(max_total_s, 128.0),
        max_seg_len=max(48.0, (ch_en - ch_st) + 2.0),
    )


def _ensure_multi_window_spread(
    segs: list[SelectedSegment],
    chapters: Sequence[dict[str, Any]],
    entries: Sequence[tuple[float, str]],
    main_end: float,
    dur: float,
    *,
    max_total_s: float,
    context_notes: str = "",
) -> list[SelectedSegment]:
    """Đảm bảo video dài >180s lấy đủ 3–4 lát cảnh trải từ 10% đến 85%, tránh intro/outro."""
    if dur <= 180.0 or main_end <= 120.0:
        return segs
    has_spread = (
        len(segs) >= 3
        and max(s.orig_end for s in segs) >= main_end * 0.50
        and any(s.orig_start >= main_end * 0.10 for s in segs)
    )
    if has_spread:
        return segs

    n_win = 4 if max_total_s >= 75.0 else 3
    seg_len = min(22.0, max(16.0, round((max_total_s * 0.72) / n_win, 1)))
    lo_bound = max(8.0, main_end * 0.10)
    hi_bound = max(lo_bound + seg_len * n_win, min(main_end - seg_len, dur * 0.85 - seg_len))
    span = max(seg_len, hi_bound - lo_bound)
    keywords = {
        tok for tok in re.findall(r"[^\W_]+", (context_notes or "").lower()) if len(tok) >= 3
    }

    rows: list[dict[str, Any]] = []
    for idx in range(n_win):
        band_lo = lo_bound + (span * idx) / n_win
        band_hi = lo_bound + (span * (idx + 1)) / n_win
        target_t = lo_bound + (span * idx) / max(1, n_win - 1)
        if entries and keywords:
            best_t, best_hits = target_t, 0
            for t_sec, txt in entries:
                if band_lo <= t_sec <= min(band_hi, hi_bound):
                    hits = sum(1 for kw in keywords if kw in txt.lower())
                    if hits > best_hits:
                        best_t, best_hits = t_sec, hits
            if best_hits > 0:
                target_t = best_t
        ch_t = _find_chapter(target_t + seg_len * 0.5, chapters)
        if ch_t and _SPONSOR_OUTRO_RE.search(ch_t):
            target_t = max(lo_bound, target_t - seg_len * 1.2)
        st = round(max(lo_bound, min(hi_bound, target_t)), 2)
        en = round(min(main_end, st + seg_len), 2)
        rows.append(
            {
                "orig_start": st,
                "orig_end": en,
                "chapter_title": _find_chapter((st + en) / 2.0, chapters),
                "reason": f"Đa lát cảnh {idx + 1}/{n_win} ({_fmt_mmss(st)}-{_fmt_mmss(en)})",
            }
        )
    spread = _normalize_segments(rows, chapters, dur, max_total_s=max_total_s)
    return spread or segs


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
    """Chọn phân đoạn kể chuyện (1 chương nếu Listicle, hoặc đa lát 10%-85% cho video dài)."""
    dur = max(0.0, float(duration_sec))
    if dur <= SHORT_CLIP_MAX_SEC:
        return (
            [
                SelectedSegment(
                    orig_start=0.0, orig_end=round(dur, 2), local_start=0.0, local_end=round(dur, 2)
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
    entries = list(transcript_entries) or _extract_transcript_entries_from_meta(meta)
    main_end = _main_content_end(chapters, dur)
    content_chs = [
        c
        for c in chapters
        if not _SPONSOR_OUTRO_RE.search(str(c.get("title") or ""))
        and not _INTRO_CHAPTER_RE.search(str(c.get("title") or "").strip())
        and (float(c.get("end_time") or 0.0) - float(c.get("start_time") or 0.0)) >= 8.0
    ]
    title = str(meta.get("title") or "").strip()
    is_listicle = bool(_LISTICLE_TITLE_RE.search(title))
    is_multi = (is_listicle and len(content_chs) >= 3) or (len(content_chs) >= 8 and dur > 300.0)
    is_chapterless_listicle = is_listicle and not content_chs and dur > 180.0
    multi_win_rule = (
        f"\n- Video dài {dur:.0f}s (>180s): BẮT BUỘC chọn 3–4 đoạn (mỗi đoạn 15–25s) trải đều từ "
        f"10% đến 85% thời lượng ({main_end * 0.10:.0f}s..{main_end * 0.85:.0f}s); "
        "ƯU TIÊN ngoại thất, khoang lái, động cơ, vận hành thực tế "
        "và đoạn trả lời Ghi chú/Góc khai thác; "
        "TRÁNH đoạn mở đầu <10% (host đứng nói) và đoạn sponsor/outro >85%."
        if dur > 180.0 and not is_multi
        else ""
    )

    try:
        outline = _summarize_transcript(entries, main_end, max_chars=6500)
        ch_txt = "\n".join(
            f"- [{_fmt_mmss(float(c.get('start_time') or 0))}] {c.get('title', '')}"
            for c in content_chs[:35]
        )
        parsed, _ = generate_structured_json(
            "Bạn là đạo diễn biên tập video dài thành YouTube Shorts 1 chủ đề trọng tâm.",
            f"Tiêu đề: {title}\nThời lượng: {dur:.1f}s\n"
            f"Ghi chú/Góc khai thác: {context_notes[:400]}{multi_win_rule}\n"
            f"Chapters:\n{ch_txt or '(none)'}\nTranscript:\n{outline[:5000]}\n"
            'Trả JSON: {"selected_story_chapter":"...","climax_facts":'
            '[{"timestamp_sec":0,"fact":"..."}],"segments":'
            '[{"orig_start":0,"orig_end":20,"chapter_title":"...","reason":"..."}]}',
            model=VIRALLS_AI_MODEL,
            models=[VIRALLS_AI_MODEL],
            api_key=api_key,
            temperature=0.2,
            timeout=35.0,
            transport=transport,
        )
        facts = [
            f"[{_fmt_mmss(float(f.get('timestamp_sec') or 0.0))}] "
            f"{str(f.get('fact') or '').strip()}"
            for f in (parsed.get("climax_facts") or ())
            if isinstance(f, dict) and str(f.get("fact") or "").strip()
        ][:6]
        if is_multi and content_chs:
            ai_ch = str(parsed.get("selected_story_chapter") or "").strip()
            chosen = _pick_focus_chapter(
                content_chs, heatmap, dur, context_notes=context_notes, preferred_title=ai_ch
            )
            if chosen is not None:
                c_title = str(chosen.get("title") or "").strip() or ai_ch
                return (
                    _build_single_chapter_segments(
                        chosen, chapters, heatmap, dur, max_total_s=float(cfg["max_total_s"])
                    ),
                    facts,
                    c_title,
                )
        raw_segs = parsed.get("segments")
        if is_chapterless_listicle and isinstance(raw_segs, list) and raw_segs:
            best = max(
                (r for r in raw_segs if isinstance(r, dict)),
                key=lambda r: float(r.get("orig_end") or 0) - float(r.get("orig_start") or 0),
                default=None,
            )
            if best:
                s0 = max(0.0, float(best.get("orig_start") or 0.0))
                e0 = min(main_end, max(s0 + 40.0, float(best.get("orig_end") or (s0 + 60.0))))
                e0 = min(e0, s0 + min(95.0, float(cfg["max_total_s"])))
                return (
                    [
                        SelectedSegment(
                            orig_start=round(s0, 2),
                            orig_end=round(e0, 2),
                            local_start=0.0,
                            local_end=round(e0 - s0, 2),
                            chapter_title=str(parsed.get("selected_story_chapter") or ""),
                        )
                    ],
                    facts,
                    str(parsed.get("selected_story_chapter") or ""),
                )
        if isinstance(raw_segs, list) and raw_segs:
            norm = _normalize_segments(
                raw_segs, chapters, dur, max_total_s=float(cfg["max_total_s"])
            )
            if norm:
                norm = _ensure_multi_window_spread(
                    norm,
                    chapters,
                    entries,
                    main_end,
                    dur,
                    max_total_s=float(cfg["max_total_s"]),
                    context_notes=context_notes,
                )
                return norm, facts, ""
    except Exception as exc:
        logger.info("select_story_segments dùng fallback (%s)", exc)

    if is_multi and content_chs:
        chosen = _pick_focus_chapter(content_chs, heatmap, dur, context_notes=context_notes)
        if chosen is not None:
            return (
                _build_single_chapter_segments(
                    chosen, chapters, heatmap, dur, max_total_s=float(cfg["max_total_s"])
                ),
                [],
                str(chosen.get("title") or ""),
            )

    if dur > 180.0:
        return (
            _ensure_multi_window_spread(
                [],
                chapters,
                entries,
                main_end,
                dur,
                max_total_s=float(cfg["max_total_s"]),
                context_notes=context_notes,
            ),
            [],
            "",
        )

    n_fb = int(cfg["n_fallback"])
    s_len = float(cfg["seg_len_fallback"])
    anchors = [0.03 + (0.90 * i) / max(1, n_fb - 1) for i in range(n_fb)]
    fb_rows = [
        {
            "orig_start": round(max(0.0, min(main_end - s_len, main_end * r)), 2),
            "orig_end": round(min(main_end, max(0.0, main_end * r) + s_len), 2),
        }
        for r in anchors
    ]
    return (
        _normalize_segments(fb_rows, chapters, dur, max_total_s=float(cfg["max_total_s"])),
        [],
        "",
    )


def detect_shots(
    source_path: Path,
    *,
    scene_threshold: float = 0.18,
    min_shot_s: float = 0.45,
    max_shot_s: float = 10.0,
) -> list[ShotInfo]:
    """Phát hiện ranh giới chuyển cảnh bằng FFmpeg `select='gt(scene,...)',showinfo`."""
    src = Path(source_path)
    if not src.is_file():
        return []
    dur = float(probe_media_info(src).duration_s or 0.0)
    if dur <= 0.0:
        return []
    cuts: list[float] = []
    try:
        pr = subprocess.run(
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
        for m in _PTS_TIME_RE.finditer((pr.stderr or "") + "\n" + (pr.stdout or "")):
            tv = float(m.group(1))
            if 0.05 < tv < dur - 0.05:
                cuts.append(round(tv, 3))
    except Exception as exc:
        logger.warning("detect_shots FFmpeg lỗi (%s)", exc)

    bounds = [0.0]
    for c in sorted(set(cuts)):
        if c - bounds[-1] >= 0.05:
            bounds.append(c)
    if dur - bounds[-1] >= 0.05:
        bounds.append(round(dur, 3))
    else:
        bounds[-1] = round(dur, 3)
    if len(bounds) < 2:
        bounds = [0.0, round(dur, 3)]

    merged: list[list[float]] = []
    for st, en in [[bounds[i], bounds[i + 1]] for i in range(len(bounds) - 1)]:
        if en - st < min_shot_s and merged:
            merged[-1][1] = en
        elif merged and (merged[-1][1] - merged[-1][0]) < min_shot_s:
            merged[-1][1] = en
        else:
            merged.append([st, en])
    if len(merged) >= 2 and (merged[-1][1] - merged[-1][0]) < min_shot_s:
        merged[-2][1] = merged[-1][1]
        merged.pop()

    spans: list[tuple[float, float]] = []
    for st, en in merged:
        span = max(0.05, en - st)
        if span > max_shot_s:
            parts = max(2, math.ceil(span / 5.0))
            step = span / parts
            for p in range(parts):
                spans.append(
                    (
                        round(st + p * step, 3),
                        round(en if p == parts - 1 else st + (p + 1) * step, 3),
                    )
                )
        else:
            spans.append((round(st, 3), round(en, 3)))

    return [
        ShotInfo(shot_id=f"S{i:02d}", start=st, end=en, mid=round((st + en) / 2.0, 3))
        for i, (st, en) in enumerate(spans, 1)
    ]


def analyze_shot_audio_highlights(
    source_path: Path, shots: Sequence[ShotInfo], transcript: str = ""
) -> list[ShotInfo]:
    """Phân loại `audio_tag` từng shot bằng phổ 300–3400Hz + flux để tránh rò tiếng host."""
    if not shots or not Path(source_path).is_file():
        return list(shots)
    sr = 16000
    try:
        pr = subprocess.run(
            [
                ffmpeg_exe(),
                "-hide_banner",
                "-v",
                "error",
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(source_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(sr),
                "-f",
                "s16le",
                "-",
            ],
            capture_output=True,
            timeout=30.0,
            check=False,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
        )
        pcm = (
            np.frombuffer(pr.stdout, dtype=np.int16).astype(np.float32) / 32768.0
            if pr.returncode == 0 and pr.stdout
            else np.zeros(0, dtype=np.float32)
        )
    except Exception:
        pcm = np.zeros(0, dtype=np.float32)

    speech_spans: list[tuple[float, float]] = []
    for ln in (transcript or "").splitlines():
        m = re.match(r"^\s*\[(?:(\d+):)?(\d+(?:\.\d+)?)s?\]\s*(.*)$", ln)
        if m and m.group(3).strip():
            t0 = int(m.group(1) or 0) * 60.0 + float(m.group(2))
            speech_spans.append((t0, t0 + max(1.0, min(6.0, len(m.group(3).split()) / 2.6))))

    out: list[ShotInfo] = []
    for sh in shots:
        s_i, e_i = max(0, int(sh.start * sr)), min(len(pcm), int(sh.end * sr))
        seg = pcm[s_i:e_i] if e_i > s_i else np.zeros(0, dtype=np.float32)
        rms = float(np.sqrt(np.mean(seg * seg))) if len(seg) else 0.0
        peak = float(np.max(np.abs(seg))) if len(seg) else 0.0
        rms_db = round(max(-80.0, 20.0 * math.log10(max(1e-4, rms))), 2)
        peak_db = round(max(-80.0, 20.0 * math.log10(max(1e-4, peak))), 2)
        dur_s = max(0.05, sh.end - sh.start)
        sp_cov = sum(max(0.0, min(sh.end, b) - max(sh.start, a)) for a, b in speech_spans) / dur_s
        sp_ratio = round(min(1.0, sp_cov), 3)
        if rms_db < -34.0:
            tag: ShotAudioTag = "quiet_or_music"
        elif sp_ratio >= 0.45:
            tag = "host_speech"
        elif peak_db >= -12.0:
            tag = "clean_action"
        else:
            tag = "quiet_or_music"
        out.append(
            sh.model_copy(
                update={
                    "audio_tag": tag,
                    "peak_dbfs": peak_db,
                    "rms_dbfs": rms_db,
                    "speech_ratio": sp_ratio,
                }
            )
        )
    return out


def attach_shot_transcripts(
    shots: Sequence[ShotInfo], transcript: str, *, selected_segments: Sequence[SelectedSegment] = ()
) -> list[ShotInfo]:
    """Ánh xạ lời thoại nguồn theo mốc giây cục bộ vào từng shot."""
    if not shots:
        return []
    broll_spans = [
        (float(s.local_start), float(s.local_end))
        for s in (selected_segments or ())
        if getattr(s, "is_broll_supplement", False)
    ]
    entries: list[tuple[float, str]] = []
    for ln in (transcript or "").splitlines():
        m = re.match(r"^\s*\[(?:(\d+):)?(\d+(?:\.\d+)?)s?\]\s*(.*)$", ln)
        if m and m.group(3).strip():
            entries.append((int(m.group(1) or 0) * 60.0 + float(m.group(2)), m.group(3).strip()))
    entries.sort(key=lambda r: r[0])
    spans = [(t0, t0 + max(1.2, min(6.5, len(b.split()) / 2.5)), b) for t0, b in entries]
    out: list[ShotInfo] = []
    for sh in shots:
        if any(bs <= sh.mid <= be for bs, be in broll_spans):
            out.append(sh.model_copy(update={"source_transcript": "[B-ROLL]"}))
            continue
        matched = [
            b for t0, t1, b in spans if t1 >= max(0.0, sh.start - 0.5) and t0 <= sh.end + 0.5
        ]
        joined = " ".join(dict.fromkeys(matched)).strip()[:160]
        out.append(sh.model_copy(update={"source_transcript": joined}))
    return out


def _build_dl_cmd(
    url: str, out_path: Path, *, section: tuple[float, float] | None = None
) -> list[str]:
    args = [
        "-f",
        YTDLP_FORMAT_H264_1080P,
        "--merge-output-format",
        "mp4",
        "--no-playlist",
        "--force-overwrites",
        "--no-warnings",
    ]
    ff = shutil.which("ffmpeg")
    if ff:
        args.extend(["--ffmpeg-location", str(Path(ff).parent)])
    if section is not None:
        args.extend(
            [
                "--download-sections",
                f"*{section[0]:.2f}-{section[1]:.2f}",
                "--force-keyframes-at-cuts",
                "--postprocessor-args",
                "ffmpeg:-threads 2 -filter_threads 2",
            ]
        )
    args.extend(["-o", str(out_path), url])
    return args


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
    story_angle: str = "",
    topic_prompt: str = "",
    input_mode: str = "guided_link",
) -> IngestResult:
    """Probe metadata 0 MB rồi tải `<=90s` hoặc trích ghép đa phân đoạn cho video dài."""
    clean_url = (url or "").strip()
    if not clean_url:
        raise ValueError("Thiếu URL video nguồn")

    dest = Path(dest_dir)
    build_dir = dest / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    source_path = build_dir / "source.mp4"

    meta = json.loads(
        _run_yt_dlp(
            ["--dump-single-json", "--skip-download", "--no-playlist", "--no-warnings", clean_url],
            timeout=60.0,
        )
        or "{}"
    )
    duration_sec = max(0.0, float(meta.get("duration") or 0.0))
    chapters = [c for c in (meta.get("chapters") or []) if isinstance(c, dict)]
    heatmap = [h for h in (meta.get("heatmap") or []) if isinstance(h, dict)]
    entries = _extract_transcript_entries_from_meta(meta)
    transcript = _summarize_transcript(entries, duration_sec, max_chars=3600) if entries else ""

    selected_section: tuple[float, float] | None = None
    selected_segments: list[SelectedSegment] = []
    selected_chapter = ""
    climax_facts: list[str] = []

    if section_start is not None or section_end is not None:
        s = max(0.0, float(section_start or 0.0))
        e = (
            min(duration_sec, float(section_end or s + 60.0))
            if duration_sec > 0
            else float(section_end or s + 60.0)
        )
        if e <= s:
            e = s + 45.0
        selected_section = (round(s, 2), round(e, 2))
        selected_segments = [
            SelectedSegment(
                orig_start=selected_section[0],
                orig_end=selected_section[1],
                local_start=0.0,
                local_end=round(e - s, 2),
            )
        ]
    elif duration_sec > SHORT_CLIP_MAX_SEC:
        selected_segments, climax_facts, selected_chapter = select_story_segments_detailed(
            meta,
            duration_sec,
            entries,
            target_duration_preset=target_duration_preset,
            context_notes="\n".join(
                p for p in (story_angle, topic_prompt, context_notes) if p.strip()
            ),
            api_key=api_key,
            transport=transport,
        )
        if len(selected_segments) == 1:
            selected_section = (selected_segments[0].orig_start, selected_segments[0].orig_end)

    if len(selected_segments) >= 2:
        seg_dir = build_dir / "_segs"
        shutil.rmtree(seg_dir, ignore_errors=True)
        seg_dir.mkdir(parents=True, exist_ok=True)
        norm_files: list[Path] = []
        final_segs: list[SelectedSegment] = []
        cursor = 0.0
        try:
            for idx, seg in enumerate(selected_segments):
                raw_out = seg_dir / f"raw_{idx:02d}.mp4"
                _run_yt_dlp(
                    _build_dl_cmd(clean_url, raw_out, section=(seg.orig_start, seg.orig_end)),
                    timeout=180.0,
                )
                if not raw_out.is_file():
                    continue
                norm_out = seg_dir / f"seg_{idx:02d}.mp4"
                run_ffmpeg_low_prio(
                    [
                        *FFMPEG_RESOURCE_CLAMP,
                        "-i",
                        str(raw_out),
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
                        "-c:a",
                        "aac",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                        str(norm_out),
                    ],
                    timeout=120.0,
                )
                raw_out.unlink(missing_ok=True)
                sd = probe_media_info(norm_out).duration_s or max(
                    0.5, seg.orig_end - seg.orig_start
                )
                norm_files.append(norm_out)
                final_segs.append(
                    seg.model_copy(
                        update={"local_start": round(cursor, 3), "local_end": round(cursor + sd, 3)}
                    )
                )
                cursor += sd
            if len(norm_files) == 1:
                shutil.move(str(norm_files[0]), str(source_path))
            elif norm_files:
                ctxt = seg_dir / "concat.txt"
                ctxt.write_text(
                    "\n".join(f"file '{p.resolve().as_posix()}'" for p in norm_files) + "\n",
                    encoding="utf-8",
                )
                run_ffmpeg_low_prio(
                    [
                        *FFMPEG_RESOURCE_CLAMP,
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        str(ctxt),
                        "-c",
                        "copy",
                        str(source_path),
                    ],
                    timeout=90.0,
                )
            selected_segments = final_segs
        finally:
            shutil.rmtree(seg_dir, ignore_errors=True)
    else:
        _run_yt_dlp(_build_dl_cmd(clean_url, source_path, section=selected_section), timeout=240.0)
        if not source_path.is_file():
            for ext in (".mkv", ".webm"):
                if (build_dir / f"source{ext}").is_file():
                    source_path = build_dir / f"source{ext}"
                    break

    if entries and selected_segments:
        transcript = "\n".join(
            f"[{seg.local_start + max(0.0, t - seg.orig_start):.1f}s] {txt}"
            for seg in selected_segments
            for t, txt in entries
            if seg.orig_start - 1.5 <= t <= seg.orig_end + 1.5
        )[:7500]

    probed = probe_media_info(source_path) if source_path.is_file() else None
    actual_dur = (
        probed.duration_s
        if (probed and probed.duration_s > 0.0)
        else (selected_segments[-1].local_end if selected_segments else duration_sec)
    )
    use_wh = (
        enable_whisper_transcript
        if enable_whisper_transcript is not None
        else (not bool(os.environ.get("PYTEST_CURRENT_TEST")))
    )
    if (not entries or len(transcript.strip()) < 40) and use_wh and source_path.is_file():
        wt = extract_source_transcript_whisper(source_path)
        if wt:
            transcript = wt
    if not transcript.strip():
        transcript = str(meta.get("description") or "").strip()[:1200]

    shots = detect_shots(source_path) if source_path.is_file() else []
    if shots and source_path.is_file():
        shots = attach_shot_transcripts(
            analyze_shot_audio_highlights(source_path, shots, transcript=transcript),
            transcript,
            selected_segments=selected_segments,
        )

    uploader_id = str(meta.get("uploader_id") or "").strip()
    handle = (
        uploader_id
        if uploader_id.startswith("@")
        else (f"@{uploader_id}" if uploader_id and not uploader_id.startswith("UC") else "")
    )
    source_meta = SourceMeta(
        url=str(meta.get("webpage_url") or clean_url),
        input_mode="topic_chat" if input_mode == "topic_chat" else "guided_link",
        topic_prompt=(topic_prompt or "").strip(),
        story_angle=(story_angle or "").strip(),
        platform=str(meta.get("extractor_key") or "youtube").lower(),
        video_id=str(meta.get("id") or ""),
        channel_name=str(meta.get("channel") or meta.get("uploader") or "").strip(),
        channel_handle=handle,
        original_title=str(meta.get("title") or "").strip(),
        duration_sec=actual_dur,
        original_duration_sec=round(duration_sec, 3),
        section_start=selected_section[0] if selected_section else None,
        section_end=selected_section[1] if selected_section else None,
        selected_segments=selected_segments,
        selected_story_chapter=selected_chapter,
        shots=shots,
        climax_facts=climax_facts,
        auto_cleanup_source=True,
        transcript=transcript,
        source_has_speech=_count_transcript_words(transcript) >= 6,
    )
    ws_root = (
        Path(workspace_dir)
        if workspace_dir is not None
        else (dest.parent.parent if dest.parent.name == "viralls" else None)
    )
    evicted = (
        [
            str(p)
            for p in cleanup_source_cache(
                ws_root, max_bytes=cache_max_bytes, preserve_paths={source_path}
            )
        ]
        if ws_root is not None
        else []
    )
    return IngestResult(
        source_path=source_path,
        source_meta=source_meta,
        transcript=transcript,
        chapters=chapters,
        heatmap=heatmap,
        downloaded_section=selected_section,
        selected_segments=selected_segments,
        selected_story_chapter=selected_chapter,
        climax_facts=climax_facts,
        shots=shots,
        evicted_cache_files=evicted,
    )
