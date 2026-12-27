# 하네스 구성 설계 프롬프트 (Stage 2)

Stage 1 실측이 끝나 비식별화 검사를 통과한 `probe-report.md`와 `probe-results.json`을 확보한 뒤, 아래 `[프롬프트 시작]`부터 `[프롬프트 끝]`까지를 에이전트에 전달하고 두 결과 파일을 함께 첨부(또는 경로 지정)하세요.

---

## [프롬프트 시작]

당신은 `llmswitch` 및 멀티 에이전트 코딩 하네스(**필수 대상 3종: `omp`, `opencode2`, `hermes agent`**; 보조 참고: `omo`, `Claude Code`) 아키텍트입니다.  
첨부한 회사 서버 **실측 결과(`probe-report.md` 단독, 또는 `probe-results.json` 병행)**만 근거로 삼아, 추측 없이 실제 동작에 맞춘 **`llmswitch` 설정(`config.toml`)**과 **`omp` · `opencode2` · `hermes agent` 3종 공통 하네스 구성안**을 설계하세요.

### 1. 입력 파일

- 실측 보고서(필수): `<PATH_TO_probe-report.md>` (대량 JSON 반출이 불가한 경우 이 파일 단독으로 진행)
- 실측 JSON(선택): `<PATH_TO_probe-results.json>`
- 대상 저장소 참고 문서:
  - `llmswitch`: `llmswitch/config.py`, `llmswitch/thinking.py`, `llmswitch/dialect.py`, `llmswitch/anthropic/dialect.py`, `config.example.toml`, `docs/company-setup.md`
  - 3종 에이전트 검증 스펙: `docs/verified/omp.md`, `docs/verified/opencode.md`, `docs/verified/hermes.md`
  - 장기 실행·호출 규약: `docs/research/2026-12-25-agent-goal-loop-and-invocation.md`

### 2. 절대 원칙

1. **실측값 우선**: DeepInfra 기준 기존 값(`config.example.toml`)이나 모델 카드 공개 스펙이 실측값과 다르면 **무조건 실측값**을 사용하세요.
2. **미측정(`untested`/`null`) 명시**: 실측되지 않은 값을 임의로 채우지 말고 보수적 기본값 + 재측정 필요 항목으로 분리 표기하세요.
3. **보안**: 출력하는 `config.toml` 예시에도 실제 회사 주소/키는 절대 넣지 말고 `http://CHANGE-ME:8000/v1`, `api_key_env = "LLMSWITCH_COMPANY_KEY"` 같은 플레이스홀더를 유지하세요.
4. **불필요한 코드 변경 금지**: 현재 `llmswitch` 설정으로 해결되는 일은 코드 수정을 제안하지 말고, `llmswitch_gaps`에 실제로 기록된 불일치(`blocker`/`high` 우선)만 최소 수정안으로 제안하세요.

---

### 3. 의사결정 규칙 (반드시 적용)

#### A. `llmswitch` `config.toml` 수치 계산
1. **`context`**: `min(effective_max_input_tokens, effective_context_ceiling)`을 기준으로 보수적으로 확정하세요(실효 한도가 회상 실패 지점보다 훨씬 크면 회상 안정 구간을 선택하고 그 이유를 적으세요).
2. **`output`**: `effective_max_output_tokens` 이하로 설정하되, `input_plus_output_coupled == true`이면 `context`의 약 20~25%(또는 65536 중 작은 값) 이내로 제한하세요.
3. **Hermes 최소 길이 검증**:
   - `lead`, `build`, `review`, `compact` 각 역할에 대해 `told_context = (min(role_context) - max(role_output)) * 95 // 100` 값을 직접 계산해 표로 제시하세요.
   - 64,000 미만이면 Hermes 기동 불가 경고를 최상단에 표시하고 `output` 축소 또는 서버 설정 상향 요청 문구를 작성하세요.
4. **`thinking` 및 `thinking_style`**:
   - `distinct_levels_obeyed`에서 실제로 구분된 값만 선택하세요.
   - 서버 기본값이 `off`이고 `can_enable == true`이면 역할별로 켜기/끄기 정책을 설계하세요.
   - 서버가 `effort`와 `template` 모두로 제어되지 않으면(`custom_needed`) 임의로 우겨 넣지 말고 `llmswitch` 코드 수정안(섹션 4-C)으로 분리하세요.
5. **`sampling`**:
   - `recommended_profiles`와 `temperature_thinking_grid` 결과를 대조해 **무한 루프/반복(degeneration)**이 발생한 조합은 절대 사용하지 마세요.
   - 현재 `llmswitch`는 `{**spec.sampling, **body}`로 병합하므로, 에이전트 도구가 명시적 `temperature`를 보내 `spec.sampling`이 덮어씌워지는 위험이 있는지 판단하세요.
6. **`translate` 및 `translator`**:
   - `thinking == "off"` 상태가 강제되는 모델에는 `docs/research/2026-12-23-prompt-language.md` 결과에 따라 `translate = true`를 **기본적으로 끄고**, 실측 `korean_vs_english_delta_notes`가 명확히 영어 우위일 때만 예외로 두세요.
   - `translator` 모델은 `translate = true`를 절대 갖지 못합니다(`llmswitch/config.py` 제약).
7. **`anthropic`**:
   - `/v1/messages`가 `native`로 확인되고 thinking 제어도 동작하면 `"native"`, 미지원이거나 `/v1/messages`에서 thinking 제어가 깨지면 `"convert"`를 권장하세요.
8. **`parallel`, `first_output_timeout_s`, `total_wait_s`**:
   - `parallel`: `safe_parallel_limit` 이하(보통 안전 구간의 70~80%를 기본값으로).
   - `first_output_timeout_s`: 측정된 최악의 장문/추론 TTFT의 1.5~2배로 하되, 게이트웨이 idle 타임아웃보다 짧게 유지.
   - `total_wait_s`: 도구 한도(예: omo 300초)보다 작게(예: 240초) 유지.
9. **`fallback` 안전성**:
   - 도구 호출 안정성이 떨어지거나 `raw_tag_leak`/`broken_args`가 발생한 모델(예: Gemma 등)은 절대 `lead`, `build`, `review`의 `fallback`에 넣지 마세요.

---

### 4. 산출물 형식 (반드시 4개 섹션으로 출력)

#### 섹션 1 — 바로 적용 가능한 `config.toml` 초안 및 계산 근거
- 전체 `config.toml` 초안 (주석에 각 수치가 `probe-results.json`의 어느 실측값에서 왔는지 명시)
- 역할별 `told_context` 계산표 (`lead`, `build`, `review`, `quick`, `compact`)
- 프리셋(`nemotron`, `inkling`, `no-inkling` 또는 실측 결과에 맞는 최적 프리셋 구성)

#### 섹션 2 — 에이전트 하네스 설계 블루프린트 (`omp`, `opencode2`, `hermes agent` 공통)
아래 **11개 항목**을 표와 구체적 설정 규칙으로 정리하세요:
1. **역할 라우팅표**: `lead` / `build` / `review` / `quick` / `compact` / `translator` 각각 1순위·대체·선정 근거.
2. **Thinking & 추론 채널 정책**: 역할별 thinking 레벨, `reasoning_content` vs `<think>` 파싱/노출 규칙, 멀티턴 assistant 추론 히스토리 유지/제거(`preserve` vs `strip_required`) 규칙.
3. **작업별 Sampling 프로파일표**: `coding/tool-use`, `planning/reasoning`, `review`, `quick/classify`, `compaction`, `translation` 각각의 `temperature`, `top_p`, 기타 파라미터(수용 확인된 것만) 및 금지 조합.
4. **컨텍스트 예산 & Compaction 임계치표**: `omp`(80%, `[soft]`), `opencode2`(85%, `## Objective` 유지), `hermes`(<= 0.80, gateway 0.85 미만) 중심 + `omo`(62%)·`claude` 보조 참고 각각의 실제 토큰 시작점과 `compact` 모델 적합성.
5. **Tool Calling 어댑터 규칙**: `parallel_tool_calls` 켜기/끄기, `tool_choice` 폴백, `strict json_schema` 사용 여부, Thinking ON + Tools 안전 가드(`raw_tag_leak` 방지), Gemma `developer`/`system` role 정규화 필요 여부.
6. **도구 노출 상한 및 동적 로딩 전략(`agent_harness_fit.multi_tool_scaling`)**: 20개 동시 노출 시 정확도/환각 결과에 따른 모델별 최대 도구 수, 그룹별 지연 로딩(lazy tool loading) 필요 여부.
7. **파일 수정 도구 포맷 선정(`agent_harness_fit.code_edit_formats`)**: `search_replace` / `unified_diff` / `line_range_edit` / `full_file` 중 기본 편집 포맷과 폴백 포맷, 파서 엄격도 규칙.
8. **실패 복구·권한 거절·루프 차단기 정책(`agent_harness_fit.error_recovery_and_stop`)**: 동일 실패 호출 재시도 상한(circuit breaker), `PERMISSION_DENIED` 수신 시 즉시 에스컬레이션/보고 규칙, 조기 종료·거짓 완료 방지를 위한 외부 검증 게이트(exit code check).
9. **프롬프트 조립 & Prefix Caching 전략**: KV 캐시 감지 시(정적 시스템 프롬프트/도구 정의/규칙을 앞단에 고정하고 변동 정보는 끝에 배치) vs 미감지 시(프롬프트 길이 최소화 우선).
10. **동시성·재시도·타임아웃 가드레일**: 모델별 워커 풀 상한, `429`/`5xx` 백오프(`Retry-After` 준수 여부), 게이트웨이 idle 타임아웃 회피 전략, 스트리밍 끊김 대응.
11. **3종 에이전트(`omp` / `opencode2` / `hermes agent`) 공통 하네스 호환 매트릭스 (필수)**:
    - **공통 레이어**: `llmswitch` 고정 역할(`lead`/`build`/`review`/`quick`/`compact`), 프로젝트 공용 지침/스킬, git worktree 격리, 완료 검증 게이트(exit code check), 금지 명령 정책, Windows `cp949`/stdin EOF/`NO_PROXY=127.0.0.1,localhost` 규칙.
    - **`omp` (`19.8.9`) 어댑터 설정**: `models.yml` / `config.yml`, `compaction.methodOrder: [soft]`, `compaction.thresholdPercent`, `compat.maxTokensField: max_tokens`, `compat.supportsDeveloperRole: false`, `reasoning: false`, `goal.continuationModes: [interactive, rpc]`, `bash.patterns` deny, `disabledProviders` + `PI_AI_CODEX_CLIENT_VERSION`.
    - **`opencode2` (`2.6.6`) 어댑터 설정**: `opencode.json` + `opencode.jsonc` 양쪽 `provider.use` 우회 차단(`* deny` → `llmswitch allow`), `compatibility.maxTokensField: "max_tokens"`, `capabilities.reasoning.supported: false`, `agents.compaction.model` + `## Objective` 영어 제목 보존, 글로벌 `policies` (`shell:` PowerShell 패턴, `--auto` 시 `.env` 읽기 허용 주의), `run --session <id> --format json --auto < task.md`.
    - **`hermes agent` (`0.19.0`) 어댑터 설정**: `model.context_length` + `model_overrides.custom.<role>.context_window`(>= 64,000 필수), `compression.threshold`(<= 0.80, gateway 0.85 미만), `auxiliary.compression.model = compact`(스트리밍), `auxiliary.vision.timeout > total_wait_s`, `api_key` 미설정(`.env` 오염 방지), 본체 요청이 `reasoning_effort: "medium"`을 붙이고 `max_tokens`를 생략하는 특성 반영, `/goal` + `/goal gate add <cmd>`, 외부 워커(`opencode2 run --session`, `omp --mode rpc` Python 브리지) 호출 규약.

#### 섹션 3 — `llmswitch` 코드 변경 필요 항목 (해당 시에만)
`llmswitch_gaps`에 기록된 항목만 다음 형식으로 우선순위화해 제시하세요. (Gap이 없으면 "코드 변경 불필요"라고 명시)
- 문제 & 실측 근거
- 영향 받는 모듈(예: `llmswitch/thinking.py`, `llmswitch/dialect.py`, `llmswitch/config.py`, `llmswitch/probe.py`)
- 최소 변경 설계안(기존 계약 `docs/contracts.md` 호환 유지, 단위 테스트 대상 포함)

#### 섹션 4 — 적용 후 검증 체크리스트
- `uv run llm check` (또는 `llm check`)에서 특별히 눈여겨볼 항목 번호
- `llm test` 및 동시성 스모크(`llm test --parallel <safe_limit>`) 실행 명령
- 하네스 첫 실전 투입 전 5분 점검 항목(thinking 실제 활성화 확인, tool calling 무결성, compaction 동작, 한글 응답 품질)

## [프롬프트 끝]
