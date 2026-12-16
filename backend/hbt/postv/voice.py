"""Giọng đọc PostV: re-export lõi `hbt.shared.tts` + chia vai & kế hoạch đọc PostV (6c, 6d)."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hbt.postv.models import PostvProject
from hbt.postv.voice_normalize import normalize_postv_voice
from hbt.shared.tts import (
    BACKEND_DIR,
    CHARS_PER_SECOND,
    DEFAULT_NARRATOR,
    FAKE_VOICES,
    GAP_SECONDS,
    POLL_SECONDS,
    SAMPLE_RATE,
    VIENEU_VERSION,
    WEIGHTS_REPO,
    WORKER,
    WORKER_REV,
    FakeVoice,
    FileVoice,
    SynthItem,
    VieNeuProvider,
    VoiceError,
    VoiceInfo,
    VoiceProvider,
    VoiceStatus,
    VoiceUnavailable,
    _drain_progress,
    _kill,
    _write_tone,
    cache_key,
    join_wavs,
    parse_voice_label,
    venv_python,
    wav_seconds,
)

NARRATOR, POST = "narrator", "post"


# ------------------------------------------------------------------ chia giọng cho từng người
def segment_speaker(role: str, ref: str | None, speaker: str | None) -> str:
    """Ai đọc đoạn: ghi tay giữ nguyên; còn lại post->post, comment->id, khác->narrator."""
    if speaker:
        return speaker
    if role == "post":
        return POST
    if role == "comment" and ref:
        return ref
    return NARRATOR


def resolve_cast(
    speakers: Sequence[str], manual: dict[str, str], seed: int, voices: Sequence[VoiceInfo]
) -> dict[str, str]:
    """Giọng của từng người: ô chọn tay > người dẫn mặc định Adam > bốc theo `seed`."""
    by_id = {v.id: v for v in voices}
    for who, vid in manual.items():
        if who in speakers and vid not in by_id:
            raise VoiceError(f"Giọng '{vid}' của '{who}' không có trong danh sách giọng")
    cast = {s: manual[s] for s in speakers if s in manual}
    if NARRATOR in speakers and NARRATOR not in cast:
        cast[NARRATOR] = DEFAULT_NARRATOR if DEFAULT_NARRATOR in by_id else voices[0].id
    pool = sorted(voices, key=lambda v: v.id)
    random.Random(seed).shuffle(pool)
    used = set(cast.values())
    last_gender = by_id[cast[speakers[0]]].gender if speakers[0] in cast else ""
    for who in speakers:
        if who in cast:
            last_gender = by_id[cast[who]].gender or last_gender
            continue
        free = [v for v in pool if v.id not in used] or pool
        other = [v for v in free if v.gender and v.gender != last_gender]
        pick = (other or free)[0]
        cast[who] = pick.id
        used.add(pick.id)
        last_gender = pick.gender or last_gender
    return {s: cast[s] for s in speakers}


@dataclass
class VoicePlanItem:
    index: int  # chỉ số đoạn trong `project.segments`
    speaker: str
    voice_id: str
    text: str

    @property
    def key(self) -> str:
        return cache_key(self.text, self.voice_id)


@dataclass
class VoiceResult:
    file: Path
    seconds: float
    segments: list[dict]
    cast: dict[str, str]
    generated: int
    cached: int
    signature: str


Progress = Callable[[float, str, str], None]
DetailProgress = Callable[[dict[str, Any]], None]


def plan_signature(plan: Sequence[VoicePlanItem]) -> str:
    return hashlib.sha256("|".join(p.key for p in plan).encode()).hexdigest()[:16]


def synthesize_plan(
    plan: Sequence[VoicePlanItem],
    folder: Path,
    provider: VoiceProvider,
    cast: dict[str, str],
    progress: Progress | None = None,
    post_gaps: Sequence[float] | None = None,
    on_detail: DetailProgress | None = None,
) -> VoiceResult:
    """Sinh (bỏ qua đoạn đã có trong cache) rồi nối thành `voice.wav` ở thư mục dự án."""
    total = len(plan)
    cache = folder / "build" / "voice"
    cache.mkdir(parents=True, exist_ok=True)

    def emit_detail(current: int, msg: str) -> None:
        if on_detail is None:
            return
        safe_total = max(total, 1)
        cur = min(max(current, 0), safe_total)
        on_detail(
            {
                "step": "voice",
                "current": cur,
                "total": safe_total,
                "percent": round(cur / safe_total * 100),
                "message": msg,
            }
        )

    def report(done: int, msg: str) -> None:
        if progress:
            progress(3 + 92 * done / max(total, 1), "voice", msg)

    paths = [cache / f"{p.key}.wav" for p in plan]
    todo = [k for k, path in enumerate(paths) if not path.is_file()]
    cached = total - len(todo)
    if cached:
        msg = f"Dùng lại {cached}/{total} đoạn đã có"
        report(cached, msg)
        emit_detail(cached, f"Đang đọc đoạn {cached}/{total}...")
    if todo:
        items = [SynthItem(plan[k].text, plan[k].voice_id, paths[k]) for k in todo]

        def on_item(i: int, state: str) -> None:
            idx_1 = min(total, cached + i + 1)
            if state == "begin":
                n = cached + i
                msg = f"Đang đọc đoạn {n + 1}/{total}"
                report(n, msg)
                emit_detail(idx_1, f"Đang đọc đoạn {idx_1}/{total}...")
            else:
                n = cached + i + 1
                msg = f"Xong đoạn {n}/{total}"
                report(n, msg)
                emit_detail(n, msg)

        provider.synthesize_many(items, on_item)
    elif total:
        emit_detail(total, f"Xong đoạn {total}/{total}")
    if progress:
        progress(96, "voice", "Đang nối các đoạn")
    out = folder / "voice.wav"
    for old in folder.glob("voice.*"):
        if old.is_file() and old.name != "voice.wav":
            old.unlink()
    spans = join_wavs(paths, out, post_gaps=post_gaps)
    segments = [
        {"index": p.index, "speaker": p.speaker, "voice_id": p.voice_id, "start": a, "end": b}
        for p, (a, b) in zip(plan, spans, strict=True)
    ]
    sig = plan_signature(plan)
    meta = {"signature": sig, "seconds": spans[-1][1], "segments": segments, "cast": cast}
    (folder / "build").mkdir(exist_ok=True)
    (folder / "build" / "voice_segments.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return VoiceResult(out, spans[-1][1], segments, cast, len(todo), cached, sig)


def speakers_of(project: PostvProject) -> list[str]:
    """Những người có lời đọc, theo thứ tự xuất hiện (người dẫn trước nếu có đoạn của họ)."""
    seen: list[str] = []
    for seg in project.segments:
        if not seg.voice.strip():
            continue
        who = segment_speaker(seg.role, seg.ref, seg.speaker)
        if who not in seen:
            seen.append(who)
    return seen


def build_plan(
    project: PostvProject, voices: Sequence[VoiceInfo]
) -> tuple[list[VoicePlanItem], dict[str, str]]:
    """Kế hoạch sinh giọng: mỗi đoạn có lời -> (người đọc, giọng, chữ)."""
    speakers = speakers_of(project)
    if not speakers:
        raise VoiceError("Chưa có đoạn nào có lời đọc")
    cast = resolve_cast(speakers, project.voice.cast, project.voice.seed, voices)
    plan = []
    for i, seg in enumerate(project.segments):
        text = normalize_postv_voice(seg.voice.strip())
        if not text:
            continue
        who = segment_speaker(seg.role, seg.ref, seg.speaker)
        plan.append(VoicePlanItem(i, who, cast[who], text))
    return plan, cast


def voice_cache_size(folder: Path) -> int:
    d = folder / "build" / "voice"
    return sum(f.stat().st_size for f in d.glob("*.wav")) if d.is_dir() else 0


__all__ = [
    "BACKEND_DIR",
    "CHARS_PER_SECOND",
    "DEFAULT_NARRATOR",
    "FAKE_VOICES",
    "FakeVoice",
    "FileVoice",
    "GAP_SECONDS",
    "NARRATOR",
    "POLL_SECONDS",
    "POST",
    "SAMPLE_RATE",
    "SynthItem",
    "VIENEU_VERSION",
    "VieNeuProvider",
    "VoiceError",
    "VoiceInfo",
    "VoicePlanItem",
    "VoiceProvider",
    "VoiceResult",
    "VoiceStatus",
    "VoiceUnavailable",
    "WEIGHTS_REPO",
    "WORKER",
    "WORKER_REV",
    "_drain_progress",
    "_kill",
    "_write_tone",
    "build_plan",
    "cache_key",
    "join_wavs",
    "parse_voice_label",
    "plan_signature",
    "resolve_cast",
    "segment_speaker",
    "speakers_of",
    "synthesize_plan",
    "venv_python",
    "voice_cache_size",
    "wav_seconds",
]


def _install_shim_proxy() -> None:
    import sys
    import types

    from hbt.shared import tts as _shared_tts
    from hbt.shared.tts import provider as _shared_provider

    _forwarded = frozenset(
        {"VIENEU_VERSION", "WEIGHTS_REPO", "WORKER", "WORKER_REV", "venv_python"}
    )

    class _VoiceShimModule(types.ModuleType):
        def __setattr__(self, name: str, value: Any) -> None:
            super().__setattr__(name, value)
            if name in _forwarded:
                setattr(_shared_provider, name, value)
                setattr(_shared_tts, name, value)

    mod = sys.modules.get(__name__)
    if mod is not None and type(mod) is types.ModuleType:
        mod.__class__ = _VoiceShimModule


_install_shim_proxy()
