import errno
import http.client
import socket
import ssl
import time

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError

from utils import get_logger

logger = get_logger(__name__)

# 家裡網路斷過 3 個多小時，等久一點才接得回來；再久就交給下一輪重試
GIVE_UP_AFTER = 6 * 3600
_FIRST_DELAY = 5
_MAX_DELAY = 120

_TRANSIENT_HTTP_STATUS = {408, 429, 500, 502, 503, 504}
# OSError 也包含檔案不存在、磁碟錯誤，那些重試沒有用，所以只列網路相關的
_NETWORK_ERRNOS = {
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.ENETRESET,
    errno.EHOSTDOWN,
    errno.EHOSTUNREACH,
    errno.EADDRNOTAVAIL,
    errno.ETIMEDOUT,
    errno.EPIPE,
}


def is_transient(exc):
    """網路斷線或伺服器暫時性錯誤，等一下再試就可能成功。"""
    if isinstance(exc, HttpError):
        return int(exc.resp.status) in _TRANSIENT_HTTP_STATUS
    if isinstance(exc, RefreshError):
        return bool(exc.retryable)
    if isinstance(
        exc,
        (
            TransportError,
            httplib2.ServerNotFoundError,
            http.client.HTTPException,
            ssl.SSLError,
            ConnectionError,
            TimeoutError,
            socket.gaierror,
        ),
    ):
        return True
    return isinstance(exc, OSError) and exc.errno in _NETWORK_ERRNOS


class Backoff:
    """連續失敗時逐次拉長等待；超過 give_up_after 秒沒有進展就放棄。"""

    def __init__(self, what, give_up_after=GIVE_UP_AFTER):
        self._what = what
        self._give_up_after = give_up_after
        self.progressed()

    def progressed(self):
        self._delay = _FIRST_DELAY
        self._last_progress = time.monotonic()

    def wait_or_raise(self, exc):
        """暫時性錯誤就等一下再返回；不該重試或等太久了就把 exc 往上拋。"""
        if not is_transient(exc):
            raise exc
        stalled = time.monotonic() - self._last_progress
        if stalled + self._delay > self._give_up_after:
            logger.error(f"{self._what}：等了 {int(stalled)} 秒仍無法恢復，放棄")
            raise exc
        logger.warning(
            f"{self._what} 暫時失敗，{self._delay} 秒後重試：{type(exc).__name__}: {str(exc)[:200]}"
        )
        time.sleep(self._delay)
        self._delay = min(self._delay * 2, _MAX_DELAY)


def call_with_retry(func, what, give_up_after=GIVE_UP_AFTER):
    backoff = Backoff(what, give_up_after)
    while True:
        try:
            return func()
        except Exception as e:
            backoff.wait_or_raise(e)
