"""入口：采集 / 自测 / 出报告。"""
import argparse
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, cross_section, dataset, indicators, notify, report, rules, store
from .cross_section import DEFAULT_WEIGHTS, SIGNAL_CN
from .forecast import labels as labelmod
from .rules import Signal
from .sources import buff, generic, steam, uu


# ---------------------------------------------------------------- 标的池
def load_watchlist():
    data = json.loads(config.WATCHLIST_PATH.read_text(encoding="utf-8"))
    items = data.get("items", data if isinstance(data, list) else [])
    for it in items:
        it.setdefault("cn_name", None)
        it.setdefault("buff_goods_id", None)
        it.setdefault("uu_template_id", None)
        it.setdefault("category", None)
    return items


# ---------------------------------------------------------------- 采集
def cmd_fetch(args):
    items = load_watchlist()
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

    if args.limit:
        rows = rows[: args.limit]

    print(f"[fetch] 标的 {len(rows)} 个，源: {args.sources}")

    # platforms.json 里已启用的第三方平台，按 key 索引
    extra = {p["key"]: p for p in generic.load_platforms() if p.get("enabled")}
    if extra:
        print(f"[fetch] 已启用的扩展平台: {sorted(extra)}")

    total_ok = total_fail = 0

    def on_item(item, payload):
        src = payload.pop("_src", "steam")
        clean = {k: v for k, v in payload.items() if k in store.SNAPSHOT_FIELDS}
        # 未知字段要吵，不能静默丢——之前 median 就是这样被白采了几个月
        dropped = sorted(k for k in payload if k not in store.SNAPSHOT_FIELDS)
        if dropped:
            print(f"[warn] {src} 返回了未登记字段 {dropped}，已丢弃（如需要请加进 SNAPSHOT_FIELDS）")
        with store.connect() as c:
            store.save_snapshot(c, item["id"], src, **clean)

    def on_health(src, ok, fail, code, ms, msg):
        with store.connect() as c:
            store.log_health(c, src, ok, fail, code, ms, msg)
        print(f"[health] {src}: ok={ok} fail={fail} {ms}ms")

    for name in args.sources:
        if name == "steam":
            # Steam 20 次/分、1000 次/天，是全链路最贵的一环，
            # 因此单独限流：只采最核心的前 N 个，其余交给 BUFF。
            target = rows[: args.steam_limit] if args.steam_limit else rows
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
        total_ok += ok
        total_fail += fail

    # 全挂 → 推一条"采集器故障"，否则数据断了你可能一周后才发现
    if total_ok == 0 and total_fail > 0:
        with store.connect() as conn:
            notify.send([Signal("source_down", "strong",
                                f"全部数据源采集失败（{total_fail} 次），请检查 Cookie/网络")],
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
        lab_n = store.label_count(conn, config.HORIZON_DAYS)
        excess_ok = conn.execute(
            "SELECT COUNT(*) c FROM labels WHERE ret_excess IS NOT NULL"
        ).fetchone()["c"]

    html = (config.DOCS_DIR / "index.html").read_text(encoding="utf-8")
    with store.connect() as conn:
        rk = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                    platform=config.LABEL_PLATFORM)
        schema_version = max(store.applied_versions(conn))
        has_alert_log = conn.execute(
            "SELECT COUNT(*) c FROM sqlite_master WHERE type='table' AND name='alert_log'"
        ).fetchone()["c"] == 1
    has_rank = "今日横截面" in html and "rk-score" in html and rk["pool"] > 0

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
              "arb_spread"}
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
    # 合成数据有 60 天 BUFF 报价，14 天窗口下至少产出几个已完成窗口。
    # 一条都没有说明标签链路断了——而标签断了，后面的预测全是空转。
    if lab_n == 0:
        print("[assert] ✗ 标签未生成，检查 LABEL_SRC 是否与该源数据匹配")
        return 2
    print("[assert] ✓ 全部规则按预期命中，标签已生成")
    return rc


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


def cmd_rank(args):
    """当日横截面：同一个时点上，池子里谁相对最便宜。"""
    with store.connect() as conn:
        res = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                     platform=config.LABEL_PLATFORM)

    if not res["rows"]:
        print("[rank] 池内没有可比较的报价。横截面需要同一时点上至少 2 个标的的"
              "卖一价与买一价；当前库里没有满足条件的数据。")
        return 2

    when = res["asof"][:16].replace("T", " ")
    fallback = f"（{res['fallback_from']} 无数据，已退回 {res['src']}）" \
        if res.get("fallback_from") else ""
    print(f"[rank] 截面时点 {when} UTC｜池 {res['pool']} 个｜源 {res['src']}{fallback}")
    if res["excluded"]:
        who = "、".join(x["name"] for x in res["excluded"][:5])
        print(f"[rank] 已排除 {len(res['excluded'])} 个（报价超 48h 或无有效价）：{who}")
    if res["degenerate"]:
        names = "、".join(f"{SIGNAL_CN[k]}（{k}）" for k in res["degenerate"])
        print(f"[rank] 今日无区分力：{names}——全池取值几乎相同，对排序没有贡献")
    print()

    limit = args.top or 5
    for r in res["rows"][:limit]:
        for line in _fmt_row(r, detail=True):
            print(line)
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


def main(argv=None):
    p = argparse.ArgumentParser(description="CS 饰品价格监控（自用）")
    p.add_argument("--fetch", action="store_true", help="真实采集后分析")
    p.add_argument("--selftest", action="store_true", help="离线合成数据跑通全链路")
    p.add_argument("--report-only", action="store_true", help="只重新生成看板")
    p.add_argument("--dataset", action="store_true",
                   help="导特征面板 + 跑数据质量闸门（落盘 data/dataset_*.csv）")
    p.add_argument("--rank", action="store_true",
                   help="当日横截面排序：池子里谁相对最便宜")
    p.add_argument("--alert-test", action="store_true",
                   help="给已配置的推送渠道各发一条测试消息")
    p.add_argument("--top", type=int, default=5, help="--rank 详细展示前 N 个")
    p.add_argument("--sources", default="steam,buff", help="逗号分隔，默认 steam,buff")
    p.add_argument("--limit", type=int, default=0, help="只取前 N 个标的（调试用）")
    p.add_argument("--steam-limit", type=int, default=0,
                   help="Steam 单独限流：只采前 N 个核心标的，其余只走 BUFF")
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
    if args.alert_test:
        return cmd_alert_test(args)
    if args.dataset:
        return cmd_dataset(args)
    if args.rank:
        return cmd_rank(args)
    if args.fetch:
        return cmd_fetch(args)

    p.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
