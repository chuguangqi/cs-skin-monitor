"""拉高与囤积倾向检测：小时级微观结构信号。

与 rules.py 的区别：rules 的 squeeze/drop 是 24h~7d 级的慢信号，
这里盯的是 1~6h 级的快信号——「拉高」（价格速率）和「囤积」（供给收缩）。

两个判定都用 price_snapshots 的四个字段（sell_min / buy_max / sell_cnt /
buy_cnt），不需要任何新数据源。

**拉高（pump）**：价格在短窗口内加速上涨。分三段：
  初起 → 加速 → 过热。过热段必须叠加「在售量骤降」——只有价格涨而
  挂单量不减，大概率是市场整体上移；价格涨且挂单被快速吃掉，才像
  有人控盘拉高。单看价格速率会把每一轮普涨都误报成拉高。

**囤积（hoard）**：价格不跌（甚至没涨）的前提下，在售数量持续收缩、
  求购数量上升。逻辑：有人在不砸盘的前提下持续收筹——要么挂单被
  逐个吃掉，要么卖家主动撤单。单看在售量下降不可靠（自然成交也会
  让它降），必须配「价格不跌」：真正的囤积者不出货，价格没有下跌
  动能；卖家出货跑路则价格会一路下探。

**采样间隔的现实约束**：本模块的窗口按小时设计，数据来自每小时
一轮的采集。若采集间隔更长（比如首轮部署后只有 2 个点），窗口内
样本不足时一律返回 None——「不知道」≠ 0，绝不把缺数据当成没异常。
"""
import os
from datetime import datetime, timedelta, timezone

# ---- 拉高阈值（%/小时 与 %/窗口），env 可覆盖 ----
PUMP_V_H = float(os.getenv("PUMP_V_H", "1.0"))       # 初起：3h 窗口内 ≥1%/h
PUMP_V_H_FAST = float(os.getenv("PUMP_V_H_FAST", "2.5"))  # 加速：≥2.5%/h
PUMP_6H_PCT = float(os.getenv("PUMP_6H_PCT", "8.0"))  # 过热：6h 累计 ≥8%
PUMP_SELL_DROP = float(os.getenv("PUMP_SELL_DROP", "20"))  # 过热叠加：在售量降 ≥20%

# ---- 囤积阈值 ----
HOARD_SELL_DROP_24H = float(os.getenv("HOARD_SELL_DROP_24H", "15"))  # 在售 24h 降 ≥15%
HOARD_SELL_DROP_48H = float(os.getenv("HOARD_SELL_DROP_48H", "25"))  # 48h 连续降 ≥25%
HOARD_BUY_RISE = float(os.getenv("HOARD_BUY_RISE", "20"))            # 求购升 ≥20%
HOARD_PRICE_FLOOR = float(os.getenv("HOARD_PRICE_FLOOR", "-1.0"))    # 价格不跌破 -1%

_MIN_PTS = 3   # 速率类判定的最小采样点数


def _parse(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _at_or_before(pts, cutoff):
    """pts 升序 [(ts, price, sell_cnt, buy_cnt)]，返回 cutoff 前最后一个点。"""
    hit = None
    for p in pts:
        if p[0] <= cutoff:
            hit = p
        else:
            break
    return hit


def _window_change(pts, hours, idx=1):
    """hours 小时窗口的变化率（%）。样本不足（窗口前无点）返回 None。

    idx=1 看价格，idx=2 看在售量，idx=3 看求购量。量为 0 或 None 时
    变化率无定义（0 不能当分母），返回 None。
    """
    if len(pts) < _MIN_PTS:
        return None
    now = pts[-1][0]
    ref = _at_or_before(pts, now - timedelta(hours=hours))
    if ref is None or ref[idx] in (None, 0) or pts[-1][idx] in (None, 0):
        return None
    return (pts[-1][idx] / ref[idx] - 1) * 100


def _velocity(pts, hours=3):
    """价格速率（%/小时）：窗口涨幅 ÷ 窗口小时数。样本不足返回 None。"""
    chg = _window_change(pts, hours, idx=1)
    if chg is None:
        return None
    return chg / hours


def detect_pump(pts) -> dict | None:
    """拉高判定。pts 升序 [(ts, price, sell_cnt, buy_cnt)]。

    返回 None = 样本不足无法判定；返回 dict = 至少能判定「未拉高」。
    stage: None / "初起" / "加速" / "过热"。
    """
    if len(pts) < _MIN_PTS:
        return None
    v3 = _velocity(pts, 3)
    if v3 is None:
        return None
    chg6 = _window_change(pts, 6, idx=1)
    sell_chg6 = _window_change(pts, 6, idx=2)

    stage = None
    if v3 >= PUMP_V_H_FAST:
        stage = "加速"
    elif v3 >= PUMP_V_H:
        stage = "初起"

    # 过热：6h 累计涨幅大 且 在售量被快速吃掉（速率证据 + 量能证据）
    if (chg6 is not None and chg6 >= PUMP_6H_PCT
            and sell_chg6 is not None and sell_chg6 <= -PUMP_SELL_DROP):
        stage = "过热"

    return {
        "stage": stage,
        "velocity_3h": v3,
        "chg_6h": chg6,
        "sell_chg_6h": sell_chg6,
        "last": pts[-1][1],
    }


def detect_hoard(pts) -> dict | None:
    """囤积判定：价格不跌 + 在售收缩（多窗口）+ 求购上升。

    价格证据是**否决项**而非加分项：价格明确跌破地板 = 卖家出货，
    此时的在售收缩与求购上升是「惜售+抄底」的出货形态，直接判否——
    宁可漏报囤积，不把出货报成囤积（后者会诱导用户接盘）。
    价格数据缺失（None）时不算否决，量能两条证据仍可判「疑似囤积」。
    """
    if len(pts) < _MIN_PTS:
        return None
    price_chg24 = _window_change(pts, 24, idx=1)
    sell_chg24 = _window_change(pts, 24, idx=2)
    sell_chg48 = _window_change(pts, 48, idx=2)
    buy_chg24 = _window_change(pts, 24, idx=3)

    price_ok = None
    if price_chg24 is not None:
        price_ok = price_chg24 >= HOARD_PRICE_FLOOR
        if not price_ok:
            # 出货形态否决：价格在跌，量能证据再强也不是囤积
            return {
                "stage": None,
                "evidence": 0,
                "veto": "价格 24h 变化 {:.1f}% 跌破地板，判定为出货而非囤积".format(price_chg24),
                "price_chg_24h": price_chg24,
                "sell_chg_24h": sell_chg24,
                "sell_chg_48h": sell_chg48,
                "buy_chg_24h": buy_chg24,
                "sell_drop": None,
                "buy_rise": False,
                "price_ok": False,
                "last": pts[-1][1],
            }
    # 在售收缩证据（任一窗口成立即可，48h 是更强的形态）
    sell_drop = None
    if sell_chg24 is not None and sell_chg24 <= -HOARD_SELL_DROP_24H:
        sell_drop = sell_chg24
    elif sell_chg48 is not None and sell_chg48 <= -HOARD_SELL_DROP_48H:
        sell_drop = sell_chg48
    # 求购上升证据
    buy_rise = (buy_chg24 is not None and buy_chg24 >= HOARD_BUY_RISE)

    evid = sum(bool(x) for x in (price_ok is True, sell_drop is not None, buy_rise))
    stage = None
    if evid == 3:
        stage = "囤积特征明显"
    elif evid == 2:
        stage = "疑似囤积"

    return {
        "stage": stage,
        "evidence": evid,
        "price_chg_24h": price_chg24,
        "sell_chg_24h": sell_chg24,
        "sell_chg_48h": sell_chg48,
        "buy_chg_24h": buy_chg24,
        "sell_drop": sell_drop,
        "buy_rise": buy_rise,
        "price_ok": price_ok,
        "last": pts[-1][1],
    }
