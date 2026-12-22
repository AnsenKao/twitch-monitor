import atexit
import os
import queue
import threading
import time

import requests

from .logger import get_logger

WEBHOOK_ENV_KEY = "DISCORD_WEBHOOK"
_FIRST_RETRY_DELAY = 5
_MAX_RETRY_DELAY = 60
_LATE_AFTER = 120  # 秒，晚這麼久才送達就註明原本的時間
_EXIT_WAIT = 5  # 秒，結束程式前等通知送完的時間

logger = get_logger(__name__)


class _Notifier:
    """在背景執行緒依序送通知，斷網時留著等恢復後補送。

    不在呼叫端直接送，是因為斷網時光等 DNS 逾時就要 30 秒，會延後開始錄影。
    """

    def __init__(self):
        self._messages = queue.Queue()
        self._start_lock = threading.Lock()
        self._thread = None

    def send(self, message):
        self._messages.put((message, time.time()))
        with self._start_lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="discord-notify", daemon=True
                )
                self._thread.start()
                atexit.register(self.wait, _EXIT_WAIT)

    def wait(self, timeout):
        """等到通知都送完或逾時，回傳是否全部送完。"""
        deadline = time.monotonic() + timeout
        while self._messages.unfinished_tasks:
            if time.monotonic() >= deadline:
                logger.warning(
                    f"{self._messages.unfinished_tasks} 則 Discord 通知來不及送出"
                )
                return False
            time.sleep(0.05)
        return True

    def _run(self):
        while True:
            message, created_at = self._messages.get()
            try:
                self._deliver(message, created_at)
            except Exception as e:
                logger.error(f"Discord 通知發送失敗：{type(e).__name__}")
            finally:
                self._messages.task_done()

    def _deliver(self, message, created_at):
        delay = _FIRST_RETRY_DELAY
        attempts = 0
        while True:
            content = message
            if time.time() - created_at > _LATE_AFTER:
                sent_at = time.strftime("%m/%d %H:%M", time.localtime(created_at))
                content = f"{message}\n（延遲送達，原本時間 {sent_at}）"
            error = _post(content)
            if error is None:
                if attempts:
                    logger.info(f"Discord 通知已補送（重試 {attempts} 次）")
                return
            if not attempts:
                logger.warning(f"Discord 通知暫時送不出去，會持續重試：{error}")
            attempts += 1
            time.sleep(delay)
            delay = min(delay * 2, _MAX_RETRY_DELAY)


def _post(content):
    """送一則通知。送達或重試也沒用時回傳 None，值得重試時回傳原因。"""
    # 延遲讀取：main.py 的 load_dotenv() 在 import flows 之後才執行，
    # 在 module 層讀會拿到 None。
    webhook_url = os.getenv(WEBHOOK_ENV_KEY)
    if not webhook_url:
        logger.error(f"未設定 {WEBHOOK_ENV_KEY}，略過 Discord 通知：{content}")
        return None
    try:
        resp = requests.post(webhook_url, json={"content": content}, timeout=10)
    except requests.RequestException as e:
        # 例外訊息裡有完整的 webhook 網址，等於密碼，只記類型
        return type(e).__name__
    if resp.status_code == 429 or resp.status_code >= 500:
        return f"HTTP {resp.status_code}"
    # 失效的 webhook 會回 401/404 而不是拋例外，不檢查狀態碼的話通知會靜默失敗。
    if resp.status_code >= 400:
        logger.error(
            f"Discord 通知發送失敗（HTTP {resp.status_code}）：{resp.text[:200]}"
        )
    return None


_notifier = _Notifier()


def send_discord(message: str) -> None:
    """排入背景送出，不會卡住呼叫端。"""
    _notifier.send(message)


def format_yt_links(yt_urls, names=None) -> str:
    if not yt_urls:
        return "（無 YouTube 連結）"
    if len(yt_urls) == 1:
        return f"YouTube：{yt_urls[0]}"
    # names 由呼叫端與 yt_urls 一一對應地累積，長度不符時退回純連結列表
    if names and len(names) == len(yt_urls):
        return "\n".join(
            f"YouTube ({i + 1})：{n}\n{u}"
            for i, (n, u) in enumerate(zip(names, yt_urls))
        )
    return "\n".join(f"YouTube ({i + 1})：{u}" for i, u in enumerate(yt_urls))
