# -*- coding: utf-8 -*-
"""「签到与福利中心」回归测试（不联网、不读真实账号）。

背景：看板这四张卡此前没有一张在显示真实数据 ——
  · 连续签到天数：后端写死 streak_days = 0；
  · 积分额度余额：上游真实字段是 total_balance，旧解析只认 remain/balance，
    解析不到就判「未知」；
  · Pro 福利包：Trae 没有这个东西（Qoder 看板遗留），卡片永远是「待确认」；
  · 本机虚拟化检测：/diag/vm 是不带 is_vm 的空壳，前端把「没数据」渲染成「物理机」。

覆盖：
  · 积分余额：真实 ide_user_ent_usage 结构（total_balance / usage_summary / 积分包）
    的解析与对账；国际版美元计费账号标「不适用」而不是 0；旧形状不受影响；
  · 连续签到：北京时间日界、上游「签到奖励」包发放日 ∪ 本地记录、断签归零、幂等；
  · /tasks 摘要：单账号 / 批量 / 国际版三种视图；落盘快照退化时以当前权益为准；
  · 签到任务：回写 extra.checkin（连续天数跨重启保留）、写签到流水、
    「今日已签」的轮询不重复记流水；
  · 虚拟化检测：vmbus.sys 不再单独判虚拟机；来宾驱动 / 系统型号 / hypervisor 标志才判。

夹具是 2026-11-25 实测响应的裁剪版（去掉了 user_id / entitlement_id 等标识）。

运行：
    python -m unittest test_issue_checkin_center -v
"""
import calendar
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import trae_accounts
import trae_client
import trae_fingerprint
import trae_tasks

BJT = 8 * 3600
DAY = 86400
# 夹具里的到期时间都相对「现在」算：这套测试哪天跑都不该因为日期过了而失效
NOW = int(time.time())


def bjt(year, month, day, hour=9, minute=0):
    """北京时间 year-month-day hour:minute 对应的 epoch 秒。"""
    return calendar.timegm((year, month, day, hour, minute, 0, 0, 0, 0)) - BJT


def credit_pack(name, limit, used=None, start=None, end=None, **extra):
    """一个真实形状的福利积分包（quota.credits_limit / usage.credits_amount）。"""
    base = {
        "display_desc": name,
        "entitlement_base_info": {
            "start_time": start or NOW - 3600,
            "end_time": end or NOW + 30 * DAY,
            "quota": {"credits_limit": limit, "no_bonus_quota": True},
        },
        "expire_time": end or NOW + 30 * DAY,
        "quota": {"credits_limit": limit, "no_bonus_quota": True},
        "status": 1,
        "usage": {},
    }
    if used is not None:
        base["usage"] = {"credits_amount": used}
    base.update(extra)
    return base


def checkin_pack(start, limit=100, used=None):
    """「签到奖励」包：每签到一个发放一个，start_time 即签到当天（北京时间）。"""
    pack = credit_pack("签到奖励", limit, used, start=start, end=start + 31 * DAY,
                       group_name="每日签到", group_type=1)
    pack["entitlement_base_info"]["product_extra"] = {"package_extra": {
        "package_name": "签到奖励", "package_source_type": 9,
        "quota": {"credits_limit": limit}}}
    return pack


def real_ent_usage():
    """实测响应的裁剪版（账号余额 1969.47 / 总额 2600 / 已用 630.53）。

    签到奖励包的发放时间取「现在」，所以任何一天跑都对应「今天已签」。
    """
    return {
        "balance_summary": [{"source": 1, "total_balance": 1969.47}],
        "is_credits_billing": True,
        "is_dollar_usage_billing": False,
        "total_balance": 1969.47,
        "trial_status": {"is_eligible_for_trial": False, "is_in_trial": False},
        "usage_summary": {"consumed_amount": 630.53,
                          "consumption_ratio": 0.24251153846153845,
                          "total_amount": 2600},
        "user_entitlement_pack_list": [
            credit_pack("TraeCode 邀请好友奖励", 500),
            credit_pack("新用户福利", 1500, 130.5256),
            {   # 不带 credits_limit 的能力包：不是积分包
                "display_desc": "免费", "status": 1, "usage": {},
                "expire_time": NOW + 5 * DAY,
                "quota": {"enable_solo_agent": True, "enable_solo_coder": True},
                "entitlement_base_info": {"start_time": NOW - 20 * DAY,
                                          "end_time": NOW + 5 * DAY},
            },
            credit_pack("每月登录赠送", 500, 500, start=NOW - 20 * DAY,
                        end=NOW + 5 * DAY),
            checkin_pack(NOW),
        ],
    }


def intl_ent_usage():
    """国际版免费版：按美元计费，没有积分余额这一项。"""
    quota = {"advanced_model_request_limit": 1000, "credits_limit": 0,
             "basic_usage_limit": 1, "enable_solo_lite": True}
    return {
        "billing_version": 3,
        "is_dollar_usage_billing": True,
        "user_entitlement_pack_list": [{
            "display_desc": "Free plan", "status": 1, "quota": quota,
            "expire_time": 0,
            "usage": {"basic_usage_amount": 0.02414, "credits_amount": 0},
            "entitlement_base_info": {"start_time": NOW - 20 * DAY,
                                      "end_time": NOW + 5 * DAY, "quota": quota},
        }],
    }


def entitlement(realm, ent_usage):
    """trae_client.fetch_entitlement 的封装形状。"""
    return {"realm": realm, "ent_usage": ent_usage, "pay_status": {},
            "errors": []}


class FakeAccount(object):
    def __init__(self, uid="acct-1", realm="cn", ent=None, extra=None):
        self.uid = uid
        self.nickname = uid
        self.realm = realm
        self.enabled = True
        self.access_token = "test-token"
        self.refresh_token = "test-refresh"
        self.expires_at = time.time() + 3600
        self.entitlement = ent
        self.usage = None
        self.usage_updated_at = 0
        self.extra = extra if extra is not None else {}
        self.saves = 0

    def save(self, directory=None):
        self.saves += 1


class FakeClient(object):
    def __init__(self, result=None, exception=None):
        self.result = result or {"ok": True, "already": False, "checked_in": True,
                                 "credits": 100, "earned_credit": 100,
                                 "message": "签到成功（积分 100）"}
        self.exception = exception
        self.calls = []

    def claim_checkin(self, account, realm=None):
        self.calls.append(account.uid)
        if self.exception:
            raise self.exception
        return dict(self.result)


class CheckinCenterBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="checkin_center_")
        self.env_patch = mock.patch.dict(os.environ, {
            "TRAE_PROXY_USAGE_DIR": self.tmp,
            "USAGE_DIR": self.tmp,
        }, clear=False)
        self.env_patch.start()
        trae_tasks.set_logger(None)

    def tearDown(self):
        trae_tasks.set_logger(None)
        self.env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def activity_rows(self):
        path = os.path.join(self.tmp, "activity.jsonl")
        if not os.path.isfile(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]


class CreditsBalanceTests(CheckinCenterBase):
    def test_credit_spend_rate_uses_observed_consumption_across_refreshes(self):
        def pack(pack_id, issued, used):
            row = credit_pack(pack_id, 100, used=used, start=issued)
            row["entitlement_base_info"]["entitlement_id"] = pack_id
            return row

        start = NOW - DAY // 2
        old_issue = start - DAY
        account = trae_accounts.Account({"uid": "credit-sample", "realm": "cn"},
                                        directory=self.tmp)
        before = [pack("existing", old_issue, 25), pack("unused", old_issue, None),
                  pack("reset", old_issue, 50),
                  pack("expired", old_issue, 70)]
        after = [pack("existing", old_issue, 35), pack("unused", old_issue, 3),
                 pack("reset", old_issue, 5),
                 pack("added", start + 1, 2), pack("imported", old_issue, 40)]
        with mock.patch.object(trae_accounts, "_now", return_value=start):
            account.set_usage(entitlement=entitlement("cn", {"user_entitlement_pack_list": before}))
        self.assertEqual(trae_tasks.estimated_daily_credit_usage(account, start), 0)
        with mock.patch.object(trae_accounts, "_now", return_value=NOW):
            account.set_usage(entitlement=entitlement("cn", {"user_entitlement_pack_list": after}))
        with open(account.path, encoding="utf-8") as handle:
            saved = trae_accounts.Account(json.load(handle))
        self.assertEqual(trae_tasks.estimated_daily_credit_usage(saved, NOW), 30)
        self.assertEqual(trae_tasks.estimated_daily_credit_usage(saved, NOW + DAY), 0)

    def test_real_shape_reads_total_balance_and_usage_summary(self):
        digest = trae_tasks._digest_entitlement(entitlement("cn", real_ent_usage()))
        self.assertTrue(digest["ok"])
        self.assertEqual(digest["unit"], "credits")
        self.assertEqual(digest["billing"], "credits")
        self.assertEqual(digest["remain"], 1969.47)
        self.assertEqual(digest["total"], 2600)
        self.assertEqual(digest["consumed"], 630.53)

    def test_credit_packs_do_the_math_upstream_leaves_out(self):
        account = FakeAccount(ent=entitlement("cn", real_ent_usage()))
        packs = {p["name"]: p for p in trae_tasks.credit_packs(account)}
        self.assertEqual(set(packs), {"TraeCode 邀请好友奖励", "新用户福利",
                                      "每月登录赠送", "签到奖励"})
        self.assertEqual((packs["新用户福利"]["total"],
                          packs["新用户福利"]["used"],
                          packs["新用户福利"]["remain"]), (1500, 130.53, 1369.47))
        self.assertEqual(packs["每月登录赠送"]["remain"], 0)      # 用满就是 0，不是未知
        self.assertEqual(packs["签到奖励"]["remain"], 100)
        # 包内相减之和必须与上游 total_balance 对得上（看板两处口径一致）
        self.assertEqual(round(sum(p["remain"] for p in packs.values()), 2),
                         real_ent_usage()["total_balance"])

    def test_without_total_balance_balance_is_sum_of_packs(self):
        ent = real_ent_usage()
        ent.pop("total_balance")
        ent.pop("balance_summary")
        digest = trae_tasks._digest_entitlement(entitlement("cn", ent))
        self.assertEqual(digest["remain"], 1969.47)
        self.assertEqual(digest["unit"], "credits")

    def test_expired_pack_counts_as_zero(self):
        ent = {"user_entitlement_pack_list": [
            credit_pack("旧福利", 500, start=NOW - 40 * DAY, end=NOW - DAY)]}
        packs = trae_tasks.credit_packs(FakeAccount(ent=entitlement("cn", ent)))
        self.assertEqual(packs[0]["remain"], 0)

    def test_unknown_stays_unknown_when_there_is_nothing_to_read(self):
        view = trae_tasks._credits_from_entitlement(
            entitlement("cn", {"user_entitlement_pack_list": []}), FakeAccount())
        self.assertTrue(view["ok"])
        self.assertFalse(view["quota_known"])
        self.assertFalse(view["inapplicable"])
        self.assertEqual(view["unit"], "")

    def test_intl_dollar_billing_is_inapplicable_not_zero(self):
        view = trae_tasks._credits_from_entitlement(
            entitlement("intl", intl_ent_usage()), FakeAccount(realm="intl"))
        self.assertTrue(view["ok"])
        # 旧逻辑把请求限额 1000 当成积分总额、余额恒为 0，看着像积分耗尽
        self.assertFalse(view["quota_known"])
        self.assertTrue(view["inapplicable"])
        self.assertIn("国际版", view["reason"])
        self.assertEqual(view["remain"], 0)

    def test_legacy_shapes_are_unchanged(self):
        digest = trae_tasks._digest_entitlement({"plan": "Pro", "remain": 10,
                                                 "total": 100})
        self.assertEqual((digest["remain"], digest["total"]), (10, 100))
        view = trae_tasks._credits_from_entitlement(
            {"plan": "Pro", "remain": 10, "total": 100}, FakeAccount())
        self.assertTrue(view["quota_known"])
        self.assertFalse(view["inapplicable"])
        self.assertEqual((view["remain"], view["size"]), (10, 100))

    def test_round_credit_keeps_two_decimals_only_when_needed(self):
        self.assertEqual(trae_tasks._round_credit(1969.47), 1969.47)
        self.assertEqual(trae_tasks._round_credit(3069.9399999999996), 3069.94)
        self.assertEqual(trae_tasks._round_credit(100.0), 100)
        self.assertEqual(trae_tasks._round_credit(None), 0)


class StreakTests(CheckinCenterBase):
    def test_day_key_follows_beijing_midnight(self):
        # 北京 11-25 00:30 = UTC 11-24 16:30：必须算 11-25，不能跟着 UTC 或机器时区走
        self.assertEqual(trae_tasks.checkin_day_key(bjt(2026, 11, 25, 0, 30)),
                         "2026-11-25")
        self.assertEqual(trae_tasks.checkin_day_key(bjt(2026, 11, 24, 23, 50)),
                         "2026-11-24")

    def test_day_shift_crosses_month_and_year(self):
        self.assertEqual(trae_tasks._checkin_day_shift("2026-11-01", -1),
                         "2026-10-31")
        self.assertEqual(trae_tasks._checkin_day_shift("2026-01-01", -1),
                         "2025-12-31")
        self.assertEqual(trae_tasks._checkin_day_shift("2026-02-28", 1), "2026-03-01")
        self.assertEqual(trae_tasks._checkin_day_shift("not-a-day", -1), "")

    def test_streak_comes_from_checkin_reward_packs(self):
        ent = {"user_entitlement_pack_list": [
            checkin_pack(bjt(2026, 11, 23)), checkin_pack(bjt(2026, 11, 24)),
            checkin_pack(bjt(2026, 11, 25, 0, 5))]}
        account = FakeAccount(ent=entitlement("cn", ent))
        streak = trae_tasks.checkin_streak(account, today="2026-11-25")
        self.assertEqual((streak["days"], streak["today"], streak["alive"]),
                         (3, True, True))
        self.assertEqual(streak["end"], "2026-11-25")

    def test_broken_streak_counts_from_the_latest_run_only(self):
        ent = {"user_entitlement_pack_list": [
            checkin_pack(bjt(2026, 11, 20)), checkin_pack(bjt(2026, 11, 21)),
            checkin_pack(bjt(2026, 11, 24)), checkin_pack(bjt(2026, 11, 25))]}
        account = FakeAccount(ent=entitlement("cn", ent))
        self.assertEqual(trae_tasks.checkin_streak(account, "2026-11-25")["days"], 2)

    def test_not_checked_in_today_keeps_streak_until_the_day_ends(self):
        ent = {"user_entitlement_pack_list": [
            checkin_pack(bjt(2026, 11, 22)), checkin_pack(bjt(2026, 11, 23))]}
        account = FakeAccount(ent=entitlement("cn", ent))
        alive = trae_tasks.checkin_streak(account, "2026-11-24")
        self.assertEqual((alive["days"], alive["today"], alive["alive"]), (2, False, True))
        broken = trae_tasks.checkin_streak(account, "2026-11-25")
        self.assertEqual((broken["days"], broken["alive"], broken["end"]), (0, False, ""))

    def test_only_checkin_packs_count(self):
        ent = {"user_entitlement_pack_list": [
            credit_pack("新用户福利", 1500, start=bjt(2026, 11, 25)),
            credit_pack("TraeCode 邀请好友奖励", 500, start=bjt(2026, 11, 24))]}
        account = FakeAccount(ent=entitlement("cn", ent))
        self.assertEqual(trae_tasks.checkin_streak(account, "2026-11-25")["days"], 0)

    def test_local_days_extend_streak_beyond_the_31_day_upstream_window(self):
        # 上游只留未过期的签到包；本地记录把连续天数接上
        ent = {"user_entitlement_pack_list": [checkin_pack(bjt(2026, 11, 25))]}
        extra = {"checkin": {"days": ["2026-11-24"], "checked_in": True}}
        account = FakeAccount(ent=entitlement("cn", ent), extra=extra)
        streak = trae_tasks.checkin_streak(account, "2026-11-25")
        self.assertEqual(streak["days"], 2)

    def test_legacy_snapshot_without_days_seeds_from_at(self):
        today = trae_tasks.checkin_day_key()
        extra = {"checkin": {"at": time.strftime("%Y-%m-%d %H:%M:%S",
                                                 time.localtime(time.time())),
                             "checked_in": True, "credits": 100}}
        streak = trae_tasks.checkin_streak(FakeAccount(extra=extra), today)
        self.assertEqual((streak["days"], streak["today"]), (1, True))
        unchecked = trae_tasks.checkin_streak(
            FakeAccount(extra={"checkin": dict(extra["checkin"], checked_in=False)}),
            today)
        self.assertEqual(unchecked["days"], 0)

    def test_store_result_is_idempotent_and_persists_once_a_day(self):
        account = FakeAccount()
        now = bjt(2026, 11, 25, 22, 10)
        first = trae_tasks.store_checkin_result(
            account, {"ok": True, "checked_in": True, "already": False,
                      "credits": 100, "earned_credit": 100,
                      "raw": {"status": {"extra_credits": 100, "enable": True}}},
            ts=now)
        again = trae_tasks.store_checkin_result(account, {"checked_in": True, "credits": 100},
                                                ts=now + 3600)
        self.assertEqual(first["days"], ["2026-11-25"])
        self.assertEqual(again["days"], ["2026-11-25"])
        self.assertEqual(first["extra_credits"], 100)
        self.assertEqual(first["earned_credit"], 100)
        self.assertEqual(again["earned_credit"], 100)       # 状态查询不抹掉到账记录
        self.assertEqual(account.saves, 1)                  # 同一天只落盘一次

    def test_store_result_without_checkin_records_no_day(self):
        account = FakeAccount()
        state = trae_tasks.store_checkin_result(
            account, {"checked_in": False, "credits": 100}, ts=bjt(2026, 11, 25, 8))
        self.assertNotIn("days", state)
        self.assertEqual(account.saves, 0)

    def test_store_result_survives_accounts_without_extra_dict(self):
        account = FakeAccount()
        del account.extra
        state = trae_tasks.store_checkin_result(
            account, {"checked_in": True}, ts=bjt(2026, 11, 25, 9))
        self.assertEqual(state["days"], ["2026-11-25"])
        self.assertEqual(account.extra["checkin"]["days"], ["2026-11-25"])


class SummaryViewTests(CheckinCenterBase):
    def setUp(self):
        super(SummaryViewTests, self).setUp()
        self.today = trae_tasks.checkin_day_key()
        self.cn = FakeAccount("cn-1", ent=entitlement("cn", real_ent_usage()))

    def test_single_cn_account(self):
        summary = trae_tasks._build_summary([self.cn], {}, mode=None)
        self.assertEqual(summary["energy"], 1969.47)
        self.assertEqual(summary["streak_days"], 1)
        self.assertTrue(summary["streak_today"])
        self.assertEqual(summary["checkin"]["state"], "checked_in")
        self.assertTrue(summary["checkin"]["supported"])
        self.assertEqual(summary["entitlement"]["total"], 2600)
        self.assertEqual(summary["entitlement"]["consumed"], 630.53)
        self.assertEqual(summary["entitlement"]["remain"], 1969.47)
        self.assertEqual(summary["credit_packs_count"], 4)
        self.assertEqual(len(summary["credit_packs"]), 4)
        self.assertNotIn("credits_unknown", summary)

    def test_public_account_checkin_matches_welfare_summary(self):
        before_midnight = bjt(2026, 11, 25, 23, 59)
        after_midnight = before_midnight + 60
        account = trae_accounts.Account({"uid": "cn-checkin", "realm": "cn"})
        cases = (
            (before_midnight, {"user_entitlement_pack_list": [checkin_pack(before_midnight)]},
             {}, "checked_in"),
            (before_midnight, None, {"at_ts": before_midnight, "checked_in": True}, "checked_in"),
            (after_midnight, None, {"at_ts": before_midnight, "checked_in": True}, "unknown"),
            (after_midnight, None, {"at_ts": after_midnight, "checked_in": False}, "pending"),
            (after_midnight, None, {"enable": False}, "disabled"),
        )
        for clock, ent, state, expected in cases:
            with self.subTest(expected=expected, clock=clock):
                account.entitlement = ent
                account.extra["checkin"] = state
                with mock.patch.object(trae_tasks.time, "time", return_value=clock):
                    summary = trae_tasks._build_summary([account], {})
                self.assertEqual(summary["checkin"]["state"], expected)
                self.assertEqual(account.public(now=clock)["checkinState"], expected)
        international = trae_accounts.Account({"uid": "intl-checkin", "realm": "intl"})
        self.assertEqual(international.public()["checkinState"], "unsupported")

    def test_pending_today_when_status_says_not_checked_in(self):
        extra = {"checkin": {"at_ts": int(time.time()), "checked_in": False}}
        account = FakeAccount("cn-2", extra=extra)
        summary = trae_tasks._build_summary([account], {}, mode=None)
        self.assertEqual(summary["checkin"]["state"], "pending")
        self.assertIs(summary["streak_today"], False)

    def test_intl_single_account_is_not_applicable(self):
        account = FakeAccount("intl-1", realm="intl",
                              ent=entitlement("intl", intl_ent_usage()))
        summary = trae_tasks._build_summary([account], {}, mode=None)
        self.assertIsNone(summary["energy"])
        self.assertTrue(summary["energy_inapplicable"])
        self.assertNotIn("credits_unknown", summary)
        self.assertIn("国际版", summary["energy_note"])
        self.assertFalse(summary["checkin"]["supported"])
        self.assertEqual(summary["checkin"]["state"], "unsupported")
        self.assertIsNone(summary["streak_today"])

    def test_batch_view_sums_credits_and_excludes_intl(self):
        intl = FakeAccount("intl-1", realm="intl",
                           ent=entitlement("intl", intl_ent_usage()))
        other = FakeAccount("cn-2", ent=entitlement("cn", real_ent_usage()))
        summary = trae_tasks._build_summary([self.cn, other, intl], {}, mode="all")
        self.assertEqual(summary["energy"], 3938.94)
        self.assertEqual(summary["credits"]["remain"], 3938.94)
        self.assertEqual(summary["credits_unknown_accounts"], ["intl-1"])
        self.assertEqual(summary["credits_excluded"][0]["inapplicable"], True)
        self.assertIn("国际版", summary["credits_excluded"][0]["reason"])
        self.assertEqual(summary["checkin"]["state"], "all_done")
        self.assertEqual(summary["checkin"]["total"], 2)
        self.assertNotIn("energy_note", summary)

    def test_truly_unknown_account_is_excluded_with_that_reason(self):
        broken = FakeAccount("cn-x")            # 没有任何权益快照
        summary = trae_tasks._build_summary([self.cn, broken], {}, mode="all")
        self.assertEqual(summary["energy"], 1969.47)
        row = summary["credits_excluded"][0]
        self.assertEqual(row["uid"], "cn-x")
        self.assertFalse(row["inapplicable"])
        self.assertTrue(row["reason"])          # 看板悬浮要能说出为什么被排除
        self.assertIn("额度", row["reason"])

    def test_excluded_reason_falls_back_when_digest_has_none(self):
        account = FakeAccount("cn-y")
        account.entitlement = {"plan": "Pro", "is_dollar_usage_billing": False,
                               "remain": 0, "total": 0}
        summary = trae_tasks._build_summary([account], {}, mode="all")
        row = summary["credits_excluded"][0]
        self.assertIn("未知", row["reason"])

    def test_single_truly_unknown_account_keeps_null_contract(self):
        summary = trae_tasks._build_summary([FakeAccount("cn-x")], {}, mode=None)
        self.assertIsNone(summary["energy"])
        self.assertTrue(summary["credits_unknown"])
        self.assertFalse(summary.get("energy_inapplicable"))
        # 但真的归零要照实显示 0，不能混成「未知」
        exhausted = FakeAccount("cn-0", ent=entitlement("cn", {
            "total_balance": 0, "is_credits_billing": True,
            "user_entitlement_pack_list": [credit_pack("福利", 500, 500)]}))
        self.assertEqual(
            trae_tasks._build_summary([exhausted], {}, mode=None)["energy"], 0)

    def test_stale_unknown_snapshot_does_not_override_live_entitlement(self):
        # 旧版解析写下的快照把账号判成「未知」；账号当前权益能解析出余额就以它为准
        stale = {self.cn.uid: {"credits": {"ok": True, "quota_known": False,
                                           "remain": 0, "size": 0},
                               "entitlement": {"ok": True, "remain": 0, "total": 0}}}
        summary = trae_tasks._build_summary([self.cn], {"accounts": stale}, mode=None)
        self.assertEqual(summary["energy"], 1969.47)
        self.assertEqual(summary["entitlement"]["remain"], 1969.47)
        self.assertEqual(summary["streak_days"], 1)

    def test_degraded_upstream_this_round_keeps_last_known_balance(self):
        # 这一轮上游退化成空响应：不能在「1969.47」和「未知」之间来回跳
        degraded = FakeAccount("cn-1", ent=entitlement(
            "cn", {"user_entitlement_pack_list": []}))
        last_known = {"cn-1": {"credits": {
            "ok": True, "quota_known": True, "remain": 1969.47, "size": 2600,
            "unit": "credits"}}}
        summary = trae_tasks._build_summary([degraded], {"accounts": last_known},
                                            mode=None)
        self.assertEqual(summary["energy"], 1969.47)
        self.assertNotIn("credits_unknown", summary)

    def test_intl_inapplicable_beats_an_old_known_snapshot(self):
        # 旧解析器给国际版账号写过「已知、余额 0」的快照：那是把请求限额当成了积分
        account = FakeAccount("intl-1", realm="intl",
                              ent=entitlement("intl", intl_ent_usage()))
        stale = {"intl-1": {"credits": {"ok": True, "quota_known": True,
                                        "remain": 0, "size": 1000}}}
        summary = trae_tasks._build_summary([account], {"accounts": stale},
                                            mode=None)
        self.assertIsNone(summary["energy"])
        self.assertTrue(summary["energy_inapplicable"])

    def test_travel_never_claims_a_claimable_pro_pack(self):
        # 余额 > 0 不等于「有包可领」：旧看板据此渲染「Pro 包可领取！」
        travel = trae_tasks._build_summary([self.cn], {}, mode=None)["travel"]
        self.assertNotEqual(travel["state"], "arrived")
        self.assertEqual(travel["reward_credit"], 0)

    def test_fetch_tasks_view_returns_summary_for_single_and_batch(self):
        class Pool(object):
            def __init__(self, accounts):
                self.accounts = accounts

        pool = Pool([self.cn])
        single = trae_tasks.fetch_tasks_view(pool, realm="cn", uid=self.cn.uid)
        self.assertEqual(single["mode"], None)
        self.assertEqual(single["summary"]["energy"], 1969.47)
        self.assertEqual(single["summary"]["checkin"]["state"], "checked_in")
        batch = trae_tasks.fetch_tasks_view(pool, realm="cn", uid=None)
        self.assertEqual(batch["mode"], "all")
        self.assertEqual(batch["summary"]["streak_days"], 1)
        self.assertEqual(batch["accounts"][0]["credits"]["unit"], "credits")

    def test_describe_usage_reports_credit_total(self):
        row = trae_tasks._describe_usage(
            {"last_run": "2026-11-25 22:05:00",
             "stats": {"refreshed": 1, "accounts": 1, "failed": 0}},
            [self.cn], {})
        self.assertIn("余额合计 1969.47", row)


class CheckinTaskTests(CheckinCenterBase):
    def run_daily(self, account, client):
        with mock.patch.object(trae_tasks, "_client_module", return_value=client):
            return trae_tasks.task_daily_checkin(accounts=[account],
                                                 pacing=trae_tasks.make_pacing(
                                                     "checkin", interval=0, jitter=0))

    def test_fresh_checkin_records_day_streak_and_activity(self):
        account = FakeAccount("cn-1")
        client = FakeClient({"ok": True, "already": False, "checked_in": True,
                             "credits": 100, "earned_credit": 100,
                             "message": "签到成功（积分 100）"})
        result = self.run_daily(account, client)
        self.assertTrue(result["ok"])
        self.assertEqual(result["stats"]["earned_credit"], 100)
        state = account.extra["checkin"]
        self.assertEqual(state["days"], [trae_tasks.checkin_day_key()])
        self.assertEqual(state["earned_credit"], 100)
        self.assertEqual(account.saves, 1)                  # 新的一天落盘一次
        self.assertEqual(trae_tasks.checkin_streak(account)["days"], 1)
        rows = self.activity_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["ok"], rows[0]["amount"]),
                         ("checkin", True, 100))

    def test_already_checked_poll_adds_no_activity_rows(self):
        account = FakeAccount("cn-1", extra={
            "checkin": {"days": [trae_tasks.checkin_day_key()],
                        "checked_in": True}})
        client = FakeClient({"ok": True, "already": True, "checked_in": True,
                             "credits": 100, "earned_credit": 0,
                             "message": "今日已签到（积分 100）"})
        result = self.run_daily(account, client)
        self.assertEqual(result["stats"]["already"], 1)
        self.assertEqual(self.activity_rows(), [])
        self.assertEqual(account.extra["checkin"]["days"],
                         [trae_tasks.checkin_day_key()])
        self.assertEqual(account.saves, 0)                  # 同一天不重复落盘

    def test_failed_checkin_is_recorded_as_failure_and_no_day(self):
        account = FakeAccount("cn-1")
        client = FakeClient({"ok": False, "checked_in": False, "credits": 0,
                             "earned_credit": 0, "message": "签到未生效"})
        result = self.run_daily(account, client)
        self.assertFalse(result["ok"])
        self.assertNotIn("days", account.extra["checkin"])
        rows = self.activity_rows()
        self.assertEqual((len(rows), rows[0]["ok"]), (1, False))

    def test_exception_keeps_streak_fields_and_logs_failure(self):
        yesterday = trae_tasks._checkin_day_shift(trae_tasks.checkin_day_key(), -1)
        account = FakeAccount("cn-1", extra={
            "checkin": {"days": [yesterday], "checked_in": True}})
        result = self.run_daily(account, FakeClient(exception=RuntimeError("boom")))
        self.assertFalse(result["ok"])
        self.assertEqual(account.extra["checkin"]["days"], [yesterday])
        self.assertEqual(self.activity_rows()[0]["ok"], False)

    def test_intl_account_is_skipped_without_activity(self):
        account = FakeAccount("intl-1", realm="intl")
        client = FakeClient()
        result = self.run_daily(account, client)
        self.assertEqual(result["stats"]["skipped"], 1)
        self.assertEqual(client.calls, [])
        self.assertEqual(self.activity_rows(), [])

    def test_run_checkin_writes_snapshot_and_activity(self):
        # 账号面板的「每日签到」按钮走这条路径；此前它不回写快照
        account = FakeAccount("cn-1")
        client = FakeClient()
        with mock.patch.object(trae_tasks, "_client_module", return_value=client):
            result = trae_tasks.run_checkin(account)
        self.assertTrue(result["ok"])
        self.assertEqual(account.extra["checkin"]["days"],
                         [trae_tasks.checkin_day_key()])
        self.assertEqual(len(self.activity_rows()), 1)

    def test_activity_summary_counts_success_failure_and_credits(self):
        import trae_activity
        trae_activity.record(self.tmp, "checkin", True, uid="a", amount=100)
        trae_activity.record(self.tmp, "checkin", True, uid="b", amount=0.5)
        trae_activity.record(self.tmp, "checkin", False, uid="c")
        trae_activity.record(self.tmp, "claim", True, uid="d", amount=20)
        rows = trae_activity.recent(self.tmp)
        self.assertEqual(trae_activity.summarize(rows),
                         {"ok": 3, "failed": 1, "earned_credits": 120.5})

    def test_activity_summary_reads_retained_rotated_records(self):
        import trae_activity
        with mock.patch.object(trae_activity, "MAX_BYTES", 1):
            trae_activity.record(self.tmp, "checkin", True, amount=100)
            trae_activity.record(self.tmp, "checkin", False)
        rows = trae_activity.recent(self.tmp, limit=None)
        self.assertEqual(trae_activity.summarize(rows),
                         {"ok": 1, "failed": 1, "earned_credits": 100})


class ClaimCheckinEarnedTests(unittest.TestCase):
    """claim_checkin 的到账口径（2026-12-03 修）：status 的 credits 是「今日签到
    可得积分」，签到前后是同一个数，不是余额 —— 拿 after-before 求差额永远 0，
    看板流水的「积分」列因此 37 条全是 0。官方客户端也是签到前缓存 credits、
    签到后原样当奖励额喂给签到抽奖。"""

    def _claim(self, before, after):
        calls = []

        def status(*args, **kwargs):
            calls.append(1)
            return dict(before if len(calls) == 1 else after)

        with mock.patch.object(trae_client, "checkin_status", side_effect=status), \
             mock.patch.object(trae_client, "request_json",
                               return_value={"code": 0, "message": "success"}), \
             mock.patch("time.sleep"):
            return trae_client.claim_checkin({"uid": "acct-1", "realm": "cn"}, realm="cn")

    def test_reward_credits_count_as_earned(self):
        res = self._claim({"checked_in": False, "credits": 100, "enable": True},
                          {"checked_in": True, "credits": 100, "extra_credits": 100,
                           "code": 0})
        self.assertTrue(res["ok"])
        self.assertFalse(res["already"])
        self.assertEqual(res["credits"], 100)
        self.assertEqual(res["earned_credit"], 100)      # 不再是 after - before = 0
        self.assertEqual(res["message"], "签到成功（积分 100）")

    def test_not_effective_earns_nothing(self):
        res = self._claim({"checked_in": False, "credits": 100},
                          {"checked_in": False, "credits": 100})
        self.assertFalse(res["ok"])
        self.assertEqual(res["earned_credit"], 0)

    def test_already_checked_in_earns_nothing(self):
        res = self._claim({"checked_in": True, "credits": 100}, {})
        self.assertTrue(res["already"])
        self.assertEqual(res["earned_credit"], 0)


class VmDetectTests(unittest.TestCase):
    """本机交叉校验：只认强信号，不再把 vmbus.sys 当成虚拟机证据。"""

    def local_windows(self, identity, driver_files=(), vmbus=False):
        names = set(driver_files) | ({"vmbus.sys"} if vmbus else set())
        with mock.patch.object(trae_fingerprint.os, "name", "nt"), \
                mock.patch.object(trae_fingerprint.os.path, "isfile",
                                  lambda p: os.path.basename(str(p)) in names), \
                mock.patch.object(trae_fingerprint, "_win_system_identity",
                                  return_value=identity):
            return trae_fingerprint.vm_status(bridge_available=False)

    def local_linux(self, cpuinfo="", dmi=(), xen=False):
        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == "/proc/cpuinfo":
                return io.StringIO(cpuinfo)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(trae_fingerprint.os, "name", "posix"), \
                mock.patch("builtins.open", fake_open), \
                mock.patch.object(trae_fingerprint.os.path, "exists",
                                  lambda p: xen if str(p) == "/proc/xen"
                                  else False), \
                mock.patch.object(trae_fingerprint, "_linux_dmi_identity",
                                  return_value=list(dmi)):
            return trae_fingerprint.vm_status(bridge_available=False)

    def test_physical_machine_with_vmbus_is_not_a_vm(self):
        # 实测误报：技嘉 B760M + i5-13600KF 的台式机只因开着 VBS 就被判成 Hyper-V
        status = self.local_windows(
            ("Gigabyte Technology Co., Ltd.", "B760M AORUS PRO DDR4"),
            vmbus=True)
        self.assertFalse(status["is_vm"])
        self.assertEqual(status["source"], "local")
        self.assertIn("物理机", status["summary"])
        self.assertTrue(any("VMBus" in e for e in status["evidence"]))

    def test_hyper_v_guest_is_a_vm(self):
        status = self.local_windows(("Microsoft Corporation", "Virtual Machine"),
                                    vmbus=True)
        self.assertTrue(status["is_vm"])
        self.assertEqual(status["brand_cn"], "Hyper-V（微软）")

    def test_guest_tools_drivers_are_a_vm(self):
        status = self.local_windows(("VMware, Inc.", "VMware Virtual Platform"),
                                    ("vmci.sys", "vmhgfs.sys"))
        self.assertTrue(status["is_vm"])
        self.assertEqual(status["brand_cn"], "VMware")
        status = self.local_windows(("innotek GmbH", "VirtualBox"),
                                    ("vboxguest.sys",))
        self.assertTrue(status["is_vm"])
        self.assertEqual(status["brand_cn"], "Oracle VirtualBox")

    def test_bare_metal_xeon_server_is_not_a_vm(self):
        status = self.local_windows(("Dell Inc.", "PowerEdge R750"))
        self.assertFalse(status["is_vm"])

    def test_linux_hypervisor_flag_and_dmi_are_a_vm(self):
        status = self.local_linux("model name : QEMU Virtual CPU version 2.5+\n"
                                  "flags : fpu vme hypervisor\n",
                                  dmi=("QEMU", "Standard PC (Q35 + ICH9, 2009)"))
        self.assertTrue(status["is_vm"])
        self.assertEqual(status["brand_cn"], "QEMU")

    def test_linux_bare_metal_is_not_a_vm_even_on_a_cloud_cpu(self):
        status = self.local_linux(
            "model name : Intel(R) Xeon(R) Platinum 8259CL CPU @ 2.50GHz\n"
            "flags : fpu vme\n", dmi=("Dell Inc.", "PowerEdge R750"))
        self.assertFalse(status["is_vm"])
        self.assertTrue(any("云主机常见型号" in e for e in status["evidence"]))

    def test_bridge_verdict_still_wins_when_present(self):
        with mock.patch.object(trae_fingerprint, "_local_vm_evidence",
                               return_value=(["处理器型号：x"], "")):
            status = trae_fingerprint.vm_status({"isVm": True, "percentage": 88,
                                                 "brand": "KVM", "vmTypeCode": 3})
        self.assertTrue(status["is_vm"])
        self.assertEqual(status["source"], "runtime-info")
        self.assertEqual(status["level"], "高")
        self.assertEqual(trae_fingerprint.vm_status(
            {"isVm": False, "percentage": 0}, True)["source"], "runtime-info")

    def test_match_token_ignores_trademark_symbols(self):
        self.assertEqual(trae_fingerprint._match_token(
            "Intel(R) Xeon(R) Platinum 8259CL", ("Xeon Platinum",)), "Xeon Platinum")
        self.assertEqual(trae_fingerprint._match_token(
            "13th Gen Intel(R) Core(TM) i5-13600KF", ("Xeon",)), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
