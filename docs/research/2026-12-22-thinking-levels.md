# 모델별 추론 강도 실측 (DeepInfra, 2026-12-22~23)

서버가 어떤 값을 **받는지**와 모델이 그 값을 **실제로 따르는지**를 따로 쟀습니다.

## 결론

| 모델 | 실제로 구분되는 수준 | 설정 |
|---|---|---|
| nemotron | 끔 / 중간 / 켬 | `thinking_style = "template"`. 그래야 `medium`이 통합니다 |
| gemma | 끔 / 켬 | `thinking = "off"`. 켜면 답이 약 25초에서 약 150초로 늦어집니다 |
| inkling | 끔 / 낮음 / 중간 이상 | `thinking_style`은 적지 않습니다(`effort`). `low`가 통합니다 |

- DeepInfra는 세 모델 모두 `none minimal low medium high xhigh max`를 받습니다. 다른 값은 422로 거절합니다. Claude Code용 주소(`/messages`)는 `low`부터 `max`까지만 받습니다.
- 받는다고 따르는 것은 아닙니다. nemotron과 gemma는 `minimal`이나 `low`부터 `max`까지 모델에 들어가는 입력의 크기도, 추론량도 구분되지 않았습니다.
- 그래서 llmswitch가 `minimal`, `xhigh`, `max`를 지원하지 않아도 잃는 것이 없습니다.

## 잰 방법

답이 하나로 정해진 문제 4개(나누어떨어지는 수 세기, 순열 세기, 코드 추적, 동전 조합)를 수준마다 4번씩, 모두 16번 풀게 했습니다. 추론 토큰은 서버가 알려준 `reasoning_tokens`이고, 표의 값은 중앙값입니다. 답은 최대 16,384토큰입니다.

## 추론 토큰

| 보낸 값 | nemotron | gemma | inkling |
|---|---|---|---|
| 보내지 않음 | 4,362 | 재지 않음 | 2,174 |
| `none` | 0 (정답 10/16) | 0 (정답 15/16) | 0 (정답 16/16) |
| `minimal` | 3,776 (다시 잰 값) | 9,999 | 1,314 |
| `low` | 4,314 | 9,129 | 1,346 |
| `medium` | 3,902 | 9,005 | 1,836 |
| `high` | 4,365 | 10,215 | 2,096 |
| `xhigh` | 3,979 | 11,054 (정답 15/16) | 2,302 (정답 15/16) |
| `max` | 3,934 | 10,442 (정답 15/16) | 2,153 (정답 15/16) |
| `template` 방식의 `medium` | **1,719** | 재지 않음 | 재지 않음 |

정답 수를 적지 않은 칸은 16개를 모두 맞혔습니다. `xhigh`와 `max`에서 틀린 것은 모두 답이 길이 제한에 걸려 잘린 경우입니다.

- **nemotron:** `low`부터 `max`까지는 우연한 차이로 볼 수 있습니다(p = 0.92). `template` 방식의 `medium`은 추론량이 `high`의 약 1/3이고(p < 0.001), 답 시간은 18초에서 7초로 줄었습니다.
- **gemma:** `minimal`부터 `max`까지 뚜렷한 차이가 없습니다(p = 0.07).
- **inkling:** `low`에서 `medium`으로 올리면 추론이 1.65배로 늘어납니다(p < 0.001). `medium`과 `high`(p = 0.23), `high`와 `max`(p = 0.13)는 구분되지 않았습니다.
- **inkling의 `none`:** 코드 추적 문제에서는 4번 중 3번 추론했습니다. 완전히 꺼진다고 볼 수 없습니다.

## 설정을 바꾼 뒤 nemotron을 다시 잰 값

아래 스크립트로 쟀습니다. `template` 방식의 `high`는 예전 설정(`effort` 방식의 `high`)과 구분되지 않으므로, 방식만 바꿔서는 평소 동작이 달라지지 않습니다.

| 보낸 값 | 추론 토큰 | 시간 | 정답 | `effort` 방식의 `high`와 비교 |
|---|---|---|---|---|
| `effort` 방식의 `high` | 3,722 | 15초 | 16/16 | 기준 |
| `effort` 방식의 `medium` | 4,222 | 17초 | 15/16 | 구분 안 됨 (p = 0.25) |
| `template` 방식의 `high` | 5,014 | 18초 | 16/16 | 구분 안 됨 (p = 0.18) |
| `template` 방식의 `medium` | 2,003 | 8초 | 16/16 | 0.40배 (p < 0.001) |
| `template` 방식의 `off` | 0 | 4초 | 8/16 | 추론 안 함 |

## Claude Code용 주소

`thinking_style`은 OpenAI 방식 요청에만 쓰입니다. DeepInfra의 `/messages` 주소로 `chat_template_kwargs`를 보내도 nemotron의 추론은 줄지 않았습니다. 이 주소에서 nemotron은 끄고 켜기만 되고, inkling은 `low`가 통합니다. gemma는 추론량을 재지 않았습니다. 서버에 `/messages`가 없어 중계기가 OpenAI 방식으로 바꿔 보낼 때(`convert`)는 `thinking_style`이 적용됩니다.

## 다시 재기

`config.toml`의 서버에 직접 묻습니다. 중계기는 꺼져 있어도 됩니다. **요금이 듭니다.** DeepInfra에서 nemotron 하나를 재는 데 약 2분 30초가 걸렸습니다. gemma는 추론을 켜면 답이 느려 훨씬 오래 걸립니다.

```
uv run python docs/research/thinking-levels/measure.py --quick
uv run python docs/research/thinking-levels/measure.py --model nemotron
```

- `--quick`은 서버가 받는 값과 입력 크기만 몇 초 만에 보여줍니다. 입력 크기가 다른 수준은 실제로 구분될 가능성이 높습니다. 크기가 같아도 inkling의 `low`처럼 구분되는 경우가 있으니, 정확히 알려면 전체를 재야 합니다.
- "구분 안 됨"은 차이가 없다는 증명이 아니라, 이 횟수로는 차이를 찾지 못했다는 뜻입니다. `--repeats`를 4보다 줄이면 진짜 차이도 놓칠 수 있습니다.
- 서버가 추론 토큰 수를 알려주지 않으면 글자 수의 비율로 어림합니다.

## 한계

- 계산과 코드 추적 문제로만 쟀습니다. 실제 코딩 품질까지 같다고 볼 수는 없습니다.
- 회사 서버는 다르게 동작할 수 있습니다. `llm check`는 추론이 꺼지는지만 확인합니다.
