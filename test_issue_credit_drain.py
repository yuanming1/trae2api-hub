# -*- coding: utf-8 -*-
"""临期积分按份额派发（expiring_max_share）；run with python -m unittest test_issue_credit_drain."""
import tempfile
import unittest
from unittest import mock

import trae_accounts as A
import trae_settings as S


NOW = 2_000_000_000
HOUR = 3600
DAY = 24 * HOUR
KEY = "expiring_max_share"
VIEW_KEYS = ("expiringWindowDays", "inExpiringWindow", "drainMode",
             "drainShare", "drainNeedPerHour", "drainRatePerHour")


def make_account(uid, expiry, used=0, limit=100, realm="cn"):
    pack = {"expire_time": expiry, "quota": {"credits_limit": limit},
            "usage": {"credits_amount": used}}
    return A.Account({"uid": uid, "realm": realm, "token": "fixture-token",
                      "expired_at": NOW + 6 * DAY,
                      "entitlement": {"ent_usage": {"user_entitlement_pack_list": [pack]}}})


def seed_rate(account, credits_per_hour, now=NOW):
    """相隔 1h 的两个样本：used 从 0 涨到 credits_per_hour → 估算 credits_per_hour × 24 / 天。"""
    account.extra["credit_usage_samples"] = [
        [now - HOUR, [["p", 1, 0]]], [now, [["p", 1, float(credits_per_hour)]]]]


def build(cap, *accounts, window=7, rate=20):
    """每个账号 20/h → 区域速率 = 20 × 账号数。"""
    pool = A.AccountPool()
    pool.apply_settings({"expiring_window_days": {"global": window},
                         KEY: {"global": cap}})
    for account in accounts:
        seed_rate(account, rate)
    pool.accounts.extend(accounts)
    return pool


def plan(pool, now=NOW):
    accounts = list(pool.accounts)
    packs = {a.uid: pool._expiring_packs(a, now) for a in accounts}
    return pool._drain_plan(accounts, packs, now)


class LimitPlumbingTests(unittest.TestCase):
    def test_settings_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(S.set_limit(tmp, KEY, "global", "50"),
                             {"global": 50, "intl": None, "cn": None})
            self.assertEqual(S.set_limit(tmp, KEY, "cn", "70"),
                             {"global": 50, "intl": None, "cn": 70})
            self.assertEqual(S.limit_value(tmp, KEY, "cn"), 70)
            self.assertEqual(S.limit_value(tmp, KEY, "intl"), 50)
            S.set_limit(tmp, KEY, "cn", "")
            self.assertIsNone(S.limits_data(tmp)[KEY]["cn"])
            self.assertEqual(S._coerce_global("50"), 50)
            self.assertEqual(S._coerce_global("abc"), 0)

    def test_pool_reads_both_shapes_and_realm_override(self):
        pool = A.AccountPool()
        self.assertEqual(pool.limit_for(KEY, "cn"), 0)        # 缺省 = 旧的全量优先
        pool.apply_settings({KEY: {"global": 50, "cn": 70}})
        self.assertEqual(pool.limit_for(KEY, "cn"), 70)
        self.assertEqual(pool.limit_for(KEY, "intl"), 50)
        self.assertEqual(pool.limit_for(KEY, None), 50)
        pool.apply_settings({"global": {KEY: "35.7"}})
        self.assertEqual(pool.limit_for(KEY, "cn"), 35)
        self.assertEqual(pool.limits_snapshot()["global"][KEY], 35)
        self.assertEqual(A._coerce_limit(None), 0)


class WeightedPickTests(unittest.TestCase):
    def setUp(self):
        self.pool = A.AccountPool()
        self.a = A.Account({"uid": "a", "realm": "cn", "token": "t"})
        self.b = A.Account({"uid": "b", "realm": "cn", "token": "t"})

    def test_override_weights_set_the_ratio(self):
        seq = [self.pool._weighted_pick([self.a, self.b], {self.a.uid: 0.5, self.b.uid: 0.5})
               for _ in range(100)]
        self.assertEqual(seq.count(self.a), 50)
        self.assertEqual(seq[:4], [self.a, self.b, self.a, self.b])
        self.pool._weights.clear()
        seq = [self.pool._weighted_pick([self.a, self.b], {self.a.uid: 0.3, self.b.uid: 0.7})
               for _ in range(100)]
        self.assertAlmostEqual(seq.count(self.a) / 100, 0.3, delta=0.03)

    def test_without_override_uses_account_weight(self):
        self.b.weight = 2.0
        seq = [self.pool._weighted_pick([self.a, self.b]) for _ in range(300)]
        self.assertAlmostEqual(seq.count(self.a) / 300, 1 / 3, delta=0.03)

    def test_partial_override_falls_back_to_account_weight(self):
        self.b.weight = 3.0
        seq = [self.pool._weighted_pick([self.a, self.b], {self.a.uid: 3.0})
               for _ in range(200)]
        self.assertEqual(seq.count(self.a), 100)

    def test_empty_candidates(self):
        self.assertIsNone(self.pool._weighted_pick([], {self.a.uid: 1.0}))


class DrainPlanTests(unittest.TestCase):
    def test_share_is_need_over_rate(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR))
        legacy, shares = plan(pool)
        self.assertFalse(legacy)
        # 100 积分 / 10h = 10/h；× 1.5 ÷ 区域 40/h
        self.assertAlmostEqual(shares["expiring"], 0.375)
        self.assertNotIn("ordinary", shares)

    def test_small_pack_stays_below_cap_and_huge_pack_hits_cap(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("small", NOW + 20 * HOUR, limit=10))
        _, shares = plan(pool)
        self.assertLess(shares["small"], 0.5)
        self.assertGreater(shares["small"], 0)
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("huge", NOW + 10 * HOUR, limit=5000))
        _, shares = plan(pool)
        self.assertEqual(shares["huge"], 0.5)

    def test_edf_gives_soonest_expiry_the_budget_first(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR),
                     make_account("soon", NOW + HOUR))
        _, shares = plan(pool)
        self.assertEqual(shares["soon"], 0.5)          # 100 积分 1h 内到期：要满
        self.assertEqual(shares["expiring"], 0.0)
        self.assertLessEqual(sum(shares.values()), 0.5)

    def test_edf_leaves_rest_of_budget_for_later_packs(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("soon", NOW + 10 * HOUR, limit=10),
                     make_account("later", NOW + 20 * HOUR))
        _, shares = plan(pool)
        # 60/h：soon 1/h → 0.025；later 5/h → 0.125
        self.assertAlmostEqual(shares["soon"], 0.025)
        self.assertAlmostEqual(shares["later"], 0.125)
        self.assertLessEqual(sum(shares.values()), 0.5)

    def test_unknown_rate_fills_cap_in_edf_order(self):
        ordinary = make_account("ordinary", NOW + 20 * DAY)
        soon = make_account("soon", NOW + HOUR)
        later = make_account("later", NOW + 20 * HOUR)
        pool = A.AccountPool()
        pool.apply_settings({"expiring_window_days": {"global": 7}, KEY: {"global": 50}})
        pool.accounts.extend((ordinary, soon, later))
        legacy, shares = plan(pool)
        self.assertFalse(legacy)
        self.assertEqual(shares, {"soon": 0.5, "later": 0.0})

    def test_cap_zero_or_hundred_is_legacy(self):
        accounts = (make_account("ordinary", NOW + 20 * DAY),
                    make_account("expiring", NOW + 10 * HOUR))
        self.assertEqual(plan(build(0, *accounts)), (True, {}))
        self.assertEqual(plan(build(100, *accounts)), (True, {}))
        self.assertEqual(plan(build(150, *accounts)), (True, {}))
        legacy, shares = plan(build(99, *accounts))
        self.assertFalse(legacy)
        self.assertIn("expiring", shares)

    def test_realm_override_decides_the_mode_per_realm(self):
        cn = make_account("cn", NOW + 10 * HOUR, realm="cn")
        intl = make_account("intl", NOW + 10 * HOUR, realm="intl")
        for account in (cn, intl):
            seed_rate(account, 20)
        pool = A.AccountPool()
        pool.apply_settings({"expiring_window_days": {"global": 7},
                             KEY: {"global": 0, "cn": 50}})
        pool.accounts.extend((cn, intl))
        self.assertEqual(plan(pool), (True, {}))          # 任一区域不封顶 → 整次沿用旧逻辑
        pool.accounts.remove(intl)
        legacy, shares = plan(pool)
        self.assertFalse(legacy)
        self.assertEqual(shares, {"cn": 0.5})              # 10/h × 1.5 ÷ 20/h = 0.75 → 封顶

    def test_weights_split_rest_by_base_weight(self):
        ordinary = make_account("ordinary", NOW + 20 * DAY)
        other = make_account("other", NOW + 20 * DAY)
        other.weight = 3.0
        expiring = make_account("expiring", NOW + 10 * HOUR)
        weights = A.AccountPool._drain_weights([ordinary, other, expiring], {"expiring": 0.25})
        self.assertEqual(weights["expiring"], 0.25)
        self.assertAlmostEqual(weights["ordinary"], 0.75 * 0.25)
        self.assertAlmostEqual(weights["other"], 0.75 * 0.75)
        self.assertAlmostEqual(sum(weights.values()), 1.0)

    def test_all_expiring_pool_normalizes_to_one(self):
        soon = make_account("soon", NOW + 10 * HOUR, limit=10)
        later = make_account("later", NOW + 20 * HOUR)
        weights = A.AccountPool._drain_weights([soon, later], {"soon": 0.025, "later": 0.125})
        self.assertAlmostEqual(sum(weights.values()), 1.0)
        self.assertAlmostEqual(weights["soon"] / weights["later"], 0.2)


class PickDistributionTests(unittest.TestCase):
    def test_pick_ratio_follows_share(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR))
        seq = [pool.pick(realm="cn", now=NOW) for _ in range(800)]
        self.assertAlmostEqual(sum(a.uid == "expiring" for a in seq) / 800, 0.375, delta=0.01)

    def test_legacy_cap_sends_everything_to_expiring(self):
        pool = build(0, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR))
        seq = [pool.pick(realm="cn", now=NOW) for _ in range(20)]
        self.assertTrue(all(a.uid == "expiring" for a in seq))

    def test_saturated_expiring_account_is_skipped(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR))
        pool.get("expiring").inflight = pool.max_inflight
        seq = [pool.pick(realm="cn", now=NOW) for _ in range(20)]
        self.assertTrue(all(a.uid == "ordinary" for a in seq))

    def test_bound_session_keeps_its_account(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR))
        pool.affinity.bind("existing", "ordinary")
        self.assertIs(pool.pick(realm="cn", now=NOW, session_key="existing"),
                      pool.get("ordinary"))


class DrainViewTests(unittest.TestCase):
    def test_list_public_carries_drain_fields(self):
        pool = build(0, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR))

        def rows():
            # public() 只给脱敏 uid，按 uidHash 索引
            return {row["uidHash"]: row for row in pool.list_public(realm="cn", now=NOW)}

        ordinary, expiring = A.uid_digest("ordinary"), A.uid_digest("expiring")
        first = rows()
        for row in first.values():
            for key in VIEW_KEYS:
                self.assertIn(key, row)
        self.assertEqual(first[expiring]["drainMode"], "legacy")
        self.assertEqual(first[expiring]["drainShare"], 0.0)
        self.assertEqual(first[expiring]["expiringWindowDays"], 7)
        self.assertTrue(first[expiring]["inExpiringWindow"])
        self.assertFalse(first[ordinary]["inExpiringWindow"])

        # apply_settings 整体替换（代理侧总是传完整 limits_data），两组键一起给
        pool.apply_settings({"expiring_window_days": {"global": 7}, KEY: {"global": 50}})
        second = rows()
        self.assertEqual(second[expiring]["drainMode"], "proportional")
        self.assertEqual(second[expiring]["drainShare"], 37.5)
        self.assertEqual(second[expiring]["drainNeedPerHour"], 10.0)
        self.assertEqual(second[expiring]["drainRatePerHour"], 40.0)
        self.assertEqual(second[ordinary]["drainShare"], 0.0)
        self.assertEqual(second[ordinary]["drainRatePerHour"], 0.0)
        self.assertEqual(second[ordinary]["drainMode"], "proportional")

        pool.apply_settings({"expiring_window_days": {"global": 0}, KEY: {"global": 50}})
        third = rows()
        self.assertEqual(third[expiring]["drainMode"], "off")
        self.assertFalse(third[expiring]["inExpiringWindow"])

    def test_realm_rate_is_cached_between_calls(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY),
                     make_account("expiring", NOW + 10 * HOUR))
        with mock.patch("trae_tasks.estimated_daily_credit_usage", return_value=480.0) as est:
            pool.list_public(realm="cn", now=NOW)
            self.assertEqual(est.call_count, 2)          # 两个账号各估一次，之后命中缓存
            pool.list_public(realm="cn", now=NOW)
            self.assertEqual(est.call_count, 2)
            pool.list_public(realm="cn", now=NOW + 61)
            self.assertEqual(est.call_count, 4)

    def test_view_error_does_not_break_listing(self):
        pool = build(50, make_account("ordinary", NOW + 20 * DAY))
        with mock.patch.object(pool, "drain_view", side_effect=RuntimeError("boom")):
            rows = pool.list_public(realm="cn", now=NOW)
        self.assertEqual([row["uidHash"] for row in rows], [A.uid_digest("ordinary")])
        self.assertNotIn("drainMode", rows[0])


if __name__ == "__main__":
    unittest.main()
