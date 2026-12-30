"""Сборка черновика проектных инструкций из локальных файлов. Python 3.8+."""

import argparse
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
TEMPLATES = {p.parent.name: p for p in sorted(ROOT.glob("templates/*/AGENTS.md"))}
RULES = {p.stem: p for p in sorted(ROOT.glob("rules/*.md"))}


def assemble(template, rules):
    parts = [TEMPLATES[template].read_text(encoding="utf-8").rstrip()]
    for name in dict.fromkeys(rules):
        # У каждого набора один заголовок H1. В черновике он становится разделом H2.
        block = RULES[name].read_text(encoding="utf-8").rstrip()
        parts.append("#" + block)
    return "\n\n".join(parts) + "\n"


def main():
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--template", choices=sorted(TEMPLATES), default="project",
                        help="Шаблон (по умолчанию project).")
    parser.add_argument("--rules", choices=sorted(RULES), nargs="+", action="extend", default=[],
                        metavar="RULE", help="Доступные наборы — " + ", ".join(sorted(RULES)))
    parser.add_argument("--output", type=Path,
                        help="Новый файл для черновика. По умолчанию вывод на экран.")
    args = parser.parse_args()
    try:
        draft = assemble(args.template, args.rules)
        if args.output is None:
            sys.stdout.write(draft)
        else:
            with args.output.open("x", encoding="utf-8", newline="\n") as target:
                target.write(draft)
    except FileExistsError:
        parser.error(f"Файл уже существует: {args.output}. Выбери новое имя.")
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
