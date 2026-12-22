from .uploader import LoginRequiredError, YouTubeUploader
from utils import get_logger

logger = get_logger(__name__)


class UploadFlow:
    def __init__(self, interactive=False, force_login=False):
        self.client_secrets_file = "client_secret.json"
        self.scopes = [
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.force-ssl",
        ]
        self.credentials_file = "credentials.pkl"
        self.uploader = YouTubeUploader(
            self.client_secrets_file,
            self.scopes,
            self.credentials_file,
            interactive,
            force_login,
        )

    def upload(self, video_file, title, description, fallback_title=None):
        """上傳影片，回傳 video ID；失敗回傳 None。登入失效會往上拋。"""
        try:
            logger.info("Starting upload process...")
            video_id = self.uploader.upload_video(
                video_file, title, description, "22", ["Ansen", "Shoto"], fallback_title
            )
            logger.info(f"Upload {title} successful!")
            return video_id
        except LoginRequiredError:
            raise
        except Exception as e:
            logger.error(f"An error occurred during upload: {e}")
            return None

    def add_to_playlist(self, video_id, playlist_id):
        """影片已經上傳完成，所以這裡失敗只回傳 False，不能讓整支影片被當成沒傳。"""
        try:
            self.uploader.add_video_to_playlist(video_id, playlist_id)
            return True
        except Exception as e:
            logger.error(f"Failed to add {video_id} to playlist: {e}")
            return False
