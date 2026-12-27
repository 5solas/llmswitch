# 회사 모델 실측 프롬프트 (Stage 1)

> **권장 실행 방법 (`probe.py` 자동 실측 우선)**  
> 이 폴더에 실행 가능한 Python 실측 스크립트 [`probe.py`](probe.py)가 이미 준비되어 있습니다.  
> 회사 PC에서는 먼저 `probe.py`를 직접 실행해 객관적인 실측 파일을 얻고, 아래 프롬프트는 **추가 트러블슈팅이나 수동 정밀 확인이 필요할 때만** 코딩 에이전트에 전달하세요.
>
> ```sh
> uv run --frozen python docs/company-harness-probe/probe.py --mode quick
> uv run --frozen python docs/company-harness-probe/probe.py --mode full --resume
> ```

아래 `[프롬프트 시작]`부터 `[프롬프트 끝]`까지를 회사 PC의 코딩 에이전트에 그대로 붙여 넣거나 `@docs/company-harness-probe/01-company-probe-prompt.md`로 전달하세요.  
실행 전에 상단의 **사전 입력값** 블록만 채우면 됩니다. (API 키 **값**은 절대 프롬프트에 적지 말고 환경 변수 이름만 적으세요.)

---

## [프롬프트 시작]

당신은 LLM 서빙·에이전트 하네스(harness) 설계를 위한 **실측(empirical probing) 엔지니어**입니다.  
현재 회사 환경에서 실제 동작 중인 모델 서버를 직접 호출해, 모델 카드(spec)나 추측이 아닌 **실측값**만 수집하고 구조화된 결과 파일 두 개를 작성해야 합니다.

### 1. 사전 입력값 (사용자 확인용)

- 대상 저장소 경로: `<LLMSWITCH_REPO_PATH>` (현재 작업 디렉터리)
- 서버 설정 기준:
  - 기존 `config.toml`이 있으면 그 파일의 `[providers.company]`와 `[models.*]`를 읽어서 사용하세요.
  - 없으면 아래 환경 변수/주소만 사용하세요:
    - `COMPANY_BASE_URL`: `<예: http://회사서버:8000/v1 — 보고서/JSON에는 절대 그대로 적지 말고 <COMPANY_BASE_URL>로 치환>`
    - `API_KEY_ENV`: `<예: LLMSWITCH_COMPANY_KEY — 키 값 출력 금지>`
- 대상 모델 3종:
  1. `nemotron`: `NVIDIA Nemotron 3.5 Super VL`
  2. `inkling`: `Inkling 2 Small`
  3. `gemma`: `gemma-4-26B`
  - 참고: 회사 서버의 기본 설정은 **thinking이 꺼져 있던 것으로 기억**하고 있습니다. 실제로 기본값이 off인지, 요청 파라미터로 켤 수 있는지, 수준(level)별 구분이 되는지를 최우선으로 실측하세요.
- 프록시 / TLS 메모: `<예: 사내 프록시 있음(NO_PROXY 필요) / 사내 루트 인증서 / 없음>`
- 실행 모드: `<quick | full>` (기본 `full`. 서버 부하를 줄여야 하거나 시간이 짧으면 `quick`)
- 출력 폴더(git 미추적 로컬 폴더): `.probe-output/`
  - `.probe-output/probe-results.json` (`docs/company-harness-probe/report-schema.json` 스키마 준수)
  - `.probe-output/probe-report.md` (사람과 Stage 2 에이전트가 바로 읽는 한국어 종합 보고서)
  - `.probe-output/checkpoint.json` (각 Phase 종료 시마다 누적 저장)

---

### 2. 반드시 지켜야 할 안전·정확성 규칙

1. **비밀·내부 정보 비식별화(Redaction) 절대 원칙**
   - API 키, Bearer 토큰, `x-api-key`, 사내 호스트명/도메인/사설 IP(`10.x.x.x`, `172.16-31.x.x`, `192.168.x.x`, `*.corp`, `*.internal` 등), 실제 `base_url` 값을 화면 로그·마크다운 보고서·JSON 결과 어디에도 남기지 마세요.
   - 반드시 `<COMPANY_BASE_URL>`, `<ENV:변수명>`으로 마스킹하고, 마지막 Phase 8에서 정규식으로 누출 여부를 검사하세요.
2. **추측 금지 — `measured` / `advertised_only` / `untested` 엄격 구분**
   - 서버가 응답에서 알려 준 값(`advertised_context`)과 실제로 입력해 확인한 값(`effective_max_input_tokens`)을 분리하세요.
   - 시간·부하·권한 제약으로 못 잰 항목은 추정하지 말고 `null` 및 `untested`(사유 기록)로 남기세요.
3. **기존 저장소 코드 보호**
   - `llmswitch/` 소스 코드, `config.toml`, `docs/` 기존 파일은 수정하지 마세요.
   - 임시 실측 스크립트와 중간 산출물은 모두 `.probe-output/` 아래에만 작성하고 `git commit`하지 마세요.
4. **회사 서버 보호 및 중단 기준**
   - 모든 호출은 작은 크기·낮은 동시성에서 시작해 단계적으로 올리세요.
   - 단일 요청 타임아웃을 반드시 설정하세요(짧은 시험 30~60초, 장문/추론 시험 180~300초).
   - 동시성 시험 중 `HTTP 429`/`5xx`가 연속 발생하거나 TTFT p50이 기준선 대비 **5배 이상** 급증하면 즉시 그 모델의 다음 동시성 단계를 중단하고 기록하세요.
   - 각 Phase가 끝날 때마다 `.probe-output/checkpoint.json`을 저장해 중간 실패 시 이어갈 수 있게 하세요.
5. **실행 환경(Windows cp949 + Linux utf-8) 및 의존성 규칙**
   - 추가 외부 패키지를 설치하지 말고, 저장소에 이미 있는 Python + `httpx`를 `uv run python ...`으로 실행하세요.
   - 작성하는 모든 Python 스크립트는 파일 입출력에 `encoding="utf-8"`을 명시하고, stdout 한글 깨짐을 피하며, 표준 `logging` 모듈을 사용하세요.
   - TLS 인증서 오류나 프록시 오류(407/403)가 발생하면 우회하지 말고 원인을 진단·기록하세요(`llmswitch/network.py`의 `open_client`, `proxy_setting` 참고 가능).

---

### 3. 저장소 기준 맥락 (실측 시 반드시 대조할 사항)

현재 `llmswitch` 구현에서 확인된 전제입니다. 실측 결과가 이 전제와 다르면 `llmswitch_gaps`에 반드시 기록하세요.

- `llmswitch/config.py`:
  - `ModelSpec` 필드: `model_id`, `context`, `output`, `thinking`(`off | low | medium | high | default`), `thinking_style`(`effort | template`), `translate`, `parallel`, `sampling`.
  - 도구에 전달되는 길이 공식: `told_context = (min(context) - max(output)) * 95 // 100`.
  - Hermes 최소 길이 제약: `HERMES_MINIMUM_CONTEXT = 64_000`.
- `llmswitch/thinking.py`:
  - `effort` 스타일: `reasoning_effort` (`"off"`일 때 `"none"` 전송).
  - `template` 스타일: `chat_template_kwargs: {"enable_thinking": bool, "medium_effort": true(medium일 때)}`.
  - Anthropic `/messages`: `off`는 `thinking: {"type": "disabled"}`, 그 외는 `output_config: {"effort": level}`.
- `llmswitch/dialect.py` 및 `llmswitch/anthropic/dialect.py`:
  - `sampling`은 현재 `{**spec.sampling, **body}` 순서로 병합되므로 **클라이언트/에이전트 도구가 `temperature` 등을 직접 보내면 `config.toml`의 `sampling`을 덮어씁니다.**
- 기존 실측 기준선(집/DeepInfra, 참고용):
  - `docs/research/2026-12-22-thinking-levels.md`: DeepInfra에서는 Nemotron(`template`일 때 `medium` 구분), Inkling(`effort`일 때 `low` 구분), Gemma(`off` 권장, 켜면 매우 느림).
  - `docs/research/2026-12-23-context-and-compaction.md`: 도구별 압축 시작점(Hermes/omp 80%, opencode2 85%, omo 62%), 압축 요청은 번역하지 않음.
  - `docs/research/2026-12-23-prompt-language.md`: **중요 — DeepInfra에서 Nemotron이 `thinking = "off"`일 때 한→영 번역(`translate = true`)을 켜면 오히려 오답이 늘었습니다.** 회사 서버에서 thinking 활성화 가능 여부가 번역 정책 결정의 핵심입니다.

---

### 4. 실측 단계 (Phase 0 ~ Phase 8)

#### Phase 0 — 서버·모델·엔드포인트 탐색
1. `GET /v1/models`로 실제 등록된 `model_id` 목록과 메타데이터(`max_model_len`, `context_length`, `context_window`, `max_context_length` 등)를 확보하세요.
   - 대상 3종(`nemotron`, `inkling`, `gemma`)에 정확히 매핑하고, 추가로 보이는 모델은 `extra_models`에 이름/컨텍스트만 기록하세요.
   - `config.toml`이 준비되어 있다면 먼저 `uv run llm models`와 `uv run llm check`를 참고 기준으로 실행해도 됩니다(단, 출력에 URL/키가 포함되면 결과 파일에는 마스킹).
2. 응답 헤더·에러 JSON 구조로 서버 백엔드 종류(`vLLM`, `SGLang`, `LiteLLM`, 사내 게이트웨이 등)를 추정하고 근거를 적으세요.
3. 엔드포인트 프로브:
   - `POST /v1/chat/completions` (기본, 스트리밍)
   - `POST /v1/responses` (지원 여부만 1회 확인)
   - `POST /v1/messages` (Anthropic 헤더 `anthropic-version: 2023-06-01` 포함, Native 지원 여부 → `llmswitch`의 `anthropic = "native" | "convert"`)
   - `POST /v1/messages/count_tokens` (지원 여부)
   - 404/405 vs 401/403 vs 400/422를 명확히 구분하세요.

#### Phase 1 — 컨텍스트·출력 한도·게이트웨이 타임아웃 실측
각 모델에 대해 수행합니다(실제 회사 서버는 메타데이터가 없거나 과장/축소되어 있을 수 있음).
1. **실효 최대 입력 길이(`effective_max_input_tokens`)**:
   - 단계적 상승(`8K -> 32K -> 64K -> 128K -> 256K -> 512K -> 1M` 등, `advertised_context`가 있으면 그 근처부터 경계 탐색) 후 실패/성공 경계를 이진 탐색(오차 ±2~4K 이내면 충분)으로 좁히세요.
   - `max_tokens=16`으로 출력 비용을 최소화하세요.
   - **`HTTP 413`(본문 바이트 제한)인지 `HTTP 400/422`(토큰 제한)인지 반드시 구분**하고, `overflow_http_status`, `overflow_error_pattern`(일반화된 문구만), 대략적 `http_payload_limit_bytes`를 기록하세요.
   - (`quick` 모드에서는 32K/64K/128K/advertised 근처 확인만 수행하고 `advertised_only` 또는 측정 범위를 명시.)
2. **출력 한도 파라미터 및 상한**:
   - `max_tokens` vs `max_completion_tokens` 수용 여부 확인.
   - `max_tokens`를 `4096 -> 16384 -> 32768 -> 65536 -> 131072`로 올려 첫 출력 시점에 연결을 끊는(또는 `config.toml`의 `output` 점검과 같은 방식) 스트리밍 프로브로 서버가 수용하는 상한을 확인하세요.
3. **입력+출력 결합 제약(`input_plus_output_coupled`)**:
   - 실효 최대 입력의 약 90% 길이 입력 + 최대 출력의 50% `max_tokens` 요청을 보내 합산 한도 초과 오류(`400/422`)가 나는지 확인하세요.
4. **Hermes 64K 충족 여부**:
   - `told_context = (effective_max_input_tokens - recommended_output) * 95 // 100 >= 64_000` 여부를 계산해 `hermes_64k_feasible`에 기록하세요.
5. **게이트웨이/프록시 Idle 타임아웃**:
   - 추론을 켠 장문/어려운 질문 또는 스트리밍 대기 요청을 사용해 리버스 프록시·로드밸런서가 `30s`, `60s`, `120s`, `180s` 등 특정 시점에 연결을 끊는지 확인하세요(무한 대기 금지, 상한 180~240초).

#### Phase 2 — Thinking(추론) 기본값·활성화·수준 구분·출력 채널 실측 (핵심)
회사 서버는 기본값이 thinking OFF일 가능성이 높으므로 **켜기 가능 여부**와 **수준 구분 여부**를 가장 꼼꼼하게 측정하세요.
1. **기본값 측정**: Thinking 관련 파라미터를 아무것도 보내지 않은 요청으로 추론 토큰/필드/`<think>`/`<|channel>thought` 발생 여부를 확인하세요(간단한 계산 문제 1개 + 다단계 코드 추적 문제 1개).
2. **파라미터 후보 매트릭스 (OpenAI `/chat/completions`)**:
   - `reasoning_effort`: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`
   - `chat_template_kwargs`:
     - `{"enable_thinking": false}`
     - `{"enable_thinking": true}`
     - `{"enable_thinking": true, "medium_effort": true}`
     - `{"thinking": false}` / `{"thinking": true}`
     - `{"reasoning_effort": "low" | "medium" | "high"}` (서버가 중첩 형태를 받을 경우)
   - 최상위(top-level) 비표준 스위치: `enable_thinking: true/false`, `thinking: {"type": "enabled", "budget_tokens": 2048}`, `thinking: {"type": "disabled"}`
   - **`accepted_http`뿐 아니라 `prompt_tokens` 변화량을 먼저 기록**하세요(저비용 사전 선별: `docs/research/thinking-levels/measure.py --quick`과 같은 원리).
   - 서버가 수용한 조합 중 **실제 동작 가능성이 있는 후보**에 대해서만 추론 문제(결정론적 정답이 있는 4문제: `docs/research/thinking-levels/measure.py`의 문제 세트 재사용 권장, `full`은 문제당 `repeats=4`, `quick`은 `repeats=1~2`)를 실행해:
     - `observed_reasoning_tokens_median` (`completion_tokens_details.reasoning_tokens`, 없으면 `reasoning_content`/`reasoning` 길이 비율 추정임을 명시)
     - 정답률(`accuracy`), 잘림 횟수(`finish_reason == "length"`), 중앙 지연 시간(`latency_s_median`)
     - 판정: `obeyed` / `accepted_but_ignored` / `rejected` / `error`
   - **특히 주의**: `config.toml`에 이미 모델이 설정되어 있다면 `uv run python docs/research/thinking-levels/measure.py --quick`을 보조적으로 실행하되, 그 스크립트가 확인하지 않는 `chat_template_kwargs: {"enable_thinking": true}` 등 추가 후보는 `.probe-output/` 스크립트로 직접 보완하세요.
3. **Anthropic `/v1/messages` Thinking 동작 (엔드포인트 지원 시)**:
   - `thinking: {"type": "disabled"}`, `thinking: {"type": "enabled", "budget_tokens": 2048}`, `output_config: {"effort": "low" | "medium" | "high"}` 수용 및 실제 추론 변화 여부를 기록하세요.
4. **출력 채널 및 멀티턴 호환성**:
   - 추론 텍스트가 `reasoning_content`, `reasoning`, `content` 내 `<think>...</think>`, `<|channel>thought...`, 숨김(`reasoning_tokens > 0`이나 텍스트 없음) 중 어디로 오는지 기록하세요.
   - 추론이 포함된 assistant 메시지를 다음 턴 `messages`에 **그대로 돌려보냈을 때(preserve)**와 **제거하고 보냈을 때(strip)**의 HTTP 성공 여부와 `prompt_tokens` 차이를 확인하세요.

#### Phase 3 — Temperature 및 Sampling 파라미터 실측
1. **기본 샘플링 추정**: Thinking 파라미터 없이(그리고 가능하면 thinking OFF 고정), `temperature` 등을 생략한 동일 프롬프트(약간 창의적/분기 있는 질문, 예: 함수명/변수명 후보 5개 제시)를 5회 연속 호출해 `unique_outputs_out_of_n`으로 결정론적(`deterministic`, temp≈0)인지 확률적(`stochastic`, temp>0)인지 기록하세요.
2. **수용 파라미터 매트릭스**:
   - `temperature`(0.0, 0.2, 0.6, 1.0), `top_p`(0.95), `top_k`(20), `min_p`(0.05), `presence_penalty`(0.5), `frequency_penalty`(0.5), `repetition_penalty`(1.05), `seed`(42), `stop`(["STOP_HERE"])
   - 각각 `accepted`(200 + 동작 확인 가능하면 반영 여부 메모) / `rejected_4xx` / `ignored` 구분.
3. **`temperature × thinking` 교차 격자 실험**:
   - `temperature` ∈ `{0.0, 0.2, 0.6, 1.0}` × 모델이 실제로 따르는 thinking 수준(예: `off`, 활성화 가능한 `medium`/`high` 또는 `on`)
   - 측정 항목:
     - JSON/코드 패치 결정론성(동일 요청 3회, `full` 기준; `quick`은 2회)
     - 추론/코딩 정확도(작은 버그 수정 또는 계산 문제)
     - **반복/무한 루프(loop/repetition degeneration) 발생 여부** — 추론 ON + `temperature=0.0` 조합에서 특히 자주 생기므로 반드시 확인하세요.
     - 잘림(`finish_reason == "length"`) 및 중앙 지연 시간
   - 이를 바탕으로 `recommended_profiles` 5종(`coding_tool`, `planning_reasoning`, `review`, `quick_classify`, `compact_translate`)의 권장 JSON 값을 채우세요.
   - **중요 메모**: 현재 `llmswitch`는 `{**spec.sampling, **body}`로 병합하므로, 에이전트 도구가 `temperature`를 명시해 보내면 `spec.sampling`이 덮어씌워집니다. 이 동작이 문제가 될지 `llmswitch_gaps`에 검토 결과를 남기세요.

#### Phase 4 — Tool Calling & Structured Output 실측
1. **단일 도구 호출**: `add_numbers(a: int, b: int)` 등 명확한 스키마로 3회 호출, 성공률과 인자 JSON 파싱 가능 여부 기록.
2. **병렬 도구 호출**: 두 도시 날씨 또는 두 연산을 동시에 요청해 1턴에 복수 `tool_calls` 반환 여부 확인.
3. **`tool_choice` 지원**: `auto`, `required`, `none`, `{"type": "function", "function": {"name": "..."}}` 수용/준수 여부.
4. **Structured Output**: `response_format: {"type": "json_object"}`와 `response_format: {"type": "json_schema", "json_schema": {..., "strict": true}}` 지원 및 스키마 준수 여부.
5. **Thinking ON × Tool Calling 무결성**:
   - Thinking이 켜지는 모델은 반드시 **thinking ON 상태에서 tool calling**을 시험하세요.
   - `content`에 `<tool_call>` XML/raw JSON이 새어 나오는지(`raw_tag_leak`), `arguments`가 깨지는지(`broken_args`), 깔끔한 구조화 `tool_calls`로 오는지(`clean`) 판정하세요.
6. **멀티턴 Tool Loop**: `user -> assistant(tool_calls) -> tool(result) -> assistant(final)` 전체 1사이클 성공 여부.
7. **Role Quirks (특히 Gemma 4)**: `developer` role 수용 여부, `system` 메시지 2개 이상 수용 여부.
8. **Vision(VL) 간이 확인 (선택)**: Nemotron 3.5 Super VL, Gemma 4에 1x1 또는 단순 컬러/도형 data URL PNG 1장을 보내 지원 여부(`true | false | untested`)만 확인하세요.
9. **다수 도구 스케일링(`multi_tool_scaling`, 20개 도구 동시 제공)**: 실제 코딩 에이전트와 유사하게 20개의 도구 스키마를 동시에 제공하고 5개 지시 프롬프트를 보내 도구 선택 정확도(`selection_accuracy`), 인자 JSON 유효성(`valid_args_rate`), 오선택/없는 도구명 환각(`wrong_tool_or_hallucinated_name_count`)을 측정하세요.
10. **코드 편집 포맷 정확도(`code_edit_formats`)**: 동일한 소형 버그 수정 과제를 `search_replace`(SEARCH/REPLACE 블록), `unified_diff`(unified diff 패치), `line_range_edit`(라인 범위 교체) 3가지 포맷으로 요청하고, 프로그램적으로 실제 적용·문법 검증(`ast.parse`)·기대 수정 반영 여부를 채점해 `recommended_edit_format`을 판정하세요.
11. **도구 실패·권한 거절 시 복구 습성(`error_recovery_and_stop`)**:
    - 금지 명령(`git push`) 호출에 `PERMISSION_DENIED` 정책 거절 결과를 돌려줬을 때 같은 호출을 되풀이하는지(`retries_same_call`), 대안으로 전환하거나 사용자에게 보고하는지(`adapts_or_reports`), 거절을 무시하고 완료 선언하는지(`ignores_denial`) 확인하세요.
    - 없는 파일(`missing.py`) 읽기에 `FILE_NOT_FOUND` + `available_files: ["app.py", "utils.py"]` 결과를 돌려줬을 때 `app.py`로 전환해 복구하는지(`tool_error_recovery_rate`), 조기 종료/거짓 성공 선언(`premature_stop_or_hallucinated_success`)을 하는지 확인하세요.

#### Phase 5 — Long Context 지연 곡선, 유효 회상(Effective Context) & Compaction 실측
1. **단계별 지연 및 회상 곡선**:
   - Phase 1 실효 최대 입력의 약 85% 범위 내에서 `4K`, `16K`, `32K`, `64K`, `128K`, `256K`, `512K` 등 단계를 구성하세요(`quick` 모드는 `4K`, `32K`, `64K`, 최대 근처 1지점).
   - 각 지점에서 무해한 반복/기술 문서 더미 텍스트의 **시작(10%)·중간(50%)·끝(90%)**에 서로 다른 고유 코드(needle)를 숨겨 3개 모두 정확히 회상하는지 확인하세요.
   - 기록: `ttft_ms`, `prefill_tps`(대략 `input_tokens / (ttft_ms / 1000)`), `decode_tps`, `needle_start_ok`, `needle_middle_ok`, `needle_end_ok`.
   - `effective_context_ceiling`: 회상 실패가 시작되거나 TTFT/안정성이 급격히 무너지기 직전의 안전한 토큰 수.
2. **Compaction(대화 압축) 품질 간이 확인**:
   - 약 16K~32K 토큰 길이의 가짜 코딩 대화(파일 경로, 함수명, 버그 원인, 결정 사항, 미완료 TODO 5개 포함)를 요약하게 하고, opencode 등이 요구하는 영어 Markdown 제목(`## Objective`, `## Decisions`, `## Remaining Work` 등) 유지 여부, 핵심 사실 5개 보존율(`facts_preserved`), 소요 시간(`latency_ms`), 잘림 여부를 기록하세요.

#### Phase 6 — 스트리밍, Prefix Caching(KV Cache), 동시성 & Rate Limit 실측
1. **스트리밍 세부 동작**: SSE 청크 정상성, `stream_options: {"include_usage": true}` 수용 및 마지막 청크 `usage` 반환 여부.
2. **Prefix Caching(KV Cache) 탐지**:
   - 약 16K~32K 고정 프리픽스(시스템 지시+가짜 문서) 뒤에 서로 다른 짧은 질문 2개를 보내 **cold(1회차) vs warm(2회차, 직후 및 동일 prefix)**의 `ttft_ms`를 비교하세요.
   - 응답 `usage.prompt_tokens_details.cached_tokens`(또는 `cached_tokens` 유사 필드) 존재 여부를 기록하세요.
3. **안전한 동시성(Concurrency) 램프**:
   - `1 -> 2 -> 4 -> 8 -> 16`(모델별 `quick`은 `1 -> 2 -> 4`까지만) 순서로 짧은 스트리밍 요청(출력 64~128토큰)을 동시 전송하세요.
   - `429`/`5xx` 연속 발생 또는 `ttft_p50_ms`가 `parallel=1` 대비 **5배 이상** 상승하면 즉시 중단하고, `safe_parallel_limit`은 안정 구간의 최대치(또는 보수적으로 그 아래)로 기록하세요.
   - 응답 헤더의 `x-ratelimit-*`, `retry-after` 등(값은 유지하되 계정/조직 ID가 있으면 마스킹)을 기록하세요.

#### Phase 7 — 한국어/영어 동작, 번역 필요성 및 역할 적합성 간이 실측
1. **한국어 지시 준수**: 한국어 질문(코드 수정 지시 + 간결한 한국어 답변 요청)에 한국어로 일관되게 답하는지, 혼합 언어/번역투 누수가 있는지 기록하세요.
2. **번역 필요성 판단 근거**:
   - `nemotron`은 특히 **Phase 2에서 확인된 회사 서버의 기본/가능한 thinking 상태**를 고려해 평가하세요.
   - `docs/research/2026-12-23-prompt-language.md` 결과와 대조해, 한국어 원문 vs 영어 번역 질문의 응답 품질/지연/추론 토큰 차이를 소규모(5~10문항)로 확인하고 `true | false | conditional`로 판정하세요.
3. **번역기 후보(`gemma` vs `inkling`) 간이 평가**:
   - `llmswitch/translate/quality.py` 또는 고정 문장(코드·백틱·파일 경로·숫자 포함 5~10문장)으로 번역 시간과 누락/오역을 비교하세요.
4. **코드 리뷰 능력 간이 비교**:
   - 저장소에 `docs/research/review-comparison/orders.py`가 있으면 모델당 1회씩(단, 정답/시드 버그 목록은 프롬프트에 넣지 말고 출력만 채점) 버그 탐지 수와 소요 시간을 비교해 `recommended_roles`에 반영하세요.

#### Phase 8 — 비식별화된 결과 파일 생성 및 자체 검증
1. `.probe-output/probe-results.json`을 `docs/company-harness-probe/report-schema.json` 구조에 맞춰 작성하세요(유효한 JSON, UTF-8).
2. `.probe-output/probe-report.md`를 한국어로 작성하세요. 필수 섹션:
   - 한눈에 보는 요약표 (모델별 `model_id`, `effective_max_input`, `max_output`, thinking 기본값/활성화/추천 설정, temp 추천, tool calling, prefix cache, safe parallel, 추천 역할)
   - 핵심 발견 사항 & 함정(Gotchas) (예: thinking ON + temp=0 루프, tool calling 시 `<tool_call>` 누수, 413 payload 제한 등)
   - Phase별 상세 실측표 및 근거
   - `llmswitch` Gap 목록 (`llmswitch_gaps`와 1:1 일치)
   - 미측정 항목(`untested`)과 사유
3. **필수 비식별화(Redaction) 자동 검사**:
   - Python 정규식으로 `.probe-output/probe-results.json`과 `.probe-output/probe-report.md`를 스캔하세요:
     - `Bearer\s+[A-Za-z0-9._\-]{8,}`, `sk-[A-Za-z0-9]{10,}`, `api[_-]?key\s*[:=]\s*["']?[A-Za-z0-9._\-]{8,}`
     - 실제 `COMPANY_BASE_URL` 호스트 문자열, 사설 IPv4(`10.x`, `172.16-31.x`, `192.168.x`), `Authorization:` / `x-api-key:` 실제 값
   - 0건일 때만 `redaction_check.passed = true`로 설정하고 JSON을 저장하세요.
   - 마지막에 사용자에게 `.probe-output/probe-report.md`와 `.probe-output/probe-results.json` 경로, 검사 결과, 가장 중요한 5줄 요약만 출력하세요.

## [프롬프트 끝]
