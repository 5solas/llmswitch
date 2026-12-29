# 하네스 개발 인계 (2026-12-29)

새 세션은 이 문서부터 읽습니다. 표시: **[승인]** 사용자가 정하거나 승인함, **[제안]** Claude가 제안만 함, **[미확인]** 확실하지 않음.
이 저장소의 원격은 **공개**입니다. 키는 절대 적지 않습니다. 회사 환경의 자세한 사실은 `docs/company-harness-probe/results/company-info.md`(아래 "회사 정보 문서")에 있습니다.

## 1. 목표

- **무엇을:** llmswitch 옆에서 도는 새 코딩 하네스(가칭 `llmjob`). 개발 요청을 받아 정해진 순서대로 세 모델(Inkling, Nemotron, Gemma)에게 일을 시키고, 직접 돌려 본 결과로만 "됐다"고 말합니다.
- **왜:** 가장 나은 모델 Inkling은 붐비면 거의 못 쓰고, 늘 빠른 Nemotron은 세 가지 실수가 잦습니다: 다 했다는데 안 됨, 시키지 않은 곳까지 고침, 되던 기능을 망가뜨림. 대상 코드에는 자동 시험이 없습니다.
- **완료 기준:** 인계 문서(B) 9장의 1~13단계를 마치고(14단계는 요금 상한 때문에 건너뜀), 회사로 가져간 첫날부터 모든 기능이 동작할 것. 그 뒤 회사에서 Inkling이 "열린 자리"만 실측으로 채웁니다. Hermes, omp, opencode2 모두에서 쓸 수 있어야 합니다 **[승인]**.

세 문서는 `docs/superpowers/specs/2026-12-29-harness-`로 시작하며, 이 문서에서 A(`design.md`), B(`handover.md`), C(`rules.md`)라고 부릅니다. 서로 어긋나면 A와 B가 C를 이깁니다.

## 2. 현재 상태

두 저장소에서 일합니다. 무엇이 커밋되고 푸시됐는지는 `git log`가 맞습니다.

| 저장소 | 상태 |
|---|---|
| llmswitch (`D:\work\llmswitch`, `build-v1`) | 개선 다섯: 요청마다 기다릴 시간(`x-llmswitch-wait-s`), 프리셋을 바꾸면 새 모델로 다시 보내기, 속도 표시, **`review`는 넘기지 않고 기다리기**, **Gemma는 번역과 `quick`에만**. 시험, Neon과 Claude의 검토, 푸시까지 끝남 |
| llmjob (`D:\work\llmjob`, `main`) | 1차를 만드는 중. 작업별 진행과 결정은 `D:\work\llmjob\.superpowers\sdd\2026-12-29-llmjob-phase-1\progress.md`. 1차와 2차가 끝나면 푸시 |

`docs/research/2026-12-23-prompt-language.md`와 `docs/research/prompt-language/`는 **이 작업의 것이 아니라** 커밋하지 않고 남겨 두었습니다. 건드리지 말 것.

**끝난 것**
- A, B, C 작성과 두 차례 병렬 검토(Neon과 Claude) 반영. 머리말은 아직 "승인 대기"라고 적혀 있음.
- 1단계 측정의 실행기 `docs/research/harness/look.py`.
- 예제 파일(`docs/research/harness/data/examples/<커밋>.txt`) 12개 모두: 고치기 전후 소스에서 값이 맞는 것을 확인함.
- 1단계 측정 프로그램 `docs/research/harness/measure.py`와 `plant.py`(고장 심기). Neon과 Claude의 검토를 반영함. 돈을 낸 답은 `%TEMP%\llmswitch-harness\step1`에 남아 다시 사지 않으며, 쓴 돈은 `docs/research/harness/data/spent.jsonl`에 쌓임.
- 끼워 넣기 파일을 `docs/research/harness/plug/`로 옮김.
- llmswitch 개선 다섯(위 표).
- 남은 질문 다섯 가지의 조사와 재검토. 원문은 `%TEMP%\llmswitch-harness\try\wf\*.json`.
- 세 도구에 끼워 넣는 시험의 핵심(임시 홈, 가짜 모델): 화면에서 `/job 글`이 Hermes, omp, opencode2 모두에서 **모델 요청 없이** 정확한 글과 작업 폴더로 `llmjob`을 시작함. 공통 스킬 하나가 셋 모두에서 보임. 따로 띄운 작업자는 도구의 실행이 끝난 뒤에도 일을 마침. 파일, 놓을 자리, 함정은 `docs/research/harness/plug/RESULTS.md`.

**1단계 측정: 끝남.** 결과는 측정 문서 11번. (가) 12건 중 3건(미달), 작게 나눈 22건 중 8건(합격선에 딱 걸림). (나) 어느 리뷰도 두 기준을 함께 넘지 못함. (다) 재지 않음(그 기능을 뒤로 미룸). 더 잰 것: Nemotron도 작은 22건 중 7건을 답 하나로 맞힘. 입력 40개의 전후 비교는 틀린 코드 14개 중 3개만 드러내 첫 버전에서 뺌.

**진행 중:** llmjob 1차(`run`, `show`, `apply`, `undo`).

**시작 안 함:** llmjob 2차(`fix`, `resume`, 답을 받는 중에 프리셋 따라가기), 그다음 C/C++ → Rust → TypeScript. 세 도구의 `/job`은 파일이 준비되어 있음(`docs/research/harness/plug/`, `llmjob run --file`이 있어야 함).

## 3. 확정된 결정

**[승인] 사용자가 정한 것**

| 결정 | 이유 | 버린 대안 |
|---|---|---|
| A, B, C의 큰 틀 | 2026-12-29 "큰 틀 제안 승인" | A 9장: Hermes 절차서만 고치기, omo나 omp 같은 CLI에 구현 맡기기, llmswitch 안에 넣기 |
| 프리셋은 사용자만 바꿈. 하네스는 작업 중에도 따라감 | 사용자 정정 | 상황을 보고 자동으로 바꾸기 |
| 역할의 실제 모델이 바뀌어도 동작해야 함. 모델 이름이 아니라 설정으로 판단(C 1장) | 사용자 조건 | 모델 이름을 코드에 적기 |
| 실행할 때는 회사의 세 모델만 쓰고 거기에 최적화 | 회사에서 Claude와 Neon을 못 씀 | 실행 중에 외부 모델 쓰기 |
| Nemotron은 늘 감독하고 큰 변경은 맡기지 않음 | 위의 세 가지 실수 | Neon이 낸 "Nemotron을 코드에서 완전히 빼기" |
| 회사 화면에 보인 기존 하네스는 무시하고 새로 만듦 | 사용자 지시 | 기존 것 고치기 |
| 틀은 여기서 확정해 잠그고, 세부는 회사에서 Inkling이 주도해 실측으로 완성(측정은 퇴근 뒤와 낮 모두 가능) | 여기서는 토큰에 돈이 듦 | 여기서 모두 재기 |
| GitHub에 올려 회사에서 받음 | 압축 파일은 필요 없음 | B 3장의 압축 꾸러미(고쳐야 함) |
| 하네스는 **따로 만든 공개 저장소 https://github.com/5solas/llmjob** (2026-12-29 확인, 비어 있음). 회사 서버의 한도는 적어도 되고 키만 없으면 됨 | 하네스가 llmswitch와 별개 | llmswitch 저장소에 넣기, 비공개 저장소. `5solas/llmgob`은 오타로 만든 것이라 쓰지 않음 |
| 발동은 사용자가 직접: 터미널의 `llmjob run "…"`, 또는 도구 안의 `/job …`(도구의 코드가 처리). 스킬로 도구가 일을 넘길 수도 있음. 승인과 적용은 늘 Windows 확인 창 | 제안을 승인함 | **편집을 모두 자동으로 가로채기(승인하지 않음).** 선택 설정으로 넣는 것도 승인받은 적 없음 |
| DeepInfra(gemma, nemotron, inkling) 요금은 **모두 합쳐 16달러까지**. 그 안에서는 단계마다 다시 허락받지 않아도 됨 | 사용자 결정. Claude와 `agy`는 정액제라 세지 않음 | B 9장의 "단계마다 허락"과 14단계(혼자서 약 16달러라 들어가지 않음) |
| 언어에 TASKING VX-toolset for TriCore(주로 씀), g++, clang, Rust(바이브 코딩이 많음)를 더함. 계산 부분만 g++나 clang으로 따로 빌드해도 됨 | 회사의 실제 환경 | AUTOSAR MCAL 같은 라이브러리가 많아 따로 빌드는 실패하기 쉬움(사용자 의견). 그것에만 기대는 설계는 안 됨 |
| **llmswitch 리뷰: Nemotron이 혼자 한 번 보는 리뷰를 없앰.** ① Inkling 혼자는 됨 ② Nemotron이 하면 Inkling도 함께 하고 두 결과를 합침 ③ Inkling을 거의 못 쓸 때는 Nemotron이 **서로 다른 관점 2가지로** 봄 | Nemotron의 판단 한 번은 믿을 수 없음. 그래도 리뷰를 건너뛰는 것보다는 나음 | `review = "nemotron"` 하나만 두기, Inkling이 없으면 "리뷰 못 함"으로 끝내기 |
| **하네스의 범위를 줄임 (2026-12-29 오후, 측정 결과를 본 뒤)**: "확인됨"은 사용자가 정하고 하네스는 초안과 실제 값을 보여 줌. 첫 버전은 언어 하나와 터미널 명령만. Nemotron만 쓸 때는 초안까지이고 두 관점 리뷰는 참고용. 회사에서 스스로 개선하는 기능은 뒤로 미룸 | 예시를 통과한 코드도 절반쯤 틀리고 리뷰가 그것을 충분히 걸러내지 못함 | 처음 목표("확인됨" 가운데 틀린 것 10% 이하, 다섯 언어, 세 도구 연결, `improve`를 한 번에) |
| **언어 순서: Python → C/C++ → Rust → TypeScript** | 사용자 결정 | |
| llmswitch 개선 3가지(A 11장): 요청마다 기다릴 시간, 프리셋을 바꾸면 다시 보내기, 속도 표시 | 큰 틀과 함께 승인 | |
| **Gemma는 번역과 `quick`에만 씀**을 전제로 구성 | context가 짧음 | 다른 역할이나 `fallback`에 Gemma 넣기 |
| Hermes, omp, opencode2 모두에 끼워 넣음 | 사용자 요청 | |

다섯 가지 협업 패턴을 어디에 쓰고 뺐는지는 A 10장, 검토로 바꾼 것과 받아들이지 않은 지적은 B 11장에 있습니다.

**새 리뷰 규칙이 지금 하는 일(llmswitch)**
- 역할 이름 `review`로 온 요청은 다른 모델에 넘기지 않고 첫 출력을 840초까지 기다립니다. 240초가 지나면 답의 시작만 먼저 보내 둡니다. omo와 opencode2가 아무것도 오지 않는 연결을 300초에 끊기 때문입니다.
- 이름에 `gemma`가 있는 모델은 `quick`에만 쓸 수 있습니다. 프리셋, `llm set`, 화면, 대신 답할 모델 모두에서 막습니다.
- `no-inkling` 프리셋의 `review`는 아직 Nemotron 혼자입니다. 두 관점 리뷰는 뒤로 미뤘습니다. 문서에는 "그대로 믿지 말 것"이라고 적었습니다.
- **Inkling은 느릴 뿐, 답이 아예 안 오지는 않습니다(사용자).**

**[제안] 두 관점 리뷰의 세부 방법. 미뤘음(사용자 결정). 다시 꺼낼 때 보여 줄 것**
- Nemotron의 두 관점: (1) 요청한 것이 정말 다 됐는가 (2) 시키지 않은 곳을 고치거나 되던 기능을 망가뜨렸는가. 1장의 세 가지 실수에 맞춘 것임.
- 두 리뷰는 서로 보지 않고 새 대화에서 따로 함. Inkling이 있으면 모은 지적이 맞는지 Inkling이 가리고, 없으면 모두 보여 주며 "Nemotron만 봄"이라고 적음.
- 사용자가 `no-inkling`을 골랐을 때만 ③으로 함. Inkling이 늦는 것뿐이면 `review`는 다른 모델로 넘기지 않고 더 기다림.
- 하네스의 "Nemotron만" 방식에도 ③을 바로 넣되, 돌려서 증명된 문제만 받아들임. 결과는 지금처럼 "확인 대기"로 두고 Inkling의 검토가 오면 올림.
- 16달러의 배분: 1단계 3~5달러, 나머지로 총연습 앞부분(B는 10~15달러로 어림함)을 하고 모자라면 작업 수를 줄임. 14단계는 건너뜀.

## 4. 미해결 질문

**사용자의 답 (2026-12-29 저녁):** ① 1차에서 멈추지 말고 **전체 개발을 진행** ② llmswitch는 "`review`는 느려도 기다리기"와 "Gemma 제한"만 먼저, 두 관점 리뷰는 미룸. 하네스의 `no-inkling`은 "리뷰하지 않았음" ③ `D:\work\llmjob` 안의 커밋 승인. **llmjob과 llmswitch 모두, 작업을 마치면 커밋하고 푸시할 것.**

Claude가 이해한 "전체": v1의 1차와 2차, 그다음 C/C++ → Rust → TypeScript. `improve`는 전에 미루기로 했으므로 넣지 않음. 사용자에게 이렇게 알리고 시작함.

**조사가 끝난 것:** TASKING, Rust, GitHub 전달, 도구 연결, 리뷰를 나누는 자리. 결과는 `docs/research/2026-12-29-harness-later.md`.

## 5. 제약과 사용자 선호

- **커밋과 푸시는 시킬 때만.** 두 저장소 모두 작업을 마쳤을 때의 커밋과 푸시는 허락받음(4장). 푸시 전에 키가 없는지 글과 사진 모두 확인할 것. 회사 서버의 한도와 TASKING 사용, 반출 금지 규칙은 공개되어도 됨(사용자 확인). 서버 주소는 물은 적이 없으므로 계속 적지 말 것.
- **회사로 넣기는 되지만 반출은 금지.** 회사의 결과, 기록, 질문을 받아 볼 수 있다고 가정하지 말 것.
- 돈을 많이 쓰지 않기. 합계 16달러를 프로그램으로 막고, 부르기 전에 예상 금액을 알리고, 쓴 금액을 이 문서에 적기(**지금까지 6.64달러**, `docs/research/harness/data/spent.jsonl`). 넘길 일이 생기면 멈추고 묻기.
- 작업 초반에 계획과 막힐 만한 질문을 먼저 보여 주고 진행. 진행 상황은 짧게 자주. 한국어로, 쉬운 말로 간결하게.
- Neon(`agy`, 가장 강한 추론)은 이 PC에서 llmswitch와 하네스의 **계획 전후와 구현 전후**에 병렬 검토. 하네스의 기능은 아님. 보내는 글에서 회사, 사용자, 프로젝트 이름, 모델 이름, 주소를 뺄 것. 부르는 방법은 메모리의 `neon-parallel-review.md`.
- 언어: Python, JavaScript/TypeScript, C/C++, 그리고 Rust. TypeScript 환경은 없으므로 갖추게 도와야 함. 빌드와 실행 방법은 프로젝트마다 다름.
- 끼워 넣기 시험은 임시 홈과 가짜 모델 서버로만. 사용자의 실제 도구 설정은 바꾸지 말 것.

## 6. 다음 할 일

1. (끝남) 측정, 첫 버전 설계(`docs/superpowers/specs/2026-12-29-harness-v1.md`), llmswitch 개선 다섯.
2. **llmjob 1차** `docs/superpowers/plans/2026-12-29-llmjob-phase-1.md`(작업 8개). 마지막 작업은 실제 모델로 작은 일 5개(약 1달러).
3. **llmjob 2차** `docs/superpowers/plans/2026-12-29-llmjob-phase-2.md`. 마지막에 연습(약 3~4달러). 그다음 커밋과 푸시.
4. C/C++ → Rust → TypeScript. 조사한 것은 `docs/research/2026-12-29-harness-later.md`와 `docs/research/harness/languages.py`.
5. 세 도구의 `/job`을 언제 넣을지 사용자에게 물을 것.

작업 메모: Claude Code의 셸에는 `NoDefaultCurrentDirectoryInExePath=1`이 있어 `.cmd`를 이름만으로 부르면 찾지 못함(전체 경로 사용). `%TEMP%`의 `kit*`와 `llmswitch-harness`는 이 작업의 임시 폴더이며, v1의 3단계(저장된 답으로 시험)가 끝날 때까지 지우지 말 것.

## 7. 읽을 파일

| 경로 | 이유 |
|---|---|
| **`docs/superpowers/specs/2026-12-29-harness-v1.md`** | **먼저 읽을 것.** 지금 만드는 것. 아래 A, B, C와 어긋나면 이 문서가 맞음 |
| A `docs/superpowers/specs/2026-12-29-harness-design.md` | 하네스가 무엇을 어떤 순서로 하는지 |
| B `docs/superpowers/specs/2026-12-29-harness-handover.md` | 9장: 만드는 순서와 1단계 합격선. 11장: 버린 안 |
| C `docs/superpowers/specs/2026-12-29-harness-rules.md` | 정확한 규칙. 3장이 예제 형식의 근거 |
| `docs/research/2026-12-29-harness-experiments.md` | 지금까지의 측정과 한계 |
| `docs/research/harness/look.py`, `tasks.py`, `model.py`, `mistakes.py` | 1단계 측정에 쓸 실행기, 과제, 유료 호출, 채점 |
| 회사 정보 문서 | 회사 환경의 사실. 저장소에는 공개됐지만, 외부 모델에 보내는 글에는 넣지 말 것 |
| `docs/research/harness/plug/` | 세 도구 끼워 넣기의 결과와 동작한 파일 |
| `config.example.toml`, `llmswitch/router.py`, `llmswitch/state.py` | 리뷰 규칙과 Gemma 제한을 넣을 곳 |
| `docs/verified/*.md` | 세 도구를 임시 홈에서 시험하는 방법 |
| `~/.claude/projects/D--work-llmswitch/memory/` | Neon 호출법, 사용자 선호(새 세션에 목록이 자동으로 뜸) |
