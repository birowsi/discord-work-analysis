import asyncio
import json
import random
import uuid

from openai import APIConnectionError, APIStatusError

from .core import Analysis, Extraction, Review, pack


def schema(phase):
    return {"extract": Extraction, "review": Review, "synthesis": Analysis}[phase]


async def retry(call, retries, safe_read=False):
    for attempt in range(retries + 1):
        try:
            return await call()
        except (APIStatusError, APIConnectionError) as exc:
            status = getattr(exc, "status_code", 0)
            if attempt == retries or not (status == 429 or (safe_read and (status >= 500 or not status))):
                raise
            headers = getattr(getattr(exc, "response", None), "headers", {})
            try:
                pause = float(headers.get("retry-after", 0))
            except ValueError:
                pause = 0
            await asyncio.sleep(max(pause, min(60, 2 ** attempt) + random.random()))


class Runner:
    def __init__(self, store, client, notify):
        self.s, self.client, self.notify = store, client, notify

    async def normal(self, row):
        body = self.s.body(row["phase"], json.loads(row["data"]))
        self.s.reserve([row])
        try:
            res = await retry(lambda: self.client.responses.create(**body), self.s.cfg.retries)
        except APIStatusError as exc:
            if 400 <= exc.status_code < 500 and exc.status_code != 408:
                self.s.reset(row["id"])
            raise
        if not self.s.settle(row, res.model_dump(), schema(row["phase"])):
            raise ValueError("거절·출력 한도·스키마 오류입니다. usage.json과 재개 안내를 확인하세요.")
        self.notify()

    def batch_lines(self, rows):
        for row in rows:
            body = self.s.body(row["phase"], json.loads(row["data"]))
            yield (pack(dict(custom_id=row["id"], method="POST", url="/v1/responses", body=body)) + "\n").encode()

    async def read(self, call):
        return await retry(call, self.s.cfg.retries, safe_read=True)

    async def batch(self, tag):
        db = self.s.db
        b = db.execute("SELECT * FROM batches WHERE tag=?", (tag,)).fetchone()
        remote, file_id = b["remote"], b["file"]
        if not file_id:
            rows = db.execute("SELECT * FROM jobs WHERE batch=? ORDER BY rowid", (tag,))
            payload = b"".join(self.batch_lines(rows))
            f = await retry(lambda: self.client.files.create(
                file=("requests.jsonl", payload, "application/jsonl"), purpose="batch"), self.s.cfg.retries)
            file_id = f.id
            with db:
                db.execute("UPDATE batches SET file=?,state='ready' WHERE tag=?", (file_id, tag))
        if not remote:
            if b["state"] == "submitting":
                # Submission might have succeeded before the process received its ID.
                async for existing in self.client.batches.list(limit=100):
                    if (existing.metadata or {}).get("run_tag") == tag:
                        remote = existing.id
                        break
                if not remote:
                    raise ValueError(f"Batch 접수 여부 미확인. 대시보드에서 run_tag {tag} 확인 후 README의 복구 절차를 따르세요.")
            else:
                with db:
                    db.execute("UPDATE batches SET state='submitting' WHERE tag=?", (tag,))
                try:
                    batch = await retry(lambda: self.client.batches.create(input_file_id=file_id,
                        endpoint="/v1/responses", completion_window="24h", metadata={"run_tag": tag}),
                        self.s.cfg.retries)
                except APIStatusError as exc:
                    if 400 <= exc.status_code < 500 and exc.status_code != 408:
                        with db:
                            db.execute("UPDATE batches SET state='ready' WHERE tag=?", (tag,))
                    raise
                remote = batch.id
            with db:
                db.execute("UPDATE batches SET remote=?,state='poll' WHERE tag=?", (remote, tag))

        while True:
            batch = await self.read(lambda: self.client.batches.retrieve(remote))
            if batch.status in {"completed", "failed", "expired", "cancelled"}:
                break
            counts = batch.request_counts
            self.notify(f"Batch {batch.status} ({counts.completed}/{counts.total})" if counts else batch.status)
            await asyncio.sleep(self.s.cfg.poll_seconds)

        invalid = False
        for fid in (batch.output_file_id, batch.error_file_id):
            if not fid:
                continue
            content = await self.read(lambda: self.client.files.content(fid))
            for line in content.text.splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                row = db.execute("SELECT * FROM jobs WHERE id=? AND batch=? AND state='running'",
                                 (item["custom_id"], tag)).fetchone()
                if not row:
                    continue
                resp = item.get("response") or {}
                body = resp.get("body") or {}
                if body.get("usage"):
                    invalid |= not self.s.settle(row, body, schema(row["phase"]))
                elif resp.get("status_code") == 200:
                    raise ValueError("Batch 응답에서 사용량이 누락되었습니다. 예약액을 유지합니다.")
                else:
                    self.s.reset(row["id"])
                    invalid = True
                self.notify()
        missing = db.execute("SELECT count(*) FROM jobs WHERE batch=? AND state='running'", (tag,)).fetchone()[0]
        if missing and batch.status == "completed":
            raise ValueError("Batch 결과 파일에 일부 요청이 없습니다. 재실행하여 결과 수집을 재개하세요.")
        with db:
            db.execute("UPDATE jobs SET state='pending',batch=NULL WHERE batch=? AND state='running'", (tag,))
            db.execute("UPDATE batches SET state='finished' WHERE tag=?", (tag,))
        if invalid or missing:
            raise ValueError(f"Batch {batch.status}. 완료된 요청을 저장했습니다. 실패 항목은 재개 안내를 확인하세요.")

    async def run(self, phase):
        db = self.s.db
        if self.s.mode == "batch":
            for (tag,) in db.execute("""SELECT tag FROM batches WHERE state!='finished' AND
                    EXISTS(SELECT 1 FROM jobs WHERE batch=tag AND phase=?)""", (phase,)).fetchall():
                await self.batch(tag)
        if db.execute("SELECT 1 FROM jobs WHERE phase=? AND state IN ('running','invalid') LIMIT 1", (phase,)).fetchone():
            raise ValueError("불확실하거나 불완전한 이전 요청이 있습니다. README의 재개 옵션을 확인하세요.")
        limit = self.s.cfg.batch_size if self.s.mode == "batch" else self.s.cfg.concurrency
        while rows := db.execute("SELECT * FROM jobs WHERE phase=? AND state='pending' ORDER BY rowid LIMIT ?",
                                 (phase, limit)).fetchall():
            # Defer work while another request holds the remaining budget.
            totals, held = self.s.totals()
            available = self.s.cfg.max_usd * 1e6 - totals["cost"] - totals["unknown"] - held
            selected, caps = [], 0
            for row in rows:
                if selected and caps + row["cap"] > available:
                    break
                selected.append(row)
                caps += row["cap"]
            rows = selected
            if self.s.mode == "batch":
                selected, size = [], 0
                for row, line in zip(rows, self.batch_lines(rows)):
                    if selected and size + len(line) > 8_000_000:
                        break
                    size += len(line)
                    selected.append(row)
                tag = uuid.uuid4().hex
                self.s.reserve(selected, tag)
                await self.batch(tag)
            else:
                finished = await asyncio.gather(*(self.normal(r) for r in rows), return_exceptions=True)
                for result in finished:
                    if isinstance(result, BaseException):
                        raise result
