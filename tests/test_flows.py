import os
import tempfile
import time
import unittest
from unittest import mock

import flows
from uploader import LoginRequiredError
from uploader.upload_lock import upload_lock

TITLE = "I'm sick :( | valo -> aion"
BASE = "I'm sick _( _ valo -_ aion"
YOUTUBE_TITLE = "I'm sick :( | valo -＞ aion"


class FakeUploadFlow:
    """取代真正的 YouTube 上傳，記下傳了什麼。"""

    uploaded = []
    fail = set()
    playlist_ok = True
    login_required = False

    def __init__(self, interactive=False):
        if FakeUploadFlow.login_required:
            raise LoginRequiredError("expired")

    def upload(self, path, title, description, fallback_title=None):
        assert os.path.exists(path)
        if title in FakeUploadFlow.fail:
            return None
        FakeUploadFlow.uploaded.append(title)
        return f"id{len(FakeUploadFlow.uploaded)}"

    def add_to_playlist(self, video_id, playlist_id):
        return FakeUploadFlow.playlist_ok


class FakeRecorder:
    def __init__(self, remux_ok=True):
        self.remux_ok = remux_ok

    def remux_video(self, ts_path, output_path):
        if self.remux_ok:
            with open(output_path, "w") as f:
                f.write("mp4")
        return self.remux_ok


class FlowsTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        os.makedirs(flows.videos_root)
        os.makedirs("logs")

        FakeUploadFlow.uploaded = []
        FakeUploadFlow.fail = set()
        FakeUploadFlow.playlist_ok = True
        FakeUploadFlow.login_required = False
        self.messages = []
        self.processor = mock.Mock()
        for name, value in (
            ("UploadFlow", FakeUploadFlow),
            ("send_discord", self.messages.append),
            ("_uploaded_but_not_removed", set()),
        ):
            patcher = mock.patch.object(flows, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_file(self, name, age=0):
        path = os.path.join(flows.videos_root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("x")
        os.utime(path, (time.time() - age,) * 2)
        return path

    def add_recording(self, base=BASE, title=TITLE, channel="shxtou", finished=True):
        flows._write_recording_marker(base, channel, title)
        if finished:
            flows._mark_recording_finished(base)

    def files(self):
        return sorted(os.listdir(flows.videos_root))

    def post_process(self, base=BASE, recorder=None):
        flows._post_process_recording(
            recorder or FakeRecorder(), self.processor, "shxtou", "PL", base
        )

    def retry(self):
        flows._retry_leftover_uploads(self.processor, "PL")

    def make_retry_due(self):
        with upload_lock() as state:
            state.next_retry = 0


class PostProcessTest(FlowsTestCase):
    def test_uploads_with_original_title_and_cleans_up(self):
        self.add_recording()
        self.add_file(f"{BASE}.ts")
        self.post_process()
        self.assertEqual(FakeUploadFlow.uploaded, [YOUTUBE_TITLE])
        self.assertEqual(self.files(), [])
        self.assertIn("✅", self.messages[0])

    def test_restarted_stream_gets_distinct_title(self):
        self.add_recording(base=f"{BASE}_2")
        self.add_file(f"{BASE}_2.ts")
        self.post_process(f"{BASE}_2")
        self.assertEqual(FakeUploadFlow.uploaded, [f"{YOUTUBE_TITLE} (2)"])

    def test_segments_are_numbered(self):
        self.add_recording()
        self.add_file(f"{BASE}_segments/{BASE}_part000.mp4")
        self.add_file(f"{BASE}_segments/{BASE}_part001.mp4")
        flows.upload_existing_videos("PL")
        self.assertEqual(
            FakeUploadFlow.uploaded,
            [f"{YOUTUBE_TITLE} (part 1)", f"{YOUTUBE_TITLE} (part 2)"],
        )
        self.assertEqual(self.files(), [])

    def test_missing_title_uses_filename(self):
        self.add_recording(base="shxtou_123", title="")
        self.add_file("shxtou_123.ts")
        self.post_process("shxtou_123")
        self.assertEqual(FakeUploadFlow.uploaded, ["shxtou_123"])

    def test_only_uploads_its_own_recording(self):
        self.add_file("other.mp4")
        self.add_recording()
        self.add_file(f"{BASE}.ts")
        self.post_process()
        self.assertEqual(FakeUploadFlow.uploaded, [YOUTUBE_TITLE])
        self.assertEqual(self.files(), ["other.mp4"])

    def test_playlist_failure_does_not_cause_second_upload(self):
        FakeUploadFlow.playlist_ok = False
        self.add_recording()
        self.add_file(f"{BASE}.ts")
        self.post_process()
        self.retry()
        self.assertEqual(len(FakeUploadFlow.uploaded), 1)
        self.assertEqual(self.files(), [])
        self.assertIn("沒有加進播放清單", self.messages[0])

    def test_remux_failure_keeps_ts(self):
        self.add_recording()
        self.add_file(f"{BASE}.ts")
        self.post_process(recorder=FakeRecorder(remux_ok=False))
        self.assertEqual(self.files(), [f"{BASE}.ts"])
        self.assertIn("轉檔失敗", self.messages[0])


class RetryTest(FlowsTestCase):
    def fail_first_upload(self):
        FakeUploadFlow.fail = {YOUTUBE_TITLE}
        self.add_recording()
        self.add_file(f"{BASE}.ts")
        self.post_process()
        path = os.path.join(flows.videos_root, f"{BASE}.mp4")
        os.utime(path, (time.time() - 3600,) * 2)

    def test_failed_upload_is_retried_with_original_title(self):
        self.fail_first_upload()
        self.assertIn("之後會自動重試", self.messages[-1])
        FakeUploadFlow.fail = set()

        self.retry()  # 還沒到重試時間
        self.assertEqual(FakeUploadFlow.uploaded, [])

        self.make_retry_due()
        self.retry()
        self.assertEqual(FakeUploadFlow.uploaded, [YOUTUBE_TITLE])
        self.assertEqual(self.files(), [])
        self.assertIn("補上傳完成", self.messages[-1])

    def test_reminds_once_when_it_keeps_failing(self):
        self.fail_first_upload()
        for _ in range(8):
            self.make_retry_due()
            self.retry()
        reminders = [m for m in self.messages if "重試多次仍上傳失敗" in m]
        self.assertEqual(len(reminders), 1)

    def test_expired_login_is_reported_once_then_recovers(self):
        FakeUploadFlow.login_required = True
        self.add_file("a.mp4", age=3600)
        for _ in range(3):
            self.make_retry_due()
            self.retry()
        self.assertEqual(self.messages, [flows.LOGIN_REQUIRED_MESSAGE])

        FakeUploadFlow.login_required = False
        self.make_retry_due()
        self.retry()
        self.assertEqual(FakeUploadFlow.uploaded, ["a"])

    def test_file_still_being_copied_is_left_alone(self):
        self.add_file("copying.mp4", age=5)
        self.retry()
        self.assertEqual(FakeUploadFlow.uploaded, [])

    def test_skips_while_other_process_is_uploading(self):
        self.add_file("a.mp4", age=3600)
        with upload_lock():
            self.retry()
        self.assertEqual(FakeUploadFlow.uploaded, [])

    def test_undeletable_file_is_not_uploaded_again(self):
        self.add_file("a.mp4", age=3600)
        with mock.patch.object(flows.os, "remove", side_effect=PermissionError):
            self.retry()
            self.make_retry_due()
            self.retry()
        self.assertEqual(FakeUploadFlow.uploaded, ["a"])


class InterruptedRecordingTest(FlowsTestCase):
    def test_finished_recording_resumes(self):
        self.add_recording()
        self.add_file(f"{BASE}.ts")
        self.assertEqual(flows._handle_interrupted_recordings("shxtou"), [BASE])
        self.assertEqual(self.messages, [])

    def test_unfinished_recording_warns_once(self):
        self.add_recording(finished=False)
        self.add_file(f"{BASE}.ts")
        self.assertEqual(flows._handle_interrupted_recordings("shxtou"), [])
        self.assertEqual(flows._handle_interrupted_recordings("shxtou"), [])
        self.assertEqual(len(self.messages), 1)
        self.assertIn("上次錄影被中斷", self.messages[0])

    def test_other_channel_is_ignored(self):
        self.add_recording()
        self.add_file(f"{BASE}.ts")
        self.assertEqual(flows._handle_interrupted_recordings("dexterityboost"), [])
        self.assertIn(f"{BASE}.recording.json", self.files())

    def test_stale_marker_without_files_is_removed(self):
        self.add_recording()
        flows._handle_interrupted_recordings("shxtou")
        self.assertEqual(self.files(), [])


class LiveMonitorTest(FlowsTestCase):
    def run_monitor(self, recorded, success):
        """跑一輪 live_monitor_flow：開台、錄影結束，然後停止。"""
        jobs = []
        worker = mock.Mock()
        worker.submit.side_effect = lambda func, *args: jobs.append(args)
        worker.pending.return_value = 1

        def record(url, ts_path):
            if recorded is not None:
                with open(ts_path, "w") as f:
                    f.write(recorded)
            return success

        with (
            mock.patch.object(flows, "StreamMonitor") as monitor,
            mock.patch.object(flows, "StreamRecorder") as recorder,
            mock.patch.object(flows, "VideoProcessor"),
            mock.patch.object(flows, "_PostProcessWorker", return_value=worker),
            mock.patch.object(flows.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            monitor.return_value.check_live_status.return_value = {"title": TITLE}
            recorder.return_value.start_recording.side_effect = record
            flows.live_monitor_flow("shxtou", "PL")
        return [args[-1] for args in jobs]

    def test_normal_recording(self):
        self.assertEqual(self.run_monitor("video", True), [BASE])
        self.assertEqual(len(self.messages), 1)

    def test_partial_recording_is_still_processed(self):
        self.assertEqual(self.run_monitor("video", False), [BASE])
        self.assertIn("錄影中途出錯", self.messages[-1])
        self.assertIn("recorded_at", flows._read_recording_marker(BASE))

    def test_recording_without_data_is_reported(self):
        self.assertEqual(self.run_monitor(None, False), [])
        self.assertIn("無法產生檔案", self.messages[-1])
        self.assertEqual(self.files(), [])


class PostProcessWorkerTest(unittest.TestCase):
    def test_idle_task_runs_and_errors_do_not_stop_worker(self):
        calls = []

        def idle():
            calls.append("idle")
            raise RuntimeError("boom")

        with (
            mock.patch.object(flows._PostProcessWorker, "_IDLE_INTERVAL", 0.01),
            self.assertLogs("flows", "ERROR"),
        ):
            worker = flows._PostProcessWorker(idle_task=idle)
            deadline = time.monotonic() + 5
            while len(calls) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            worker.submit(calls.append, "job")
            while worker.pending() and time.monotonic() < deadline:
                time.sleep(0.01)
            worker._idle_task = None
        self.assertGreaterEqual(calls.count("idle"), 2)
        self.assertIn("job", calls)
