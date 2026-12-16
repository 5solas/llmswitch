# 회사 PC에서 llmswitch 쓰기

위에서부터 차례로 따라 하세요. 상자 안(``` 표시 사이)의 줄을 명령 창에 한 줄씩 입력합니다.
명령 창은 탐색기에서 `llmswitch` 폴더를 연 뒤, 위쪽 주소창에 `cmd`라고 쓰고 Enter를 누르면 열립니다.
**5번을 마칠 때까지는 이 폴더에서, 명령 앞에 `uv run`을 붙여서 실행합니다.** 그 뒤에는 어디서나 `llm`만 쓰면 됩니다.

## 처음 한 번

**1. 폴더를 복사하고 준비합니다.** `llmswitch` 폴더를 계속 둘 곳(예: `C:\work\llmswitch`)에 복사합니다. `.venv` 폴더가 있으면 그것은 빼고 복사합니다. 설치한 뒤에는 폴더를 옮기지 마세요.

```
uv sync --frozen
uv run llm
```

두 번째 명령이 `config.toml` 파일을 만들고 명령 목록을 보여줍니다. `uv`가 없다고 나오거나 인터넷이 막혀 있으면 맨 아래 "회사에 인터넷이 없을 때"를 보세요.

**2. `config.toml`에서 ①~④를 고칩니다.** `notepad config.toml`로 열고, 고친 뒤 저장합니다. ③과 ④는 모델마다 한 줄씩 있습니다.

| 번호 | 고치기 전 | 고친 뒤 (예) |
|---|---|---|
| ① 어느 서버를 쓸지 | `provider = "deepinfra"` | `provider = "company"` |
| ② 회사 서버 주소. `/v1`까지 적습니다 | `base_url = "http://CHANGE-ME:8000/v1"` | `base_url = "http://서버주소:8000/v1"` |
| ③ 답하기 전에 생각하는 정도 | `thinking = "high"` | `thinking = "low"` (그대로 둬도 됩니다) |
| ④ 한 번에 읽는 최대 길이 | `context = 262144` | `context = 131072` (서버가 허용하는 값) |

서버 주소, 키, 최대 길이는 서버 담당자에게 물어보세요. 모르는 값은 그대로 두면 4번의 `check`가 고칠 줄을 알려줍니다.

**3. 키를 넣습니다.** `여기에-키`를 받은 키로 바꿔 실행합니다. 키를 `config.toml`에 적지 마세요.

```
setx LLMSWITCH_COMPANY_KEY "여기에-키"
```

그다음 **명령 창을 모두 닫고 새로 엽니다.** 새 창부터 키가 보입니다. 키가 필요 없는 서버라면 이 단계 대신 `[providers.company]` 아래의 줄을 `api_key_env = ""`로 바꿉니다.

**4. 중계기를 켜고 확인합니다.**

```
uv run llm start
uv run llm check
```

`[실패]`가 나오면 바로 아래의 "고치는 법"을 위에서부터 하나씩 따라 하고 `check`를 다시 실행합니다. 아직 설치 전이므로 11번(도구 설정 설치)의 실패와 14번(중계기 우회)의 "확인 못 함"은 지금은 정상입니다.

**5. 도구들을 중계기에 연결합니다.** 첫 명령은 바뀔 내용만 보여주고, 두 번째 명령이 실제로 바꿉니다. 원래 설정은 자동으로 보관됩니다.

```
uv run llm install --dry-run
uv run llm install
```

첫 명령에서 "PATH에 없어"라는 알림이 나오면 그 안내대로 폴더를 추가하세요. 설치가 끝나면 **명령 창과 AI 도구를 모두 닫고 새로 엽니다.**

**6. 도구마다 실제로 되는지 시험합니다.** 몇 분 걸립니다. 결과에 "실패 0"이 나오면 끝입니다. 이 PC에 없는 도구는 "설치 안 됨 (건너뜀)"으로 나오며 실패가 아닙니다.

```
llm test
```

Claude Code는 `claude` 대신 `claude-local`로 실행해야 회사 모델을 씁니다. 나머지 도구는 평소 명령 그대로 씁니다.

PC를 켤 때마다 중계기가 저절로 켜지게 하려면 `llm autostart on`을 한 번 실행합니다. 아니면 매번 `llm start`로 켭니다.

## 모델이 바뀐다는 공지가 왔을 때

1. `llm models`를 실행합니다. 새 모델, 사라진 모델, 고칠 줄을 보여줍니다.
2. 새 모델은 화면에 나온 `[models.이름]` 묶음을 복사해 `config.toml` 맨 아래에 붙이고 저장합니다. 사라진 모델은 안내된 줄을 고칩니다.
3. `llm check`로 확인합니다.
4. 모델이 늘거나 줄었거나 `context`를 바꿨으면 `llm install`을 다시 실행하고, 도구를 닫았다가 엽니다.
5. 그 모델에 맡길 역할을 고릅니다. 예: `llm set lead 이름`

## 오늘따라 느릴 때

1. `llm status`를 실행합니다. 모델마다 "첫 응답" 시간과 "느림" 표시가 나옵니다.
2. 느린 모델을 피해서 고릅니다. 설치를 다시 하지 않아도 다음 요청부터 바뀝니다.
   - Inkling이 느리면: `llm use no-inkling`
   - Nemotron이 느리면: `llm use inkling`, 그다음 `llm set build inkling`
3. 평소 상태로 돌아가려면 `llm use nemotron`을 실행합니다. `llm open`으로 여는 화면에서도 똑같이 바꿀 수 있습니다.

## 회사에 인터넷이 없을 때

**인터넷이 되는 Windows PC**의 `llmswitch` 폴더에서 설치 묶음을 만듭니다. 회사 PC에 필요한 uv와 Python 3.14도 여기에 함께 넣습니다.

1. 명령 창에서 두 프로그램의 위치를 찾습니다. 첫 명령이 없는 프로그램이라고 하면 먼저 `winget install --id=astral-sh.uv -e`로 uv를 설치합니다.

   ```
   where.exe uv
   uv python install 3.14
   uv python find --system 3.14
   ```

2. 나온 두 경로를 따옴표 안에 넣어 실행합니다. `dist\llmswitch-offline.zip`이 만들어집니다. 키, `config.toml`, 사용 기록은 들어가지 않습니다.

   ```
   uv run python scripts\make-offline-bundle.py --uv "uv.exe 경로" --python "python.exe 경로"
   ```

3. 회사의 반입 절차에 따라 zip을 옮기고 압축을 풉니다. 안에 있는 `OFFLINE-INSTALL.txt`를 따라 하면 1번이 끝납니다. 그다음 2번부터 이어서 합니다. 이때는 `uv run llm` 대신 `.venv\Scripts\llm`이라고 입력합니다.

회사 규정상 프로그램을 직접 가져올 수 없으면 소프트웨어 담당자에게 "uv 0.9 이상과 Python 3.14(Windows 64비트)를 설치해 주세요"라고 요청하고, 위 2번 명령에서 `--uv`와 `--python`을 빼고 묶음을 만듭니다.
