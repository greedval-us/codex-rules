import argparse
import io
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import project
import sync_projects as sync


def archive(definition="PRESETS = {'demo': ['vue']}", rule="# Vue\n\n- New\n"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as out:
        out.comment = b"a" * 40
        out.writestr(sync.ROOT + "project.py", definition + "\nraise RuntimeError()")
        out.writestr(sync.ROOT + "rules/vue.md", rule)
    return stream.getvalue()


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "AGENTS.md"
        self.catalog = sync.parse_catalog(archive())
        self.block = project.render("demo", "\r\n", {"demo": ["vue"]}, {"vue": "# Vue\n\n- Old"})
        self.old = ("\ufeff# Проект  \n" + self.block + "\r\nKeep this").encode()
        self.path.write_bytes(self.old)

    def test_preview_update_repeat_and_rollback(self):
        local = self.root / "AGENTS.local.md"
        local.write_bytes(b"private")
        self.assertEqual(sync.sync_one(self.root, *self.catalog[1:], False), "OUTDATED")
        self.assertFalse((self.root / ".codex-rules").exists())
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertEqual(sync.sync_one(self.root, *self.catalog[1:], True), "UPDATED")
        new = self.path.read_bytes()
        self.assertTrue(new.startswith(self.old.split(b"<!--")[0]))
        self.assertTrue(new.endswith(b"\r\nKeep this"))
        self.assertIn(b"- New\r\n", new)
        self.assertEqual(sync.sync_one(self.root, *self.catalog[1:], True), "OK")
        self.assertEqual(local.read_bytes(), b"private")
        args = argparse.Namespace(command="rollback")
        restored, _ = project.plan(args, new, self.root / ".codex-rules")
        self.assertEqual(restored, self.old)

    def test_bad_project_is_isolated(self):
        bad = self.root / "conflict"
        bad.mkdir()
        custom = self.old.replace(b"- Old", b"- Manually edited")
        (bad / "AGENTS.md").write_bytes(custom)
        result = sync.synchronize([bad, self.root], self.catalog, True)["projects"]
        self.assertTrue(result[str(bad)].startswith("ERROR"))
        self.assertEqual(result[str(self.root)], "UPDATED")
        self.assertEqual((bad / "AGENTS.md").read_bytes(), custom)

    def test_never_create_or_overwrite_unmanaged_files(self):
        for data in (b"# Individual", self.old * 2, self.old.replace(b":end", b":invalid")):
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                sync.sync_one(self.root, *self.catalog[1:], True)
            self.assertEqual(self.path.read_bytes(), data)
        self.path.unlink()
        with self.assertRaises(ValueError):
            sync.sync_one(self.root, *self.catalog[1:], True)
        self.assertFalse(self.path.exists())

    def test_reject_dynamic_presets_or_bad_source(self):
        for data in (archive("PRESETS = dict()"), archive("PRESETS = {'demo':['missing']}"),
                     archive(rule=""), archive(rule="# Vue\n- codex-rules:end")):
            with self.assertRaises(ValueError):
                sync.parse_catalog(data)

    def test_staged_file_is_never_rewritten(self):
        subprocess.run(["git", "init", "--quiet"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "AGENTS.md"], cwd=self.root, check=True)
        with self.assertRaises(ValueError):
            sync.sync_one(self.root, *self.catalog[1:], True)
        self.assertEqual(self.path.read_bytes(), self.old)

    def test_selection_comes_from_marker(self):
        self.path.write_bytes(project.render("-,vue", "\n").encode())
        sync.sync_one(self.root, *self.catalog[1:], True)
        self.assertEqual(project.parse(self.path.read_text(encoding="utf-8"))[1], "-,vue")

    def test_published_profiles_and_existing_marker(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as out:
            out.comment = b"b" * 40
            out.write(project.ROOT / "project.py", sync.ROOT + "project.py")
            for path in project.RULES.values():
                out.write(path, sync.ROOT + "rules/" + path.name)
        _, presets, rules = sync.parse_catalog(stream.getvalue())
        self.assertEqual(project.PRESETS, presets)
        for name, items in presets.items():
            with self.subTest(profile=name):
                self.assertEqual(items[-2:], ["architecture", "testing"])
                self.assertEqual(len(items), len(set(items)))
                self.assertEqual(project.render(name, "\n"), project.render(name, "\n", presets, rules))

        previous = {"electron-vue": ["electron", "vue", "frontend", "desktop"]}
        selection = "electron-vue,database"
        old = project.render(selection, "\n", previous)
        self.path.write_bytes(("# App\n\n" + old + "\nLocal notes").encode())
        self.assertEqual(sync.sync_one(self.root, presets, rules, True), "UPDATED")
        self.assertEqual(self.path.read_bytes(),
                         ("# App\n\n" + project.render(selection, "\n") + "\nLocal notes").encode())
        self.assertEqual(sync.sync_one(self.root, presets, rules, True), "OK")

    def test_technology_sets_are_opt_in(self):
        for name, extra in {
            "laravel-inertia": {"typescript", "inertia"},
            "electron-grpc": {"typescript", "grpc"},
            "node-grpc": {"typescript", "grpc"},
            "python-desktop": {"python"},
        }.items():
            self.assertTrue(extra <= set(project.PRESETS[name]))
        for name in ("laravel-vue", "electron-vue", "node-api", "unity"):
            self.assertFalse(set(project.PRESETS[name]) & {
                "grpc", "nestjs", "python", "inertia", "postgresql", "redis", "sqlite",
            })
