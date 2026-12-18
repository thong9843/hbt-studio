# HBT Studio

Studio dựng video tự động tiếng Việt chạy **local** (`9:16` & `16:9`, mặc định **`60fps`**) cho kênh **Hay Biết Tuốt**.
Tối ưu chạy mượt trên **CPU local** (`FFMPEG_RESOURCE_CLAMP` + `FFMPEG_ENCODE_CLAMP`, không bắt buộc GPU rời), chuẩn hoá **Wave 0–5** (`48 kHz / -14 LUFS`, Outro sạch không nháy đen, `Publish Kit Pro`, `Auto-Thumbnail High-CTR` `9:16` & `3:2`).

## 5 Động cơ chính (Wave 5)

| Động cơ | Đường dẫn | Chức năng cốt lõi |
| --- | --- | --- |
| **HBT Core** | `/core` | Truyện tranh kiến thức 2D `9:16` · Luồng 2 nút (`gemini-3.1-flash-lite` + VieNeu-TTS + Cloudflare Flux 2D) · Ken Burns `60fps` + Whisper Karaoke + Publish Kit & Bìa `9:16`/`3:2`. |
| **PostV** | `/postv` | Video bài đăng Threads / Reddit `60fps` trên nền gameplay · Render phân mảnh (`peak_rss <= 700 MB`) · Meme phông xanh + Che từ nhạy cảm K-41 · Outro sạch & Publish Kit Pro. |
| **Chatting** | `/chatting` | Video hội thoại Messenger / Instagram iOS `60fps` (Smooth Scroll cache `INV-15`) · In-Chat Media Bubbles · Story Radar gợi ý truyện 1 chạm · Outro sạch & Publish Kit Pro. |
| **StickV** | `/stickv` | MC Người que 2D diễn hoạt `60fps` (`v5_a_stance_legs`, Crown Halo `!/?`) · Chống lặp ảnh toàn video + Prompt Flux 2D sạch chữ · Ảnh Polaroid · Outro sạch & Publish Kit Pro. |
| **Viralls (`V6.2.1`)** | `/viralls` | Pipeline 4 tầng 1 chiều (`director → media → audio → compositor`) · Dual-Mode (`topic_chat` & `guided_link`) · Khớp cảnh cận chi tiết + Lọc niên đại Wikimedia · Từ điển phiên âm mở rộng. |

- **Trang chủ (`/`) & Thư viện (`/library`):** Quản lý tập trung kho video đã xuất (`workspace/studio.db`), nhạc nền, SFX, nền gameplay, meme, sticker và linh kiện Puppet 2D.

## Cài đặt & Chạy nhanh (Windows)

**Yêu cầu:** Python `3.11.x` (`backend\.venv`), Node.js `v20+`, FFmpeg `6.0+`, và môi trường giọng đọc VieNeu-TTS (`backend\.venv-tts`, trọng số trong `models\hf_vieneu`).

```powershell
# 1. Cài gói frontend & chuẩn bị môi trường
npm install
py -3.11 -m venv backend\.venv && backend\.venv\Scripts\pip install -e "backend[dev]"

# 2. Chạy ứng dụng (Backend 127.0.0.1:8000 + Frontend 127.0.0.1:5173)
npm run dev

# 3. Kiểm tra lint, test nhanh & build production
npm run lint && npm run test:fast && npm run build
```

## Cấu hình API Key

Có thể nhập trực tiếp trên giao diện **`/settings`** (lưu local trong `workspace/app_settings.json`) hoặc đặt trong tệp `.env` ở gốc repo:

| Biến môi trường | Công dụng |
| --- | --- |
| `GEMINI_API_KEY` | Sinh kịch bản tự động, Story Radar, Director & `Publish Kit Pro` (timeout `15s` + fallback offline). |
| `CLOUDFLARE_ACCOUNT_ID` & `CLOUDFLARE_API_TOKEN` | Vẽ ảnh minh họa 2D cho HBT Core & StickV bằng Cloudflare Workers AI Flux. |
| `PIXABAY_API_KEY` / `GIPHY_API_KEY` | Tìm & tải tài nguyên nền, meme, sticker và ảnh tư liệu minh họa. |

## Cấu trúc 7 nhánh Git

- **`main`** — Nhánh ổn định chính, tích hợp đầy đủ Wave 0–5 đã kiểm thử.
- **`GD-Config`** — Cấu hình công cụ, skill & harness hỗ trợ (`Ponytail`, Repo Harness).
- **`GD1-HBT`** (`v1`) — Động cơ HBT Core (`/core`).
- **`GD2-PostV`** (`v2`) — Động cơ PostV (`/postv`).
- **`GD3-Chatting`** (`v3`) — Động cơ Chatting (`/chatting`).
- **`GD4-StickV`** (`v4`) — Động cơ StickV (`/stickv`).
- **`GD5-Viralls`** (`v5`) — Động cơ Viralls (`/viralls`).

Chi tiết quy tắc phát triển, bất biến kiểm thử và kiến trúc xem tại [`CLAUDE.md`](CLAUDE.md), [`IMPLEMENT.md`](IMPLEMENT.md) và [`docs/REGRESSION-LEDGER.md`](docs/REGRESSION-LEDGER.md). Tài liệu lịch sử các pha cũ được lưu tại [`docs/archive/`](docs/archive/).
