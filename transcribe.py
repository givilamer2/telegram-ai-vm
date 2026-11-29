import os
import sys
from pathlib import Path

from faster_whisper import WhisperModel


def main():
    state_directory = os.environ.get("TELEGRAM_BRIDGE_STATE_DIR")
    cache = (Path(state_directory) if state_directory else Path(__file__).resolve().parent) / ".audio-models"
    model = WhisperModel(
        "base", device="cpu", compute_type="int8",
        download_root=str(cache), local_files_only=len(sys.argv) > 1,
    )
    if len(sys.argv) == 1:
        return
    segments, _ = model.transcribe(sys.argv[1], beam_size=3, vad_filter=True)
    print(" ".join(segment.text.strip() for segment in segments))


if __name__ == "__main__":
    main()
