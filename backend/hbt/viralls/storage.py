"""CRUD dự án Viralls tại `workspace/viralls/<slug>/project.json` và dọn cache nguồn LRU."""

from __future__ import annotations

import json
import re
import shutil
import unicodedata
from pathlib import Path

from hbt.storage import BadRequest, NotFound
from hbt.viralls.models import (
    DEFAULT_SOURCE_CACHE_MAX_BYTES,
    SourceMeta,
    ThumbnailConfig,
    VirallsBeat,
    VirallsProject,
    VirallsStyle,
    now_iso,
)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
_SOURCE_CACHE_NAMES = ("source.mp4", "source.mkv", "source.webm")


def slugify_viralls(title: str) -> str:
    """Tạo slug URL-safe từ tiêu đề tiếng Việt."""
    s = (title or "viralls").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    s = _SLUG_CLEAN_RE.sub("-", s).strip("-")
    return (s[:48] or "viralls").strip("-")


def viralls_root(workspace_dir: Path) -> Path:
    """Trả về thư mục gốc `workspace/viralls/` (tự tạo nếu chưa có)."""
    root = Path(workspace_dir) / "viralls"
    root.mkdir(parents=True, exist_ok=True)
    return root


def viralls_project_dir(workspace_dir: Path, slug: str) -> Path:
    """Trả về thư mục dự án `workspace/viralls/<slug>/` và chặn path traversal."""
    clean = (slug or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise BadRequest("Slug dự án Viralls không hợp lệ")
    return viralls_root(workspace_dir) / clean


def _unique_slug(workspace_dir: Path, base_title: str) -> str:
    base = slugify_viralls(base_title)
    root = viralls_root(workspace_dir)
    if not (root / base).exists():
        return base
    idx = 2
    while (root / f"{base}-{idx}").exists():
        idx += 1
    return f"{base}-{idx}"


def save_viralls_project(workspace_dir: Path, project: VirallsProject) -> VirallsProject:
    """Lưu nguyên tử `project.json` và cập nhật `updated_at`."""
    pdir = viralls_project_dir(workspace_dir, project.slug)
    pdir.mkdir(parents=True, exist_ok=True)
    updated = project.model_copy(update={"updated_at": now_iso()})
    target = pdir / "project.json"
    tmp = pdir / "project.json.tmp"
    tmp.write_text(
        json.dumps(updated.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(target)
    return updated


def load_viralls_project(workspace_dir: Path, slug: str) -> VirallsProject:
    """Đọc `project.json` của dự án Viralls."""
    pdir = viralls_project_dir(workspace_dir, slug)
    target = pdir / "project.json"
    if not target.is_file():
        raise NotFound(f"Không tìm thấy dự án Viralls '{slug}'")
    raw = json.loads(target.read_text(encoding="utf-8"))
    return VirallsProject.model_validate(raw)


def list_viralls_projects(workspace_dir: Path) -> list[VirallsProject]:
    """Liệt kê tất cả dự án Viralls theo thứ tự cập nhật mới nhất."""
    root = viralls_root(workspace_dir)
    projects: list[VirallsProject] = []
    for child in root.iterdir():
        pfile = child / "project.json"
        if not child.is_dir() or not pfile.is_file():
            continue
        try:
            projects.append(VirallsProject.model_validate_json(pfile.read_text(encoding="utf-8")))
        except Exception:
            continue
    projects.sort(key=lambda p: p.updated_at, reverse=True)
    return projects


def create_viralls_project(
    workspace_dir: Path,
    *,
    title: str,
    source: SourceMeta | None = None,
    style: VirallsStyle | None = None,
    beats: list[VirallsBeat] | None = None,
    thumbnail: ThumbnailConfig | None = None,
    slug: str | None = None,
) -> VirallsProject:
    """Khởi tạo và lưu dự án Viralls mới."""
    src = source or SourceMeta(original_title=title.strip())
    chosen_slug = slugify_viralls(slug) if slug else _unique_slug(workspace_dir, title)
    if style is None:
        resolved_style = VirallsStyle(
            headline_text=(title or src.original_title or "VIDEO VIRALLS").strip().upper(),
            credit_label=src.default_credit_label(),
        )
    else:
        resolved_style = style

    proj = VirallsProject(
        slug=chosen_slug,
        source=src,
        style=resolved_style,
        beats=list(beats or []),
        thumbnail=thumbnail or ThumbnailConfig(),
    )
    return save_viralls_project(workspace_dir, proj)


def delete_viralls_project(workspace_dir: Path, slug: str) -> None:
    """Xóa toàn bộ thư mục dự án Viralls."""
    pdir = viralls_project_dir(workspace_dir, slug)
    if not pdir.is_dir():
        raise NotFound(f"Không tìm thấy dự án Viralls '{slug}'")
    shutil.rmtree(pdir)


def cleanup_source_cache(
    workspace_dir: Path,
    max_bytes: int = DEFAULT_SOURCE_CACHE_MAX_BYTES,
    *,
    preserve_paths: set[Path] | None = None,
) -> list[Path]:
    """Dọn các file `source.mp4` cũ nhất (LRU theo `mtime`) khi tổng cache vượt ngưỡng.

    Bảo toàn tuyệt đối `project.json` và thư mục `renders/`.
    """
    root = viralls_root(workspace_dir)
    if not root.is_dir():
        return []

    cap = max(0, int(max_bytes))
    protected = {Path(p).resolve() for p in (preserve_paths or set())}

    entries: list[tuple[float, int, bool, Path]] = []
    total_bytes = 0
    for proj_dir in root.iterdir():
        if not proj_dir.is_dir():
            continue
        build_dir = proj_dir / "build"
        if not build_dir.is_dir():
            continue
        for name in _SOURCE_CACHE_NAMES:
            candidate = build_dir / name
            if not candidate.is_file():
                continue
            try:
                st = candidate.stat()
            except OSError:
                continue
            resolved = candidate.resolve()
            total_bytes += st.st_size
            entries.append((st.st_mtime, st.st_size, resolved in protected, candidate))

    if total_bytes <= cap:
        return []

    # Ưu tiên xóa các file không được bảo vệ theo mtime cũ nhất trước
    entries.sort(key=lambda item: (item[2], item[0]))
    removed: list[Path] = []
    for _, size, _, path in entries:
        if total_bytes <= cap:
            break
        try:
            path.unlink(missing_ok=True)
            total_bytes -= size
            removed.append(path)
        except OSError:
            continue
    return removed
