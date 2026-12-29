"""Запуск из корня репозитория: python -m unittest discover -s tests -v."""

import hashlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import install


RULES = "# Правила\n\n## Работа\n\nПроверяй результат.\n".encode()
NEXT = RULES.replace(b"# ", b"# v2 ", 1)
SCRIPT = Path(install.__file__).resolve()


def fingerprint(data):
    return (hashlib.sha256(data).hexdigest() + "\n").encode()


class Response(io.BytesIO):
    def __init__(self, data, status=200, url=install.URL, length=None):
        super().__init__(data)
        self.status = status
        self.url = url
        self.headers = {} if length is None else {"Content-Length": str(length)}

    def geturl(self):
        return self.url


class InstallerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "Тест Codex"
        self.target = self.home / "AGENTS.md"
        self.state = self.home / ".codex-rules.sha256"
        self.backups = self.home / "codex-rules-backups"
        self.local = self.root / "global" / "AGENTS.md"
        self.local.parent.mkdir()
        self.local.write_bytes(RULES)
        self.script = self.root / "install.py"
        self.script.write_bytes(SCRIPT.read_bytes())

    def cli(self, expected, *args):
        env = dict(os.environ, CODEX_HOME=str(self.home), PYTHONUTF8="1")
        result = subprocess.run(
            [sys.executable, "-B", str(self.script), "--local", *args],
            cwd=self.root, env=env, encoding="utf-8", capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def snapshot(self):
        return {p.relative_to(self.home): p.read_bytes() if p.is_file() else None
                for p in self.home.rglob("*")}

    def test_repository_rules_install_offline(self):
        self.script = SCRIPT
        expected = (SCRIPT.parent / "global" / "AGENTS.md").read_bytes()
        self.cli(1, "--check")
        self.cli(0)
        self.assertEqual(self.target.read_bytes(), expected)
        self.assertEqual(self.state.read_bytes(), fingerprint(expected))
        self.cli(0, "--check")

    def test_check_and_diff_never_create_home(self):
        self.cli(1, "--check")
        self.assertIn("+## Работа", self.cli(1, "--diff").stdout)
        self.assertFalse(self.home.exists())

    def test_install_and_repeat(self):
        self.cli(0)
        self.assertEqual(self.target.read_bytes(), RULES)
        self.assertEqual(self.state.read_bytes(), fingerprint(RULES))
        before = self.snapshot()
        self.cli(0, "--check")
        self.cli(0, "--diff")
        self.cli(0)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.backups.exists())

    def test_update_and_backup(self):
        self.cli(0)
        self.local.write_bytes(NEXT)
        before = self.snapshot()
        self.cli(1, "--check")
        diff = self.cli(1, "--diff").stdout
        self.assertIn("-# Правила", diff)
        self.assertIn("+# v2 Правила", diff)
        self.assertEqual(self.snapshot(), before)
        self.cli(0)
        self.assertEqual(self.target.read_bytes(), NEXT)
        self.assertEqual(self.state.read_bytes(), fingerprint(NEXT))
        self.assertEqual([p.read_bytes() for p in self.backups.iterdir()], [RULES])

    def test_empty_untracked_file_is_protected(self):
        self.home.mkdir()
        self.target.touch()
        self.cli(2, "--check")
        self.cli(2)
        self.assertEqual(self.target.read_bytes(), b"")
        self.assertFalse(self.state.exists())
        self.cli(0, "--force")
        self.assertEqual([p.read_bytes() for p in self.backups.iterdir()], [b""])

    def test_local_edits_need_explicit_force(self):
        self.cli(0)
        self.target.write_bytes(b"edited")
        before = self.snapshot()
        for args in [(), ("--f",), ("--check",), ("--check", "--force"), ("--diff", "--force")]:
            with self.subTest(args=args):
                self.cli(2, *args)
        self.assertIn("-edited", self.cli(2, "--diff").stdout)
        self.assertEqual(self.snapshot(), before)
        self.cli(0, "--force")
        self.assertEqual([p.read_bytes() for p in self.backups.iterdir()], [b"edited"])

    def test_missing_and_invalid_checksum(self):
        self.home.mkdir()
        self.target.write_bytes(RULES)
        original = self.target.stat().st_mtime_ns
        for saved in (None, b"wrong\n", b""):
            with self.subTest(saved=saved):
                if saved is not None:
                    self.state.write_bytes(saved)
                before = self.snapshot()
                self.cli(1, "--check")
                self.assertEqual(self.snapshot(), before)
                self.cli(0)
                self.assertEqual(self.state.read_bytes(), fingerprint(RULES))
                self.assertEqual(self.target.stat().st_mtime_ns, original)
        self.assertFalse(self.backups.exists())

    def test_diff_escapes_control_characters(self):
        self.home.mkdir()
        self.target.write_bytes(b"edited\x1b[2J\n")
        output = self.cli(2, "--diff").stdout
        self.assertNotIn("\x1b", output)
        self.assertIn(r"\x1b", output)

    def test_changed_rules_and_invalid_checksum_need_force(self):
        self.cli(0)
        self.local.write_bytes(NEXT)
        self.state.write_bytes(b"invalid")
        before = self.snapshot()
        self.cli(2)
        self.assertEqual(self.snapshot(), before)

    def test_managed_paths_must_be_regular_files(self):
        self.home.mkdir()
        for path in (self.target, self.state):
            with self.subTest(path=path):
                path.mkdir()
                before = self.snapshot()
                self.cli(2, "--force")
                self.assertEqual(self.snapshot(), before)
                path.rmdir()

    def test_override_warning(self):
        self.home.mkdir()
        override = self.home / "AGENTS.override.md"
        override.write_bytes(b"override")
        self.assertIn(override.name, self.cli(0).stderr)
        self.assertEqual(override.read_bytes(), b"override")

    def test_bad_source_cannot_be_forced(self):
        self.cli(0)
        before = self.snapshot()
        for data in (b"", b"\xff", b"<html>error</html>", b"# {{template}}\n## x",
                     RULES + b"\0", RULES + b"x" * install.LIMIT):
            with self.subTest(size=len(data)):
                self.local.write_bytes(data)
                self.cli(2, "--force")
                self.assertEqual(self.snapshot(), before)

    def test_crlf_and_bom(self):
        self.cli(0)
        self.local.write_bytes(RULES.replace(b"\n", b"\r\n"))
        self.assertIn("CRLF", self.cli(1, "--diff").stdout)
        data = b"\xef\xbb\xbf" + self.local.read_bytes()
        self.local.write_bytes(data)
        self.cli(0)
        self.assertEqual(self.target.read_bytes(), data)

    def test_http_success(self):
        for length in (len(RULES), None):
            with patch.object(install, "urlopen", return_value=Response(RULES, length=length)) as get:
                self.assertEqual(install.get_rules(False), RULES)
                get.assert_called_once_with(install.URL, timeout=20)

    def test_http_failures_do_not_modify_files(self):
        self.cli(0)
        before = self.snapshot()
        for options in ({"status": 206}, {"url": "https://example.invalid/"},
                        {"length": 1}, {"length": "invalid"}):
            with self.subTest(options=options), patch.object(
                install, "urlopen", return_value=Response(NEXT, **options)
            ), self.assertRaises(ValueError):
                install.get_rules(False)
        with patch.object(install, "urlopen", side_effect=TimeoutError("timeout")), \
                patch.dict(os.environ, CODEX_HOME=str(self.home)), \
                patch.object(sys, "argv", ["install.py"]), redirect_stderr(io.StringIO()):
            self.assertEqual(install.main(), 2)
        self.assertEqual(self.snapshot(), before)

    def test_local_never_uses_network(self):
        with patch.object(install, "LOCAL", self.local), patch.object(install, "urlopen") as get:
            self.assertEqual(install.get_rules(True), RULES)
            get.assert_not_called()

    def test_backup_failure_preserves_rules(self):
        self.cli(0)
        self.local.write_bytes(NEXT)
        self.backups.touch()
        before = self.snapshot()
        self.cli(2)
        self.assertEqual(self.snapshot(), before)

    def test_staging_failure_cleans_temp_files(self):
        self.cli(0)
        before = self.snapshot()
        with patch.object(install.os, "fsync", side_effect=[None, OSError("disk full")]):
            with self.assertRaises(OSError):
                install.install(self.home, NEXT)
        self.assertEqual(self.snapshot(), before)

    def test_parallel_edit_is_preserved(self):
        self.cli(0)
        for path in (self.target, self.state):
            with self.subTest(path=path):
                self.target.write_bytes(RULES)
                self.state.write_bytes(fingerprint(RULES))
                with patch.object(install, "backup", side_effect=lambda *_: path.write_bytes(b"edit")):
                    with self.assertRaises(ValueError):
                        install.install(self.home, NEXT)
                self.assertEqual(path.read_bytes(), b"edit")
                self.assertNotEqual(self.target.read_bytes(), NEXT)

    def test_partial_update_can_recover_without_force(self):
        self.cli(0)
        replace = os.replace

        def fail_on_state(src, dst):
            if dst == self.state:
                raise PermissionError("busy")
            replace(src, dst)

        with patch.object(install.os, "replace", side_effect=fail_on_state), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "без --force"):
                install.install(self.home, NEXT)
        self.assertEqual(self.target.read_bytes(), NEXT)
        self.assertEqual(self.state.read_bytes(), fingerprint(RULES))
        self.local.write_bytes(NEXT)
        self.cli(1, "--check")
        self.cli(0)
        self.cli(0, "--check")
        self.assertEqual(self.state.read_bytes(), fingerprint(NEXT))
        self.assertEqual([p.read_bytes() for p in self.backups.iterdir()], [RULES])

    def test_link_detection(self):
        info = os.stat_result((0o120777,) + (0,) * 9)
        self.assertTrue(install.is_redirect(info))
        if os.name == "nt":
            from types import SimpleNamespace
            info = SimpleNamespace(st_mode=0o040755, st_file_attributes=0x400)
            self.assertTrue(install.is_redirect(info))


if __name__ == "__main__":
    unittest.main()
