"""签到 / 领取动作流水（跟进 wb 的「活动结构 + 历史」）。

为什么单独记：账号 JSON 里只有 lastCheckin（当天日期）和 campaignCodes（券码），
看不出「哪一天、哪个号、做了什么、成了没有」。这里追加一行一个事件到
usage/activity.jsonl，面板「积分获取历史」按时间倒序展示，只读不参与判定。
"""
import json
import os
import time

MAX_BYTES = 5 * 1024 * 1024
KEEP_DAYS = 30


def _path(usage_dir):
    return os.path.join(usage_dir or "", "activity.jsonl")


def record(usage_dir, kind, ok, uid="", nickname="", realm="", detail="",
           amount=0):
    """追加一条事件；任何异常都吞掉（流水不能影响主流程）。"""
    try:
        path = _path(usage_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.getsize(path) > MAX_BYTES:
                os.replace(path, path + ".1")
        except Exception:
            pass
        row = {"ts": time.time(), "kind": str(kind or ""),
               "ok": bool(ok), "uid": (uid or "")[:8],
               "nickname": nickname or "", "realm": realm or "",
               "detail": str(detail or "")[:200],
               "amount": amount or 0}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def recent(usage_dir, limit=200, days=KEEP_DAYS):
    """读最近事件（按时间倒序）；limit=None 时读取整个时间窗口。"""
    path = _path(usage_dir)
    cutoff = time.time() - days * 86400
    out = []
    seq = 0
    for source in (path + ".1", path):
        try:
            with open(source, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                        stamp = float(row.get("ts") or 0)
                    except (ValueError, AttributeError, TypeError):
                        continue
                    if stamp >= cutoff:
                        seq += 1
                        out.append((stamp, seq, row))
        except (OSError, UnicodeError):
            continue
    # 同一毫秒写入的事件（Windows 计时精度约 15ms）靠写入顺序定先后：
    # 后写的更新——否则「成功/失败」两条会因时间戳相同而顺序不定。
    out.sort(key=lambda item: item[:2], reverse=True)
    if limit is not None:
        try:
            limit = max(1, min(1000, int(limit)))
        except (TypeError, ValueError, OverflowError):
            limit = 200
    return [row for _, _, row in out[:limit]]


def summarize(rows):
    """把流水压成看板「签到 / 领取成功率」要的三个数：成功、失败、累计积分。

    积分是两位小数（上游按 credits 计），整数值就不带小数点。
    """
    ok = failed = 0
    earned = 0.0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("ok"):
            ok += 1
            try:
                earned += float(row.get("amount") or 0)
            except (TypeError, ValueError):
                pass
        else:
            failed += 1
    total = round(earned, 2)
    return {"ok": ok, "failed": failed,
            "earned_credits": int(total) if total == int(total) else total}
