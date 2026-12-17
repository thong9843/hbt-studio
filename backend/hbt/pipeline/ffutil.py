"""Re-export shim (Wave 0): toàn bộ logic đã chuyển sang `hbt.shared.ffmpeg_utils`."""

from __future__ import annotations

import shutil as shutil

from hbt.shared import cancel
from hbt.shared.ffmpeg_utils import (
    INSTALL_HINT,
    LUFS_RE,
    FFmpegError,
    FFmpegNotFound,
    _exe,
    _tail,
    ffmpeg_exe,
    measure_lufs,
    media_duration,
    probe,
    run_ffmpeg,
)

__all__ = [
    "FFmpegError",
    "FFmpegNotFound",
    "INSTALL_HINT",
    "LUFS_RE",
    "_exe",
    "_tail",
    "cancel",
    "ffmpeg_exe",
    "measure_lufs",
    "media_duration",
    "probe",
    "run_ffmpeg",
    "shutil",
]
