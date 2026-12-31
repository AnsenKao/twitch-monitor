from detection import DetectionFlow
from detection.monitor import StreamMonitor, get_twitch_metadata
from downloader import DownloadFlow
from downloader.recorder import StreamRecorder
from uploader import LoginRequiredError, UploadFlow
from uploader.upload_lock import upload_lock
from utils import (
    get_logger,
    clear_empty_data,
    send_discord,
    format_yt_links,
    sanitize_filename,
    youtube_title,
    is_shutting_down,
)
from utils.keep_audio import KeptAudio
from utils.video_processor import VideoProcessor
from dataclasses import dataclass, field
import asyncio
import json
import os
import queue
import re
import threading
import time

logger = get_logger(__name__)
videos_root = "downloader/videos/"


def auto_detect_and_upload(playlist_id):
    try:
        logger.info("Starting main process")
        detection_flow = DetectionFlow(
            url="https://www.twitch.tv/shxtou/videos?filter=archives&sort=time",
            item_selector="//*[@data-a-target='video-tower-card-0']",
        )
        logger.info("Running detection flow")
        items_dict = asyncio.run(detection_flow.run())
        
        if not items_dict:
            logger.info("No items detected, exiting")
            clear_empty_data("logs")
            return
            
        logger.info(f"Detected items: {items_dict}")
        
        # Convert to list and reverse to process Oldest -> Newest
        items_list = list(items_dict.items())
        items_list.reverse()
        
        logger.info(f"Processing {len(items_list)} items sequentially")

        for title, url in items_list:
            logger.info(f"--- Processing item: {title} ---")
            
            # Ensure clean state (optional warning)
            if os.listdir(videos_root):
                 logger.warning(f"Videos directory not empty before download: {os.listdir(videos_root)}")

            # Download
            detection_item = {title: url}
            download_flow = DownloadFlow(detection_item)
            logger.info(f"Downloading: {title}")
            if not download_flow.run():
                 logger.error(f"Download failed for {title}. Skipping to next item.")
                 send_discord(f"❌ 下載失敗：{title}")
                 continue
            
            # Check if download produced files
            if not os.listdir(videos_root):
                 logger.error(f"Download reported success but no files found in {videos_root}. Skipping to next item.")
                 continue
            
            # Upload
            logger.info(f"Uploading content for: {title}")
            result = upload_existing_videos(playlist_id)

            if result.success:
                # Double check if directory is empty after upload (upload_existing_videos should clean up)
                if not os.listdir(videos_root):
                    logger.info(f"Successfully processed {title}. Updating trace.")
                    send_discord(f"✅ 下載並上傳完成：{title}\nTwitch：{url}\n{result.links()}")
                    detection_flow.update_latest(url)
                else:
                    logger.warning(f"Upload reported success but files remain in {videos_root}. Not updating trace to be safe.")
                    send_discord(f"⚠️ 上傳完成但目錄仍有殘留檔案：{title}\nTwitch：{url}")
                    break
            else:
                logger.error(f"Failed to upload {title}. Stopping workflow to preserve order.")
                send_discord(f"❌ 上傳失敗：{title}\nTwitch：{url}")
                break

    except Exception as e:
        logger.error(f"An error occurred in main process: {e}")
    clear_empty_data("logs")


def single_url_flow(url, playlist_id):
    try:
        logger.info(f"Processing single URL: {url}")
        # 用 streamlink 取得 Twitch 標題（VOD 與直播網址皆適用）
        metadata = get_twitch_metadata(url, logger=logger)
        stream_title = (metadata.get("title") or "").strip() if metadata else ""
        if stream_title:
            logger.info(f"Successfully extracted title: {stream_title}")
        else:
            logger.error(f"Failed to fetch stream title for {url}, falling back to timestamp")
            stream_title = f"video_{int(time.time())}"
        logger.info(f"Using stream title for filename: {stream_title}")
        # 交給 DownloadFlow 處理檔名合法化
        detection_item = {stream_title: url}
        download_flow = DownloadFlow(detection_item)
        logger.info(f"Running download flow for single URL, title: {stream_title}")
        if download_flow.run():
            # 下載完直接呼叫 upload_existing_videos
            result = upload_existing_videos(playlist_id)
            if result.success:
                send_discord(f"✅ 下載並上傳完成：{stream_title}\nTwitch：{url}\n{result.links()}")
            else:
                send_discord(f"❌ 上傳失敗：{stream_title}\nTwitch：{url}")
        else:
            logger.error(f"Download failed for {stream_title}. Skipping upload.")
            send_discord(f"❌ 下載失敗：{stream_title}\nTwitch：{url}")
    except Exception as e:
        logger.error(f"An error occurred in single_url_flow: {e}")
    clear_empty_data("logs")


_SETTLED_AFTER = 600  # 秒，影片這麼久沒變動才會自動補傳
_REMIND_AFTER_FAILURES = 5  # 自動重試到這個次數還失敗，就再通知一次

LOGIN_REQUIRED_MESSAGE = (
    "🔑 YouTube 登入已失效，影片會先保留在本機。\n"
    "請在 Mac 的 twitch-monitor 資料夾執行 `uv run python main.py --login` 重新登入，"
    "之後會自動補上傳"
)


@dataclass
class UploadResult:
    urls: list = field(default_factory=list)
    titles: list = field(default_factory=list)  # 與 urls 一一對應
    failed: list = field(default_factory=list)
    not_in_playlist: list = field(default_factory=list)
    login_required: bool = False

    @property
    def success(self):
        return bool(self.urls) and not self.failed and not self.login_required

    def links(self):
        text = format_yt_links(self.urls, self.titles)
        if self.not_in_playlist:
            text += "\n⚠️ 沒有加進播放清單，請手動加入：" + "、".join(self.not_in_playlist)
        return text


@dataclass
class _Video:
    path: str
    name: str  # 不含副檔名的檔名
    recording: str  # 屬於哪一次錄影（切段的影片會有多個檔案）
    title: str


# 已上傳但刪不掉的檔案。沒有記下來的話，每次重試都會再傳一支重複的
_uploaded_but_not_removed = set()


def _find_videos():
    """列出 videos/ 裡可以上傳的影片（包含切割片段），片段照順序排。"""
    videos = []
    for item in sorted(os.listdir(videos_root)):
        item_path = os.path.join(videos_root, item)
        if os.path.isfile(item_path) and item.endswith(".mp4"):
            recording = item[: -len(".mp4")]
            videos.append(
                _Video(item_path, recording, recording, _title_for(recording))
            )
        elif os.path.isdir(item_path) and item.endswith("_segments"):
            recording = item[: -len("_segments")]
            segments = sorted(f for f in os.listdir(item_path) if f.endswith(".mp4"))
            for number, segment in enumerate(segments, 1):
                videos.append(
                    _Video(
                        os.path.join(item_path, segment),
                        segment[: -len(".mp4")],
                        recording,
                        _title_for(recording, f" (part {number})"),
                    )
                )
    return [v for v in videos if v.path not in _uploaded_but_not_removed]


def _title_for(recording, suffix=""):
    """用錄影紀錄裡的原始直播標題當 YouTube 標題，沒有紀錄才用檔名。"""
    marker = _read_recording_marker(recording) or {}
    title = (marker.get("title") or "").strip()
    if not title:
        return youtube_title(recording, suffix)
    # 同標題重開台時檔名會有 _2 這種序號，標題也要分得出來
    sequence = re.fullmatch(
        re.escape(sanitize_filename(title)) + r"_(\d+)", recording
    )
    if sequence:
        suffix = f" ({sequence.group(1)}){suffix}"
    return youtube_title(title, suffix)


def _upload_videos(playlist_id, videos, interactive=False):
    """逐一上傳，成功的刪除本機檔案。呼叫前要先拿到 upload_lock。"""
    result = UploadResult()
    if not videos:
        logger.info("No videos found to upload.")
        return result
    try:
        upload_flow = UploadFlow(interactive)
        for video in videos:
            _upload_one(upload_flow, video, playlist_id, result)
    except LoginRequiredError as e:
        logger.error(f"YouTube login required: {e}")
        result.login_required = True
    except Exception as e:
        logger.error(f"Upload aborted: {e}")
        result.failed.append(str(e))

    for recording in sorted({v.recording for v in videos}):
        _finish_recording(recording)
    return result


def _upload_one(upload_flow, video, playlist_id, result):
    logger.info(f"Uploading video: {video.name} (title: {video.title})")
    audio = KeptAudio(video.path)
    try:
        video_id = upload_flow.upload(
            video.path, video.title, "", fallback_title=youtube_title(video.name)
        )
        if video_id:
            audio.save(video_id)
    finally:
        audio.discard()  # 沒傳成功就丟掉，下次重試會再抽一次
    if not video_id:
        logger.warning(f"Upload failed for {video.name}, file kept at: {video.path}")
        result.failed.append(video.title)
        return

    result.urls.append(f"https://www.youtube.com/watch?v={video_id}")
    result.titles.append(video.title)
    # 上傳成功就先刪檔，再處理播放清單。播放清單失敗時才不會留著檔案、下次又傳一支
    try:
        os.remove(video.path)
        logger.info(f"Successfully uploaded and removed: {video.path}")
    except OSError as e:
        logger.error(f"Uploaded but failed to remove {video.path}: {e}")
        _uploaded_but_not_removed.add(video.path)
        send_discord(f"⚠️ 已上傳但刪不掉本機檔案，請手動刪除：{video.path}")

    if playlist_id and not upload_flow.add_to_playlist(video_id, playlist_id):
        result.not_in_playlist.append(video.title)


def _finish_recording(recording):
    """這次錄影的檔案都上傳完了，就清掉空的切段目錄和錄影紀錄。"""
    segments_dir = os.path.join(videos_root, f"{recording}_segments")
    if os.path.isdir(segments_dir) and not os.listdir(segments_dir):
        try:
            os.rmdir(segments_dir)
            logger.info(f"Removed empty segments directory: {segments_dir}")
        except OSError as e:
            logger.error(f"Error removing segments directory {segments_dir}: {e}")
    if not _has_files(recording):
        _remove_recording_marker(recording)


def _has_files(recording):
    return any(
        os.path.exists(os.path.join(videos_root, f"{recording}{ext}"))
        for ext in (".ts", ".mp4", "_segments")
    )


def upload_existing_videos(playlist_id):
    """上傳 videos/ 裡所有影片。給手動執行用，登入失效時會開瀏覽器。"""
    with upload_lock() as retry_state:
        result = _upload_videos(playlist_id, _find_videos(), interactive=True)
        if result.success:
            retry_state.clear()
    clear_empty_data("logs")
    return result


def upload_existing_flow(playlist_id):
    """videos 目錄已有檔案時的獨立入口（例如上次上傳失敗留下的檔案）。"""
    result = upload_existing_videos(playlist_id)
    if result.success:
        if len(result.titles) == 1:
            headline = f"✅ 既有影片上傳完成：{result.titles[0]}"
        else:
            headline = f"✅ 既有影片上傳完成（{len(result.titles)} 部）"
        send_discord(f"{headline}\n{result.links()}")
    else:
        send_discord("❌ 既有影片上傳失敗，檔案保留於 videos 目錄")


def youtube_login_flow():
    """重新登入 YouTube。背景的 monitor 會自己讀到新的登入資料並補上傳。"""
    try:
        UploadFlow(interactive=True, force_login=True)
    except LoginRequiredError as e:
        logger.error(f"YouTube login failed: {e}")
        return
    logger.info("YouTube login saved.")


def _resolve_output_name(base_name, fallback_name):
    """
    避免和既有檔案同名（例如上次上傳失敗留下的檔案）而被覆蓋。

    背景轉檔上傳期間 .ts／.mp4 可能已經刪掉、只剩切段目錄，所以也要看
    recording marker 和 _segments，否則同標題重開台會寫進同一個切段目錄。
    """
    candidate = base_name or fallback_name
    suffix = 2
    while any(
        os.path.exists(os.path.join(videos_root, f"{candidate}{ext}"))
        for ext in (".ts", ".mp4", ".recording.json", "_segments")
    ):
        candidate = f"{base_name}_{suffix}"
        suffix += 1
    return candidate


def _marker_path(base_name):
    return os.path.join(videos_root, f"{base_name}.recording.json")


def _read_recording_marker(base_name):
    try:
        with open(_marker_path(base_name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.error(f"Failed to read recording marker for {base_name}: {e}")
        return None


def _write_recording_marker(base_name, channel_name, stream_title):
    """錄影開始時留下紀錄，影片上傳完才刪。

    服務在錄影中被重啟時錄影一定不完整，launchd 也只給 60 秒不夠轉檔上傳，
    所以不自動補救，改由下次啟動時提醒去 VOD 重抓。檔名經過合法化會跟
    直播標題不同，這裡保留原始標題，上傳時當作 YouTube 標題。
    """
    marker = {
        "channel": channel_name,
        "title": stream_title,
        "file": base_name,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save_recording_marker(base_name, marker)


def _mark_recording_finished(base_name):
    """錄影已完整結束、交給背景轉檔上傳時標記。

    之後若在轉檔上傳途中被重啟，影片本身是完整的，下次啟動會接著處理，
    而不是提醒「去 VOD 重抓」。
    """
    marker = _read_recording_marker(base_name)
    if marker is None:
        return
    marker["recorded_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_recording_marker(base_name, marker)


def _save_recording_marker(base_name, marker):
    try:
        with open(_marker_path(base_name), "w", encoding="utf-8") as f:
            json.dump(marker, f, ensure_ascii=False)
    except OSError as e:
        logger.error(f"Failed to write recording marker for {base_name}: {e}")


def _remove_recording_marker(base_name):
    """刪不掉只記錄錯誤、不往上拋，回傳是否已不存在。"""
    try:
        os.remove(_marker_path(base_name))
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.error(f"Failed to remove recording marker for {base_name}: {e}")
        return False
    return True


def _handle_interrupted_recordings(channel_name):
    """啟動時檢查上次被中斷的工作，回傳需要接著轉檔上傳的錄影。

    錄影中被中斷的只發警告，每筆一次。已經錄完、還沒轉檔的回傳給呼叫端；
    已經轉成 .mp4 的由 _retry_leftover_uploads 補傳。
    兩個頻道共用 videos/，所以只處理自己頻道的紀錄。
    """
    unprocessed = []
    if not os.path.isdir(videos_root):
        return unprocessed
    for name in sorted(os.listdir(videos_root)):
        if not name.endswith(".recording.json"):
            continue
        path = os.path.join(videos_root, name)
        try:
            with open(path, encoding="utf-8") as f:
                marker = json.load(f)
        except (OSError, ValueError) as e:
            logger.error(f"Unreadable recording marker {name}: {e}")
            continue
        if marker.get("channel") != channel_name:
            continue

        base_name = name[: -len(".recording.json")]
        title = marker.get("title") or "(無標題)"

        if marker.get("recorded_at"):
            # 錄影有錄完，是背景的轉檔／上傳還沒做完：檔案完整，不必去 VOD 重抓
            if os.path.exists(os.path.join(videos_root, f"{base_name}.ts")):
                logger.info(f"Resuming unfinished post-processing: {base_name}")
                unprocessed.append(base_name)
            elif not _has_files(base_name):
                _remove_recording_marker(base_name)
            continue

        # 先刪紀錄檔再警告。刪除失敗不能讓 process 結束，否則 launchd 會一直
        # 重啟、每次都發同一則警告，monitor 也永遠起不來。
        if not _remove_recording_marker(base_name):
            logger.error(f"{name} could not be removed; this warning will repeat on next start.")

        logger.warning(
            f"Previous recording was interrupted: {title} "
            f"(started {marker.get('started_at')}, file {marker.get('file')})"
        )
        send_discord(
            f"⚠️ {channel_name} 上次錄影被中斷，檔案不完整，請從 VOD 重新下載\n"
            f"標題：{title}\n"
            f"開始錄影：{marker.get('started_at')}\n"
            f"VOD 列表：https://www.twitch.tv/{channel_name}/videos?filter=archives\n"
            f"殘留檔案：{videos_root}{marker.get('file')}.*"
        )
    return unprocessed


def _retry_stream_title(monitor, channel_url, attempts=3, delay=3):
    """開台當下標題偶爾查不到，隔幾秒重問。

    streamlink 的 Twitch plugin 是用另一支 API 取 metadata，失敗時會靜默把
    title 留成 None（見 plugins/twitch.py 的 _get_metadata），串流本身照樣
    抓得到，所以不會有例外也不會有錯誤 log。一次偶發失敗就足以讓整支影片
    用時間戳當檔名和 YouTube 標題，所以這裡多問幾次。

    重試會延後開始錄影（最多 attempts * delay 秒），取不到就放棄回傳 ""。
    """
    for attempt in range(1, attempts + 1):
        if is_shutting_down():
            return ""
        time.sleep(delay)
        info = get_twitch_metadata(channel_url, session=monitor.session, logger=logger)
        title = (info.get("title") or "").strip() if info else ""
        if title:
            logger.info(f"Stream title resolved on retry {attempt}: {title}")
            return title
    logger.warning(f"Stream title still unavailable after {attempts} retries")
    return ""


def _post_process_recording(
    recorder, video_processor, channel_name, playlist_id, base_name
):
    """錄完的 .ts 轉成 mp4、必要時切段、上傳並通知。在背景執行緒裡跑。"""
    ts_path = os.path.join(videos_root, f"{base_name}.ts")
    output_path = os.path.join(videos_root, f"{base_name}.mp4")
    title = (_read_recording_marker(base_name) or {}).get("title") or base_name
    notify_login = False

    # 從轉檔就要拿鎖：.mp4 一出現，另一個頻道的 process 就可能把它撿去上傳
    with upload_lock() as retry_state:
        logger.info(f"Post-processing {base_name}: remuxing to MP4...")
        if not recorder.remux_video(ts_path, output_path):
            logger.error("Remuxing failed. Keeping TS file.")
            send_discord(f"❌ {channel_name} 錄製後轉檔失敗：{title}\n檔案保留於 {ts_path}")
            _remove_recording_marker(base_name)
            return
        os.remove(ts_path)
        logger.info("Remuxing successful and TS file removed.")
        # 超過 10 小時要先切段，否則單檔會超過 YouTube 的 12 小時上限而上傳失敗
        video_processor.check_and_split_if_long(output_path, base_name, videos_root)

        logger.info("Starting upload...")
        result = _upload_videos(
            playlist_id, [v for v in _find_videos() if v.recording == base_name]
        )
        if result.success:
            retry_state.login_notified = False
        else:
            notify_login = _record_failure(retry_state, result)

    if result.success:
        send_discord(f"✅ {channel_name} 直播錄製並上傳完成：{title}\n{result.links()}")
    else:
        send_discord(f"❌ {channel_name} 直播錄製完成但上傳失敗，之後會自動重試：{title}")
    if notify_login:
        send_discord(LOGIN_REQUIRED_MESSAGE)


def _record_failure(retry_state, result):
    """記下這次失敗、安排下次重試，回傳是否要通知重新登入。"""
    if result.login_required:
        return retry_state.record_login_required()
    retry_state.record_failure()
    return False


def _retry_leftover_uploads(video_processor, playlist_id):
    """補傳上次沒傳成功、還留在 videos/ 的影片。背景執行緒閒著時會定期呼叫。"""
    if not os.path.isdir(videos_root) or not _find_settled_videos():
        return
    with upload_lock(blocking=False) as retry_state:
        if retry_state is None or not retry_state.due():
            return
        # 切到一半被中斷的長影片會留下完整的 .mp4，要重切
        for video in _find_settled_videos():
            if video.name == video.recording:
                video_processor.check_and_split_if_long(
                    video.path, video.recording, videos_root
                )
        # 重新列一次：等鎖的時候另一個 process 可能已經傳完，切段後路徑也會變
        videos = _find_settled_videos()
        if not videos:
            return

        logger.info(f"Retrying {len(videos)} leftover video(s)")
        result = _upload_videos(playlist_id, videos)
        notify_login = False
        if result.success:
            retry_state.clear()
        else:
            notify_login = _record_failure(retry_state, result)
        keeps_failing = (
            bool(result.failed) and retry_state.failures == _REMIND_AFTER_FAILURES
        )

    if result.urls:
        send_discord(f"✅ 補上傳完成：{'、'.join(result.titles)}\n{result.links()}")
    if notify_login:
        send_discord(LOGIN_REQUIRED_MESSAGE)
    if keeps_failing:
        send_discord(
            f"⚠️ 重試多次仍上傳失敗：{'、'.join(result.failed)}\n"
            f"檔案保留於 {videos_root}，之後每 6 小時再試一次"
        )


def _find_settled_videos():
    """只列一段時間沒變動的影片，避免把正在複製進 videos/ 的檔案傳出去。"""
    now = time.time()
    videos = []
    for video in _find_videos():
        try:
            if now - os.path.getmtime(video.path) >= _SETTLED_AFTER:
                videos.append(video)
        except FileNotFoundError:
            pass  # 另一個 process 剛傳完刪掉
    return videos


class _PostProcessWorker:
    """用單一背景執行緒依序處理錄完的影片。

    只開一條執行緒是刻意的：補傳會處理整個 videos/，
    兩份轉檔上傳同時跑會互相搶檔案。新的錄影只會寫 .ts，不會被上傳撿走。
    沒有工作時會定期呼叫 idle_task，用來補傳之前失敗的影片。

    執行緒是 daemon：launchd 停服務時只給 60 秒，長時間的上傳不可能等完，
    被中斷的工作會在下次啟動時依 recording marker 接著做。
    """

    _SHUTDOWN_WAIT = 20  # 秒，讓剛好快結束的工作有機會收尾
    _IDLE_INTERVAL = 60  # 秒

    def __init__(self, idle_task=None):
        self._idle_task = idle_task
        self._jobs = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, name="post-process", daemon=True
        )
        self._thread.start()

    def submit(self, func, *args):
        self._jobs.put((func, args))

    def pending(self):
        """尚未完成的工作數（包含正在跑的那一個）。"""
        return self._jobs.unfinished_tasks

    def shutdown(self):
        if not self.pending():
            return
        logger.warning(
            f"{self.pending()} post-processing job(s) still running, "
            f"waiting up to {self._SHUTDOWN_WAIT}s..."
        )
        deadline = time.monotonic() + self._SHUTDOWN_WAIT
        while self.pending() and time.monotonic() < deadline:
            time.sleep(1)
        if self.pending():
            logger.warning(
                "Exiting with unfinished post-processing; it will resume on next start."
            )

    def _run(self):
        while True:
            try:
                func, args = self._jobs.get(timeout=self._IDLE_INTERVAL)
            except queue.Empty:
                self._run_idle_task()
                continue
            try:
                func(*args)
            except Exception as e:
                # 一支影片出錯不能讓整條背景執行緒掛掉，後面的錄影還要處理。
                # marker 會留著，下次啟動時也會再提醒一次。
                logger.error(f"Post-processing failed: {e}")
                send_discord(f"❌ 錄影後的轉檔或上傳發生錯誤：{e}")
            finally:
                self._jobs.task_done()

    def _run_idle_task(self):
        if self._idle_task is None:
            return
        try:
            self._idle_task()
        except Exception as e:
            logger.error(f"Idle task failed: {e}")


def live_monitor_flow(channel_name, playlist_id, check_interval=30):
    monitor = StreamMonitor()
    recorder = StreamRecorder()
    video_processor = VideoProcessor()
    post_processor = _PostProcessWorker(
        idle_task=lambda: _retry_leftover_uploads(video_processor, playlist_id)
    )
    channel_url = f"https://www.twitch.tv/{channel_name}"

    logger.info(f"Starting live monitor for channel: {channel_name}")
    for base_name in _handle_interrupted_recordings(channel_name):
        post_processor.submit(
            _post_process_recording,
            recorder, video_processor, channel_name, playlist_id, base_name,
        )
    
    while True:
        try:
            # Check if channel is live
            stream_info = monitor.check_live_status(channel_url)
            
            if stream_info:
                stream_title = (stream_info.get("title") or "").strip()
                if not stream_title:
                    logger.warning(f"{channel_name} is LIVE but the title came back empty; retrying...")
                    stream_title = _retry_stream_title(monitor, channel_url)
                logger.info(f"{channel_name} is LIVE! Title: {stream_title or '(無標題)'}")

                # 以直播標題當檔名（同時也會成為 YouTube 影片標題），沒有標題才退回時間戳
                fallback_name = f"{channel_name}_{int(time.time())}"
                base_name = _resolve_output_name(
                    sanitize_filename(stream_title, fallback=fallback_name), fallback_name
                )
                logger.info(f"Using filename: {base_name}")

                if stream_title:
                    send_discord(f"🔴 {channel_name} 開始直播，準備錄製...\n標題：{stream_title}")
                else:
                    # 取不到標題不影響錄影，但上傳後的 YouTube 標題會是時間戳，要手動改
                    send_discord(
                        f"🔴 {channel_name} 開始直播，準備錄製...\n"
                        f"⚠️ 取不到直播標題，改用 `{base_name}` 當檔名與 YouTube 標題，上傳後請手動改名"
                    )
                ts_path = os.path.join(videos_root, f"{base_name}.ts")

                _write_recording_marker(base_name, channel_name, stream_title)

                # Start recording to .ts (resilient to interruption)
                success = recorder.start_recording(channel_url, ts_path)

                # 錄影中收到終止訊號：直播沒錄完，也沒時間轉檔上傳。
                # 保留 .ts 和紀錄檔直接離開，下次啟動時會發警告。
                if is_shutting_down():
                    logger.warning(
                        f"Shutdown during recording, keeping {ts_path} unprocessed."
                    )
                    break

                if os.path.exists(ts_path) and os.path.getsize(ts_path) > 0:
                    if not success:
                        # 錄到一半出錯（例如斷網），前面錄好的還是要上傳
                        send_discord(
                            f"⚠️ {channel_name} 錄影中途出錯，已錄到的部分會照常上傳，"
                            f"缺少的片段請查 VOD：{stream_title or base_name}"
                        )
                    # 轉檔、切割、上傳交給背景，主迴圈馬上回去偵測，
                    # 主播斷線後重開台才不會在上傳期間漏錄
                    _mark_recording_finished(base_name)
                    post_processor.submit(
                        _post_process_recording,
                        recorder, video_processor, channel_name, playlist_id, base_name,
                    )
                    logger.info(
                        f"Recording finished, queued for post-processing "
                        f"({post_processor.pending()} pending). Resuming live checks."
                    )
                else:
                    logger.warning("Recording finished but no file created or failed.")
                    send_discord(f"❌ {channel_name} 錄製失敗，無法產生檔案")
                    # 已經走到有通知的結局，不需要下次啟動再警告
                    _remove_recording_marker(base_name)
            else:
                # logger.info(f"{channel_name} is offline. Checking again in {check_interval}s...")
                pass

            # 錄影結束或離線等待時，才回應先前收到的終止訊號
            if is_shutting_down():
                logger.info("Shutdown requested, exiting monitor loop.")
                break

            time.sleep(check_interval)

        except KeyboardInterrupt:
            logger.info("Monitor stopped by user.")
            break
        except Exception as e:
            logger.error(f"Error in live_monitor_flow: {e}")
            time.sleep(check_interval)

    post_processor.shutdown()
