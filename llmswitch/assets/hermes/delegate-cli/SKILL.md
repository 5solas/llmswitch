---
name: delegate-cli
description: "Delegate coding work to local worker CLIs (omo, opencode, omp, claude-local) in parallel, check it, and have it reviewed. Use for every request to write, fix or review code with workers."
version: 1.0.0
platforms: [windows, linux, macos]
metadata:
  hermes:
    tags: [Coding-Agent, Delegation, Parallel, Code-Review]
---

# Delegate coding work to worker CLIs

You plan, start workers, check their work and report. The workers write the code.

Use the commands in this skill, not those in the `claude-code`, `codex` or `opencode` skills. Those can use other models.

## 1. Choose the worker

| Work | Worker |
|---|---|
| A change across several files | `omo` |
| A short change that stands alone | `opencode` or `omp` |
| Work that needs Claude Code's MCP servers or skills | `claude-local` |
| Review of finished work | the `review` role, step 6. Never the worker that wrote it |

`build` and `review` are role names. Do not replace them with model names.

## 2. Split the work

- Keep each task small: one goal and few files. A long task fails more often than two short ones.
- Run two workers at the same time only if they change different files. Otherwise run one after the other.
- Give every worker its own git worktree and its own run folder. `<id>` holds only letters, digits and `-`. Keep the
  quotes around paths, which may hold spaces. Do this once per worker:

```sh
cd "<project folder>"
git status --short                      # a worktree holds only committed files
git rev-parse HEAD                      # note it: this is BASE
git worktree add "../wt-<id>" -b "work/<id>"
mkdir -p "../run-<id>"                  # outside the worktree, so it never shows up in the diff
```

If `git status --short` lists files the worker needs, stop and ask the user to commit them first.

## 3. Write the task file

Save the task in English as `../run-<id>/task.md`. Always pass it as a file. Never put it on the command line, and never
call a `.cmd` file: it cuts the task at the first line break without an error.

```
Goal: <one sentence>
Files you may change: <list>
Context: <what the worker must know; it cannot see this conversation>
Long files: one answer has a longest length, and a write that is cut there is lost or saves only a part of the file.
  Create a file with at most 300 lines and add the rest with further edits, at most 300 lines each. Never rewrite a
  whole long file to change a part of it.
Do not: change other files, leave this folder, run git push, delete files or branches, install packages.
Done when this command succeeds: <check command>
```

Keep such actions for the user: omo, opencode and omp edit files and run commands without asking.

If the check command holds quotes, `$`, parentheses or `*`, save it as `../run-<id>/check.sh`, with `set -e` as the
first line. From then on the check command is `sh ../run-<id>/check.sh`, written exactly like this in the task file, in
step 4 and in step 5. It starts from the worktree, so it holds no spaces even when the path of the project does.
Permission rules match such characters badly, and the script is the only thing to allow.

## 4. Start the worker

Use the terminal tool with `background=true, notify=true`. In the foreground a command is stopped after 600 seconds.
The command runs in Git Bash. Use absolute paths with `/`, for example `D:/work/run-1`. Send the two `cd` and `RUN` lines,
one worker line and the `echo` line as one command:

```sh
cd "<worktree folder>" || exit 1
RUN="<run folder>"
<one worker line from below>
echo $? > "$RUN/exit.txt"
```

omo:

```sh
omo -p --model llmswitch/build < "$RUN/task.md" > "$RUN/worker.out" 2> "$RUN/worker.err"
```

opencode:

```sh
opencode run --agent build --format json --auto < "$RUN/task.md" > "$RUN/worker.out" 2> "$RUN/worker.err"
```

omp:

```sh
omp -p --mode json --auto-approve --model llmswitch/build < "$RUN/task.md" > "$RUN/worker.out" 2> "$RUN/worker.err"
```

Claude Code. It may run only the check command you allow here, written exactly as in the task file. If that is a
script, allow `sh ../run-<id>/check.sh`, not the commands inside it:

```sh
claude-local -p --model build --output-format json --permission-mode acceptEdits --allowedTools "Bash(<check command>)" < "$RUN/task.md" > "$RUN/worker.out" 2> "$RUN/worker.err"
```

## 5. Check the result yourself

Wait for the notification. If a worker runs for more than an hour, look at the diff and at `llm status`: when answers
are being cut and the diff does not grow, stop the worker and retry with smaller parts.

Do not trust the worker's words. All three must be true:

1. `exit.txt` holds exit code `0`. For any other exit code read the end of `worker.err` and `worker.out`.
   For `claude-local` also check in `worker.out` that `is_error` is `false`. Commands listed in `permission_denials`
   are not a failure by themselves: workers often try an extra command. Points 2 and 3 decide.
   Exit code 0 alone proves nothing: a worker also ends with 0 when a command was refused.
2. The diff shows the change that was asked for, only in the allowed files, and is not empty:

```sh
cd "<worktree folder>"
git add -N .
git diff --stat <BASE>
git diff <BASE>
```

3. You ran the check command in the worktree and it succeeded.

If a worker stopped early or left work undone, run `llm status`. It warns when answers were cut at their longest length.
Such a worker may still end with exit code 0: omo then leaves `worker.out` empty or ending in the middle of a sentence,
and in the last line of omp the last `stopReason` is `length`. The same task fails again: for the retry, write in
`task.md` what is already done and ask only for the rest, in smaller parts. Tell the user what the warning says about
`output`.

If one of them fails, retry once: add to `task.md` what went wrong, with the error text, and start the worker again in
the same worktree. If it fails again, stop and tell the user. Never retry twice.

## 6. Review

When step 5 passes, save `../run-<id>/review.md`: the goal, BASE, the output of the check command, and this request:
"Review `git diff <BASE>` in this folder for defects. Do not change files. List each defect with file, line and reason,
or write: no defects." Then start the reviewer as in step 4, with this worker line:

```sh
opencode run --agent reviewer --format json --auto < "$RUN/review.md" > "$RUN/review.out" 2> "$RUN/review.err"
```

Check `exit.txt` again. The review is the text of all events of type `text` in `review.out`, in order. Make sure the diff did not change.
Check each reported defect in the code. A real one counts as a failure in step 5, so it uses the one retry.

## 7. Finish

1. Commit the accepted work in its worktree: `git add -A`, then `git commit -m "<what changed>"`.
2. In the project folder merge one branch at a time: `git merge --no-ff "work/<id>"`. Run the check command after each
   merge. On a conflict run `git merge --abort` and tell the user.
3. Remove the worktree with `git worktree remove "../wt-<id>"`, without `--force`.
4. Report to the user in Korean: what changed, which checks ran and their results, what the review found, and what is
   not done. Never run `git push`.
