# opencode 2.5.1: verified settings

Checked 2026-12-17 on Windows 11 by running `opencode` against a loopback fake server that recorded path, model and
body, in a throwaway home with a whitelisted environment (no provider keys) and a deny-all proxy for everything else.
Items marked **(source)** were read in the bundled program, not exercised. Working sample: `samples/opencode.jsonc`.
Its lengths belong to `output = 16384`; with the 65536 of `config.example.toml` they are 933,888 and 65,536.

## Where settings live

| What | Result |
|---|---|
| Config folder | `%USERPROFILE%\.config\opencode`. `OPENCODE_CONFIG_DIR` replaces it; `XDG_CONFIG_HOME/DATA/STATE/CACHE` are honoured. `HOME` is ignored on Windows |
| Check it | `opencode debug paths`, `opencode debug config` (files read), `opencode debug agents` (final agents) |
| Project files | `opencode.json(c)` and `.opencode/` in the working folder **and every parent folder** are added on top of the global files. `.claude` skills in parents are read too |

**`opencode.json` and `opencode.jsonc` are both read and merged key by key; `opencode.jsonc` wins** for the same key
(tested both ways round). A value present only in `opencode.json` survives, for example `agents.build.system` or a legacy
`agent.title.model`. So old keys must be removed from *both* files.

Leftovers that matter:
- A legacy V1 `provider.deepinfra` left in either file enables that provider with its whole built-in catalogue (about 70
  models appeared in `opencode models`), not only the model listed there.
- V1 keys (`provider`, `agent`, `permission`, `small_model`) are still accepted and converted to V2.
- Unknown keys are ignored silently: no message and exit 0. A typo is not reported.

## Keys that work (V2)

| Key | Value | Evidence |
|---|---|---|
| `model` | `"llmswitch/build"` | used when no agent model applies |
| `providers.<id>.package` | `"@ai-sdk/openai-compatible"` | requests go to `<baseURL>/chat/completions`, streaming |
| `providers.<id>.settings` | `{ "baseURL": ".../opencode/v1", "apiKey": "local" }` | sent `Authorization: Bearer local` |
| `providers.<id>.compatibility.maxTokensField` | `"max_tokens"` | without it the body has `max_completion_tokens` |
| `providers.<id>.models.<name>.limit` | `{ "context": N, "output": N }` | `output` is sent as the max tokens value |
| `...models.<name>.capabilities.reasoning` | `{ "supported": false }` | without it title requests carry `reasoning_effort: "low"` |
| `...models.<name>.capabilities` | `tools`, `input: ["text","image"]`, `output: ["text"]` | `run -f p.png` sent an `image_url` part |
| `agents.<name>` | `model`, `mode` (`primary`/`subagent`/`all`), `description`, `system`, `permissions`, `steps`, `disabled`, `hidden` | see below |
| `permissions` | `[{ "action", "resource", "effect": "allow"/"deny"/"ask" }]` | list, last match wins |
| `policies` | `[{ "action", "resource", "effect": "allow"/"deny" }]` | stronger than `permissions`, see below |

Requests never contained a thinking setting with the sample. Other body fields: `stream: true`,
`stream_options.include_usage: true`.

## Agents and roles

| Agent | Sample model | Seen on the wire |
|---|---|---|
| `build`, `general` | `build` | yes |
| `plan` | `lead` | yes |
| `explore` | `quick` | yes |
| `title` | `quick` | yes: one extra request per new session. If it fails, it is retried with the session's own model |
| `compaction` | `compact` | yes, see below |
| `summary` | `quick` | **never called.** The agent exists and accepts a model, but no caller was found in 2.5.1 **(source)**. Harmless to set |
| `reviewer` (added) | `review` | yes, through the `subagent` tool and through `run --agent reviewer` |

- All three hidden agents take a model the normal way: `agents.title.model`, `agents.compaction.model`,
  `agents.summary.model`.
- A new subagent needs only `model`, `mode: "subagent"` and `description`; the main agent then lists it in its
  `subagent` tool. Default permissions allow everything, so the sample denies `edit` and `subagent`. `shell` stays
  allowed, so this is not a read-only guarantee.
- Automatic compaction starts at `context - max(15%, 16000)` tokens **(source)**; `compaction.buffer` changes it. With
  2.6.6 and 980,582 the conversation was not shortened at 800,000 and was at 840,000 (checked 2026-12-23). Before that
  opencode already asks for a summary in advance at the end of a run, which it may not use.
- The conversation goes to the `compaction` model as it is, with an English instruction at the end. The answer must have the
  English heading `## Objective`, or the compaction counts as failed. When that model takes less than the conversation,
  opencode cuts old parts without a message. An unknown model name is replaced by the model of the session, also silently.

## Blocking commands

The tool is called `shell` (`bash` is accepted only in the V1 form). On this PC it runs **PowerShell**, not Git Bash.
`*` matches anything, a trailing ` *` also matches the command without arguments, and case is ignored. Compound commands
are split first, so `cd . && git push`, `git status | cat; git push`, `if ($true) { git push }` and `$(git push)` are
all caught. `--auto` does not override a deny.

| Rule | Blocks | Does not block |
|---|---|---|
| `git push *` | `git push`, `git push origin main`, `GIT PUSH` | `git -C . push`, `git  push` (two spaces), `git.exe push`, `& git push`, `bash -c "git push"` |
| `git reset --hard *` | `git reset --hard [ref]` | `git reset HEAD --hard` (add `git reset * --hard *`) |
| `rm -rf /*` | any `rm -rf /...` | `rm -fr /x`, `rm -r -f /x`, `Remove-Item -Recurse -Force C:\` |
| `sudo *` | `sudo ls` | |

**Do not add `git -C * push *`.** `*` also matches spaces, so the rule refused `git -C . commit --allow-empty -m 'fix push
bug'` and `git -C . stash push` as well, and the run still ended with exit 0. No pattern can separate these from
`git -C <dir> push`, so the sample leaves that command unblocked. `git reset * --hard *` has no such effect here, because
only the single parts of a compound command are compared: `git reset -q HEAD; git commit --allow-empty -m 'no --hard
here'` ran.

`rm -rf /` itself was not run. An exact rule without `*` was checked with a harmless command instead. These rules stop
accidents, not a determined command.

**`policies` is the better place.** A project `opencode.json` containing `{"action":"shell","resource":"*","effect":"allow"}`
cancelled the global `permissions` denies. The same rule written as a global policy stayed in force, even when the
project file also contained an allow-all policy:

```json
{ "action": "tool.use", "resource": "shell:git push *", "effect": "deny" }
```

The model sees `Blocked by configuration policy` (policy) or `Permission denied: shell` (permission) and continues; the
run still exits 0.

## Bypass risk: the built-in `opencode` provider

Without restrictions opencode 2.5.1 also offers free hosted models (`opencode/...-free`) that need no key.

- With no config, or with a config file that is **not valid JSON**, opencode tried to send the prompt to `opencode.ai:443`
  (stopped only by the test proxy). The broken file causes just one warning in the log.
- This pair limits opencode to the relay, also against a provider added by a project file:
  `provider.use * deny`, then `provider.use llmswitch allow`.
- The policy is lost together with a broken file. With the pair in `opencode.json` and a broken `opencode.jsonc` the
  run stopped with `No model is available` and exit 1. Writing the pair to **both** files is therefore safer.

It also fetches its model catalogue from `models.opencode.ai` at start. Blocking that, or letting it hang, caused no
delay or error.

## Background service

- `opencode run` uses the service when one is running, otherwise it starts a private server for that run and leaves
  nothing behind. It does not need the service. `debug agents`, `models` and `reload` start the service; so does the
  normal screen **(source)**.
- The service watches the config files: an edit was used by the next `run` without a restart. A restart is still the
  safe choice after install, because the service keeps the *environment* it was started with.
- Commands (all exit 0): `opencode service status` (prints the URL or `stopped`), `opencode service restart`,
  `opencode service stop`, `opencode reload`.
- **`service restart` and `reload` start a service even if none was running.** Restart only when `status` is not
  `stopped`.
- Two different home folders got the same port (28894), and the second service refused to start. A second home needs
  `opencode service set port N`.

## Non-interactive use

```sh
opencode run --agent build --format json --auto < task.txt
opencode run --agent build --format json --auto "$(cat task.txt)" < /dev/null
```

- Both forms kept a multi-line prompt with quotes, `$`, backticks, `%`, `\` and Korean unchanged (the second drops the
  final newline). Message plus stdin gives `message\nstdin`. A prompt starting with `-` needs `--` before it, or stdin.
- **stdin is always read to its end.** If the caller leaves the pipe open, the run waits for ever. Use a file or
  `< /dev/null`.
- Output: one JSON object per line. `type` is `step_start`, `text` (answer in `part.text`), `tool_use` (`part.tool`,
  `part.state.status`, `part.state.error`), `step_finish` (`part.tokens`), `retry` or `error` (`error.type`,
  `error.message`). There is no single final result line; the answer is the last `text`, or all of them in order when an answer was cut (`step_finish` with reason `length`).
- `run` waits for background subagents before it ends.

| Case | Exit |
|---|---|
| answer received, also when a tool call failed or was denied | 0 |
| HTTP 400, unknown model, unknown agent, no message, unknown flag, failed compaction | 1 |
| HTTP 503, refused connection, stream cut half way | 1, after about 10 retries and 85-90 seconds |

After a cut stream the partial text is printed as a normal `text` event before the `error`. Check the exit code first.

### Permission prompts that remain

| Action | without `--auto` | with `--auto` |
|---|---|---|
| edit, shell, read or write outside the project | allowed | allowed |
| read `.env`, `.env.*` | rejected, run continues, exit 0 | **allowed** |
| `question` tool | rejected | rejected |

Nothing waits for input.

## Proxy

With `HTTP_PROXY`/`HTTPS_PROXY` set and no `NO_PROXY`, requests to `127.0.0.1` still went direct.
