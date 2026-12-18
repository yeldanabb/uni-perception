"""Сохранение записей в Excel: один файл на пару (платформа, вуз)."""
from pathlib import Path

import pandas as pd

from .schema import COLUMNS, Record

RAW = Path(__file__).resolve().parent.parent / "data" / "raw"


def save_records(records, platform, university):
    """Добавляет записи к файлу data/raw/<platform>_<university>.xlsx.

    Дубликаты (одинаковые platform + record_type + post_id) отбрасываются,
    поэтому скрипт можно запускать повторно.
    """
    if not records:
        print("Нечего сохранять.")
        return None
    RAW.mkdir(parents=True, exist_ok=True)
    path = RAW / f"{platform}_{university}.xlsx"
    new = pd.DataFrame([r.to_dict() if isinstance(r, Record) else r for r in records],
                       columns=COLUMNS)
    if path.exists():
        old = pd.read_excel(path, dtype={"post_id": str, "parent_id": str})
        new = pd.concat([old, new], ignore_index=True)
    new["post_id"] = new["post_id"].astype(str)
    new = new.drop_duplicates(subset=["platform", "record_type", "post_id"])
    new.to_excel(path, index=False)
    print(f"Сохранено {len(new)} записей -> {path}")
    return path
