"""数据地基：把 price_snapshots 摊成「每个 (标的, 时点) 一行」的特征面板。

下游要做的横截面相对定价、EV 排序、条件概率，全部只吃这张表。所以这张表
必须先自证两件事，否则后面所有统计都是自欺：

1. **无前视**：asof 时点 t 的特征，只能由 ts <= t 的快照算出。
   本模块把这条做成可执行的自检（`no_lookahead_audit`）：同一 asof 下，
   用全量序列与用截断到 t 的序列算出的特征必须逐字段相等。相等才通过。
   只靠"代码看起来是按 ts 过滤的"不算证据。

2. **口径一致**：跨标的可比的量必须是**无量纲**的（百分比 / 比值 / z 值），
   且买入用卖一价（ask）、卖出用买一价（bid）并扣平台费。绝对价格不进模型，
   只作展示——否则 8000 元的刀和 20 元的喷漆会被当成两个物种。

一个容易被忽略但必须进面板的量：`friction_pct`（往返摩擦，单位百分点）。
它等于「买卖价差 + 双边手续费」，也就是**价格至少要走这么多才算不亏**。
BUFF 1.5% 费率下典型值 6~7 个百分点，而 14 天期望涨幅常常不到 2 个点。
没有这一列，任何"上涨预测"都会把亏损算成盈利。

本模块只做三件事：算特征、拼标签、出质量报告。不做排序、不做推荐、不写结论。
"""
from __future__ import annotations

import csv
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import fees, store

FEATURE_VERSION = "v1"

# 动量窗口（天）。14 天是平台 7×24h 冷却决定的持有期下限，不是可选参数。
WINDOWS = (1, 3, 7, 14)

FEATURE_KEYS = (
    "age_h",          # 卖一价距 asof 的小时数（报价新鲜度）
    "n_pts_14d",      # 14 天窗口内原始快照条数（数据密度，不是价格）
    "px",             # 卖一价（元，仅展示，不进模型）
    "bid",            # 买一价（元，仅展示）
    "bid_age_h",      # 买一价距 asof 的小时数
    "spread_pct",     # 买卖价差 / 卖一价（百分点）
    "mom_1d",
    "mom_3d",
    "mom_7d",
    "mom_14d",        # 各窗口涨跌幅（百分点）
    "vol_14d",        # 日收益标准差（百分点），按日收盘重采样
    "z_30d",          # 相对 30 日均值的标准差倍数
    "cnt_sell",
    "cnt_buy",
    "cnt_chg_7d",     # 在售量 7 天变化（百分点）
    "friction_pct",   # 往返摩擦：价差 + 双边费（百分点）
    "steam_basis_pct",  # BUFF 买入 → Steam 卖出的扣费后价差（百分点）
)

LABEL_KEYS = (
    "entry_price",
    "exit_price",
    "ret_net",
    "ret_excess",
    "excess_bps_day",   # 超额收益折算到每天（基点），用于跨持有期排序
)

PANEL_COLUMNS = ("item_id", "name", "asof_ts") + FEATURE_KEYS + LABEL_KEYS

GAP_WARN_H = 36.0          # 日频数据下，超过 36h 的空档视为缺采
WARMUP_PAD_DAYS = 3        # 长窗口特征在历史起点附近天然缺失，属暖机期


# ---------------------------------------------------------------- 基础工具
def _dt(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _pct(x) -> float | None:
    return None if x is None else round(float(x), 6)


def _stdev(xs) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return (sum((x - m) ** 2 for x in xs) / (n - 1)) ** 0.5


def series(conn, item_id: int, src: str):
    return conn.execute(
        """SELECT ts, sell_min, buy_max, sell_cnt, buy_cnt, volume
           FROM price_snapshots WHERE item_id = ? AND src = ?
           ORDER BY ts""",
        (item_id, src),
    ).fetchall()


def _prep(rows):
    return [(_dt(r["ts"]), r) for r in rows]


def _last_at_or_before(pairs, cutoff):
    """pairs 为按时间升序的 [(datetime, value)]，返回 cutoff 之前最后一个。"""
    hit = None
    for t, v in pairs:
        if t <= cutoff:
            hit = (t, v)
        else:
            break
    return hit


def daily_closes(rows, asof) -> list[tuple]:
    """asof 之前的日收盘序列 [(date, price)]，升序。

    按 UTC 日期取当日最后一条。2 小时一条的源必须重采样到日频才能和日频源比较，
    否则波动率算出来的是日内噪声。排序与横截面模块共用这一份实现，
    避免两处各写一遍、日后改一处漏一处。
    """
    end = _dt(asof)
    closes: dict = {}
    for t, r in _prep(rows):
        if t > end or r["sell_min"] is None:
            continue
        closes[t.date()] = float(r["sell_min"])
    return sorted(closes.items())


# ---------------------------------------------------------------- 特征（纯函数）
def features(rows, steam_rows, asof, platform: str = "buff") -> dict | None:
    """asof 时点的特征向量。只使用 ts <= asof 的快照，没有数据返回 None。

    纯函数：不碰数据库、不读时钟，同样的输入永远同样的输出，可直接单测。
    """
    end = _dt(asof)
    pts = [(t, r) for t, r in _prep(rows) if t <= end and r["sell_min"] is not None]
    if not pts:
        return None

    last_t, last = pts[-1]
    px = float(last["sell_min"])
    if px <= 0:
        return None

    # ---- 动量：参照点 = asof - w 天之前最后一个有效报价（不是第一条）
    asks = [(t, float(r["sell_min"])) for t, r in pts]
    out: dict = {}
    for w in WINDOWS:
        ref = _last_at_or_before(asks, end - timedelta(days=w))
        out[f"mom_{w}d"] = _pct((px / ref[1] - 1) * 100) if ref and ref[1] > 0 else None

    # ---- 日收盘重采样：2 小时一条的源不能直接用相邻点算波动，否则得到的是
    #      日内噪声，和日频源（BUFF）完全不可比。
    pairs = daily_closes(rows, end)
    days = [d for d, _ in pairs]
    closes = dict(pairs)

    def window(n):
        cut = (end - timedelta(days=n)).date()
        return [closes[d] for d in days if cut <= d]

    w14 = window(14)
    if len(w14) >= 4:
        rets = [math.log(b / a) for a, b in zip(w14, w14[1:]) if a > 0 and b > 0]
        out["vol_14d"] = _pct(_stdev(rets) * 100) if len(rets) >= 3 else None
    else:
        out["vol_14d"] = None

    w30 = window(30)
    if len(w30) >= 5:
        m = sum(w30) / len(w30)
        sd = _stdev(w30)
        out["z_30d"] = _pct((px - m) / sd) if sd > 1e-9 else None
    else:
        out["z_30d"] = None

    # ---- 买盘：取 asof 之前最近一条有买一价的快照，并记录它的年龄。
    #      "最近买盘是 3 天前" 和 "刚刚" 是两件事，不能合并成一个数。
    bids = [(t, float(r["buy_max"])) for t, r in pts if r["buy_max"] is not None]
    bid_hit = _last_at_or_before(bids, end)
    bid = bid_hit[1] if bid_hit else None
    out["bid"] = _pct(bid)
    out["bid_age_h"] = _pct((end - bid_hit[0]).total_seconds() / 3600) if bid_hit else None
    out["spread_pct"] = _pct((px - bid) / px * 100) if bid else None

    # ---- 往返摩擦：买入付 ask，立刻卖出只能成交在 bid 并扣费，这一趟的亏损比例。
    #      它 = 买卖价差 + 双边手续费，是「价格至少要走完多远才不亏」的门槛。
    #      BUFF 1.5% 费率、5% 价差下约 6.4 个点——而 14 天期望涨幅常不到 2 个点，
    #      所以这一列不进去，任何"上涨预测"都会把亏损算成盈利。
    if bid and bid > 0:
        cost = fees.cost_to_buy(platform, px)
        net = fees.net_proceeds(platform, bid)
        out["friction_pct"] = _pct((1 - net / cost) * 100) if cost > 0 else None
    else:
        out["friction_pct"] = None

    # ---- 跨平台基准：BUFF 买、Steam 卖，扣完 Steam 15% 后还剩几个点。
    #      这是"挂刀"的唯一正确算法，也是判断 BUFF 报价是否偏离的锚。
    sp = [(t, float(r["sell_min"])) for t, r in _prep(steam_rows)
          if t <= end and r["sell_min"] is not None]
    sp_hit = _last_at_or_before(sp, end)
    if sp_hit and sp_hit[1] > 0:
        cost = fees.cost_to_buy(platform, px)
        rev = fees.net_proceeds("steam", sp_hit[1])
        out["steam_basis_pct"] = _pct((rev / cost - 1) * 100) if cost > 0 else None
    else:
        out["steam_basis_pct"] = None

    # ---- 盘口厚度与新鲜度
    out["px"] = _pct(px)
    out["age_h"] = _pct((end - last_t).total_seconds() / 3600)
    out["n_pts_14d"] = sum(1 for t, _ in pts if t >= end - timedelta(days=14))
    out["cnt_sell"] = last["sell_cnt"]
    out["cnt_buy"] = last["buy_cnt"]
    ref7 = _last_at_or_before([(t, r["sell_cnt"]) for t, r in pts], end - timedelta(days=7))
    if ref7 and ref7[1] and last["sell_cnt"] is not None and ref7[1] > 0:
        out["cnt_chg_7d"] = _pct((last["sell_cnt"] / ref7[1] - 1) * 100)
    else:
        out["cnt_chg_7d"] = None

    return {k: out.get(k) for k in FEATURE_KEYS}


# ---------------------------------------------------------------- 面板
def panel(conn, src: str = "buff", platform: str = "buff", items=None) -> list[dict]:
    """每个 (标的, 该源每个有效时点) 一行。特征在行内自洽，行间互不依赖。"""
    items = items if items is not None else store.active_items(conn)
    out: list[dict] = []
    for it in items:
        rows = series(conn, it["id"], src)
        if not rows:
            continue
        srows = series(conn, it["id"], "steam") if src != "steam" else []
        for r in rows:
            if r["sell_min"] is None:
                continue
            f = features(rows, srows, r["ts"], platform)
            if not f:
                continue
            rec = {
                "item_id": it["id"],
                "name": it["cn_name"] or it["market_hash_name"],
                "asof_ts": r["ts"],
            }
            rec.update(f)
            rec.update({k: None for k in LABEL_KEYS})
            out.append(rec)
    return out


def attach_labels(rows: list[dict], label_rows, horizon: int) -> int:
    """把 labels 表的已完成窗口贴到面板上。返回贴上的行数。

    只有 (item_id, asof_ts) 完全一致的锚点才贴。锚点本身来自 labels 的
    分桶逻辑，面板的行是全部时点，所以大部分行没有标签——这是对的，
    不是缺陷：标签必须等窗口走完才存在（右删失）。
    """
    idx = {(r["item_id"], r["asof_ts"]): r for r in label_rows}
    hit = 0
    for rec in rows:
        lab = idx.get((rec["item_id"], rec["asof_ts"]))
        if not lab:
            continue
        rec["entry_price"] = lab["entry_price"]
        rec["exit_price"] = lab["exit_price"]
        rec["ret_net"] = lab["ret_net"]
        rec["ret_excess"] = lab["ret_excess"]
        rec["excess_bps_day"] = round(lab["ret_excess"] * 10000 / horizon, 4)
        hit += 1
    return hit


# ---------------------------------------------------------------- 质量闸门
def src_profile(conn, src: str, items=None) -> dict:
    items = items if items is not None else store.active_items(conn)
    per_item, gaps = [], []
    total = dup = 0
    nonpositive = crossed = 0
    for it in items:
        rows = series(conn, it["id"], src)
        if not rows:
            continue
        total += len(rows)
        ts = [_dt(r["ts"]) for r in rows]
        for a, b in zip(ts, ts[1:]):
            h = (b - a).total_seconds() / 3600
            if h > GAP_WARN_H:
                gaps.append({"item_id": it["id"], "after": a.isoformat(),
                             "gap_h": round(h, 1)})
        for r in rows:
            if r["sell_min"] is not None and r["sell_min"] <= 0:
                nonpositive += 1
            if (r["sell_min"] and r["buy_max"] and r["buy_max"] >= r["sell_min"]):
                crossed += 1
        span_days = (ts[-1].date() - ts[0].date()).days + 1
        per_item.append({
            "item_id": it["id"],
            "rows": len(rows),
            "first": rows[0]["ts"],
            "last": rows[-1]["ts"],
            "days": span_days,
            "max_gap_h": round(max([(b - a).total_seconds() / 3600
                                    for a, b in zip(ts, ts[1:])], default=0.0), 1),
        })
    dup = conn.execute(
        """SELECT COUNT(*) c FROM (SELECT item_id, ts, src FROM price_snapshots
           WHERE src = ? GROUP BY item_id, ts HAVING COUNT(*) > 1)""", (src,)
    ).fetchone()["c"]
    return {
        "src": src,
        "rows": total,
        "items": len(per_item),
        "duplicates": dup,
        "nonpositive_prices": nonpositive,
        "crossed_book": crossed,
        "gaps": gaps[:50],
        "gap_count": len(gaps),
        "per_item": per_item,
    }


def label_profile(conn, horizon: int, items=None) -> dict:
    rows = conn.execute(
        "SELECT item_id, asof_ts, ret_net, ret_excess FROM labels WHERE horizon_days = ?",
        (horizon,),
    ).fetchall()
    if not rows:
        return {"horizon": horizon, "rows": 0, "items": 0, "anchors": 0,
                "min_anchor_gap_days": None, "overlapping": 0}

    by_item: dict[int, list] = {}
    for r in rows:
        by_item.setdefault(r["item_id"], []).append(_dt(r["asof_ts"]))

    min_gap, overlapping = None, 0
    for iid, ts in by_item.items():
        ts.sort()
        for a, b in zip(ts, ts[1:]):
            gap = (b - a).total_seconds() / 86400
            if gap < horizon:
                overlapping += 1
            if min_gap is None or gap < min_gap:
                min_gap = gap

    return {
        "horizon": horizon,
        "rows": len(rows),
        "items": len(by_item),
        "anchors": len({r["asof_ts"] for r in rows}),
        "min_anchor_gap_days": round(min_gap, 2) if min_gap is not None else None,
        "overlapping": overlapping,
    }


def missingness(rows: list[dict], warmup_days: int = max(WINDOWS) + WARMUP_PAD_DAYS) -> dict:
    """特征缺失率。只统计暖机期之后的行——历史起点附近长窗口天然没有数据，
    那是物理限制，不是缺陷，混进缺失率会掩盖真正的问题。"""
    if not rows:
        return {}
    first = {}
    for r in rows:
        t = _dt(r["asof_ts"])
        if r["item_id"] not in first or t < first[r["item_id"]]:
            first[r["item_id"]] = t
    mature = [r for r in rows
              if _dt(r["asof_ts"]) >= first[r["item_id"]] + timedelta(days=warmup_days)]
    scope = mature or rows
    out = {}
    for k in FEATURE_KEYS:
        miss = sum(1 for r in scope if r.get(k) is None)
        out[k] = {"missing": miss, "rate": round(miss / len(scope), 4)}
    return {"rows": len(scope), "warmup_days": warmup_days, "features": out}


def no_lookahead_audit(conn, src: str, platform: str, items=None,
                       sample_every: int = 10) -> dict:
    """无前视自检：全量序列 vs 截断到 asof 的序列，特征必须逐字段相等。

    这是本模块唯一能证明"没偷看未来"的手段。逐字段比对而不是抽一两个字段，
    因为最典型的泄漏恰好发生在不显眼的字段上（比如波动率用了全样本）。
    """
    items = items if items is not None else store.active_items(conn)
    checked, mismatches = 0, []
    for it in items:
        rows = series(conn, it["id"], src)
        srows = series(conn, it["id"], "steam") if src != "steam" else []
        if not rows:
            continue
        for i, r in enumerate(rows):
            if i % sample_every and i != len(rows) - 1:
                continue
            asof = r["ts"]
            end = _dt(asof)
            full = features(rows, srows, asof, platform)
            trunc = features([x for x in rows if _dt(x["ts"]) <= end],
                             [x for x in srows if _dt(x["ts"]) <= end],
                             asof, platform)
            checked += 1
            if full != trunc:
                diff = [k for k in FEATURE_KEYS if (full or {}).get(k) != (trunc or {}).get(k)]
                mismatches.append({"item_id": it["id"], "asof_ts": asof, "fields": diff})
    return {"checked": checked, "mismatches": mismatches[:20],
            "mismatch_count": len(mismatches)}


def label_consistency(rows: list[dict], tol: float = 0.01) -> dict:
    """标签的进场价必须等于同一时点面板里的卖一价。

    这条防的是一种不报错、但结论全错的错位：标签按 A 源的价格算，
    特征按 B 源的价格算。两边时间戳碰巧对得上，join 成功，
    然后模型学到的是「用 B 的解释力预测 A 的收益」——看起来严谨，实则无关。
    """
    checked, bad = 0, []
    for r in rows:
        if r.get("entry_price") is None or not r.get("px"):
            continue
        checked += 1
        if abs(r["entry_price"] / r["px"] - 1) > tol:
            bad.append({"item_id": r["item_id"], "asof_ts": r["asof_ts"],
                        "label_entry": r["entry_price"], "panel_px": r["px"]})
    return {"checked": checked, "bad": bad[:20], "bad_count": len(bad)}


def quality(conn, rows: list[dict], src: str, horizon: int, platform: str,
            audit: dict | None = None) -> dict:
    """把上面几项收成一张可机读的检查清单。fatal 项失败必须中止。"""
    prof = src_profile(conn, src)
    lab = label_profile(conn, horizon)
    miss = missingness(rows)
    checks: list[dict] = []

    def add(name, ok, detail, severity="warn"):
        checks.append({"name": name, "ok": bool(ok), "severity": severity,
                       "detail": detail})

    add("快照非空", prof["rows"] > 0, f"{src} {prof['rows']} 条", "fatal")
    add("无重复主键", prof["duplicates"] == 0, f"重复组 {prof['duplicates']}", "fatal")
    add("价格为正", prof["nonpositive_prices"] == 0,
        f"非正价 {prof['nonpositive_prices']} 条", "fatal")
    add("盘口未交叉", prof["crossed_book"] == 0,
        f"bid>=ask {prof['crossed_book']} 条", "warn")
    add("无长空档", prof["gap_count"] == 0,
        f"超过 {GAP_WARN_H}h 的空档 {prof['gap_count']} 处", "warn")
    add("标签非空", lab["rows"] > 0, f"{lab['rows']} 条标签 / {lab['items']} 标的", "warn")
    add("锚点不重叠", lab["overlapping"] == 0,
        f"间隔不足 {horizon} 天的相邻锚点 {lab['overlapping']} 对", "fatal")
    add("独立锚点足够", (lab["anchors"] or 0) >= 6,
        f"独立时点 {lab['anchors']} 个（条件统计建议 >=6）", "warn")
    if miss:
        bad = [k for k, v in miss["features"].items() if v["rate"] > 0.30]
        add("特征缺失可控", not bad, f"缺失率>30% 的字段: {bad or '无'}", "warn")
    if audit is not None:
        add("无前视", audit["mismatch_count"] == 0,
            f"抽查 {audit['checked']} 个时点，不一致 {audit['mismatch_count']} 个", "fatal")

    lc = label_consistency(rows)
    add("标签源与面板同源", lc["bad_count"] == 0,
        f"核对 {lc['checked']} 行，进场价对不上 {lc['bad_count']} 行", "fatal")

    fatal = [c for c in checks if not c["ok"] and c["severity"] == "fatal"]
    warn = [c for c in checks if not c["ok"] and c["severity"] == "warn"]
    return {"ok": not fatal, "checks": checks,
            "fatal": [c["name"] for c in fatal],
            "warn": [c["name"] for c in warn],
            "src_profile": prof, "labels": lab, "missing": miss}


# ---------------------------------------------------------------- 导出
def write_csv(rows: list[dict], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(PANEL_COLUMNS), extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) for k in PANEL_COLUMNS})
    return path


def build(conn, *, src: str = "buff", platform: str = "buff", horizon: int = 14,
          out_dir: Path | None = None, write: bool = True, audit_every: int = 10) -> dict:
    """一趟跑完：面板 → 贴标签 → 自检 → 质量清单 →（可选）落盘。"""
    rows = panel(conn, src, platform)
    lab_rows = store.labels(conn, horizon)
    matched = attach_labels(rows, lab_rows, horizon)
    audit = no_lookahead_audit(conn, src, platform, sample_every=audit_every)
    qual = quality(conn, rows, src, horizon, platform, audit=audit)

    labeled = [r for r in rows if r.get("ret_net") is not None]
    result = {
        "feature_version": FEATURE_VERSION,
        "src": src,
        "platform": platform,
        "horizon_days": horizon,
        "panel_rows": len(rows),
        "labeled_rows": len(labeled),
        "labels_matched": matched,
        "audit": {"checked": audit["checked"],
                  "mismatch_count": audit["mismatch_count"]},
        "quality": qual,
        "paths": {},
    }

    if write and out_dir is not None and rows:
        # 空面板不落盘：写出一堆 0 行文件只会覆盖掉上一次能用的导出物
        p1 = write_csv(rows, Path(out_dir) / "dataset_panel.csv")
        p2 = write_csv(labeled, Path(out_dir) / "dataset_labeled.csv")
        p3 = Path(out_dir) / "dataset_quality.json"
        p3.parent.mkdir(parents=True, exist_ok=True)
        p3.write_text(json.dumps({k: result[k] for k in
                                  ("feature_version", "src", "platform", "horizon_days",
                                   "panel_rows", "labeled_rows", "labels_matched", "audit")}
                                 | {"quality": {k: v for k, v in qual.items()
                                                if k != "src_profile"}}
                                 | {"src_profile": {k: v for k, v in qual["src_profile"].items()
                                                    if k != "per_item"}},
                                 ensure_ascii=False, indent=2), encoding="utf-8")
        result["paths"] = {"panel": str(p1), "labeled": str(p2), "quality": str(p3)}
    return result
