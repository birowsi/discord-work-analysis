import asyncio
import json
import sqlite3
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import tiktoken
from openai import RateLimitError

from dmwork.__main__ import ROOT, execute, prepare_out
from dmwork.analysis import grounded, insufficient
from dmwork.core import Config, Extraction, pack
from dmwork.ingest import Message, chunks, masker, participants, read_messages, resolve, wire
from dmwork.remote import retry
from dmwork.store import Store
from tests.fake_api import FakeAPI


def arguments(out, mode="normal", suffix="json"):
    return Namespace(config=ROOT/"config.toml", command="analyze", target="여울", mode=mode,
                     input=ROOT/"examples"/("sample."+suffix), out=out, consent=True,
                     retry_uncertain=False, retry_invalid=False, confirm_unsubmitted=None)


class IngestTests(unittest.TestCase):
    def test_formats_and_speaker(self):
        for ext in ("json", "txt"):
            p = ROOT/"examples"/("sample."+ext)
            msgs = list(read_messages(p))
            self.assertEqual(len(msgs), 10)
            self.assertNotIn("file", msgs[1].text)
            self.assertNotIn("Exported", msgs[-1].text)
            self.assertEqual(resolve(participants(p, ""), "여울"), msgs[1].author)
        with self.assertRaises(ValueError):
            resolve({"1":{"동명"},"2":{"동명"}}, "동명")

    def test_mask(self):
        mask = masker({"1":{"가상별명"}}, ["예제회사"])
        text = mask("가상별명은 예제회사에서 sample@example.invalid 010-5555-1234 <@12345678> https://example.invalid")
        for raw in ("가상별명", "예제회사", "@", "5555", "example", "12345678"):
            self.assertNotIn(raw, text)

    def test_chunk_overlap_coverage_and_unicode(self):
        enc = tiktoken.get_encoding("o200k_base")
        source = "😀 발주 수량 확인. " * 900
        data = list(chunks([Message(3, "a", (), "2025", source)], "a", lambda t:t, enc, 1024, .125))
        self.assertGreater(len(data), 2)
        covered = set()
        for block in data:
            self.assertLessEqual(len(enc.encode_ordinary(pack([wire(r) for r in block]))), 1024)
            new = set()
            for r in block:
                a, b = r["offset"], r["offset"] + len(r["text"])
                self.assertEqual(source[a:b], r["text"])
                new.update(range(a,b))
            if covered:
                self.assertGreater(len(covered & new), 0)
            covered |= new
        self.assertEqual(len(covered), len(source.strip()))

    def test_bad_citation(self):
        result = insufficient()
        result.update(status="후보 제시", candidates=[dict(family="검증", period="현재",
            support=[dict(text="없는 근거", evidence=["E0"])], against=[])])
        self.assertEqual(grounded(result, {"E1"})["status"], "판단 불가")

    def test_input_collision(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)/"analysis.json"
            p.write_text("source")
            with self.assertRaises(ValueError):
                prepare_out(p.parent,p,ROOT/"config.toml")
            self.assertEqual(p.read_text(), "source")


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def check_mode(self, mode, suffix):
        with tempfile.TemporaryDirectory() as folder:
            args = arguments(Path(folder), mode, suffix)
            original = args.input.read_bytes()
            api = FakeAPI()
            async with api.client() as client:
                await execute(args, client=client)
            a = json.loads((args.out/"analysis.json").read_text("utf8"))
            u = json.loads((args.out/"usage.json").read_text("utf8"))
            e = [json.loads(s) for s in (args.out/"evidence.jsonl").read_text("utf8").splitlines()]
            self.assertEqual(a["status"], "후보 제시")
            self.assertEqual([i["message"] for i in e], [2,3,6,9])
            self.assertEqual(u["jobs"], {"done":3})
            self.assertEqual(u["input_tokens"], 300)
            self.assertEqual(u["reserved_upper_usd"], 0)
            self.assertGreater(u["estimated_charge_usd"], 0)
            report = (args.out/"report.md").read_text("utf8")
            for item in e:
                self.assertIn(item["id"], report)
            self.assertIn(e[0]["quote"], report)
            self.assertEqual(len(api.requests),3)
            for b in api.requests:
                self.assertTrue(b["text"]["format"]["strict"])
                self.assertFalse(b["store"])
                for raw in ("여울","하루","20002","private-file.pdf","sample@example.invalid"):
                    self.assertNotIn(raw, b["input"])
            await execute(args)  # Fully cached, no network client or key.
            self.assertEqual(u, json.loads((args.out/"usage.json").read_text("utf8")))
            self.assertEqual(original, args.input.read_bytes())
            args.target="하루"
            with self.assertRaisesRegex(ValueError, "체크포인트"):
                await execute(args)

    async def test_standard_and_resume(self):
        await self.check_mode("normal", "json")

    async def test_batch_and_resume(self):
        await self.check_mode("batch", "txt")

    async def test_empty_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            args = arguments(Path(folder)/"out", suffix="txt")
            args.input = Path(folder)/"empty.txt"
            args.input.write_text("[2026-01-01 10:00] 여울\n안녕", encoding="utf8")
            api = FakeAPI()
            async with api.client() as client:
                await execute(args, client=client)
            self.assertEqual(len(api.requests),1)
            self.assertEqual(json.loads((args.out/"analysis.json").read_text("utf8"))["status"], "판단 불가")

    async def test_429(self):
        req = httpx.Request("POST","https://example.invalid")
        err = RateLimitError("test",response=httpx.Response(429,request=req),body={})
        call = AsyncMock(side_effect=[err, "ok"])
        with patch("dmwork.remote.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertEqual(await retry(call,2), "ok")
            sleep.assert_awaited_once()


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config.read(ROOT/"config.toml")
        self.s = Store(":memory:","fixture", self.cfg,tiktoken.get_encoding("o200k_base"),"normal")
        self.s.enqueue("extract", [dict(message=1,role="target",text="재고 점검",offset=0,timestamp="2026")])
        self.row = self.s.db.execute("SELECT * FROM jobs").fetchone()
        self.addCleanup(self.s.db.close)

    def test_budget_and_unknown(self):
        self.cfg.max_usd = 0.000001
        with self.assertRaisesRegex(ValueError, "비용"):
            self.s.reserve([self.row])
        self.cfg.max_usd = 2
        self.s.reserve([self.row])
        self.assertGreater(self.s.usage()["reserved_upper_usd"],0)
        self.s.retry_unknown()
        self.assertEqual(self.s.usage()["uncertain_upper_usd"], self.row["cap"]/1e6)
        self.assertEqual(self.s.usage()["jobs"], {"pending":1})

    def test_incomplete_is_charged(self):
        self.s.reserve([self.row])
        self.assertFalse(self.s.settle(self.row,dict(status="incomplete",usage=dict(input_tokens=42,output_tokens=45)),Extraction))
        self.assertEqual(self.s.usage()["jobs"], {"invalid":1})
        self.assertEqual(self.s.usage()["output_tokens"],45)
