# Discord Work Analysis (`dmwork`) `v0.1`

[English](README.en.md)

분석에 동의한 1:1 Discord DM 내보내기(JSON/TXT)에서 대상자의 업무 관련 발언을 추출·검증·종합해 한국어 보고서로 정리하는 Python CLI입니다. 모든 결론은 원문 인용과 근거 ID에 연결되며, 근거가 부족하면 **판단 불가**로 보고합니다.

> **Status: `v0.1` (CLI Engine)** — 현재 버전은 코어 분석 파이프라인(`dmwork`)과 체크포인트/예산 제어 CLI를 제공합니다.

---

## 핵심 기능

- **3단계 근거 기반 파이프라인**:
  1. **Extract** — `tiktoken` 기반 중첩 청킹(기본 12.5%)으로 문맥과 함께 업무 발언 인용 수집
  2. **Refine & Review** — 원문 오프셋·문자열 일치 검증, 중복 제거, 취미·농담·타인 경험 배제 및 상충 진술 탐지
  3. **Synthesize** — 검증된 근거 ID만을 인용해 직업군 가설·반대 근거·한계 도출 (`후보 제시` / `판단 불가`)
- **체크포인트 및 재개**: SQLite(`checkpoint.db`)에 요청 상태·중간 응답·Batch ID를 저장해 중단 후 재실행 및 `--synthesis-only` 재사용 지원
- **보수적 비용 제어**: 실행 전 토큰·USD 견적(`estimate`), 요청 전 상한 예약, `max_usd` 한도 차단, `normal` / `batch` API 모드 지원
- **로컬 프라이버시 보호**: 작성자 이름·별명·ID, URL, 이메일, 멘션, 전화번호 패턴 및 사용자 지정 `mask_terms` 로컬 마스킹, `store=false` 전송, `--consent` 명시 동의 필수

---

## 빠른 시작

### 1. 설치 (Python 3.11+)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

`.env`에 `OPENAI_API_KEY`를 설정합니다. (가상 대화 데모는 API 키 없이 실행 가능)

### 2. 오프라인 데모 확인

```powershell
.\.venv\Scripts\python.exe -m tests.demo
```

동봉된 가상 대화([`examples/sample.json`](examples/sample.json))와 모의 API로 전체 파이프라인을 실행해 `output/offline-example/report.md`를 생성합니다.

---

## CLI 사용법

```powershell
# 1) 참여자 목록 및 대상 ID 확인
.\.venv\Scripts\python.exe -m dmwork authors examples/sample.json

# 2) 로컬 토큰 및 예상 비용 견적
.\.venv\Scripts\python.exe -m dmwork estimate examples/sample.json --target 20002 --mode normal

# 3) 분석 실행 (동의 플래그 필수)
.\.venv\Scripts\python.exe -m dmwork analyze examples/sample.json --target 20002 --mode normal --consent --out output/my-dm

# Batch 모드 실행
.\.venv\Scripts\python.exe -m dmwork analyze examples/sample.txt --target "여울" --mode batch --consent --out output/my-batch
```

### 주요 옵션

| 옵션 | 설명 |
| --- | --- |
| `--config <path>` | 설정 파일 경로 (기본값: `config.toml`) |
| `--mode normal \| batch` | 일반 Responses API 또는 24h Batch API 선택 |
| `--out <dir>` | 결과 및 체크포인트 출력 디렉터리 (기본값: `output`) |
| `--consent` | 분석 및 외부 API 전송 동의 확인 (`analyze` 필수) |
| `--synthesis-only` | 완료된 추출·정제 캐시만 재사용해 종합 단계만 재실행 |
| `--retry-uncertain` | 연결 중단으로 상태가 불확실한 일반 요청 재시도 |
| `--retry-invalid` | 거절·잘림·스키마 오류 요청 재시도 |
| `--confirm-unsubmitted <RUN_TAG>` | 대시보드에서 미접수 확인된 Batch 재제출 |

---

## 설정 (`config.toml`)

`config.toml`에서 모델, 추론 강도(`effort`), 청크 크기, 동시성, 단가, `max_usd` 한도, 추가 마스킹 단어(`mask_terms`), TXT 날짜 형식(`txt_time_format`)을 조정합니다.

```toml
chunk_tokens = 6000
overlap = 0.125
synthesis_tokens = 32000
max_usd = 15.00
mask_terms = []
```

---

## 출력 파일

| 파일 | 설명 |
| --- | --- |
| `report.md` | 근거 ID와 원문 인용이 포함된 최종 한국어 분석 보고서 |
| `analysis.json` | 판정, 후보군, 배제 후보, 상충·취미 분석, 정제 통계 JSON |
| `evidence.jsonl` | 원문 검증을 통과한 근거 단위 레코드 |
| `usage.json` | 누적 토큰, 추정·확정 USD 비용, 요청 상태 요약 |
| `checkpoint.db` | 재개 및 캐시 재사용을 위한 SQLite 상태 저장소 |

---

## 프로젝트 구조

```text
dmwork/
├── __main__.py   # CLI 진입점, 파이프라인 오케스트레이션, 견적/재개 제어
├── core.py       # 설정 로더, Pydantic 출력 스키마, 시스템 프롬프트
├── ingest.py     # JSON/TXT 스트리밍 파서, PII 마스킹, 토큰 청킹
├── analysis.py   # 인용 검증, 중복 제거, 근거 ID 무결성 검사, 보고서 생성
├── remote.py     # Responses / Batch API 비동기 실행 및 재시도
└── store.py      # SQLite 체크포인트, 비용 예약/정산, 실행 잠금
```

---

## 주의사항

- 본 도구는 대화 속 **자기 서술의 검증과 정리**를 수행하며, 실제 경력이나 신원을 독립적으로 증명하지 않습니다.
- 실제 분석 전 반드시 대화 당사자의 동의를 확인하고, 민감한 개인정보·기관명은 `mask_terms`에 추가하세요.
- `.env`와 `output/`(체크포인트·보고서)에는 민감 정보가 포함될 수 있으므로 저장소에 커밋하지 마세요(`.gitignore` 기본 제외).
