import json
import tempfile
import unittest
from pathlib import Path

import httpx
import tiktoken
from openai import APIConnectionError

from dmwork.__main__ import execute
from dmwork.analysis import groups
from dmwork.core import Config
from dmwork.ingest import Message, chunks, read_messages
from dmwork.remote import Runner
from dmwork.store import Store
from tests.fake_api import FakeAPI
from tests.test_pipeline import ROOT, arguments


class LostReply(FakeAPI):
    """Simulate a server that accepted a billable job before the connection broke."""
    def __init__(self, endpoint, nth=1):
        super().__init__()
        self.endpoint, self.remaining = endpoint, nth

    def handle(self, req):
        reply = super().handle(req)
        if req.url.path.endswith(self.endpoint) and req.method=="POST":
            self.remaining -= 1
            if self.remaining == 0:
                raise httpx.ReadTimeout("simulated disconnect", request=req)
        return reply


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_lost_at_review_submission(self):
        with tempfile.TemporaryDirectory() as folder:
            args = arguments(Path(folder), "batch")
            api = LostReply("/batches", 2)
            async with api.client() as client:
                with self.assertRaises(APIConnectionError):
                    await execute(args, client=client)
                self.assertEqual(len(api.batches), 2)
                await execute(args, client=client)
            self.assertEqual(len(api.batches), 3)
            self.assertEqual(len(api.requests), 3)
            usage = json.loads((args.out/"usage.json").read_text("utf8"))
            self.assertEqual(usage["reserved_upper_usd"], 0)
            self.assertEqual(usage["input_tokens"], 300)

    async def test_normal_lost_reply_requires_explicit_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            args = arguments(Path(folder))
            api = LostReply("/responses")
            async with api.client() as client:
                with self.assertRaises(APIConnectionError):
                    await execute(args, client=client)
                with self.assertRaisesRegex(ValueError, "불확실"):
                    await execute(args, client=client)
                self.assertEqual(len(api.requests), 1)
                args.retry_uncertain = True
                await execute(args, client=client)
            usage = json.loads((args.out/"usage.json").read_text("utf8"))
            self.assertGreater(usage["uncertain_upper_usd"], 0)
            self.assertEqual(usage["jobs"], {"done":3})

    async def test_reversed_batch_results_follow_ids(self):
        enc = tiktoken.get_encoding("o200k_base")
        cfg = Config.read(ROOT/"config.toml")
        s = Store(":memory:", "shuffled", cfg, enc, "batch")
        self.addCleanup(s.db.close)
        inputs = [[dict(message=i, role="target", text="현장 작업 "+str(i),timestamp="2025",offset=0)]
                  for i in (2, 3, 6, 9)]
        with s.db:
            keys = [s.enqueue("extract", data) for data in inputs]
        api = FakeAPI()
        async with api.client() as client:
            await Runner(s, client, lambda *args:None).run("extract")
        self.assertEqual(len(api.batches), 1)
        for key, data in zip(keys, inputs):
            self.assertEqual(s.result(key)["items"][0]["quote"], data[0]["text"])


class ScaleTests(unittest.TestCase):
    def test_many_messages_and_target_coverage(self):
        enc = tiktoken.get_encoding("o200k_base")
        seen = set()
        msgs = (Message(i, "a" if i%3 else "b", (), "2026", "오늘 받은 상품을 검수했어.")
                for i in range(1, 10001))
        for block in chunks(msgs, "a", lambda t:t, enc, 6000, .125):
            seen.update(r["message"] for r in block if r["role"] == "target")
        self.assertEqual(seen, {i for i in range(1,10001) if i%3})

    def test_txt_multiline_forward_and_localized_dates(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)/"sample.txt"
            p.write_text("[2026. 5. 1. 오후 3:00] 가 (pinned)\n첫 줄\n둘째 줄\n{Forwarded Message}\n타인 업무\n"
                         "[2026. 5. 1. 오후 3:01] 나\n안녕\n", encoding="utf-8-sig")
            a,b = read_messages(p)
            self.assertEqual(a.text, "첫 줄\n둘째 줄")
            self.assertEqual(a.timestamp, "2026-05-01T15:00:00")
            self.assertEqual(b.author, "나")
