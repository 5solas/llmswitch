# llmjob 끼워 넣기 시험 결과 (2026-12-29, 세 번째 시험까지)

방법: 임시 홈 + 가짜 모델 서버(127.0.0.1) + 가짜 `llmjob.exe`(진짜는 아직 없음). 실제 설정, 키, 유료 호출은 쓰지 않음.
버전: Hermes 2026.9.24(Python 3.14.9), omp 19.8.9, opencode 2.6.6, Windows 11 Pro 10.0.26300.
시험 도구와 기록: 첫 시험 `%TEMP%\llmjob-plug\`, 두 번째 시험 `%TEMP%\llmjob-open\plug\`(`t\`에 화면과 출력), 세 번째 시험(고친 파일) `%TEMP%\llmjob-open\plugfix\`. 지워질 수 있음.
**확인** = 돌려 봄, **소스** = 읽기만 함.

## 도구별 결과

| 질문 | Hermes | omp | opencode2 |
|---|---|---|---|
| 화면에서 `/job 글`(100KB까지), 글 그대로, 작업 폴더, 모델 요청 없음 | **확인** | **확인** | **확인** |
| `/job`만 치면 상태 | **확인** | **확인** (화면, `-p`) | **확인** (화면, `run`) |
| `/job` 바로 뒤 줄바꿈 | **확인: 됨** | 화면은 **확인: 됨**. **`omp -p`는 안 됨**: 글이 모델로 감(확인) | **확인: 됨** |
| 화면 없는 실행에서 `/job` | **확인: 됨.** `-z`, `chat -q`, `--query-file`, `stream-json` 모두 모델 요청 없음. **줄표가 바뀜**(함정 2) | **확인: 됨** (`omp -p`) | **확인: 됨.** 아래 "opencode2 run" |
| 한국어 안내: llmjob이 없음, 프로그램이 아닌 파일, 글 100KB를 읽지 않고 끝남, 30초 넘게 멈춤 | **확인** | **확인** | **확인** |
| 느린 `/job` 동안 화면 | **막힘.** 다음 글과 명령은 줄을 서서 기다림. 30초가 지나거나 Ctrl+C를 누르면 풀림. Ctrl+C를 누르면 그 답은 안 보임 | 안 막힘. 글은 모델로, 다음 `/job`은 바로 실행 | 안 막힘 (같음) |
| 스킬이 모델에 보임 | **확인.** 목록에 60자까지 | **확인.** 설명 전체 | **확인.** 설명 전체 |
| 모델이 글을 파일로 쓰고 셸로 `llmjob run --file` | **확인** (`terminal`) | **확인** (`bash`) | **확인** (`shell`) |
| 파일 수정 가로채기 | 시험 안 함. `pre_tool_call` 있음(소스) | 시험 안 함. `tool_call`에서 `{block: true}`(예제) | 시험 안 함. `execute.before` 있음(소스) |

## 모델이 부른 `llmjob run`이 제한 시간을 넘으면 (확인)

| 도구 | 기본값 | 넘으면 |
|---|---|---|
| Hermes `terminal` | 180초 | **강제로 끝냄**(종료 코드 124). 처음부터 600초 넘게 달라고 했을 때만 뒤로 돌림 |
| omp `bash` | 60초에 뒤로 돌림, 300초가 끝 | 300초에 **강제로 끝냄** |
| opencode2 `shell` | 120초(최대 600초, 도구 설명) | 뒤로 돌리고 끝까지 둠. `run`도 끝날 때까지 기다림 |

- **강제로 끝낼 때 따로 띄운 작업자도 함께 죽음**(Hermes, omp). `llmjob run`이 이미 끝났으면 작업자는 남음.
- 중간 프로그램을 거쳐 띄우면 Hermes에서는 남고 omp에서는 그래도 죽음. omp가 어떻게 찾는지는 모름.

그래서 **`llmjob run`은 번호만 주고 1~2초 안에 끝나야 합니다.** 작업자에게 출력 통로를 물려주지 않아야 합니다. 물려주면 omp와 opencode2의 `/job`은 일을 맡기고도 30초를 기다린 뒤 "답하지 않아"라고 합니다(확인). Hermes는 답을 파일로 받아 기다리지 않습니다.

**`/job`의 제한은 30초입니다(확인).** 넘으면 부른 `llmjob`만 끝내고 한국어로 알립니다. 따로 띄운 작업자는 남습니다. 일이 이미 맡겨졌을 수 있어, 다시 맡기기 전에 `/job`으로 보라고 안내합니다.

## 작업자가 남는가 (확인)

| 끝난 것 | 결과 |
|---|---|
| `hermes gateway stop` | 남음 (`/job`과 셸 모두) |
| 게이트웨이를 띄운 창 닫기 | 남음. 게이트웨이도 남음 |
| omp의 터미널 닫기, `/exit` | 남음 |
| opencode2의 터미널 닫기, `opencode2 service stop` | 남음 |

- 창 닫기는 두 가지로 봄: 터미널 프로그램이 사라짐, 보통 콘솔 창에 닫기 신호를 보냄(숨긴 창).
- **`DETACHED_PROCESS`로 띄우면 안 됨.** `.venv`의 `python.exe`가 Python을 한 번 더 띄우면서 **작업자마다 터미널 창이 화면에 뜸.** 첫 시험이 이 방법이었음.
- 쓸 것: `CREATE_NO_WINDOW + CREATE_NEW_PROCESS_GROUP + CREATE_BREAKAWAY_FROM_JOB`, 표준 입출력은 `DEVNULL`. 창이 뜨지 않고 위의 경우에 모두 남음. `BREAKAWAY`가 거절되면 빼고 다시 띄울 것(거절된 적은 없음).
- 아무 설정 없이 띄운 작업자는 omp의 셸에서 부른 경우 터미널과 함께 죽음.

## opencode2 run

`run`은 명령을 모르고 글을 모델에 보냄. `chat.message` 같은 고리는 이 버전에 없음. 대신 두 고리로 막음(확인):

1. `ctx.session.hook("prompt")`: 글이 `/job`으로 시작하면 llmjob을 부름.
2. `ctx.session.hook("http.request")`: 그 대화의 제목 요청과 답 요청에 `event.response`로 llmjob의 답을 대신 넣음. 모델 서버에는 아무것도 가지 않음.

- 두 번째 고리는 `/job`이 왔을 때만 걸고 답한 뒤 풂. 두 가지 예외가 있음:
  - `run -c`에서는 제목 요청이 없어 고리가 풀리지 않고 남음(소스).
  - **그 대화가 일하는 중에 `run -c "/job ..."`를 하면 하던 일이 말없이 멈춤**(확인). 고리는 누가 보냈든 그 대화의 다음 모델 요청에 답함. 이때는 화면에서 `/job`을 치거나 새 대화로 할 것.
- 답을 chat completions 형식으로 만들므로 llmswitch처럼 `@ai-sdk/openai-compatible`로 이은 모델에서만 됨.

## 파일과 놓을 자리

| 파일 | 놓을 자리 |
|---|---|
| `hermes\llmjob\` (`plugin.yaml`, `__init__.py`) | `<HERMES_HOME>\plugins\llmjob\`, 그리고 `config.yaml`의 `plugins.enabled`에 `llmjob` |
| `omp\llmjob.ts` | `%USERPROFILE%\.omp\agent\extensions\` |
| `opencode\llmjob.js` | `%USERPROFILE%\.config\opencode\plugins\` |
| `skill\SKILL.md` (셋이 같은 글) | Hermes `<HERMES_HOME>\skills\llmjob\`, omp `.omp\agent\skills\llmjob\`, opencode `.config\opencode\skills\llmjob\` |

- 두 번째 시험에서 네 파일의 결함을 찾아 고쳤고, 고친 파일을 세 도구에서 다시 돌렸음. 진짜 `llmjob`과는 아직 돌려 보지 못했음.
- 셋 다 `%LOCALAPPDATA%\llmjob\llmjob.exe`를 절대 경로로 부름. `LLMJOB_EXE`로 바꿀 수 있음. **`.exe`여야 함.** Bun과 Node는 `.cmd`를 셸 없이 못 띄움(`EINVAL`, 도구 없이 확인).
- 글은 `llmjob run -`의 **표준 입력**(UTF-8)으로 넘김. 답도 UTF-8로 출력해야 함.
- 스킬은 `llmjob run --file <파일>`을 씀. `llmjob`이 이 명령을 갖추고 PATH에 있어야 하며, 파일(UTF-8)은 답하기 전에 다 읽어야 함.

## 스킬

**글은 임시 폴더의 파일로 넘깁니다.** 모델이 셸에서 표준 입력으로 넘기는 방법은 도구마다 달라 믿을 수 없었습니다(확인. 따옴표와 기호가 섞인 한국어 9KB):

| 도구 | 모델이 받는 셸 | 표준 입력 (`llmjob run -`) | 임시 폴더의 파일 |
|---|---|---|---|
| Hermes | Git Bash | 글에 `&`가 있으면 **거절** | 글자 하나까지 같음 |
| omp | 자체 bash | 됨 | 같음 |
| opencode2 | Windows PowerShell 5.1 | 한글이 **`???`로 바뀌고도 성공으로 보임.** 인코딩을 정해 주면 되지만, 작은따옴표 등이 든 줄은 허락을 묻고 `run`에서는 거절 | 같음 |

cmd를 주는 도구는 없었습니다. 프로젝트 폴더에는 파일을 만들지 않습니다.

머리말의 설명은 따옴표로 감쌉니다. 설명 안의 `: ` 때문에 올바른 YAML이 아니었습니다. 지금은 PyYAML로 읽히고 세 도구의 목록에 나옵니다(확인).

Hermes는 60자를 넘으면 낱말 끝에서 자름(최대 57자쯤과 `...`). 옛 설명은 `Hand code changes to the llmjob harness. Use it whenever...`로 보여 **언제 쓰는지가 잘렸음.** 새 설명은 앞 56자에 언제와 무엇을 함께 넣음:

`Any code change beyond a line or two: give it to llmjob...` (Hermes의 모델 요청에서 확인)

## 함정

1. **Hermes에서 작업 폴더를 얻는 방법.** 플러그인은 게이트웨이에서 돌아 `os.getcwd()`는 설치 폴더임. `resolve_agent_cwd()`도, 공식 `ctx.session_cwd()`도 **`-z`와 `chat -q`에서는 홈 폴더를 줌**(확인. 화면에서는 맞음). 그래서 대화의 `policy.cwd`만 읽음. 내부 함수라 다른 버전에는 없을 수 있음. **폴더를 읽지 못하거나 홈 폴더이면 시작하지 않고 한국어로 알림**(확인). 설정이 `plugins.isolation: host`(기본값 아님)이면 폴더를 읽을 수 없어 `/job`을 쓸 수 없음. 전의 파일은 이때 홈 폴더에서 말없이 시작했음.
2. **화면 없는 Hermes는 글의 줄표를 바꿈**(확인). `—`는 `--`로, `–`는 `-`로 바뀌어 `1–3`이 `1-3`이 됨. 화면에서는 그대로임. 글자가 중요하면 `llmjob run`을 직접 쓸 것.
3. Hermes 플러그인이 예외를 내면 화면 없는 실행에서는 `Unknown command`만 보임(확인). 그래서 모두 잡아 한국어로 답함.
4. 모델의 셸 명령은 **새로 연 도구의 PATH**를 씀(Hermes, opencode2에서 확인. 전의 추정은 틀렸음). 플러그인은 서버가 뜰 때의 환경 변수를 봄. `LLMJOB_EXE`를 바꾸면 `hermes gateway stop`, `opencode2 service stop`을 할 것.
5. Hermes `quick_commands`는 뒤에 붙인 글을 버리고(확인) 30초에 끊김(소스). `/job`에는 쓸 수 없음.
6. omp에는 `/jobs`가 이미 있음. 그래서 `/job` 하나만 씀.
7. `omp -p`에는 `input` 고리가 없음. `/job` 뒤에는 줄바꿈이나 탭이 아니라 **빈칸**을 넣을 것.
8. `opencode2 run`이 도는 중에 같은 홈에서 화면을 새로 열면, 새 서버가 그 대화를 "서버가 다시 시작됨"으로 보고 모델을 한 번 더 부름(두 시험에서 모두 나타남. 되풀이됨).
9. opencode와 omp는 작업 폴더 위쪽의 `.claude\skills`, `.agents\skills`도 읽어 실제 홈의 스킬이 섞임. opencode에서는 목록이 매우 길어짐.
10. Git Bash는 `/job` 같은 인수를 경로로 바꿈. 시험할 때 `MSYS_NO_PATHCONV=1`(`env -i`를 쓰면 그 안에도).

## 회사 PC에서 먼저 할 시험

상태(`/job`)가 아니라 **작업 폴더를 알려 주는 일**을 맡깁니다. 폴더가 틀려도 상태는 성공처럼 보이기 때문입니다. 이름에 한글과 빈칸이 있는 프로젝트 폴더에서:

```
hermes -z "/job 파일은 고치지 말고, 지금 작업 폴더의 전체 경로만 알려 주세요"
```

- 결과에 그 프로젝트 폴더가 나와야 합니다. `omp -p`와 `opencode2 run`으로도 같은 글을 맡깁니다.
- "작업 폴더를 알 수 없습니다"가 나오면 그 버전의 Hermes에서는 `/job`을 쓸 수 없습니다. 끝의 (이유: ...)를 적어 둡니다.
- "시작하지 못했습니다"가 나오면 회사의 보안 프로그램이 `llmjob.exe`를 막았는지 봅니다.

## 시험하지 않은 것

- 진짜 `llmjob`, 실제 모델이 스킬을 스스로 고르고 그대로 따르는지, 수정 가로채기, 회사 PC의 버전
- 보안 프로그램이 막은 `llmjob.exe`, opencode2가 PowerShell 5.1이 아닌 셸을 쓰는 PC
- Hermes의 다른 화면(`hermes --tui`): 이 PC에 그 파일이 없어 열리지 않음
- 로그아웃과 PC 끄기. 작업자는 끝난다고 보고 이어서 하는 기능이 필요함
