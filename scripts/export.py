"""CSV / JSON export of stored listing data."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable

if __package__:
    from .common import protect_file
else:
    from common import protect_file

CSV_COLUMNS = [
    "item_id",
    "title",
    "price",
    "area",
    "seller",
    "seller_id",
    "credit_level",
    "condition",
    "free_ship",
    "publish_time",
    "want_num",
    "url",
    "seller_url",
]

# Untrusted seller text that starts like a spreadsheet formula is neutralized
# with a leading apostrophe (OWASP CSV-injection / OCSV mitigation): Excel,
# LibreOffice and Google Sheets would otherwise evaluate "=..." / "+..." etc.
_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def neutralize_csv_field(value: str) -> str:
    """Prefix-quote a string that a spreadsheet would execute as a formula."""
    s = str(value)
    if s.startswith(_INJECTION_PREFIXES):
        return "'" + s
    return s


def _row(item: dict[str, Any]) -> list[str]:
    d = {
        "free_ship": "是" if item.get("free_ship") else "否",
        "url": f"https://www.goofish.com/item?id={item['item_id']}",
        "seller_url": (
            f"https://www.goofish.com/user?userId={item['seller_id']}"
            if item.get("seller_id")
            else ""
        ),
    }
    return [neutralize_csv_field(str(item.get(c) if c not in d else d[c]) or "") for c in CSV_COLUMNS]


def write_items_csv(path: Path | str, items: Iterable[dict[str, Any]]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig so Excel on Windows opens Chinese correctly.
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_COLUMNS)
        for item in items:
            writer.writerow(_row(item))
    protect_file(path)
    return path


def write_items_json(path: Path | str, items: Iterable[dict[str, Any]]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(list(items), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    protect_file(path)
    return path
