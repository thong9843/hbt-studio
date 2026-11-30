"""Helper bóc tách và tải media video/GIF/ảnh dùng chung cho Threads và Reddit."""

from __future__ import annotations

import html
import io
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from PIL import Image

log = logging.getLogger(__name__)

VIDEO_MEDIA_EXTS = frozenset({".mp4", ".mov", ".webm", ".m4v"})
ANIM_MEDIA_EXTS = frozenset({".gif"})
DYNAMIC_MEDIA_EXTS = VIDEO_MEDIA_EXTS | ANIM_MEDIA_EXTS
DEFAULT_MEDIA_TIMEOUT = 10.0
MAX_MEDIA_BYTES = 25 * 1024 * 1024

_BASE_URL_RE = re.compile(r"<BaseURL[^>]*>([^<]+)</BaseURL>", re.IGNORECASE)
_IMAGE_EXT_FMT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}


def is_avatar_url(url: str) -> bool:
    """Kiểm tra URL có phải ảnh đại diện hoặc icon giao diện không."""
    low = url.lower()
    return (
        "profile" in low
        or "t51.2885-19" in low
        or "s150x150" in low
        or "150x150" in low
        or "static.cdninstagram.com" in low
        or "/rsrc.php/" in low
    )


def media_dedup_key(url: str) -> str:
    """Khoá khử trùng lặp theo tên file CDN (giữ nguyên URL nếu đường dẫn không có đuôi)."""
    try:
        name = Path(urlparse(url).path.rstrip("/")).name.lower()
        return name if "." in name else url
    except Exception:
        return url


def is_dynamic_media_path(path: Path | str | None) -> bool:
    """Trả True nếu đường dẫn là video (.mp4/.mov/.webm/.m4v), GIF hoặc WebP động."""
    if not path:
        return False
    p = Path(path)
    ext = p.suffix.lower()
    if ext in DYNAMIC_MEDIA_EXTS:
        return True
    if ext == ".webp" and p.is_file():
        try:
            with Image.open(p) as im:
                return (
                    bool(getattr(im, "is_animated", False)) and int(getattr(im, "n_frames", 1)) > 1
                )
        except Exception:
            return False
    return False


def _clean_http_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    clean = html.unescape(url.replace("\\/", "/")).strip()
    if not clean.startswith(("http://", "https://")) or clean.startswith("blob:"):
        return None
    if is_avatar_url(clean):
        return None
    return clean


def _best_image_url(image_versions2: Any) -> str | None:
    if not isinstance(image_versions2, dict):
        return None
    cands = image_versions2.get("candidates")
    if not isinstance(cands, list) or not cands:
        return None
    best_url: str | None = None
    best_area = -1
    for item in cands:
        if not isinstance(item, dict):
            continue
        clean = _clean_http_url(item.get("url"))
        if not clean:
            continue
        w = int(item.get("width") or 0)
        h = int(item.get("height") or 0)
        area = w * h
        if area > best_area or best_url is None:
            best_area = area
            best_url = clean
    return best_url


def extract_best_video_url(video_versions: Any) -> str | None:
    """Chọn URL video tốt nhất từ `video_versions` (ưu tiên .mp4, <= 1920px)."""
    if not isinstance(video_versions, list) or not video_versions:
        return None
    preferred: tuple[int, str] | None = None
    fallback: tuple[int, str] | None = None
    for item in video_versions:
        if not isinstance(item, dict):
            continue
        clean = _clean_http_url(item.get("url"))
        if not clean:
            continue
        w = int(item.get("width") or 0)
        h = int(item.get("height") or 0)
        path_low = urlparse(clean).path.lower()
        is_mp4 = 1 if path_low.endswith(".mp4") else 0
        score = is_mp4 * 10_000_000 + w * h
        if max(w, h) <= 1920 and (preferred is None or score > preferred[0]):
            preferred = (score, clean)
        if fallback is None or score > fallback[0]:
            fallback = (score, clean)
    if preferred is not None:
        return preferred[1]
    return fallback[1] if fallback is not None else None


def extract_dash_video_url(manifest: Any) -> str | None:
    """Bóc URL `.mp4` đầu tiên từ chuỗi DASH manifest (`<BaseURL>...</BaseURL>`)."""
    if not isinstance(manifest, str) or "<BaseURL" not in manifest:
        return None
    for raw in _BASE_URL_RE.findall(manifest):
        clean = _clean_http_url(raw)
        if clean and ".mp4" in urlparse(clean).path.lower():
            return clean
    return None


def _append_unique(urls: list[str], seen_keys: set[str], raw: Any) -> None:
    clean = _clean_http_url(raw)
    if not clean or clean in urls:
        return
    key = media_dedup_key(clean)
    if key in seen_keys:
        return
    seen_keys.add(key)
    urls.append(clean)


def extract_threads_node_media(node: dict[str, Any]) -> list[str]:
    """Trích xuất video (.mp4), GIF và ảnh trên 1 node Threads (ưu tiên video/GIF trước)."""
    urls: list[str] = []
    seen_keys: set[str] = set()

    carousel = node.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        for item in carousel:
            if not isinstance(item, dict):
                continue
            _append_unique(urls, seen_keys, extract_best_video_url(item.get("video_versions")))
            _append_unique(urls, seen_keys, extract_dash_video_url(item.get("video_dash_manifest")))
            _append_unique(urls, seen_keys, item.get("gif_url"))
            _append_unique(urls, seen_keys, _best_image_url(item.get("image_versions2")))
            _append_unique(urls, seen_keys, item.get("display_url"))

    _append_unique(urls, seen_keys, extract_best_video_url(node.get("video_versions")))
    _append_unique(urls, seen_keys, extract_dash_video_url(node.get("video_dash_manifest")))
    _append_unique(urls, seen_keys, node.get("gif_url"))
    if "image_versions2" in node:
        _append_unique(urls, seen_keys, _best_image_url(node.get("image_versions2")))
    _append_unique(urls, seen_keys, node.get("display_url"))
    return urls


def extract_reddit_media_urls(post_data: dict[str, Any]) -> list[str]:
    """Bóc tách video (`reddit_video.fallback_url`), GIF/MP4 (`media_metadata`) và ảnh Reddit."""
    if not isinstance(post_data, dict):
        return []
    urls: list[str] = []
    seen_keys: set[str] = set()

    containers = [post_data]
    cross = post_data.get("crosspost_parent_list")
    if isinstance(cross, list):
        containers.extend(item for item in cross if isinstance(item, dict))

    for obj in containers:
        for key in ("secure_media", "media"):
            block = obj.get(key)
            if isinstance(block, dict):
                rv = block.get("reddit_video")
                if isinstance(rv, dict):
                    _append_unique(urls, seen_keys, rv.get("fallback_url"))

        preview = obj.get("preview")
        if isinstance(preview, dict):
            rv_prev = preview.get("reddit_video_preview")
            if isinstance(rv_prev, dict):
                _append_unique(urls, seen_keys, rv_prev.get("fallback_url"))

        meta = obj.get("media_metadata")
        if isinstance(meta, dict):
            for item in meta.values():
                if not isinstance(item, dict):
                    continue
                src = item.get("s")
                if isinstance(src, dict):
                    _append_unique(
                        urls,
                        seen_keys,
                        src.get("mp4") or src.get("gif") or src.get("u"),
                    )

        override = obj.get("url_overridden_by_dest") or obj.get("url")
        if isinstance(override, str):
            path_low = urlparse(override).path.lower()
            if path_low.endswith(
                (".mp4", ".mov", ".webm", ".gif", ".jpg", ".jpeg", ".png", ".webp")
            ):
                _append_unique(urls, seen_keys, override)

        if isinstance(preview, dict):
            images = preview.get("images")
            if isinstance(images, list) and images and isinstance(images[0], dict):
                src = images[0].get("source")
                if isinstance(src, dict):
                    _append_unique(urls, seen_keys, src.get("url"))

    return urls


def merge_dom_video_urls(
    media_urls: Sequence[str], dom_video_urls: Sequence[str] | None
) -> list[str]:
    """Ưu tiên đưa URL video DOM (`<video>`/`<source>`) lên đầu nếu chưa có trong danh sách."""
    out: list[str] = []
    seen_keys: set[str] = set()
    for u in dom_video_urls or ():
        _append_unique(out, seen_keys, u)
    for u in media_urls:
        _append_unique(out, seen_keys, u)
    return out


def download_media_assets(
    urls: Sequence[str],
    media_dir: Path,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_MEDIA_TIMEOUT,
    max_items: int = 30,
    max_bytes: int = MAX_MEDIA_BYTES,
    prefix: str = "img",
) -> list[Path]:
    """Tải video/GIF/ảnh về `media_dir`; lỗi mạng hoặc link hết hạn tự bỏ qua an toàn."""
    if not urls:
        return []
    media_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
            for idx, url in enumerate(urls[:max_items], 1):
                clean_u = (url or "").strip()
                if not clean_u.startswith(("http://", "https://")):
                    continue
                try:
                    resp = client.get(clean_u)
                    if resp.status_code != 200 or not resp.content:
                        continue
                    if len(resp.content) > max_bytes:
                        log.debug(
                            "Bỏ qua media quá dung lượng (%d bytes): %s", len(resp.content), clean_u
                        )
                        continue
                    head_low = resp.content[:64].lstrip().lower()
                    if head_low.startswith((b"<html", b"<!doctype")):
                        continue

                    ctype = (resp.headers.get("content-type") or "").lower()
                    path_lower = urlparse(clean_u).path.lower()
                    if "video/mp4" in ctype or path_lower.endswith(".mp4"):
                        ext = ".mp4"
                    elif "video/webm" in ctype or path_lower.endswith(".webm"):
                        ext = ".webm"
                    elif "video/quicktime" in ctype or path_lower.endswith(".mov"):
                        ext = ".mov"
                    elif "image/gif" in ctype or path_lower.endswith(".gif"):
                        ext = ".gif"
                    else:
                        with Image.open(io.BytesIO(resp.content)) as im:
                            im.verify()
                        with Image.open(io.BytesIO(resp.content)) as im2:
                            ext = _IMAGE_EXT_FMT.get((im2.format or "").upper(), ".jpg")
                    target = media_dir / f"{prefix}_{idx:02d}{ext}"
                    target.write_bytes(resp.content)
                    saved.append(target)
                except Exception as exc:
                    log.debug("Không tải được media (%s): %s", clean_u, exc)
                    continue
    except Exception as exc:
        log.warning("Lỗi tải media: %s", exc)
    return saved
