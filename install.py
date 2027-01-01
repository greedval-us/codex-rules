"""Установка, проверка и восстановление глобальных правил Codex. Python 3.8+."""

import argparse
import difflib
import hashlib
import os
import re
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen


REPO = "greedval-us/codex-rules"
RAW = f"https://raw.githubusercontent.com/{REPO}"
URL = f"{RAW}/main/global/AGENTS.md"
LOCAL = Path(__file__).resolve().parent / "global" / "AGENTS.md"
LIMIT = 1024 * 1024
SHA = re.compile(r"[0-9a-fA-F]{40}")
BACKUP_NAME = re.compile(
    r"AGENTS-[0-9]{8}-[0-9]{6}-(?:[0-9]{6}-(managed|local)-([a-f0-9]{64})|[a-z0-9_]{1,32})\.md"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def is_redirect(info):
    return stat.S_ISLNK(info.st_mode) or (
        os.name == "nt" and bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


def read_limited(source):
    data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Размер файла превышает 1 МиБ.")
    return data


def regular_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or is_redirect(info):
        raise ValueError(f"Ожидался обычный файл без перенаправления: {path}")
    return True


def read_optional(path):
    if not regular_file(path):
        return None
    with path.open("rb") as source:
        return read_limited(source)


def validate_rules(data):
    """Проверяем структуру правил, не принимая примеры кода за инструкции."""
    text = data.decode("utf-8-sig")
    if "\x00" in text:
        raise ValueError("В правилах найден нулевой байт.")
    title = False
    section = None
    filled = False
    fence = None
    comment = False
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = None
            continue
        if comment or line.startswith("<!--"):
            _, end, line = line.partition("-->")
            comment = not end
            line = line.strip()
            if not line:
                continue
        start = re.match(r"`{3,}|~{3,}", line)
        if start:
            fence = start.group()
            continue
        if re.match(r"^(<{7,}|={7,}|>{7,}|\|{7,})(?:\s|$)", line):
            raise ValueError(f"Маркер конфликта Git в строке {number}.")
        plain = re.sub(r"(`+).*?\1", "пример", line)
        if "{{" in plain or "}}" in plain:
            raise ValueError(f"Незаполненное поле шаблона в строке {number}.")
        if not title:
            if not re.match(r"^#\s+\S", line):
                raise ValueError("В начале файла нужен заголовок первого уровня.")
            title = True
        elif re.match(r"^#(?:\s|$)", line):
            raise ValueError(f"Повторный заголовок первого уровня в строке {number}.")
        elif re.match(r"^##(?:\s|$)", line):
            if line == "##":
                raise ValueError(f"Нет названия раздела в строке {number}.")
            if section and not filled:
                raise ValueError(f"Пустой раздел в строке {section}.")
            section, filled = number, False
        elif not re.match(r"^#{3,6}\s", line):
            filled = True
    if fence:
        raise ValueError("Не закрыт блок кода в правилах.")
    if comment:
        raise ValueError("Не закрыт комментарий в правилах.")
    if not section or not filled:
        raise ValueError("Нужен непустой раздел с заголовком второго уровня.")


def fetch(request):
    url = request if isinstance(request, str) else request.full_url
    with urlopen(request, timeout=20) as source:
        if source.status != 200 or source.geturl() != url:
            raise ValueError("Неожиданный ответ GitHub.")
        data = read_limited(source)
        length = source.headers.get("Content-Length")
        if length is not None and len(data) != int(length):
            raise ValueError("Неполный ответ GitHub.")
        return data


def resolve_ref(ref):
    if SHA.fullmatch(ref):
        return ref.lower()
    if (
        not re.fullmatch(r"[\w.+/-]{1,255}", ref)
        or ".." in ref
        or any(not p or p.startswith(".") or p.endswith((".", ".lock")) for p in ref.split("/"))
    ):
        raise ValueError("Для --ref укажи имя тега, ветки или полный SHA коммита.")
    url = f"https://api.github.com/repos/{REPO}/commits/{quote(ref, safe='')}"
    commit = fetch(Request(url, headers={"Accept": "application/vnd.github.sha"}))
    sha = commit.decode("ascii").strip()
    if not SHA.fullmatch(sha):
        raise ValueError("GitHub не вернул полный SHA коммита.")
    return sha.lower()


def get_rules(local, ref=None):
    if local:
        data = read_optional(LOCAL)
        if data is None:
            raise ValueError(f"Нет локального файла {LOCAL}.")
    elif ref is not None:
        sha = resolve_ref(ref)
        data = fetch(f"{RAW}/{sha}/global/AGENTS.md")
        print(f"Версия для повторной установки: --ref {sha}")
    else:
        data = fetch(URL)
    validate_rules(data)
    return data


@contextmanager
def writer_lock(home):
    # Удаление файла блокировки может разделить конкурирующие процессы между разными файлами.
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = home / ".codex-rules.lock"
    regular_file(path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise OSError(f"Не удалось получить блокировку {path}. "
                          "Проверь, не запущен ли другой установщик.") from error
        yield
    finally:
        os.close(fd)


def stage(directory, data, cleanup):
    with tempfile.NamedTemporaryFile(dir=directory, prefix="codex-rules-", delete=False) as stream:
        path = Path(stream.name)
        cleanup.callback(path.unlink, missing_ok=True)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def backup_directory(home, create=False):
    directory = home / "codex-rules-backups"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or is_redirect(info):
        raise ValueError(f"Недопустимый каталог резервных копий: {directory}")
    return directory


def backup(home, old, managed):
    directory = backup_directory(home, create=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    kind = "managed" if managed else "local"
    path = directory / f"AGENTS-{stamp}-{kind}-{digest(old)}.md"
    with ExitStack() as cleanup:
        tmp = stage(directory, old, cleanup)
        if regular_file(path):
            raise ValueError("Имя резервной копии уже занято. Повтори установку.")
        os.replace(tmp, path)
    print(f"Резервная копия: {path}")


def backups(home):
    directory = backup_directory(home)
    if directory is None:
        return []
    entries = []
    for path in directory.iterdir():
        match = BACKUP_NAME.fullmatch(path.name)
        if match and regular_file(path):
            entries.append((path, match[1], match[2]))
    return sorted(entries, key=lambda e: (e[0].stat().st_mtime_ns, e[0].name), reverse=True)


def list_backups(home):
    entries = backups(home)
    if not entries:
        print("Резервных копий нет.")
    for pos, (path, kind, _) in enumerate(entries):
        label = {"managed": "установщик", "local": "локальная", None: "старая копия"}[kind]
        print(f"{path.name}  {label}" + ("  [latest]" if pos == 0 else ""))
    return 0


def load_backup(home, name):
    # Никогда не строим путь из аргумента пользователя.
    for path, kind, expected in backups(home):
        if name not in ("latest", path.name):
            continue
        data = read_optional(path)
        if data is None or (expected and digest(data) != expected):
            raise ValueError(f"Копия исчезла или повреждена: {path.name}")
        if kind == "managed":
            validate_rules(data)
        elif kind is None:
            data.decode("utf-8-sig")
            if b"\x00" in data:
                raise ValueError("Старая копия содержит нулевой байт.")
            print("Старая копия без контрольной суммы. Считаю её локальной.", file=sys.stderr)
        print(f"Выбрана копия: {path.name}")
        return data, kind == "managed", path.name
    raise ValueError("Копия не найдена. Проверь список через --list-backups.")


def show_diff(old, rules, source):
    if old is None and not rules:
        print("Будет создан пустой AGENTS.md.")
        return
    before = (old or b"").decode("utf-8", errors="backslashreplace")
    after = rules.decode("utf-8", errors="backslashreplace")
    if before.replace("\r\n", "\n") == after.replace("\r\n", "\n"):
        print("Различаются только окончания строк CRLF и LF.")
        return
    for line in difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile="AGENTS.md", tofile=source,
    ):
        safe = "".join(
            c if c.isprintable() or c in "\t\n" else ascii(c)[1:-1] for c in line
        )
        sys.stdout.write(safe)
        if not line.endswith("\n"):
            print("\n\\ Нет перевода строки в конце файла")


def apply_rules(home, rules, managed, preview, force, diff, source, *, expected=None):
    target = home / "AGENTS.md"
    state = home / ".codex-rules.sha256"
    old = read_optional(target)
    saved = read_optional(state)
    if expected is not None and (old, saved) != expected:
        raise ValueError("Профиль изменился во время синхронизации.")
    old_managed = old is not None and saved is not None and saved.strip() == digest(old).encode()
    # После отката локальный файл нельзя считать версией, установленной из репозитория.
    fingerprint = (("" if managed else "local:") + digest(rules) + "\n").encode("ascii")
    changed = old != rules
    if not changed and saved == fingerprint:
        print(f"Файл и контрольная сумма совпадают с выбранной версией: {target}")
        return 0

    if diff and changed:
        show_diff(old, rules, source)
    protected = old is not None and not old_managed
    local_marker = managed and saved == b"local:" + fingerprint
    if protected and not force and (changed or local_marker):
        raise ValueError(
            f"В {target} есть свои правила или неизвестна их версия. "
            "Для подтверждения замены укажи --force."
        )
    if preview:
        if not changed:
            print(f"Файл совпадает. Требуется обновить {state.name}.")
        elif old is None:
            print(f"Не установлен: {target}")
        else:
            print(f"Выбранная версия отличается: {target}")
        return 1

    with ExitStack() as cleanup:
        new_state = stage(home, fingerprint, cleanup)
        if changed:
            new_rules = stage(home, rules, cleanup)
            if old is not None:
                backup(home, old, old_managed)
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
                f"Проверь AGENTS.md и повтори операцию без --force с тем же источником ({source})."
            ) from error

    if changed:
        print(f"Правила установлены: {target}. Открой новую сессию Codex.")
    else:
        print(f"Контрольная сумма обновлена: {state}")
    if not managed and expected is None:
        print("Восстановлены локальные правила. Замена потребует --force.")
    return 0


GLOBAL_MARKER = "codex-rules-global:"
GLOBAL_BLOCK = re.compile(
    r"(?m)^<!-- codex-rules-global:start v1 ([a-f0-9]{64}) -->\r?\n"
    r"([\s\S]*?)^<!-- codex-rules-global:end -->(?=\r?$)"
)


def codex_home():
    root = os.environ.get("CODEX_HOME")
    return Path(root).expanduser() if root else Path.home() / ".codex"


def global_body(rules):
    validate_rules(rules)
    levels = read_optional(LOCAL.with_name("levels.md"))
    if not levels:
        raise ValueError("Нет локального описания уровней global/levels.md.")
    body = rules.decode("utf-8-sig").rstrip() + "\n\n#" + levels.decode("utf-8").strip() + "\n"
    body = body.replace("\r\n", "\n")
    validate_rules(body.encode())
    if GLOBAL_MARKER in body or "codex-rules:" in body or "\r" in body:
        raise ValueError("Некорректный источник глобальных правил.")
    return body


def global_plan(old, rules, saved, initial=False):
    text = (old or b"").decode("utf-8")
    if "\x00" in text or "codex-rules:" in text:
        raise ValueError("Проверь глобальный AGENTS.md и путь профиля.")
    body = global_body(rules)
    match = GLOBAL_BLOCK.search(text)
    if GLOBAL_MARKER in text:
        if (text.count(GLOBAL_MARKER) != 2 or not match
                or digest(match[2].replace("\r\n", "\n").encode()) != match[1]):
            raise ValueError("Повреждены маркеры или изменён глобальный блок.")
        before, after = text[:match.start()], text[match.end():]
        newline = "\r\n" if "\r\n" in match[0] else "\n"
    elif not initial:
        raise ValueError("Сначала подключи глобальный блок через install.py --merge.")
    else:
        # Мигрируем целый файл только при известной контрольной сумме установщика.
        managed = old is not None and saved and saved.strip() == digest(old).encode()
        newline = "\r\n" if "\r\n" in text else "\n"
        before = "" if managed else text
        if before:
            before += newline if before.endswith("\n") else newline * 2
        after = newline
    header = f"<!-- codex-rules-global:start v1 {digest(body.encode())} -->"
    block = (header + "\n" + body + "<!-- codex-rules-global:end -->").replace("\n", newline)
    new = (before + block + after).encode()
    if len(new) > LIMIT:
        raise ValueError("Глобальный AGENTS.md превысит 1 МиБ.")
    return new


def sync_global(home, rules, apply=False, *, initial=False, diff=False):
    if home.exists() and is_redirect(home.lstat()):
        raise ValueError("Ожидался локальный профиль без перенаправления.")
    target = home / "AGENTS.md"
    state = home / ".codex-rules.sha256"
    override = home / "AGENTS.override.md"
    if (read_optional(override) or b"").strip():
        raise ValueError("Активен глобальный AGENTS.override.md.")
    old, saved = read_optional(target), read_optional(state)
    new = global_plan(old, rules, saved, initial)
    if new == old:
        return "OK"
    if diff:
        show_diff(old, new, "AGENTS.md (глобальный блок)")
    if not apply:
        return "OUTDATED"
    with writer_lock(home):
        if (read_optional(override) or b"").strip():
            raise ValueError("Профиль изменился во время синхронизации.")
        # Локальная метка защищает смешанный файл от обычной полной установки.
        apply_rules(home, new, False, False, True, False, "global/AGENTS.md", expected=(old, saved))
        if read_optional(target) != new:
            raise ValueError("Глобальный файл изменился после записи.")
    return "UPDATED"


def install(home, rules, check=False, force=False, diff=False, restore=None):
    preview = check or diff
    if force and preview:
        raise ValueError("--force нельзя совмещать с проверкой без записи.")
    override = home / "AGENTS.override.md"
    if (read_optional(override) or b"").strip():
        print(f"Внимание! Приоритет имеет {override}.", file=sys.stderr)

    regular_file(home / "AGENTS.md")
    regular_file(home / ".codex-rules.sha256")
    if restore is not None and not home.is_dir():
        raise ValueError("Резервных копий нет.")
    with nullcontext() if preview else writer_lock(home):
        source = "global/AGENTS.md"
        managed = True
        if restore is not None:
            rules, managed, source = load_backup(home, restore)
        return apply_rules(home, rules, managed, preview, force, diff, source)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            encoding = stream.encoding if stream.isatty() else "utf-8"
            stream.reconfigure(encoding=encoding, errors="backslashreplace")

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--merge", action="store_true", help="Обновить только глобальный блок")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--local", action="store_true", help="взять global/AGENTS.md без сети")
    source.add_argument("--ref", metavar="REF", help="ветка, тег или полный SHA коммита GitHub")
    source.add_argument("--list-backups", action="store_true", help="показать локальные копии")
    source.add_argument("--restore", metavar="NAME", help="восстановить копию по имени или latest")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="проверить файл и сумму без записи")
    mode.add_argument("--diff", action="store_true", help="как --check, с выводом отличий")
    mode.add_argument("--force", action="store_true", help="подтвердить замену локальных правок")
    args = parser.parse_args()
    if args.list_backups and (args.check or args.diff or args.force):
        parser.error("--list-backups используется отдельно")
    try:
        home = codex_home()
        if args.merge and (args.restore or args.list_backups or args.force):
            parser.error("--merge несовместим с --restore, --list-backups и --force")
        if args.list_backups:
            return list_backups(home)
        rules = None
        if args.restore is None:
            ref = "main" if args.diff and not args.local and args.ref is None else args.ref
            rules = get_rules(args.local, ref)
        if args.merge:
            status = sync_global(home, rules, not (args.check or args.diff),
                                 initial=True, diff=args.diff)
            print(status)
            return int(status == "OUTDATED")
        return install(home, rules, check=args.check, force=args.force,
                       diff=args.diff, restore=args.restore)
    except (OSError, ValueError, HTTPException, RuntimeError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
