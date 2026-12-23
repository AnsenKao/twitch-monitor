"""上傳前先留下音檔，給 vod-search 在本機轉錄用。

沒設定環境變數 KEEP_AUDIO_DIR 就完全不做事。這裡的任何失敗都只記錄，
不能影響上傳；沒留到音檔的影片，vod-search 會改用 YouTube 自動字幕。
"""
import os
import subprocess

from .logger import get_logger

logger = get_logger(__name__)


class KeptAudio:
    """上傳前抽出音檔，上傳成功拿到影片 ID 後才改成正式檔名。

    抽音檔要讀完整支影片，放在上傳之後做的話，影片已上傳但還沒刪的時間會變長，
    這時被中斷，下次啟動就會再傳一支重複的。
    """

    def __init__(self, video_path, timeout=1800):
        self._directory = os.getenv("KEEP_AUDIO_DIR")
        self._part = None
        if not self._directory:
            return
        name = os.path.splitext(os.path.basename(video_path))[0]
        part = os.path.join(self._directory, f"{name}.part")
        try:
            os.makedirs(self._directory, exist_ok=True)
            subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", video_path,
                 "-map", "0:a:0", "-c", "copy", "-f", "mp4", part],
                check=True, capture_output=True, text=True, timeout=timeout,
            )
            self._part = part
        except Exception as e:
            detail = (getattr(e, "stderr", None) or str(e)).strip()[-300:]
            logger.warning(f"Could not keep audio of {video_path}: {detail}")
            _remove(part)

    def save(self, video_id):
        if not self._part:
            return
        path = os.path.join(self._directory, f"{video_id}.m4a")
        try:
            os.replace(self._part, path)
            logger.info(f"Kept audio for transcription: {path}")
        except OSError as e:
            logger.warning(f"Could not save audio {path}: {e}")
        self._part = None

    def discard(self):
        if self._part:
            _remove(self._part)
            self._part = None


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass
