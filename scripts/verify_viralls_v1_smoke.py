"""Smoke check thật cho Packet V1: yt-dlp ingest -> contact sheet -> Gemini 3.1 Flash Lite Vision."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from hbt.viralls.ingest import ingest_source  # noqa: E402
from hbt.viralls.models import (  # noqa: E402
    MAX_FREEZE_CALLOUT_BEATS,
    MAX_INTENSITY_FIVE_BEATS,
    STRONG_IMPACT_FX,
    VIRALLS_AI_MODEL,
)
from hbt.viralls.vision_director import generate_viralls_script  # noqa: E402

DEFAULT_CANDIDATE_URLS = (
    "https://youtube.com/shorts/haMsryafUBQ",
    "https://youtube.com/shorts/csQSwuGfeBM",
)


def run_smoke(urls: list[str], tone: str = "shock_twist") -> int:
    smoke_dir = REPO_ROOT / "workspace" / "viralls" / "_smoke"
    smoke_dir.mkdir(parents=True, exist_ok=True)

    ingest_res = None
    last_err: Exception | None = None
    for url in urls:
        try:
            print(f"[SMOKE] Thử tải nguồn thật: {url}")
            ingest_res = ingest_source(
                url,
                smoke_dir,
                workspace_dir=REPO_ROOT / "workspace",
            )
            break
        except Exception as exc:
            last_err = exc
            print(f"[SMOKE] Bỏ qua {url} vì lỗi: {exc}")

    if ingest_res is None:
        raise RuntimeError(f"Không tải được clip smoke nào ({last_err})")

    src_meta = ingest_res.source_meta
    credit_label = src_meta.default_credit_label()
    assert ingest_res.source_path.is_file(), "Thiếu build/source.mp4 sau khi tải"
    assert src_meta.channel_name or src_meta.channel_handle, (
        "Không bóc được channel_name/handle"
    )
    assert credit_label.strip(), "credit_label không được rỗng"

    cs_path = smoke_dir / "contact_sheet.jpg"
    script_res = generate_viralls_script(
        ingest_res.source_path,
        src_meta,
        tone=tone,
        transcript=ingest_res.transcript,
        contact_sheet_path=cs_path,
        allow_offline_fallback=False,
    )

    assert script_res.model == VIRALLS_AI_MODEL
    assert script_res.used_fallback is False, "Cấm fallback offline trong smoke gate"
    assert cs_path.is_file(), "Thiếu contact_sheet.jpg"
    assert 5 <= len(script_res.beats) <= 10, (
        f"Số beat ngoài [5, 10]: {len(script_res.beats)}"
    )

    dur = script_res.contact_sheet.duration_sec
    for beat in script_res.beats:
        assert 0.0 <= beat.src_start < beat.src_end <= dur + 0.05, (
            f"Beat {beat.id} ngoài biên [0, {dur}]: [{beat.src_start}, {beat.src_end}]"
        )

    n_five = sum(1 for b in script_res.beats if b.intensity == 5)
    n_freeze = sum(1 for b in script_res.beats if b.impact_fx == "freeze_red_callout")
    assert n_five <= MAX_INTENSITY_FIVE_BEATS, f"Vượt trần intensity==5: {n_five}"
    assert n_freeze <= MAX_FREEZE_CALLOUT_BEATS, (
        f"Vượt trần freeze_red_callout: {n_freeze}"
    )

    for i in range(1, len(script_res.beats)):
        prev_fx = script_res.beats[i - 1].impact_fx
        curr_fx = script_res.beats[i].impact_fx
        assert not (prev_fx in STRONG_IMPACT_FX and curr_fx in STRONG_IMPACT_FX), (
            f"Hai beat liên tiếp dùng impact_fx mạnh: {script_res.beats[i - 1].id}, {script_res.beats[i].id}"
        )

    assert script_res.thumbnail_hook.strip(), "Thiếu thumbnail_hook"
    assert script_res.hero_beat_id in {b.id for b in script_res.beats}, (
        "hero_beat_id không hợp lệ"
    )

    out_payload = {
        "model": script_res.model,
        "used_fallback": script_res.used_fallback,
        "source": src_meta.model_dump(mode="json"),
        "credit_label": credit_label,
        "headline_text": script_res.headline_text,
        "thumbnail_hook": script_res.thumbnail_hook,
        "hero_beat_id": script_res.hero_beat_id,
        "thumbnail": script_res.thumbnail.model_dump(mode="json"),
        "contact_sheet": {
            "path": str(script_res.contact_sheet.image_path),
            "width": script_res.contact_sheet.width,
            "height": script_res.contact_sheet.height,
            "frame_count": script_res.contact_sheet.frame_count,
            "duration_sec": script_res.contact_sheet.duration_sec,
        },
        "beats": [b.model_dump(mode="json") for b in script_res.beats],
    }

    out_json = smoke_dir / "script_check.json"
    out_json.write_text(
        json.dumps(out_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n=== VIRALLS V1 SMOKE PASS ===")
    print(f"URL: {src_meta.url}")
    print(
        f"Channel: {src_meta.channel_name} ({src_meta.channel_handle}) -> {credit_label}"
    )
    print(
        f"Duration: {dur:.2f}s | Contact Sheet: {cs_path} ({script_res.contact_sheet.width}x{script_res.contact_sheet.height}, {script_res.contact_sheet.frame_count} frames)"
    )
    print(f"Headline: {script_res.headline_text}")
    print(
        f"Thumbnail Hook: {script_res.thumbnail_hook} | Hero Beat: {script_res.hero_beat_id}"
    )
    print("\n| ID | Role | Int | Mốc cắt | Mode | Impact FX | Focus XY | Lời đọc |")
    print("| :--- | :--- | :---: | :---: | :--- | :--- | :---: | :--- |")
    for b in script_res.beats:
        print(
            f"| {b.id} | {b.beat_role} | {b.intensity} | {b.src_start:.2f}–{b.src_end:.2f}s | "
            f"{b.orig_audio_mode} | {b.impact_fx} | {b.focus_xy} | {b.voice} |"
        )
    print(f"\nSaved: {out_json}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Smoke check thật cho Viralls Packet V1"
    )
    parser.add_argument("--url", help="URL clip công khai để thử nghiệm")
    parser.add_argument(
        "--tone",
        default="shock_twist",
        help="Giọng điệu: shock_twist|myth_reveal|dramatic_narration",
    )
    args = parser.parse_args()
    urls = [args.url] if args.url else list(DEFAULT_CANDIDATE_URLS)
    return run_smoke(urls, tone=args.tone)


if __name__ == "__main__":
    raise SystemExit(main())
