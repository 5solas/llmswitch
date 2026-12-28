# omo 5.1.63 (engine senpi 2026.11.5-1): verified settings

Checked 2026-12-17 on Windows 11 by running omo against a fake server on loopback, with a throwaway home, no provider
keys and a dead proxy for everything outside. **(source)** marks what was only read in the installed package.
Working samples: `samples/omo.jsonc`, `samples/agent/models.json`, `samples/agent/settings.json`.

## Must know before installing

1. `defaultModel` takes the bare id, `build`. With `llmswitch/quick` omo silently used the first model of the list.
2. `defaultProvider`/`defaultModel` are not enough. When a Claude, Kimi or GLM provider is usable, the built-in profile
   `daily-normal` replaces them, and the main session bypasses the relay. `model_profile` plus `model_profiles` in
   `omo.jsonc` stops this, and so does `--model` on the command line.
3. Keep `_migrations` in `omo.jsonc`. omo makes every change that is not listed there, rewrites the file and adds
   `omo.jsonc.bak.<time>`. 5.1.164 knows the four in the sample; with them it left the file alone (checked 2026-12-23).
4. Seven agents exist, not four. The three `omo-native-*` ones need a model too.
5. `task.global_concurrency` must be raised as well as `default_concurrency`.

## Where settings live

| File | Content |
|---|---|
| `~/.omo/agent/models.json` | providers and models |
| `~/.omo/agent/settings.json` | default provider and model, UI settings |
| `~/.omo/omo.jsonc` | agents, categories, concurrency, profile |

- Home is `HOME`, then `USERPROFILE`. `OMO_CODING_AGENT_DIR` (also `SENPI_...`, `PI_...`) moves only the agent folder.
- `omo.jsonc` wins over `omo.json` when both exist.
- **A `.omo/omo.jsonc` in the working folder or any parent overrides the user file.** A bypass check has to look there.
- An unknown key is ignored, `omo doctor` warns about it, and the rest of the file still applies.

## Provider keys (`models.json`)

`providers.<id>`: `name`, `baseUrl`, `api: "openai-completions"`, `apiKey`, `compat`, `models[]`, `disabled`.
`models[]`: `id`, `reasoning`, `input`, `contextWindow`, `maxTokens`, `cost`.

- `apiKey: "local"` is sent as `Bearer local`. `"$NAME"` reads an environment variable.
- With the sample the body has `messages`, `tools`, `stream`, `stream_options.include_usage`, `store: false` and
  `max_tokens: 16384`; instructions use role `system`.
- Without `compat` it sends `max_completion_tokens`. With `reasoning: true` it also sends role `developer` and
  `reasoning_effort`.
- `--thinking high` on a model with `reasoning: false` only prints a warning.
- `disabled: true` removes the provider, even with its key in the environment. `{"disabled": true}` alone is valid.
  `--model deepinfra/...` then fails with "not found", exit 1.

## Agents and categories (complete for 5.1.63)

| Kind | Names | Sample role |
|---|---|---|
| agent | `explore`, `librarian` | `quick` |
| agent | `plan-consultant` | `lead` |
| agent | `plan-reviewer`, `omo-native-code-reviewer`, `omo-native-gate-reviewer` | `review` |
| agent | `omo-native-qa-executor` | `build` |
| category | `architect`, `ultrabrain`, `deep` (5.1.164) or `deep-high` (5.1.63), `artistry` | `lead` |
| category | `deep-low` (5.1.63), `unspecified-low`, `unspecified-high`, `visual-engineering` | `build` |
| category | `quick`, `writing` | `quick` |
| category, ours | `git` (not built in, needs `description`) | `quick` |

All 18 of 5.1.63 were started and reached the role above. There `deep` is an old name for `deep-low`; 5.1.164 has only
`deep` and ignores the other two, so all three are written. `omo doctor` of 5.1.164 calls all its categories usable.

- An agent or category without a usable model fails with "no usable model"; it does not use the main model.
- Unpinned `omo-native-*` agents fall back to categories: code-reviewer to `unspecified-high`, qa-executor to `deep-low`
  then `unspecified-low`, gate-reviewer to `deep-high` then `unspecified-high`.
- Value: `{"models": ["llmswitch/<role>"]}`. Other agent keys: `model`, `models_distribution`, `reasoning`, `tools`,
  `max_turns`, `temperature`, `disable`, `permission`, `prompt_append` **(source)**.

## Long conversations (omo 5.1.164, checked 2026-12-23)

Settings in `agent/settings.json`, described in the package's `docs/settings.md`. The lengths in the samples belong to
`context = 1048576` with `output = 16384`; `config.example.toml` has 65536 now, which gives 933,888 and 65,536.

- `compaction.model: llmswitch/compact` writes the summaries; without it the model of the session does.
- omo sends at most 60 % of that model's length and drops what is older without a message. It keeps the newest 20,000
  tokens out of the summary, so a start at 60 % + 19,500 loses nothing. The start is `contextWindow - reserveTokens`, set for each model in `compaction.modelOverrides`. By default it is
  80 % (70 % up to 512,000 tokens).
- With 980,582 and `reserveTokens: 372622` (start 607,960) nothing happened at 550,000; at 600,000 and a question of 30,000
  the conversation was shortened. The summary is written in the background from about 32,000 tokens before the start.
- **omo refuses to start when too little is left before the start**: told 69,935 with 25,177 reserved it wanted 71,075.
  It wants room for the system prompt (2,600; 10,200 with an `AGENTS.md` of 30 KB), the tools (10,600), one answer (at
  most half of the length), a speculation lead (8,192 to 32,768) and a margin of 8,192. The installer therefore never sets
  a start below `maxTokens` + 64,000. Checked 2026-12-29 with that file and `context`/`output` of 100000/16666,
  131072/21845, 200000/33333, 262144/65536 and 1048576/65536: it starts. 84000/16384 is refused with the file, and
  150000/65536 without it.
- `compaction.summarizationMaxDurationMs`: one attempt gets 2 ms for each token (at least 120 s, at most 30 min)
  **(source)**. The sample sets the 30 minutes.
- From about half of the length omo sends old answers shortened. No setting for that was found.

## Old DeepInfra names

They can remain in `omo.jsonc` under `models` (aliases), `agents`, `categories`, `task.provider_concurrency`,
`task.model_concurrency` and `[opencode].background_task`, and in `.bak` files, which omo does not read. Replace those
sections whole. If one is left in a model chain while `deepinfra` is disabled, omo skips it silently and uses the next
entry, so it does not bypass the relay.

`[opencode]` is used only when omo runs inside opencode **(source)**. `[native]`, `[senpi]` and `[codex]` also exist.
`agent/state.json` remembers thinking levels by old model name; this has no effect on routing.

## Concurrency

Defaults: `default_concurrency` 5, `global_concurrency` max(8, cores x 2), depth 1 **(source)**. Measured with 30 children:

| Setting | Most at the same time |
|---|---|
| all three limits at 24 | 22 |
| `default_concurrency: 6` | 6 |

On a PC with few cores the global default would hold it at 8.

## Running it without a screen

`omo -p --model llmswitch/build "<task>"`

| Topic | Result |
|---|---|
| Output | final text; `--mode json` gives one JSON event per line, ending with `agent_end` |
| Success | exit 0 |
| HTTP 400 | exit 1 at once, message on stderr |
| HTTP 503 | 6 attempts in about 34 s, then exit 1 |
| Cannot connect | exit 1 after about 36 s |
| Wrong `llmswitch/...` id | warning, and the name is sent as is, so the relay must reject it |
| Permissions | edits files and runs commands without asking |
| stderr on success | `child reaper unavailable under Bun on win32` is harmless |

Multi-line tasks from Git Bash:

| Form | Result |
|---|---|
| `omo -p --model llmswitch/build < task.md` | exact. **Use this** |
| `omo -p ... "$(cat task.md)"` | exact, but a task starting with `@` is read as a file name and one starting with `-` as an option |
| `omo -p ... @task.md "do it"` | works; the content is wrapped in `<file>` |
| through `omo.cmd` | **cut at the first line break, without an error** |

`NO_PROXY` must contain `127.0.0.1` when a proxy is set; otherwise omo sends relay traffic to the proxy.

## This PC

Two installs are on PATH. `omo` starts 5.1.63 (node); 5.1.75 (bun) never runs. Nothing was changed.
