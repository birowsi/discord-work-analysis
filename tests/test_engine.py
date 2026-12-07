import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from dmwork.engine import ROOT, list_authors, run_pipeline
from tests.fake_api import FakeAPI
from tests.test_pipeline import arguments


class EngineAndAuditTests(unittest.IsolatedAsyncioTestCase):
    def test_list_authors(self):
        people = list_authors(ROOT / "examples" / "sample.json")
        self.assertEqual(set(people.keys()), {"10001", "20002"})
        self.assertIn("여울", people["20002"])

    async def test_engine_events_and_excluded_audit(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "out"
            args = arguments(out)
            events = []
            api = FakeAPI()
            async with api.client() as client:
                summary = await run_pipeline(args, client=client, on_event=events.append)

            self.assertEqual(summary["command"], "analyze")
            self.assertEqual(summary["status"], "후보 제시")
            self.assertEqual(summary["evidence_count"], 4)
            self.assertGreaterEqual(summary["excluded_count"], 4)

            kinds = [e["type"] for e in events]
            self.assertIn("estimate", kinds)
            self.assertIn("progress", kinds)
            self.assertEqual(kinds[-1], "complete")

            excluded_path = out / "excluded.jsonl"
            self.assertTrue(excluded_path.is_file())
            excluded = [json.loads(line) for line in excluded_path.read_text("utf8").splitlines() if line.strip()]
            self.assertEqual(len(excluded), summary["excluded_count"])
            stages = {item["stage"] for item in excluded}
            self.assertEqual(stages, {"refine", "review"})
            reasons = {item["reason"] for item in excluded}
            self.assertIn("원문 불일치 또는 대상 외 발언", reasons)
            self.assertIn("동일 인용 중복", reasons)
            self.assertTrue(any(r.startswith("문맥 검토 제외") for r in reasons))

    async def test_estimate_command_and_synthesis_only(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "out"
            est_args = Namespace(
                config=ROOT / "config.toml",
                command="estimate",
                input=ROOT / "examples" / "sample.json",
                target="20002",
                mode="normal",
            )
            est_events = []
            est_result = await run_pipeline(est_args, on_event=est_events.append)
            self.assertEqual(est_result["command"], "estimate")
            self.assertEqual(est_result["estimate"]["chunks"], 1)
            self.assertFalse(out.exists())

            run_args = arguments(out)
            api = FakeAPI()
            async with api.client() as client:
                await run_pipeline(run_args, client=client)

            syn_args = arguments(out)
            syn_args.synthesis_only = True
            syn_events = []
            # Synthesis job already cached; should succeed offline without API client.
            syn_result = await run_pipeline(syn_args, on_event=syn_events.append)
            self.assertEqual(syn_result["evidence_count"], 4)
            self.assertIn("backup", [e["type"] for e in syn_events])
