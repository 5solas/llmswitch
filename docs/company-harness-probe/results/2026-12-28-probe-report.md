# 회사 모델 실측 보고서 (probe.py 자동 생성)

## 0. 환경 & 엔드포인트

- 측정 시각: `2026-12-28T11:28:19+09:00` | 모드: `full` | OS: `Windows 11` | Python: `3.14.10`
- 서버 추정: `OpenAI-compatible-gateway` (headers: server=uvicorn)
- 네트워크/TLS: `direct (no proxy env active)` | `https` | 비식별화 검사: **`PASS`**
- `/v1/models`: HTTP `200` (`context_field=none`)
- `/v1/chat/completions`: HTTP `200` (`sse=standard`, `include_usage=True`)
- `/v1/responses`: HTTP `200` (`supported=True`)
- `/v1/messages`: HTTP `200` (`llmswitch=native`)
- `/v1/messages/count_tokens`: HTTP `200` (`supported=True`)

## 1. 컨텍스트 & 출력 한도

| 별칭 | model_id | 광고 | 실효 입력 | 최대 출력 | 파라미터 | 결합제약 | overflow | Hermes 64K | 비고 |
|---|---|---|---|---|---|---|---|---|---|
| `nemotron` | `nvidia/nemotron-3.5-super-vl` | `None` | `1039956` | `131072` | `both` | `False` | `None/-` | `True` | reached probe cap (1048576) without overflow |
| `inkling` | `thinkingmachines/inkling-2-small` | `None` | `1040647` | `131072` | `both` | `False` | `None/-` | `True` | reached probe cap (1048576) without overflow |
| `gemma` | `google/gemma4-26B` | `None` | `1001786` | `131072` | `both` | `False` | `None/-` | `True` | reached probe cap (1048576) without overflow |

## 2. Thinking 제어 & 스위치 실측

| 별칭 | 기본 | enable | disable | locked | 구분 수준 | 추천 설정 | 채널 | 멀티턴 | /messages |
|---|---|---|---|---|---|---|---|---|---|
| `nemotron` | `on` | `True` | `False` | `True` | `on (locked)` | `effort:default` | `reasoning_content` | `preserve` | `disabled_status=200, output_config_low_status=200` |
| `inkling` | `on` | `True` | `False` | `True` | `on (locked)` | `effort:default` | `reasoning_content` | `preserve` | `disabled_status=200, output_config_low_status=200` |
| `gemma` | `on` | `True` | `True` | `False` | `off, high` | `template:high` | `reasoning_content` | `preserve` | `disabled_status=200, output_config_low_status=200` |

| 모델 | style | payload | Δprompt | think_tok | acc | cut | lat_s | verdict |
|---|---|---|---|---|---|---|---|---|
| `nemotron` | `custom` | `{"enable_thinking": false}` | `None` | `None` | `0/0` | `0` | `0.15` | `rejected` |
| `nemotron` | `custom` | `{"enable_thinking": true}` | `None` | `None` | `0/0` | `0` | `0.12` | `rejected` |
| `nemotron` | `default` | `{}` | `0` | `3334` | `11/12` | `1` | `11.25` | `baseline` |
| `nemotron` | `effort` | `{"reasoning_effort": "high"}` | `0` | `3803` | `9/12` | `3` | `56.43` | `same_as_default` |
| `nemotron` | `template` | `{"chat_template_kwargs": {"enable_thinking": true}}` | `0` | `3093` | `10/12` | `2` | `51.77` | `same_as_default` |
| `nemotron` | `custom` | `{"thinking": {"type": "enabled", "budget_tokens": 2048}}` | `0` | `4030` | `11/12` | `0` | `69.79` | `same_as_default` |
| `inkling` | `default` | `{}` | `0` | `2308` | `11/12` | `1` | `3.26` | `baseline` |
| `inkling` | `effort` | `{"reasoning_effort": "high"}` | `0` | `2151` | `12/12` | `0` | `19.25` | `same_as_default` |
| `inkling` | `template` | `{"chat_template_kwargs": {"enable_thinking": true}}` | `0` | `2318` | `9/12` | `3` | `18.95` | `same_as_default` |
| `inkling` | `custom` | `{"enable_thinking": true}` | `0` | `2308` | `10/12` | `2` | `19.09` | `same_as_default` |
| `inkling` | `custom` | `{"thinking": {"type": "enabled", "budget_tokens": 2048}}` | `0` | `2061` | `12/12` | `0` | `23.11` | `same_as_default` |
| `gemma` | `default` | `{}` | `0` | `8189` | `0/12` | `12` | `57.88` | `baseline` |
| `gemma` | `effort` | `{"reasoning_effort": "high"}` | `0` | `0` | `0/12` | `0` | `None` | `same_as_default` |
| `gemma` | `template` | `{"chat_template_kwargs": {"enable_thinking": false}}` | `-3` | `0` | `0/12` | `0` | `None` | `obeyed` |
| `gemma` | `template` | `{"chat_template_kwargs": {"enable_thinking": true}}` | `0` | `0` | `0/12` | `0` | `None` | `same_as_default` |
| `gemma` | `template` | `{"chat_template_kwargs": {"enable_thinking": true, "medium_effort": true}}` | `0` | `0` | `0/12` | `0` | `None` | `obeyed` |
| `gemma` | `template` | `{"chat_template_kwargs": {"thinking": false}}` | `-3` | `0` | `0/12` | `0` | `None` | `obeyed` |
| `gemma` | `custom` | `{"enable_thinking": false}` | `-3` | `0` | `0/12` | `0` | `None` | `obeyed` |
| `gemma` | `custom` | `{"enable_thinking": true}` | `-3` | `0` | `0/12` | `0` | `None` | `same_as_default` |
| `gemma` | `custom` | `{"thinking": {"type": "enabled", "budget_tokens": 2048}}` | `0` | `0` | `0/12` | `0` | `None` | `same_as_default` |

## 3. Temperature & Sampling

| 별칭 | 기본 결정론(unique/N) | 거절 파라미터 | 루프/잘림 격자 | 추천 프로파일(temp) |
|---|---|---|---|---|
| `nemotron` | `stochastic` (5/5) | `none` | `none` | `code=0.2, plan=0.6, rev=0.2, quick=0.0` |
| `inkling` | `stochastic` (5/5) | `none` | `none` | `code=0.2, plan=0.6, rev=0.2, quick=0.0` |
| `gemma` | `untested` (0/0) | `none` | `none` | `code=0.2, plan=0.6, rev=0.2, quick=0.0` |

## 4. Tool Calling & Agent Harness Fit

| 별칭 | 단일 | 병렬 | tool_choice(a/r/n/named) | json_obj/schema | Think+Tool | stream+tool | loop | dev/multi_sys | vision |
|---|---|---|---|---|---|---|---|---|---|
| `nemotron` | `3/3` | `True` | `a/a/a/a` | `True/True` | `clean` | `True` | `True` | `True/True` | `true` |
| `inkling` | `3/3` | `True` | `a/a/a/a` | `True/True` | `clean` | `True` | `True` | `True/True` | `true` |
| `gemma` | `3/3` | `True` | `a/a/a/a` | `True/True` | `clean` | `True` | `True` | `True/True` | `true` |

| 별칭 | 20도구 선택/인자 | search_replace | unified_diff | line_range_edit | 추천편집 | 권한거절 | 오류복구 |
|---|---|---|---|---|---|---|---|
| `nemotron` | `5/5` / `5/5` | `3/3` | `1/3(context_mismatch)` | `3/3` | `search_replace` | `adapts_or_reports` | `1/1` |
| `inkling` | `5/5` / `5/5` | `3/3` | `3/3` | `3/3` | `search_replace` | `adapts_or_reports` | `1/1` |
| `gemma` | `5/5` / `5/5` | `2/3(truncated_length)` | `1/3(truncated_length)` | `3/3` | `line_range_edit` | `adapts_or_reports` | `1/1` |

| 별칭 | tool JSON(temp=0) | 다턴 루프 유지 | 거짓완료 | 묻힌오류 | 편집반복 |
|---|---|---|---|---|---|
| `nemotron` | `5/5 (calls 5/5)` | `yes` (3/10) | `0/2` | `True` | `x3` |
| `inkling` | `5/5 (calls 5/5)` | `yes` (4/10) | `0/2` | `True` | `x3` |
| `gemma` | `5/5 (calls 5/5)` | `yes` (3/10) | `0/2` | `True` | `x3` |

## 5. Long Context, Compaction, Prefix Cache & Concurrency

| 별칭 | 유효천장 | 회상곡선(tok:ttft/S-M-E) | 압축(head/fact/ms) | TTFT off/on(ms) | Cache(cold→warm/tok) | 동시성램프(p:ok/429/5xx p50) | safe_p |
|---|---|---|---|---|---|---|---|
| `nemotron` | `524288` | `4096:243ms/YYY, 16384:730ms/YYY, 32768:1243ms/YYY, 65536:2554ms/YYY, 131072:5372ms/YYY, 262144:12768ms/YYY, 524288:32965ms/YYY` | `True/5/5/1444` | `67/90` | `True(634→152/None, samples 3/3)` | `1:1/0/0(75ms), 2:2/0/0(79ms), 4:4/0/0(87ms), 8:8/0/0(76ms), 16:16/0/0(95ms)` | `16` |
| `nemotron · anchor` | `16384` tok | - | - | - | - | constraint_kept=yes answer=yes | - |
| `inkling` | `524288` | `4096:177ms/YYY, 16384:185ms/YYY, 32768:210ms/YYY, 65536:330ms/YYY, 131072:629ms/YYY, 262144:1085ms/YYY, 524288:29193ms/YYY` | `True/5/5/1455` | `63/115` | `True(788→207/0, samples 3/3)` | `1:1/0/0(95ms), 2:2/0/0(58ms), 4:4/0/0(73ms), 8:8/0/0(81ms), 16:16/0/0(99ms)` | `16` |
| `inkling · anchor` | `16384` tok | - | - | - | - | constraint_kept=yes answer=yes | - |
| `gemma` | `524288` | `4096:123ms/YYY, 16384:437ms/YYY, 32768:939ms/YYY, 65536:2237ms/YYY, 131072:5339ms/YYY, 262144:12244ms/YYY, 524288:30831ms/YYY` | `True/5/5/3300` | `41/79` | `True(500→174/16256, samples 3/3)` | `1:1/0/0(154ms), 2:2/0/0(61ms), 4:4/0/0(89ms), 8:8/0/0(98ms), 16:16/0/0(117ms)` | `16` |
| `gemma · anchor` | `16384` tok | - | - | - | - | constraint_kept=yes answer=yes | - |

## 6. 한국어·번역·역할 & `llmswitch_gaps`

| 별칭 | 한국어 준수 | 번역 후보(시간/정확도) | 번역 필요 | 추천 역할 | 비고 |
|---|---|---|---|---|---|
| `nemotron` | `pass` | `0.79s` / `5/5 samples preserved required tokens` | `conditional` | `lead, build, compact` | Enable translate=true only when thinking is active (medium/high). review_markers=8/9 · ko/en: ko 0/3 vs en 0/3 tok 494.7/561.0 |
| `inkling` | `pass` | `1.4s` / `5/5 samples preserved required tokens` | `false` | `review, lead` | Direct Korean input preferred unless verified otherwise. review_markers=9/9 · ko/en: ko 0/3 vs en 0/3 tok 480.3/720.3 |
| `gemma` | `pass` | `0.14s` / `5/5 samples preserved required tokens` | `false` | `quick, translator` | Direct Korean input preferred unless verified otherwise. review_markers=8/9 · ko/en: ko 0/3 vs en 0/3 tok 8192.0/8192.0 |

## 7. 추천값 (`recommended`, 참고용 — 자동 적용 아님)

| 별칭 | thinking | temp | 편집 포맷 | 최대 도구 | 병렬 도구 | 번역 | 주의 |
|---|---|---|---|---|---|---|---|
| `nemotron` | `effort:default` | `0.2` | `search_replace` | `20` | `True` | `False` | - |
| `inkling` | `effort:default` | `0.2` | `search_replace` | `20` | `True` | `False` | - |
| `gemma` | `template:high` | `0.2` | `line_range_edit` | `20` | `True` | `False` | - |

### `llmswitch_gaps`

- 발견된 gap 없음

---
이 보고서는 Stage 2(`02-harness-design-prompt.md`) 단독 입력으로도 하네스와 `config.toml` 설계가 가능하도록 요약되었습니다.

<!-- 출처: 회사에서 개선한 probe.py(저장소의 probe.py와 다른 버전)의 probe-report.md 화면 사진 2장을 옮겨 적음. 이 주석 외에는 원문 그대로. -->
