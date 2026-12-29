# Cross-module contracts

The plan (`docs/superpowers/plans/2026-12-17-llmswitch.md`) is the authority for behaviour. This file pins the names
that modules built in parallel must agree on. Change it only together with every user of the name.

## Layout rules
- `llmswitch/config.py` holds the frozen dataclasses. `home_dir()` (env `LLMSWITCH_HOME`) stands for `~` everywhere;
  never call `Path.home()` elsewhere. `data_dir()` is `~/.llmswitch`: `state.json`, `logs/`, `cache.sqlite3`,
  `llmswitch.pid`, `backups/`.
- Shared types: `llmswitch/contracts.py` (`ProcResult`, `RunCommand`, `HermesSetting`, `Finding`), `llmswitch/errors.py`,
  `llmswitch/translate/common.py` (`SseEvent`). `translate/sse.py` provides
  `async def parse_sse(chunks: AsyncIterator[bytes]) -> AsyncIterator[SseEvent]`.
- Provider keys come only from `ModelSpec.api_key()`: process env first, then the Windows user/machine environment in
  the registry. A key value never reaches a file, log line, exception text, response or command output.

## Routing (Task 2)
Signatures as in the plan, plus:
- `State.load(path, cfg)` never raises for a missing or damaged state file; it falls back to the default preset and to
  config values. `state.roles` always has all `ROLES`. `state.reconcile(cfg)` drops removed models and adds new
  ones; the server calls it after each config reload. `state.save()` writes atomically. Setters validate (Korean
  `ConfigError`) and save. `state.modified(cfg) -> bool`: roles differ from the named preset.
- `router.NAMES(cfg) -> list[str]`: the five roles, then model names. Roles and models may not share a name (config error).
- `config.role_context(cfg, role)` and `config.model_context(cfg, name)`: the length tools are told, `(shortest context -
  longest output) * 95 // 100` of the models that the presets give to the role, or of that model alone.
  `router.told_context(cfg, name)` takes either kind of name. The models chosen with `llm set` do not count: tools read
  the length only when they are installed. `advice.short_roles(cfg, roles) -> dict[str, str]` tells where that matters.
- `COMPACT = "compact"` is the role that shortens conversations for the tools. A preset without it uses its `lead`.
- `resolve` order: the assigned model, then `cfg.fallback` without duplicates; cooling models go last, never removed.
  Model names give exactly one candidate, and so does `review`: nobody stands in, the relay waits `REVIEW_WAIT_S`.
  For a stream it sends the status line after `REVIEW_START_S` and then keep-alive lines, because omo and opencode2 give up
  a silent relay after 300 s; a failure after that is an error event, and `x-llmswitch-model` is missing.
- `ModelSpec.may_have(role) -> bool`: a model with "gemma" in its `model_id` only has `quick`. A preset that says
  otherwise is a config problem, `State.set_role` refuses it, a saved switch is not used, `resolve` leaves it out.
- `limiter.LimitTimeout` is raised when `deadline` (a `time.monotonic()` value) passes while waiting.
  `snapshot() -> {model: {"running": int, "waiting": int, "limit": int}}`. `release()` is idempotent.

- On config reload: `state.reconcile(cfg)`, set `limiter.lead_extra`, then `limiter.set_limit` for every model.
  `/api/limit` calls both `state.set_parallel` and `limiter.set_limit`.

## Server (Tasks 3-6)
- `python -m llmswitch.server --config <path>` runs the relay in the foreground; `llmswitch/daemon.py` launches it.
- `server.create_app(cfg_path, state, *, client=None) -> Starlette`; `app.state.relay` is the `Relay` with attributes
  `cfg_path, cfg, config_problems: list[str], state, health, limiter, records, pairs, client, translation,
  messages_support` and method `reload_if_changed()`.
- `Dialect` (`llmswitch/dialect.py`) is everything that differs between the API formats; `Exchange(relay, dialect, tool,
  scope, receive, send)` treats all alike. Objects: `dialect.OPENAI`, `anthropic.dialect.ANTHROPIC` (server knows
  /messages) and `anthropic.dialect.CONVERTING` (server only knows /chat/completions). The tool side of the last two is
  the same: events, errors and pings are always in the format of the tool.
- Tool name = first path segment, one of `config.TOOLS`. OpenAI tools: `/<tool>/v1/chat/completions`, `/<tool>/v1/models`.
  Claude: `/claude/v1/messages`, `/claude/v1/messages/count_tokens`, `/claude/v1/models`, `HEAD /claude/api/hello`.
- `GET /health` -> `{"app": "llmswitch", "version": str, "pid": int, "config_path": str}`.
- Test correlation: a request may carry a canary `LLMSWITCH-TEST-<hex>` in its text. `Record.canary` stores only that
  token (never other text). `llm test` matches on it.
- `Record.input` values: `translated cached no-korean model-off compaction not-applicable failed hangul-left`.
  `Record.history_uncached: int`, `Record.skipped: int` as in the plan section on checking the translation.
- `relay.pairs.recent(50) -> list[{"ts","tool","model","source","english"}]`, memory only.

- A question for the role `compact` is never translated and gets no request to answer in Korean (`compaction`).
- A 400 or 413 that says the question is too long (`Reply.too_long`) goes on to the next candidate with a longer `context`,
  without a mark against the model. When none answers, the tool gets the refusal of the role's own model, whatever the
  others said; the refusal of a model that stood in counts less than a failure.
- A model has `first_output_timeout_s` to begin a stream while another candidate with a usable key is left. The last one,
  and a model called by its own name, have all that is left of `total_wait_s`.
- When a role gets another model (`llm use`, `llm set`, the page, or an edit of config.toml that the relay has read),
  a request for the role that has no answer yet is asked anew there, first of all candidates even when that model failed
  lately. It then has at least `first_output_timeout_s` from the move on, the queue included. `await
  relay.role_moves(role, model)` returns at such a change. A started answer stays, and so does a request that was sent
  without `stream`, because nobody can see whether its answer has begun; only when that fails is the new model asked. A
  model called by its own name never moves, and a stand-in that gets the role goes on. The model that was left gets no
  mark for a failure.
- A request may bring the header `x-llmswitch-wait-s`: seconds, more than 0 and at most 3600; anything else gives a 400.
  They count from its arrival, the queue included, and replace `total_wait_s` for a stream (until it begins) or the 600 s
  for an answer that is not streamed. Only a longer wait counts: a tool that wants less hangs up by itself. All other
  limits stay: a stream passes to the next candidate after `first_output_timeout_s` (an answer that is not streamed never
  does), a translation of the question gets no more time than without the header, a correction of the answer comes on top,
  and a started stream that stays silent for 600 s is given up. The request holds its slot all the time, also when the
  connection died unnoticed. The model server does not get the header.

## Anthropic (Tasks 5-6)
`view.py` and `convert.py`: pure functions on dicts, no I/O, inputs never mutated. Names and signatures as in the plan,
plus `strip_thinking(body)`, `error_to_anthropic(status, text)` and `error_status(data) -> int | None`.
- Translate on the Messages API body (to_view/apply_view) before converting. Pass `[DONE]` to `StreamConverter.feed()`.
- `response_to_anthropic` returns an error body (`"type": "error"`) when the server sent no whole answer.
  `StreamConverter.finish()` returns nothing when the stream was cut off; the exchange then sends the error event.
- `support.MessagesSupport` is `relay.messages_support`: `expected(provider) -> bool` (go to /messages?) and
  `await probe(spec, key, limit_s) -> Probe(works, response, failure)` after a 404 or 405 from there. With
  `anthropic = "auto"` the tool's request is the test of /messages, and the probe asks /chat/completions. Works: ask
  again, converted. 429, 5xx, timeout (the time the model has to begin) or no connection: the tool gets that failure. Any
  other refusal: the tool gets the 404 or 405 of /messages. Only "/messages gives 404 or 405 while /chat/completions works
  for the same model" is remembered, per provider, until the settings of the provider change or the relay stops.
- `count.py` serves /messages/count_tokens: the server's count, else an estimate (UTF-8 bytes / 3). It is not recorded.
- `Record.requested` is the name as Claude Code sent it; a suffix such as `[1m]` is ignored when the model is chosen.

## Checks of a translation
- `translate/facts.py`: `missing(source, english) -> list[str]` gives the numbers, code names and operators of the masked
  question that the masked translation lost. The translator asks once more and names them, then fails with `facts`,
  which is `Record.input == "failed"` like every other refused translation.
- Raise `translate.common.PROMPT_VERSION` when a prompt or a check changes: kept translations were not checked by it.

## Control API (Task 7)
`control.routes(relay) -> list[BaseRoute]` is mounted by `create_app`; `cli.main(argv=None) -> int`. The CLI talks to a
running relay through this API and edits `state.json` directly (through `State`) only when the relay is not running.

`GET /api/status`:
```json
{"version": "0.1.0", "pid": 1, "started_ts": 0.0, "config_path": "", "config_problems": [],
 "roles": {"lead": "nemotron"}, "short_roles": {"lead": "Korean text"}, "preset": "nemotron", "preset_modified": false,
 "presets": {"nemotron": {"lead": "nemotron"}},
 "models": [{"name": "nemotron", "model_id": "", "provider": "deepinfra", "roles": ["lead"], "thinking": "high", "context": 262144,
             "translate": true, "can_translate": true, "parallel": 24, "running": 0, "waiting": 0, "cooling": false,
             "median_first_ms": null, "slow": false, "tokens_per_s": null}],
 "roles_last_hour": {"lead": 0}, "suggested_preset": null,
 "warnings": ["Korean text"],
 "routes": [{"tool": "omo", "item": "agents.build.model", "ok": true}],
 "seen": [{"tool": "omo", "role": "build", "last_ts": null}],
 "recent": [{"ts": 0.0, "id": "", "tool": "", "requested": "", "role": null, "model": "", "upstream_model": "",
             "fallback_from": null, "status": 200, "error": "", "wait_ms": 0, "first_ms": 0, "total_ms": 0,
             "out_tokens": 0, "limit": 0, "output": 0, "cut": false, "input": "translated", "answer": "", "hangul_left": false, "skipped": 0, "history_uncached": 0, "canary": "", "tools": false}]}
```
`waiting` of the translator model includes the translations that wait for one of its 4 slots, and `wait_ms` the time a
question spent there, except when the tool hung up during that wait. `recent` is newest first (at most 100). `error` is plain Korean without secrets or message text. `answer` values:
`"" korean corrected failed not-checked`. `warnings` covers config problems, translation failures, Korean left over,
a changed config that needs `llm install`, roles whose model takes less than the tools were told (also in `short_roles`,
by role), answers cut at their longest length in the last hour (requests with tools only, and only while `output` is
what it was then), routes that bypass the relay, and tool settings that could not be checked; not slowness (the page
shows that itself). `limit` is the longest answer the request allowed as it went to the model, 0 when it named none, and
`output` what config.toml allowed that model then. `cut`: the server said so, or the answer used up `limit`. `seen` and `median_first_ms`: last use since the start, and the last hour only. `tokens_per_s`: the median of the
newest streams of the last hour, from the first output on; `null` when none was long enough (50 tokens, 1 s) or the tools
did not ask for the token count.
`GET /api/translations` -> `{"pairs": [...]}`. POST bodies: `/api/roles {"role","model"}`, `/api/preset {"name"}`,
`/api/limit {"model","parallel"}`, `/api/translation {"model","on"}`, `/api/measure {}`. Success returns the new status
JSON; a mistake returns 400 `{"error": "Korean text"}`. Writes need header `X-LLMSwitch: 1`.

## Tool settings (Tasks 8-9)
What the installed tool versions really accept is in `docs/verified/*.md`, measured by running them. Where the plan's
Task 8/9 table and `docs/verified` disagree, `docs/verified` wins. Decisions that follow from it:
- Hermes: no `api_key` (it would land in Hermes' `.env`); `unset` of a missing key exits 1 and is fine.
- opencode: no valid config means prompts go to its hosted provider, so the two `provider.use` policies go into both
  files and files are written atomically; command bans go in `policies`. Restart the service only if it is running.
- omo: `model_profile`/`model_profiles` and the native reviewer agents are pinned, `_migrations` is kept.
- omp: provider `type:` plus `reasoning: false`, reviewer override and `compactionModel` set. It is only used with
  `compaction.methodOrder: [soft]`.
- omo: `compaction.model`, and per model a `reserveTokens` that starts the shortening at 62 % of what `compact` takes.
- claude-local: also `ANTHROPIC_MODEL=lead`. `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` stays unset, so haiku keeps `quick`.

```python
@dataclass(frozen=True)
class Change:            # llmswitch/install/apply.py
    tool: str            # one of config.TOOLS or "llm"
    path: Path
    kind: str            # "file" (content = full new bytes) | "hermes" (settings via `hermes config set`)
    keys: list[str]      # dotted key names shown by --dry-run, never values
    content: bytes | None = None
    settings: list[HermesSetting] = field(default_factory=list)
    unset: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)   # Korean, shown before applying
```
Each `llmswitch/tools/<tool>.py` has `build(cfg: Config, home: Path) -> list[Change]` and
`routes(cfg: Config, home: Path) -> list[tuple[str, bool]]` (every model/address reference found in the installed
files, and whether it goes through the relay). `Change` is defined in `llmswitch/install/apply.py`. `tools/__init__.py` has `relay_url(tool) -> str`.
