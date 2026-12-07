"""Offline tests for market_split (purity taxonomy, 2026-12-07)."""

import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from analyze import key_tokens, market_split, render_report  # noqa: E402
from common import Item  # noqa: E402

TODAY = date(2026, 12, 7)


def it(i, price, credit: "int | None" = 5, want=3, published="2026-11-01", title=None):
    return Item(
        item_id=str(9000 + i), title=title or f"骁龙8Gen3 手机 {i}", price=price,
        area="广东", seller=f"卖家{i}", seller_id="PkzrvcvE47C0tWS0MoeLyw==",
        credit_level=credit, condition="二手", free_ship=True,
        publish_time=published, want_num=want,
    )


def phone_batch():
    items = [it(i, 1400 + i * 25) for i in range(20)]          # genuine band
    items.append(it(100, 15, credit=5, want=3651, published="2026-06-01",
                    title="小米解锁bootloader 支持8gen2，8gen3，秒解bl"))
    items.append(it(101, 10, credit=6, want=123, published="2026-08-18",
                    title="手机端免费AI生图 试用版 兼容8gen3"))
    items.append(it(200, 700, credit=None, want=1, published="2026-12-05",
                    title="小米14 12+256 白色 功能正常"))
    items.append(it(201, 650, credit=2, want=0, published="2026-12-04",
                    title="骁龙8gen3 手机 搬家甩卖"))
    items.append(it(300, 68, credit=6, want=5, published="2026-11-15",
                    title="小米14pro原装拆机后盖总成"))
    items.append(it(301, 29, credit=6, want=30, published="2026-06-12",
                    title="iQOO12Pro后盖替换"))
    return items


class TestKeyTokens(unittest.TestCase):
    def test_spec_of(self):
        from analyze import spec_of
        self.assertEqual(spec_of("小米14 12+256G 白色"), "12+256G")
        self.assertEqual(spec_of("iQOO 13 16G+1T"), "16+1T")
        self.assertEqual(spec_of("一加13 24GB+1TB 黑曜"), "24+1T")
        self.assertIsNone(spec_of("影驰RTX 4070 SUPER 12G 显卡"))  # no plus
        self.assertIsNone(spec_of("1260元 屏幕完好"))              # price, not spec
        self.assertIsNone(spec_of("二手自行车"))

    def test_spec_summary(self):
        from analyze import spec_summary
        items = [it(i, 1100 + i, title=t) for i, t in enumerate([
            "小米14 12+256 白色", "小米14 12+256 黑色", "小米14 16+512", "小米14 配件"])]
        rows = dict((k, (c, m)) for k, c, m in spec_summary(items))
        self.assertEqual(rows["12+256G"][0], 2)
        self.assertNotIn("配件", rows)


    def test_chip_synonyms(self):
        toks = key_tokens("8Gen3 手机")
        self.assertIn("8gen3", toks)
        self.assertIn("gen3", toks)
        self.assertIn("第三代骁龙8", toks)

    def test_super_card(self):
        toks = key_tokens("4070S 二手")
        self.assertIn("4070s", toks)
        self.assertIn("4070super", toks)
        self.assertIn("s4070", toks)

    def test_pure_cjk_yields_nothing(self):
        self.assertEqual(key_tokens("内存条 二手"), [])


class TestMarketSplit(unittest.TestCase):
    def setUp(self):
        self.sp = market_split(phone_batch(), today=TODAY,
                               tokens=key_tokens("8Gen3 手机"))

    def test_token_filter_rescues_center(self):
        # junk titles without the chip token must not dominate the centre
        self.assertGreaterEqual(self.sp["center"], 1400)
        self.assertFalse(self.sp["thin"])

    def test_pools(self):
        self.assertEqual(len(self.sp["genuine"]), 20)
        self.assertEqual({i.item_id for i in self.sp["lead_bait"]},
                         {"9100", "9101"})
        self.assertEqual({i.item_id for i in self.sp["suspect"]},
                         {"9200", "9201"})
        self.assertEqual({i.item_id for i in self.sp["noise"]},
                         {"9300", "9301"})

    def test_thin_batch_flagged(self):
        thin = [it(i, 1500) for i in range(5)]
        sp = market_split(thin, today=TODAY, tokens=["8gen3"])
        self.assertTrue(sp["thin"])
        self.assertIsNone(sp["center"])

    def test_lowvalue_hit_pool_flagged(self):
        # chip keyword drowning in ¥1-3 pirated-game ports: token hits are
        # plentiful but the centre is virtual-goods cheap -> market invalid
        junk = [it(i, 1 + i % 3, title=f"安卓移植《热血无赖》8gen3流畅 {i}", want=10)
                for i in range(12)]
        sp = market_split(junk, today=TODAY, tokens=["8gen3"])
        self.assertTrue(sp["thin"])
        self.assertLess(sp["center"], 100)
        text = render_report("8Gen3 手机", junk)
        self.assertIn("低价虚拟物/配件", text)

    def test_bimodal_gpu_batch(self):
        items = [it(i, 4150 + i * 35, title=f"影驰RTX 4070 SUPER 12G {i}")
                 for i in range(29)]
        items += [it(500 + i, 9 + i * 22, credit=6, want=1 + i * 7,
                     title=f"显卡散热器 风扇配件 {i}")
                  for i in range(31)]
        sp = market_split(items, today=TODAY, tokens=key_tokens("4070S"))
        self.assertGreater(sp["center"], 3000)
        self.assertEqual(len(sp["genuine"]), 29)


class TestReportIntegration(unittest.TestCase):
    def test_report_has_purity_section(self):
        text = render_report("8Gen3 手机", phone_batch())
        self.assertIn("## 0. 市场纯度", text)
        self.assertIn("行情口径：真货池 20/26 条", text)
        self.assertIn("小米解锁bootloader", text)  # bait named
        self.assertIn("搬家甩卖", text)             # suspect named

    def test_report_thin_batch_warns(self):
        text = render_report("小众设备", [it(i, 1500) for i in range(5)])
        self.assertIn("样本过薄", text)
        self.assertIn("## 0. 市场纯度", text)


if __name__ == "__main__":
    unittest.main()
