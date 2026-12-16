# Relay speed: Python compared with a minimal Go relay

Measured on a Ryzen 7 7700X, Windows 11, loopback upstream that sends one SSE event per token for 8 s. The Go relay
only parses the body and every event; it has no routing, limits or records, so it is a lower bound for any rewrite.

| streams x tokens/s | Python: delay to first token (median / max) | Go | Python: delay per token (p50 / p99) | Go (p99) |
|---|---|---|---|---|
| 24 x 100 | 66 / 78 ms | 4 / 6 ms | 0 / 0.5 ms | 0 |
| 24 x 400 | 66 / 88 ms | 4 / 6 ms | 0.5 / 1.6 ms | 0 |
| 48 x 100 | 103 / 157 ms | 5 / 8 ms | 0.5 / 1.6 ms | 0 |
| 48 x 400 | 110 / 211 ms | 5 / 8 ms | 9 / 15 ms | 0 |
| 72 x 400 | 167 / 364 ms | 8 / 13 ms | 16 / 25 ms | 0 |
| 24 x 100, 800 KB request | 161 / 175 ms | 18 / 22 ms | 0 / 0.5 ms | 0 |

All streams start in the same instant, the worst case. No events were lost and the tokens per second stayed the same.
At 48 x 400 (19,200 tokens/s in total) the Python relay uses one full core: that is its ceiling.

Decision: stay with Python. Real models need 550-830 ms to the first token and a translated question needs a whole model
call, so a rewrite would hide 0.1 s at best, and about 2,400 lines of translation code would have to be ported.
Reconsider when the server really delivers more than about 19,000 tokens/s in total, or beyond 72 busy streams.

## Measured again with translation and all later features

Same computer, another test program: the model server sends 100 tokens/s per stream; all streams start together.

| streams | no relay | relay, before the fix | relay, after the fix |
|---|---|---|---|
| 24 | 52 ms | 100-180 ms | 87 ms |
| 48 | 67 ms | 400-550 ms | 118-179 ms |
| 72 | 111 ms | 770 ms | 278 ms |

The fix: httpcore looked for the optional module `sniffio` on the disk several times per request; `network.py` now says
once that it is not there.

With `translate = true` the first text comes later, also when the question is already translated: 0.3 s at
400 tokens/s, 0.8 s at 100 tokens/s. The relay holds up to 200 characters (at most 2 s) to see whether the answer is
Korean. `answer_korean = false` in `[translation]` turns this off. No events were lost in any run.
