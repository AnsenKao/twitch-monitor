import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import flows
from tests.test_flows import FakeUploadFlow, FlowsTestCase
from utils.keep_audio import KeptAudio


@unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg")
class KeepAudioTest(FlowsTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.audio = os.path.join(directory.name, "recordings")
        env = mock.patch.dict(os.environ, KEEP_AUDIO_DIR=self.audio)
        env.start()
        self.addCleanup(env.stop)
        self.video = os.path.join(flows.videos_root, "live.mp4")
        subprocess.run(
            ["ffmpeg", "-v", "error",
             "-f", "lavfi", "-i", "testsrc=duration=2:size=160x90:rate=10",
             "-f", "lavfi", "-i", "sine=duration=2",
             "-c:v", "libx264", "-c:a", "aac", self.video],
            check=True,
        )

    def upload(self):
        result = flows.UploadResult()
        flows._upload_one(FakeUploadFlow(), flows._find_videos()[0], None, result)
        return result

    def test_audio_is_named_after_the_uploaded_video(self):
        self.assertEqual(len(self.upload().urls), 1)
        self.assertEqual(os.listdir(self.audio), ["id1.m4a"])
        self.assertFalse(os.path.exists(self.video))
        streams = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", os.path.join(self.audio, "id1.m4a")],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(streams, ["audio"])

    def test_failed_upload_leaves_no_audio_but_keeps_the_video(self):
        FakeUploadFlow.fail = {"live"}
        self.assertEqual(self.upload().failed, ["live"])
        self.assertEqual(os.listdir(self.audio), [])
        self.assertTrue(os.path.exists(self.video))

    def test_upload_continues_when_audio_cannot_be_extracted(self):
        with open(self.video, "w") as f:
            f.write("broken")
        self.assertEqual(len(self.upload().urls), 1)
        self.assertEqual(os.listdir(self.audio), [])

    def test_upload_continues_when_the_folder_is_not_writable(self):
        with open(self.audio, "w") as f:
            f.write("not a folder")
        self.assertEqual(len(self.upload().urls), 1)

    def test_does_nothing_without_the_setting(self):
        del os.environ["KEEP_AUDIO_DIR"]
        with mock.patch("utils.keep_audio.subprocess.run") as run:
            KeptAudio(self.video).save("id1")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
