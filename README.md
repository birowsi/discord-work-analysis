# Discord Work Analysis (`dmwork`) `v0.2`

[English](README.en.md)

동의받은 Discord DM 및 서버 채팅 내보내기(JSON/TXT)에서 대상자의 발언을 추출·검증·종합해 한국어 보고서로 정리하는 분석 엔진 및 NiceGUI 스튜디오(`Discord Analysis Studio`)입니다. 모든 결론은 검증된 원문 인용과 근거 ID에 연결되며, 근거가 부족하면 **판단 불가**로 보고합니다.

---

## 핵심 기능

- **NiceGUI `Discord Analysis Studio`**: 대시보드 · 데이터 관리 · 분석 실행 · 근거 탐색 · 작업 기록 · 설정(다크모드, 한/영 전환)
- **다중 DM + 서버 JSON 병합**: 여러 DiscordChatExporter 파일을 시간순 병합·중복 제거하고, 서버 채널에서는 대상자 발언 전후 문맥 윈도우(`context_window`)를 유지해 토큰을 절감
- **확장 가능한 추론 목표**: 기본 **직업·업무 추론** 외에도 기술·전공, 관심사·성향, 생활 패턴, **커스텀 자유 주제 추론**(`--goal`, `--prompt`) 지원
- **3단계 근거 검증 & 감사 로그**:
  1. **Extract** — `tiktoken` 중첩 청킹으로 문맥과 함께 인용 수집
  2. **Refine & Review** — 원문 오프셋 검증, 중복 제거, 취미·농담 배제 및 제외 사유(`excluded.jsonl`) 기록
  3. **Synthesize** — 검증된 근거 ID만을 인용해 가설·반대 근거·한계 도출 (`후보 제시` / `판단 불가`)
- **체크포인트 & 비용 제어**: SQLite(`checkpoint.db`) 기반 중단 재개, `--synthesis-only` 캐시 재사용, `estimate` 견적, `max_usd` 한도 차단, `normal` / `batch` 모드
- **로컬 프라이버시 보호**: 이름·별명·ID·URL·이메일·멘션·전화번호 및 `mask_terms` 로컬 마스킹, `store=false`, `--consent` 필수

---

## 빠른 시작

### 1. 설치 (Python 3.11+)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

`.env`에 `OPENAI_API_KEY`를 설정합니다. (오프라인 데모·UI 탐색은 키 없이 실행 가능)

### 2. NiceGUI 스튜디오 실행

```powershell
.\.venv\Scripts\python.exe -m dmwork.studio
```

브라우저에서 프로젝트 생성 → 다중 서버/DM JSON 추가·병합 → 마스킹 미리보기 → 추론 목표 선택 및 실행 → 근거·제외 사유 탐색까지 한 번에 진행할 수 있습니다.

### 3. 오프라인 데모 & 테스트

```powershell
.\.venv\Scripts\python.exe -m tests.demo
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## CLI 사용법

```powershell
# 1) 참여자 목록 확인
.\.venv\Scripts\python.exe -m dmwork authors examples/sample.json

# 2) 로컬 토큰 및 예상 비용 견적
.\.venv\Scripts\python.exe -m dmwork estimate examples/sample.json --target 20002 --mode normal

# 3) 직업 추론 분석 실행 (--consent 필수)
.\.venv\Scripts\python.exe -m dmwork analyze examples/sample.json --target 20002 --mode normal --consent --out output/my-dm

# 4) 서버/병합 JSON + 커스텀 추론 실행
.\.venv\Scripts\python.exe -m dmwork analyze merged.json --target "여울" --multi-author --goal custom --prompt "기술 스택과 관심사를 추론해줘" --consent --out output/my-custom
```

### 주요 옵션

| 옵션 | 설명 |
| --- | --- |
| `--config <path>` | 설정 파일 경로 (기본값: `config.toml`) |
| `--mode normal \| batch` | 일반 Responses API 또는 24h Batch API 선택 |
| `--multi-author` | 3명 이상이 참여한 서버/병합 JSON 분석 허용 |
| `--goal` | 추론 목표 (`occupation`, `skills`, `interests`, `lifestyle`, `custom`) |
| `--prompt <text>` | 커스텀 추론 질문 또는 추가 초점 |
| `--out <dir>` | 결과 및 체크포인트 출력 디렉터리 (기본값: `output`) |
| `--consent` | 분석 및 외부 API 전송 동의 확인 (`analyze` 필수) |
| `--synthesis-only` | 완료된 추출·정제 캐시만 재사용해 종합 단계만 재실행 |
| `--retry-uncertain` / `--retry-invalid` | 불확실 요청 또는 불완전 응답 재시도 |
| `--confirm-unsubmitted <RUN_TAG>` | 미접수 확인된 Batch 재제출 |

---

## 출력 파일

| 파일 | 설명 |
| --- | --- |
| `report.md` | 근거 ID와 원문 인용이 포함된 최종 한국어 보고서 |
| `analysis.json` | 판정, 후보군, 배제 후보, 상충·취미 분석, 정제 통계 JSON |
| `evidence.jsonl` | 원문 검증을 통과한 근거 단위 레코드 |
| `excluded.jsonl` | 정제(`refine`) 및 검토(`review`) 단계에서 제외된 항목과 사유 |
| `usage.json` | 누적 토큰, 추정·확정 USD 비용, 요청 상태 요약 |
| `checkpoint.db` | 재개 및 캐시 재사용을 위한 SQLite 상태 저장소 |

---

## 프로젝트 구조

```text
dmwork/
├── __main__.py   # CLI 진입점 및 Rich 진행률 출력
├── engine.py     # 이벤트 콜백 기반 비동기 파이프라인 엔진
├── studio.py     # NiceGUI Discord Analysis Studio (6개 탭)
├── projects.py   # 다중 프로젝트 워크스페이스 및 실행 결과 관리
├── merger.py     # 다중 Discord JSON/TXT 병합 및 서버 문맥 필터링
├── core.py       # 설정, Pydantic 스키마, 추론 목표별 프롬프트 빌더
├── ingest.py     # JSON/TXT 스트리밍 파서, PII 마스킹, 토큰 청킹
├── analysis.py   # 인용 검증, 제외 감사, 근거 무결성 검사, 보고서 생성
├── remote.py     # Responses / Batch API 비동기 실행 및 재시도
└── store.py      # SQLite 체크포인트, 비용 예약/정산, 실행 잠금
```

---

## 주의사항

- 본 도구는 대화 속 자기 서술의 검증과 정리를 수행하며, 실제 경력이나 신원을 독립적으로 증명하지 않습니다.
- 실제 분석 전 반드시 당사자 동의를 확인하고, 민감한 개인정보·기관명은 `mask_terms`에 추가하세요.
- `.env`, `output/`, `projects/`에는 민감 정보가 포함될 수 있으므로 저장소에 커밋하지 마세요(`.gitignore` 기본 제외).
