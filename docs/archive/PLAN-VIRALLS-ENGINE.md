# PLAN-VIRALLS-ENGINE — Động cơ thứ 5: Viralls (`/viralls`)

## 0. Ràng buộc Hệ thống & Kỷ luật Bắt buộc

- **Nhánh làm việc:** `GD5-Viralls` (tách từ `main` mới nhất sau merge `GD2-PostV`).
- **6 vùng cấm đóng băng 100% (0 diff):** `backend/hbt/pipeline/`, `backend/hbt/models.py`, `reference/`, `backend/hbt/api/projects.py`, `backend/hbt/postv/`, `backend/hbt/chatting/`.
  _(Chỉ được `import` read-only `normalize_postv_voice` / `strip_voice_noise` từ `hbt.postv.voice_normalize` và dùng `shared/`)._
- **Mã nguồn mới đặt tách biệt:** `backend/hbt/viralls/`, `backend/hbt/api/viralls.py`, `frontend/src/pages/viralls/`.
- **Không nhúng `Agent-Reach`:** Dùng trực tiếp `yt-dlp` trong `backend/.venv`.
- **Model AI mặc định:** `gemini-3.1-flash-lite` (khóa cứng, tuyệt đối không hạ về 2.x).
- **Trần tài nguyên CPU/RAM (`i5-10400`, 16 GB RAM, không GPU):**
  - Toàn bộ tiến trình FFmpeg bắt buộc dùng `FFMPEG_RESOURCE_CLAMP` (`-threads 2 -filter_threads 2`) / `FFMPEG_ENCODE_CLAMP` (`-threads 2 -x264-params threads=2:lookahead_threads=1`) + `BELOW_NORMAL_PRIORITY_CLASS`.
  - Trần đo thật: `peak_cpu <= 40%`, `peak_rss <= 650 MB`, bộ đệm video nguồn `<= 2 GB` (LRU theo `mtime`).
- **Bảo toàn:** Nguyên 4 tag `v1..v4`, 3 stash `stash@{0..2}` và toàn bộ dữ liệu local (`library/`, `workspace/`, `assets/`, `brand/`, `.env`).

---

## 1. Kiến trúc 7 Bước & Tái sử dụng `shared/`

```text
1. Channel Radar / Input Link (yt-dlp --flat-playlist 0 MB -> Gemini 3.1 Flash Lite xếp hạng Top 5)
       │
       ▼
2. Smart Ingest (<= 90s tải <= 1080p H.264/MP4; > 90s Pha 1 AI chọn 45-90s -> Pha 2 --download-sections; LRU <= 2 GB)
       │
       ▼
3. AI Vision Director (FFmpeg + Pillow Contact Sheet [MM:SS.s] -> 1 lượt Gemini 3.1 Flash Lite Vision -> sanitize_viralls_beats + PacingGovernor + chuẩn hóa TV)
       │
       ▼
4. Audio-Video Time Lock (VieNeu-TTS per-beat 1.08x -> ffprobe -> setpts / nới biên / slow-mo / pause_listen)
       │
       ▼
5. 60fps Effects & Compositing (NumPy + Pillow -> FFmpeg clamp: smart_blur / headline_frame, slow_push_in, punch_zoom_shake, freeze_red_callout, slow_mo_twist, Credit Badge, Karaoke Whisper)
       │
       ▼
6. Unified Audio Director (-14 ± 1 LUFS, 48kHz stereo, Silence Drop 0.28s, BGM ducking, SFX) & VirallsPreflightGate
       │
       ▼
7. Publish Kit Pro (3 tiêu đề A/B/C + Credit/URL bắt buộc) + Clickbait Thumbnail Pro (9:16 + 3:2) + Auto-Cleanup source.mp4
```

```text
backend/hbt/viralls/
├── __init__.py
├── models.py          # VirallsProject, SourceMeta, VirallsStyle, VirallsBeat, ThumbnailConfig, DTOs
├── storage.py         # Lưu project.json trong workspace/viralls/<slug>/, cleanup_source_cache LRU <= 2GB
├── ingest.py          # Radar quét kênh/tìm kiếm (yt-dlp --flat-playlist) + tải clip/đoạn
├── vision_director.py # Contact Sheet [MM:SS.s] -> Gemini 3.1 Flash Lite Vision -> sanitize_viralls_beats + PacingGovernor
├── timelock.py        # (V2) VieNeu-TTS per-beat -> đo voice_dur -> khóa nhịp cắt [src_start, src_end]
├── effects.py         # (V2) NumPy + Pillow 60fps: Smart Blur, Headline Frame, Push-In/Punch, Shake, Freeze Callout, Credit Badge
├── preflight.py       # (V2) VirallsPreflightGate (Safe-Zone, biên thời lượng, Credit) + Storyboard 1 trang
└── render.py          # (V2) Pipeline Render 60fps 1080p (Preview 10s / Final 60fps) + Unified Audio Director (-14 LUFS)
```

**Hạ tầng `shared/` tái sử dụng trực tiếp (không viết trùng):**

1. `shared/pillow_utils.py` (`load_cached_font`, `FontCache`, `LayerCache`), `shared/ffmpeg_utils.py` (`FFMPEG_RESOURCE_CLAMP`, `FFMPEG_ENCODE_CLAMP`, `WINDOWS_LOW_PRIO_FLAGS`, `run_ffmpeg_low_prio`, `probe_media_info`).
2. `shared/llm/gemini.py` (`generate_structured_json`, `build_gemini_url`, `build_gemini_headers`, `load_gemini_api_key`).
3. `shared/asset_director/` (`PacingPolicy.for_engine("viralls")`, `PacingGovernor`, `FreshnessMemory`, auto-fetch SFX & BGM).
4. `postv/voice_normalize.py` (`import` read-only `normalize_postv_voice`, `strip_voice_noise`).
5. `shared/publish_kit.py` (mở rộng tương thích ngược `source_credit` + `source_url` ở V3).
6. `shared/thumbnail_pro.py` (mở rộng `focus_xy` cho `red_spotlight` & khoảng đệm `3:2` ở V3).
7. `SidebarRenderStatus` (1 luồng SSE chung ở Sidebar trái ở V4).

---

## 2. Schema Dữ liệu Cốt lõi (`viralls/models.py`)

```json
{
  "slug": "bugatti-secret-01",
  "source": {
    "url": "https://youtube.com/shorts/...",
    "platform": "youtube",
    "video_id": "haMsryafUBQ",
    "channel_name": "Martini Official",
    "channel_handle": "@MartiniOfficial",
    "original_title": "...",
    "duration_sec": 40.2,
    "section_start": null,
    "section_end": null,
    "auto_cleanup_source": true
  },
  "style": {
    "narrative_tone": "shock_twist",
    "frame_layout": "smart_blur",
    "headline_text": "SỰ THẬT ĐẰNG SAU CHIẾC BUGATTI",
    "credit_label": "Credit: @MartiniOfficial",
    "voice_id": "adam_bua",
    "voice_speed": 1.08,
    "music_mood": "kich_tinh",
    "include_outro": true
  },
  "beats": [
    {
      "id": "b01",
      "beat_role": "hook",
      "intensity": 5,
      "src_start": 24.5,
      "src_end": 27.0,
      "voice": "Bạn sẽ không tin nổi thứ giấu bên dưới nắp capo chiếc Bugatti này...",
      "orig_audio_mode": "mute",
      "impact_fx": "punch_zoom_shake",
      "impact_offset_ratio": 0.65,
      "focus_xy": [0.58, 0.44],
      "callout_text": "KHOAN ĐÃ!",
      "sfx_query": "vine boom"
    }
  ],
  "thumbnail": {
    "preset": "red_spotlight",
    "hook_text": "SỰ THẬT BUGATTI",
    "hero_beat_id": "b06",
    "focus_xy": [0.58, 0.44]
  },
  "publish_draft": {},
  "created_at": "2026-12-01T00:00:00+00:00",
  "updated_at": "2026-12-01T00:00:00+00:00"
}
```

- `narrative_tone`: `"shock_twist"` (Kể lố & Cú lật) | `"myth_reveal"` (Giải mã bất ngờ) | `"dramatic_narration"` (Tường thuật kịch tính).
- `frame_layout`: `"smart_blur"` (9:16 nền mờ từ chính clip + clip nét ở giữa) | `"headline_frame"` (dải khung thương hiệu đỏ/đen + tiêu đề in hoa + clip ở giữa).
- `beat_role`: `"hook"` | `"setup"` | `"build"` | `"tension"` | `"impact"` | `"twist"` | `"payoff"` | `"reaction"` | `"outro"`.
- `orig_audio_mode`: `"mute"` (0%) | `"low"` (-22 dB nền môi trường) | `"pause_listen"` (không đọc TTS, mở tiếng gốc 100% cho câu thoại/phản ứng đắt giá).
- `impact_fx`: `"none"` | `"slow_push_in"` | `"punch_zoom_shake"` | `"freeze_red_callout"` | `"slow_mo_twist"`.

---

## 3. Lộ trình Triển khai 4 Packet Single-Concern

### Packet V1 — Ingest, Channel Radar & AI Vision Director (Backend)

- **Phạm vi:** `viralls/models.py`, `viralls/storage.py`, `viralls/ingest.py`, `viralls/vision_director.py`, `shared/asset_director/models.py` (`PacingPolicy.for_engine("viralls")`), unit tests + `scripts/verify_viralls_v1_smoke.py`.
- **Chức năng:**
  1. `scan_channel_or_search(target, limit=25)`: dùng `yt-dlp --flat-playlist --dump-single-json` lấy metadata nhẹ (0 MB video) → `gemini-3.1-flash-lite` chấm điểm `viral_score`, `curiosity_hook`, `reason` cho Top 5 ứng viên (fallback xếp theo `view_count` & 15–90s khi offline).
  2. `ingest_source(url, dest_dir, section_start?, section_end?)`:
     - Video `<= 90s`: tải tối đa `1080p` H.264/MP4 vào `build/source.mp4`.
     - Video `> 90s`: Pha 1 đọc chapters + transcript + heatmap bằng metadata nhẹ → AI đề xuất 1 khúc 45–90s trọn mở–thân–kết → Pha 2 dùng `yt-dlp --download-sections` tải đúng khúc đó.
     - Tự quản lý bộ đệm nguồn tổng `<= 2 GB` (`cleanup_source_cache` LRU theo `mtime`, bảo toàn tuyệt đối `project.json` và `renders/`).
  3. `extract_timestamped_contact_sheet` & `generate_viralls_script`: trích Contact Sheet 16–24 khung hình in sẵn mốc giây `[MM:SS.s]` (rộng `<= 1600px`) → gọi **1 lượt** `gemini-3.1-flash-lite` Vision sinh `headline_text`, `thumbnail_hook`, `hero_beat_id`, `5–10 beats` → hậu kiểm `sanitize_viralls_beats` (kẹp `[0, duration]`, tối thiểu `0.8s`, chuẩn hóa viết tắt tiếng Việt read-only qua `normalize_postv_voice`, trần PacingGovernor: tối đa `2` beat `intensity == 5`, tối đa `1` `freeze_red_callout`, 0 dính liền 2 beat `impact_fx` mạnh).
- **Artifact Gate V1:** Smoke script thật trên 1 clip YouTube Shorts công khai → xuất `contact_sheet.jpg` + `script_check.json` xác nhận `5 <= len(beats) <= 10`, mọi `[src_start, src_end]` trong `[0, duration]`, `credit_label` không rỗng, `intensity == 5 <= 2`, `freeze_red_callout <= 1`, `hero_beat_id` & `thumbnail_hook` hợp lệ.

### Packet V2 — Time-Lock, Effects 60fps & Audio/Render Pipeline (Backend)

- **Phạm vi:** `viralls/timelock.py`, `viralls/effects.py`, `viralls/preflight.py`, `viralls/render.py` + `scripts/verify_viralls_smoke.py`.
- **Chức năng:**
  1. **Audio-Video Time Lock:** Sinh VieNeu-TTS từng beat (`1.08x`), đo `voice_dur` bằng `ffprobe` → khớp `[src_start, src_end]` (`0.85x–1.25x` chỉnh `setpts`, thiếu hình nới biên hoặc slow-mo nhấn twist, thừa hình cắt gọn đuôi; giữ nguyên `pause_listen`).
  2. **60fps Effects Pipeline (NumPy + Pillow → FFmpeg clamp):** `smart_blur` & `headline_frame`, `slow_push_in`, `punch_zoom_shake`, `freeze_red_callout`, `slow_mo_twist`, Karaoke Whisper, Watermark HBT, nhãn **`Credit: @kênh_gốc`** trong Safe-Zone, `outro_4s_60fps.mp4`.
  3. **Unified Audio Director:** Giọng VieNeu + âm gốc theo `orig_audio_mode` + SFX tại `impact_offset_ratio` + Silence Drop `0.28s` + BGM ducking, đạt **`-14 ± 1 LUFS`**, `48000Hz` stereo.
  4. **Preflight Gate:** Kiểm credit nguồn, Safe-Zone, mốc cắt, Storyboard 1 trang + **Xem nhanh 10s** (`540×960 @ 30fps`) và **Xuất bản đẹp** (`1080×1920 @ 60fps`).
- **Artifact Gate V2:** Chạy `scripts/verify_viralls_smoke.py` trên clip thật → `final.mp4` + `viralls_frames_check.png`, `ffprobe` (`1080×1920`, `60/1`, `yuv420p`, `48000Hz`, `-14 ± 1 LUFS`), đo CPU/RAM (`peak_cpu <= 40%`, `peak_rss <= 650 MB`), xác nhận tự xóa `source.mp4` khi `auto_cleanup_source=True`.

### Packet V3 — Publish Kit Nguồn/References & Clickbait Thumbnail Pro

- **Phạm vi:** Mở rộng tương thích ngược `shared/publish_kit.py`, `shared/thumbnail_pro.py`, nối vào `viralls/render.py` + unit tests.
- **Chức năng:**
  1. **Publish Kit Viralls:** Xuất `publish.txt` & `publish_kit.json` gồm 3 tiêu đề A/B/C, mô tả ngắn, hashtag, bình luận ghim và khối **Nguồn bắt buộc** (`Credit` + `URL gốc`).
  2. **Clickbait Thumbnail Pro:** Tự trích khung nét nhất tại `hero_beat_id` → dựng `cover_9x16.jpg` và `youtube_3x2.jpg` (`red_spotlight`, `split_contrast`, `editorial_hook`), tinh chỉnh khoảng đệm nhãn `3:2`.
- **Artifact Gate V3:** Kiểm tra `cover_9x16.jpg`, `youtube_3x2.jpg` và `publish.txt`.

### Packet V4 — API `/api/viralls/*`, Giao diện `/viralls` & Khóa Bất biến `INV-19`

- **Phạm vi:** `backend/hbt/api/viralls.py`, đăng ký router vào `main.py`, `frontend/src/pages/viralls/`, Sidebar + i18n `vi.ts`, `docs/REGRESSION-LEDGER.md`.
- **Chức năng:**
  1. **Endpoints:** `POST /api/viralls/scan`, `POST /api/viralls/projects`, `GET/PUT /api/viralls/{slug}`, `POST /api/viralls/{slug}/preflight`, `POST /api/viralls/{slug}/render` (nối `JobManager` + `SidebarRenderStatus`).
  2. **UI `/viralls` (2 cột tối giản, Sáng/Tối):** Ô dán link hoặc `@kênh` + danh sách beat + Preview 9:16 click đặt `focus_xy` + Safe-Zone + Kiểm tra/Xem nhanh 10s/Xuất bản 60fps + Publish Kit & Thumbnail.
  3. **Khóa Bất biến `INV-19` (quy hoạch):** Ghi nhận vào `docs/REGRESSION-LEDGER.md` sau khi đủ cả 4 Packet V1–V4: khóa `60fps / yuv420p / aac 48000Hz / -14 LUFS`, trần tài nguyên (`peak_cpu <= 40%`, `peak_rss <= 650 MB`, cache nguồn LRU `<= 2 GB` + `auto_cleanup_source`), `credit_label` & nguồn URL bắt buộc, model `gemini-3.1-flash-lite`, và trần `PacingGovernor` (`intensity == 5 <= 2`, `freeze_red_callout <= 1`, 0 dính liền).
- **Artifact Gate V4:** Vitest cho `/viralls` + `npm run lint && ruff check && npm run test:fast && npm run build`.
