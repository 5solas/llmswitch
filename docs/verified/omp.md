# omp 19.7.0: verified settings

Checked 2026-12-17 on Windows 11 with the same method as `opencode.md`: fake loopback server, throwaway home, no
provider keys, deny-all proxy. **(source)** marks what was only read in the installed package.
Working samples: `samples/omp-models.yml` and `samples/omp-config.yml`.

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
- **Compaction uses the model of the session**, not a role. `compactionModel: llmswitch/quick` on each model moves it to
  `quick` (verified).

## Requests at start

Without precautions one `omp -p "hello"` sent the following, each group stopped by its own setting:

| Requests | Stopped by |
|---|---|
| 7 GETs to guess the server type: `/omp/v1/models`, `/omp/`, `/omp/.well-known/serviceinfo`, `/omp/live`, `/omp/v1/cluster/auth`, `/omp/v1/system/info`, `/omp/version` | `type:` on the provider |
| 7 chat requests "What is 17 times 23?" with different `reasoning_effort` | `reasoning: false` on every model |
| 7 outside catalogue fetches (`catalog.stencil.so`, dashscope, charm, commandcode, kilo, venice, zenmux) | `enabledModels: ["llmswitch/*"]` plus `disabledProviders: [charm-hyper]` |
| 1 npm registry lookup of a Codex version | `--offline`, or the environment variable `PI_AI_CODEX_CLIENT_VERSION` set to any version. `models.offline: true` does **not** stop it |

`reasoning: false` alone does not stop the GETs. `type` must be one of `dynamo koboldcpp litellm llama.cpp lm-studio
lmdeploy localai mistral.rs mlx-lm ollama openrouter sglang tabbyapi tensorrt-llm vllm xinference`. The sample uses
`litellm` because it means "gateway"; with it the body was the same as with `vllm`. It also adds an
`x-litellm-session-id` header **(source)**.

Blocking the outside requests, or letting them hang, caused no delay. With the sample, only the npm lookup remains.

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

Compound commands are checked part by part. `git -C . push`, `git reset HEAD --hard` and `rm -fr /x` need their own
patterns; the sample has the first two. There is also a built-in `bash.gitGuard` (default off), not tested.

## Proxy

omp **does** send `127.0.0.1` requests through `HTTP_PROXY`. `NO_PROXY=127.0.0.1,localhost` fixes it (verified).
