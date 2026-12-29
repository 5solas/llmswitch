# llmswitch

여러 AI 도구가 쓰는 모델을 한 곳에서 바꿔 주는 작은 프로그램입니다. 회사 PC에 설치하는 방법은 [docs/company-setup.md](docs/company-setup.md)에 있습니다.

## 무엇을 하나요

AI 도구(Hermes, omo, opencode2, omp, Claude Code)는 글을 쓰고 코드를 고칠 때 서버에 있는 AI 모델에게 일을 시킵니다. llmswitch는 이 PC 안에서 도구와 서버 사이에 서서 요청을 전달하는 "중계기"입니다. 도구는 늘 `lead`, `build` 같은 고정된 이름만 부르고, 그 이름이 실제로 어느 모델인지는 중계기가 정합니다. 그래서 모델이 느리거나 바뀌어도 도구 설정을 고치지 않고 명령 하나로, 일하는 도중에도 바꿀 수 있습니다. 영어를 더 잘 알아듣는 모델에는 한국어 질문을 영어로 바꿔서 보내기도 합니다.

```
Hermes, omo, opencode2, omp, Claude Code
        |   "lead에게 물어봐 줘"
        v
중계기 llmswitch  (이 PC 안, http://127.0.0.1:8791/)
        |   "지금 lead는 nemotron"
        v
모델 서버  (집: DeepInfra, 회사: 회사 서버)
```

## 매일 쓰는 명령

중계기가 켜져 있어야 도구가 동작합니다. 명령 목록은 `llm`만 입력하면 나옵니다.

| 명령 | 하는 일 |
|---|---|
| `llm start` | 중계기를 켭니다. 명령 창을 닫아도 계속 켜져 있습니다 |
| `llm status` | 역할마다 쓰는 모델, 속도, 확인할 문제를 보여줍니다 |
| `llm open` | 같은 내용을 보고 바꾸는 화면을 브라우저에서 엽니다 |
| `llm use inkling` | 모든 역할의 모델을 정해 둔 조합(프리셋)으로 한 번에 바꿉니다 |
| `llm set lead inkling` | 한 역할의 모델만 바꿉니다 |
| `llm stop` | 중계기를 끕니다 |

문제가 있으면 `llm check`를 먼저 실행하세요. 무엇이 잘못됐는지와 고치는 법이 나옵니다. 컴퓨터를 켤 때 중계기도 켜지게 하려면 `llm autostart on`을 실행합니다. Claude Code는 `claude-local` 명령으로 실행합니다. 평소의 `claude`는 건드리지 않으며 중계기를 거치지 않습니다.

## 역할과 프리셋

**역할**은 일의 종류입니다. 도구는 일의 종류에 맞는 역할을 부릅니다.

| 역할 | 맡는 일 | 예 |
|---|---|---|
| `lead` (주력) | 계획을 세우고 어려운 판단을 합니다 | Hermes와의 대화, Claude Code의 opus |
| `build` (작업) | 코드를 쓰고 고칩니다 | Hermes가 일을 맡기는 작업자, opencode의 build |
| `quick` (빠른 일) | 검색, 제목 짓기처럼 가벼운 일을 합니다 | 대화 제목, Claude Code의 haiku |
| `review` (검토) | 만든 결과에서 잘못된 곳을 찾습니다 | opencode의 reviewer |
| `compact` (대화 압축) | 길어진 대화의 앞부분을 요약으로 줄입니다 | 긴 작업 도중 도구가 스스로 부릅니다 |

역할에 정해 둔 모델이 답하지 않으면 중계기가 다른 모델에게 대신 물어봅니다. 순서는 `config.toml`의 `fallback` 줄에 있습니다. 예외가 둘 있습니다.

- **`review`는 다른 모델에 넘기지 않습니다.** 대신 본 검토는 놓치는 것이 많기 때문입니다. 정해 둔 모델이 느려도 최대 14분을 기다립니다. 급하면 기다리는 중에 `llm set review nemotron`처럼 바꾸세요. 그 요청을 새 모델로 다시 보냅니다.
- **Gemma는 번역과 `quick`에만 씁니다.** 파일을 고치는 일을 맡으면 거절된 명령을 끝없이 되풀이한 적이 있습니다. 다른 역할에 넣으면 `llm set`이 거절하고, `config.toml`의 프리셋에 적으면 설정 오류로 알려 줍니다. `fallback` 줄에 있어도 `quick`만 대신 답합니다. 그래서 Nemotron과 Inkling이 모두 답하지 않으면 `lead`와 `build`는 오류를 보여줍니다.

 도구에서 `nemotron`처럼 모델 이름을 직접 고르면 그 모델에만 물어보고, 안 되면 오류를 보여줍니다.

다른 모델이 대신 답하지 않게 하려면 `config.toml`의 `fallback` 줄을 아래처럼 바꾸고 저장합니다. 다음 요청부터 모든 역할이 정해 둔 모델에만 물어봅니다. 다시 켜려면 원래 줄로 되돌립니다.

```toml
fallback = []
```

끄면 모델이 멈췄을 때 75초 뒤에 다른 모델로 넘어가지 않고, 답이 나오기 시작할 때까지 최대 240초를 기다린 뒤 오류를 보여줍니다. 그때는 `llm set lead inkling`처럼 직접 바꾸세요.

직접 만든 프로그램이 느린 모델을 더 오래 기다려야 하면, 요청에 `x-llmswitch-wait-s` 헤더로 초를 적습니다(최대 3600). 그 요청만 더 오래 기다리고, 다른 도구의 제한은 그대로입니다.

**프리셋**은 역할마다 쓸 모델을 미리 정해 둔 조합입니다.

| 프리셋 | lead | build | quick | review | compact | 언제 |
|---|---|---|---|---|---|---|
| `nemotron` | nemotron | nemotron | gemma | inkling | nemotron | 평소 (기본값) |
| `inkling` | inkling | nemotron | gemma | inkling | nemotron | Inkling이 빠른 날 |
| `no-inkling` | nemotron | nemotron | gemma | nemotron | nemotron | Inkling을 전혀 못 쓰는 날. Nemotron이 혼자 한 검토는 놓치는 것이 많으니 그대로 믿지 마세요 |

`llm use`와 `llm set`으로 바꾼 것은 아직 답이 시작되지 않은 요청부터 적용되고, 중계기를 껐다 켜도 남습니다. 느린 모델을 기다리던 요청은 새 모델로 다시 보냅니다. 조합 자체를 고치려면 `config.toml`의 `[presets.이름]` 묶음을 고칩니다.

## 긴 대화와 압축

모델마다 한 번에 읽을 수 있는 길이가 다릅니다. 이 길이는 `config.toml`의 `context` 줄에 적습니다. 중계기는 도구에게 **역할마다 다른 길이**를 알려 줍니다. 그 역할에 프리셋이 정해 둔 모델 중 가장 짧은 길이에서, 답에 쓸 길이와 약간의 여유를 뺀 값입니다. 처음 설정에서는 이렇습니다.

| 역할 | 모델의 `context` | 답의 최대 길이 `output` | 도구에 알려 주는 길이 |
|---|---|---|---|
| `lead`, `build`, `review`, `compact` | 1048576 | 65536 | 933888 |
| `quick` | 131072 (Gemma) | 16384 (적지 않았을 때의 값) | 108953 |

대화가 이 길이에 가까워지면 도구가 앞부분을 요약으로 줄입니다. 이것이 **압축**이고, `compact` 역할의 모델이 맡습니다.

| 도구 | 압축을 시작하는 때 (알려 준 길이에서) | 압축하는 모델 |
|---|---|---|
| Hermes, omp | 80% | `compact` |
| opencode2 | 85% | `compact` |
| omo | 62%. 더 늦게 시작하면 omo가 오래된 대화를 알리지 않고 버립니다 | `compact` |
| Claude Code | 거의 다 찼을 때 | 대화하던 모델. 따로 고를 수 없습니다 |

- 압축하는 모델을 바꾸려면 `llm set compact inkling`처럼 실행합니다. `lead`만큼 긴 입력을 받는 모델을 고르세요. 더 짧은 모델을 고르면 도구가 너무 일찍 압축하거나 앞부분을 빠뜨릴 수 있습니다. 그런 모델을 고르면 `llm set`과 `llm status`, `llm open` 화면이 알려 주고, 프리셋에 적은 모델은 `llm check`가 알려 줍니다.
- 압축은 영어로 바꿔 보내지 않습니다. 대화 전체를 번역하면 몇십 초에서 몇 분이 더 걸리기 때문입니다.
- 질문이 모델이 받는 길이보다 길면, 중계기가 `fallback` 줄에서 더 긴 입력을 받는 모델을 찾아 대신 물어봅니다. `review`는 넘기지 않으므로 오류를 보여줍니다.
- 답이 `output`보다 길어지면 거기서 잘립니다. 생각하는 분량도 들어갑니다. 도구가 긴 파일을 쓰다가 잘리면 그 쓰기는 버려지거나 파일이 일부만 저장되어 일이 끝나지 않을 수 있습니다. 최근 1시간에 이런 일이 있었으면 `llm status`와 `llm open` 화면이 어떻게 고칠지 알려 줍니다. Hermes와 직접 나누는 대화는 길이를 정하지 않고 요청하므로 서버가 정한 길이에서 잘립니다.
- `output`은 `context`의 6분의 1을 넘기지 마세요. 늘린 만큼 입력에 쓸 길이가 줄어들고, 너무 길면 omo가 켜지지 않습니다.
- `context`, `output`이나 프리셋의 모델을 바꿨으면 `llm install`을 다시 실행하고 도구를 닫았다가 여세요.
- DeepInfra의 Nemotron은 262144까지만 받습니다. 집에서는 그 값으로 적으세요.

## 추론 강도

모델이 답하기 전에 얼마나 생각할지는 `config.toml`의 모델 묶음에 있는 `thinking` 줄로 정합니다. 저장하면 다음 요청부터 적용되고, 도구가 보낸 값은 이 값으로 바뀝니다. 모델마다 실제로 통하는 값이 다릅니다.

| 모델 | 고를 만한 값 | 참고 |
|---|---|---|
| nemotron | `off`, `medium`, `high` (기본값) | `medium`은 생각을 절반 이하로 줄여 더 빨리 답합니다. `low`는 `high`와 같습니다. Claude Code에서는 `medium`도 `high`와 같습니다 |
| gemma | `off` (기본값) | 켜면 답이 몇 배 늦어집니다 |
| inkling | `off`, `low`, `high` (기본값) | `medium`은 `high`와 거의 같습니다 |

`thinking_style`은 이 값을 서버에 전하는 방법입니다. nemotron에는 `"template"`이 있어야 `medium`이 통합니다. DeepInfra에서 잰 결과이므로 회사 서버에서는 다를 수 있습니다. 재는 방법과 자세한 결과는 [docs/research/2026-12-22-thinking-levels.md](docs/research/2026-12-22-thinking-levels.md)에 있습니다.

## 영어로 바꿔 보내는 모델

처음에는 **Nemotron만** 질문을 영어로 받습니다. Gemma와 Inkling은 한국어 원문을 그대로 받습니다. 번역은 Gemma가 합니다.

- 코드 블록(```` ``` ````), 백틱(`` ` ``)이나 따옴표 안의 글, 파일 경로, 인터넷 주소는 번역하지 않고 그대로 보냅니다.
- 그 밖의 숫자와 `retry_count` 같은 코드 이름은 번역한 뒤에 빠지지 않았는지 검사합니다. 빠졌으면 한 번 더 번역합니다.
- 번역에 실패하거나 다시 해도 빠지면 한국어 원문을 보냅니다. 꼭 그대로 전해야 하는 코드는 백틱으로 감싸세요.
- 한국어 질문에는 한국어로 답하는지 보려고 중계기가 답의 첫 200자를 먼저 읽습니다. 그래서 답의 첫 글자가 보통 0.3~1초, 대개 길어도 2초 늦게 나옵니다. 답이 코드로 시작하면 10초까지, 영어로 나온 답은 다 받아 한국어로 바꿀 때까지 기다립니다. 이 확인을 끄려면 `config.toml`의 `[translation]` 묶음에 있는 `answer_korean = true`를 `false`로 바꿉니다. Claude Code와 `quick` 역할의 답은 확인하지 않으므로 늦어지지 않습니다. 끄면 한국어로 답하라는 부탁도, 영어로 나온 답을 한국어로 바꾸는 일도 하지 않으므로 답이 영어로 나올 수 있습니다.
- 번역을 더 잘하는 모델은 그만큼 기다리게 합니다. 정해 둔 문장 20개를 세 번씩 번역해 보니 `translator = "inkling"`은 틀린 곳이 없었고 Gemma는 한 문장을 늘 같게 틀렸습니다. 하지만 Inkling이 느린 날에는 한국어 질문마다 그 모델을 기다립니다. 자세한 내용은 [docs/research/2026-12-17-live-comparisons.md](docs/research/2026-12-17-live-comparisons.md)에 있습니다.

| 하고 싶은 일 | 방법 |
|---|---|
| 바로 끄거나 켜기 | `llm translation nemotron off` 또는 `llm translation nemotron on` |
| 처음 값을 바꾸기 | `config.toml`의 모델 묶음에서 `translate = true` 줄을 넣거나 지웁니다 |
| 번역하는 모델 바꾸기 | `config.toml`의 `[translation]` 묶음에서 `translator` 줄을 고칩니다. 이 모델에는 `translate = true`를 쓸 수 없습니다 |
| 이번 질문만 영어로 답 받기 | 질문 맨 앞에 `!en `(뒤에 빈칸 하나)을 씁니다. `!`로 시작하는 글을 자기 명령으로 여기는 도구에서는 통하지 않을 수 있습니다 |

## 제대로 되고 있는지 보기

| 궁금한 것 | 보는 법 |
|---|---|
| 요청이 어느 모델로 갔나 | `llm open` → "현황" 탭 → "최근 요청". 도구, 역할, 실제 모델, 다른 모델이 대신 답했는지가 나옵니다 |
| 질문이 영어로 잘 바뀌었나 | `llm open` → "변환" 탭. 최근 50건의 원문과 영어를 나란히 보여줍니다 |
| 이 문장은 어떻게 바뀌나 | `llm translate 이 파일만 고쳐 줘` |
| 번역 품질은 괜찮나 | `llm translate --check`가 정해 둔 문장 20개를 번역해 빠진 뜻이 있는지 검사합니다. 뜻이 맞는지는 직접 읽어 보세요 |
| 중계기를 거치지 않는 도구가 있나 | `llm check`의 14번(중계기 우회)이 설정을 검사합니다. `llm test`는 도구마다 실제로 질문을 보내 보고, 중계기에 기록이 없으면 "중계기 우회"라고 알려줍니다 |
| 여러 요청을 한꺼번에 보내도 되나 | `llm test --parallel 24` |

`llm test`, `llm check`, `llm translate`는 실제 모델을 부르므로 사용료를 내는 서버에서는 요금이 조금 듭니다.

## 원래 설정으로 되돌리기

아래 명령을 차례로 실행합니다. `restore`는 도구 설정을 `llm install`을 처음 실행하기 전으로 되돌립니다. `llm` 명령과 자동 시작도 함께 없어지므로 마지막에 실행합니다.

```
llm stop
llm restore
```

설치한 뒤에 직접 고친 내용이 있으면 따로 보관하고 그 폴더를 알려줍니다. 설치할 때마다 만든 백업은 되돌리기가 끝나면 지웁니다. 끝나면 도구를 닫았다가 여세요. 다시 쓰려면 `llmswitch` 폴더에서 `uv run llm install`과 `uv run llm start`를 실행합니다.

인터넷 없이 설치한 PC에서는 `uv run llm` 대신 `.venv\Scripts\llm`을 씁니다.

## 파일이 있는 곳

| 위치 | 내용 |
|---|---|
| `llmswitch` 폴더의 `config.toml` | 직접 고치는 유일한 설정 파일. 저장하면 다음 요청부터 적용됩니다. 역할의 모델을 바꿨다면, 그 다음 요청이 올 때 기다리던 요청도 새 모델로 옮깁니다. `context`, 프리셋, 모델 목록을 바꿨으면 `llm install`도 다시 실행합니다 |
| `%USERPROFILE%\.llmswitch\state.json` | `llm use`, `llm set` 등으로 바꾼 값. `config.toml`보다 우선합니다 |
| `%USERPROFILE%\.llmswitch\logs` | 요청 기록 30일치와 중계기 기록. 질문과 답변 내용은 남기지 않습니다 |
| `%USERPROFILE%\.llmswitch\cache.sqlite3` | 번역한 문장과 그 원문. 30일 동안 쓰이지 않으면 저절로 지워집니다. 바로 모두 지우려면 `llm cache clear` |
| `%USERPROFILE%\.llmswitch\backups` | 도구들의 원래 설정. 그 안에 적혀 있던 키도 그대로 들어 있으니 **다른 사람에게 보내지 마세요.** `llm restore`가 쓰므로 지우지도 마세요 |
| `%USERPROFILE%\.local\bin` | `llm`과 `claude-local` 명령 |

llmswitch는 키를 어느 설정 파일에도 적지 않고 환경 변수에서 읽습니다(집은 `DEEPINFRA_API_KEY`, 회사는 `LLMSWITCH_COMPANY_KEY`). 다만 설치 전의 도구 설정에 키가 적혀 있었다면 그 키는 위의 `backups` 폴더에 남습니다. Hermes의 `.env`는 설치가 실제로 바꿨을 때만 복사합니다. 도구마다 바뀌는 설정 파일은 `llm install --dry-run`이 모두 보여줍니다.

## 알아 둘 한계

- **작업자 도구는 묻지 않고 일합니다.** Hermes가 부르는 omo, opencode, omp는 파일을 고치고 명령을 실행할 때 허락을 구하지 않습니다. 중요한 파일은 먼저 git에 커밋해 두세요.
- **`claude-local`도 파일을 지울 수 있습니다.** `acceptEdits` 방식으로 실행하면 작업 폴더 안의 파일은 묻지 않고 고치고 지웁니다.
- **Hermes의 작업자로 쓰는 `claude-local`은 작업 폴더 안의 파일을 고치고 지우는 일과 점검 명령 말고는 실행하지 못하고 커밋도 못 합니다.** 커밋은 Hermes가 대신 합니다. 작업자가 보고서에 "고쳤다"고 써도 실제로는 거절당했을 수 있으니, 점검 명령의 결과만 믿으세요.
- **`quick`의 기본 모델인 Gemma는 Claude Code에서 파일을 고치는 일에 맞지 않습니다.** 거절당한 명령을 끝없이 되풀이한 적이 있습니다. 그런 일은 `claude-local --model build`나 `claude-local --model lead`처럼 `build`나 `lead`로 시키세요. 그냥 `claude-local`은 `lead`를 씁니다.
- **opencode의 금지 명령은 완전하지 않습니다.** `git push` 같은 명령을 막아 두었지만 `git -C . push`처럼 다르게 쓰면 통과합니다. 실수를 줄여 줄 뿐입니다.
- **Claude Code에는 길이를 하나만 알려 줄 수 있습니다.** 그래서 `quick`에도 `lead`의 길이가 적용됩니다. `quick`이 받는 길이를 넘은 질문은 중계기가 더 긴 모델에게 넘깁니다.
- **중계기의 속도에는 끝이 있습니다.** Python 프로그램이라 모든 요청을 합쳐 1초에 약 19,000토큰(글자 조각)까지 전달합니다.
- **중계기를 껐다 켜면 진행 중인 요청이 끊깁니다.** 모델만 바꿀 때는 끄지 말고 `llm use`나 `llm set`을 쓰세요.
- **`llm install` 전에 열어 둔 도구는 예전 설정을 계속 씁니다.** 닫았다가 다시 여세요. Hermes는 새 대화를 시작해야 합니다.

## 에이전트 활용 자료

- [docs/research/2026-12-25-agent-goal-loop-and-invocation.md](docs/research/2026-12-25-agent-goal-loop-and-invocation.md): `omo`, `omp`, `opencode2`, `agy`, `claude`, `hermes`의 `goal`/`loop` 장기 실행 기능 비교와 Orca·Hermes에서의 Chat Mode(RPC/API/ACP)·Terminal Mode(PTY) 호출 가이드
