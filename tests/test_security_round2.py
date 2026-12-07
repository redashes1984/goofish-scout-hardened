"""Round-2 star-audit rework tests: P1-a escape closure, P1-b chmod blast
radius + data-dir confinement, P1-c protected write exits, P2 mtop/lock/tmp.

Offline only: no network, no browser.  Filesystem assertions use tempdirs.
"""

import io
import json
import os
import re
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import doctor  # noqa: E402
from analyze import escape_md, render_report  # noqa: E402
from common import (  # noqa: E402
    Item,
    RateLimitedError,
    XianyuError,
    dump_json_atomic,
    ensure_private_dir,
    ensure_within_data_dir,
    write_bytes_private,
)
from export import TREND_COLUMNS, write_trend_csv  # noqa: E402
from mtop import ALLOWED_APIS, MtopClient  # noqa: E402
from store import connect, save_batch  # noqa: E402
import xianyu  # noqa: E402

EVIL_HTML = '<img src=x onerror=alert(1)>'
EVIL_LINK = '[click](https://evil.example/x)'

# Live markup must be absent from the rendered report.  Both probes allow a
# leading backslash: ``\<`` / ``\[`` are the *escaped* (inert) forms.
LIVE_TAG_RE = re.compile(r"(?<!\\)<[a-zA-Z!/]")
LIVE_LINK_RE = re.compile(r"(?<!\\)\[[^\]\n]*\]\((?:https?|javascript|data):", re.I)


class EnvDataDirMixin(unittest.TestCase):
    def setUpDataDir(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self._old_env = os.environ.get("XIANYU_DATA_DIR")
        os.environ["XIANYU_DATA_DIR"] = str(self.data)
        self._old_cwd = os.getcwd()

    def tearDownDataDir(self):
        if self._old_env is None:
            del os.environ["XIANYU_DATA_DIR"]
        else:
            os.environ["XIANYU_DATA_DIR"] = self._old_env
        os.chdir(self._old_cwd)
        self.tmp.cleanup()


class TestEscapeIdempotence(unittest.TestCase):
    # P1-a: escape_md must be a fixed point after the first application.

    SAMPLES = (
        EVIL_HTML,
        EVIL_LINK,
        "a`b<c>d!e",
        "back\\slash",
        "x\\\\`y",
        EVIL_HTML + EVIL_LINK,
        "![img](https://x) [a](b) |c| <b> `d`",
        "中文 plain 123 — ok",
        "[![嵌套](a)](b)",
        "line1\nline2",
        "\\[already escaped\\]",
        "a\\",
    )

    def test_idempotent(self):
        for s in self.SAMPLES:
            once = escape_md(s)
            twice = escape_md(once)
            self.assertEqual(twice, once, f"not idempotent: {s!r}")
            self.assertEqual(escape_md(twice), once)

    def test_meta_still_escaped_once(self):
        self.assertEqual(escape_md(EVIL_HTML), "\\<img src=x onerror=alert\\(1\\)\\>")
        # brackets/parens/backticks escape exactly as before:
        self.assertEqual(escape_md("[a](b)"), "\\[a\\]\\(b\\)")
        self.assertEqual(escape_md("`code`"), "\\`code\\`")
        self.assertEqual(escape_md("a|b"), "a\\|b")

    def test_lone_backslash_before_meta_cannot_reanimate(self):
        # "\\[x](http://e)": the leading "\[" is an existing escape (kept),
        # the remaining meta chars get escaped — no live "](" adjacency.
        out = escape_md("\\[x](http://e)")
        self.assertIsNone(LIVE_LINK_RE.search(out))


class TestReportNegativeRendering(EnvDataDirMixin):
    # P1-a: no live tag/link anywhere in a full report built from hostile
    # area / note / title / keyword / location inputs.

    def _hostile_items(self):
        return [
            Item(
                item_id=str(1000 + i),
                title=EVIL_HTML + " " + EVIL_LINK,
                price=100 + i,
                area=EVIL_HTML,
                seller=EVIL_LINK,
                seller_id="42",
                want_num=50 - i,
                condition="全新",
            )
            for i in range(15)
        ]

    def test_render_report_no_live_markup(self):
        report = render_report(
            f"kw {EVIL_LINK}",
            self._hostile_items(),
            meta={
                "note": f"{EVIL_HTML} {EVIL_LINK}",
                "location": EVIL_HTML,
                "batch_id": "b1",
                "pages": 3,
                "min_price": 1,
            },
        )
        self.assertIsNone(LIVE_TAG_RE.search(report), "live HTML-ish tag in report")
        self.assertIsNone(LIVE_LINK_RE.search(report), "live markdown link in report")
        # Payloads survive as inert data, not markup:
        self.assertIn("\\<img src=x", report)
        self.assertIn("https://evil.example/x", report)

    def test_note_and_area_and_keyword_escaped(self):
        report = render_report(
            EVIL_LINK,
            self._hostile_items(),
            meta={"note": EVIL_HTML, "batch_id": "b", "pages": 1},
        )
        for needle in ("\\<img", "\\[click\\]\\(https"):
            self.assertIn(needle, report)

    def test_multiline_note_flattened(self):
        report = render_report(
            "kw",
            self._hostile_items(),
            meta={"note": "line1\n## 注入标题\nline3", "batch_id": "b", "pages": 1},
        )
        self.assertNotIn("\n## 注入标题", report)

    def test_history_and_trend_stdout_no_live_markup(self):
        # trend/history headings embed CLI text too (P1-a closure).
        self.tmp = tempfile.TemporaryDirectory()
        old = os.environ.get("XIANYU_DATA_DIR")
        os.environ["XIANYU_DATA_DIR"] = str(Path(self.tmp.name) / "d")
        try:
            conn = connect()
            save_batch(
                conn, "b1", EVIL_LINK,
                [Item(item_id="1", title=EVIL_HTML, price=1.0, area=None)],
                pages=1, partial=False,
            )
            conn.close()
            out_t = io.StringIO()
            with redirect_stdout(out_t):
                xianyu.main(["trend", EVIL_LINK])
            out_h = io.StringIO()
            with redirect_stdout(out_h):
                xianyu.main(["history", "1"])
            for text in (out_t.getvalue(), out_h.getvalue()):
                self.assertIsNone(LIVE_TAG_RE.search(text), text[:200])
                self.assertIsNone(LIVE_LINK_RE.search(text), text[:200])
        finally:
            if old is None:
                del os.environ["XIANYU_DATA_DIR"]
            else:
                os.environ["XIANYU_DATA_DIR"] = old
            self.tmp.cleanup()


class TestEnsurePrivateDirBlastRadius(EnvDataDirMixin):
    # P1-b: only freshly created dirs are tightened; existing dirs are
    # warned, never chmod'ed; sticky dirs are untouchable.

    def setUp(self):
        self.setUpDataDir()

    def tearDown(self):
        self.tearDownDataDir()

    def test_fresh_dir_0700(self):
        d = Path(self.tmp.name) / "fresh"
        ensure_private_dir(d)
        self.assertEqual(oct(d.stat().st_mode & 0o777), "0o700")

    def test_all_new_layers_0700(self):
        d = Path(self.tmp.name) / "a" / "b" / "c"
        ensure_private_dir(d)
        for layer in (Path(self.tmp.name) / "a", Path(self.tmp.name) / "a" / "b", d):
            self.assertEqual(oct(layer.stat().st_mode & 0o777), "0o700", str(layer))

    def test_existing_loose_dir_untouched_with_warning(self):
        d = Path(self.tmp.name) / "loose"
        d.mkdir()
        os.chmod(d, 0o755)
        buf = io.StringIO()
        with redirect_stderr(buf):
            ensure_private_dir(d)
        self.assertEqual(oct(d.stat().st_mode & 0o777), "0o755")
        self.assertIn("警告", buf.getvalue())

    def test_existing_private_dir_silent_idempotent(self):
        d = Path(self.tmp.name) / "priv"
        ensure_private_dir(d)
        buf = io.StringIO()
        with redirect_stderr(buf):
            ensure_private_dir(d)
        self.assertEqual(oct(d.stat().st_mode & 0o777), "0o700")
        self.assertNotIn("警告", buf.getvalue())

    def test_sticky_dir_never_touched(self):
        d = Path(self.tmp.name) / "sticky"
        d.mkdir()
        os.chmod(d, 0o1777)
        buf = io.StringIO()
        with redirect_stderr(buf):
            ensure_private_dir(d)
        self.assertEqual(oct(d.stat().st_mode & 0o7777), "0o1777")
        self.assertIn("粘滞位", buf.getvalue())

    def test_doctor_keeps_1777_data_dir(self):
        # Acceptance case (星鉴 P1-b): pre-existing 1777 data dir must
        # survive a doctor run untouched.
        d = Path(self.tmp.name) / "open1777"
        d.mkdir()
        os.chmod(d, 0o1777)
        os.environ["XIANYU_DATA_DIR"] = str(d)
        before = stat.S_IMODE(d.stat().st_mode)
        buf = io.StringIO()
        with redirect_stderr(buf):
            result = doctor.run_checks()
        after = stat.S_IMODE(d.stat().st_mode)
        self.assertEqual(before, 0o1777)
        self.assertEqual(after, 0o1777)
        self.assertIn("粘滞位", buf.getvalue())
        self.assertIn("data-dir", [c["name"] for c in result["checks"]])


class TestPathConfinement(EnvDataDirMixin):
    # P1-b: fail-closed realpath check on every CLI path surface.

    def setUp(self):
        self.setUpDataDir()

    def tearDown(self):
        self.tearDownDataDir()

    def test_inside_deep_path_allowed(self):
        target = self.data / "results" / "sub" / "dir" / "x.json"
        rp = ensure_within_data_dir(target, "--out")
        self.assertEqual(rp, Path(os.path.realpath(target)))

    def test_outside_rejected(self):
        for bad in ("/tmp/evil/x.json", str(Path(self.tmp.name) / "x.csv"), self.data):
            with self.assertRaises(XianyuError, msg=bad):
                ensure_within_data_dir(bad, "--out")

    def test_relative_outside_rejected(self):
        cwd = Path(self.tmp.name) / "cwd"
        cwd.mkdir()
        os.chdir(cwd)
        with self.assertRaises(XianyuError):
            ensure_within_data_dir("report.md", "--out")

    def test_symlink_escape_rejected(self):
        link = self.data / "escape"
        self.data.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink("/tmp", link)
        except OSError:  # platform without symlink perms
            self.skipTest("symlink not creatable here")
        with self.assertRaises(XianyuError):
            ensure_within_data_dir(link / "x.json", "--state")

    def _run_cli(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = xianyu.main(argv)
        payload = json.loads(out.getvalue())  # emit_json prints one document
        return code, payload

    def test_cli_login_state_outside_rejected(self):
        code, payload = self._run_cli(["login", "--state", "/tmp/evil-state.json"])
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_type"], "XianyuError")
        self.assertIn("数据目录", payload["error"])

    def test_cli_search_state_outside_rejected(self):
        code, payload = self._run_cli(["search", "iphone", "--state", "/tmp/evil/x.json"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error_type"], "XianyuError")

    def test_cli_export_csv_outside_rejected(self):
        code, payload = self._run_cli(["export", "iphone", "--csv", "/tmp/evil.csv"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error_type"], "XianyuError")

    def test_cli_trend_csv_outside_rejected(self):
        code, payload = self._run_cli(
            ["export", "iphone", "--trend", "--csv", "/tmp/trend.csv"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(payload["error_type"], "XianyuError")

    def test_cli_analyze_out_inside_deep_allowed(self):
        jf = self.data / "in.json"
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text(json.dumps({"items": []}), encoding="utf-8")
        out = self.data / "results" / "deep" / "nest" / "report.md"
        code, payload = self._run_cli(
            ["analyze", "--json-file", str(jf), "--out", str(out), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.is_file())
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o600")  # P1-c exit
        # every freshly created parent layer is private (P1-b)
        for layer in (out.parent, out.parent.parent):
            self.assertEqual(oct(layer.stat().st_mode & 0o777), "0o700")

    def test_cli_analyze_outside_rejected(self):
        jf = self.data / "in.json"
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text(json.dumps({"items": []}), encoding="utf-8")
        code, payload = self._run_cli(
            ["analyze", "--json-file", str(jf), "--out", "/tmp/evil/report.md"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(payload["error_type"], "XianyuError")


class TestWriteExits(EnvDataDirMixin):
    # P1-c: every persistent write outlet protects from creation.

    def setUp(self):
        self.setUpDataDir()

    def tearDown(self):
        self.tearDownDataDir()

    def test_write_bytes_private_0600(self):
        p = self.data / "x" / "y.bin"
        write_bytes_private(p, b"payload")
        self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
        self.assertEqual(p.read_bytes(), b"payload")

    def test_trend_csv_protected_and_neutralized(self):
        p = self.data / "trend.csv"
        rows = [
            {
                "time": "2026-12-07T10:00:00+08:00",
                "batch_id": "kw_20261207_100000",
                "keyword": "=cmd|'/c calc'!A0",
                "count": 10,
                "min": 1.0,
                "median": 2.0,
                "max": 3.0,
                "mean": 2.0,
                "p25": 1.5,
                "p75": 2.5,
            }
        ]
        write_trend_csv(p, rows)
        self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
        raw = p.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "utf-8-sig BOM expected")
        text = raw.decode("utf-8-sig")
        self.assertIn("'=cmd|'/c calc'!A0", text)  # formula neutralized
        header = text.splitlines()[0].split(",")
        self.assertEqual(header, TREND_COLUMNS)

    def test_trend_csv_empty_rows(self):
        p = self.data / "trend-empty.csv"
        write_trend_csv(p, [])
        self.assertEqual(p.read_bytes(), b"\xef\xbb\xbf")

    def test_store_sidecars_protected(self):
        db = self.data / "x.db"
        conn = connect(db)
        save_batch(
            conn, "b1", "kw",
            [Item(item_id="1", title="t", price=1.0)], pages=1, partial=False,
        )
        # -wal/-shm exist while the connection is open (close() checkpoints
        # and removes them); connect() must have protected them then.
        self.assertEqual(oct(db.stat().st_mode & 0o777), "0o600")
        seen = 0
        for suffix in ("-wal", "-shm"):
            side = db.with_name(db.name + suffix)
            if side.exists():
                seen += 1
                self.assertEqual(oct(side.stat().st_mode & 0o777), "0o600", suffix)
        self.assertGreaterEqual(seen, 1, "WAL sidecar expected while DB is open")
        conn.close()


class TestMtopP2(unittest.TestCase):
    # P2: proxy-hijack closure, version whitelist, Location sanitizing.

    class FakeResp:
        def __init__(self, status_code, location="", body=None):
            self.status_code = status_code
            self.headers = {"location": location}
            self._body = body
            self.text = "not-json"

        def json(self):
            if self._body is None:
                raise ValueError("not json")
            return self._body

    class FakeHttp:
        def __init__(self, resp):
            import httpx  # token lookup reads client.cookies
            self.resp = resp
            self.calls = 0
            self.cookies = httpx.Cookies()

        def post(self, *a, **kw):
            self.calls += 1
            return self.resp

        def close(self):
            pass

    def test_trust_env_disabled(self):
        c = MtopClient([])
        try:
            self.assertFalse(c._client._trust_env)
        finally:
            c.close()

    def test_version_whitelist(self):
        c = MtopClient([])
        try:
            c._client = self.FakeHttp(self.FakeResp(200, body={"ret": ["SUCCESS::ok"], "data": {}}))
            for bad in ("1.0/../x", "2.0`id`", "", "1,0", "1.0 ", "$(x)"):
                with self.assertRaises(XianyuError, msg=bad):
                    c.request(list(ALLOWED_APIS)[0], {}, version=bad)
            self.assertEqual(c._client.calls, 0)  # refused before any I/O
            self.assertEqual(c.request(list(ALLOWED_APIS)[0], {}, version="1.0"), {})
            self.assertEqual(c._client.calls, 1)
        finally:
            c.close()

    def test_location_truncated_and_control_filtered(self):
        c = MtopClient([])
        try:
            evil = "A" * 500 + "\x1b[2J\nINJECTED-LINE\rBELL\x07"
            c._client = self.FakeHttp(self.FakeResp(302, location=evil))
            with self.assertRaises(RateLimitedError) as cm:
                c.request(list(ALLOWED_APIS)[0], {})
            msg = str(cm.exception)
            self.assertNotIn("\x1b", msg)
            self.assertNotIn("\n", msg)
            self.assertNotIn("\r", msg)
            self.assertNotIn("INJECTED-LINE", msg)
            self.assertNotIn("A" * 121, msg)
            self.assertIn("…", msg)
            self.assertIn("HTTP 302", msg)
        finally:
            c.close()


class TestTmpExclusive(EnvDataDirMixin):
    # P2: dump_json_atomic temp files are O_EXCL — a planted symlink at the
    # predictable ".tmp" name cannot capture the payload.

    def setUp(self):
        self.setUpDataDir()

    def tearDown(self):
        self.tearDownDataDir()

    def test_planted_symlink_tmp_bypassed(self):
        target = self.data / "state.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        decoy = Path(self.tmp.name) / "decoy.txt"
        decoy.write_text("clean", encoding="utf-8")
        planted = target.with_name(target.name + ".tmp")
        os.symlink(decoy, planted)
        dump_json_atomic(target, {"secret": 1})
        self.assertEqual(json.loads(target.read_text("utf-8")), {"secret": 1})
        self.assertEqual(decoy.read_text("utf-8"), "clean")  # never written
        self.assertEqual(oct(target.stat().st_mode & 0o777), "0o600")
        planted.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
