"""Planning, applying and restoring tool settings, in a temporary home and without any real command."""

from __future__ import annotations

import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from llmswitch.config import Config, data_dir
from llmswitch.contracts import HermesSetting, ProcResult
from llmswitch.errors import InstallError
from llmswitch.install import apply as installer
from llmswitch.install import files
from llmswitch.install.apply import KIND_FILE, KIND_HERMES, Change
from llmswitch.install.backup import create_backup
from llmswitch.install.originals import Originals
from tests.fakes.fake_hermes import FakeCommands
from tests.helpers import example_config, temporary_home

SECRET = "sk-live-do-not-show"


def tree(folder: Path) -> dict[str, bytes | None]:
    """Every file with its bytes and every folder below ``folder``, without llmswitch's own data."""
    found: dict[str, bytes | None] = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if not name.startswith(".llmswitch"):
            found[name] = path.read_bytes() if path.is_file() else None
    return found


def file_change(path: Path, content: bytes, *, tool: str = "omp", keys: tuple[str, ...] = ("a.b",)) -> Change:
    return Change(tool=tool, path=path, kind=KIND_FILE, keys=list(keys), content=content)


class InstallCase(unittest.TestCase):
    def setUp(self) -> None:
        context = temporary_home(PATH="")
        self.home = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.run_command = FakeCommands(self.home / "AppData" / "Local" / "hermes")
        self.said: list[str] = []

    def apply(self, *changes: Change) -> Path:
        return installer.apply(list(changes), run=self.run_command, say=self.said.append)

    def restore(self) -> list[Path]:
        return installer.restore(run=self.run_command, say=self.said.append)

    def hermes_change(self, *keys: str) -> Change:
        settings = [HermesSetting(key, "lead") for key in keys or ("model.default",)]
        return Change(
            tool="hermes",
            path=self.run_command.config,
            kind=KIND_HERMES,
            keys=[setting.key for setting in settings],
            settings=settings,
        )


class TestRestore(InstallCase):
    def test_two_installs_then_restore_gives_the_first_bytes_back(self) -> None:
        existing = self.home / ".omo" / "omo.jsonc"
        existing.parent.mkdir()
        existing.write_bytes(b"\xef\xbb\xbf// mine\r\n{}\r\n")
        before = tree(self.home)
        new = self.home / ".omp" / "agent" / "models.yml"

        self.apply(file_change(existing, b"one"), file_change(new, b"one"))
        second = self.apply(file_change(existing, b"two"), file_change(new, b"two"))
        self.assertEqual((existing.read_bytes(), new.read_bytes()), (b"two", b"two"))
        # The later install kept its own ordinary backup of what it replaced.
        self.assertIn(b"one", [path.read_bytes() for path in second.rglob("*") if path.is_file()])

        restored = self.restore()
        self.assertEqual(tree(self.home), before)
        self.assertCountEqual(restored, [existing, new])

    def test_a_file_first_touched_by_a_later_install_goes_back_too(self) -> None:
        first, later = self.home / "first.json", self.home / "later.json"
        first.write_bytes(b"first original")
        later.write_bytes(b"later original")
        self.apply(file_change(first, b"1"))
        self.apply(file_change(later, b"2"))
        self.restore()
        self.assertEqual((first.read_bytes(), later.read_bytes()), (b"first original", b"later original"))

    def test_folder_the_user_filled_meanwhile_stays(self) -> None:
        launcher = self.home / ".local" / "bin" / "llm"
        self.apply(file_change(launcher, b"x"))
        (launcher.parent / "other-tool").write_bytes(b"user")
        self.restore()
        self.assertEqual(tree(self.home), {".local": None, ".local/bin": None, ".local/bin/other-tool": b"user"})

    def test_record_is_cleared_so_the_next_install_stores_new_originals(self) -> None:
        path = self.home / "a.json"
        path.write_bytes(b"old")
        self.apply(file_change(path, b"1"))
        self.restore()
        path.write_bytes(b"newer original")
        self.apply(file_change(path, b"2"))
        self.restore()
        self.assertEqual(path.read_bytes(), b"newer original")
        self.assertEqual(self.restore(), [])
        self.assertIn("되돌릴", self.said[-1])

    def test_record_stays_until_everything_went_back(self) -> None:
        good, bad = self.home / "good.json", self.home / "bad.json"
        good.write_bytes(b"good")
        bad.write_bytes(b"bad")
        self.apply(file_change(good, b"1"), file_change(bad, b"1"))

        real = files.put

        def locked(path: Path, data: bytes | None) -> None:
            if path == bad:
                raise PermissionError(13, "in use", str(path))
            real(path, data)

        with mock.patch.object(files, "put", locked), self.assertRaises(InstallError) as caught:
            self.restore()
        self.assertIn(str(bad), str(caught.exception))
        self.assertEqual(good.read_bytes(), b"good")
        self.restore()
        self.assertEqual(bad.read_bytes(), b"bad")

    def test_version_the_user_edited_after_install_is_kept_and_named(self) -> None:
        edited, deleted = self.home / "edited.json", self.home / "deleted.json"
        edited.write_bytes(b"original")
        deleted.write_bytes(b"original")
        self.apply(file_change(edited, b"ours"), file_change(deleted, b"ours"))
        edited.write_bytes(b"edited by the user")
        deleted.unlink()
        self.restore()
        self.assertEqual((edited.read_bytes(), deleted.read_bytes()), (b"original", b"original"))
        text = "\n".join(self.said)
        self.assertIn(str(edited), text)
        self.assertNotIn(str(deleted), text)
        copies = [p for p in (data_dir() / "backups").rglob("edited.json") if p.read_bytes() == b"edited by the user"]
        self.assertEqual(len(copies), 1)
        kept_in = [folder for folder in copies[0].parents if folder.parent == data_dir() / "backups"][0]
        self.assertIn(str(kept_in), text)

    def copies_named(self, name: str, content: bytes) -> list[Path]:
        """The backup folders that hold ``content`` as ``name`` and that the user was told about."""
        text = "\n".join(self.said)
        root = data_dir() / "backups"
        folders = [root / p.relative_to(root).parts[0] for p in root.rglob(name) if p.read_bytes() == content]
        return [folder for folder in folders if str(folder) in text]

    def test_edit_kept_by_a_later_install_is_kept_and_named(self) -> None:
        path = self.home / "a.json"
        path.write_bytes(b"orig")
        self.apply(file_change(path, b"ours"))
        path.write_bytes(b"ours + USER EDIT")
        self.apply(file_change(path, b"ours 2 + USER EDIT"))
        self.apply(file_change(path, b"ours 3 + USER EDIT"))  # an install without a new edit does not forget it
        self.said.clear()
        self.restore()
        self.assertEqual(path.read_bytes(), b"orig")
        self.assertIn(str(path), "\n".join(self.said))
        kept = self.copies_named("a.json", b"ours 3 + USER EDIT")
        self.assertEqual(len(kept), 1)
        self.assertIn("edited-after-install", kept[0].name)

    def test_every_edit_a_later_install_overwrote_is_named(self) -> None:
        path, other = self.home / "a.json", self.home / "other.json"
        path.write_bytes(b"orig")
        self.apply(file_change(path, b"1"), file_change(other, b"1"))
        path.write_bytes(b"first edit")
        first = self.apply(file_change(path, b"2"), file_change(other, b"2"))
        path.write_bytes(b"second edit")
        second = self.apply(file_change(path, b"3"), file_change(other, b"3"))
        path.write_bytes(b"orig")  # put back by hand: the overwritten edits are still worth naming
        self.said.clear()
        self.restore()
        self.assertEqual(self.copies_named("a.json", b"first edit"), [first])
        self.assertEqual(self.copies_named("a.json", b"second edit"), [second])
        self.assertNotIn(str(other), "\n".join(self.said))

    def test_restore_removes_the_backups_of_the_installs(self) -> None:
        path, backups = self.home / "a.json", data_dir() / "backups"
        path.write_bytes(b"orig")
        self.apply(file_change(path, b"1"))
        self.apply(file_change(path, b"2"))
        self.restore()
        self.assertEqual(list(backups.iterdir()), [])

        self.apply(file_change(path, b"1"))
        path.write_bytes(b"edited")
        named = self.apply(file_change(path, b"2"))
        for _ in range(2):  # the user was told about this one, so the next restore leaves it alone too
            self.restore()
            self.assertEqual([folder for folder in backups.iterdir() if "edited" not in folder.name], [named])
            self.apply(file_change(path, b"1"))

    def test_failed_restore_keeps_the_backups(self) -> None:
        path = self.home / "a.json"
        path.write_bytes(b"orig")
        backup = self.apply(file_change(path, b"1"))
        with mock.patch.object(files, "put", side_effect=PermissionError(13, "in use")):
            self.assertRaises(InstallError, self.restore)
        self.assertTrue(backup.exists())

    def test_file_the_user_made_where_an_install_left_none_is_kept_and_named(self) -> None:
        made = self.run_command.config
        with mock.patch.object(installer, "_write"):  # an install that had nothing to write there
            self.apply(self.hermes_change())
        made.parent.mkdir(parents=True)
        made.write_bytes(b"MY_SETTING: 1\n")
        self.apply(self.hermes_change())
        self.said.clear()
        self.restore()
        self.assertFalse(made.exists())
        self.assertTrue(self.copies_named(made.name, b"MY_SETTING: 1\n"))

    def test_edit_before_a_failed_install_is_still_noticed(self) -> None:
        path = self.home / "a.json"
        self.apply(file_change(path, b"1"))
        path.write_bytes(b"edit")
        self.run_command.refuse = {"model.default"}
        with self.assertRaises(InstallError):
            self.apply(file_change(path, b"2"), self.hermes_change())
        self.apply(file_change(path, b"3"))
        self.said.clear()
        self.restore()
        self.assertTrue(self.copies_named("a.json", b"edit"))

    def test_original_put_back_before_a_later_install_is_no_edit(self) -> None:
        path = self.home / "a.json"
        path.write_bytes(b"orig")
        self.apply(file_change(path, b"1"))
        path.write_bytes(b"orig")
        self.apply(file_change(path, b"2"))
        self.said.clear()
        self.restore()
        self.assertEqual(self.said, [])

    def test_unedited_files_are_not_reported_as_edited(self) -> None:
        path = self.home / "a.json"
        self.apply(file_change(path, b"1"))
        self.apply(file_change(path, b"2"))
        self.said.clear()
        self.restore()
        self.assertNotIn(str(path), "\n".join(self.said))

    def test_damaged_original_stops_before_anything_is_touched(self) -> None:
        one, two = self.home / "one.json", self.home / "two.json"
        one.write_bytes(b"original one")
        two.write_bytes(b"original two")
        self.apply(file_change(one, b"1"), file_change(two, b"2"))
        for path in (data_dir() / "backups" / "originals").iterdir():
            if path.read_bytes() == b"original two":
                path.write_bytes(b"cut")
        with self.assertRaises(InstallError):
            self.restore()
        self.assertEqual((one.read_bytes(), two.read_bytes()), (b"1", b"2"))


class TestHermesFiles(InstallCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_command.folder.mkdir(parents=True)
        self.run_command.config.write_bytes(b"# my comment\r\nmodel:\r\n  default: mine\r\n")
        self.env_file = self.run_command.folder / ".env"
        self.env_file.write_bytes(("DEEPINFRA_API_KEY=%s\r\n" % SECRET).encode())

    def test_config_and_env_go_back_byte_for_byte(self) -> None:
        before = tree(self.home)
        self.run_command.writes_env = b"rewritten by hermes"
        self.apply(self.hermes_change())
        self.assertEqual(self.env_file.read_bytes(), b"rewritten by hermes")
        self.env_file.write_bytes(b"edited")
        self.run_command.writes_env = None
        self.apply(self.hermes_change())
        self.said.clear()
        self.restore()
        self.assertEqual(tree(self.home), before)
        self.assertIn(str(self.env_file), "\n".join(self.said))

    def copies_of_the_key(self) -> list[Path]:
        kept = [path for path in (data_dir() / "backups").rglob("*") if path.is_file()]
        return [path for path in kept if SECRET.encode() in path.read_bytes()]

    def test_env_that_hermes_left_alone_is_never_copied(self) -> None:
        for _ in range(2):
            self.apply(self.hermes_change())
            self.assertEqual(self.copies_of_the_key(), [])
        self.env_file.write_bytes(b"NEW_KEY=1\n")  # the user's, and none of our business
        self.restore()
        self.assertEqual(self.env_file.read_bytes(), b"NEW_KEY=1\n")
        self.assertNotIn(str(self.env_file), "\n".join(self.said))

    def test_env_that_a_later_install_changed_goes_back_to_what_it_was_then(self) -> None:
        self.apply(self.hermes_change())
        self.env_file.write_bytes(b"NEW_KEY=1\n")
        self.run_command.writes_env = b"rewritten by hermes"
        self.apply(self.hermes_change())
        self.restore()
        self.assertEqual(self.env_file.read_bytes(), b"NEW_KEY=1\n")

    def older_install(self) -> None:
        """What versions before this one left: .env was copied before every install."""
        paths = {self.run_command.config: "hermes", self.env_file: "hermes"}
        before = {path: files.read(path) for path in paths}
        originals = Originals.load()
        backup = create_backup(list(paths), data_dir() / "backups", label="install")
        originals.remember(before, paths)
        self.run_command.config.write_bytes(b"model: {default: lead}\n")
        originals.mark_installed(before, {path: files.read(path) for path in paths}, backup)

    def test_copy_of_env_from_an_older_install_goes_with_the_next_one(self) -> None:
        before = tree(self.home)
        self.older_install()
        self.assertEqual(len(self.copies_of_the_key()), 2)
        self.apply(self.hermes_change())
        self.assertEqual(self.copies_of_the_key(), [])
        self.restore()
        self.assertEqual(tree(self.home), before)

    def test_restore_after_an_older_install(self) -> None:
        config = self.run_command.config.read_bytes()
        self.older_install()
        self.env_file.write_bytes(b"NEW_KEY=1\n")  # the install had left it alone
        self.restore()
        self.assertEqual((self.run_command.config.read_bytes(), self.env_file.read_bytes()), (config, b"NEW_KEY=1\n"))
        self.assertEqual(self.copies_of_the_key(), [])

    def test_env_that_cannot_be_put_back_keeps_its_original(self) -> None:
        before = self.env_file.read_bytes()
        self.run_command.writes_env, self.run_command.refuse = b"rewritten by hermes", {"model.base_url"}
        real = files.put

        def put(path: Path, data: bytes | None) -> None:
            if path == self.env_file:
                raise PermissionError(13, "in use", str(path))
            real(path, data)

        with mock.patch.object(files, "put", put), self.assertRaises(InstallError) as caught:
            self.apply(self.hermes_change("model.default", "model.base_url"))
        self.assertIn(str(self.env_file), str(caught.exception))
        self.restore()
        self.assertEqual(self.env_file.read_bytes(), before)

    def test_settings_that_did_not_take_are_named_and_undone(self) -> None:
        before = tree(self.home)
        self.run_command.ignore = {"delegation.model"}
        with self.assertRaises(InstallError) as caught:
            self.apply(self.hermes_change("model.default", "delegation.model"))
        self.assertIn("delegation.model", str(caught.exception))
        self.assertNotIn("model.default", str(caught.exception))
        self.assertEqual(tree(self.home), before)

    def test_a_failed_read_back_is_tried_once_more(self) -> None:
        self.run_command.get_answers = {"delegation": [ProcResult([], None, "", "", 30.0, timed_out=True)]}
        self.apply(self.hermes_change("model.default", "delegation.model"))
        reads = [call[3] for call in self.run_command.calls if call[1:3] == ["config", "get"]]
        self.assertEqual(reads, ["model", "delegation", "delegation"])
        self.assertEqual(self.run_command.settings["delegation"]["model"], "lead")

    def test_a_read_back_that_fails_is_not_called_a_wrong_value(self) -> None:
        before = tree(self.home)
        for answer, reason in (
            (ProcResult([], None, "", "", 30.0, timed_out=True), "시간"),
            (ProcResult([], 3, "", "line 3: api_key: %s" % SECRET, 0.1), "3"),
            (ProcResult([], 0, "Loading %s...\n" % SECRET, "", 0.1), "알아볼 수 없는"),
            (ProcResult([], 0, "", "", 0.1), "알아볼 수 없는"),
            (ProcResult([], None, "", "", 0.0, error="access denied"), "실행"),
        ):
            with self.subTest(reason=reason):
                self.run_command.get_answers = {"delegation": [answer, answer]}
                with self.assertRaises(InstallError) as caught:
                    self.apply(self.hermes_change("model.default", "delegation.model"))
                message = str(caught.exception)
                self.assertIn("다시 읽지 못", message)
                self.assertIn(reason, message.partition("delegation")[2])
                self.assertIn("\n  hermes config get delegation --json", message)
                self.assertNotIn("반영되지 않은", message)
                self.assertNotIn(SECRET, message)
                self.assertEqual(tree(self.home), before)

    def test_a_wrong_value_and_a_failed_read_back_are_both_named(self) -> None:
        failed = ProcResult([], 1, "", "boom", 0.1)
        self.run_command.get_answers = {"delegation": [failed, failed]}
        self.run_command.ignore = {"model.default"}
        with self.assertRaises(InstallError) as caught:
            self.apply(self.hermes_change("model.default", "delegation.model"))
        first, _, second = str(caught.exception).partition("다시 읽지 못")
        self.assertIn("model.default", first)
        self.assertNotIn("delegation.model", first)
        self.assertIn("delegation", second)

    def test_a_section_that_was_never_written_is_a_wrong_value(self) -> None:
        self.run_command.ignore = {"delegation.model"}
        with self.assertRaises(InstallError) as caught:
            self.apply(self.hermes_change("delegation.model"))
        self.assertIn("반영되지 않은", str(caught.exception))
        self.assertEqual(sum(call[1:3] == ["config", "get"] for call in self.run_command.calls), 1)

    def test_failure_in_the_middle_undoes_this_run_only(self) -> None:
        other, untouched = self.home / ".omo" / "agent" / "models.json", self.home / "later.json"
        self.apply(file_change(other, b"first install"))
        between = tree(self.home)
        self.run_command.refuse = {"model.base_url"}
        with self.assertRaises(InstallError) as caught:
            self.apply(
                file_change(other, b"second install"),
                self.hermes_change("model.default", "model.base_url"),
                file_change(untouched, b"x"),
            )
        self.assertEqual(tree(self.home), between)
        message = str(caught.exception)
        self.assertIn("model.base_url", message)
        self.assertIn("되돌렸습니다", message)
        self.assertNotIn("sk-secret-in-file", message)  # hermes quotes lines of the settings file

        # The failed run left no original behind: what the user writes now is what restore gives back.
        self.run_command.config.write_bytes(b"model: {}\n")
        self.run_command.refuse = set()
        self.apply(self.hermes_change())
        self.restore()
        self.assertEqual(self.run_command.config.read_bytes(), b"model: {}\n")
        self.assertFalse(other.exists())

    def test_ctrl_c_undoes_the_run(self) -> None:
        before = tree(self.home)
        self.run_command.interrupt = {"model.base_url"}
        with self.assertRaises(KeyboardInterrupt):
            self.apply(
                file_change(self.home / "new" / "a.json", b"x"), self.hermes_change("model.default", "model.base_url")
            )
        self.assertEqual(tree(self.home), before)
        self.assertIn("되돌렸습니다", "\n".join(self.said))

    def test_undo_that_fails_names_the_file_and_keeps_its_original(self) -> None:
        locked = self.home / "locked.json"
        locked.write_bytes(b"original")
        self.run_command.refuse = {"model.default"}
        real = files.put

        def put(path: Path, data: bytes | None) -> None:
            if data == b"original":
                raise PermissionError(13, "in use", str(path))
            real(path, data)

        with mock.patch.object(files, "put", put), self.assertRaises(InstallError) as caught:
            self.apply(file_change(locked, b"x"), self.hermes_change())
        self.assertIn(str(locked), str(caught.exception))
        self.assertIn("llm restore", str(caught.exception))
        self.restore()
        self.assertEqual(locked.read_bytes(), b"original")

    def test_no_message_or_record_shows_a_key(self) -> None:
        self.apply(self.hermes_change())
        self.restore()
        index = data_dir() / "backups" / "originals" / "index.json"
        self.apply(self.hermes_change())
        self.assertNotIn(SECRET, "\n".join(self.said) + index.read_text(encoding="utf-8"))


class TestGuards(InstallCase):
    def test_nothing_under_dot_claude_is_ever_written(self) -> None:
        (self.home / ".claude").mkdir()
        ok = self.home / "ok.json"
        for path in (self.home / ".claude" / "settings.json", self.home / "x" / ".." / ".claude" / "settings.json"):
            with self.subTest(path=path), self.assertRaises(InstallError):
                self.apply(file_change(ok, b"x"), file_change(path, b"x"))
        self.assertEqual(tree(self.home), {".claude": None})

    def test_folder_in_the_place_of_a_file_stops_before_writing(self) -> None:
        (self.home / "taken").mkdir()
        with self.assertRaises(InstallError):
            self.apply(file_change(self.home / "ok.json", b"x"), file_change(self.home / "taken", b"x"))
        self.assertEqual(tree(self.home), {"taken": None})

    def test_unreadable_record_stops_the_install(self) -> None:
        path = self.home / "a.json"
        self.apply(file_change(path, b"1"))
        (data_dir() / "backups" / "originals" / "index.json").write_bytes(b"{broken")
        with self.assertRaises(InstallError):
            self.apply(file_change(path, b"2"))
        self.assertEqual(path.read_bytes(), b"1")

    @unittest.skipUnless(os.name == "nt", "file names differ only in case on Windows")
    def test_same_file_in_other_spelling_has_one_original(self) -> None:
        path = self.home / "Settings.json"
        path.write_bytes(b"original")
        self.apply(file_change(path, b"1"))
        self.apply(file_change(self.home / "SETTINGS.JSON", b"2"))
        self.restore()
        self.assertEqual(path.read_bytes(), b"original")


class TestOpencodeService(InstallCase):
    def service_calls(self) -> list[str]:
        return [argv[2] for argv in self.run_command.calls if argv[:2] == ["opencode", "service"]]

    def test_restarted_after_install_and_restore_only_when_running(self) -> None:
        change = file_change(self.home / "opencode.json", b"{}", tool="opencode")
        for status, expected in (("http://127.0.0.1:28894\n", ["status", "restart"]), ("stopped\n", ["status"])):
            with self.subTest(status=status):
                self.run_command.opencode_status = status
                self.run_command.calls.clear()
                self.apply(change)
                self.assertEqual(self.service_calls(), expected)
                self.run_command.calls.clear()
                self.restore()
                self.assertEqual(self.service_calls(), expected)

    def test_other_tools_and_a_missing_opencode_cause_no_trouble(self) -> None:
        self.run_command.opencode_status = "http://127.0.0.1:28894\n"
        self.apply(file_change(self.home / "a.json", b"{}"))
        self.assertEqual(self.service_calls(), [])
        self.run_command.opencode_status = None
        self.said.clear()
        self.apply(file_change(self.home / "opencode.json", b"{}", tool="opencode"))
        self.assertNotIn("opencode", "\n".join(self.said))


class TestPlan(InstallCase):
    def setUp(self) -> None:
        super().setUp()
        modules = {}
        for name in ("omo", "opencode", "omp"):
            module = types.ModuleType("llmswitch.tools." + name)
            vars(module)["build"] = self.build_for(name)
            modules[module.__name__] = module
        patcher = mock.patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def build_for(name: str):
        def build(cfg: Config, home: Path) -> list[Change]:
            return [
                Change(
                    tool=name,
                    path=home / name / "settings.json",
                    kind=KIND_FILE,
                    keys=["%s.model" % name],
                    content=b'{"model": "VALUE-NOT-SHOWN"}',
                    notes=["%s 알림" % name],
                )
            ]

        return build

    def plan(self) -> list[Change]:
        return installer.plan(example_config(), run=self.run_command)

    def test_covers_every_tool_in_order(self) -> None:
        tools = [change.tool for change in self.plan()]
        self.assertEqual(list(dict.fromkeys(tools)), ["hermes", "omo", "opencode", "omp", "claude", "llm"])

    def test_dry_run_writes_nothing_and_shows_names_only(self) -> None:
        self.run_command.folder.mkdir(parents=True)
        self.run_command.config.write_text("model:\n  api_key: %s\n" % SECRET, encoding="utf-8")
        before = tree(self.home)
        text = installer.describe(self.plan())
        self.assertEqual(tree(self.home), before)
        self.assertFalse(data_dir().exists())
        self.assertFalse([argv for argv in self.run_command.calls if argv[2] in ("set", "unset")])
        for shown in ("omo.model", "model.base_url", "model.key_env", "ANTHROPIC_BASE_URL", "omp 알림"):
            self.assertIn(shown, text)
        for hidden in ("VALUE-NOT-SHOWN", SECRET, "http://127.0.0.1:8791"):
            self.assertNotIn(hidden, text)

    def test_says_which_files_are_new_changed_or_equal(self) -> None:
        for name, content in (("omo", b"old"), ("opencode", b'{"model": "VALUE-NOT-SHOWN"}')):
            (self.home / name).mkdir()
            (self.home / name / "settings.json").write_bytes(content)
        heads = {
            change.tool: installer.describe([change]).splitlines()[0]
            for change in self.plan()
            if change.tool in ("omo", "opencode", "omp")
        }
        self.assertIn("바꿈", heads["omo"])
        self.assertIn("그대로", heads["opencode"])
        self.assertIn("새로 만듦", heads["omp"])

    def test_tells_when_llmmanager_made_the_file(self) -> None:
        (self.home / "omo").mkdir()
        (self.home / "omo" / "settings.json").write_bytes(b"// llmmanager-fingerprint: 0123456789abcdef\n{}")
        noted = [change.tool for change in self.plan() if any("llmmanager" in note for note in change.notes)]
        self.assertEqual(noted, ["omo"])

    def test_whole_install_and_restore(self) -> None:
        self.run_command.folder.mkdir(parents=True)
        self.run_command.config.write_bytes(b"model:\r\n  default: mine\r\n")
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_bytes(b"{}")
        before = tree(self.home)
        with mock.patch.dict(os.environ, {"DEEPINFRA_API_KEY": SECRET, "LLMSWITCH_COMPANY_KEY": SECRET}):
            self.apply(*self.plan())
            self.apply(*self.plan())
        after = tree(self.home)
        for name in (".local/bin/claude-local.cmd", "AppData/Local/hermes/skills/delegate-cli/SKILL.md"):
            self.assertIn(name, after)
        self.assertEqual(after[".claude/settings.json"], b"{}")
        self.assertEqual([name for name in after if name.startswith(".claude/")], [".claude/settings.json"])
        self.assertFalse([name for name, data in after.items() if data and SECRET.encode() in data])
        self.restore()
        self.assertEqual(tree(self.home), before)

    def test_install_goes_on_without_hermes(self) -> None:
        self.run_command.hermes_missing = True
        plan = self.plan()
        self.assertIn("Hermes", installer.describe(plan))
        self.assertIn("건너", installer.describe(plan))
        self.apply(*plan)
        self.assertFalse(self.run_command.folder.exists())
        self.assertTrue((self.home / "omo" / "settings.json").is_file())


class TestRecord(InstallCase):
    def test_index_is_plain_json_with_hashes_only(self) -> None:
        path = self.home / "a.json"
        path.write_bytes(SECRET.encode())
        self.apply(file_change(path, b"1"))
        index = data_dir() / "backups" / "originals" / "index.json"
        data = json.loads(index.read_text(encoding="utf-8"))
        self.assertEqual([entry["path"] for entry in data["entries"]], [str(path)])
        self.assertNotIn(SECRET, index.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
