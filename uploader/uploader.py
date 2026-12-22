import os
import pickle

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from utils import get_logger
from .retry import Backoff, call_with_retry

logger = get_logger(__name__)

_CHUNK_SIZE = 64 * 1024 * 1024
_LOGIN_TIMEOUT = 300  # 秒
_PLAYLIST_GIVE_UP_AFTER = 600  # 影片已經上傳好了，不值得為播放清單等太久


class LoginRequiredError(Exception):
    """Google 登入真的失效（不是斷網），需要有人重新登入。"""


class _ChunkedFile(MediaFileUpload):
    """每段先讀進記憶體再送。

    直接傳檔案串流的話，httplib2 在連線被重設時會自動重送一次，但串流已經
    讀到尾端，送出去的是空內容。
    """

    def has_stream(self):
        return False


class YouTubeUploader:
    def __init__(
        self,
        client_secrets_file,
        scopes,
        credentials_file,
        interactive=False,
        force_login=False,
    ):
        """
        :param interactive: 登入失效時是否開瀏覽器重新登入。背景服務要用 False，
            否則會卡在等人登入，後面的影片都傳不了。
        :param force_login: 不管現有登入是否有效，都重新登入
        """
        self.client_secrets_file = client_secrets_file
        self.scopes = scopes
        self.credentials_file = credentials_file
        self.interactive = interactive
        self.credentials = None
        self.youtube = None
        if force_login:
            self.login()
        self.authenticate()

    def authenticate(self):
        """授權並獲取 YouTube API Token"""
        self.credentials = self._load_credentials()
        try:
            if not self.credentials:
                raise LoginRequiredError("沒有可用的登入資料")
            if self.credentials.expired:
                self._refresh()
        except LoginRequiredError as e:
            if not self.interactive:
                raise
            logger.warning(f"{e}，開啟瀏覽器重新登入")
            self.login()

        self.youtube = build(
            "youtube", "v3", credentials=self.credentials, cache_discovery=False
        )

    def _load_credentials(self):
        if not os.path.exists(self.credentials_file):
            return None
        try:
            with open(self.credentials_file, "rb") as token:
                return pickle.load(token)
        except Exception as e:
            logger.error(f"⚠️ 無法讀取 {self.credentials_file}: {e}")
            return None

    def _save_credentials(self):
        # 兩個頻道的 process 共用這個檔，先寫暫存檔再改名，才不會讓對方讀到一半
        tmp_path = f"{self.credentials_file}.{os.getpid()}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as token:
            pickle.dump(self.credentials, token)
        os.replace(tmp_path, self.credentials_file)

    def _refresh(self):
        if not self.credentials.refresh_token:
            raise LoginRequiredError("沒有 refresh token")
        try:
            call_with_retry(
                lambda: self.credentials.refresh(Request()), "更新 YouTube 登入"
            )
        except RefreshError as e:
            if e.retryable:
                raise
            raise LoginRequiredError(f"YouTube 登入已失效：{e}") from e
        self._save_credentials()

    def login(self):
        """開瀏覽器重新登入並儲存新的 token"""
        flow = InstalledAppFlow.from_client_secrets_file(
            self.client_secrets_file, self.scopes
        )
        # port=0 讓系統挑空的 port，固定用 8080 會跟其他服務衝突
        try:
            self.credentials = flow.run_local_server(
                port=0,
                access_type="offline",
                prompt="consent",
                timeout_seconds=_LOGIN_TIMEOUT,
            )
        except AttributeError as e:
            # 逾時沒有人登入時，這個版本的套件會去讀不存在的回應而丟 AttributeError
            raise LoginRequiredError(f"{_LOGIN_TIMEOUT // 60} 分鐘內沒有完成登入") from e
        if not self.credentials.refresh_token:
            logger.warning(
                "⚠️ 警告: Google 沒有提供 refresh_token，這可能導致需要頻繁登入！"
            )
        self._save_credentials()

    def upload_video(
        self, file_path, title, description, category_id, tags, fallback_title=None
    ):
        """
        上傳影片並回傳 video ID。斷線時會等網路恢復，從中斷的地方接著傳。

        :param fallback_title: YouTube 不接受 title 時改用的標題
        """
        try:
            return self._upload(file_path, title, description, category_id, tags)
        except HttpError as e:
            if not fallback_title or fallback_title == title or not _is_invalid_title(e):
                raise
            logger.warning(f"YouTube 不接受標題「{title}」，改用「{fallback_title}」")
            return self._upload(
                file_path, fallback_title, description, category_id, tags
            )

    def _upload(self, file_path, title, description, category_id, tags):
        body = {
            "snippet": {
                "title": title,
                "description": description,
                "tags": tags,
                "categoryId": category_id,
                "defaultLanguage": "zh-TW",
            },
            "status": {"privacyStatus": "private", "madeForKids": False},
        }

        media = _ChunkedFile(file_path, chunksize=_CHUNK_SIZE, resumable=True)
        request = self.youtube.videos().insert(
            part="snippet,status", body=body, media_body=media
        )

        backoff = Backoff("上傳影片")
        uploaded = 0
        response = None
        while response is None:
            try:
                status, response = request.next_chunk()
            except RefreshError as e:
                if not e.retryable:
                    raise LoginRequiredError(f"YouTube 登入已失效：{e}") from e
                backoff.wait_or_raise(e)
                continue
            except Exception as e:
                backoff.wait_or_raise(e)
                # 斷掉的連線不能重用。request 會先問伺服器收到哪裡，再從那裡接著傳
                request.http.close()
                continue
            # 只有真的多傳了資料才算進展，不然一直斷在同一段會永遠重試下去
            if request.resumable_progress > uploaded:
                uploaded = request.resumable_progress
                backoff.progressed()
            if status:
                logger.debug(f"Uploaded {int(status.progress() * 100)}%")

        video_id = response["id"]
        logger.info(f"Upload complete! Video ID: {video_id}")
        return video_id

    def add_video_to_playlist(self, video_id, playlist_id):
        body = {
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": {
                    "kind": "youtube#video",
                    "videoId": video_id,
                },
            }
        }
        request = self.youtube.playlistItems().insert(part="snippet", body=body)
        call_with_retry(request.execute, "加入播放清單", _PLAYLIST_GIVE_UP_AFTER)


def _is_invalid_title(error):
    return int(error.resp.status) == 400 and b"invalidTitle" in (error.content or b"")
