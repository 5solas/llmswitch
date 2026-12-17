# 인터넷 없는 회사 PC에 설치하기

회사 PC에 인터넷이 없을 때 읽습니다. 먼저 **인터넷이 되는 Windows PC**에서 설치 묶음(zip)을 만들고, 그것을 회사 PC로 옮깁니다. 묶음에는 회사 PC에 필요한 uv와 Python 3.14도 함께 들어갑니다.

## 묶음을 만드는 PC에서

이 PC에는 **git**과 **원래의 `llmswitch` 폴더**(안에 `.git` 폴더가 있는 것)가 있어야 합니다. 묶음 프로그램이 git이 아는 파일만 골라 담기 때문에, 그냥 복사한 폴더로는 만들 수 없습니다.

명령은 탐색기에서 `llmswitch` 폴더를 연 뒤 주소창에 `cmd`라고 쓰고 Enter를 눌러 연 명령 창에서 입력합니다.

1. 두 프로그램의 위치를 찾습니다.

   ```
   where.exe uv
   uv python install 3.14
   uv python find --system 3.14
   ```

   첫 명령이 파일을 찾지 못했다고 나오면 `winget install --id=astral-sh.uv -e`로 uv를 설치합니다. 설치한 뒤 명령 창을 닫고 새로 엽니다. 열려 있던 창은 uv를 모릅니다. 그다음 위 세 명령을 처음부터 다시 입력합니다.

   첫 명령이 `scoop\shims`가 들어 있는 경로를 보여주면, 그 파일은 쓸 수 없습니다. `scoop prefix uv`가 알려주는 폴더의 `uv.exe`를 2번에서 씁니다.

2. 나온 두 경로를 따옴표 안에 넣어 실행합니다. `dist\llmswitch-offline.zip`이 만들어집니다. 키, `config.toml`, 사용 기록은 들어가지 않습니다. 내려받다가 네트워크 오류로 멈추면 같은 명령을 다시 실행합니다.

   ```
   uv run python scripts\make-offline-bundle.py --uv "uv.exe 경로" --python "python.exe 경로"
   ```

회사 규정상 프로그램을 직접 가져올 수 없으면 소프트웨어 담당자에게 "uv 0.9 이상과 Python 3.14(Windows 64비트)를 설치해 주세요"라고 요청하고, 위 2번 명령에서 `--uv`와 `--python`을 빼고 묶음을 만듭니다.

## 회사 PC에서

1. 회사의 반입 절차에 따라 zip을 옮기고 압축을 풉니다.
2. 안에 있는 `OFFLINE-INSTALL.txt`를 따라 합니다. 이것이 [company-setup.md](company-setup.md)의 1번을 대신합니다.
3. 그다음 company-setup.md의 **2번**(`config.toml` 고치기)부터 이어서 합니다. 그 문서에 `uv run llm`이라고 적힌 곳에서는 `.venv\Scripts\llm`이라고 입력합니다.
