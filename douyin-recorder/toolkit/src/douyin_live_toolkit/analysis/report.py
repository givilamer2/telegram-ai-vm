"""基于采集到的数据做统计分析：弹幕趋势、礼物流水榜、人气曲线、弹幕词频等。"""

from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path

import jieba
import pandas as pd

from ..storage.db import make_engine

logger = logging.getLogger(__name__)

_STOPWORDS = {
    "的",
    "了",
    "是",
    "我",
    "你",
    "他",
    "她",
    "它",
    "这",
    "那",
    "在",
    "就",
    "都",
    "也",
    "和",
    "还",
    "啊",
    "呀",
    "吧",
    "哦",
    "嗯",
    "一个",
    "什么",
    "不",
    "有",
    "个",
    "们",
    "上",
    "下",
    "去",
    "来",
    "到",
    "又",
    "很",
}

_CJK_FONT_CANDIDATES = [
    "Noto Sans CJK SC",
    "WenQuanYi Zen Hei",
    "SimHei",
    "Microsoft YaHei",
    "PingFang SC",
]
_cjk_font_ready = False


def _configure_cjk_font() -> None:
    """给 matplotlib 注册一个支持中文的字体，避免图表里的中文渲染成方框。"""
    global _cjk_font_ready
    if _cjk_font_ready:
        return
    import matplotlib
    from matplotlib import font_manager

    for font_path in font_manager.findSystemFonts():
        if "notosanscjk" in font_path.lower().replace(" ", "").replace("-", ""):
            font_manager.fontManager.addfont(font_path)

    available = {f.name for f in font_manager.fontManager.ttflist}
    chosen = next((name for name in _CJK_FONT_CANDIDATES if name in available), None)
    if chosen:
        matplotlib.rcParams["font.sans-serif"] = [chosen, *matplotlib.rcParams.get("font.sans-serif", [])]
    matplotlib.rcParams["axes.unicode_minus"] = False
    _cjk_font_ready = True


class LiveAnalyzer:
    """针对某一次采集会话 (session_id) 或最新一场直播做数据分析。"""

    def __init__(self, db_url: str, session_id: int | None = None):
        # 复用 storage.db 的全局 engine 缓存 (lru_cache)，避免每个分析 API 请求都新建
        # 一个 engine (连接池/迁移开销) 且进程退出时留下未关闭连接的 ResourceWarning。
        self.engine = make_engine(db_url)
        self.session_id = session_id or self._latest_session_id()
        self._cache: dict[str, pd.DataFrame] = {}

    def _latest_session_id(self) -> int:
        df = pd.read_sql("SELECT id FROM live_sessions ORDER BY id DESC LIMIT 1", self.engine)
        if df.empty:
            raise ValueError("数据库里还没有任何采集会话记录")
        return int(df.iloc[0]["id"])

    def _read(self, table: str) -> pd.DataFrame:
        # LiveAnalyzer 在单个请求生命周期内被创建，同一张表读多次应返回同一份快照
        # (summary() / fans_club_members() / follow_conversion() 都会重复读这些表)。
        cached = self._cache.get(table)
        if cached is not None:
            return cached
        df = pd.read_sql(
            f"SELECT * FROM {table} WHERE session_id = :sid",
            self.engine,
            params={"sid": self.session_id},
            parse_dates=["received_at"],
        )
        self._cache[table] = df
        return df

    # ---- 各类明细 ----

    def chats(self) -> pd.DataFrame:
        return self._read("chat_events")

    def gifts(self) -> pd.DataFrame:
        return self._read("gift_events")

    def members(self) -> pd.DataFrame:
        return self._read("member_events")

    def socials(self) -> pd.DataFrame:
        return self._read("social_events")

    def likes(self) -> pd.DataFrame:
        return self._read("like_events")

    def room_stats(self) -> pd.DataFrame:
        return self._read("room_stat_snapshots")

    def pk_battles(self) -> pd.DataFrame:
        return self._read("pk_battle_events")

    def linkmic_events(self) -> pd.DataFrame:
        """连麦状态轮询记录 (event_type: connect/disconnect/snapshot)，精度=轮询间隔。"""
        return self._read("linkmic_events")

    def product_changes(self) -> pd.DataFrame:
        return self._read("product_change_events")

    def live_shopping_events(self) -> pd.DataFrame:
        return self._read("live_shopping_events")

    def room_ranks(self) -> pd.DataFrame:
        return self._read("room_rank_events")

    def room_messages(self) -> pd.DataFrame:
        return self._read("room_message_events")

    # ---- 分析指标 ----

    def _count_trend(self, df: pd.DataFrame, freq: str, col_name: str) -> pd.DataFrame:
        if df.empty:
            return df
        return df.set_index("received_at").resample(freq).size().rename(col_name).to_frame()

    def chat_trend(self, freq: str = "1min") -> pd.DataFrame:
        """按时间粒度统计弹幕条数。"""
        return self._count_trend(self.chats(), freq, "chat_count")

    def member_trend(self, freq: str = "1min") -> pd.DataFrame:
        """按时间粒度统计进场人次。"""
        return self._count_trend(self.members(), freq, "member_count")

    def social_trend(self, freq: str = "1min") -> pd.DataFrame:
        """按时间粒度统计关注次数。"""
        return self._count_trend(self.socials(), freq, "social_count")

    def like_trend(self, freq: str = "1min") -> pd.DataFrame:
        """按时间粒度统计点赞总数 (累加每条消息的 count 字段)。"""
        df = self.likes()
        if df.empty:
            return df
        return df.set_index("received_at").resample(freq)["count"].sum().rename("like_count").to_frame()

    def gift_leaderboard(self, top_n: int = 20) -> pd.DataFrame:
        """按用户汇总打赏钻石总数，取 Top N。"""
        df = self.gifts()
        if df.empty:
            return df
        df["value"] = df["combo_count"] * df["diamond_count"]
        board = (
            df.groupby(["user_id", "user_name"])["value"]
            .sum()
            .reset_index()
            .sort_values("value", ascending=False)
            .head(top_n)
        )
        return board

    def _sec_uid_map(self) -> pd.Series:
        """从所有事件表收集 user_id → sec_uid 映射。"""
        sources = [
            self._read(t)
            for t in ("fansclub_events", "chat_events", "gift_events", "member_events", "like_events", "social_events")
        ]
        chunks = []
        for df in sources:
            if df.empty or "sec_uid" not in df.columns or "user_id" not in df.columns:
                continue
            chunk = df.dropna(subset=["sec_uid"])[["user_id", "sec_uid"]].drop_duplicates(subset="user_id")
            if not chunk.empty:
                chunks.append(chunk)
        if not chunks:
            return pd.Series(dtype=object)
        return pd.concat(chunks, ignore_index=True).drop_duplicates(subset="user_id").set_index("user_id")["sec_uid"]

    def fans_club_members(self, top_n: int = 20) -> pd.DataFrame:
        """粉丝团等级榜：汇总弹幕/礼物/进场/点赞/关注里出现过的用户，按粉丝团等级降序去重。"""
        cols = ["user_id", "user_name", "user_level", "fans_club_level", "fans_club_name"]
        frames = [
            df[cols]
            for df in (self.chats(), self.gifts(), self.members(), self.likes(), self.socials())
            if not df.empty and "fans_club_level" in df.columns
        ]
        if not frames:
            return pd.DataFrame(columns=[*cols, "sec_uid"])
        combined = pd.concat(frames, ignore_index=True).dropna(subset=["fans_club_level"])
        if combined.empty:
            return combined
        result = (
            combined.sort_values(["fans_club_level", "user_level"], ascending=False)
            .drop_duplicates(subset=["user_id"])
            .head(top_n)
            .reset_index(drop=True)
        )
        sec_map = self._sec_uid_map()
        if not sec_map.empty:
            result["sec_uid"] = result["user_id"].map(sec_map)
        return result

    def gift_type_summary(self) -> pd.DataFrame:
        """按礼物种类汇总送出次数与总价值。"""
        df = self.gifts()
        if df.empty:
            return df
        df["value"] = df["combo_count"] * df["diamond_count"]
        return (
            df.groupby("gift_name")
            .agg(times=("id", "count"), total_value=("value", "sum"))
            .reset_index()
            .sort_values("total_value", ascending=False)
        )

    def popularity_curve(self) -> pd.DataFrame:
        """在线人数随时间变化曲线。"""
        df = self.room_stats()
        if df.empty:
            return df
        return df.dropna(subset=["current_viewers"])[["received_at", "current_viewers"]].sort_values("received_at")

    def follow_conversion(self) -> dict:
        """进场人次 vs 关注人次的粗略转化率。"""
        member_count = len(self.members())
        follow_count = len(self.socials())
        rate = (follow_count / member_count) if member_count else 0.0
        return {"member_count": member_count, "follow_count": follow_count, "conversion_rate": rate}

    def top_chat_words(self, top_n: int = 30) -> list[tuple[str, int]]:
        """弹幕分词词频统计 (jieba)。"""
        df = self.chats()
        if df.empty:
            return []
        counter: Counter[str] = Counter()
        for content in df["content"].dropna():
            for word in jieba.cut(str(content)):
                word = word.strip()
                if len(word) < 2 or word in _STOPWORDS:
                    continue
                counter[word] += 1
        return counter.most_common(top_n)

    # ---- 报表输出 ----

    def summary(self) -> dict:
        gifts_df = self.gifts()
        gifts_df = (
            gifts_df.assign(value=gifts_df["combo_count"] * gifts_df["diamond_count"])
            if not gifts_df.empty
            else gifts_df
        )
        return {
            "session_id": self.session_id,
            "chat_count": len(self.chats()),
            "gift_count": len(gifts_df),
            "gift_total_value": int(gifts_df["value"].sum()) if not gifts_df.empty else 0,
            "member_count": len(self.members()),
            "like_total": int(self.likes()["count"].sum()) if not self.likes().empty else 0,
            **self.follow_conversion(),
        }

    def save_charts(self, out_dir: str | Path) -> list[Path]:
        """生成弹幕趋势图、人气曲线图、礼物榜单图，保存为 PNG，返回文件路径列表。"""
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        _configure_cjk_font()

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []

        trend = self.chat_trend()
        if not trend.empty:
            fig, ax = plt.subplots(figsize=(10, 4))
            ax.plot(trend.index, trend["chat_count"])
            ax.set_title("弹幕数量趋势")
            ax.set_xlabel("时间")
            ax.set_ylabel("弹幕条数/分钟")
            fig.autofmt_xdate()
            path = out_dir / f"session_{self.session_id}_chat_trend.png"
            fig.savefig(path, dpi=150, bbox_inches="tight")
            plt.close(fig)
            saved.append(path)

        curve = self.popularity_curve()
        if not curve.empty:
            fig, ax = plt.subplots(figsize=(10, 4))
            ax.plot(curve["received_at"], curve["current_viewers"])
            ax.set_title("在线人数曲线")
            ax.set_xlabel("时间")
            ax.set_ylabel("当前观看人数")
            fig.autofmt_xdate()
            path = out_dir / f"session_{self.session_id}_popularity.png"
            fig.savefig(path, dpi=150, bbox_inches="tight")
            plt.close(fig)
            saved.append(path)

        board = self.gift_leaderboard(top_n=15)
        if not board.empty:
            fig, ax = plt.subplots(figsize=(8, max(4, len(board) * 0.4)))
            ax.barh(board["user_name"].astype(str), board["value"])
            ax.invert_yaxis()
            ax.set_title("打赏榜 Top15 (钻石)")
            ax.set_xlabel("钻石总价值")
            path = out_dir / f"session_{self.session_id}_gift_leaderboard.png"
            fig.savefig(path, dpi=150, bbox_inches="tight")
            plt.close(fig)
            saved.append(path)

        return saved
