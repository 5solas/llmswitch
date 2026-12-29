# llmjob, phase 2: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Go on with a job that was interrupted, correct a draft with a few words, and follow a changed preset while an answer is still coming.

**Architecture:** Every step of `flow` writes what it produced into the job's folder and is skipped when that is there already; so "go on" is the same code as "run". A question to a model is bound to a role, not to a model: while the answer comes, the relay is asked every few seconds who has the role.

**Spec:** `docs/superpowers/specs/2026-12-29-harness-v1.md` (V), chapter 7 "2차". **After:** phase 1 (`2026-12-29-llmjob-phase-1.md`); its global constraints hold here, too.

## Review focus

1. The user goes on editing between the interruption and `resume`. Expected: nothing is asked; the changed file is named. (Task 1)
2. The PC is switched off while a draft is being written into the job's folder. Expected: `resume` never takes half a draft for a whole one. (Task 1)
3. `fix` makes the draft worse. Expected: `show` and `apply` still give the draft from before. (Task 2)
4. The preset changes to one without a reviewer in the middle of a review. Expected: the review stops and the draft says "리뷰하지 않았음". (Task 3)
5. The relay is restarted while an answer comes. Expected: not taken for a changed preset. (Task 3)

### Task 1: `resume`

**Files:** modify `llmjob/flow.py`, `llmjob/jobs.py`, `llmjob/cli.py`, `llmjob/report.py`; test `tests/test_flow.py`, `tests/test_jobs.py`, `tests/test_cli.py`

**Produces:** `flow.resume(relay, user, job: Job) -> Job`; `run` makes the job and calls the same private function.

- [ ] **Step 1: failing tests**
  - for every step: a job stopped by Ctrl+C and by `os._exit` in the middle of that step goes on with that step; the scripted relay sees no question a second time whose answer was whole; an approved table is not shown again; values "지금" are not looked at again
  - an answer that had not come to its end is asked for again; a first draft that failed stays failed, and the second model writes
  - a file of the project differs from `start.json`, is gone, or is new: `Problem` that names up to 5 files and gives the command to start anew with the same request; nothing is asked. A new file that git ignores does not count
  - `result` is there: `Problem` ("끝난 작업입니다"), with the command that shows it
  - while another job runs: the number of that one, as in `run`
  - half a file in the job's folder (`*.part`) is never read
- [ ] **Step 2:** they fail
- [ ] **Step 3:** implement. Take a new copy and compare all hashes with `start.json`. The end of a job that was stopped prints `이어서 하기: llmjob resume 12`.
- [ ] **Step 4:** they pass; ruff, ty; commit.

### Task 2: `fix`

**Files:** modify `llmjob/flow.py`, `llmjob/prompts.py`, `llmjob/report.py`, `llmjob/jobs.py`, `llmjob/cli.py`; tests beside them

**Produces:** `flow.fix(relay, user, job, said: str) -> Job`; `prompts.fix(version, request, table, new, allowed, files, said) -> str` (files: as the draft has them)

- [ ] **Step 1: failing tests**
  - the prompt: request, table with the columns of now, wanted and draft, the draft's files whole, the user's words; no Hangul outside fences
  - the first model writes edits against the draft; all gates of phase 1 again, the examples with the approved wishes; it fails or is cut: the second model once, from the **same draft**; both fail: the earlier draft stays, `show`, `apply` and the exit text say so and why
  - it passes: review of the whole change (original against the new draft); `used` points to the new draft; `new/` and `change.diff` are replaced in one step (write `new.part/`, rename the old folder to `before-fix-1/`, rename); stopped between the two renames: the next command finishes or undoes it
  - `fix` again on a fixed draft; at most 5 drafts are kept in `state.json` with their values
  - refused with the reason: no draft, failed, applied and not undone (`undo` first, or a new job), the project's files changed since the start, no text and an empty line when it asks for it
  - stopped in the middle: `resume 12` goes on with the fix; `fix` on a job whose `resume` is open says so
- [ ] **Step 2:** they fail
- [ ] **Step 3:** implement. The prompt is `CODE` of phase 1 with one more part: "This draft exists already. The user looked at it and wants this changed: … Change only what these words ask for. Keep everything else of the draft."
- [ ] **Step 4:** they pass; ruff, ty; commit.

### Task 3: follow the preset

**Files:** modify `llmjob/relay.py`, `llmjob/flow.py`; tests beside them

**Produces:** `class Moved(Exception)` in `relay.py`; `Relay.ask(model, prompt, tick=…, still: Callable[[], bool] = lambda: True)`; `flow` binds every question to a choice `Callable[[Roles], Model | None]`

- [ ] **Step 1: failing tests**
  - `still` is called every `LOOK_S = 3` seconds (patched) before and during an answer; False: the socket is closed at once, `Moved`; an error inside it counts as True (the relay may be restarting)
  - the preset changes before the first output, and in the middle of the text: the step begins again with the new model, one line tells the user who does it now; the finished steps and the approval stay
  - only another role changes: nothing happens
  - code: a model that has written from the original code, or was cut there, does not write from it a second time. The first draft comes from the first model of the roles as they are now; the rewriting from whichever of first and second has not written yet; nobody left: `failed`
  - review: the new roles have no reviewer: the draft with "리뷰하지 않았음"
  - 10 changes in a row do not end the job
- [ ] **Step 2:** they fail
- [ ] **Step 3:** implement. The calls that were given up are kept in `calls` with `end: "moved"`.
- [ ] **Step 4:** they pass; ruff, ty; commit.

### Task 4: rehearsal

- [ ] **Step 1:** `rehearse.py --all`: the 22 small tasks of R with their ready examples through `flow` (a stand-in for the examples step), roles of `inkling`, `--max-cost 4`. Prints the same table as phase 1.
- [ ] **Step 2:** tell the user the expected amount (3 to 4 dollars), run it, read the drafts that are wrong and the doubts.
- [ ] **Step 3:** 6 of 22 right or more; less means that the program is wrong: find it with the stored answers before asking again. One run only.
- [ ] **Step 4:** results into the experiments document, the amount into `docs/HANDOFF.md`, README; review by Neon and Claude; commit and push.
