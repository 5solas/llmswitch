# Context per role and a compaction role: implementation plan

> Executed natively in one session (superpowers:executing-plans), with one independent review at the end.

**Goal:** Tools use the full 1M window of `lead`, `build` and `review`, `quick` stays at 128K, and the model that
shortens long conversations is chosen in one place.

**Architecture:** Every role is told the shortest context of the models its presets give it, instead of the shortest of
all models. A fifth role `compact` gets the compaction requests of the tools; the relay never translates them. A request
that is too long for a model goes on to a candidate with a longer context.

**Spec:** `docs/research/2026-12-23-context-and-compaction.md` (sections 4 and 5) and the owner's answers of 2026-12-23:
company Nemotron takes 1M; `lead`, `build`, `review` only ever get 1M models; `quick` is fitted to 128K; this PC is
restored after the tests; no test at full size; commit and push at the end.

## Global constraints

- Those of `docs/superpowers/plans/2026-12-17-llmswitch.md`: Korean for users, English for code; only httpx, starlette,
  uvicorn; no key value anywhere; failing test first.
- A `config.toml` written before this change must load and work without an edit.
- Told length: `(shortest context - longest output) * 95 // 100` of the models concerned.
  1,048,576 -> 980,582; 262,144 -> 233,472; 131,072 -> 108,953.

## Review focus

1. Old `config.toml` without `compact` in its presets: `compact` follows the `lead` of the same preset.
2. `quick` gets more than 128K: the next longer model answers; without one the server's own 400 reaches the tool, which
   shortens the conversation by itself.
3. A fallback model says "too long" after the assigned one failed: the tool sees the first failure (it tries again), not
   the 400 (it would shorten the conversation for nothing).
4. `llm set lead gemma`: allowed, but the command, `llm status` and the page say that it is shorter than what tools expect.
5. Settings the user already has in `compaction` (omo, omp) or `compression` (Hermes) stay unless we need the key.

## Tasks

### 1. `config.py`: context per role, optional `compact`
- `ROLES = ("lead", "build", "quick", "review", "compact")`, `COMPACT = "compact"`.
- `role_context(cfg, role) -> int`, `model_context(cfg, name) -> int`; `advertised_context` is removed.
- `context_for` stays. `_check_context` checks every model and every role.
- `config.example.toml`: context 1048576 / 131072 / 1048576, `compact = "nemotron"` in the three presets.
- Tests (`test_config`): the example gives 980582 for lead, build, review, compact and 108953 for quick; a short model
  outside the presets of a role does not count; a preset without `compact` gets its `lead`; output >= context is refused.

### 2. Router, relay: `compact` is never translated; "too long" goes to a longer model
- `exchange._ask_in_turn`: `marked = translate[name] and route.role != COMPACT`; `Record.input == "compaction"`.
- `exchange`: `TOO_LONG_RE` on the body of a 400 or 413; ask the next candidate whose `context` is longer; no health
  penalty. No longer candidate: the 400 as it is, or the earlier failure when this was a fallback.
- Tests (`test_server`, `test_server_translation`): both shapes of a compaction request reach a marked model unchanged and
  without a call of the translator; quick -> nemotron after both wordings of "too long"; no longer model -> 400 with the
  server's words; first 503 then "too long" -> 503; any other 400 is not retried; a model named directly is not swapped.

### 3. Where people see roles: CLI, page, status, `/v1/models`
- `ROLE_TITLES["compact"] = "대화 압축"`; the page's `ROLES` and `INPUT`; five cards.
- `advice.short_roles(cfg, roles) -> list[str]`: one Korean line per role whose model is shorter than the role is told.
  Used by `/api/status` warnings, `llm set` and `llm use`.
- `/v1/models` tells every name its own length. `control.PATHS` leaves out what a tool cannot send.

### 4. Settings of the tools (values measured, see the spec)
- `relay_models`: context per role or model; `compact` is offered like the other roles.
- Hermes: compression -> `compact`; `auxiliary.compression.context_length`; `compression.threshold = 0.8`;
  `compression.threshold_tokens` = the length of lead (other versions cap at 256,000).
- opencode: `agents.compaction.model` -> `compact`.
- omo: `settings.json` `compaction.model`, `summarizationMaxDurationMs = 600000`, and per model a `reserveTokens` so that
  compaction starts at 62 % of what `compact` takes (omo sends it at most 60 % and drops the rest); category `deep` ->
  `lead`; the migrations of 5.1.164.
- omp: `compactionModel` -> `compact`; `compaction: {methodOrder: [soft], thresholdPercent: 80, idleEnabled: false}`.
- Claude Code: the shorter of lead and build. A `quick` request over 128K is moved by the relay.
- Samples in `docs/verified/samples` are changed first; the builders are tested against them.

### 5. `llm check`
- Item "최대 입력 길이" speaks of the roles that use a model; Hermes' minimum counts for lead, build, review, compact.
- New result there: `compact` is told less than lead, build or review -> 주의, with the line to change.
- `llm models`: a new model gets the length its server tells.

### 6. Documents
- `README.md`, `docs/company-setup.md`, `docs/contracts.md`, `docs/verified/*.md`, `TODO.md`.

### 7. Verification
- Full suite, ruff, format, ty.
- Each tool with its real settings files against a fake server in a throwaway home: trigger points, compaction model,
  request unchanged by the relay.
- This PC: `llm install`, `llm check`, `llm test`, one real compaction per tool with lowered lengths, `llm restore`, and
  hashes of all settings equal to those before.
- Independent review of the whole diff; commit; push `build-v1` and `main`.
