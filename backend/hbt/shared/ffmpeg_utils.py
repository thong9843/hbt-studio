"""Tiện ích FFmpeg dùng chung: chạy lệnh, profiler cây tiến trình, trích frame & kẹp tài nguyên."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple

import numpy as np

from hbt.shared import cancel as _cancel

LUFS_RE = re.compile(r"I:\s+(-?inf|-?\d+(?:\.\d+)?)\s+LUFS")

INSTALL_HINT = (
    "Hãy cài FFmpeg 6 trở lên (winget install Gyan.FFmpeg), mở lại terminal để PATH nhận, "
    "rồi thử lại. Xem README.md."
)

FFMPEG_RESOURCE_CLAMP: tuple[str, ...] = (
    "-threads",
    "2",
    "-filter_threads",
    "2",
)

FFMPEG_ENCODE_CLAMP: tuple[str, ...] = (
    "-c:v",
    "libx264",
    "-preset",
    "veryfast",
    "-crf",
    "22",
    "-threads",
    "2",
    "-x264-params",
    "threads=2:lookahead_threads=1",
    "-max_muxing_queue_size",
    "512",
)

WINDOWS_LOW_PRIO_FLAGS: int = (
    getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000) if os.name == "nt" else 0
)


class FFmpegError(RuntimeError):
    """Lệnh FFmpeg/ffprobe lỗi; thông báo chứa phần cuối stderr."""


class FFmpegNotFound(FFmpegError):
    """Không có ffmpeg/ffprobe trên PATH."""


def _exe(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise FFmpegNotFound(f"Không tìm thấy {name} trên PATH. {INSTALL_HINT}")
    return path


def ffmpeg_exe() -> str:
    return _exe("ffmpeg")


def _tail(text: str, lines: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def run_ffmpeg(
    args: Sequence[str | Path],
    *,
    low_priority: bool = False,
    timeout: float | None = None,
) -> None:
    """Chạy `ffmpeg -y -v error <args>`; lỗi thì ném FFmpegError kèm stderr.

    Nếu lần dựng bị huỷ (`cancel.use_token`), tiến trình bị kill và ném RenderCancelled.
    """
    cmd = [_exe("ffmpeg"), "-hide_banner", "-v", "error", "-y", *map(str, args)]
    token = _cancel.current()
    if token is not None:
        token.check()
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL if low_priority else subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if low_priority:
        kwargs["creationflags"] = WINDOWS_LOW_PRIO_FLAGS
    proc = subprocess.Popen(cmd, **kwargs)
    if token is not None:
        token.track(proc)
    try:
        _, stderr = proc.communicate(timeout=timeout)
    finally:
        if token is not None:
            token.untrack(proc)
    if token is not None:
        token.check()
    if proc.returncode != 0:
        raise FFmpegError(f"ffmpeg lỗi (mã {proc.returncode}):\n{_tail(stderr or '')}")


def run_ffmpeg_low_prio(
    args: Sequence[str | Path],
    *,
    timeout: float | None = None,
) -> None:
    """Chạy `ffmpeg -y -v error` ở mức ưu tiên thấp (Windows) để không chiếm nghẹt CPU máy."""
    run_ffmpeg(args, low_priority=True, timeout=timeout)


def probe(path: str | Path) -> dict:
    """ffprobe -show_streams -show_format -> dict."""
    cmd = [
        _exe("ffprobe"),
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise FFmpegError(f"ffprobe lỗi với {path}:\n{_tail(result.stderr)}")
    return json.loads(result.stdout)


def media_duration(path: str | Path) -> float:
    return float(probe(path)["format"]["duration"])


def measure_lufs(path: str | Path) -> float:
    """Độ lớn tích hợp (EBU R128, LUFS) của cả file. Im lặng hoàn toàn -> -inf."""
    cmd = [
        _exe("ffmpeg"),
        "-hide_banner",
        "-nostats",
        "-i",
        str(path),
        "-af",
        "ebur128=peak=true",
        "-vn",
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise FFmpegError(f"Không đo được độ lớn của {path}:\n{_tail(result.stderr)}")
    found = LUFS_RE.findall(result.stderr)
    if not found:
        raise FFmpegError(f"ffmpeg không in kết quả ebur128 cho {path}")
    return float(found[-1])


class AsyncPipeWriter:
    """Đẩy raw RGB24 vào FFmpeg qua hàng đợi nhỏ (4 frame ≈ 25MB) để không nghẽn luồng Pillow."""

    def __init__(self, pipe: Any, max_buffered: int = 4) -> None:
        self._pipe = pipe
        self._q: queue.Queue[bytes | None] = queue.Queue(maxsize=max_buffered)
        self._err: BaseException | None = None
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="ffmpeg-pipe-writer", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            while True:
                chunk = self._q.get()
                if chunk is None:
                    break
                self._pipe.write(chunk)
        except BaseException as exc:  # noqa: BLE001
            self._err = exc

    def write(self, data: bytes) -> None:
        if self._err is not None:
            raise self._err
        self._q.put(data)

    def finish(self) -> None:
        if not self._closed:
            self._closed = True
            self._q.put(None)
        self._thread.join(timeout=10.0)
        if self._err is not None:
            raise self._err

    def abort(self) -> None:
        if not self._closed:
            self._closed = True
            while not self._q.empty():
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            try:
                self._q.put_nowait(None)
            except queue.Full:
                pass
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)


def extract_frame_rgb(
    src_path: Path,
    timestamp_s: float,
    *,
    width: int,
    height: int,
    scale_mode: Literal["crop", "pad", "raw"] = "crop",
    flags: str = "bilinear",
    pad_color: str = "0x0B0D12",
    timeout: float = 15.0,
) -> np.ndarray | None:
    """Trích 1 khung hình RGB24 `(height, width, 3)` từ `src_path` tại `timestamp_s` bằng FFmpeg."""
    w = max(2, int(width))
    h = max(2, int(height))
    cmd: list[str] = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-ss",
        f"{max(0.0, float(timestamp_s)):.3f}",
        "-i",
        str(src_path),
        "-frames:v",
        "1",
    ]
    if scale_mode == "crop":
        cmd.extend(
            [
                "-vf",
                (f"scale={w}:{h}:force_original_aspect_ratio=increase:flags={flags},crop={w}:{h}"),
            ]
        )
    elif scale_mode == "pad":
        cmd.extend(
            [
                "-vf",
                (
                    f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags={flags},"
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={pad_color}"
                ),
            ]
        )
    cmd.extend(["-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
    exp = w * h * 3
    try:
        pr = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        if pr.returncode == 0 and len(pr.stdout) >= exp:
            return np.frombuffer(pr.stdout[:exp], dtype=np.uint8).reshape((h, w, 3)).copy()
    except Exception:
        pass
    return None


def _sample_linux_proc_tree(
    target_root: int,
    *,
    extra_pids: Sequence[int] = (),
    proc_root: Path = Path("/proc"),
) -> dict[int, tuple[str, float, float]]:
    """Đọc `/proc/<pid>/stat` (không cần `psutil`) trả `{pid: (comm, rss_mb, cpu_s)}`."""
    sysconf = getattr(os, "sysconf", None)
    page_size = int(sysconf("SC_PAGESIZE")) if callable(sysconf) else 4096
    clk_tck = max(1, int(sysconf("SC_CLK_TCK")) if callable(sysconf) else 100)
    parsed: dict[int, tuple[str, float, float]] = {}
    children: dict[int, list[int]] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            raw = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lp, rp = raw.find("("), raw.rfind(")")
        if lp < 0 or rp <= lp:
            continue
        comm = raw[lp + 1 : rp]
        rest = raw[rp + 2 :].split()
        if len(rest) <= 21:
            continue
        try:
            ppid = int(rest[1])
            cpu_s = (int(rest[11]) + int(rest[12])) / float(clk_tck)
            rss_mb = (int(rest[21]) * page_size) / (1024.0 * 1024.0)
        except ValueError:
            continue
        parsed[pid] = (comm, rss_mb, cpu_s)
        children.setdefault(ppid, []).append(pid)

    out: dict[int, tuple[str, float, float]] = {}
    stack = [target_root, *(int(p) for p in extra_pids if p > 0)]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        if cur in parsed:
            out[cur] = parsed[cur]
        stack.extend(children.get(cur, []))
    return out


def sample_process_tree(
    root_pid: int | None = None,
    *,
    extra_pids: Sequence[int] = (),
) -> dict[int, tuple[str, float, float]]:
    """Đo `{pid: (exe_name, rss_mb, total_cpu_sec)}` cho `root_pid` + toàn bộ tiến trình con."""
    target_root = int(root_pid if root_pid is not None else os.getpid())
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes as wt

        th32cs_snapprocess = 0x00000002
        proc_query_limited = 0x1000
        proc_vm_read = 0x0010

        class _ProcEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wt.DWORD),
                ("szExeFile", ctypes.c_wchar * 260),
            ]

        class _MemCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD),
                ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        class _FileTime(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        snap = k32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
        if snap == ctypes.c_void_p(-1).value:
            return {}
        children: dict[int, list[int]] = {}
        names: dict[int, str] = {}
        try:
            pe = _ProcEntry32W()
            pe.dwSize = ctypes.sizeof(_ProcEntry32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                pid = int(pe.th32ProcessID)
                ppid = int(pe.th32ParentProcessID)
                names[pid] = str(pe.szExeFile)
                children.setdefault(ppid, []).append(pid)
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)

        tree_pids: list[int] = []
        stack = [target_root, *(int(p) for p in extra_pids if p > 0)]
        seen: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            tree_pids.append(cur)
            stack.extend(children.get(cur, []))

        out: dict[int, tuple[str, float, float]] = {}
        for pid in tree_pids:
            h = k32.OpenProcess(proc_query_limited | proc_vm_read, False, pid)
            if not h:
                h = k32.OpenProcess(proc_query_limited, False, pid)
            if not h:
                continue
            try:
                pmc = _MemCounters()
                pmc.cb = ctypes.sizeof(_MemCounters)
                rss_mb = 0.0
                if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                    rss_mb = float(pmc.WorkingSetSize) / (1024.0 * 1024.0)
                ct, et, kt, ut = _FileTime(), _FileTime(), _FileTime(), _FileTime()
                cpu_s = 0.0
                if k32.GetProcessTimes(
                    h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)
                ):
                    kt_s = ((kt.dwHighDateTime << 32) | kt.dwLowDateTime) / 10_000_000.0
                    ut_s = ((ut.dwHighDateTime << 32) | ut.dwLowDateTime) / 10_000_000.0
                    cpu_s = kt_s + ut_s
                out[pid] = (names.get(pid, f"pid-{pid}"), rss_mb, cpu_s)
            finally:
                k32.CloseHandle(h)
        return out

    # Linux `/proc` fallback không phụ thuộc `psutil`, kế tiếp mới thử `psutil` rồi `resource`
    if Path("/proc").is_dir():
        proc_snap = _sample_linux_proc_tree(target_root, extra_pids=extra_pids)
        if proc_snap:
            return proc_snap

    try:
        import psutil  # type: ignore[import-untyped]

        root_p = psutil.Process(target_root)
        procs = [root_p, *root_p.children(recursive=True)]
        for ep in extra_pids:
            if ep > 0 and ep not in {p.pid for p in procs}:
                try:
                    procs.append(psutil.Process(ep))
                except Exception:
                    pass
        out_posix: dict[int, tuple[str, float, float]] = {}
        for p in procs:
            try:
                ct = p.cpu_times()
                out_posix[p.pid] = (
                    p.name(),
                    float(p.memory_info().rss) / (1024.0 * 1024.0),
                    float(ct.user + ct.system),
                )
            except Exception:
                pass
        return out_posix
    except Exception:
        import sys

        t_now = os.times()
        rss_mb = 0.0
        try:
            import resource

            ru = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            rss_mb = ru / (1024.0 * 1024.0) if sys.platform == "darwin" else ru / 1024.0
        except Exception:
            pass
        return {target_root: ("python", rss_mb, float(t_now.user + t_now.system))}


class ProcessTreeProfiler:
    """Theo dõi tổng RSS (MB) và %CPU thật của Python + toàn bộ tiến trình con (FFmpeg...)."""

    def __init__(self, root_pid: int | None = None) -> None:
        self.root_pid = int(root_pid if root_pid is not None else os.getpid())
        self.logical_cpus = max(1, os.cpu_count() or 1)
        self._tracked_pids: set[int] = set()
        self._prev_cpu: dict[int, float] = {}
        self._prev_wall = time.perf_counter()
        self.peak_rss_mb: float = 0.0
        self.peak_cpu_pct: float = 0.0
        self.peak_children_count: int = 0
        # Prime baseline CPU times
        snap = sample_process_tree(self.root_pid)
        for pid, (_name, _rss_mb, cpu_s) in snap.items():
            self._prev_cpu[pid] = cpu_s
        self.peak_rss_mb = round(sum(v[1] for v in snap.values()), 2)
        self.peak_children_count = max(0, len(snap) - 1)

    def track_proc(self, proc: subprocess.Popen[Any] | int | None) -> None:
        if proc is None:
            return
        pid = int(proc.pid) if hasattr(proc, "pid") else int(proc)
        if pid > 0:
            self._tracked_pids.add(pid)
            if pid not in self._prev_cpu:
                snap = sample_process_tree(pid)
                if pid in snap:
                    self._prev_cpu[pid] = snap[pid][2]

    def sample(self) -> tuple[float, float]:
        now = time.perf_counter()
        dt = max(0.05, now - self._prev_wall)
        snap = sample_process_tree(self.root_pid, extra_pids=sorted(self._tracked_pids))
        # Prune terminated tracked PIDs
        self._tracked_pids = {pid for pid in self._tracked_pids if pid in snap}

        total_rss = 0.0
        delta_cpu = 0.0
        next_prev: dict[int, float] = {}
        for pid, (_name, rss_mb, cpu_s) in snap.items():
            total_rss += rss_mb
            prev_s = self._prev_cpu.get(pid)
            if prev_s is not None and cpu_s >= prev_s:
                delta_cpu += cpu_s - prev_s
            else:
                # Tiến trình con mới xuất hiện giữa 2 lần lấy mẫu -> tính toàn bộ cpu_s từ lúc spawn
                delta_cpu += max(0.0, cpu_s)
            next_prev[pid] = cpu_s

        self._prev_cpu = next_prev
        self._prev_wall = now

        cpu_pct = max(0.0, min(100.0, (delta_cpu / (dt * self.logical_cpus)) * 100.0))
        self.peak_rss_mb = max(self.peak_rss_mb, round(total_rss, 2))
        self.peak_cpu_pct = max(self.peak_cpu_pct, round(cpu_pct, 2))
        self.peak_children_count = max(self.peak_children_count, max(0, len(snap) - 1))
        return round(total_rss, 2), round(cpu_pct, 2)


ACROSSFADE_DURATION_S = 2.0

_SCRIPT_FLAG_LOCK = threading.Lock()
_CACHED_SCRIPT_FLAG: str | None = None


class MediaInfo(NamedTuple):
    """Thông số cơ bản từ `ffprobe`: `(duration_s, width, height)`."""

    duration_s: float
    width: int
    height: int


def probe_media_info(path: Path, *, timeout: float = 5.0) -> MediaInfo:
    """Đo `duration_s`, `width`, `height` bằng `ffprobe` JSON (trả 0 nếu không khả dụng)."""
    exe = shutil.which("ffprobe") or "ffprobe"
    try:
        pr = subprocess.run(
            [
                exe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if pr.returncode == 0 and pr.stdout.strip():
            info = json.loads(pr.stdout)
            streams = info.get("streams") or []
            w = int(streams[0].get("width") or 0) if streams else 0
            h = int(streams[0].get("height") or 0) if streams else 0
            dur = round(max(0.0, float((info.get("format") or {}).get("duration") or 0.0)), 3)
            return MediaInfo(duration_s=dur, width=w, height=h)
    except Exception:
        pass
    return MediaInfo(duration_s=0.0, width=0, height=0)


def resolve_filter_complex_script_flag(
    *,
    ffmpeg_bin: str | None = None,
    help_output: str | None = None,
) -> str:
    """Chọn cờ filtergraph theo FFmpeg (`-/filter_complex` 7+ vs `-filter_complex_script` 6)."""
    global _CACHED_SCRIPT_FLAG

    if help_output is not None:
        return (
            "-filter_complex_script"
            if "-filter_complex_script" in help_output
            else "-/filter_complex"
        )

    if ffmpeg_bin is None:
        with _SCRIPT_FLAG_LOCK:
            if _CACHED_SCRIPT_FLAG is not None:
                return _CACHED_SCRIPT_FLAG

    exe = ffmpeg_bin or shutil.which("ffmpeg")
    if exe is None:
        return "-filter_complex_script"

    try:
        pr = subprocess.run(
            [exe, "-hide_banner", "-h", "long"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        out = (pr.stderr or pr.stdout or "").strip()
        flag = (
            "-filter_complex_script"
            if (pr.returncode == 0 and "-filter_complex_script" in out)
            else "-/filter_complex"
        )
    except OSError:
        return "-filter_complex_script"

    if ffmpeg_bin is None:
        with _SCRIPT_FLAG_LOCK:
            _CACHED_SCRIPT_FLAG = flag
    return flag


def reset_script_flag_cache() -> None:
    """Xóa cache cờ filter_complex (dùng trong unit test)."""
    global _CACHED_SCRIPT_FLAG
    with _SCRIPT_FLAG_LOCK:
        _CACHED_SCRIPT_FLAG = None


def measure_audio_duration(audio_path: Path, fallback_us_fn=None) -> float:
    """Đo thời lượng chính xác (giây) của file audio bằng `ffprobe`, fallback sang `wave`."""
    try:
        probed = media_duration(audio_path)
        if probed is not None and probed > 0:
            return round(float(probed), 6)
    except Exception:
        pass
    if fallback_us_fn is not None:
        return round(fallback_us_fn(audio_path) / 1_000_000.0, 6)
    return 0.0


def build_scale_9_16_filter(width: int = 1080, height: int = 1920) -> str:
    """Bộ lọc FFmpeg scale + crop khung dọc 9:16 chuẩn."""
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height}"
    )


def build_acrossfade_filter_graph(
    num_tracks: int,
    target_duration_s: float,
    *,
    crossfade_s: float = ACROSSFADE_DURATION_S,
) -> tuple[str, str]:
    """Sinh chuỗi filter_complex nối các bài nhạc bằng `acrossfade=d=2.0` chuẩn FFmpeg."""
    fade_out_st = max(0.5, target_duration_s - 1.5)
    if num_tracks <= 1:
        fc = (
            f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=0:{target_duration_s:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_st:.3f}:d=1.5[bgm]"
        )
        return fc, "[bgm]"

    parts: list[str] = []
    for i in range(num_tracks):
        parts.append(
            f"[{i}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"asetpts=PTS-STARTPTS[a{i}]"
        )

    prev_label = "[a0]"
    for i in range(1, num_tracks):
        out_label = f"[xf{i}]"
        parts.append(f"{prev_label}[a{i}]acrossfade=d={crossfade_s:.1f}:c1=tri:c2=tri{out_label}")
        prev_label = out_label

    parts.append(
        f"{prev_label}atrim=0:{target_duration_s:.3f},asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_st:.3f}:d=1.5[bgm]"
    )
    return ";".join(parts), "[bgm]"


def open_rawvideo_encoder_pipe(
    out_path: Path,
    *,
    width: int,
    height: int,
    fps: int = 60,
    crf: int = 22,
    preset: str = "veryfast",
    timescale: int = 15360,
) -> subprocess.Popen[bytes]:
    """Mở pipe FFmpeg nhận rawvideo `rgb24` qua stdin, kẹp CPU/RAM & `BELOW_NORMAL`."""
    encode_args = list(FFMPEG_ENCODE_CLAMP)
    if preset != "veryfast":
        idx_p = encode_args.index("-preset")
        encode_args[idx_p + 1] = preset
    if crf != 22:
        idx_c = encode_args.index("-crf")
        encode_args[idx_c + 1] = str(crf)
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-y",
        *FFMPEG_RESOURCE_CLAMP,
        "-filter_complex_threads",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        *encode_args,
        "-profile:v",
        "high",
        "-level",
        "4.1",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-video_track_timescale",
        str(int(timescale)),
        "-an",
        str(out_path),
    ]
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=WINDOWS_LOW_PRIO_FLAGS,
    )


def resolve_outro_clip(brand_dir: Path, fps: int = 60) -> Path | None:
    """Chọn clip outro ưu tiên đúng `fps` (`outro_4s_60fps.mp4` trước `outro_4s_50fps.mp4`)."""
    outro_dir = Path(brand_dir) / "outro"
    candidates = [
        outro_dir / f"outro_4s_{int(fps)}fps.mp4",
        outro_dir / "outro_4s_60fps.mp4",
        outro_dir / "outro_4s_50fps.mp4",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def normalize_outro_clip(
    src_outro: Path,
    out_mp4: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    fps: int = 60,
    duration_s: float = 4.0,
    trim_start_s: float = 0.12,
) -> Path:
    """Chuẩn hóa outro 1-pass (H.264 High/L4.1, timescale 15360, `-an`), cắt frame đen đầu."""
    out_p = Path(out_mp4)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = out_p.with_name(f"{out_p.stem}.tmp.mp4")
    # Cắt bỏ đoạn fade đen đầu outro (~0.12s) rồi clone frame cuối vừa đủ để giữ đúng duration_s
    lead_cut = max(0.0, float(trim_start_s))
    trim_head = f"trim=start={lead_cut:.3f},setpts=PTS-STARTPTS," if lead_cut > 0.0 else ""
    tpad_tail = (
        f"tpad=stop_mode=clone:stop_duration={lead_cut + 0.15:.3f}," if lead_cut > 0.0 else ""
    )
    vf = (
        f"fps={int(fps)},{trim_head}"
        f"scale={int(width)}:{int(height)}:flags=lanczos,"
        f"{tpad_tail}trim=duration={duration_s:.3f},setpts=PTS-STARTPTS,"
        f"format=yuv420p,setsar=1,settb=1/15360"
    )
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-threads",
                "1",
                "-i",
                str(src_outro),
                "-vf",
                vf,
                "-t",
                f"{duration_s:.3f}",
                "-r",
                str(int(fps)),
                *FFMPEG_ENCODE_CLAMP,
                "-profile:v",
                "high",
                "-level",
                "4.1",
                "-pix_fmt",
                "yuv420p",
                "-video_track_timescale",
                "15360",
                "-x264-params",
                "threads=2:lookahead_threads=1:sync-lookahead=0:rc-lookahead=10",
                "-an",
                str(tmp_p),
            ],
            timeout=60.0,
        )
        os.replace(tmp_p, out_p)
        return out_p
    finally:
        tmp_p.unlink(missing_ok=True)


def concat_video_clips_copy(
    clips: Sequence[Path],
    out_mp4: Path,
    *,
    workdir: Path | None = None,
) -> Path:
    """Nối các segment MP4 đồng chuẩn bằng demuxer concat `-c:v copy` (0 re-encode, O(1) RAM)."""
    valid = [Path(c) for c in clips if Path(c).is_file()]
    if not valid:
        raise ValueError("Không có clip hợp lệ để nối concat")
    out_p = Path(out_mp4)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    if len(valid) == 1:
        shutil.copy2(valid[0], out_p)
        return out_p

    wdir = Path(workdir) if workdir is not None else out_p.parent
    wdir.mkdir(parents=True, exist_ok=True)
    list_file = wdir / f"{out_p.stem}.concat.ffconcat"
    tmp_p = out_p.with_name(f"{out_p.stem}.concat.tmp.mp4")
    lines = ["ffconcat version 1.0"]
    for cp in valid:
        escaped = cp.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-c:v",
                "copy",
                "-an",
                str(tmp_p),
            ],
            timeout=120.0,
        )
        os.replace(tmp_p, out_p)
        return out_p
    finally:
        list_file.unlink(missing_ok=True)
        tmp_p.unlink(missing_ok=True)
