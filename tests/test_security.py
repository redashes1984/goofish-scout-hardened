"""Offline unit tests for the P1 hardening patches (no network, no browser).

Covers: cookie domain allowlist, redirect refusal, API read-only allowlist,
CSV/Markdown/text sanitization, id whitelist, parameter clamps, keyword
cooldown, and on-disk permission policy.
"""

import csv
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import httpx  # used only for an empty Cookies jar in the stub client

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from analyze import _table, escape_md, render_report  # noqa: E402
from common import (  # noqa: E402
    Item,
    MAX_PAGES,
    RateLimitedError,
    XianyuError,
    dump_json_atomic,
    ensure_private_dir,
)
from export import neutralize_csv_field, write_items_csv  # noqa: E402
from mtop import ALLOWED_APIS, MtopClient, _safe_cookie_domain  # noqa: E402
from parser import item_from_card  # noqa: E402
from spider import crawl  # noqa: E402
from store import connect, get_last_run_ts, save_batch  # noqa: E402
from test_parser import card  # noqa: E402
from xianyu import _clamp_rows, _enforce_keyword_cooldown  # noqa: E402


def load_json_text(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


class FakeResp:
    """Minimal httpx.Response stand-in for the redirect guard."""

    def __init__(self, status_code: int, location: str = "https://evil.example/"):
        self.status_code = status_code
        self.headers = {"location": location}
        self.text = "302"

    def json(self):
        raise ValueError("not json")


class FakeHttp:
    """httpx.Client stand-in: serves one canned response, records call count."""

    def __init__(self, resp):
        self.resp = resp
        self.cookies = httpx.Cookies()
        self.calls = 0

    def post(self, *a, **kw):
        self.calls += 1
        return self.resp

    def close(self):
        pass


class TestCookieDomainAllowlist(unittest.TestCase):
    def test_normalize_empty_domain(self):
        self.assertEqual(_safe_cookie_domain(""), ".goofish.com")
        self.assertEqual(_safe_cookie_domain(None), ".goofish.com")
        self.assertEqual(_safe_cookie_domain("  "), ".goofish.com")

    def test_allowlisted_domains(self):
        self.assertEqual(_safe_cookie_domain("goofish.com"), ".goofish.com")
        self.assertEqual(_safe_cookie_domain(".goofish.com"), ".goofish.com")
        self.assertEqual(_safe_cookie_domain("www.goofish.com"), ".www.goofish.com")
        self.assertEqual(
            _safe_cookie_domain("h5api.m.goofish.com"), ".h5api.m.goofish.com"
        )
        self.assertEqual(_safe_cookie_domain(".GOOFISH.COM"), ".goofish.com")

    def test_foreign_domains_dropped(self):
        for d in ("evil.com", "goofish.com.evil.cn", "xevil.com", "sub.evil.goofish.com.evil.io"):
            self.assertIsNone(_safe_cookie_domain(d), d)

    def test_client_jar_sanitized(self):
        c = MtopClient([
            {"name": "unb", "value": "1", "domain": ""},
            {"name": "tk", "value": "2", "domain": ".www.goofish.com"},
            {"name": "spy", "value": "3", "domain": "evil.com"},
        ])
        try:
            names = {ck.name: ck.domain for ck in c._client.cookies.jar}
            self.assertEqual(names.get("unb"), ".goofish.com")
            self.assertEqual(names.get("tk"), ".www.goofish.com")
            self.assertNotIn("spy", names)
        finally:
            c.close()

    def test_follow_redirects_disabled(self):
        c = MtopClient([])
        try:
            self.assertFalse(c._client.follow_redirects)
        finally:
            c.close()

    def test_redirect_response_raises_rate_limited(self):
        c = MtopClient([])
        try:
            c._client = FakeHttp(FakeResp(302))
            with self.assertRaises(RateLimitedError):
                c.request(list(ALLOWED_APIS)[0], {})
            self.assertEqual(c._client.calls, 1)
        finally:
            c.close()


class TestApiAllowlist(unittest.TestCase):
    def test_allowed_set_is_search_only(self):
        self.assertEqual(ALLOWED_APIS, frozenset({"mtop.taobao.idlemtopsearch.pc.search"}))

    def test_non_allowlisted_api_raises(self):
        c = MtopClient([])
        try:
            c._client = FakeHttp(FakeResp(200))
            for api in (
                "mtop.taobao.idle.item.detail",
                "mtop.taobao.idle.user.login",
                "mtop.example.anything",
            ):
                with self.assertRaises(PermissionError):
                    c.request(api, {})
            # PermissionError must be raised before any HTTP I/O.
            self.assertEqual(c._client.calls, 0)
        finally:
            c.close()


class TestCsvSanitization(unittest.TestCase):
    def test_neutralize_prefixes(self):
        self.assertEqual(neutralize_csv_field("=HYPERLINK(\"http://x\")"),
                         "'=HYPERLINK(\"http://x\")")
        self.assertEqual(neutralize_csv_field("+1"), "'+1")
        self.assertEqual(neutralize_csv_field("-1"), "'-1")
        self.assertEqual(neutralize_csv_field("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(neutralize_csv_field("\tx"), "'\tx")

    def test_normal_values_untouched(self):
        for v in ("iPhone 15", "1299.0", "https://www.goofish.com/item?id=1",
                  "全新", "", "2026-07-01"):
            self.assertEqual(neutralize_csv_field(v), v)

    def test_write_items_csv_neutralizes_untrusted_fields(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "items.csv"
            items = [
                {
                    "item_id": "123",
                    "title": "=cmd|'/c calc'!A0",
                    "price": 1.0,
                    "area": "@evil",
                    "seller": "-pwn",
                    "seller_id": "456",
                    "credit_level": 5,
                    "condition": "全新",
                    "free_ship": False,
                    "publish_time": "2026-07-01",
                    "want_num": 0,
                }
            ]
            write_items_csv(out, items)
            with out.open(newline="", encoding="utf-8-sig") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(rows[0][:6], ["item_id", "title", "price", "area", "seller", "seller_id"])
            self.assertEqual(rows[1][1], "'=cmd|'/c calc'!A0")
            self.assertEqual(rows[1][3], "'@evil")
            self.assertEqual(rows[1][4], "'-pwn")
            # Derived columns stay untouched (https:// prefix is inert).
            self.assertEqual(rows[1][11], "https://www.goofish.com/item?id=123")
            self.assertEqual(oct(out.stat().st_mode & 0o777), "0o600")


class TestMarkdownEscaping(unittest.TestCase):
    def test_escape_meta_characters(self):
        self.assertEqual(
            escape_md("[text](http://evil.example)"),
            "\\[text\\]\\(http://evil.example\\)",
        )
        self.assertEqual(escape_md("a`b<c>d!e"), "a\\`b\\<c\\>d\\!e")
        # Idempotent tokenizer (P1-a): "\s" is an inert CommonMark sequence
        # (letters are not escapable), so it is preserved, not doubled.
        self.assertEqual(escape_md("back\\slash"), "back\\slash")
        self.assertEqual(escape_md("plain 中文 123"), "plain 中文 123")

    def test_table_cells_escaped(self):
        t = _table(["标题"], [["| [a](http://e) `x`"]])
        self.assertIn("\\[a\\]\\(http://e\\)", t)
        self.assertIn("\\`x\\`", t)
        self.assertNotIn("[a](http://e)", t)

    def test_report_untrusted_title_cannot_forge_links(self):
        evil = "[点击查看](https://evil.example/steal) <img src=x onerror=alert(1)>"
        items = [
            Item(item_id=str(1000 + i), title=evil, price=100 + i,
                 seller=evil, seller_id="42", want_num=50 - i)
            for i in range(15)
        ]
        report = render_report("测试", items)
        self.assertNotIn("](https://evil.example", report)
        self.assertNotIn(" <img", report)  # raw HTML tag must be escaped, not live
        # The escaped payload is still visible as data, not as markup.
        self.assertIn("\\[点击查看\\]\\(https://evil.example/steal\\)", report)


class TestParserIdWhitelist(unittest.TestCase):
    def test_non_numeric_item_id_dropped(self):
        self.assertIsNone(item_from_card(card(item_id="1a2")))
        self.assertIsNone(item_from_card(card(item_id="https://evil/")))
        self.assertIsNone(item_from_card(card(item_id="123<script>")))

    def test_encrypted_seller_id_keeps_card(self):
        # Xianyu ships base64 seller ids (live data, 2026-12): field is
        # display-only, whitelisted charset, card must survive.
        it = item_from_card(card(seller_id="PkzrvcvE47C0tWS0MoeLyw=="))
        self.assertIsNotNone(it)
        self.assertEqual(it.seller_id, "PkzrvcvE47C0tWS0MoeLyw==")

    def test_malicious_seller_id_neutralized_keeps_card(self):
        # Injection-capable seller ids sanitize to None (field dropped,
        # card kept) — the URL/render surface never sees them.
        for bad in ("SELLER_1", "42]x", 'a" onload="x', "1&userId=999", "中/文"):
            it = item_from_card(card(seller_id=bad))
            self.assertIsNotNone(it, f"card {bad!r} must be kept")
            self.assertIsNone(it.seller_id, f"seller_id {bad!r} must be None")

    def test_numeric_ids_pass(self):
        it = item_from_card(card(item_id="741257733114", seller_id="123456"))
        self.assertIsNotNone(it)
        self.assertEqual(it.item_id, "741257733114")
        self.assertEqual(it.seller_id, "123456")

    def test_missing_seller_id_ok(self):
        it = item_from_card(card(seller_id=""))
        self.assertIsNotNone(it)
        self.assertIsNone(it.seller_id)


class TestParameterClamps(unittest.TestCase):
    def test_max_pages_is_20(self):
        self.assertEqual(MAX_PAGES, 20)

    def test_crawl_pages_clamped(self):
        class Empty:
            def request(self, api, data=None, **kw):
                return {"resultList": []}

        s = crawl(Empty(), "k", pages=999, rows=30, delay=(0, 0), quiet=True)
        self.assertEqual(s.pages_requested, 20)

    def test_clamp_rows(self):
        self.assertEqual(_clamp_rows(0), 1)
        self.assertEqual(_clamp_rows(-5), 1)
        self.assertEqual(_clamp_rows(30), 30)
        self.assertEqual(_clamp_rows(100), 100)
        self.assertEqual(_clamp_rows(5000), 100)


class TestKeywordCooldown(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(Path(self.tmp.name) / "t.db")
        it = Item(item_id="1", title="x", price=1.0)
        save_batch(self.conn, "b1", "iphone", [it], pages=1, partial=False)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_get_last_run_ts_recent(self):
        ts = get_last_run_ts(self.conn, "iphone")
        self.assertIsNotNone(ts)
        self.assertLess(abs(ts - time.time()), 120)

    def test_get_last_run_ts_unknown_keyword(self):
        self.assertIsNone(get_last_run_ts(self.conn, "never-seen"))

    def test_cooldown_blocks_fresh_batch(self):
        with self.assertRaises(XianyuError):
            _enforce_keyword_cooldown(self.conn, "iphone")

    def test_cooldown_allows_aged_batch(self):
        ts = get_last_run_ts(self.conn, "iphone")
        _enforce_keyword_cooldown(self.conn, "iphone", now=ts + 601)  # must not raise
        with self.assertRaises(XianyuError):
            _enforce_keyword_cooldown(self.conn, "iphone", now=ts + 599)

    def test_cooldown_passes_unknown_keyword(self):
        _enforce_keyword_cooldown(self.conn, "switch")  # must not raise


class TestFilePermissions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_dump_json_atomic_is_0600(self):
        p = Path(self.tmp.name) / "sub" / "a.json"
        dump_json_atomic(p, {"ok": True, "敏感": "值"})
        self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
        self.assertFalse(p.with_name("a.json.tmp").exists())
        self.assertEqual(load_json_text(p), {"ok": True, "敏感": "值"})

    def test_ensure_private_dir_0700(self):
        d = Path(self.tmp.name) / "priv"
        ensure_private_dir(d)
        ensure_private_dir(d)  # idempotent
        self.assertEqual(oct(d.stat().st_mode & 0o777), "0o700")

    def test_data_dir_env_0700(self):
        root = Path(self.tmp.name) / "data"
        old = os.environ.get("XIANYU_DATA_DIR")
        os.environ["XIANYU_DATA_DIR"] = str(root)
        try:
            import common

            d = common.data_dir()
            self.assertEqual(d, root)
            self.assertEqual(oct(root.stat().st_mode & 0o777), "0o700")
        finally:
            if old is None:
                del os.environ["XIANYU_DATA_DIR"]
            else:
                os.environ["XIANYU_DATA_DIR"] = old

    def test_sqlite_db_protected(self):
        db = Path(self.tmp.name) / "x.db"
        conn = connect(db)
        conn.close()
        self.assertEqual(oct(db.stat().st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()
