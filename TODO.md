# TODO: 이어서 작업할 사람(또는 LLM)을 위한 기록

기록 시각: 2026-12-18 05:20. **이 문서보다 `git log`가 우선입니다.** 시작하기 전에 아래 "지금 상태 확인"을 먼저 실행하세요.

## 한눈에 보기

llmswitch는 여러 AI 도구(Hermes, omo, opencode2, omp, Claude Code)가 쓰는 모델을 한 곳에서 바꾸는 로컬 중계기입니다
(127.0.0.1:8791). 구현, 최종 수정, 실제 환경 확인이 끝났고 **마무리(4번)만 남았습니다.**

| 브랜치 | 내용 |
|---|---|
| `build-v1` | 구현과 최종 수정 전체. 지금 일하는 곳 |
| `main` | `build-v1`과 같음 |

## 먼저 읽을 것 (순서대로)

1. `README.md`: 무엇을 하고 어떻게 쓰는지
2. `docs/superpowers/plans/2026-12-17-llmswitch.md`: 승인된 계획. "Global Constraints"는 반드시 지킬 것
3. `docs/contracts.md`: 모듈 사이의 이름과 JSON 형식
4. `docs/verified/*.md`: 다섯 도구를 실제로 실행해 확인한 설정. 계획과 다르면 이쪽이 맞음
5. `docs/handoff/final-findings.md`: 고친 문제의 전체 목록과 결정(C 항목이 우선)

## 지금 상태 확인

```sh
git log --oneline main..build-v1
git status --short      # 저장하지 않은 수정이 있는지
```

저장하지 않은 수정이 있고 계속 바뀐다면 다른 작업자가 아직 일하는 중입니다. 같은 폴더를 동시에 고치지 마세요.

## 할 일

### 1. 최종 수정 마치기 (`task/final`)

A와 D의 번호는 `docs/handoff/final-findings.md`의 번호입니다.

- [x] A1 마지막 후보 모델은 남은 시간을 모두 쓴다 (`805cb97`)
- [x] A2 숫자나 코드 이름이 빠진 번역은 쓰지 않는다 (`42f0d03`)
- [x] A3 이 PC에 없는 도구는 실패가 아니라 건너뜀 (`8dea83f`)
- [x] A4 Hermes `.env`를 복사하지 않고, 복원하면 설치별 백업을 지운다 (`621d078`)
- [x] A5 thinking 끄기를 거절하는 서버에서도 번역된다 (`7df7463`)
- [x] A6 `llm check` 7번: "서버가 거절함"과 "계속 생각함"을 구분 (`7df7463`)
- [x] A7 번역 대기 시간을 기록하고 보여준다 (`4806a5f`)
- [x] A8 503 문구에 원래 맡은 모델 이름도 적는다 (`805cb97`)
- [x] A9 `llm` 명령을 설치하기 전에는 `uv run llm ...`으로 안내
- [x] A10 `llm restore`가 자동 시작 파일도 지운다
- [x] A11 번역 저장소의 오래된 질문을 지운다
- [x] A12 최근 1시간 번역 경고를 기록 500개가 아니라 전체에서 센다
- [x] A13 쓰지 않는 코드 삭제
- [x] B 작은 문제 12건 (잘못된 요청에 400으로 답하기, count_tokens 검사, 안내 문구, 회사 설정 안내 등)
- [x] D1 `llm translate --check` 11번 문장의 올바른 번역을 실패로 보지 않기. 9번은 계속 실패여야 함
- [x] D2 `llm test`의 hermes quick이 늘 "확인 못 함"이 되는 문제
- [x] D3, D4 README에 번역 지연, 번역 모델 선택, `claude-local` 작업자의 한계 적기
- [x] 전체 테스트와 세 가지 검사 (아래 명령)

A14~A16(구조 정리)은 **이번에 고치지 않기로** 했습니다.

### 2. 재검토

- [x] 수정한 사람이 아닌 검토자가 `git diff 878e54f..task/final`만 한 번 재검토
- [x] 심각한 문제만 고치고, 나머지는 이 문서의 "나중에" 목록에 남기기

### 3. 합치고 실제 환경에서 마지막 확인

- [x] `task/final`을 `build-v1`에 합치고 전체 테스트 다시 실행
- [x] README에 추가: Gemma(`quick`)는 Claude Code에서 파일 수정을 맡기에 맞지 않음. 권한이 거절된 명령을 끝없이 되풀이함
- [x] `llm stop` → `llm start`로 새 코드 적용 (실행 중인 중계기는 예전 코드를 계속 씀)
- [x] `llm check`(실패 0), `llm test`, `llm test --parallel 48`
- [x] `llm restore` 뒤 원래 설정과 같은지 확인. 원본 사본은 `.superpowers/sdd/orig/`, 해시는 `.superpowers/sdd/before.txt`, 비교 도구는 `.superpowers/sdd/snap.sh` (이 PC에만 있음)
- [x] 다시 `llm install` → `llm check`
- [x] 새 폴더에 복사해 `config.toml`의 ①~④만 바꾸고, OpenAI 방식만 되는 가짜 서버로 `llm check` 통과 확인
- [x] 인터넷 없이 쓰는 설치 묶음으로 처음부터 설치 (임시 폴더에서 연습)
- [x] 연습에서 나온 문제 고치기 (`cfa651b`, `6b2f3c5`)

### 4. 마무리

- [x] `build-v1`을 `main`에 합치고 푸시 (`ce3fcfb`)
- [ ] 아래 "결정한 것"과 "나중에"를 마지막 보고에 모두 적기
- [x] 끝난 작업 폴더와 로컬 브랜치 정리
- [x] 두 모델이 모두 실패해도 `lead`, `build`, `review`가 Gemma로 넘어가지 않게 함 (`fallback`에서 뺌). 대체를 끄는 방법(`fallback = []`)을 README에 적음
- [x] GitHub에 남은 `task/final` 브랜치 삭제
- [ ] 이 문서와 `docs/handoff/` 삭제. 회사 서버에서 확인하는 동안은 남겨 둠

## 명령

```sh
uv run --frozen python scripts/test-parallel.py              # 약 16초. 평소에는 이것을 씁니다
uv run --frozen python -m unittest discover -s tests -t .    # 약 100초
ruff check .
ruff format --check .
ty check
```

PC가 다른 일로 바쁘면 시간에 민감한 테스트가 실패할 수 있습니다. 조용할 때 다시 실행해 보세요.

## 반드시 지킬 것

- 키 값을 화면, 파일, 로그, 채팅에 절대 남기지 않는다. 환경 변수 이름만 쓴다.
- `~/.claude` 아래와 Claude Code 로그인은 건드리지 않는다.
- `D:\work\llmmanager`는 읽기만 한다. 저장하지 않은 사용자 수정이 있다.
- 실제 중계기(8791)와 설치된 도구 설정은 사용 중이다. 개발용 시험은 `LLMSWITCH_HOME`, `LLMSWITCH_CONFIG`를 임시 폴더로 바꾸고 다른 포트에서 한다.
- 이 저장소는 공개되어 있다. 회사 주소, 모델 서버 정보, 키를 커밋하지 않는다. `config.toml`은 git에서 제외되어 있다.
- 푸시는 사용자가 요청할 때만 한다.
- 사용자에게 보이는 글은 AI를 모르는 사람도 이해할 쉬운 한국어로, 코드와 주석과 커밋은 영어로 쓴다.
- 동작을 바꾸면 실패하는 테스트부터 쓴다. 의존성은 httpx, starlette, uvicorn 세 개만 쓴다.

## 실제로 확인한 것 (DeepInfra, 2026-12-17)

| 시험 | 결과 |
|---|---|
| `llm install` 뒤 `llm check` | 16개 모두 정상 |
| `llm test` | 19개 중 18개 정상, 1개 확인 못 함(D2) |
| 동시 24개, 48개 | 모두 성공 |
| Hermes가 세 작업자에게 병렬로 맡기고 도중에 모델 변경 | 성공, 오류 없음 |
| 5분 30초 걸리는 작업 4개를 동시에 | 네 결과 모두 돌아옴 |
| omo를 중계기 밖으로 연결 | 화면, check, test가 모두 감지 |
| `anthropic = "convert"`의 Claude Code | lead, review 성공. quick(Gemma)은 반복에 빠짐. 변환된 요청은 정확했음 |
| 검토 모델, 번역 모델 비교 | `docs/research/2026-12-17-live-comparisons.md` |
| 중계기 속도 | `docs/research/2026-12-17-relay-speed.md` |
| 모델별로 실제로 통하는 추론 강도 | `docs/research/2026-12-22-thinking-levels.md` |
| 역할별 최대 입력 길이와 대화 압축 | `docs/research/2026-12-23-context-and-compaction.md` |

2026-12-18에 다시 확인한 것:

| 시험 | 결과 |
|---|---|
| `llm restore` | 설정 파일이 첫 설치 전과 모두 같음 |
| 다시 `llm install` → `llm check` | 첫 설치 때와 같은 파일, 17개 모두 정상 |
| `llm test` | 19개 모두 정상. 단, Hermes는 아래 문제를 피해서 시험함 |
| 테스트 시간 | 45초 → 약 16초(동시에), 258초 → 약 100초(차례로). 49개 모듈의 커버리지 손실 없음 |

**이 PC의 Hermes 문제 (llmswitch와 무관):** `hermes`는 Python 3.14로 실행되지만 `%APPDATA%\uv\tools\hermes-agent`의
3.13용 부품을 불러옵니다. 그래서 gateway가 HTTP 500을 내고 질문이 나가지 않습니다. `hermes pm repair`로는 고쳐지지 않았습니다.
`%LOCALAPPDATA%\hermes\installs\*\environments\*\venv`의 Python으로 gateway를 띄우면 그동안은 정상입니다.

아직 확인하지 못한 것: 실제 회사 서버, Python이 전혀 없는 PC에서의 오프라인 설치.

## 결정한 것 (이유 / 틀렸을 때의 비용)

- Python 유지 / 실측으로 충분 / 서버가 초당 약 19,000토큰을 넘게 보내면 `exchange.py`를 다시 써야 함
- `docs/verified`가 계획의 설정 표보다 우선 / 설치된 버전에서 실측 / 다른 버전에서는 틀릴 수 있음
- Claude Code의 Explore는 `lead`를 씀 / 강제로 바꾸면 작은 호출도 `quick`에서 벗어남 / lead 사용량 증가
- 모델마다 작업 24개에 lead 몫 2개를 추가 / 작업이 몰려도 lead가 막히지 않음 / 모델마다 최대 2개 더 보냄
- `sniffio`를 설치하지 않고 "없음"으로 표시 / 의존성 세 개 제한 / httpcore가 바뀌면 한 곳 수정
- A14~A16은 지금 고치지 않음 / 사용 직전의 큰 정리는 위험 / 다음 모델 변경 때 네 곳을 고칠 수 있음
- 중계기에 자체 비밀번호 없음 / 이 PC에서만 접속 가능 / 같은 사용자의 다른 프로그램도 쓸 수 있음
- 첫 글자 제한 75초, 전체 240초 유지 / 반대되는 측정 없음 / `config.toml`에서 한 줄씩 수정
- `claude-local` 작업자는 파일 수정과 확인 명령만 허용, 커밋은 Hermes가 함 / 가장 안전했던 방식 / 다른 명령이 필요한 일은 omo, opencode, omp에 맡겨야 함
- 대화 압축은 역할 `compact`가 맡고 번역하지 않음 / 전체를 번역하면 40번 주고받은 대화에 28초가 걸렸고, 도구가 영어 제목을 찾음 / 요약이 영어로 남을 수 있음
- omo는 압축을 62%에서 시작 / 더 늦으면 omo가 오래된 대화를 말없이 버림 / 1M의 약 61만 토큰까지만 씀
- 번역 기본 모델은 Gemma, 검토 기본 모델은 Inkling / 비교 시험 결과 / Inkling이 빠르면 번역도 Inkling이 더 정확함

## 나중에

- 다른 모델이 대신 답했을 때 원래 모델이 왜 답하지 못했는지 기록에 남지 않음
- 문단이 25만 개인 4MB 메시지 하나를 번역하려고 살피는 데 5초가 걸리고, 그동안 중계기가 다른 요청을 처리하지 못함
- 도구에 알려 주는 길이는 `llm set`으로 고른 모델이 아니라 프리셋의 모델로 정함. 짧은 모델을 고르면 경고만 함
- A14 모델 요청을 만드는 코드가 네 곳에 나뉘어 있음
- A15 같은 작은 로직이 여러 파일에 복사되어 있음
- A16 `tools/miniyaml.py`: 직접 만든 YAML 처리. 도구 버전마다 시험 파일을 추가하면 좋음
- omo가 Windows에서 보조 프로그램(lsp daemon)을 남겨, 지운 작업 폴더가 빈 채로 남을 수 있음
- 요청 취소 처리는 일반 HTTP로만 시험함. TLS나 프록시를 거치는 경우는 시험하지 않음
- 번역을 기다리는 동안 도구가 연결을 끊으면 그 요청의 번역 대기 시간은 기록되지 않음
- `cache.sqlite3`가 손상되면 같은 경고가 날마다 기록될 수 있음
- `-10% 할인 적용`, `-10:30 회의`, `-3~5개`처럼 빈칸 없이 빼기로 시작하는 목록은 번역하지 않고 원문을 보냄
- `llm install --dry-run`은 바뀔 것이 없어도 Hermes를 늘 "바꿈"으로 표시함
- `total_wait_s`를 바꾼 뒤 Hermes를 다시 설치해야 한다는 것을 `llm status`가 알려주지 않음
- 백업 폴더 이름의 시각이 한국 시각이 아니라 세계 표준시(UTC)임
- `llm restore`가 지운 파일도 "되돌린 파일"로 표시함
- 설치 기록이 손상되었을 때 `llm check` 14번이 11번보다 먼저 할 일처럼 `llm install`을 안내함
