"""标签：未来 N 天的可实现净收益与超额收益。

这是整个预测体系的地基。有两个定义必须咬死，否则后面所有统计都是假的：

1) **进场价用 sell_min** —— 你在最低在售价上买入，付的就是这个数。
2) **出场价用 buy_max 扣手续费** —— 你是卖家，只能成交在买盘上。
   用 sell_min 当出场价是最典型的「回测漂亮、实盘亏钱」：它假设你能
   卖在最低在售价，实际上最低在售价是别人的挂单，你挂上去只会让
   那个价格更低。

**超额收益** = ret_net − 同一时点池内中位数。必须剥掉：
牛市里所有标的都在涨，模型会学到「现在是牛市」而不是「哪个标的更好」。
剥掉之后剩下的才是可操作的相对定价信息。

**不重叠采样**：14 天持有期下，锚点间隔必须 ≥14 天。否则样本高度
自相关，看起来有 240 个样本，实际只等于十几个独立观测。

**右删失**：未满 N 天的锚点不生成标签，也不做任何填充。宁缺毋滥。
"""
from datetime import datetime, timedelta, timezone

from .. import fees, store

DEFAULT_HORIZON = 14
DEFAULT_SRC = "buff"
DEFAULT_PLATFORM = "buff"
SELL_TOLERANCE_DAYS = 3      # 出场点最多容忍晚 3 天，超了说明数据断档，跳过


def _dt(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _series(conn, item_id: int, src: str):
    """全部快照，按 ts 升序。标签要看完整历史，不能只取 60 天。"""
    return conn.execute(
        """SELECT ts, sell_min, buy_max FROM price_snapshots
           WHERE item_id = ? AND src = ?
           ORDER BY ts""",
        (item_id, src),
    ).fetchall()


def anchors(rows, horizon_days: int):
    """按 horizon 分桶，取每个**已完整结束**的桶内最后一个可用点作为锚点。

    桶宽 = horizon，所以相邻锚点间隔必然 ≥ horizon 天，天然不重叠。

    尾部不完整的桶必须丢掉：否则最后一个锚点会紧贴上一个锚点
    （60 天数据下 day55 与 day59 只差 4 天），破坏不重叠假设。
    代价是最后不满 14 天的那段不出锚点——这是正确的取舍，
    样本自相关带来的回测虚高，比少几个样本危险得多。
    """
    usable = [r for r in rows if r["sell_min"]]
    if not usable:
        return []

    base = _dt(usable[0]["ts"]).date().toordinal()
    picked, cur_bucket, last = [], None, None
    for r in usable:
        d = _dt(r["ts"]).date().toordinal()
        bucket = (d - base) // horizon_days
        if cur_bucket is None:
            cur_bucket = bucket
        if bucket != cur_bucket:
            if last is not None:
                picked.append(last)
            cur_bucket, last = bucket, r
        else:
            last = r
    # 注意：这里不 append 最后的 last —— 它属于未结束的桶，桶宽不足
    return picked


def _exit_row(rows, cutoff):
    """cutoff 之后第一条有 buy_max 的快照；超出容忍窗口返回 None。"""
    limit = cutoff + timedelta(days=SELL_TOLERANCE_DAYS)
    for r in rows:
        t = _dt(r["ts"])
        if t < cutoff:
            continue
        if t > limit:
            return None
        if r["buy_max"]:
            return r
        # 这条没买盘价，继续往后找（但仍在容忍窗口内）
    return None


def item_labels(conn, item_id: int, horizon_days: int = DEFAULT_HORIZON,
                src: str = DEFAULT_SRC, platform: str = DEFAULT_PLATFORM,
                asof=None):
    """单个标的的标签列表 [(asof_ts, entry, exit, ret_net)]。

    asof 用于测试与回放：给了它就只产出 asof 之前能确定完成的标签，
    等价于「当时能看到什么」。
    """
    rows = _series(conn, item_id, src)
    if len(rows) < 2:
        return []

    out = []
    for a in anchors(rows, horizon_days):
        asof_ts = a["ts"]
        cost = float(fees.cost_to_buy(platform, float(a["sell_min"])))
        if cost <= 0:
            continue

        cutoff = _dt(asof_ts) + timedelta(days=horizon_days)
        if asof is not None and cutoff > _dt(asof):
            continue                      # 右删失：未来还没发生

        ex = _exit_row(rows, cutoff)
        if not ex:
            continue

        exit_price = float(ex["buy_max"])
        net = float(fees.net_proceeds(platform, exit_price))
        out.append((asof_ts, cost, exit_price, net / cost - 1))
    return out


def _median(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return None
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2


def build_labels(conn, horizon_days: int = DEFAULT_HORIZON,
                 src: str = DEFAULT_SRC, platform: str = DEFAULT_PLATFORM,
                 asof=None, write: bool = True) -> dict:
    """全池生成标签并计算超额收益。

    ret_excess 需要「同一时点全池中位数」，所以必须先把所有标的的
    ret_net 收集完，再统一相减。不能边算边写。
    """
    items = store.active_items(conn)

    per_item = {}
    for it in items:
        got = item_labels(conn, it["id"], horizon_days, src, platform, asof)
        if got:
            per_item[it["id"]] = got

    if not per_item:
        return {"items": 0, "labels": 0, "asof_points": 0}

    # asof_ts → 该时点全池 ret_net 列表
    by_asof: dict[str, list[float]] = {}
    for got in per_item.values():
        for asof_ts, _e, _x, ret in got:
            by_asof.setdefault(asof_ts, []).append(ret)

    written = 0
    for item_id, got in per_item.items():
        for asof_ts, entry, exit_price, ret in got:
            med = _median(by_asof[asof_ts])
            excess = ret - med if med is not None else 0.0
            if write:
                store.save_label(conn, item_id, asof_ts, horizon_days,
                                 entry, exit_price, ret, excess)
            written += 1

    return {
        "items": len(per_item),
        "labels": written,
        "asof_points": len(by_asof),
        "horizon_days": horizon_days,
    }


def pool_median_returns(conn, horizon_days: int = DEFAULT_HORIZON) -> dict:
    """{asof_ts: 池内中位数}，看板用来展示「同期大盘怎么走的」。"""
    rows = conn.execute(
        "SELECT asof_ts, ret_net FROM labels WHERE horizon_days = ?",
        (horizon_days,),
    ).fetchall()
    by_asof: dict[str, list[float]] = {}
    for r in rows:
        by_asof.setdefault(r["asof_ts"], []).append(r["ret_net"])
    return {k: _median(v) for k, v in by_asof.items()}
