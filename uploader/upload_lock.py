import contextlib
import json
import time

try:
    import fcntl
except ImportError:  # Windows 沒有 fcntl；monitor 只在 macOS 跑
    fcntl = None

from utils import get_logger

logger = get_logger(__name__)

LOCK_PATH = "downloader/.upload.lock"
_FIRST_RETRY = 30 * 60
_MAX_RETRY = 6 * 3600
_LOGIN_RECHECK = 10 * 60


class RetryState:
    """殘留影片的重試進度。存在鎖檔裡，兩個頻道的 process 才不會各試各的。"""

    def __init__(self, data):
        self.failures = data.get("failures", 0)
        self.next_retry = data.get("next_retry", 0)
        self.login_notified = data.get("login_notified", False)

    def to_dict(self):
        return dict(self.__dict__)

    def due(self):
        return time.time() >= self.next_retry

    def record_failure(self):
        """拉長下次重試的間隔（30 分鐘起，最多 6 小時），避免一直消耗 YouTube 配額。"""
        delay = min(_FIRST_RETRY * 2**self.failures, _MAX_RETRY)
        self.failures += 1
        self.next_retry = time.time() + delay

    def record_login_required(self):
        """登入失效時固定隔一段時間檢查一次，不耗配額，重新登入後也能很快接著傳。

        :return: 是不是這次失效的第一次（要發通知）
        """
        first_time = not self.login_notified
        self.login_notified = True
        self.next_retry = time.time() + _LOGIN_RECHECK
        return first_time

    def clear(self):
        self.__init__({})


@contextlib.contextmanager
def upload_lock(blocking=True):
    """
    同一時間只讓一個 process 處理 videos/ 裡錄完的影片。

    兩個頻道共用 videos/，沒有鎖的話可能同時上傳同一支，或把對方切到一半的
    片段傳出去。鎖由系統持有，process 被砍掉會自動釋放。

    :return: 拿到鎖時是 RetryState（離開時存檔）；blocking=False 且鎖被占用時是 None
    """
    with open(LOCK_PATH, "a+", encoding="utf-8") as f:
        if fcntl:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not blocking:
                    yield None
                    return
                logger.info("Another process is uploading, waiting for it to finish...")
                fcntl.flock(f, fcntl.LOCK_EX)

        f.seek(0)
        try:
            data = json.load(f)
        except ValueError:  # 新檔或內容壞掉
            data = None
        state = RetryState(data if isinstance(data, dict) else {})
        try:
            yield state
        finally:
            f.seek(0)
            f.truncate()
            json.dump(state.to_dict(), f)
