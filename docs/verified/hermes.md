# Hermes agent 0.19.0: verified settings

Checked 2026-12-17 on Windows 11 by running Hermes against a fake server on loopback, with `HERMES_HOME` in a throwaway
folder that held a copy of the real `config.yaml`. No provider keys, dead proxy for everything outside. **(source)**
marks what was only read in the installed code. Ordered calls: `samples/hermes-config-calls.txt` (39 calls, about 70 s;
all succeeded when replayed on the copy).

## Differences from the plan

1. **Do not set `api_key`.** `hermes config set model.api_key local` writes the value into Hermes' `.env` and puts
   `${HERMES_MODEL_API_KEY}` in the YAML, so `.env` would need backup and restore as well. Without a key Hermes sends
   `Bearer no-key-required` to loopback, even when other provider keys are in the environment.
2. **Changing `base_url` does not delete the key.** What can delete values is changing the *provider*, see below.
3. `model.context_length` covers only the main model. Subagents used 256,000 until
   `model_overrides.custom.<role>.context_window` was set. `model_overrides.*.context_length` is ignored.
4. The terminal tool now advertises `notify=true`. `notify_on_complete=true` is still accepted.
5. No gateway restart is needed for models, but open sessions keep their old model. Tell the user to start a new session.

## Which hermes

| Command | State |
|---|---|
| `%LOCALAPPDATA%\hermes\bin\hermes.exe`, first on PATH, Python 3.14 | works |
| `~/.local/bin/hermes.exe` (uv tool under `%APPDATA%\uv\tools\hermes-agent`), Python 3.13 | starts, but **every tool call fails**: `No module named 'snowballstemmer'` |

Use the first one on PATH. The tests ran its Python directly (`-m hermes_cli.main`), not the `.exe`, because the launcher
contains repair code that could write to the real installation.

## Keys

| Purpose | Keys |
|---|---|
| Main model | `model.provider: custom`, `model.base_url`, `model.default`, `model.context_length` |
| Subagents | `delegation.provider`, `.base_url`, `.model`, `.max_concurrent_children` (default 10) |
| Auxiliary task | `auxiliary.<task>.provider`, `.base_url`, `.model` |
| Context per role | `model_overrides.custom.<role>.context_window` |

Auxiliary tasks in this version: `vision compression approval review mcp title_generation memory_query_rewrite
tts_audio_tags voice_chat triage_specifier kanban_decomposer profile_describer goal_judge group_router curator monitor
background_review moa_reference moa_aggregator`.

- The sample sets `vision`=`build`, `review`=`review` and `compression approval mcp title_generation memory_query_rewrite
  group_router`=`quick`. Each was called and reached its role.
- The rest stay on `auto`, which follows the main model, so they go through the relay as `lead`. The two `moa_*` tasks
  were not tested.
- `web_extract` and `session_search` are no longer used and can be removed.

## What `config set` and `config unset` do

- Comments in the YAML are kept.
- Changing `model.provider` drops `base_url` and `api_mode` if they belong to another known provider **(source)**.
  Changing `auxiliary.<task>.provider` can drop that task's key settings when it has no address **(source)**. So set the
  provider first, then the address.
- `unset` on a missing key: exit 1, `Config key not set`. Treat it as success.
- `model.key_env` has to be removed, as planned.
- `config path` prints the real file and follows `HERMES_HOME`. `config get` output is UTF-8.

## Requests

| Request | Shape |
|---|---|
| Chat, main and subagents | `stream: true`, `stream_options`, `tools`, `reasoning_effort: "medium"`, no `max_tokens` |
| Auxiliary | **not streamed** |
| Image for the main model | described first by `auxiliary.vision`, then passed to `lead` as text |
| Probes | `GET /hermes/api/v1/models`, `GET /hermes/v1/models`, `GET /hermes/v1/models/<id>`, `POST /hermes/api/show` |

404 is fine for the probes. If `/hermes/v1/models` returns `context_length` for each model, Hermes uses and caches it
(`context_length_cache.yaml`), so `model_overrides` is the more predictable choice.

## Timeouts **(source)**

| What | Limit | Setting |
|---|---|---|
| Silent stream from a loopback server | 900 s | `agent.local_stream_stale_timeout` |
| Whole request | 1800 s | `providers.<id>.request_timeout_seconds` |
| Silent stream per provider | - | `providers.<id>.stale_timeout_seconds` |
| `memory_query_rewrite` | 8 s | `auxiliary.<task>.timeout` |
| `group_router` | 20 s | same |
| `approval`, `mcp`, `title_generation` | 30 s | same |

`model.streaming: false` turns streaming off. The short limits matter when `quick` points to a slow model.

## Gateway and skills

- A running gateway used the new main and subagent model for **new** sessions without a restart. A resumed session kept
  the old one.
- `hermes chat` starts a gateway in the background. It ends by itself after 600 s without use.
- Skills folder: `skills\` next to `config.yaml`. `skills\delegate-cli\SKILL.md` appeared in `hermes skills list` and in
  the system prompt. Built-in skills named `claude-code` and `codex` exist and cover similar ground.
- Terminal tool: 180 s by default, 600 s at most in the foreground. Use `background=true, notify=true` for workers.
- `delegate_task` takes `{"tasks": [{"goal": "...", "context": "..."}]}`.

## Running it without a screen

`hermes chat -Q -q "<task>"`, or `hermes chat -Q --query-file task.md` (`-` reads stdin)

| Topic | Result |
|---|---|
| Output | final text on stdout, `session_id: ...` on stderr; `--format stream-json` gives events |
| Success | exit 0 |
| HTTP 400 | exit 1 after about 4 s |
| HTTP 503, cannot connect | still retrying after 100 s when stopped; **final exit code not verified** |
| Multi-line text | exact with `"$(cat task.md)"` and with `--query-file`, including Korean and quotes |
| Dangerous command | blocked without asking the approval model |

`NO_PROXY` must contain `127.0.0.1` when a proxy is set; otherwise no request reaches the relay.

## Not verified

Automatic compression and title generation inside a live session (only their routing), and the exit code after 503.
