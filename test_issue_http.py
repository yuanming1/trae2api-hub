# -*- coding: utf-8 -*-
"""issue: HTTP 管理层回归测试（真实 ThreadingHTTPServer，本机随机端口）

覆盖 Lead 修复的 Handler 边界：
  [1] POST 面板鉴权：未授权 POST 必须 401 且**不落盘**
  [2] /accounts/login/start：设备登录不支持时返回 501 JSON（ok=false / type）
  [3] /accounts/import：JSON 导入 dry-run 不写盘；实际导入写 1 个账号并回报 result
  [4] /accounts/import/desktop：{"path":...} / {"all":true} 接受 dict 报告；
      path= 时只导入该路径；非 dict 返回 502 而不是崩连接
  [5] /accounts/import/pat：add_from_refresh 返回 dict 时正确包成 {"imported":[dict]}
  [6] GET /v1/models：每条模型带 aliases（且含 id / upstream_key 形态）
  [6b] 签到与福利中心：/diag/vm 给出真实检测；/tasks 的积分余额、连续签到天数、
      今日签到状态来自真实解析；/accounts/credits/grants 列出福利积分包；
      签到任务写流水后 /accounts/activity 带_rows 与 summary

隔离与安全
  · 账号 / 用量全部指向临时目录（tempfile.mkdtemp），不碰仓库 accounts/usage
  · 不读真实凭证：desktop 扫描 / 导入全部 monkeypatch 成 fixture
  · 全程 mock network：open_upstream 被替换成“一调用就失败”的哨兵，
    fetch_models / add_from_refresh 用本地 fixture
  · 不修改 trae_proxy.py；测试结束 shutdown server + 还原模块全局

用法:
    python test_issue_http.py
退出码：0 = 全通过（允许 SKIP）；1 = 有 FAIL。
"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from unittest import mock
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

PASS = 0
FAIL = 0
SKIP = 0
_FAILED = []


def section(title):
    print()
    print(title)


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        _FAILED.append(label)
        print("  [FAIL] " + label + (("  " + str(extra)) if extra else ""))


def skip(label, reason=""):
    global SKIP
    SKIP += 1
    print("  [SKIP] " + label + (("  -- " + str(reason)) if reason else ""))


class Http(object):
    def __init__(self, base):
        self.base = base

    def request(self, method, path, payload=None, token=None, timeout=15,
                retry_abort=None):
        """发一个请求；连接被本机 RST（WinError 10053）时按需重试。

        Windows 上 loopback 偶发 "software caused connection abort"：若 Handler
        在读取请求体之前就返回 401 并关连接，客户端可能收不到响应。GET 与
        未授权探测都是幂等的，重试一次；有副作用的 POST 默认不重试，直接
        返回 code=0 让断言报 FAIL，而不是整个套件 traceback。
        """
        if retry_abort is None:
            retry_abort = method.upper() == "GET"
        attempts = 2 if retry_abort else 1
        last_exc = None
        for attempt in range(attempts):
            url = self.base + path
            data = None
            headers = {"Accept": "application/json"}
            if payload is not None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if token:
                headers["X-Panel-Token"] = token
            req = urllib.request.Request(url, data=data, method=method,
                                         headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = resp.read().decode("utf-8", "replace")
                    ctype = resp.headers.get("Content-Type", "")
                    code = resp.status
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
                code = exc.code
            except (ConnectionAbortedError, ConnectionResetError,
                    http.client.RemoteDisconnected) as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    time.sleep(0.1)
                    continue
                return 0, "connection aborted before response: %r" % (exc,), ""
            try:
                doc = json.loads(body) if body else None
            except Exception:                      # noqa: BLE001
                doc = body
            return code, doc, ctype
        return 0, "connection aborted before response: %r" % (last_exc,), ""


def listing(directory):
    try:
        return sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        return []


def main():
    global PASS, FAIL, SKIP

    print("=" * 66)
    print(" issue HTTP 管理层回归（真实 HTTPServer / 临时目录 / mock 网络）")
    print("=" * 66)

    try:
        import trae_proxy as P
        import trae_accounts as A
    except Exception as exc:                       # noqa: BLE001
        check("导入 trae_proxy / trae_accounts", False, exc)
        return 1

    tmp = tempfile.mkdtemp(prefix="issue-http-")
    acc_dir = os.path.join(tmp, "accounts")
    use_dir = os.path.join(tmp, "usage")
    os.makedirs(acc_dir, exist_ok=True)
    os.makedirs(use_dir, exist_ok=True)

    # ---- 模块全局钉到临时目录（绝不写仓库）----
    saved = {}
    for name, value in (
            ("ACCOUNTS_DIR", acc_dir),
            ("USAGE_DIR", use_dir),
            ("USAGE_LOG", os.path.join(use_dir, "usage.jsonl")),
            ("USAGE_SUMMARY", os.path.join(use_dir, "usage-summary.json")),
            ("REALM_STATE_FILE", os.path.join(acc_dir, "active_realm.json")),
    ):
        saved[name] = getattr(P, name, None)
        setattr(P, name, value)

    pool = A.AccountPool(acc_dir)
    pool.load()
    saved["POOL"] = P.POOL
    P.POOL = pool

    # ---- mock network：任何上游调用都应立即失败（测试内不该发生）----
    sentinel = {"calls": 0}
    saved_open = getattr(P, "open_upstream", None)

    def _no_network(*a, **kw):
        sentinel["calls"] += 1
        raise AssertionError("unexpected upstream call in http tests")

    if saved_open is not None:
        P.open_upstream = _no_network
    saved_qoder = P.qoder_enabled
    P.qoder_enabled = lambda: False
    saved_remote_catalog = P._trae_client.fetch_remote_models
    P._trae_client.fetch_remote_models = _no_network

    # ---- mock desktop 扫描 / 导入（绝不读真实凭证）----
    saved_scan = getattr(A, "scan_desktop_credentials", None)
    saved_import = getattr(A, "import_desktop_credential", None)

    SCAN_FIXTURE = [{
        "kind": "app", "path": "C:/fixture/auth.v1.dat", "file": "auth.v1.dat",
        "realm": "cn", "realmName": "国内版", "domain": "api.trae.com.cn",
        "valid": True, "readable": True, "uid": "…0001", "uidTail": "0001",
        "uidHash": "f" * 32, "nickname": "fixture", "email": "f***@example.com",
        "hasRefreshToken": True, "expiresAt": int(time.time()) + 3600,
        "expiresIn": "1h", "error": "", "key": "iCubeAuthInfo://icube.cloudide",
        "accountsInFile": 1,
    }]
    A.scan_desktop_credentials = lambda *a, **kw: list(SCAN_FIXTURE)

    desktop_calls = []

    def fake_import_desktop(path=None, realm=None, client=None):
        desktop_calls.append({"path": path, "realm": realm})
        return {"imported": 1, "updated": 0, "errors": [],
                "accounts": [{"uid": "desk-0001", "uidHash": "a" * 32,
                              "realm": realm or "cn"}]}

    A.import_desktop_credential = fake_import_desktop

    class QuietHandler(P.Handler):
        def log_message(self, *args, **kwargs):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    http = Http("http://127.0.0.1:%d" % port)
    print("  server: http://127.0.0.1:%d  accounts=%s" % (port, acc_dir))

    try:
        token = P.PANEL.create()
        check("面板会话 token 可创建", bool(token))

        # ---------------------------------------------------------------
        section("[1] 未授权 POST：401 且不落盘")
        row = {"uid": "http-uid-1", "realm": "cn",
               "token": "TEST-ACCESS-TOKEN-NOT-REAL",
               "refreshToken": "TEST-REFRESH-NOT-REAL",
               "expiredAt": int(time.time()) + 3600}
        before = listing(acc_dir)
        code, doc, ctype = http.request("POST", "/accounts/import",
                                        {"accounts": [row]},
                                        retry_abort=True)
        check("无 X-Panel-Token -> 401", code == 401, code)
        check("401 响应是 JSON", "application/json" in ctype, ctype)
        check("401 响应带 error 字段", isinstance(doc, dict) and "error" in doc, doc)
        check("未授权导入不落盘", listing(acc_dir) == before, listing(acc_dir))

        code2, _doc2, _ = http.request("POST", "/accounts/import/pat",
                                       {"refresh_token": "x", "realm": "cn"},
                                       retry_abort=True)
        check("未授权 /accounts/import/pat -> 401", code2 == 401, code2)
        check("未授权 PAT 导入不落盘", listing(acc_dir) == before, listing(acc_dir))

        # ---------------------------------------------------------------
        section("[2] /accounts/login/start：浏览器 OAuth pending JSON")
        code, doc, ctype = http.request("POST", "/accounts/login/start",
                                        {"realm": "cn"}, token=token)
        check("login/start -> 200", code == 200, code)
        check("login/start 返回 JSON", "application/json" in ctype, ctype)
        check("body 包含随机 state", isinstance(doc, dict) and len(doc.get("state") or "") >= 32, doc)
        check("body.status = pending",
              isinstance(doc, dict) and doc.get("status") == "pending", doc)
        check("body 包含官方授权地址",
              isinstance(doc, dict) and (doc.get("authorization_url") or "").startswith("https://www.trae.cn/authorization?"), doc)
        if isinstance(doc, dict) and doc.get("state"):
            pool.cancel_login(doc["state"], owner=token)

        # ---------------------------------------------------------------
        section("[3] /accounts/import：dry-run 与真实导入")
        code, doc, _ = http.request("POST", "/accounts/import",
                                    {"accounts": [row], "dryRun": True},
                                    token=token)
        check("dry-run -> 200", code == 200, code)
        check("dry-run 标记 dryRun=true",
              isinstance(doc, dict) and doc.get("dryRun") is True, doc)
        check("dry-run count=1", isinstance(doc, dict) and doc.get("count") == 1, doc)
        result = (doc or {}).get("result") or {}
        check("dry-run 预演到 1 条 add",
              result.get("total") == 1 and len(result.get("accounts") or []) == 1,
              result)
        check("dry-run 不落盘", listing(acc_dir) == before, listing(acc_dir))

        code, doc, _ = http.request("POST", "/accounts/import",
                                    {"accounts": [row]}, token=token)
        check("真实导入 -> 200", code == 200, code)
        result = (doc or {}).get("result") or {}
        check("导入报告 imported=1", result.get("imported") == 1, result)
        after = listing(acc_dir)
        check("真实导入落盘 1 个账号文件", len(after) == len(before) + 1, after)
        check("落盘文件名含 uid", any("http-uid-1" in n for n in after), after)

        # ---------------------------------------------------------------
        section("[4] /accounts/import/desktop：path / all 的 dict 报告")
        code, doc, _ = http.request("POST", "/accounts/import/desktop", {},
                                    token=token)
        check("空 body 扫描 -> 200", code == 200, code)
        check("扫描返回 detected 列表",
              isinstance(doc, dict) and isinstance(doc.get("detected"), list)
              and len(doc["detected"]) == 1, doc)

        desktop_calls[:] = []
        code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                    {"path": "C:/fixture/auth.v1.dat",
                                     "realm": "cn"}, token=token)
        check("path 导入 -> 200", code == 200, code)
        check("path 导入 body.ok=true",
              isinstance(doc, dict) and doc.get("ok") is True, doc)
        check("path 导入 result 是 dict",
              isinstance(doc, dict) and isinstance(doc.get("result"), dict), doc)
        check("path 导入把 path 透传给账号层",
              bool(desktop_calls) and desktop_calls[-1]["path"] == "C:/fixture/auth.v1.dat",
              desktop_calls)
        check("path 导入 imported 列表来自账号层 dict",
              isinstance(doc, dict) and len(doc.get("imported") or []) == 1, doc)

        code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                    {"all": True}, token=token)
        check("all 导入 -> 200", code == 200, code)
        check("all 导入 path=None（由账号层枚举全部）",
              bool(desktop_calls) and desktop_calls[-1]["path"] is None,
              desktop_calls)

        def fake_bad_desktop(path=None, realm=None, client=None):
            return object()          # 非 dict：Handler 必须 502，不能断连接

        A.import_desktop_credential = fake_bad_desktop
        code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                    {"path": "C:/fixture/bad.dat"}, token=token)
        check("非 dict 返回值 -> 502", code == 502, code)
        check("502 响应仍是 JSON",
              isinstance(doc, dict) and "error" in doc, doc)
        A.import_desktop_credential = fake_import_desktop

        # ---------------------------------------------------------------
        section("[5] /accounts/import/pat：add_from_refresh 返回 dict")
        calls = {"n": 0}

        def fake_add_from_refresh(refresh_token, realm=None, **kw):
            calls["n"] += 1
            return {"uid": "pat-uid-1", "uidHash": "b" * 32, "realm": realm,
                    "uidSynthetic": False, "created": True}

        original_add = pool.add_from_refresh
        pool.add_from_refresh = fake_add_from_refresh
        try:
            code, doc, _ = http.request(
                "POST", "/accounts/import/pat",
                {"refresh_token": "TEST-REFRESH-NOT-REAL", "realm": "cn"},
                token=token)
        finally:
            pool.add_from_refresh = original_add
        check("PAT 导入 -> 200", code == 200, code)
        check("PAT 导入调用 add_from_refresh 一次", calls["n"] == 1, calls)
        check("PAT 返回 imported 列表",
              isinstance(doc, dict) and isinstance(doc.get("imported"), list)
              and len(doc["imported"]) == 1, doc)
        first = (doc or {}).get("imported", [{}])[0] if isinstance(doc, dict) else {}
        check("PAT imported[0] 是 dict 且保留 uid",
              isinstance(first, dict) and first.get("uid") == "pat-uid-1", first)

        # ---------------------------------------------------------------
        section("[6] GET /v1/models：aliases")
        fixture_models = [("deepseek-v4.1-flash",
                           {"display_name": "DeepSeek-V4.1-Flash",
                            "is_default": True})]
        original_fetch = P.fetch_models
        P.fetch_models = lambda realm=None: list(fixture_models)
        try:
            code, doc, _ = http.request("GET", "/v1/models", token=token)
        finally:
            P.fetch_models = original_fetch
        check("GET /v1/models -> 200", code == 200, code)
        data = (doc or {}).get("data") or []
        check("返回 1 条模型", len(data) == 1, data)
        entry = data[0] if data else {}
        aliases = entry.get("aliases") or []
        check("模型带 aliases 列表", isinstance(aliases, list) and bool(aliases),
              aliases)
        check("aliases 含 upstream_key", "deepseek-v4.1-flash" in aliases, aliases)
        check("aliases 含显示名", "DeepSeek-V4.1-Flash" in aliases, aliases)
        check("entry.id = 显示名",
              entry.get("id") == "DeepSeek-V4.1-Flash", entry.get("id"))
        check("entry.upstream_key 保留",
              entry.get("upstream_key") == "deepseek-v4.1-flash",
              entry.get("upstream_key"))

        section("[6b] panel-only live catalog, explicit refresh and public isolation")
        original_pick = pool.pick
        fixture_account = {"realm": "cn", "uid": "catalog-fixture", "token": "not-real"}
        live_calls = []
        pool.pick = lambda realm=None: fixture_account if realm == "cn" else None

        def live_fixture(account, realm):
            live_calls.append((account, realm))
            return [{"name": "kimi-k3", "display_name": "Catalog-only display label",
                     "status": True, "selectable": False},
                    {"name": "private-fixture-only", "status": True, "selectable": True}]

        P._trae_client.fetch_remote_models = live_fixture
        try:
            for path in ("/models/available", "/v1/models?include_unavailable=1", "/models/discovery"):
                code, doc, _ = http.request("GET", path)
                check("panel session required for " + path, code == 401, code)
            code, doc, _ = http.request("GET", "/models/available?realm=cn", token=token)
            data = {row["upstream_key"]: row for row in doc.get("data", [])}
            check("panel reads CN live diagnostics with stable ID",
                  code == 200 and doc.get("catalog_source") == "dynamic"
                  and data.get("kimi-k3", {}).get("id") == "Kimi-K3"
                  and data.get("kimi-k3", {}).get("catalog_display_name") == "Catalog-only display label"
                  and data.get("kimi-k3", {}).get("catalog_eligible") is False, code)
            check("panel-only unknown model is non-callable",
                  data.get("private-fixture-only", {}).get("catalog_only") is True
                  and data.get("private-fixture-only", {}).get("available") is False)
            code, doc, _ = http.request("GET", "/v1/models?realm=cn")
            check("public catalog never inherits diagnostics",
                  code == 200 and "private-fixture-only" not in json.dumps(doc)
                  and "Catalog-only display label" not in json.dumps(doc)
                  and len(live_calls) == 1, code)
            code, doc, _ = http.request("GET", "/models/available?realm=intl", token=token)
            check("INTL diagnostics cannot borrow the CN account",
                  code == 200 and doc.get("catalog_source") == "snapshot:no-account"
                  and all(row["realm"] == "intl" for row in doc.get("data", [])), code)
            code, doc, _ = http.request("POST", "/models/discover", {"realm": "cn"}, token=token)
            check("panel explicit refresh bypasses cache",
                  code == 200 and live_calls == [(fixture_account, "cn")] * 2, code)
            code, doc, _ = http.request("GET", "/models/discovery", token=token)
            check("panel status shows refresh without persisting model names",
                  code == 200 and doc["realms"]["cn"].get("at", 0) > 0
                  and "private-fixture-only" not in json.dumps(doc)
                  and not os.path.exists(os.path.join(use_dir, "model_discovery_cn.json")), code)
        finally:
            P._trae_client.fetch_remote_models = _no_network
            pool.pick = original_pick
            P.trae_catalog.reload()

        # ---------------------------------------------------------------
        section("[6b] 签到与福利中心：/diag/vm、/tasks、积分包、签到流水（不联网）")
        import trae_tasks as T
        from test_issue_checkin_center import FakeClient, real_ent_usage, entitlement

        code, doc, _ = http.request("GET", "/diag/vm", token=token)
        check("GET /diag/vm -> 200", code == 200, code)
        check("/diag/vm 给出真实检测结论（available 且 is_vm 为布尔）",
              isinstance(doc, dict) and doc.get("available") is True
              and isinstance(doc.get("is_vm"), bool), doc)
        check("/diag/vm 不再是不带 is_vm 的空壳",
              isinstance(doc, dict) and doc.get("vm") is doc.get("is_vm")
              and doc.get("bridge_available") is False
              and doc.get("source") == "local", doc)
        check("/diag/vm 带证据与摘要",
              isinstance(doc, dict) and isinstance(doc.get("evidence"), list)
              and isinstance(doc.get("summary"), str) and bool(doc["summary"]), doc)

        # 给池里放一个国内版账号，挂上实测形状的权益快照（不联网）
        target = A.Account({
            "uid": "checkin-http-1", "realm": "cn",
            "token": "TEST-ACCESS-TOKEN-NOT-REAL",
            "refreshToken": "TEST-REFRESH-NOT-REAL",
            "expiredAt": int(time.time()) + 3600,
        }, directory=acc_dir)
        target.entitlement = entitlement("cn", real_ent_usage())
        pool.accounts.append(target)

        code, doc, _ = http.request(
            "GET", "/tasks?realm=cn&uid=checkin-http-1", token=token)
        summary = ((doc or {}).get("summary") or {}) if isinstance(doc, dict) else {}
        check("GET /tasks?uid= -> 200", code == 200, code)
        check("/tasks 积分余额取自上游 total_balance",
              summary.get("energy") == 1969.47, summary.get("energy"))
        check("/tasks 连续签到天数不是写死的 0",
              isinstance(summary.get("streak_days"), int)
              and summary.get("streak_days") >= 1, summary.get("streak_days"))
        check("/tasks 今日签到状态 = 已签",
              (summary.get("checkin") or {}).get("state") == "checked_in",
              summary.get("checkin"))
        check("/tasks 权益汇总带总额与已用",
              (summary.get("entitlement") or {}).get("total") == 2600
              and (summary.get("entitlement") or {}).get("consumed") == 630.53,
              summary.get("entitlement"))

        code, doc, _ = http.request("GET", "/accounts/credits/grants", token=token)
        rows = ((doc or {}).get("rows") or []) if isinstance(doc, dict) else []
        names = sorted(r.get("name") for r in rows if r.get("uid") == target.uid)
        check("GET /accounts/credits/grants -> 200", code == 200, code)
        check("积分包不再是空数组（列出该账号的福利积分包）",
              names == sorted(["TraeCode 邀请好友奖励", "每月登录赠送",
                               "新用户福利", "签到奖励"]),
              names)
        check("积分包行带 面额/已用/剩余",
              bool(rows) and all(k in r for r in rows
                                 for k in ("size", "used", "remain")), rows[:1])
        check("积分包汇总带剩余与面额",
              isinstance(doc, dict)
              and isinstance((doc.get("summary") or {}).get("remain"), (int, float)),
              doc)

        saved_refresh = P.account_fetch_credits
        refresh_calls = []

        def fake_refresh(account):
            refresh_calls.append(account.uid)
            return {"ok": True}

        P.account_fetch_credits = fake_refresh
        try:
            # epoch 0 必然超过 1 小时 TTL：首个请求允许一次逐账号强刷
            P._TOKEN_USAGE_REFRESH["at"] = 0.0
            code, doc, _ = http.request("GET", "/api/usage/token/", token=token)
            usage_data = ((doc or {}).get("data") or {}) if isinstance(doc, dict) else {}
            check("GET /api/usage/token/ -> 200", code == 200, code)
            check("New API 兼容积分响应 code=true",
                  isinstance(doc, dict) and doc.get("code") is True, doc)
            check("总积分映射到 total_available",
                  usage_data.get("total_available") == 1969.47, usage_data)
            check("已用积分映射到 total_used",
                  usage_data.get("total_used") == 630.53, usage_data)
            check("总额度映射到 total_granted",
                  usage_data.get("total_granted") == 2600, usage_data)
            check("非无限额度标记为 false",
                  usage_data.get("unlimited_quota") is False, usage_data)
            check("过期快照触发一次逐账号强刷",
                  set(refresh_calls) == {"http-uid-1", target.uid},
                  refresh_calls)
            check("强刷时间戳已收敛", P._TOKEN_USAGE_REFRESH["at"] > 0,
                  P._TOKEN_USAGE_REFRESH["at"])

            before = len(refresh_calls)
            code, doc, _ = http.request("GET", "/api/usage/token/", token=token)
            check("TTL 内只读本地快照",
                  code == 200 and len(refresh_calls) == before,
                  len(refresh_calls))

            P._TOKEN_USAGE_REFRESH["at"] = time.time() - 3599.0
            code, doc, _ = http.request("GET", "/api/usage/token/", token=token)
            check("1 小时边界内不触发强刷",
                  code == 200 and len(refresh_calls) == before,
                  len(refresh_calls))

            P._TOKEN_USAGE_REFRESH["at"] = time.time() - 3601.0
            code, doc, _ = http.request("GET", "/api/usage/token/", token=token)
            check("超过 1 小时再次触发强刷",
                  code == 200 and len(refresh_calls) == before + 2,
                  len(refresh_calls))
            check("强刷失败也收敛 TTL", P._TOKEN_USAGE_REFRESH["at"] > 0,
                  P._TOKEN_USAGE_REFRESH["at"])
        finally:
            P.account_fetch_credits = saved_refresh
            P._TOKEN_USAGE_REFRESH["at"] = time.time()
        code, doc, _ = http.request("GET", "/api/usage/token/")
        check("未开鉴权时无凭据按现有契约放行", code == 200, code)

        code, forecast, _ = http.request("GET", "/usage/remaining", token=token)
        check("耗尽预测缺少积分消耗时返回未知",
              code == 200 and forecast.get("days_left") is None, forecast)
        now = time.time()
        with open(P.USAGE_LOG, "a", encoding="utf-8") as log_file:
            for age, credit, tokens, error in ((90000, 999, 999, False),
                                                (60, 100, 500, False),
                                                (30, 999, 999, True)):
                log_file.write(json.dumps({"at": now - age, "account": target.uid,
                                           "credit": credit, "total_tokens": tokens,
                                           "error": error}) + "\n")
        code, forecast, _ = http.request("GET", "/usage/remaining", token=token)
        estimated = next((row for row in forecast.get("rows", [])
                          if row.get("days_left") is not None), {})
        check("耗尽预测按账号汇总近 24 小时的成功请求",
              code == 200 and estimated.get("remain") == 1969.47
              and estimated.get("used_24h_tokens") == 500
              and estimated.get("used_24h_credit") == 100
              and round(forecast.get("days_left") or 0, 3) == 19.695, forecast)

        # 签到任务写流水（fake client，不联网），/accounts/activity 读得到
        saved_client = T._client_module
        T._client_module = lambda: FakeClient()
        try:
            result = T.run_checkin(target)
        finally:
            T._client_module = saved_client
        check("单账号签到返回 ok", bool(result.get("ok")), result)
        code, doc, _ = http.request("GET", "/accounts/activity?limit=50", token=token)
        act = doc if isinstance(doc, dict) else {}
        check("GET /accounts/activity -> 200", code == 200, code)
        check("签到流水落盘并可读（kind=checkin, amount=100）",
              any(r.get("kind") == "checkin" and r.get("amount") == 100
                  for r in act.get("rows") or []), act.get("rows"))
        check("签到流水带 summary（成功率卡片不再恒为 0）",
              (act.get("summary") or {}).get("ok", 0) >= 1, act.get("summary"))
        P.trae_activity.record(use_dir, "checkin", False)
        code, limited, _ = http.request("GET", "/accounts/activity?limit=1", token=token)
        check("30 天汇总独立于流水展示条数",
              code == 200 and len(limited.get("rows", [])) == 1
              and limited["summary"]["ok"] == act["summary"]["ok"]
              and limited["summary"]["failed"] == act["summary"]["failed"] + 1,
              limited)
        pool.accounts.remove(target)
        target.delete()

        # ---------------------------------------------------------------
        section("[7] 真实 helper + Handler 整合（统一 dict 契约）")
        # 恢复真实 import_desktop_credential；用 fake pool 挡住真实凭证/网络。
        A.import_desktop_credential = saved_import

        class _FakeAccount(object):
            uid = "desk-uid-1"

            def public(self):
                return {"uid": "…0001", "uidHash": "a" * 32, "realm": "cn",
                        "nickname": "fixture"}

        class _FakePool(object):
            def __init__(self, payload):
                self.payload = payload
                self.calls = []

            def import_desktop(self, **kw):
                self.calls.append(kw)
                return dict(self.payload)

            def get(self, key):
                return _FakeAccount() if key else None

        saved_active = getattr(A, "_ACTIVE_POOL", None)
        ok_payload = {"imported": 1, "updated": 0, "errors": [],
                      "accounts": [{"uid": "…0001", "uidHash": "a" * 32,
                                    "realm": "cn"}]}
        fake_pool = _FakePool(ok_payload)
        A._ACTIVE_POOL = fake_pool
        try:
            direct = saved_import(path="C:/fixture/auth.v1.dat", realm="cn") \
                if saved_import else None
            check("真实 helper(path=) 返回 dict（统一契约）",
                  isinstance(direct, dict), type(direct).__name__)
            check("真实 helper(path=) dict 带 accounts 列表",
                  isinstance(direct, dict)
                  and isinstance(direct.get("accounts"), list), direct)

            direct_all = saved_import(path=None, realm="cn") \
                if saved_import else None
            check("真实 helper(all) 返回 dict（统一契约）",
                  isinstance(direct_all, dict), type(direct_all).__name__)
            check("真实 helper(all) dict 带 accounts 列表",
                  isinstance(direct_all, dict)
                  and isinstance(direct_all.get("accounts"), list), direct_all)
        except Exception as exc:                   # noqa: BLE001
            check("真实 helper 可调用", False, exc)

        # Handler 调真实 helper（不再 monkeypatch）：契约不一致时必须暴露
        code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                    {"path": "C:/fixture/auth.v1.dat",
                                     "realm": "cn"}, token=token)
        check("Handler + 真实 helper -> 200（不再 502）", code == 200, code)
        check("Handler result 是 dict",
              isinstance(doc, dict) and isinstance(doc.get("result"), dict), doc)

        # 错误路径：helper 抛 AccountError -> Handler 400（400 而非断连接）
        A._ACTIVE_POOL = _FakePool({"error": "fixture boom",
                                    "errors": ["fixture boom"],
                                    "accounts": [], "imported": 0,
                                    "updated": 0})
        try:
            code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                        {"path": "C:/fixture/bad.dat"}, token=token)
            check("真实 helper 抛错 -> Handler 400", code == 400, code)
            check("400 文案带原因",
                  "fixture boom" in json.dumps(doc, ensure_ascii=False), doc)
        finally:
            A._ACTIVE_POOL = saved_active
            A.import_desktop_credential = fake_import_desktop

        # ---------------------------------------------------------------
        section("[8] 上下文设置：POST/GET、持久化、超窗 400、清除回默认")
        import trae_catalog as C
        import trae_settings as TS

        ctx_path = "/settings/model-context"
        settings_file = os.path.join(acc_dir, "settings.json")

        def _settings_bytes():
            try:
                with open(settings_file, "rb") as fh:
                    return fh.read()
            except OSError:
                return b""

        mid = meta = None
        upper = 0
        for cand in C.models_for_realm("cn"):
            if not P.is_chat_model(cand.get("key")):
                continue
            bound = TS.context_upper_bound(cand)
            if bound:
                mid, meta, upper = cand["key"], cand, bound
                break
        check("找到带官方窗口上限的 CN chat 模型", bool(mid), None)

        if mid:
            label = TS.format_context_label(upper)
            snap = _settings_bytes()
            code, _doc, _ = http.request("GET", ctx_path)
            check("无面板 GET /settings/model-context -> 401", code == 401, code)
            code, _doc, _ = http.request("POST", ctx_path,
                                         {"model": mid, "realm": "cn",
                                          "label": label},
                                         retry_abort=True)
            check("无面板 POST /settings/model-context -> 401", code == 401, code)
            check("未授权 POST 不写 settings.json", _settings_bytes() == snap)

            code, doc, _ = http.request("GET", ctx_path, token=token)
            check("有面板 GET model-context -> 200",
                  code == 200 and isinstance(doc, dict)
                  and isinstance(doc.get("model_context"), dict), doc)

            code, doc, _ = http.request("POST", ctx_path,
                                        {"model": mid, "realm": "cn",
                                         "label": label}, token=token)
            check("POST 设置上下文 -> 200", code == 200, code)
            ctx_map = (doc or {}).get("model_context") or {}
            check("POST 返回 map 含该模型",
                  any(k.lower() == mid.lower() for k in ctx_map), ctx_map)

            code, doc, _ = http.request("GET", ctx_path, token=token)
            ctx_map = (doc or {}).get("model_context") or {}
            check("GET 读到持久化值",
                  any(k.lower() == mid.lower() for k in ctx_map), ctx_map)

            try:
                with open(settings_file, encoding="utf-8") as fh:
                    disk = json.load(fh)
            except Exception:                      # noqa: BLE001
                disk = {}
            check("settings.json 落盘 model_context",
                  isinstance(disk.get("model_context"), dict)
                  and any(k.lower() == mid.lower()
                          for k in disk["model_context"]), list(disk)[:8])

            original_diagnostics = P.fetch_model_diagnostics
            P.fetch_model_diagnostics = lambda realm, refresh=False: ([(mid, meta)], "fixture")
            try:
                code, doc, _ = http.request("GET", "/models/available", token=token)
            finally:
                P.fetch_model_diagnostics = original_diagnostics
            entry = ((doc or {}).get("data") or [{}])[0]
            check("模型条目带 context_window_override",
                  entry.get("context_window_override") == upper,
                  entry.get("context_window_override"))
            check("模型条目 context_window 生效为 override",
                  entry.get("context_window") == upper, entry.get("context_window"))

            code, doc, _ = http.request("POST", ctx_path,
                                        {"model": mid, "realm": "cn",
                                         "label": str(upper + 100000)},
                                        token=token)
            check("超窗 -> 400", code == 400, code)
            check("400 文案说明超出窗口",
                  "超出" in json.dumps(doc, ensure_ascii=False), doc)

            code, doc, _ = http.request("POST", ctx_path,
                                        {"model": mid, "realm": "cn",
                                         "label": "default"}, token=token)
            check("清除 -> 200", code == 200, code)
            check("清除后 map 不再含该模型",
                  not any(k.lower() == mid.lower()
                          for k in ((doc or {}).get("model_context") or {})),
                  (doc or {}).get("model_context"))
            code, doc, _ = http.request("GET", ctx_path, token=token)
            check("GET 确认已回默认",
                  not any(k.lower() == mid.lower()
                          for k in ((doc or {}).get("model_context") or {})))

        code, doc, _ = http.request("GET", "/settings", token=token)
        check("面板 GET /settings -> 200",
              code == 200 and isinstance(doc, dict), code)

        original_diagnostics = P.fetch_model_diagnostics
        P.fetch_model_diagnostics = lambda realm, refresh=False: (
            [("http-fixture-model", {"display_name": "HTTP-Fixture"})], "fixture")
        try:
            for ep in ("/models/available", "/admin/models"):
                code, doc, _ = http.request("GET", ep, token=token)
                check("面板 GET %s 非 404" % ep, code == 200, code)
                check("%s 返回 data 列表" % ep,
                      isinstance(doc, dict) and isinstance(doc.get("data"), list),
                      doc)
        finally:
            P.fetch_model_diagnostics = original_diagnostics

        # ---------------------------------------------------------------
        section("[9] Desktop 加密 fixture 穿过真实 helper + Handler")
        import trae_client as TC

        fixture_body = {
            "token": "TEST-DESK-TOKEN-NOT-REAL",
            "refreshToken": "TEST-DESK-REFRESH-NOT-REAL",
            "expiredAt": "2026-12-31T00:00:00.000Z",
            "refreshExpiredAt": "2027-12-31T00:00:00.000Z",
            "userId": "9999000111222",
            "host": "https://api.trae.com.cn",
            "userRegion": {"region": "CN", "_aiRegion": "CN"},
            "account": {"username": "fixture", "email": "fixture@example.com",
                        "storeCountryCode": "cn"},
        }
        desk_root = os.path.join(tmp, "Trae CN")
        storage_dir = os.path.join(desk_root, "User", "globalStorage")
        os.makedirs(storage_dir, exist_ok=True)
        storage_path = os.path.join(storage_dir, "storage.json")
        with open(storage_path, "w", encoding="utf-8") as fh:
            json.dump({"iCubeAuthInfo://icube.cloudide":
                       TC.build_icube_blob(fixture_body)}, fh)

        A.import_desktop_credential = saved_import      # 真实 helper
        A._ACTIVE_POOL = pool
        try:
            A._load_client(force=True)
        except Exception:                          # noqa: BLE001
            pass

        before_files = listing(acc_dir)
        result = saved_import(path=storage_path, realm=None) if saved_import else None
        check("真实 helper(path=fixture) -> dict",
              isinstance(result, dict), type(result).__name__)
        if isinstance(result, dict):
            check("fixture 导入 imported=1",
                  result.get("imported") == 1, result.get("imported"))
            check("fixture result.accounts 只有本次 1 条",
                  len(result.get("accounts") or []) == 1,
                  result.get("accounts"))
            check("fixture result.path 回填传入路径",
                  result.get("path") == storage_path, result.get("path"))
            check("fixture 导入不泄露明文 token",
                  "TEST-DESK-TOKEN" not in json.dumps(result, ensure_ascii=False))
        after_files = listing(acc_dir)
        check("fixture 导入落盘 1 个账号文件",
              len(after_files) == len(before_files) + 1,
              (before_files, after_files))

        code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                    {"path": storage_path}, token=token)
        check("Handler + 真实 helper(path=fixture) -> 200", code == 200, code)
        hresult = (doc or {}).get("result") or {}
        check("Handler result 的 imported+updated=1（重复导入不新增）",
              int(hresult.get("imported") or 0)
              + int(hresult.get("updated") or 0) == 1, hresult)
        check("Handler 响应不泄露明文 token",
              "TEST-DESK-TOKEN" not in json.dumps(doc, ensure_ascii=False))

        # 坏 blob / 路径不存在：统一 dict 的 9 键齐全 + imported=0 + error 同步 errors
        bad_storage = os.path.join(tmp, "bad-storage.json")
        with open(bad_storage, "w", encoding="utf-8") as fh:
            json.dump({"iCubeAuthInfo://icube.cloudide": "bm90LWEtYmxvYg=="}, fh)
        for label, bad_path in (("路径不存在", os.path.join(tmp, "missing.json")),
                                ("坏 blob", bad_storage)):
            bad_res = saved_import(path=bad_path, realm=None) if saved_import else {}
            keys = {"found", "preview", "path", "accounts", "errors", "error",
                    "imported", "updated", "skipped"}
            check("%s：返回 dict 且 9 键齐全" % label,
                  isinstance(bad_res, dict) and keys <= set(bad_res), bad_res)
            check("%s：imported/updated/skipped 恒为 0" % label,
                  int(bad_res.get("imported") or 0) == 0
                  and int(bad_res.get("updated") or 0) == 0
                  and int(bad_res.get("skipped") or 0) == 0, bad_res)
            check("%s：error 同步进 errors（Handler 400 分支可命中）" % label,
                  bool(bad_res.get("error"))
                  and bad_res["error"] in (bad_res.get("errors") or []), bad_res)
            code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                        {"path": bad_path}, token=token)
            check("%s：Handler -> 400（不是 200/502）" % label, code == 400, code)
            check("%s：400 响应带 result.errors" % label,
                  isinstance(doc, dict)
                  and isinstance((doc.get("result") or {}).get("errors"), list),
                  doc)

        old_env = os.environ.get("TRAE_DESKTOP_DIRS")
        os.environ["TRAE_DESKTOP_DIRS"] = desk_root
        try:
            all_result = saved_import(path=None, realm=None) if saved_import else None
            check("真实 helper(all, fixture env) -> dict",
                  isinstance(all_result, dict), type(all_result).__name__)
            if isinstance(all_result, dict):
                changed = (int(all_result.get("imported") or 0)
                           + int(all_result.get("updated") or 0))
                check("all 分支 accounts 只含本次涉及行",
                      len(all_result.get("accounts") or []) == changed,
                      all_result)
            code, doc, _ = http.request("POST", "/accounts/import/desktop",
                                        {"all": True}, token=token)
            check("Handler + 真实 helper(all fixture) -> 200", code == 200, code)
        finally:
            if old_env is None:
                os.environ.pop("TRAE_DESKTOP_DIRS", None)
            else:
                os.environ["TRAE_DESKTOP_DIRS"] = old_env
            A.import_desktop_credential = fake_import_desktop
            A._ACTIVE_POOL = saved_active

        section("[check-in] 停用仍签到、面板鉴权、真实落盘")
        import trae_tasks
        opt_in = A.Account({"uid": "disabled-cn-7901", "realm": "cn", "enabled": False,
                            "token": "OFFLINE-FIXTURE"}, directory=acc_dir)
        opt_out = A.Account({"uid": "other-cn-7901", "realm": "cn", "enabled": False,
                             "token": "OFFLINE-FIXTURE"}, directory=acc_dir)
        for account in (opt_in, opt_out):
            account.save()
        pool.load()
        key = opt_in.public()["uidHash"]
        toggle = "/accounts/checkin-when-disabled"
        code, _, _ = http.request("POST", toggle, {"uid": key, "value": True}, retry_abort=True)
        check("未鉴权变更签到配置 -> 401", code == 401, code)
        code, _, _ = http.request("POST", toggle, {"uid": key, "value": "false"}, token=token)
        check("拒绝非布尔签到配置", code == 400 and not pool.get(key).checkin_when_disabled, code)
        code, doc, _ = http.request("POST", toggle, {"uid": key, "value": True}, token=token)
        pool.load()
        check("uidHash 可区分相同尾号；设置重启保留，推理仍停用",
              code == 200 and doc.get("checkinWhenDisabled") is True
              and pool.get(key).checkin_when_disabled and not pool.get(key).ready()
              and not pool.get(opt_out.uid).checkin_when_disabled, doc)
        client = mock.Mock()
        client.claim_checkin.return_value = {"ok": True, "checked_in": True, "credits": 100,
                                              "earned_credit": 100}
        with mock.patch.object(trae_tasks, "_client_module", return_value=client):
            code, doc, _ = http.request("POST", "/accounts/checkin", {"uid": opt_out.uid}, token=token)
            check("停用且未开启仍签到不调用上游", code == 200 and not doc["results"]
                  and not client.claim_checkin.called, doc)
            code, doc, _ = http.request("POST", "/accounts/checkin", {"uid": key}, token=token)
            check("停用且开启仍签到显示徽标且保持旧结果契约", code == 200
                  and len(doc["results"]) == 1 and doc["results"][0]["claimed"] == ["每日签到"]
                  and any(a["uidHash"] == key and a["checkedInToday"] for a in doc["accounts"]), doc)
            code, doc, _ = http.request("POST", "/tasks/run", {"uid": key}, token=token)
            check("手动巡检对停用账号只运行每日签到", code == 200 and doc["ok"]
                  and not any("Token 保活：" in line for line in doc["logs"])
                  and client.claim_checkin.call_count == 2, doc)
        pool.load()
        check("签到徽标重启保留", pool.get(key).public()["checkedInToday"])
        code, _, _ = http.request("POST", toggle, {"uid": key, "value": False}, token=token)
        pool.load()
        check("关闭仍签到重启保留，且不清空今日徽标", code == 200
              and not pool.get(key).checkin_when_disabled and pool.get(key).public()["checkedInToday"])

        section("[10] 调度配置：POST /scheduler/config 鉴权 / 校验 / 生效 / 持久化")
        import trae_scheduler as TS
        cfg_path = "/scheduler/config"
        sched_dir = os.path.join(use_dir, "sched")
        saved_scheduler = P.SCHEDULER
        P.SCHEDULER = None
        try:
            state_path = os.path.join(sched_dir, "scheduler.json")

            def _sched_bytes():
                try:
                    with open(state_path, "rb") as fh:
                        return fh.read()
                except OSError:
                    return b""

            def _text(doc):
                return json.dumps(doc, ensure_ascii=False)

            # 调度器未初始化：503（看板 postJSON 遇非 2xx 会抛 error.message）
            code, doc, _ = http.request("POST", cfg_path,
                                        {"checkin_window_start": "10:00"}, token=token)
            check("SCHEDULER 未初始化 POST /scheduler/config -> 503", code == 503, (code, doc))

            scheduler = TS.Scheduler(pool, state_dir=sched_dir)   # 不 start()：无后台线程
            P.SCHEDULER = scheduler
            scheduler._save_state()
            snap = _sched_bytes()
            # 面板密码：无 token 401 且不落盘
            code, _doc, _ = http.request("POST", cfg_path,
                                         {"checkin_window_start": "10:00"},
                                         retry_abort=True)
            check("无面板 POST /scheduler/config -> 401", code == 401, code)
            check("未授权 POST 不写 scheduler.json", _sched_bytes() == snap)

            def _post(body):
                return http.request("POST", cfg_path, body, token=token)[:2]

            # 校验：先全量校验再落盘，非法值 400 且状态不变
            code, doc = _post({"checkin_window_start": "9am"})
            check("非法 HH:MM -> 400 且提示 HH:MM",
                  code == 400 and "HH:MM" in _text(doc), (code, doc))
            code, doc = _post({"checkin_window_start": "10:00", "checkin_window_end": "09:00"})
            check("止点早于起点 -> 400",
                  code == 400 and "不能早于" in _text(doc), (code, doc))
            code, doc = _post({"jitter_secs": 8})
            check("旧看板字段 jitter_secs -> 400 unknown key",
                  code == 400 and "unknown scheduler config key: jitter_secs" in _text(doc),
                  (code, doc))
            code, doc = _post({"checkin_jitter": -1})
            check("负数抖动 -> 400", code == 400, (code, doc))
            code, doc = _post({"schedule_jitter_seconds": 99999})
            check("超上限抖动 -> 400", code == 400, (code, doc))
            check("校验失败全程不写 scheduler.json", _sched_bytes() == snap)
            check("校验失败窗口仍是默认",
                  scheduler.checkin_window == (9 * 3600.0, 22 * 3600.0),
                  scheduler.checkin_window)

            # 合法：生效 + 响应即 status + GET 回读 + 落盘
            code, doc = _post({"checkin_window_start": "10:30", "checkin_window_end": "11:30",
                               "checkin_jitter": 12})
            check("合法配置 -> 200", code == 200, (code, doc))
            check("响应是 status：窗口 10:30~11:30",
                  isinstance(doc, dict) and doc.get("checkin_window_start") == "10:30"
                  and doc.get("checkin_window_end") == "11:30", doc)
            check("响应 checkin_pacing.jitter == 12",
                  isinstance(doc, dict) and (doc.get("checkin_pacing") or {}).get("jitter") == 12.0,
                  doc)
            code, doc, _ = http.request("GET", "/scheduler", token=token)
            check("GET /scheduler 回读新窗口与抖动",
                  code == 200 and doc.get("checkin_window_start") == "10:30"
                  and doc.get("checkin_window_end") == "11:30"
                  and (doc.get("checkin_pacing") or {}).get("jitter") == 12.0, doc)
            with open(state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            check("scheduler.json 落盘新窗口",
                  state.get("checkin_window") == {"start": 10.5 * 3600, "end": 11.5 * 3600},
                  state.get("checkin_window"))
            check("scheduler.json 落盘新抖动",
                  (state.get("checkin_pacing") or {}).get("jitter") == 12.0,
                  state.get("checkin_pacing"))

            # 只改一端：另一端沿用；起止相同 = 固定时刻；空 payload 不改
            code, doc = _post({"checkin_window_start": "10:00"})
            check("只改起点：止点沿用 11:30",
                  code == 200 and doc.get("checkin_window_start") == "10:00"
                  and doc.get("checkin_window_end") == "11:30", doc)
            code, doc = _post({"checkin_window_start": "12:00", "checkin_window_end": "12:00"})
            check("起止相同 -> 200 固定时刻 12:00:00",
                  code == 200 and doc.get("checkin_time") == "12:00:00", (code, doc))
            code, doc = _post({})
            check("空 payload -> 200 且窗口不变",
                  code == 200 and doc.get("checkin_window_start") == "12:00"
                  and doc.get("checkin_window_end") == "12:00", doc)
        finally:
            P.SCHEDULER = saved_scheduler

        check("测试全程没有触发上游网络调用", sentinel["calls"] == 0,
              sentinel["calls"])
    finally:
        try:
            httpd.shutdown()
        except Exception:                          # noqa: BLE001
            pass
        try:
            httpd.server_close()
        except Exception:                          # noqa: BLE001
            pass
        if saved_open is not None:
            P.open_upstream = saved_open
        if saved_scan is not None:
            A.scan_desktop_credentials = saved_scan
        if saved_import is not None:
            A.import_desktop_credential = saved_import
        P.qoder_enabled = saved_qoder
        P._trae_client.fetch_remote_models = saved_remote_catalog
        P.POOL = saved["POOL"]
        for name in ("ACCOUNTS_DIR", "USAGE_DIR", "USAGE_LOG", "USAGE_SUMMARY",
                     "REALM_STATE_FILE"):
            if saved.get(name) is not None:
                setattr(P, name, saved[name])
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    print("=" * 66)
    print(" 汇总: PASS=%d  FAIL=%d  SKIP=%d" % (PASS, FAIL, SKIP))
    if FAIL:
        print(" 失败项：")
        for label in _FAILED:
            print("   - " + label)
        print(" 结果: FAIL（%d 项）" % FAIL)
        return 1
    print(" 结果: 0 failed" + ("（%d 项 SKIP）" % SKIP if SKIP else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
