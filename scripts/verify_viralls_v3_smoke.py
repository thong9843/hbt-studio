"""Artifact Gate V3 thật: Publish Kit nguồn/References + 6 ảnh bìa (9:16 + 3:2) & red_spotlight."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from hbt.config import BRAND_DIR  # noqa: E402
from hbt.shared.pillow_utils import load_cached_font  # noqa: E402
from hbt.shared.thumbnail_pro import (  # noqa: E402
    COVER_9X16_SIZE,
    RED_SPOTLIGHT_MIN_LABEL_GAP_PX,
    THUMBNAIL_PRESETS,
    VIRALLS_3X2_SIZE,
)
from hbt.viralls.effects import FONT_BOLD, FONT_EXTRABOLD  # noqa: E402
from hbt.viralls.models import VirallsProject  # noqa: E402
from hbt.viralls.packaging import (
    generate_viralls_publish_kit,
    generate_viralls_thumbnails,
)  # noqa: E402
from hbt.viralls.storage import load_viralls_project  # noqa: E402


def _build_thumbnails_check_board(
    presets: dict[str, Any],
    out_png: Path,
) -> Path:
    col_w = 480
    top_h = int(round(col_w * 16 / 9))  # 853 -> dùng 854 chẵn
    bot_h = int(round(col_w * 2 / 3))  # 320
    pad = 24
    header_h = 68
    label_h = 44
    total_w = pad * 4 + col_w * 3
    total_h = header_h + label_h + top_h + pad + bot_h + pad * 2

    board = Image.new("RGB", (total_w, total_h), (14, 17, 24))
    draw = ImageDraw.Draw(board)
    f_head = load_cached_font(FONT_EXTRABOLD, 28)
    f_sub = load_cached_font(FONT_BOLD, 19)
    f_note = load_cached_font(FONT_BOLD, 16)

    draw.text(
        (pad, 20),
        "VIRALLS V3 — CLICKBAIT THUMBNAIL PRO (9:16 + 3:2)",
        font=f_head,
        fill=(250, 204, 21),
    )

    for idx, preset_name in enumerate(THUMBNAIL_PRESETS):
        p_res = presets[preset_name]
        x = pad + idx * (col_w + pad)

        title_txt = f"PRESET: {preset_name.upper()}"
        if preset_name == "red_spotlight" and p_res.label_gap_px_3x2 is not None:
            title_txt += f" (gap={p_res.label_gap_px_3x2}px)"
        draw.text((x, header_h + 8), title_txt, font=f_sub, fill=(255, 255, 255))

        with Image.open(p_res.cover_9x16) as im9:
            r9 = im9.resize((col_w, top_h), Image.Resampling.LANCZOS)
            board.paste(r9, (x, header_h + label_h))
            r9.close()
        draw.text(
            (x + 8, header_h + label_h + 8),
            f"9:16 ({COVER_9X16_SIZE[0]}x{COVER_9X16_SIZE[1]})",
            font=f_note,
            fill=(250, 204, 21),
        )

        y3 = header_h + label_h + top_h + pad
        with Image.open(p_res.youtube_3x2) as im3:
            r3 = im3.resize((col_w, bot_h), Image.Resampling.LANCZOS)
            board.paste(r3, (x, y3))
            r3.close()
        draw.text(
            (x + 8, y3 + 8),
            f"3:2 ({VIRALLS_3X2_SIZE[0]}x{VIRALLS_3X2_SIZE[1]})",
            font=f_note,
            fill=(250, 204, 21),
        )

    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_png.with_name(f"{out_png.stem}.tmp.png")
    board.save(tmp, format="PNG")
    os.replace(tmp, out_png)
    board.close()
    return out_png


def main() -> int:
    ws_dir = REPO_ROOT / "workspace"
    smoke_dir = ws_dir / "viralls" / "_smoke"
    proj: VirallsProject = load_viralls_project(ws_dir, "_smoke")
    src_mp4 = smoke_dir / "build" / "source.mp4"
    assert src_mp4.is_file(), f"Thiếu nguồn smoke V1/V2 tại {src_mp4}"

    renders_dir = smoke_dir / "renders"
    renders_dir.mkdir(parents=True, exist_ok=True)

    # 1. Publish Kit thật qua gemini-3.1-flash-lite
    kit_out = generate_viralls_publish_kit(proj, renders_dir, use_llm=True)
    kit_data = kit_out["publish_kit"]
    pub_txt_path: Path = kit_out["publish_txt"]
    pub_txt = pub_txt_path.read_text(encoding="utf-8")

    assert kit_data["source"] == "gemini", (
        f"Bắt buộc gọi gemini thật, nhận: {kit_data['source']}"
    )
    assert len(kit_data["titles"]) == 3
    assert len({t.lower() for t in kit_data["titles"]}) == 3
    assert "Credit:" in pub_txt and "@BảnTinMeoMeo" in pub_txt
    assert "https://www.youtube.com/watch?v=haMsryafUBQ" in pub_txt
    assert "References:" in pub_txt

    # 2. Trích khung nét nhất + sinh đủ 6 ảnh bìa (3 preset x 2 khổ)
    thumb_out = generate_viralls_thumbnails(
        proj,
        src_mp4,
        renders_dir,
        build_dir=smoke_dir / "build",
        brand_dir=BRAND_DIR,
        all_presets=True,
    )
    presets = thumb_out["presets"]
    assert len(presets) == 3
    for preset_name in THUMBNAIL_PRESETS:
        p_res = presets[preset_name]
        assert p_res.cover_9x16.is_file()
        assert p_res.youtube_3x2.is_file()
        with Image.open(p_res.cover_9x16) as im9:
            assert im9.size == COVER_9X16_SIZE
        with Image.open(p_res.youtube_3x2) as im3:
            assert im3.size == VIRALLS_3X2_SIZE

    red_res = presets["red_spotlight"]
    assert red_res.label_gap_px_3x2 is not None
    assert red_res.label_gap_px_3x2 >= RED_SPOTLIGHT_MIN_LABEL_GAP_PX, (
        f"red_spotlight 3:2 chạm nhãn trên: {red_res.label_gap_px_3x2}px"
    )
    assert red_res.circle_bbox_3x2[3] <= red_res.text_bbox_3x2[1]

    board_path = _build_thumbnails_check_board(
        presets,
        smoke_dir / "viralls_thumbnails_check.png",
    )

    scores = thumb_out["hero_scores"]
    winner_score = max(s["sharpness"] for s in scores)
    report = {
        "publish_kit_source": kit_data["source"],
        "publish_kit_model": kit_data["model"],
        "titles": kit_data["titles"],
        "source_credit": kit_data["source_credit"],
        "source_url": kit_data["source_url"],
        "hero_beat_id": thumb_out["hero_beat_id"],
        "hero_laplacian_scores": scores,
        "hero_winner_sharpness": winner_score,
        "red_spotlight_3x2_label_gap_px": red_res.label_gap_px_3x2,
        "red_spotlight_3x2_circle_bbox": red_res.circle_bbox_3x2,
        "red_spotlight_3x2_label_bbox": red_res.label_bbox_3x2,
        "red_spotlight_3x2_text_bbox": red_res.text_bbox_3x2,
        "board_path": str(board_path),
    }
    (smoke_dir / "v3_smoke_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n=== VIRALLS V3 REAL SMOKE REPORT ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("\n--- publish.txt ---")
    print(pub_txt)
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
