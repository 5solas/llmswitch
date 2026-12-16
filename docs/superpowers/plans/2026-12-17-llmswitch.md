# llmswitch 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 다섯 도구가 고정된 이름만 부르고, 실제 모델은 실행 중에도 한 곳에서 바꾸는 로컬 중계기 `D:\work\llmswitch`를 만든다.

**Architecture:** 도구 → `127.0.0.1:8791` 중계기 → DeepInfra 또는 회사 서버. 중계기가 역할별 모델 선택, 한국어 질문의 영어 변환, 동시 요청 제한, 장애 시 대체, 기록을 맡는다. 도구 설정은 `config.toml` 하나에서 생성한다.

**Tech Stack:** Python 3.14, uv, httpx, starlette, uvicorn, unittest, ruff, ty

**Spec:** 아래 "설계" 절. Task 1에서 이 문서를 `docs/superpowers/plans/2026-12-17-llmswitch.md`로 저장소에 넣는다.

---

## Context

- 회사에서 쓸 수 있는 오픈 웨이트 모델이 자주 바뀌고, Inkling은 날에 따라 너무 느려 주력 모델을 즉시 바꿔야 한다.
- 지금은 모델 이름과 주소가 도구마다 흩어져 있다. Hermes 파일 하나에만 각각 7곳이다.
- 집에서는 DeepInfra로 똑같이 시험하고, 회사에서는 몇 항목만 고쳐 바로 써야 한다.
- AI를 잘 모르는 사람도 빠뜨린 설정과 고치는 방법을 알 수 있어야 한다.

## 설계

### 사용자가 정한 것
- PC 안의 중계기 방식, 새 프로젝트 `D:\work\llmswitch`
- `llmmanager`의 핵심인 **영어로 변환해 질문하기**를 포함
- 세 모델은 주력이 바뀌어도 항상 사용 가능. 시간대 자동 전환은 없음
- 병렬 24개 이상. 역할별 라우팅을 눈으로 확인
- 이 PC의 Hermes·omo·opencode2 설정은 백업 후 교체. Claude Code 로그인과 설정은 건드리지 않음
- 회사에서는 provider, endpoint URL, thinking level, context max length 정도만 수정

### 회사에서 고치는 파일: `config.toml`

```toml
# ───────── 회사에서 고치는 곳 ─────────
provider = "deepinfra"                      # ① 회사에서는 "company"

[providers.company]
base_url = "http://CHANGE-ME:8000/v1"       # ② /v1까지 그대로
api_key_env = "LLMSWITCH_COMPANY_KEY"       #    키는 여기 적지 않고 이 이름의 환경 변수에 넣는다
anthropic = "auto"                          #    Claude Code용. auto | native | convert

[models.nemotron]
model_id = "nvidia/NVIDIA-Nemotron-3.5-Super-VL"
thinking = "high"                           # ③ off | low | medium | high | default
context = 262144                            # ④ 최대 입력 길이
translate = true                            #    한국어 질문을 영어로 바꿔 보낼 모델에만 적는다

[models.gemma]
model_id = "google/gemma-4-26B-A4B-it"
thinking = "off"
context = 262144

[models.inkling]
model_id = "thinkingmachines/Inkling-2-Small"
thinking = "high"
context = 262144

# ───────── 보통은 그대로 두는 곳 ─────────
[providers.deepinfra]
base_url = "https://api.deepinfra.com/v1/openai"
anthropic_url = "https://api.deepinfra.com/anthropic/v1"
api_key_env = "DEEPINFRA_API_KEY"
anthropic = "native"

[presets.inkling]
lead = "inkling"
build = "nemotron"
quick = "gemma"
review = "inkling"

[presets.nemotron]
lead = "nemotron"
build = "nemotron"
quick = "gemma"
review = "inkling"                          # 호출이 적어 느려도 영향이 작다. 무응답이면 nemotron

[presets.no-inkling]                        # Inkling을 전혀 못 쓸 때
lead = "nemotron"
build = "nemotron"
quick = "gemma"
review = "nemotron"

[routing]
default_preset = "nemotron"
fallback = ["nemotron", "inkling", "gemma"]
first_output_timeout_s = 75                 # 이 시간 안에 첫 출력이 없으면 다음 모델로
total_wait_s = 240                          # 대기와 모든 시도를 합친 한도

[limits]
parallel = 24                               # 모델마다 동시에 보내는 요청 수
lead_extra = 2                              # 작업이 몰려도 lead가 쓸 추가 자리

[translation]                               # translate = true인 모델에만 적용
translator = "gemma"                        # 번역을 맡는 모델
answer_korean = true
```

- 모델별 선택 항목: `provider`(생략 시 ①), `output`(16384), `thinking_style`(`effort` 또는 `template`, 기본 `effort`), `translate`(기본 false), `parallel`(생략 시 공통값), `sampling`. 번역을 맡는 모델에 `translate = true`를 적으면 설정 오류로 알린다.
- 새 모델은 `[models.이름]` 한 묶음을 추가하고 프리셋에서 고른다. 기존 세 모델은 지우기 전까지 남는다.
- 파일을 저장하면 다음 요청부터 적용한다. 내용이 잘못됐으면 이전 설정을 유지하고 화면에 이유를 보인다. `context`나 모델 목록이 바뀌면 `llm install`을 다시 하라고 알린다.
- DeepInfra에서 Inkling은 100만 토큰까지 받지만, 사용자가 말한 대로 세 모델 모두 262144로 둔다. 도구에는 `가장 작은 context − 가장 큰 output − 5%`(약 23만)를 알려준다. 모델마다 토큰 계산이 조금씩 달라 여유가 필요하다.
- 실행 중 바꾼 값(`state.json`)이 `config.toml`보다 우선한다. 둘이 다르면 화면에 표시하고 `llm use 프리셋`으로 다시 맞춘다.

### 이름 7개

| 종류 | 이름 | 동작 |
|---|---|---|
| 역할 | `lead` `build` `quick` `review` | 현재 지정된 모델로 감. 무응답이면 다음 모델로 대체 |
| 모델 | `nemotron` `gemma` `inkling` | 항상 그 모델로만 감. 몰래 바꾸지 않고 실패하면 오류 |

| 도구 | 주소(`http://127.0.0.1:8791` 뒤) | 역할 배치 |
|---|---|---|
| Hermes | `/hermes/v1` | 본체 `lead`, 위임 `build`, 보조 `quick`, 이미지 `build` |
| omo | `/omo/v1` | `architect ultrabrain deep-high artistry plan-consultant`=`lead`, `plan-reviewer`=`review`, `quick writing git explore librarian`=`quick`, 나머지=`build` |
| opencode2 | `/opencode/v1` | `build general`=`build`, `plan`=`lead`, `explore title compaction summary`=`quick`, 추가 하위 에이전트 `reviewer`=`review` |
| omp | `/omp/v1` | `default task`=`build`, `slow plan`=`lead`, `smol commit tiny`=`quick`, `advisor`=`review` |
| Claude Code | `/claude` (`/v1`은 스스로 붙임) | opus·fable=`lead`, sonnet·하위 에이전트=`build`, haiku=`quick` |

도구는 주소의 첫 단어로 구분한다. 별도 로컬 키는 필요 없다.

### 대기와 대체
- 동시 요청 상한은 **모델별**로 둔다. Nemotron이 가득 차도 Gemma로 가는 짧은 요청은 바로 처리된다. 작업자는 모델마다 24개까지 동시에 돌고, `lead`용 2자리는 여기에 따로 더한다.
- 모델이 첫 출력을 내기 전에는 도구에 응답을 시작하지 않는다. 그래야 다른 모델로 안전하게 넘기고 원래 오류 코드를 그대로 전할 수 있다.
- 240초 안에 시작하지 못하면 503과 `Retry-After: 10`을 돌려준다. omo는 300초, opencode2는 5분, Claude Code는 10분까지 기다린다는 문서 값에 맞췄다.

### 영어 변환
- **전역 기능이 아니라 모델별 기능이다.** `translate = true`인 모델로 보낼 때만 작동하며 기본은 Nemotron뿐이다. 나머지 모델은 한국어 원문을 그대로 받고 답변도 검사하지 않는다. 역할이 아니라 실제로 보낼 모델을 기준으로 정하므로, Nemotron에서 Inkling으로 대체되면 Inkling에는 원문을 보낸다.
- `llmmanager` 커밋 `c9d53dc`의 `translate` 모듈을 가져온다. 최신 한국어 사용자 메시지를 Gemma로 영어로 바꿔 보내고, 코드·경로·URL·도구 결과는 그대로 둔다.
- 같은 문장은 캐시된 번역을 쓴다. 번역이 실패하면 원문을 보낸다.
- 한국어로 물으면 한국어로 답하게 지시하고, OpenAI 방식에서 답이 영어로 나오면 한국어로 바꾼다. Claude Code 방식은 지시만 넣는다.
- 메시지 맨 앞의 `!en `은 그 턴만 영어 답을 받는다. 화면과 명령에서 모델별로 켜고 끌 수 있다.
- Hermes는 작업자에게 영어로 지시한다. 그래서 작업자끼리는 번역 비용이 들지 않는다.

### 검토 모델
Nemotron이 쓴 코드를 더 작은 Gemma가 검토하면 놓치는 것이 많을 수 있다. 그래서 `review`의 기본값은 두 프리셋 모두 Inkling이다. 크기만으로 검토 능력을 단정할 수 없으므로 Task 11에서 일부러 넣은 오류를 세 모델이 얼마나 찾는지 비교해 최종 기본값을 정한다. 어떤 모델이든 테스트 실행 결과를 먼저 보고 검토한다.

### 변환이 잘 전달되는지 확인
1. **보낸 내용으로 판정:** 번역기의 성공 보고를 믿지 않고, 서버로 보내는 최종 본문에서 번역하기로 한 구간이 실제로 영어인지 다시 검사한다. 코드나 한글 비율이 낮아 일부러 남긴 구간은 `건너뜀`으로 따로 표시해 거짓 경고를 막는다. 다른 모델과 나눈 이전 대화처럼 번역되지 않은 과거 질문의 수도 보여준다.
2. **요청마다 결과와 이유 표시:** `변환됨` `캐시 사용` `한국어 없음` `이 모델은 변환 안 함` `대상 아님` `실패 → 원문 전달` `한국어 남음`. 마지막 두 가지는 화면 위쪽에 경고한다.
3. **원문과 영어 비교:** 화면의 "변환" 탭에서 최근 50건을 나란히 보여준다. 메모리에만 두고 중계기를 끄면 사라진다.
4. **품질 점검:** `llm translate --check`가 부정("고치지 마"), 범위("이 파일만"), 숫자, 경로가 든 고정 문장 20개를 변환해 규칙으로 검사하고, Nemotron이 다시 한국어로 옮긴 결과를 나란히 보여준다. 의미가 맞는지는 사람이 최종 확인한다.

### 중계기를 우회하는 요청 감지
1. **설정 전수 검사(주 수단):** 각 도구 설정에 있는 모든 모델과 주소를 나열해 전부 중계기를 가리키는지 확인한다. `OPENAI_BASE_URL`과 `ANTHROPIC_BASE_URL`도 본다. 화면과 `llm check`에 표시한다.
2. **실제 호출 확인:** `llm test`가 도구마다 역할별로 고유한 문구를 보내고 중계기 기록과 맞춰 본다. 도구는 답했는데 기록이 없으면 "우회"로 판정한다.
3. **확인 범위 표시:** "확인됨"과 "아직 확인 안 됨"을 나눠 보여준다. 한 번 성공했다고 모든 경로가 안전하다고 표시하지 않는다.
4. **예방:** 회사 키는 중계기만 아는 환경 변수 이름(`LLMSWITCH_COMPANY_KEY`)에 넣는다. 도구가 직접 연결하면 인증에서 막힌다. 키가 필요 없는 서버에는 효과가 없다.

### 화면과 명령
`http://127.0.0.1:8791/`에서 역할별 모델 선택, 프리셋 버튼, 동시 요청 상한, 모델별 변환 켜기/끄기, 모델별 첫 응답 시간, 진행·대기 수, 최근 요청(도구 → 역할 → 실제 모델 → 대체 여부)을 보여준다. 최근 1시간 요청이 0건인 역할도 표시한다. 질문과 답변 본문은 기록 파일에 남기지 않는다. "변환" 탭의 최근 50건만 메모리에 둔다. 번역 캐시에는 번역한 문장이 저장되며 `llm cache clear`로 지운다.

명령: `llm start|stop|status|open`, `use 프리셋`, `set 역할 모델`, `limit 모델 N`, `translation 모델 on|off`, `translate 문장`, `translate --check`, `cache clear`, `models`, `check`, `test [--parallel N]`, `install [--dry-run]`, `restore`, `autostart on|off`

`llm models`는 서버의 모델 목록과 `config.toml`을 비교해 새로 생긴 모델, 사라진 모델, 추가할 설정 묶음을 보여준다. 모델 변경 공지가 왔을 때 가장 먼저 실행한다.

### 범위 밖
프로세스별 연결 감시(놓치거나 잘못 잡는 경우가 많음), 사용량 일일 보고서, 새 모델 자동 채점(1차 사용 후 판단), 원격 접속, 여러 사용자, 시간대 자동 전환, 도구가 고른 역할의 적절성 자동 판단, `llmmanager` 수정.

## Global Constraints

- Python `>=3.14`(가져온 코드가 3.14 문법 사용), 의존성은 `httpx>=0.28`, `starlette>=0.47`, `uvicorn>=0.35`만.
- `127.0.0.1`에만 바인딩하고 포트는 8791(8790은 llmmanager 프록시가 사용).
- API 키 값은 파일, 로그, 화면, 명령 출력에 남기지 않는다. 환경 변수 이름만 적는다. 키를 프로세스 환경에서 못 찾으면 Windows의 사용자·시스템 환경 변수에서 다시 읽는다.
- 사용자에게 보이는 문구는 한국어, 코드와 주석은 영어. 문자열 서식은 가져온 코드에 맞춰 `%` 사용.
- 모델 주소는 `Origin` 헤더가 있는 요청을 거부하고 `application/json`만 받는다. 모르는 경로는 서버로 넘기지 않고 바로 404를 준다.
- 실행 파일은 `PYTHONUTF8=1`을 설정한다.
- 사용자 파일은 쓰기 전에 반드시 백업한다. `~/.claude` 아래는 절대 쓰지 않는다.
- 커밋 전 네 가지 모두 통과: `uv run --frozen python -m unittest discover -s tests -t .`, `ruff check .`, `ruff format --check .`, `ty check`.
- 단위 시험은 가짜 서버와 임시 홈 폴더만 사용한다. 실제 서버는 Task 11에서만 부른다.

## Review Focus

1. 회사 프록시(`HTTP_PROXY`)가 있어 도구가 `127.0.0.1` 요청까지 프록시로 보냄 → `check`가 `NO_PROXY` 설정 명령을 안내 (Task 10)
2. 답변이 나오던 중 모델이 끊김 → 다른 모델 답을 이어 붙이지 않고 오류로 끝냄 (Task 3)
3. 대기하던 요청의 도구가 종료됨 → 자리가 반드시 반환됨 (Task 2)
4. `config.toml`을 저장하다 문법이 틀림 → 진행 중인 작업은 이전 설정으로 계속 (Task 3)
5. `install`을 두 번 실행한 뒤 `restore` → 첫 설치 전 원본으로 돌아감 (Task 8)

## 심층 검토에서 바뀐 것

Fable 5.2가 계획을 실제 코드와 문서에 대조했고, 주요 지적은 원본에서 다시 확인했다. 크게 바뀐 것은 모델별 동시 요청 상한, 첫 출력 전 응답 보류, omo 설정 교체 방식, 도구 설치를 맨 앞으로 옮긴 순서, 회사 서버 흉내 시험이다.

## 파일 구성

```
D:\work\llmswitch\
  config.example.toml  config.toml(커밋 제외)  pyproject.toml  uv.lock  README.md
  llmswitch\
    config.py state.py router.py health.py limiter.py thinking.py records.py
    server.py            요청 하나의 처리 순서
    control.py web\index.html
    translate\           llmmanager에서 가져옴 (hangul mask messages answer cache translator common sse)
    anthropic\           view.py(번역용 변환)  convert.py(OpenAI 형식 변환)
    install\             llmmanager에서 가져옴 (backup jsonmerge manifest hermesset jsonc proc) + apply.py
    tools\               hermes.py omo.py opencode.py omp.py claude.py
    cli.py daemon.py check.py livetest.py
    assets\hermes\delegate-cli\SKILL.md
  scripts\make-offline-bundle.py
  docs\company-setup.md
  tests\
```

---

### Task 0: 도구 설치와 실제 옵션 확인

- [ ] `bun install -g --trust @opencode/cli@2.5.1`로 opencode 복구(안 되면 npm으로 설치), `bun install -g @oh-my-pi/pi-coding-agent@19.7.0`으로 omp 설치. 각각 `--version` 확인
- [ ] 임시 홈 폴더에서 네 작업자 명령의 `--help`와 최소 설정을 확인하고 Task 8·9 표의 키와 옵션을 확정한다. 특히 `opencode.json`과 `opencode.jsonc`의 우선순위, `title`·`compaction`의 모델 지정, omp `modelRoles`
- [ ] 결과를 `docs/verified-tool-settings.md`에 버전과 함께 기록. 확인하지 못한 키는 설치하지 않고 사용자에게 알린다

---

### Task 1: 저장소, 가져온 코드, 설정 파일

**Files:** Create `pyproject.toml`, `.gitignore`, `config.example.toml`, `llmswitch/config.py`, `llmswitch/translate/*`, `llmswitch/install/*`, `tests/test_config.py`. Copy with `git -C D:/work/llmmanager show c9d53dc:<path>` (작업 폴더에는 커밋 안 된 변경이 있으므로 파일을 직접 복사하지 않는다).

**Interfaces — Produces:**
```python
ROLES = ("lead", "build", "quick", "review")
class Provider: name; base_url; anthropic_url; anthropic; api_key_env
class ModelSpec: name; provider: Provider; model_id; context; output; thinking; thinking_style; translate: bool; sampling
    base_url: str  # property
    def api_key(self, env=None) -> str
class Config: models; presets; default_preset; fallback; first_output_timeout_s; parallel; lead_extra; translation; path
def load_config(path: Path) -> Config          # ConfigError.problems: list[str], Korean
def advertised_context(cfg: Config) -> int     # int((min(context) - max(output)) * 0.95)
```

- [ ] `git init`, 패키지 뼈대와 콘솔 명령 `llm = "llmswitch.cli:main"` 작성, 이 계획서를 `docs/superpowers/plans/`에 저장
- [ ] translate 모듈과 해당 시험(`test_translate_{answer,common,messages,store,text,translator}.py`), 가짜 서버, 설치 보조 모듈과 시험을 가져와 import 이름을 변경. 가져올 코드가 쓰는 `errors.InstallError`, `ProcResult`·`RunCommand`·`HermesSetting`, `DEFAULT_TRANSLATION`(→ `translate/defaults.py`), `translate/log.py`의 시험용 부분도 함께 옮긴다. 시험의 옛 `ModelSpec` 생성은 `make_spec()` 도우미로 바꾸고, `llmmanager.assets`를 읽는 시험은 문장을 시험 안에 넣는다. 설치 쪽 시험은 `test_install_core`, `test_jsonc`, `test_proc`만 가져온다. `parse_sse`는 `translate/app.py`에서 `translate/sse.py`로 분리하고 나머지 `app.py`는 Task 3–4의 참고용으로만 사용
- [ ] 실패하는 시험 작성:
```python
def test_example_loads(self):
    cfg = load_config(EXAMPLE)
    self.assertEqual(sorted(cfg.models), ["gemma", "inkling", "nemotron"])
    self.assertEqual(cfg.models["inkling"].provider.name, "deepinfra")
    self.assertEqual(advertised_context(cfg), 233472)
def test_switch_provider_only(self):        # provider="company" 한 줄만 바꿈
    self.assertEqual(cfg.models["gemma"].base_url, "http://CHANGE-ME:8000/v1")
def test_all_problems_reported_together(self):  # thinking="hihg", context=0, preset이 없는 모델 지정
    self.assertEqual(len(ctx.exception.problems), 3)
def test_trailing_slash_and_missing_v1(self):
    # ".../v1/" → "/v1"로 정리, company 주소가 /v1로 끝나지 않으면 problems에 포함
```
- [ ] 실패 확인 → `config.py` 구현 → 전체 시험 통과 확인 → 커밋 `feat: import translation core and add config`

### Task 2: 라우팅 판단, 상태, 동시 요청 제한

**Files:** Create `state.py`, `router.py`, `health.py`, `limiter.py`, `thinking.py` 및 각 시험

**Interfaces — Produces:**
```python
class State: roles: dict[str, str]; parallel: dict[str, int]; translate: dict[str, bool]; preset: str
    @classmethod load(cls, path, cfg) -> State;  save();  set_role(role, model);  use_preset(name);  set_translate(model, on)
class Route: requested: str; role: str | None; candidates: list[str]
def resolve(requested: str, cfg, state, health, now: float) -> Route    # UnknownModel
class Health: record(model, ok: bool, first_ms: int | None, now);  cooling(model, now) -> bool;  median_first_ms(model) -> int | None
class Limiter(limits: dict[str, int], lead_extra: int): async acquire(model, role, deadline) -> Ticket;  Ticket.release();  set_limit(model, n);  snapshot() -> dict
def apply_openai(body, spec, level=None) -> dict;  apply_anthropic(body, spec, level=None) -> dict
```

정해진 값: 상태는 `~/.llmswitch/state.json`. 연속 3회 실패하면 60초 동안 후보 뒤로 보냄. `parallel` 범위는 모델마다 1–512. 각 모델에서 `lead` 외 요청은 `limit`까지, `lead`는 `limit + lead_extra`까지 들어가고 대기열에서는 `lead`가 먼저다. 다음 모델로 넘어갈 때는 이전 자리를 돌려준 뒤 새 자리를 얻는다. `claude-*` 이름은 haiku→`quick`, opus·fable→`lead`, 그 외→`build`.

thinking 변환: `effort`는 `reasoning_effort`(`off`→`"none"`), `template`는 `chat_template_kwargs.enable_thinking`(`medium`은 `medium_effort=true`도 추가), `default`는 손대지 않음. Anthropic은 `off`→`thinking.type="disabled"`와 `output_config.effort` 제거, 그 외→도구가 보낸 `adaptive`·`enabled` 형식은 유지하고 `output_config.effort`만 설정값으로 바꾼다. 형식까지 덮어쓰면 Claude Code의 자동 재시도가 막힌다.

- [ ] 실패하는 시험 작성:
```python
def test_role_has_fallbacks_direct_name_does_not(self):
    self.assertEqual(resolve("lead", ...).candidates, ["inkling", "nemotron", "gemma"])
    self.assertEqual(resolve("inkling", ...).candidates, ["inkling"])
def test_direct_name_survives_preset_change(self): ...   # use_preset("nemotron") 뒤에도 "inkling" → ["inkling"]
def test_removed_model_in_state_falls_back_to_default_preset(self): ...
async def test_busy_nemotron_does_not_block_gemma(self): ...
async def test_lead_enters_when_workers_fill_pool(self):  # limit 24, lead_extra 2: build 24개 실행, 25번째 대기, lead 즉시 입장
async def test_cancelled_waiter_frees_slot(self):         # 대기·실행 중 취소 후 snapshot()의 running/waiting이 0
async def test_raising_limit_admits_waiters(self): ...
def test_thinking_off_per_style(self): ...                # 위 변환표의 각 값
```
- [ ] 실패 확인 → 구현 → 통과 → 커밋 `feat: add routing state, limiter and thinking mapping`

### Task 3: 중계 서버 (OpenAI 방식)

**Files:** Create `server.py`, `records.py`, `tests/test_server.py`. 참고: llmmanager `translate/app.py`의 `_Exchange`(연결 끊김, 헤더 정리, SSE 전달)

**Interfaces — Produces:**
```python
def create_app(cfg_path: Path, state: State, *, client=None) -> Starlette
class Record: ts id tool requested role model upstream_model fallback_from status error wait_ms first_ms total_ms out_tokens input answer hangul_left: bool
class Records: add(rec);  recent(n) -> list[dict];  by_role(since_s) -> dict[str, int]   # 메모리 500건 + ~/.llmswitch/logs/YYYYMMDD.jsonl, 30일 보관
```

처리 순서: 이름 해석 → 자리 확보 → 후보별 시도 → 첫 출력(본문·추론·도구 호출) 확인 → 전달. 첫 출력 전의 연결 실패, 404, 429, 5xx, `first_output_timeout_s` 초과만 다음 후보로 넘긴다. 다른 4xx는 그대로 돌려준다. 첫 출력 전에는 응답을 시작하지 않으며, 본문이 시작된 뒤 조용하면 15초마다 `: keep-alive`를 보낸다. 스트리밍이 아닌 요청은 전체 600초까지 기다리고 연결 실패와 오류 코드만 대체 사유로 본다. `reasoning`과 `reasoning_content`를 모두 첫 출력으로 인정한다. `developer` 역할은 `system`으로 바꾸고 `max_tokens`·`max_completion_tokens`는 `output` 이하로 줄인다. httpx 연결 수는 모델별 상한 합계보다 크게 잡고, 연결 풀 대기는 모델 장애로 세지 않는다. 도구가 보낸 인증 헤더는 버리고 provider 키를 넣는다. 응답 헤더 `x-llmswitch-model`에 실제 모델을 적는다. `GET /<tool>/v1/models`는 이름 7개와 `context_length`, `max_model_len`을 준다.

- [ ] 실패하는 시험 작성:
```python
async def test_role_change_applies_to_next_request(self): ...  # 진행 중 스트림은 기존 모델로 완료, 다음 요청은 새 모델
async def test_fallback_before_first_output(self):             # 503 → 다음 모델, record.fallback_from == "inkling"
async def test_no_fallback_for_direct_name(self):              # 503 그대로, 호출 1회
async def test_midstream_failure_does_not_switch(self):        # 본문 일부 뒤 끊김 → 오류 이벤트, 두 번째 모델 호출 0회
async def test_bad_config_keeps_previous(self):                # 깨진 TOML 저장 후에도 200, status에 config_error
async def test_48_parallel_queue_and_finish(self):             # build 48개, limit 24: 모두 200, 가짜 서버의 동시 최대 24
async def test_key_and_text_never_logged(self): ...
async def test_context_error_status_and_text_unchanged(self): ...  # 400을 다음 모델로 넘기거나 200으로 바꾸지 않음
async def test_total_wait_returns_503_retry_after(self): ...
async def test_unknown_paths_404_without_upstream_call(self): ...  # /hermes/api/tags, /hermes/version, /hermes/v1/props
async def test_vllm_like_server(self): ...                         # reasoning 필드, developer 거부, 입력+출력 초과 400
async def test_unknown_model_lists_names(self): ...            # 404, 본문에 이름 7개
```
- [ ] 실패 확인 → 구현 → 통과 → 커밋 `feat: add relay server with fallback and request records`
- [ ] 독립 리뷰 1차(Opus 5.5): 동시 처리, 취소, 대체, 스트리밍. 지적 사항을 고친 뒤 다음 작업으로 진행

### Task 4: 영어 변환 연결

**Files:** Modify `server.py`, `translate/common.py`(`build_request_body`가 `thinking.apply_openai(body, spec, "off")` 사용). Test `tests/test_server_translation.py`

규칙: 후보마다 `state.translate[model]`(처음 값은 `config.toml`)을 보고 변환 여부를 따로 정한다. 변환과 한국어 답변 검사 모두 켜진 모델에만 적용하고(영어 답을 다시 쓰게 하는 `rewrite` 방식은 제외하고 번역만 사용), 대체할 때는 항상 원래 요청에서 다시 만든다. 번역 요청은 별도로 최대 4개까지 동시 실행하고 작업 자리를 쓰지 않는다. `quick` 역할과 `is_structured_request`는 답변 검사를 하지 않는다.

- [ ] llmmanager `test_translate_app.py`에서 이름이 같은 시험을 새 서버에 맞춰 이식: `test_translator_failure_fails_open`, `test_tool_loop_reuses_failed_bytes`, `test_three_turns_stable_bytes`, `test_opt_out_turn`, `test_korean_stream_bytes_identical`, `test_english_stream_translated`, `test_nonstreaming_english_corrected`
- [ ] 새 시험 추가:
```python
async def test_only_marked_model_gets_english(self): ...           # nemotron은 영어, inkling·gemma는 한국어 원문
async def test_fallback_to_unmarked_model_sends_original(self): ... # nemotron 503 → inkling에는 원문, 영어 지시문 없음
async def test_cached_turns_same_english_after_switching_back(self): ...  # nemotron→inkling→nemotron: 번역했던 질문은 같은 영어, Inkling에 했던 질문은 원문
async def test_toggle_one_model_leaves_others(self): ...
async def test_english_worker_prompt_makes_no_translator_call(self): ...
async def test_hangul_left_measured_on_sent_payload(self): ...     # 번역기가 성공이라며 한국어를 돌려줘도 "한국어 남음"
async def test_pairs_kept_in_memory_only(self): ...                # 최근 50건, 기록 파일에는 본문 없음
```
- [ ] 실패 확인 → 구현 → 통과 → 커밋 `feat: translate Korean input and keep Korean answers`

### Task 5: Claude Code (서버가 Anthropic 방식을 지원할 때)

**Files:** Create `anthropic/view.py`, `tests/test_anthropic_view.py`, `tests/test_server_anthropic.py`. Modify `server.py`

**Interfaces — Produces:** `to_view(body) -> dict`(메시지·블록 번호를 보존한 OpenAI 모양), `apply_view(body, translated_view) -> dict`, `inject_system(body, text) -> dict`

규칙: `tool_result`가 든 user 메시지는 한국어 본문이 따로 없으면 `tool`로 취급한다. `<system-reminder>` 블록, `cache_control`, `thinking`, `tool_use`, 이미지는 바꾸지 않는다. Claude Code는 모르는 모델에 `messages` 안의 `role: "system"` 항목도 보낸다. 이 항목이 맨 뒤에 있어도 그 앞의 사용자 질문을 최신 질문으로 본다. 서버가 thinking 기록을 이유로 400을 주면 이전 턴의 thinking 블록을 빼고 한 번만 다시 보낸다. `/claude/v1/messages`, `/count_tokens`, `/models`, `HEAD /claude/api/hello`를 받는다.

- [ ] 실패하는 시험: 한국어 text 블록만 영어로 바뀜, 도구 반복 중에도 같은 영어 유지, 문자열·목록 형태의 `system` 모두 지시가 한 번만 추가됨, `claude-haiku-*`가 `quick`으로 기록됨, 첫 출력 전 503이면 대체됨
- [ ] 실패 확인 → 구현 → 통과 → 커밋 `feat: serve Claude Code through native messages API`

### Task 6: Claude Code (회사 서버가 OpenAI 방식만 지원할 때)

**Files:** Create `anthropic/convert.py`, `tests/test_anthropic_convert.py`. Modify `server.py`

**Interfaces — Produces:** `request_to_openai(body) -> dict`, `response_to_anthropic(data, requested) -> dict`, `class StreamConverter: feed(event: SseEvent) -> list[bytes]; finish() -> list[bytes]`

변환표: `system`→system 메시지, `tool_result`→`role: tool`(같은 메시지의 글보다 먼저), `tool_use`↔`tool_calls`, `thinking`↔`reasoning_content`·`reasoning`(읽을 때는 둘 다), `messages` 안의 `system`→다음 user 메시지의 글, 이미지 base64→data URL, `tool_choice` any→required, `stop_sequences`→`stop`, 종료 이유 stop→`end_turn`·length→`max_tokens`·tool_calls→`tool_use`, 사용량 필드. `auto`는 처음 한 번 실제 모델 ID로 `/messages`를 시험하고, 같은 모델의 `/chat/completions`는 되는데 `/messages`만 404·405일 때 `convert`로 정하고 설정이 바뀔 때까지 기억한다.

- [ ] 실패하는 시험: 변환표 각 줄, 도구 두 개를 동시에 부르는 스트림의 블록 번호와 JSON 조각 순서, `message_start`부터 `message_stop`까지의 이벤트 순서, `auto` 판정
- [ ] 실패 확인 → 구현 → 통과 → 커밋 `feat: convert Anthropic messages for OpenAI-only servers`

### Task 7: 화면, 조작 주소, 명령

**Files:** Create `control.py`, `web/index.html`, `cli.py`, `daemon.py`, `tests/test_control.py`, `tests/test_cli.py`

**Interfaces — Produces:** `GET /api/status`; `GET /api/translations`; `POST /api/{roles,preset,limit,translation,measure}`; `daemon.start() / stop() / status() / set_autostart(on)`

규칙: 모든 요청은 `Host`가 루프백이어야 하고, `/api` 변경 요청은 `X-LLMSwitch: 1` 헤더가 필요하다(다른 웹페이지가 몰래 바꾸는 것 방지). 화면은 외부 파일 없이 HTML 하나이며 2초마다 갱신한다. 첫 응답 중앙값(최근 10건)이 8초를 넘으면 "느림"과 바꿀 프리셋을 보여주되 자동으로 바꾸지 않는다. `start`는 창 없이 실행하고, `autostart`는 시작프로그램 폴더에 파일을 만들며 기본은 꺼짐이다.

- [ ] 실패하는 시험: 역할 변경이 `state.json`에 남고 재시작 뒤에도 유지, 헤더가 없거나 `Host: evil.test`면 403, 사용되지 않은 역할 표시, `llm set lead inkling`과 잘못된 이름의 한국어 안내, 이미 실행 중일 때 `start`가 중복 실행하지 않음
- [ ] 실패 확인 → 구현 → 통과. 브라우저에서 화면을 직접 열어 선택 상자, 좁은 창, 긴 목록 확인
- [ ] 커밋 `feat: add control page and llm command`

### Task 8: 다섯 도구 설정 생성, 백업, 복원

**Files:** Create `tools/*.py`, `install/apply.py`, `tests/test_tools.py`, `tests/test_install.py`

**Interfaces — Produces:** 각 도구 모듈의 `build(cfg, home) -> list[Change]`; `plan(cfg) -> list[Change]`, `apply(changes) -> Path`(백업 폴더), `restore()`

| 도구 | 바꾸는 파일 | 방법 |
|---|---|---|
| Hermes | `hermes config path`가 알려준 파일(이 PC는 `%LOCALAPPDATA%\hermes\config.yaml`) | `hermes config set`을 provider → 주소 → `api_key="local"` 순서로 실행(주소를 바꾸면 Hermes가 키를 지움). `model.key_env` 제거. 보조 작업 `compression approval mcp title_generation memory_query_rewrite group_router`=`quick`. 설치본이 더는 쓰지 않는 `web_extract`·`session_search` 항목 제거. `delegation.max_concurrent_children=12`. 끝나면 파일을 다시 읽어 값 확인 |
| omo | `~/.omo/agent/models.json`, `settings.json`, `~/.omo/omo.jsonc` | `llmswitch` provider 추가, 기존 `deepinfra`는 `disabled: true`, `settings.json`의 기본 provider와 모델 변경. `models agents categories task`와 `[opencode].background_task`는 병합 함수가 아닌 전용 교체 함수로 통째로 바꾸고 나머지 키는 유지. 주석이 사라진다고 미리 알림. `compat.supportsDeveloperRole=false`. `task.default_concurrency=24`, provider 상한 24 |
| opencode2 | `~/.config/opencode/opencode.jsonc`, `opencode.json` | V2 `providers`·`agents` 병합, `git push`·`git reset --hard`·`rm -rf /`·`sudo` 실행 금지 규칙 추가. 기존 V1 `provider.deepinfra`와 `model`은 제거. `limit.context`·`limit.output`과 `compatibility.maxTokensField="max_tokens"` 명시. 설치와 복원 뒤 `opencode service` 재시작 |
| omp | `~/.omp/agent/models.yml`, `config.yml` | 백업 후 파일 전체 작성. 역할은 `config.yml`의 `modelRoles`에 두고 `vision`=`build`, `memory widget`=`quick`도 지정. `reasoning: false`로 시작 시 불필요한 시험 요청을 막음 |
| Claude Code | `~/.local/bin/claude-local.cmd`와 `claude-local` | 실행할 때만 환경 변수 설정. `~/.claude`는 그대로 |

- 모든 도구에 `advertised_context`를 적는다. thinking은 중계기가 정하므로 도구 쪽 조절은 끈다.
- `claude-local` 환경 변수: `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN=local`, `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL`, `CLAUDE_CODE_SUBAGENT_MODEL=build`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, `CLAUDE_CODE_MAX_CONTEXT_TOKENS`, `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `NO_PROXY`. `ANTHROPIC_API_KEY`는 비운다.
- `llm` 실행 파일도 같은 폴더에 만든다(cmd용, Git Bash용).
- **원본 백업은 첫 설치 때 한 번만** 만들고 `restore`는 항상 그 원본을 쓴다. 이후 설치의 백업은 별도로 보관한다. 실행 중인 Hermes 게이트웨이는 재시작하라고 안내한다.
- `--dry-run`은 파일 내용이 아니라 바뀔 키 이름만 보여준다.
- llmmanager가 만든 표시(`llmmanager-fingerprint`)가 있으면 덮어쓰기 전에 알린다.

- [ ] 실패하는 시험: 도구별 주소와 역할이 설계 표와 일치, 관련 없는 키(omo `memory`, opencode `plugins`) 보존, 예전 `model` 키가 남지 않음, `--dry-run`은 아무것도 쓰지 않음, 두 번 설치 후 `restore`하면 첫 설치 전과 바이트가 같고 새로 만든 파일은 삭제됨, `~/.claude` 변경 0건, 생성 파일에 실제 키 없음
- [ ] 실패 확인 → 구현 → 통과 → 커밋 `feat: generate, install and restore tool settings`

### Task 9: Hermes 위임 스킬

**Files:** Create `assets/hermes/delegate-cli/SKILL.md`, `tests/test_delegate_skill.py`. Modify `tools/hermes.py`(스킬 설치 위치는 `hermes config path`가 있는 폴더의 `skills\`)

스킬 내용:
- **고르는 기준:** 여러 파일 구현은 omo, 짧고 독립적인 수정은 opencode2 또는 omp, 검토는 작성자와 다른 모델의 `review`, Claude Code는 MCP·스킬이 필요한 일.
- **지시:** 영어로 쓰고 목표, 대상 파일, 하지 말 것, 완료 확인 명령을 포함한다. 사용자에게는 한국어로 보고한다.
- **병렬:** 파일이 겹치지 않는 일만 동시에 실행하고, 코드를 고치는 작업자마다 별도 git worktree를 쓴다.
- **완료 판단:** 작업자의 말이 아니라 확인 명령의 결과와 변경 내용으로 판단한다. 실패는 한 번만 다시 시키고 그다음은 사용자에게 알린다.
- **실행 방법:** Hermes 터미널은 앞에서 기다리는 작업을 최대 600초로 제한한다. 작업자는 항상 `background=true, notify_on_complete=true`로 실행하고 결과를 파일로 받는다.
- **긴 지시문:** 파일에 저장한 뒤 Git Bash에서 넘긴다. `.cmd`는 여러 줄이나 특수 문자가 깨질 수 있다.
- **명령:**
  - `claude-local -p "<task>" --model build --output-format json --permission-mode acceptEdits --allowedTools "Bash(<check command>)"`
  - `omo -p --model llmswitch/build "<task>"`
  - `opencode run --agent build --format json --auto "<task>"`
  - `omp -p --mode json --auto-approve --model llmswitch/build "<task>"`

Claude 작업자는 허용한 확인 명령만 실행한다. 주의: omo, opencode2, omp 작업자는 파일 수정과 명령 실행을 묻지 않고 한다. 스킬은 worktree 밖 수정, `git push`, 삭제 작업을 맡기지 않도록 적는다. 이는 지시일 뿐 강제 차단은 아니라는 점을 README에 밝힌다.

- [ ] 실패하는 시험: 스킬의 네 명령에 있는 역할 이름이 `ROLES`에 존재, 설치·복원 대상에 포함됨
- [ ] 작성 → 통과 → 커밋 `feat: add Hermes delegation skill`

### Task 10: 초보자용 점검 `llm check`, `llm test`

**Files:** Create `check.py`, `livetest.py`, `bypass.py`, `translate/quality.py`, `tests/test_check.py`, `tests/test_bypass.py`

**Interfaces — Produces:** `Finding(status: "정상"|"주의"|"실패", title, detail, fix)`, `run_checks(cfg) -> list[Finding]`, `run_tools(cfg) -> list[Finding]`, `run_parallel(cfg, n) -> list[Finding]`, `compare_models(cfg) -> list[Finding]`, `bypass.list_routes(cfg) -> list[tuple[str, str, bool]]`(도구, 설정 항목, 중계기 여부), `quality.run(cfg) -> list[Finding]`

`check` 순서: ① `CHANGE-ME` 남음 ② 키 환경 변수 ③ 서버 연결 ④ 모델 ID가 `/models`에 있음(없으면 비슷한 이름 제시) ⑤ context가 서버가 알려준 값 이하 ⑥ 도구 호출 ⑦ thinking 끄기가 실제로 적용됨(아니면 `thinking_style = "template"` 안내) ⑧ Anthropic 지원 여부 ⑨ 영어 변환 ⑩ 중계기 실행 ⑪ 도구 5개 설치와 설정 일치 ⑫ `NO_PROXY` ⑬ 첫 응답 속도 ⑭ 중계기 우회(모든 설정 항목, 환경 변수). Inkling처럼 thinking을 완전히 끌 수 없는 모델은 ⑦에서 실패가 아닌 "주의"로 표시한다. 앞 단계 실패로 확인할 수 없는 항목은 "확인 못 함"으로 표시한다. 실패가 있으면 종료 코드 1.

`test`는 도구 5개를 설정된 역할마다 한 번씩 실제로 실행해 중계기 기록에서 도구·역할·모델이 맞는지, 한국어 질문이 변환 대상 모델에는 영어로, 나머지에는 원문으로 전달됐는지 확인한다. `--parallel N`은 N개를 동시에 보내 성공 수, 첫 응답 중앙값과 최댓값을 보여준다.

- [ ] 실패하는 시험: 항목마다 고장 난 설정 하나를 만들어 해당 항목만 실패하고 `fix`에 실행할 명령이나 고칠 줄이 있음, 401과 연결 실패의 안내가 다름, `HTTP_PROXY`만 있으면 "주의", 출력에 키 값 없음, 도구가 답했지만 기록이 없으면 "우회", 설치 뒤 주소를 바꾸면 감지, 부정이 빠진 번역은 품질 점검 실패, `llm models`가 새 모델과 사라진 모델을 구분
- [ ] 실패 확인 → 구현 → 통과 → 커밋 `feat: add guided checks and live tests`

### Task 11: DeepInfra 실제 시험과 회사 반입

**Files:** Create `README.md`, `docs/company-setup.md`, `scripts/make-offline-bundle.py`(llmmanager 것을 수정)

- [ ] `llm start` → `llm install --dry-run` 결과 확인 → `llm install` → `llm check`에 실패 0건
- [ ] `llm test`: 도구 5개 모두 기대한 역할과 모델로 기록됨
- [ ] 시험용 git 저장소에서 Hermes에게 한국어로 "서로 다른 파일 세 개를 병렬로 고쳐줘"를 시키고, 실행 중 `llm set build inkling`으로 변경. 이후 요청이 Inkling으로 가고 작업이 끝나는지 확인
- [ ] 작업자 네 명령을 각각 5분 이상 걸리는 작업으로 실행해 끊기지 않고 결과가 Hermes로 돌아오는지 확인
- [ ] `llm test --parallel 24`, `48` 모두 실패 0건
- [ ] `anthropic = "convert"`로 바꿔 `claude-local`이 파일 읽기와 수정을 완료하는지 확인 후 되돌림
- [ ] `llm translate --check` 20개 문장의 결과를 사용자에게 보여주고 어색한 번역 확인
- [ ] 우회 시험: omo 주소를 잠시 DeepInfra로 직접 바꿔 화면, `llm check`, `llm test`가 모두 감지하는지 확인 후 되돌림
- [ ] 검토 능력 비교: 오류 10개를 넣은 코드를 세 모델에 3번씩 검토시켜 찾은 수와 잘못 지적한 수를 비교하고 `review` 기본값 확정
- [ ] `llm restore` 후 원래 설정과 같은지 확인하고 다시 `llm install`
- [ ] 문서 작성. `company-setup.md`는 한 쪽: 폴더 복사 → `uv sync --frozen` → ①~④ 수정 → 키 환경 변수 → `llm check` → `llm install` → `llm test`. 모델 변경 공지가 왔을 때와 느릴 때 할 일, 인터넷이 막힌 경우 절차 포함
- [ ] 네 가지 검사 통과 → 커밋 `docs: add company setup guide` → 아래 "실행 방식"의 최종 리뷰 후 지적 사항 수정

## 전체 검증

1. 단위 시험, ruff, ty 통과
2. `llm check`, `llm test`, `llm test --parallel 48` 통과
3. 새 폴더에 복사해 `config.toml`의 ①~④와 키만 바꾼 뒤, OpenAI 방식만 지원하는 가짜 회사 서버로 `llm check`가 통과하는지 확인
4. `llm restore`가 원본을 정확히 되돌리는지 확인

## 승인 시 함께 동의하는 일

- 이 PC에 opencode 재설치, omp 설치, `~/.local/bin`에 실행 파일 추가
- Hermes·omo·opencode2 설정을 백업 후 교체. 되돌리기 전까지 평소 omo도 세 모델만 사용
- 시험 문장과 시험용 저장소 내용을 DeepInfra로 전송하고 소액의 사용료 발생
- 원격 저장소 생성이나 푸시는 하지 않음

## 회사에서만 확인할 수 있는 것

서버의 `/v1/messages` 지원, 실제 context, thinking 전달 방식, 동시 처리 한계, 자체 제작 상주 프로그램 허용 여부, Python 3.14와 uv 반입 방법. 앞의 네 가지는 `llm check`와 `llm test --parallel`이 확인한다.

## 실행 방식

- 이 세션에서 직접 순서대로 구현한다. 작업들이 같은 인터페이스를 이어서 쓰기 때문이다.
- 독립 리뷰는 두 번 받는다. Task 3 뒤에는 중계기 핵심을 Opus 5.5가, 마지막에는 전체를 더 강한 Fable 5.2가 검토한다.
