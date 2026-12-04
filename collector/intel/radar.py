"""涨幅雷达：筛选 → 排序 → 消息 → AI 复核 → 去重 → 推送。

**它不是买入建议。** 雷达选出的标的满足「波动描述上相对强势」，
而交接文档 §3.1 已验证单品方向不可测（7 天准确率 64.5% < 永远猜跌 68.7%）。
所以消息正文必须带警告条，名叫「这不是会涨的名单」。

筛选与排序（scan）：
- 门槛：p_up5 ≥ RADAR_MIN_P(12)、med_net ≥ RADAR_MIN_MED(0)、
  区间宽 ≤ RADAR_MAX_SPAN(35)、价格 ∈ [RADAR_PRICE_MIN, RADAR_PRICE_MAX]
- p_up5 上限 RADAR_P_CAP(15)：最高档校准崩了（预测 22.9% 实际 11.5%），
  不封顶会偏向「看起来要大涨」的噪声标的（§3.2 短期补丁）
- rank_score = p_up5(封顶后) − p_drop5

推送闸门（push，坑 #22 先判再算）：
1. 今天推过 → skip（不重复打扰）
2. 本地小时 < RADAR_HOUR(9) → 等到点
3. 同一名单 RADAR_COOLDOWN_H(48h) 内推过 → skip
4. 没候选 → skip（坑 #21：_log_once 同日同规则只记一次）

limit_price：现价下方 0.4σ√7，不低于区间下界——挂单价贴着区间下沿，
成交概率高但接的是下跌中的刀（forecast 的「成交是坏事」口径）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from .. import config, store
from . import brief, direction

MODE_UP = "up"
MODE_RELATIVE = "relative"
MODE_NONE = "none"


# ---------------------------------------------------------------- 纯函数
def rank_score(r: dict) -> float:
    """排序分：p_up5（封顶）− p_drop5。纯函数。"""
    p_up = min(r.get("p_up5") or 0.0, config.RADAR_P_CAP / 100.0)
    return round((p_up - (r.get("p_drop5") or 0.0)) * 100, 1)


def limit_price(r: dict, h: int = 7) -> float | None:
    """现价下方 0.4σ√h，不低于区间下界。σ 缺失返回 None。"""
    sigma = r.get("sigma_pct")
    ask = r.get("ask")
    if not sigma or not ask or sigma <= 0 or ask <= 0:
        return None
    px = ask * (1 - 0.4 * sigma * (h ** 0.5) / 100.0)
    band = r.get("band") or []
    if band and px < band[0]:
        px = band[0]
    return round(px, 2)


def message(s: dict, ai: dict | None = None) -> tuple[str, str]:
    """纯文本消息，可单测。ai 是 AI 复核结果（可选）。"""
    rows = s.get("rows") or []
    mode = s.get("mode", MODE_NONE)
    title = f"涨幅雷达：{len(rows)} 只候选（{s.get('today', '')}）"
    if mode == MODE_RELATIVE:
        title += " · 相对模式"
    lines = [f"【涨幅雷达】{len(rows)} 只候选"]
    if mode == MODE_RELATIVE:
        lines.append("（绝对达标无标的，这是同池相对排序，不是会涨的名单）")
    for i, r in enumerate(rows[:config.RADAR_TOP_N], 1):
        lp = limit_price(r) or 0
        lines.append(
            f"{i}. {r['name']} 现价 ¥{r['ask']:.2f} · "
            f"7天中位 {r['med_net'] * 100:+.1f}% · "
            f"区间 [{r['band'][0]:.2f}, {r['band'][2]:.2f}] · "
            f"挂单价 ¥{lp:.2f}")
    lines.append("")
    lines.append("⚠️ 这不是会涨的名单：单品方向已被数据证伪"
                "（7 天方向准确率 64.5%，低于永远猜跌的 68.7%）。"
                "这是波动描述，不是上涨概率。")
    lines.append("⚠️ 挂单成交是坏事：成交组 7 天净收益 −11.9%，"
                 "未成交组 −7.2%。挂单成交说明价格继续跌到了你的价位。")
    if ai and ai.get("note"):
        lines.append(f"AI 复核：{ai['note']}")
    if config.PAGE_URL:
        lines.append(config.PAGE_URL)
    return title, "\n".join(lines)


# ---------------------------------------------------------------- 扫描
def scan(d: dict, top: int | None = None, min_p: float | None = None,
         min_med: float | None = None, max_span: float | None = None,
         price_min: float | None = None, price_max: float | None = None) -> dict:
    """筛选 + 排序。d = direction.build() 的返回。纯筛选，无副作用。"""
    top = top if top is not None else config.RADAR_TOP_N
    min_p = config.RADAR_MIN_P / 100.0 if min_p is None else min_p
    min_med = config.RADAR_MIN_MED if min_med is None else min_med
    max_span = config.RADAR_MAX_SPAN if max_span is None else max_span
    price_min = config.RADAR_PRICE_MIN if price_min is None else price_min
    price_max = config.RADAR_PRICE_MAX if price_max is None else price_max

    eligible = []
    for r in d.get("rows") or []:
        if (r.get("p_up5") or 0) < min_p:
            continue
        if (r.get("med_net") or 0) < min_med:
            continue
        span = r.get("span_pct")
        if span is not None and span > max_span:
            continue
        ask = r.get("ask") or 0
        if ask < price_min or ask > price_max:
            continue
        eligible.append(r)

    mode = MODE_UP if eligible else MODE_NONE
    rows = sorted(eligible, key=lambda r: -rank_score(r))[:top] if eligible else []
    # 相对模式兜底：绝对达标没有、但池里有标的时，按「跌得最少 + 区间最窄」
    # 给 3 只（§10 P4）；池子本身是空的就老实报 none
    if not eligible and d.get("rows"):
        pool = sorted(d.get("rows") or [],
                      key=lambda r: (r.get("span_pct") or 1e9,
                                     -(r.get("med_net") or 0)))[:3]
        rows = pool
        mode = MODE_RELATIVE
    for i, r in enumerate(rows, 1):
        r["radar_rank"] = i
        r["radar_score"] = rank_score(r)
        r["limit_price"] = limit_price(r)
    return {
        "mode": mode,
        "rows": rows,
        "market": d.get("market") or {},
        "eligible": len(eligible),
        "pool": len(d.get("rows") or []),
        "scanned": d.get("coverage", {}).get("n", 0),
        "note": None,
    }


# ---------------------------------------------------------------- 推送
def _already_pushed_today(conn) -> bool:
    """今天（本地日期）已推过 → 跳过。冷却单独在 _cooldown_ok 判。"""
    row = conn.execute(
        "SELECT ts FROM alert_log WHERE kind = 'radar' AND ok = 1 "
        "ORDER BY ts DESC LIMIT 1").fetchone()
    if not row:
        return False
    ts = datetime.fromisoformat(row["ts"])
    return ts.astimezone().date() == datetime.now(timezone.utc).astimezone().date()


def _cooldown_ok(conn) -> bool:
    """RADAR_COOLDOWN_H 内推过同规模名单则冷却。"""
    row = conn.execute(
        "SELECT ts, detail FROM alert_log WHERE kind = 'radar' AND ok = 1 "
        "ORDER BY ts DESC LIMIT 1").fetchone()
    if not row:
        return True
    ts = datetime.fromisoformat(row["ts"])
    return (datetime.now(timezone.utc) - ts) >= timedelta(hours=config.RADAR_COOLDOWN_H)


_SKIP_LOG: dict[str, str] = {}   # 坑 #21：同日同规则只记一次


def _log_once(key: str, text: str) -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    if _SKIP_LOG.get(key) == today:
        return
    _SKIP_LOG[key] = today
    print(f"[radar] {text}")


def push(conn, items, now=None, force: bool = False, use_ai: bool = True,
        dry_run=None) -> dict:
    """推送闸门 + 发送。返回 {ok, sent, reason, title, body, channels[], mode,
    last_push, last_items}。

    坑 #22：先判「今天推过 / 冷却中 / 没到点」再算全池——闸门顺序反了会
    每小时白算一次 1.6 秒的全池 build。
    """
    now = now or datetime.now(timezone.utc)
    local = now.astimezone()
    d = direction.build(conn, items)

    if not force:
        if _already_pushed_today(conn):
            _log_once("today", "今天已推过，跳过")
            return {"ok": True, "sent": 0, "reason": "今天已推过", "title": "",
                    "body": "", "channels": [], "mode": None, "last_push": None,
                    "last_items": []}
        if local.hour < config.RADAR_HOUR:
            _log_once("hour", f"未到 {config.RADAR_HOUR} 点，跳过")
            return {"ok": True, "sent": 0, "reason": f"未到 {config.RADAR_HOUR} 点",
                    "title": "", "body": "", "channels": [], "mode": None,
                    "last_push": None, "last_items": []}
        if not _cooldown_ok(conn):
            _log_once("cooldown", "48 小时冷却中，跳过")
            return {"ok": True, "sent": 0, "reason": "冷却中", "title": "",
                    "body": "", "channels": [], "mode": None, "last_push": None,
                    "last_items": []}

    s = scan(d)
    if not s["rows"]:
        _log_once("empty", "没有候选，跳过")
        return {"ok": True, "sent": 0, "reason": "没有候选", "title": "",
                "body": "", "channels": [], "mode": s["mode"],
                "last_push": None, "last_items": []}

    ai = None
    if use_ai and config.RADAR_AI:
        ai = brief.review_radar(s)
    title, body = message(s, ai=ai)
    channels = config_summary_channels()
    if dry_run is None:
        dry_run = config.DRY_RUN or not channels
    sent = 0
    if not dry_run:
        from .. import channels as _ch
        for ch in channels:
            ok, detail = _ch.deliver(ch, title, body)
            store.save_alert(conn, kind="radar", rule="radar",
                             level="notice", channel=ch["key"], ok=ok, detail=detail)
            if ok:
                sent += 1
    else:
        print("--- DRY RUN（未配置渠道或显式关闭），以下内容未发送 ---")
        print(f"[{title}]")
        print(body)
    last = conn.execute(
        "SELECT ts, detail FROM alert_log WHERE kind = 'radar' ORDER BY ts DESC "
        "LIMIT 1").fetchone()
    return {"ok": True, "sent": sent, "reason": "已推送" if sent else "dry-run",
            "title": title, "body": body, "channels": channels,
            "mode": s["mode"], "last_push": last["ts"] if last else None,
            "last_items": [r["name"] for r in s["rows"]]}


def config_summary_channels() -> list[dict]:
    """已配置的推送渠道（复用 channels.configured）。"""
    from .. import channels as _ch
    return _ch.configured()
