"""CSV / JSON export of stored listing data.

Every writer here is a protected on-disk exit (P1-c): files are created at
0600 via ``common.write_bytes_private`` (no write-then-chmod window), parents
are private dirs, and string cells that start like a spreadsheet formula are
neutralized (CSV injection).  Callers must have confined the target path to
the data dir (``common.ensure_within_data_dir``, 部署红线 4).
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Iterable

if __package__:
    from .common import write_bytes_private
else:
    from common import write_bytes_private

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

TREND_COLUMNS = [
    "time",
    "batch_id",
    "keyword",
    "count",
    "min",
    "median",
    "max",
    "mean",
    "p25",
    "p75",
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
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(CSV_COLUMNS)
    for item in items:
        writer.writerow(_row(item))
    # utf-8-sig so Excel on Windows opens Chinese correctly.
    return write_bytes_private(path, buf.getvalue().encode("utf-8-sig"))


def write_items_json(path: Path | str, items: Iterable[dict[str, Any]]) -> Path:
    payload = json.dumps(list(items), ensure_ascii=False, indent=2)
    return write_bytes_private(path, payload.encode("utf-8"))


def write_trend_csv(path: Path | str, rows: list[dict[str, Any]]) -> Path:
    """Trend statistics CSV (P1-c): the same 0600-at-creation + CSV-injection
    protection as write_items_csv.  The keyword column is user/DB text, so
    every cell goes through neutralize_csv_field; empty rows -> empty file."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    if rows:
        writer.writerow(TREND_COLUMNS)
        for r in rows:
            writer.writerow(
                [
                    neutralize_csv_field(
                        "" if r.get(c) is None else str(r.get(c))
                    )
                    for c in TREND_COLUMNS
                ]
            )
    return write_bytes_private(path, buf.getvalue().encode("utf-8-sig"))
