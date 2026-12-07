"""Fixed replies for the fictional sample only. No network connection."""
import json
from email import message_from_bytes
from email.policy import default

import httpx
from openai import AsyncOpenAI

from dmwork.analysis import insufficient
from dmwork.core import pack


class FakeAPI:
    def __init__(self):
        self.files, self.batches, self.requests = {}, {}, []

    def client(self):
        return AsyncOpenAI(api_key="offline-test", max_retries=0,
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)))

    def response(self, body):
        self.requests.append(body)
        name = body["text"]["format"]["name"]
        data = json.loads(body["input"])
        if name == "Extraction":
            items = []
            for row in data:
                i = row["message"]
                if i in (2, 3, 5, 6, 9):
                    items.append(dict(message=i, quote=row["text"], context_messages=[1] if i == 2 else [],
                                      kind="담당 업무", strength="직접", period="과거" if i == 6 else "현재",
                                      relevance="업무", observation="대상자가 설명한 활동."))
            if items:
                items.extend([items[0], {**items[0], "quote": "원문에 없는 발언"},
                              {**items[0], "message": 1, "quote": data[0]["text"]}])
            value = dict(items=items)
        elif name == "Review":
            value = dict(exclude=[e["id"] for e in data if "취미" in e["quote"]], conflicts=[])
        else:
            value = insufficient()
            ids = [e["id"] for e in data if e.get("period") == "현재"]
            if ids:
                value.update(status="후보 제시", candidates=[dict(family="물류·출고 운영", period="현재",
                    confidence="중간",
                    support=[dict(text="주문 수량을 실물과 대조하고 출고 보류 건을 인계한다고 말했다.", evidence=ids)],
                    against=[])], questions=["출고 업무가 주된 담당 업무인가요?"],
                    limits=["같은 출고 업무를 여러 직무에서 맡을 수 있습니다."])
        return dict(id="resp_fixture", object="response", created_at=0, model=body["model"], status="completed",
                    output=[dict(type="message", role="assistant", content=[dict(type="output_text", text=pack(value))])],
                    usage=dict(input_tokens=100, output_tokens=50, input_tokens_details=dict(cached_tokens=10, cache_write_tokens=5)))

    def handle(self, req):
        path = req.url.path
        if path.endswith("/responses"):
            data = self.response(json.loads(req.content))
        elif path.endswith("/files") and req.method == "POST":
            envelope = ("Content-Type: " + req.headers["content-type"] + "\r\n\r\n").encode() + req.content
            parts = message_from_bytes(envelope, policy=default).iter_parts()
            payload = next(p.get_payload(decode=True) for p in parts if p.get_filename())
            fid = f"file-{len(self.files)}"
            self.files[fid] = payload
            data = {"id": fid, "object": "file"}
        elif path.endswith("/batches") and req.method == "POST":
            body = json.loads(req.content)
            bid = f"batch-{len(self.batches)}"
            rows = [json.loads(s) for s in self.files[body["input_file_id"]].splitlines()]
            lines = [pack(dict(custom_id=r["custom_id"], response=dict(status_code=200, body=self.response(r["body"]))))
                     for r in reversed(rows)]
            self.files[bid+"-out"] = "\n".join(lines).encode()
            data = dict(id=bid, status="completed", output_file_id=bid+"-out", error_file_id=None,
                        metadata=body["metadata"])
            self.batches[bid] = data
        elif "/batches/" in path:
            data = self.batches[path.split("/")[-1]]
        elif path.endswith("/batches"):
            data = dict(object="list",data=list(self.batches.values()),has_more=False)
        elif path.endswith("/content"):
            return httpx.Response(200, content=self.files[path.split("/")[-2]])
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=data)
