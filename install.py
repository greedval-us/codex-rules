"""Установка и обновление глобальных правил Codex. Python 3.8+."""

import argparse
import hashlib
import os
import sys
import tempfile
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen


URL = "https://raw.githubusercontent.com/greedval-us/codex-rules/main/global/AGENTS.md"
LOCAL = Path(__file__).resolve().parent / "global" / "AGENTS.md"
LIMIT = 1024 * 1024


def get_rules(local):
    with (LOCAL.open("rb") if local else urlopen(URL, timeout=20)) as source:
        data = source.read(LIMIT + 1)
        if not local:
            length = source.headers.get("Content-Length")
            if source.status != 200 or (length and len(data) != int(length)):
                raise ValueError("Не удалось получить файл правил целиком.")
    if len(data) > LIMIT:
        raise ValueError("Файл правил превышает 1 МиБ.")
    text = data.decode("utf-8-sig").strip()
    if not text.startswith("# ") or "\x00" in text or "\n## " not in text:
        raise ValueError("Источник не похож на AGENTS.md. Проверь содержимое файла.")
    return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_optional(path):
    if path.is_symlink():
        raise ValueError(f"Путь ведёт на символическую ссылку, замена отменена: {path}")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def write_atomic(path, data, previous):
    # Временный файл на том же диске позволяет заменить файл одной операцией.
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        if read_optional(path) != previous:
            raise ValueError(f"Файл изменился во время установки: {path}. Повтори запуск.")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def install(home, rules, check=False, force=False):
    target = home / "AGENTS.md"
    state = home / ".codex-rules.sha256"
    override = home / "AGENTS.override.md"
    if override.is_file() and override.read_bytes().strip():
        print(f"Внимание! Приоритет имеет {override}.", file=sys.stderr)

    old = read_optional(target)
    saved = read_optional(state)
    fingerprint = (digest(rules) + "\n").encode("ascii")
    if old == rules:
        if not check and saved != fingerprint:
            write_atomic(state, fingerprint, saved)
        print(f"Правила актуальны: {target}")
        return 0

    if old and not force and (saved is None or saved.strip() != digest(old).encode("ascii")):
        raise ValueError(
            f"В {target} есть свои правила. Файл сохранён без изменений. "
            "Для замены с резервной копией запусти с --force."
        )
    if check:
        print(f"Доступно обновление: {target}" if old is not None else f"Не установлен: {target}")
        return 1

    home.mkdir(parents=True, exist_ok=True)
    if old is not None:
        backups = home / "codex-rules-backups"
        backups.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        with tempfile.NamedTemporaryFile(
            dir=backups, prefix=f"AGENTS-{stamp}-", suffix=".md", delete=False
        ) as backup:
            backup.write(old)
        print(f"Резервная копия: {backup.name}")

    write_atomic(target, rules, old)
    write_atomic(state, fingerprint, saved)
    print(f"Правила установлены: {target}. Открой новую сессию Codex.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", action="store_true", help="взять global/AGENTS.md рядом со скриптом")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="проверить без записи")
    mode.add_argument("--force", action="store_true", help="заменить локальные правки с резервной копией")
    args = parser.parse_args()
    try:
        root = os.environ.get("CODEX_HOME")
        home = Path(root).expanduser() if root else Path.home() / ".codex"
        return install(home, get_rules(args.local), args.check, args.force)
    except (OSError, ValueError, HTTPException) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
