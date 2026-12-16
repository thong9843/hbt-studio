"""Thư viện Media dùng chung (`library/memes/`, `library/stickers/`, `library/reference_images/`).

Thống nhất 1 schema `index.json` duy nhất (`duration_sec`, `thumb`, `tags`, `topic`, `kind`, ...)
nhưng vẫn đọc tương thích ngược (`duration`, `poster_url`, `{"memes": [...]}`, `{tag: [...]}`),
và cắt đứt hoàn toàn phụ thuộc vòng tròn giữa `postv/` và `chatting/`.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.shared.fs_utils import atomic_write_json

logger = logging.getLogger(__name__)

MediaKind = Literal["meme", "sticker", "reference_image"]

SUPPORTED_IMAGE_EXTS: frozenset[str] = frozenset({".png", ".webp", ".gif", ".jpg", ".jpeg"})
SUPPORTED_VIDEO_EXTS: frozenset[str] = frozenset({".mp4", ".mov", ".webm"})
SUPPORTED_SFX_EXTS: tuple[str, ...] = (".mp3", ".wav", ".ogg", ".m4a")


class MediaIndexEntry(BaseModel):
    """Schema `index.json` thống nhất cho meme, sticker và ảnh Wikimedia."""

    id: str
    file: str = ""
    title: str = ""
    kind: MediaKind = "meme"
    source: str = ""
    thumb: str = ""
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    tags: list[str] = Field(default_factory=list)
    topic: str = ""
    emojis: list[str] = Field(default_factory=list)
    start_time: float = 0.0
    credit: str = ""
    url: str = ""
    video_url: str = ""
    license: str = ""
    downloaded: bool = False


def normalize_media_index_entry(
    raw: dict[str, Any],
    *,
    kind: MediaKind = "meme",
) -> dict[str, Any]:
    """Chuẩn hóa 1 bản ghi `index.json` cũ/mới về schema (`duration_sec`, `thumb`, ...)."""
    item = dict(raw)
    fname = str(item.get("file") or "").strip()
    eid = str(item.get("id") or "").strip()
    if not eid and fname:
        eid = Path(fname).stem
    title = str(item.get("title") or "").strip()
    if not title:
        title = Path(fname).stem.replace("-", " ").replace("_", " ").strip() or eid or "media"

    raw_dur = item.get("duration_sec")
    if raw_dur is None:
        raw_dur = item.get("duration")
    try:
        dur_sec = max(0.0, float(raw_dur or 0.0))
    except (TypeError, ValueError):
        dur_sec = 0.0

    thumb = str(item.get("thumb") or item.get("poster_url") or "").strip()
    tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
    emojis = [str(e) for e in (item.get("emojis") or []) if str(e)]
    eff_kind: str = str(item.get("kind") or kind).strip()
    if eff_kind not in ("meme", "sticker", "reference_image"):
        eff_kind = kind

    model = MediaIndexEntry(
        id=eid or title,
        file=fname,
        title=title,
        kind=eff_kind,  # type: ignore[arg-type]
        source=str(item.get("source") or "").strip(),
        thumb=thumb,
        duration_sec=round(dur_sec, 3),
        width=int(item.get("width") or 0),
        height=int(item.get("height") or 0),
        tags=tags,
        topic=str(item.get("topic") or "").strip(),
        emojis=emojis,
        start_time=float(item.get("start_time") or 0.0),
        credit=str(item.get("credit") or "").strip(),
        url=str(item.get("url") or "").strip(),
        video_url=str(item.get("video_url") or "").strip(),
        license=str(item.get("license") or "").strip(),
        downloaded=bool(item.get("downloaded", bool(fname))),
    )
    return model.model_dump()


def load_media_index(directory: Path, *, kind: MediaKind = "meme") -> list[dict[str, Any]]:
    """Đọc `directory/index.json` ở mọi định dạng cũ/mới và chuẩn hóa về list dict thống nhất."""
    idx_path = Path(directory) / "index.json"
    if not idx_path.is_file():
        return []
    try:
        raw = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    raw_items: list[dict[str, Any]] = []
    if isinstance(raw, dict) and isinstance(raw.get("memes"), list):
        raw_items = [x for x in raw["memes"] if isinstance(x, dict)]
    elif isinstance(raw, list):
        raw_items = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        # Legacy tag -> [filenames] mapping
        for tag, files in raw.items():
            if not isinstance(files, list):
                continue
            for f in files:
                if isinstance(f, dict):
                    merged = dict(f)
                    merged.setdefault("tags", [str(tag)])
                    raw_items.append(merged)
                elif f:
                    raw_items.append(
                        {
                            "file": str(f),
                            "tags": [str(tag)],
                            "duration_sec": 3.5,
                        }
                    )

    return [normalize_media_index_entry(item, kind=kind) for item in raw_items]


def save_media_index(
    directory: Path,
    items: list[dict[str, Any]],
    *,
    kind: MediaKind = "meme",
) -> Path:
    """Chuẩn hóa và ghi nguyên tử danh sách media về `directory/index.json`."""
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    normalized = [
        normalize_media_index_entry(it, kind=kind) for it in items if isinstance(it, dict)
    ]
    idx_path = target_dir / "index.json"
    atomic_write_json(idx_path, normalized)
    return idx_path


def resolve_memes_dir(library_dir: str | Path) -> Path:
    """Trả về đường dẫn tuyệt đối thư mục meme cục bộ (`library/memes/` hoặc `library/meme/`)."""
    base = Path(library_dir).resolve()
    primary = base / "memes"
    alt = base / "meme"
    if primary.is_dir():
        has_videos = any(
            p.is_file() and p.suffix.lower() in SUPPORTED_VIDEO_EXTS for p in primary.iterdir()
        )
        if has_videos or not alt.is_dir():
            return primary
    if alt.is_dir():
        return alt
    return primary


def resolve_meme_or_sticker_path(library_dir: Path, meme_id: str | None) -> Path | None:
    """Phân giải `meme_id` trên cả `library/memes/` và `library/stickers/`."""
    mid = (meme_id or "").strip()
    if not mid:
        return None
    dirs = [
        (resolve_memes_dir(library_dir), "meme"),
        (Path(library_dir) / "stickers", "sticker"),
    ]
    all_exts = SUPPORTED_IMAGE_EXTS | SUPPORTED_VIDEO_EXTS

    for base, kind in dirs:
        if not base.is_dir():
            continue
        direct = base / mid
        if direct.is_file() and direct.suffix.lower() in all_exts:
            return direct
        for item in load_media_index(base, kind=kind):  # type: ignore[arg-type]
            if str(item.get("id") or "") == mid or str(item.get("file") or "") == mid:
                fname = str(item.get("file") or "")
                if fname and (base / fname).is_file():
                    return base / fname
        for ext in all_exts:
            cand = base / f"{mid}{ext}"
            if cand.is_file():
                return cand
    return None


def resolve_sfx_path(library_dir: Path, sfx_id: str | None) -> Path | None:
    """Phân giải `sfx_id` trong `library/sfx/` (theo `index.json` hoặc tên file)."""
    sid = (sfx_id or "").strip()
    if not sid:
        return None
    sfx_dir = Path(library_dir) / "sfx"
    if not sfx_dir.is_dir():
        return None
    direct = sfx_dir / sid
    if direct.is_file():
        return direct
    idx_path = sfx_dir / "index.json"
    if idx_path.is_file():
        try:
            raw = json.loads(idx_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("id") or "") == sid or str(item.get("file") or "") == sid:
                        fname = str(item.get("file") or "")
                        if fname and (sfx_dir / fname).is_file():
                            return sfx_dir / fname
        except Exception:
            pass
    for ext in SUPPORTED_SFX_EXTS:
        cand = sfx_dir / f"{sid}{ext}"
        if cand.is_file():
            return cand
    return None


def load_memes_metadata(library_dir: Path) -> list[dict[str, Any]]:
    """Đọc danh sách meme chuẩn hóa (giữ khóa `duration` tương thích ngược cho caller cũ)."""
    memes_dir = resolve_memes_dir(library_dir)
    entries = load_media_index(memes_dir, kind="meme")
    known_files = {str(item.get("file") or "") for item in entries}
    if memes_dir.is_dir():
        for path in sorted(memes_dir.iterdir(), key=lambda p: p.name.lower()):
            if path.is_file() and path.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                if path.name not in known_files:
                    entries.append(
                        normalize_media_index_entry(
                            {
                                "id": path.stem,
                                "file": path.name,
                                "tags": ["ok"],
                                "duration_sec": 3.5,
                            },
                            kind="meme",
                        )
                    )
                    known_files.add(path.name)
    for item in entries:
        dur = float(item.get("duration_sec") or 0.0) or 3.5
        item["duration_sec"] = dur
        item["duration"] = dur
    return entries


def get_meme_metadata(library_dir: Path, meme_file_or_name: Path | str) -> dict[str, Any]:
    """Lấy thông tin metadata cao trào của 1 clip meme."""
    name = (
        meme_file_or_name.name
        if isinstance(meme_file_or_name, Path)
        else Path(meme_file_or_name).name
    )
    for m in load_memes_metadata(library_dir):
        if m.get("file") == name:
            return m
    return {
        "file": name,
        "tags": [],
        "emojis": [],
        "start_time": 0.0,
        "duration_sec": 3.5,
        "duration": 3.5,
    }


def extract_meme_audio(
    meme_file: Path,
    out_wav: Path,
    start_time: float = 0.0,
    max_duration: float = 3.5,
) -> bool:
    """Trích xuất âm thanh gốc từ clip meme tại mốc cao trào (FFmpeg clamped + low-prio)."""
    if not meme_file.is_file():
        return False
    if meme_file.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
        return False

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[str | Path] = [*FFMPEG_RESOURCE_CLAMP]
    if start_time > 0:
        cmd.extend(["-ss", f"{start_time:.2f}"])
    cmd.extend(
        [
            "-i",
            str(meme_file),
            "-t",
            str(max_duration),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "24000",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ]
    )
    try:
        run_ffmpeg_low_prio(cmd, timeout=30.0)
        return out_wav.is_file() and out_wav.stat().st_size > 1000
    except Exception as e:
        logger.warning("Không trích được audio từ meme %s: %s", meme_file, e)
        return False


__all__ = [
    "MediaIndexEntry",
    "MediaKind",
    "SUPPORTED_IMAGE_EXTS",
    "SUPPORTED_SFX_EXTS",
    "SUPPORTED_VIDEO_EXTS",
    "extract_meme_audio",
    "get_meme_metadata",
    "load_media_index",
    "load_memes_metadata",
    "normalize_media_index_entry",
    "resolve_meme_or_sticker_path",
    "resolve_memes_dir",
    "resolve_sfx_path",
    "save_media_index",
]
