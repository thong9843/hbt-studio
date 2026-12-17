"""Quản lý thư viện meme / sticker local (library/memes/) theo §6 và CH5."""

from __future__ import annotations

import logging
import random
from pathlib import Path

from PIL import Image

from hbt.chatting.models import VALID_STICKER_TAGS
from hbt.shared.ffmpeg_utils import run_ffmpeg_low_prio as run_ffmpeg
from hbt.shared.media_library import (
    SUPPORTED_IMAGE_EXTS as SUPPORTED_IMAGE_EXTS,
)
from hbt.shared.media_library import (
    SUPPORTED_VIDEO_EXTS,
    load_memes_metadata,
    resolve_memes_dir,
)
from hbt.shared.media_library import (
    extract_meme_audio as extract_meme_audio,
)
from hbt.shared.media_library import (
    get_meme_metadata as get_meme_metadata,
)
from hbt.shared.media_library import (
    resolve_meme_or_sticker_path as resolve_meme_or_sticker_path,
)
from hbt.shared.media_library import (
    resolve_sfx_path as resolve_sfx_path,
)

logger = logging.getLogger(__name__)


EMOJI_TAG_MAP = {
    "gian": ["🤬", "🔨", "🔥", "😡", "💢", "👿", "😤"],
    "cuoi": ["🤣", "😂", "😹", "😆", "😅", "🤪"],
    "soc": ["👁️👄👁️", "😱", "😳", "🤯", "😮", "🙀"],
    "khoc": ["😭", "😢", "🥺", "😿", "💔"],
    "ngai": ["🤡", "🌚", "👀", "😬", "🙈"],
    "yeu": ["❤️", "💖", "😍", "🥰", "💕", "😘"],
    "nghi": ["🤔", "🤨", "🧐"],
    "can": ["😑", "😐", "🫥", "🤐"],
    "bat_luc": ["🤦", "🤦‍♂️", "🤦‍♀️", "😮‍💨", "💀", "⚰️"],
    "ok": ["👍", "👌", "✅", "💯"],
}


def get_memes_dir(library_dir: Path) -> Path:
    return resolve_memes_dir(library_dir)


def find_meme_by_emojis(
    library_dir: Path,
    text: str,
    used_memes: set[str] | None = None,
) -> Path | None:
    """Nhận diện cụm emoji cuối câu (vd: 🤬🔨🔥, 🤣🤣🤣, 👁️👄👁️) và xoay vòng meme không lặp lại."""
    memes_dir = get_memes_dir(library_dir)
    meta_list = load_memes_metadata(library_dir)

    # 1. Tìm tất cả meme khớp emoji đạt điểm cao nhất (kèm tag chính nếu cần fallback xoay vòng)
    scored: list[tuple[int, Path, list[str]]] = []
    for m in meta_list:
        emojis = m.get("emojis", [])
        score = sum(text.count(em) for em in emojis)
        if score > 0:
            cand = memes_dir / m["file"]
            if cand.is_file():
                scored.append((score, cand, m.get("tags", [])))

    if scored:
        max_score = max(s for s, _, _ in scored)
        top_cands = [p for s, p, _ in scored if s == max_score]
        if used_memes is not None:
            unused = [p for p in top_cands if p.name not in used_memes]
            if unused:
                chosen = random.choice(unused)
                used_memes.add(chosen.name)
                return chosen
            # Nếu ứng viên khớp trực tiếp đã dùng hết -> xoay vòng trong cùng nhóm tag
            first_tags = scored[0][2]
            if first_tags:
                tag_pick = pick_sticker(library_dir, first_tags[0], used_memes=used_memes)
                if tag_pick is not None:
                    return tag_pick
            # Fallback nếu tag chỉ có duy nhất clip này: reset và chọn lại
            used_memes.difference_update({p.name for p in top_cands})
            chosen = random.choice(top_cands)
            used_memes.add(chosen.name)
            return chosen
        return random.choice(top_cands)

    # 2. So khớp theo nhóm cảm xúc emoji chung kèm xoay vòng used_memes
    if "👁️👄👁️" in text or "👁👄👁" in text:
        return pick_sticker(library_dir, "soc", used_memes=used_memes)

    scores = {}
    for tag, emojis in EMOJI_TAG_MAP.items():
        score = sum(text.count(em) for em in emojis)
        if score > 0:
            scores[tag] = score
    if scores:
        best_tag = max(scores.items(), key=lambda x: x[1])[0]
        return pick_sticker(library_dir, best_tag, used_memes=used_memes)

    return None


def load_index(library_dir: Path) -> dict[str, list[str]]:
    """Đọc index.json và tổng hợp danh sách file theo từng tag hợp lệ."""
    metadata = load_memes_metadata(library_dir)
    res = {tag: [] for tag in sorted(VALID_STICKER_TAGS)}
    for item in metadata:
        fname = item.get("file", "")
        for t in item.get("tags", []):
            if t in res and fname and fname not in res[t]:
                res[t].append(fname)
    return res


def count_stickers_per_tag(library_dir: Path) -> dict[str, int]:
    """Đếm số meme/sticker theo từng tag."""
    index = load_index(library_dir)
    return {tag: len(index.get(tag, [])) for tag in sorted(VALID_STICKER_TAGS)}


def pick_sticker(
    library_dir: Path,
    tag: str,
    seed: int = 0,  # Giữ tham số tương thích ngược, dùng random.choice xoay vòng
    used_memes: set[str] | None = None,
) -> Path | None:
    """Chọn ngẫu nhiên file meme/sticker theo tag, loại trừ `used_memes` và tự reset khi hết kho."""
    _ = seed
    if tag not in VALID_STICKER_TAGS:
        logger.warning("Tag sticker không hợp lệ: %s", tag)
        return None

    memes_dir = get_memes_dir(library_dir)
    index = load_index(library_dir)
    files = index.get(tag, [])

    if not files:
        logger.warning("Tag '%s' chưa có file meme nào trong %s", tag, memes_dir)
        return None

    # Gom toàn bộ đường dẫn tồn tại trên đĩa
    existing_paths: list[Path] = []
    for fname in files:
        full_path = memes_dir / fname
        if full_path.is_file():
            existing_paths.append(full_path)
            continue
        sub_path = memes_dir / tag / fname
        if sub_path.is_file():
            existing_paths.append(sub_path)

    if not existing_paths:
        logger.warning("File meme không tồn tại trong %s cho tag '%s'", memes_dir, tag)
        return None

    if used_memes is None:
        return random.choice(existing_paths)

    unused = [p for p in existing_paths if p.name not in used_memes]
    if not unused:
        # Toàn bộ kho clip của tag đã dùng hết -> reset nhóm clip này để xoay vòng lượt mới
        used_memes.difference_update({p.name for p in existing_paths})
        unused = existing_paths

    chosen = random.choice(unused)
    used_memes.add(chosen.name)
    return chosen


def remove_green_screen(img: Image.Image) -> Image.Image:
    """Tách phông xanh lá (colorkey #00FF00) sang nền trong suốt qua bytearray."""
    rgba = img.convert("RGBA")
    raw_bytes = bytearray(rgba.tobytes())
    for i in range(0, len(raw_bytes), 4):
        r = raw_bytes[i]
        g = raw_bytes[i + 1]
        b = raw_bytes[i + 2]
        a = raw_bytes[i + 3]
        if g > 115 and g > r * 1.25 and g > b * 1.25:
            raw_bytes[i + 3] = 0
        elif g > 100 and g > r * 1.15 and g > b * 1.15:
            edge_alpha = max(0, int(a * (1.0 - (g - max(r, b)) / 60.0)))
            raw_bytes[i + 3] = edge_alpha

    res = Image.frombytes("RGBA", rgba.size, bytes(raw_bytes))
    rgba.close()
    return res


def load_sticker_or_meme_image(
    file_path: Path, cache_dir: Path | None = None, start_time: float = 0.0
) -> Image.Image | None:
    """Nạp ảnh sticker từ file ảnh hoặc trích frame video meme phông xanh tại mốc cao trào."""
    if not file_path.is_file():
        return None

    ext = file_path.suffix.lower()

    # 1. Nếu là file ảnh tĩnh
    if ext in SUPPORTED_IMAGE_EXTS:
        try:
            return Image.open(file_path).convert("RGBA")
        except Exception as e:
            logger.warning("Lỗi mở ảnh %s: %s", file_path, e)
            return None

    # 2. Nếu là clip video phông xanh (mp4, mov, webm)
    if ext in SUPPORTED_VIDEO_EXTS:
        st_tag = int(start_time * 10)
        if cache_dir:
            cache_dir.mkdir(parents=True, exist_ok=True)
            frame_png = cache_dir / f"{file_path.stem}_s{st_tag}.png"
        else:
            frame_png = file_path.with_suffix(f".thumb_s{st_tag}.png")

        if not frame_png.is_file():
            try:
                ss_pos = round(start_time + 0.3, 2)
                run_ffmpeg(
                    [
                        "-y",
                        "-v",
                        "error",
                        "-threads",
                        "2",
                        "-ss",
                        str(ss_pos),
                        "-i",
                        str(file_path),
                        "-vframes",
                        "1",
                        str(frame_png),
                    ]
                )
            except Exception as e:
                logger.warning("Lỗi trích frame từ video meme %s: %s", file_path, e)
                return None

        if frame_png.is_file():
            try:
                with Image.open(frame_png) as raw_img:
                    return remove_green_screen(raw_img)
            except Exception as e:
                logger.warning("Lỗi xử lý frame meme %s: %s", frame_png, e)
                return None

    return None
