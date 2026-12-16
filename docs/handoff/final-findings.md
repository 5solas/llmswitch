# Final fix wave: the complete list

## A. The final review (findings 1-13; see the decisions in C)

# Final whole-project review of llmswitch (branch build-v1)

**Verdict: ready after the listed fixes.** Findings 1–4 should be fixed before company use; the rest can follow. No Critical findings.

I ran a throwaway relay on port 18791 against four fake vLLM-like, OpenAI-only servers in a temp home. I did not run the real tools or call DeepInfra. Everything is stopped and deleted; the real relay on 8791 still listens and the repository is unchanged by me. Commit 878e54f (`network.py`) landed during the review and is not covered.

## Important

**1. On a slow day a streamed request can never succeed, and the relay multiplies load.**
- Where: `llmswitch/exchange.py:378`, `:517-519`, `:191`; `docs/company-setup.md:73`.
- Confirmed by running: fake server with 3 s to first output, limit set to 2 s.
  - One `lead` request made three upstream calls (nemotron, inkling, gemma), all aborted, then 503 with `Retry-After: 10`.
  - A directly named model also got 503.
  - The same request without streaming succeeded in 3 s.
- Failure: with the 75 s default, any answer whose first token takes longer is thrown away, also for the last candidate. The tools then retry: `docs/verified/omp.md:136` records 30 requests in 90 s, `docs/verified/claude.md:91` still retrying after 80 s. One prompt becomes dozens of aborted prefills on an already slow server.
- Fix: let the last candidate and a directly named model wait until `total_wait_s`. Name `first_output_timeout_s` in the 503 text and in "오늘따라 느릴 때".

**2. A translation can drop numbers, names or code and is still recorded as `translated`.**
- Where: `llmswitch/translate/translator.py:310` (`_validate`), `llmswitch/translate/mask.py:285`, `README.md:59`.
- Confirmed by running: the fake translator returned "Modify only this file and do not touch the other files." for "타임아웃을 30초에서 45초로 바꾸고 retry_count는 건드리지 마."
  - The relay sent it to nemotron with `input: translated`, `hangul_left: false` and no warning.
- Failure: the runtime check covers only language, length, polarity and placeholders. `mask()` leaves `30`, `45`, `retry_count`, `x*2`, `max_tokens=4096` and unfenced code lines with a Korean comment unprotected.
- The README sentence "코드와 파일 경로는 바꾸지 않습니다" holds only for fenced or backticked code, quotes, paths and file names.
- Fix: in `_validate`, require every digit run and identifier-like ASCII token of the source to appear in the result, else send the original. Narrow the README sentence.

**3. `llm check` and `llm test` can never come out clean on a PC that lacks one of the five tools.**
- Where: `llmswitch/check.py:421-433`, `:483-488`; `llmswitch/livetest.py:296-300`; `docs/company-setup.md:55`.
- Confirmed by running an install without Hermes: item 11 stays `[실패] hermes` with the fix `llm install`, which cannot fix it. Item 14 stays "확인 못 함" and the exit code stays 1.
- Confirmed by reading: `llm test` reports a missing command as 실패, while the guide says to stop at "실패 0" and ignore that message.
- Fix: report a tool whose command is absent as "설치 안 됨 (건너뜀)", not as a failure, in both commands.

**4. Keys are copied into `~/.llmswitch/backups`, against the README.**
- Where: `llmswitch/install/apply.py:167-171`, `llmswitch/tools/omo.py:98`, `README.md:104`.
- Confirmed by running: literal keys that install removes from omo's `models.json` survive in the backup.
- Failure: "키는 어느 파일에도 적지 않습니다" is false for the backups. The folder is the one a user would zip to ask for help.
- Fix: back up `.env` only if Hermes really changed it, state the fact in the README, and remove per-install backups after a successful restore.

## Minor

**5. The first fix offered for check item 9 does not work when the cause is the thinking switch.**
- Where: `llmswitch/check.py:397-407`, `llmswitch/translate/common.py:65`.
- Confirmed by running on two servers: the translator always sends "thinking off". A vLLM that refuses `reasoning_effort: "none"` answers 400, and the advice `translator = "inkling"` gets the same 400.
- It heals on a typical vLLM once item 7 is fixed. On a server that refuses both switches it never does, even with `thinking = "default"`.
- Fix: honour `default` in the translator, or retry once without the switch; point item 9 to item 7.

**6. Check item 7 says "thinking을 꺼도 모델이 생각을 계속합니다" when the server refused both off-requests with 400.**
- Where: `llmswitch/check.py:367-378`, `llmswitch/probe.py:258-269`.
- Confirmed by running. Fix: tell "refused" apart from "still thinks".

**7. The translator queue is invisible and is shared with answer translation.**
- Where: `llmswitch/translation.py:52`, `:97`; `llmswitch/exchange.py:238-245`.
- Confirmed by running: 30 Korean questions at once, translator at 3 s, took 24–45 s each. The record showed `wait_ms` 0 and the page showed 0 waiting.
- Fix: count the translation wait in the record.

**8. After a failed fallback the 503 names only the last model.**
- Where: `llmswitch/exchange.py:254-259`.
- Confirmed by running: "gemma 모델이 2초 안에…" for a `lead` request assigned to nemotron. Fix: name the assigned model and say the others were tried.

**9. Fix texts say `llm start` and `llm install` before the `llm` command exists.**
- Where: `llmswitch/check.py:415`, `:422`; guide step 4.
- Confirmed by reading: until step 5 only `uv run llm …` works. Fix: print the working form when the launcher is not installed.

**10. `llm restore` leaves the autostart file in the Startup folder.**
- Where: `llmswitch/cli.py:374-388`.
- Confirmed by reading. Fix: remove it in restore, or say so.

**11. The translation cache keeps question text for ever.**
- Where: `llmswitch/translate/cache.py`.
- Confirmed by reading: only `llm cache clear` deletes; logs are pruned at 30 days. Fix: prune the same way.

**12. "최근 1시간" translation warnings are counted over the newest 500 records only.**
- Where: `llmswitch/control.py:94`, `:242-262`.
- Confirmed by reading: with 24 agents the warnings vanish within minutes. Fix: count them in `Records`, as `by_role` does.

## Worth simplifying

**13. Dead leftovers from llmmanager.**
- `llmswitch/translate/log.py` (299 lines, imported only by a test).
- `RequestRecord`, `PassthroughAborted`, `NOTICE_TEXT` in `translate/common.py`.
- The rewrite and notice branches in `translate/answer.py`.
- `is_available` and `run_config_check` in `install/hermesset.py`.

**14. Four places build a model request, so check and relay can disagree.**
- `dialect.py:134-148`, `probe.py:209-213`, `translate/common.py:65`, `anthropic/support.py:14`.
- Two places decide what "first output" is: `dialect.py` and `probe.py:236-240`.
- The next model quirk needs all of them changed. Let the probe and the translator go through `OPENAI.request`.

**15. The same small logic is copied.**
- "Is this the relay address": `install/drift.py:128`, `bypass.py:93`, `tools/hermes.py`, `tools/claude.py`.
- `_EVENT_ENDS`: `exchange.py:44` and `feed.py`.
- The two address-variable lists in `bypass.py` and `drift.py`.
- The port: fixed in `config.py` but half-threaded as a parameter through `remote.py` and `daemon.py`.

**16. `tools/miniyaml.py` (447 lines) is a hand-written YAML reader and writer.**
- It is the likeliest place to break on an omp or Hermes update. Pin a fixture per tool version.

## Declined to judge

- Whether Gemma's real translations are faithful: no DeepInfra calls were allowed.
- Whether the company vLLM accepts `reasoning_content` on earlier assistant messages in convert mode; `llm test` with `claude-local` there will show it.
- Answer translation rewriting a tool's plain-text edit format.
- The relay having no local key: any local process can use the company key through 127.0.0.1:8791 and read `/api/translations`.
- The values 75 s and 240 s themselves, and the Rulings; nothing I saw contradicts them.
- `setx SSL_CERT_FILE` affecting other programs on the PC.

## Assumptions checked that hold

- **Review Focus 1:** with `HTTP_PROXY` set, check gives a merged `setx NO_PROXY` command (ran).
- **Review Focus 2:** a mid-stream cut ends in an error, with no second model (unit tests ran).
- **Review Focus 3:** 60 requests against a limit of 24, 20 cancelled while running or waiting: slots returned to 0 and waiters were admitted (ran).
- **Review Focus 4:** a broken `config.toml` keeps the previous settings and shows the line number (ran).
- **Review Focus 5:** two installs with a config change and user edits before and after, then restore, gave byte-identical files; the edits were kept and named (ran, with stub commands).
- **Company guide:** followed literally, check told the truth and its fixes converged for:
  - missing key and wrong key (401);
  - a keyless server;
  - context above `max_model_len`;
  - a strict `reasoning_effort`;
  - different model names;
  - `/v1/messages` absent (auto-convert).
- **Relay against the fake vLLM:** `developer` became `system`, `max_tokens` was capped, and `reasoning` counted as first output.
- **Translation toggle:** switching it off and on mid-conversation breaks nothing; the history question asked while off stays Korean and is counted.
- **Secrets and text:** no key or question text in records. The page builds DOM without `innerHTML`. Writes need the header and a loopback Host.
## B. Deferred minors of the last wave: fix all of them

- (t56) llmswitch/anthropic/convert.py:143 (also 102, 105, 70, 162), reached from llmswitch/anthropic/dialect.py:141: In converting mode a malformed request, such as a tool_result without tool_use_id, raises KeyError inside request_to_openai. The tool gets a 500 "internal relay error, look at relay.log" (reproduced). A native server would answer 400. A 500 invites the client to retry a request that can never succeed, and the message points the user to the wrong place. The report lists this as an open concern.
  Fix: Catch KeyError, TypeError and AttributeError around request_to_openai, and answer 400 invalid_request_error with a Korean line saying that the request is not a valid Messages API request.
- (t56) llmswitch/anthropic/count.py:25-32, route in llmswitch/server.py:57: /claude/v1/messages/count_tokens skips two checks that the other model address has. It accepts any content type, although the Global Constraints say that model addresses accept only application/json. It also reads the body without the 64 MB limit. The Origin guard still applies, so the effect is small.
  Fix: Apply the same content-type check as _Chat (415 in Anthropic shape) and the MAX_BODY limit before parsing.
- (t56) llmswitch/anthropic/support.py:41-46: is_missing ignores the request's deadline. A request can first wait up to 30 s for another model's probe and then up to 30 s for its own, while it holds a model slot. It can therefore run past total_wait_s before _too_late is noticed on the next attempt.
  Fix: Pass the deadline to is_missing and wait for the shielded probe under asyncio.timeout. Answer 503 when the deadline has passed.
- (tm) llmswitch/livetest.py:48, 174, 186: The advice for a question cut short by the total budget starts with "앞에 나온 문제를 먼저 고치세요". That is wrong when no earlier question had a problem. In the new test's own scenario the results are [정상, 확인 못 함, 확인 못 함], so the user is told to fix a problem that is not on the screen. Tools that are merely slow (four roles at about 170 s each) always end up here, and repeating the test gives the same result.
  Fix: Word it conditionally: if a problem is shown above, fix that first; otherwise the answers were only slow, so look for the cause with `llm check`, then run `llm test` again.
- (tm) llmswitch/install/drift.py:23-26, 46-50: For an install record with damaged content (the case the tests use, "{broken"), the warning's only next step is to close programs that hold the file open. That does not help, and the warning itself says that install and restore also stop. If a direct route is found at the same time, the page also says "llm install을 다시 실행하세요", although the next warning says llm install stops.
  Fix: Separate "cannot be opened" from "content is damaged" and give a step that works for the damaged case. Leave out the "run llm install again" advice while the record is unreadable, or say that the record has to be fixed first.
- (tm) llmswitch/translate/sentences.py:108-110 (_NO_FILE_BUT_THIS): The new rule accepts "Do not modify any file other than this one." but still rejects the equally common "Do not modify anything other than this file." and "Modify no file other than this one." A throwaway script confirmed that both are judged as lost. `llm translate --check` would then report a correct translator as 실패.
  Fix: Allow `anything` next to `(any) file(s)`, accept the form "modify no file other than", and add these wordings to the good list in tests/test_quality.py.
- (t11d) docs/company-setup.md:44: The guide says that before the install only item 11 fails and item 14 (중계기 우회) says "확인 못 함". That is true only on a PC where no tool has settings yet. I ran `llm check` with a temporary home holding an existing opencode.json and an omo settings.json. It printed `[실패] 14. 중계기 우회: omo` and `[실패] 14. 중계기 우회: opencode` ("중계기를 거치지 않는 설정이 있습니다", fix: `llm install`). On a PC where the tools are already in use, the reader sees a failure the guide does not call normal. They are told to repair it first, so they install before seeing the --dry-run preview of step 5. The harm is limited, because the printed fix is the same command as the next step.
  Fix: Say that failures of both 11 and 14 ("실패" or "확인 못 함") are normal before the install, that step 5 solves them, and that the reader should go on to step 5 once items 1-10 show no failure.
- (t11d) docs/company-setup.md:85-91: Three gaps in the offline steps for a non-expert. (a) After `winget install` the same command window usually does not know `uv` yet, and the text goes straight on to `uv python install 3.14` without saying to open a new window. (b) `where.exe uv` does not say that a program is missing; it says no file matching the pattern was found, so "없는 프로그램이라고 하면" does not match the screen. (c) The bundle script runs `git ls-files`, so it needs git and a folder that still has its .git. The guide does not mention this, and a plain copy of the folder stops with a git error.
  Fix: Add "설치한 뒤 명령 창을 닫고 새로 엽니다", change the wording to "파일을 찾지 못했다고 나오면", and state that git and the original repository folder (with .git) are needed on that PC.
- (t11d) docs/company-setup.md:17 and 81-85: A reader whose PC has internet but no uv is sent to the section "회사에 인터넷이 없을 때". That section is about building a bundle on another PC, and the one line they need (the winget command) is buried in its step 1.
  Fix: Put the uv install command, plus "새 명령 창을 여세요", directly in step 1. Point to the last section only for a blocked internet connection.
- (t11d) README.md:91: After `llm restore` the README says to come back with `uv run llm install` and `uv run llm start`. On a PC installed from the offline bundle, uv is only at offline\uv.exe and not on PATH, so `uv run` is not recognized. The working form there is `.venv\Scripts\llm`.
  Fix: Add: "인터넷 없이 설치한 PC에서는 `uv run llm` 대신 `.venv\Scripts\llm`을 씁니다."
- (t11d) scripts/make-offline-bundle.py:49 (_KEY_NAME_RE), used in _keys at line 179: The check that stops a key from entering the zip finds the variable names with a regex that accepts double quotes only. A valid TOML line such as `api_key_env = 'MY_KEY'` in the user's own config.toml is skipped without a word, so that key's value is not searched for in the packed files. This is the second line of defence, and the shipped example uses double quotes.
  Fix: Read both files with tomllib and take every providers.*.api_key_env. Fall back to the regex, with both quote styles, when a file cannot be parsed. Add a test with single quotes.
- (t11d) docs/company-setup.md (whole file, 101 lines): The requirement says ONE page (한 쪽). The file is about 100 lines and prints on more than one sheet, as the implementer also reports.
  Fix: Shorten it where possible, for example by moving the details of building the bundle to the README or to the script's help and keeping only a pointer here. Otherwise have the owner accept "one scrolling page".

## C. Decisions and extra items

- Finding 1: the last candidate that is left, and a model called by its own name, may use all the time up to `total_wait_s`. The 503 text and "오늘따라 느릴 때" name `first_output_timeout_s`. Keep-alive during the longer wait must still work.
- Finding 2: every number and every identifier-like token of the source (snake_case, camelCase, dotted names, names with digits, ALL_CAPS, CLI options, operators between such tokens) must be in the English text; if not, one more try, then the original Korean question is sent, recorded like other rejected translations. No false alarms on ordinary sentences: 1,024 and 1024 are equal; Korean number words and units (3번 -> three times / 3 times, 15초 -> 15 seconds, 3개 -> three, 42번째 줄 -> line 42 / 42nd) must pass; plain English words inside the Korean question may be inflected or recapitalised. Try it on the 20 sentences of `llm translate --check` with the recorded real answers in .superpowers/sdd/tr-gemma-1.txt and tr-inkling-1.txt: none of the correct ones may be refused.
- Finding 3: a tool whose command is not on this PC is "설치 안 됨 (건너뜀)" in `llm check` and `llm test`; it is neither a failure nor "확인 못 함", and the exit code stays 0. All five missing is still a failure.
- Finding 4: no copy of Hermes' `.env` unless Hermes really changed it; README says plainly that the backup folder holds the original tool settings including keys written in them and must not be shared; a successful restore removes the per-install backups. `originals` from an older install must keep working: an older install may have one with `.env` in it, and after the next install or restore that copy should go if `.env` is unchanged.
- Findings 5-12: fix as proposed. For 7 only count the translation wait in the record (and show it as waiting on the page); keep the limit of 4.
- Finding 13: remove the dead code with its tests. Findings 14, 15, 16: do not touch.
- D1 `llm translate --check`, sentence 11 ("1,024개 중에서 37개만 남기고 나머지는 삭제하세요."): the correct translation "Delete all except 37 out of 1,024." is called 실패. Accept it. Sentence 9 with "Only show that there is an error and do not provide an explanation." must stay 실패.
- D2 `llm test`, hermes quick: always ends as "확인 못 함" when Hermes sends no extra title request, with advice that leads nowhere. Find a way to recognise the main question (for example whether the request offers tools), or word it as harmless. Seen on the real tool: exactly one quick request arrived, HTTP 200.
- D3 README, translation: say that the first text of an answer can come 0.3-1 s later (at most 2 s) because the relay looks at the first 200 characters to see whether the answer is Korean, and that `answer_korean = false` turns this off. Say that a better translator costs waiting time: `translator = "inkling"` made no mistake in 20 sentences x 3, gemma one (always the same), see docs/research/2026-12-17-live-comparisons.md.
- D4 README, Hermes: `claude-local` as a worker cannot commit or run other commands than the check command; Hermes commits for it. A worker's report can claim a change that was refused; only the check command counts.
- llmswitch/anthropic/convert.py: someone else is looking into a problem there. Make only the small change of the B item about malformed requests, preferably in dialect.py.
