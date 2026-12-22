import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from downloader.recorder import StreamRecorder
from utils.video_processor import VideoProcessor


@unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg")
class SplitTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.ts = os.path.join(self.root, "live.ts")
        self.mp4 = os.path.join(self.root, "live.mp4")
        subprocess.run(
            ["ffmpeg", "-v", "error",
             "-f", "lavfi", "-i", "testsrc=duration=6:size=160x90:rate=10",
             "-f", "lavfi", "-i", "sine=duration=6",
             "-c:v", "libx264", "-g", "10", "-c:a", "aac", self.ts],
            check=True,
        )
        self.assertTrue(StreamRecorder().remux_video(self.ts, self.mp4))
        self.processor = VideoProcessor()

    def split(self):
        return self.processor.check_and_split_if_long(
            self.mp4, "live", self.root,
            threshold_hours=4 / 3600, segment_duration_hours=3 / 3600,
        )

    def test_long_video_is_split_and_original_removed(self):
        self.assertTrue(self.split())
        self.assertEqual(sorted(os.listdir(self.root)), ["live.ts", "live_segments"])
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.root, "live_segments"))),
            ["live_part000.mp4", "live_part001.mp4"],
        )

    def test_failed_split_keeps_original_and_no_partial_segments(self):
        def half_done(input_path, output_dir, segment_duration_hours):
            os.makedirs(output_dir)
            open(os.path.join(output_dir, "live_part000.mp4"), "w").close()
            return []

        with mock.patch.object(self.processor, "split_video_by_time", half_done):
            self.assertFalse(self.split())
        self.assertEqual(sorted(os.listdir(self.root)), ["live.mp4", "live.ts"])

    def test_leftover_from_interrupted_split_is_discarded(self):
        stale = os.path.join(self.root, "live_segments.part")
        os.makedirs(stale)
        open(os.path.join(stale, "live_part007.mp4"), "w").close()
        self.assertTrue(self.split())
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.root, "live_segments"))),
            ["live_part000.mp4", "live_part001.mp4"],
        )
