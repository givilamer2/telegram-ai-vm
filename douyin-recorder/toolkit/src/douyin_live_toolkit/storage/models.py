from __future__ import annotations

import datetime as dt

from sqlalchemy import BigInteger, DateTime, ForeignKey, String, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class UserProfileMixin:
    """弹幕/礼物/进场/关注/点赞等事件共用的发送者画像字段。

    数据来自 protobuf User 消息，字段本身就有，只是之前没有落库：
    - user_level: 抖音账号等级 (User.Level)
    - fans_club_level / fans_club_name: 该用户在本直播间主播粉丝团里的等级/团名
      (User.FansClub.data.level / clubName)，没加入粉丝团则为 None。
    - sec_uid: 抖音用户唯一标识，用于构造个人主页链接。
    """

    user_level: Mapped[int | None] = mapped_column(default=None)
    fans_club_level: Mapped[int | None] = mapped_column(default=None)
    fans_club_name: Mapped[str | None] = mapped_column(String(64), default=None)
    sec_uid: Mapped[str | None] = mapped_column(String(255), default=None)


class LiveSession(Base):
    """一次采集会话（对应一场直播的一次连接周期）。"""

    __tablename__ = "live_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    live_id: Mapped[str] = mapped_column(String(32), index=True)
    room_id: Mapped[str] = mapped_column(String(32), index=True)
    room_title: Mapped[str | None] = mapped_column(String(255), default=None)
    anchor_nickname: Mapped[str | None] = mapped_column(String(255), default=None)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    video_path: Mapped[str | None] = mapped_column(String(500), default=None)
    """本次采集录制的视频文件路径 (--record-video 开启时才有)"""

    chats: Mapped[list[ChatEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    gifts: Mapped[list[GiftEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    members: Mapped[list[MemberEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    socials: Mapped[list[SocialEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    likes: Mapped[list[LikeEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    stats: Mapped[list[RoomStatSnapshot]] = relationship(back_populates="session", cascade="all, delete-orphan")
    fansclub_events: Mapped[list[FansclubEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    pk_battle_events: Mapped[list[PkBattleEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    linkmic_events: Mapped[list[LinkmicEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    product_change_events: Mapped[list[ProductChangeEvent]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )
    live_shopping_events: Mapped[list[LiveShoppingEvent]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )
    room_rank_events: Mapped[list[RoomRankEvent]] = relationship(back_populates="session", cascade="all, delete-orphan")
    room_message_events: Mapped[list[RoomMessageEvent]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )


class ChatEvent(UserProfileMixin, Base):
    """弹幕消息 (WebcastChatMessage)。"""

    __tablename__ = "chat_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_name: Mapped[str] = mapped_column(String(255))
    content: Mapped[str] = mapped_column(Text)
    emoji_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    """emoji 弹幕的 emoji_id (WebcastEmojiChatMessage)，普通弹幕为 None"""
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="chats")


class GiftEvent(UserProfileMixin, Base):
    """礼物消息 (WebcastGiftMessage)。"""

    __tablename__ = "gift_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_name: Mapped[str] = mapped_column(String(255))
    to_user_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    gift_id: Mapped[int] = mapped_column(BigInteger)
    gift_name: Mapped[str] = mapped_column(String(255))
    combo_count: Mapped[int] = mapped_column(BigInteger, default=1)
    diamond_count: Mapped[int] = mapped_column(BigInteger, default=0)
    """单个礼物的钻石价值，combo_count * diamond_count 即为该条流水的总价值"""
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="gifts")


class MemberEvent(UserProfileMixin, Base):
    """进场消息 (WebcastMemberMessage)。"""

    __tablename__ = "member_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_name: Mapped[str] = mapped_column(String(255))
    gender: Mapped[int] = mapped_column(default=0)
    """0=未知/女 1=男，字段来自客户端上报，仅供参考"""
    member_count: Mapped[int] = mapped_column(BigInteger, default=0)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="members")


class SocialEvent(UserProfileMixin, Base):
    """关注/分享消息 (WebcastSocialMessage)。"""

    __tablename__ = "social_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_name: Mapped[str] = mapped_column(String(255))
    action: Mapped[int] = mapped_column(default=0)
    follow_count: Mapped[int] = mapped_column(BigInteger, default=0)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="socials")


class LikeEvent(UserProfileMixin, Base):
    """点赞消息 (WebcastLikeMessage)。"""

    __tablename__ = "like_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_name: Mapped[str] = mapped_column(String(255))
    count: Mapped[int] = mapped_column(BigInteger, default=0)
    total: Mapped[int] = mapped_column(BigInteger, default=0)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="likes")


class RoomStatSnapshot(Base):
    """房间人气/统计快照 (WebcastRoomUserSeqMessage / WebcastRoomStatsMessage)。"""

    __tablename__ = "room_stat_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    current_viewers: Mapped[int | None] = mapped_column(BigInteger, default=None)
    total_viewers: Mapped[int | None] = mapped_column(BigInteger, default=None)
    popularity: Mapped[int | None] = mapped_column(BigInteger, default=None)
    display_text: Mapped[str | None] = mapped_column(String(255), default=None)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="stats")


class FansclubEvent(Base):
    """粉丝团消息 (WebcastFansclubMessage)。"""

    __tablename__ = "fansclub_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    sec_uid: Mapped[str | None] = mapped_column(String(255), default=None)
    """抖音用户唯一标识 (User.sec_uid)，用于构造个人主页链接 https://www.douyin.com/user/{sec_uid}"""
    user_name: Mapped[str | None] = mapped_column(String(255), default=None)
    event_type: Mapped[int] = mapped_column(default=0)
    content: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="fansclub_events")


class PkBattleEvent(Base):
    """跨房间连麦PK比分快照 (WebcastMatchAgainstScoreMessage)。"""

    __tablename__ = "pk_battle_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    left_name: Mapped[str] = mapped_column(String(255), default="")
    right_name: Mapped[str] = mapped_column(String(255), default="")
    left_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    """对面(left方)主播的用户ID或房间ID（来自 left_team_id / LeftPlayersList）"""
    right_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    """对面(right方)主播的用户ID或房间ID"""
    left_score: Mapped[str] = mapped_column(String(64), default="")
    right_score: Mapped[str] = mapped_column(String(64), default="")
    match_status: Mapped[int] = mapped_column(default=0)
    display_status: Mapped[int] = mapped_column(default=0)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="pk_battle_events")


class LinkmicEvent(Base):
    """连麦状态事件：通过轮询 room_info 的 linker_map 变化推断得出 (非实时消息，精度=轮询间隔)。"""

    __tablename__ = "linkmic_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    event_type: Mapped[str] = mapped_column(String(16))
    """connect / disconnect / snapshot"""
    partner_room_id: Mapped[str | None] = mapped_column(String(32), default=None)
    linker_map_json: Mapped[str | None] = mapped_column(Text, default=None)
    enable_audience_linkmic: Mapped[int | None] = mapped_column(default=None)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="linkmic_events")


class ProductChangeEvent(Base):
    """商品上下架/讲解变更 (WebcastProductChangeMessage)。"""

    __tablename__ = "product_change_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    update_toast: Mapped[str | None] = mapped_column(String(255), default=None)
    total: Mapped[int | None] = mapped_column(BigInteger, default=None)
    product_info_json: Mapped[str | None] = mapped_column(Text, default=None)
    """update_product_info_list 序列化 JSON (promotion_id / index / explain_type)"""
    category_info_json: Mapped[str | None] = mapped_column(Text, default=None)
    """update_category_info_list 序列化 JSON"""
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="product_change_events")


class LiveShoppingEvent(Base):
    """直播带货消息 (WebcastLiveShoppingMessage)。"""

    __tablename__ = "live_shopping_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    msg_type: Mapped[int] = mapped_column(default=0)
    promotion_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="live_shopping_events")


class RoomRankEvent(Base):
    """直播间排行榜快照 (WebcastRoomRankMessage)。"""

    __tablename__ = "room_rank_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    ranks_json: Mapped[str | None] = mapped_column(Text, default=None)
    """ranks_list 序列化 JSON (user_id / user_name / score_str / profile_hidden)"""
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="room_rank_events")


class RoomMessageEvent(Base):
    """房间系统消息 (WebcastRoomMessage / WebcastCommonTextMessage)。"""

    __tablename__ = "room_message_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("live_sessions.id"), index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    msg_type: Mapped[int] = mapped_column(default=0)
    """1=RoomMessage, 2=CommonTextMessage"""
    biz_scene: Mapped[str | None] = mapped_column(String(64), default=None)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    session: Mapped[LiveSession] = relationship(back_populates="room_message_events")
