"""Сборка черновика и обновление общих правил в AGENTS.md. Python 3.8+."""

import argparse
import os
import re
import stat
import sys
from contextlib import ExitStack
from pathlib import Path

from install import LIMIT, digest, is_redirect, read_optional, show_diff, stage, writer_lock


ROOT = Path(__file__).resolve().parent
TEMPLATES = {p.parent.name: p for p in sorted(ROOT.glob("templates/*/AGENTS.md"))}
RULES = {p.stem: p for p in sorted(ROOT.glob("rules/*.md"))}


PRESETS = {
    "laravel-vue": [
        "laravel", "vue", "frontend", "api", "database", "security", "contracts",
        "dependencies", "architecture", "testing",
    ],
    "laravel-admin": [
        "laravel", "moonshine", "database", "security",
        "dependencies", "architecture", "testing",
    ],
    "electron-vue": [
        "electron", "vue", "frontend", "desktop", "security",
        "dependencies", "architecture", "testing",
    ],
    "node-api": [
        "node", "api", "database", "security", "contracts", "observability",
        "dependencies", "architecture", "testing",
    ],
    "unity": [
        "unity", "performance",
        "dependencies", "architecture", "testing",
    ],
    "laravel-inertia": [
        "laravel", "vue", "frontend", "api", "database", "inertia", "typescript", "security", "contracts",
        "dependencies", "architecture", "testing",
    ],
    "electron-grpc": [
        "electron", "vue", "frontend", "desktop", "grpc", "typescript", "security", "contracts",
        "dependencies", "architecture", "testing",
    ],
    "node-grpc": [
        "node", "api", "database", "grpc", "typescript", "security", "contracts", "observability",
        "dependencies", "architecture", "testing",
    ],
    "python-desktop": [
        "desktop", "frontend", "api", "python", "security", "contracts",
        "dependencies", "architecture", "testing",
    ],
}


def sections(rules, sources=None):
    parts = []
    for name in dict.fromkeys(rules):
        if name not in (RULES if sources is None else sources):
            raise ValueError(f"Не найден набор правил: {name}")
        # У каждого набора один заголовок H1. В черновике он становится разделом H2.
        block = (RULES[name].read_text(encoding="utf-8") if sources is None else sources[name]).rstrip()
        title, _, content = block.partition("\n")
        if (not re.match(r"^# \S", title) or not re.search(r"(?m)^- \S", content)
                or re.search(r"(?m)^#+ |^<{7}|^={7}|^>{7}|\{\{|\}\}|\0", content)):
            raise ValueError(f"Проверь заголовок и список инструкций в rules/{name}.md.")
        parts.append("#" + block)
    return parts


def assemble(template, rules):
    base = TEMPLATES[template].read_text(encoding="utf-8").rstrip()
    return "\n\n".join([base] + sections(rules)) + "\n"


MARKER = "codex-rules:"
END = "<!-- codex-rules:end -->"
BLOCK = re.compile(
    r"(?m)^<!-- codex-rules:start v1 ([\w.,-]+) ([0-9a-f]{64}) -->\r?\n"
    r"([\s\S]*?)^<!-- codex-rules:end -->(?=\r?$)"
)


def checksum(selection, body):
    return digest((selection + "\n" + body.replace("\r\n", "\n")).encode())


def render(selection, newline, presets=PRESETS, sources=None):
    preset, *extra = selection.split(",")
    if preset != "-" and preset not in presets:
        raise ValueError(f"Неизвестный профиль: {preset}")
    parts = sections(presets.get(preset, []) + extra, sources)
    body = "\n\n".join(parts) + "\n"
    if not parts or MARKER in body or not re.fullmatch(r"[\w.,-]+", selection):
        raise ValueError("Проверь имена и содержимое наборов правил.")
    header = f"<!-- codex-rules:start v1 {selection} {checksum(selection, body)} -->"
    return (header + "\n" + body + END).replace("\n", newline)


def parse(text):
    match = BLOCK.search(text)
    if text.count(MARKER) != 2 or not match:
        raise ValueError("Нужна ровно одна целая пара маркеров codex-rules. Проверь AGENTS.md.")
    return match


def verified(match):
    selection, expected, body = match.groups()
    return checksum(selection, body) == expected


def plan(args, old, state, *, presets=PRESETS, sources=None):
    text = (old or b"").decode("utf-8")
    if "\0" in text:
        raise ValueError("AGENTS.md должен быть текстовым файлом UTF-8.")
    newline = "\r\n" if "\r\n" in text else "\n"
    selected = getattr(args, "selected", None)
    preset = getattr(args, "preset", None)
    selection = ",".join([preset or "-"] + list(dict.fromkeys(selected or [])))
    if args.command == "init":
        if MARKER in text:
            raise ValueError("В AGENTS.md уже есть маркеры. Проверь их или используй update.")
        if not preset and not selected:
            raise ValueError("Укажи --preset или --rules.")
        prefix = text or "# AGENTS.md"
        separator = newline if prefix.endswith("\n") else newline * 2
        return (prefix + separator + render(selection, newline) + newline).encode(), None

    match = parse(text)
    previous = match.group()
    if args.command == "rollback":
        if not verified(match):
            raise ValueError("Общий блок изменён вручную. Откат остановлен.")
        saved = read_optional(state / (match[2] + ".bak"))
        if not saved:
            raise ValueError("Нет локальной копии для этой версии блока.")
        block = saved.decode("utf-8")
        backup = parse(block)
        if backup.group() != block or not verified(backup):
            raise ValueError("Копия общего блока повреждена.")
        block = block.replace("\r\n", "\n").replace("\n", newline)
    else:
        if not preset and not selected:
            selection = match[1]
        if sources is not None:
            newline = "\r\n" if "\r\n" in previous else "\n"
        block = render(selection, newline, presets, sources)
        if not verified(match):
            if sources is None and args.command in ("diff", "update") and previous != block:
                show_diff(previous.encode(), block.encode(), "codex-rules")
            raise ValueError("Общий блок изменён вручную. Сохрани правки вне блока "
                             "и восстанови исходный блок перед обновлением.")
    result = text[:match.start()] + block + text[match.end():]
    return result.encode(), previous


def save(path, data, original):
    if len(data) > LIMIT:
        raise ValueError(f"Размер {path} превысит 1 МиБ.")
    with ExitStack() as cleanup:
        temp = stage(path.parent, data, cleanup)
        if read_optional(path) != original:
            raise ValueError(f"Файл изменился во время операции: {path}")
        if original is not None:
            if os.name != "nt":
                temp.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(temp, path)
        elif os.name == "nt":
            # В Windows rename откажется заменять появившийся файл.
            os.rename(temp, path)
        else:
            os.link(temp, path)


def run_project(args, root):
    path = root / "AGENTS.md"
    state = root / ".codex-rules"
    old = read_optional(path)
    if args.command == "rollback":
        check_state(state)
    new, previous = plan(args, old, state)
    if len(new) > LIMIT:
        raise ValueError("Размер AGENTS.md превысит 1 МиБ.")
    if new == old:
        print("OK")
        return 0
    if args.command in ("check", "diff", "audit") or getattr(args, "dry_run", False):
        if args.command == "diff" or getattr(args, "dry_run", False):
            show_diff(old, new, "AGENTS.md (новый)")
        else:
            print("OUTDATED")
        return 1
    write_update(path, old, new, previous if args.command == "update" else None)
    print(f"Обновлён {path}")
    return 0


def write_update(path, old, new, previous):
    state = path.parent / ".codex-rules"
    check_state(state)
    with writer_lock(state):
        if read_optional(path) != old:
            raise ValueError("AGENTS.md изменился во время операции.")
        if previous is not None:
            target = state / (parse(new.decode())[2] + ".bak")
            save(target, previous.encode(), read_optional(target))
        save(path, new, old)


def check_state(state):
    try:
        info = state.lstat()
    except FileNotFoundError:
        return
    if is_redirect(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Ожидался локальный каталог: {state}")


def sync(args):
    root = args.directory
    if not root.is_dir():
        raise ValueError(f"Не найден каталог: {root}")
    if args.command != "audit":
        return run_project(args, root)
    status = 0
    for child in sorted(root.iterdir()):
        if is_redirect(child.lstat()) or not child.is_dir() or child.name.startswith("."):
            continue
        print(f"{child.name}: ", end="")
        try:
            data = read_optional(child / "AGENTS.md")
            if data is None or MARKER.encode() not in data:
                print("MISSING" if data is None else "UNMANAGED")
                status = max(status, 1)
            else:
                status = max(status, run_project(args, child))
        except (OSError, ValueError) as error:
            print(f"ERROR {error}")
            status = 2
    return status


def main():
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command")
    for name, help_text in (
        ("init", "Добавить общие правила"),
        ("check", "Проверить актуальность"),
        ("diff", "Показать изменения"),
        ("update", "Обновить общие правила"),
        ("rollback", "Вернуть предыдущий общий блок"),
        ("audit", "Проверить проекты в дочерних каталогах"),
    ):
        sub = commands.add_parser(name, help=help_text, allow_abbrev=False)
        sub.add_argument("directory", type=Path, nargs="?", default=Path.cwd())
        if name in ("init", "update", "diff"):
            sub.add_argument("--preset", choices=sorted(PRESETS))
            sub.add_argument("--rules", choices=sorted(RULES), nargs="+", action="extend",
                             dest="selected", help="Дополнительные наборы")
        if name == "init":
            sub.add_argument("--dry-run", action="store_true")
    parser.add_argument("--template", choices=sorted(TEMPLATES), default="project",
                        help="Шаблон (по умолчанию project).")
    parser.add_argument("--rules", choices=sorted(RULES), nargs="+", action="extend", default=[],
                        metavar="RULE", help="Доступные наборы — " + ", ".join(sorted(RULES)))
    parser.add_argument("--output", type=Path,
                        help="Новый файл для черновика. По умолчанию вывод на экран.")
    args = parser.parse_args()
    try:
        if args.command:
            if args.output or args.rules or args.template != "project":
                parser.error("Параметры черновика несовместимы с подкомандой.")
            return sync(args)
        draft = assemble(args.template, args.rules)
        if args.output is None:
            sys.stdout.write(draft)
        else:
            with args.output.open("x", encoding="utf-8", newline="\n") as target:
                target.write(draft)
    except FileExistsError as error:
        if args.command:
            parser.error(str(error))
        parser.error(f"Файл уже существует: {args.output}. Выбери новое имя.")
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
