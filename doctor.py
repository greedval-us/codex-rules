"""Аудит инструкций без запуска команд проекта. По умолчанию только чтение. Python 3.8+."""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import NamedTuple, Tuple

import install
import project


BOOST = re.compile(r"<laravel-boost-guidelines>.*?</laravel-boost-guidelines>", re.S)
PACKAGES = {
    "electron": "electron", "vue": "vue", "typescript": "typescript",
    "@grpc/grpc-js": "grpc", "@nestjs/core": "nestjs", "@inertiajs/vue3": "inertia",
    "laravel/framework": "laravel", "moonshine/moonshine": "moonshine",
}
# Только сигналы для ручной проверки. Одно упоминание технологии не означает конфликт.
TOPICS = {
    "ipc": r"отправител\w*|отправивший фрейм",
    "reproduce": r"воспроизвед\w* (?:ошибк|её до правки)",
    "side-effects": r"побочн\w+ эффект",
    "integration": r"интеграц\w*",
}


def inspect_lines(text, layer, seen, warnings, block=None):
    generated = [m.span() for m in BOOST.finditer(text)]
    offset = 0
    for number, line in enumerate(text.splitlines(True), 1):
        source = layer
        if block and block.start() <= offset < block.end():
            source = "shared" if layer == "project" else "global"
        elif any(a <= offset < b for a, b in generated):
            source = "boost"
        offset += len(line)
        clean = " ".join(line.casefold().split())
        if not clean.startswith(("- ", "* ")):
            continue
        key = clean[2:]
        location = f"{source}:{number}"
        if key in seen:
            warnings.append(f"DUPLICATE {seen[key]} {location}")
        else:
            seen[key] = location


def overlaps(global_text, shared, local, warnings):
    sections = re.split(r"(?m)^## ", shared)
    for name, pattern in TOPICS.items():
        hits = sum(bool(re.search(pattern, part, re.I)) for part in [global_text] + sections)
        if hits > 1:
            warnings.append("REVIEW_OVERLAP " + name)
    if (re.search(r"интеграц|тестов\w+ БД", global_text + "\n" + shared, re.I)
            and re.search(r"запрещ|нельзя|не запуска|не выполня|только .{0,40}сборк|\b(?:do not|never)\b",
                          local, re.I)):
        warnings.append("REVIEW_LOCAL_LIMITS")


def manifest(root, name):
    data = install.read_optional(root / name)
    if data is None:
        return {}
    obj = json.loads(data.decode("utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("Некорректный манифест")
    return obj


def check_stack(root, selected, personal, warnings):
    npm = manifest(root, "package.json")
    composer = manifest(root, "composer.json")
    deps = set()
    for data, fields in [(npm, ("dependencies", "devDependencies")),
                         (composer, ("require", "require-dev"))]:
        for key in fields:
            if not isinstance(data.get(key, {}), dict):
                raise ValueError("Некорректный список зависимостей")
            deps.update(data.get(key, {}))
    detected = {module for package, module in PACKAGES.items() if package in deps}
    # Положительные признаки. Отсутствие драйвера npm не исключает MySQL в PHP или CI.
    if deps & {"mysql", "mysql2", "ext-pdo_mysql"}:
        detected.add("mysql")
    if "grpc" in detected:
        detected.add("contracts")
    if (root / "ProjectSettings/ProjectVersion.txt").is_file():
        detected.add("unity")
    if (root / "tsconfig.json").is_file():
        detected.add("typescript")
    for name in sorted(detected - selected):
        warnings.append("MISSING_MODULE " + name)
    for name in sorted((selected & (set(PACKAGES.values()) | {"unity"})) - detected):
        warnings.append("VERIFY_MODULE " + name)
    if BOOST.search(personal) and "search-docs" in personal:
        if "laravel/boost" not in deps or not (root / "vendor/laravel/boost").is_dir():
            warnings.append("BOOST_NOT_INSTALLED")
        if not (root / ".codex/config.toml").is_file():
            warnings.append("VERIFY_BOOST_CONFIG")
        if (root / ".git").is_dir() and "laravel/boost" in deps:
            result = subprocess.run(
                ["git", "cat-file", "blob", "HEAD:composer.json"], cwd=root, timeout=10,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                warnings.append("VERIFY_COMMITTED_BOOST")
            elif b'"laravel/boost"' not in result.stdout:
                warnings.append("BOOST_MISSING_IN_HEAD")
    scripts = npm.get("scripts") or {}
    if not isinstance(scripts, dict):
        raise ValueError("Некорректный список скриптов")
    for number, line in enumerate(personal.splitlines(), 1):
        if not re.search(r"соседн|из (?:каталога|папки)", line, re.I):
            for script in re.findall(r"\bnpm run ([\w:.-]+)", line):
                if script not in scripts:
                    warnings.append(f"MISSING_SCRIPT line:{number}")
        for link in re.findall(r"\]\(([\w./-]+\.md)(?:#[^)]*)?\)", line):
            if not Path(link).anchor and ".." not in Path(link).parts and not (root / link).is_file():
                warnings.append(f"MISSING_DOCUMENT line:{number}")


class Snapshot(NamedTuple):
    # В отчёт и журнал суммы не попадают.
    file: str
    protected: Tuple[str, str, str, str]


def snapshot(data, block, local=None, profile=""):
    before, after = data.split(block[0].encode(), 1)
    protected = (install.digest(before), install.digest(after),
                 install.digest(local) if local is not None else "", profile)
    return Snapshot(install.digest(data), protected)


def limits_review(home, root, global_hash, current):
    # Отметка живёт в личном профиле, чтобы проект не мог подтвердить себя сам.
    directory = home / "codex-rules-reviews"
    project.check_state(directory)
    key = install.digest(os.fsencode(os.path.normcase(root)))
    _, _, local_hash, _ = current.protected
    context = ["limits-v1", key, global_hash, current.file, local_hash]
    return directory / (key + ".limits"), install.digest(json.dumps(context).encode()).encode()


def confirm_local_limits(root, home, catalog):
    snapshots = {}
    report = audit([root], home, catalog, snapshots=snapshots)
    row = report["projects"][str(root)]
    if "REVIEW_LOCAL_LIMITS" in row.get("reviewed", []):
        return
    if (report["global"]["status"] != "OK" or row["status"] != "OK"
            or "LOCAL_NOT_REFERENCED" in row["warnings"]
            or "REVIEW_LOCAL_LIMITS" not in row["warnings"]):
        raise ValueError("Нет доступного для подтверждения REVIEW_LOCAL_LIMITS")
    path, value = limits_review(home, root, snapshots[home].file, snapshots[root])
    with install.writer_lock(path.parent):
        project.save(path, value, install.read_optional(path))


def audit_global(home, global_rules, limit, global_info, snapshots):
    reason = "GLOBAL_UNREADABLE"
    try:
        data = install.read_optional(home / "AGENTS.md") or b""
        global_info["bytes"] = len(data)
        if len(data) > limit:
            global_info["warnings"].append("SIZE")
        text = data.decode("utf-8")
        block = install.GLOBAL_BLOCK.search(text)
        if (install.read_optional(home / "AGENTS.override.md") or b"").strip():
            reason = "GLOBAL_OVERRIDE"
        elif install.GLOBAL_MARKER not in text:
            reason = "GLOBAL_NOT_CONNECTED"
        else:
            reason = "CHECK_GLOBAL_BLOCK"
        global_info["status"] = install.sync_global(home, global_rules)
        if not block:
            raise ValueError("Нет блока")
        baseline = {}
        inspect_lines(text, "personal", baseline, global_info["warnings"], block)
        if snapshots is not None:
            snapshots[home] = snapshot(data, block)
        return text, baseline
    except (ValueError, OSError):
        global_info["status"] = "ERROR"
        global_info["warnings"].append(reason)
        return "", {}


def audit(paths, home, catalog, limit=24000, *, snapshots=None, check_project=None):
    if check_project is None:
        from sync_projects import sync_one as check_project
    revision, presets, rules = catalog[:3]
    report = {"revision": revision, "projects": {}}
    global_text, baseline = "", {}
    if home is not None:
        report["global"] = {"warnings": []}
        global_text, baseline = audit_global(home, catalog[3], limit, report["global"], snapshots)
    for path in paths:
        root = Path(path)
        warnings = []
        info = report["projects"][str(path)] = {"warnings": warnings}
        reason = "CHECK_PROJECT_PATH_OR_BLOCK"
        try:
            if (root / "AGENTS.override.md").exists():
                reason = "PROJECT_OVERRIDE"
                raise ValueError(reason)
            if not root.is_absolute() or not root.is_dir() or install.is_redirect(root.lstat()):
                raise ValueError(reason)
            data = install.read_optional(root / "AGENTS.md")
            if data is None:
                reason = "MISSING_AGENTS"
                raise ValueError("Нет файла")
            text = data.decode("utf-8")
            reason = "CHECK_MARKERS"
            block = project.parse(text)
            if not project.verified(block):
                reason = "CHECKSUM_MISMATCH"
                raise ValueError(reason)
            reason = "CHECK_PROFILE_OR_INDEX"
            info["status"] = check_project(root, presets, rules, False)
            info["bytes"] = len(data)
            if len(data) > limit:
                warnings.append("SIZE")
            preset, *extra = block[1].split(",")
            modules = presets.get(preset, []) + extra
            if len(set(modules)) != len(modules):
                warnings.append("DUPLICATE_MODULE")
            info["profile"] = block[1]
            personal = text[:block.start()] + "\n" * block[0].count("\n") + text[block.end():]
            if not re.sub(r"(?m)^#+[^\n]*", "", BOOST.sub("", personal.lstrip("\ufeff"))).strip():
                warnings.append("NO_HANDWRITTEN_RULES")
            seen = baseline.copy()
            inspect_lines(text, "project", seen, warnings, block)
            reason = "LOCAL_UNREADABLE"
            local_data = install.read_optional(root / "AGENTS.local.md")
            local = (local_data or b"").decode("utf-8")
            if local and "AGENTS.local.md" not in personal:
                warnings.append("LOCAL_NOT_REFERENCED")
            inspect_lines(local, "local", seen, warnings)
            overlaps(global_text, block[3], local, warnings)
            reason = "CHECK_MANIFEST"
            check_stack(root, set(modules), personal, warnings)
            check_review = (home is not None and report["global"]["status"] == "OK" and info["status"] == "OK"
                            and "REVIEW_LOCAL_LIMITS" in warnings and "LOCAL_NOT_REFERENCED" not in warnings)
            if snapshots is not None or check_review:
                current = snapshot(data, block, local_data, block[1])
            if check_review:
                reason = "CHECK_LIMITS_REVIEW"
                path, expected = limits_review(home, root, install.digest(global_text.encode()), current)
                if install.read_optional(path) == expected:
                    warnings.remove("REVIEW_LOCAL_LIMITS")
                    info["reviewed"] = ["REVIEW_LOCAL_LIMITS"]
            if snapshots is not None:
                snapshots[root] = current
        except (OSError, ValueError, subprocess.SubprocessError):
            # Не выводим исключения с фрагментами приватных файлов.
            info["status"] = "ERROR"
            warnings.append(reason)
    return report


def main():
    import sync_projects as sync

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--confirm-local-limits", action="store_true",
                        help="Сохранить в личном профиле результат ручной сверки ограничений одного проекта")
    parser.add_argument("--all", action="store_true", help="Прочитать список CodexRulesSync")
    parser.add_argument("--config", type=Path, help="Путь к projects.json")
    parser.add_argument("--github", action="store_true", help="Сверить с main вместо локального клона")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--max-bytes", type=int, default=24000)
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args()
    if args.confirm_local_limits and len(args.paths) != 1:
        parser.error("Подтверждение ограничений требует одного явного пути")
    if bool(args.paths) == bool(args.all or args.config) or args.max_bytes < 1:
        parser.error("Укажи каталоги или --all/--config и положительный порог размера")
    try:
        home = install.codex_home()
        paths = [str(p.absolute()) for p in args.paths]
        if not paths:
            folder = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
            paths, configured = sync.configuration(args.config or folder / "CodexRulesSync/projects.json")
            home = configured or home
        catalog = sync.download(True) if args.github else (
            "local", project.PRESETS,
            {k: p.read_text(encoding="utf-8") for k, p in project.RULES.items()},
            install.get_rules(True),
        )
        if args.confirm_local_limits:
            confirm_local_limits(Path(paths[0]), home, catalog)
        result = audit(paths, home, catalog, args.max_bytes)
    except Exception as error:
        print(f"ERROR {type(error).__name__}. Проверь конфигурацию и источник правил.", file=sys.stderr)
        return 2
    rows = [("global", result["global"]), *result["projects"].items()]
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("Source", result["revision"])
        common = Counter(w for row in result["projects"].values()
                         for w in row["warnings"] if w.startswith("REVIEW_OVERLAP "))
        repeated = {w for w, n in common.items() if n == len(result["projects"]) and n > 1}
        if repeated:
            print("All project paths", *sorted(repeated))
        for name, row in rows:
            print(row["status"], name, row.get("bytes", "-"),
                  *("REVIEWED " + w for w in row.get("reviewed", [])),
                  *(w for w in row["warnings"] if w not in repeated))
    return max({"OK": 0, "OUTDATED": 1, "ERROR": 2}[row["status"]] for _, row in rows)


if __name__ == "__main__":
    sys.exit(main())
