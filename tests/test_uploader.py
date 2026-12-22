"""用本機的假 YouTube 伺服器測試上傳，會真的切斷連線。"""
import json
import os
import pickle
import socket
import ssl
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import googleapiclient.discovery_cache
import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build_from_document

from uploader import LoginRequiredError, UploadFlow, YouTubeUploader
from uploader import retry, uploader as uploader_module

CHUNK = 256 * 1024


class FakeYouTube(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.received = b""
        self.titles = []
        self.sessions = 0
        self.chunks = 0
        self.playlist_requests = 0
        # 每次收到影片資料時依序套用："drop" 收一半就斷線、數字是回傳的 HTTP 狀態
        self.chunk_faults = []
        self.drop_final_response = False
        self.reject_titles = set()
        self.playlist_status = 200
        self.completed = 0


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _reply(self, status, body=None, headers=None):
        data = json.dumps(body or {}).encode()
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _drop(self):
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)

    def do_POST(self):
        fake = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "playlistItems" in self.path:
            fake.playlist_requests += 1
            self._reply(fake.playlist_status)
            return
        title = body["snippet"]["title"]
        fake.titles.append(title)
        if title in fake.reject_titles:
            self._reply(400, {"error": {"errors": [{"reason": "invalidTitle"}]}})
            return
        fake.sessions += 1
        fake.received = b""
        self._reply(200, headers={"Location": f"http://{self.headers['Host']}/session"})

    def do_PUT(self):
        fake = self.server
        length = int(self.headers["Content-Length"])
        content_range = self.headers["Content-Range"]
        total = int(content_range.rsplit("/", 1)[1])
        if length:
            start = int(content_range.split()[1].split("-")[0])
            # 已經收過的部分會略過，跟 Google 的行為一樣
            skip = len(fake.received) - start
            assert skip >= 0, "跳過了還沒傳的內容"
            fault = fake.chunk_faults.pop(0) if fake.chunk_faults else None
            if fault == "drop":
                fake.received += self.rfile.read(length // 2)[skip:]
                self._drop()
                return
            data = self.rfile.read(length)
            if fault:
                self._reply(fault)
                return
            fake.received += data[skip:]
            fake.chunks += 1
        if len(fake.received) == total:
            if fake.drop_final_response:
                fake.drop_final_response = False
                self._drop()
                return
            fake.completed += 1
            self._reply(200, {"id": "video123"})
        else:
            headers = {}
            if fake.received:
                headers["Range"] = f"bytes=0-{len(fake.received) - 1}"
            self._reply(308, headers=headers)


class FakeCredentials:
    """可以 pickle 的假登入資料。"""

    def __init__(self, expired=False, refresh_token="r", errors=()):
        self.expired = expired
        self.refresh_token = refresh_token
        self.errors = list(errors)

    def refresh(self, request):
        if self.errors:
            raise self.errors.pop(0)
        self.expired = False


class UploaderTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = directory.name
        self.credentials_file = os.path.join(self.dir, "credentials.pkl")
        self.sleeps = []
        self.patch(retry.time, "sleep", self.fake_sleep)

    def fake_sleep(self, seconds):
        self.sleeps.append(seconds)
        assert len(self.sleeps) < 50, "一直重試沒有停下來"

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def save(self, credentials):
        with open(self.credentials_file, "wb") as f:
            pickle.dump(credentials, f)

    def make_uploader(self, **kwargs):
        return YouTubeUploader("secret.json", [], self.credentials_file, **kwargs)


class UploadTest(UploaderTestCase):
    def setUp(self):
        super().setUp()
        self.server = FakeYouTube()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        path = os.path.join(
            os.path.dirname(googleapiclient.discovery_cache.__file__),
            "documents", "youtube.v3.json",
        )
        with open(path, encoding="utf-8") as f:
            document = json.load(f)
        root = f"http://127.0.0.1:{self.server.server_port}/"
        document.update(rootUrl=root, baseUrl=root)
        document.pop("mtlsRootUrl", None)
        service = build_from_document(document, credentials=Credentials(token="t"))

        self.addCleanup(service.close)
        self.patch(uploader_module, "build", lambda *a, **k: service)
        self.patch(uploader_module, "_CHUNK_SIZE", CHUNK)
        self.save(FakeCredentials())
        self.uploader = self.make_uploader()

        self.content = os.urandom(CHUNK * 3 + 1000)
        self.video = os.path.join(self.dir, "video.mp4")
        with open(self.video, "wb") as f:
            f.write(self.content)

    def upload(self, title="標題", **kwargs):
        return self.uploader.upload_video(self.video, title, "", "22", [], **kwargs)

    def assert_uploaded_once(self):
        self.assertEqual(self.server.received, self.content)
        self.assertEqual(self.server.sessions, 1)
        self.assertEqual(self.server.completed, 1)
        # 4 段資料，斷線後最多重送斷掉的那一段，不是從頭來過
        self.assertLessEqual(self.server.chunks, 5)

    def test_plain_upload(self):
        self.assertEqual(self.upload(), "video123")
        self.assert_uploaded_once()

    def test_resumes_after_connection_drops(self):
        self.server.chunk_faults = [None, "drop", "drop"]
        self.assertEqual(self.upload(), "video123")
        self.assert_uploaded_once()

    def test_resumes_after_server_errors(self):
        self.server.chunk_faults = [503, None, 500]
        self.assertEqual(self.upload(), "video123")
        self.assert_uploaded_once()

    def test_lost_final_response_does_not_upload_twice(self):
        self.server.drop_final_response = True
        self.assertEqual(self.upload(), "video123")
        self.assert_uploaded_once()

    def test_gives_up_without_progress(self):
        self.server.chunk_faults = [503] * 1000
        clock = iter(range(0, 10**9, 600))
        self.patch(retry.time, "monotonic", lambda: next(clock))
        with mock.patch.object(
            uploader_module, "Backoff", lambda what: retry.Backoff(what, 3600)
        ):
            with self.assertRaises(Exception):
                self.upload()
        self.assertLess(len(self.sleeps), 10)

    def test_falls_back_when_title_is_rejected(self):
        self.server.reject_titles = {"怪標題"}
        self.assertEqual(self.upload("怪標題", fallback_title="檔名"), "video123")
        self.assertEqual(self.server.titles, ["怪標題", "檔名"])
        self.assert_uploaded_once()

    def test_permanent_error_is_not_retried(self):
        self.server.chunk_faults = [403]
        with self.assertRaises(uploader_module.HttpError):
            self.upload()
        self.assertEqual(self.sleeps, [])

    def test_playlist_failure_is_reported_not_raised(self):
        self.server.playlist_status = 404
        flow = UploadFlow.__new__(UploadFlow)
        flow.uploader = self.uploader
        self.assertFalse(flow.add_to_playlist("video123", "PL1"))
        self.server.playlist_status = 200
        self.assertTrue(flow.add_to_playlist("video123", "PL1"))


class AuthenticateTest(UploaderTestCase):
    def setUp(self):
        super().setUp()
        self.patch(uploader_module, "build", lambda *a, **k: object())
        self.login = self.patch(YouTubeUploader, "login", mock.Mock())

    def test_network_outage_waits_instead_of_logging_in(self):
        self.save(
            FakeCredentials(expired=True, errors=[TransportError("offline")] * 3)
        )
        uploader = self.make_uploader(interactive=True)
        self.assertFalse(uploader.credentials.expired)
        self.assertEqual(self.sleeps, [5, 10, 20])
        self.login.assert_not_called()

    def test_revoked_login_raises_in_background(self):
        self.save(FakeCredentials(expired=True, errors=[RefreshError("invalid_grant")]))
        with self.assertRaises(LoginRequiredError):
            self.make_uploader()
        self.login.assert_not_called()
        self.assertEqual(self.sleeps, [])

    def test_revoked_login_opens_browser_when_interactive(self):
        self.save(FakeCredentials(expired=True, errors=[RefreshError("invalid_grant")]))
        self.make_uploader(interactive=True)
        self.login.assert_called_once()

    def test_missing_credentials_need_login(self):
        with self.assertRaises(LoginRequiredError):
            self.make_uploader()
        self.assertFalse(os.path.exists(self.credentials_file))

    def test_refreshed_credentials_are_saved_privately(self):
        self.save(FakeCredentials(expired=True))
        self.make_uploader()
        with open(self.credentials_file, "rb") as f:
            self.assertFalse(pickle.load(f).expired)
        self.assertEqual(os.stat(self.credentials_file).st_mode & 0o777, 0o600)
        self.assertEqual(os.listdir(self.dir), ["credentials.pkl"])


class IsTransientTest(unittest.TestCase):
    def test_network_errors(self):
        for error in (
            ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
            ConnectionResetError(),
            TimeoutError(),
            socket.gaierror(8, "nodename nor servname provided"),
            httplib2.ServerNotFoundError(),
            RefreshError("server_error", retryable=True),
        ):
            self.assertTrue(retry.is_transient(error), error)

    def test_local_errors(self):
        for error in (
            FileNotFoundError(2, "gone"),
            OSError(5, "Input/output error"),
            RefreshError("invalid_grant"),
            ValueError(),
        ):
            self.assertFalse(retry.is_transient(error), error)
