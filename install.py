"""Установка и обновление глобальных правил Codex. Python 3.8+."""

import argparse
import difflib
import hashlib
import os
import stat
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen


URL = "https://raw.githubusercontent.com/greedval-us/codex-rules/main/global/AGENTS.md"
LOCAL = Path(__file__).resolve().parent / "global" / "AGENTS.md"
LIMIT = 1024 * 1024


def read_limited(source):
    data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Размер файла превышает 1 МиБ.")
    return data


def get_rules(local):
    if local:
        with LOCAL.open("rb") as source:
            data = read_limited(source)
    else:
        with urlopen(URL, timeout=20) as source:
            if source.status != 200 or source.geturl() != URL:
                raise ValueError("Неожиданный ответ при загрузке правил с GitHub.")
            data = read_limited(source)
            length = source.headers.get("Content-Length")
            if length is not None and len(data) != int(length):
                raise ValueError("Не удалось получить файл правил целиком.")

    text = data.decode("utf-8-sig").strip()
    if not text.startswith("# ") or "\x00" in text or "\n## " not in text:
        raise ValueError("Источник не похож на AGENTS.md. Проверь содержимое файла.")
    if text.startswith("# {{"):
        raise ValueError("Вместо глобальных правил получен незаполненный шаблон.")
    return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def is_redirect(info):
    # В Windows каталог резервных копий может быть точкой соединения (junction).
    return stat.S_ISLNK(info.st_mode) or (
        os.name == "nt" and bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


def read_optional(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or is_redirect(info):
        raise ValueError(f"Ожидался обычный файл без перенаправления: {path}")
    with path.open("rb") as source:
        return read_limited(source)


def stage(directory, data, cleanup, prefix="codex-rules-", suffix=".tmp"):
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix=prefix, suffix=suffix, delete=False
    ) as stream:
        path = Path(stream.name)
        cleanup.callback(path.unlink, missing_ok=True)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def backup(home, old):
    directory = home / "codex-rules-backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or is_redirect(info):
        raise ValueError(f"Недопустимый каталог резервных копий: {directory}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    with ExitStack() as cleanup:
        path = stage(directory, old, cleanup, f"AGENTS-{stamp}-", ".md")
        cleanup.pop_all()
    print(f"Резервная копия: {path}")


def show_diff(old, rules):
    before = (old or b"").decode("utf-8", errors="backslashreplace")
    after = rules.decode("utf-8")
    if before.replace("\r\n", "\n") == after.replace("\r\n", "\n"):
        print("Различаются только окончания строк CRLF и LF.")
        return
    for line in difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile="AGENTS.md", tofile="global/AGENTS.md",
    ):
        # Не передавай управляющие последовательности из файла в терминал.
        safe = "".join(
            c if c.isprintable() or c in "\t\n" else ascii(c)[1:-1] for c in line
        )
        sys.stdout.write(safe)
        if not line.endswith("\n"):
            print("\n\\ Нет перевода строки в конце файла")


def install(home, rules, check=False, force=False, diff=False):
    if force and (check or diff):
        raise ValueError("--force нельзя совмещать с проверкой без записи.")
    target = home / "AGENTS.md"
    state = home / ".codex-rules.sha256"
    override = home / "AGENTS.override.md"
    if (read_optional(override) or b"").strip():
        print(f"Внимание! Приоритет имеет {override}.", file=sys.stderr)

    old = read_optional(target)
    saved = read_optional(state)
    fingerprint = (digest(rules) + "\n").encode("ascii")
    changed = old != rules
    if not changed and saved == fingerprint:
        print(f"Правила и контрольная сумма актуальны: {target}")
        return 0

    if diff and changed:
        show_diff(old, rules)
    if changed and old is not None and not force:
        if saved is None or saved.strip() != digest(old).encode("ascii"):
            raise ValueError(
                f"В {target} есть свои правила или неизвестна их версия. "
                "Для замены с резервной копией укажи --force."
            )
    if check or diff:
        if not changed:
            print(f"Правила совпадают. Для восстановления {state.name} запусти установку.")
        elif old is None:
            print(f"Не установлен: {target}")
        else:
            print(f"Доступно обновление: {target}")
        return 1

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Готовим оба файла до первой замены, чтобы вовремя обнаружить нехватку места.
    with ExitStack() as cleanup:
        new_state = stage(home, fingerprint, cleanup)
        if changed:
            new_rules = stage(home, rules, cleanup)
            if old is not None:
                backup(home, old)
            if read_optional(state) != saved or read_optional(target) != old:
                raise ValueError("Файлы изменились во время установки. Повтори проверку.")
            os.replace(new_rules, target)
        try:
            if read_optional(target) != rules or read_optional(state) != saved:
                raise ValueError("Файлы изменились во время установки.")
            os.replace(new_state, state)
        except (OSError, ValueError) as error:
            raise ValueError(
                f"Не удалось сохранить {state.name}: {error}. "
                "Проверь AGENTS.md и повтори установку из того же источника без --force."
            ) from error

    if changed:
        print(f"Правила установлены: {target}. Открой новую сессию Codex.")
    else:
        print(f"Контрольная сумма восстановлена: {state}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--local", action="store_true", help="взять global/AGENTS.md рядом со скриптом")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="проверить правила и сумму без записи")
    mode.add_argument("--diff", action="store_true", help="как --check, с выводом отличий в терминал")
    mode.add_argument("--force", action="store_true", help="заменить локальные правки с резервной копией")
    args = parser.parse_args()
    try:
        root = os.environ.get("CODEX_HOME")
        home = Path(root).expanduser() if root else Path.home() / ".codex"
        return install(home, get_rules(args.local), check=args.check, force=args.force, diff=args.diff)
    except (OSError, ValueError, HTTPException, RuntimeError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
