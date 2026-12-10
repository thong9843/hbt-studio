"""Runner cô lập cho động cơ HBT Core (`auto`, `images`, `prepare`)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hbt.models import Voice
from hbt.pipeline import cancel
from hbt.pipeline.cancel import RenderCancelled

if TYPE_CHECKING:
    from hbt.jobs import Job, JobManager

log = logging.getLogger(__name__)


def run_hbt_core_auto(manager: JobManager, job: Job) -> None:
    """Thực thi chuỗi tự động HBT Core: VieNeu-TTS -> BGM acrossfade -> SFX -> Render FFmpeg."""
    from hbt.core.render import render_hbt_core_auto
    from hbt.jobs import CANCELLED, DONE, FAILED, write_run_stats

    folder = manager.storage.project_dir(job.slug)
    script = getattr(job, "core_script", None)
    voice_id = getattr(job, "core_voice_id", None)

    try:
        result = render_hbt_core_auto(
            project_dir=folder,
            script=script,
            voice_provider=manager.voice,
            voice_id=voice_id,
            library_dir=manager.library_dir,
            brand_dir=manager.brand_dir,
            fps=job.fps or 60,
            preview=job.preview,
            aspect_mode=getattr(job, "aspect_mode", None) or "fill",
            job_id=job.id,
            progress=job._progress,
            cancel_token=job.token,
        )
        rel = manager.storage.rel
        output = {
            "video": rel(result.video),
            "publish": rel(result.publish),
            "log": rel(result.log),
            "srt": None,
            "cover": None,
            "youtube_cover": None,
            "fps": result.fps,
            "width": result.width,
            "height": result.height,
            "duration": round(result.duration, 3),
            "lufs": -14.0,
            "preview_seconds": None,
            "aligner": "vieneu_microsecond",
            "seconds": round(result.seconds, 1),
            "warnings": result.warnings,
            "bgm_tracks": result.bgm_tracks,
            "sfx_used": result.sfx_used,
            "timings": [t.model_dump(mode="json") for t in result.timings],
        }
        write_run_stats(result.job_dir, result.seconds, False)
        manager._upsert_render_index(
            engine="core",
            slug=job.slug,
            title=getattr(script, "title", None) or job.slug,
            video_path=result.video,
            duration_sec=result.duration,
            publish_path=result.publish,
        )
        job._finish(DONE, output=output)
    except RenderCancelled:
        job._finish(CANCELLED)
    except Exception as e:  # noqa: BLE001
        log.exception("Lỗi job hbt_core_auto: %s", e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)


def run_hbt_core_images(manager: JobManager, job: Job) -> None:
    """Thực thi job sinh ảnh tuần tự 1/N -> N/N cho HBT Core và cập nhật `project.json`."""
    from hbt.app_settings import resolve_cloudflare_config
    from hbt.jobs import CANCELLED, DONE, FAILED
    from hbt.shared.image_gen.cloudflare_flux import (
        CloudflareImageError,
        derive_project_seed,
        generate_scene_image,
    )

    overwrite = bool(getattr(job, "core_images_overwrite", False))
    economy_mode = bool(getattr(job, "core_images_economy", False))

    try:
        account_id, api_token, model = resolve_cloudflare_config(manager.storage.workspace_dir)
        if not account_id or not api_token:
            raise CloudflareImageError(
                "Chưa cấu hình Cloudflare Account ID hoặc API Token. Vào Cài đặt để nhập khóa.",
                code="missing_cloudflare_key",
            )

        project = manager.storage.load(job.slug)
        folder = manager.storage.project_dir(job.slug)
        images_dir = folder / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        core_script_path = folder / "core_script.json"
        core_script_data: dict[str, Any] | None = None
        prompt_by_index: list[str] = []
        if core_script_path.is_file():
            try:
                raw = json.loads(core_script_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("segments"), list):
                    core_script_data = raw
                    prompt_by_index = [
                        str(seg.get("image_prompt") or "").strip()
                        if isinstance(seg, dict)
                        else ""
                        for seg in raw["segments"]
                    ]
            except Exception:  # noqa: BLE001
                core_script_data = None

        total = len(project.scenes)
        seed = derive_project_seed(job.slug)
        generated = 0
        skipped = 0
        saved_images: list[str] = []
        scene1_ref: Path | None = None
        if project.scenes and project.scenes[0].image:
            cand_ref = folder / project.scenes[0].image
            if cand_ref.is_file():
                scene1_ref = cand_ref

        for idx, scene in enumerate(project.scenes, start=1):
            job.token.check()
            rel_img = f"images/scene-{idx:02d}.png"
            dest = images_dir / f"scene-{idx:02d}.png"
            existing_file = folder / scene.image if scene.image else dest

            if not overwrite and existing_file.is_file() and scene.image:
                skipped += 1
                saved_images.append(scene.image)
                if idx == 1:
                    scene1_ref = existing_file
                pct = round((idx / max(1, total)) * 98.0, 1)
                job._progress(
                    pct,
                    "images",
                    f"Giữ ảnh có sẵn cảnh {idx}/{total}",
                    stage="Tự vẽ ảnh 2D",
                    current_beat=idx,
                    total_beats=total,
                )
                continue

            pct_start = round(((idx - 1) / max(1, total)) * 96.0 + 2.0, 1)
            job._progress(
                pct_start,
                "images",
                f"Đang vẽ ảnh cảnh {idx}/{total}",
                stage="Tự vẽ ảnh 2D",
                current_beat=idx,
                total_beats=total,
            )

            raw_prompt = prompt_by_index[idx - 1] if idx - 1 < len(prompt_by_index) else ""
            card_text = " ".join(ln.text for ln in scene.card.lines).strip()
            fallback_ctx = f"{card_text}. {scene.voice}".strip(". ")
            fallback_ref = images_dir / "scene-01.png"
            reference_image = (
                (scene1_ref if scene1_ref and scene1_ref.is_file() else fallback_ref)
                if idx > 1
                else None
            )
            if reference_image is not None and not reference_image.is_file():
                reference_image = None

            generate_scene_image(
                raw_prompt,
                dest,
                account_id=account_id,
                api_token=api_token,
                model=model,
                seed=seed,
                reference_image=reference_image,
                economy_mode=economy_mode,
                fallback_context=fallback_ctx,
            )
            generated += 1

            latest = manager.storage.load(job.slug)
            actual_rel = rel_img
            if idx - 1 < len(latest.scenes):
                latest.scenes[idx - 1].image = rel_img
                manager.storage.save(job.slug, latest)
                reloaded = manager.storage.load(job.slug)
                actual_rel = reloaded.scenes[idx - 1].image or rel_img
                if idx == 1:
                    cand1 = folder / actual_rel
                    if cand1.is_file():
                        scene1_ref = cand1
            saved_images.append(actual_rel)
            if core_script_data is not None and idx - 1 < len(core_script_data["segments"]):
                if isinstance(core_script_data["segments"][idx - 1], dict):
                    core_script_data["segments"][idx - 1]["image"] = actual_rel
                    core_script_path.write_text(
                        json.dumps(core_script_data, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )

            pct_done = round((idx / max(1, total)) * 98.0, 1)
            job._progress(
                pct_done,
                "images",
                f"Đã vẽ xong cảnh {idx}/{total}",
                stage="Tự vẽ ảnh 2D",
                current_beat=idx,
                total_beats=total,
            )

        job._progress(
            100.0,
            "images",
            f"Hoàn tất {total}/{total} ảnh 2D",
            stage="Tự vẽ ảnh 2D",
            current_beat=total,
            total_beats=total,
        )
        job._finish(
            DONE,
            output={
                "slug": job.slug,
                "generated": generated,
                "skipped": skipped,
                "total": total,
                "images": saved_images,
            },
        )
    except RenderCancelled:
        job._finish(CANCELLED)
    except CloudflareImageError as e:
        job._finish(FAILED, error=str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("Lỗi job hbt_core_images: %s", e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)


def run_hbt_core_prepare(manager: JobManager, job: Job) -> None:
    """Thực thi chuỗi 3 pha HBT Core: Kịch bản Gemini -> Giọng VieNeu -> Ảnh 2D Cloudflare."""
    from hbt.app_settings import resolve_cloudflare_config
    from hbt.core.gemini_client import GeminiClientError, generate_script_from_prompt
    from hbt.core.render import sync_script_to_project
    from hbt.core.tts_pipeline import sync_wavs_to_audio_folder
    from hbt.core.voice import synthesize_core_segments
    from hbt.jobs import CANCELLED, DONE, FAILED
    from hbt.shared.image_gen.cloudflare_flux import (
        CloudflareImageError,
        derive_project_seed,
        generate_scene_image,
    )

    opts: dict[str, Any] = getattr(job, "core_prepare_options", {})
    prompt_text = str(opts.get("prompt") or "").strip()
    topic_hint = opts.get("topic")
    model_name = opts.get("model_name")
    script = opts.get("script")
    voice_id = opts.get("voice_id")
    economy_mode = bool(opts.get("economy_mode", False))
    overwrite_images = bool(opts.get("overwrite_images", False))
    warnings: list[str] = []

    try:
        with cancel.use_token(job.token):
            folder = manager.storage.project_dir(job.slug)

            if script is None:
                job._progress(
                    8.0,
                    "script",
                    "Pha 1/3: Đang tạo kịch bản bằng Gemini",
                    stage="Tạo kịch bản",
                )
                script = generate_script_from_prompt(
                    prompt_text,
                    topic_hint=topic_hint,
                    model_name=model_name,
                )
            project = manager.storage.load(job.slug)
            project = sync_script_to_project(project, folder, script)
            manager.storage.save(job.slug, project)

            total = len(script.segments)
            job.total_beats = total
            job._progress(
                25.0,
                "script",
                f"Pha 1/3: Hoàn tất kịch bản {total} cảnh",
                stage="Tạo kịch bản",
                current_beat=total,
                total_beats=total,
            )

            job.token.check()
            job._progress(
                27.0,
                "voice",
                f"Pha 2/3: Đang sinh giọng đọc cho {total} cảnh",
                stage="Sinh giọng đọc",
                current_beat=0,
                total_beats=total,
            )

            def _on_voice_sse(ev: dict[str, Any]) -> None:
                v_pct = float(ev.get("percent", 0))
                pct = round(25.0 + v_pct * 0.30, 1)
                job._progress(
                    pct,
                    "voice",
                    str(ev.get("message", "Đang sinh giọng VieNeu-TTS")),
                    stage="Sinh giọng đọc",
                    current_beat=int(ev.get("current", 0)),
                    total_beats=int(ev.get("total", total)),
                )

            _, timings = synthesize_core_segments(
                script.segments,
                folder,
                voice_provider=manager.voice,
                voice_id=voice_id,
                on_sse_event=_on_voice_sse,
            )
            sync_wavs_to_audio_folder(
                [(t.order, Path(t.wav_path)) for t in timings],
                folder,
            )
            latest_p = manager.storage.load(job.slug)
            latest_p.voice = Voice(file="voice.wav")
            manager.storage.save(job.slug, latest_p)

            core_script_path = folder / "core_script.json"
            script_dict = script.model_dump(mode="json")
            for idx_t, t in enumerate(timings):
                if idx_t < len(script_dict["segments"]):
                    seg_d = script_dict["segments"][idx_t]
                    seg_d["duration"] = round(float(t.duration_s), 2)
                    seg_d["audio_path"] = f"audio/scene_{t.order:02d}.wav"
                    seg_d["start_time"] = round(float(t.start_s), 3)
                    seg_d["end_time"] = round(float(t.end_s), 3)
            core_script_path.write_text(
                json.dumps(script_dict, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            job._progress(
                55.0,
                "voice",
                f"Pha 2/3: Đã sinh xong giọng đọc {total}/{total} cảnh",
                stage="Sinh giọng đọc",
                current_beat=total,
                total_beats=total,
            )

            job.token.check()
            account_id, api_token, cf_model = resolve_cloudflare_config(
                manager.storage.workspace_dir
            )
            if not account_id or not api_token:
                warn_msg = (
                    "Chưa cấu hình Cloudflare Account ID hoặc API Token. "
                    "Đã xong kịch bản và giọng đọc; vào Cài đặt để bật tự vẽ ảnh 2D."
                )
                warnings.append(warn_msg)
                job._progress(
                    100.0,
                    "done",
                    warn_msg,
                    stage="Hoàn tất",
                    current_beat=total,
                    total_beats=total,
                )
                job._finish(
                    DONE,
                    output={
                        "slug": job.slug,
                        "script": script_dict,
                        "generated_images": 0,
                        "total": total,
                        "missing_cloudflare_key": True,
                        "warning": warn_msg,
                        "warnings": warnings,
                    },
                )
                return

            images_dir = folder / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            seed = derive_project_seed(job.slug)
            scene1_ref: Path | None = None
            generated_images = 0

            for idx_i, seg_d in enumerate(script_dict["segments"], start=1):
                job.token.check()
                rel_img = f"images/scene-{idx_i:02d}.png"
                dest = images_dir / f"scene-{idx_i:02d}.png"
                cur_img_rel = str(seg_d.get("image") or "")
                existing_f = folder / cur_img_rel if cur_img_rel else dest

                if not overwrite_images and existing_f.is_file() and cur_img_rel:
                    if idx_i == 1:
                        scene1_ref = existing_f
                    pct = round(55.0 + (idx_i / max(1, total)) * 43.0, 1)
                    job._progress(
                        pct,
                        "images",
                        f"Pha 3/3: Giữ ảnh có sẵn cảnh {idx_i}/{total}",
                        stage="Vẽ ảnh 2D",
                        current_beat=idx_i,
                        total_beats=total,
                    )
                    continue

                pct_s = round(55.0 + ((idx_i - 1) / max(1, total)) * 43.0, 1)
                job._progress(
                    pct_s,
                    "images",
                    f"Pha 3/3: Đang vẽ ảnh cảnh {idx_i}/{total}",
                    stage="Vẽ ảnh 2D",
                    current_beat=idx_i,
                    total_beats=total,
                )

                fallback_ref = images_dir / "scene-01.png"
                ref_img = (
                    (scene1_ref if scene1_ref and scene1_ref.is_file() else fallback_ref)
                    if idx_i > 1
                    else None
                )
                if ref_img is not None and not ref_img.is_file():
                    ref_img = None

                raw_prompt = str(seg_d.get("image_prompt") or "").strip()
                fallback_ctx = f"{seg_d.get('title') or ''}. {seg_d.get('text') or ''}".strip(". ")
                try:
                    generate_scene_image(
                        raw_prompt,
                        dest,
                        account_id=account_id,
                        api_token=api_token,
                        model=cf_model,
                        seed=seed,
                        reference_image=ref_img,
                        economy_mode=economy_mode,
                        fallback_context=fallback_ctx,
                    )
                    generated_images += 1
                except CloudflareImageError as exc:
                    w = f"Vẽ ảnh cảnh {idx_i} lỗi: {exc}"
                    warnings.append(w)
                    log.warning(w)
                    continue

                latest = manager.storage.load(job.slug)
                actual_rel = rel_img
                if idx_i - 1 < len(latest.scenes):
                    latest.scenes[idx_i - 1].image = rel_img
                    manager.storage.save(job.slug, latest)
                    reloaded = manager.storage.load(job.slug)
                    actual_rel = reloaded.scenes[idx_i - 1].image or rel_img
                    if idx_i == 1:
                        cand1 = folder / actual_rel
                        if cand1.is_file():
                            scene1_ref = cand1
                seg_d["image"] = actual_rel
                core_script_path.write_text(
                    json.dumps(script_dict, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                pct_e = round(55.0 + (idx_i / max(1, total)) * 43.0, 1)
                job._progress(
                    pct_e,
                    "images",
                    f"Pha 3/3: Đã vẽ xong cảnh {idx_i}/{total}",
                    stage="Vẽ ảnh 2D",
                    current_beat=idx_i,
                    total_beats=total,
                )

            job._progress(
                100.0,
                "done",
                f"Hoàn tất chuẩn bị {total} cảnh (kịch bản, giọng đọc, ảnh 2D)",
                stage="Hoàn tất",
                current_beat=total,
                total_beats=total,
            )
            job._finish(
                DONE,
                output={
                    "slug": job.slug,
                    "script": script_dict,
                    "generated_images": generated_images,
                    "total": total,
                    "missing_cloudflare_key": False,
                    "warnings": warnings,
                },
            )
    except RenderCancelled:
        job._finish(CANCELLED)
    except GeminiClientError as e:
        job._finish(FAILED, error=e.message)
    except Exception as e:  # noqa: BLE001
        log.exception("Lỗi job hbt_core_prepare: %s", e)
        job._finish(FAILED, error=str(e) or e.__class__.__name__)
