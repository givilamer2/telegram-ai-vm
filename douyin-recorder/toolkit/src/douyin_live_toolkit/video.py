"""用 ffmpeg 拉流录制直播画面+声音 (连麦/PK 画面已合成在主播流里，无需单独处理)。"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_QUALITY_PRIORITY = ("FULL_HD1", "HD1", "SD1", "SD2")


def pick_flv_url(room_info: dict, prefer: tuple[str, ...] = _QUALITY_PRIORITY) -> str:
    """从 room_info['stream_url']['flv_pull_url'] 里按画质优先级挑一个可用的拉流地址。"""
    flv_map = (room_info.get("stream_url") or {}).get("flv_pull_url") or {}
    for quality in prefer:
        if quality in flv_map:
            return flv_map[quality]
    if flv_map:
        return next(iter(flv_map.values()))
    raise ValueError("room_info 中没有可用的 flv_pull_url，可能直播已结束或字段结构已变化")


class VideoRecorder:
    """对单个直播间拉流地址做 ffmpeg 无损转封装录制 (copy 编码，不重新压制)。"""

    def __init__(self, stream_url: str, output_path: str | Path):
        self.stream_url = stream_url
        self.output_path = Path(output_path)
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "warning",
            "-i",
            self.stream_url,
            "-c",
            "copy",
            # 直播源本身是 h264+aac，这两种编码浏览器 <video> 原生支持；
            # 用 fragmented mp4 封装 (而不是 flv) 这样网页能直接播放，
            # 且即使录制中途被打断文件也基本可用，不需要等 ffmpeg 写完 moov。
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof",
            str(self.output_path),
        ]
        logger.info("开始录制视频 -> %s", self.output_path)
        # stderr 不能用 PIPE 却不读取：长录制时管道缓冲写满会阻塞 ffmpeg。
        # 这里不需要解析 ffmpeg 日志，直接丢弃即可。
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self) -> None:
        if self._proc is None or self._proc.poll() is not None:
            return
        try:
            self._proc.communicate(input=b"q", timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        logger.info("视频录制已停止: %s", self.output_path)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None
