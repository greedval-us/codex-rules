import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import doctor
import install
import project
import sync_projects as sync


RULES = "# Global\n\n## One\n\n- Правило\n".encode()
UPDATED = RULES.replace(b"One", b"Two")


def snapshot(rules):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        z.comment = b"a" * 40
        z.writestr(sync.ROOT + "project.py", "PRESETS = {'demo':['vue']}\nraise RuntimeError()")
        z.writestr(sync.ROOT + "rules/vue.md", "# Vue\n- New")
        if rules is not None:
            z.writestr(sync.ROOT + "global/AGENTS.md", rules)
    return stream.getvalue()


class DoctorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "profile"
        self.home.mkdir()
        self.target = self.home / "AGENTS.md"
        self.original = "\ufeff## Личные\r\n\r\n- Никогда не удаляй".encode()
        self.target.write_bytes(self.original)
        self.app = self.root / "App"
        self.app.mkdir()
        self.agents = self.app / "AGENTS.md"
        self.catalog = sync.parse_catalog(snapshot(RULES), True)
        self.block = project.render("demo", "\n", *self.catalog[1:3]).encode()
        self.agents.write_bytes(self.block)
        self.output = io.StringIO()
        context = redirect_stdout(self.output)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def connect(self):
        self.assertEqual(install.sync_global(self.home, RULES, True, initial=True), "UPDATED")

    def test_preview_preserve_backup_repeat_restore(self):
        self.assertEqual(install.sync_global(self.home, RULES, initial=True, diff=True), "OUTDATED")
        self.assertEqual(list(self.home.iterdir()), [self.target])
        self.assertEqual(self.target.read_bytes(), self.original)
        self.connect()
        first = self.target.read_bytes()
        self.assertTrue(first.startswith(self.original + b"\r\n\r\n"))
        self.assertNotIn(b"\n", first.replace(b"\r\n", b""))
        self.assertEqual(install.sync_global(self.home, RULES, True), "OK")
        self.assertEqual(len(install.backups(self.home)), 1)
        self.assertEqual(install.load_backup(self.home, "latest")[0], self.original)
        with self.assertRaises(ValueError):
            install.install(self.home, RULES)
        install.install(self.home, None, restore="latest", force=True)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_migrate_known_full_install(self):
        install.install(self.home, RULES, force=True)
        self.connect()
        self.assertEqual(self.target.read_bytes().count(b"# Global"), 1)
        self.assertTrue(install.load_backup(self.home, "latest")[1])

    def test_sync_updates_only_block_and_repeats(self):
        self.connect()
        personal = self.target.read_bytes().replace(b"## ", b"## Keep ", 1) + b"After\n"
        self.target.write_bytes(personal)
        catalog = sync.parse_catalog(snapshot(UPDATED), True)
        for apply, expected in [(False, "OUTDATED"), (True, "UPDATED"), (True, "OK")]:
            report = sync.synchronize([self.app], catalog, apply, self.home)
            self.assertEqual(report["global"], expected)
            self.assertEqual(report["projects"][str(self.app)], "OK")
            self.assertEqual(self.agents.read_bytes(), self.block)
            if not apply:
                self.assertEqual(self.target.read_bytes(), personal)
        new = self.target.read_bytes()
        self.assertIn(b"## Two", new)
        self.assertEqual(install.GLOBAL_BLOCK.sub("", personal.decode()),
                         install.GLOBAL_BLOCK.sub("", new.decode()))
        self.assertEqual(install.load_backup(self.home, "latest")[0], personal)

    def test_protect_unmanaged_corruption_override_and_race(self):
        with self.assertRaises(ValueError):
            install.sync_global(self.home, RULES, True)
        self.connect()
        old = self.target.read_bytes()
        for bad in [old * 2, old.replace(b"One", b"Edit"), old.replace(b":end", b":bad")]:
            self.target.write_bytes(bad)
            with self.assertRaises(ValueError):
                install.sync_global(self.home, UPDATED, True, initial=True)
            self.assertEqual(self.target.read_bytes(), bad)
        self.target.write_bytes(old)
        with patch("install.writer_lock") as lock:
            lock.return_value.__enter__.side_effect = lambda: self.target.write_bytes(old + b"edit")
            with self.assertRaises(ValueError):
                install.sync_global(self.home, UPDATED, True)
        self.assertEqual(self.target.read_bytes(), old + b"edit")
        (self.home / "AGENTS.override.md").write_bytes(b"override")
        report = sync.synchronize([self.app], self.catalog, True, self.home)
        self.assertTrue(report["global"].startswith("ERROR"))
        self.assertEqual(report["projects"][str(self.app)], "OK")

    def test_archive_validation_and_legacy_mode(self):
        for rules in [None, b"", b"# Invalid", RULES + b"codex-rules-global:end"]:
            with self.assertRaises(ValueError):
                sync.parse_catalog(snapshot(rules), True)
            self.assertEqual(len(sync.parse_catalog(snapshot(rules))), 3)

    def test_configuration(self):
        path = self.root / "config.json"
        paths = [str(self.app)]
        path.write_bytes(json.dumps(paths).encode())
        self.assertEqual(sync.configuration(path), (paths, None))
        path.write_bytes(json.dumps(dict(projects=paths, global_home=str(self.home))).encode())
        self.assertEqual(sync.configuration(path), (paths, self.home))
        for bad in [paths * 2, ["relative"], dict(projects=paths, global_home="relative")]:
            path.write_bytes(json.dumps(bad).encode())
            with self.assertRaises(ValueError):
                sync.configuration(path)

    def test_doctor_privacy_and_warnings(self):
        self.connect()
        self.agents.write_bytes(b"AGENTS.local.md\n- npm run absent\n[doc](gone.md)\n" + self.block)
        (self.app / "AGENTS.local.md").write_bytes(b"- SECRET\n- Secret\n")
        (self.app / "package.json").write_bytes(b'{"dependencies":{"electron":"1"}}')
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        result = doctor.audit([self.app], self.home, self.catalog, limit=10)
        self.assertNotIn("secret", json.dumps(result).lower())
        warnings = result["projects"][str(self.app)]["warnings"]
        for warning in ["DUPLICATE local:1 local:2", "SIZE", "MISSING_MODULE electron",
                        "MISSING_SCRIPT line:2", "MISSING_DOCUMENT line:3"]:
            self.assertIn(warning, warnings)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_stack_suggestions_are_positive_signals(self):
        manifest = self.app / "package.json"
        manifest.write_bytes(b'{"dependencies":{"mysql2":"3","@grpc/grpc-js":"1"}}')
        warnings = []
        doctor.check_stack(self.app, {"grpc"}, "", warnings)
        self.assertEqual(warnings, ["MISSING_MODULE contracts", "MISSING_MODULE mysql"])
        manifest.write_bytes(b'{}')
        warnings = []
        doctor.check_stack(self.app, {"mysql"}, "", warnings)
        self.assertEqual(warnings, [])

    def test_local_limits_apply_to_global_checks(self):
        warnings = []
        doctor.overlaps("Проверь интеграции", "## Тесты\n- Проверь таймер", "Do not start DB", warnings)
        self.assertEqual(warnings, ["REVIEW_LOCAL_LIMITS"])

    def test_cross_layer_duplicates_and_local_limits(self):
        self.connect()
        self.agents.write_bytes("- Правило\nAGENTS.local.md\n".encode() + self.block)
        (self.app / "AGENTS.local.md").write_bytes(b"Never run local services")
        result = doctor.audit([self.app], self.home, self.catalog)
        warnings = result["projects"][str(self.app)]["warnings"]
        self.assertTrue(any(w.startswith("DUPLICATE global:") for w in warnings))
        findings = []
        doctor.overlaps("", "## Desktop\nПроверь отправителя\n## IPC\nОтправивший фрейм\n"
                        "Проверь интеграции", "Never run local services", findings)
        self.assertEqual(findings, ["REVIEW_OVERLAP ipc", "REVIEW_LOCAL_LIMITS"])

    def test_doctor_reports_corruption_and_missing_global(self):
        self.agents.write_bytes(self.block.replace(b"New", b"Edited"))
        result = doctor.audit([self.app], self.home, self.catalog)
        self.assertIn("GLOBAL_NOT_CONNECTED", result["global"]["warnings"])
        self.assertIn("CHECKSUM_MISMATCH", result["projects"][str(self.app)]["warnings"])

    def test_doctor_cli_exit_codes(self):
        self.connect()
        for catalog, code in [(self.catalog, 0), (sync.parse_catalog(snapshot(UPDATED), True), 1)]:
            with patch("sys.argv", ["doctor.py", "--github", "--json", str(self.app)]), \
                    patch("sync_projects.download", return_value=catalog), \
                    patch("install.codex_home", return_value=self.home):
                self.assertEqual(doctor.main(), code)
        self.agents.write_bytes(self.block + b"\n" + self.block)
        result = doctor.audit([self.app], self.home, self.catalog)
        self.assertEqual(result["projects"][str(self.app)]["status"], "ERROR")
