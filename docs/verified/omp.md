# omp 19.7.0: verified settings

Checked 2026-12-17 on Windows 11 with the same method as `opencode.md`: fake loopback server, throwaway home, no
provider keys, deny-all proxy. **(source)** marks what was only read in the installed package.
Working samples: `samples/omp-models.yml` and `samples/omp-config.yml`.
Its lengths belong to `output = 16384`; with the 65536 of `config.example.toml` they are 933,888 and 65,536.

## Where settings live

| File | Content |
|---|---|
| `%USERPROFILE%\.omp\agent\models.yml` | providers and models |
| `%USERPROFILE%\.omp\agent\config.yml` | settings, including `modelRoles` |

`omp config path` prints the folder. `PI_CODING_AGENT_DIR` replaces the whole agent folder, `PI_CONFIG_DIR` renames
`.omp`, `OMP_PROFILE=x` uses `.omp\profiles\x\agent`. `HOME` and `XDG_CONFIG_HOME` are ignored on Windows. A project can
add `.omp/config.yml`. omp did not change either file during normal runs.

On this PC neither file exists yet, only `~/.omp/natives`. Uninstalling means deleting the files, not restoring them.

Mistakes in the files:
- `models.yml` with bad YAML or a bad enum value: exit 1 with a clear message. Unknown keys are ignored silently.
- `config.yml` with bad YAML: exit 1 and the file is **renamed** to `config.yml.broken-<time>-...`, so the next run
  starts with defaults. Unknown keys are ignored silently.

## Provider keys

`baseUrl`, `apiKey: local` (sent as `Bearer local`), `api: openai-completions`, `type`, `compat`, `models[]` with `id`,
`name`, `reasoning`, `input`, `contextWindow`, `maxTokens`, `compactionModel`.

| `compat` key | Effect seen |
|---|---|
| `maxTokensField: max_tokens` | otherwise `max_completion_tokens` |
| `supportsStore: false` | removes `store: false` from the body |
| `supportsReasoningEffort: false` | belongs with `reasoning: false`; no `reasoning_effort` is sent |
| `supportsDeveloperRole: false` | instructions go out as `system` |

With the sample a request body has only `model`, `messages`, `tools`, `stream`, `stream_options.include_usage` and
`max_tokens`.

## Roles in 19.7.0

Keys of `modelRoles`. Chat: `default smol slow vision plan commit tiny memory task advisor widget`. Other kinds: `image
web speech dictation judge` (leave unset). A role can be used as `--model @slow`.

| Role | Sample | Seen on the wire |
|---|---|---|
| `default` | `build` | yes, also without `--model` |
| `task` | `build` | yes, subagents |
| `vision` | `build` | yes, when a text-only model reads `image.png?q=...` |
| `slow`, `plan` | `lead` | yes, with `--model @slow`, `@plan` |
| `smol` | `quick` | yes, subagent `scout` |
| `tiny` | `quick` | yes: short label request for each subagent **(role: source)** |
| `commit`, `memory`, `widget` | `quick` | accepted; not triggered in these runs |
| `advisor` | `review` | yes, with `--advisor`. Off by default (`advisor.enabled: false`) |

Two things the roles alone do not cover:
- The bundled **`reviewer` subagent uses `slow`**, so it goes to `lead`. `task.agentModelOverrides: { reviewer:
  llmswitch/review }` sends it to `review` (verified).
- **Compaction uses the model of the session**, not a role; see "Long conversations".

## Long conversations (omp 19.8.9, checked 2026-12-23)

- `compactionModel` on a model is **ignored** unless `compaction.methodOrder` is `[soft]`. The default order begins with
  `snapcompact`, which draws the old conversation as pictures and sends them to the model of the session. 19.7.0 used
  `compactionModel` without this setting.
- `soft` puts the whole old conversation as text into one user message and sends `max_tokens: 8192`.
- Without `compaction.thresholdPercent` omp starts at 690,000 tokens at most, however long the model is. With 80 and a
  length of 980,582 it did not start at 750,000 and did at 790,000. Near the start it already asks for a summary in
  advance, which it may not use.
- After 5 idle minutes and more than 200,000 tokens omp shortens old tool results; `compaction.idleEnabled: false` stops it
  **(source)**.
- `models.yml` is read when omp starts, so a new length needs a new omp.

## Requests at start

Without precautions one `omp -p "hello"` sent the following, each group stopped by its own setting:

| Requests | Stopped by |
|---|---|
| 7 GETs to guess the server type: `/omp/v1/models`, `/omp/`, `/omp/.well-known/serviceinfo`, `/omp/live`, `/omp/v1/cluster/auth`, `/omp/v1/system/info`, `/omp/version` | `type:` on the provider |
| 7 chat requests "What is 17 times 23?" with different `reasoning_effort` | `reasoning: false` on every model |
| 7 outside catalogue fetches: `catalog.stencil.so`, `coding-intl.dashscope.aliyuncs.com`, `hyper.charm.land`, `api.commandcode.ai`, `api.kilo.ai`, `api.venice.ai`, `zenmux.ai` | the full `disabledProviders` list of the sample, see below |
| 1 npm registry lookup of a Codex version (`registry.npmjs.org`), seen whenever `--model` is given | only the environment variable `PI_AI_CODEX_CLIENT_VERSION` set to any version |

`reasoning: false` alone does not stop the GETs. `type` must be one of `dynamo koboldcpp litellm llama.cpp lm-studio
lmdeploy localai mistral.rs mlx-lm ollama openrouter sglang tabbyapi tensorrt-llm vllm xinference`. The sample uses
`litellm` because it means "gateway"; with it the body was the same as with `vllm`. It also adds an
`x-litellm-session-id` header **(source)**.

Blocking the outside requests, or letting them hang, caused no delay.

### Outside catalogue fetches

omp refreshes the model lists of its built-in providers in the background, even when only `llmswitch` is used.

- Six of the hosts belong to one provider each: `alibaba-coding-plan`, `charm-hyper`, `commandcode`, `kilo`, `venice`,
  `zenmux`. Disabling a provider stops its own host.
- `catalog.stencil.so` is shared by about 40 catalogue providers. There is no separate switch for it. It stops only when
  **all** of them are in `disabledProviders`; with just `mistral` left out it came back. The sample has the complete
  list, taken from `MODELS_DEV_CATALOG_PROVIDER_IDS` and the providers marked as usable without a key in the installed
  package, plus the local servers `ollama`, `llama.cpp` and `lm-studio`.
- A built-in provider whose key is in the environment is looked up as well **(source)**. The sample therefore also
  disables `deepinfra` (`DEEPINFRA_API_KEY`). Other provider keys on a PC need their provider added.
- The list belongs to 19.7.0. A newer omp can bring new providers, so measure again after an update.
- **Does not stop any fetch:** `enabledModels`, `models.offline: true`, `--offline`. `--offline` only sets
  `models.offline` **(source)**; with it the npm lookup was still sent, in a fresh home and in a used one.

Measured through a recording deny-all proxy with the Task 9 command, two short runs after each other in every fresh home:

| Settings | Fresh home, first run | Second run |
|---|---|---|
| only `enabledModels` and `disabledProviders: [charm-hyper]` | the other 6 hosts + npm | the same 6 hosts + npm |
| the sample (3 homes) | npm | npm |
| the sample and `PI_AI_CODEX_CLIENT_VERSION=0.0.0` (1 home) | nothing | not run |

**Measure only in a home without `~/.omp/agent/models.db`.** omp caches the lists there and skips a fetch while a row is
fresh. A short run ends before all rows are written (13 of 35 in one case), so the next run fetches again. A run of 15
seconds fills all 35 rows, and the next short run looks clean with any settings. That lasts only a while: after failed
fetches they were back within 6 minutes, after successful ones the limit is 2 hours **(source)**. With the sample the
cache stays empty because nothing is fetched.

So with the sample **the npm lookup remains**, unless the caller also sets `PI_AI_CODEX_CLIENT_VERSION`.

## Non-interactive use

```sh
omp -p --mode json --auto-approve --model llmswitch/build < task.txt
omp -p --mode json --auto-approve --model llmswitch/build -- "$(cat task.txt)" < /dev/null
```

- Both kept the same multi-line test prompt unchanged (the second drops the final newline). stdin plus a message gives
  stdin first, then the message. `@task.txt` also works but wraps the text in `<file>`.
- **Prefer stdin, or put `--` before the prompt.** A prompt that is exactly a command name is run as that command:
  `omp -p ... q` ran `omp search`. A prompt starting with `-` fails with exit 2.
- stdin is read to its end here too. An open pipe blocks the run.
- omp puts an English `<system-reminder>` (date and folder) **in front of the user's text in the same message**. The
  relay's translation has to cope with that.
- Output: one JSON object per line. Useful types: `message_end` with `message.role == "assistant"` (`stopReason` is
  `stop`, `toolUse` or `error`; `errorMessage`), `tool_execution_end` (`toolName`, `isError`), `auto_retry_start`, and
  the last line `agent_end` with all messages. Without `--mode json` only the answer is printed.
- Subagents and background jobs are awaited before the run ends.

| Case | Exit |
|---|---|
| answer received, also when a tool call failed or was blocked | 0 |
| no prompt at all | 0, no request, no output |
| HTTP 400, unknown model, broken settings file, stream cut half way (after 4 tries) | 1 |
| HTTP 503 | still retrying when stopped after 90 seconds (30 requests; up to 10 rounds, `retry.maxRetries`) |
| unknown flag | 2 |

On HTTP 400 omp saves the full request, including the conversation, under `~/.omp/logs/http-400-requests`.

### Permission prompts that remain

None. The default `tools.approvalMode` is `yolo`, so edits and commands outside the project run even without
`--auto-approve`. With `--approval-mode always-ask` a call is refused, not waited for, and `--auto-approve` overrides
that again.

### Blocking commands

omp runs its own Bash, not PowerShell. `bash.patterns` is honoured even with `--auto-approve`, and a project
`.omp/config.yml` with an allow-all pattern did not cancel it:

```yaml
bash:
  patterns:
    - { match: "git push*", approval: deny }
```

`*` is the only wildcard and matches any text, including spaces. A pattern is tried on each part of a compound command
**and on the whole line**. So keep `*` at the end; one in the middle also blocks harmless commands:

| Pattern | Also blocked |
|---|---|
| `git -C * push*` | `git -C . commit --allow-empty -m 'fix push bug'`, `git -C . stash push` |
| `git reset * --hard*` | `git reset -q HEAD && echo --hard`, `git reset -q HEAD; git commit --allow-empty -m 'no --hard here'` |

The sample uses neither. It blocks `git push*`, `git reset --hard*`, `git reset HEAD --hard*`, `rm -rf /*` (every absolute
path) and `sudo *`; all harmless commands above ran with it. **Not blocked:** `git -C <dir> push`,
`git reset <other ref> --hard`, `rm -fr /x`. No pattern can catch `git -C <dir> push` without also refusing normal
`git -C <dir> commit` in a worktree. A refused command does not change the exit code (0), so a blocked commit is easy to
miss. There is also a built-in `bash.gitGuard` (default off), not tested.

## Proxy

omp **does** send `127.0.0.1` requests through `HTTP_PROXY`. `NO_PROXY=127.0.0.1,localhost` fixes it (verified).
