# Live comparisons on DeepInfra, 2026-12-17

## Which model should review (`review` role)
`review-comparison/orders.py` holds ten seeded bugs; each model reviewed it three times (`compare.py`).

| model | seeded bugs found | missed | median time |
|---|---|---|---|
| inkling | 10, 10, 10 | nothing | 15 s |
| nemotron | 9, 10, 10 | swallowed error (once) | 22 s |
| gemma | 9, 9, 9 | lock kept after an early return (always) | 6 s |

The line table in `compare.py` was off by two or three lines during the run; the counts above were scored again from the
saved answers with the corrected table. One short file with textbook bugs: it separates the models only a little.
Decision: `review = "inkling"` stays. Its fallback is nemotron.

## Which model should translate (`translator`)
`llm translate --check`, 20 fixed sentences, three runs each.

| translator | real mistakes | time for the whole check |
|---|---|---|
| gemma | 1 of 20, every run: "오류가 있는 줄만 보여 주고" became "Only show that there is an error" (the lines are lost) | 6-7 s |
| inkling | 0 of 20 | 7 s |

Decision: gemma stays the default, because inkling is often slow at the company and every Korean question would wait for
it. On days when inkling is fast, `translator = "inkling"` is the better choice.
