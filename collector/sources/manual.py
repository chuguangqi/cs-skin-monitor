"""手动报价源：把你在任何平台（UU 网页、C5 网页、IGXE……）看到的价
格贴进来，系统当作一个数据源采进快照表。

为什么有它：C5 开放 API 要生效套餐（开不了）、UU 要人工审核、Steam 被
网络挡——三条自动路都断时，这是唯一今天就能让 #arb 有第二平台数据的路。
适合关注列表级别的少量标的（watch 名单那种 5~10 个），手动贴价完全可行。

文件格式（manual_quotes.json，与仓库根目录同名）：
{
  "AK-47 | Redline (Field-Tested)": {
    "sell_min": 12.34,
    "buy_max": 11.80,
    "sell_cnt": 500,
    "buy_cnt": 120,
    "ts": "2026-12-02T11:30:00+08:00",
    "note": "C5 网页 12-02 11:30"
  }
}

规则：
- ts 缺省用当前时间（UTC）；src 固定 manual；
- sell_min/buy_max 缺一个不影响另一个（单边报价也有价值）；
- 价格为 0/负数/非数字的条目跳过，不进库；
- 每次采集全量替换（文件就是最新价），不做增量。
"""
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import config

FIELDS = ("sell_min", "buy_max", "sell_cnt", "buy_cnt")


def load_quotes(path: Path | None = None) -> dict:
    """读手动报价文件。文件不存在返回空 dict（不报错——没有手动数据
    不是异常）。格式坏的那一条跳过，不拖垮整批。"""
    p = Path(path or config.MANUAL_QUOTES_PATH)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for name, q in data.items():
        if not isinstance(q, dict):
            continue
        try:
            sell_min = float(q.get("sell_min") or 0)
            buy_max = float(q.get("buy_max") or 0)
        except (TypeError, ValueError):
            continue
        if sell_min <= 0 and buy_max <= 0:
            continue
        ts = q.get("ts")
        if not ts:
            ts = datetime.now(timezone.utc).isoformat()
        out[name] = {
            "sell_min": round(sell_min, 2) if sell_min > 0 else None,
            "buy_max": round(buy_max, 2) if buy_max > 0 else None,
            "sell_cnt": q.get("sell_cnt"),
            "buy_cnt": q.get("buy_cnt"),
            "ts": ts,
        }
    return out


def collect(items, on_item, on_health, path=None):
    """把手动报价当源采进快照表。items 是库里活跃标的（按名字匹配）。"""
    quotes = load_quotes(path)
    if not quotes:
        on_health("manual", 0, 0, None, 0, "manual_quotes.json 不存在或为空")
        return 0, 0
    started = time.time()
    ok = miss = 0
    for it in items:
        try:
            name = it["market_hash_name"]
        except (KeyError, IndexError, TypeError):
            continue
        q = quotes.get(name)
        if q is None:
            miss += 1
            continue
        on_item(it, {**q, "_src": "manual"})
        ok += 1
    on_health("manual", ok, miss, None, int((time.time() - started) * 1000),
              "" if miss == 0 else f"{miss} 个标的文件里没有报价")
    return ok, miss
