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

    def cli(self, expected, *args, encoding="utf-8"):
        env = dict(os.environ, CODEX_HOME=str(self.home), PYTHONUTF8="1",
                   PYTHONIOENCODING=encoding)
        if not {"--list-backups", "--restore", "--local"}.intersection(args):
            args = ("--local", *args)
        result = subprocess.run(
            [sys.executable, "-B", str(self.script), *args],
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
                patch.object(os, "environ", dict(os.environ, CODEX_HOME=str(self.home))), \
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

    def test_redirected_cp1252_does_not_report_false_failure(self):
        self.cli(0, "--local", encoding="cp1252")
        self.assertEqual(self.target.read_bytes(), RULES)
        self.assertEqual(self.state.read_bytes(), fingerprint(RULES))
        self.assertIn("совпадают", self.cli(0, "--local", "--check", encoding="cp1252").stdout)
        self.local.write_bytes(NEXT)
        self.assertIn("Правила", self.cli(1, "--local", "--diff", encoding="cp1252").stdout)

    def test_reject_unfinished_sections_conflicts_and_template(self):
        template = (SCRIPT.parent / "templates/project/AGENTS.md").read_bytes()
        bad = [
            b"# Renamed\n" + template.split(b"\n", 1)[1],
            b"# T\n## A\n## B\nText", b"# T\n## A\n<!-- empty -->",
            b"# T\n## A\n<!--\ncomment\n-->", RULES + b"<!-- unfinished",
            b"# T\n## A\nText\n## B\n", b"# T\n## A\nText\n# Other",
            RULES + b"\n<<<<<<< HEAD", RULES + b"\n=======", RULES + b"\n>>>>>>> next",
            RULES + b"\n- {{field}}", RULES + b"\n~~~\ntext",
        ]
        for data in bad:
            with self.subTest(sample=data[:28]), self.assertRaises(ValueError):
                install.validate_rules(data)

    def test_markdown_examples_are_allowed(self):
        install.validate_rules(RULES + b"\n`{{name}}`\n```text\n<<<<<<< HEAD\n{{test}}\n```\n")
        install.validate_rules(RULES + b"\n~~~\n=======\n~~~\n")

    def test_list_and_missing_copy_do_not_create_profile(self):
        self.cli(0, "--list-backups")
        self.cli(2, "--restore", "latest")
        self.assertFalse(self.home.exists())

    def test_restore_preview_preserves_files_and_restores_managed_state(self):
        self.cli(0)
        self.local.write_bytes(NEXT)
        self.cli(0)
        before = self.snapshot()
        name = next(self.backups.iterdir()).name
        self.assertIn(name, self.cli(0, "--list-backups").stdout)
        self.cli(1, "--restore", name, "--check")
        self.assertIn("+# Правила", self.cli(1, "--restore", "latest", "--diff").stdout)
        self.assertEqual(self.snapshot(), before)
        self.cli(0, "--restore", "latest")
        self.assertEqual(self.target.read_bytes(), RULES)
        self.assertEqual(self.state.read_bytes(), fingerprint(RULES))
        self.assertCountEqual([p.read_bytes() for p in self.backups.iterdir()], [RULES, NEXT])
        self.cli(0, "--restore", name)
        self.assertEqual(len(list(self.backups.iterdir())), 2)
        self.cli(1, "--check")
        self.cli(0)
        self.assertEqual(self.target.read_bytes(), NEXT)

    def test_restore_protects_current_edits_and_backs_them_up(self):
        self.cli(0)
        self.local.write_bytes(NEXT)
        self.cli(0)
        self.target.write_bytes(b"new local edits")
        before = self.snapshot()
        self.cli(2, "--restore", "latest")
        self.assertEqual(self.snapshot(), before)
        self.cli(0, "--restore", "latest", "--force")
        self.assertEqual(self.target.read_bytes(), RULES)
        self.assertIn(b"new local edits", [p.read_bytes() for p in self.backups.iterdir()])

    def test_restore_local_and_empty_files_stay_protected(self):
        self.home.mkdir()
        for content in (b"", b"my own rules\r\n"):
            with self.subTest(content=content):
                self.target.write_bytes(content)
                self.cli(0, "--force")
                name = next(p.name for p in self.backups.iterdir() if p.read_bytes() == content)
                self.cli(0, "--restore", name)
                self.assertEqual(self.target.read_bytes(), content)
                self.assertNotEqual(self.state.read_bytes(), fingerprint(content))
                self.cli(2)
                self.assertEqual(self.target.read_bytes(), content)

    def test_legacy_restore_is_local(self):
        self.backups.mkdir(parents=True)
        old = self.backups / "AGENTS-20261229-064522-nbsql32y.md"
        old.write_bytes(b"My old rules")
        self.assertIn(old.name, self.cli(0, "--list-backups").stdout)
        result = self.cli(0, "--restore", old.name)
        self.assertIn("без контрольной суммы", result.stderr)
        self.cli(2)
        self.assertEqual(self.target.read_bytes(), old.read_bytes())

    def test_empty_backup_diff_distinguishes_absent_file(self):
        self.home.mkdir()
        self.target.touch()
        self.cli(0, "--force")
        self.target.unlink()
        before = self.snapshot()
        output = self.cli(1, "--restore", "latest", "--diff").stdout
        self.assertIn("пустой AGENTS.md", output)
        self.assertNotIn("CRLF", output)
        self.assertEqual(self.snapshot(), before)
        self.cli(0, "--restore", "latest")
        self.assertEqual(self.target.read_bytes(), b"")
        self.cli(2, "--check")

    def test_restore_local_status_survives_matching_source(self):
        self.home.mkdir()
        self.target.write_bytes(NEXT)
        self.cli(0, "--force")
        self.cli(0, "--restore", "latest")
        self.local.write_bytes(NEXT)
        self.cli(2)
        self.local.write_bytes(RULES)
        self.cli(2)
        self.assertEqual(self.target.read_bytes(), NEXT)

    def test_partial_restore_can_be_retried_by_exact_name(self):
        self.home.mkdir()
        self.target.write_bytes(b"local")
        self.cli(0, "--force")
        self.cli(0, "--restore", "latest")
        name = next(p.name for p in self.backups.iterdir() if p.read_bytes() == RULES)
        replace = os.replace

        def fail_on_state(src, dst):
            if dst == self.state:
                raise PermissionError("busy")
            replace(src, dst)

        with patch.object(install.os, "replace", side_effect=fail_on_state), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "без --force"):
                install.install(self.home, None, restore=name, force=True)
        self.assertEqual(self.target.read_bytes(), RULES)
        self.cli(0, "--restore", name)
        self.cli(0, "--check")
        self.assertEqual(self.state.read_bytes(), fingerprint(RULES))

    def test_backup_directory_redirect_is_rejected(self):
        self.cli(0)
        self.backups.mkdir()
        self.local.write_bytes(NEXT)
        before = self.snapshot()
        redirected = self.backups.stat()
        with patch.object(install, "is_redirect", side_effect=lambda info: info == redirected):
            with self.assertRaisesRegex(ValueError, "каталог"):
                install.install(self.home, NEXT)
            with self.assertRaisesRegex(ValueError, "каталог"):
                install.list_backups(self.home)
        self.assertEqual(self.snapshot(), before)

    def test_restore_rejects_damage_and_paths_even_with_force(self):
        self.cli(0)
        self.local.write_bytes(NEXT)
        self.cli(0)
        copy = next(self.backups.iterdir())
        copy.write_bytes(RULES + b"edit")
        before = self.snapshot()
        for name in ("latest", copy.name, str(copy), "../AGENTS.md", "..\\AGENTS.md", "", "x.md"):
            with self.subTest(name=name):
                self.cli(2, "--restore", name, "--force")
        self.assertEqual(self.snapshot(), before)

    def test_latest_is_newest_and_ignores_unrelated_files(self):
        self.backups.mkdir(parents=True)
        first = self.backups / "AGENTS-20260101-010101-abcdefgh.md"
        second = self.backups / "AGENTS-20260102-010101-abcdefgh.md"
        first.write_bytes(b"old")
        second.write_bytes(b"recent")
        os.utime(first, (1000000000, 1000000000))
        (self.backups / "unrelated.md").write_bytes(b"irrelevant")
        listing = self.cli(0, "--list-backups").stdout
        self.assertNotIn("unrelated.md", listing)
        self.assertIn(second.name, listing.splitlines()[0])
        self.cli(0, "--restore", "latest")
        self.assertEqual(self.target.read_bytes(), b"recent")

    def test_real_second_process_cannot_write_while_lock_is_held(self):
        self.cli(0)
        self.local.write_bytes(NEXT)
        before = self.snapshot()
        with install.writer_lock(self.home):
            self.assertIn("блокировк", self.cli(2, "--force").stderr)
            self.cli(1, "--check")
            self.cli(1, "--diff")
            self.cli(0, "--list-backups")
        self.assertEqual(self.snapshot(), before)
        self.cli(0)
        self.assertEqual(self.target.read_bytes(), NEXT)

    def test_ref_pins_the_exact_bytes_after_preview(self):
        sha = "abcde" * 8
        url = f"{install.RAW}/{sha}/global/AGENTS.md"
        for ref in ("main", "v1.0.0", "feature/test"):
            with self.subTest(ref=ref), patch.object(install, "fetch", side_effect=[
                sha.encode(), RULES, RULES
            ]) as fetch, redirect_stdout(io.StringIO()) as output:
                self.assertEqual(install.get_rules(False, ref), RULES)
                self.assertIn("--ref " + sha, output.getvalue())
                self.assertEqual(install.get_rules(False, sha), RULES)
                self.assertEqual(fetch.call_count, 3)
                self.assertEqual(fetch.call_args_list[1].args, (url,))
                self.assertEqual(fetch.call_args_list[2].args, (url,))

    def test_default_diff_prints_revision_and_does_not_write(self):
        sha = "a" * 40
        with patch.object(install, "fetch", side_effect=[sha.encode(), RULES]), \
                patch.object(os, "environ", dict(os.environ, CODEX_HOME=str(self.home))), \
                patch.object(sys, "argv", ["install.py", "--diff"]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(install.main(), 1)
        self.assertIn("--ref " + sha, output.getvalue())
        self.assertFalse(self.home.exists())

    def test_invalid_refs_do_not_request_data(self):
        with patch.object(install, "urlopen") as get:
            for ref in ("", "../other", "a//b", "/main", "main?", "bad name", "https://example.invalid"):
                with self.subTest(ref=ref), self.assertRaises(ValueError):
                    install.resolve_ref(ref)
            get.assert_not_called()
        with patch.object(install, "fetch", return_value=b"bad sha") as get:
            with self.assertRaises(ValueError):
                install.get_rules(False, "main")
            self.assertEqual(get.call_count, 1)

    def test_incompatible_source_and_mode_options(self):
        for args in (("--local", "--ref", "main"), ("--list-backups", "--force"),
                     ("--local", "--restore", "latest"), ("--restore", "latest", "--ref", "v1"),
                     ("--list-backups", "--diff"), ("--list-backups", "--check")):
            with self.subTest(args=args):
                self.cli(2, *args)
        self.assertFalse(self.home.exists())


if __name__ == "__main__":
    unittest.main()
