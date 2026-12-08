# -*- coding: utf-8 -*-
"""参考花费（面板「API 等价花费」）回归；run with python -m unittest test_issue_pricing.

约束：
  · 快照 / 覆盖表 / usage 日志全部写在临时目录，**不读真实 usage、不联网**；
    目录别名借用仓库里的 trae_catalog 快照（只读）。
  · 口径：未定价模型 priced=False、花费记 0 且进 /pricing 的 unpriced，
    绝不拿同族价格硬套；写侧已计价的行读侧取落盘值，旧行按当前价表现算。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import trae_pricing as PR          # noqa: E402
import trae_proxy as P             # noqa: E402


# 单位 USD / 1M tokens；数值取自 OpenRouter 快照的真实量级。
SNAPSHOT = {
    "meta": {"generated_at": "2026-12-06T00:00:00", "usd_cny": 7.1,
             "source": "https://openrouter.ai/api/v1/models",
             "note": "参考价，不是 Trae 官方账单"},
    "models": {
        "glm-5.3": {
            "display": "GLM-5.3", "or_id": "z-ai/glm-5.3", "exact": True,
            "flat": {"input_cache_miss": 0.07, "input_cache_hit": 0.07, "output": 1.4}},
        "glm-5.3-flashx": {
            "display": "GLM-5.3-FlashX", "or_id": "z-ai/glm-5.3-flashx", "exact": True,
            "flat": {"input_cache_miss": 0.37, "input_cache_hit": 0.09, "output": 1.25}},
        "deepseek-v4.1-flash": {
            "display": "DeepSeek-V4.1-Flash", "or_id": "deepseek/deepseek-v4.1-flash",
            "exact": True,
            "flat": {"input_cache_miss": 0.05, "input_cache_hit": 0.018, "output": 0.48}},
        "gpt-5.5": {
            "display": "GPT-5.5", "or_id": "openai/gpt-5.5", "exact": True,
            "flat": {"input_cache_miss": 5, "input_cache_hit": 0.5, "output": 30},
            "bands": [{"min_prompt_tokens": 272000,
                       "flat": {"input_cache_miss": 10, "input_cache_hit": 1, "output": 45}}]},
        "kimi-k2.8-preview": {
            "display": "Kimi-K2.8-Preview", "or_id": "moonshotai/kimi-k2.7-code",
            "exact": False, "note": "Kimi K2.7-Code 同系列参考价",
            "flat": {"input_cache_miss": 0.67, "input_cache_hit": 0.18, "output": 3.35}},
        "broken-model": {"display": "Broken", "flat": "not-a-dict"},
    },
}

# GLM-5.3-FlashX：1M 输入（其中 40 万命中缓存）+ 10 万输出。
FLASHX_USD = (600000 * 0.37 + 400000 * 0.09 + 100000 * 1.25) / 1e6      # 0.383
GLM53_USD = 1000000 * 0.07 / 1e6                                        # 0.07


class PricingFixture(unittest.TestCase):
    """临时快照 + 临时 usage 目录；退出时把 trae_pricing 的配置原样还回去。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="trae-pricing-test-")
        self.addCleanup(self.tmp.cleanup)
        self.saved = dict(PR._config)
        self.addCleanup(PR.configure, usage_dir=self.saved["usage_dir"],
                        snapshot_path=self.saved["snapshot_path"],
                        catalog=self.saved["catalog"])
        self.root = self.tmp.name
        self.snapshot_path = os.path.join(self.root, "trae_pricing.json")
        with open(self.snapshot_path, "w", encoding="utf-8") as fh:
            json.dump(SNAPSHOT, fh)
        self.usage_dir = os.path.join(self.root, "usage")
        os.mkdir(self.usage_dir)
        PR.configure(usage_dir=self.usage_dir, snapshot_path=self.snapshot_path)

    def price(self, model):
        return PR._current().lookup(model)

    def write_overrides(self, data):
        with open(PR.overrides_path(), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        # 测试里刚写完就要读：跳过「2 秒内不重新 stat」的节流。
        PR.configure()


class LookupTests(PricingFixture):
    def test_snapshot_key_is_case_insensitive(self):
        price = self.price("GLM-5.3")
        self.assertEqual((price["key"], price["or_id"], price["source"]),
                         ("glm-5.3", "z-ai/glm-5.3", "openrouter"))

    def test_display_name_resolves_through_catalog(self):
        # 旧实现按 "glm-" 前缀继承，FlashX 会被套上 GLM-5.3 的整价。
        price = self.price("GLM-5.3-FlashX")
        self.assertEqual((price["key"], price["out"]), ("glm-5.3-flashx", 1.25))

    def test_realm_prefix_and_solo_suffix_are_stripped(self):
        self.assertEqual(self.price("cn:GLM-5.3-FlashX")["key"], "glm-5.3-flashx")
        price = self.price("intl:deepseek-v4.1-flash-solo")
        self.assertEqual((price["key"], price["source"]),
                         ("deepseek-v4.1-flash", "openrouter"))

    def test_unknown_model_is_unpriced_not_guessed(self):
        for name in ("auto", "", None, "glm-5.3-flashx-legal", "Seed-2.1-Turbo"):
            self.assertIsNone(self.price(name), name)

    def test_broken_snapshot_entries_are_skipped(self):
        self.assertIsNone(self.price("broken-model"))

    def test_override_beats_snapshot_and_prices_unknown_models(self):
        self.write_overrides({
            "GLM-5.3": [1.0, 0.1, 2.0],
            "Doubao-Seed-2.1-Pro": {"in": 0.5, "out": 2.5},
        })
        glm = self.price("glm-5.3")
        self.assertEqual((glm["miss"], glm["hit"], glm["out"], glm["source"]),
                         (1.0, 0.1, 2.0, "override"))
        # cached 缺省按 in 算；键大小写不敏感。
        pro = self.price("doubao-seed-2.1-pro")
        self.assertEqual((pro["miss"], pro["hit"], pro["out"]), (0.5, 0.5, 2.5))

    def test_override_file_change_is_picked_up(self):
        self.assertIsNone(self.price("auto"))
        self.write_overrides({"auto": [1, 1, 1]})
        self.assertEqual(self.price("auto")["out"], 1.0)
        self.write_overrides({"auto": [1, 1, 2], "x-extra-key-to-change-size": [0, 0, 0]})
        self.assertEqual(self.price("auto")["out"], 2.0)

    def test_builtin_table_is_an_exact_match_fallback(self):
        self.assertEqual(self.price("dfmodel")["source"], "builtin")
        # deepseek-v4-flash 是目录显示名，但快照里没有 -> 静态表的精确别名。
        alias = self.price("DeepSeek-V4-Flash")
        self.assertEqual((alias["key"], alias["source"]), ("dfmodel", "builtin"))

    def test_approximate_snapshot_entry_keeps_its_note(self):
        price = self.price("kimi-k2.8-preview")
        self.assertEqual((price["exact"], price["note"]),
                         (False, "Kimi K2.7-Code 同系列参考价"))


class ComputeRowTests(PricingFixture):
    def test_cached_input_is_split_into_two_tiers(self):
        row = {"model": "GLM-5.3-FlashX", "prompt_tokens": 1000000,
               "cached_tokens": 400000, "completion_tokens": 100000}
        cost = PR.compute_row(row)
        self.assertTrue(cost["priced"])
        self.assertAlmostEqual(cost["usd"], FLASHX_USD, places=9)
        self.assertAlmostEqual(cost["cny"], FLASHX_USD * 7.1, places=8)
        self.assertEqual((cost["or_id"], cost["band"]),
                         ("z-ai/glm-5.3-flashx", None))

    def test_cached_tokens_cannot_exceed_prompt(self):
        row = {"model": "GLM-5.3-FlashX", "prompt_tokens": 1000000,
               "cached_tokens": 5000000, "completion_tokens": 0}
        self.assertAlmostEqual(PR.compute_row(row)["usd"], 0.09, places=9)

    def test_band_applies_from_min_prompt_tokens(self):
        def cost(prompt):
            return PR.compute_row({"model": "gpt-5.5", "prompt_tokens": prompt,
                                   "completion_tokens": 0})
        self.assertAlmostEqual(cost(271999)["usd"], 271999 * 5 / 1e6, places=9)
        self.assertIsNone(cost(271999)["band"])
        high = cost(272000)
        self.assertAlmostEqual(high["usd"], 2.72, places=9)
        self.assertEqual(high["band"], 272000)

    def test_unpriced_row(self):
        cost = PR.compute_row({"model": "auto", "prompt_tokens": 1000,
                               "completion_tokens": 100})
        self.assertEqual(cost, {"usd": 0.0, "cny": 0.0, "priced": False,
                                "or_id": "", "band": None})

    def test_dirty_token_values_do_not_raise(self):
        row = {"model": "glm-5.3", "prompt_tokens": "abc",
               "cached_tokens": None, "completion_tokens": "12"}
        self.assertAlmostEqual(PR.compute_row(row)["usd"], 12 * 1.4 / 1e6, places=12)

    def test_cost_of_and_price_for_keep_their_contract(self):
        self.assertEqual(PR.price_for("GLM-5.3"), (0.07, 0.07, 1.4))
        self.assertAlmostEqual(PR.cost_of("GLM-5.3", 1000000, 0, 0), GLM53_USD)
        self.assertIsNone(PR.cost_of("auto", 10, 0, 10))
        explicit = {"glm-5.3": (1.0, 1.0, 1.0)}
        self.assertEqual(PR.price_for("glm-5.3", explicit), (1.0, 1.0, 1.0))


class RowCostTests(PricingFixture):
    def test_priced_row_uses_the_stored_value(self):
        row = {"model": "GLM-5.3-FlashX", "prompt_tokens": 1000000,
               "priced": True, "cost_usd": 0.5, "cost_cny": 3.55}
        self.assertEqual(PR.row_cost(row), (0.5, 3.55, True))

    def test_legacy_row_without_cost_fields_is_recomputed(self):
        row = {"model": "GLM-5.3-FlashX", "prompt_tokens": 1000000,
               "cached_tokens": 400000, "completion_tokens": 100000}
        usd, cny, priced = PR.row_cost(row)
        self.assertTrue(priced)
        self.assertAlmostEqual(usd, FLASHX_USD, places=9)
        self.assertAlmostEqual(cny, FLASHX_USD * 7.1, places=8)

    def test_row_written_unpriced_is_recomputed_once_priceable(self):
        # compute_row 缺失期间写下的行：priced=False / cost 0，但模型其实有价。
        row = {"model": "glm-5.3", "prompt_tokens": 1000000,
               "priced": False, "cost_usd": 0.0, "cost_cny": 0.0}
        self.assertAlmostEqual(PR.row_cost(row)[0], GLM53_USD, places=9)
        unknown = {"model": "auto", "prompt_tokens": 1000, "priced": False}
        self.assertEqual(PR.row_cost(unknown), (0.0, 0.0, False))

    def test_override_added_later_counts_history(self):
        row = {"model": "Doubao-Seed-2.1-Pro", "prompt_tokens": 1000000,
               "completion_tokens": 1000000, "priced": False, "cost_usd": 0.0}
        self.assertEqual(PR.row_cost(row), (0.0, 0.0, False))
        self.write_overrides({"Doubao-Seed-2.1-Pro": [0.5, 0.5, 2.5]})
        usd, _cny, priced = PR.row_cost(row)
        self.assertTrue(priced)
        self.assertAlmostEqual(usd, 0.5 + 2.5, places=9)


class TableTests(PricingFixture):
    def test_table_lists_seen_models_and_the_unpriced_ones(self):
        payload = PR.table(models=["GLM-5.3-FlashX", "auto", "auto", "glm-5.3"])
        self.assertEqual(sorted(payload["table"]),
                         ["GLM-5.3-FlashX", "glm-5.3"])
        self.assertEqual(payload["unpriced"], ["auto"])
        entry = payload["table"]["GLM-5.3-FlashX"]
        self.assertEqual((entry["in"], entry["cached"], entry["out"], entry["or_id"]),
                         (0.37, 0.09, 1.25, "z-ai/glm-5.3-flashx"))
        self.assertTrue(payload["meta"]["source"].startswith("https://openrouter.ai"))
        self.assertEqual(payload["meta"]["usd_cny"], 7.1)
        self.assertEqual(payload["meta"]["overrides"], "usage/pricing-overrides.json")
        self.assertTrue(payload["ok"])

    def test_table_without_models_lists_every_priced_model(self):
        self.write_overrides({"auto": [1, 1, 1]})
        payload = PR.table()
        rows = payload["table"]
        for name in ("glm-5.3", "glm-5.3-flashx", "gpt-5.5", "auto", "dfmodel"):
            self.assertIn(name, rows, name)
        self.assertNotIn("broken-model", rows)
        self.assertEqual(payload["unpriced"], [])
        self.assertEqual(rows["gpt-5.5"]["bands"][0]["min_prompt_tokens"], 272000)


class FakeAccount(object):
    def __init__(self, uid, realm="cn"):
        self.uid = uid
        self.realm = realm
        self.display_name = "fake-" + uid[-2:]
        self.path = ""
        self.domain = "example.com"
        self.expires_at = 0


class FakePool(object):
    def __init__(self, accounts):
        self.accounts = accounts

    def get(self, uid):
        return next((a for a in self.accounts if a.uid == uid), None)

    def representative(self, realm=None):
        for account in self.accounts:
            if not realm or account.realm == realm:
                return account
        return None

    def count_ready(self):
        return len(self.accounts)

    def note_usage(self, uid, usage=None, entitlement=None):
        return None


def usage_row(model, prompt, cached, completion, **extra):
    row = {"at": time.time(), "iso": "2026-12-06T00:00:00", "model": model,
           "stream": True, "elapsed_ms": 1000, "prompt_tokens": prompt,
           "cached_tokens": cached, "completion_tokens": completion,
           "total_tokens": prompt + completion, "realm": "cn", "account": "u1"}
    row.update(extra)
    return row


class ProxyCostTests(PricingFixture):
    """网关接线：写侧落盘、读侧三处统计（/usage、/usage/daily、用量分析）与 /pricing。"""

    def setUp(self):
        super(ProxyCostTests, self).setUp()
        self.log_path = os.path.join(self.usage_dir, "usage.jsonl")
        self.summary_path = os.path.join(self.usage_dir, "usage-summary.json")
        for name, value in (("USAGE_DIR", self.usage_dir), ("USAGE_LOG", self.log_path),
                            ("USAGE_SUMMARY", self.summary_path),
                            ("POOL", FakePool([FakeAccount("u1"), FakeAccount("u2", "intl")])),
                            ("_usage", P._empty_stats())):
            patcher = mock.patch.object(P, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for cache in (P._snap_cache, P._daily_cache):
            cache.clear()
            self.addCleanup(cache.clear)
        with P._USAGE_DEDUPE_LOCK:
            P._USAGE_DEDUPE_SEEN.clear()

    def append(self, *rows):
        with open(self.log_path, "a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def read_rows(self):
        with open(self.log_path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def seed_legacy_rows(self):
        self.append(
            usage_row("GLM-5.3-FlashX", 1000000, 400000, 100000),          # 上线前的旧行
            usage_row("glm-5.3", 1000000, 0, 0,                            # compute_row 缺失期间
                      cost_usd=0.0, cost_cny=0.0, priced=False),
            usage_row("auto", 100, 0, 10, cost_usd=0.0, cost_cny=0.0, priced=False),
            usage_row("glm-5.3", 2000000, 0, 0, realm="intl", account="u2"),
            {"at": time.time(), "model": "glm-5.3", "error": "boom", "realm": "cn"},
        )

    def test_record_usage_writes_cost_fields(self):
        P.record_usage("GLM-5.3-FlashX", {
            "prompt_tokens": 1000000, "completion_tokens": 100000,
            "prompt_tokens_details": {"cached_tokens": 400000},
        }, stream=True, elapsed_ms=800, account="u1", realm="cn")
        P.record_usage("auto", {"prompt_tokens": 10, "completion_tokens": 1},
                       stream=False, account="u1", realm="cn")
        priced, unpriced = self.read_rows()[-2:]
        self.assertIs(priced["priced"], True)
        self.assertAlmostEqual(priced["cost_usd"], FLASHX_USD, places=9)
        self.assertAlmostEqual(priced["cost_cny"], FLASHX_USD * 7.1, places=8)
        self.assertEqual(priced["price_or_id"], "z-ai/glm-5.3-flashx")
        self.assertNotIn("price_band", priced)
        self.assertEqual((unpriced["priced"], unpriced["cost_usd"]), (False, 0.0))

    def test_record_usage_reports_a_pricing_crash_once(self):
        self.assertEqual(P._pricing_warned, [])
        with mock.patch.object(PR, "compute_row", side_effect=RuntimeError("boom")):
            P.record_usage("glm-5.3", {"prompt_tokens": 10, "completion_tokens": 1},
                           account="u1", realm="cn")
            P.record_usage("glm-5.3", {"prompt_tokens": 10, "completion_tokens": 1},
                           account="u1", realm="cn")
        self.assertEqual(len(P._pricing_warned), 1)
        row = self.read_rows()[0]
        self.assertEqual((row["priced"], row["cost_usd"]), (False, 0.0))
        P._pricing_warned.clear()
        self.addCleanup(P._pricing_warned.clear)

    def test_usage_snapshot_backfills_legacy_rows(self):
        self.seed_legacy_rows()
        snap = P._usage_snapshot_uncached("cn")
        self.assertEqual(snap["requests"], 3)          # 错误行、intl 行不进 cn 视图
        self.assertAlmostEqual(snap["cost_usd"], FLASHX_USD + GLM53_USD, places=9)
        self.assertAlmostEqual(snap["cost_cny"], (FLASHX_USD + GLM53_USD) * 7.1, places=8)
        per = snap["by_model"]["GLM-5.3-FlashX"]
        self.assertAlmostEqual(per["cost_usd"], FLASHX_USD, places=9)
        self.assertEqual(snap["by_model"]["auto"]["cost_usd"], 0.0)

    def test_analytics_and_daily_series_share_the_same_cost(self):
        self.seed_legacy_rows()
        report = P.compute_usage_analytics()
        stats = report["summary"]["all_time"]
        self.assertAlmostEqual(stats["cost_usd"], FLASHX_USD + GLM53_USD + 2 * GLM53_USD,
                               places=9)
        self.assertEqual((stats["priced_rows"], stats["errors"]), (3, 1))
        daily = P.usage_daily(days=1, group="model", realm=None)
        self.assertAlmostEqual(daily["totals"]["cost_usd"], stats["cost_usd"], places=9)
        self.assertAlmostEqual(sum(item["cost_usd"] for item in daily["series"]),
                               stats["cost_usd"], places=9)

    def test_pricing_payload_covers_the_models_actually_used(self):
        self.seed_legacy_rows()
        P._snap_cache["cn"] = (time.time(), P._usage_snapshot_uncached("cn"))
        payload = PR.table(models=P._usage_models_seen("cn"))
        self.assertEqual(sorted(payload["table"]),
                         ["GLM-5.3-FlashX", "glm-5.3"])
        self.assertEqual(payload["unpriced"], ["auto"])

    def test_pricing_payload_survives_a_missing_usage_log(self):
        payload = PR.table(models=P._usage_models_seen("cn"))
        self.assertEqual((payload["table"], payload["unpriced"]), ({}, []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
