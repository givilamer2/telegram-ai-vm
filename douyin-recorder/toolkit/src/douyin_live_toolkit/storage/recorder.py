"""把解析后的直播消息写入数据库。"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC

from sqlalchemy.orm import Session

from . import models

logger = logging.getLogger(__name__)


class LiveRecorder:
    """持有一个数据库 Session 和当前直播场次 (LiveSession)，负责落库。"""

    def __init__(
        self,
        session: Session,
        live_session: models.LiveSession,
        *,
        batch_size: int = 1,
        flush_interval: float = 0.5,
    ):
        self.session = session
        self.live_session = live_session
        self.batch_size = max(1, batch_size)
        self.flush_interval = max(0.1, flush_interval)
        self._pending_count = 0
        self._write_failures = 0
        self._last_flush_at: float | None = time.time()
        self._lock = threading.RLock()
        self._stop_flush = threading.Event()
        self._flush_thread: threading.Thread | None = None
        if self.batch_size > 1:
            self._flush_thread = threading.Thread(target=self._flush_loop, daemon=True, name="db-batch-flush")
            self._flush_thread.start()

    @classmethod
    def start_session(
        cls,
        session: Session,
        live_id: str,
        room_id: str,
        room_title: str | None = None,
        anchor_nickname: str | None = None,
        *,
        batch_size: int = 1,
        flush_interval: float = 0.5,
    ) -> LiveRecorder:
        live_session = models.LiveSession(
            live_id=live_id, room_id=room_id, room_title=room_title, anchor_nickname=anchor_nickname
        )
        session.add(live_session)
        session.commit()
        session.refresh(live_session)
        return cls(
            session,
            live_session,
            batch_size=batch_size,
            flush_interval=flush_interval,
        )

    @property
    def pending_count(self) -> int:
        with self._lock:
            return self._pending_count

    @property
    def write_failures(self) -> int:
        with self._lock:
            return self._write_failures

    @property
    def last_flush_at(self) -> float | None:
        with self._lock:
            return self._last_flush_at

    def _commit_locked(self, *, raise_on_error: bool) -> None:
        if self._pending_count == 0:
            return
        try:
            self.session.commit()
        except Exception:
            self.session.rollback()
            self._write_failures += 1
            self._pending_count = 0
            logger.exception("批量写入直播事件失败")
            if raise_on_error:
                raise
        else:
            self._pending_count = 0
            self._last_flush_at = time.time()

    def _flush_loop(self) -> None:
        while not self._stop_flush.wait(self.flush_interval):
            with self._lock:
                self._commit_locked(raise_on_error=False)

    def flush(self) -> None:
        with self._lock:
            self._commit_locked(raise_on_error=True)

    def end_session(self) -> None:
        from datetime import datetime

        self._stop_flush.set()
        if self._flush_thread is not None and self._flush_thread is not threading.current_thread():
            self._flush_thread.join(timeout=self.flush_interval + 1)
        with self._lock:
            self._commit_locked(raise_on_error=False)
            self.live_session.ended_at = datetime.now(UTC).replace(tzinfo=None)
            self.session.commit()

    def set_video_path(self, path: str) -> None:
        with self._lock:
            self._commit_locked(raise_on_error=True)
            self.live_session.video_path = path
            self.session.commit()

    def _add(self, obj) -> None:
        with self._lock:
            self.session.add(obj)
            self._pending_count += 1
            if self._pending_count >= self.batch_size:
                self._commit_locked(raise_on_error=True)

    def record_chat(
        self,
        *,
        user_id: int,
        user_name: str,
        content: str,
        user_level: int | None = None,
        fans_club_level: int | None = None,
        fans_club_name: str | None = None,
        sec_uid: str | None = None,
        emoji_id: int | None = None,
    ) -> None:
        self._add(
            models.ChatEvent(
                session_id=self.live_session.id,
                user_id=user_id,
                user_name=user_name,
                content=content,
                user_level=user_level,
                fans_club_level=fans_club_level,
                fans_club_name=fans_club_name,
                sec_uid=sec_uid,
                emoji_id=emoji_id,
            )
        )

    def record_gift(
        self,
        *,
        user_id: int,
        user_name: str,
        to_user_id: int | None,
        gift_id: int,
        gift_name: str,
        combo_count: int,
        diamond_count: int,
        user_level: int | None = None,
        fans_club_level: int | None = None,
        fans_club_name: str | None = None,
        sec_uid: str | None = None,
    ) -> None:
        self._add(
            models.GiftEvent(
                session_id=self.live_session.id,
                user_id=user_id,
                user_name=user_name,
                to_user_id=to_user_id,
                gift_id=gift_id,
                gift_name=gift_name,
                combo_count=combo_count,
                diamond_count=diamond_count,
                user_level=user_level,
                fans_club_level=fans_club_level,
                fans_club_name=fans_club_name,
                sec_uid=sec_uid,
            )
        )

    def record_member(
        self,
        *,
        user_id: int,
        user_name: str,
        gender: int,
        member_count: int,
        user_level: int | None = None,
        fans_club_level: int | None = None,
        fans_club_name: str | None = None,
        sec_uid: str | None = None,
    ) -> None:
        self._add(
            models.MemberEvent(
                session_id=self.live_session.id,
                user_id=user_id,
                user_name=user_name,
                gender=gender,
                member_count=member_count,
                user_level=user_level,
                fans_club_level=fans_club_level,
                fans_club_name=fans_club_name,
                sec_uid=sec_uid,
            )
        )

    def record_social(
        self,
        *,
        user_id: int,
        user_name: str,
        action: int,
        follow_count: int,
        user_level: int | None = None,
        fans_club_level: int | None = None,
        fans_club_name: str | None = None,
        sec_uid: str | None = None,
    ) -> None:
        self._add(
            models.SocialEvent(
                session_id=self.live_session.id,
                user_id=user_id,
                user_name=user_name,
                action=action,
                follow_count=follow_count,
                user_level=user_level,
                fans_club_level=fans_club_level,
                fans_club_name=fans_club_name,
                sec_uid=sec_uid,
            )
        )

    def record_like(
        self,
        *,
        user_id: int,
        user_name: str,
        count: int,
        total: int,
        user_level: int | None = None,
        fans_club_level: int | None = None,
        fans_club_name: str | None = None,
        sec_uid: str | None = None,
    ) -> None:
        self._add(
            models.LikeEvent(
                session_id=self.live_session.id,
                user_id=user_id,
                user_name=user_name,
                count=count,
                total=total,
                user_level=user_level,
                fans_club_level=fans_club_level,
                fans_club_name=fans_club_name,
                sec_uid=sec_uid,
            )
        )

    def record_room_stat(
        self,
        *,
        current_viewers: int | None = None,
        total_viewers: int | None = None,
        popularity: int | None = None,
        display_text: str | None = None,
    ) -> None:
        self._add(
            models.RoomStatSnapshot(
                session_id=self.live_session.id,
                current_viewers=current_viewers,
                total_viewers=total_viewers,
                popularity=popularity,
                display_text=display_text,
            )
        )

    def record_fansclub(
        self, *, user_id: int | None, sec_uid: str | None = None, user_name: str | None, event_type: int, content: str
    ) -> None:
        self._add(
            models.FansclubEvent(
                session_id=self.live_session.id,
                user_id=user_id,
                sec_uid=sec_uid,
                user_name=user_name,
                event_type=event_type,
                content=content,
            )
        )

    def record_pk_battle(
        self,
        *,
        left_name: str,
        right_name: str,
        left_id: int | None = None,
        right_id: int | None = None,
        left_score: str,
        right_score: str,
        match_status: int,
        display_status: int,
    ) -> None:
        self._add(
            models.PkBattleEvent(
                session_id=self.live_session.id,
                left_name=left_name,
                right_name=right_name,
                left_id=left_id,
                right_id=right_id,
                left_score=left_score,
                right_score=right_score,
                match_status=match_status,
                display_status=display_status,
            )
        )

    def record_linkmic_snapshot(
        self,
        *,
        linker_map_json: str,
        partner_room_ids: str | None,
        enable_audience_linkmic: int | None,
    ) -> None:
        self._add(
            models.LinkmicEvent(
                session_id=self.live_session.id,
                event_type="snapshot",
                partner_room_id=partner_room_ids,
                linker_map_json=linker_map_json,
                enable_audience_linkmic=enable_audience_linkmic,
            )
        )

    def record_linkmic_transition(self, *, event_type: str, partner_room_id: str) -> None:
        self._add(
            models.LinkmicEvent(
                session_id=self.live_session.id,
                event_type=event_type,
                partner_room_id=partner_room_id,
            )
        )

    def record_product_change(
        self, *, update_toast: str | None, total: int | None,
        product_info_json: str | None, category_info_json: str | None,
    ) -> None:
        self._add(models.ProductChangeEvent(
            session_id=self.live_session.id,
            update_toast=update_toast,
            total=total,
            product_info_json=product_info_json,
            category_info_json=category_info_json,
        ))

    def record_live_shopping(self, *, msg_type: int, promotion_id: int | None) -> None:
        self._add(models.LiveShoppingEvent(
            session_id=self.live_session.id,
            msg_type=msg_type,
            promotion_id=promotion_id,
        ))

    def record_room_rank(self, *, ranks_json: str | None) -> None:
        self._add(models.RoomRankEvent(
            session_id=self.live_session.id,
            ranks_json=ranks_json,
        ))

    def record_room_message(self, *, content: str, msg_type: int, biz_scene: str | None = None) -> None:
        self._add(models.RoomMessageEvent(
            session_id=self.live_session.id,
            content=content,
            msg_type=msg_type,
            biz_scene=biz_scene,
        ))
