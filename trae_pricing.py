"""费用估算（参考 OpenRouter 公布价，issue: 跟进 wb 的「等价 token 花费」）。

口径说明（与官方积分不是一回事）：
  · 输入按「缓存命中 / 未命中」两档单价拆分，输出单独单价；
  · 单价单位为 USD / 1M tokens；
  · 只用于「这些 token 放在 OpenRouter 上大概值多少钱」的参考估算，**不能用于结算**。

价格来源优先级（逐级回落，命中即止）：
  1. usage/pricing-overrides.json（用户手填，键为模型 key 或显示名）
  2. pricing/trae_pricing.json（`python _refresh_pricing.py` 从 OpenRouter 拉的
     快照；键是目录模型名，按目录真名 / 显示名 / 别名匹配，含长上下文阶梯价）
  3. 本文件 DEFAULT_PRICES（内部 key 的静态兜底表，只做精确匹配）
  4. 未知模型 -> 不计价（/pricing 把它列进 unpriced，面板提示补覆盖表，绝不猜数字）

模型名怎么对上价：usage 行记的是**客户端写的原名**（glm-5.3 / GLM-5.3-FlashX /
Seed-2.1-Turbo / cn:glm-5.3-flash / deepseek-v4.1-flash-solo 是同一批目录模型的
不同写法）。依次试：原名 -> 去区域前缀 -> 再去 -solo 后缀；每种写法都按
「覆盖表 -> 目录别名（真名 / 显示名 / 规范化名）-> 快照键 -> 静态表」找。

写侧 / 读侧：
  · compute_row(row) —— 记账时算好并随行落盘（cost_usd / cost_cny / priced /
    price_or_id / price_band），落盘值 = **请求发生时**的参考价；
  · row_cost(row)    —— 统计读取时用：已计价的行取落盘值；没计价的行（功能
    上线前的旧行、当时未定价的行）按**当前**价表现算，所以补了
    pricing-overrides.json 之后，历史的未定价用量也会被计入。
"""
import json
import os
import re
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SNAPSHOT = os.path.join(HERE, "pricing", "trae_pricing.json")
USD_CNY = 7.1          # 快照缺 meta.usd_cny 时的汇率兜底（与 _refresh_pricing.py 同值）
_STAT_TTL = 2.0        # 价表来源文件（快照 / 覆盖表 / 目录）重新 stat 的最小间隔（秒）

# USD / 1M tokens: (输入未命中, 输入缓存命中, 输出)
DEFAULT_PRICES = {
    "dfmodel": (0.28, 0.028, 0.42),        # DeepSeek-V4-Flash
    "dmodel": (0.55, 0.14, 2.19),          # DeepSeek-V4-Pro
    "gmodel": (0.60, 0.15, 2.20),          # GLM-5.3
    "gfmodel": (0.06, 0.015, 0.40),        # GLM-5.3-Flash
    "kmodel": (0.60, 0.15, 2.50),          # Kimi-K2.8
    "kmodel_latest": (0.60, 0.15, 2.50),   # Kimi-K3（同族，先按此档）
    "qmodel": (0.40, 0.10, 1.20),          # Qwen3.7-Plus
    "qmodel_latest": (1.20, 0.30, 6.00),   # Qwen3.7-Max
    "qmodel_38max": (1.20, 0.30, 6.00),    # Qwen3.8-Max
    "qfmodel": (0.05, 0.012, 0.20),        # Qwen3.8-Flash
    "mmodel": (0.30, 0.075, 1.20),         # MiniMax-M3
    "cmodel": (3.00, 0.75, 15.00),         # Cantus
}

# 目录里的别名键 -> 计价键（agent 页/模型卡可能用这些名字）
ALIASES = {
    "deepseek": "dfmodel", "deepseek-flash": "dfmodel",
    "deepseek-v4-flash": "dfmodel", "deepseek-v4-pro": "dmodel",
    "glm": "gmodel", "glm-5.3": "gmodel", "glm-5.3-flash": "gfmodel",
    "kimi": "kmodel", "kimi-k2.8-preview": "kmodel", "kimi-k3": "kmodel_latest",
    "qwen3.7-plus": "qmodel", "qwen3.7-max": "qmodel_latest",
    "qwen3.8-max": "qmodel_38max", "qwen3.8-flash": "qfmodel",
    "minimax-m3": "mmodel", "cantus": "cmodel",
}

_config = {"usage_dir": None, "snapshot_path": DEFAULT_SNAPSHOT, "catalog": True}
_state = {"table": None, "checked": 0.0}
_lock = threading.Lock()

_REALM_PREFIX = re.compile(r"^(?:cn|intl):", re.I)
_SOLO_SUFFIX = re.compile(r"[-_]solo$", re.I)
_COMPACT = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------------------
# 路径 / 配置
# ---------------------------------------------------------------------------

def configure(usage_dir=None, snapshot_path=None, catalog=None):
    """网关启动 / 测试接线：覆盖表所在目录（默认 <repo>/usage）、快照路径、
    是否借用 trae_catalog 的目录别名。改任一项都会让价表缓存失效。"""
    if usage_dir is not None:
        _config["usage_dir"] = usage_dir
    if snapshot_path is not None:
        _config["snapshot_path"] = snapshot_path
    if catalog is not None:
        _config["catalog"] = bool(catalog)
    with _lock:
        _state["table"] = None
        _state["checked"] = 0.0


def overrides_path(usage_dir=None):
    base = usage_dir if usage_dir is not None else _config["usage_dir"]
    if not base:
        base = os.path.join(HERE, "usage")
    return os.path.join(base, "pricing-overrides.json")


def load_overrides(usage_dir=None):
    """读用户覆盖表（usage/pricing-overrides.json）；损坏时返回 {}。

    两种写法都认：{"模型名": {"in": .., "cached": .., "out": ..}} 或三元组
    [in, cached, out]；cached 缺省按 in 算。单位 USD / 1M tokens。
    """
    try:
        with open(overrides_path(usage_dir), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    out = {}
    if not isinstance(data, dict):
        return out
    for key, val in data.items():
        try:
            if isinstance(val, dict):
                out[_norm(key)] = (float(val.get("in", 0)),
                                   float(val.get("cached", val.get("in", 0))),
                                   float(val.get("out", 0)))
            elif isinstance(val, (list, tuple)) and len(val) == 3:
                out[_norm(key)] = tuple(float(x) for x in val)
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# 名字归一
# ---------------------------------------------------------------------------

def _norm(name):
    return str(name or "").strip().lower()


def _compact(name):
    """只留小写字母数字：'GLM-5.3-FlashX' / 'glm_5_3_flashx' -> 'glm53flashx'。"""
    return _COMPACT.sub("", _norm(name))


def _variants(name):
    """同一个模型在 usage 行里可能出现的写法：原名 -> 去区域前缀 -> 再去 -solo 后缀。"""
    out = []
    cur = str(name or "").strip()
    for _ in range(3):
        if cur and cur not in out:
            out.append(cur)
        nxt = _REALM_PREFIX.sub("", cur)
        if nxt == cur:
            nxt = _SOLO_SUFFIX.sub("", cur)
        if nxt == cur:
            break
        cur = nxt
    return out


def _tok(value):
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def _pos(value, default):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if num > 0 else default


# ---------------------------------------------------------------------------
# 价表
# ---------------------------------------------------------------------------

def _snapshot_price(name, entry):
    """快照条目 -> price dict；缺 flat 或数值不合法返回 None（该条不参与计价）。"""
    flat = entry.get("flat") if isinstance(entry, dict) else None
    if not isinstance(flat, dict):
        return None
    try:
        miss = float(flat["input_cache_miss"])
        hit = float(flat["input_cache_hit"])
        out = float(flat["output"])
    except (KeyError, TypeError, ValueError):
        return None
    if min(miss, hit, out) < 0:
        return None
    bands = []
    for band in entry.get("bands") or ():
        try:
            minimum = int(band.get("min_prompt_tokens"))
        except (AttributeError, TypeError, ValueError):
            continue
        tier = _snapshot_price(name, band)
        if tier is not None and minimum > 0:
            bands.append((minimum, tier["miss"], tier["hit"], tier["out"]))
    bands.sort()
    return {"key": name, "display": str(entry.get("display") or name),
            "miss": miss, "hit": hit, "out": out, "bands": bands,
            "or_id": str(entry.get("or_id") or ""),
            "exact": bool(entry.get("exact", True)),
            "note": str(entry.get("note") or ""), "source": "openrouter"}


class _Table(object):
    """一份已解析好的价表：快照 + 覆盖表 + 目录别名。

    快照 / 覆盖表 / 目录文件任一变化（mtime 或大小）就整体重建，重建在锁内；
    读取只拿引用，统计线程逐行查价时不加锁。lookup 结果按模型名记忆。
    """

    __slots__ = ("sig", "usd_cny", "meta", "snapshot", "overrides", "by_key",
                 "by_compact", "catalog", "memo")

    def __init__(self, sig):
        self.sig = sig
        self.usd_cny = USD_CNY
        self.meta = {}
        self.snapshot = {}      # 目录模型名 -> price
        self.overrides = {}     # 小写键 -> price
        self.by_key = {}        # 小写快照键 -> 目录模型名
        self.by_compact = {}    # 压缩名（快照键 / 显示名）-> [目录模型名]
        self.catalog = {}       # 压缩名（目录真名 / 显示名 / 别名）-> [目录模型名]
        self.memo = {}

    @classmethod
    def build(cls, sig):
        table = cls(sig)
        table._load_snapshot()
        table._load_overrides()
        table._load_catalog()
        return table

    def _load_snapshot(self):
        try:
            with open(_config["snapshot_path"], encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        self.usd_cny = _pos(meta.get("usd_cny"), USD_CNY)
        self.meta = {"source": str(meta.get("source") or "openrouter"),
                     "generated_at": meta.get("generated_at") or None,
                     "usd_cny": self.usd_cny,
                     "snapshot": "pricing/trae_pricing.json"}
        models = data.get("models")
        if not isinstance(models, dict):
            return
        for name, entry in models.items():
            price = _snapshot_price(name, entry)
            if price is not None:
                self.snapshot[str(name)] = price
        for name, price in self.snapshot.items():
            self.by_key[_norm(name)] = name
            for alias in (name, price.get("display") or ""):
                compact = _compact(alias)
                if compact:
                    bucket = self.by_compact.setdefault(compact, [])
                    if name not in bucket:
                        bucket.append(name)

    def _load_overrides(self):
        for key, (miss, hit, pout) in load_overrides().items():
            self.overrides[key] = {
                "key": key, "display": key, "miss": miss, "hit": hit, "out": pout,
                "bands": [], "or_id": "", "exact": True, "note": "",
                "source": "override"}

    def _load_catalog(self):
        if _config["catalog"] is False:
            return
        try:
            import trae_catalog
            entries = (trae_catalog.all_models("cn")
                       + trae_catalog.all_models("intl"))
        except Exception:
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("upstream_key") or entry.get("name") or "").strip()
            if not name:
                continue
            names = [name, entry.get("display_name")]
            names.extend(entry.get("aliases") or ())
            for alias in names:
                compact = _compact(alias)
                if not compact:
                    continue
                bucket = self.catalog.setdefault(compact, [])
                if name not in bucket:
                    bucket.append(name)

    def lookup(self, model):
        """模型名（usage 行里的原样）-> price dict；未定价 None。按名字记忆。"""
        key = str(model or "").strip()
        if not key:
            return None
        try:
            return self.memo[key]
        except KeyError:
            pass
        if len(self.memo) >= 4096:
            self.memo.clear()
        price = self._resolve(key)
        self.memo[key] = price
        return price

    def _resolve(self, key):
        for cand in _variants(key):
            low = _norm(cand)
            if low in self.overrides:
                return self.overrides[low]
            price = self._from_snapshot(low, _compact(cand))
            if price is not None:
                return price
            price = _from_builtin(low)
            if price is not None:
                return price
        return None

    def _from_snapshot(self, low, compact):
        names = list(self.catalog.get(compact, ()))
        names.extend(self.by_compact.get(compact, ()))
        direct = self.by_key.get(low)
        if direct:
            names.append(direct)
        for name in names:
            price = self.snapshot.get(name)
            if price is not None:
                return price
        return None


def _from_builtin(name):
    key = name if name in DEFAULT_PRICES else ALIASES.get(name)
    if key in DEFAULT_PRICES:
        miss, hit, pout = DEFAULT_PRICES[key]
        return {"key": key, "display": key, "miss": miss, "hit": hit, "out": pout,
                "bands": [], "or_id": "", "exact": True, "note": "",
                "source": "builtin"}
    return None


def _stat(path):
    try:
        info = os.stat(path)
        return (info.st_mtime_ns, info.st_size)
    except OSError:
        return None


def _catalog_paths():
    try:
        import trae_catalog
        return [os.path.join(trae_catalog._HERE, name)
                for name in (trae_catalog.SNAPSHOT_FILES or {}).values()]
    except Exception:
        return []


def _current():
    """当前价表。_STAT_TTL 秒内至多 stat 一次来源文件；有变化才重建。"""
    table = _state["table"]
    if table is not None and time.time() - _state["checked"] < _STAT_TTL:
        return table
    with _lock:
        table = _state["table"]
        now = time.time()
        if table is not None and now - _state["checked"] < _STAT_TTL:
            return table
        sig = [_stat(_config["snapshot_path"]), _stat(overrides_path())]
        sig.extend(_stat(path) for path in _catalog_paths())
        sig = tuple(sig)
        if table is None or sig != table.sig:
            table = _Table.build(sig)
            _state["table"] = table
        _state["checked"] = now
        return table


def price_for(name, overrides=None):
    """返回基础档 (in, cached_in, out) 或 None（未知模型不计价）。

    显式传入的 overrides（键 -> 三元组）优先于价表；不含阶梯价。
    """
    key = _norm(name)
    if overrides and key in overrides:
        return tuple(overrides[key])
    price = _current().lookup(name)
    if price is None:
        return None
    return (price["miss"], price["hit"], price["out"])


def cost_of(name, prompt_tokens=0, cached_tokens=0, completion_tokens=0,
            overrides=None):
    """按 tokens 折算 USD（基础档，不含阶梯）；未知模型返回 None。"""
    price = price_for(name, overrides)
    if price is None:
        return None
    pin, pcached, pout = price
    prompt = _tok(prompt_tokens)
    cached = min(prompt, _tok(cached_tokens))
    return ((prompt - cached) * pin + cached * pcached
            + _tok(completion_tokens) * pout) / 1e6


# ---------------------------------------------------------------------------
# 行级计价（写侧 / 读侧）
# ---------------------------------------------------------------------------

def _estimate(row, price):
    """-> (usd, 命中的阶梯下限或 None)。cached 是 prompt 的子集，不重复计。"""
    prompt = _tok(row.get("prompt_tokens"))
    cached = min(prompt, _tok(row.get("cached_tokens")))
    out = _tok(row.get("completion_tokens"))
    miss, hit, pout, band = price["miss"], price["hit"], price["out"], None
    for minimum, b_miss, b_hit, b_out in price["bands"]:
        if prompt >= minimum:
            miss, hit, pout, band = b_miss, b_hit, b_out, minimum
    return ((prompt - cached) * miss + cached * hit + out * pout) / 1e6, band


def compute_row(row):
    """usage 行 -> 参考花费（record_usage 落盘用）。

    返回 {usd, cny, priced, or_id, band}。未定价模型 priced=False、usd=cny=0：
    面板据此显示「未定价」，而不是把 0 当成一个真实的 0 花费。
    row 只需要 model / prompt_tokens / cached_tokens / completion_tokens。
    """
    row = row if isinstance(row, dict) else {}
    price = _current().lookup(row.get("model"))
    if price is None:
        return {"usd": 0.0, "cny": 0.0, "priced": False, "or_id": "", "band": None}
    usd, band = _estimate(row, price)
    return {"usd": round(usd, 10),
            "cny": round(usd * _current().usd_cny, 8),
            "priced": True,
            "or_id": price["or_id"],
            "band": band}


def row_cost(row):
    """统计读取用的 (usd, cny, priced)。

    写侧已计价（priced=True）的行取落盘值——那是请求发生时的参考价；
    其余行按**当前**价表现算：功能上线前的旧行没有 cost 字段，上线初期
    compute_row 缺失时写下的行全是 priced=False / 0，不现算的话
    「等价花费」永远是 $0。
    """
    row = row if isinstance(row, dict) else {}
    if row.get("priced") is True:
        try:
            return (float(row.get("cost_usd") or 0.0),
                    float(row.get("cost_cny") or 0.0), True)
        except (TypeError, ValueError):
            pass
    price = _current().lookup(row.get("model"))
    if price is None:
        return (0.0, 0.0, False)
    usd, _band = _estimate(row, price)
    return (usd, usd * _current().usd_cny, True)


def _public(price):
    out = {"in": round(price["miss"], 8), "cached": round(price["hit"], 8),
           "out": round(price["out"], 8), "source": price["source"],
           "or_id": price["or_id"], "exact": price["exact"],
           "display": price.get("display") or price["key"],
           "note": price.get("note") or ""}
    if price["bands"]:
        out["bands"] = [{"min_prompt_tokens": minimum, "in": round(miss, 8),
                         "cached": round(hit, 8), "out": round(pout, 8)}
                        for minimum, miss, hit, pout in price["bands"]]
    return out


def table(models=None):
    """/pricing 的响应体（面板「API 等价花费」卡片读 table 与 unpriced）。

    models  usage 行里出现过的模型名。给了就按**这些名字**列有价的（table）
            和没价的（unpriced，保持传入顺序）——卡片据此算「已定价占比」；
            不给则把快照 / 覆盖表 / 静态表里全部有价模型按目录名列出。
    """
    current = _current()
    rows, unpriced = {}, []
    if models is None:
        for source in (current.snapshot, current.overrides):
            for name, price in source.items():
                rows.setdefault(name, _public(price))
        for key, (miss, hit, pout) in DEFAULT_PRICES.items():
            rows.setdefault(key, {"in": miss, "cached": hit, "out": pout,
                                  "source": "builtin", "or_id": "", "exact": True,
                                  "display": key, "note": ""})
    else:
        for model in models:
            name = str(model or "").strip()
            if not name:
                continue
            price = current.lookup(name)
            if price is None:
                if name not in unpriced:
                    unpriced.append(name)
            elif name not in rows:
                rows[name] = _public(price)
    meta = dict(current.meta)
    meta.setdefault("source", "none")
    meta.setdefault("snapshot", "pricing/trae_pricing.json")
    meta["usd_cny"] = current.usd_cny
    meta["overrides"] = "usage/pricing-overrides.json"
    meta["overrides_count"] = len(current.overrides)
    return {"ok": True, "table": rows, "unpriced": unpriced, "meta": meta}
