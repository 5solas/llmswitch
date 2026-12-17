"""The zip for a computer without internet: what gets in, what must not, and how it is installed there."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import tempfile
import unittest
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from llmswitch.contracts import ProcResult

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "make-offline-bundle.py"
_spec = importlib.util.spec_from_file_location("make_offline_bundle", SCRIPT)
assert _spec is not None and _spec.loader is not None
bundle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bundle)

EXAMPLE = '[providers.company]\napi_key_env = "LLMSWITCH_COMPANY_KEY"\n'
REQUIREMENTS = (
    "idna==3.22 \\\n    --hash=sha256:aa\ncolorama==0.4.6 ; sys_platform == 'win32' \\\n    --hash=sha256:bb\n"
)
KEY = "sk-do-not-copy-1234"


class FakeCommands:
    """Stands in for git and uv. ``tracked`` is what git lists; a download leaves one wheel."""

    def __init__(self, tracked: Sequence[str], fails: str = "") -> None:
        self.tracked = tracked
        self.fails = fails  # a word of the command that ends with an error
        self.commands: list[list[str]] = []
        self.requirements = ""

    def __call__(self, cmd: Sequence[str] | str, **options: Any) -> ProcResult:
        command = list(cmd)
        self.commands.append(command)
        if self.fails and self.fails in command:
            return ProcResult(command, 1, "", "no such package", 0.0)
        output = ""
        if command[:2] == ["git", "ls-files"]:
            output = "".join(name + "\0" for name in self.tracked)
        elif command[:2] == ["uv", "export"]:
            output = REQUIREMENTS
        elif "download" in command:
            locked = "--requirement" in command
            if locked:
                self.requirements = Path(command[command.index("--requirement") + 1]).read_text(encoding="utf-8")
            name = "idna-3.22-py3-none-any.whl" if locked else "setuptools-84.2.1-py3-none-any.whl"
            (Path(command[command.index("--dest") + 1]) / name).write_bytes(b"wheel")
        return ProcResult(command, 0, output, "", 0.0)

    def downloads(self) -> list[list[str]]:
        return [command for command in self.commands if "download" in command]


class BundleTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.root = self.base / "repository"
        self.out = self.base / "made" / "bundle.zip"
        self.write("config.example.toml", EXAMPLE)
        self.write("llmswitch/cli.py", "code")
        self.tracked = ["config.example.toml", "llmswitch/cli.py"]

    def write(self, name: str, text: str, base: Path | None = None) -> Path:
        path = (base or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def make(self, *options: str, fails: str = "", key: str = "") -> int:
        self.fake = FakeCommands(self.tracked, fails)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = bundle.main(
                ["--out", str(self.out), *options],
                root=self.root,
                run=self.fake,
                stored=lambda name: key if name == "LLMSWITCH_COMPANY_KEY" else "",
            )
        self.output = output.getvalue()
        return code

    def names(self) -> list[str]:
        with zipfile.ZipFile(self.out) as archive:
            return archive.namelist()

    def text(self, name: str) -> str:
        with zipfile.ZipFile(self.out) as archive:
            return archive.read(name).decode("utf-8-sig")

    def python_folder(self) -> Path:
        folder = self.base / "python314"
        for name in ("python.exe", "python314.dll", "Lib/json/decoder.py", "Lib/json/__pycache__/decoder.pyc"):
            self.write(name, "python", folder)
        return folder


class TestContent(BundleTest):
    def test_holds_the_repository_the_wheels_and_the_instructions(self) -> None:
        self.assertEqual(self.make(), 0, self.output)
        self.assertEqual(
            sorted(self.names()),
            [
                "llmswitch/OFFLINE-INSTALL.txt",
                "llmswitch/config.example.toml",
                "llmswitch/llmswitch/cli.py",
                "llmswitch/offline/wheels/idna-3.22-py3-none-any.whl",
                "llmswitch/offline/wheels/setuptools-84.2.1-py3-none-any.whl",
            ],
        )
        self.assertIn(str(self.out), self.output)

    def test_files_git_does_not_know_stay_out(self) -> None:
        self.write("config.toml", "private")
        self.write("notes/mine.txt", "private")
        self.assertEqual(self.make(), 0, self.output)
        self.assertFalse([name for name in self.names() if "config.toml" in name or "notes" in name])

    def test_private_files_stay_out_even_when_git_lists_them(self) -> None:
        private = [
            "config.toml",
            "Config.TOML",
            "old/config.toml",
            ".env",
            ".env.local",
            ".llmswitch/cache.sqlite3",
            ".llmswitch/backups/originals/0001.bin",
            "state.json",
            "cache.sqlite3-wal",
            "llmswitch.pid",
            "logs/20261217.jsonl",
            "relay.log",
            "relay.log.1",
            "server.key",
        ]
        for name in private:
            self.write(name, "private")
        self.tracked += private
        self.assertEqual(self.make(), 0, self.output)
        with zipfile.ZipFile(self.out) as archive:
            self.assertFalse([name for name in archive.namelist() if archive.read(name) == b"private"])
        for name in private:
            self.assertIn(name, self.output)

    def test_the_test_certificate_stays_out_and_is_not_called_private(self) -> None:
        certificate = "tests/fakes/localhost.pem"
        self.write(certificate, "test certificate")
        self.write("tests/fakes/fake_provider.py", "code")
        self.tracked += [certificate, "tests/fakes/fake_provider.py"]
        self.assertEqual(self.make(), 0, self.output)
        self.assertNotIn("llmswitch/" + certificate, self.names())
        self.assertIn("llmswitch/tests/fakes/fake_provider.py", self.names())
        mention = [line for line in self.output.splitlines() if certificate in line]
        self.assertEqual(len(mention), 1, self.output)
        self.assertIn("시험용 인증서", mention[0])
        self.assertNotIn("개인 파일", mention[0])

    def test_other_pem_files_stay_in(self) -> None:
        self.write("cacert.pem", "roots", self.python_folder() / "Lib" / "site-packages" / "certifi")
        self.tracked.append("docs/other.pem")
        self.write("docs/other.pem", "public")
        self.assertEqual(self.make("--python", str(self.python_folder())), 0, self.output)
        self.assertIn("llmswitch/offline/python/Lib/site-packages/certifi/cacert.pem", self.names())
        self.assertIn("llmswitch/docs/other.pem", self.names())

    def test_a_key_inside_a_file_stops_everything_and_is_not_shown(self) -> None:
        self.write("llmswitch/cli.py", "key = '%s'" % KEY)
        self.assertNotEqual(self.make(key=KEY), 0)
        self.assertFalse(self.out.exists())
        self.assertIn("llmswitch/cli.py", self.output)
        self.assertIn("LLMSWITCH_COMPANY_KEY", self.output)
        self.assertNotIn(KEY, self.output)

    def test_a_key_of_a_provider_that_only_the_own_config_names_is_found_too(self) -> None:
        self.write("config.example.toml", "")
        self.write("config.toml", EXAMPLE)
        self.write("llmswitch/cli.py", KEY)
        self.assertNotEqual(self.make(key=KEY), 0)
        self.assertFalse(self.out.exists())

    def assert_key_found(self, config: str | bytes, name: str = "config.toml") -> None:
        self.write("config.example.toml", "")
        path = self.write(name, "")
        if isinstance(config, bytes):
            path.write_bytes(config)
        else:
            path.write_text(config, encoding="utf-8")
        self.write("llmswitch/cli.py", KEY)
        self.assertNotEqual(self.make(key=KEY), 0, self.output)
        self.assertFalse(self.out.exists())
        self.assertNotIn(KEY, self.output)

    def test_a_variable_name_in_single_quotes_is_found(self) -> None:
        self.assert_key_found("[providers.company]\napi_key_env = 'LLMSWITCH_COMPANY_KEY'\n")

    def test_a_variable_name_in_an_inline_table_or_dotted_key_is_found(self) -> None:
        for config in (
            'providers.company = { api_key_env = "LLMSWITCH_COMPANY_KEY" }\n',
            "[providers]\ncompany = { 'api_key_env' = 'LLMSWITCH_COMPANY_KEY' }\n",
            'providers.company.api_key_env = "LLMSWITCH_COMPANY_KEY"\n',
            '[providers."my.company"]\n"api_key_env" = "LLMSWITCH_COMPANY_KEY"\n',
            '[providers.company]\napi_key_env = """LLMSWITCH_COMPANY_KEY"""\n',  # only tomllib reads this one
        ):
            with self.subTest(config=config):
                self.assert_key_found(config)

    def test_a_file_that_cannot_be_parsed_is_still_searched_with_both_quote_styles(self) -> None:
        for quote in ("'", '"'):
            with self.subTest(quote=quote):
                self.assert_key_found(
                    "broken = [\n[providers.company]\napi_key_env = %sLLMSWITCH_COMPANY_KEY%s\n" % (quote, quote)
                )

    def test_a_file_with_a_byte_order_mark_is_read(self) -> None:
        self.assert_key_found(b"\xef\xbb\xbf" + EXAMPLE.encode())
        self.assert_key_found(b"\xef\xbb\xbf" + b"x = [\n" + EXAMPLE.encode())

    def test_a_name_in_an_oddly_shaped_file_is_found(self) -> None:
        for config in (
            '[[providers]]\nname = "c"\napi_key_env = "LLMSWITCH_COMPANY_KEY"\n',
            '[provider.company]\napi_key_env = "LLMSWITCH_COMPANY_KEY"\n',
            '[providers.company.auth]\napi_key_env = "LLMSWITCH_COMPANY_KEY"\n',
            'api_key_env = "LLMSWITCH_COMPANY_KEY"\n',
            'providers = 3\napi_key_env = "LLMSWITCH_COMPANY_KEY"\n',
            b"\xff\xfe\x00bad \xc3(\n" + EXAMPLE.encode(),
            "[providers.company]\napi_key_env = 'LLMSWITCH_COMPANY_KEY'\n".encode("utf-16"),
            "[providers.company]\napi_key_env = 'LLMSWITCH_COMPANY_KEY'\n".encode("utf-16-le"),
            'x = [\nproviders.company = { api_key_env = "LLMSWITCH_COMPANY_KEY" }\n',
            'x = [\n"api_key_env" = "LLMSWITCH_COMPANY_KEY"\n',
        ):
            with self.subTest(config=config):
                self.assert_key_found(config)

    def test_a_file_with_no_usable_name_does_not_crash(self) -> None:
        for config in (
            b"providers = 3\n",
            b'[providers.company]\napi_key_env = 5\n[providers.other]\napi_key_env = ""\n',
            b"[providers]\ncompany = 1\n",
            b"\xff\xfe\x00bad \xc3(\n",
        ):
            with self.subTest(config=config):
                self.write("config.example.toml", "")
                self.write("config.toml", "").write_bytes(config)
                self.write("llmswitch/cli.py", KEY)
                code = self.make(key=KEY)
                self.assertNotIn("Traceback", self.output)
                self.assertNotIn(KEY, self.output)
                self.assertEqual(code, 0, self.output)

    def test_a_failed_command_leaves_the_old_bundle_alone(self) -> None:
        for word in ("ls-files", "export", "download"):
            with self.subTest(word=word):
                self.write("bundle.zip", "old", self.out.parent)
                self.assertNotEqual(self.make(fails=word), 0)
                self.assertIn("no such package", self.output)
                self.assertEqual([path.name for path in self.out.parent.iterdir()], ["bundle.zip"])
                self.assertEqual(self.out.read_text(encoding="utf-8"), "old")


class TestDownload(BundleTest):
    def test_asks_for_windows_wheels_of_python_3_14_with_the_hashes_of_the_lock_file(self) -> None:
        self.make()
        self.assertIn("--frozen", next(command for command in self.fake.commands if "export" in command))
        self.assertEqual(self.fake.requirements, REQUIREMENTS)
        locked, backend = self.fake.downloads()
        for command in (locked, backend):
            self.assertIn("--only-binary=:all:", command)
            self.assertEqual(command[command.index("--platform") + 1], "win_amd64")
            self.assertEqual(command[command.index("--python-version") + 1], "3.14")
        self.assertIn("--require-hashes", locked)
        self.assertEqual(backend[-1], "setuptools>=61")  # the build backend, which the lock file does not name


class TestTools(BundleTest):
    def test_uv_and_python_come_along_when_given(self) -> None:
        uv = self.write("tools/uv.exe", "uv", self.base)
        self.assertEqual(self.make("--uv", str(uv), "--python", str(self.python_folder())), 0, self.output)
        self.assertEqual(self.text("llmswitch/offline/uv.exe"), "uv")
        offline = {name for name in self.names() if name.startswith("llmswitch/offline/python/")}
        expected = {"python.exe", "python314.dll", "Lib/json/decoder.py"}
        self.assertEqual(offline, {"llmswitch/offline/python/" + name for name in expected})

    def test_the_path_of_python_exe_is_enough(self) -> None:
        self.assertEqual(self.make("--python", str(self.python_folder() / "python.exe")), 0, self.output)
        self.assertIn("llmswitch/offline/python/Lib/json/decoder.py", self.names())

    def test_refuses_what_would_not_run_at_the_company(self) -> None:
        self.write("scoop/uv.shim", "path", self.base)
        shim = self.write("scoop/uv.exe", "starts another uv.exe", self.base)
        environment = self.write("venv/Scripts/python.exe", "starts another python", self.base)
        older = self.write("python313/python.exe", "python", self.base)
        missing = self.base / "nowhere"
        for options in (
            ("--uv", str(shim)),
            ("--uv", str(missing)),
            ("--uv", str(older)),
            ("--python", str(environment)),
            ("--python", str(older.parent)),
            ("--python", str(missing)),
        ):
            with self.subTest(options=options):
                self.assertNotEqual(self.make(*options), 0)
                self.assertEqual(self.fake.commands, [])
                self.assertFalse(self.out.exists())


class TestInstructions(BundleTest):
    def commands(self) -> list[str]:
        """The lines of the instructions that are typed, which are the indented ones."""
        lines = self.text("llmswitch/OFFLINE-INSTALL.txt").splitlines()
        return [line.strip() for line in lines if line.startswith("    ")]

    def test_install_needs_no_network(self) -> None:
        uv = self.write("tools/uv.exe", "uv", self.base)
        self.make("--uv", str(uv), "--python", str(self.python_folder()))
        installing = [command for command in self.commands() if "uv" in command.split()[0]]
        self.assertEqual(len(installing), 2)
        for command in installing:
            self.assertIn("--offline", command)
            self.assertNotIn("http", command)
        self.assertIn(" venv ", installing[0])
        self.assertIn(" pip install ", installing[1])
        self.assertIn("--no-index", installing[1])
        # Everything these commands name is in the zip.
        named = re.findall(r"offline\\\S+", " ".join(installing))
        self.assertEqual({r"offline\uv.exe", r"offline\python\python.exe", r"offline\wheels"}, set(named))
        for path in named:
            inside = "llmswitch/" + path.replace("\\", "/")
            self.assertTrue([name for name in self.names() if name == inside or name.startswith(inside + "/")], path)

    def test_without_the_tools_it_names_those_of_the_computer(self) -> None:
        self.make()
        installing = [command for command in self.commands() if command.startswith("uv ")]
        self.assertEqual(len(installing), 2)
        self.assertIn("--python 3.14", installing[0])
        self.assertNotIn("offline\\uv.exe", self.text("llmswitch/OFFLINE-INSTALL.txt"))
        for command in installing:
            self.assertIn("--offline", command)

    def test_is_korean_and_opens_in_notepad(self) -> None:
        self.make()
        with zipfile.ZipFile(self.out) as archive:
            raw = archive.read("llmswitch/OFFLINE-INSTALL.txt")
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))
        self.assertRegex(raw.decode("utf-8-sig"), "[가-힣]")


class TestGuideMarks(unittest.TestCase):
    """The guide says that the marks 3 and 4 stand once for each of the three models."""

    def test_marks_stand_on_every_model(self) -> None:
        text = (Path(__file__).resolve().parent.parent / "config.example.toml").read_text(encoding="utf-8")
        for mark in ("\u2462", "\u2463"):
            self.assertEqual(3, len(re.findall("#.*%s" % mark, text, re.M)), mark)

    def test_guide_names_the_hermes_minimum(self) -> None:
        text = (Path(__file__).resolve().parent.parent / "docs" / "company-setup.md").read_text(encoding="utf-8")
        self.assertIn("84000", text)


if __name__ == "__main__":
    unittest.main()
