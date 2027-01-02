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

    def test_scheduled_sync_downloads_once_and_keeps_private_data_out_of_log(self):
        self.connect()
        prefix = "\ufeff# Private project\r\n- AGENTS.local.md\n".encode()
        suffix = b"\r\nKeep this line"
        self.agents.write_bytes(prefix + self.block + suffix)
        private = self.app / "AGENTS.local.md"
        private.write_bytes(b"- PRIVATE_VALUE\n- PRIVATE_VALUE\n")
        config = self.root / "config.json"
        config.write_bytes(json.dumps(dict(projects=[str(self.app)], global_home=str(self.home))).encode())
        log = self.root / "sync.jsonl"
        catalog = sync.parse_catalog(snapshot(UPDATED), True)
        catalog[2]["vue"] = "# Vue\n- Update"
        command = ["sync_projects.py", str(config), "--log", str(log)]
        self.output.seek(0)
        self.output.truncate()
        for flags, code in [([], 1), (["--apply"], 0), (["--apply"], 0)]:
            with patch("sys.argv", command + flags), patch("sync_projects.download", return_value=catalog) as fetch:
                self.assertEqual(sync.main(), code)
                fetch.assert_called_once_with(True)
            if not flags:
                self.assertEqual(self.agents.read_bytes(), prefix + self.block + suffix)
        lines = log.read_text(encoding="utf-8")
        self.assertEqual(lines, self.output.getvalue())
        for value in ("PRIVATE_VALUE", "Private project", "Keep this line", install.digest(private.read_bytes())):
            self.assertNotIn(value, lines)
        preview, applied, repeated = map(json.loads, lines.splitlines())
        self.assertNotIn("after", preview["doctor"])
        self.assertEqual(applied["global"], "UPDATED")
        self.assertEqual(applied["projects"][str(self.app)], "UPDATED")
        self.assertEqual(repeated["projects"][str(self.app)], "OK")
        for phase, expected in [("before", "OUTDATED"), ("after", "OK")]:
            audit = applied["doctor"][phase]
            self.assertEqual(audit["revision"], applied["revision"])
            self.assertEqual(audit["global"]["status"], expected)
            row = audit["projects"][str(self.app)]
            self.assertEqual(row["status"], expected)
            self.assertIn("DUPLICATE local:1 local:2", row["warnings"])
        self.assertEqual(self.agents.read_bytes(), prefix + project.render("demo", "\n", *catalog[1:3]).encode() + suffix)

    def test_broken_manifest_blocks_only_its_project_without_global_profile(self):
        bad = self.root / "bad"
        bad.mkdir()
        (bad / "AGENTS.md").write_bytes(self.block)
        (bad / "package.json").write_bytes(b"private invalid json")
        self.catalog[2]["vue"] = "# Vue\n- Changed"
        with patch("install.sync_global", side_effect=AssertionError):
            result = sync.synchronize([bad, self.app], self.catalog[:3], True)
        self.assertNotIn("global", result["doctor"]["before"])
        self.assertEqual(result["projects"][str(bad)], "ERROR CHECK_MANIFEST")
        self.assertNotIn("private invalid json", json.dumps(result))
        self.assertEqual((bad / "AGENTS.md").read_bytes(), self.block)
        self.assertEqual(result["projects"][str(self.app)], "UPDATED")

    def test_edits_between_audit_and_write_are_preserved(self):
        self.connect()
        local = self.app / "AGENTS.local.md"
        self.catalog[2]["vue"] = "# Vue\n- Changed"
        original = sync.apply_checked

        def edit(*args):
            local.write_bytes(b"new private instruction")
            return original(*args)

        with patch("sync_projects.apply_checked", side_effect=edit):
            result = sync.synchronize([self.app], self.catalog, True, self.home)
        self.assertEqual(result["projects"][str(self.app)], "ERROR UPDATE_FAILED")
        self.assertEqual(self.agents.read_bytes(), self.block)
        self.assertEqual(local.read_bytes(), b"new private instruction")

    def test_post_audit_flags_personal_changes_even_if_managed_blocks_match(self):
        self.connect()
        self.catalog[2]["vue"] = "# Vue\n- Changed"
        original = sync.apply_checked

        def edit(*args):
            status = original(*args)
            self.agents.write_bytes(self.agents.read_bytes() + b"\nLate edit")
            self.target.write_bytes(self.target.read_bytes() + b"\nPersonal addition")
            return status

        with patch("sync_projects.apply_checked", side_effect=edit):
            result = sync.synchronize([self.app], self.catalog, True, self.home)
        self.assertEqual(result["projects"][str(self.app)], "ERROR PERSONAL_CHANGED")
        self.assertEqual(result["global"], "ERROR PERSONAL_CHANGED")
        self.assertTrue(self.agents.read_bytes().endswith(b"Late edit"))
        self.assertTrue(self.target.read_bytes().endswith(b"Personal addition"))

    def test_post_audit_rejects_unapplied_change(self):
        config = self.root / "config.json"
        config.write_bytes(json.dumps([str(self.app)]).encode())
        self.catalog[2]["vue"] = "# Vue\n- Changed"
        with patch("sys.argv", ["sync_projects.py", str(config), "--apply"]), \
                patch("sync_projects.download", return_value=self.catalog[:3]), \
                patch("sync_projects.apply_checked", return_value="UPDATED"):
            self.assertEqual(sync.main(), 2)
        self.assertIn("ERROR POST_CHECK", self.output.getvalue())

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

    def test_limits_review_is_private_and_bound_to_all_instructions(self):
        self.connect()
        self.target.write_bytes(self.target.read_bytes() + "\nПроверь интеграции".encode())
        self.agents.write_bytes(b"Read AGENTS.local.md\n" + self.block)
        local = self.app / "AGENTS.local.md"
        local.write_bytes(b"Do not start SECRET")
        warning = "REVIEW_LOCAL_LIMITS"
        with patch("sys.argv", ["doctor.py", "--confirm-local-limits", "--github", "--json", str(self.app)]), \
                patch("install.codex_home", return_value=self.home), \
                patch("sync_projects.download", return_value=self.catalog):
            self.assertEqual(doctor.main(), 0)
        result = sync.synchronize([self.app], self.catalog, True, self.home)
        for report in result["doctor"].values():
            row = report["projects"][str(self.app)]
            self.assertEqual(row["warnings"], ["VERIFY_MODULE vue"])
            self.assertEqual(row["reviewed"], [warning])
        for output in (self.output.getvalue(), json.dumps(result)):
            self.assertNotIn("SECRET", output)
            self.assertNotIn(install.digest(local.read_bytes()), output)
        other = self.root / "Other"
        other.mkdir()
        (other / "AGENTS.md").write_bytes(self.agents.read_bytes())
        (other / "AGENTS.local.md").write_bytes(local.read_bytes())
        rows = doctor.audit([other], self.home, self.catalog)["projects"]
        self.assertIn(warning, rows[str(other)]["warnings"])
        doctor.confirm_local_limits(self.app, self.home, self.catalog)
        for path in (self.target, self.agents, local):
            original = path.read_bytes()
            path.write_bytes(original + b"\nNew instruction")
            row = doctor.audit([self.app], self.home, self.catalog)["projects"][str(self.app)]
            self.assertIn(warning, row["warnings"])
            path.write_bytes(original)
        updated = sync.parse_catalog(snapshot(RULES), True)
        updated[2]["vue"] = "# Vue\n- Other"
        result = sync.synchronize([self.app], updated, True, self.home)
        self.assertIn(warning, result["doctor"]["after"]["projects"][str(self.app)]["warnings"])

    def test_limits_review_refuses_batch_or_unreferenced_local(self):
        self.connect()
        self.target.write_bytes(self.target.read_bytes() + "\nПроверь интеграции".encode())
        (self.app / "AGENTS.local.md").write_bytes(b"Do not start services")
        with self.assertRaises(ValueError):
            doctor.confirm_local_limits(self.app, self.home, self.catalog)
        with patch("sys.argv", ["doctor.py", "--all", "--confirm-local-limits"]), \
                patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            doctor.main()
        self.assertFalse((self.home / "codex-rules-reviews").exists())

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
