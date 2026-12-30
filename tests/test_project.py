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
