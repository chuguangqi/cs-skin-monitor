"""入口：采集 / 自测 / 出报告。"""
import argparse
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, indicators, notify, report, rules, store
from .rules import Signal
from .sources import buff, generic, steam


# ---------------------------------------------------------------- 标的池
def load_watchlist():
    data = json.loads(config.WATCHLIST_PATH.read_text(encoding="utf-8"))
    items = data.get("items", data if isinstance(data, list) else [])
    for it in items:
        it.setdefault("cn_name", None)
        it.setdefault("buff_goods_id", None)
        it.setdefault("category", None)
    return items


# ---------------------------------------------------------------- 采集
def cmd_fetch(args):
    items = load_watchlist()
    store.init_db()

    with store.connect() as conn:
        store.upsert_items(conn, items)
        rows = store.active_items(conn)

    if args.limit:
        rows = rows[: args.limit]

    print(f"[fetch] 标的 {len(rows)} 个，源: {args.sources}")

    # platforms.json 里已启用的第三方平台，按 key 索引
    extra = {p["key"]: p for p in generic.load_platforms() if p.get("enabled")}
    if extra:
        print(f"[fetch] 已启用的扩展平台: {sorted(extra)}")

    total_ok = total_fail = 0

    allowed = ("sell_min", "buy_max", "sell_cnt", "buy_cnt", "volume")

    def on_item(item, payload):
        src = payload.pop("_src", "steam")
        clean = {k: v for k, v in payload.items() if k in allowed}
        with store.connect() as c:
            store.save_snapshot(c, item["id"], src, **clean)

    def on_health(src, ok, fail, code, ms, msg):
        with store.connect() as c:
            store.log_health(c, src, ok, fail, code, ms, msg)
        print(f"[health] {src}: ok={ok} fail={fail} {ms}ms")

    for name in args.sources:
        if name == "steam":
            ok, fail = steam.collect(
                rows,
                lambda it, p: on_item(it, {**p, "_src": "steam"}),
                on_health,
            )
        elif name == "buff":
            ok, fail = buff.collect(
                rows,
                lambda it, p: on_item(it, {**p, "_src": "buff"}),
                on_health,
            )
        elif name in extra:
            ok, fail = generic.collect(
                extra[name],
                rows,
                lambda it, p, src=name: on_item(it, {**p, "_src": src}),
                on_health,
            )
        else:
            print(f"未知数据源: {name}（已在 platforms.json 启用的: "
                  f"{sorted(extra) or '无'}）")
            continue
        total_ok += ok
        total_fail += fail

    # 全挂 → 推一条"采集器故障"，否则数据断了你可能一周后才发现
    if total_ok == 0 and total_fail > 0:
        notify.send([Signal("source_down", "strong",
                            f"全部数据源采集失败（{total_fail} 次），请检查 Cookie/网络")])

    return analyze_and_report()


# ---------------------------------------------------------------- 分析
def analyze_and_report():
    fresh = []
    with store.connect() as conn:
        postions = {p["item_id"]: p for p in store.positions(conn)}
        for it in store.active_items(conn):
            st = indicators.compute(conn, it["id"])
            if not st:
                continue
            fresh.extend(rules.apply(conn, it, st, postions.get(it["id"])))
        b = indicators.breadth(conn)
        path = report.write(conn)

    result = notify.send(fresh, b)
    print(f"[analyze] 新信号 {len(fresh)} 条，推送: {result}")
    print(f"[report] {path}")
    return 0


# ---------------------------------------------------------------- 自测
def cmd_selftest(args):
    """不联网，用合成数据把 存储→指标→规则→报告 全链路跑通，并断言规则命中。"""
    config.DB_PATH = Path(args.db or (config.DATA_DIR / "selftest.db"))
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(config.DB_PATH) + suffix)
        if p.exists():
            p.unlink()
    store.init_db()

    items = load_watchlist()
    rnd = random.Random(42)
    now = datetime.now(timezone.utc).replace(microsecond=0)

    # 给前 5 个标的注入典型行情，用来验证规则确实会触发
    # 0: 24h 急跌 12%   1: 7d 涨 25% 且在售量腰斩   2: 单点暴涨（偏离均值）
    # 3: BUFF 便宜 25%（扣费后仍有价差）  4: BUFF 便宜 38%（同时构成挂刀机会）
    scen = {
        0: {"drop_24h": -0.12},
        1: {"rise_7d": 0.25, "cnt_drop": 0.55},
        2: {"spike": 0.40},
        3: {"buff_ratio": 0.75},
        4: {"buff_ratio": 0.62},
    }

    with store.connect() as conn:
        store.upsert_items(conn, items)
        rows = store.active_items(conn)
        for it in rows:
            base = rnd.uniform(60, 12000)
            drift = rnd.uniform(-0.0015, 0.0018)
            price = base
            cnt = rnd.randint(200, 3000)
            sc = scen.get(it["id"] - 1, {})
            buff_ratio = sc.get("buff_ratio", 1.03)

            for i in range(720, 0, -1):          # 60 天 × 每 2 小时
                ts = (now - timedelta(hours=2 * i)).isoformat()
                price = max(1.0, price * (1 + drift + rnd.gauss(0, 0.012)))
                cnt = max(1, int(cnt * (1 + rnd.gauss(0, 0.03))))

                p, c = price, cnt
                if "rise_7d" in sc and i <= 84:          # 最近 7 天累计涨幅
                    p *= 1 + sc["rise_7d"] * (84 - i) / 84
                if "cnt_drop" in sc and i <= 12:         # 最近 24h 在售量持续下降
                    c = max(1, int(c * (1 - sc["cnt_drop"] * (12 - i) / 12)))
                if "drop_24h" in sc and i <= 12:         # 最近 24h 急跌
                    p *= 1 + sc["drop_24h"] * (12 - i) / 12
                if "spike" in sc and i == 1:             # 最后一个点暴涨
                    p *= 1 + sc["spike"]

                store.save_snapshot(conn, it["id"], "steam", sell_min=round(p, 2),
                                    sell_cnt=c, volume=rnd.randint(0, 500), ts=ts)
                if i % 12 == 0:      # 历史上每天一条 BUFF 报价
                    store.save_snapshot(conn, it["id"], "buff",
                                        sell_min=round(p * buff_ratio, 2),
                                        buy_max=round(p * buff_ratio * 0.95, 2),
                                        sell_cnt=c, buy_cnt=int(c * 0.3), ts=ts)

            # 再补一条"当前时刻"的 BUFF 报价。
            # 不补的话最新 BUFF 点是 24 小时前的，跨平台比较会因报价过期被判为不可用
            # —— 那是真实存在的时效性约束，不是要靠调阈值绕过的 bug。
            store.save_snapshot(conn, it["id"], "buff",
                                sell_min=round(p * buff_ratio, 2),
                                buy_max=round(p * buff_ratio * 0.95, 2),
                                sell_cnt=c, buy_cnt=int(c * 0.3),
                                ts=now.isoformat())

        # 造一个浮亏约 -13% 的持仓，验证止损与冷却到期规则
        first = rows[0]["id"]
        last_price = conn.execute(
            "SELECT sell_min FROM price_snapshots WHERE item_id=? ORDER BY ts DESC LIMIT 1",
            (first,)).fetchone()["sell_min"]
        conn.execute(
            "INSERT OR REPLACE INTO positions (item_id, buy_price, qty, buy_date, trade_lock_until) "
            "VALUES (?, ?, 1, ?, ?)",
            (first, round(last_price / 0.87, 2), now.isoformat(),
             (now + timedelta(hours=12)).isoformat()),
        )

    with store.connect() as conn:
        n = conn.execute("SELECT COUNT(*) c FROM price_snapshots").fetchone()["c"]
    print(f"[selftest] 合成快照 {n} 条 / 标的 {len(items)} 个 → {config.DB_PATH}")

    rc = analyze_and_report()

    # 验收：注入的三种行情 + 持仓规则必须命中
    with store.connect() as conn:
        fired = {r["rule"] for r in conn.execute("SELECT DISTINCT rule FROM signals")}
        sig_n = conn.execute("SELECT COUNT(*) c FROM signals").fetchone()["c"]
        has_html = (config.DOCS_DIR / "index.html").stat().st_size > 2000

    expect = {"drop_24h", "squeeze", "zscore", "position_stop", "lock_expiring",
              "arb_spread"}
    missing = expect - fired
    print(f"[assert] 信号 {sig_n} 条，命中规则: {sorted(fired)}")
    print(f"[assert] 看板生成: {'OK' if has_html else 'FAIL'}")
    if missing:
        print(f"[assert] ✗ 未触发: {sorted(missing)}")
        return 2
    print("[assert] ✓ 全部规则按预期命中")
    return rc


def cmd_report(_args):
    with store.connect() as conn:
        print(f"[report] {report.write(conn)}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="CS 饰品价格监控（自用）")
    p.add_argument("--fetch", action="store_true", help="真实采集后分析")
    p.add_argument("--selftest", action="store_true", help="离线合成数据跑通全链路")
    p.add_argument("--report-only", action="store_true", help="只重新生成看板")
    p.add_argument("--sources", default="steam,buff", help="逗号分隔，默认 steam,buff")
    p.add_argument("--limit", type=int, default=0, help="只取前 N 个标的（调试用）")
    p.add_argument("--db", default=None, help="覆盖数据库路径")
    p.add_argument("--vacuum", action="store_true", help="压缩数据库")
    args = p.parse_args(argv)

    args.sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    if args.db:
        config.DB_PATH = Path(args.db)

    if args.vacuum:
        store.vacuum()
        print(f"[vacuum] 完成，当前 {store.db_size_mb()} MB")
        return 0
    if args.selftest:
        return cmd_selftest(args)
    if args.report_only:
        return cmd_report(args)
    if args.fetch:
        return cmd_fetch(args)

    p.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
