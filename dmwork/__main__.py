import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path

from openai import OpenAIError
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn

from .core import INFERENCE_GOALS
from .engine import ROOT, prepare_out, run_pipeline


console = Console(markup=False)


def options():
    cli = argparse.ArgumentParser(description="동의받은 Discord 대화(DM·서버) 기반 추론 분석")
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("authors", "estimate", "analyze"):
        p = commands.add_parser(name)
        p.add_argument("input", type=Path)
        p.add_argument("--config", type=Path, default=ROOT / "config.toml")
        if name != "authors":
            p.add_argument("--target", required=True)
            p.add_argument("--mode", choices=("normal", "batch"), default="normal")
            p.add_argument("--multi-author", dest="allow_multi_author", action="store_true",
                           help="3명 이상이 참여한 서버 채널·병합 JSON 허용")
            p.add_argument("--goal", choices=tuple(INFERENCE_GOALS.keys()), default="occupation",
                           help="추론 목표 (기본값: occupation)")
            p.add_argument("--prompt", dest="custom_prompt", default="",
                           help="커스텀 추론 질문/지침 (--goal custom 또는 추가 초점)")
        if name == "analyze":
            p.add_argument("--out", type=Path, default=Path("output"))
            p.add_argument("--consent", required=True, action="store_true", help="대화 분석과 외부 전송 동의 확인")
            p.add_argument("--synthesis-only", action="store_true", help="완료된 추출·정제 캐시만 재사용하고 종합만 실행")
            p.add_argument("--retry-uncertain", action="store_true", help="불명확한 일반 요청의 중복 과금 가능성을 수락")
            p.add_argument("--retry-invalid", action="store_true", help="거절·잘림 등 과금된 불완전 응답 재시도")
            p.add_argument("--confirm-unsubmitted", metavar="RUN_TAG", help="서버에 접수되지 않았음을 확인한 Batch만 재제출")
    return cli.parse_args()


def _print_estimate(est):
    def fmt(value):
        return f"USD {value:.5f}"

    console.print(
        f"추출 {est['chunks']}청크 · 예상 입력 {est['input_tokens']:,}토큰 · 가정 출력 {est['assumed_output_tokens']:,}토큰"
        f" · 예상 {fmt(est['extract_usd'])} · 전체 추출 예약 상한 합계 {fmt(est['extract_cap_usd'])}"
    )
    console.print(
        f"정제·종합 가정 {est['downstream_calls']}회 · 입력 {est['downstream_input_tokens']:,}토큰"
        f" · 출력 {est['downstream_output_tokens']:,}토큰"
        f" · 예상 {fmt(est['downstream_usd'])} · 전체 예상 {fmt(est['total_usd'])}"
        f" · 실행 한도 USD {est['max_usd']:.2f}"
    )
    console.print("새 분석 기준 추정치입니다. 단계별 예약은 실제 입력과 최대 출력으로 다시 계산합니다.")


async def execute(args, *, client=None, fixture=False):
    """Run the CLI pipeline using Rich console and progress output."""
    if args.command != "analyze":
        def handle_simple(event):
            if event["type"] == "authors":
                for key, names in event["people"].items():
                    console.print(key, " / ".join(sorted(names - {key})))
            elif event["type"] == "estimate":
                _print_estimate(event)

        return await run_pipeline(args, client=client, fixture=fixture, on_event=handle_simple)

    with Progress(TextColumn("{task.description}"), BarColumn(), MofNCompleteColumn(), console=console) as progress:
        task = progress.add_task("준비", total=0)
        summary = {}

        def handle_event(event):
            kind = event["type"]
            if kind == "estimate":
                _print_estimate(event)
            elif kind == "backup":
                console.print(f"기존 결과 및 체크포인트 백업: {event['path']}")
            elif kind == "info":
                console.print(event["message"])
            elif kind == "progress":
                progress.update(
                    task,
                    completed=event["completed"],
                    total=event["total"],
                    description=f"{event['label']} · 누적 USD {event['cost_usd']:.5f} · 예약 {event['reserved_usd']:.5f}",
                )
            elif kind == "complete":
                summary.update(event)

        result = await run_pipeline(args, client=client, fixture=fixture, on_event=handle_event)
    if summary:
        console.print(f"결론 · {summary['status']} · 근거 {summary['evidence_count']}건 · {summary['out_dir']}")
    return result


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
