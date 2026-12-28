"""The skill that tells Hermes how to start worker CLIs."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path

import llmswitch
from llmswitch.config import ROLES
from llmswitch.install import apply as installer
from llmswitch.install import proc
from llmswitch.tools import hermes
from tests.fakes.fake_hermes import FakeCommands
from tests.helpers import example_config, temporary_home
from tests.test_tools_claude import SH

SKILL = Path(llmswitch.__file__).parent / "assets" / "hermes" / "delegate-cli" / "SKILL.md"
# Repeats its task and runs what stands in --allowedTools "Bash(...)".
WORKER = """\
#!/bin/sh
cat
while [ $# -gt 1 ]; do
  if [ "$1" = --allowedTools ]; then
    rule="${2#Bash(}"
    exec sh -c "${rule%)}"
  fi
  shift
done
exit 9
"""
STARTS = ("claude-local -p ", "omo -p ", "opencode run ", "omp -p ")


class TestSkillText(unittest.TestCase):
    def setUp(self) -> None:
        self.text = SKILL.read_text(encoding="utf-8")
        self.commands = [line.strip() for line in self.text.splitlines() if line.strip().startswith(STARTS)]

    def test_shows_each_of_the_four_commands(self) -> None:
        for start in STARTS:
            self.assertTrue([command for command in self.commands if command.startswith(start)], start)

    def test_role_names_in_commands_exist(self) -> None:
        for command in self.commands:
            with self.subTest(command=command):
                names = re.findall(r"--model (?:llmswitch/)?(\S+)|--agent (\S+)", command)
                self.assertEqual(len(names), 1)
                name = names[0][0] or names[0][1]
                # opencode selects an agent; its "reviewer" agent runs on the role "review".
                self.assertIn("review" if name == "reviewer" else name, ROLES)

    def test_tasks_come_from_a_file_and_answers_go_to_a_file(self) -> None:
        for command in self.commands:
            self.assertRegex(command, r' < "\$RUN/\w+\.md" > "\$RUN/\w+\.out" 2> "\$RUN/\w+\.err"')

    def test_verified_options(self) -> None:
        by_start = {start: [c for c in self.commands if c.startswith(start)] for start in STARTS}
        options = {
            "claude-local -p ": ("--output-format json", "--permission-mode acceptEdits", '--allowedTools "Bash('),
            "omo -p ": ("--model llmswitch/build",),
            "opencode run ": ("--agent build", "--format json", "--auto"),
            "omp -p ": ("--mode json", "--auto-approve", "--model llmswitch/build"),
        }
        for start, wanted in options.items():
            self.assertTrue(any(all(option in c for option in wanted) for c in by_start[start]), start)

    def test_rules_the_worker_depends_on(self) -> None:
        for wanted in ("background=true", "notify=true", "git worktree add", "git push", "exit code", "git diff"):
            self.assertIn(wanted, self.text)

    def step(self, number: int) -> str:
        """One numbered section, with line breaks as spaces."""
        return " ".join(re.split(r"^## \d+\. ", self.text, flags=re.MULTILINE)[number].split())

    def test_a_refused_extra_command_does_not_fail_a_finished_job(self) -> None:
        check = self.step(5)
        self.assertNotRegex(check, r"`permission_denials` is (?:also )?empty")
        self.assertRegex(check, r"`permission_denials`[^.]*not a failure")
        self.assertRegex(check, r"`is_error` is `false`")

    def test_long_files_are_written_in_parts(self) -> None:
        """An answer has a longest length, and a tool throws away a write that was cut there."""
        self.assertIn("300 lines", self.step(3))
        after = self.step(5)
        self.assertIn("`llm status`", after)
        self.assertRegex(after, r"cut\b.*\bsmaller parts")
        self.assertIn("`output`", after)

    def test_a_cut_answer_is_noticed_although_the_worker_ends_with_0(self) -> None:
        """Seen: omo ends with 0 and an empty worker.out, omp with 0 and "length" as its last stopReason."""
        after = self.step(5)
        self.assertRegex(after, r"exit code 0[^.]*omo[^.]*`worker\.out` empty")
        self.assertRegex(after, r"last `stopReason`[^.]*`length`")
        self.assertRegex(after, r"more than an hour[^.]*`llm status`")  # omo and omp repeat a cut write without end
        self.assertRegex(self.step(6), r"all events of type `text`")  # the last one may be the rest of a cut review

    def test_a_check_command_with_special_characters_goes_into_a_script(self) -> None:
        task = self.step(3)
        for wanted in ("quotes", "`$`", "parentheses", "`../run-<id>/check.sh`", "`sh ../run-<id>/check.sh`"):
            self.assertIn(wanted, task)
        self.assertIn('--allowedTools "Bash(<check command>)"', self.step(4))
        self.assertIn("`sh ../run-<id>/check.sh`", self.step(4))

    @unittest.skipUnless(SH, "needs sh")
    def test_steps_work_in_a_folder_with_spaces(self) -> None:
        """The commands of steps 3 and 4 as Hermes fills them in, with a worker that runs the one command it may run."""
        assert SH
        check = re.findall(r"`(sh [^`]*check\.sh)`", self.step(3))[0]
        head, *workers = re.findall(r"```sh\n(.*?)```", self.text.split("## 4. ")[1].split("## 5. ")[0], re.DOTALL)
        (worker,) = (command for command in workers if command.startswith("claude-local"))
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "my work folder"
            worktree, run, bin_folder = home / "wt-1", home / "run-1", home / "bin"
            for path in (worktree, run, bin_folder):
                path.mkdir(parents=True)
            (run / "task.md").write_text("Goal: x\n", encoding="utf-8", newline="\n")
            (run / "check.sh").write_text('set -e\npwd > "$(dirname "$0")/checked.txt"\n', "utf-8", newline="\n")
            (bin_folder / "claude-local").write_text(WORKER, encoding="utf-8", newline="\n")
            (bin_folder / "claude-local").chmod(0o755)
            command = head.replace("<one worker line from below>\n", worker)
            for name, value in (
                ("<check command>", check),
                ("<run folder>", run.as_posix()),
                ("<worktree folder>", worktree.as_posix()),
                ("<id>", "1"),
            ):
                command = command.replace(name, value)
            path = os.pathsep.join([str(bin_folder), os.environ["PATH"]])
            done = proc.run([SH, "-c", command], cwd=Path(folder), env={"PATH": path}, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((run / "worker.err").read_text("utf-8"), "")
            self.assertEqual((run / "exit.txt").read_text("utf-8").strip(), "0")
            self.assertEqual((run / "worker.out").read_text("utf-8"), "Goal: x\n")
            self.assertTrue((run / "checked.txt").read_text("utf-8").strip().endswith("wt-1"))

    def test_is_english_and_has_a_matching_name(self) -> None:
        self.assertRegex(self.text, r"\A---\nname: delegate-cli\ndescription: .+\n")
        self.assertIsNone(re.search(r"[가-힣]", self.text))


class TestSkillInstall(unittest.TestCase):
    def test_installed_next_to_the_hermes_settings_and_removed_again(self) -> None:
        with temporary_home() as home:
            run = FakeCommands(home / "hermes-home")
            installed = home / "hermes-home" / "skills" / "delegate-cli" / "SKILL.md"
            installer.apply(hermes.build(example_config(), home, run=run), run=run, say=lambda line: None)
            self.assertEqual(installed.read_bytes(), SKILL.read_bytes())
            installer.restore(run=run, say=lambda line: None)
            self.assertFalse((home / "hermes-home").exists())


if __name__ == "__main__":
    unittest.main()
