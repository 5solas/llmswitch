# llmjob, phase 1: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A terminal program that turns a small Korean request for a Python project into a draft change, shows the values it really gives, and puts it into the user's folder only after a Yes in a Windows window.

**Architecture:** Code decides the order; models only fill in answers. Each step asks one model through the running llmswitch, reads the answer with a strict reader, and runs project code only in copies with low rights. Everything that talks to the user goes through one small object, so tests and the rehearsal can stand in for the user.

**Tech Stack:** Python 3.14, standard library only, unittest, `uvx ruff`, `uvx ty`. Windows 11.

**Spec:** `docs/superpowers/specs/2026-12-29-harness-v1.md` (called V). It names chapters of `2026-12-29-harness-rules.md` (called C). V wins. Research code to start from: `docs/research/harness/` (called R).

**Version 2**, after two reviews by Neon and one by Claude (what was taken and what not: last chapter).

**Needs first:** the llmswitch of this working copy. The header `x-llmswitch-wait-s` is not committed yet; without it a slow model gets 240 s instead of an hour. Phase 1 can be built and rehearsed here without a commit, but not used at the company.

**Where:** the code goes to `D:\work\llmjob`, a clone of https://github.com/5solas/llmjob (empty). This plan and V stay in llmswitch.

## Global constraints

- Commands of phase 1: `run`, `show`, `apply`, `undo`. Nothing for `fix`, `resume`, a preset that changes during an answer, other languages, a background process, **new files** (none of the 47 stored whole answers made one).
- No dependency, no network except the relay on 127.0.0.1, no telemetry.
- Paths from models: `\` becomes `/`, then the name is looked up among the project's files without regard to case. What is not found is refused.
- Text for users is plain Korean; code, comments and prompts are English. %-formatting, line length 120, the ruff settings of llmswitch.
- The words "확인됨", "완료", "성공" never describe a result. Results are "초안" and "실패".
- **No Hangul outside a fence in any prompt.** llmswitch translates the rest for Nemotron. Tried with the real relay: a fenced prompt arrives byte for byte, an unfenced one does not.
- No model or company name in program code; only in `llmjob/models.toml`. No key, no server address anywhere.
- The project's Python may be as old as 3.8, so `inside.py` uses nothing newer.
- The user's folder is written only by `putting.py`. There is no option or variable that answers a window.
- Nothing is committed or pushed until the user says so. Where a task ends with "Stop", run the checks and leave the files.
- The whole test suite takes about a minute: slow tests in their own modules, modules run side by side.
- Paid calls only in task 8.

## Review focus

1. The project's function writes to a real place (absolute path, shared folder, SQLite file, a database on this PC). Expected: refused, also when the code swallows the error; the row says why. Known limit, to be stated in the README: drivers written in C, such as psycopg2, connect without Python noticing. (Task 3)
2. A script without `if __name__ == "__main__"` that asks with `input()` when it is imported. Expected: at once `오류: EOFError`; the terminal never hangs. (Task 3)
3. CP949 source (with its coding line), CRLF and Korean comments, in a folder with blanks and Hangul. Expected: only the edited lines differ, byte for byte. (Tasks 2, 7)
4. The user goes on editing while the job runs, or the file is locked by an editor. Expected: `apply` writes nothing and names the file. (Task 7)
5. llmswitch is restarted in the middle of an answer. Expected: asked once more; then one Korean sentence, no traceback. A finished draft is never lost because the review fails. (Tasks 1, 6)

## Files

| File in `llmjob/` | Does |
|---|---|
| `relay.py`, `models.toml` | who has which role, one question to one model |
| `sources.py` | list and copy a project; text files with their encoding and line ends |
| `sandbox.py` | start a program with low rights (from R `isolation.py`) |
| `look.py`, `inside.py` | values of examples in a fresh copy; `inside.py` runs in the project's Python |
| `answers.py` | read what models write: examples, edits, reviews |
| `prompts.py`, `material.py` | the four prompts; which files a model sees |
| `flow.py`, `report.py`, `jobs.py` | the steps, the tables, the folder of a job |
| `window.py`, `putting.py` | the Yes/No window; write into the user's folder and back |
| `cli.py`, `install.py`; `__main__.py`, `install.cmd` in the root | the commands; the installation |

---

### Task 1: Repository, roles, one question

**Files:** create `pyproject.toml`, `.gitignore`, `__main__.py`, `llmjob/{__init__,relay}.py`, `llmjob/models.toml`, `tests/fake_relay.py`, `tests/test_relay.py`, `tests/test_with_llmswitch.py`

**Interfaces – produces:**

```python
class Problem(Exception): ...                       # in llmjob/__init__.py; its text is Korean and is all the user sees
@dataclass(frozen=True)
class Model: name: str; trusted: bool; usable: bool; answer: int
@dataclass(frozen=True)
class Roles: first: Model; second: Model | None; reviewer: Model | None; picker: Model
@dataclass(frozen=True)
class Answer: text: str; end: str; tokens_in: int; tokens_out: int; seconds: float   # end: "stop" | "length"
class Relay:
    def __init__(self, url: str = "http://127.0.0.1:8791") -> None
    def roles(self) -> Roles                         # reads GET /api/status anew at every call
    def ask(self, model: Model, prompt: str, tick: Callable[[int], None] = lambda n: None) -> Answer   # n: characters so far
```

`models.toml`: tables `[[model]]` with `match`, `trusted`, `usable`, `answer`: inkling true/true/131072, nemotron false/true/65536, gemma false/false/65536. `match` is looked for in the `model_id`, letters and digits only, lower case. No match: the nemotron values.

From `GET /api/status` only `roles.lead`, `roles.build`, `roles.review` (names) and `models[].name`, `models[].model_id` are read. The rule: `lead` trusted: first = lead, second = build, reviewer = lead. Else `review` trusted: first = build, second = review, reviewer = review. Else first = build, no second, no reviewer. `second` is None when it is the same model as `first`. `build` not usable: `Problem`.

- [ ] **Step 1: failing tests for the roles** in `test_relay.py`, each with a status of the fake relay

| lead, build, review | first, second, reviewer |
|---|---|
| inkling, nemotron, inkling | inkling, nemotron, inkling |
| inkling, inkling, inkling | inkling, None, inkling |
| nemotron, nemotron, inkling | nemotron, inkling, inkling |
| nemotron, nemotron, nemotron | nemotron, None, None |
| gemma, nemotron, inkling | nemotron, inkling, inkling |
| inkling, nemotron, nemotron | inkling, nemotron, inkling |
| unknown model everywhere | that model, None, None; `answer == 65536` |
| build is gemma | `Problem` that contains `llm set build` |

`picker` is always the model of `build`. Relay not running: `Problem` that contains `llm start`.

- [ ] **Step 2: failing tests for `ask`**
  - sends `POST /omp/v1/chat/completions` with `stream: true`, `stream_options: {"include_usage": true}`, the model's name, `max_tokens == model.answer`, one user message `"!en " + prompt`, header `x-llmswitch-wait-s: 3600`
  - **the relay sends nothing at all, not even headers, before the model's first output** (tried): with `FIRST_S` patched to 3 and `LATER_S` to 0.5, headers that come after 1 s are waited for, and `tick` was called meanwhile
  - comment lines (`: keep-alive`) are not an answer: with `SILENCE_S = 0.3` patched in, a stream that sends only them after its first text is given up
  - `finish_reason` `length` gives `end == "length"`; a stream that ends without one counts as broken
  - broken after text: asked once more, then `Problem`. An `{"error": …}` event counts as broken
  - 4xx: `Problem` with the relay's own sentence, not asked again. 429, 5xx or no connection before any text: asked again after 60 s and 300 s (`WAITS`, patched to 0), then `Problem`
  - header `x-llmswitch-model` (percent-quoted) names another model: `Problem`
  - Ctrl+C while nothing comes takes effect within a second
- [ ] **Step 3:** run `python -m unittest tests.test_relay`; all fail
- [ ] **Step 4:** implement with `http.client`. The request runs in a daemon thread that puts lines into a queue; the main thread takes them with a timeout of 0.5 s, calls `tick` and sees Ctrl+C (a blocked `recv` on Windows does not). Socket timeout `FIRST_S = 3700` until the headers are there, then `LATER_S = 60`, because the relay sends a comment every 15 s from then on. `SILENCE_S = 300` counts from the last `data:` line. Text of `reasoning_content` counts for `tick` and for silence, never for the answer.
- [ ] **Step 5:** `test_with_llmswitch.py`: skipped unless `import llmswitch` works. Real `create_app` in front of `tests.fakes.fake_model_server`, set up as `RelayCase` does. Two tests: a normal answer, and a fenced Korean prompt that reaches the translated model unchanged. Run with llmswitch's Python and `PYTHONPATH=D:\work\llmjob;D:\work\llmswitch`.
- [ ] **Step 6:** all pass, `uvx ruff check`, `uvx ruff format --check`, `uvx ty check llmjob`. Stop.

### Task 2: Copies and text files

**Files:** create `llmjob/sources.py`, `tests/test_sources.py`

**Interfaces – produces:**

```python
def files_of(project: Path) -> list[str]                   # "/" paths; Problem when git refuses or it is not the top folder
def copy(project: Path, names: list[str], to: Path) -> dict[str, str]              # {name: sha256} of the bytes that were copied
def fresh(base: Path, to: Path, changed: Mapping[str, bytes] = {}) -> Path        # a copy that programs with low rights may write in
@dataclass(frozen=True)
class Source: lines: tuple[str, ...]; ends: tuple[str, ...]; encoding: str; bom: bool     # ends: "\r\n", "\n" or ""
    text: str                                              # property, with "\n"
def read(data: bytes) -> Source | None                     # None: binary, or not in the encoding that Python would use
def write(source: Source) -> bytes                         # Problem when a character does not fit the encoding
```

- [ ] **Step 1: failing tests**
  - `files_of`: tracked and new files, not the ignored ones, not a deleted one; a folder without git and a subfolder give a `Problem` that says what to do (`git init`, or the path of the top folder)
  - never listed, in any case of letters: `.env`, `.env.*`, `*.pem`, `*.key`, `*.pfx`, `id_rsa*`, `id_ed25519*`; anything below `__pycache__`, `node_modules` or a folder with `pyvenv.cfg` (after a fresh `git init` there is no `.gitignore`); links, junctions and submodules
  - more than 1 GB together: `Problem` that names `.gitignore`
  - `write(read(x)) == x` for UTF-8, UTF-8 with BOM, CP949 with a coding line, mixed line ends, no line end at the end, a form feed inside a line, an empty file; `read` of a PNG and of CP949 without a coding line is None; a file of ASCII only with a cp949 line has `encoding == "cp949"`
  - `fresh`: a program started with `run_low` (task 3; write this test there) can change and delete a copied file in a subfolder, also one that is read-only in the project; `base` stays as it was; `changed` replaces files
  - project path `한글 폴더\하위 폴더`
- [ ] **Step 2:** they fail
- [ ] **Step 3:** implement. `git ls-files -z --cached --others --exclude-standard`, as in R `isolation.git`; no clone, because phase 1 merges nothing. Encoding as Python itself finds it: BOM, then the coding line in the first two lines, then UTF-8. Copy the bytes only (`shutil.copyfile`), so that read-only does not come along. Split lines at `\n` only (`str.splitlines` also splits at form feeds). `fresh` marks the empty folder with `open_to_low` **before** copying: tried with 3,000 files, 2 s instead of 4 s.
- [ ] **Step 4:** they pass; ruff, ty. Stop.

### Task 3: Values of examples

**Files:** create `llmjob/sandbox.py`, `llmjob/look.py`, `llmjob/inside.py`, `tests/test_sandbox.py`, `tests/test_look.py`

**Interfaces – produces:**

```python
# sandbox.py: open_to_low, run_low as in R isolation.py; low_env(home: Path) -> dict[str, str]
@dataclass
class Item: expr: str; setup: str = ""; what: str = ""; want: str = ""; call: bool = False
@dataclass
class Program: prepare: str; items: dict[str, Item]; files: list[str]; new: list[str]; split: list[str]; whole: bool
@dataclass(frozen=True)
class Place: project: Path; python: Path; version: str; room: Path      # room: folder of the job for copies
@dataclass(frozen=True)
class Value: text: str; why: str = ""                       # why: Korean reason when the value means nothing, else ""
def values(place: Place, base: Path, program: Program, changed: Mapping[str, bytes] = {}) -> dict[str, Value]
def unusable(program: Program, now: Mapping[str, Value]) -> dict[str, str]          # {number: reason}; decided on the OLD code only
def compiles(place: Place, base: Path, changed: Mapping[str, bytes]) -> str         # "" or the error in Korean
def same(now: str, value: str, want: str) -> bool
def find_python(project: Path) -> Path | None               # .venv, venv, env of the project, then python on PATH
def version_of(python: Path) -> tuple[int, int] | None
```

- [ ] **Step 1: failing tests of the sandbox:** the ten attempts of R `ATTEMPTS` with the same answers; no process left after the time is up (R `trial_end`); `PYTHONUTF8` and a variable named `X_API_KEY` do not arrive; `PYTHONHASHSEED` is 0 (a set of texts prints in another order at every run otherwise)
- [ ] **Step 2: failing tests of `values`** on small projects made in the test
  - the value is the `repr`; `CALL` gives the printed text; a coroutine is run; `sys.exit(3)` gives `오류: SystemExit`
  - `오류: X` for an exception of the project; a name listed in `new` that is missing gives `없음`; longer than 20 s gives `멈춤` (limit patched to 1 s)
  - `why` is set when: the two rounds differ; the guard refused something, **also when the code swallowed the error** (`except OSError: return 1.0`); the example replaces something or calls a private name (R `measure.leans` and `usable`)
  - `unusable`: every `why`, and `오류:` ImportError, ModuleNotFoundError, NameError, SyntaxError, IndentationError unless `new` explains it. A syntax error in the example itself counts, too
  - `compiles`: "" for a good file; names file and line for a bad one; does not import it (a module with `input()` compiles)
  - an example that writes a file in the project does not change the value of another one, nor that of its own second round
  - **the original is called:** a project whose environment has a `.pth` to `<project>\lib` gives a `Problem` that names the file, also when the import fails afterwards, and for a package without `__init__.py`. The same with `src` works, because `src` of the copy is on the path
  - refused **by the guard**, which the test sees at its own reason and not at the PermissionError, because Windows refuses some of these at low rights anyway: `open`, `os.listdir` and `sqlite3.connect` of `\\localhost\C$\…`, the same with `//localhost/…` and as bytes; a drive for which `GetDriveTypeW` is patched to 4; `socket.create_connection` to a server of the test on 127.0.0.1. Allowed: `C:\Windows\win.ini`, `asyncio.run`
  - review focus 1: `open(r"<folder outside>\report.txt", "w")` is refused and the file stays; review focus 2: a module with `input()` at the top gives `오류: EOFError` in less than 5 s
  - a project with its own `look.py`, `report.py` and `json_data.py` gets its own modules
  - the paths of the copy and of the temporary folder never appear in a value (`<경로>`)
  - runs with Python 3.8 when `uv python find 3.8` finds one, else skipped
- [ ] **Step 3: failing tests of `same`:** `25` and `25.0`; `8140` and `8140.000000000001`; now and value `8140.000000000001` with want `8140` is False (when `now` is already within the tolerance, only the exact text counts); `{'a': 1}` and `{"a": 1}`; `Decimal('25')` and `Decimal("25")` (compare `ast.dump`); `'25'` and `25` differ
- [ ] **Step 4:** they fail
- [ ] **Step 5:** implement from R `look.py`. One process and one fresh copy for every number and round, at most 4 at once; stdin is `NUL`. `PYTHONPATH` is the copy and its `src`. `inside.py` is copied alone into the room of the run and takes that folder out of `sys.path` first. It starts as `INSIDE` of R and adds:
  - one function `remote(path)`: `os.path.abspath` first (it also turns `//server` round), then the drive starts with `\\` (but not `\\?\C:`) or `GetDriveTypeW(drive + "\\") == 4`; allowed below `sys.prefix` and `sys.base_prefix`. Asked for every path argument of the events `open`, `sqlite3.connect`, `os.*`, `shutil.*`. Tried with 3.8, 3.9 and 3.12 to 3.15: all of them are refused
  - `socket.connect` is refused, also to this PC, unless the caller is `socketpair` or `_fallback_socketpair` of the module `socket` (asyncio needs it; tried with the same)
  - every refusal is noted and written into the result, whatever the code does with the error
  - in a `finally`: every `__file__` and `__path__` in `sys.modules` that lies in the project but not below `sys.prefix`
  - `find_python` passes over a Python that does not tell its version, such as the Store's empty `python.exe`
- [ ] **Step 6:** they pass; ruff, ty. Stop.

### Task 4: Reading what models write

**Files:** create `llmjob/answers.py`, `tests/test_answers.py`, `tests/data/answers.json.xz`; in llmswitch `docs/research/harness/export.py`

**Interfaces – consumes:** `Program`, `Item` (task 3), `Source`, `read`, `write` (task 2). **Produces:**

```python
def read_pick(said: str, names: list[str]) -> list[str]     # known names in their order, at most 5; [] when nothing is readable
def read_examples(said: str) -> Program
class Refused(Exception): ...                              # Korean reason
@dataclass(frozen=True)
class Edit: path: str; old: str; new: str
def read_edits(said: str) -> list[Edit] | None             # None: === END === is missing
def change(edits: list[Edit], files: Mapping[str, bytes]) -> dict[str, bytes]      # files: every .py of the copy; gives only what differs
@dataclass(frozen=True)
class Doubt: quote: str; setup: str; expr: str; right: str | None                  # right None: not readable as a value
def read_review(said: str) -> list[Doubt] | None           # None: it did not come to its end; at most 3
```

- [ ] **Step 1:** `export.py` writes the fixture from what is stored: the 34 example files; the 56 answers of `write-*.json` with the old bytes of the files they touch and, for the 45 that could be applied, the new text; the 136 answers of `review-*.json` with what R `read_review` finds. No request text, model name or path of this PC in it. Run it.
- [ ] **Step 2: failing tests**
  - all 34 example files are read whole; the 9 cut answers give None (all of them are empty, so also one whole answer cut in the middle of an edit), 2 are refused, 45 give exactly the stored text; every stored review gives the same doubts as R (the first three)
  - `SEARCH` must match whole lines exactly once; blanks at line ends do not count; found twice or never: `Refused` and nothing is changed, also when other edits fit
  - several edits of one file are applied one after the other, each on the result of the one before
  - lines that stand in both parts keep their bytes; a new line gets the line end of the line before it, at the top of a file or after a last line without one the most common end of the file; CP949 stays CP949; a character that CP949 does not have is `Refused`
  - `sub\Price.PY` finds `sub/price.py`
  - `Refused`: an empty `SEARCH`, a file that is not in the project (`../x.py`, `C:/x.py`, a new one), an answer without any edit or that changes nothing
  - a source that holds the marker line `=======` itself is `Refused`, not misread
  - the form of the prompt in task 5, written out, with and without a fence around it, is read whole; `SPLIT: ["…", "…"]` into `split`, also when `=== END ===` stands in the same line
  - `read_pick`: a JSON list, a list with bullets, a name with `\`, an unknown name, prose without any name
- [ ] **Step 3:** they fail
- [ ] **Step 4:** implement from R `look.parse`, `measure.read_review`, `as_value`, `code_of`. Compare lines after `rstrip()`; map equal lines of old and new with `difflib.SequenceMatcher(autojunk=False)`. Tried on the 47 whole answers: line-based edits take the same 45 with the same result as the text-based ones of the measurement.
- [ ] **Step 5:** they pass; ruff, ty. Stop.

### Task 5: What a model is told

**Files:** create `llmjob/prompts.py`, `llmjob/material.py`, `tests/test_prompts.py`, `tests/test_material.py`

**Interfaces – produces:**

```python
def fenced(text: str) -> str                               # "~" at least 6 times and longer than any run of "~" in text
def pick(request: str, outline: str) -> str
def examples(version: str, request: str, files: Mapping[str, str], last: str = "", correction: str = "") -> str
def code(version: str, request: str, table: str, new: list[str], allowed: list[str], files: Mapping[str, str]) -> str
def review(version: str, request: str, table: str, files: Mapping[str, str], diff: str) -> str      # files: before the change
def table(program: Program, *columns: tuple[str, Mapping[str, Value]]) -> str       # as R Job.shown: PREPARE, and for each number WHAT, SETUP, EXPR, then the columns
def outline(files: Mapping[str, str]) -> str
def choose(files: Mapping[str, str], request: str, named: list[str], must: list[str] = []) -> list[str]
```

- [ ] **Step 1: failing tests**
  - every prompt built from Korean request, file, path, example, diff and correction has no Hangul outside its fences, also when a file holds a line `~~~~~~~`
  - `table` holds `SETUP` and `PREPARE`, because the writer needs them for new names
  - `outline`: at most 300,000 characters; a file that does not parse is listed with its path only
  - `choose`: `must` first (the approved files, for `code` and `review`), then the named files, then the search of R `by_search`, up to 272,000 characters; a file that does not fit is left out and the next one is tried
- [ ] **Step 2:** they fail
- [ ] **Step 3:** implement. `FILES:` in an answer of `code` is ignored; the edits count. `PICK` is R `pick.LIST`, `CODE` is R `measure.WRITE`, `REVIEW` is R `measure.REVIEW` with these changes:
  - "a Python {version} project" instead of the sentence about llmswitch; every inserted part and the explanation of `오류:`, `없음`, `멈춤` in fences
  - `CODE`: instead of "only files below llmswitch/": "Change only these files: … Edit another file only when the change is impossible without it; the user is asked then. New files are not possible."
  - `REVIEW`: without groups, `CHANGE` lines and the first question; the task is the second paragraph of R `TASK_OF[""]`
  - `EXAMPLES` is new and has never been measured:

```
You prepare a small change to a Python {version} project. Nobody has written it yet. Write examples that show what will be
different, so that the user can approve them before any code is written. You get only this one turn: no tools, no questions.

# Request, in the user's words
{request}

# Source files
A search chose these files. The project has more.
{files}
{last answer and what the user says about it, only after a No}
# Your answer
Exactly this form, without a fence around it, and nothing else. Its content is only an illustration.
{fenced:}
FILES: ["price.py"]
NEW: []
=== PREPARE
from price import price
=== EXAMPLE 1
WHAT: 10개를 살 때
SETUP: what only this example needs (may be left out)
EXPR: price(10)
WANT: 25
=== EXAMPLE 2
WHAT: 음수를 넣을 때
EXPR: price(-1)
WANT: 오류: ValueError
=== EXAMPLE 3
WHAT: 영수증 파일의 첫 줄
SETUP:
import tempfile
from pathlib import Path
from price import write_receipt
file = Path(tempfile.mkdtemp()) / "a.txt"
write_receipt(file, 10)
EXPR: file.read_text(encoding="utf-8").splitlines()[0]
WANT: '합계 25원'
=== END ===
{end of fence}
- At most 4 examples. At least one gives another value than today. When the request names a limit, take the inputs right
  beside it. Use one example for something close by that has to stay as it is.
- EXPR is one Python expression. WANT is the exact repr of its value after the change, so a text has its quotes, or the
  class of the exception, written as in example 2. A function that returns nothing is called in SETUP, and EXPR reads what
  it did, as in example 3.
- WHAT is a short Korean phrase for somebody who does not program.
- FILES are the files that have to change, at most 2, with their paths as above. New files are not possible.
- NEW are names that do not exist yet, such as "price.discount". Import a new name in SETUP, not in PREPARE.
- When the request leaves something open, take the most likely meaning and let an example show it.
- Call what the project offers, no name that begins with "_", with ordinary values. Replace nothing (no mock, no patch). Open no connection, start
  no other program, write files only into tempfile.mkdtemp(). The value is the same at every run: no time, no random number.
- Does the request need more than 4 examples or more than 2 files? Then write no examples but only the two lines below, with
  smaller requests in Korean, in the order to do them, each useful alone:
  SPLIT: ["first request", "second request"]
  === END ===
```

- [ ] **Step 4:** they pass; ruff, ty. Stop.

### Task 6: The steps and the texts

**Files:** create `llmjob/{flow,report,jobs}.py`, `tests/test_flow.py`, `tests/test_report.py`, `tests/test_jobs.py`

**Interfaces – consumes:** everything above. **Produces:**

```python
class User(Protocol):                                       # the real one is window.Terminal (task 7)
    def say(self, text: str) -> None
    def working(self, what: str, model: str) -> ContextManager[Callable[[int], None]]    # shows seconds; gives the tick
    def yes(self, title: str, text: str) -> bool
    def type(self, question: str) -> str | None             # None at the end of input, "" for Enter alone
@dataclass
class Job: number: int; folder: Path; state: dict[str, Any]
def new_job(project: Path, request: str) -> Job             # folders are ~/.llmjob/jobs/<number>
def load_job(number: int) -> Job
def only_one(name: str) -> ContextManager[Callable[[int], None]]     # "run" or "apply"; gives a function that notes the job's number
def run(relay: Relay, user: User, project: Path, request: str) -> Job
def approval(program: Program, now: Mapping[str, Value], blocked: Mapping[str, str]) -> str                     # report.py
def result(job: Job) -> str; def whole(job: Job) -> str     # after run; for show. Both read only the job's folder
```

`state.json`:

| Field | Holds |
|---|---|
| `project`, `request`, `step`, `why` | `step`: `prepare`, `material`, `examples`, `approve`, `code`, `review`, `done` |
| `result` | `null`, `draft`, `failed` |
| `now`, `blocked` | {number: text of the value}, {number: reason} on the old code |
| `drafts` | for each: `model`, `end`, `why` (`""` when it passed), `values` {number: {`text`, `why`}}, `todos` (added lines with TODO and the like, C ch. 4) |
| `used` | index of the draft that `show` shows: the one that passed, else the last one |
| `reviewed`, `doubts` | `yes`, `cut`, `no`; for each doubt `kind` (`doubt`, `open`), `expr`, `setup`, `now`, `draft`, `right`, `because`, `why` |
| `calls` | `step`, `model`, `in`, `out`, `seconds` |
| `applied` | `null`, `yes`, `undone` |

Next to it: `start.json` ({name: sha256} of **every** copied file, from the bytes that were copied), `criteria.json` (C ch. 5; only `files`, `new_names`, `prepare`, `examples`, `approved`), `answers/`, and for the used draft only `new/<path>` and `change.diff`. Written to a `.part` file and then moved. The copies are deleted when the job ends.

- [ ] **Step 1: failing tests of the way through the steps**, with a scripted relay and user, one small project:

| Case | Expected |
|---|---|
| first draft passes | 3 questions with `inkling` roles beside `pick`: examples, code, review; result `draft` |
| first draft fails a gate, second passes | the second model gets the **original** files and no word about the first draft |
| first answer cut | second model at once |
| both end with `length` | `failed`, "일을 나눠 주세요" |
| `=== END ===` missing although the model stopped by itself; `Refused` | that draft fails with its reason; second model |
| both fail, or there is no second model | `failed` with the reason, wanted and real value; no review is asked; `new/` stays empty |
| No, then "11개부터" | new examples with the last answer and these words; new window |
| No, then an empty line or the end of input | job ends, no code is asked for |
| `SPLIT` | the list is shown; job ends |
| no example differs from today, or none can be run | `Problem` before the window; no code is asked for |
| more than 2 files, a file that is not there, more than 4 examples, no `=== END ===` | `Problem` that says so |
| `pick` cut, unreadable or a `Problem` | the search alone chooses the files |
| the draft edits a third file and passes the other gates, window Yes / No | the same answer is used and the file is added / the draft fails and the second model writes |
| the same, but an example is wrong | no window; the draft fails |
| the preset changes between two steps | the next step asks the new model |
| review cut twice, or a `Problem` while it runs | the draft stays, with "리뷰가 끝나지 않았습니다" |
| no reviewer | draft with "리뷰하지 않았음"; no question |
| Ctrl+C in a step | "멈췄습니다", `result` stays null, no copy is left |

- [ ] **Step 2: failing tests of the gates.** What can be run is decided on the old code (`unusable`) and never again:
  - blocked there: not a gate, marked "눈으로 확인" with the reason
  - usable there, but on the draft an ImportError, `멈춤`, a refusal or two different values: **the draft fails**. A draft with a typo in an import must fail
  - a name in `new` gives `없음` now and is a gate for the draft
  - an added `TODO` is reported and is not a failure
- [ ] **Step 3: failing tests of a review** (V ch. 4): each doubt runs with the `PREPARE` of the approved examples on the old code and on the draft
  - the draft's value differs from RIGHT: under "의심" with 지금 (`없음` for a new name), 초안, the value the review wants, and the quote only when it stands in the request, else "근거를 확인하지 못함". An ImportError or `멈춤` of the draft alone is a doubt, too
  - same value: dropped
  - RIGHT not readable, a `why`, or an error of the kinds in `unusable` on **both** sides: one line under "돌려 보지 못한 의심"
- [ ] **Step 4: failing tests of the text:** both screens of V ch. 2 character for character for its example (with "작업 1"), built from a job's folder alone, after the copies are gone; columns line up with Hangul (`unicodedata.east_asian_width`); a value longer than 60 characters ends with "…" and is whole in `show`; `SETUP`, and `PREPARE` when it holds more than imports, stand below the table; the sentence "재 보니 이런 초안의 절반쯤은 예시에 없는 경우에서 틀렸습니다." is in every draft, also without doubts
- [ ] **Step 5: failing tests of `jobs`:** two processes: the second one gets a `Problem` with the number of the first, or "다른 창에서 작업을 시작하는 중" before there is one; after the first is killed the lock is free. (Tried: lock `run.lock` with `msvcrt.locking` and write the number into a second file; a locked file cannot be read. Empty that file when the lock is taken; make the job after it.) `~/.llmjob` can be moved with `LLMJOB_HOME`.
- [ ] **Step 6:** they fail
- [ ] **Step 7:** implement. First use of a project: show the path and version of the found Python, Enter takes it, another path is typed, the end of input ends the job; older than 3.8 is refused; kept in `~/.llmjob/projects.json` as `{path: {"python": …}}`. The hash of a third file comes from `start.json`, never from the user's folder.
- [ ] **Step 8:** they pass; ruff, ty. Stop.

### Task 7: The window, `apply`, `undo`, the commands

**Files:** create `llmjob/window.py`, `llmjob/putting.py`, `llmjob/cli.py`, `tests/test_window.py`, `tests/test_putting.py`, `tests/test_cli.py`

**Interfaces – produces:** `window.Terminal` (a `User`); `putting.apply(job, user) -> None`, `putting.undo(job, user) -> None`, `putting.recover() -> list[str]` (called first by every command; Korean lines about what was put back), `cli.main(argv: list[str]) -> int`

- [ ] **Step 1: failing tests of the window:** a real `MessageBoxW` that a thread answers by its title: Yes gives True, No gives False, `DM_GETDEFID` says No. A Yes less than 1 s after the window came up does not count and the window comes again: a typed "y" answers it (tried), and the user may be typing somewhere else. A window that cannot be shown (0) gives False. Input at its end gives None from `type`. Text of more than 10 rows shows the first 10 and the command that shows all; a row is cut at 80 characters, because the window has no scroll bar.
- [ ] **Step 2: failing tests of `apply`**
  - after Yes only the files of the draft change, byte for byte as in `new/`; after No nothing
  - refused, and nothing written: a file differs from the start (review focus 4) or is read-only, the job failed, is not finished or is applied already; each names the reason
  - the second file is locked (`CreateFileW` without sharing, as in R): the first one is back as it was
  - the process is killed (patched to call `os._exit`) between two files, before the state is written, and after it: the next command puts the first file back and says so, in the last case it only removes the mark; a file that the user has edited since is left alone and named; no `.part` file stays
  - **`recover` while another process applies** (a locked file is retried for 5 s): it does nothing
  - `applying.json` that cannot be read: named, no command fails because of it
  - Ctrl+C during the writing takes effect after it
  - `undo`: old bytes back; refused when a file was edited after `apply`; asks in a window too; killed half-way it is finished back to the applied state by the next command
  - CP949, CRLF, `한글 폴더\하위 폴더` (review focus 3)
  - other changed files in the project are only mentioned
- [ ] **Step 3:** they fail
- [ ] **Step 4:** implement. `MessageBoxW` flags `0x4 | 0x20 | 0x100 | 0x40000` (Yes/No, question, second button first, on top). Not `0x10000`, which takes the keyboard from another window.
  - `apply` and `undo` are one function that brings files from known old bytes to new bytes. Order: lock `apply` → compare with the known sha256 → window → read the bytes again, compare, keep exactly these in `before/` → mark `applying.json` (old and new sha256, `.part` names), flushed to the disk → for each file a `.part` file next to it and `os.replace`, retried for 5 s after Windows errors 5 and 32 → state → remove the mark. A failure takes back what was written.
  - `recover` takes the lock `apply` without waiting and does nothing when it is taken.
  - From the mark to its removal a handler only notes SIGINT; afterwards it is raised.
  - `cli.main`: 0, or 1 after a `Problem`. `run` **without text asks for the request**; that is the way for texts with `"`, `%` or `&`, which cmd changes (tried). `sys.stdout.reconfigure(errors="replace")`. An unexpected error prints one Korean sentence and the path of `error.txt` in the job's folder, or in `~/.llmjob` when there is no job yet.
- [ ] **Step 5:** they pass; ruff, ty. Stop.
- [ ] **Step 6: review of the code by Neon and Claude at the same time** (rules in the memory `neon-parallel-review.md`). Check every finding against the code before changing anything.

### Task 8: Real models, installation

**Files:** create `install.cmd`, `llmjob/install.py`, `README.md` (Korean, one page) in llmjob; `docs/research/harness/rehearse.py` in llmswitch

- [ ] **Step 1:** `rehearse.py`. Five small tasks of `data/small`: `621d078-b` and `dab9989-b` (both models were right with ready examples), `1b41951-a` (only Nemotron), `1d3e5c6-c` (only Inkling), `dab9989-c` (neither), each with a Korean request of one or two sentences as a user would write it. The project is `<commit>^` **without `tests/`** as a new git repository in `%TEMP%` (R `Task.old` holds the tests that came with the fix, so a model could read the answers). `LLMJOB_HOME` is a temporary folder, too. Its own relay in the same process on a free port with a temporary state, so the user's preset is not touched. The stand-in for the user says Yes to everything. `--dry` asks nobody.
  - Money: prices and ledger of R `model.py`; every answer is added to `spent.jsonl`; stops before `--max-cost` or the 16 dollars.
  - Prints per task: examples whose WANT the true fix also gives, examples that could be run, result, right by R `Job.grade`, doubts that are true, minutes, dollars.
- [ ] **Step 2:** `--dry`, then tell the user the expected amount (about 1 dollar), then run: three tasks with the roles of `inkling`, two with those of `nemotron`, `--max-cost 1.5`.
- [ ] **Step 3:** read every example and draft by eye. Fix faults of the program with a test each. Change a prompt only for a fault seen in two tasks or more, and note the change; five tasks prove nothing about rates.
- [ ] **Step 4:** `install.cmd` makes `.venv` next to it with `uv venv --no-python-downloads --python 3.14`, or `py -3.14 -m venv --without-pip .venv` when that fails, then starts `llmjob/install.py` with it. That writes `%USERPROFILE%\.local\bin\llmjob.cmd` (`@"<repo>\.venv\Scripts\python.exe" -E "<repo>" %*`, encoding `oem`), the folder in which `llm install` puts `llm`, and says what to do when it is not on the PATH. The PATH is not changed. Try it with the repository in a folder with a blank and Hangul, from cmd and PowerShell; delete the file afterwards.
- [ ] **Step 5:** `README.md`: what it does and does not, install (the new llmswitch first), the four commands with one example, `run` without text, the limits of V ch. 8 and of review focus 1, and the note for the five real jobs: for each one of "그대로 씀", "조금 고쳐 씀", "버림", the minutes, and whether it beat the usual tool.
- [ ] **Step 6:** results into `docs/research/2026-12-29-harness-experiments.md`, the spent amount into `docs/HANDOFF.md`. Stop, and show the user.

**After that the user decides** (V ch. 7): 2 or more of 5 real jobs used, and better than the usual tool, or llmjob ends here.

## Reviews of this plan

| Not taken | Why |
|---|---|
| No question about a third file, no `SPLIT`, no correction after No (Neon) | V shows them to the user; 5 of 47 stored answers changed a file outside the list, one of them was right |
| Stubs instead of the real window in tests (Neon) | the test with the real window found out what Enter does; it is one short module |
| No lock between two terminals (Neon) | an `apply` and a `recover` at the same time would damage files |
| A small smoke script instead of the rehearsal with grading (Neon) | whether examples written by a model are any good is the open question of phase 1 |
| "Python 3.8 to 3.11 do not report `sqlite3.connect`" (Neon) | tried: 3.8 and 3.9 do |

Cut after the reviews: new files, settings of the user for models and environment variables, the list of large folders, the order in the outline, changing the PATH.
