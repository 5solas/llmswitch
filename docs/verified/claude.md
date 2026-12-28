# Claude Code 2.1.348 as a client of the relay: verified behaviour

Checked 2026-12-17 on Windows 11 by running Claude Code against a fake server on loopback with a temporary
`CLAUDE_CONFIG_DIR` and home, a dummy token and a blocked proxy. The real login and `~/.claude` were not used.
Environment: `samples/claude-local.env`.

## Must know

1. **Set `ANTHROPIC_MODEL=lead`** (not in the plan). Without it, and without `--model`, Claude Code uses `lead[1m]`
   internally: it assumes 1,000,000 tokens, ignores `CLAUDE_CODE_MAX_CONTEXT_TOKENS` and adds the beta
   `context-1m-2025-08-07`. The request still says `lead`. `--model` wins over `ANTHROPIC_MODEL`.
2. **The last message is usually not the user's.** Claude Code puts a message with role `system` inside `messages`,
   after the prompt. The translator must look for the last message with role `user`, and the converter must accept
   `system` in the middle of `messages`.
3. The built-in `Explore` subagent does not follow `CLAUDE_CODE_SUBAGENT_MODEL`; it uses the main model.

## Model names

| Input | `model` sent |
|---|---|
| `--model lead`, `build`, `quick`, `review` | the same word |
| `--model opus`, `sonnet`, `haiku`, `fable` | `lead`, `build`, `quick`, `lead` |
| subagent `general-purpose` | `build` |
| subagent with `model: haiku` in the call | `quick` |
| subagent `Explore` | the main model |

`CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1` sends every subagent to `build`, also `Explore` and those that ask for `haiku`.
It is not in the sample; it is a choice for the owner. No background request to `quick` was seen in `-p` runs.

## Request shape

`POST /claude/v1/messages?beta=true`. No calls to `/v1/models` or `count_tokens` were seen.

| Part | Content |
|---|---|
| Headers | `Authorization: Bearer local`, no `x-api-key`; `anthropic-beta: claude-code-20250219,interleaved-thinking-2025-05-14,effort-2025-11-24` |
| `max_tokens` | 32000 (`CLAUDE_CODE_MAX_OUTPUT_TOKENS=16384` gives 16384; the launcher sets it to `output`). Without it (2.1.358) a cut text is asked for again with 128000, but a cut `Write` again and again with 32000 |
| `thinking` | `{"type": "adaptive"}`, no budget |
| `output_config` | `{"effort": "high"}`; `--effort low` gives `low` |
| `system` | 3 text blocks; the first is `x-anthropic-billing-header: ...` |
| `messages[0]` | role `user`: `<system-reminder>` blocks first, the prompt is the last text block |
| `messages[1]` | role `system`: `# Environment`, agent types, skills, date |
| `tools` | 23 for the main session, 16 for `general-purpose`, 12 for `Explore`; `cache_control` is used |

With `MAX_THINKING_TOKENS=0` or `CLAUDE_CODE_DISABLE_THINKING=1` the `thinking` field disappears and `effort` stays.

When a request fails with 400, Claude Code tries again, and then once more with the `system` message moved into a
`<system-reminder>` of the user message. A server that rejects role `system` therefore still works.

## Effect of each variable

| Variable | Effect seen |
|---|---|
| `ANTHROPIC_BASE_URL` | all model requests go to the relay |
| `ANTHROPIC_AUTH_TOKEN=local` | sent as `Authorization: Bearer` |
| `ANTHROPIC_API_KEY=` (empty) | needed: a real key in the environment would be sent to the relay as `x-api-key` |
| `ANTHROPIC_MODEL=lead` | see above |
| `ANTHROPIC_DEFAULT_*_MODEL` | maps the four aliases |
| `CLAUDE_CODE_SUBAGENT_MODEL=build` | without it subagents use the main model |
| `CLAUDE_CODE_MAX_CONTEXT_TOKENS` | sets the window; without it 1,000,000 is assumed for unknown names |
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | sets only the compaction threshold |
| `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1` | without it: more betas and a `context_management` field |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` | without it: a connection to `api.anthropic.com`; with it none |
| `NO_PROXY` | without it relay traffic goes to the proxy and fails |

With both context variables at 232653 the usable window is 212,653. A conversation at 209,000 tokens was not compacted,
one at 212,000 was, before the next request. With `AUTO_COMPACT_WINDOW` alone the threshold was set but there was no hard
limit, so keep both.

With both at 980582 (Claude Code 2.1.355, checked 2026-12-23) a conversation at 900,000 tokens was not compacted
and one at 965,000 was. The model of the session writes the summary, in two requests; there is no setting for another one. Both
variables apply to every model, also to `quick`.

## Permissions with `-p --permission-mode acceptEdits`

| Action | Result |
|---|---|
| `python mk.py` with `--allowedTools "Bash(python mk.py)"` | runs, also as `cd . && python mk.py` |
| `python mk.py x`, or `python mk.py && python -V`, with the same rule | refused. `Bash(python mk.py *)` allows arguments |
| `python mk.py` with only `git status` allowed | refused, listed in `permission_denials`, **exit code still 0** |
| `touch` and **`rm <file>`** in the working folder, not in the list | **runs**: `acceptEdits` allows these by itself |
| inline `python -c '...'` containing parentheses and `*`, given as an exact rule | refused, cause not examined; put such a check in a script |
| Write a file inside the working folder | runs |
| Write a file outside it | refused |

## Running it without a screen

`claude-local -p "<task>" --model build --output-format json --permission-mode acceptEdits --allowedTools "Bash(<check command>)"`

| Topic | Result |
|---|---|
| Output | one JSON object: `is_error`, `result`, `api_error_status`, `modelUsage`, `permission_denials` |
| Success | exit 0, `is_error: false` |
| HTTP 400 | exit 1 at once, `is_error: true`. `subtype` says `success` even then, so do not use it |
| HTTP 503 | still retrying after 80 s; with `CLAUDE_CODE_MAX_RETRIES=1` exit 1 after 1 s |
| Cannot connect | with `CLAUDE_CODE_MAX_RETRIES=1` exit 1, "Connection refused" |
| stderr on success | `[claude-code:unrecognized_model] {...}` is harmless |

Multi-line tasks from Git Bash:

| Form | Result |
|---|---|
| `claude-local -p --model build < task.md` | exact, also through a `.cmd` wrapper. **Use this** |
| `claude-local -p "$(cat task.md)" ...` with a shell script that runs `claude.exe` | exact |
| the same through `claude-local.cmd` | **cut at the first line break, and the options after the task are lost**, so it ran as `lead` |

Git Bash picks the file `claude-local` without extension, so that file must run `claude.exe` itself and not the `.cmd`.

## Not verified

Interactive mode, and the default number of retries.
