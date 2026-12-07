import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import tiktoken
from dotenv import load_dotenv
from openai import AsyncOpenAI, OpenAIError
from rich.console import Console
from rich.progress import Progress, TextColumn, BarColumn, MofNCompleteColumn

from .analysis import refine, report, review, synthesize
from .core import Config, digest, pack
from .ingest import chunks, masker, participants, read_messages, resolve
from .remote import Runner
from .store import Store, exclusive


ROOT = Path(__file__).resolve().parent.parent
console = Console(markup=False)
OUTPUTS = ("evidence.jsonl", "analysis.json", "report.md", "usage.json", "checkpoint.db", ".run.lock")


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def atomic(path, pieces):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.writelines(pieces)
    os.replace(tmp, path)


def write_json(path, value):
    atomic(path, [json.dumps(value, ensure_ascii=False, indent=2) + "\n"])


def options():
    cli = argparse.ArgumentParser(description="동의받은 Discord DM의 업무 발언 분석")
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("authors", "estimate", "analyze"):
        p = commands.add_parser(name)
        p.add_argument("input", type=Path)
        p.add_argument("--config", type=Path, default=ROOT / "config.toml")
        if name != "authors":
            p.add_argument("--target", required=True)
            p.add_argument("--mode", choices=("normal", "batch"), default="normal")
        if name == "analyze":
            p.add_argument("--out", type=Path, default=Path("output"))
            p.add_argument("--consent", required=True, action="store_true", help="대화 분석과 외부 전송 동의 확인")
            p.add_argument("--synthesis-only", action="store_true", help="완료된 추출·정제 캐시만 재사용하고 종합만 실행")
            p.add_argument("--retry-uncertain", action="store_true", help="불명확한 일반 요청의 중복 과금 가능성을 수락")
            p.add_argument("--retry-invalid", action="store_true", help="거절·잘림 등 과금된 불완전 응답 재시도")
            p.add_argument("--confirm-unsubmitted", metavar="RUN_TAG", help="서버에 접수되지 않았음을 확인한 Batch만 재제출")
    return cli.parse_args()


def prepare_out(directory, source, config):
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
    if not (directory / "checkpoint.db").exists() and any((directory/n).exists() for n in OUTPUTS[:4]):
        raise ValueError("기존 결과 파일이 있는 폴더입니다. 빈 --out을 지정하세요.")


def estimate(s):
    n, tokens, cost, cap = s.db.execute("""SELECT count(*),coalesce(sum(tokens),0),
        coalesce(sum(estimate),0),coalesce(sum(cap),0) FROM jobs WHERE phase='extract'""").fetchone()
    def fmt(value):
        return f"USD {value/1e6:.5f}"
    console.print(f"추출 {n}청크 · 예상 입력 {tokens:,}토큰 · 가정 출력 {n*(s.cfg.extract.output_tokens//4):,}토큰"
                  f" · 예상 {fmt(cost)} · 전체 추출 예약 상한 합계 {fmt(cap)}")
    # A planning scenario only. Actual evidence volume and number of reductions are unknown.
    input_guess = max(500, tokens // 8)
    groups_guess = max(1, (input_guess + s.cfg.synthesis_tokens - 1) // s.cfg.synthesis_tokens)
    calls = 2 * groups_guess + int(groups_guess > 1)
    downstream = s.cost("synthesis", input_guess * 2 + calls * 800, calls * (s.cfg.synthesis.output_tokens // 4))
    console.print(f"정제·종합 가정 {calls}회 · 입력 {input_guess*2+calls*800:,}토큰"
                  f" · 출력 {calls*(s.cfg.synthesis.output_tokens//4):,}토큰"
                  f" · 예상 {fmt(downstream)} · 전체 예상 {fmt(cost+downstream)}"
                  f" · 실행 한도 USD {s.cfg.max_usd:.2f}")
    console.print("새 분석 기준 추정치입니다. 단계별 예약은 실제 입력과 최대 출력으로 다시 계산합니다.")


def backup_previous(directory, store):
    backup = directory / ("backup-before-synthesis-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    backup.mkdir()
    with sqlite3.connect(backup / "checkpoint.db") as dest:
        store.db.backup(dest)
    for name in OUTPUTS[:4]:
        path = directory / name
        if path.is_file():
            shutil.copy2(path, backup / name)
    console.print(f"기존 결과 및 체크포인트 백업: {backup}")


def guard_synthesis_jobs(store):
    # Do not run unfinished legacy synthesis jobs with a different prompt/schema.
    for row in store.db.execute("SELECT id,data,state FROM jobs WHERE phase='synthesis' AND state!='done'"):
        if row["id"] != store.job_key("synthesis", json.loads(row["data"])):
            raise ValueError("이전 종합 작업이 미완료 상태입니다. 기존 실행을 확인하세요. 재제출하지 않습니다.")
    for row in store.db.execute("""SELECT j.id,j.data FROM jobs j JOIN batches b ON j.batch=b.tag
                                WHERE j.phase='synthesis' AND b.state!='finished'"""):
        if row["id"] != store.job_key("synthesis", json.loads(row["data"])):
            raise ValueError("이전 종합 Batch가 아직 완료 처리되지 않았습니다. 추가 요청을 보내지 않습니다.")


async def execute(args, *, client=None, fixture=False):
    cfg = Config.read(args.config)
    people = participants(args.input, cfg.txt_time_format)
    if args.command == "authors":
        for key, names in people.items():
            console.print(key, " / ".join(sorted(names - {key})))
        return
    if len(people) > 2:
        raise ValueError("작성자가 3명 이상입니다. 분석할 1:1 DM 내보내기를 지정하세요.")
    target = resolve(people, args.target)
    enc = tiktoken.get_encoding(cfg.encoding)
    mask = masker(people, cfg.mask_terms)
    dry = args.command == "estimate"
    synthesis_only = getattr(args, "synthesis_only", False)
    if synthesis_only:
        for name in ("checkpoint.db", "evidence.jsonl", "analysis.json"):
            if not (args.out / name).is_file():
                raise ValueError(f"종합 전용 실행에 필요한 기존 파일이 없습니다: {name}")
    if not dry:
        prepare_out(args.out, args.input, args.config)
    settings = cfg.model_dump(exclude={"max_usd", "concurrency", "poll_seconds", "batch_size", "retries"})
    signature = digest(["v1", file_hash(args.input), target, settings, args.mode, fixture])
    with nullcontext() if dry else exclusive(args.out):
        s = Store("" if dry else args.out/"checkpoint.db", signature, cfg, enc, args.mode)
        owns_client = False
        try:
            if synthesis_only:
                s.cache_only_phases = {"extract", "review"}
                n, unfinished = s.db.execute("""SELECT COUNT(*),COUNT(CASE WHEN state!='done' THEN 1 END)
                    FROM jobs WHERE phase='extract'""").fetchone()
                if not n or unfinished or s.db.execute("""SELECT 1 FROM jobs
                    WHERE phase='review' AND state!='done' LIMIT 1""").fetchone():
                    raise ValueError("추출·정제 캐시가 미완료 상태입니다. 추가 API 호출 없이 중단합니다.")
                guard_synthesis_jobs(s)
                backup_previous(args.out, s)
                console.print(f"추출 캐시 {n}개 재사용 · 추출/정제 API 호출 차단")
            else:
                with s.db:
                    for rows in chunks(read_messages(args.input, cfg.txt_time_format), target, mask,
                                       enc, cfg.chunk_tokens, cfg.overlap):
                        if any(r["role"] == "target" for r in rows):
                            s.enqueue("extract", rows)
                estimate(s)
            if dry:
                return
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
            # A fully cached run can regenerate the reports without a key.
            with Progress(TextColumn("{task.description}"), BarColumn(), MofNCompleteColumn(), console=console) as progress:
                task = progress.add_task("준비", total=0)
                def notify(label=""):
                    counts = s.db.execute("SELECT COUNT(*),COUNT(CASE WHEN state='done' THEN 1 END) FROM jobs").fetchone()
                    totals, held = s.totals()
                    label = label or "요청"
                    progress.update(task, completed=counts[1], total=counts[0],
                        description=f"{label} · 누적 USD {totals['cost']/1e6:.5f} · 예약 {held/1e6:.5f}")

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
                        notify({"extract":"근거 추출","review":"근거 정제","synthesis":"종합 분석"}[phase])
                        await super().run(phase)

                runner = Pipeline(s, client, notify)
                await runner.run("extract")
                raw, stats = refine(s)
                evidence, conflicts = await review(raw, runner)
                stats["review_excluded"] = len(raw) - len(evidence)
                if synthesis_only:
                    saved = [json.loads(line) for line in (args.out/"evidence.jsonl").read_text(encoding="utf-8-sig").splitlines() if line.strip()]
                    if saved != evidence:
                        raise ValueError("캐시에서 재구성한 근거와 기존 evidence.jsonl이 다릅니다. 종합 요청 없이 중단합니다.")
                    console.print(f"정제된 근거 {len(evidence)}건 일치 확인")
                else:
                    atomic(args.out/"evidence.jsonl", (pack(e)+"\n" for e in evidence))
                analysis = await synthesize(evidence, runner, conflicts)
                for c in conflicts:
                    if c not in analysis["conflicts"]:
                        analysis["conflicts"].append(c)
                analysis["evidence_count"] = len(evidence)
                analysis["refinement"] = stats
                write_json(args.out/"analysis.json", analysis)
                label = "> 가상 대화와 고정된 모의 응답으로 생성한 예제입니다.\n\n" if fixture else ""
                atomic(args.out/"report.md", [label, report(analysis, evidence)])
                notify("완료")
            console.print(f"결론 · {analysis['status']} · 근거 {len(evidence)}건 · {args.out.resolve()}")
        finally:
            try:
                if not dry:
                    write_json(args.out/"usage.json", {**s.usage(), "transport": "offline_fixture" if fixture else "openai"})
                if owns_client:
                    await runner.client.close()
            finally:
                s.db.close()


def main():
    try:
        asyncio.run(execute(options()))
    except KeyboardInterrupt:
        sys.exit("중단했습니다. 같은 명령으로 재개할 수 있습니다.")
    except OpenAIError as exc:
        sys.exit(f"OpenAI 오류 {type(exc).__name__} (HTTP {getattr(exc, 'status_code', '-')}). 체크포인트를 확인하세요.")
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
