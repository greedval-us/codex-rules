"""Обновляет локальные AGENTS.md из публичной main. По умолчанию только проверка."""

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen

# Для фонового запуска с python -I без пользовательских модулей.
if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import install
import project
from install import LIMIT, REPO, is_redirect, read_optional


URL = f"https://codeload.github.com/{REPO}/zip/refs/heads/main"
ROOT = "codex-rules-main/"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


def parse_catalog(data, include_global=False):
    if len(data) > 8 * LIMIT:
        raise ValueError("Архив больше 8 МиБ")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        revision = archive.comment.decode("ascii")
        if not re.fullmatch("[a-f0-9]{40}", revision):
            raise ValueError("Не найдена ревизия main")
        rules = {}
        global_rules = None
        presets = None
        total = 0
        for entry in archive.infolist():
            if not entry.filename.startswith(ROOT):
                continue
            path = entry.filename[len(ROOT):]
            match = re.fullmatch(r"rules/([a-z0-9_-]+)\.md", path)
            if path != "project.py" and not match and not (include_global and path == "global/AGENTS.md"):
                continue
            total += entry.file_size
            if total > 4 * LIMIT or entry.file_size > LIMIT:
                raise ValueError("Превышен размер правил")
            text = archive.read(entry).decode("utf-8").replace("\r\n", "\n")
            if path == "global/AGENTS.md":
                if global_rules is not None:
                    raise ValueError("Повторный глобальный файл")
                global_rules = text.encode()
                install.global_body(global_rules)
            elif path == "project.py":
                # Разбираем только литерал PRESETS. Код из архива не исполняется.
                for node in ast.parse(text).body:
                    if (isinstance(node, ast.Assign) and len(node.targets) == 1
                            and isinstance(node.targets[0], ast.Name)
                            and node.targets[0].id == "PRESETS"):
                        if presets is not None:
                            raise ValueError("Повторное объявление PRESETS")
                        presets = ast.literal_eval(node.value)
            else:
                name = match[1]
                if name in rules or not NAME.fullmatch(name) or project.MARKER in text:
                    raise ValueError("Некорректный набор правил")
                rules[name] = text
        if not isinstance(presets, dict) or not presets or not rules:
            raise ValueError("В main нет профилей или наборов")
        project.sections(rules, rules)
        for name, items in presets.items():
            if (not isinstance(name, str) or not NAME.fullmatch(name)
                    or not isinstance(items, list) or not items
                    or any(not isinstance(item, str) or item not in rules for item in items)):
                raise ValueError("Повреждён профиль в main")
        if include_global:
            if not global_rules:
                raise ValueError("Нет global/AGENTS.md в main")
            return revision, presets, rules, global_rules
        return revision, presets, rules


def download(include_global=False):
    with urlopen(URL, timeout=45) as response:
        return parse_catalog(response.read(8 * LIMIT + 1), include_global)


def configuration(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    home = None
    if isinstance(data, dict):
        if set(data) != {"projects", "global_home"} or not isinstance(data["global_home"], str):
            raise ValueError("Нужны projects и global_home")
        home = Path(data["global_home"])
        if not home.is_absolute():
            raise ValueError("Нужен абсолютный путь global_home")
        data = data["projects"]
    if not isinstance(data, list) or not data or not all(
            isinstance(p, str) and Path(p).is_absolute() for p in data):
        raise ValueError("Нужен непустой список абсолютных путей")
    if len(set(map(Path, data))) != len(data) or home in map(Path, data):
        raise ValueError("Пути не должны повторяться")
    return data, home


def check_index(root):
    git_dir = root / ".git"
    if not git_dir.exists():
        return
    if not git_dir.is_dir() or is_redirect(git_dir.lstat()):
        raise ValueError("Ожидался обычный каталог .git")
    if any((git_dir / name).exists() for name in (
            "index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
            "rebase-merge", "rebase-apply")):
        raise ValueError("Идёт операция Git")
    status = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "diff", "--cached", "--quiet",
         "--no-ext-diff", "--no-textconv", "--", "AGENTS.md"],
        cwd=root, timeout=15, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if status.returncode:
        raise ValueError("AGENTS.md уже в индексе или индекс недоступен")


def sync_one(root, presets, rules, apply):
    if not root.is_absolute() or not root.is_dir() or is_redirect(root.lstat()):
        raise ValueError("Недоступная папка проекта")
    if (root / "AGENTS.override.md").exists():
        raise ValueError("Найден AGENTS.override.md")
    path = root / "AGENTS.md"
    old = read_optional(path)
    if old is None:
        raise ValueError("Нет AGENTS.md")
    args = argparse.Namespace(command="update")
    new, previous = project.plan(args, old, root / ".codex-rules", presets=presets, sources=rules)
    if len(new) > LIMIT:
        raise ValueError("Размер AGENTS.md превысит 1 МиБ")
    if old == new:
        return "OK"
    before, after = old.split(previous.encode(), 1)
    updated = project.parse(new.decode())
    if not project.verified(updated) or new != before + updated.group().encode() + after:
        raise ValueError("Нарушены границы общего блока")
    check_index(root)
    if not apply:
        return "OUTDATED"
    project.write_update(path, old, new, previous)
    if read_optional(path) != new:
        raise ValueError("Файл изменился после записи")
    return "UPDATED"


def synchronize(paths, catalog, apply, home=None):
    revision, presets, rules = catalog[:3]
    result = {"revision": revision, "projects": {}}
    if home is not None:
        try:
            with redirect_stdout(io.StringIO()):
                result["global"] = install.sync_global(home, catalog[3], apply)
        except (OSError, ValueError) as error:
            result["global"] = f"ERROR {error}"
    for path in paths:
        try:
            status = sync_one(Path(path), presets, rules, apply)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            status = f"ERROR {error}"
        result["projects"][str(path)] = status
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="JSON со списком абсолютных путей")
    parser.add_argument("--apply", action="store_true", help="Применить обновления")
    parser.add_argument("--log", type=Path, help="Локальный журнал JSON Lines")
    args = parser.parse_args()
    try:
        paths, home = configuration(args.config)
        report = synchronize(paths, download(home is not None), args.apply, home)
        values = [*report["projects"].values(), report.get("global", "OK")]
        code = 2 if any(v.startswith("ERROR") for v in values) else int("OUTDATED" in values)
    except Exception as error:
        report = {"error": f"{type(error).__name__}: {error}"}
        code = 2
    report["time"] = datetime.now().astimezone().isoformat(timespec="seconds")
    report["apply"] = args.apply
    line = json.dumps(report, ensure_ascii=False)
    if args.log:
        if args.log.exists() and args.log.stat().st_size > 2 * LIMIT:
            args.log.replace(args.log.with_suffix(".previous.jsonl"))
        with args.log.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
    if sys.stdout is not None:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
