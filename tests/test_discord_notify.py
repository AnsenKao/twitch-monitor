import os
import time
import unittest
from unittest import mock

import requests

from utils import discord_notify

WEBHOOK = "https://discord.test/api/webhooks/123/very-secret-token"


def response(status):
    resp = requests.Response()
    resp.status_code = status
    resp._content = b"body"
    return resp


class DiscordNotifyTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.dict(os.environ, {"DISCORD_WEBHOOK": WEBHOOK}),
            mock.patch.object(discord_notify, "_FIRST_RETRY_DELAY", 0.01),
            mock.patch.object(discord_notify, "_MAX_RETRY_DELAY", 0.01),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.notifier = discord_notify._Notifier()

    def post_with(self, outcomes):
        patcher = mock.patch.object(
            discord_notify.requests, "post", side_effect=outcomes
        )
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_resends_after_outage_in_order_without_leaking_webhook(self):
        offline = requests.ConnectionError(f"Max retries exceeded with url: {WEBHOOK}")
        post = self.post_with([offline, offline, response(204), response(204)])
        with self.assertLogs("utils.discord_notify", "INFO") as logs:
            self.notifier.send("第一則")
            self.notifier.send("第二則")
            self.assertTrue(self.notifier.wait(5))
        sent = [c.kwargs["json"]["content"] for c in post.call_args_list]
        self.assertEqual(sent, ["第一則", "第一則", "第一則", "第二則"])
        self.assertNotIn("very-secret-token", "\n".join(logs.output))

    def test_late_message_says_when_it_was_written(self):
        post = self.post_with([response(204)])
        self.notifier._deliver("上傳失敗", time.time() - 3600)
        self.assertIn("延遲送達", post.call_args.kwargs["json"]["content"])

    def test_invalid_webhook_is_not_retried(self):
        post = self.post_with([response(404)])
        with self.assertLogs("utils.discord_notify", "ERROR"):
            self.notifier.send("x")
            self.assertTrue(self.notifier.wait(5))
        self.assertEqual(post.call_count, 1)

    def test_send_does_not_block_caller(self):
        def slow(*args, **kwargs):
            time.sleep(0.5)
            return response(204)

        self.post_with(slow)
        start = time.monotonic()
        self.notifier.send("開始直播")
        self.assertLess(time.monotonic() - start, 0.2)
        self.assertTrue(self.notifier.wait(5))
