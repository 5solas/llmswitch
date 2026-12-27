# 회사 모델 실측 및 하네스 설계 프롬프트 모음

집에서 준비해 회사 PC로 가져가 실행하는 **2단계 프롬프트 패키지**입니다.  
회사 서버의 실제 가용 컨텍스트, thinking(추론) 기본값과 제어 가능 여부, temperature/sampling 동작, tool calling, prefix caching, 동시성 한도를 추측 없이 실측한 뒤 그 결과로 `llmswitch`와 에이전트 하네스를 구성하는 것이 목적입니다.

## 파일 구성

| 파일 | 용도 |
|---|---|
| [probe.py](probe.py) | **권장 자동 실측 CLI.** `httpx` + 표준 라이브러리만으로 Phase 0~8(에이전트 하네스 적합성 3항목 포함)을 직접 실측하고 비식별화 검사까지 수행 |
| [01-company-probe-prompt.md](01-company-probe-prompt.md) | **Stage 1 보조 프롬프트.** `probe.py` 외 추가 트러블슈팅이나 수동 정밀 확인이 필요할 때 회사 에이전트에 전달 |
| [report-schema.json](report-schema.json) | 실측 결과를 담는 구조화된 JSON 템플릿/스키마 (`agent_harness_fit` 포함) |
| [02-harness-design-prompt.md](02-harness-design-prompt.md) | **Stage 2.** 비식별화된 실측 결과(`probe-results.json`, `probe-report.md`)를 입력으로 받아 `config.toml`과 하네스 구성을 설계하게 하는 마스터 프롬프트 |

## 3단계 사용 절차 (권장)

1. **회사 PC에서 `probe.py` 자동 실측 실행 (Stage 1)**
   - 기존 `config.toml`이 있으면 그대로 자동 인식합니다. 없으면 `--base-url`과 `--api-key-env`를 지정합니다.
   - 산출물은 git 미추적 폴더 `.probe-output/`에 자동 저장되며(`.gitignore` 자동 생성), 기존 `llmswitch` 소스와 `config.toml`은 건드리지 않습니다.

   ```sh
   # config.toml 사용 (빠른 점검)
   uv run --frozen python docs/company-harness-probe/probe.py --mode quick

   # 직접 주소 지정 (정밀 실측, 중단 시 이어하기)
   uv run --frozen python docs/company-harness-probe/probe.py \
     --base-url "http://회사서버:8000/v1" \
     --api-key-env LLMSWITCH_COMPANY_KEY \
     --mode full --resume

   # 특정 모델만 실행
   uv run --frozen python docs/company-harness-probe/probe.py \
     --config config.toml --only nemotron inkling --mode full
   ```

   - 추가 진단이 필요할 때만 [01-company-probe-prompt.md](01-company-probe-prompt.md)를 회사 에이전트에 전달하세요.
2. **비식별화(Redaction) 확인**
   - `probe-results.json`의 `redaction_check.passed`가 `true`인지 확인하고, 실제 API 키·사내 URL/IP·호스트명이 없는지 눈으로 한 번 더 훑어봅니다.
   - `.probe-output/` 폴더는 절대 `git commit`하거나 외부에 그대로 올리지 마세요.
3. **집에서 하네스 및 `config.toml` 구성 (Stage 2)**
   - 비식별화된 `probe-results.json`, `probe-report.md`와 함께 [02-harness-design-prompt.md](02-harness-design-prompt.md)를 집의 상위 모델(Gemini Neon / Claude Opus)에 전달해 `config.toml` 초안, 하네스 설계 블루프린트, 필요한 `llmswitch` 최소 수정안을 생성합니다.

## `quick` vs `full` 모드 안내

- **`quick` (빠른 점검)**: 서버 부하를 최소화하고 싶을 때. 모델 목록, thinking 스위치 수용/`prompt_tokens` 변화량, 대표 추론 1~2회, 핵심 컨텍스트 구간, 낮은 동시성(`1 -> 2 -> 4`)만 확인합니다.
- **`full` (정밀 실측)**: 하네스 파라미터를 최종 확정할 때. 추론 문제 4종×4회, `temperature × thinking` 교차 격자(루프/반복 함정 탐지), 이진 탐색 컨텍스트 한도, 단계별 needle 회상, 동시성 램프(`1 -> 2 -> 4 -> 8 -> 16`)까지 모두 측정합니다.

## 기존 도구와의 관계

- `llm check`: 설치된 `config.toml` 값이 서버에서 정상 동작하는지(추론 **끄기** 위주) 점검하는 상시 진단 도구입니다.
- [docs/research/thinking-levels/measure.py](../research/thinking-levels/measure.py): OpenAI 방식의 `effort`/`template` 수준별 추론 토큰과 정답률을 정밀 비교하는 기존 스크립트입니다. Stage 1 Phase 2에서 재사용을 권장하되, 회사 서버에서 기본값이 OFF일 수 있는 `chat_template_kwargs: {"enable_thinking": true}` 같은 **켜기/비표준 스위치**까지 함께 확인합니다.
- 이 패키지는 `llm check`나 `measure.py`가 다루지 않는 **temperature × thinking 격자, tool calling × thinking 무결성, 다수 도구 스케일링(20개), 코드 편집 포맷(`search_replace` vs `unified_diff` vs `line_range_edit`), 권한 거절/오류 복구 습성, long context 지연/회상 곡선, prefix caching, 동시성 램프, 게이트웨이 idle 타임아웃**까지 한 번에 표준화해 수집합니다.
