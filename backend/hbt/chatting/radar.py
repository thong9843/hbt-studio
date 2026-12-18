"""Story Radar & gợi ý kịch bản truyện chat 1 chạm cho Chatting (0đ, fail-safe offline)."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from typing import Any, Literal

import httpx

from hbt.chatting.sources import USER_AGENT
from hbt.shared.llm import generate_structured_json, is_valid_gemini_api_key, load_gemini_api_key

logger = logging.getLogger(__name__)

RADAR_MODEL = "gemini-3.1-flash-lite"

DEFAULT_RADAR_SUBREDDITS: tuple[str, ...] = (
    "AITAH",
    "AmItheAsshole",
    "TrueOffMyChest",
    "TIFU",
    "relationship_advice",
    "confessions",
)

TOPIC_CHIP_LABELS: dict[str, str] = {
    "cong_so": "Công sở",
    "tinh_cam": "Tình cảm",
    "gia_dinh": "Gia đình",
    "hai_huoc": "Hài hước",
}

RADAR_JSON_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "ideas": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "hook": {"type": "STRING"},
                    "premise": {"type": "STRING"},
                    "suggested_characters": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                    },
                    "platform_hint": {
                        "type": "STRING",
                        "enum": ["messenger", "instagram"],
                    },
                    "source_index": {"type": "INTEGER"},
                },
                "required": [
                    "title",
                    "hook",
                    "premise",
                    "suggested_characters",
                    "platform_hint",
                ],
            },
        }
    },
    "required": ["ideas"],
}

_FALLBACK_BANK: dict[str, list[dict[str, Any]]] = {
    "cong_so": [
        {
            "title": "Đồng nghiệp mượn tiền rồi chặn tin nhắn",
            "hook": "2h sáng nhắn báo kẹt tiền, sáng ra thấy đi du lịch Đà Lạt",
            "premise": (
                "Nam nhắn hỏi khéo Minh về khoản 5 triệu mượn từ tháng trước vì đang cần đóng"
                " tiền trọ. Minh viện đủ lý do bận họp nhưng vô tình up story check-in resort."
            ),
            "suggested_characters": ["Nam", "Minh"],
            "platform_hint": "messenger",
        },
        {
            "title": "Sếp nhắn giao việc lúc 11h đêm cuối tuần",
            "hook": "Câu mở đầu tưởng hỏi thăm, quay xe giao gấp báo cáo 8h sáng mai",
            "premise": (
                "Quản lý nhắn riêng cho Linh bằng giọng cực kỳ ngọt ngào vào tối Chủ nhật, "
                "rồi tung yêu cầu làm slide gấp khiến Linh xử lý khéo khiến sếp cứng họng."
            ),
            "suggested_characters": ["Linh", "Sếp Hoàng"],
            "platform_hint": "messenger",
        },
        {
            "title": "Nhắn nhầm vào nhóm công ty thay vì bạn thân",
            "hook": "Nói xấu đúng sếp tổng ngay trong nhóm có mặt cả ban giám đốc",
            "premise": (
                "Huy định chụp màn hình gửi bạn thân than thở lương thưởng, ai ngờ gửi thẳng "
                "vào nhóm dự án. Cả phòng im lặng 3 phút rồi sếp nhắn đúng 1 câu thót tim."
            ),
            "suggested_characters": ["Huy", "Sếp Tuấn", "Lan HR"],
            "platform_hint": "messenger",
        },
        {
            "title": "Thực tập sinh cướp công trước mặt khách hàng",
            "hook": "Lấy nguyên file thiết kế của đàn anh nhưng quên xóa tên tác giả ở góc",
            "premise": (
                "Vy phát hiện file đề xuất cô làm cả tuần bị thực tập sinh mới nhận vơ trong "
                "nhóm dự án, nên nhẹ nhàng tung bằng chứng lịch sử chỉnh sửa làm đối phương im bặt."
            ),
            "suggested_characters": ["Vy", "Bảo Intern"],
            "platform_hint": "messenger",
        },
        {
            "title": "Bạn cùng bàn ăn ké cơm trưa cả tháng",
            "hook": "Hôm nào cũng bảo quên mang ví cho đến ngày nhận hóa đơn chia đôi",
            "premise": (
                "Tú âm thầm ghi lại đủ 18 bữa trà sữa và cơm trưa đồng nghiệp nhờ đặt hộ, "
                "gửi bảng tổng kết kèm QR chuyển khoản ngay khi đối phương khoe mua túi mới."
            ),
            "suggested_characters": ["Tú", "Trang"],
            "platform_hint": "instagram",
        },
    ],
    "tinh_cam": [
        {
            "title": "Người yêu cũ nhắn tin lúc 2h sáng",
            "hook": "Nhắn mỗi câu 'Em ngủ chưa' nhưng phía sau là cú bẻ lái không tưởng",
            "premise": (
                "Sau 1 năm chia tay, người yêu cũ bất ngờ nhắn tin hỏi thăm giữa đêm khuya. "
                "Khi đối phương tưởng sắp quay lại thì câu chốt tiết lộ lý do gây ngã ngửa."
            ),
            "suggested_characters": ["Tôi", "Minh Anh"],
            "platform_hint": "instagram",
        },
        {
            "title": "Phát hiện người yêu dùng hai nick tự khen mình",
            "hook": "Quên chuyển tài khoản phụ khi nhắn hỏi thử lòng người yêu",
            "premise": (
                "Kiên định thử lòng bạn gái bằng nick clone nhưng gõ nhầm từ tài khoản chính. "
                "Bạn gái không vạch trần ngay mà giả vờ hùa theo dẫn tới pha tự thú dở khóc."
            ),
            "suggested_characters": ["Thảo", "Kiên"],
            "platform_hint": "instagram",
        },
        {
            "title": "Bạn thân rủ đi ăn hộ rồi dắt luôn crush tới",
            "hook": "Tưởng chỉ đi uống trà sữa hai đứa ai ngờ ngồi đối diện người mình thích",
            "premise": (
                "Hân nhắn rủ Dũng ra quán đầu ngõ nói chuyện gấp nhưng lại gọi crush đến cùng "
                "giờ. Cuộc chat hai bên vừa gấp vừa hồi hộp tạo ra màn tỏ tình bất ngờ."
            ),
            "suggested_characters": ["Dũng", "Hân"],
            "platform_hint": "messenger",
        },
        {
            "title": "Chiếc áo khoác lạ xuất hiện trên story tối qua",
            "hook": "Bảo ở nhà ngủ sớm nhưng nền ảnh lại sáng đèn quán quen",
            "premise": (
                "Chi tiết nhỏ phản chiếu trong kính trên story khiến Ly nhận ra lời nói dối "
                "của bạn trai. Từng tin nhắn hỏi xoáy đẩy căng thẳng lên đỉnh điểm."
            ),
            "suggested_characters": ["Ly", "Phong"],
            "platform_hint": "instagram",
        },
        {
            "title": "Đòi lại quà sau chia tay từng chiếc kẹp tóc",
            "hook": "Liệt kê đủ 14 món kể cả tiền gửi xe 5 nghìn từ năm ngoái",
            "premise": (
                "Anh chàng gửi file Excel thống kê từng ly trà sữa hồi còn yêu để đòi lại "
                "sau chia tay, và nhận lại màn chuyển khoản kèm câu đáp trả cao tay."
            ),
            "suggested_characters": ["My", "Đạt"],
            "platform_hint": "messenger",
        },
    ],
    "gia_dinh": [
        {
            "title": "Nhóm chat gia đình khi anh trai sắp cưới",
            "hook": "Tưởng bàn thực đơn đãi khách, cuối cùng lộ ra khoản quỹ đen của bố",
            "premise": (
                "Bà mẹ gửi hóa đơn sắm lễ vào nhóm gia đình hỏi ý kiến nhưng bố lại vô tình "
                "chụp nhầm tờ giấy nợ mua cần câu giấu trong tủ khiến cả nhà cười ra nước mắt."
            ),
            "suggested_characters": ["Mẹ", "Bố", "Út"],
            "platform_hint": "messenger",
        },
        {
            "title": "Cô em gái mượn xe máy đi mua trà sữa",
            "hook": "Đi 15 phút mà 3 tiếng chưa về, nhắn định vị ra tận biển",
            "premise": (
                "Anh trai nhắn hỏi xe đâu để đi làm thì cô em gửi ảnh ly trà sữa kèm vị trí "
                "cách nhà 60km, kéo theo màn thương lượng giải cứu vừa căng vừa hài."
            ),
            "suggested_characters": ["Anh Hai", "Bé Na"],
            "platform_hint": "messenger",
        },
        {
            "title": "Họ hàng hỏi lương tháng ngay trước Tết",
            "hook": "Bác gái nhắn hỏi thu nhập để tiện giới thiệu con rể",
            "premise": (
                "Cuộc chat giữa hai chị em họ bàn cách né màn hỏi lương thưởng và chuyện bao "
                "giờ lấy chồng khiến cả nhà bật cười vì màn đối đáp quá lầy lội."
            ),
            "suggested_characters": ["Nhi", "Bác Hoa"],
            "platform_hint": "messenger",
        },
        {
            "title": "Mẹ tập dùng app giao hàng lần đầu",
            "hook": "Đặt 1kg hành tím nhưng bấm nhầm thành 10kg ship tới cổng",
            "premise": (
                "Tin nhắn cầu cứu khẩn cấp của mẹ lúc 4 giờ chiều khi shipper gọi xuống nhận "
                "bao tải hành, bắt buộc cả nhà phải nghĩ cách chia cho hàng xóm."
            ),
            "suggested_characters": ["Tôi", "Mẹ"],
            "platform_hint": "messenger",
        },
        {
            "title": "Ai làm vỡ chậu lan quý của bố",
            "hook": "Hai anh em đùn đẩy nhau nhưng camera hành lang lại quay rõ thủ phạm",
            "premise": (
                "Nhóm chat ba người điều tra thủ phạm làm đổ chậu lan đột biến ngoài sân, "
                "tới tin nhắn cuối mới phát hiện thủ phạm lại là chú mèo mướp nhà hàng xóm."
            ),
            "suggested_characters": ["Bố", "Minh", "Bo"],
            "platform_hint": "messenger",
        },
    ],
    "hai_huoc": [
        {
            "title": "Thuê thợ sửa ống nước mà rủ đánh rank tới sáng",
            "hook": "Nhắn hỏi chừng nào sửa xong vòi nước nhưng anh thợ hỏi lại 'lên cao thủ chưa'",
            "premise": (
                "Khách nhắn nhắc thợ qua kiểm tra bồn rửa chén bị rỉ, ai ngờ phát hiện đối "
                "phương là đồng đội cũ trong game nên cuộc chat chuyển hẳn sang gạ leo hạng."
            ),
            "suggested_characters": ["Long", "Anh Thợ"],
            "platform_hint": "messenger",
        },
        {
            "title": "Shipper gọi xuống nhận hàng lúc đang đắp mặt nạ",
            "hook": "Dặn để ở bảo vệ nhưng anh shipper nhất quyết xin chụp ảnh xác nhận",
            "premise": (
                "Màn nhắn qua lại giữa khách đang đắp mặt nạ bùn đen thui với anh shipper sợ "
                "giao nhầm nhà dẫn tới bức ảnh check-in để đời."
            ),
            "suggested_characters": ["Lan", "Shipper Hùng"],
            "platform_hint": "messenger",
        },
        {
            "title": "Mua đồ online size S nhưng về mặc vừa cho mèo",
            "hook": "Nhắn khiếu nại shop thì nhận câu trả lời tỉnh bơ không đỡ nổi",
            "premise": (
                "Khách gửi ảnh chiếc áo len bé xíu đặt trên mạng vào chat hỗ trợ của shop, "
                "đáp lại là màn tư vấn giữ lại cho thú cưng mặc Tết cực duyên."
            ),
            "suggested_characters": ["Chủ Shop", "Ngọc"],
            "platform_hint": "instagram",
        },
        {
            "title": "Đi nhầm phòng gym suốt 2 tuần mới biết",
            "hook": (
                "Huấn luyện viên nhắn hỏi sao nay nghỉ tập nhưng hóa ra không phải"
                " học viên của mình"
            ),
            "premise": (
                "Anh chàng tập ké nhầm lớp boxing tầng 3 suốt nửa tháng mà không ai phát hiện, "
                "đến khi nhắn xin đổi lịch mới vỡ lẽ ở nhầm tòa nhà."
            ),
            "suggested_characters": ["Khoa", "HLV Dũng"],
            "platform_hint": "instagram",
        },
        {
            "title": "Đặt trà sữa ít đá nhưng ghi nhầm thành không đường không trân châu",
            "hook": "Mở ly ra toàn nước trà đắng nghét, nhắn hỏi lại hóa ra lỗi do tự tay bấm",
            "premise": (
                "Cuộc tranh luận căng thẳng với quán trà sữa kết thúc bằng cú zoom ảnh hóa đơn "
                "đặt hàng khiến người đặt chỉ biết xin lỗi rồi biến mất."
            ),
            "suggested_characters": ["Tôi", "Quán Trà Sữa"],
            "platform_hint": "messenger",
        },
    ],
}


def fetch_reddit_hot_candidates(
    subreddits: Sequence[str] | None = None,
    *,
    limit: int = 15,
    timeout: float = 8.0,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """Kéo tối đa 15 bài hot/drama từ Reddit `.json` công khai (fail-safe trả [] khi lỗi)."""
    subs = [s.strip() for s in (subreddits or DEFAULT_RADAR_SUBREDDITS) if s and s.strip()]
    if not subs:
        return []
    cap = max(1, min(20, int(limit)))
    joined = "+".join(subs)
    url = f"https://www.reddit.com/r/{joined}/hot.json?limit=30&raw_json=1"

    try:
        if client is not None:
            resp = client.get(url)
        else:
            with httpx.Client(
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
                follow_redirects=True,
            ) as cli:
                resp = cli.get(url)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logger.info("Story Radar Reddit fallback offline (%s)", exc)
        return []

    children = ((payload or {}).get("data") or {}).get("children") or []
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for row in children:
        data = row.get("data") if isinstance(row, dict) else None
        if not isinstance(data, dict):
            continue
        post_id = str(data.get("id") or "").strip()
        if not post_id or post_id in seen_ids:
            continue
        if data.get("over_18") or data.get("stickied"):
            continue

        author = str(data.get("author") or "").strip()
        if author.lower() in {"", "[deleted]", "[removed]", "automoderator"}:
            continue

        title = str(data.get("title") or "").strip()
        selftext = str(data.get("selftext") or "").strip()
        if not title or selftext in {"[deleted]", "[removed]"}:
            continue
        if len(title) + len(selftext) < 40:
            continue

        subreddit = str(data.get("subreddit") or subs[0]).strip()
        permalink = str(data.get("permalink") or f"/comments/{post_id}").strip()
        source_url = (
            permalink
            if permalink.startswith(("http://", "https://"))
            else f"https://www.reddit.com{permalink}"
        )
        ups = int(data.get("ups") or data.get("score") or 0)
        num_comments = int(data.get("num_comments") or 0)
        engagement = ups + num_comments * 2

        seen_ids.add(post_id)
        candidates.append(
            {
                "id": post_id,
                "title": title[:220],
                "body": selftext[:1200],
                "subreddit": subreddit,
                "author": author,
                "score": engagement,
                "source_url": source_url,
                "source_credit": f"Credit: r/{subreddit} · u/{author}",
            }
        )

    candidates.sort(key=lambda item: int(item.get("score") or 0), reverse=True)
    return candidates[:cap]


def _normalize_idea(
    raw: dict[str, Any],
    *,
    default_platform: str = "messenger",
    source_url: str = "",
    source_credit: str = "",
) -> dict[str, Any]:
    title = str(raw.get("title") or "Câu chuyện chat bất ngờ").strip()[:100]
    hook = str(raw.get("hook") or raw.get("title") or "").strip()[:140]
    premise = str(raw.get("premise") or hook).strip()[:500]
    raw_chars = raw.get("suggested_characters")
    chars = (
        [str(c).strip()[:30] for c in raw_chars if str(c).strip()][:4]
        if isinstance(raw_chars, list)
        else []
    )
    if len(chars) < 2:
        chars = ["Tôi", "Bạn thân"]
    plat_raw = str(raw.get("platform_hint") or default_platform).strip().lower()
    plat = "instagram" if plat_raw == "instagram" else "messenger"
    return {
        "title": title,
        "hook": hook,
        "premise": premise,
        "suggested_characters": chars,
        "platform_hint": plat,
        "source_url": str(raw.get("source_url") or source_url).strip(),
        "source_credit": str(raw.get("source_credit") or source_credit).strip(),
    }


def _offline_fallback_ideas(
    *,
    source: str,
    topic_hint: str,
    reddit_candidates: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    if source == "reddit" and reddit_candidates:
        out: list[dict[str, Any]] = []
        for idx, cand in enumerate(reddit_candidates[:limit]):
            body = str(cand.get("body") or cand.get("title") or "").strip()
            snippet = body[:260] + ("..." if len(body) > 260 else "")
            out.append(
                _normalize_idea(
                    {
                        "title": cand["title"],
                        "hook": f"Drama r/{cand['subreddit']}: {cand['title'][:75]}",
                        "premise": snippet or cand["title"],
                        "suggested_characters": ["Nhân vật chính", "Người liên quan"],
                        "platform_hint": "instagram" if idx % 2 else "messenger",
                        "source_url": cand["source_url"],
                        "source_credit": cand["source_credit"],
                    }
                )
            )
        return out

    key = topic_hint.strip().lower()
    if key in _FALLBACK_BANK:
        return [_normalize_idea(item) for item in _FALLBACK_BANK[key][:limit]]

    # Tìm theo từ khóa tiếng Việt gần nhất trong topic_hint
    keyword_map = (
        ("công sở", "cong_so"),
        ("sếp", "cong_so"),
        ("đồng nghiệp", "cong_so"),
        ("mượn tiền", "cong_so"),
        ("lương", "cong_so"),
        ("tình cảm", "tinh_cam"),
        ("người yêu", "tinh_cam"),
        ("crush", "tinh_cam"),
        ("chia tay", "tinh_cam"),
        ("gia đình", "gia_dinh"),
        ("bố", "gia_dinh"),
        ("mẹ", "gia_dinh"),
        ("tết", "gia_dinh"),
        ("hài", "hai_huoc"),
        ("shipper", "hai_huoc"),
        ("mèo", "hai_huoc"),
    )
    for kw, bank_key in keyword_map:
        if kw in key:
            bank = list(_FALLBACK_BANK[bank_key])
            if topic_hint.strip() and bank_key not in _FALLBACK_BANK.get(key, []):
                hint_short = topic_hint.strip()
                custom = {
                    "title": f"{hint_short[:60]} — cú bẻ lái phút chót",
                    "hook": (
                        f"Tưởng chuyện nhỏ về '{hint_short[:45]}', ai ngờ lộ sự thật ngã ngửa"
                    ),
                    "premise": (
                        f"Đoạn chat xoay quanh tình huống: {hint_short}. "
                        "Nhân vật chính mở đầu tưởng bình thường nhưng càng nhắn càng lộ bất ngờ."
                    ),
                    "suggested_characters": ["Tôi", "Nhân vật B"],
                    "platform_hint": "messenger",
                }
                rest = [_normalize_idea(x) for x in bank[: max(0, limit - 1)]]
                return [_normalize_idea(custom), *rest]
            return [_normalize_idea(item) for item in bank[:limit]]

    if topic_hint.strip():
        t = topic_hint.strip()
        custom_cards = [
            {
                "title": f"{t[:52]}: Tin nhắn nửa đêm",
                "hook": f"Một câu hỏi ngắn về {t[:40]} mở ra cú lật khó đỡ",
                "premise": (
                    f"Hai người bạn nhắn qua lại về chuyện {t}, ban đầu chối rồi tự khai sạch."
                ),
                "suggested_characters": ["Tôi", "Minh"],
                "platform_hint": "messenger",
            },
            {
                "title": f"Nhắn nhầm vì {t[:42]}",
                "hook": "Gửi nhầm đoạn ghi chú vào đúng nhóm có mặt người trong cuộc",
                "premise": (
                    f"Tình huống dở khóc dở cười khi chủ đề {t} bị gửi nhầm sang khung chat."
                ),
                "suggested_characters": ["Linh", "Tuấn"],
                "platform_hint": "instagram",
            },
        ]
        pool = [*custom_cards, *_FALLBACK_BANK["hai_huoc"], *_FALLBACK_BANK["cong_so"]]
        return [_normalize_idea(item) for item in pool[:limit]]

    mixed = [
        _FALLBACK_BANK["cong_so"][0],
        _FALLBACK_BANK["tinh_cam"][0],
        _FALLBACK_BANK["gia_dinh"][0],
        _FALLBACK_BANK["hai_huoc"][0],
        _FALLBACK_BANK["cong_so"][2],
    ]
    return [_normalize_idea(item) for item in mixed[:limit]]


def discover_chat_ideas(
    *,
    source: Literal["reddit", "topic"] = "reddit",
    topic_hint: str = "",
    limit: int = 5,
    use_llm: bool = True,
    reddit_timeout: float = 8.0,
    llm_timeout: float = 15.0,
    reddit_client: httpx.Client | None = None,
    llm_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Gợi ý tối đa 5 ý tưởng truyện chat 1 chạm (Reddit công khai hoặc chủ đề ngắn)."""
    cap = max(1, min(8, int(limit)))
    eff_source: Literal["reddit", "topic"] = "topic" if source == "topic" else "reddit"
    clean_topic = (topic_hint or "").strip()

    reddit_candidates: list[dict[str, Any]] = []
    if eff_source == "reddit":
        reddit_candidates = fetch_reddit_hot_candidates(
            limit=15,
            timeout=reddit_timeout,
            client=reddit_client,
        )

    is_fake_llm = os.environ.get("CHATTING_FAKE_LLM") == "1"
    api_key = load_gemini_api_key()
    has_key = bool(api_key and is_valid_gemini_api_key(api_key))

    can_call_llm = bool(
        use_llm
        and not is_fake_llm
        and (has_key or llm_transport is not None)
        and (eff_source == "topic" or bool(reddit_candidates))
    )

    if can_call_llm:
        if eff_source == "reddit" and reddit_candidates:
            sys_prompt = (
                "Bạn là biên tập viên kịch bản Chatting Shorts tiếng Việt (Hay Biết Tuốt).\n"
                "Hãy chọn 5 bài hấp dẫn nhất từ danh sách Reddit dưới đây và Việt hóa tự nhiên "
                "thành 5 thẻ ý tưởng dựng hội thoại Messenger/Instagram.\n"
                "Mỗi thẻ gồm: title (<= 70 ký tự), hook (1 câu gợi tò mò), premise (2 câu tóm "
                "tắt có twist/punchline), suggested_characters (2-3 tên tiếng Việt), "
                "platform_hint ('messenger' hoặc 'instagram'), source_index (chỉ số 0..N)."
            )
            lines = []
            for idx, cand in enumerate(reddit_candidates):
                lines.append(
                    f"[{idx}] r/{cand['subreddit']} | score={cand['score']} | {cand['title']}\n"
                    f"{cand['body'][:350]}"
                )
            joined_lines = "\n---\n".join(lines)
            user_prompt = f"Chọn {cap} bài hay nhất để dựng truyện chat:\n\n{joined_lines}"
        else:
            chip_label = TOPIC_CHIP_LABELS.get(
                clean_topic.lower(), clean_topic or "đời sống giới trẻ"
            )
            sys_prompt = (
                "Bạn là biên tập viên kịch bản Chatting Shorts tiếng Việt (Hay Biết Tuốt).\n"
                "Hãy gợi ý đúng 5 tình huống hội thoại chat tiếng Việt đời thường, có cao trào "
                "và cú bẻ lái bất ngờ (không thô tục).\n"
                "Mỗi thẻ gồm: title, hook, premise (2 câu rõ nhân vật + nút thắt), "
                "suggested_characters (2-3 tên), platform_hint ('messenger' hoặc 'instagram')."
            )
            user_prompt = f"Chủ đề / gợi ý ngắn: {chip_label}\nSố lượng cần trả: {cap} ý tưởng."

        try:
            parsed, _timings = generate_structured_json(
                sys_prompt,
                user_prompt,
                model=RADAR_MODEL,
                models=[RADAR_MODEL],
                api_key=api_key,
                temperature=0.7,
                timeout=llm_timeout,
                response_schema=RADAR_JSON_SCHEMA,
                max_output_tokens=1600,
                transport=llm_transport,
            )
            raw_ideas = parsed.get("ideas") if isinstance(parsed, dict) else None
            if isinstance(raw_ideas, list) and raw_ideas:
                normalized: list[dict[str, Any]] = []
                for item in raw_ideas[:cap]:
                    if not isinstance(item, dict):
                        continue
                    src_url = ""
                    src_credit = ""
                    src_idx = item.get("source_index")
                    if (
                        eff_source == "reddit"
                        and isinstance(src_idx, int)
                        and 0 <= src_idx < len(reddit_candidates)
                    ):
                        src_url = str(reddit_candidates[src_idx]["source_url"])
                        src_credit = str(reddit_candidates[src_idx]["source_credit"])
                    normalized.append(
                        _normalize_idea(
                            item,
                            source_url=src_url,
                            source_credit=src_credit,
                        )
                    )
                if normalized:
                    return {
                        "ok": True,
                        "source": eff_source,
                        "topic_hint": clean_topic,
                        "fallback": False,
                        "notice": None,
                        "ideas": normalized,
                    }
        except Exception as exc:
            logger.info("Story Radar Gemini fallback offline (%s)", exc)

    fallback_ideas = _offline_fallback_ideas(
        source=eff_source,
        topic_hint=clean_topic,
        reddit_candidates=reddit_candidates,
        limit=cap,
    )
    notice = (
        "Đang hiển thị gợi ý nhanh ngoại tuyến (chưa kết nối được Reddit/Gemini)."
        if (eff_source == "reddit" and not reddit_candidates)
        else None
    )
    return {
        "ok": True,
        "source": eff_source,
        "topic_hint": clean_topic,
        "fallback": True,
        "notice": notice,
        "ideas": fallback_ideas,
    }


__all__ = [
    "DEFAULT_RADAR_SUBREDDITS",
    "RADAR_MODEL",
    "TOPIC_CHIP_LABELS",
    "discover_chat_ideas",
    "fetch_reddit_hot_candidates",
]
