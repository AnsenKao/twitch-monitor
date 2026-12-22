import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from uploader import upload_lock as module
from uploader.upload_lock import RetryState, upload_lock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOLD_LOCK = """
import sys
from uploader import upload_lock as m
m.LOCK_PATH = sys.argv[1]
with m.upload_lock():
    print("locked", flush=True)
    sys.stdin.read()
"""


class UploadLockTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "lock")
        patcher = mock.patch.object(module, "LOCK_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_other_process_is_excluded_and_crash_releases_lock(self):
        other = subprocess.Popen(
            [sys.executable, "-c", HOLD_LOCK, self.path],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(other.stdout.readline().strip(), "locked")
            with upload_lock(blocking=False) as state:
                self.assertIsNone(state)
        finally:
            other.kill()
            other.communicate()
        with upload_lock(blocking=False) as state:
            self.assertIsNotNone(state)

    def test_retry_state_survives_between_uses(self):
        with upload_lock() as state:
            state.record_failure()
        with upload_lock() as state:
            self.assertEqual(state.failures, 1)
            self.assertFalse(state.due())

    def test_corrupt_state_starts_over(self):
        for content in ("{broken", "[1]"):
            with open(self.path, "w") as f:
                f.write(content)
            with upload_lock() as state:
                self.assertTrue(state.due())


class RetryStateTest(unittest.TestCase):
    def test_delay_doubles_up_to_six_hours(self):
        state = RetryState({})
        delays = []
        with mock.patch.object(module.time, "time", return_value=0):
            for _ in range(6):
                state.record_failure()
                delays.append(state.next_retry / 3600)
        self.assertEqual(delays, [0.5, 1, 2, 4, 6, 6])

    def test_login_is_reported_once(self):
        state = RetryState({})
        self.assertTrue(state.record_login_required())
        self.assertFalse(state.record_login_required())
        self.assertEqual(state.failures, 0)
