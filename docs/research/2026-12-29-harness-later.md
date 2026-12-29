# 뒤로 미룬 것을 위한 조사 (2026-12-29)

[첫 버전](../superpowers/specs/2026-12-29-harness-v1.md) 다음에 쓸 조사 결과입니다. 주제마다 한 에이전트가 조사하고 다른 에이전트가 반박을 시도했습니다. **아래는 반박까지 반영한 내용입니다.** "돌려 봄"은 이 PC에서 실행한 것, "문서"는 읽기만 한 것입니다. 시제품은 `harness/later/`에 있습니다.

## 1. TASKING TriCore (C/C++ 차례에)

이 PC에는 TASKING이 없어 **TASKING 자체는 한 번도 돌려 보지 못했습니다.**

**시작할 방법 세 가지**, 위에서부터 되는 것을 씁니다.

1. `cctc <프로젝트 옵션> -co -o x.o file.c`로 컴파일됨을 봄. `--check`는 문법 오류만 찾으므로 이것보다 약함.
2. 값은 TriCore 코드를 직접 돌려서 봄. 둘 가운데 회사 PC에서 되는 쪽을 씀.
   - **에뮬레이터 Unicorn 2.1.4** (`pip install unicorn`, 58 MB). gcc로 만든 TriCore 프로그램을 0.6초에 돌렸고, 포화 연산과 인라인 어셈블리도 실제처럼 계산됨(돌려 봄). `cctc`가 만든 파일로는 시험하지 못함. `later/tricore_emulator.py.txt`, `look.c`, `start.c`, `l.ld`.
   - **`dbgtc`**: v6.3r1까지 있는 명령줄 디버거로, 시뮬레이터에서 돌고 `--output=파일`로 출력을 받음(문서). v6.4r1에는 없고 winIDEA로 바뀜. 칩 설정(`.dcf`)을 주지 않으면 TC1796B로 돌므로 TC38x용 프로그램과 맞지 않음.
3. 둘 다 안 되면 PC용 빌드. 결과에 "실제 장비와 다를 수 있음"이라고 적음. `later/tasking_on_pc.h`를 앞에 넣으면 Infineon의 공개 드라이버 소스 885개 중 883개가 gcc와 clang에서 컴파일됨(돌려 봄).

**첫날 확인할 것:** 순수 계산 함수 하나를 `cctc`로 컴파일해 Unicorn에서 돌고 PC 값과 같은지.

**함정**

- `cctc`는 기본으로 `double`을 `float`로 다룸. 옵션 `--fp-model`, `--uchar`, `--integer-enumeration`, `--eabi`도 값을 바꾸므로 프로젝트의 빌드에서 그대로 가져와야 함.
- PC 빌드에서는 범위를 넘는 실수→정수 변환, 32 이상의 시프트, 0으로 나누기가 장비와 다르게 나오거나 조용히 지나감.
- `__asm`을 지우기만 하면 틀린 값이 정상처럼 나옴. 만난 자리에서 멈추게 해야 함.
- 라이선스 서버를 함께 쓰면 동시에 여러 번 컴파일할 때 자리가 모자랄 수 있음. "코드가 틀림"으로 세지 않아야 함.
- 회사 라이선스에 시뮬레이터가 드는지는 모름.

## 2. Rust

**됩니다.** 라이브러리, `main.rs`만 있는 것, 워크스페이스, 패키지 481개를 쓰는 실제 프로젝트에서 전후 비교를 돌려 봄. `languages.py`가 g++, clang++와 함께 시험하고, 시제품은 `later/rust_contract.py.txt`.

- **방법:** 복사본의 `Cargo.toml`에 `[[bin]]`으로 확인 프로그램을 더함. `main.rs`만 있으면 그 사본에서 `main`의 이름을 바꾸고 뒤에 붙임. 값은 `{:?}`, 오류는 `catch_unwind`.
- **빌드 전에 모든 `.rs`와 `.toml`의 시각을 새로 고침.** cargo는 시각으로 판단하므로, 그러지 않으면 예전 코드의 값이 나옴. cargo의 JSON에서 **프로젝트의 모든 패키지**가 `"fresh": false`인지 봄(확인 프로그램만 보면 놓침).
- **`HashMap`의 순서는 실행마다 다름.** 고치기 전과 후 모두 10번씩 돌림. 두 번만 돌리면 60번 중 15번 우연히 통과함. Python은 `PYTHONHASHSEED`를 여러 값으로 바꿔 가며 돌림. 0으로 고정하면 불안정한 코드를 숨김.
- 예시마다 프로그램을 따로 빌드함. 하나가 컴파일되지 않으면 모두 "없음"이 됨.
- 끝난 코드 0xFFFFFFFF는 `exit(-1)`, 0xC0000135는 "시작하지 못함". 뒤의 것을 `멈춤`으로 세면 전후가 같은 것처럼 보임.
- `--offline`은 옵션으로 줌. 환경 변수 `CARGO_NET_OFFLINE`은 실제 프로젝트를 깨뜨림.
- Visual Studio가 없으면 gnu 도구와 g++ 폴더(`dlltool`, `as`, `gcc`)가 함께 있어야 함.
- 빌드 폴더가 복사본마다 1.8~2.8 GB. 끝나면 바로 지우고 `CARGO_PROFILE_DEV_DEBUG=0`으로 줄임.
- 만든 모듈 안의 이름은 모두 `llmjob_`로 시작해야 함. 프로젝트의 같은 이름을 가림.

## 3. GitHub로 전달하기

**모두 git에 들어갑니다.** 릴리스나 LFS가 필요 없음(시제품으로 설치까지 돌려 봄, 회사의 프록시와 백신은 모름).

| 꾸러미 | 크기 |
|---|---|
| Python 공식 패키지 | 15.9 MB |
| `node.exe` | 25.3 MB |
| TypeScript 7 | 7.4 MB |
| g++ (w64devkit) | 34.5 MB |

- `git clone`은 github.com만 씀. ZIP은 `https://github.com/5solas/llmjob/archive/refs/heads/main.zip`을 바로 열면 되고 codeload.github.com이 필요함.
- `.gitattributes`에 `* -text` 한 줄. 줄 끝이 바뀌면 지문이 어긋남.
- 함께 쓰는 Python을 지우고 다시 푸는 설치는 켜져 있는 llmswitch를 망가뜨림. 지문을 이름에 넣은 새 폴더에 풀 것.
- 다시 설치할 때 폴더가 있는지만 보지 말고 안의 파일까지 확인할 것(백신이 지운 파일).
- g++를 나눠 주려면 라이선스 글과 함께 w64devkit의 소스와 패치(`src/`, `Dockerfile`)도 릴리스에 붙여야 함.
- w64devkit의 g++는 잡지 않은 C++ 예외의 이름을 출력하지 않음. 확인 프로그램이 잡아서 출력해야 함.
- **첫 버전은 Python 표준 라이브러리만 쓰므로 이 꾸러미가 필요 없음.**

## 4. 도구 안의 `/job`

`harness/plug/RESULTS.md`에 있습니다. 도구마다 명령을 기다려 주는 시간이 다르므로(Hermes 180초, omp 300초, opencode2는 120초 뒤 뒤로 보냄) 일을 받고 바로 돌아오는 일꾼이 필요합니다.

## 5. llmswitch의 리뷰 규칙

- 리뷰하는 도구는 파일을 읽느라 모델과 여러 번 주고받으므로, **중계기 안에서 두 리뷰를 나누고 합칠 수 없음.** 따로 명령(`llm review`)이 필요함.
- 첫 글자를 기다리는 시간(돌려 봄): omo와 opencode2는 300초, omp와 Hermes는 약 900초. omo와 opencode2는 240초에 답을 시작하고 15초마다 빈 알림을 보내면 481초 뒤의 답도 받음.
- `review` 자리를 거치지 않는 리뷰가 있음: Hermes `requesting-code-review`, omo `ulw-loop`, omp `security-reviewer`, opencode2 `/review`(설정 한 줄로 고칠 수 있음).
- 중계기가 400으로 거절하면 그 글이 네 도구 모두에서 부모 에이전트에게 그대로 감.
- `git diff`에는 git에 더하지 않은 새 파일이 빠짐.
