"""Проверка сборки черновика из другой рабочей папки."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import project


class ProjectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def cli(self, expected, *args):
        result = subprocess.run(
            [sys.executable, "-B", str(project.ROOT / "project.py"), *args],
            cwd=self.root, capture_output=True, timeout=15,
            env=dict(os.environ, PYTHONIOENCODING="cp1252"),
        )
        self.assertEqual(result.returncode, expected, result.stderr.decode("utf-8"))
        self.assertNotIn(b"Traceback", result.stderr)
        return result.stdout

    def test_default_preview(self):
        self.assertEqual(self.cli(0), project.TEMPLATES["project"].read_bytes())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_redirected_help_uses_utf8(self):
        help_text = self.cli(0, "--help").decode("utf-8")
        self.assertIn("Сборка черновика", help_text)
        for name in project.RULES:
            self.assertIn(name, help_text)

    def test_rules_in_requested_order_without_repetition(self):
        combinations = (
            ("minimal", ("frontend", "api")),
            ("project", ("laravel", "moonshine", "database", "ubuntu")),
            ("module", ("electron", "vue", "frontend", "desktop")),
            ("project", ("node", "api", "ubuntu")),
            ("minimal", ("unity", "desktop")),
        )
        for template, rules in combinations:
            with self.subTest(template=template, rules=rules):
                first, *rest = rules
                draft = self.cli(0, "--template", template, "--rules", first,
                                 "--rules", *rest, first)
                expected = project.TEMPLATES[template].read_bytes()
                for name in rules:
                    expected += b"\n#" + project.RULES[name].read_bytes()
                self.assertEqual(draft, expected)

    def test_create_once(self):
        target = self.root / "Мой проект"
        target.mkdir()
        path = target / "AGENTS.md"
        self.cli(0, "--template", "module", "--output", str(path))
        original = project.TEMPLATES["module"].read_bytes()
        self.assertEqual(path.read_bytes(), original)
        self.cli(2, "--output", str(path))
        self.assertEqual(path.read_bytes(), original)

    def test_unknown_choices_do_not_create_files(self):
        for option in ("--rules", "--template"):
            with self.subTest(option=option):
                self.cli(2, option, "../global", "--output", "draft.md")
                self.assertEqual(list(self.root.iterdir()), [])

    def test_sync_and_rollback_preserve_individual_bytes(self):
        path = self.root / "AGENTS.md"
        prefix = b"\xef\xbb\xbf# My project\r\n\r\nKeep trailing spaces  "
        path.write_bytes(prefix)
        self.cli(1, "init", "--rules", "vue", "--dry-run")
        self.assertEqual(path.read_bytes(), prefix)
        self.assertEqual(list(self.root.iterdir()), [path])
        self.cli(0, "init", "--rules", "vue")
        first = path.read_bytes()
        self.assertTrue(first.startswith(prefix))
        self.assertNotIn(b"\n", first.replace(b"\r\n", b""))
        self.cli(2, "init", "--preset", "unity")
        self.assertEqual(path.read_bytes(), first)
        suffix = "\n## Личные правила\nСохранить без перевода строки".encode()
        path.write_bytes(first + suffix)
        options = ("--preset", "laravel-vue", "--rules", "vue", "ubuntu")
        self.assertIn(b"+## Laravel", self.cli(1, "diff", *options))
        self.assertEqual(path.read_bytes(), first + suffix)
        self.cli(0, "update", *options)
        second = path.read_bytes()
        self.assertTrue(second.startswith(prefix))
        self.assertTrue(second.endswith(suffix))
        self.assertEqual(second.count(b"## Vue"), 1)
        self.assertIn(b"## Ubuntu", second)
        self.cli(0, "check")
        self.cli(0, "update")
        self.assertEqual(path.read_bytes(), second)
        path.write_bytes(second + b" more notes")
        self.cli(0, "rollback")
        self.assertEqual(path.read_bytes(), first + suffix + b" more notes")

    def test_edit_conflicts_and_invalid_markers_stop_writes(self):
        path = self.root / "AGENTS.md"
        self.cli(0, "init", "--rules", "laravel")
        source = path.read_bytes()
        for broken in (source.replace(b"## Laravel", b"## Custom"),
                       source.replace(b"codex-rules:end", b"missing"),
                       source + source, b"\xff", b"no markers"):
            with self.subTest(content=broken[:30]):
                path.write_bytes(broken)
                for command in ("check", "diff", "update", "rollback"):
                    self.cli(2, command)
                    self.assertEqual(path.read_bytes(), broken)

    def test_source_update_and_audit(self):
        import shutil

        tool = self.root / ".tool"
        tool.mkdir()
        for name in ("install.py", "project.py"):
            shutil.copy(project.ROOT / name, tool)
        rules = tool / "rules"
        rules.mkdir()
        rule = rules / "demo.md"
        rule.write_bytes(b"# Demo\n\n- Before\n")
        target = self.root / "My project"
        target.mkdir()
        path = target / "AGENTS.md"
        (self.root / "empty").mkdir()

        def invoke(code, *args):
            result = subprocess.run([sys.executable, "-B", str(tool / "project.py"), *args],
                                    cwd=self.root, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, code, result.stderr)
            return result.stdout

        invoke(0, "init", target, "--rules", "demo")
        source = path.read_bytes().replace(b"\n", b"\r\n")
        path.write_bytes(source)
        invoke(0, "check", target)
        rule.write_bytes(b"# Demo\n\n- After\n")
        invoke(1, "check", target)
        self.assertIn(b"+- After", invoke(1, "diff", target))
        audit = invoke(1, "audit")
        self.assertIn(b"My project: OUTDATED", audit)
        self.assertIn(b"empty: MISSING", audit)
        self.assertEqual(path.read_bytes(), source)
        invoke(0, "update", target)
        self.assertIn(b"- After\r\n", path.read_bytes())
        invoke(0, "check", target)
        updated = path.read_bytes()
        for broken in (b"", b"# Demo\n", b"# Demo\n- Good\n## Other\n"):
            rule.write_bytes(broken)
            invoke(2, "update", target)
            self.assertEqual(path.read_bytes(), updated)
        rule.unlink()
        invoke(2, "update", target)
        invoke(0, "rollback", target)
        self.assertEqual(path.read_bytes(), source)

    def test_invalid_init_does_not_touch_project(self):
        self.cli(2, "init")
        self.cli(2, "init", "--preset", "missing")
        self.cli(2, "init", "--rules", "missing")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_every_preset_can_be_verified(self):
        for name in project.PRESETS:
            with self.subTest(preset=name):
                path = self.root / name
                path.mkdir()
                self.cli(0, "init", path, "--preset", name)
                self.cli(0, "check", path)
        self.cli(0, "audit")

    def test_corrupt_backup_is_refused(self):
        self.cli(0, "init", "--rules", "vue")
        self.cli(0, "update", "--rules", "api")
        path = self.root / "AGENTS.md"
        before = path.read_bytes()
        backup, = (self.root / ".codex-rules").glob("*.bak")
        backup.write_bytes(b"bad backup")
        self.cli(2, "rollback")
        self.assertEqual(path.read_bytes(), before)
