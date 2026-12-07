import json
import os
import shutil
import sqlite3
import hashlib
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import tiktoken
from dotenv import load_dotenv
from openai import AsyncOpenAI

from .analysis import refine, report, review, synthesize
from .core import Config, digest, pack
from .ingest import chunks, masker, participants, read_messages, resolve
from .remote import Runner
from .store import Store, exclusive


ROOT = Path(__file__).resolve().parent.parent
OUTPUTS = ("evidence.jsonl", "analysis.json", "report.md", "usage.json", "excluded.jsonl", "checkpoint.db", ".run.lock")
RESULT_FILES = ("evidence.jsonl", "analysis.json", "report.md", "usage.json", "excluded.jsonl")


def file_hash(path):
    """Compute SHA-256 hex digest of a file."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def atomic(path, pieces):
    """Write text pieces atomically using a temporary file and os.replace."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.writelines(pieces)
    os.replace(tmp, path)


def write_json(path, value):
    """Serialize value as UTF-8 JSON and write atomically."""
    atomic(path, [json.dumps(value, ensure_ascii=False, indent=2) + "\n"])


def prepare_out(directory, source, config):
    """Validate and prepare an output directory without clobbering source/config or orphaned outputs."""
    directory.mkdir(parents=True, exist_ok=True)
    protected = (source.resolve(), config.resolve())
    for name in OUTPUTS:
        for suffix in ("", ".tmp", "-journal", "-wal", "-shm"):
            p = directory / (name + suffix)
            if p.is_symlink() or p.resolve() in protected or (
                p.exists() and any(os.path.samefile(p, other) for other in protected)
            ):
                raise ValueError("입력 또는 설정과 출력 경로가 충돌합니다. 다른 --out을 지정하세요.")
            if p.exists() and p.stat().st_nlink > 1:
                raise ValueError("출력 경로에 하드 링크가 있습니다. 다른 --out을 지정하세요.")
    if not (directory / "checkpoint.db").exists() and any((directory / n).exists() for n in RESULT_FILES):
        raise ValueError("기존 결과 파일이 있는 폴더입니다. 빈 --out을 지정하세요.")


def estimate_summary(s):
    """Compute structured token and USD cost estimates from queued extraction jobs."""
    n, tokens, cost, cap = s.db.execute("""SELECT count(*),coalesce(sum(tokens),0),
        coalesce(sum(estimate),0),coalesce(sum(cap),0) FROM jobs WHERE phase='extract'""").fetchone()
    # A planning scenario only. Actual evidence volume and number of reductions are unknown.
    input_guess = max(500, tokens // 8)
    groups_guess = max(1, (input_guess + s.cfg.synthesis_tokens - 1) // s.cfg.synthesis_tokens)
    calls = 2 * groups_guess + int(groups_guess > 1)
    downstream_input = input_guess * 2 + calls * 800
    downstream_output = calls * (s.cfg.synthesis.output_tokens // 4)
    downstream = s.cost("synthesis", downstream_input, downstream_output)
    return {
        "chunks": n,
        "input_tokens": tokens,
        "assumed_output_tokens": n * (s.cfg.extract.output_tokens // 4),
        "extract_usd": cost / 1e6,
        "extract_cap_usd": cap / 1e6,
        "downstream_calls": calls,
        "downstream_input_tokens": downstream_input,
        "downstream_output_tokens": downstream_output,
        "downstream_usd": downstream / 1e6,
        "total_usd": (cost + downstream) / 1e6,
        "max_usd": s.cfg.max_usd,
    }


def backup_previous(directory, store):
    """Back up checkpoint.db and existing result files before synthesis-only re-runs."""
    backup = directory / ("backup-before-synthesis-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    backup.mkdir()
    dest = sqlite3.connect(backup / "checkpoint.db")
    try:
        store.db.backup(dest)
    finally:
        dest.close()
    for name in RESULT_FILES:
        path = directory / name
        if path.is_file():
            shutil.copy2(path, backup / name)
    return backup


def guard_synthesis_jobs(store):
    """Prevent running mismatched unfinished synthesis jobs from older prompts/schemas."""
    for row in store.db.execute("SELECT id,data,state FROM jobs WHERE phase='synthesis' AND state!='done'"):
        if row["id"] != store.job_key("synthesis", json.loads(row["data"])):
            raise ValueError("이전 종합 작업이 미완료 상태입니다. 기존 실행을 확인하세요. 재제출하지 않습니다.")
    for row in store.db.execute("""SELECT j.id,j.data FROM jobs j JOIN batches b ON j.batch=b.tag
                                WHERE j.phase='synthesis' AND b.state!='finished'"""):
        if row["id"] != store.job_key("synthesis", json.loads(row["data"])):
            raise ValueError("이전 종합 Batch가 아직 완료 처리되지 않았습니다. 추가 요청을 보내지 않습니다.")


def list_authors(input_path, config_path=ROOT / "config.toml"):
    """Read participants from a Discord export without invoking any API."""
    cfg = Config.read(Path(config_path))
    return participants(Path(input_path), cfg.txt_time_format)


async def run_pipeline(args, *, client=None, fixture=False, on_event=None):
    """Execute authors, estimate, or analyze pipeline and emit structured progress events."""
    def emit(event_type, **payload):
        if on_event is not None:
            on_event({"type": event_type, **payload})

    cfg = Config.read(args.config)
    people = participants(args.input, cfg.txt_time_format)
    if args.command == "authors":
        emit("authors", people=people)
        return {"command": "authors", "people": people}
    allow_multi = getattr(args, "allow_multi_author", False)
    if len(people) > 2 and not allow_multi:
        raise ValueError("작성자가 3명 이상입니다. 1:1 DM을 지정하거나 --multi-author / 병합 모드를 사용하세요.")
    target = resolve(people, args.target)
    enc = tiktoken.get_encoding(cfg.encoding)
    mask = masker(people, cfg.mask_terms)
    dry = args.command == "estimate"
    synthesis_only = getattr(args, "synthesis_only", False)
    goal = getattr(args, "goal", "occupation") or "occupation"
    custom_prompt = (getattr(args, "custom_prompt", "") or "").strip()
    if synthesis_only:
        for name in ("checkpoint.db", "evidence.jsonl", "analysis.json"):
            if not (args.out / name).is_file():
                raise ValueError(f"종합 전용 실행에 필요한 기존 파일이 없습니다: {name}")
    if not dry:
        prepare_out(args.out, args.input, args.config)
    settings = cfg.model_dump(exclude={"max_usd", "concurrency", "poll_seconds", "batch_size", "retries"})
    sig_parts = ["v1", file_hash(args.input), target, settings, args.mode, fixture]
    if goal != "occupation" or custom_prompt:
        sig_parts.extend(["goal-v1", goal, custom_prompt])
    signature = digest(sig_parts)
    with nullcontext() if dry else exclusive(args.out):
        s = Store("" if dry else args.out / "checkpoint.db", signature, cfg, enc, args.mode,
                  goal=goal, custom_prompt=custom_prompt)
        owns_client = False
        runner = None
        try:
            if synthesis_only:
                s.cache_only_phases = {"extract", "review"}
                n, unfinished = s.db.execute("""SELECT COUNT(*),COUNT(CASE WHEN state!='done' THEN 1 END)
                    FROM jobs WHERE phase='extract'""").fetchone()
                if not n or unfinished or s.db.execute("""SELECT 1 FROM jobs
                    WHERE phase='review' AND state!='done' LIMIT 1""").fetchone():
                    raise ValueError("추출·정제 캐시가 미완료 상태입니다. 추가 API 호출 없이 중단합니다.")
                guard_synthesis_jobs(s)
                backup = backup_previous(args.out, s)
                emit("backup", path=backup)
                emit("info", message=f"추출 캐시 {n}개 재사용 · 추출/정제 API 호출 차단")
            else:
                with s.db:
                    for rows in chunks(read_messages(args.input, cfg.txt_time_format), target, mask,
                                       enc, cfg.chunk_tokens, cfg.overlap):
                        if any(r["role"] == "target" for r in rows):
                            s.enqueue("extract", rows)
                est = estimate_summary(s)
                emit("estimate", **est)
            if dry:
                return {"command": "estimate", "estimate": est}
            if args.retry_uncertain:
                s.retry_unknown()
            with s.db:
                if args.retry_invalid:
                    s.db.execute("UPDATE jobs SET state='pending',batch=NULL WHERE state='invalid'")
                if args.confirm_unsubmitted:
                    changed = s.db.execute("UPDATE batches SET state='ready' WHERE tag=? AND state='submitting' AND remote IS NULL",
                                           (args.confirm_unsubmitted,)).rowcount
                    if not changed:
                        raise ValueError("해당 run_tag의 미확인 Batch를 찾을 수 없습니다.")

            def notify(label=""):
                counts = s.db.execute("SELECT COUNT(*),COUNT(CASE WHEN state='done' THEN 1 END) FROM jobs").fetchone()
                totals, held = s.totals()
                emit("progress", label=label or "요청", completed=counts[1], total=counts[0],
                     cost_usd=totals["cost"] / 1e6, reserved_usd=held / 1e6)

            class Pipeline(Runner):
                async def run(self, phase):
                    nonlocal owns_client
                    if synthesis_only and phase in {"extract", "review"}:
                        if s.db.execute("SELECT 1 FROM jobs WHERE phase=? AND state!='done' LIMIT 1", (phase,)).fetchone():
                            raise ValueError(f"{phase}: 미완료 캐시가 있습니다. API 호출 없이 중단합니다.")
                        return
                    if phase == "synthesis":
                        guard_synthesis_jobs(s)
                    pending = s.db.execute("SELECT 1 FROM jobs WHERE phase=? AND state!='done' LIMIT 1", (phase,)).fetchone()
                    active_batch = s.db.execute("""SELECT 1 FROM batches WHERE state!='finished' AND
                        EXISTS(SELECT 1 FROM jobs WHERE batch=tag AND phase=?) LIMIT 1""", (phase,)).fetchone()
                    if (pending or active_batch) and self.client is None:
                        load_dotenv(ROOT / ".env")
                        if not os.getenv("OPENAI_API_KEY"):
                            raise ValueError("OPENAI_API_KEY를 환경 변수 또는 프로젝트 .env에 설정하세요.")
                        self.client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"],
                                                  base_url="https://api.openai.com/v1", max_retries=0, timeout=180)
                        owns_client = True
                    notify({"extract": "근거 추출", "review": "근거 정제", "synthesis": "종합 분석"}[phase])
                    await super().run(phase)

            runner = Pipeline(s, client, notify)
            await runner.run("extract")
            audit = []
            raw, stats = refine(s, audit=audit)
            evidence, conflicts = await review(raw, runner, audit=audit)
            stats["review_excluded"] = len(raw) - len(evidence)
            if synthesis_only:
                saved = [json.loads(line) for line in (args.out / "evidence.jsonl").read_text(encoding="utf-8-sig").splitlines() if line.strip()]
                if saved != evidence:
                    raise ValueError("캐시에서 재구성한 근거와 기존 evidence.jsonl이 다릅니다. 종합 요청 없이 중단합니다.")
                emit("info", message=f"정제된 근거 {len(evidence)}건 일치 확인")
            else:
                atomic(args.out / "evidence.jsonl", (pack(e) + "\n" for e in evidence))
                atomic(args.out / "excluded.jsonl", (pack(e) + "\n" for e in audit))
            analysis = await synthesize(evidence, runner, conflicts, goal=goal)
            for c in conflicts:
                if c not in analysis["conflicts"]:
                    analysis["conflicts"].append(c)
            analysis["evidence_count"] = len(evidence)
            analysis["refinement"] = stats
            analysis["goal"] = goal
            if custom_prompt:
                analysis["custom_prompt"] = custom_prompt
            write_json(args.out / "analysis.json", analysis)
            label = "> 가상 대화와 고정된 모의 응답으로 생성한 예제입니다.\n\n" if fixture else ""
            atomic(args.out / "report.md", [label, report(analysis, evidence, goal=goal, custom_prompt=custom_prompt)])
            notify("완료")
            usage = {**s.usage(), "transport": "offline_fixture" if fixture else "openai"}
            emit("complete", status=analysis["status"], evidence_count=len(evidence),
                 excluded_count=len(audit), out_dir=args.out.resolve())
            return {
                "command": "analyze",
                "status": analysis["status"],
                "evidence_count": len(evidence),
                "excluded_count": len(audit),
                "out_dir": args.out.resolve(),
                "analysis": analysis,
                "usage": usage,
            }
        finally:
            try:
                if not dry:
                    write_json(args.out / "usage.json", {**s.usage(), "transport": "offline_fixture" if fixture else "openai"})
                if owns_client and runner is not None and runner.client is not None:
                    await runner.client.close()
            finally:
                s.db.close()
