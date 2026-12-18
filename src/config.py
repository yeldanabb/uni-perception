"""Чтение списков вузов и ключевых слов, пропуск строк-комментариев."""
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(name):
    with open(ROOT / "config" / name, encoding="utf-8") as f:
        lines = [l for l in f if l.strip() and not l.lstrip().startswith("#")]
    return list(csv.DictReader(lines))


def universities():
    return _read("universities.csv")


def keywords():
    return _read("keywords.csv")
