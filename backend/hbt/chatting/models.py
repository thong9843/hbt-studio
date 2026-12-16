"""Mô hình dữ liệu Chatting (chat.json, Pydantic 2) theo đặc tả §3."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VALID_BEAT_ROLES: tuple[str, ...] = (
    "setup",
    "build",
    "turn",
    "twist",
    "punchline",
    "outro",
)
BeatRole = Literal["setup", "build", "turn", "twist", "punchline", "outro"]

VALID_STICKER_TAGS = {
    "soc",
    "cuoi",
    "khoc",
    "gian",
    "ngai",
    "yeu",
    "nghi",
    "can",
    "bat_luc",
    "ok",
}


class Character(BaseModel):
    id: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=64)
    side: Literal["left", "right"]
    voice: str = "nam_1"
    gender: Literal["female", "male"] | None = None
    avatar: str | None = None


class Message(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from", min_length=1, max_length=32)
    text: str = Field(min_length=1, max_length=300)
    display_text: str | None = None
    spoken_text: str | None = None
    sticker: str | None = None
    meme_id: str | None = None
    beat_role: BeatRole | None = None
    intensity: int = Field(default=2, ge=1, le=5)
    emotion_cue: str | None = None
    meme_query: str | None = None
    sfx_query: str | None = None
    sfx_id: str | None = None
    asset_origin: Literal["local", "online_fetched"] | None = None
    media_type: Literal["none", "image", "video"] = "none"
    media_path: str | None = None
    media_hint: str | None = None

    @field_validator("beat_role", mode="before")
    @classmethod
    def normalize_beat_role(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip().lower()
        if not s:
            return None
        if s == "reaction":
            return "turn"
        return s if s in VALID_BEAT_ROLES else None

    @field_validator("intensity", mode="before")
    @classmethod
    def clamp_intensity(cls, v: object) -> int:
        if v is None:
            return 2
        try:
            return max(1, min(5, int(v)))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 2

    @field_validator("emotion_cue", mode="before")
    @classmethod
    def normalize_emotion_cue(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip().lower()[:40]
        return s or None

    @model_validator(mode="after")
    def populate_display_and_spoken(self) -> Message:
        if self.display_text is None:
            self.display_text = self.text
        if self.spoken_text is None:
            from hbt.chatting.voice import clean_spoken_text

            self.spoken_text = clean_spoken_text(self.text)
        return self

    @field_validator("sticker")
    @classmethod
    def validate_sticker(cls, v: str | None) -> str | None:
        if v is not None and v not in VALID_STICKER_TAGS:
            accepted = ", ".join(sorted(VALID_STICKER_TAGS))
            raise ValueError(f"Tag sticker không hợp lệ: '{v}'. Chỉ chấp nhận: {accepted}")
        return v


class SourceInfo(BaseModel):
    kind: str = "pasted"  # "reddit", "threads", "pasted"
    url: str | None = None


class BackgroundInfo(BaseModel):
    name: str = "parkour_01"
    seed: int = 7


class ChatDoc(BaseModel):
    hbt_chat: Literal[1] = 1
    title: str = Field(min_length=1, max_length=200)
    platform: Literal["messenger", "instagram"] = "messenger"

    @field_validator("platform", mode="before")
    @classmethod
    def normalize_platform(cls, v: object) -> str:
        s = str(v or "messenger").strip().lower()
        if s == "zalo":
            return "messenger"
        if s in ("messenger", "instagram"):
            return s
        return str(v)

    source: SourceInfo = Field(default_factory=SourceInfo)
    background: BackgroundInfo = Field(default_factory=BackgroundInfo)
    aspect_mode: Literal["fill", "fit"] = "fit"
    music: str | None = "chill_02"
    music_mood: str | None = None
    auto_fetch_online: bool = True
    target_duration_s: float | None = Field(default=None, ge=30.0, le=300.0)
    outro: bool = True
    thumbnail_preset: Literal["editorial_hook", "red_spotlight", "split_contrast"] = (
        "editorial_hook"
    )
    custom_cover: str | None = None
    characters: list[Character]
    messages: list[Message]
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_rules(self) -> ChatDoc:
        # 1. characters: 2-10 (hỗ trợ nhóm chat nhiều nhân vật)
        if not (2 <= len(self.characters) <= 10):
            raise ValueError(f"Số lượng nhân vật phải từ 2 đến 10, nhận {len(self.characters)}")

        # Kiểm tra đúng 1 nhân vật side right
        rights = [c for c in self.characters if c.side == "right"]
        if len(rights) != 1:
            raise ValueError(f"Phải có đúng 1 nhân vật bên phải (side: right), nhận {len(rights)}")

        # Kiểm tra trùng id
        char_ids = {c.id for c in self.characters}
        if len(char_ids) != len(self.characters):
            raise ValueError("ID nhân vật không được trùng nhau")

        # 2. messages: 8-80 tin (hỗ trợ kịch bản dài 2-5 phút)
        if not (8 <= len(self.messages) <= 80):
            raise ValueError(f"Số lượng tin nhắn phải từ 8 đến 80, nhận {len(self.messages)}")

        # 3. Tổng ký tự <= 5000
        total_chars = sum(len(m.text) for m in self.messages)
        if total_chars > 5000:
            raise ValueError(f"Tổng số ký tự tin nhắn tối đa 5000, hiện tại là {total_chars}")

        # 4. Người gửi phải tồn tại trong characters
        for i, m in enumerate(self.messages):
            if m.from_ not in char_ids:
                raise ValueError(
                    f"Tin nhắn thứ {i + 1} có người gửi '{m.from_}' "
                    "không tồn tại trong danh sách nhân vật"
                )

        return self
