# -*- coding: utf-8 -*-
"""issue #6 并发/调度回归测试（只读假账号，不触碰真实凭证）。

覆盖：
  · 批量签到默认错峰 45~120s，sleep/rng 可注入，测试不真等待；
  · 保活/权益刷新沿用 0.2s 节流，同样可注入；
  · 调度器 09:00/21:00 加 0~25 分钟窗口抖动，clock/rng 可注入；
  · 抖动窗口跨重启保留、错过不补跑、异常不被吞成成功；
  · 每日签到按北京时间签到日在 09:00~22:00 随机抽时刻：到点只跑签到、当天
    只跑一次、重启不重掷、错过当天补跑、跨日不补；维护巡检时刻前不抢跑、
    失败后兜底重试；窗口可用环境变量 / configure 调整；
  · 既有返回键/签名兼容；调度器不修改账号池的每号并发上限。

运行：
    python -m unittest test_issue_scheduling -v
    python test_issue_scheduling.py
"""
import calendar
import datetime
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import trae_accounts
import trae_client
import trae_scheduler
import trae_tasks


def local_epoch(year, month, day, hour, minute=0, second=0):
    return time.mktime((year, month, day, hour, minute, second, 0, 0, -1))


def beijing_epoch(year, month, day, hour, minute=0, second=0):
    """北京时间某时刻 -> epoch（与机器时区无关；调度器的签到日按北京日界）。"""
    return calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0)) - 8 * 3600


class FakeClock(object):
    def __init__(self, ts):
        self.ts = float(ts)

    def __call__(self):
        return self.ts

    def set(self, ts):
        self.ts = float(ts)

    def advance(self, seconds):
        self.ts += float(seconds)


class FakeRng(object):
    """uniform() 返回区间内固定比例；默认 0.5 = 抖动中位。"""

    def __init__(self, ratio=0.5):
        self.ratio = float(ratio)
        self.calls = 0

    def uniform(self, low, high):
        self.calls += 1
        return float(low) + (float(high) - float(low)) * self.ratio


class FakeAccount(object):
    def __init__(self, uid, realm="cn", expires_in=3600,
                 access_token="test-token", refresh_token="test-refresh"):
        self.uid = uid
        self.nickname = uid
        self.realm = realm
        self.enabled = True
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expires_at = time.time() + float(expires_in)
        self.plan = ""
        self.last_error = ""
        self.path = None
        self.extra = {}
        self.usage = None
        self.entitlement = None
        self.usage_updated_at = 0

    def refresh(self, force=False):
        self.expires_at = time.time() + 7 * 86400
        return True

    def set_usage(self, usage=None, entitlement=None, persist=True):
        if usage:
            self.usage = usage
        if entitlement:
            self.entitlement = entitlement
        self.usage_updated_at = int(time.time())
        return {"ok": True}


class FakeClient(object):
    def __init__(self, result=None, exception_on=None, exception=None):
        self.calls = []
        self.result = result or {
            "ok": True, "already": False, "checked_in": True,
            "credits": 100, "earned_credit": 100, "message": "success",
        }
        self.exception_on = exception_on
        self.exception = exception or RuntimeError("upstream boom")

    def claim_checkin(self, account, realm=None):
        self.calls.append(account.uid)
        if self.exception_on and account.uid == self.exception_on:
            raise self.exception
        return dict(self.result)

    def fetch_usage(self, account, realm=None):
        return {"input_token": 3, "output_token": 2, "total_token": 5}

    def fetch_entitlement(self, account, realm=None):
        return {"plan": "Pro", "remain": 10, "total": 100}


class FakePool(object):
    def __init__(self, accounts=None, directory=None):
        self.accounts = list(accounts or [])
        self.dir = directory or tempfile.mkdtemp(prefix="issue6_pool_")
        self.max_inflight = 8


class Issue6TestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="issue6_test_")
        self.env_patch = mock.patch.dict(os.environ, {
            "TRAE_PROXY_USAGE_DIR": self.tmp,
            "USAGE_DIR": self.tmp,
        }, clear=False)
        self.env_patch.start()
        # 避免 scheduler.log 导入真实网关（重且有副作用）
        self.proxy_stub = types.SimpleNamespace(
            add_log_entry=lambda *args, **kwargs: None)
        self.sys_patch = mock.patch.dict(sys.modules,
                                         {"trae_proxy": self.proxy_stub})
        self.sys_patch.start()
        trae_tasks.set_logger(None)

    def tearDown(self):
        trae_tasks.set_logger(None)
        self.sys_patch.stop()
        self.env_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_pacing(self, kind="checkin", interval=10.0, jitter=5.0,
                    ratio=0.5, sleeps=None):
        sleeps = sleeps if sleeps is not None else []

        def _sleep(delay):
            sleeps.append(delay)

        pacing = trae_tasks.make_pacing(
            kind, interval=interval, jitter=jitter, sleep=_sleep,
            rng=FakeRng(ratio))
        return pacing, sleeps

    def make_scheduler(self, clock=None, ratio=0.5, jitter=1500.0,
                       accounts=None, pacing=None, checkin_window=None):
        """默认把随机签到窗口放到 23:00~24:00：下面的抖动测试时钟最晚到 21:17，
        任何机器时区下签到都不会到点，旧断言只盯着维护巡检。"""
        clock = clock or FakeClock(local_epoch(2026, 11, 11, 8, 30, 0))
        pool = FakePool(accounts or [FakeAccount("acct-a")],
                        directory=os.path.join(self.tmp, "accounts"))
        os.makedirs(pool.dir, exist_ok=True)
        if pacing is None:
            pacing, _ = self.make_pacing(interval=10, jitter=5)
        if checkin_window is None:
            checkin_window = (23 * 3600, 24 * 3600)
        return trae_scheduler.Scheduler(
            pool, state_dir=self.tmp, clock=clock, rng=FakeRng(ratio),
            schedule_jitter_seconds=jitter, checkin_pacing=pacing,
            checkin_window=checkin_window), clock, pool


class PacingConfigTests(Issue6TestBase):
    def test_defaults_are_conservative(self):
        with mock.patch.dict(os.environ, {
            "TRAE_CHECKIN_INTERVAL_SECONDS": "",
            "TRAE_CHECKIN_JITTER_SECONDS": "",
            "TRAE_TASK_INTERVAL_SECONDS": "",
            "TRAE_TASK_JITTER_SECONDS": "",
        }, clear=False):
            self.assertEqual(trae_tasks.pacing_defaults("checkin"),
                             {"interval": 45.0, "jitter": 75.0})
            self.assertEqual(trae_tasks.pacing_defaults("task"),
                             {"interval": 0.2, "jitter": 0.0})

    def test_env_overrides(self):
        with mock.patch.dict(os.environ, {
            "TRAE_CHECKIN_INTERVAL_SECONDS": "1.5",
            "TRAE_CHECKIN_JITTER_SECONDS": "2.5",
            "TRAE_TASK_INTERVAL_SECONDS": "0.7",
            "TRAE_TASK_JITTER_SECONDS": "0.3",
        }, clear=False):
            self.assertEqual(trae_tasks.pacing_defaults("checkin"),
                             {"interval": 1.5, "jitter": 2.5})
            self.assertEqual(trae_tasks.pacing_defaults("task"),
                             {"interval": 0.7, "jitter": 0.3})

    def test_invalid_and_negative_env_are_safe(self):
        with mock.patch.dict(os.environ, {
            "TRAE_CHECKIN_INTERVAL_SECONDS": "not-a-number",
            "TRAE_CHECKIN_JITTER_SECONDS": "-9",
        }, clear=False):
            values = trae_tasks.pacing_defaults("checkin")
            self.assertEqual(values["interval"], 45.0)
            self.assertEqual(values["jitter"], 0.0)

    def test_make_pacing_injection_does_not_sleep(self):
        sleeps = []
        pacing = trae_tasks.make_pacing(
            "checkin", interval=1.0, jitter=2.0,
            sleep=sleeps.append, rng=FakeRng(0.5))
        delay = trae_tasks._pace(pacing, 1)
        self.assertEqual(delay, 2.0)
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(trae_tasks.pacing_view(pacing),
                         {"kind": "checkin", "interval": 1.0, "jitter": 2.0})


class DailyCheckinPacingTests(Issue6TestBase):
    def test_only_cn_accounts_are_paced_and_result_not_faked(self):
        accounts = [FakeAccount("cn1"), FakeAccount("cn2"),
                    FakeAccount("cn3"), FakeAccount("intl", realm="intl")]
        client = FakeClient(result={
            "ok": True, "already": True, "checked_in": True,
            "credits": 100, "earned_credit": 0, "message": "already",
        })
        pacing, sleeps = self.make_pacing()
        with mock.patch.object(trae_tasks, "_client_module", lambda: client):
            result = trae_tasks.task_daily_checkin(
                accounts=accounts, pacing=pacing, trigger="test")
        self.assertTrue(result["ok"])
        self.assertEqual(client.calls, ["cn1", "cn2", "cn3"])
        self.assertEqual(sleeps, [12.5, 12.5])
        self.assertEqual(result["stats"]["skipped"], 1)
        self.assertEqual(result["stats"]["paced_seconds"], 25.0)
        self.assertEqual(result["stats"]["waits"], [12.5, 12.5])
        self.assertEqual(result["stats"]["pacing"]["interval"], 10.0)
        self.assertEqual(result["stats"]["pacing"]["jitter"], 5.0)

    def test_cn_failure_is_reported_not_swallowed(self):
        accounts = [FakeAccount("cn1"), FakeAccount("cn2"), FakeAccount("cn3")]
        client = FakeClient(exception_on="cn2")
        pacing, sleeps = self.make_pacing()
        with mock.patch.object(trae_tasks, "_client_module", lambda: client):
            result = trae_tasks.task_daily_checkin(
                accounts=accounts, pacing=pacing, trigger="test")
        self.assertFalse(result["ok"])
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertEqual(client.calls, ["cn1", "cn2", "cn3"])
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(any("签到失败" in line for line in result["logs"]))
        record = trae_tasks.load_state()["tasks"]["daily_checkin"]
        self.assertFalse(record["ok"])
        self.assertNotEqual(result["stats"]["failed"], 0)

    def test_missing_client_is_failure(self):
        with mock.patch.object(trae_tasks, "_client_module", lambda: None):
            result = trae_tasks.task_daily_checkin(
                accounts=[FakeAccount("cn1")], trigger="test")
        self.assertFalse(result["ok"])
        self.assertTrue(any("trae_client" in line for line in result["logs"]))

    def test_single_checkin_persists_state_for_badge(self):
        account = FakeAccount("cn1")
        client = FakeClient()
        with mock.patch.object(trae_tasks, "_client_module", lambda: client):
            result = trae_tasks.run_checkin(account)
        self.assertTrue(result["ok"])
        checkin = account.extra.get("checkin") or {}
        self.assertTrue(checkin.get("checked_in"))
        self.assertEqual(checkin.get("credits"), 100)
        self.assertTrue(checkin.get("at"))

    def test_manual_batch_and_scheduled_badges_survive_reload(self):
        pool = trae_accounts.AccountPool(os.path.join(self.tmp, "accounts"),
                                         log=lambda *args, **kwargs: None)
        accounts = [trae_accounts.Account({"uid": uid, "realm": "cn", "token": "fixture"},
                                         directory=pool.dir)
                    for uid in ("manual", "batch", "auto")]
        for account in accounts:
            account.save()
        pacing, _ = self.make_pacing(interval=0, jitter=0)
        client = FakeClient()
        with mock.patch.object(trae_tasks, "_client_module", return_value=client):
            trae_tasks.run_checkin(accounts[0])
            trae_tasks.run_batch_daily_checkin(accounts[1:2], pacing=pacing)
            trae_tasks.task_daily_checkin(accounts=accounts[2:], pacing=pacing, trigger="hour")
        self.assertEqual(client.calls, ["manual", "batch", "auto"])
        self.assertTrue(all(a.public()["checkedInToday"] for a in pool.load()))

    def test_failed_and_out_of_order_status_do_not_erase_confirmation(self):
        account = trae_accounts.Account({"uid": "fixture", "realm": "cn", "token": "fixture"},
                                        directory=os.path.join(self.tmp, "accounts"))
        now = local_epoch(2026, 12, 5, 10)
        with mock.patch.object(trae_accounts, "_now", return_value=now):
            trae_accounts.update_checkin_cache(account, {"checked_in": True, "credits": 200}, now - 2)
            trae_accounts.update_checkin_cache(account, {"checked_in": False, "credits": 100}, now - 3)
            trae_accounts.update_checkin_cache(account, {"credits": 0}, now - 1)
            client = FakeClient(exception_on="fixture")
            with mock.patch.object(trae_tasks, "_client_module", return_value=client):
                self.assertFalse(trae_tasks.run_checkin(account)["ok"])
            self.assertTrue(account.public()["checkedInToday"])
            trae_accounts.update_checkin_cache(account, {"checked_in": False, "credits": 200}, now)
            self.assertFalse(account.public()["checkedInToday"])
            self.assertEqual(account.public()["lastCheckinDate"], "2026-12-05")

    def test_public_validate_legacy_epoch_offsets_future_and_stale(self):
        account = trae_accounts.Account({"uid": "fixture", "realm": "cn"})
        now = local_epoch(2026, 12, 5, 0, 15)
        past = now - 300
        utc = datetime.datetime.fromtimestamp(past, datetime.timezone.utc)
        offset = datetime.timezone(datetime.timedelta(hours=-12 if utc.day == 5 else 14))
        for ts in (past, str(int(past * 1000)), utc.astimezone(offset).isoformat(),
                   time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(past))):
            with self.subTest(valid=ts):
                account.extra = {"checkin": {"checked_in": True, "at": ts}}
                self.assertTrue(account.public(now=now)["checkedInToday"])
        for bad in (now + 1, "2026-12-05 00:16:00", "2026-12-05junk", "2026-12-05 27:00:00",
                    "2026-02-30", float("nan"), float("inf"), None):
            with self.subTest(invalid=bad):
                account.extra = {"checkin": {"checked_in": True, "at": bad}}
                self.assertFalse(account.public(now=now)["checkedInToday"])
                self.assertEqual(account.public(now=now)["lastCheckinDate"], "")
        account.extra = {"checkin": {"checked_in": True, "at": "2026-12-04 23:59:59"}}
        self.assertFalse(account.public(now=now)["checkedInToday"])
        self.assertEqual(account.public(now=now)["lastCheckinDate"], "2026-12-04")
        account.extra = {"checkin": "invalid"}
        self.assertFalse(account.public(now=now)["checkedInToday"])

    def test_protocol_unknown_checked_in_is_not_false_observation(self):
        account = trae_accounts.Account({"uid": "fixture", "realm": "cn", "token": "fake"})
        with mock.patch.object(trae_client, "request_json", side_effect=[
                {"checked_in": False, "credits": 100}, {"code": 0}, {"credits": 100}]):
            result = trae_client.claim_checkin(account)
        self.assertIsNone(result["checked_in"])
        self.assertFalse(result["ok"])
        self.assertGreater(result["observed_at"], 0)

    def test_batch_daily_checkin_uses_pacing(self):
        accounts = [FakeAccount("cn1"), FakeAccount("cn2"),
                    FakeAccount("cn3")]
        client = FakeClient()
        pacing, sleeps = self.make_pacing()
        with mock.patch.object(trae_tasks, "_client_module", lambda: client):
            result = trae_tasks.run_batch_daily_checkin(
                accounts, pacing=pacing)
        self.assertTrue(result["ok"])
        self.assertEqual(result["accounts_count"], 3)
        self.assertEqual(len(result["results"]), 3)
        self.assertEqual(sleeps, [12.5, 12.5])
        self.assertEqual(result["paced_seconds"], 25.0)

    def test_batch_checkin_wires_pacing_and_keeps_return_keys(self):
        fake = {
            "ok": True,
            "results": {"daily_checkin": {
                "ok": True, "stats": {"earned_credit": 7,
                                      "paced_seconds": 12.5}}},
            "duration_ms": 3,
        }
        pacing, _ = self.make_pacing(interval=7, jitter=3)
        with mock.patch.object(trae_tasks, "run_all_tasks",
                               return_value=fake) as run_all:
            result = trae_tasks.run_batch_checkin(
                [FakeAccount("cn1")], pacing=pacing)
        captured = run_all.call_args.kwargs["pacing"]
        captured_view = trae_tasks.pacing_view(captured)
        self.assertEqual(captured_view["interval"], 7.0)
        self.assertEqual(captured_view["jitter"], 3.0)
        self.assertEqual(captured_view["source"], "caller_pacing")
        self.assertIs(captured["sleep"], pacing["sleep"])
        self.assertIs(captured["rng"], pacing["rng"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["credit_added"], 7)
        self.assertEqual(result["accounts_count"], 1)
        for key in ("ok", "logs", "credit_added", "accounts_count",
                    "tasks", "results", "duration_ms", "pacing"):
            self.assertIn(key, result)

    def test_manual_explicit_gap_stays_short_and_is_reported(self):
        fake = {"ok": True, "results": {"daily_checkin": {
            "ok": True, "stats": {"earned_credit": 0}}}, "duration_ms": 1}
        with mock.patch.object(trae_tasks, "run_all_tasks",
                               return_value=fake) as run_all:
            result = trae_tasks.run_batch_checkin(
                [FakeAccount("cn1")], gap=1.0)
        pacing = run_all.call_args.kwargs["pacing"]
        self.assertEqual(trae_tasks.pacing_view(pacing)["interval"], 1.0)
        self.assertEqual(trae_tasks.pacing_view(pacing)["jitter"], 0.0)
        self.assertEqual(result["pacing"]["source"], "legacy_gap")
        self.assertEqual(result["pacing"]["interval"], 1.0)
        self.assertEqual(result["pacing"]["jitter"], 0.0)

    def test_manual_without_gap_uses_short_default(self):
        fake = {"ok": True, "results": {"daily_checkin": {
            "ok": True, "stats": {"earned_credit": 0}}}, "duration_ms": 1}
        with mock.patch.dict(os.environ, {
            "TRAE_MANUAL_CHECKIN_INTERVAL_SECONDS": "",
            "TRAE_MANUAL_CHECKIN_JITTER_SECONDS": "",
        }, clear=False), mock.patch.object(
                trae_tasks, "run_all_tasks", return_value=fake):
            result = trae_tasks.run_batch_checkin([FakeAccount("cn1")])
        self.assertEqual(result["pacing"]["interval"], 1.5)
        self.assertEqual(result["pacing"]["jitter"], 0.0)
        self.assertEqual(result["pacing"]["source"], "manual_default")

    def test_manual_env_can_enable_issue6_spacing(self):
        fake = {"ok": True, "results": {"daily_checkin": {
            "ok": True, "stats": {"earned_credit": 0}}}, "duration_ms": 1}
        with mock.patch.dict(os.environ, {
            "TRAE_MANUAL_CHECKIN_INTERVAL_SECONDS": "45",
            "TRAE_MANUAL_CHECKIN_JITTER_SECONDS": "75",
        }, clear=False), mock.patch.object(
                trae_tasks, "run_all_tasks", return_value=fake):
            result = trae_tasks.run_batch_checkin([FakeAccount("cn1")],
                                                  gap=1.0)
        self.assertEqual(result["pacing"]["interval"], 45.0)
        self.assertEqual(result["pacing"]["jitter"], 75.0)
        self.assertEqual(result["pacing"]["source"], "manual_env")

    def test_manual_interval_argument_can_enable_issue6_spacing(self):
        fake = {"ok": True, "results": {"daily_checkin": {
            "ok": True, "stats": {"earned_credit": 0}}}, "duration_ms": 1}
        with mock.patch.object(trae_tasks, "run_all_tasks",
                               return_value=fake):
            result = trae_tasks.run_batch_checkin(
                [FakeAccount("cn1")], interval=45, jitter=75)
        self.assertEqual(result["pacing"]["interval"], 45.0)
        self.assertEqual(result["pacing"]["jitter"], 75.0)
        self.assertEqual(result["pacing"]["source"], "explicit_interval")

    def test_manual_gap_pacing_waits_one_second_in_task(self):
        pacing, _ = trae_tasks.resolve_manual_checkin_pacing(gap=1.0)
        sleeps = []
        pacing["sleep"] = sleeps.append
        client = FakeClient()
        with mock.patch.object(trae_tasks, "_client_module", lambda: client):
            result = trae_tasks.task_daily_checkin(
                accounts=[FakeAccount("cn1"), FakeAccount("cn2")],
                pacing=pacing, trigger="test")
        self.assertTrue(result["ok"])
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(result["stats"]["paced_seconds"], 1.0)
        self.assertEqual(result["stats"]["pacing"]["source"], "legacy_gap")

    def test_run_checkin_compat_keys(self):
        cn = FakeAccount("cn1")
        with mock.patch.object(trae_tasks, "_client_module",
                               lambda: FakeClient()):
            result = trae_tasks.run_checkin(cn)
        self.assertTrue(result["ok"])
        for key in ("message", "claimed", "next_available_at",
                    "next_available_note", "credits", "earned_credit"):
            self.assertIn(key, result)
        intl = FakeAccount("intl1", realm="intl")
        intl_result = trae_tasks.run_checkin(intl)
        self.assertFalse(intl_result["ok"])
        self.assertTrue(intl_result.get("skipped"))

    def test_run_task_exception_is_recorded_as_failure(self):
        def boom(**kwargs):
            raise RuntimeError("boom-for-test")

        with mock.patch.dict(trae_tasks._TASK_IMPLS,
                             {"daily_checkin": boom}):
            result = trae_tasks.run_task("daily_checkin",
                                         accounts=[FakeAccount("cn1")])
        self.assertFalse(result["ok"])
        self.assertIn("boom-for-test", result["error"])
        record = trae_tasks.load_state()["tasks"]["daily_checkin"]
        self.assertFalse(record["ok"])
        unknown = trae_tasks.run_task("does-not-exist")
        self.assertFalse(unknown["ok"])


class TaskPacingTests(Issue6TestBase):
    def test_keepalive_uses_injected_pacing(self):
        accounts = [FakeAccount("k1", expires_in=60),
                    FakeAccount("k2", expires_in=60)]
        pacing, sleeps = self.make_pacing(kind="task", interval=3, jitter=2)
        result = trae_tasks.task_token_keepalive(
            accounts=accounts, pacing=pacing, trigger="test")
        self.assertTrue(result["ok"])
        self.assertEqual(result["stats"]["refreshed"], 2)
        self.assertEqual(sleeps, [4.0])
        self.assertEqual(result["stats"]["paced_seconds"], 4.0)
        self.assertEqual(result["stats"]["pacing"]["kind"], "task")

    def test_run_all_tasks_only_paces_daily_checkin(self):
        pacing, _ = self.make_pacing()
        seen = {}

        def fake_run_task(code, **kwargs):
            seen[code] = kwargs.get("pacing")
            return {"ok": True, "task": code, "summary": "ok", "stats": {}}

        with mock.patch.object(trae_tasks, "run_task",
                               side_effect=fake_run_task):
            trae_tasks.run_all_tasks(accounts=[], pacing=pacing)
        self.assertIs(seen["daily_checkin"], pacing)
        self.assertIsNone(seen["token_keepalive"])
        self.assertIsNone(seen["usage_refresh"])

    def test_usage_refresh_uses_injected_pacing(self):
        accounts = [FakeAccount("u1"), FakeAccount("u2")]
        client = FakeClient()
        pacing, sleeps = self.make_pacing(kind="task", interval=3, jitter=2)
        with mock.patch.object(trae_tasks, "_client_module", lambda: client):
            result = trae_tasks.task_usage_refresh(
                accounts=accounts, pacing=pacing, trigger="test")
        self.assertTrue(result["ok"])
        self.assertEqual(result["stats"]["refreshed"], 2)
        self.assertEqual(sleeps, [4.0])
        self.assertEqual(result["stats"]["paced_seconds"], 4.0)
        self.assertEqual(len(result["accounts"]), 2)

    def test_no_real_time_sleep_for_paced_tasks(self):
        accounts = [FakeAccount("cn1"), FakeAccount("cn2")]
        client = FakeClient()
        pacing, _ = self.make_pacing()
        with mock.patch.object(trae_tasks, "_client_module", lambda: client), \
                mock.patch("trae_tasks.time.sleep",
                           side_effect=AssertionError("real sleep called")):
            result = trae_tasks.task_daily_checkin(
                accounts=accounts, pacing=pacing, trigger="test")
        self.assertTrue(result["ok"])


class SchedulerJitterTests(Issue6TestBase):
    def test_jittered_next_run_time_and_status(self):
        scheduler, clock, _ = self.make_scheduler(jitter=1500, ratio=0.5)
        self.assertEqual(scheduler.schedule_jitter_seconds, 1500.0)
        self.assertEqual(scheduler.next_run_slot,
                         local_epoch(2026, 11, 11, 9, 0, 0))
        self.assertEqual(scheduler.next_run_ts,
                         local_epoch(2026, 11, 11, 9, 12, 30))
        self.assertEqual(scheduler.next_run_time, "2026-11-11 09:12:30")
        status = scheduler.status()
        self.assertIn("抖动", status["mode"])
        self.assertEqual(status["schedule_jitter_seconds"], 1500.0)
        self.assertEqual(status["next_run_ts"],
                         int(local_epoch(2026, 11, 11, 9, 12, 30)))
        self.assertEqual(status["checkin_pacing"]["interval"], 10.0)
        self.assertEqual(status["hours"], [9, 21])

    def test_scheduler_background_keeps_conservative_default(self):
        clock = FakeClock(local_epoch(2026, 11, 11, 8, 30, 0))
        pool = FakePool([FakeAccount("a")],
                        directory=os.path.join(self.tmp, "accounts"))
        os.makedirs(pool.dir, exist_ok=True)
        with mock.patch.dict(os.environ, {
            "TRAE_CHECKIN_INTERVAL_SECONDS": "",
            "TRAE_CHECKIN_JITTER_SECONDS": "",
            "TRAE_MANUAL_CHECKIN_INTERVAL_SECONDS": "",
            "TRAE_MANUAL_CHECKIN_JITTER_SECONDS": "",
        }, clear=False):
            scheduler = trae_scheduler.Scheduler(
                pool, state_dir=self.tmp, clock=clock, rng=FakeRng(0.5),
                schedule_jitter_seconds=0)
        self.assertEqual(scheduler.checkin_pacing["interval"], 45.0)
        self.assertEqual(scheduler.checkin_pacing["jitter"], 75.0)
        self.assertEqual(scheduler.checkin_pacing["source"],
                         "scheduler_default")

    def test_env_jitter_zero_gives_exact_hour(self):
        clock = FakeClock(local_epoch(2026, 11, 11, 8, 30, 0))
        pool = FakePool([FakeAccount("a")],
                        directory=os.path.join(self.tmp, "accounts"))
        os.makedirs(pool.dir, exist_ok=True)
        pacing, _ = self.make_pacing()
        with mock.patch.dict(os.environ,
                             {"TRAE_SCHEDULE_JITTER_SECONDS": "0"},
                             clear=False):
            scheduler = trae_scheduler.Scheduler(
                pool, state_dir=self.tmp, clock=clock, rng=FakeRng(0.5),
                checkin_pacing=pacing)
        self.assertEqual(scheduler.schedule_jitter_seconds, 0.0)
        self.assertEqual(scheduler.next_run_time, "2026-11-11 09:00:00")

    def test_pending_jitter_window_survives_restart(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        scheduler._save_state()
        restarted, _, _ = self.make_scheduler(clock=clock, ratio=0.1)
        self.assertEqual(restarted.next_run_ts, scheduler.next_run_ts)
        self.assertEqual(restarted.next_run_time, scheduler.next_run_time)

    def test_tick_fires_once_at_target_and_reschedules(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        scheduler._execute_cycle = mock.Mock(return_value=None)
        self.assertFalse(scheduler._tick())
        clock.set(scheduler.next_run_ts)
        self.assertTrue(scheduler._tick())
        scheduler._execute_cycle.assert_called_once()
        _, kwargs = scheduler._execute_cycle.call_args
        self.assertEqual(kwargs, {})  # 位置参数形式，避免误传
        self.assertEqual(scheduler.next_run_ts,
                         local_epoch(2026, 11, 11, 21, 12, 30))
        self.assertFalse(scheduler._tick())
        self.assertEqual(scheduler._execute_cycle.call_count, 1)

    def test_stale_target_is_skipped_not_replayed(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        scheduler._execute_cycle = mock.Mock()
        target = scheduler.next_run_ts
        clock.set(target + trae_scheduler.MISSED_GRACE_SECONDS + 1)
        self.assertFalse(scheduler._tick())
        scheduler._execute_cycle.assert_not_called()
        self.assertGreater(scheduler.next_run_ts, clock.ts)

    def test_reenable_skips_missed_window(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        target = scheduler.next_run_ts
        scheduler.enabled = False
        clock.set(target + 60)
        scheduler.set_enabled(True)
        self.assertGreater(scheduler.next_run_ts, clock.ts)

    def test_old_state_without_jitter_fields_still_loads(self):
        old_state = {
            "version": 2, "kind": "scheduler_state", "enabled": False,
            "last_run_time": "2026-11-10 21:00:00",
            "next_run_time": "2026-11-11 09:00:00",
            "logs": ["old-state"],
        }
        with open(os.path.join(self.tmp, "scheduler.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(old_state, fh)
        scheduler, _, _ = self.make_scheduler(
            clock=FakeClock(local_epoch(2026, 11, 11, 8, 30, 0)), ratio=0.5)
        self.assertFalse(scheduler.enabled)
        self.assertEqual(scheduler.last_run_time, "2026-11-10 21:00:00")
        self.assertEqual(scheduler.schedule_jitter_seconds, 1500.0)
        self.assertEqual(scheduler.next_run_time, "2026-11-11 09:12:30")
        self.assertGreater(scheduler.next_run_ts, 0)

    def test_zero_jitter_does_not_refire_same_slot(self):
        scheduler, clock, _ = self.make_scheduler(
            clock=FakeClock(local_epoch(2026, 11, 11, 8, 59, 59)),
            ratio=0.0, jitter=0.0)
        scheduler._execute_cycle = mock.Mock()
        self.assertEqual(scheduler.next_run_time, "2026-11-11 09:00:00")
        clock.set(scheduler.next_run_ts)
        self.assertTrue(scheduler._tick())
        self.assertEqual(scheduler.next_run_time, "2026-11-11 21:00:00")
        self.assertFalse(scheduler._tick())
        self.assertEqual(scheduler._execute_cycle.call_count, 1)

    def test_boundary_085959_selects_0900_window(self):
        scheduler, _, _ = self.make_scheduler(
            clock=FakeClock(local_epoch(2026, 11, 11, 8, 59, 59)),
            ratio=0.0)
        self.assertEqual(scheduler.next_run_slot,
                         local_epoch(2026, 11, 11, 9, 0, 0))
        self.assertEqual(scheduler.next_run_time, "2026-11-11 09:00:00")

    def test_missed_window_is_not_replayed(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        scheduler._save_state()
        clock.set(local_epoch(2026, 11, 11, 10, 0, 0))
        restarted, _, _ = self.make_scheduler(clock=clock, ratio=0.5)
        self.assertGreater(restarted.next_run_ts, clock.ts)
        self.assertEqual(restarted.next_run_time, "2026-11-11 21:12:30")

    def test_disabled_scheduler_does_not_fire(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        scheduler.enabled = False
        scheduler._execute_cycle = mock.Mock()
        clock.set(scheduler.next_run_ts)
        self.assertFalse(scheduler._tick())
        scheduler._execute_cycle.assert_not_called()

    def test_enabled_and_last_run_persist(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        scheduler.enabled = False
        scheduler.last_run_time = "2026-11-11 09:12:30"
        scheduler.log("issue6 persistence")
        restarted, _, _ = self.make_scheduler(clock=clock, ratio=0.9)
        self.assertFalse(restarted.enabled)
        self.assertEqual(restarted.last_run_time, "2026-11-11 09:12:30")
        self.assertEqual(restarted._state_path(),
                         os.path.join(self.tmp, "scheduler.json"))
        self.assertFalse(os.path.exists(os.path.join(
            restarted.accounts_dir, "scheduler.json")))

    def test_startup_gate_uses_injected_clock(self):
        scheduler, clock, _ = self.make_scheduler(ratio=0.5)
        self.assertTrue(scheduler._allow_startup())
        self.assertFalse(scheduler._allow_startup())
        clock.advance(31 * 60)
        self.assertTrue(scheduler._allow_startup())

    def test_configure_updates_jitter_and_pacing(self):
        scheduler, _, _ = self.make_scheduler(ratio=0.5)
        status = scheduler.configure(schedule_jitter_seconds=0,
                                     checkin_interval=7,
                                     checkin_jitter=3)
        self.assertEqual(status["schedule_jitter_seconds"], 0.0)
        self.assertEqual(status["checkin_pacing"]["interval"], 7.0)
        self.assertEqual(status["checkin_pacing"]["jitter"], 3.0)
        self.assertEqual(status["next_run_time"], "2026-11-11 09:00:00")

    def test_scheduler_only_opted_in_disabled_cn_account_can_check_in(self):
        off = FakeAccount("off")
        opt_in = FakeAccount("opt-in")
        tokenless = FakeAccount("tokenless", access_token="")
        intl = FakeAccount("intl", realm="intl")
        for account in (off, opt_in, tokenless, intl):
            account.enabled = False
            account.checkin_when_disabled = account is not off
        active = FakeAccount("active")
        for targets in ([off, opt_in, tokenless, intl], [off, opt_in, tokenless, intl, active]):
            with self.subTest(mixed=active in targets):
                client = FakeClient()
                pacing, sleeps = self.make_pacing(interval=2, jitter=0)
                scheduler, clock, _ = self.make_scheduler(accounts=targets, pacing=pacing)
                # 4650d72 起维护巡检在随机签到时刻之前不跑签到、当天成功过也不再
                # 重复：把时钟拨到时刻，并清掉上一个子场景落盘的「今日已签到」，
                # 验证「停用仍签到」账号在巡检里照常签到、停用账号不恢复其它任务资格。
                scheduler.checkin_fired_day = ""
                scheduler.checkin_ok_day = ""
                clock.set(scheduler.checkin_ts)
                maintenance = []
                def fake_maintenance(**kwargs):
                    maintenance.append(list(kwargs["accounts"]))
                    return {"ok": True}
                impls = {name: fake_maintenance for name in trae_tasks.TASK_ORDER
                         if name != "daily_checkin"}
                with mock.patch.dict(trae_tasks._TASK_IMPLS, impls), mock.patch.object(
                        trae_tasks, "_client_module", return_value=client):
                    scheduler._run_cycle("fixture", trae_scheduler.CYCLE_HOUR)
                self.assertEqual(client.calls, ["opt-in", "active"] if active in targets else ["opt-in"])
                self.assertEqual(sleeps, [2.0] if active in targets else [])
                self.assertEqual(maintenance, [[active]] * len(impls) if active in targets else [])
                self.assertTrue(scheduler.last_cycle_stats["ok"])

    def test_cycle_passes_checkin_pacing_and_keeps_concurrency(self):
        scheduler, _, pool = self.make_scheduler(ratio=0.5)
        fake_result = {"ok": True, "results": {"daily_checkin": {
            "ok": True, "summary": "ok"}}, "duration_ms": 1}
        with mock.patch.object(trae_tasks, "run_all_tasks",
                               return_value=fake_result) as run_all:
            scheduler._run_cycle("test", "manual")
        self.assertIs(run_all.call_args.kwargs["pacing"],
                      scheduler.checkin_pacing)
        self.assertEqual(pool.max_inflight, 8)

    def test_account_default_inflight_is_accounts_layer_only(self):
        import inspect
        import re
        import trae_accounts
        source = inspect.getsource(trae_accounts.AccountPool.__init__)
        self.assertIn("TRAE_MAX_INFLIGHT", source)
        # issue #6 提到的默认并发定义在账号层；数值可能被账号负责人调整，
        # 本测试只锁定「位置」，不硬编码 8。
        self.assertRegex(source, r"or \d+")
        # 本任务只改调度/任务层，不直接改账号池默认并发
        self.assertNotIn("max_inflight", inspect.getsource(
            trae_scheduler.Scheduler.__init__))
        self.assertNotIn("max_inflight", inspect.getsource(
            trae_tasks.task_token_keepalive))


class RandomCheckinScheduleTests(Issue6TestBase):
    """每日签到：北京时间签到日内在窗口里随机抽一个时刻，到点只跑签到。"""
    WINDOW = (9 * 3600, 22 * 3600)       # 默认 09:00~22:00

    def make_random(self, clock=None, ratio=0.5):
        return self.make_scheduler(
            clock=clock or FakeClock(beijing_epoch(2026, 11, 11, 9)),
            ratio=ratio, checkin_window=self.WINDOW)

    def direct(self, clock, ratio=0.5, **kwargs):
        """不带 checkin_window 参数：让环境变量 / 落盘状态的优先级生效。"""
        pool = FakePool([FakeAccount("acct-a")],
                        directory=os.path.join(self.tmp, "accounts"))
        os.makedirs(pool.dir, exist_ok=True)
        pacing, _ = self.make_pacing(interval=10, jitter=5)
        return trae_scheduler.Scheduler(
            pool, state_dir=self.tmp, clock=clock, rng=FakeRng(ratio),
            schedule_jitter_seconds=1500.0, checkin_pacing=pacing, **kwargs)

    def test_moment_drawn_inside_window_by_ratio(self):
        scheduler, _, _ = self.make_random(ratio=0.5)
        # 09:00 + 0.5 × 13h = 15:30 北京时间
        self.assertEqual(scheduler.checkin_window, (32400.0, 79200.0))
        self.assertEqual(scheduler.checkin_day, "2026-11-11")
        self.assertEqual(scheduler.checkin_ts,
                         beijing_epoch(2026, 11, 11, 15, 30))
        self.assertEqual(scheduler.checkin_time, "15:30:00")
        self.assertFalse(scheduler.checkin_fired)
        self.assertFalse(scheduler.checkin_ok)
        status = scheduler.status()
        self.assertEqual(status["checkin_window_start"], "09:00")
        self.assertEqual(status["checkin_window_end"], "22:00")
        self.assertEqual(status["checkin_time"], "15:30:00")
        self.assertEqual(status["checkin_ts"],
                         beijing_epoch(2026, 11, 11, 15, 30))
        self.assertFalse(status["checkin_passed"])
        self.assertFalse(status["checkin_due"])
        self.assertIn("09:00~22:00 北京时间随机时刻", status["mode"])
        self.assertIn("抖动", status["mode"])
        self.assertIn("国际版无每日签到", status["mode_intl"])
        self.assertTrue(status["timezone"])

    def test_ratio_zero_and_one_pin_window_ends(self):
        low, _, _ = self.make_random(ratio=0.0)
        self.assertEqual(low.checkin_time, "09:00:00")
        # 首次运行会立刻落盘抽出的时刻；清掉状态，下一个调度器才会重新抽
        os.remove(os.path.join(self.tmp, "scheduler.json"))
        high, _, _ = self.make_random(ratio=1.0)
        self.assertEqual(high.checkin_time, "22:00:00")

    def test_moment_survives_restart_without_reroll(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        scheduler._save_state()
        restarted, _, _ = self.make_random(clock=clock, ratio=0.9)
        self.assertEqual(restarted.checkin_ts, scheduler.checkin_ts)
        self.assertEqual(restarted.checkin_time, "15:30:00")
        self.assertEqual(restarted.checkin_window, (32400.0, 79200.0))

    def test_new_beijing_day_draws_new_moment_and_skips_yesterday(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        yesterday = scheduler.checkin_ts
        scheduler._execute_cycle = mock.Mock()
        # 进程跨过北京时间日界才回来：昨天没签的不补，为今天抽新时刻
        clock.set(beijing_epoch(2026, 11, 12, 10))
        self.assertFalse(scheduler._tick())
        scheduler._execute_cycle.assert_not_called()
        self.assertEqual(scheduler.checkin_day, "2026-11-12")
        self.assertEqual(scheduler.checkin_ts,
                         beijing_epoch(2026, 11, 12, 15, 30))
        self.assertGreater(scheduler.checkin_ts, yesterday)

    def test_fires_once_at_moment_and_marks_the_day(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        runs = []

        def fake_run_all_tasks(accounts=None, trigger=None, codes=None,
                               pacing=None, checkin_accounts=None):
            runs.append((trigger, tuple(codes or ())))
            return {"ok": True, "results": {
                "daily_checkin": {"ok": True, "summary": "每日签到：新签 1"}}}

        self.assertIsNone(scheduler.last_run_time)
        with mock.patch.object(trae_tasks, "run_all_tasks",
                               side_effect=fake_run_all_tasks):
            clock.set(scheduler.checkin_ts)
            self.assertTrue(scheduler._tick())
            self.assertFalse(scheduler._tick())          # 当天只跑一次
        self.assertEqual(runs, [("checkin", ("daily_checkin",))])
        self.assertTrue(scheduler.checkin_fired)
        self.assertTrue(scheduler.checkin_ok)
        self.assertEqual(scheduler.last_checkin_summary, "随机签到：每日签到：新签 1")
        self.assertIsNotNone(scheduler.last_checkin_time)
        # 签到周期不改「上次巡检」：看板那格仍指维护巡检
        self.assertIsNone(scheduler.last_run_time)
        self.assertEqual(scheduler.history[-1]["kind"], "checkin")
        status = scheduler.status()
        self.assertTrue(status["checkin_fired"])
        self.assertTrue(status["checkin_ok"])
        self.assertFalse(status["checkin_due"])

    def test_missed_moment_backfills_same_day_after_restart(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        scheduler._save_state()
        clock.set(beijing_epoch(2026, 11, 11, 20))       # 15:30 时进程不在
        restarted, _, _ = self.make_random(clock=clock, ratio=0.9)
        self.assertEqual(restarted.checkin_time, "15:30:00")   # 重启不重掷
        self.assertTrue(restarted._checkin_due())
        restarted._execute_cycle = mock.Mock()
        self.assertTrue(restarted._tick())
        args, kwargs = restarted._execute_cycle.call_args
        self.assertEqual(kwargs, {})
        self.assertEqual(args[1], trae_scheduler.CYCLE_CHECKIN)
        self.assertIn("15:30:00", args[0])
        self.assertIn("补跑", args[0])

    def test_disabled_scheduler_never_fires_checkin(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        scheduler.enabled = False
        scheduler._execute_cycle = mock.Mock()
        clock.set(scheduler.checkin_ts + 3600)
        self.assertFalse(scheduler._tick())
        scheduler._execute_cycle.assert_not_called()
        # 重新启用后，错过的时刻当天仍会补跑（签到对上游整天有效）
        clock.set(scheduler.checkin_ts + 7200)
        scheduler.set_enabled(True)
        scheduler._execute_cycle = mock.Mock()
        self.assertTrue(scheduler._tick())
        self.assertEqual(scheduler._execute_cycle.call_args.args[1],
                         trae_scheduler.CYCLE_CHECKIN)

    def test_maintenance_cycle_gates_checkin_on_random_moment(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        seen = []

        def fake_run_all_tasks(accounts=None, trigger=None, codes=None,
                               pacing=None, checkin_accounts=None):
            seen.append(tuple(codes or ()))
            return {"ok": True, "results": {
                "daily_checkin": {"ok": True, "summary": "ok"}}}

        maintenance = tuple(trae_tasks.TASK_ORDER[1:])
        self.assertEqual(trae_tasks.TASK_ORDER[0], "daily_checkin")
        with mock.patch.object(trae_tasks, "run_all_tasks",
                               side_effect=fake_run_all_tasks):
            # 时刻之前：维护巡检不抢跑签到
            scheduler._run_cycle("before", trae_scheduler.CYCLE_HOUR)
            self.assertEqual(seen[-1], maintenance)
            self.assertFalse(scheduler.checkin_fired)
            # 时刻之后且本日未成功：带上签到兜底
            clock.set(beijing_epoch(2026, 11, 11, 16))
            scheduler._run_cycle("after", trae_scheduler.CYCLE_HOUR)
            self.assertEqual(seen[-1], tuple(trae_tasks.TASK_ORDER))
            self.assertTrue(scheduler.checkin_fired)
            self.assertTrue(scheduler.checkin_ok)
            # 成功过之后：不再为一句「今日已签」重复付错峰等待
            scheduler._run_cycle("again", trae_scheduler.CYCLE_HOUR)
            self.assertEqual(seen[-1], maintenance)

    def test_failed_random_checkin_is_retried_by_maintenance(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        clock.set(beijing_epoch(2026, 11, 11, 16))
        failed = {"ok": False, "results": {
            "daily_checkin": {"ok": False, "summary": "1 个失败"}}}
        with mock.patch.object(trae_tasks, "run_all_tasks",
                               return_value=failed):
            scheduler._run_cycle("随机", trae_scheduler.CYCLE_CHECKIN)
        self.assertTrue(scheduler.checkin_fired)
        self.assertFalse(scheduler.checkin_ok)
        self.assertEqual(scheduler.last_checkin_summary, "随机签到：1 个失败")
        self.assertFalse(scheduler._checkin_due())           # 随机时刻当天不重复
        self.assertTrue(scheduler._checkin_pending_today())  # 但维护巡检会重试
        self.assertIn("daily_checkin",
                      scheduler._cycle_codes(trae_scheduler.CYCLE_HOUR))

    def test_checkin_cycle_only_runs_daily_checkin_and_keeps_maintenance_slot(self):
        scheduler, _, _ = self.make_random(ratio=0.5)
        slot = scheduler.next_run_ts
        scheduler._calc_next_fire = mock.Mock()
        seen = {}

        def fake_run_all_tasks(accounts=None, trigger=None, codes=None,
                               pacing=None, checkin_accounts=None):
            seen["codes"] = codes
            seen["trigger"] = trigger
            return {"ok": True, "results": {}}

        with mock.patch.object(trae_tasks, "run_all_tasks",
                               side_effect=fake_run_all_tasks):
            scheduler._run_cycle("随机签到时刻", trae_scheduler.CYCLE_CHECKIN)
        self.assertEqual(seen["codes"], ("daily_checkin",))
        self.assertEqual(seen["trigger"], "checkin")
        # 签到周期不动维护窗口，否则刚到点的巡检会被挤成「错过」
        scheduler._calc_next_fire.assert_not_called()
        self.assertEqual(scheduler.next_run_ts, slot)
        self.assertIsNotNone(scheduler.last_checkin_time)

    def test_tick_prefers_maintenance_when_both_due(self):
        scheduler, clock, _ = self.make_random(ratio=0.0)
        scheduler._execute_cycle = mock.Mock()
        clock.set(max(scheduler.next_run_ts, scheduler.checkin_ts))
        self.assertTrue(scheduler._tick())
        kinds = [c.args[1]
                 for c in scheduler._execute_cycle.call_args_list]
        self.assertEqual(kinds, [trae_scheduler.CYCLE_HOUR,
                                 trae_scheduler.CYCLE_CHECKIN])

    def test_seconds_until_next_considers_checkin_moment(self):
        scheduler, clock, _ = self.make_random(ratio=0.5)
        scheduler._execute_cycle = mock.Mock()
        clock.set(scheduler.checkin_ts - 60)
        scheduler._tick()                                   # 结清过期的维护目标
        scheduler._execute_cycle.reset_mock()
        clock.set(scheduler.checkin_ts - 5)
        self.assertEqual(scheduler._seconds_until_next(), 5.0)
        clock.set(scheduler.checkin_ts - 60)
        self.assertEqual(scheduler._seconds_until_next(),
                         trae_scheduler.POLL_MAX_SECONDS)
        scheduler.enabled = False
        self.assertEqual(scheduler._seconds_until_next(),
                         trae_scheduler.POLL_MAX_SECONDS)

    def test_window_from_env_and_invalid_env_falls_back(self):
        clock = FakeClock(beijing_epoch(2026, 11, 11, 9))
        with mock.patch.dict(os.environ, {
                "TRAE_CHECKIN_WINDOW_START": "10:30",
                "TRAE_CHECKIN_WINDOW_END": "11:30"}, clear=False):
            scheduler = self.direct(clock)
        self.assertEqual(scheduler.checkin_window, (37800.0, 41400.0))
        self.assertEqual(scheduler.checkin_time, "11:00:00")
        with mock.patch.dict(os.environ, {
                "TRAE_CHECKIN_WINDOW_START": "22:00",
                "TRAE_CHECKIN_WINDOW_END": "09:00"}, clear=False):
            # 终点早于起点：整体回退默认窗口，而不是静默反转
            bad = self.direct(clock)
        self.assertEqual(bad.checkin_window, (32400.0, 79200.0))

    def test_configure_can_pin_a_fixed_time_without_rng(self):
        scheduler, _, _ = self.make_random(ratio=0.5)
        before = scheduler._rng.calls
        scheduler.configure(checkin_window_start="10:00",
                            checkin_window_end="10:00")
        self.assertEqual(scheduler.checkin_window, (36000.0, 36000.0))
        self.assertEqual(scheduler.checkin_time, "10:00:00")
        # 只有维护窗口抖动掷了一次骰子；固定时刻不碰随机源
        self.assertEqual(scheduler._rng.calls, before + 1)
        # 今日已执行后改窗口：窗口更新，时刻明天才生效
        scheduler.checkin_fired_day = scheduler.checkin_day
        scheduler.configure(checkin_window_start="12:00",
                            checkin_window_end="13:00")
        self.assertEqual(scheduler.checkin_window, (43200.0, 46800.0))
        self.assertEqual(scheduler.checkin_time, "10:00:00")
        status = scheduler.status()
        self.assertEqual(status["checkin_window_start"], "12:00")
        self.assertEqual(status["checkin_window_end"], "13:00")

    def test_window_persists_through_state_file(self):
        clock = FakeClock(beijing_epoch(2026, 11, 11, 9))
        scheduler = self.direct(clock)
        scheduler.configure(checkin_window_start="10:00",
                            checkin_window_end="12:00")
        scheduler._save_state()
        with open(os.path.join(self.tmp, "scheduler.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["version"], 4)
        self.assertEqual(state["checkin_window"], {"start": 36000.0, "end": 43200.0})
        self.assertEqual(state["checkin_ts"], scheduler.checkin_ts)
        # 重启：窗口与时刻都从落盘恢复（构造参数、环境变量都不给）
        restarted = self.direct(FakeClock(clock.ts + 60), ratio=0.9)
        self.assertEqual(restarted.checkin_window, (36000.0, 43200.0))
        self.assertEqual(restarted.checkin_ts, scheduler.checkin_ts)

    def test_first_run_persists_drawn_moment_without_start(self):
        # 首次运行没有旧状态、也没人调 start()：抽出的时刻也得立刻落盘，紧接着重启不重掷
        scheduler = self.direct(FakeClock(beijing_epoch(2026, 11, 11, 9)))
        with open(os.path.join(self.tmp, "scheduler.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["checkin_ts"], scheduler.checkin_ts)
        self.assertEqual(state["checkin_day"], "2026-11-11")

    def test_old_state_without_checkin_fields_loads(self):
        old_state = {
            "version": 3, "kind": "scheduler_state", "enabled": True,
            "last_run_time": "2026-11-11 09:12:30",
            "next_run_time": "2026-11-11 21:12:30",
        }
        with open(os.path.join(self.tmp, "scheduler.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(old_state, fh)
        scheduler = self.direct(FakeClock(beijing_epoch(2026, 11, 11, 9)))
        self.assertEqual(scheduler.checkin_window, (32400.0, 79200.0))
        self.assertEqual(scheduler.checkin_day, "2026-11-11")
        self.assertEqual(scheduler.checkin_time, "15:30:00")
        self.assertFalse(scheduler.checkin_fired)
        self.assertEqual(scheduler.last_checkin_summary, "")
        scheduler._tick()                                   # 落盘升级到 v4
        with open(os.path.join(self.tmp, "scheduler.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["version"], 4)
        self.assertIn("checkin_window", state)


class ConfigurePayloadTests(Issue6TestBase):
    """POST /scheduler/config 的校验层：先全量校验再 configure，非法值不改任何状态。"""

    def setUp(self):
        super(ConfigurePayloadTests, self).setUp()
        self.scheduler, _, _ = self.make_scheduler(
            clock=FakeClock(beijing_epoch(2026, 11, 11, 9)), ratio=0.5,
            checkin_window=(9 * 3600, 22 * 3600))
        self.scheduler._save_state()
        self.state_path = os.path.join(self.tmp, "scheduler.json")

    def _state(self):
        with open(self.state_path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_valid_payload_applies_and_persists(self):
        status, err = self.scheduler.configure_from_payload({
            "checkin_window_start": "10:30", "checkin_window_end": "11:30",
            "checkin_jitter": 12, "schedule_jitter_seconds": "600"})
        self.assertIsNone(err)
        self.assertEqual(self.scheduler.checkin_window, (10.5 * 3600, 11.5 * 3600))
        self.assertEqual(status["checkin_window_start"], "10:30")
        self.assertEqual(status["checkin_window_end"], "11:30")
        self.assertEqual(status["checkin_pacing"]["jitter"], 12.0)
        self.assertEqual(status["schedule_jitter_seconds"], 600.0)   # 数字字符串也收
        state = self._state()
        self.assertEqual(state["checkin_window"],
                         {"start": 10.5 * 3600, "end": 11.5 * 3600})
        self.assertEqual(state["checkin_pacing"]["jitter"], 12.0)

    def test_partial_window_keeps_other_end_and_fixed_time(self):
        status, err = self.scheduler.configure_from_payload({"checkin_window_end": "12:00"})
        self.assertIsNone(err)
        self.assertEqual(self.scheduler.checkin_window, (9 * 3600, 12 * 3600))
        self.assertEqual(status["checkin_window_start"], "09:00")
        status, err = self.scheduler.configure_from_payload({
            "checkin_window_start": "12:00", "checkin_window_end": "12:00"})
        self.assertIsNone(err)
        self.assertEqual(self.scheduler.checkin_window, (12 * 3600, 12 * 3600))
        self.assertEqual(status["checkin_time"], "12:00:00")   # 固定时刻：今日未跑则立即重抽

    def test_invalid_values_return_error_and_change_nothing(self):
        before_window = self.scheduler.checkin_window
        before_pacing = dict(self.scheduler.checkin_pacing)
        with open(self.state_path, "rb") as fh:
            before_bytes = fh.read()
        cases = [
            ("bad-format", {"checkin_window_start": "9am"}, "HH:MM"),
            ("empty-string", {"checkin_window_end": ""}, "HH:MM"),
            ("seconds-int", {"checkin_window_start": 32400}, "HH:MM"),
            ("cross-midnight", {"checkin_window_start": "10:00",
                                "checkin_window_end": "09:00"}, "不能早于"),
            ("cross-midnight-partial", {"checkin_window_start": "23:00"}, "不能早于"),
            ("unknown-key", {"jitter_secs": 8}, "unknown scheduler config key: jitter_secs"),
            ("negative", {"checkin_jitter": -1}, "checkin_jitter 应为 0~"),
            ("too-large", {"schedule_jitter_seconds": 99999}, "schedule_jitter_seconds 应为 0~3600"),
            ("bool", {"checkin_jitter": True}, "checkin_jitter 应为 0~"),
            ("list", {"checkin_interval": [1, 2]}, "checkin_interval 应为 0~"),
            ("nan", {"checkin_jitter": "nan"}, "checkin_jitter 应为 0~"),
        ]
        for label, payload, needle in cases:
            status, err = self.scheduler.configure_from_payload(payload)
            self.assertIsNone(status, label)
            self.assertIn(needle, err, label)
        status, err = self.scheduler.configure_from_payload(["x"])
        self.assertIsNone(status)
        self.assertIn("object", err)
        self.assertEqual(self.scheduler.checkin_window, before_window)
        self.assertEqual(self.scheduler.checkin_pacing, before_pacing)
        with open(self.state_path, "rb") as fh:
            self.assertEqual(fh.read(), before_bytes)

    def test_empty_payload_is_noop_without_touching_rng(self):
        calls = self.scheduler._rng.calls
        status, err = self.scheduler.configure_from_payload({})
        self.assertIsNone(err)
        self.assertEqual(status["checkin_window_start"], "09:00")
        status, err = self.scheduler.configure_from_payload({
            "checkin_window_start": None, "checkin_jitter": None})
        self.assertIsNone(err)
        # 没有任何改动：不借 configure() 重掷维护窗口抖动
        self.assertEqual(self.scheduler._rng.calls, calls)
        # 对照：真改一次（固定时刻不碰随机源）只掷维护窗口抖动那一次
        self.scheduler.configure_from_payload({
            "checkin_window_start": "10:00", "checkin_window_end": "10:00"})
        self.assertEqual(self.scheduler._rng.calls, calls + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
