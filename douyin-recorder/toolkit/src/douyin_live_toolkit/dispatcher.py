"""把 WebSocket 收到的 protobuf 消息按 method 分发、解析并落库。"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable

from .storage.recorder import LiveRecorder
from .vendor.douyinlivewebfetcher.douyin_pb import (
    ChatMessage,
    CommonTextMessage,
    ControlMessage,
    EmojiChatMessage,
    FansclubMessage,
    GiftMessage,
    LikeMessage,
    LiveShoppingMessage,
    MatchAgainstScoreMessage,
    MemberMessage,
    ProductChangeMessage,
    RoomMessage,
    RoomRankMessage,
    RoomStatsMessage,
    RoomStreamAdaptationMessage,
    RoomUserSeqMessage,
    SocialMessage,
    UpdateFanTicketMessage,
)

logger = logging.getLogger(__name__)

GENDER_LABELS = {0: "女", 1: "男"}


def _user_profile(user) -> dict:
    """从 protobuf User 消息里提取抖音等级/粉丝团等级/sec_uid 等画像字段。

    未加入主播粉丝团时 fans_club.data 是全零默认值，统一转成 None 而不是 0/""。
    """
    fans_club_data = user.fans_club.data
    return {
        "user_level": user.level or None,
        "fans_club_level": fans_club_data.level or None,
        "fans_club_name": fans_club_data.club_name or None,
        "sec_uid": user.sec_uid or None,
    }


class MessageDispatcher:
    """method 名 -> 解析函数 的路由表，解析结果会写入数据库并打日志。"""

    def __init__(
        self,
        recorder: LiveRecorder,
        on_event: Callable[[str, dict], None] | None = None,
        ws_capture_dir: str | None = None,
        ws_capture_all: bool = False,
        ws_capture_max_per_method: int = 50,
    ):
        self.recorder = recorder
        self.on_event = on_event
        self.ws_capture_dir = ws_capture_dir
        self.ws_capture_all = ws_capture_all
        self.ws_capture_max_per_method = ws_capture_max_per_method
        self._handlers = {
            "WebcastChatMessage": self._on_chat,
            "WebcastGiftMessage": self._on_gift,
            "WebcastLikeMessage": self._on_like,
            "WebcastMemberMessage": self._on_member,
            "WebcastSocialMessage": self._on_social,
            "WebcastRoomUserSeqMessage": self._on_room_user_seq,
            "WebcastRoomStatsMessage": self._on_room_stats,
            "WebcastFansclubMessage": self._on_fansclub,
            "WebcastControlMessage": self._on_control,
            "WebcastMatchAgainstScoreMessage": self._on_pk_battle,
            "WebcastProductChangeMessage": self._on_product_change,
            "WebcastLiveShoppingMessage": self._on_live_shopping,
            "WebcastRoomRankMessage": self._on_room_rank,
            "WebcastRoomMessage": self._on_room_message,
            "WebcastCommonTextMessage": self._on_common_text,
            "WebcastEmojiChatMessage": self._on_emoji_chat,
            "WebcastUpdateFanTicketMessage": self._on_update_fan_ticket,
            "WebcastRoomStreamAdaptationMessage": self._on_room_stream_adaptation,
        }
        self.live_ended = False
        self._unknown_seen: dict[str, int] = {}
        self._dump_counts: dict[str, int] = {}

    def dispatch(self, method: str, payload: bytes) -> None:
        handler = self._handlers.get(method)
        if handler is None:
            count = self._unknown_seen.get(method, 0) + 1
            self._unknown_seen[method] = count
            if count == 1:
                logger.info("[未知消息类型] method=%s payload_len=%s (首次出现)", method, len(payload))
            self._maybe_dump(method, payload)
            return
        if self.ws_capture_all:
            self._maybe_dump(method, payload)
        try:
            handler(payload)
        except Exception:
            logger.exception("解析消息失败: method=%s", method)

    def _maybe_dump(self, method: str, payload: bytes) -> None:
        if self.ws_capture_dir is None:
            return
        dumped = self._dump_counts.get(method, 0)
        if dumped >= self.ws_capture_max_per_method:
            return
        try:
            from pathlib import Path
            out_dir = Path(self.ws_capture_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            ts = int(time.time() * 1000)
            seq = dumped
            safe_method = method.replace("/", "_").replace("\\", "_").replace("..", "_")
            filename = f"{safe_method}_{ts}_{seq}.bin"
            (out_dir / filename).write_bytes(payload)
            with (out_dir / "index.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(
                    {"method": method, "len": len(payload), "file": filename, "ts": ts},
                    ensure_ascii=False,
                ) + "\n")
        except OSError:
            logger.exception("dump ws payload failed: method=%s", method)
            return
        self._dump_counts[method] = dumped + 1

    def _emit(self, kind: str, data: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, data)
            except Exception:
                logger.exception("on_event 回调失败: kind=%s", kind)

    def _on_chat(self, payload: bytes) -> None:
        msg = ChatMessage().parse(payload)
        profile = _user_profile(msg.user)
        logger.info("[弹幕] %s: %s", msg.user.nick_name, msg.content)
        self.recorder.record_chat(user_id=msg.user.id, user_name=msg.user.nick_name, content=msg.content, **profile)
        self._emit("chat", {"user_name": msg.user.nick_name, "content": msg.content, **profile})

    def _on_gift(self, payload: bytes) -> None:
        msg = GiftMessage().parse(payload)
        profile = _user_profile(msg.user)
        logger.info(
            "[礼物] %s 送出 %s x%s (单价%s钻)",
            msg.user.nick_name,
            msg.gift.name,
            msg.combo_count,
            msg.gift.diamond_count,
        )
        self.recorder.record_gift(
            user_id=msg.user.id,
            user_name=msg.user.nick_name,
            to_user_id=msg.to_user.id or None,
            gift_id=msg.gift_id,
            gift_name=msg.gift.name,
            combo_count=msg.combo_count or 1,
            diamond_count=msg.gift.diamond_count,
            **profile,
        )
        self._emit(
            "gift",
            {
                "user_name": msg.user.nick_name,
                "gift_name": msg.gift.name,
                "combo_count": msg.combo_count or 1,
                "diamond_count": msg.gift.diamond_count,
                **profile,
            },
        )

    def _on_like(self, payload: bytes) -> None:
        msg = LikeMessage().parse(payload)
        profile = _user_profile(msg.user)
        logger.info("[点赞] %s 点了 %s 个赞 (累计 %s)", msg.user.nick_name, msg.count, msg.total)
        self.recorder.record_like(
            user_id=msg.user.id,
            user_name=msg.user.nick_name,
            count=msg.count,
            total=msg.total,
            **profile,
        )
        self._emit("like", {"user_name": msg.user.nick_name, "count": msg.count, "total": msg.total, **profile})

    def _on_member(self, payload: bytes) -> None:
        msg = MemberMessage().parse(payload)
        profile = _user_profile(msg.user)
        gender = GENDER_LABELS.get(msg.user.gender, "未知")
        logger.info("[进场] [%s]%s 进入了直播间 (当前%s人)", gender, msg.user.nick_name, msg.member_count)
        self.recorder.record_member(
            user_id=msg.user.id,
            user_name=msg.user.nick_name,
            gender=msg.user.gender,
            member_count=msg.member_count,
            **profile,
        )
        self._emit(
            "member",
            {
                "user_name": msg.user.nick_name,
                "gender": gender,
                "member_count": msg.member_count,
                **profile,
            },
        )

    def _on_social(self, payload: bytes) -> None:
        msg = SocialMessage().parse(payload)
        profile = _user_profile(msg.user)
        logger.info("[关注] %s 关注了主播", msg.user.nick_name)
        self.recorder.record_social(
            user_id=msg.user.id,
            user_name=msg.user.nick_name,
            action=msg.action,
            follow_count=msg.follow_count,
            **profile,
        )
        self._emit("social", {"user_name": msg.user.nick_name, **profile})

    def _on_room_user_seq(self, payload: bytes) -> None:
        msg = RoomUserSeqMessage().parse(payload)
        logger.info("[统计] 当前观看人数=%s 累计观看=%s", msg.total, msg.total_pv_for_anchor)
        self.recorder.record_room_stat(
            current_viewers=msg.total,
            total_viewers=int(msg.total_user) if msg.total_user else None,
            popularity=msg.popularity,
        )
        self._emit("room_stat", {"current_viewers": msg.total, "total_viewers": msg.total_pv_for_anchor})

    def _on_room_stats(self, payload: bytes) -> None:
        msg = RoomStatsMessage().parse(payload)
        logger.info("[房间统计] %s", msg.display_long)
        self.recorder.record_room_stat(display_text=msg.display_long)

    def _on_fansclub(self, payload: bytes) -> None:
        msg = FansclubMessage().parse(payload)
        logger.info("[粉丝团] %s", msg.content)
        self.recorder.record_fansclub(
            user_id=msg.user.id or None,
            sec_uid=msg.user.sec_uid or None,
            user_name=msg.user.nick_name or None,
            event_type=msg.type,
            content=msg.content,
        )
        self._emit("fansclub", {"content": msg.content})

    def _on_control(self, payload: bytes) -> None:
        msg = ControlMessage().parse(payload)
        if msg.status == 3:
            logger.info("[状态] 直播已结束")
            self.live_ended = True
            self._emit("live_ended", {})

    def _on_pk_battle(self, payload: bytes) -> None:
        msg = MatchAgainstScoreMessage().parse(payload)
        against = msg.against
        logger.info(
            "[PK] %s %s : %s %s (match_status=%s, left_team_id=%s, right_team_id=%s)",
            against.left_name,
            against.left_goal,
            against.right_goal,
            against.right_name,
            msg.match_status,
            against.left_team_id,
            against.right_team_id,
        )
        if against.left_player_list or against.right_player_list:
            logger.debug(
                "[PK] PlayerList raw bytes: left=%d right=%d",
                len(against.left_player_list),
                len(against.right_player_list),
            )
        self.recorder.record_pk_battle(
            left_name=against.left_name or "",
            right_name=against.right_name or "",
            left_id=against.left_team_id or None,
            right_id=against.right_team_id or None,
            left_score=against.left_goal or "0",
            right_score=against.right_goal or "0",
            match_status=msg.match_status,
            display_status=msg.display_status,
        )
        self._emit(
            "pk_battle",
            {
                "left_name": against.left_name,
                "right_name": against.right_name,
                "left_id": against.left_team_id or None,
                "right_id": against.right_team_id or None,
                "left_score": against.left_goal,
                "right_score": against.right_goal,
            },
        )

    def _on_product_change(self, payload: bytes) -> None:
        msg = ProductChangeMessage().parse(payload)
        import json

        product_info_json = json.dumps(
            [{"promotion_id": p.promotion_id, "index": p.index, "explain_type": p.explain_type}
             for p in msg.update_product_info_list],
            ensure_ascii=False,
        ) if msg.update_product_info_list else None
        category_info_json = json.dumps(
            [{"id": c.id, "name": c.name, "promotion_ids": list(c.promotion_ids_list), "type": c.type}
             for c in msg.update_category_info_list],
            ensure_ascii=False,
        ) if msg.update_category_info_list else None
        logger.info("[商品变更] %s (共%s件)", msg.update_toast or "", msg.total or 0)
        self.recorder.record_product_change(
            update_toast=msg.update_toast or None,
            total=msg.total or None,
            product_info_json=product_info_json,
            category_info_json=category_info_json,
        )
        self._emit("product_change", {"update_toast": msg.update_toast, "total": msg.total})

    def _on_live_shopping(self, payload: bytes) -> None:
        msg = LiveShoppingMessage().parse(payload)
        logger.info("[带货] msg_type=%s promotion_id=%s", msg.msg_type, msg.promotion_id)
        self.recorder.record_live_shopping(msg_type=msg.msg_type, promotion_id=msg.promotion_id or None)
        self._emit("live_shopping", {"msg_type": msg.msg_type, "promotion_id": msg.promotion_id})

    def _on_room_rank(self, payload: bytes) -> None:
        import json

        msg = RoomRankMessage().parse(payload)
        ranks_json = json.dumps(
            [{"user_id": r.user.id, "user_name": r.user.nick_name,
              "score_str": r.score_str, "profile_hidden": r.profile_hidden}
             for r in msg.ranks_list],
            ensure_ascii=False,
        ) if msg.ranks_list else None
        logger.info("[排行榜] %s 人上榜", len(msg.ranks_list))
        self.recorder.record_room_rank(ranks_json=ranks_json)
        self._emit("room_rank", {"count": len(msg.ranks_list)})

    def _on_room_message(self, payload: bytes) -> None:
        msg = RoomMessage().parse(payload)
        logger.info("[房间消息] %s", msg.content)
        self.recorder.record_room_message(content=msg.content, msg_type=1, biz_scene=msg.biz_scene or None)
        self._emit("room_message", {"content": msg.content, "msg_type": 1})

    def _on_common_text(self, payload: bytes) -> None:
        msg = CommonTextMessage().parse(payload)
        logger.info("[公共文本] %s", msg.scene)
        self.recorder.record_room_message(content=msg.scene, msg_type=2, biz_scene=None)
        self._emit("room_message", {"content": msg.scene, "msg_type": 2})

    def _on_emoji_chat(self, payload: bytes) -> None:
        msg = EmojiChatMessage().parse(payload)
        profile = _user_profile(msg.user)
        logger.info("[emoji弹幕] %s: emoji_id=%s", msg.user.nick_name, msg.emoji_id)
        self.recorder.record_chat(
            user_id=msg.user.id, user_name=msg.user.nick_name,
            content=msg.default_content or f"[emoji:{msg.emoji_id}]",
            emoji_id=msg.emoji_id or None, **profile,
        )
        self._emit("chat", {"user_name": msg.user.nick_name, "content": msg.default_content or "", **profile})

    def _on_update_fan_ticket(self, payload: bytes) -> None:
        msg = UpdateFanTicketMessage().parse(payload)
        logger.info("[粉丝票] %s", msg.room_fan_ticket_count_text)
        self.recorder.record_room_stat(display_text=msg.room_fan_ticket_count_text or None)
        self._emit("fan_ticket", {"count": msg.room_fan_ticket_count, "text": msg.room_fan_ticket_count_text})

    def _on_room_stream_adaptation(self, payload: bytes) -> None:
        msg = RoomStreamAdaptationMessage().parse(payload)
        logger.info("[画面适配] type=%s height_ratio=%s", msg.adaptation_type, msg.adaptation_height_ratio)
        self.recorder.record_linkmic_transition(
            event_type="adaptation",
            partner_room_id=str(msg.adaptation_type),
            # intentional reuse: partner_room_id column stores the adaptation_type as a string identifier
        )
        self._emit("room_adaptation", {"type": msg.adaptation_type, "height_ratio": msg.adaptation_height_ratio})
