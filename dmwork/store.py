import json
import math
import sqlite3
from contextlib import contextmanager

from .core import digest, pack, request_body
from .ingest import wire


@contextmanager
def exclusive(directory):
    """OS releases the advisory lock on exit, including process crashes."""
    lock = (directory / ".run.lock").open("a+b")
    try:
        lock.seek(0)
        try:
            import msvcrt
        except ImportError:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        yield
    finally:
        lock.close()


class Store:
    def __init__(self, path, signature, cfg, enc, mode, goal="occupation", custom_prompt=""):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.cfg, self.enc, self.mode = cfg, enc, mode
        self.goal = goal or "occupation"
        self.custom_prompt = (custom_prompt or "").strip()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(signature TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, phase TEXT NOT NULL, data TEXT NOT NULL,
                tokens INTEGER, cap INTEGER, estimate INTEGER,
                state TEXT DEFAULT 'pending', result TEXT, batch TEXT);
            CREATE INDEX IF NOT EXISTS queue ON jobs(phase,state);
            CREATE INDEX IF NOT EXISTS by_batch ON jobs(batch);
            CREATE TABLE IF NOT EXISTS ledger(
                job TEXT, it INTEGER, ot INTEGER, cached INTEGER, written INTEGER,
                cost INTEGER, uncertain INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS batches(
                tag TEXT PRIMARY KEY, file TEXT, remote TEXT, state TEXT);
        """)
        row = self.db.execute("SELECT signature FROM meta").fetchone()
        if row and row[0] != signature:
            self.db.close()
            raise ValueError("원본·대상·분석 설정이 다른 체크포인트입니다. 별도 --out을 지정하세요.")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES(?)", (signature,))

    def model(self, phase):
        return self.cfg.extract if phase == "extract" else self.cfg.synthesis

    def cost(self, phase, it, ot, cached=0, written=0, ceiling=False):
        m = self.model(phase)
        rate = max(m.input_rate, m.cached_rate, m.write_rate) if ceiling else m.input_rate
        total = (it - cached - written) * rate + cached * m.cached_rate + written * m.write_rate + ot * m.output_rate
        # Integer microdollars. Round up each request.
        return math.ceil(total * (self.cfg.batch_multiplier if self.mode == "batch" else 1))

    def body(self, phase, data):
        body = request_body(phase, self.cfg, [wire(r) for r in data] if phase == "extract" else data,
                            goal=self.goal, custom_prompt=self.custom_prompt)
        if self.mode == "normal":
            body["service_tier"] = "default"
        return body

    def job_key(self, phase, data):
        if phase == "synthesis":
            # Synthesis cache must track prompt/schema/model changes. Keep the
            # original extraction and review keys to reuse existing checkpoints.
            return digest(["synthesis-v2", phase, data, self.body(phase, data)])
        if self.goal != "occupation" or self.custom_prompt:
            return digest(["goal-v1", self.goal, self.custom_prompt, phase, data])
        return digest([phase, data])

    def enqueue(self, phase, data):
        key = self.job_key(phase, data)
        if self.db.execute("SELECT 1 FROM jobs WHERE id=?", (key,)).fetchone():
            return key
        if phase in getattr(self, "cache_only_phases", ()):
            raise ValueError(f"{phase}: 기존 캐시가 없습니다. 추가 요청을 보내지 않습니다.")
        body = self.body(phase, data)
        raw = pack(body)
        tokens = len(self.enc.encode_ordinary(raw)) + 64
        model = self.model(phase)
        # One token per UTF-8 byte plus protocol allowance is intentionally
        # conservative for these byte-level tokenizers and text-only requests.
        cap = self.cost(phase, len(raw.encode()) + 512, model.output_tokens, ceiling=True)
        estimate = self.cost(phase, tokens, model.output_tokens // 4)
        self.db.execute("INSERT INTO jobs(id,phase,data,tokens,cap,estimate) VALUES(?,?,?,?,?,?)",
                        (key, phase, pack(data), tokens, cap, estimate))
        return key

    def totals(self):
        row = self.db.execute("""SELECT COALESCE(SUM(it),0) input_tokens, COALESCE(SUM(ot),0) output_tokens,
            COALESCE(SUM(cached),0) cached_tokens, COALESCE(SUM(written),0) cache_write_tokens,
            COALESCE(SUM(CASE WHEN uncertain=0 THEN cost ELSE 0 END),0) cost,
            COALESCE(SUM(CASE WHEN uncertain=1 THEN cost ELSE 0 END),0) unknown FROM ledger""").fetchone()
        held = self.db.execute("SELECT COALESCE(SUM(cap),0) FROM jobs WHERE state='running'").fetchone()[0]
        return dict(row), held

    def reserve(self, rows, tag=None):
        totals, held = self.totals()
        if totals["cost"] + totals["unknown"] + held + sum(r["cap"] for r in rows) > self.cfg.max_usd * 1e6:
            raise ValueError("비용 한도 도달. usage.json의 예약액과 max_usd를 확인하세요.")
        with self.db:
            if tag:
                self.db.execute("INSERT INTO batches VALUES(?,NULL,NULL,'upload')", (tag,))
            self.db.executemany("UPDATE jobs SET state='running',batch=? WHERE id=? AND state='pending'",
                                [(tag, r["id"]) for r in rows])

    def settle(self, row, response, schema):
        usage = response.get("usage")
        if not usage or "input_tokens" not in usage or "output_tokens" not in usage:
            raise ValueError("사용량이 누락된 응답입니다. 해당 요청의 비용 예약을 유지합니다.")
        it, ot = usage["input_tokens"], usage["output_tokens"]
        detail = usage.get("input_tokens_details") or {}
        cached, written = detail.get("cached_tokens", 0) or 0, detail.get("cache_write_tokens", 0) or 0
        cost = self.cost(row["phase"], it, ot, cached, written)
        result = None
        if response.get("status") == "completed":
            content = [c for m in response.get("output", []) if m.get("type") == "message"
                       for c in m.get("content", [])]
            if content and all(c.get("type") == "output_text" for c in content):
                try:
                    result = schema.model_validate_json("".join(c["text"] for c in content)).model_dump_json()
                except ValueError:
                    pass
        with self.db:
            self.db.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?,0)", (row["id"], it, ot, cached, written, cost))
            self.db.execute("UPDATE jobs SET state=?,result=? WHERE id=?",
                            ("done" if result else "invalid", result, row["id"]))
        return result is not None

    def reset(self, key):
        with self.db:
            self.db.execute("UPDATE jobs SET state='pending',batch=NULL WHERE id=?", (key,))

    def retry_unknown(self):
        with self.db:
            self.db.execute("""INSERT INTO ledger SELECT id,0,0,0,0,cap,1 FROM jobs
                WHERE batch IS NULL AND state='running'""")
            self.db.execute("UPDATE jobs SET state='pending' WHERE batch IS NULL AND state='running'")

    def result(self, key):
        row = self.db.execute("SELECT result FROM jobs WHERE id=? AND state='done'", (key,)).fetchone()
        if not row:
            raise ValueError("미완료 요청이 있어 분석을 마칠 수 없습니다.")
        return json.loads(row[0])

    def usage(self):
        t, held = self.totals()
        out = {key: t[key] for key in ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens")}
        return dict(**out, currency="USD", estimated_charge_usd=t["cost"]/1e6,
                    uncertain_upper_usd=t["unknown"]/1e6, reserved_upper_usd=held/1e6,
                    max_usd=self.cfg.max_usd, mode=self.mode,
                    jobs={r[0]: r[1] for r in self.db.execute("SELECT state,COUNT(*) FROM jobs GROUP BY state")},
                    models={p: self.model(p).model_dump() for p in ("extract","synthesis")})
