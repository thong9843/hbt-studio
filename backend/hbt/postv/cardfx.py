"""Thẻ theo đoạn và hiệu ứng thẻ khi dựng (IMPLEMENT-POSTV.md mục 6, D20, D21).

Thẻ không vẽ từng khung: mỗi thẻ là một chuỗi vài PNG nhỏ (đã cắt sát) trong file `ffconcat`; số
like, bình luận, đăng lại, chia sẻ chạy từ 0 nên có vài chục trạng thái ở ~1 s đầu. Hiện dần, trượt,
nảy và mờ ra làm bằng filter của ffmpeg (`fade`, `scale`, `overlay`) trong **một** lệnh. Mọi thời
gian, cỡ nằm ở khối `anim` của `templates/story_cards.json` (N7).
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from hbt.pipeline import cache
from hbt.postv import card as _card
from hbt.postv.card import MediaHole, render_project_card_with_media
from hbt.postv.censor import CensorMatcher
from hbt.postv.models import PostvProject, PostvSegment

# Đổi mã thẻ hoặc hiệu ứng thì tạo lại ảnh thẻ (nhưng không động tới nền).
CARD_CODE = cache.code_digest(_card, sys.modules[__name__])
DEFAULT_CARD = {"hook": "hook", "post": "post", "comment": "comment", "commentary": "none"}
ADJACENT = 1e-6
MAX_FFCONCAT_SLICE_S = 0.25


@dataclass(frozen=True)
class CardSpan:
    kind: str  # "hook" | "post" | "comment"
    ref: str | None
    start: float
    end: float  # lúc thẻ kế tiếp (hoặc hết video) bắt đầu; chưa tính phần mờ ra
    fresh: bool = True  # true: thẻ hiện ra từ khung trống; false: hoà từ thẻ liền trước
    handoff: bool = False  # true: thẻ liền sau tiếp nối (thẻ này mờ ra cùng lúc)


def card_of(seg: PostvSegment) -> tuple[str, str | None]:
    """(loại thẻ, ref) của một đoạn: `card` đặt tay, không thì theo `role`."""
    kind = seg.card or DEFAULT_CARD[seg.role]
    return kind, (seg.ref if kind == "comment" else None)


def plan_cards(
    items: Sequence[tuple[str, str | None]], starts: Sequence[float], total: float
) -> list[CardSpan]:
    """Gộp các đoạn liền nhau có cùng thẻ; thẻ giữ tới đoạn có thẻ khác hoặc `none`."""
    runs: list[list] = []  # [kind, ref, start, end]
    for i, (kind, ref) in enumerate(items):
        end = starts[i + 1] if i + 1 < len(items) else total
        if kind == "none":
            continue
        if runs and runs[-1][:2] == [kind, ref] and abs(runs[-1][3] - starts[i]) < ADJACENT:
            runs[-1][3] = end
        else:
            runs.append([kind, ref, starts[i], end])
    spans = []
    for k, (kind, ref, start, end) in enumerate(runs):
        fresh = k == 0 or abs(runs[k - 1][3] - start) >= ADJACENT
        handoff = k + 1 < len(runs) and abs(runs[k + 1][2] - end) < ADJACENT
        spans.append(CardSpan(kind, ref, start, end, fresh, handoff))
    return spans


def plan_for_template(
    template: str, items: Sequence[tuple[str, str | None]], starts: Sequence[float], total: float
) -> list[CardSpan]:
    """`story_cards`: thẻ đổi theo mốc từng đoạn (`segment_starts` ← `scene_offsets`).
    `fixed_card`: một thẻ bài gốc đứng yên suốt video; bình luận chỉ có lời đọc và phụ đề."""
    if template == "fixed_card":
        return [CardSpan("post", None, 0.0, total)]
    return plan_cards(items, starts, total)


def segment_starts(offsets: Sequence[float], n: int, x: float) -> list[float]:
    """Lúc đổi thẻ của từng đoạn: giữa khoảng nghỉ giữa hai đoạn lời (= mốc trượt + X/2)."""
    return [0.0, *(o + x / 2 for o in offsets)][:n]


def ease_out_cubic(p: float) -> float:
    p = min(max(p, 0.0), 1.0)
    return 1 - (1 - p) ** 3


@dataclass(frozen=True)
class CardAsset:
    states: list[tuple[Path, float]]  # (png đã cắt, giây từ lúc thẻ hiện), giây = lúc bắt đầu
    x: int
    y: int
    w: int
    h: int
    video_media: Path | None = None
    video_box: tuple[int, int, int, int] | None = None  # (rx, ry, w, h) trong khung thẻ


def count_schedule(cfg: dict) -> list[tuple[float, float]]:
    """[(lúc bắt đầu, hệ số 0..1)] của các trạng thái số chạy tăng; trạng thái đầu = 0."""
    steps = int(cfg["steps"])
    out = [(0.0, 0.0)]
    for i in range(1, steps + 1):
        out.append((cfg["delay"] + cfg["seconds"] * i / steps, ease_out_cubic(i / steps)))
    return out


def _source(project: PostvProject, span: CardSpan) -> dict:
    """Dữ liệu của project mà ảnh thẻ này phụ thuộc vào (để băm khoá cache)."""
    if span.kind == "post":
        return project.post.model_dump()
    if span.kind == "comment":
        comment = next(c for c in project.comments if c.id == span.ref)
        data = comment.model_dump()
        if comment.parent:
            parent = next((c for c in project.comments if c.id == comment.parent), None)
            if parent is not None:
                data["_parent_card"] = parent.model_dump()
        return data
    return {"hook": project.hook.model_dump(), "post": project.post.text}


def bounce_scale(t: float, cfg: dict) -> float:
    """Hệ số phóng của thẻ "nảy" sau `t` giây: from → peak (tại `peak_at`) → 1 trong `duration`."""
    d, f, p = cfg["duration"], cfg["from"], cfg["peak"]
    up = d * cfg["peak_at"]
    if t >= d:
        return 1.0
    if t < up:
        return f + (p - f) * t / up
    return p + (1 - p) * (t - up) / (d - up)


def _even(n: float) -> int:
    n = math.ceil(n)
    return n + (n % 2)


def _media_digest_parts(source: dict, project_dir: Path | None) -> list[Any]:
    parts: list[Any] = []
    paths: list[str] = list(source.get("media") or [])
    parent_card = source.get("_parent_card")
    if isinstance(parent_card, dict):
        paths.extend(parent_card.get("media") or [])
    for m in paths:
        p = project_dir / m if project_dir and not Path(m).is_absolute() else Path(m)
        if p.is_file():
            st = p.stat()
            parts.append([p.name, st.st_size, st.st_mtime_ns])
    return parts


def build_asset(
    project: PostvProject,
    span: CardSpan,
    tpl: dict,
    censor: list[CensorMatcher] | None,
    censor_mode: str,
    count_up: bool,
    out_dir: Path,
    bounce: bool = False,
    project_dir: Path | None = None,
) -> CardAsset:
    """Vẽ (hoặc dùng lại) các trạng thái PNG của thẻ; cache theo nội dung, không theo thời gian.

    `bounce`: thẻ "nảy": các trạng thái ở `duration` đầu được phóng sẵn (from → peak → 1) và đặt
    giữa một khung trong suốt cỡ cố định, vì ffmpeg không đổi cỡ khung giữa dòng được qua `fade`
    và `overlay`; mọi trạng thái cùng cỡ nên ghép bằng vị trí cố định."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if project_dir is None and (out_dir.parent.parent / "project.json").is_file():
        project_dir = out_dir.parent.parent
    source = _source(project, span)
    stats = [source.get(k) for k in ("likes", "replies", "reposts", "shares")]
    counting = count_up and span.kind != "hook" and any(stats)
    counts = count_schedule(tpl["anim"]["count"]) if counting else [(0.0, 1.0)]
    bcfg = tpl["anim"]["bounce"]
    times = {t for t, _ in counts}
    if bounce:
        steps = int(bcfg["steps"])
        times |= {bcfg["duration"] * i / steps for i in range(steps + 1)}
    schedule = sorted(times)
    key = cache.digest(
        "pv-card", span.kind, source, tpl, [m.word for m in censor or []], censor_mode, schedule,
        counting, bounce, _media_digest_parts(source, project_dir), CARD_CODE,
    )  # fmt: skip
    meta_path = out_dir / f"{key}.json"
    if meta_path.is_file():
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        vm_raw = data.get("video_media")
        vm_path = Path(vm_raw) if isinstance(vm_raw, str) and vm_raw else None
        vbox_raw = data.get("video_box")
        vbox = (
            tuple(int(v) for v in vbox_raw)
            if isinstance(vbox_raw, list) and len(vbox_raw) == 4
            else None
        )
        if all((out_dir / n).is_file() for n, _ in data["states"]) and (
            vm_path is None or vm_path.is_file()
        ):
            return CardAsset(
                [(out_dir / n, t) for n, t in data["states"]],
                *data["box"],
                video_media=vm_path,
                video_box=vbox,
            )
    final, hole = render_project_card_with_media(
        project, span.kind, span.ref, tpl, censor, censor_mode, 1.0, project_dir=project_dir
    )
    box = final.getchannel("A").getbbox()
    if box is None:
        raise ValueError("Thẻ trống")
    x, y, right, bottom = box
    w, h = right - x, bottom - y
    canvas = (_even(w * bcfg["peak"] + 2), _even(h * bcfg["peak"] + 2)) if bounce else (w, h)
    by_scale: dict[float, Image.Image] = {}
    states: list[tuple[str, float]] = []
    previous = None
    for k, at in enumerate(schedule):
        k_count = next(sc for tt, sc in reversed(counts) if tt <= at + 1e-9)
        if k_count not in by_scale:
            image = final
            if k_count < 1.0:
                image, _ = render_project_card_with_media(
                    project,
                    span.kind,
                    span.ref,
                    tpl,
                    censor,
                    censor_mode,
                    k_count,
                    project_dir=project_dir,
                )
            by_scale[k_count] = image.crop(box)
            if k_count < 1.0:
                image.close()
        crop = by_scale[k_count]
        resized: Image.Image | None = None
        frame: Image.Image | None = None
        to_save = crop
        if bounce:
            factor = bounce_scale(at, bcfg)
            src_img = crop
            if factor != 1.0:
                resized = crop.resize((round(w * factor), round(h * factor)), Image.LANCZOS)
                src_img = resized
            frame = Image.new("RGBA", canvas, (0, 0, 0, 0))
            frame.alpha_composite(
                src_img, ((canvas[0] - src_img.width) // 2, (canvas[1] - src_img.height) // 2)
            )
            to_save = frame
        raw = to_save.tobytes()
        if raw != previous:  # giống trạng thái trước: gộp vào, không thêm
            previous = raw
            name = f"{key[:10]}-{k:02d}.png"
            to_save.save(out_dir / name)
            states.append((name, at))
        if resized is not None:
            resized.close()
        if frame is not None:
            frame.close()
    for cached_img in by_scale.values():
        cached_img.close()
    by_scale.clear()
    final.close()
    video_media: Path | None = None
    video_box: tuple[int, int, int, int] | None = None
    if isinstance(hole, MediaHole):
        video_media = hole.path.resolve()
        pad_x = (canvas[0] - w) // 2 if bounce else 0
        pad_y = (canvas[1] - h) // 2 if bounce else 0
        video_box = (hole.x - x + pad_x, hole.y - y + pad_y, hole.w, hole.h)
    if bounce:  # đặt khung cố định sao cho tâm trùng tâm thẻ gốc
        x, y = x + w // 2 - canvas[0] // 2, y + h // 2 - canvas[1] // 2
    box_xywh = [x, y, *canvas]
    meta_path.write_text(
        json.dumps(
            {
                "states": states,
                "box": box_xywh,
                "video_media": str(video_media) if video_media is not None else None,
                "video_box": list(video_box) if video_box is not None else None,
            }
        ),
        encoding="utf-8",
    )
    return CardAsset(
        [(out_dir / n, t) for n, t in states],
        *box_xywh,
        video_media=video_media,
        video_box=video_box,
    )


def write_card_concat(asset: CardAsset, seconds: float, path: Path) -> None:
    """File ffconcat của một thẻ dài đúng `seconds` (trạng thái cuối giữ tới hết)."""
    lines = ["ffconcat version 1.0"]
    states = [(p, t) for p, t in asset.states if t < seconds - 1e-3]
    for i, (png, at) in enumerate(states):
        nxt = states[i + 1][1] if i + 1 < len(states) else seconds
        lines += [f"file '{png.resolve().as_posix()}'", f"duration {nxt - at:.6f}"]
    lines.append(f"file '{states[-1][0].resolve().as_posix()}'")  # demuxer bỏ duration mục cuối
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_card_concat_slice(
    asset: CardAsset,
    card_seconds: float,
    rel_start: float,
    rel_end: float,
    path: Path,
    *,
    max_slice_s: float = MAX_FFCONCAT_SLICE_S,
) -> bool:
    """Cắt ffconcat của một thẻ theo đoạn `[rel_start, rel_end)` với slice <= `max_slice_s`."""
    lo_bound = max(0.0, float(rel_start))
    hi_bound = min(float(card_seconds), float(rel_end))
    if hi_bound - lo_bound <= 1e-4:
        return False

    states = [(p, t) for p, t in asset.states if t < card_seconds - 1e-3]
    if not states:
        return False

    lines = ["ffconcat version 1.0"]
    last_png: Path | None = None
    step_cap = max(0.05, float(max_slice_s))
    for i, (png, at) in enumerate(states):
        nxt = states[i + 1][1] if i + 1 < len(states) else card_seconds
        s_lo = max(lo_bound, at)
        s_hi = min(hi_bound, nxt)
        if s_hi - s_lo <= 1e-4:
            continue
        rem = s_hi - s_lo
        posix_p = png.resolve().as_posix().replace("'", "'\\''")
        while rem > step_cap + 1e-4:
            lines += [f"file '{posix_p}'", f"duration {step_cap:.6f}"]
            rem -= step_cap
        lines += [f"file '{posix_p}'", f"duration {rem:.6f}"]
        last_png = png

    if last_png is None:
        return False
    posix_last = last_png.resolve().as_posix().replace("'", "'\\''")
    lines.append(f"file '{posix_last}'")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _num(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".") or "0"


def card_timing(span: CardSpan, tpl: dict, mode: str, total: float) -> dict:
    """Thời gian hiện/mờ và kiểu vào của một thẻ (giây, tương đối so với lúc thẻ hiện)."""
    anim = tpl["anim"]
    smooth, bounce = anim["smooth"], anim["bounce"]
    bounced = span.fresh and (mode == "bounce" or span.kind == "hook")
    if bounced:
        in_d, slide = bounce["duration"], 0.0
    elif not span.fresh:
        in_d, slide = smooth["change"], float(smooth["slide"])
    else:
        in_d, slide = smooth["in"], float(smooth["slide"])
    out_d = smooth["change"] if span.handoff else smooth["out"]
    visible = span.end - span.start
    if span.end >= total - 1e-6:  # thẻ cuối chạy tới hết thân video: mờ xong đúng lúc hết
        visible = max(total - span.start - out_d, 0.0)
    in_d = min(in_d, max(visible, 0.05))
    return {
        "in": in_d, "slide": slide, "bounce": bounced, "out": out_d, "visible": visible,
        "seconds": visible + out_d,
    }  # fmt: skip


def card_chain(
    index: int,
    label: str,
    asset: CardAsset,
    span: CardSpan,
    timing: dict,
    tpl: dict,
    fps: int,
    scale: float,
    prev: str,
    out: str,
    *,
    video_index: int | None = None,
) -> list[str]:
    """Filtergraph đưa thẻ (input `index`, kèm `video_index` nếu có lỗ đục) lên `prev` → `out`."""
    t_in, s = timing["in"], span.start
    chain = [f"[{index}:v]fps={fps},format=rgba"]
    if scale != 1.0:
        chain.append(f"scale=w='round(iw*{_num(scale)})':h='round(ih*{_num(scale)})':flags=lanczos")
    x0, y0 = asset.x * scale, asset.y * scale
    if timing["slide"]:
        slide = timing["slide"] * scale
        pos = (
            f"x={_num(x0)}:y='{_num(y0)}+{_num(slide)}*pow(max(1-(t-{_num(s)})/{_num(t_in)},0),3)'"
        )
    else:
        pos = f"x={_num(x0)}:y={_num(y0)}"
    chain.append(f"fade=t=in:st=0:d={_num(t_in)}:alpha=1")
    chain.append(f"fade=t=out:st={_num(timing['visible'])}:d={_num(timing['out'])}:alpha=1")
    chain.append(f"setpts=PTS+{_num(s)}/TB[{label}]")

    if video_index is None or asset.video_box is None:
        return [
            ",".join(chain),
            f"[{prev}][{label}]overlay={pos}:eval=frame:eof_action=pass:repeatlast=0:format=auto[{out}]",
        ]

    rx, ry, vw, vh = asset.video_box
    svw = _even(max(2, round(vw * scale)))
    svh = _even(max(2, round(vh * scale)))
    vx, vy = x0 + rx * scale, y0 + ry * scale
    if timing["slide"]:
        slide = timing["slide"] * scale
        vpos = (
            f"x={_num(vx)}:y='{_num(vy)}+{_num(slide)}*pow(max(1-(t-{_num(s)})/{_num(t_in)},0),3)'"
        )
    else:
        vpos = f"x={_num(vx)}:y={_num(vy)}"
    vlabel = f"{label}_vid"
    bg_label = f"{label}_bg"
    vchain = (
        f"[{video_index}:v]fps={fps},setsar=1,"
        f"scale={svw}:{svh}:force_original_aspect_ratio=increase:flags=bilinear,"
        f"crop={svw}:{svh},format=rgba,"
        f"fade=t=in:st=0:d={_num(t_in)}:alpha=1,"
        f"fade=t=out:st={_num(timing['visible'])}:d={_num(timing['out'])}:alpha=1,"
        f"setpts=PTS+{_num(s)}/TB[{vlabel}]"
    )
    return [
        ",".join(chain),
        vchain,
        f"[{prev}][{vlabel}]overlay={vpos}:eval=frame:eof_action=pass:repeatlast=0:format=auto[{bg_label}]",
        f"[{bg_label}][{label}]overlay={pos}:eval=frame:eof_action=pass:repeatlast=0:format=auto[{out}]",
    ]


def card_chain_chunk(
    index: int,
    label: str,
    asset: CardAsset,
    span: CardSpan,
    timing: dict,
    tpl: dict,
    fps: int,
    scale: float,
    prev: str,
    out: str,
    *,
    chunk_start: float,
    chunk_end: float,
    video_index: int | None = None,
    overlay_format: str = "yuv420",
) -> list[str]:
    """Filtergraph 1 thẻ trong `[chunk_start, chunk_end]` (xả RAM thấp, không đệm PTS xa)."""
    _ = tpl
    card_end = span.start + float(timing["seconds"])
    ov_start = max(float(chunk_start), span.start)
    ov_end = min(float(chunk_end), card_end)
    card_rel_start = max(0.0, ov_start - span.start)
    card_rel_end = max(card_rel_start, ov_end - span.start)
    local_start = max(0.0, ov_start - float(chunk_start))

    t_in = float(timing["in"])
    visible = float(timing["visible"])
    out_d = float(timing["out"])
    has_fade_in = card_rel_start < t_in - 1e-4
    has_fade_out = card_rel_end > visible + 1e-4
    has_slide = bool(timing["slide"]) and has_fade_in

    chain = [f"[{index}:v]fps={fps},format=rgba"]
    if scale != 1.0:
        chain.append(f"scale=w='round(iw*{_num(scale)})':h='round(ih*{_num(scale)})':flags=lanczos")
    if has_fade_in or has_fade_out:
        chain.append(f"setpts=PTS-STARTPTS+{_num(card_rel_start)}/TB")
        if has_fade_in:
            chain.append(f"fade=t=in:st=0:d={_num(t_in)}:alpha=1")
        if has_fade_out:
            chain.append(f"fade=t=out:st={_num(visible)}:d={_num(out_d)}:alpha=1")
    chain.append(f"setpts=PTS-STARTPTS+{_num(local_start)}/TB[{label}]")

    x0, y0 = asset.x * scale, asset.y * scale
    s_rel = span.start - float(chunk_start)
    t_minus_s = f"t-{_num(s_rel)}" if s_rel >= 0 else f"t+{_num(-s_rel)}"
    if has_slide:
        slide = float(timing["slide"]) * scale
        pos = (
            f"x={_num(x0)}:y='{_num(y0)}+{_num(slide)}*pow(max(1-({t_minus_s})/{_num(t_in)},0),3)'"
        )
        eval_mode = "frame"
    else:
        pos = f"x={_num(x0)}:y={_num(y0)}"
        eval_mode = "init"

    if video_index is None or asset.video_box is None:
        return [
            ",".join(chain),
            f"[{prev}][{label}]overlay={pos}:eval={eval_mode}:eof_action=pass:repeatlast=0:format={overlay_format}[{out}]",
        ]

    rx, ry, vw, vh = asset.video_box
    svw = _even(max(2, round(vw * scale)))
    svh = _even(max(2, round(vh * scale)))
    vx, vy = x0 + rx * scale, y0 + ry * scale
    if has_slide:
        slide = float(timing["slide"]) * scale
        vpos = (
            f"x={_num(vx)}:y='{_num(vy)}+{_num(slide)}*pow(max(1-({t_minus_s})/{_num(t_in)},0),3)'"
        )
    else:
        vpos = f"x={_num(vx)}:y={_num(vy)}"

    vlabel = f"{label}_vid"
    bg_label = f"{label}_bg"
    v_parts = [
        f"[{video_index}:v]fps={fps},setsar=1",
        f"scale={svw}:{svh}:force_original_aspect_ratio=increase:flags=bilinear",
        f"crop={svw}:{svh},format=rgba",
    ]
    if has_fade_in or has_fade_out:
        v_parts.append(f"setpts=PTS-STARTPTS+{_num(card_rel_start)}/TB")
        if has_fade_in:
            v_parts.append(f"fade=t=in:st=0:d={_num(t_in)}:alpha=1")
        if has_fade_out:
            v_parts.append(f"fade=t=out:st={_num(visible)}:d={_num(out_d)}:alpha=1")
    v_parts.append(f"setpts=PTS-STARTPTS+{_num(local_start)}/TB[{vlabel}]")
    return [
        ",".join(chain),
        ",".join(v_parts),
        f"[{prev}][{vlabel}]overlay={vpos}:eval={eval_mode}:eof_action=pass:repeatlast=0:format={overlay_format}[{bg_label}]",
        f"[{bg_label}][{label}]overlay={pos}:eval={eval_mode}:eof_action=pass:repeatlast=0:format={overlay_format}[{out}]",
    ]
