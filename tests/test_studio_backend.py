import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from dmwork.engine import ROOT, run_pipeline
from dmwork.merger import inspect_exports, merge_exports
from dmwork.projects import (
    active_run_dir,
    add_source_path,
    build_merged_input,
    create_project,
    delete_project,
    get_project_summary,
    import_existing_output,
    list_projects,
    load_project,
    preview_masking,
    read_run_artifacts,
    save_project,
    write_project_config,
)
from tests.fake_api import FakeAPI


def _server_json(path: Path):
    data = {
        "guild": {"id": "900", "name": "Dev Guild"},
        "channel": {"id": "901", "name": "general", "type": "GuildTextChat"},
        "messages": [
            {
                "id": "m1",
                "type": "Default",
                "timestamp": "2026-06-01T10:00:00+09:00",
                "author": {"id": "u_other1", "name": "철수", "nickname": "철수", "isBot": False},
                "content": "오늘 점심 뭐 먹지",
            },
            {
                "id": "m2",
                "type": "Default",
                "timestamp": "2026-06-01T10:01:00+09:00",
                "author": {"id": "u_other2", "name": "영희", "nickname": "영희", "isBot": False},
                "content": "여울님 서버 배포 끝났나요?",
            },
            {
                "id": "m3",
                "type": "Default",
                "timestamp": "2026-06-01T10:02:00+09:00",
                "author": {"id": "u_yeoul", "name": "여울", "nickname": "여울", "isBot": False},
                "content": "네 지금 쿠버네티스 롤링 업데이트랑 로그 모니터링 확인 중이에요.",
            },
            {
                "id": "m4",
                "type": "Default",
                "timestamp": "2026-06-01T10:03:00+09:00",
                "author": {"id": "u_other1", "name": "철수", "nickname": "철수", "isBot": False},
                "content": "아직도 고생하시네요",
            },
            {
                "id": "m5",
                "type": "Default",
                "timestamp": "2026-06-01T12:00:00+09:00",
                "author": {"id": "u_other2", "name": "영희", "nickname": "영희", "isBot": False},
                "content": "완전 관련없는 서버 잡담 메시지 1",
            },
            {
                "id": "m6",
                "type": "Default",
                "timestamp": "2026-06-01T12:01:00+09:00",
                "author": {"id": "u_other1", "name": "철수", "nickname": "철수", "isBot": False},
                "content": "완전 관련없는 서버 잡담 메시지 2",
            },
        ],
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _dm_json(path: Path):
    data = {
        "channel": {"id": "902", "name": "dm-yeoul", "type": "DirectTextChat"},
        "messages": [
            # Duplicate of m3 to verify cross-file deduplication
            {
                "id": "m3",
                "type": "Default",
                "timestamp": "2026-06-01T10:02:00+09:00",
                "author": {"id": "u_yeoul", "name": "여울", "nickname": "여울", "isBot": False},
                "content": "네 지금 쿠버네티스 롤링 업데이트랑 로그 모니터링 확인 중이에요.",
            },
            {
                "id": "d1",
                "type": "Default",
                "timestamp": "2026-06-02T09:00:00+09:00",
                "author": {"id": "u_yeoul", "name": "여울", "nickname": "여울", "isBot": False},
                "content": "나는 주말마다 Rust로 CLI 도구 만드는 게 취미야.",
            },
        ],
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class MergerAndProjectTests(unittest.IsolatedAsyncioTestCase):
    def test_merge_server_and_dm_with_context_window(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            srv = root / "server.json"
            dm = root / "dm.json"
            _server_json(srv)
            _dm_json(dm)

            insp = inspect_exports([srv, dm])
            self.assertEqual(insp["total_raw"], 8)
            self.assertEqual(insp["unique_messages"], 7)
            self.assertEqual(insp["duplicates_removed"], 1)
            self.assertTrue(insp["is_multi_author"])

            merged = root / "merged.json"
            stats = merge_exports([srv, dm], merged, target="여울", context_window=1)
            self.assertEqual(stats["target"], "u_yeoul")
            # m2, m3, m4 (window=1 around m3) + d1 (target) = 4 messages; m1, m5, m6 filtered out
            payload = json.loads(merged.read_text(encoding="utf-8"))
            kept_ids = [m["id"] for m in payload["messages"]]
            self.assertEqual(kept_ids, ["m2", "m3", "m4", "d1"])

    async def test_multi_author_and_custom_goal_pipeline(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / "projects"
            srv = Path(folder) / "server.json"
            dm = Path(folder) / "dm.json"
            _server_json(srv)
            _dm_json(dm)

            proj = create_project("여울", target="여울", base_dir=base)
            add_source_path(proj["id"], srv, copy_file=True, base_dir=base)
            add_source_path(proj["id"], dm, copy_file=True, base_dir=base)
            proj = load_project(proj["id"], base_dir=base)
            proj["context_window"] = 1
            proj["mask_terms"] = ["쿠버네티스"]
            proj["goal"] = "custom"
            proj["custom_prompt"] = "기술 스택과 관심사를 추론해줘"
            save_project(proj, base_dir=base)

            stats = build_merged_input(proj["id"], base_dir=base)
            self.assertEqual(stats["kept_messages"], 4)
            proj = load_project(proj["id"], base_dir=base)
            samples = preview_masking(proj, limit=5, base_dir=base)
            self.assertTrue(any("[비공개]" in s["masked"] for s in samples))

            cfg_path = write_project_config(proj, base_dir=base)
            out_dir = active_run_dir(proj, base_dir=base)

            # Custom FakeAPI that emits one verified quote from message #2 (m3)
            class CustomFake(FakeAPI):
                def response(self, body):
                    name = body["text"]["format"]["name"]
                    data = json.loads(body["input"])
                    if name == "Extraction":
                        self.requests.append(body)
                        items = [
                            dict(
                                message=r["message"],
                                quote=r["text"],
                                context_messages=[],
                                kind="도구",
                                strength="직접",
                                period="현재",
                                relevance="업무",
                                observation="사용 기술 언급",
                            )
                            for r in data
                            if r["role"] == "target"
                        ]
                        return dict(
                            id="resp_c",
                            object="response",
                            created_at=0,
                            model=body["model"],
                            status="completed",
                            output=[dict(type="message", role="assistant", content=[dict(type="output_text", text=json.dumps({"items": items}, ensure_ascii=False))])],
                            usage=dict(input_tokens=50, output_tokens=20),
                        )
                    return super().response(body)

            api = CustomFake()
            args = Namespace(
                config=cfg_path,
                command="analyze",
                input=Path(proj["merged_path"]),
                target=proj["target"],
                mode="normal",
                out=out_dir,
                consent=True,
                synthesis_only=False,
                retry_uncertain=False,
                retry_invalid=False,
                confirm_unsubmitted=None,
                allow_multi_author=True,
                goal="custom",
                custom_prompt="기술 스택과 관심사를 추론해줘",
            )
            async with api.client() as client:
                res = await run_pipeline(args, client=client)

            self.assertEqual(res["status"], "후보 제시")
            # d1 contains "취미" so FakeAPI's Review excludes 1 item and keeps 1 item
            self.assertEqual(res["evidence_count"], 1)
            self.assertEqual(res["excluded_count"], 1)
            # Verify instructions sent to model reflect custom prompt
            self.assertIn("기술 스택과 관심사를 추론해줘", api.requests[0]["instructions"])

            summary = get_project_summary(proj, base_dir=base)
            self.assertEqual(summary["status_code"], "done")
            self.assertEqual(summary["evidence_count"], 1)
            artifacts = read_run_artifacts(out_dir)
            self.assertIn("기술 스택과 관심사를 추론해줘", artifacts["report_text"])

            # Verify linking existing output works
            linked = import_existing_output(out_dir, name="기존결과", base_dir=base)
            self.assertEqual(len(list_projects(base_dir=base)), 2)
            delete_project(linked["id"], base_dir=base)
            self.assertEqual(len(list_projects(base_dir=base)), 1)
