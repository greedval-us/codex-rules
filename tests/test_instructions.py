"""Проверки файлов репозитория без сети и сторонних библиотек."""

import re
import subprocess
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

import install


ROOT = Path(__file__).resolve().parents[1]
GLOBAL = ROOT / "global/AGENTS.md"
TEMPLATE = ROOT / "templates/project/AGENTS.md"
CONFLICT = re.compile(r"^\s*(?:<{7,}|={7,}|>{7,}|\|{7,})(?:\s|$)")
FIELD = re.compile(r"\{\{[^{}\n]+\}\}")
LINK = re.compile(r'\[[^\]]*\]\((?:<([^>]+)>|([^\s)]+))(?:\s+"[^"]*")?\)')


def repository_files():
    if (ROOT / ".git").exists():
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        return [ROOT / name for name in names.decode("utf-8").split("\0") if name]
    # В распакованном архиве Git может отсутствовать.
    patterns = ("*.md", "*.py", ".gitattributes", ".gitignore", "tests/*.py",
                "global/*.md", "templates/*/*.md", ".github/workflows/*.y*ml")
    return [file for pattern in patterns for file in ROOT.glob(pattern) if file.is_file()]


def prose(lines):
    """Пропускаем ограждённые блоки кода, сохраняя номера строк."""
    fence = None
    for number, line in enumerate(lines, 1):
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = None
            continue
        opening = re.match(r"\s*(`{3,}|~{3,})", line)
        if opening:
            fence, start = opening.group(1), number
        else:
            yield number, line
    if fence:
        raise ValueError(f"Строка {start}. Не закрыт блок кода.")


def check_template(text):
    # В шаблоне поля нужны и внутри строчного кода, например `{{команда}}`.
    first = text.partition("\n")[0]
    if not first.startswith("# ") or not FIELD.fullmatch(first[2:]):
        raise ValueError("В заголовке шаблона требуется поле с названием проекта.")
    rows = list(prose(text.splitlines()))
    body = "\n".join(line for _, line in rows)
    for section in re.split(r"^##[ \t]+", body, flags=re.MULTILINE)[1:]:
        title, _, content = section.partition("\n")
        if not FIELD.search(content):
            raise ValueError(f"Нет полей в разделе «{title}».")
    for number, line in rows:
        fields = FIELD.findall(line)
        if any(not field[2:-2].strip() for field in fields):
            raise ValueError(f"Строка {number}. Пустое поле шаблона.")
        rest = FIELD.sub("", line)
        if "{" in rest or "}" in rest:
            raise ValueError(f"Строка {number}. Нарушены границы поля шаблона.")
    install.validate_rules(FIELD.sub("Значение", text).encode("utf-8"))


class InstructionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = repository_files()
        cls.documents = [file for file in cls.files if file.suffix == ".md"]

    def test_text_files(self):
        for file in self.files:
            if file.suffix not in (".md", ".py", ".yml", ".yaml") and file.name not in (
                ".gitattributes", ".gitignore"
            ):
                continue
            with self.subTest(file=file.relative_to(ROOT)):
                text = file.read_bytes().decode("utf-8")
                self.assertFalse(text.startswith("\ufeff"), "Обнаружен BOM")
                self.assertFalse("\r" in text, "Используй LF")
                self.assertTrue(text.endswith("\n"), "Нет перевода строки в конце файла")
                lines = text.splitlines()
                rows = prose(lines) if file.suffix == ".md" else enumerate(lines, 1)
                for number, line in rows:
                    self.assertIsNone(CONFLICT.match(line), f"Строка {number}. Конфликт Git")

    def test_global_rules(self):
        install.validate_rules(GLOBAL.read_bytes())

    def test_template_fields(self):
        check_template(TEMPLATE.read_text(encoding="utf-8"))

    def test_markdown_headings(self):
        self.assertIn(ROOT / "README.md", self.documents)
        for file in self.documents:
            with self.subTest(file=file.relative_to(ROOT)):
                level = 0
                for number, line in prose(file.read_text(encoding="utf-8").splitlines()):
                    if not line.startswith("#"):
                        continue
                    heading = re.fullmatch(r"(#{1,6})[ \t]+\S.*", line)
                    self.assertIsNotNone(heading, f"Строка {number}. Проверь заголовок")
                    current = len(heading.group(1))
                    self.assertLessEqual(current, level + 1, f"Строка {number}. Пропущен уровень")
                    self.assertFalse(level and current == 1, f"Строка {number}. Повторный H1")
                    level = current
                self.assertGreater(level, 0, "Отсутствует заголовок H1")

    def test_relative_links(self):
        paths = {file.relative_to(ROOT).as_posix() for file in self.files}
        for file in self.documents:
            for number, line in prose(file.read_text(encoding="utf-8").splitlines()):
                line = re.sub(r"(`+).*?\1", "", line)
                for match in LINK.finditer(line):
                    url = urlsplit(match.group(1) or match.group(2))
                    if url.scheme or url.netloc or not url.path:
                        continue
                    with self.subTest(file=file.relative_to(ROOT), line=number, link=url.path):
                        target = (file.parent / unquote(url.path)).resolve().relative_to(ROOT)
                        self.assertIn(target.as_posix(), paths, "Файл ссылки отсутствует")
                        self.assertTrue((ROOT / target).is_file())
