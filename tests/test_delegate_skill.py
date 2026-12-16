"""The skill that tells Hermes how to start worker CLIs."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import llmswitch
from llmswitch.config import ROLES
from llmswitch.install import apply as installer
from llmswitch.tools import hermes
from tests.fakes.fake_hermes import FakeCommands
from tests.helpers import example_config, temporary_home

SKILL = Path(llmswitch.__file__).parent / "assets" / "hermes" / "delegate-cli" / "SKILL.md"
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

    def test_a_check_command_with_special_characters_goes_into_a_script(self) -> None:
        task = self.step(3)
        for wanted in ("quotes", "`$`", "parentheses", "`../run-<id>/check.sh`", "`sh <run folder>/check.sh`"):
            self.assertIn(wanted, task)
        self.assertIn('--allowedTools "Bash(<check command>)"', self.step(4))
        self.assertIn("`sh <run folder>/check.sh`", self.step(4))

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
