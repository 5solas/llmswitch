# 에이전트별 `goal` · `loop` 장기 실행 기능 및 Chat/Terminal 호출 가이드

조사일: 2026-12-25  
기준 환경: Windows 11 (Linux/macOS 차이 병기)

표기 규칙: **실행** = CLI/런타임을 직접 실행해 확인함, **소스** = 설치된 패키지의 소스·타입 정의·바이너리 문자열에서 확인함.

이 문서는 회사 내 AI 에이전트와 운영자가 `omo`, `omp`, `opencode2`, `agy`, `claude`, `hermes`에 **목표 달성 시까지 계속 수행하는 작업(`goal`/`loop`)**을 맡기거나, **Orca·Hermes에서 외부 에이전트를 Chat Mode(상주 프로토콜) 또는 Terminal Mode(상주 PTY/TUI)로 호출**할 때 바로 참고할 수 있는 레퍼런스입니다.

---

## 1. 문서 개요 및 검증 환경

| 도구 | 검증 버전 | 비고 |
| :--- | :--- | :--- |
| **OmO Native** (`omo`) | `5.1.164` (engine `senpi 2026.12.19-12`) | **실행** / **소스** (`omo-ai`, `@code-yeongyu/senpi`) |
| **OMP** (`omp`) | `19.8.9` | **실행** / **소스** (`@oh-my-pi/pi-coding-agent`) |
| **OpenCode 2** (`opencode2`) | `2.6.6` | **실행** / **소스** (`@opencode/cli`, `opencode`와 동일 바이너리) |
| **Antigravity CLI** (`agy`) | `1.6.3` | **실행** / **소스** |
| **Claude Code** (`claude`) | `2.1.357` | **실행** / **소스** |
| **Hermes Agent** (`hermes`) | `0.19.0` (build `2026.9.24`, Python `3.14.9`) | **실행** / **소스** |
| **Orca runtime** (`orca`) | `1.4.316` | **실행** (아키텍처 비교 기준) |

---

## 2. 에이전트용 빠른 선택 매트릭스 (Quick Decision Matrix)

| 상황 / 요구사항 | 권장 도구 | 권장 호출 모드 | 대표 명령 / 설정 |
| :--- | :--- | :--- | :--- |
| 쉘 명령 종료 코드(`exit 0`)로 **기계적 완료 판정**이 필요할 때 | `omp` | Chat(RPC) 또는 Terminal(TUI) | `/loop 20 --until 'pytest' "<지시>"` (또는 `omp --goal "<목표>"`) |
| **대규모 구현** + 증거 원장 + worktree 병렬 서브에이전트 + 체크포인트 | `omo` / `agy` | Chat(RPC) 또는 Terminal(TUI) | `omo`: `/ulw-loop "<목표>"` / `agy`: `/plan` 후 `/goal "<목표>"`(+`/teamwork`) |
| **별도 평가기(Judge/Evaluator)**가 매 턴 완료 여부를 판정하게 할 때 | `claude` / `opencode2` / `hermes` | Chat 또는 Terminal | `/goal "<검증 가능한 완료 조건>"` |
| **수치 벤치마크 / eval 점수** 자동 최적화 실험(keep 커밋 / discard 롤백) | `omp` | Terminal(TUI) | `/autoresearch`, `/ratchet` |
| **Hermes**가 외부 워커를 **상주 멀티턴(Chat Mode)**으로 제어할 때 | 1순위 `omo`, 2순위 `opencode2`, 3순위 `omp` | Chat Mode (RPC / HTTP API / ACP) | `omo host session --json` / `opencode2 run --session` · `api` / `omp --mode rpc`(+브리지 & 설정) |
| 짧은 **단일 코드 수정·검토 작업** 위임 | `omo`, `opencode2`, `omp`, `claude-local` | One-shot CLI (`-p` / `run`) | 기존 `llmswitch`의 `delegate-cli` 방식 유지 |

---

## 3. 도구별 목표 달성(`goal`) · 반복(`loop`) · 예약(`schedule`) 비교

### 3.1 한눈에 비교

| 도구 | `goal` (목표 달성형) | `loop` (반복형) | 예약 / 자동화 | 완료 판정 및 안전장치 | `-p` 비대화형 제약 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **OmO Native** (`5.1.164`) | `/goal`, `/ulw-loop` | `/loop` | `OmO schedule` | `todo-gate`(미완료 todo 시 완료 거부) + 토큰 예산 + 정체 차단(`cap`, `no-progress`, `repetition`, `stale`, `context-overflow`) | `/loop`은 `-p`/json 모드에서 거부됨(상주 세션 전용) |
| **OMP** (`19.8.9`) | `/goal`, `/guided-goal`, **`--goal`** | `/loop`, `/autoresearch`, `/ratchet`, `/precise` | `/schedule` | `/goal`: 토큰 예산(`cacheWrite` 포함)·시간 추적 / `/loop`: **`--until`·`--while '<cmd>'` exit code 게이트** | `goal.continuationModes`는 `interactive`·`rpc`만 지원(`-p` 불가) |
| **OpenCode 2** (`2.6.6`) | `/goal` (`opencode.goal`) | 미내장 (외부 `run` 루프) | `/automation` (cron·인터벌·MCP `watches`) | **내장 Judge**가 `done \| continue \| blocked \| paused \| wait` 판정 + 기본 최대 50라운드·연속 3회 무진전(stalls) | `run --session <id> --auto`로 서버 세션 멀티턴 이어가기 가능 |
| **Antigravity CLI** (`1.6.3`) | `/goal` | 미내장 | `/schedule` (일회성·cron, `/tasks`) | 내장 `goal_stop_hook` 조기 종료 차단·재검증 강제 (**`1.6.3`에서 최대 반복 상한 제거**) | `-i` 대화형 시작, `-p`는 슬래시 확장 활성 및 `--print-timeout` 기본 `0s` |
| **Claude Code** (`2.1.357`) | `/goal` (`SetGoal`/`PauseGoal`) | `/loop` + 공식 `ralph-loop` 플러그인 | `/schedule`, `claude --bg` | **분리된 Goal Evaluator**가 매 턴 조건 검증, 사용자 개입 필요 시만 `PauseGoal` | `ralph-loop`은 별도 활성화 필요, Windows Git Bash 경로 주의 |
| **Hermes Agent** (`0.19.0`) | `/goal` | `/loop` | `hermes cron` | `auxiliary.goal_judge` + `/goal gate add <cmd>` + `/goal wait <pid>` + `/goal add <subgoal>` | `-Q -q` / `--query-file`은 단일 질의 실행 중심 |

### 3.2 도구별 상세

#### OmO Native (`omo 5.1.164`, engine `senpi 2026.12.19-12`)
- **네이티브 `/goal` (소스)**: Senpi 코어 확장(`builtin/goal`)에 내장되어 `<objective>`, `pause`, `resume`, `clear`, 상태 조회를 지원합니다.
  - 턴 종료 시 목표가 `active`이면 자동 계속(`agent-end-continuation`)합니다.
  - `todo-gate`: 미완료(`pending`/`in_progress`) todo 항목이 남아 있으면 완료 선언을 거부합니다.
  - 안전장치: `tokenBudget`과 `cap`, `no-progress`, `repetition`, `stale`, `context-overflow` 등 정체 감지 차단 로직을 내장합니다.
- **`/ulw-loop` 스킬 (소스)**: 장기·대규모 개발용 고수준 목표 루프입니다.
  - 내부적으로 `create_goal`을 드라이버로 걸고, 작업을 목표/검증 기준으로 분해한 뒤 `.omo/ulw-loop/<session-id>/` 원장(ledger)에 실측 증거(`recordEvidence`, `git rev-parse --short "HEAD^{tree}"` 바인딩)를 기록합니다.
  - worktree 단위 병렬 서브에이전트(`task`/`workflow`) 실행과 `checkpoint` 검증을 포함합니다.
- **네이티브 `/loop` (소스)**: `/loop [interval] [prompt] | stop [id|all] | status | pause | resume`
  - 고정 주기(`5m` 등), 모델 자율 페이싱(`dynamic` + `schedule_wakeup` 도구), 프로젝트 `LOOP.md` 기반 반복을 지원합니다.
  - print/json 비대화형 모드에서는 거부되며 대화형 또는 상주 RPC 세션에서만 동작합니다.
- **영속 예약 `OmO schedule` (실행/소스)**: `OmO schedule <list|cancel|run> [--watch] [--exec <command>]`로 프로세스 종료 후에도 유지되는 예약 프롬프트를 실행합니다.

#### OMP (`omp 19.8.9`, `@oh-my-pi/pi-coding-agent`)
- **네이티브 `/goal`, `/guided-goal`, `--goal` (실행/소스)**:
  - 슬래시 커맨드: `/goal [objective]`, `/goal set|show|pause|resume|drop|budget <N|off>`.
  - `/guided-goal [rough objective]`: 요구사항 인터뷰 후 goal을 설정합니다.
  - 조사 대상 중 유일하게 CLI 시작 플래그 `omp --goal "<목표>"`를 지원합니다(단, 대화형 전용이며 positional prompt·시작 시 plan mode·명시적 resume과 병용 불가).
  - `tokenBudget` 계산에 Anthropic `cacheWrite`를 포함하고(`cacheRead` 제외), 경과 시간을 함께 추적합니다.
  - **제약**: `goal.continuationModes` 설정 기본값은 `["interactive"]`이며 `"rpc"`까지만 허용합니다(`-p/--print` 모드에서는 자동 이어가기 불가).
- **네이티브 `/loop` (소스)**: `/loop [count|duration] [--while|--until '<cmd>'] [prompt]`
  - 시간 폴링이 아니라 턴이 끝날 때마다 프롬프트를 즉시 재투입합니다.
  - `--until '<cmd>'` / `--while '<cmd>'` 쉘 명령의 종료 코드(exit status)로 다음 반복 여부를 결정합니다.
- **추가 자율 루프 (실행/소스)**:
  - `/autoresearch`: `autoresearch.sh` 벤치마크를 반복 실행하며 지표 개선 시 자동 커밋(`keep`), 퇴보/실패 시 worktree 자동 복원(`discard`).
  - `/ratchet`: LLM 플로우용 eval을 구성·재사용해 점수를 무인으로 끌어올리는(hill-climbing) 루프.
  - `/precise`: Jev가 대충 끝낸 흔적을 감지하면 자동 계속.
  - `/schedule <2h30m|14:05|reset> <prompt>`: 지연 실행 또는 rate-limit 리셋 시각 재개.
- **전역 가드레일 (실행)**: `--max-time <duration>`, `--max-cost <usd>`, `--warn-cost <usd>`, `--auto-approve`, `--approval-mode <always-ask|always-ask-cached|write|yolo>`.

#### OpenCode 2 (`opencode2 2.6.6`, `@opencode/cli`)
- **네이티브 `/goal` (소스)**: `opencode.goal` 내장 플러그인 — `/goal <objective> | pause | resume | clear`.
  - 별도 Judge 평가가 대화 기록·도구 사용 여부·백그라운드 쉘 상태를 확인하고 `done`, `continue`, `blocked`, `paused`, `wait` 중 하나로 판정하며, `continue`일 때 `next_step`을 넣어 다음 라운드를 돌립니다.
  - 안전장치: 기본 최대 50라운드, 연속 무진전(stalls) 3회 상한.
- **`/loop` 대안 (실행/소스)**: 기본 `/loop` 슬래시 커맨드는 없습니다.
  - 내장 `/automation` 커맨드 및 `automation` 도구로 일회성(`at`), 인터벌, cron, MCP 이벤트 감시(`watches`) 자동화를 등록·제어합니다.
  - 매 회 새 컨텍스트로 돌리는 외부 Ralph 스타일 루프가 필요하면 `opencode2 run --auto`를 쉘 루프로 감쌉니다.

#### Antigravity CLI (`agy 1.6.3`)
- **네이티브 `/goal` (소스)**: `/goal <목표>`.
  - 내장 `goal_stop_hook`이 목표 달성 전 조기 종료를 차단하고 재검증을 강제합니다.
  - `1.6.3` 기준 `/goal` 최대 반복 상한이 제거되어 완료되거나 사용자가 취소할 때까지 무기한 실행됩니다. 따라서 프롬프트에 **명확한 완료 조건과 중단(막힘 보고) 기준**을 반드시 적어야 합니다.
  - `/plan` 또는 `/grill-me`로 범위를 확정한 뒤 `/goal`을 걸고, 대규모 병렬 작업은 `/teamwork`, `/boost`, `/swarm`과 조합하는 흐름이 권장됩니다.
- **`/loop` 대안 (소스)**: 기본 `/loop` 슬래시 커맨드는 없으며, `/schedule`(일회성 타이머·5-필드 cron, `/tasks` 관리)을 사용합니다.
- **CLI 실행 (실행)**: `-i` / `--prompt-interactive`로 대화형 시작, `-p` / `--print`는 `--print-timeout` 기본값 `0s`(완료까지 대기)이며 `--disable-slash-commands`를 주지 않으면 슬래시 커맨드가 확장됩니다.
- **용어 구분**: Antigravity의 **`Orchestrator` 모델 모드**는 단일 채팅 세션 안에서 Planner 모델 ↔ Executor 모델을 자동 전환하는 하이브리드 모델 프리셋입니다. 독립 멀티 워커·git worktree·메일박스를 관리하는 **Orca의 `/orchestration`**과는 별개 계층입니다.

#### Claude Code (`claude 2.1.357`)
- **네이티브 `/goal` (소스)**: `/goal <condition>`, 종료 `/goal clear`.
  - 분리된 Goal Evaluator가 매 턴 종료 시 조건 충족 여부를 검증합니다. 모델용 `SetGoal`, `PauseGoal` 도구가 내장되어 있으며(Plan 모드에서는 승인 후 제안 가능), 사용자만 해결할 수 있는 차단이 생겼을 때만 `PauseGoal`을 호출합니다.
- **네이티브 `/loop`, `/schedule`, `--bg` (실행/소스)**:
  - `/loop`: 고정 주기(cron/interval), 동적 페이싱(dynamic-pacing), 루프 태스크 파일 기반 반복을 지원합니다(폴링·모니터링·정기 점검에 적합).
  - `/schedule`: 로컬/클라우드 예약 작업.
  - `claude --bg`: 백그라운드 세션 실행(`claude agents`, `attach`, `logs`, `stop`, `rm`).
- **공식 `ralph-loop` 플러그인 (소스)**: `/ralph-loop "<prompt>" --max-iterations <n> --completion-promise "<text>"`, `/cancel-ralph`.
  - 공식 마켓플레이스에 제공되나 별도 활성화가 필요합니다.
  - **Windows 주의**: `stop-hook.sh` 실행 시 기본 `bash`가 WSL bash로 해석되어 실패할 수 있으므로, 플러그인 `hooks/hooks.json`에 Git for Windows의 `Git/bin/bash.exe` 경로를 명시해야 합니다(`Git/usr/bin/bash.exe` 대신 wrapper 사용).

#### Hermes Agent (`0.19.0`, build `2026.9.24`)
- **자체 `/goal` (소스)**: `auxiliary.goal_judge`가 판정을 맡으며 다음 하위 명령을 제공합니다.
  - `/goal <text>`, `/goal status|show|pause|resume|clear`
  - `/goal gate [list | add <command> | remove <N> | clear]` (완료 전 반드시 통과해야 하는 쉘 게이트)
  - `/goal wait <pid> [reason]` / `/goal unwait` (외부 프로세스 종료 대기)
  - `/goal add <criterion>` / `/goal subgoals` / `/goal remove <N|all>`
- 그 외 자체 `/loop`, `hermes cron`, `delegate_task`를 지원합니다.

---

## 4. 외부 에이전트 호출 방식: One-shot vs Chat Mode vs Terminal Mode

### 4.1 Orca의 2가지 상주 호출 모델 (기준 아키텍처, **실행/소스**)

Orca는 매 턴 외부 CLI를 단발성으로 새로 실행(`exec → 결과 수집 → 종료`)하지 않고, 외부 에이전트 프로세스를 **1회 기동해 상주**시킨 뒤 실행 표면(`surface`)에 따라 아래 두 방식으로 통신합니다.

| 구분 | Chat Mode (`--surface chat`) | Terminal Mode (`--surface terminal`) |
| :--- | :--- | :--- |
| **실행 형태** | 에이전트를 프로토콜 서버로 spawn해 상주 연결 (예: `agy acp`, ACP/RPC/구조화 스트림) | PTY 호스트(`orca-terminal-host`) 안에 원본 TUI 프로세스 상주 |
| **입출력 / 상태 수집** | 양방향 JSON-RPC / 스트림으로 턴·도구 호출·권한·모델 선택 전달 (`orca agent send` / `wait`) | 각 에이전트에 설치된 라이프사이클 훅(`orca-agent-hook`)·플러그인(`orca-opencode2-status.js`)이 로컬 HTTP 엔드포인트로 `busy`/`idle`/`PermissionRequest`/`AskUserQuestion`/`MessagePart` Push + 트랜스크립트 스캐너로 대화 파일 읽기 |
| **장점** | 안정적인 구조화 입출력, 큐잉·실시간 조향(`--now`), 파싱 오류 없음 | 원본 TUI 전용 `/goal`, `/loop`, `/ulw-loop`, `/autoresearch` 등을 **100% 그대로 사용 가능** |
| **한계** | 프로토콜에 노출되지 않은 TUI 전용 기능은 제한될 수 있음 | 화면 제어·권한 다이얼로그·종료 감지 관리가 복잡 |

### 4.2 One-shot CLI (`-p` / `run`)

`llmswitch` 기본 `delegate-cli` 방식(`omo -p`, `opencode run`, `omp -p`, `claude-local -p`)은 매 작업마다 프로세스를 새로 띄우고 결과를 받아 종료합니다.
- **장점**: 격리성·재현성·종료 코드 판정이 가장 단순하고 안정적입니다.
- **한계**: 진행 중 방향 전환(`steer`)과 대화형 전용 `/goal`·`/loop` 연속 실행을 활용할 수 없습니다.

### 4.3 Orca vs Hermes: 호출 난이도가 갈리는 이유

Hermes가 전반적으로 외부 CLI 호출이 어려운 것은 아니며, **Orca가 미리 내장한 에이전트별 어댑터(훅·플러그인·트랜스크립트 스캐너)가 Hermes에는 없어서 방식과 도구에 따라 난이도가 갈립니다.**

| 호출 방식 | Orca | Hermes Agent | 차이의 핵심 원인 |
| :--- | :--- | :--- | :--- |
| **One-shot (`-p` / `run`)** | 쉬움 | **동일하게 쉬움** | 쉘 명령 1줄로 실행·종료 (`delegate-cli`) |
| **Chat Mode — `omo`, `opencode2`** | 쉬움 | **사실상 동일하게 쉬움** | 도구 자체가 `omo host session --json`, `opencode2 run --session` / `api` CLI 클라이언트를 제공 |
| **Chat Mode — `omp` RPC / `opencode2 acp`** | 쉬움 | **약간 복잡 (브리지 1개)** | `terminal(pty=false)`이 `stdin=DEVNULL`이므로 소형 Python stdio 브리지(및 `omp`의 `goal.continuationModes` 설정) 필요 |
| **Terminal Mode (PTY/TUI)** | 안정적 | **가장 불리함 (비권장)** | Orca는 라이프사이클 훅/플러그인·트랜스크립트 스캐너로 상태를 정확히 알지만, Hermes는 순수 PTY 화면 출력만으로 완료·다이얼로그를 추정해야 함 |

- **실무 요약 1 (`omp` RPC)**: 소형 Python 브리지 스크립트 1개와 `config.yml`의 `goal.continuationModes` 설정만 한 번 준비하면 이후에는 한 줄 호출로 재사용할 수 있습니다.
- **실무 요약 2 (Terminal Mode)**: Orca와 가장 크게 격차가 나는 영역이므로, Hermes에서는 TUI 직접 조작 대신 **Chat Mode나 One-shot을 우선**합니다.
- **실무 요약 3 (Orca 병행 환경)**: Orca가 함께 설치된 PC라면 Hermes가 `orca agent launch` / `orca orchestration worker-start`를 직접 호출해 Orca의 어댑터(훅·스캐너·워크트리 관리)를 그대로 재활용할 수 있습니다.

---

## 5. Hermes Agent에서 `omo`, `opencode2`, `omp`를 Chat Mode / Terminal Mode로 호출하기

### 5.1 Hermes 도구 구조 및 핵심 제약 (**실행/소스**)

1. **Terminal Mode 지원**: `terminal(background=true, pty=true)` + `process_manage(action='write'|'submit'|'poll'|'log'|'kill')` 조합을 제공합니다.
   - Windows에서는 `pywinpty`(ConPTY), Linux/macOS에서는 `ptyprocess`를 사용합니다.
   - **`pywinpty` 미설치 주의**: 설치되어 있지 않으면 오류 없이 pipe 모드로 폴백(`pty_fallback`)되어 stdin 쓰기가 막힙니다. Windows 배포 PC에서는 Hermes가 실제 사용하는 Python 환경에서 `python -c "import winpty"`로 사전 확인하세요.
   - **리다이렉트 주의**: 명령에 `< task.md` 같은 파이프 stdin 리다이렉트가 포함되면 PTY가 자동 비활성화됩니다. PTY 기동 후 `process_manage`로 입력해야 합니다.
2. **치명적 제약 — 일반 백그라운드 실행은 `stdin=subprocess.DEVNULL`**:
   - `terminal(background=true, pty=false)`는 파이프 stdin이 닫힌 상태로 열립니다.
   - 따라서 stdio JSONL/JSON-RPC(`omp --mode rpc`, `opencode2 acp`, `omo --mode rpc`)에 `process_manage(write)`로 직접 JSON을 넣을 수 없습니다.
   - 해결 경로는 두 가지입니다:
     - **방법 A (권장)**: 도구 자체에 내장된 데몬/HTTP 서버와 CLI 클라이언트 사용 (`omo host session`, `opencode2 serve` + `api`/`run --session`) — 별도 브리지 불필요.
     - **방법 B**: Python에서 `subprocess.Popen(..., stdin=PIPE, stdout=PIPE)`를 직접 열어 중계하는 소형 브리지 스크립트 사용 (`omp --mode rpc`, `opencode2 acp`).
3. **ACP 플러그인 오해 주의**:
   - Hermes의 `acp_adapter`는 **Hermes 자신이 ACP 서버**가 되는 기능입니다.
   - 플러그인 카탈로그의 `opencode-free-acp` 같은 커뮤니티 ACP 플러그인은 외부 CLI를 **단순 LLM 프로바이더**로만 빌려 쓰며 외부 에이전트의 자율 도구 실행·권한 요청을 거부하므로, 코딩 워커 위임용 Chat Mode가 아닙니다.

### 5.2 도구별 호출 가능성 요약

| 도구 | Chat Mode (구조화 상주 세션) | Terminal Mode (상주 PTY/TUI) | `goal` / `loop` 연동 핵심 포인트 |
| :--- | :--- | :--- | :--- |
| **`omo` (`5.1.164`)** | **최우선 권장** — `omo host` + `omo host session --json` 내장 (브리지 불필요) | 가능하나 불필요 (`host session` 상위 호환) | RPC 세션에서 `/goal`(`rpc-wait-surface`)·`/ulw-loop` 활용 가능. `/loop`은 `-p`/json에서 거부 |
| **`opencode2` (`2.6.6`)** | **권장** — `opencode2 serve` + `api` / `run --session <id> --format json --auto` (브리지 불필요) 또는 `opencode2 acp` (+브리지) | 가능하나 TUI 파싱 부담 큼 | 서버 세션 스토리지에 `opencode.goal`(`/goal`) 및 `/automation` 연결됨 |
| **`omp` (`19.8.9`)** | **프로토콜 기능 최강** — `omp --mode rpc` (stdio JSONL, 소형 Python 브리지 필요) 또는 `omp acp` | 가능 (`omp --goal`, `/loop --until`, `/autoresearch`) | RPC에서 `/goal` 자동 이어가기를 쓰려면 `config.yml`에 **`goal.continuationModes: ["interactive", "rpc"]`** 필수 |

### 5.3 Chat Mode 호출 레시피 (권장)

#### ① OmO Native — 공식 `omo host session` 사용 (브리지 불필요)
Windows Named Pipe 인증까지 CLI가 자체 처리합니다.

```sh
# 1. 공유 RPC 데몬 기동 확인
omo host ensure

# 2. 세션 생성 + 초기 프롬프트(파일 입력) 전달
omo host session open --cwd "<worktree>" --model llmswitch/build --prompt @"<run-dir>/task.md" --json

# 3. 완료 대기 및 최근 메시지 확인 (<ref>는 open 결과의 세션 참조)
omo host session wait "<ref>" --json
omo host session read "<ref>" --tail 20 --messages --json

# 4. 멀티턴 추가 지시 / 진행 중 조향 / 중단 / 종료
omo host session prompt "<ref>" @"<run-dir>/followup.md" --json
omo host session steer "<ref>" "지금 테스트 실패 원인부터 확인하고 수정해라" --json
omo host session abort "<ref>" --json
omo host session close "<ref>" --json
```

#### ② OpenCode 2 — 백그라운드 서버 + `run --session` / `api` (브리지 불필요)
- **경로 A (실무 권장)**: 동일 `--session <id>`를 지정해 서버 세션을 유지합니다.
  ```sh
  # 첫 턴 (세션 생성 및 실행; stdin은 항상 닫아야 함)
  opencode2 run --agent build --session "<session-id>" --format json --auto < "<run-dir>/task.md"

  # 후속 턴 (동일 세션 컨텍스트 유지)
  opencode2 run --agent build --session "<session-id>" --format json --auto < "<run-dir>/followup.md"

  # 서버 API 직접 호출이 필요한 경우
  opencode2 api --help
  ```
- **경로 B (`opencode2 acp`)**: 표준 ACP 메서드(`initialize`, `session/new`, `session/load`, `session/prompt`, `session/cancel`, `_session/steering`)를 제공하는 상주 서버입니다. Hermes에서 호출하려면 아래 OMP 예시와 같은 `subprocess.Popen(stdin=PIPE, stdout=PIPE)` JSON-RPC 브리지가 필요합니다.

#### ③ OMP — `omp --mode rpc` + 소형 Python 브리지
먼저 RPC 모드에서 `/goal` 자동 이어가기가 동작하도록 `%USERPROFILE%\.omp\agent\config.yml` (Linux/macOS는 `~/.omp/agent/config.yml`)에 아래 설정을 추가합니다. 기본값이 `["interactive"]`뿐이라 이 설정이 없으면 RPC에서 goal이 자동 연장되지 않습니다.

```yaml
goal:
  continuationModes:
    - interactive
    - rpc
```

`omp --mode rpc`는 `type`으로 명령을 구분하는 stdio JSONL 프로토콜을 사용합니다. 주요 명령(**소스 확인**):
- `goal`: `{"id": "...", "type": "goal", "op": "create" | "get" | "resume" | "pause" | "drop", "objective": "...", "token_budget": 200000}`
- `prompt`: `{"id": "...", "type": "prompt", "message": "..."}` (완료 시 동일 `id`의 `prompt_result` 프레임 수신)
- `steer`, `follow_up`, `abort`, `get_state`, `get_entries`, `get_subagents`

아래는 Windows(cp949 환경 고려)·Linux(UTF-8) 양쪽에서 동작하는 최소 실행 가능 RPC 브리지 예시입니다.

```python
import json
import logging
import subprocess
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("omp_rpc_bridge")


def send_command(process: subprocess.Popen[str], payload: dict[str, object]) -> None:
    if process.stdin is None:
        raise RuntimeError("OMP RPC stdin pipe is not available")
    serialized_line = json.dumps(payload, ensure_ascii=False)
    process.stdin.write(serialized_line + "\n")
    process.stdin.flush()


def read_until_prompt_result(process: subprocess.Popen[str], request_id: str) -> dict[str, object]:
    if process.stdout is None:
        raise RuntimeError("OMP RPC stdout pipe is not available")
    while True:
        raw_line = process.stdout.readline()
        if not raw_line:
            raise RuntimeError("OMP RPC process terminated before returning prompt_result")
        stripped_line = raw_line.strip()
        if not stripped_line:
            continue
        event = json.loads(stripped_line)
        event_type = event.get("type")
        if event_type == "response" and event.get("id") == request_id and event.get("success") is False:
            raise RuntimeError(f"OMP RPC command failed: {event}")
        if event_type == "prompt_result" and event.get("id") == request_id:
            return event
        if event_type in {"message_end", "tool_execution_end", "auto_retry_start", "agent_end"}:
            logger.info("event=%s", event_type)


def run_omp_goal(worktree_path: Path, objective_text: str, prompt_text: str, model_id: str) -> dict[str, object]:
    command = [
        "omp",
        "--mode",
        "rpc",
        "--no-ui",
        "--auto-approve",
        "--model",
        model_id,
        "--cwd",
        str(worktree_path),
    ]
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    try:
        send_command(
            process,
            {"id": "goal-create-1", "type": "goal", "op": "create", "objective": objective_text},
        )
        send_command(
            process,
            {"id": "prompt-1", "type": "prompt", "message": prompt_text},
        )
        result = read_until_prompt_result(process, "prompt-1")
        logger.info("completed prompt_result keys=%s", sorted(result.keys()))
        return result
    finally:
        if process.stdin is not None:
            process.stdin.close()
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


if __name__ == "__main__":
    if len(sys.argv) < 4:
        logger.error("Usage: python omp_rpc_bridge.py <worktree_path> <objective> <prompt_file>")
        raise SystemExit(2)
    target_worktree = Path(sys.argv[1]).resolve()
    target_objective = sys.argv[2]
    target_prompt = Path(sys.argv[3]).read_text(encoding="utf-8")
    final_event = run_omp_goal(target_worktree, target_objective, target_prompt, "llmswitch/build")
    print(json.dumps(final_event, ensure_ascii=False, indent=2))
```

> 참고: `omp --mode rpc`의 정확한 `ready`·핸드셰이크·`--model` 조합 및 에러 응답 세부 필드는 환경 버전에 따라 달라질 수 있으므로, 실제 자동화 스크립트에 편입하기 전에 `omp` 버전 업그레이드 시 가짜/소형 프롬프트로 1회 스모크 테스트를 권장합니다. `omp acp`는 텍스트 모드 내장 슬래시 명령 디스패치(`acp-builtins.ts`)를 별도로 제공합니다.

### 5.4 Terminal Mode 호출 패턴 및 한계

- Hermes에서 `terminal(command="omp --goal '...'", workdir="<worktree>", background=true, pty=true)`처럼 기동한 뒤 `process_manage(action="poll" | "log" | "write" | "submit" | "kill")`로 상호작용합니다. Linux/macOS 환경에서는 `tmux` 세션(`send-keys` / `capture-pane`)이 대안이 됩니다.
- **권장 기준**:
  - **Chat Mode 우선**: `omo host session`, `opencode2 run --session` / `api`, `omp --mode rpc`.
  - **Terminal Mode 보조 사용**: ANSI 리페인트 파싱, 권한/신뢰 다이얼로그 처리, 프로세스가 끝나지 않아 완료 시점 판정이 어려운 한계가 있으므로, `/autoresearch`나 `/guided-goal`처럼 TUI 전용 인터랙션이 반드시 필요할 때만 제한적으로 사용합니다.

---

## 6. 무인 장기 실행 안전 체크리스트 (Windows + Linux 공통)

### 6.1 자동 승인 플래그 (권한 프롬프트 정지 방지)

| 도구 | 권장 자동 승인 옵션 | 비고 |
| :--- | :--- | :--- |
| **OmO Native** | `--permission-preset auto` (또는 `full-access`) | `-p` 비대화형은 기본적으로 확인 없이 실행됨 |
| **OMP** | `--auto-approve` (또는 `--approval-mode yolo`) | `bash.patterns` deny 규칙은 `--auto-approve`와 무관하게 유지됨 |
| **OpenCode 2** | `--auto` | `policies` deny 규칙은 `--auto`와 무관하게 유지됨(`.env` 읽기는 `--auto`에서 허용되므로 주의) |
| **Antigravity CLI** | `--mode auto` (또는 `--dangerously-skip-permissions`) | 격리된 worktree/환경에서만 `skip-permissions` 사용 권장 |
| **Claude Code** | `--permission-mode auto` (또는 `--dangerously-skip-permissions`) | `--allowedTools "Bash(<cmd>)"` 최소 허용과 `--permission-mode acceptEdits` 조합 권장 |

### 6.2 필수 가드레일

1. **작업 격리**: 모든 무인 장기 작업은 별도 `git worktree`에서 실행하고, 시작 전 `git status --short`로 추적되지 않는 필수 파일이 없는지 확인합니다.
2. **금지 동작 명시**: 프롬프트와 정책(`bash.patterns` / `policies`) 양쪽에 `git push`, `git reset --hard`, 외부 패키지 설치, 브랜치 삭제 금지를 명시합니다.
3. **종료·비용 상한 설정**:
   - `agy /goal`은 최대 반복 상한이 없으므로 프롬프트에 완료 조건과 막힘 시 보고 기준을 함께 적습니다.
   - `omp`: `--max-time`, `--max-cost`, `/goal budget <N>` 활용.
   - `opencode2`: 기본 50라운드·3회 stall 상한 존재.
   - `omo`: `tokenBudget` 및 `todo-gate` 정체 감지 내장.
4. **Windows 특이사항 체크**:
   - **`.cmd` 래퍼 금지**: `.cmd` 파일에 멀티라인 프롬프트를 인자로 넘기면 첫 줄바꿈에서 오류 없이 잘립니다. 항상 **파일 리다이렉션(`< task.md`) 또는 `@task.md` / `--query-file`**을 사용하세요.
   - **프록시 우회(`NO_PROXY`)**: 사내 프록시가 있는 PC에서 `llmswitch`(`127.0.0.1:8791`)를 쓰려면 `NO_PROXY=127.0.0.1,localhost`가 필요합니다.
   - **Hermes PTY (`pywinpty`)**: Windows에서 `terminal(pty=true)`를 쓰기 전 Hermes Python 환경에 `winpty`가 설치되어 있는지 확인합니다.
   - **Claude Code `ralph-loop`**: `hooks/hooks.json`의 `bash` 명령이 WSL bash로 해석되지 않도록 Git for Windows의 `Git/bin/bash.exe` 절대 경로로 지정합니다.
   - **문자 인코딩**: Python 브리지·훅 스크립트는 Windows `cp949` 기본값을 피하고 `encoding="utf-8", errors="replace"`를 명시합니다.
   - **stdin EOF**: `opencode2 run`과 `omp -p`는 stdin이 열려 있으면 영구 대기합니다. 파이프 대신 파일 리다이렉션 또는 `< /dev/null`을 붙이세요.
