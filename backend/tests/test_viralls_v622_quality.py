"""Unit tests Wave Q1 (V6.2.2) cho Viralls — 100% offline/mock, không gọi mạng."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import numpy as np

from hbt.viralls.compositor.backdrop_baker import bake_static_backdrop
from hbt.viralls.compositor.layout_spec import compute_layout_spec
from hbt.viralls.compositor.stream_renderer import _bake_stat_callout_pill, _blit_stat_callout
from hbt.viralls.director.blueprint import extract_era_year_info
from hbt.viralls.director.story_director import (
    _build_beats_from_merged,
    _maybe_insert_pause_listen_quote,
    assign_peak_stat_callouts,
    check_pause_listen_boundaries,
    snap_pause_listen_window,
    validate_numeric_consistency,
)
from hbt.viralls.media.wikimedia_filter import _passes_positive_gate
from hbt.viralls.models import SourceMeta, VirallsBeat, VirallsStyle


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0


def _write_speech_pause_wav(
    path: Path,
    segments: list[tuple[float, float, bool]],
    *,
    sr: int = 16000,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    for _st, _en, is_speech in segments:
        dur = max(0.05, float(_en) - float(_st))
        n = int(round(dur * sr))
        amp = 0.25 if is_speech else 0.002
        for i in range(n):
            v = int(max(-32767, min(32767, amp * 32767 * math.sin(2 * math.pi * 440.0 * i / sr))))
            frames.extend(struct.pack("<h", v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))
    return path


def test_q1_numeric_consistency_detects_and_repairs_magnitude_drift() -> None:
    clean_facts = {
        "central_subject": "Honda CR-V 2015",
        "core_thesis": "Với hơn bốn trăm triệu, CR-V 10 năm tuổi đối đầu xe hạng B mới.",
        "verified_facts": [
            {"id": "F1", "fact": "Giá mua cũ khoảng hơn bốn trăm triệu đồng (400 triệu)."},
            {"id": "F2", "fact": "Mức tiêu thụ nhiên liệu thực tế khoảng 11 lít mỗi 100 km."},
            {"id": "F3", "fact": "Chi phí bảo dưỡng 5 năm khoảng 9 triệu đồng."},
        ],
    }
    drifted_beats = [
        VirallsBeat(
            id="b01",
            slot_type="hook_bait",
            src_start=0.0,
            src_end=2.5,
            voice="Với hơn bốn trăm triệu, chọn Honda CR-V cũ hay xe mới?",
        ),
        VirallsBeat(
            id="b02",
            slot_type="setup_misdirect",
            src_start=2.5,
            src_end=5.0,
            voice="Nhiều người tưởng chi phí chỉ có 110 lít xăng là sai hoàn toàn.",
        ),
        VirallsBeat(
            id="b03",
            slot_type="tension_clue",
            fact_ids=["F1", "F2"],
            src_start=5.0,
            src_end=8.0,
            voice="Nhưng sự thật bỏ ra hơn bốn mươi triệu mà nuôi tới 11 lít xăng.",
        ),
        VirallsBeat(
            id="b04",
            slot_type="twist_reveal",
            fact_ids=["F3"],
            src_start=8.0,
            src_end=11.0,
            voice="Tưởng đắt nhưng tổng 5 năm bảo dưỡng chỉ tốn 9 triệu.",
        ),
        VirallsBeat(
            id="b05",
            slot_type="closing_payoff",
            src_start=11.0,
            src_end=13.5,
            voice="Đủ bền cho gia đình nhưng chớ quên tiền xăng.",
        ),
    ]

    _raw, viols_before, _ = validate_numeric_consistency(
        clean_facts, drifted_beats, auto_repair=False
    )
    assert len(viols_before) == 2
    assert {v["beat_id"] for v in viols_before} == {"b02", "b03"}

    repaired, viols_after, repairs = validate_numeric_consistency(
        clean_facts, drifted_beats, auto_repair=True
    )
    assert viols_after == []
    assert len(repairs) == 2
    assert "11 lít" in repaired[1].voice
    assert "bốn trăm triệu" in repaired[2].voice
    assert "9 triệu" in repaired[3].voice


def test_q1_pause_listen_snaps_to_clean_silence_and_skips_incomplete(tmp_path: Path) -> None:
    wav = _write_speech_pause_wav(
        tmp_path / "src.wav",
        [
            (0.0, 2.0, True),
            (2.0, 2.4, False),
            (2.4, 5.2, True),
            (5.2, 5.6, False),
            (5.6, 12.5, True),
        ],
    )
    snapped = snap_pause_listen_window(
        wav,
        2.6,
        4.9,
        12.5,
        quote_text="Mở cốp ra là rộng mênh mông luôn",
    )
    assert snapped is not None
    qs, qe = snapped
    assert 1.8 <= (qe - qs) <= 3.8
    assert abs(qs - 2.36) <= 0.12
    assert abs(qe - 5.26) <= 0.12

    # Câu cắt lửng "...của người" -> bắt buộc từ chối và bỏ qua pause_listen
    assert (
        snap_pause_listen_window(
            wav,
            2.4,
            5.2,
            12.5,
            quote_text="làm giảm tuổi của người",
        )
        is None
    )
    # Vùng nói liên tục không có khoảng nghỉ quanh biên -> bắt buộc bỏ qua thay vì cắt lửng
    assert (
        snap_pause_listen_window(
            wav,
            7.2,
            9.8,
            12.5,
            quote_text="Một đoạn thoại hoàn toàn hợp lệ nhưng không có khoảng nghỉ",
        )
        is None
    )

    meta = SourceMeta(duration_sec=12.5, source_has_speech=True)
    beats = [
        VirallsBeat(id="b01", slot_type="hook_bait", src_start=0.0, src_end=2.0, voice="Mở đầu"),
        VirallsBeat(
            id="b02",
            slot_type="tension_clue",
            src_start=6.0,
            src_end=9.0,
            voice="Thân bài",
        ),
        VirallsBeat(
            id="b03", slot_type="closing_payoff", src_start=9.0, src_end=12.0, voice="Chốt"
        ),
    ]
    out_skipped, _ = _maybe_insert_pause_listen_quote(
        beats,
        {
            "punchy_quote_candidates": [
                {"quote": "...giảm tuổi của người", "start_sec": 2.4, "end_sec": 5.0}
            ]
        },
        meta,
        12.5,
        source_path=wav,
        shots=[],
        hard_banned=set(),
        hero_beat_id="b02",
    )
    assert all(b.orig_audio_mode != "pause_listen" for b in out_skipped)

    out_kept, _ = _maybe_insert_pause_listen_quote(
        beats,
        {
            "punchy_quote_candidates": [
                {"quote": "Mở cốp ra là rộng mênh mông luôn", "start_sec": 2.5, "end_sec": 5.1}
            ]
        },
        meta,
        12.5,
        source_path=wav,
        shots=[],
        hard_banned=set(),
        hero_beat_id="b02",
    )
    pl_beats = [b for b in out_kept if b.orig_audio_mode == "pause_listen"]
    assert len(pl_beats) == 1
    assert check_pause_listen_boundaries(out_kept, wav)["clean"] is True


def test_q1_wikimedia_tight_era_window_blocks_camry_xv40_and_2007_2011() -> None:
    assert extract_era_year_info("Toyota Camry 2022") == (2022, True)
    assert extract_era_year_info("Honda CR-V", "Sự thật về Honda CR-V 10 năm tuổi") == (2015, False)

    base = {"width": 1280, "height": 800, "license": "CC-BY-SA"}
    c_2007 = {
        **base,
        "title": "File:2007 Toyota Camry LE sedan.jpg",
        "description": "Toyota Camry 2007",
        "url": "https://upload.wikimedia.org/wikipedia/commons/1/11/camry2007.jpg",
    }
    c_2010 = {
        **base,
        "title": "File:2010 Toyota Camry XLE.jpg",
        "description": "2010 Toyota Camry",
        "url": "https://upload.wikimedia.org/wikipedia/commons/2/22/camry2010.jpg",
    }
    c_xv40 = {
        **base,
        "title": "File:Toyota Camry XV40 silver.jpg",
        "description": "Toyota Camry XV40 exterior",
        "url": "https://upload.wikimedia.org/wikipedia/commons/3/33/camryxv40.jpg",
    }
    c_2017 = {
        **base,
        "title": "File:2017 Toyota Camry SE.jpg",
        "description": "2017 Toyota Camry",
        "url": "https://upload.wikimedia.org/wikipedia/commons/4/44/camry2017.jpg",
    }
    c_2022 = {
        **base,
        "title": "File:2022 Toyota Camry Hybrid XSE.jpg",
        "description": "2022 Toyota Camry Hybrid",
        "url": "https://upload.wikimedia.org/wikipedia/commons/5/55/camry2022.jpg",
    }

    c_classical = {
        **base,
        "title": "File:TOYOTA CAMRY CLASSICAL (1).jpg",
        "description": "Toyota Camry Classical sedan",
        "url": "https://upload.wikimedia.org/wikipedia/commons/3/34/camryclassical.jpg",
    }

    for bad_cand in (c_2007, c_2010, c_xv40, c_2017, c_classical):
        assert not _passes_positive_gate(
            bad_cand,
            entity="Toyota Camry 2022",
            query="Toyota Camry 2022",
            story_subject="Toyota Camry 2022",
            target_brands={"toyota"},
            allow_vintage=False,
            era_year_hint=2022,
            explicit_model_year=True,
        )

    assert _passes_positive_gate(
        c_2022,
        entity="Toyota Camry 2022",
        query="Toyota Camry 2022",
        story_subject="Toyota Camry 2022",
        target_brands={"toyota"},
        allow_vintage=False,
        era_year_hint=2022,
        explicit_model_year=True,
    )

    # Nếu lời beat nhắc rõ đời cũ / thế hệ trước -> cho phép
    assert _passes_positive_gate(
        c_2010,
        entity="Toyota Camry",
        query="Toyota Camry đời cũ",
        story_subject="Toyota Camry",
        target_brands={"toyota"},
        allow_vintage=True,
        era_year_hint=2022,
        voice="So với Toyota Camry thế hệ trước đây...",
        explicit_model_year=True,
    )

    # Niên đại ước lượng tuổi xe (CR-V 10 năm tuổi -> 2015, [2012, 2019])
    crv_2015 = {
        **base,
        "title": "File:2015 Honda CR-V Touring.jpg",
        "description": "2015 Honda CR-V",
        "url": "https://upload.wikimedia.org/wikipedia/commons/6/66/crv2015.jpg",
    }
    crv_rd4 = {
        **base,
        "title": "File:Honda CR-V RD4 exterior.jpg",
        "description": "Honda CR-V RD4",
        "url": "https://upload.wikimedia.org/wikipedia/commons/7/77/crvrd4.jpg",
    }
    assert _passes_positive_gate(
        crv_2015,
        entity="Honda CR-V",
        query="Honda CR-V 2015",
        story_subject="Honda CR-V",
        target_brands={"honda"},
        allow_vintage=False,
        era_year_hint=2015,
        explicit_model_year=False,
    )
    assert not _passes_positive_gate(
        crv_rd4,
        entity="Honda CR-V",
        query="Honda CR-V",
        story_subject="Honda CR-V",
        target_brands={"honda"},
        allow_vintage=False,
        era_year_hint=2015,
        explicit_model_year=False,
    )


def test_q1_stat_callout_selection_layout_non_overlap_and_prebake(tmp_path: Path) -> None:
    beats = [
        VirallsBeat(
            id="b01", slot_type="hook_bait", src_start=0.0, src_end=2.0, voice="Với 400 triệu."
        ),
        VirallsBeat(
            id="b02",
            slot_type="tension_clue",
            src_start=2.0,
            src_end=5.0,
            voice="Chạy phố ăn khoảng 11 lít mỗi 100 km rất đáng cân nhắc.",
        ),
        VirallsBeat(
            id="b03",
            beat_role="evidence",
            slot_type="tension_clue",
            src_start=5.0,
            src_end=7.5,
            voice="",
            orig_audio_mode="pause_listen",
        ),
        VirallsBeat(
            id="b04",
            slot_type="twist_reveal",
            src_start=7.5,
            src_end=10.5,
            voice="Bảo dưỡng 5 năm chỉ hết 9 triệu thôi.",
        ),
        VirallsBeat(
            id="b05",
            slot_type="closing_payoff",
            src_start=10.5,
            src_end=13.0,
            voice="9 triệu cho 5 năm là quá rẻ.",
        ),
    ]
    with_badges = assign_peak_stat_callouts(beats)
    badged = [b for b in with_badges if b.stat_callout]
    assert 1 <= len(badged) <= 2
    assert all(b.slot_type in ("tension_clue", "twist_reveal") for b in badged)
    assert all(len(b.stat_callout or "") <= 16 for b in badged)
    assert with_badges[0].stat_callout is None
    assert with_badges[2].stat_callout is None  # pause_listen không gắn badge
    assert with_badges[4].stat_callout is None  # closing_payoff không gắn badge

    built, _ = _build_beats_from_merged(
        [
            {
                "id": "b01",
                "slot_type": "tension_clue",
                "src_start": 0.0,
                "src_end": 3.0,
                "voice": "Chênh lệch thực tế giúp giảm 10 đến 20 tuổi sinh học.",
                "stat_callout": "GIẢM 10 - 20 TUỔI",
            }
        ],
        dur=10.0,
        shots=[],
        hard_banned=set(),
        spoiler_set=set(),
        lock_source_video=False,
        narrative_mode="plot_twist_misdirect",
        callout_reveal_mode="off",
        preset="standard_65s",
    )
    assert built[0].stat_callout is None
    rebuilt = assign_peak_stat_callouts(built)
    assert rebuilt[0].stat_callout is not None
    assert len(rebuilt[0].stat_callout) <= 16
    assert "TUỔ " not in rebuilt[0].stat_callout and not rebuilt[0].stat_callout.endswith("TUỔ")

    # Kiểm tra LayoutSpec 0 va chạm bounding box trên cả 16:9 và 9:16
    for mode, asp in (("headline_frame", 16 / 9), ("smart_blur", 9 / 16)):
        lay = compute_layout_spec(frame_layout=mode, src_aspect=asp)
        sx0, sy0, sw, sh = lay.stat_callout_rect
        sc_box = (sx0, sy0, sx0 + sw, sy0 + sh)
        assert sx0 >= lay.stage_rect[0]
        assert sy0 >= lay.stage_rect[1]
        assert sx0 + sw <= lay.text_right

        kar_box = (lay.text_left, lay.karaoke_bottom_y - 120, lay.text_right, lay.karaoke_bottom_y)
        wm_box = (
            lay.watermark_right_x - 100,
            lay.watermark_y,
            lay.watermark_right_x,
            lay.watermark_y + 80,
        )
        assert not _boxes_overlap(sc_box, kar_box)
        assert not _boxes_overlap(sc_box, wm_box)
        if lay.has_headline:
            head_box = (lay.text_left, lay.headline_y, lay.text_right, lay.stage_rect[1] - 10)
            assert not _boxes_overlap(sc_box, head_box)

        bd = bake_static_backdrop(
            VirallsStyle(frame_layout=mode, headline_text="SỰ THẬT CAMRY"),
            lay,
            brand_dir=tmp_path,
        )
        wb_x, wb_y = bd.wiki_badge_xy
        wb_h, wb_w = bd.wiki_badge_rgb_u16.shape[:2]
        assert not _boxes_overlap(sc_box, (wb_x, wb_y, wb_x + wb_w, wb_y + wb_h))

        pill = _bake_stat_callout_pill("9 TRIỆU / 5 NĂM", lay, is_twist=True)
        assert pill is not None
        frame = np.zeros((lay.height, lay.width, 3), dtype=np.uint8)
        _blit_stat_callout(frame, pill, beat_local_s=0.18, height=lay.height)
        assert int(frame.sum()) > 0
