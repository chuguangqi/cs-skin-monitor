"""入口：采集 / 自测 / 出报告。"""
import argparse
import json
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import (config, cross_section, dataset, eventcal, ev, indicators, notify,
               rental, report, rules, scalp, smallcap, store)
from .cross_section import DEFAULT_WEIGHTS, SIGNAL_CN
from .forecast import labels as labelmod
from .rules import Signal
from .sources import buff, c5, generic, manual, steam, uu


# ---------------------------------------------------------------- 标的池
def load_watchlist():
    data = json.loads(config.WATCHLIST_PATH.read_text(encoding="utf-8"))
    items = data.get("items", data if isinstance(data, list) else [])
    out = []
    for it in items:
        # 缺 market_hash_name 的行直接跳过。分节注释行（{"_comment": …}）和
        # 手写时漏了字段的行都属于这一类；放进去会在库里生成一个空名标的，
        # 采集时白跑一趟，看板上多一行空白。
        if not (it.get("market_hash_name") or "").strip():
            continue
        it.setdefault("cn_name", None)
        it.setdefault("buff_goods_id", None)
        it.setdefault("uu_template_id", None)
        it.setdefault("category", None)
        out.append(it)
    return out


# ---------------------------------------------------------------- 采集
# ---------------------------------------------------------------- 长期运行自检
# 免费方案里最先断掉的不是代码，是三样静默失效的东西：
#   ① 登录 Cookie 到期（BUFF 通常几周，不是几个月）
#   ② 库体积撞上 GitHub 的单文件 100 MB 上限，push 被拒
#   ③ 定时任务被 GitHub 按「仓库 60 天无提交活动」自动停用
# 三者都不抛异常，只会在几天后表现为「看板不更新了」。所以判定放在采集当场，
# 而不是等你某天想起来去看 Actions 日志。
COOKIE_HINT = "去 Settings → Secrets and variables → Actions 换一条新的 BUFF_COOKIE"


def fault_signals(health, db_mb=None, db_warn_mb=None):
    """把本轮采集健康度翻译成必须打扰用户的告警，返回 [(rule, level, 文本)]。

    health: [(src, ok, fail, msg), ...]，由各采集器回调填写。
    纯函数：不联网、不写库，可以用真实故障样本（Cookie 失效 / 全挂 / 体积超限）
    直接回归，不必等线上真的坏一次。
    """
    db_warn_mb = config.DB_WARN_MB if db_warn_mb is None else db_warn_mb
    out = []
    total_ok = sum(h[1] for h in health)
    total_fail = sum(h[2] for h in health)
    buff_login = any(src == "buff" and ok == 0 and fail > 0
                     and "Login Required" in (msg or "")
                     for src, ok, fail, msg in health)

    if total_ok == 0 and total_fail > 0:
        # 全挂时只发一条源级告警。若 BUFF 的详情接口开始要登录，
        # 说明它改了策略（info 原本游客可读），换 Cookie 未必够，
        # 所以先说清「发生了什么」，再给确认命令，不直接断言「Cookie 过期」。
        if buff_login:
            out.append(("buff_cookie", "strong",
                        f"BUFF 详情接口开始要求登录（{total_fail} 次全被拒），报价断供。"
                        f"先跑 --buff-check 确认，再更新 Cookie。{COOKIE_HINT}"))
        else:
            out.append(("source_down", "strong",
                        f"全部数据源采集失败（{total_fail} 次），请检查网络或风控拦截"))
    else:
        for src, ok, fail, msg in health:
            if src != "buff" or fail == 0:
                continue
            if ok == 0 and "Login Required" in (msg or ""):
                out.append(("buff_cookie", "strong",
                            f"BUFF 详情接口开始要求登录（{fail} 次全被拒），报价断供。"
                            f"先跑 --buff-check 确认，再更新 Cookie。{COOKIE_HINT}"))
            elif ok == 0:
                out.append(("buff_down", "strong", f"BUFF 采集全失败（{fail} 次）：{msg}"))
            elif fail >= ok:
                # 一半以上挂掉：还没到断供，但已经不是偶发抖动，进日报让人看一眼
                out.append(("buff_flaky", "watch",
                            f"BUFF 失败 {fail}/{ok + fail}：{msg}"))

    if db_mb is not None and db_mb >= db_warn_mb:
        out.append(("db_size", "notice",
                    f"数据库 {db_mb:.0f} MB，到告警线 {db_warn_mb:.0f} MB。"
                    f"GitHub 单文件超 100 MB 会拒绝推送，届时采集照跑、看板停更。"
                    f"跑 --maintain 看时间跨度与年增速，再按 README「长期可用性」迁移"))
    return out


def cmd_buy(args) -> int:
    """记买入持仓：写 positions（open position），供止损规则与卖出落账用。"""
    name, price_s = args.buy
    try:
        buy_price = float(price_s)
    except ValueError:
        print(f"[buy] 买入价不是数字: {price_s}")
        return 1
    if buy_price <= 0:
        print("[buy] 买入价必须为正")
        return 1
    # 7 天冷却：买入后 7×24h 才能再卖（平台规则）——记录冷却到期时间
    from datetime import timedelta
    lock = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    store.init_db()          # 幂等：positions/realized_trades 表就绪
    with store.connect() as conn:
        row = conn.execute(
            "SELECT id FROM items WHERE cn_name = ? OR market_hash_name = ?",
            (name, name),
        ).fetchone()
        if row is None:
            print(f"[buy] 库里没有标的「{name}」（确认名字与 watchlist 一致）")
            return 1
        store.save_position(conn, row["id"], buy_price,
                            qty=args.buy_qty, platform=args.buy_platform,
                            trade_lock_until=lock)
    print(f"[buy] 已记持仓: {name} 买入 ¥{buy_price:.2f} × {args.buy_qty}，"
          f"冷却至 {lock[:10]}（7 天后可卖）")
    return 0


def _favorite_list() -> list:
    """读 watchlist.json 的 favorites（容错：文件/键缺失返回空）。"""
    import json
    from pathlib import Path
    p = Path(config.WATCHLIST_PATH or "watchlist.json")
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get("favorites") if isinstance(data, dict) else []
    except (ValueError, OSError):
        return []


def _favorite_save(names: list) -> None:
    import json
    from pathlib import Path
    p = Path(config.WATCHLIST_PATH or "watchlist.json")
    data = {}
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    data["favorites"] = names
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def cmd_favorite(args) -> int:
    """加收藏：写 watchlist.json favorites（幂等）。"""
    names = _favorite_list()
    if args.favorite in names:
        print(f"[favorite]「{args.favorite}」已在收藏夹")
        return 0
    names.append(args.favorite)
    _favorite_save(names)
    print(f"[favorite] 已收藏：{args.favorite}（看板自选分析默认展开）")
    return 0


def cmd_unfavorite(args) -> int:
    """取消收藏。"""
    names = _favorite_list()
    if args.unfavorite not in names:
        print(f"[unfavorite]「{args.unfavorite}」不在收藏夹")
        return 0
    names.remove(args.unfavorite)
    _favorite_save(names)
    print(f"[unfavorite] 已取消收藏：{args.unfavorite}")
    return 0


def cmd_analyze_item(args) -> int:
    """单标的深析页：池内直接分析；池外 resolve→入库→采集→生成深析页。"""
    name = args.analyze_item
    store.init_db()
    with store.connect() as conn:
        row = conn.execute(
            "SELECT id FROM items WHERE cn_name = ? OR market_hash_name = ?",
            (name, name),
        ).fetchone()
        if row is None:
            # 池外：resolve_buff_ids 解析 goods_id → 入库
            print(f"[analyze-item]「{name}」不在池内，尝试解析 BUFF goods_id ...")
            import subprocess
            wl = config.WATCHLIST_PATH or "watchlist.json"
            r = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parents[1] /
                                   "scripts" / "resolve_buff_ids.py"),
                 "--watchlist", wl, "--add", name],
                capture_output=True, text=True, timeout=120)
            if r.returncode not in (0, 1):
                print(f"[analyze-item] 解析失败: {r.stderr.strip()[:200]}")
                return 1
            print(r.stdout.strip()[-300:] or "[analyze-item] 解析完成")
            store.init_db()
            with store.connect() as c2:
                row = c2.execute(
                    "SELECT id FROM items WHERE cn_name = ? OR market_hash_name = ?",
                    (name, name),
                ).fetchone()
            if row is None:
                print(f"[analyze-item] 解析后仍未入库（名字不匹配："
                      f"用英文全名如 AK-47 | Redline (Field-Tested)）")
                return 1
        item_id = row["id"]
        # 采集该标的（幂等：重复跑只补最新点）
        import argparse
        fa = argparse.Namespace(only=name, limit=0, sources="buff",
                                steam_limit=0, db=None, top=5, buckets=3,
                                budget=None)
        rc = cmd_fetch(fa)
        if rc != 0:
            print("[analyze-item] 采集失败，仍尝试生成深析页")
        # 深析页
        out = report.write_item(conn, item_id)
    print(f"[analyze-item] 深析页已生成: {out}")
    print(f"[analyze-item] 线上地址：Pages 部署后 docs/item/ 可访问")
    return 0


def cmd_sell(args) -> int:
    """卖出落账：关闭 open position，算净盈亏（扣双边费）写 realized_trades。"""
    name, price_s = args.sell
    try:
        sell_price = float(price_s)
    except ValueError:
        print(f"[sell] 卖出价不是数字: {price_s}")
        return 1
    if sell_price <= 0:
        print("[sell] 卖出价必须为正")
        return 1
    store.init_db()          # 幂等：realized_trades 表就绪
    with store.connect() as conn:
        row = conn.execute(
            "SELECT id FROM items WHERE cn_name = ? OR market_hash_name = ?",
            (name, name),
        ).fetchone()
        if row is None:
            print(f"[sell] 库里没有标的「{name}」（先 --buy 或确认名字）")
            return 1
        got = store.record_sale(conn, row["id"], sell_price,
                                platform=args.sell_platform)
    if got is None:
        print(f"[sell]「{name}」没有未平仓持仓——先记买入再记卖出")
        return 1
    print(f"[sell] 已平仓: {name} 买入 ¥{got['buy_price']:.2f} → 卖出 "
          f"¥{got['sell_price']:.2f}，净盈亏 {got['pnl_pct'] * 100:+.2f}%"
          f"（¥{got['pnl_cny']:+.2f}，{got['qty']} 件）")
    return 0


def cmd_fetch(args):
    items = load_watchlist()
    if args.only:
        keys = [k.strip() for k in args.only.split(",") if k.strip()]
        items = [it for it in items
                 if any(k in (it.get("market_hash_name") or "")
                        or k in (it.get("cn_name") or "") for k in keys)]
        if not items:
            print(f"[fetch] --only {args.only!r} 没有匹配到任何标的，退出")
            return 2
        print(f"[fetch] --only 过滤后剩 {len(items)} 个标的")
    store.init_db()

    with store.connect() as conn:
        store.upsert_items(conn, items)
        # 悠悠等平台的 ID 走 item_ids 表，不给 items 加列
        for it in items:
            if it.get("uu_template_id") and it.get("market_hash_name"):
                row = conn.execute("SELECT id FROM items WHERE market_hash_name = ?",
                                   (it["market_hash_name"],)).fetchone()
                if row:
                    store.set_item_id(conn, row["id"], "uu", it["uu_template_id"])
        rows = store.active_items(conn)

    # --only 是 watch 高频采集的节流阀，过滤必须传导到 rows：
    # 上面那行会从库里重读全部活跃标的，把前面的过滤丢掉——
    # 表现为 watch 名单 1 个标的、实际 30 分钟把全池 41 个都打一遍
    # BUFF（429 率随之上升）。过滤后匹配库里的正式 id 才能落快照，
    # 所以在 active_items 之后按 market_hash_name 收缩，而不是只用过滤前的 items。
    if args.only:
        want = {it.get("market_hash_name") for it in items}
        rows = [r for r in rows if r["market_hash_name"] in want]
        print(f"[fetch] --only 收缩后实际采集 {len(rows)} 个")

    if args.limit:
        rows = rows[: args.limit]

    print(f"[fetch] 标的 {len(rows)} 个，源: {args.sources}")

    # platforms.json 里已启用的第三方平台，按 key 索引
    extra = {p["key"]: p for p in generic.load_platforms() if p.get("enabled")}
    if extra:
        print(f"[fetch] 已启用的扩展平台: {sorted(extra)}")

    def on_item(item, payload):
        src = payload.pop("_src", "steam")
        clean = {k: v for k, v in payload.items() if k in store.SNAPSHOT_FIELDS}
        # 未知字段要吵，不能静默丢——之前 median 就是这样被白采了几个月
        dropped = sorted(k for k in payload if k not in store.SNAPSHOT_FIELDS)
        if dropped:
            print(f"[warn] {src} 返回了未登记字段 {dropped}，已丢弃（如需要请加进 SNAPSHOT_FIELDS）")
        with store.connect() as c:
            store.save_snapshot(c, item["id"], src, **clean)
            # Steam 参考价（BUFF 转引）落成 steam 快照：Steam 直连被风控，
            # 这是间接拿到 Steam CN 价的通路——下游 #arb/挂刀/Steam K 线
            # 零改动自动吃到数据。注意它是 BUFF 视角的参考价（分钟级差异），
            # 不是 steamcommunity.com 的实时价——如实标注在 README。
            if src == "buff" and payload.get("steam_price_cny"):
                store.save_snapshot(c, item["id"], "steam",
                                    sell_min=payload["steam_price_cny"])
            # volume（24h 成交量）从 BUFF info 的 recent_sold_count 落地——
            # 流动性评分的成交额权重此前永远拿 0 分（steam 源不采集）。
            if src == "buff" and payload.get("volume"):
                store.save_snapshot(c, item["id"], "buff", volume=payload["volume"],
                                    ts=store.utc_now())

    health_log: list[tuple] = []

    def on_health(src, ok, fail, code, ms, msg):
        with store.connect() as c:
            store.log_health(c, src, ok, fail, code, ms, msg)
        health_log.append((src, ok, fail, msg))
        print(f"[health] {src}: ok={ok} fail={fail} {ms}ms")

    for name in args.sources:
        if name == "steam":
            # Steam 20 次/分、1000 次/天，是全链路最贵的一环，
            # 因此单独限流：只采最核心的前 N 个，其余交给 BUFF。
            # steam_limit=0 语义=完全跳过 Steam（不是「采全部」——那会让
            # 被 429 风控的出口 IP 逐个 30 秒退避，40 个拖死整个 job）。
            if not args.steam_limit:
                print(f"[fetch] steam: --steam-limit 0，跳过（价格由本地补采）")
                continue
            target = rows[: args.steam_limit]
            print(f"[fetch] steam 采样 {len(target)}/{len(rows)} 个")
            ok, fail = steam.collect(
                target,
                lambda it, p: on_item(it, {**p, "_src": "steam"}),
                on_health,
            )
        elif name == "buff":
            ok, fail = buff.collect(
                rows,
                lambda it, p: on_item(it, {**p, "_src": "buff"}),
                on_health,
            )
        elif name == "manual":
            ok, fail = manual.collect(
                rows,
                lambda it, p: on_item(it, {**p, "_src": "manual"}),
                on_health,
            )
        elif name == "c5":
            ok, fail = c5.collect(
                rows,
                lambda it, p: on_item(it, {**p, "_src": "c5"}),
                on_health,
            )
        elif name == "uu":
            # 悠悠必须走专用采集器：它有 appKey + 签名，generic 那套占位符拼 URL 用不了
            with store.connect() as c:
                uu_ids = store.item_ids(c, "uu")
            ok, fail = uu.collect(
                rows,
                lambda it, p: on_item(it, {**p, "_src": "uu"}),
                on_health,
                ids=uu_ids,
                path=config.UU_MARKET_PATH,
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

    # 采集健康度里藏着长期可用的三个死穴，必须在采集当场判定并推出去
    faults = fault_signals(health_log, db_mb=store.db_size_mb())
    if faults:
        with store.connect() as conn:
            notify.send([Signal(rule=r, level=l, message=m) for r, l, m in faults],
                        conn=conn)

    return analyze_and_report()


# ---------------------------------------------------------------- 分析
def analyze_and_report(with_labels: bool = True):
    fresh = []
    with store.connect() as conn:
        postions = {p["item_id"]: p for p in store.positions(conn)}
        for it in store.active_items(conn):
            st = indicators.compute(conn, it["id"])
            if not st:
                continue
            fresh.extend(rules.apply(conn, it, st, postions.get(it["id"])))
        b = indicators.breadth(conn)

        if with_labels:
            # 标签是预测的地基。每天重算一次就够，但这里每次跑都算——
            # 写入用的是 INSERT OR REPLACE，幂等；成本是几千次纯算术，可忽略。
            # 数据一旦断掉，标签缺口是无法事后补的，所以宁可多算。
            lab = labelmod.build_labels(
                conn, config.HORIZON_DAYS, config.LABEL_SRC, config.LABEL_PLATFORM)
            if lab["labels"]:
                print(f"[labels] {lab['horizon_days']} 天窗口："
                      f"{lab['items']} 标的有样本，落库 {lab['labels']} 条，"
                      f"覆盖 {lab['asof_points']} 个锚点时点")

            # 数据地基自检：面板能算出来、且不含前视，才允许往下走。
            # 这里不落盘（CSV 由 --dataset 单独导出），只保证每天的数据是可用的。
            try:
                ds = dataset.build(
                    conn, src=config.LABEL_SRC, platform=config.LABEL_PLATFORM,
                    horizon=config.HORIZON_DAYS, write=False, audit_every=20)
            except Exception as exc:                  # 面板塌了不能拖垮整条链路
                print(f"[dataset] ✗ 面板构建失败: {type(exc).__name__}: {exc}")
                return 2
            q = ds["quality"]
            print(f"[dataset] 面板 {ds['panel_rows']} 行 / 贴标签 {ds['labels_matched']} 行 / "
                  f"无前视抽查 {ds['audit']['checked']} 点 "
                  f"（不一致 {ds['audit']['mismatch_count']}）")
            if not q["ok"]:
                print(f"[dataset] ✗ 质量闸门失败: {q['fatal']}")
                return 2
            if q["warn"]:
                print(f"[dataset] ! 提醒: {q['warn']}")

        path = report.write(conn)

        # 推送要带上「今日相对最便宜」前三：只看信号不看价格位置，
        # 等于知道「刚才有人跑」，不知道「现在该看哪个」。
        try:
            top3 = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                          platform=config.LABEL_PLATFORM)["rows"][:3]
        except Exception:                                # noqa: BLE001
            top3 = []
        result = notify.send(fresh, b, conn=conn, top=top3)

    print(f"[analyze] 新信号 {len(fresh)} 条，推送: {result}")
    print(f"[report] {path}")
    return 0


# ---------------------------------------------------------------- 自测
# 自测合成数据的基准价区间（元，对数均匀）。按品类分开，是为了让输出看着像
# 真实池子：箱子几块、皮肤几十到几百、刀和手套上千。全池一个区间的后果是
# 「¥7 的蝴蝶刀」——逻辑没错，但拿它判断结果的人会先怀疑逻辑。
SELFTEST_PRICE_RANGE = {
    "箱子": (2.0, 40.0),
    "印花": (5.0, 3000.0),
    "匕首": (600.0, 15000.0),
    "手套": (400.0, 12000.0),
    "步枪": (5.0, 3000.0),
    "手枪": (5.0, 3000.0),
    "狙击枪": (5.0, 3000.0),
    "冲锋枪": (5.0, 3000.0),
}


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
    # 5: 24h 大涨 25%（big_move_up 关注线）   6: 24h 大跌 25%（big_move_down）
    # 7: 在售量 24h 骤降 40%（supply_shrink 监测）
    scen = {
        0: {"drop_24h": -0.12},
        1: {"rise_7d": 0.25, "cnt_drop": 0.55},
        2: {"spike": 0.40},
        3: {"buff_ratio": 0.75},
        4: {"buff_ratio": 0.62},
        5: {"rise_24h": 0.25},
        6: {"drop_big": -0.25},
        7: {"supply_shock": -0.40},
    }

    with store.connect() as conn:
        store.upsert_items(conn, items)
        rows = store.active_items(conn)
        for it in rows:
            # 基准价：按品类取对数均匀区间。两个理由——
            # 一是 realistic：箱子几元到几十元、皮肤十几到几百、刀和手套上千，
            #   全池 60–12000 均匀分布会造出「¥7 的蝴蝶刀」这种一眼假的价格，
            #   拿来看输出的时候会误判逻辑；
            # 二是 coverage：小资金（买得起）这条路径必须有标的才能走到，
            #   之前全池最低 800 元，预算筛选永远返回空，等于没测。
            lo, hi = SELFTEST_PRICE_RANGE.get(it["category"] or "", (5.0, 3000.0))
            base = math.exp(rnd.uniform(math.log(lo), math.log(hi)))
            drift = rnd.uniform(-0.0015, 0.0018)
            price = base
            cnt = rnd.randint(200, 3000)
            sc = scen.get(it["id"] - 1, {})
            buff_ratio = sc.get("buff_ratio", 1.03)

            for i in range(720, 0, -1):          # 60 天 × 每 2 小时
                ts = (now - timedelta(hours=2 * i)).isoformat()
                # 每 2 小时一步、σ=0.5% → 日波动约 1.7%（12 步按 √12 叠加），
                # 贴近真实箱子/皮肤的日常波动。原来取 0.012（日波动约 4%）时，
                # 「14 天常规波动能不能覆盖摩擦」永远成立——那正是小资金最该
                # 判断的一项，被过大的合成波动静默地判成了「全都行」。
                price = max(1.0, price * (1 + drift + rnd.gauss(0, 0.005)))
                cnt = max(1, int(cnt * (1 + rnd.gauss(0, 0.03))))

                p, c = price, cnt
                if "rise_7d" in sc and i <= 84:          # 最近 7 天累计涨幅
                    p *= 1 + sc["rise_7d"] * (84 - i) / 84
                if "cnt_drop" in sc and i <= 12:         # 最近 24h 在售量持续下降
                    c = max(1, int(c * (1 - sc["cnt_drop"] * (12 - i) / 12)))
                if "drop_24h" in sc and i <= 12:         # 最近 24h 急跌
                    p *= 1 + sc["drop_24h"] * (12 - i) / 12
                if "rise_24h" in sc and i <= 12:         # 最近 24h 大涨（≥20% 关注线）
                    p *= 1 + sc["rise_24h"] * (12 - i) / 12
                if "drop_big" in sc and i <= 12:           # 最近 24h 大跌（≥20% 关注线）
                    p *= 1 + sc["drop_big"] * (12 - i) / 12
                if "spike" in sc and i == 1:             # 最后一个点暴涨
                    p *= 1 + sc["spike"]
                if "supply_shock" in sc and i <= 12:       # 最近 24h 在售量骤降
                    c = max(1, int(c * (1 + sc["supply_shock"] * (12 - i) / 12)))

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
        # 造一个浮盈约 +25% 的持仓（冷却已过），验证止盈规则
        if len(rows) > 1:
            second = rows[1]["id"]
            last2 = conn.execute(
                "SELECT sell_min FROM price_snapshots WHERE item_id=? ORDER BY ts DESC LIMIT 1",
                (second,)).fetchone()["sell_min"]
            conn.execute(
                "INSERT OR REPLACE INTO positions (item_id, buy_price, qty, buy_date, trade_lock_until) "
                "VALUES (?, ?, 1, ?, ?)",
                (second, round(last2 / 1.25, 2), now.isoformat(),
                 (now - timedelta(hours=1)).isoformat()),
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
        lab_n = store.label_count(conn, config.HORIZON_DAYS)
        excess_ok = conn.execute(
            "SELECT COUNT(*) c FROM labels WHERE ret_excess IS NOT NULL"
        ).fetchone()["c"]

    html = (config.DOCS_DIR / "index.html").read_text(encoding="utf-8")
    with store.connect() as conn:
        rk = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                    platform=config.LABEL_PLATFORM)
        # 小资金路径：预算 ¥300 时必须还有东西可排。这项守的是合成数据本身——
        # 基准价区间一旦改回「全池都上千元」，预算筛选就永远返回空，
        # 而空结果和「预算不够」在输出上看起来一样，很容易被当成正常。
        rkB = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                     platform=config.LABEL_PLATFORM, budget=300.0)
        schema_version = max(store.applied_versions(conn))
        has_alert_log = conn.execute(
            "SELECT COUNT(*) c FROM sqlite_master WHERE type='table' AND name='alert_log'"
        ).fetchone()["c"] == 1
    has_rank = "今日横截面" in html and "rk-score" in html and rk["pool"] > 0
    has_budget = rkB["pool"] > 0 and rkB["pool"] < rk["pool"]
    budget_plan = smallcap.plan(rkB, 300.0) if has_budget else None

    # 手机端：窄屏卡片化靠 data-label + media query，缺一个就退化成横滑表格。
    # manifest + 图标决定能不能「加到主屏」，这是从「能看」到「天天看」的差别。
    mobile = {
        "data-label": html.count('data-label="') >= 20,
        "media query": "@media (max-width:680px)" in html,
        "viewport": "width=device-width" in html,
        "manifest": 'rel="manifest"' in html,
        "apple-touch-icon": 'rel="apple-touch-icon"' in html,
        "manifest 文件": (config.DOCS_DIR / "manifest.json").exists(),
        "图标 180": (config.DOCS_DIR / "icon-180.png").exists(),
        "图标 512": (config.DOCS_DIR / "icon-512.png").exists(),
        "一眼结论": 'class="lead"' in html,
    }
    mobile_bad = [k for k, v in mobile.items() if not v]

    expect = {"drop_24h", "squeeze", "zscore", "position_stop", "lock_expiring",
              "arb_spread", "big_move_up", "big_move_down", "supply_shrink",
              "position_profit_take", "low_point_buy"}
    missing = expect - fired
    print(f"[assert] 信号 {sig_n} 条，命中规则: {sorted(fired)}")
    print(f"[assert] 看板生成: {'OK' if has_html else 'FAIL'}")
    print(f"[assert] 手机端: {'OK' if not mobile_bad else 'FAIL ' + str(mobile_bad)}"
          f"（{len(mobile) - len(mobile_bad)}/{len(mobile)} 项）")
    print(f"[assert] 推送日志表: {'OK' if has_alert_log else 'FAIL'}"
          f"（数据库 schema v{schema_version}）")
    print(f"[assert] 横截面排序: {'OK' if has_rank else 'FAIL'}"
          f"（池 {rk['pool']} 个，第 1 名 "
          f"{rk['rows'][0]['name'] if rk['rows'] else '—'}）")
    print(f"[assert] 小资金路径: {'OK' if has_budget else 'FAIL'}"
          f"（预算 ¥300 可买 {rkB['pool']}/{rk['pool']} 个"
          + (f"，最便宜 ¥{budget_plan['min_cost']:,.2f}"
             if budget_plan and budget_plan.get("min_cost") else "") + "）")
    if budget_plan:
        print(f"[assert]   判定：{budget_plan['verdict']}")
    print(f"[assert] 标签 {lab_n} 条（超额收益完整 {excess_ok} 条）")
    if missing:
        print(f"[assert] ✗ 未触发: {sorted(missing)}")
        return 2
    if mobile_bad:
        print(f"[assert] ✗ 手机端缺项: {mobile_bad}")
        return 2
    if not has_alert_log:
        print("[assert] ✗ alert_log 表缺失，迁移 v3 没跑起来")
        return 2
    if not has_rank:
        print("[assert] ✗ 横截面排序缺失，检查 cross_section.rank 与看板段落")
        return 2
    if not has_budget:
        print("[assert] ✗ 预算筛选没筛出东西：要么合成数据里没有小件，"
              "要么 budget 没传进 rank()")
        return 2
    # 合成数据有 60 天 BUFF 报价，14 天窗口下至少产出几个已完成窗口。
    # 一条都没有说明标签链路断了——而标签断了，后面的预测全是空转。
    if lab_n == 0:
        print("[assert] ✗ 标签未生成，检查 LABEL_SRC 是否与该源数据匹配")
        return 2
    # 自选分析节（收藏夹块 + 全池选择器）渲染验证
    picker_ok = "自选分析" in html and "<details open>" in html and "item-detail-" in html
    print(f"[assert] 自选分析节: {'OK' if picker_ok else '✗ 缺失'}")
    print("[assert] ✓ 全部规则按预期命中，标签已生成")
    return rc


# ---------------------------------------------------------------- 涨幅雷达
def cmd_up_preview(_args):
    """打印雷达消息全文，不发送。调文案先看这里。"""
    from .intel import direction, radar
    with store.connect() as conn:
        items = store.active_items(conn)
        d = direction.build(conn, items)
        s = radar.scan(d)
        title, body = radar.message(s)
        print(f"[{title}]")
        print(body)
        print(f"\n[radar] 候选 {len(s['rows'])} 只 · 模式 {s['mode']} · "
              f"池 {s['pool']} · 达标 {s['eligible']}")
    return 0


def cmd_push_up(args):
    """按闸门推送涨幅雷达：9 点后、每天一条、48 小时冷却。"""
    from .intel import radar
    with store.connect() as conn:
        items = store.active_items(conn)
        r = radar.push(conn, items, force=getattr(args, "up_force", False))
    print(f"[radar] {r['reason']} · 发送 {r['sent']} 条渠道 · "
          f"模式 {r['mode'] or '—'} · 候选 {len(r['last_items'])} 只")
    if not r["sent"] and r["reason"] not in ("今天已推过", "冷却中", "没有候选",
                                             f"未到 {config.RADAR_HOUR} 点"):
        print("[radar] ::warning::涨幅雷达没有可用的推送渠道——"
              "去仓库 Settings → Secrets 配 SERVERCHAN_KEY 等任一条")
    return 0


# ---------------------------------------------------------------- AI 自检
def cmd_ai_test(_args):
    """AI 链路自检：打印 provider / model / 延迟。配了 key 才真调一次。"""
    from .intel import brief
    prov = brief.provider()
    print(f"[ai] provider={prov['provider']} model={prov['model'] or '—'}")
    if not prov["ok"]:
        print("[ai] 无可用 key，研判与雷达复核走规则文案（source=rule，设计不是故障）")
        return 0
    import time
    t0 = time.time()
    got = brief.ask_json("只回复 JSON：{\"ok\": true}")
    dt = time.time() - t0
    print(f"[ai] 调用耗时 {dt:.1f}s · 结果 {'OK' if got else 'FAIL'}")
    if not got:
        print("[ai] ✗ 调用失败：检查 AI_API_KEY / AI_BASE_URL / 网络，"
              "或 GitHub_TOKEN 是否有效")
        return 2
    print("[ai] ✓ 链路通")
    return 0


def cmd_report(_args):
    with store.connect() as conn:
        print(f"[report] {report.write(conn)}")
    return 0


# ---------------------------------------------------------------- 推送自检
def cmd_alert_test(_args):
    """给每个已配置的渠道发一条测试消息。

    配完必须能一条命令确认「到底通不通」。等真出事那天才发现 token 早就过期，
    是最常见也最没必要的失败方式。
    """
    from . import channels
    chans = channels.configured()
    if not chans:
        print("[alert] 未配置任何推送渠道。下面任选其一填进 GitHub Secrets：")
        print("  SERVERCHAN_KEY   Server酱（微信，最省事）https://sct.ftqq.com")
        print("  PUSHPLUS_TOKEN   PushPlus（微信）https://www.pushplus.plus")
        print("  BARK_URL         Bark（iPhone）形如 https://api.day.app/你的key")
        print("  SMTP_HOST/USER/PASS/TO  邮件（通用兜底，QQ/163 用授权码）")
        print("  FEISHU_WEBHOOK   飞书群机器人")
        print("  TG_BOT_TOKEN + TG_CHAT_ID   Telegram")
        return 2

    print(f"[alert] 已配置渠道：{'、'.join(c['label'] for c in chans)}")
    if config.DRY_RUN:
        print("[alert] DRY_RUN=1，只校验配置不实际发送（去掉 DRY_RUN 再跑一次才算真测）")
        for ch in chans:
            print(f"  {ch['label']}: 配置完整")
        return 0

    ok, lines = notify.test()
    for line in lines:
        print(f"  {line}")
    if not ok:
        print("[alert] ✗ 有渠道发送失败。逐条看上面的返回，"
              "常见原因：key 过期、IP 白名单、微信未关注服务号。")
        return 2
    print("[alert] ✓ 测试消息已发出。现在去看手机，收到了才算通。")
    return 0


# ---------------------------------------------------------------- 横截面
def _pctile(share):
    return "—" if share is None else f"{share * 100:.0f}%"


def _fmt_row(r: dict, detail: bool) -> list[str]:
    raw = r["raw"]
    head = (f"{r['rank']:>2}. {r['name']}  {r['score']:.1f} 分  ¥{r['px']:,.2f}"
            f"   {r['category'] or '—'}")
    if not detail:
        marks = f"  [{'/'.join(r['flags'])}]" if r["flags"] else ""
        return [head + marks]

    share = None if raw["value"] is None else 1 - raw["value"]
    bits = [
        f"60 日分位 {_pctile(share)}（越低越便宜）",
        "相对板块 " + ("—" if raw["peer"] is None
                     else f"{-raw['peer'] * 100:+.1f}%（负=比板块便宜）"),
        "买/卖 " + ("—" if raw["demand"] is None else f"{raw['demand']:.2f}"),
        "挂单 7 天 " + ("—" if raw["supply"] is None else f"{-raw['supply']:+.1f}%"),
        "跨平台 " + ("—" if raw["basis"] is None else f"{raw['basis']:+.1f}pt"),
        "摩擦 " + ("—" if r["friction_pct"] is None else f"{r['friction_pct']:.2f}pt"),
    ]
    parts = " ".join(f"{SIGNAL_CN[k]}{r['parts'][k]:.0f}" for k in r["used"])
    dropped = [SIGNAL_CN[k] for k in DEFAULT_WEIGHTS if k not in r["used"]]
    tail = f"；未计入：{'、'.join(dropped)}" if dropped else ""
    lines = [head, "    " + " · ".join(bits),
             f"    信号得分：{parts}（共 {r['n_used']} 项{tail}）"]
    if r["flags"]:
        extra = ""
        if r["mom_14d"] is not None:
            extra = f"（14 天 {r['mom_14d']:+.1f}%）"
        lines.append(f"    标记：{'、'.join(r['flags'])}{extra}")
    return lines


def _fmt_budget_line(r: dict) -> str:
    """一行把「这注值不值」说完：回本要涨多少、常规波动够不够、一注赚多少。"""
    if r.get("rise_needed_pct") is None:
        return "    回本门槛：算不出（该源没有买一价，往返摩擦未知）"
    bits = [f"回本要涨 {r['rise_needed_pct']:.2f}%"]
    if r.get("sigma_h_pct") is not None:
        bits.append(f"{smallcap.HORIZON_DAYS} 天常规波动 {r['sigma_h_pct']:.2f}%"
                    f"（{r['climb']:.2f} 倍）")
        if r.get("profit_1sigma") is not None:
            bits.append(f"涨满一个标准差每注净 {r['profit_1sigma']:+.2f} 元")
    else:
        bits.append("波动率未知，判断不了翻不翻得过去")
    if r.get("lots") is not None:
        bits.append(f"预算可买 {r['lots']} 注")
    return "    " + " · ".join(bits)


def cmd_rank(args):
    """当日横截面：同一个时点上，池子里谁相对最便宜。"""
    budget = args.budget
    with store.connect() as conn:
        res = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                     platform=config.LABEL_PLATFORM,
                                     budget=budget)

    if not res["rows"]:
        if res.get("short_of_budget"):
            print(f"[budget] {smallcap.plan(res, budget)['verdict']}")
            return 2
        print("[rank] 池内没有可比较的报价。横截面需要同一时点上至少 2 个标的的"
              "卖一价与买一价；当前库里没有满足条件的数据。")
        return 2

    # 摩擦、回本涨幅、波动覆盖倍数、一注绝对盈亏：全部现算，不依赖预测。
    plan = smallcap.plan(res, budget) if budget is not None else None
    smallcap.annotate(res["rows"])

    when = res["asof"][:16].replace("T", " ")
    fallback = f"（{res['fallback_from']} 无数据，已退回 {res['src']}）" \
        if res.get("fallback_from") else ""
    scope = (f"池 {res['pool']} 个（买得起）/ 全池 {res['pool_all']} 个｜预算 "
             f"¥{budget:,.0f}｜" if budget is not None
             else f"池 {res['pool']} 个｜")
    print(f"[rank] 截面时点 {when} UTC｜{scope}源 {res['src']}{fallback}")
    if res["excluded"]:
        over = [x for x in res["excluded"] if x.get("reason") == "超出预算"]
        other = [x for x in res["excluded"] if x.get("reason") != "超出预算"]
        if other:
            who = "、".join(x["name"] for x in other[:5])
            print(f"[rank] 已排除 {len(other)} 个（报价超 48h 或无有效价）：{who}")
        if over:
            who = "、".join(x["name"] for x in over[:5])
            print(f"[rank] 买不起 {len(over)} 个（超预算）：{who}"
                  + ("…" if len(over) > 5 else ""))
    if res["degenerate"]:
        names = "、".join(f"{SIGNAL_CN[k]}（{k}）" for k in res["degenerate"])
        print(f"[rank] 今日无区分力：{names}——全池取值几乎相同，对排序没有贡献")
    print()

    limit = args.top or 5
    for r in res["rows"][:limit]:
        for line in _fmt_row(r, detail=True):
            print(line)
        if plan is not None:
            print(_fmt_budget_line(r))
        print()
    rest = res["rows"][limit:]
    if rest:
        print(f"  —— 其余 {len(rest)} 个 ——")
        for r in rest:
            for line in _fmt_row(r, detail=False):
                print(line)
        print()

    best = res["rows"][0]
    print(f"[rank] 综合分最高：{best['name']}（{best['score']:.1f} 分，"
          f"¥{best['px']:,.2f}）")
    # 综合分不等于「最便宜」：它混了买盘、挂单、跨平台折价。把最纯的那个口径单列，
    # 两个答案不一致时，差异本身就是要看的信息。
    cheap = [r for r in res["rows"] if r["raw"]["value"] is not None]
    if cheap:
        low = max(cheap, key=lambda r: r["raw"]["value"])
        print(f"[rank] 纯估值口径最便宜：{low['name']}（60 日分位 "
              f"{(1 - low['raw']['value']) * 100:.0f}%，¥{low['px']:,.2f}），"
              f"综合第 {low['rank']} 名")
    gate = (f"{best['friction_pct']:.2f}pt）——价格不涨过这个数，买了就是亏。"
            if best["friction_pct"] is not None else
            "未知）——该源只给了卖一价、没有买一价，往返摩擦算不出来；"
            "这种情况下「便宜」只代表报价位置低，不代表能变现。")
    print(f"[rank] 口径：同一天、同一时点的相对便宜程度排序，**不是收益预测**。"
          f"当前按 {res['platform']} 费率算往返摩擦（{gate}")

    if plan is not None:
        print()
        print(f"[budget] {plan['verdict']}")
        if plan.get("min_cost") is not None:
            print(f"[budget] 买得起最便宜的一件 ¥{plan['min_cost']:,.2f}，"
                  f"同一笔钱最多能买 {plan['max_lots']} 注同款")
        note = smallcap.capital_note(budget, best)
        if note:
            print(f"[budget] {note}")
        order = plan.get("rank_by_climb") or []
        if order and order[0]["name"] != best["name"]:
            t = order[0]
            # 翻越倍数高不等于「更值得买」：倍数 = 波动 ÷ 门槛，倍数高就是波动大，
            # 而刚被炒过一轮的标的波动也大。只报名字会把最不该碰的那个推上去。
            print(f"[budget] 翻越倍数最高的是 {t['name']}（{t['climb']:.2f} 倍），"
                  f"但它综合分只有 {t['score']:.1f}——倍数高只说明波动大，"
                  f"常常意味着它刚动过一轮。便宜和波动大是两件事，别只看这一项")
    return 0


# ---------------------------------------------------------------- 数据地基
def cmd_dataset(args):
    """把库摊成特征面板并跑质量闸门，落盘 CSV 供后续回测/建模使用。"""
    # 老库可能还没跑过 v2 迁移（没有 labels 表）。先补迁移再读，
    # 否则这里会抛 no such table，而不是给出「数据还不够」的人话。
    store.init_db()
    with store.connect() as conn:
        res = dataset.build(
            conn, src=config.LABEL_SRC, platform=config.LABEL_PLATFORM,
            horizon=config.HORIZON_DAYS, out_dir=config.DATA_DIR, write=True)

    q = res["quality"]
    prof, lab = q["src_profile"], q["labels"]
    print(f"[dataset] 数据源 {res['src']}（费率按 {res['platform']} 扣）"
          f"｜快照 {prof['rows']} 条 / {prof['items']} 标的"
          f"｜标签窗口 {res['horizon_days']} 天")
    print(f"[dataset] 面板 {res['panel_rows']} 行，贴上标签 {res['labels_matched']} 行"
          f"（{lab['anchors']} 个独立锚点 × {lab['items']} 标的 = {lab['rows']} 条标签）")
    print(f"[dataset] 无前视自检：抽查 {res['audit']['checked']} 个时点，"
          f"全量序列与截断序列不一致 {res['audit']['mismatch_count']} 处")

    print("[dataset] 质量闸门：")
    for c in q["checks"]:
        mark = "✓" if c["ok"] else ("✗" if c["severity"] == "fatal" else "!")
        print(f"  {mark} {c['name']}：{c['detail']}")

    miss = q.get("missing") or {}
    if miss:
        nonzero = [(k, v) for k, v in miss["features"].items() if v["rate"] > 0]
        if nonzero:
            worst = sorted(nonzero, key=lambda kv: -kv[1]["rate"])[:4]
            shown = "、".join(f"{k} {v['rate'] * 100:.0f}%" for k, v in worst)
            print(f"[dataset] 暖机期后（>{miss['warmup_days']}天）仍有缺失的字段：{shown}")
        else:
            print(f"[dataset] 暖机期后（>{miss['warmup_days']}天）全部字段无缺失"
                  f"（{miss['rows']} 行）")

    if res["paths"]:
        for kind, path in res["paths"].items():
            print(f"[dataset] 写出 {kind}: {path}")
    print(f"[dataset] 结论：{'通过' if q['ok'] else '未通过（' + '、'.join(q['fatal']) + '）'}"
          f"，提醒 {len(q['warn'])} 项")
    return 0 if q["ok"] else 2


def cmd_ev(args):
    """统一期望值排序：横截面分 → 每天几个基点。"""
    store.init_db()
    with store.connect() as conn:
        res = ev.build(conn, src=config.LABEL_SRC, platform=config.LABEL_PLATFORM,
                       horizon=config.HORIZON_DAYS, buckets=args.buckets)

    gate = res["gate_bps"]
    print(f"[ev] 横截面分 → {res['horizon']} 天扣费净收益，"
          f"门槛 {gate} bp/天（≈{gate * 365 / 100:.0f}% 年化）")
    print(f"[ev] 样本：{res['anchors']} 个锚点 / {res['samples']} 条标签")
    if res.get("market"):
        print(f"[ev] 全池基准：净 {res['market']['mean_net_pct']:+.2f}%"
              f" / 超额 {res['market']['mean_excess_pct']:+.2f}%")
    if not res["ok"]:
        print(f"[ev] ⚠ {res['reason']}")

    print("[ev] 分桶期望（已向全池均值收缩）：")
    for st in reversed(res["stats"]):
        mark = "✓" if st["enough"] else "!"
        raw = "—" if st["raw_net_pct"] is None else f"{st['raw_net_pct']:+.2f}%"
        print(f"  {mark} {st['label']:<2} n={st['n']:<3} 独立≈{st['effective']:<3} "
              f"实测 {raw:>7} → 收缩后 {st['mean_net_pct']:+.2f}%  = {st['bps_day']:+.1f} bp/天")

    sig = res["signal"]
    icon = "✓" if sig["ok"] else "✗"
    spread = "—" if sig["spread_bps"] is None else f"{sig['spread_bps']:+.1f}"
    print(f"[ev] 信号方向 {icon} 便宜−贵 = {spread} bp/天｜{sig['note']}")

    if not res["rows"]:
        print("[ev] 今日无可排序的标的（横截面为空）")
        return 0

    order = "期望" if sig["ok"] else "分数"
    print(f"[ev] 今日排序（按{order}）：")
    for i, r in enumerate(res["rows"][:args.top], 1):
        c = r.get("cost")
        # 小件是 ¥2.4 这种量级，四舍五入到元会全显示成「¥2」，看起来像同一个价
        cost = "—" if not c else (f"¥{c:,.2f}" if c < 10 else f"¥{c:,.0f}")
        score = "—" if r["score"] is None else f"{r['score']:.1f}"
        print(f"  {i:>2}. {r['name']}  {cost:>8}  分 {score:>5}  {r['bucket_label']}  "
              f"{ev.verdict(r['bps_day'], gate, r['enough'])}")

    vc = res.get("verdict_counts") or {}
    print(f"[ev] 结论：够门槛 {vc.get('pass', 0)} 个 / 不值得 {vc.get('fail', 0)} 个 / "
          f"样本不足 {vc.get('unknown', 0)} 个")
    return 0


def cmd_buff_check(args) -> int:
    """只验 BUFF Cookie 能不能取到数，返回码就是结论。

    不能拿 --fetch 干这个：采集全挂它也 return 0（收尾是
    analyze_and_report），CI 会显示绿勾而 Cookie 其实是坏的 ——
    绿色但错误比没有结果更误导，所以单独一个命令、单独的退出码。

    退出码：0 有效 / 3 被要求登录 / 4 池子里没有 goods_id / 1 其它

    注意「没有 Cookie」不在此列：详情接口游客可读，采集本来就不需要它。
    没有 Cookie 只影响「新增标的时解析 ID」，不该让采集自检报错。
    """
    if not config.BUFF_COOKIE:
        print("· 没有 BUFF_COOKIE —— 采集不需要它（详情接口游客可读），继续。")
        print("  它只在回填 goods_id 时必要： python scripts/setup_buff.py")

    # goods_id 回填后是 int（resolve_buff_ids 写数字），回填前可能是 "" / None /
    # 字符串 "0"——统一转 str 再判空，int 直接调 .strip() 会 AttributeError
    items = [i for i in load_watchlist() if str(i.get("buff_goods_id") or "").strip()]
    if not items:
        print("✗ 标的池里一条 buff_goods_id 都没有，BUFF 采集会整批跳过。")
        print("  先回填： python scripts/setup_buff.py --write-env")
        return 4

    import requests

    # 不写库：这是自检，不该在 prices.db 里留下探测痕迹
    probe = items[: max(1, args.limit or 3)]
    print(f"[buff-check] 探测 {len(probe)}/{len(items)} 个标的（不写库）")
    ok, last_err = 0, ""
    with requests.Session() as s:
        s.headers.update(buff.HEADERS)
        for idx, it in enumerate(probe):
            name = it.get("cn_name") or it["market_hash_name"]
            try:
                payload = buff.fetch_one(s, it["buff_goods_id"])
                if payload.get("sell_min") is None:
                    raise buff.BuffError("返回里没有在售价（可能已下架）")
                print(f"  ✓ {name}  ¥{payload['sell_min']:,.2f}")
                ok += 1
            except Exception as e:                     # noqa: BLE001
                last_err = str(e)
                print(f"  ✗ {name}: {e}")
                if "Login Required" in last_err:
                    break                              # 后面必然全挂，不用再试
            if idx < len(probe) - 1:
                from time import sleep
                sleep(config.BUFF_INTERVAL)

    if ok:
        print(f"\n✓ 采集链正常：{ok}/{len(probe)} 个取到了价格")
        if ok < len(probe):
            print(f"  有 {len(probe) - ok} 个失败（{last_err}），不影响结论。")
        return 0
    if "Login Required" in last_err:
        print("\n✗ BUFF 详情接口开始要求登录了（2026-11 时它还是游客可读）。")
        print("  可能是它改了策略，也可能是这台机器的 IP 被风控。")
        print("  先更新 Cookie 再试： python scripts/setup_buff.py --ask --write-env")
        return 3
    print(f"\n? 没取到数据，但错误不是登录问题：{last_err}")
    print("  这多半是网络或风控，换网络/降频率再试，不必重新取 Cookie。")
    return 1


def cmd_backfill_history(args):
    """一次性回补 BUFF 历史日线到快照表（src=buff）。

    数据源：/api/market/goods/price_history/buff/v2（在售最低价，按天）。
    该端点需要有效 Cookie——所以这是一次性/低频动作，不是日常采集环节；
    Cookie 过期时它失败，但不影响每小时的真实采集（info 接口游客可读）。
    写入走 save_snapshot 的 INSERT OR REPLACE，重复跑幂等，不产生脏数据。
    """
    import time as _time

    import requests

    items = load_watchlist()
    targets = [i for i in items if i.get("buff_goods_id")]
    if args.only:
        keys = [k.strip() for k in args.only.split(",") if k.strip()]
        targets = [it for it in targets
                   if any(k in (it.get("market_hash_name") or "")
                          or k in (it.get("cn_name") or "") for k in keys)]
        if not targets:
            print(f"[backfill] --only {args.only!r} 没有匹配到任何标的，退出")
            return 2

    store.init_db()
    with store.connect() as conn:
        store.upsert_items(conn, items)
        rows = store.active_items(conn)
    want = {it.get("market_hash_name") for it in targets}
    rows = [r for r in rows if r["market_hash_name"] in want]
    if not rows:
        print("[backfill] 标的池为空，退出")
        return 2

    print(f"[backfill] {len(rows)} 个标的 × 最近 {args.history_days} 天，"
          f"间隔 {config.BUFF_INTERVAL}s（预计 ~{len(rows) * config.BUFF_INTERVAL / 60:.0f} 分钟）")
    ok = fail = points = 0
    oldest = newest = None
    with requests.Session() as s:
        for idx, row in enumerate(rows):
            gid = row["buff_goods_id"]
            try:
                series = buff.fetch_price_history(s, gid, days=args.history_days)
            except Exception as e:                     # noqa: BLE001
                fail += 1
                print(f"  [backfill] FAIL {row['market_hash_name']} -> {e}")
                if "Login Required" in str(e):
                    print("  [backfill] 历史接口要求登录，Cookie 失效即中止。"
                          "先跑 --buff-check 确认，再更新 Cookie。")
                    break
            else:
                sm = series["sell_min"]
                bm = series["buy_max"]
                sc = series["sell_cnt"]
                with store.connect() as c:
                    # 三条线按时间戳对齐写入（INSERT OR REPLACE 幂等）；
                    # buy_max/sell_cnt 是 2026-12-02 起新增的回补维度——labels
                    # 的出场价与 supply/demand 信号靠它们才有历史样本。
                    for ts, price in sm:
                        snap = {"sell_min": price}
                        hit = next((b for b in bm if abs(
                            (b[0] - ts).total_seconds()) < 43200), None)
                        if hit:
                            snap["buy_max"] = hit[1]
                        hc = next((n for n in sc if abs(
                            (n[0] - ts).total_seconds()) < 43200), None)
                        if hc:
                            snap["sell_cnt"] = hc[1]     # 元组 (ts, count)
                        store.save_snapshot(c, row["id"], "buff",
                                            ts=ts.replace(microsecond=0).isoformat(),
                                            **snap)
                ok += 1
                points += len(sm)
                if sm:
                    oldest = min(oldest, sm[0][0]) if oldest else sm[0][0]
                    newest = max(newest, sm[-1][0]) if newest else sm[-1][0]
                extra = len(bm) + len(sc)
                print(f"  [backfill] OK {row['market_hash_name']}: "
                      f"{len(sm)} 点（buy_max {len(bm)} / sell_cnt {len(sc)}"
                      f"{'，对齐写入' if extra else ''}）")
            if idx < len(rows) - 1:
                _time.sleep(config.BUFF_INTERVAL)
    span = (f"{oldest:%Y-%m-%d} ~ {newest:%Y-%m-%d}" if oldest and newest else "无数据")
    print(f"[backfill] 完成 ok={ok} fail={fail} 共 {points} 点，跨度 {span}")
    return 0 if fail == 0 else 1


def cmd_scalp(args):
    """这笔本金一个月能周转几次、费率吃掉多少、想赚到 X 元每轮要涨多少。"""
    import json
    from pathlib import Path

    quotes = None
    if args.quotes:
        path = Path(args.quotes)
        if not path.exists():
            print(f"✗ 找不到报价文件：{path}")
            print("  报价文件长这样（--scalp 只用 sell_min / buy_max / sell_cnt）：")
            print('  {"quotes": [{"sell_min": 2.67, "buy_max": 2.2, "sell_cnt": 45}]}')
            return 2
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            print(f"✗ 报价文件不是合法 JSON：{path}（{e}）")
            return 2
        quotes = raw.get("quotes") if isinstance(raw, dict) else raw
        if not isinstance(quotes, list):
            print("✗ 报价文件里没有 quotes 列表，也没有直接给数组")
            return 2

    try:
        p = scalp.plan(float(args.capital), platform=args.platform, quotes=quotes)
    except ValueError as e:
        print(f"✗ {e}")
        print("  本金为 0 或负数时，收益率没有定义，算出来的每个数都是假的。")
        return 2
    cap = p["capital"]
    fee, wd = p["fee_rate"], p["withdraw_rate"]

    print(f"[scalp] ¥{cap:,.0f} 在 {args.platform}：最多 {p['cycles_max']} 轮，"
          f"按每轮留 {scalp.SETTLE_DAYS} 天成交算 {p['cycles']} 轮 / {p['days']} 天")
    wd_txt = f"提现 {wd * 100:.1f}%（只收一次）" if wd > 0 else "不扣提现（该渠道余额不可提现）"
    print(f"[scalp] 价格原地不动 → ¥{p['zero_move_value']:,.2f}"
          f"（{p['zero_move_pct']:+.2f}%）= 卖出费 {fee * 100:.1f}%×{p['cycles']}"
          f" + {wd_txt}")
    if args.platform == "steam":
        print("[scalp] 注意：Steam 余额不能提现，这里赚到的是「购买力」，不是现金；"
              "要变现得再卖出一次，那一次又有 15%")
    print(f"[scalp] 回本要价格累计涨 {p['break_even_rise_pct']:.2f}%"
          f"（若 {p['cycles_max']} 轮全占满则 {p['ideal_break_even_rise_pct']:.2f}%）")

    print("[scalp] 想拿到多少 → 每轮价格平均要涨：")
    for r in p["rows"]:
        need = "—" if r["cycle_rise_pct"] is None else f"{r['cycle_rise_pct']:.2f}%"
        print(f"  {r['target_pct']:>+6.1f}% → ¥{r['target_value']:>8,.2f}   每轮 {need}")

    sp = p["spread"]
    if sp["n"]:
        print(f"[scalp] 买得起的 {sp['n']} 个标的实测：买一卖一价差中位 "
              f"{sp['median']:.1f}%（{sp['best']:.1f}%~{sp['worst']:.1f}%），"
              f"排在你前面的卖家中位 {sp['queue_median']} 个（最多 {sp['queue_max']}）")
        if sp.get("over_mid") is not None:
            print(f"[scalp] 卖一比中间价贵 {sp['over_mid']:.1f}%（中位）：这是买入当场"
                  f"就支付掉的半个价差，回到中间价要先涨这么多")
        print(f"[scalp] 若每轮都靠砸买一价出场 → ¥{p['exit_at_bid_value']:,.2f}"
              f"（这是下限，不是悲观假设）")
    else:
        print("[scalp] 没给真实报价（--quotes），价差那一段留空；"
              "费率与周转次数不受影响")

    print("[scalp] 涨不涨这一段本模块不给数：零漂移下期望已经是 "
          f"{p['zero_move_pct']:+.2f}%，要它转正必须靠真实涨幅，"
          "而涨幅需要 84 天标签才可估（见 --ev / --maintain）")
    return 0


def cmd_rental(args):
    """租赁底仓：真实年化多少、网传的 40-60% 错在哪、池内哪些适合出租。"""
    params = dict(rate_pct=rental.DAILY_RATE_PCT, occupancy=rental.OCCUPANCY,
                  fee=rental.PLATFORM_FEE)
    apr = rental.annualized_pct(**params)
    naive = rental.naive_annualized_pct(params["rate_pct"])
    print(f"[rental] 参数：日租金率 {params['rate_pct']:.2f}%｜出租率 "
          f"{params['occupancy'] * 100:.0f}%｜平台分成 {params['fee'] * 100:.0f}%"
          f"（环境变量 RENT_DAILY_RATE_PCT / RENT_OCCUPANCY / RENT_PLATFORM_FEE 可覆盖）")
    print(f"[rental] 真实年化 ≈ {apr:.2f}%；网传算法（日租金率 × 365）给 "
          f"{naive:.2f}%，它隐含出租率 100%、分成 0%——差的就是这两项")
    cmp_ev_bps = None
    with store.connect() as conn:
        items = store.active_items(conn)
        try:
            ev_res = ev.build(conn, src=config.LABEL_SRC,
                              platform=config.LABEL_PLATFORM,
                              horizon=config.HORIZON_DAYS, items=items)
            st = ev_res.get("stats") or []
            # 跑满锚点才用门槛值（那是历史验证过的期望）；没跑满时用便宜桶的
            # 参考值，并在对照结论里注明样本不足。
            cmp_ev_bps = ev.GATE_BPS if ev_res.get("ok") else (st[-1]["bps_day"] if st else None)
        except Exception as e:                           # noqa: BLE001
            print(f"[rental] 波段期望读不出来（{e}），只对比出租一侧")
        rk = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                    platform=config.LABEL_PLATFORM, items=items)
    cmp_res = rental.rent_vs_ev(apr, cmp_ev_bps, days=config.HORIZON_DAYS)
    if cmp_ev_bps is None:
        print(f"[rental] 同尺度对照（{cmp_res['days']} 天）：出租 "
              f"{cmp_res['rent_pct']:.2f}%｜波段期望暂无样本（需采集满 6 个锚点）")
    else:
        print(f"[rental] 同尺度对照（{cmp_res['days']} 天）：出租 {cmp_res['rent_pct']:.2f}%"
              f"｜波段期望 {cmp_res['ev_pct']:.2f}% → {cmp_res['note']}")

    rows = rk.get("rows") or []
    if not rows:
        print("[rental] 库内还没有可用报价，池内逐标的出租账等采集跑起来后自动出现；"
              "上面的年化口径不依赖数据")
        return 0
    smallcap.annotate(rows)
    plan_rows = rental.plan(rows, horizon=config.HORIZON_DAYS, **params)
    print(f"[rental] 池内 {plan_rows['n']} 个标的的出租账（按当日卖一价计）：")
    for r in plan_rows["rows"]:
        if r["daily_rent"] is None:
            continue
        g = r["grade"] or "波动未知"
        # 日租用三位小数：¥2 的箱子日租 0.002 元，两位会显示成 ¥0.00，
        # 看起来像「租不到钱」，实际数字是对的
        print(f"  {r['name']:<24} ¥{r['price']:>9,.2f}｜日租 ¥{r['daily_rent']:.3f}"
              f"｜30 天到手 ¥{r['monthly_income']:.2f}｜{g}")
    return 0


def cmd_events(args):
    """事件日历：已核实的事件清单 + 库里有价格时的 14 天窗口实证。"""
    try:
        events = eventcal.load_events()
    except ValueError as e:
        print(f"✗ 事件文件有问题：{e}")
        return 2
    if not events:
        print(f"[events] {config.EVENTS_PATH} 不存在。日历空着不是故障——"
              "Valve 不预告内容，本来就没有「未来的事件」可填；"
              "要记录新事件就往 events.json 里加一条（date/type/name/note 带来源）")
        return 0
    with store.connect() as conn:
        res = eventcal.build(conn, events, after_days=eventcal.DEFAULT_AFTER_DAYS)
    ad = res["after_days"]
    print(f"[events] 事件 {len(res['rows'])} 条｜实证窗口 {ad} 天｜"
          f"锚点=事件日之后第一个采样点，窗口不足按右删失处理、不填充")
    for r in res["rows"]:
        when = (f"已过 {-r['days']} 天" if r["days"] < 0 else
                (f"就是今天" if r["days"] == 0 else f"{r['days']} 天后"))
        scope = f"｜关联 {'、'.join(r['matched_items'])}" if r["matched_items"] else ""
        print(f"  {r['date']} [{r['type_cn']}] {r['name']}｜{when}{scope}")
        ev = r["evidence"]
        if ev["n"]:
            rets = "、".join(f"{x:+.1f}%" for x in r["returns"])
            print(f"      实证：n={ev['n']}（删失 {ev['censored']}）"
                  f" 中位 {ev['median_pct']:+.2f}% 均值 {ev['mean_pct']:+.2f}%"
                  f" 范围 [{ev['min_pct']:+.2f}%, {ev['max_pct']:+.2f}%]"
                  f"｜逐事件 {rets}｜{ev['note']}")
        else:
            print(f"      实证：{ev['note']}")
        if r["note"]:
            print(f"      （{r['note']}）")
    future = [r for r in res["rows"] if r["days"] >= 0]
    if not future:
        print("[events] 未来事件：无。这不是缺陷——Valve 不预告内容，"
              "日历的可预告事件几乎恒为零；模块的价值是把已发生的事件"
              "变成实证，事件发生时数据会自己撞见它")
    return 0


def cmd_maintain(args):
    """长期运行体检：默认只看不删。

    回答三个问题——现在多大、长得多快、还有几个月撞上 GitHub 的 100 MB 上限。
    这三个数决定了这套免费方案还能撑多久；没有它们，「会不会哪天突然挂」
    就只能靠猜。真删数据必须显式 --apply，且删除前一定先试算。
    """
    store.init_db()
    size = store.db_size_mb()
    with store.connect() as conn:
        st = store.snapshot_stats(conn)
        health_rows = conn.execute("SELECT COUNT(*) FROM source_health").fetchone()[0]
        # EV 能不能出结论只取决于锚点数（14 天一个、不重叠），
        # 所以把它和体积一起报：这两件事分别回答「还能跑多久」和「什么时候能算」。
        lab = conn.execute(
            """SELECT COUNT(*) AS n, COUNT(DISTINCT asof_ts) AS anchors,
                      MIN(asof_ts) AS a, MAX(asof_ts) AS b
               FROM labels WHERE horizon_days = ?""",
            (config.HORIZON_DAYS,)).fetchone()
        res = None
        if args.prune_days:
            res = store.prune_snapshots(conn, args.prune_days, dry_run=not args.apply)

    print(f"[maintain] 库体积 {size} MB"
          f"（告警线 {config.DB_WARN_MB:.0f} MB，GitHub 单文件硬上限 100 MB）")
    print(f"[maintain] 标的 {st['items']} 个 / 快照 {st['rows']} 行 / 健康日志 {health_rows} 行")

    growth = 0.0
    if st["rows"] and st["oldest"] and st["newest"]:
        span = (datetime.fromisoformat(st["newest"])
                - datetime.fromisoformat(st["oldest"])).total_seconds() / 86400
        span = max(1.0, span)
        rows_per_day = st["rows"] / span
        bytes_per_row = size * 1024 * 1024 / st["rows"]
        growth = rows_per_day * 365 * bytes_per_row / 1024 / 1024
        print(f"[maintain] 跨度 {st['oldest'][:16]} → {st['newest'][:16]}"
              f"（{span:.1f} 天，{rows_per_day:.0f} 行/天）")
        print(f"[maintain] 按当前速度约 {growth:.0f} MB/年（体积÷行数含索引，偏高估）")
        if growth > 0:
            left = max(0.0, (100 - size) / (growth / 12))
            print(f"[maintain] 距 100 MB 上限约 {left:.1f} 个月"
                  f"——{'够用' if left >= 12 else '该迁移了（README「长期可用性」）'}")
    else:
        print("[maintain] 库里还没有快照，增速未知（先让 collect 跑起来才有数）")

    # EV 的可用时间由标签锚点数决定，和库体积是两回事，一起报省得再查一遍
    if lab["n"]:
        need = max(0, ev.MIN_ANCHORS - lab["anchors"])
        tail = (f"，还差 {need} 个 ≈ {need * config.HORIZON_DAYS} 天"
                if need else "，已够格出结论")
        print(f"[maintain] EV 标签 {lab['n']} 条 / 锚点 {lab['anchors']}/{ev.MIN_ANCHORS}"
              f"（{lab['a'][:10]} → {lab['b'][:10]}）{tail}")
    else:
        print(f"[maintain] EV 标签 0 条（采集满 {config.HORIZON_DAYS} 天后开始出，"
              f"要 {ev.MIN_ANCHORS} 个锚点才够结论）")

    if res:
        verb = "将删除" if res["dry_run"] else "已删除"
        detail = "、".join(f"{k} {v} 行" for k, v in res["rows"].items())
        print(f"[maintain] {verb} ts < {res['cutoff'][:16]} 的数据：{detail}")
        if res["dry_run"]:
            print(f"[maintain] 以上是试算。确认无误后加 --apply 真删，"
                  f"删完再跑 --vacuum 回收空间")
        else:
            store.vacuum()
            print(f"[maintain] VACUUM 完成，现在 {store.db_size_mb()} MB")

    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="CS 饰品价格监控（自用）")
    p.add_argument("--fetch", action="store_true", help="真实采集后分析")
    p.add_argument("--only", default=None, metavar="名称1,名称2",
                   help="--fetch 用：只采名称含这些子串的标的（watch 高频采集用）")
    p.add_argument("--selftest", action="store_true", help="离线合成数据跑通全链路")
    p.add_argument("--report-only", action="store_true", help="只重新生成看板")
    p.add_argument("--dataset", action="store_true",
                   help="导特征面板 + 跑数据质量闸门（落盘 data/dataset_*.csv）")
    p.add_argument("--rank", action="store_true",
                   help="当日横截面排序：池子里谁相对最便宜")
    p.add_argument("--scalp", action="store_true",
                   help="本金一个月能周转几次、费率吃多少、想赚到 X 元每轮要涨多少")
    p.add_argument("--capital", type=float, default=100.0, metavar="元",
                   help="--scalp 用：本金（默认 100）")
    p.add_argument("--platform", default="buff",
                   choices=["buff", "uu", "c5", "igxe", "steam"],
                   help="--scalp 用：按哪个平台的费率算（默认 buff）")
    p.add_argument("--quotes", default=None, metavar="JSON",
                   help="--scalp 用：真实报价文件，用来算买一卖一价差分布")
    p.add_argument("--ev", action="store_true",
                   help="统一期望值排序：把「便宜」换算成 bp/天，含 15% 年化门槛")
    p.add_argument("--rental", action="store_true",
                   help="租赁底仓：真实年化、网传数字错在哪、池内哪些适合出租")
    p.add_argument("--events", action="store_true",
                   help="事件日历：已核实的事件清单 + 事件后 14 天窗口实证")
    p.add_argument("--buckets", type=int, default=3,
                   help="EV 分桶数（默认 3：贵/中间/便宜）")
    p.add_argument("--budget", type=float, default=None, metavar="元",
                   help="只排买得起的标的（配合 --rank），并算回本门槛与一注盈亏")
    p.add_argument("--alert-test", action="store_true",
                   help="给已配置的推送渠道各发一条测试消息")
    p.add_argument("--push-up", action="store_true",
                   help="涨幅雷达：按闸门推送（9 点后、每天一条、48h 冷却）")
    p.add_argument("--up-preview", action="store_true",
                   help="打印雷达消息全文，不发送")
    p.add_argument("--up-force", action="store_true",
                   help="--push-up 用：忽略「今天已推」立即发一次")
    p.add_argument("--ai-test", action="store_true",
                   help="AI 链路自检：provider/model/延迟")
    p.add_argument("--top", type=int, default=5, help="--rank 详细展示前 N 个")
    p.add_argument("--sources", default="steam,buff", help="逗号分隔，默认 steam,buff")
    p.add_argument("--limit", type=int, default=0, help="只取前 N 个标的（调试用）")
    p.add_argument("--steam-limit", type=int, default=0,
                   help="Steam 单独限流：只采前 N 个核心标的；0=完全跳过 Steam（其余只走 BUFF）")
    p.add_argument("--db", default=None, help="覆盖数据库路径")
    p.add_argument("--vacuum", action="store_true", help="压缩数据库")
    p.add_argument("--maintain", action="store_true",
                   help="长期运行体检：体积 / 时间跨度 / 年增速，默认不动任何数据")
    p.add_argument("--buff-check", action="store_true",
                   help="只验 BUFF Cookie：探 3 个标的，退出码即结论（0 有效 / 3 失效）")
    p.add_argument("--backfill-history", action="store_true",
                   help="一次性回补 BUFF 历史日线（需有效 Cookie，K线/60日位置立刻可用）")
    p.add_argument("--history-days", type=int, default=365, metavar="天",
                   help="--backfill-history 用：回补最近 N 天（默认 365）")
    p.add_argument("--prune-days", type=int, default=0, metavar="天",
                   help="配合 --maintain：试算删掉 N 天前的快照（还要 --apply 才真删）")
    p.add_argument("--apply", action="store_true",
                   help="配合 --prune-days：确认执行删除，随后自动 VACUUM")
    p.add_argument("--buy", nargs=2, metavar=("标的", "买入价"),
                   help="记买入持仓：--buy \"科林斯遗产\" 6.50")
    p.add_argument("--buy-qty", type=int, default=1, help="--buy 的数量")
    p.add_argument("--buy-platform", default="buff", help="--buy 的平台（费率来源）")
    p.add_argument("--sell", nargs=2, metavar=("标的", "卖出价"),
                   help="卖出落账：--sell \"科林斯遗产\" 7.20（关闭持仓、记净盈亏）")
    p.add_argument("--sell-platform", default="buff",
                   help="--sell 的平仓平台（费率来源，默认 buff）")
    p.add_argument("--favorite", metavar="标的",
                   help="加收藏：--favorite \"科林斯遗产\"（看板自选分析默认展开）")
    p.add_argument("--unfavorite", metavar="标的",
                   help="取消收藏：--unfavorite \"科林斯遗产\"")
    p.add_argument("--analyze-item", metavar="饰品名",
                   help="单标的深析页：--analyze-item 科林斯遗产"
                         "（池外任意饰品自动解析+采集，生成 docs/item/ 深析页）")
    args = p.parse_args(argv)

    args.sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    if args.db:
        config.DB_PATH = Path(args.db)

    if args.vacuum:
        store.vacuum()
        print(f"[vacuum] 完成，当前 {store.db_size_mb()} MB")
        return 0
    if args.favorite:
        return cmd_favorite(args)
    if args.unfavorite:
        return cmd_unfavorite(args)
    if args.analyze_item:
        return cmd_analyze_item(args)
    if args.buy:
        return cmd_buy(args)
    if args.sell:
        return cmd_sell(args)
    if args.buff_check:
        return cmd_buff_check(args)
    if args.backfill_history:
        return cmd_backfill_history(args)
    if args.maintain:
        return cmd_maintain(args)
    if args.selftest:
        return cmd_selftest(args)
    if args.report_only:
        return cmd_report(args)
    if args.up_preview:
        return cmd_up_preview(args)
    if args.push_up:
        return cmd_push_up(args)
    if args.ai_test:
        return cmd_ai_test(args)
    if args.alert_test:
        return cmd_alert_test(args)
    if args.dataset:
        return cmd_dataset(args)
    if args.rank:
        return cmd_rank(args)
    if args.scalp:
        return cmd_scalp(args)
    if args.ev:
        return cmd_ev(args)
    if args.rental:
        return cmd_rental(args)
    if args.events:
        return cmd_events(args)
    if args.fetch:
        return cmd_fetch(args)

    p.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
