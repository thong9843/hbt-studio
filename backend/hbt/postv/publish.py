"""Nội dung đăng `publish.txt` & gói `publish_kit.json` của PostV (Publish Kit Pro)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hbt.postv.backgrounds import BackgroundEntry
from hbt.postv.models import PostvProject
from hbt.shared.publish_kit import (
    PublishKit,
    build_publish_kit,
    format_publish_txt,
    write_publish_kit,
)


def source_line(project: PostvProject) -> str:
    """`Nguồn: …` từ liên kết (ưu tiên) hoặc ghi chú nguồn; rỗng nếu chưa ghi gì."""
    src = project.source
    value = (src.url or src.note).strip()
    return f"Nguồn: {value}" if value else ""


def build_publish_text(project: PostvProject, backgrounds: Sequence[BackgroundEntry] = ()) -> str:
    pub = project.publish
    tags = " ".join(t if t.startswith("#") else f"#{t}" for t in pub.hashtags)
    source = source_line(project)
    music = f"Nhạc: {project.music.credit}" if project.music and project.music.credit else ""

    tiktok = ["[TikTok]", pub.hook, source, tags]

    desc = [pub.hook]
    if project.series:
        desc.append(f'Series "{project.series}".')
    desc += [source, music]
    youtube = [
        "[YouTube Shorts]",
        f"Title: {project.title} #shorts",
        "Description: " + " ".join(p for p in desc if p),
    ]

    blocks = ["\n".join(p for p in tiktok if p), "\n".join(youtube)]
    credits = [f"Nền: {b.title}" for b in backgrounds]
    if credits or music:
        blocks.append("\n".join(["[Ghi công]", *credits, music]).strip())
    if project.thumbnail:
        blocks.append(
            "\n".join(
                [
                    "[Thumbnail]",
                    "Dòng chữ bìa: " + " / ".join(project.thumbnail.lines),
                    "TikTok: cover_9x16.jpg",
                    "YouTube Shorts: youtube_3x2.jpg",
                ]
            )
        )
    return "\n\n".join(blocks) + "\n"


def _postv_kit_context(project: PostvProject) -> tuple[str, list[str], str, str, str]:
    raw_title = (project.hook.text or "").strip()
    if not raw_title:
        proj_title = (project.title or "").strip()
        if proj_title and proj_title.lower() not in ("video threads", "postv"):
            raw_title = proj_title
        else:
            raw_title = " ".join((project.post.text or "").split())[:90].strip() or "Video Threads"

    segments_text = [s.voice.strip() for s in project.segments if (s.voice or "").strip()]
    if not segments_text:
        if (project.post.text or "").strip():
            segments_text.append(project.post.text.strip())
        segments_text.extend(
            c.text.strip() for c in project.comments if c.picked and c.text.strip()
        )

    handle = (project.post.handle or "").strip().lstrip("@")
    source_url = (project.source.url or "").strip()
    source_note = (project.source.note or "").strip()
    source_credit = f"Credit: @{handle}" if handle else source_note
    platform = "Threads" if "threads." in source_url.lower() else ""
    series = (project.series or "").strip() or "Hay Biết Tuốt"
    return raw_title, segments_text, source_credit, source_url, f"{platform}|{series}"


def build_postv_publish_kit(
    project: PostvProject,
    *,
    use_llm: bool = True,
    timeout: float = 15.0,
    api_key: str | None = None,
    transport: Any = None,
) -> PublishKit:
    """Tạo gói Publish Kit Pro cho PostV (3 tiêu đề A/B/C, SEO, hashtag, pin, thumbnail_hook)."""
    title, segments_text, source_credit, source_url, meta_str = _postv_kit_context(project)
    platform, series = meta_str.split("|", 1)
    refs = [source_line(project)] if source_line(project) else []
    return build_publish_kit(
        title,
        segments_text,
        topic="fun",
        series=series,
        use_llm=use_llm,
        api_key=api_key,
        timeout=timeout,
        transport=transport,
        engine="postv",
        source_credit=source_credit,
        source_url=source_url,
        source_platform=platform,
        references=refs,
    )


def format_postv_publish_text(
    project: PostvProject,
    kit: PublishKit,
    backgrounds: Sequence[BackgroundEntry] = (),
    *,
    thumbnail_lines: Sequence[str] | None = None,
) -> str:
    """Xuất `publish.txt` vừa đủ khối Publish Kit Pro vừa giữ dòng `Nguồn:` & `[Ghi công]`."""
    music_credit = project.music.credit if project.music and project.music.credit else ""
    txt = format_publish_txt(
        kit,
        title=project.title,
        series=project.series,
        music_credit=music_credit,
        thumbnail_lines=thumbnail_lines,
    )
    src = source_line(project)
    if src and src not in txt:
        txt = txt.replace("[TikTok]\n", f"[TikTok]\n{src}\n", 1)

    credits = [f"Nền: {b.title}" for b in backgrounds]
    music_line = f"Nhạc: {music_credit}" if music_credit else ""
    if (credits or music_line) and "[Ghi công]" not in txt:
        credit_block = "\n".join(p for p in ["[Ghi công]", *credits, music_line] if p)
        txt = txt.rstrip() + "\n\n" + credit_block + "\n"
    return txt


def write_postv_publish_kit(
    job_dir: Path,
    project: PostvProject,
    kit: PublishKit,
    backgrounds: Sequence[BackgroundEntry] = (),
    *,
    thumbnail_lines: Sequence[str] | None = None,
) -> tuple[Path, Path]:
    """Ghi nguyên tử `publish.txt` (giữ `Nguồn:`/`[Ghi công]`) và `publish_kit.json`."""
    music_credit = project.music.credit if project.music and project.music.credit else ""
    pub_txt, pub_json = write_publish_kit(
        job_dir,
        kit,
        title=project.title,
        series=project.series,
        music_credit=music_credit,
        thumbnail_lines=thumbnail_lines,
    )
    merged_txt = format_postv_publish_text(
        project,
        kit,
        backgrounds,
        thumbnail_lines=thumbnail_lines,
    )
    tmp_txt = pub_txt.with_suffix(".txt.tmp")
    tmp_txt.write_text(merged_txt, encoding="utf-8")
    import os

    os.replace(tmp_txt, pub_txt)
    return pub_txt, pub_json
