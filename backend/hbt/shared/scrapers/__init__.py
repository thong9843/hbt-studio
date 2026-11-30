"""Helper bóc tách media (video, GIF, ảnh) dùng chung cho các nguồn mạng xã hội."""

from hbt.shared.scrapers.media import (
    ANIM_MEDIA_EXTS,
    DEFAULT_MEDIA_TIMEOUT,
    DYNAMIC_MEDIA_EXTS,
    MAX_MEDIA_BYTES,
    VIDEO_MEDIA_EXTS,
    download_media_assets,
    extract_best_video_url,
    extract_dash_video_url,
    extract_reddit_media_urls,
    extract_threads_node_media,
    is_avatar_url,
    is_dynamic_media_path,
    media_dedup_key,
    merge_dom_video_urls,
)

__all__ = [
    "ANIM_MEDIA_EXTS",
    "DEFAULT_MEDIA_TIMEOUT",
    "DYNAMIC_MEDIA_EXTS",
    "MAX_MEDIA_BYTES",
    "VIDEO_MEDIA_EXTS",
    "download_media_assets",
    "extract_best_video_url",
    "extract_dash_video_url",
    "extract_reddit_media_urls",
    "extract_threads_node_media",
    "is_avatar_url",
    "is_dynamic_media_path",
    "media_dedup_key",
    "merge_dom_video_urls",
]
