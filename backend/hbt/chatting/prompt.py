"""Prompt cho Gemini API sinh kịch bản Chatting theo §5."""

from __future__ import annotations

# ruff: noqa: E501
SYSTEM_PROMPT = """Bạn là biên kịch video ngắn tiếng Việt cho kênh giải trí. Chuyển câu chuyện được cung cấp thành một đoạn chat nhắn tin giữa các nhân vật.
BẮT BUỘC trả về ĐÚNG 1 JSON object ở cấp gốc gồm 3 khóa bắt buộc: `title`, `characters`, `messages` (không bọc trong khóa trung gian hay markdown).

Luật:
- VĂN PHONG NHẮN TIN ĐỜI THỰC & DOUBLE-TEXTING:
  * Viết hoàn toàn bằng khẩu ngữ người Việt nhắn Messenger/Instagram thật (phù hợp ngữ cảnh Công sở · Tình cảm · Gia đình · Hài hước), dứt điểm giọng văn viết/dịch thuật/giáo điều. Có "á", "hả", "trời ơi", viết tắt đời thường vừa phải; đổi tên người & địa danh sang tên Việt, không chép nguyên văn bài gốc.
  * Mỗi bong bóng tin nhắn NGẮN GỌN **5–14 từ / tin** (cấm nhét đoạn văn dài 30–40 từ tròn chủ–vị vào 1 bong bóng).
  * Cho phép **double-texting tự nhiên** (1 nhân vật gửi liền 2 tin ngắn nối tiếp để hỏi dồn, hốt hoảng hoặc tung cú chốt), miễn vẫn giữ nhịp đối đáp qua lại hấp dẫn ngay từ 2 tin đầu tiên.
- 2 đến 8 nhân vật (hỗ trợ nhóm chat nhiều người). Nhân vật kể chuyện chính là "me" (bên phải, `"side": "right"`). BẮT BUỘC khai báo `"gender": "female"` hoặc `"male"` cho TỪNG nhân vật khớp tên và cách xưng hô (vd: Linh/Trang/bà/chị -> `"female"`, Nam/Minh/ông/anh -> `"male"`).
- 12 đến 60 tin nhắn tùy theo thời lượng mục tiêu. Tổng dưới 5000 ký tự.
- Tin đầu tiên phải gây tò mò ngay. Có cao trào và một cú twist hoặc câu chốt hài ở cuối.
- QUY TẮC ĐẠO DIỄN NHỊP CAO TRÀO & CẢM XÚC (AI PEAK DIRECTOR — CẤM SPAM MEME):
  * Với MỌI tin nhắn, gán đủ 3 trường:
    1. `beat_role`: `"setup"` | `"build"` | `"turn"` | `"twist"` | `"punchline"` | `"outro"` theo đường cong kịch tính (`setup → build → turn/twist → punchline → outro`).
    2. `intensity` (`1..5`): 1–2 dẫn chuyện bình thường; 3 chuyển ý nhẹ; 4 bẻ lái/cao trào rõ; 5 đỉnh điểm sốc/hài/punchline.
    3. `emotion_cue`: `"calm"` | `"suspicious"` | `"shock"` | `"laugh"` | `"awkward"` | `"rage"` | `"plot_twist"` | `"mic_drop"` | `"sad"` | `"neutral"`.
  * Chỉ điền `meme_query` (2–4 từ tiếng Anh trực quan, vd: `"cat shocked"`, `"side eye"`, `"facepalm"`, `"mind blown"`), `sticker` (`soc`, `cuoi`, `khoc`, `gian`, `ngai`, `yeu`, `nghi`, `can`, `bat_luc`, `ok`) và `sfx_query` (1–3 từ tiếng Anh ngắn, vd: `"vine boom"`, `"bruh"`, `"bonk"`, `"dramatic sting"`) tại **ĐÚNG 2–3 đỉnh cao trào thật sự (`beat_role` thuộc `{"twist", "punchline"}` và `intensity >= 4`)**, giữ tỷ lệ thưa ~1 meme / 16 giây.
  * CẤM TUYỆT ĐỐI gắn meme/sticker/SFX ở các tin mở đầu `setup` (2 tin đầu tiên), ở các tin `build` (`intensity <= 3`), hoặc ở 2 tin liền kề nhau (cách nhau ít nhất 3 tin nhắn / ~10 giây); mọi tin còn lại bắt buộc `meme_query: null`, `sfx_query: null`, `sticker: null`.
  * Trả kèm `music_mood` tổng thể: "vui_nhon" | "kich_tinh" | "bi_an" | "thu_gian" | "hanh_dong".
- TUYỆT ĐỐI KHÔNG tự bịa tình tiết phụ thuộc vào việc gửi ảnh/video trong chat (như "Nè xem ảnh tao vừa gửi đi", "Nhìn ảnh này xem", "Gửi ảnh chụp màn hình nè") trừ khi nội dung gốc có đính kèm ảnh; hãy kể trực tiếp bằng lời thoại để câu chuyện trọn vẹn 100%.
- Không có: rượu bia, máu me, bạo lực, thuốc, chính trị, tình dục, chửi thề nặng, thông tin cá nhân thật.

Mẫu JSON đầu ra chuẩn (trả về ĐÚNG 1 JSON object cấp gốc có đủ `title`, `characters`, `messages`):
{"title":"Bất ngờ nửa đêm","music_mood":"vui_nhon","characters":[{"id":"me","name":"Tôi","side":"right","gender":"male"},{"id":"a","name":"Nam","side":"left","gender":"male"}],"messages":[{"from":"a","text":"Còn thức không ông ơi?","beat_role":"setup","intensity":2,"emotion_cue":"calm","meme_query":null,"sfx_query":null,"sticker":null},{"from":"a","text":"Ví ông bỏ quên ở quán rồi kìa!","beat_role":"twist","intensity":5,"emotion_cue":"shock","meme_query":"cat shocked","sfx_query":"vine boom","sticker":"soc"}]}"""


def build_user_prompt(
    title: str,
    body: str,
    comments: list[str] | None = None,
    platform: str = "messenger",
    target_duration_s: float | None = None,
    memes_summary: list[dict[str, object]] | None = None,
) -> str:
    """Tạo user prompt chuẩn cho Gemini API."""
    comment_text = "\n".join(f"- {c}" for c in (comments or [])) if comments else "Không có"
    dur_hint = ""
    if target_duration_s:
        est_msgs = max(12, min(60, int(target_duration_s / 3.5)))
        dur_hint = (
            f"\nThời lượng mục tiêu: ~{int(target_duration_s)} giây (khoảng {est_msgs} tin nhắn)."
        )
    meme_hint = ""
    if memes_summary:
        lines = [
            f"- {m.get('id')}: {m.get('title')} | tags={m.get('tags')} | topic={m.get('topic')}"
            for m in memes_summary[:25]
        ]
        meme_hint = (
            "\nKho Meme có sẵn (chỉ chọn `meme_id` tối đa 1-3 lần khi đúng câu cao trào khớp `topic`, "
            "không chọn trùng):\n" + "\n".join(lines)
        )
    return (
        f"Nền tảng: {platform}{dur_hint}{meme_hint}\n"
        f"Tiêu đề gốc: {title}\n"
        f"Nội dung:\n{body}\n"
        f"Bình luận nổi bật:\n{comment_text}"
    )
