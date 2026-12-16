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
  config values. `state.roles` always has all four `ROLES`. `state.reconcile(cfg)` drops removed models and adds new
  ones; the server calls it after each config reload. `state.save()` writes atomically. Setters validate (Korean
  `ConfigError`) and save. `state.modified(cfg) -> bool`: roles differ from the named preset.
- `router.NAMES(cfg) -> list[str]`: four roles, then model names. Roles and models may not share a name (config error).
- `resolve` order: the assigned model, then `cfg.fallback` without duplicates; cooling models go last, never removed.
  Model names give exactly one candidate.
- `limiter.LimitTimeout` is raised when `deadline` (a `time.monotonic()` value) passes while waiting.
  `snapshot() -> {model: {"running": int, "waiting": int, "limit": int}}`. `release()` is idempotent.

## Server (Tasks 3-6)
- `server.create_app(cfg_path, state, *, client=None) -> Starlette`; `app.state.relay` is the `Relay` with attributes
  `cfg_path, cfg, config_problems: list[str], state, health, limiter, records, pairs` and method
  `reload_if_changed()`.
- Tool name = first path segment, one of `config.TOOLS`. OpenAI tools: `/<tool>/v1/chat/completions`, `/<tool>/v1/models`.
  Claude: `/claude/v1/messages`, `/claude/v1/messages/count_tokens`, `/claude/v1/models`, `HEAD /claude/api/hello`.
- `GET /health` -> `{"app": "llmswitch", "version": str, "pid": int, "config_path": str}`.
- Test correlation: a request may carry a canary `LLMSWITCH-TEST-<hex>` in its text. `Record.canary` stores only that
  token (never other text). `llm test` matches on it.
- `Record.input` values: `translated cached no-korean model-off not-applicable failed hangul-left`.
  `Record.history_uncached: int`, `Record.skipped: int` as in the plan section on checking the translation.
- `relay.pairs.recent(50) -> list[{"ts","tool","model","source","english"}]`, memory only.

## Anthropic (Tasks 5-6)
Pure functions on dicts, no I/O, inputs never mutated. Module names and signatures as in the plan.

## Control API (Task 7)
`GET /api/status`:
```json
{"version": "0.1.0", "pid": 1, "started_ts": 0.0, "config_path": "", "config_problems": [],
 "roles": {"lead": "nemotron"}, "preset": "nemotron", "preset_modified": false,
 "presets": {"nemotron": {"lead": "nemotron"}},
 "models": [{"name": "nemotron", "model_id": "", "provider": "deepinfra", "thinking": "high", "context": 262144,
             "translate": true, "can_translate": true, "parallel": 24, "running": 0, "waiting": 0, "cooling": false,
             "median_first_ms": null, "slow": false}],
 "roles_last_hour": {"lead": 0}, "suggested_preset": null,
 "warnings": ["Korean text"],
 "routes": [{"tool": "omo", "item": "agents.build.model", "ok": true}],
 "seen": [{"tool": "omo", "role": "build", "last_ts": null}],
 "recent": [{"ts": 0.0, "id": "", "tool": "", "requested": "", "role": null, "model": "", "upstream_model": "",
             "fallback_from": null, "status": 200, "error": "", "wait_ms": 0, "first_ms": 0, "total_ms": 0,
             "out_tokens": 0, "input": "translated", "answer": "", "hangul_left": false}]}
```
`GET /api/translations` -> `{"pairs": [...]}`. POST bodies: `/api/roles {"role","model"}`, `/api/preset {"name"}`,
`/api/limit {"model","parallel"}`, `/api/translation {"model","on"}`, `/api/measure {}`. Success returns the new status
JSON; a mistake returns 400 `{"error": "Korean text"}`. Writes need header `X-LLMSwitch: 1`.

## Tool settings (Tasks 8-9)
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
files, and whether it goes through the relay). `tools/__init__.py` has `relay_url(tool) -> str`.
