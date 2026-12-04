"""生成单文件静态看板（docs/index.html），不依赖任何前端框架或 CDN。

排版顺序是给手机定的：结论 → 需要立刻知道的信号 → 详情表。
桌面端宽屏一眼能看六列，手机上不行——七列的表在 390px 宽度里
只能显示前两列，剩下的要靠横滑，而横滑这件事在手机上是不会发生的。
所以窄屏把每行改成一张卡，字段名用 data-label 顶在左边，
同时把表格里的第一列（标的）提成卡片标题。
"""
import html
from datetime import datetime, timezone
from pathlib import Path

from . import (compare, config, cross_section, eventcal, ev, fees, icons,
               indicators, intel, rental, smallcap, store)

LEVEL_CN = {"strong": "强", "notice": "提示", "watch": "观察"}


def _spark(prices, w=110, h=28):
    if len(prices) < 2:
        return ""
    lo, hi = min(prices), max(prices)
    rng = (hi - lo) or 1.0
    step = w / (len(prices) - 1)
    pts = " ".join(
        f"{i * step:.1f},{h - (p - lo) / rng * (h - 4) - 2:.1f}"
        for i, p in enumerate(prices)
    )
    up = prices[-1] >= prices[0]
    color = "#d9480f" if up else "#2f9e44"   # 中式配色：涨红跌绿
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
            f'preserveAspectRatio="none" aria-label="60 日走势">'
            f'<polyline points="{pts}" fill="none" stroke="{color}" '
            f'stroke-width="1.6" stroke-linejoin="round"/></svg>')


def _cls(x):
    if x is None:
        return "flat"
    return "up" if x > 0 else ("down" if x < 0 else "flat")


def _fmt(x, suffix="%"):
    if x is None:
        return "—"
    return f"{x:+.1f}{suffix}"


def _esc(x) -> str:
    return html.escape("" if x is None else str(x))


def _td(label: str, value: str, cls: str = "") -> str:
    """带字段名的单元格。窄屏下 label 会显示在数值左边。"""
    c = f' class="{cls}"' if cls else ""
    return f'<td{c} data-label="{_esc(label)}">{value}</td>'


def _age(hours: float | None) -> str:
    if hours is None:
        return "未知"
    if hours < 1 / 60:
        return "刚刚"
    if hours < 1:
        return f"{hours * 60:.0f} 分钟前"
    if hours < 48:
        return f"{hours:.1f} 小时前"
    return f"{hours / 24:.1f} 天前"


def _sig_row(s) -> str:
    level = s["level"] if s["level"] in LEVEL_CN else "watch"
    when = s["ts"][5:16].replace("T", " ")
    return (f"<li><span class='lv {level}'>{LEVEL_CN[level]}</span>"
            f"<span class='stime'>{when}</span>"
            f"{html.escape(s['message'])}</li>")


def _arb_state(r) -> tuple[str, str]:
    """跨平台结论的可信度标签。顺序不能反：先看报价新不新鲜，再看价差够不够。"""
    if not r["fresh"]:
        return "stale", "报价过期"
    if r["realizable"]:
        return "yes", "可考虑"
    return "no", "不足阈值"


def _arb_table(rows, limit: int = 10) -> str:
    if not rows:
        return ("<p class='muted empty'>暂无可比较的标的。跨平台价差需要同一标的"
                "在两个及以上平台都有报价；只配了 Steam 时这里会一直是空的。</p>")
    trs = []
    for r in rows[:limit]:
        cls, label = _arb_state(r)
        swap = r.get("swap")
        swap_cell = (f"{swap['discount'] * 100:.1f} 折" if swap else "—")
        swap_cls = "arb-ok" if (swap and swap["is_deal"]) else "muted"
        trs.append(f"""
        <tr class="{('arb-yes' if cls == 'yes' else '')}">
          <td class="name" data-label="">{html.escape(r['name'])}
            <span class="sub">{html.escape(r['category'] or '')} · {'/'.join(r['platforms'])}</span></td>
          <td class="route" data-label="买入 → 卖出">{html.escape(fees.label(r['buy_src']))} ¥{r['buy_price']:,.2f}
            <span class="arrow">→</span>{html.escape(fees.label(r['sell_src']))} ¥{r['sell_price']:,.2f}</td>
          {_td("名义价差", f"{r['gross_pct']:+.1f}%", "num muted")}
          {_td("扣费后", f"{r['net_pct']:+.1f}%",
               "num " + ("arb-ok" if r['realizable'] else ("arb-bad" if r['net_pct'] < 0 else "")))}
          {_td("费损", f"−{r['fee_drag']:.1f}pt", "num muted")}
          {_td("挂刀", swap_cell, f"num {swap_cls}")}
          {_td("结论", f'<span class="tag {cls}">{label}</span>', "")}
        </tr>""")
    return f"""
  <div class="tw"><table>
    <thead><tr><th scope="col">标的</th><th scope="col">买入 → 卖出</th><th scope="col" class="num">名义价差</th>
    <th scope="col" class="num">扣费后</th><th scope="col" class="num">费损</th><th scope="col" class="num">挂刀</th><th scope="col">结论</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>
  <p class="hint">「名义价差」是两个挂单价直接相减，看着漂亮但没有意义；
  「扣费后」才是买入成本与卖出净收入之差。费损 = 两者相差的百分点。
  「挂刀」= 买入成本 ÷ Steam 卖出后实得余额，数字越小越划算。</p>"""


# 摩擦的出场假设是全局口径，不随横截面有无数据而消失：
# 没有数据时读者照样要知道「6 个点的摩擦是怎么算出来的」，否则等数据
# 第一次出现时这句最关键的话反而第一次才被读到。
FRICTION_NOTE = (
  '<p class="hint">摩擦口径：本页所有「摩擦」（买卖价差 + 双边手续费）都按'
  '<b>「买入付卖一价、当场按买一价成交」</b>算，即砸盘出场，是保底口径；'
  '若能挂单等到买家，单程只剩费率 1.5%，门槛降到约 1.5%——但同时排在你前面的卖家'
  '也有几十个，卖不卖得掉是另一个问题。</p>')


def _rank_table(res, limit: int = 12) -> str:
    """当日横截面。分数是相对便宜程度，不是收益预测——标题与提示都要写清。"""
    if not res.get("rows"):
        return ("<p class='muted empty'>暂无可比较的报价。横截面需要同一时点上至少"
                "两个标的的卖一价与买一价；库里没有满足条件的数据时这里为空。</p>"
                + FRICTION_NOTE)
    trs = []
    for r in res["rows"][:limit]:
        raw = r["raw"]
        share = "—" if raw["value"] is None else f"{(1 - raw['value']) * 100:.0f}%"
        peer = "—" if raw["peer"] is None else f"{-raw['peer'] * 100:+.1f}%"
        dem = "—" if raw["demand"] is None else f"{raw['demand']:.2f}"
        fr = "—" if r["friction_pct"] is None else f"{r['friction_pct']:.2f}pt"
        # 流动性评分（从 raw 的 sell_cnt/buy_cnt 算）
        sc = raw.get("sell_cnt") or 0
        bc = raw.get("buy_cnt") or 0
        if sc < 10:
            liq_txt = f"{sc}/{bc} 极低"
        elif sc < 50 or bc < 10:
            liq_txt = f"{sc}/{bc} 偏低"
        else:
            liq_txt = f"{sc}/{bc} 充足"
        tags = "".join(f"<span class='tag warn'>{html.escape(t)}</span> " for t in r["flags"])
        trs.append(f"""
        <tr class="{'rk-top' if r['rank'] <= 3 else ''}">
          {_td("#", str(r['rank']), 'num rk-n')}
          <td class="name" data-label="">
            <span class="rkno">#{r['rank']}</span>{html.escape(r['name'])}
            <span class="sub">{html.escape(r['category'] or '')}</span></td>
          {_td("综合分", f"{r['score']:.1f}", 'num rk-score')}
          {_td("现价", f"¥{r['px']:,.2f}", 'num')}
          {_td("60 日分位", share, 'num')}
          {_td("相对板块", peer, 'num')}
          {_td("买/卖", dem, 'num')}
          {_td("摩擦", fr, 'num')}
          {_td("流动性", liq_txt, 'num')}
          {_td("标记", tags or '<span class="muted">—</span>', '')}
        </tr>""")
    deg = ""
    if res.get("degenerate"):
        names = "、".join(cross_section.SIGNAL_CN[k] for k in res["degenerate"])
        deg = f"<br>今日无区分力、已退出加权的信号：{html.escape(names)}（全池取值几乎相同）。"
    exc = ""
    if res.get("excluded"):
        exc = f"<br>已排除 {len(res['excluded'])} 个报价超时或无比价的标的。"
    return f"""
  <div class="tw"><table>
    <thead><tr><th scope="col" class="num">#</th><th scope="col">标的</th><th scope="col" class="num">综合分</th>
    <th scope="col" class="num">现价</th><th scope="col" class="num">60 日分位</th><th scope="col" class="num">相对板块</th>
    <th scope="col" class="num">买/卖</th><th scope="col" class="num">摩擦</th>
    <th scope="col" class="num">流动性</th><th scope="col">标记</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>
  <p class="hint">「综合分」= 六个信号在池内的等权百分位：自身估值分位（越低越好）、
  板块内相对（比同板块多跌多少）、买盘压力（求购/在售）、挂单收缩、跨平台折价、低摩擦。
  等权是刻意的——一个时点几十条观测拟合不出可信权重，等权至少让每一分都能追到来源。
  <br><b>这是同一时点的相对便宜程度，不是涨跌预测。</b>价格便宜可以更便宜；
  「摩擦」那一列（买卖价差 + 双边手续费）才是真正的门槛，价格不涨过这个数，买了就是亏。
  {deg}{exc}</p>""" + FRICTION_NOTE


def _positions_section(conn) -> str:
    """持仓账本（#positions）：未平仓持仓的浮动盈亏 + 已平仓的已实现盈亏。

    数据来自 positions（买入录入）与 realized_trades（卖出落账）。
    浮动盈亏用最近一轮采集价；已实现盈亏扣双边手续费（fees 口径）。
    没有任何持仓时如实说「还没有记录」——不造假数字。
    """
    from . import store

    def _pct1(x):
        return f"{x * 100:+.1f}%" if x is not None else "—"

    out = []
    opens = []
    for p in store.positions(conn):
        it = conn.execute("SELECT cn_name FROM items WHERE id = ?",
                          (p["item_id"],)).fetchone()
        st = indicators.compute(conn, p["item_id"])
        last = st["last"] if st else None
        unpnl = (last / p["buy_price"] - 1) if (last and p["buy_price"]) else None
        opens.append((it["cn_name"] if it else "?", p, last, unpnl))
    if opens:
        rows = "".join(
            f"<tr><td data-label='标的'>{html.escape(nm)}</td>"
            f"<td data-label='成本'>¥{p['buy_price']:.2f}</td>"
            f"<td data-label='现价'>¥{last:.2f}</td>"
            f"<td data-label='浮动盈亏'>{_pct1(unpnl)}</td>"
            f"<td data-label='冷却至'>{(p['trade_lock_until'] or '—')[:10]}</td></tr>"
            for nm, p, last, unpnl in sorted(opens, key=lambda x: x[3] or 0))
        out.append(
            "<h3>未平仓持仓</h3>"
            "<div class='tbl'><table><thead><tr>"
            "<th scope='col'>标的</th><th scope='col'>成本</th>"
            "<th scope='col'>现价</th><th scope='col'>浮动盈亏</th>"
            "<th scope='col'>冷却至</th></tr></thead><tbody>"
            + rows + "</tbody></table></div>")

    closed = store.realized_trades(conn)
    if closed:
        tot_pnl = sum(c["pnl_cny"] for c in closed)
        rows = "".join(
            f"<tr><td data-label='标的'>{html.escape(c['cn_name'] or '?')}</td>"
            f"<td data-label='买→卖'>¥{c['buy_price']:.2f} → ¥{c['sell_price']:.2f}</td>"
            f"<td data-label='净盈亏'>{_pct1(c['pnl_pct'])}"
            f"（¥{c['pnl_cny']:+.2f}）</td>"
            f"<td data-label='平仓日'>{c['closed_at'][:10]}</td></tr>"
            for c in closed)
        out.append(
            "<h3>已平仓成交</h3>"
            "<div class='tbl'><table><thead><tr>"
            "<th scope='col'>标的</th><th scope='col'>买→卖</th>"
            "<th scope='col'>净盈亏</th><th scope='col'>平仓日</th>"
            "</tr></thead><tbody>" + rows
            + f"<tr><td data-label='标的'><b>合计</b></td>"
            f"<td data-label='买→卖'>{len(closed)} 笔</td>"
            f"<td data-label='净盈亏'><b>¥{tot_pnl:+.2f}</b></td>"
            f"<td data-label='平仓日'>—</td></tr>"
            + "</tbody></table></div>")

    head = ('<p class="hint">持仓账本：--buy 记买入、--sell 记卖出（净盈亏扣双边费）。'
            '浮动盈亏按最近采集价；已实现盈亏按平仓平台费率结算。'
            '冷却期（买入后 7 天）由平台规则强制，止损规则（position_stop）'
            '在冷却外持续监控。</p>')
    if not out:
        head = ('<p class="muted empty">还没有持仓记录。'
                '买入用 --buy \"标的\" 价格，卖出用 --sell \"标的\" 价格。</p>')
    return '<h2 id="positions">持仓账本</h2>' + head + "".join(out)


# ---------------------------------------------------------------- 自选分析
# favorites 从 watchlist.json 读（收藏夹）；自选分析节与单标的深析页共用
# _item_full_assembly 组装——「选中即全套分析」在服务端渲染，浏览器零 JS。


def _item_full_assembly(conn, item_id: int, pos=None) -> str:
    """单个标的的全套分析块：K 线判定 + 涨跌预测 + 信号历史 + 流动性 + 持仓。

    复用既有分析函数（kline.buy_verdict / predict.predict / indicators），
    逻辑与 #kline、#predict 节同源——自选视图不另立口径。
    """
    from . import kline
    from .forecast import predict

    row = conn.execute(
        "SELECT i.* FROM items i WHERE i.id = ?", (item_id,)).fetchone()
    if row is None:
        return ""
    name = html.escape(row["cn_name"] or row["market_hash_name"])

    # 取数（60 日窗口，LABEL_SRC 口径——与预测节一致）
    pts = []
    for r in store.history(conn, item_id, config.LABEL_SRC, days=60):
        p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
        if p:
            from . import pump
            pts.append((pump._parse(r["ts"]), float(p),
                        r["sell_cnt"], r["buy_cnt"]))
    st = indicators.compute(conn, item_id, src=config.LABEL_SRC) or {}

    out = [f"<h3>{name}</h3>"]
    if not pts:
        out.append("<p class='muted empty'>历史数据不足，采集积累中。</p>")
        return "".join(out)

    # K 线判定行
    v = kline.buy_verdict(pts)
    if v:
        dmap = {"可买入": "买入", "不建议买入": "回避",
                "观望": "观望", "偏多·观望": "偏多", "偏空·观望": "偏空"}
        vtxt = dmap.get(v["verdict"], v["verdict"])
        out.append(
            f"<p><b>K线判定：{vtxt}</b>（{v['score']:+.0f} 分）｜"
            f"区间 ¥{v['lo']:.2f}–¥{v['hi']:.2f}｜{v['points']} 点</p>")
        svg = kline.candle_svg(v["candles"], title=name)
        out.append(f"<div class='tbl'>{svg}</div>")

    # 涨跌预测行
    pr = predict.predict(pts)
    if pr:
        dmap2 = {"up": "看涨", "down": "看跌", "flat": "横盘"}
        f = pr["factors"]
        def _pct1(x, dec=1):
            return f"{x:+.{dec}f}%" if x is not None else "—"
        out.append(
            f"<p>涨跌预测：<b>{dmap2[pr['direction']]}</b>｜"
            f"动量 {_pct1(f['momentum_24h'])}｜60日位置 "
            f"{_pct1(f['revert_pos_pct'], 0).lstrip('+') if f['revert_pos_pct'] is not None else '—'}"
            f"｜在售 {_pct1(f['supply_chg_24h'], 0)}｜求购 {_pct1(f['buy_chg_24h'], 0)}"
            f"｜{pr['confidence']}（{pr['points']} 点）</p>")

    # 流动性卡 + 买卖盘力量对比
    sell_n = st.get("sell_cnt") or 0
    buy_n = st.get("buy_cnt") or 0
    ratio = f"{sell_n / buy_n:.1f}:1" if buy_n > 0 else "—"
    out.append(
        f"<p>流动性：<b>{st.get('liquidity_flag', '—')}</b>"
        f"（评分 {st.get('liquidity_score', '—')}/100）｜"
        f"在售 {sell_n} / 求购 {buy_n}（买卖比 {ratio}）"
        f"｜现价 ¥{st.get('last', '—')}</p>")

    # 60 日价格分位（当前价在历史区间的位置）
    if st.get("mean_30d") and st.get("last"):
        lo = st.get("mean_30d", 0) - st.get("std_30d", 0) * 2
        hi = st.get("mean_30d", 0) + st.get("std_30d", 0) * 2
        if hi > lo:
            pctile = (st["last"] - lo) / (hi - lo) * 100
            pos_txt = "偏低" if pctile < 25 else "偏高" if pctile > 75 else "中位"
            out.append(
                f"<p>60 日价格分位：<b>{pctile:.0f}%</b>（{pos_txt}）"
                f"｜区间 ¥{lo:.2f} – ¥{hi:.2f}</p>")

    # 价格分布直方图（60 日分桶）
    hist_prices = []
    for r in store.history(conn, item_id, config.LABEL_SRC, days=60):
        p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
        if p:
            hist_prices.append(float(p))
    if len(hist_prices) >= 10:
        import statistics
        hmin, hmax = min(hist_prices), max(hist_prices)
        hrng = hmax - hmin if hmax > hmin else 1
        bins = 8
        bin_w = hrng / bins
        counts = [0] * bins
        for p in hist_prices:
            idx = min(int((p - hmin) / bin_w), bins - 1)
            counts[idx] += 1
        max_cnt = max(counts) if counts else 1
        hist_svg_w, hist_svg_h = 280, 60
        bars = ""
        for i, cnt in enumerate(counts):
            bh = cnt / max_cnt * hist_svg_h if max_cnt > 0 else 0
            bx = i * (hist_svg_w / bins)
            bw = hist_svg_w / bins - 2
            by = hist_svg_h - bh
            bars += f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" fill="#1c7ed6" opacity="0.7" rx="2"/>'
        out.append(
            f"<p>价格分布（{len(hist_prices)} 个采样点）：</p>"
            f"<svg viewBox='0 0 {hist_svg_w} {hist_svg_h}' "
            f"style='width:100%;max-width:280px'>{bars}</svg>"
            f"<p class='n'>¥{hmin:.2f} – ¥{hmax:.2f}｜均值 ¥{statistics.mean(hist_prices):.2f}｜"
            f"中位 ¥{statistics.median(hist_prices):.2f}</p>")

    # 持仓浮动（有持仓时）
    if pos and pos.get("buy_price"):
        pnl = (st.get("last", 0) / pos["buy_price"] - 1) * 100             if st.get("last") else None
        pnl_txt = f"{pnl:+.1f}%" if pnl is not None else "—"
        lock = (pos.get("trade_lock_until") or "—")[:10]
        out.append(
            f"<p>持仓：成本 ¥{pos['buy_price']:.2f} → 现价 "
            f"¥{st.get('last', '—')}，浮动 <b>{pnl_txt}</b>｜冷却至 {lock}</p>")

    # 信号历史
    sigs = store.recent_signals_by_item(conn, item_id, limit=10)
    if sigs:
        rows = "".join(
            f"<tr><td data-label='时间'>{s['ts'][:16]}</td>"
            f"<td data-label='规则'>{html.escape(s['rule'])}</td>"
            f"<td data-label='级别'>{html.escape(s['level'])}</td>"
            f"<td data-label='内容'>{html.escape(s['message'])}</td></tr>"
            for s in sigs)
        out.append('<p class="n">信号历史（最近 10 条）</p>'
                   '<div class="tbl"><table><thead><tr>'
                   '<th scope="col">时间</th><th scope="col">规则</th>'
                   '<th scope="col">级别</th><th scope="col">内容</th>'
                   "</tr></thead><tbody>" + rows + "</tbody></table></div>")
    return "".join(out)


def _market_overview_section(conn) -> str:
    """市场概览（#overview）：今日涨跌 Top5 + 情绪指标。

    数据来自 indicators.compute 全池扫描——涨跌 Top 用 24h 变化率，
    情绪指标 = 强信号数 / 总标的（越高越热）。
    """
    items = store.active_items(conn)
    movers = []
    for it in items:
        st = indicators.compute(conn, it["id"], src=config.LABEL_SRC)
        if not st or st.get("chg_24h") is None:
            continue
        movers.append({
            "name": it["cn_name"] or it["market_hash_name"],
            "chg": st["chg_24h"],
            "px": st.get("last"),
            "liq": st.get("liquidity_flag", "—"),
        })
    if not movers:
        return ("<h2 id=\"overview\">市场概览</h2>"
                "<p class=\'muted empty\'>数据积累中，采集后自动显示今日涨跌排行。</p>")

    movers.sort(key=lambda x: x["chg"], reverse=True)
    top_up = movers[:5]
    top_down = sorted(movers, key=lambda x: x["chg"])[:5]

    # 情绪指标：强信号数 / 总标的
    sigs = store.recent_signals(conn, limit=200)
    strong_cnt = sum(1 for s in sigs if s["level"] == "strong")
    total = len(movers)
    sentiment_pct = (strong_cnt / total * 100) if total else 0
    if sentiment_pct >= 30:
        sentiment_txt, sentiment_cls = "偏热", "up"
    elif sentiment_pct >= 10:
        sentiment_txt, sentiment_cls = "温和", ""
    else:
        sentiment_txt, sentiment_cls = "冷静", "flat"

    def _mover_row(m, dec=1):
        chg = m["chg"]
        cls = "up" if chg > 0 else "down" if chg < 0 else "flat"
        arrow = "▲" if chg > 0 else "▼" if chg < 0 else "—"
        return (f"<tr><td data-label='标的'>{html.escape(m['name'][:20])}</td>"
                f"<td data-label='现价'>¥{m['px']:,.2f}</td>"
                f"<td data-label='24h涨跌' class='num {cls}'>{arrow} {chg:+.{dec}f}%</td>"
                f"<td data-label='流动性'>{html.escape(str(m['liq']))}</td></tr>")

    up_rows = "".join(_mover_row(m) for m in top_up)
    down_rows = "".join(_mover_row(m) for m in top_down)

    return f"""
  <h2 id="overview">市场概览 <span class="n">（今日涨跌 Top5 + 情绪指标）</span></h2>
  <div class="cards">
    <div class="card"><div class="k">情绪</div><div class="v {sentiment_cls}">{sentiment_txt}</div><div class="s">{strong_cnt} 强信号 / {total} 标的</div></div>
    <div class="card"><div class="k">今日上涨</div><div class="v up">{len([m for m in movers if m['chg']>0])}</div></div>
    <div class="card"><div class="k">今日下跌</div><div class="v down">{len([m for m in movers if m['chg']<0])}</div></div>
    <div class="card"><div class="k">平均涨跌</div><div class="v">{(sum(m['chg'] for m in movers)/len(movers)):+.1f}%</div></div>
    <div class="card"><div class="k">波动最大</div><div class="v">{(max(abs(m['chg']) for m in movers)):.1f}%</div><div class="s">{movers[0]['name'][:12] if movers else '—'}</div></div>
  </div>
  <div class="tw"><table>
    <thead><tr><th scope="col">今日涨幅 Top5</th><th scope="col" class="num">现价</th><th scope="col" class="num">24h涨跌</th><th scope="col">流动性</th></tr></thead>
    <tbody>{up_rows}</tbody>
  </table></div>
  <div class="tw"><table>
    <thead><tr><th scope="col">今日跌幅 Top5</th><th scope="col" class="num">现价</th><th scope="col" class="num">24h涨跌</th><th scope="col">流动性</th></tr></thead>
    <tbody>{down_rows}</tbody>
  </table></div>
  <p class="hint">情绪指标 = 强信号数 / 总标的。偏热 ≥30%、温和 ≥10%、冷静 &lt;10%。涨跌 Top5 按 24 小时变化率排序。</p>
"""


def _item_picker_section(conn) -> str:
    """自选分析（#picker）：每个标的一个 details 折叠块——点击就地展开/收起。

    零 JS：details 是浏览器原生折叠控件。收藏夹默认展开（details open），
    全池默认收起（点 summary 展开全套分析）。视觉面积大幅压缩——41 个标的
    收起时只占一行标题，点击展开才显示 K 线判定 + 预测 + 信号历史 + 流动性。
    favorites 从 watchlist.json 读（CLI --favorite 管理）。
    """
    import json
    from pathlib import Path

    wl = Path(config.WATCHLIST_PATH or "watchlist.json")
    favorites = []
    if wl.exists():
        try:
            data = json.loads(wl.read_text(encoding="utf-8"))
            favorites = data.get("favorites") if isinstance(data, dict) else []
            favorites = favorites or []
        except (ValueError, OSError):
            favorites = []

    items = store.active_items(conn)
    fav_ids = set()
    rows_all = []
    for it in items:
        st = indicators.compute(conn, it["id"], src=config.LABEL_SRC)
        if not st:
            continue
        from . import kline
        from .forecast import predict
        pts = []
        for r in store.history(conn, it["id"], config.LABEL_SRC, days=60):
            p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
            if p:
                from . import pump
                pts.append((pump._parse(r["ts"]), float(p),
                            r["sell_cnt"], r["buy_cnt"]))
        v = kline.buy_verdict(pts) if pts else None
        pr = predict.predict(pts) if pts else None
        dmap = {None: "—", "up": "看涨", "down": "看跌", "flat": "横盘"}
        rows_all.append({
            "id": it["id"], "name": it["cn_name"] or it["market_hash_name"],
            "px": st.get("last"), "verdict": (v or {}).get("verdict", "—"),
            "liq": st.get("liquidity_flag", "—"),
            "score": st.get("liquidity_score", "—"),
            "direction": (pr or {}).get("direction"),
        })
        cn = it["cn_name"] or ""
        try:
            is_watch = bool(it["watch"])
        except (KeyError, IndexError, TypeError):
            is_watch = False
        if cn in favorites or is_watch:
            fav_ids.add(it["id"])

    head = ('<h2 id="picker">自选分析</h2>'
            '<p class="hint">每个标的点击展开全套分析（K 线判定 + 涨跌预测 + '
            '信号历史 + 流动性 + 持仓）。收藏夹默认展开，全池默认收起。'
            '收藏用 --favorite / --unfavorite 命令管理。</p>')

    # 每个标的一个 details 块（收藏=open，全池=收起）
    blocks = []
    for r in rows_all:
        pos = None
        p = conn.execute("SELECT * FROM positions WHERE item_id = ?",
                         (r["id"],)).fetchone()
        if p:
            pos = dict(p)
        body = _item_full_assembly(conn, r["id"], pos)
        is_fav = r["id"] in fav_ids
        open_attr = " open" if is_fav else ""
        # summary：精简行（标的名 + sparkline + 现价 + 判定 + 流动性 + 预测方向）
        # sparkline：7 日迷你走势图（SVG，收起时也能一眼看到趋势方向）
        spark_pts = []
        for hr in store.history(conn, r["id"], config.LABEL_SRC, days=7):
            p = hr["sell_min"] if hr["sell_min"] is not None else hr["buy_max"]
            if p:
                spark_pts.append(float(p))
        spark_svg = ""
        if len(spark_pts) >= 2:
            lo, hi = min(spark_pts), max(spark_pts)
            rng = hi - lo if hi > lo else 1
            w, h = 60, 20
            pts_svg = " ".join(
                f"{w * i / (len(spark_pts)-1):.1f},{h - (p-lo)/rng*h:.1f}"
                for i, p in enumerate(spark_pts))
            spark_svg = (f"<svg class='picker-spark' viewBox='0 0 {w} {h}'"
                        f"><polyline points='{pts_svg}' fill='none' "
                        f"stroke='#1c7ed6' stroke-width='1.5'/></svg>")
        summary = (
            f"<span class='picker-name'>{html.escape(r['name'])}</span>"
            f"{spark_svg}"
            f"<span class='picker-px num'>¥{r['px']:,.2f}</span>"
            f"<span class='picker-verdict'>{html.escape(str(r['verdict']))}</span>"
            f"<span class='picker-liq'>{html.escape(str(r['liq']))} {r['score']}</span>"
            f"<span class='picker-dir'>{dmap.get(r['direction'], '—')}</span>")
        blocks.append(
            f"<details{open_attr}><summary>{summary}</summary>"
            f"<div class='det-body'>{body}</div></details>")

    if not blocks:
        return head + "<p class='muted empty'>还没有可分析的标的。</p>"
    return head + "".join(blocks)



def build_item(conn, item_id: int) -> str:
    """单标的深析页（docs/item/<slug>.html）：全套分析 + 页面壳。

    --analyze-item CLI 调用；任意饰品（含池外，CLI 先 resolve+采集）。
    """
    item = conn.execute("SELECT * FROM items WHERE id = ?",
                        (item_id,)).fetchone()
    if item is None:
        raise ValueError(f"标的 {item_id} 不存在")
    pos = conn.execute("SELECT * FROM positions WHERE item_id = ?",
                       (item_id,)).fetchone()
    body = _item_full_assembly(conn, item_id, dict(pos) if pos else None)
    slug = "".join(c for c in (item["cn_name"] or item["market_hash_name"])
                   if c.isalnum()) or f"item-{item_id}"
    title = f"{item['cn_name'] or item['market_hash_name']} · 深析"
    head = (f"<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title>"
            f"<link rel='stylesheet' href='../style.css'></head><body>"
            f"<div class='wrap'><p class='doc-back'><a href='../'>← 返回看板</a></p>"
            f"<h1>{html.escape(item['cn_name'] or item['market_hash_name'])}"
            f" <span class='n'>深析页</span></h1>"
            f"<p class='doc-meta'>cs-skin-monitor · 单标的深度分析</p>")
    return head + body + "</div></body></html>"



def _signal_accuracy_section(conn) -> str:
    """信号准确率（#sig-acc）：每条规则的历史命中率。

    信号发出后 N 天的价格变化 vs 信号方向——验证信号是否真的有用。
    数据不足时显示「样本积累中」，不假装给出准确率。
    """
    from .forecast.predict import predict
    from collections import defaultdict

    items = store.active_items(conn)
    # 收集每条信号后 7 天的价格变化
    rule_stats = defaultdict(lambda: {"hit": 0, "total": 0, "up_hit": 0, "down_hit": 0})

    sigs = store.recent_signals(conn, limit=200)
    for sig in sigs:
        item_id = sig["item_id"]
        # 信号发出时的价格
        sig_ts = sig["ts"]
        # 找信号前最后一个价格点
        before = None
        for r in store.history(conn, item_id, config.LABEL_SRC, days=30):
            if r["ts"] <= sig_ts and r["sell_min"] is not None:
                before = r["sell_min"]
            elif r["ts"] > sig_ts:
                break
        if not before or before <= 0:
            continue
        # 找信号后 7 天的价格
        after_7d = None
        for r in store.history(conn, item_id, config.LABEL_SRC, days=30):
            from datetime import datetime, timedelta
            try:
                sig_dt = datetime.fromisoformat(sig_ts)
                after_dt = sig_dt + timedelta(days=7)
                if r["ts"] >= after_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00") and r["sell_min"] is not None:
                    after_7d = r["sell_min"]
                    break
            except:
                continue
        if not after_7d:
            continue
        actual_chg = (after_7d / before - 1) * 100
        rule = sig["rule"]
        rule_stats[rule]["total"] += 1
        if actual_chg > 1:
            rule_stats[rule]["up_hit"] += 1
            if "pump" in rule or "supply" in rule:
                rule_stats[rule]["hit"] += 1
        elif actual_chg < -1:
            rule_stats[rule]["down_hit"] += 1
            if "drop" in rule or "hoard" in rule:
                rule_stats[rule]["hit"] += 1

    if not rule_stats:
        return ("<h2 id=\"sig-acc\">信号准确率</h2>"
                "<p class=\'muted empty\'>信号数据积累中，发出信号后 7 天的价格验证需要更多样本。</p>")

    rows = []
    for rule, stats in sorted(rule_stats.items(), key=lambda x: -x[1]["total"]):
        total = stats["total"]
        hit = stats["hit"]
        rate = f"{hit/total*100:.0f}%" if total > 0 else "—"
        up_hit = stats["up_hit"]
        down_hit = stats["down_hit"]
        rows.append(
            f"<tr><td data-label='规则'>{html.escape(rule)}</td>"
            f"<td data-label='样本'>{total}</td>"
            f"<td data-label='命中'>{hit}</td>"
            f"<td data-label='准确率' class='num'>{rate}</td>"
            f"<td data-label='涨后验证'>{up_hit}/{total}</td>"
            f"<td data-label='跌后验证'>{down_hit}/{total}</td></tr>")

    return f"""
  <h2 id="sig-acc">信号准确率 <span class="n">（信号发出后 7 天价格验证）</span></h2>
  <p class="hint">每条信号发出后 7 天的实际涨跌 vs 信号方向——验证信号是否真的有用。样本 <b>≥5</b> 才显示准确率。</p>
  <div class="tw"><table>
    <thead><tr><th scope="col">规则</th><th scope="col" class="num">样本</th>
    <th scope="col" class="num">命中</th><th scope="col" class="num">准确率</th>
    <th scope="col" class="num">涨后验证</th><th scope="col" class="num">跌后验证</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
"""


def _ev_section(res: dict, limit: int = 6) -> str:
    """期望值：上面那张横截面表说「谁便宜」，这一节说「便宜到值不值得占 14 天」。

    两件事必须分开看。一个标的可以很便宜，但 14 天常规波动只有 2 个点，
    扣掉 6.87% 的回本门槛后是净亏——名次再高也不该买。
    """
    gate = res.get("gate_bps") or ev.GATE_BPS
    year = gate * 365 / 100
    head = (f'<h2 id="ev">期望值：值不值得占 14 天资金 '
            f'<span class="n">（门槛 {gate:.1f} bp/天 ≈ {year:.0f}% 年化）</span></h2>')

    hint = ('<p class="hint">bp = 万分之一。这一节把「便宜」换算成'
            '<b>扣完手续费后每天赚几个基点</b>，所以能和租赁、事件其它玩法放在同一把尺子上比。'
            '低于门槛意味着：这笔钱占 14 天，还不如躺在余额里。</p>')

    if not res.get("stats"):
        return (head + hint +
                f'<p class="muted empty">{_esc(res.get("reason") or "还没有 14 天标签")}。'
                f'这一节要等采集跑满 {res.get("need_anchors", ev.MIN_ANCHORS)} 个锚点'
                f'（约 {res.get("need_anchors", ev.MIN_ANCHORS) * res.get("horizon", 14)} 天）'
                f'才有意义——14 天标签要等真过完 14 天，补不出来。</p>')

    # ---- 样本状态。不够格时把「差多少」写在最上面，而不是把数字藏起来
    warn = ""
    if not res.get("ok"):
        warn = (f'<div class="banner warn">⚠️ {_esc(res.get("reason") or "")}。'
                f'下面的桶均值只作方向参考，不进门槛判定。</div>')
    sig = res.get("signal") or {}
    sig_icon = "✓" if sig.get("ok") else "✗"
    spread = sig.get("spread_bps")
    spread_txt = "—" if spread is None else f"{spread:+.1f}"
    sig_cls = "ok" if sig.get("ok") else "bad"
    sig_html = (f'<div class="banner {sig_cls}">信号方向 {sig_icon} '
                f'便宜桶 − 贵桶 = {spread_txt} bp/天｜{_esc(sig.get("note") or "")}</div>')

    # ---- 分桶表：从便宜往贵排，读的人从上往下看
    trs = []
    for st in reversed(res["stats"]):
        ok = st["enough"]
        mark = "<span class='tag ok'>够样本</span>" if ok else "<span class='tag warn'>样本少</span>"
        raw = "—" if st["raw_net_pct"] is None else f"{st['raw_net_pct']:+.2f}%"
        bps = st["bps_day"]
        trs.append(f"""
        <tr>
          <td class="name" data-label="">{_esc(st['label'])}
            <span class="sub">{mark}</span></td>
          {_td("样本", f"{st['n']}（独立≈{st['effective']}）", "num")}
          {_td("实测均值", raw, "num")}
          {_td("收缩后", f"{st['mean_net_pct']:+.2f}%", "num")}
          {_td("bp/天", "—" if bps is None else f"{bps:+.1f}",
               "num " + ("up" if (bps or 0) > 0 else "down" if (bps or 0) < 0 else ""))}
        </tr>""")
    table = ('<div class="tw"><table><thead><tr>'
             '<th scope="col">分桶（按当日排名）</th><th scope="col" class="num">样本</th>'
             '<th scope="col" class="num">实测 14 天净收益</th><th scope="col" class="num">收缩后</th>'
             '<th scope="col" class="num">折算</th></tr></thead>'
             f'<tbody>{"".join(trs)}</tbody></table></div>')

    # ---- 今日 Top：信号不健康时明确说是「按分数」而不是「按期望」
    rows = res.get("rows") or []
    order = "期望" if sig.get("ok") else "分数（期望方向未成立，暂不按期望排）"
    trs = []
    for i, r in enumerate(rows[:limit], 1):
        cost = r.get("cost")
        cost_txt = "—" if not cost else (f"¥{cost:,.2f}" if cost < 10 else f"¥{cost:,.0f}")
        bps = r["bps_day"]
        trs.append(f"""
        <tr>
          <td class="name" data-label="">{i}. {_esc(r['name'] or '')}
            <span class="sub">{_esc(r['bucket_label'])}</span></td>
          {_td("单价", cost_txt, "num")}
          {_td("横截面分", "—" if r['score'] is None else f"{r['score']:.1f}", "num")}
          {_td("bp/天", "—" if bps is None else f"{bps:+.1f}", "num")}
          {_td("结论", ev.verdict(bps, gate, r["enough"]), "")}
        </tr>""")
    top = ('<div class="tw"><table><thead><tr>'
           f'<th scope="col">按{order}排</th><th scope="col" class="num">单价</th>'
           '<th scope="col" class="num">横截面分</th><th scope="col" class="num">bp/天</th>'
           '<th scope="col">结论</th></tr></thead>'
           f'<tbody>{"".join(trs)}</tbody></table></div>') if trs else \
        '<p class="muted empty">今日无可排序的标的。</p>'

    return head + hint + warn + sig_html + table + top


def _budget_section(res, plan, budget: float, limit: int = 10) -> str:
    """小资金视角：只列买得起的，并把「翻不翻得过摩擦」摊开。

    这一节和上面那张横截面表是两个问题：上面问「市场里谁最便宜」，
    这里问「我这些钱能买的里面，谁值得占着资金」。池子不同，名次也会不同。
    """
    rows = res.get("rows") or []
    head = (f'<h2 id="budget">小资金视角：¥{budget:,.0f} 能买什么 '
            f'<span class="n">（买得起 {res.get("pool", 0)} 个 / '
            f'全池 {res.get("pool_all", 0)} 个）</span></h2>')
    if not rows:
        cheap = res.get("cheapest")
        why = (f"预算 ¥{budget:,.0f} 买不起池子里任何一件，"
               f"最便宜的 {html.escape(cheap['name'])} 要 ¥{cheap['cost']:,.2f}。"
               if cheap else "池子里没有可用报价。")
        return head + f'<p class="muted empty">{why}</p>'

    trs = []
    for r in rows[:limit]:
        climb = r.get("climb")
        rise = r.get("rise_needed_pct")
        sig = r.get("sigma_h_pct")
        ok = climb is not None and climb >= smallcap.CLIMB_OK
        tag = ("<span class='tag ok'>翻得过</span>" if ok
               else "<span class='tag warn'>翻不过</span>" if climb is not None
               else "<span class='muted'>波动未知</span>")
        trs.append(f"""
        <tr>
          <td class="name" data-label="">
            <span class="rkno">#{r['rank']}</span>{html.escape(r['name'])}
            <span class="sub">{html.escape(r['category'] or '')}</span></td>
          {_td("单价", f"¥{r['cost']:,.2f}", 'num')}
          {_td("可买", f"{r.get('lots') or 0} 注", 'num')}
          {_td("回本要涨", "—" if rise is None else f"{rise:.2f}%", 'num')}
          {_td("14 天常规波动", "—" if sig is None else f"{sig:.2f}%", 'num')}
          {_td("倍数", "—" if climb is None else f"{climb:.2f}", 'num')}
          {_td("判定", tag, '')}
        </tr>""")

    note = smallcap.capital_note(budget, rows[0])
    return head + f"""
  <div class="tw"><table>
    <thead><tr><th scope="col">标的</th><th scope="col" class="num">单价</th><th scope="col" class="num">可买</th>
    <th scope="col" class="num">回本要涨</th><th scope="col" class="num">14 天常规波动</th>
    <th scope="col" class="num">倍数</th><th scope="col">判定</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>
  <p class="hint">{html.escape(plan['verdict'])}<br>
  「回本要涨」不是摩擦本身：摩擦是「现在卖掉亏成本的比例」，价格要乘 1/(1−摩擦)
  才回到成本，所以 6.43 个点的摩擦对应 6.87% 的涨幅。「倍数」= 14 天常规波动 ÷
  回本要涨，≥1 才谈得上「等得到」。<br>{html.escape(note)}</p>"""


def _micro_predict_section(conn, items) -> tuple[str, str]:
    """拉高/囤积监测节 + 涨跌预测节。两节共用一次取数循环。

    返回 (micro_html, predict_html)。数据不足的标的在预测节里明确
    标注「样本 N 点」，不假装给出方向；两节的口径说明都常驻。
    """
    from . import pump
    from .forecast import predict

    def _pct1(x, dec=1):
        return f"{x:+.{dec}f}%" if x is not None else "—"

    micro_rows, pred_rows = [], []
    for it in items:
        pts = []
        for r in store.history(conn, it["id"], config.LABEL_SRC, days=60):
            p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
            if p:
                pts.append((pump._parse(r["ts"]), float(p),
                            r["sell_cnt"], r["buy_cnt"]))
        if not pts:
            continue
        name = html.escape(it["cn_name"] or it["market_hash_name"])

        pm = pump.detect_pump(pts)
        if pm and pm["stage"]:
            micro_rows.append(
                f"<tr><td data-label='标的'>{name}</td>"
                f"<td data-label='阶段'>{pm['stage']}</td>"
                f"<td data-label='3小时速率'>{_pct1(pm['velocity_3h'])}/h</td>"
                f"<td data-label='6小时累计'>{_pct1(pm['chg_6h'])}</td>"
                f"<td data-label='在售6小时'>{_pct1(pm['sell_chg_6h'], 0)}</td></tr>")

        hd = pump.detect_hoard(pts)
        if hd and hd["stage"]:
            micro_rows.append(
                f"<tr><td data-label='标的'>{name}</td>"
                f"<td data-label='阶段'>{hd['stage']}</td>"
                f"<td data-label='价格24小时'>{_pct1(hd['price_chg_24h'])}</td>"
                f"<td data-label='在售24小时'>{_pct1(hd['sell_chg_24h'], 0)}</td>"
                f"<td data-label='求购24小时'>{_pct1(hd['buy_chg_24h'], 0)}</td></tr>")

        pr = predict.predict(pts)
        if pr:
            dmap = {"up": "看涨", "down": "看跌", "flat": "横盘"}
            f = pr["factors"]
            pred_rows.append(
                f"<tr><td data-label='标的'>{name}</td>"
                f"<td data-label='方向'><b>{dmap[pr['direction']]}</b></td>"
                f"<td data-label='24小时动量'>{_pct1(f['momentum_24h'])}</td>"
                f"<td data-label='60日位置'>{(_pct1(f['revert_pos_pct'], 0).lstrip('+') if f['revert_pos_pct'] is not None else '—')}</td>"
                f"<td data-label='在售24小时'>{_pct1(f['supply_chg_24h'], 0)}</td>"
                f"<td data-label='求购24小时'>{_pct1(f['buy_chg_24h'], 0)}</td>"
                f"<td data-label='依据'>{pr['confidence']}（{pr['points']} 点）</td></tr>")

    dir_note = ('<p class="hint">「拉高」= 小时级价格速率超阈值且挂单被快速吃掉，'
                '分初起 / 加速 / 过热三段，过热段叠加量能证据；「囤积」= 价格不跌的'
                '前提下在售量持续收缩、求购上升——价格明确下跌时直接判为出货，'
                '不判囤积。阈值可在环境变量里调（PUMP_* / HOARD_*）。'
                '倾向推断基于小时级采样，不是事实认定。</p>')
    micro_html = '<h2 id="micro">拉高 / 囤积监测</h2>' + dir_note
    if micro_rows:
        micro_html += ("<div class='tbl'><table><thead><tr>"
                       "<th scope='col'>标的</th><th scope='col'>阶段</th>"
                       "<th scope='col'>价格</th><th scope='col'>在售</th>"
                       "<th scope='col'>求购</th></tr></thead><tbody>"
                       + "".join(micro_rows) + "</tbody></table></div>")
    else:
        micro_html += ("<p class='muted empty'>当前池内没有标的呈现拉高或囤积特征。"
                       "空白是正常状态——这两类形态在任意时刻都应该是少数。</p>")

    pred_note = ('<p class="hint">方向 = 动量（24h ±2%）+ 均值回归（60 日区间位置'
                 ' &lt;20% / &gt;80%）+ 供给需求（在售 24h ±10%、求购 24h ±15% 合成）三因子等权投票。'
                 '「60 日位置」越低越接近区间底部（回归向上）。「依据」标注有几个因子'
                 '生效、是否同向——因子对冲时方向列为横盘。这是规则型倾向判断，'
                 '<b>不是概率</b>。实证命中率见下方「预测回测」节（#backtest，'
                 'walk-forward 回测，不含手续费）。</p>')
    pred_html = '<h2 id="predict">涨跌预测（未来 7 天倾向）</h2>' + pred_note
    if pred_rows:
        pred_html += ("<div class='tbl'><table><thead><tr>"
                      "<th scope='col'>标的</th><th scope='col'>方向</th>"
                      "<th scope='col'>动量</th><th scope='col'>位置</th>"
                      "<th scope='col'>在售24h</th><th scope='col'>求购24h</th>"
                      "<th scope='col'>依据</th>"
                      "</tr></thead><tbody>" + "".join(pred_rows)
                      + "</tbody></table></div>")
    else:
        pred_html += ("<p class='muted empty'>还没有标的积累到 ≥3 个采样点。"
                      "首轮采集后每小时自动更新。</p>")
    return micro_html, pred_html


def _backtest_section(conn, items) -> str:
    """预测实证回测节（#backtest）：每个时点只用当时可见的数据出预测，
    再对比之后 7 天的真实涨跌——给「涨跌预测」一个可验证的体检分。

    与 #predict 共用同一套 predict 因子口径；历史回补段没有挂单量，
    供给因子如实不生效（记进「活跃因子」均值，不假装三因子全开）。
    """
    from . import backtest

    def _pct1(x, dec=1):
        return f"{x:+.{dec}f}%" if x is not None else "—"

    stats, rows, skip = [], [], 0
    vstats = []          # K 线判定回测（与方向预测共用同一点集合）
    for it in items:
        pts = []
        for r in store.history(conn, it["id"], config.LABEL_SRC, days=400):
            p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
            if p:
                from datetime import datetime as _dt
                pts.append((_dt.fromisoformat(r["ts"]), float(p),
                            r["sell_cnt"], r["buy_cnt"]))
        if len(pts) < backtest.MIN_PRIOR + 1:
            skip += 1
            continue
        st = backtest.evaluate(pts)
        if st["n"] == 0:
            skip += 1
            continue
        stats.append(st)
        vst = backtest.evaluate_verdict(pts)
        if vst["n"]:
            vstats.append(vst)
        name = html.escape(it["cn_name"] or it["market_hash_name"])
        rows.append(
            f"<tr><td data-label='标的'>{name}</td>"
            f"<td data-label='预测数'>{st['n']}</td>"
            f"<td data-label='看涨命中'>{st['hit_up']}/{st['n_up']}"
            f"（{st['hit_up_pct'] if st['hit_up_pct'] is not None else '—'}）</td>"
            f"<td data-label='看跌命中'>{st['hit_down']}/{st['n_down']}"
            f"（{st['hit_down_pct'] if st['hit_down_pct'] is not None else '—'}）</td>"
            f"<td data-label='横盘占'>{st['flat_pct']}%</td>"
            f"<td data-label='平均收益'>{_pct1(st['avg_ret_pct'])}</td>"
            f"<td data-label='活跃因子'>{st['avg_active_factors']:.1f}/3</td></tr>")

    # K 线判定池级聚合：按判定词合并 n/命中/收益（n 加权）
    vagg = {"n": 0, "by_verdict": {}}
    for st in vstats:
        vagg["n"] += st["n"]
        for word, b in st["by_verdict"].items():
            a = vagg["by_verdict"].setdefault(word, {"n": 0, "hit": 0, "rets": []})
            a["n"] += b["n"]
            a["hit"] += b["hit"]
            if b["avg_ret"] is not None:
                a["rets"].append((b["avg_ret"], b["n"]))
    for word, a in vagg["by_verdict"].items():
        if a["rets"]:
            a["avg_ret"] = round(sum(r * n for r, n in a["rets"]) / a["n"], 2)
        a["hit_pct"] = round(a["hit"] / a["n"] * 100) if backtest.lean_active(word) else None

    agg = backtest.aggregate(stats) if stats else {"n": 0}
    note = ('<p class="hint">回测方法（walk-forward）：把每个历史时点当作「当下」，'
            '只用当时可见的数据按 #predict 的同一套三因子出方向，再看之后 7 天的'
            '真实涨跌。命中 = 方向与实际一致。<b>这是模块可信度的体检指标，'
            '不是交易收益承诺</b>（不含手续费与滑点）。两条如实说明：① 历史回补'
            '日线粒度约 6 天/点，「24h 动量」在稀疏段是近似；② 供给因子（在售+求购量）'
            '在回测段结构性无法生效——回测要求 60 天窗口，评估时点全落在挂单量'
            '开采（2026-12-01）之前，时间覆盖不重叠；实时预测侧 2026-12-02 13:28'
            '（北京时间）起首次算出供给因子。</p>')
    # K 线判定回测表：判定词 × 命中 × 平均收益（先算 HTML，再拼进 out）
    vtable = ""
    if vagg["n"]:
        vrows = "".join(
            f"<tr><td data-label='判定词'>{html.escape(w)}</td>"
            f"<td data-label='次数'>{a['n']}</td>"
            f"<td data-label='命中'>{a['hit']}/{a['n']}"
            f"（{a['hit_pct'] if a['hit_pct'] is not None else '—'}）</td>"
            f"<td data-label='平均收益'>{_pct1(a['avg_ret'])}</td></tr>"
            for w, a in sorted(vagg["by_verdict"].items(), key=lambda x: -x[1]["n"]))
        vtable = ("<h3>K 线买入判定回测</h3>"
                  "<div class='tbl'><table><thead><tr>"
                  "<th scope='col'>判定词</th><th scope='col'>次数</th>"
                  "<th scope='col'>命中（方向一致）</th><th scope='col'>平均收益</th>"
                  "</tr></thead><tbody>" + vrows + "</tbody></table></div>")

    out = '<h2 id="backtest">预测回测（实证命中率）</h2>' + note + vtable
    if rows:
        out += ("<div class='tbl'><table><thead><tr>"
                "<th scope='col'>标的</th><th scope='col'>预测数</th>"
                "<th scope='col'>看涨命中</th><th scope='col'>看跌命中</th>"
                "<th scope='col'>横盘占</th><th scope='col'>平均收益</th>"
                "<th scope='col'>活跃因子</th></tr></thead><tbody>"
                + "".join(rows)
                + f"<tr><td data-label='标的'><b>池级总体</b></td>"
                f"<td data-label='预测数'>{agg['n']}</td>"
                f"<td data-label='看涨命中'>{agg['hit_up']}/{agg['n_up']}"
                f"（{agg['hit_up_pct'] if agg['hit_up_pct'] is not None else '—'}）</td>"
                f"<td data-label='看跌命中'>{agg['hit_down']}/{agg['n_down']}"
                f"（{agg['hit_down_pct'] if agg['hit_down_pct'] is not None else '—'}）</td>"
                f"<td data-label='横盘占'>{agg['flat_pct']}%</td>"
                f"<td data-label='平均收益'>{_pct1(agg['avg_ret_pct'])}</td>"
                f"<td data-label='活跃因子'>{agg['avg_active_factors']:.1f}/3</td></tr>"
                + "</tbody></table></div>")
    else:
        out += ("<p class='muted empty'>还没有标的积累到可回测的历史"
                "（需要 10 个以上采样点 + 60 天窗口）。回补历史日线后自动出数。</p>")
    return out


def _kline_section(conn, items, *, max_charts: int = 12) -> str:
    """K 线 · 买入分析节。

    判定表覆盖所有有样本的标的；K 线图只给样本够画出形态的（≥8 根），
    且最多 max_charts 张——watch 名单排最前，图太多元数据大、加载慢。
    判定与拉高/囤积、预测三节共用同一份历史（同一 src 口径），
    pump / predict 的结果直接并入计分，避免同一页上三个模块各说各话。
    """
    from . import kline, pump
    from .forecast import predict

    rows, charts = [], []
    for it in items:
        pts = []
        for r in store.history(conn, it["id"], config.LABEL_SRC, days=60):
            p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
            if p:
                pts.append((pump._parse(r["ts"]), float(p),
                            r["sell_cnt"], r["buy_cnt"]))
        if not pts:
            continue
        name_raw = it["cn_name"] or it["market_hash_name"]
        name = html.escape(name_raw)

        # 拉高阶段与预测方向并入计分（判定词与分值映射在 kline.buy_verdict）
        pm = pump.detect_pump(pts)
        pump_stage = (pm or {}).get("stage") or None
        pr = predict.predict(pts)
        pred_dir = (pr or {}).get("direction")

        v = kline.buy_verdict(pts, pump_stage=pump_stage, predict_dir=pred_dir)
        if v is None:
            continue

        if v["verdict"] == "样本不足":
            rows.append(
                f"<tr><td data-label='标的'>{name}</td>"
                f"<td data-label='判定'>样本不足</td>"
                f"<td data-label='说明'>仅 {v['points']} 个采样点，"
                f"凑不满 5 根 K 线，不给方向</td></tr>")
            continue

        reasons = "；".join(v["reasons"]) or "无加减分项命中"
        rows.append(
            f"<tr><td data-label='标的'>{name}</td>"
            f"<td data-label='判定'><b>{v['verdict']}</b>"
            f"（{v['score']:+.0f} 分）</td>"
            f"<td data-label='K线'>{v['bucket']}</td>"
            f"<td data-label='趋势'>{v['trend']}</td>"
            f"<td data-label='窗口位置'>{v['pos_pct']:.0f}%</td>"
            f"<td data-label='理由'>{html.escape(reasons)}</td></tr>")

        if len(v["candles"]) >= kline.CHART_CANDLES and len(charts) < max_charts:
            # active_items 返回 sqlite3.Row，没有 .get()；watch 列是后来加的，
            # 旧库里没有这一列
            is_watch = bool(it["watch"]) if "watch" in it.keys() else False
            charts.append((name_raw, is_watch, v))

    note = ('<p class="hint">把在售最低价采样聚合成 K 线（数据短时自动降档：'
            '日K → 6小时K → 2小时K），再按显式规则计分：位置 ≤20% 加分、'
            '≥80% 减分、均线方向 ±1、破位 -2、三连阳/阴 ±1、拉高过热 -3、'
            '预测方向 ±1、波动剧烈 -1。分值 ≥3 判「可买入」，≤-4 判'
            '「不建议买入」，中间是观望档。涨红跌绿。注意：饰品没有公开成交量，'
            '这里没有量价确认，判定强度弱于股票 K 线——它是<b>时机参考</b>，'
            '买不买还要叠加摩擦成本（比价节）和期望值（EV 节）一起看。</p>')

    k_html = ('<h2 id="kline">K 线 · 买入分析</h2>' + note)
    if rows:
        k_html += ("<div class='tbl'><table><thead><tr>"
                   '<th scope="col">标的</th><th scope="col">判定</th>'
                   '<th scope="col">K线</th><th scope="col">趋势</th>'
                   '<th scope="col">窗口位置</th><th scope="col">理由</th>'
                   "</tr></thead><tbody>" + "".join(rows)
                   + "</tbody></table></div>")
    else:
        k_html += ("<p class='muted empty'>还没有标的积累到可判定的采样点。"
                   "首轮采集后自动更新。</p>")

    # K 线图：watch 名单优先，其次按判定分值从低到高（越该看的越靠前不成立——
    # 高分和低分都值得看，按绝对分值降序，最能动手的排前面）
    charts.sort(key=lambda x: (-abs(x[2]["score"]),
                               x[0]))
    for name_raw, is_watch, v in charts:
        tag = ' <span class="n">（watch）</span>' if is_watch else ""
        svg = kline.candle_svg(v["candles"], title=name_raw)
        span_note = (f"区间 ¥{v['lo']:.2f} – ¥{v['hi']:.2f}｜"
                     f"{v['points']} 个采样点")
        k_html += (
            f"<h3 style='font-size:13px;margin:14px 0 6px'>{html.escape(name_raw)}"
            f"{tag} <span class='n'>{span_note}</span></h3>"
            f"<div class='tbl'>{svg}</div>")

    return k_html


def _rental_section(rows, horizon: int = 14, limit: int = 40) -> str:
    """租赁底仓：年化口径常驻（它不依赖数据），池内有价时逐标的出租账。

    这节和期望值那节共用一把尺子（bp/天 / 同周期收益），但答案互补：
    EV 问「占 14 天资金赌方向值不值」，租赁问「不赌方向能收多少时间钱」。
    """
    res = rental.plan(rows, horizon=horizon)
    head = (f'<h2 id="rental">租赁底仓：不赌方向的时间钱 '
            f'<span class="n">（真实年化 {res["apr_pct"]:.1f}%｜'
            f'网传算法给 {res["naive_apr_pct"]:.1f}%）</span></h2>')
    hint = (f'<p class="hint">网传「年化 40-60%」的算法是<b>日租金率 × 365</b>，'
            f'隐含出租率 100%、平台分成 0%——两个都不成立。'
            f'真实年化 = 日租金率 {res["params"]["daily_rate_pct"]:.2f}% × '
            f'出租率 {res["params"]["occupancy"] * 100:.0f}% × '
            f'(1 − 分成 {res["params"]["fee"] * 100:.0f}%) × 365 ≈ '
            f'{res["apr_pct"]:.1f}%。'
            f'参数按量级估的（未实测行情），环境变量 RENT_DAILY_RATE_PCT / '
            f'RENT_OCCUPANCY / RENT_PLATFORM_FEE 可覆盖。'
            f'租出去的东西在求租人账号里，归还前卖不掉——出租降低流动性，'
            f'适合本来就打算长持的标的；等信号出场的高波动标的别租。</p>')
    if not res["rows"]:
        return (head + hint +
                '<p class="muted empty">池内还没有可用报价，逐标的出租账'
                '等采集跑起来后自动出现；上面的年化口径不依赖数据。</p>')
    trs = []
    for r in res["rows"][:limit]:
        if r["daily_rent"] is None:
            continue
        g = (html.escape(r["grade"]) if r["grade"] else
             '<span class="muted">波动未知</span>')
        trs.append(f"""
        <tr>
          <td class="name" data-label="">{html.escape(r['name'] or '')}
            <span class="sub">{html.escape(r['category'] or '')}</span></td>
          {_td("现价", f"¥{r['price']:,.2f}", 'num')}
          {_td("日租", f"¥{r['daily_rent']:.3f}", 'num')}
          {_td("30 天到手", f"¥{r['monthly_income']:.2f}", 'num')}
          {_td("判定", g, '')}
        </tr>""")
    if not trs:
        return (head + hint +
                '<p class="muted empty">池内标的都缺有效价格，出租账算不出来。</p>')
    return f"""{head}{hint}
  <div class="tw"><table>
    <thead><tr><th scope="col">标的</th><th scope="col" class="num">现价</th>
    <th scope="col" class="num">日租</th><th scope="col" class="num">30 天到手</th>
    <th scope="col">判定</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>"""


def _calendar_section(events: list[dict] | None = None) -> str:
    """事件日历：清单常驻（事件是人工核实的事实，不依赖采集数据），
    实证列在库里有价格后自动出现。

    必须写清「未来事件几乎恒为空」：Valve 不预告内容，日历不是预测工具，
    把空日历说成「暂无即将到来的事件」会让人以为功能坏了或漏采了。
    """
    head = ('<h2 id="calendar">事件日历：绝版、冻结、行动 '
            '<span class="n">（人工核实清单，来源逐条写在 note）</span></h2>')
    hint = (f'<p class="hint">事件不是预测。Valve 不预告内容，所以日历里'
            f'<b>几乎不会出现未来的事件</b>——空着是常态，不是功能坏了。'
            f'它的价值是把已发生的事件和价格对齐：同类事件后 {eventcal.DEFAULT_AFTER_DAYS} 天'
            f'实际涨了多少（锚点 = 事件日之后第一个采样点，窗口不足按删失处理、不填充）。'
            f'样本内同类事件通常只有一两个，中位数不构成结论；'
            f'事件条目维护在 <code>events.json</code>，每条必须带来源。</p>')
    if not events:
        return (head + hint +
                '<p class="muted empty">events.json 还没有条目。'
                '要记录新事件就加一条（date / type / name / note 带来源）。'
                '预设模板：CS2 Major 大赛（每年 1-2 次，赛事前后饰品波动大）'
                '/ 武器箱更新（新箱上线旧箱跌）/ 绝版公告（官方确认）。</p>')
    trs = []
    for r in events:
        when = (f"已过 {-r['days']} 天" if r["days"] < 0
                else ("今天" if r["days"] == 0 else f"{r['days']} 天后"))
        ev_ = r["evidence"]
        if ev_["n"]:
            emp = (f"n={ev_['n']} 中位 {ev_['median_pct']:+.1f}%"
                   f"（{ev_['min_pct']:+.1f}%~{ev_['max_pct']:+.1f}%）"
                   + (f"｜{html.escape(ev_['note'])}" if ev_["note"] else ""))
        else:
            emp = f'<span class="muted">{html.escape(ev_["note"])}</span>'
        scope = html.escape("、".join(r["matched_items"])) if r["matched_items"] \
            else '<span class="muted">池内无对应标的</span>'
        trs.append(f"""
        <tr>
          <td class="name" data-label="">{html.escape(r['name'])}
            <span class="sub">{r['date']}｜{html.escape(r['type_cn'])}</span></td>
          {_td("距今", html.escape(when), 'num')}
          {_td("关联标的", scope, '')}
          {_td(f"事件后 {eventcal.DEFAULT_AFTER_DAYS} 天实证", emp, '')}
        </tr>""")
    return f"""{head}{hint}
  <div class="tw"><table>
    <thead><tr><th scope="col">事件</th><th scope="col" class="num">距今</th>
    <th scope="col">关联标的</th><th scope="col">实证</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>"""


def _freshness(conn) -> dict:
    """数据新鲜度。没有这段，「没消息」和「没情况」在用户眼里完全一样。"""
    last = store.last_ok_fetch(conn)
    if not last:
        return {"last": None, "age_h": None, "stale": True,
                "text": "还没有成功采集过数据"}
    try:
        t = datetime.fromisoformat(last)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - t).total_seconds() / 3600
    except ValueError:
        return {"last": last, "age_h": None, "stale": True, "text": "时间戳无法解析"}
    return {"last": last, "age_h": age, "stale": age > config.STALE_HOURS,
            "text": _age(age)}


def _alert_status(conn) -> str:
    """最近一次推送的结果。推送挂了必须看得见，否则你会以为「一直没信号」。"""
    try:
        fails = conn.execute(
            "SELECT COUNT(*) c FROM alert_log WHERE ok = 0 "
            "AND ts >= (SELECT COALESCE(MAX(ts), '') FROM alert_log WHERE ok = 1)",
        ).fetchone()["c"]
        last = store.last_alert(conn, ok=True)
    except Exception:                                    # noqa: BLE001
        return ""
    if not last:
        return "<span class='muted'>尚未成功推送过</span>"
    when = last["ts"][5:16].replace("T", " ")
    tail = f"，之后有 {fails} 次失败" if fails else ""
    return (f"<span class='ok'>✓</span> 最近一次成功推送 {when}"
            f"（{_esc(last['channel'])}）{tail}")


def build(conn) -> str:
    items = store.active_items(conn)
    b = indicators.breadth(conn)
    rows_html = []
    for it in items:
        st = indicators.compute(conn, it["id"])
        if not st:
            rows_html.append(
                f'<tr><td class="name" data-label="">'
                f'{html.escape(it["cn_name"] or it["market_hash_name"])}</td>'
                f'<td colspan="6" class="muted" data-label="">'
                f'数据不足（至少需要 2 个采集点）</td></tr>')
            continue
        name = html.escape(it["cn_name"] or it["market_hash_name"])
        rows_html.append(f"""
        <tr>
          <td class="name" data-label="">{name}<span class="sub">{html.escape(it['category'] or '')}</span></td>
          {_td("现价", f"¥{st['last']:,.2f}", "num")}
          {_td("24h", _fmt(st['chg_24h']), f"num {_cls(st['chg_24h'])}")}
          {_td("7d", _fmt(st['chg_7d']), f"num {_cls(st['chg_7d'])}")}
          {_td("z-score", f"{st['zscore']:+.2f}",
               "num " + ("zhi" if abs(st['zscore']) >= config.TH_ZSCORE else ""))}
          {_td("在售", str(st['sell_cnt']) if st['sell_cnt'] is not None else "—", "num")}
          {_td("60 日走势", _spark(st['spark']), "spark")}
        </tr>""")

    sigs = store.recent_signals(conn, limit=25)
    sig_html = "".join(_sig_row(s) for s in sigs) \
        or "<li class='muted'>暂无信号（数据量够了才会触发）</li>"
    strong = [s for s in sigs if s["level"] == "strong"]
    strong_html = "".join(_sig_row(s) for s in strong[:5])

    now_local = datetime.now(timezone.utc).astimezone()
    now = now_local.strftime("%Y-%m-%d %H:%M")
    demo = "selftest" in config.DB_PATH.name
    fresh = _freshness(conn)

    banners = []
    if demo:
        banners.append(
            '<div class="banner warn">⚠️ 当前为自测合成数据，仅用于验证链路，'
            '不是真实行情。真实数据在 Actions 跑完 --fetch 后覆盖本页。</div>')
    if fresh["stale"]:
        if fresh["last"]:
            head = (f'<b>数据已 {_esc(fresh["text"])}未更新</b>'
                    f'（最后一次成功采集：'
                    f'{_esc(fresh["last"][:16].replace("T", " "))}）')
            tail = ('下面的价格不是最新的。先跑 <code>--buff-check</code> 确认采集链，'
                    '再看 Actions 是否被停用或排队延迟。'
                    'Cookie 过期不会造成这个现象——详情接口游客可读，'
                    '它只影响解析新的 goods_id。')
        else:
            head = "<b>还没有成功采集过数据</b>"
            tail = ('第一次部署后这是正常的，等 Actions 跑完一轮就会覆盖本页。'
                    '如果已经配好还一直是这个状态，说明采集没跑起来——'
                    '去 Actions 看最近一次运行的日志。')
            # 最常见的根因不是「Actions 挂了」，而是标的池里没有跨平台 ID：
            # BUFF 采集器遇到没有 goods_id 的标的会整批跳过，日志里只有一行
            # 「没有任何标的配置了 buff_goods_id」。手机上看到空表的人没法去翻日志，
            # 所以把根因和下一步直接写在横幅上。
            if items and not any(it["buff_goods_id"] for it in items):
                tail = (f'标的池里 {len(items)} 个标的都还没有 <code>buff_goods_id</code>，'
                        f'BUFF 采集器会整批跳过、一行报价都拿不到。'
                        f'先跑 <code>scripts/resolve_buff_ids.py</code> 回填'
                        f'（本地需配 <code>BUFF_COOKIE</code>），再等一轮 Actions。')
        if fresh["last"]:
            tail += f'超过 {config.STALE_HOURS:.0f} 小时没成功采集即判为过期。'
        banners.append(f'<div class="banner bad">{head}。{tail}</div>')
    banner = "".join(banners)

    arb = compare.scan(conn, items, lock_days=config.LOCK_DAYS)
    ast = compare.stats(arb)
    arb_html = _arb_table(arb)

    # 事件清单是人工核实的事实，加载失败要报出来而不是静默让节消失
    try:
        events = eventcal.load_events()
        cal_res = eventcal.build(conn, events) if events else None
        cal_html = _calendar_section(cal_res["rows"] if cal_res else None)
    except ValueError as e:
        cal_html = ('<h2 id="calendar">事件日历</h2>'
                    f'<div class="banner bad">events.json 有问题：{html.escape(str(e))}'
                    f'</div>')
    rk = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                platform=config.LABEL_PLATFORM, items=items)
    rank_html = _rank_table(rk)

    # ---- intel 三板块：涨跌预测 / 挂单 / 涨幅雷达。
    # 每个板块独立 try/except：任何一个因为空库、表缺失、样本不足抛异常时，
    # 只丢掉自己那一节并显示一句「本节暂不可用」，不能让整页 500
    # （历史上因为一个模块崩掉导致整张看板空白过一次）。
    itemsintel = items
    dir_d = {}
    try:
        dir_d = intel.direction.build(conn, itemsintel)
        dir_ev = intel.direction.evaluate(
            intel.direction.build_pool(conn, itemsintel, horizon=7), horizon=7) \
            if len(itemsintel) else {}
        dir_html = intel.section_dir.render(dir_d, dir_ev)
    except Exception as e:  # noqa: BLE001
        dir_html = ('<h2 id="dir">涨跌预测 <span class="n">（幅度分布）</span></h2>'
                    f'<div class="banner bad">本节暂不可用：{html.escape(str(e))}</div>')
    try:
        fc_d = {"rows": dir_d.get("rows") or []}
        fc_pool = intel.forecast.samples(conn, itemsintel, horizon=7) if itemsintel else []
        fc_ev = intel.forecast.evaluate(fc_pool, horizon=7) if fc_pool else {}
        fc_preds = {}
        for r in fc_d["rows"]:
            fc_preds[r["item_id"]] = intel.forecast.predict_item(conn, r, r, horizon=7)
        fc_html = intel.section_fc.render(fc_d, fc_ev, fc_preds)
    except Exception as e:  # noqa: BLE001
        fc_html = ('<h2 id="fc">挂单 <span class="n">（成交概率）</span></h2>'
                   f'<div class="banner bad">本节暂不可用：{html.escape(str(e))}</div>')
    try:
        radar_s = intel.radar.scan(dir_d) if dir_d.get("rows") else {
            "mode": intel.radar.MODE_NONE, "rows": [], "market": {},
            "eligible": 0, "pool": 0, "scanned": 0, "note": None}
        last_radar = conn.execute(
            "SELECT ts FROM alert_log WHERE kind = 'radar' ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        radar_state = {"last_push": last_radar["ts"] if last_radar else None,
                       "today_pushed": bool(last_radar and
                         datetime.fromisoformat(last_radar["ts"]).astimezone().date()
                         == datetime.now(timezone.utc).astimezone().date())}
        radar_html = intel.section_radar.render(radar_s, radar_state)
    except Exception as e:  # noqa: BLE001
        radar_html = ('<h2 id="radar">涨幅雷达 <span class="n"></span></h2>'
                      f'<div class="banner bad">本节暂不可用：{html.escape(str(e))}</div>')
    try:
        intel_html = intel.section.render(rk)
    except Exception as e:  # noqa: BLE001
        intel_html = ''

    # 期望值必须和横截面同源（同一个 src / platform / horizon），
    # 否则「谁便宜」和「值不值得」会基于两套数据各说各话。
    ev_res = ev.build(conn, src=config.LABEL_SRC, platform=config.LABEL_PLATFORM,
                      horizon=config.HORIZON_DAYS, items=items)
    ev_html = _ev_section(ev_res)

    # 持仓账本（--buy/--sell 录入，浮动+已实现盈亏）
    positions_html = _positions_section(conn)

    # 市场概览（今日涨跌 Top + 情绪指标）
    overview_html = _market_overview_section(conn)

    # 信号准确率追踪
    sig_acc_html = _signal_accuracy_section(conn)

    # 自选分析（收藏夹全套块 + 全池选择器）
    picker_html = _item_picker_section(conn)

    # 租赁和横截面共用一份池内报价（px / cost / vol_14d），
    # smallcap.annotate 顺手把 14 天常规波动补上，grade 才有的比。
    rental_html = _rental_section(
        smallcap.annotate(list(rk.get("rows") or [])), horizon=config.HORIZON_DAYS)

    # 拉高/囤积监测与涨跌预测（两节共用一次取数循环）
    micro_html, predict_html = _micro_predict_section(conn, items)

    # K 线 · 买入分析（判定表 + K 线图，口径与上面两节同源）
    kline_html = _kline_section(conn, items)

    # 预测实证回测（walk-forward 命中率体检，与 #predict 同因子口径）
    backtest_html = _backtest_section(conn, items)

    # 配置了预算才出这一节。默认 0 表示「不筛」，不是「预算为零」——
    # 否则每个没填预算的部署都会看到一句「买不起任何一件」。
    budget = config.BUDGET_CNY
    if budget and budget > 0:
        rkb = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                     platform=config.LABEL_PLATFORM,
                                     items=items, budget=budget)
        planb = smallcap.plan(rkb, budget)
        budget_html = _budget_section(rkb, planb, budget)
    else:
        budget_html = ""
    best_swap_cell = (f"{ast['best_swap'] * 100:.1f} 折"
                      if ast["best_swap"] is not None else "—")

    # 顶部「一眼结论」：手机上不用滚动、不用横滑就能看到最重要的三个数
    top1 = rk["rows"][0] if rk.get("rows") else None
    top_name = (html.escape(top1["name"]) if top1 else "—")
    top_score = f"{top1['score']:.1f} 分" if top1 else ""
    friction = (f"{top1['friction_pct']:.1f}pt 摩擦"
                if (top1 and top1["friction_pct"] is not None) else "摩擦未知")

    # 页内跳转：只挂真实存在的锚点。空库时没有 ev / budget 两节，
    # 挂上去就是点了不动的死链，比没有导航更糟。
    jumps = [("#overview", "概览"), ("#sig-strong", "强信号"), ("#rank", "最便宜")]
    if 'id="dir"' in dir_html:
        jumps.append(("#dir", "涨跌预测"))
    if 'id="radar"' in radar_html:
        jumps.append(("#radar", "雷达"))
    if 'id="fc"' in fc_html:
        jumps.append(("#fc", "挂单"))
    if 'id="intel"' in intel_html:
        jumps.append(("#intel", "三因子"))
    if 'id="ev"' in ev_html:
        jumps.append(("#ev", "期望值"))
    jumps.append(("#positions", "持仓账本"))
    jumps.append(("#picker", "自选分析"))
    # 规划文档外链：href 是纯 URL（渲染时直接进 href="..."），
    # 与锚点条目（#picker 等）同列表混排，样式一致
    jumps.append(("../plans/", "规划文档"))
    # 租赁节常驻（年化口径不依赖数据），锚点永远有效
    jumps.append(("#rental", "租赁"))
    # 微观监测与预测两节常驻（口径说明不依赖数据）
    jumps.append(("#micro", "拉高囤积"))
    jumps.append(("#predict", "预测"))
    jumps.append(("#backtest", "预测回测"))
    jumps.append(("#kline", "买入分析"))
    # 事件清单是人工维护的事实，常驻
    jumps.append(("#calendar", "事件"))
    if 'id="budget"' in budget_html:
        jumps.append(("#budget", "小资金"))
    jumps += [("#prices", "全池价格"), ("#arb", "比价"), ("#sig-all", "全部信号"), ("#sig-acc", "信号准确率")]
    jump_html = "".join(f'<a href="{h}">{t}</a>' for h, t in jumps)

    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#d9480f">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="饰品监控">
<meta name="format-detection" content="telephone=no">
<link rel="manifest" href="manifest.json">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" type="image/png" sizes="180x180" href="icon-180.png">
<title>CS 饰品监控</title>
<link rel="stylesheet" href="style.css"></head><body><div class="wrap">
  <div class="top" id="top">
    <h1>CS 饰品价格监控</h1>
    <div class="stamp">页面 {now} · 数据 {_esc(fresh["text"])}</div>
  </div>
  <nav class="jump">{jump_html}</nav>
  {banner}
  <div class="lead">
    <div class="box">
      <div class="k">今日相对最便宜</div>
      <div class="v">{top_name}</div>
      <div class="s">{top_score} {friction}</div>
    </div>
    <div class="box">
      <div class="k">强信号</div>
      <div class="v">{len(strong)} 条</div>
      <div class="s">{"最近 " + strong[0]["ts"][5:16].replace("T", " ") if strong else "近期无"}</div>
    </div>
    <div class="box">
      <div class="k">数据时效</div>
      <div class="v {"up" if fresh["stale"] else ""}">{_esc(fresh["text"])}</div>
      <div class="s">阈值 {config.STALE_HOURS:.0f} 小时</div>
    </div>
  </div>
  {budget_html}

  <div class="cards">
    <div class="card"><div class="k">上涨</div><div class="v up">{b['up']}</div></div>
    <div class="card"><div class="k">下跌</div><div class="v down">{b['down']}</div></div>
    <div class="card"><div class="k">持平</div><div class="v">{b['flat']}</div></div>
    <div class="card"><div class="k">下跌占比</div><div class="v">{b['down_ratio']:.0f}%</div></div>
    <div class="card"><div class="k">可比标的</div><div class="v">{ast['total']}</div></div>
    <div class="card"><div class="k">扣费后有机会</div><div class="v arb-ok">{ast['realizable']}</div></div>
    <div class="card"><div class="k">最佳挂刀</div><div class="v">{best_swap_cell}</div></div>
    <div class="card"><div class="k">数据库</div><div class="v">{store.db_size_mb()}M</div></div>
  </div>

  {overview_html}

  <h2 id="sig-strong">强信号 <span class="n">（只列 strong，共 {len(strong)} 条 / 近期 {len(sigs)} 条）</span></h2>
  <ul class="sig">{strong_html or "<li class='muted'>近期没有强信号。</li>"}</ul>

  <h2 id="rank">今日横截面：谁相对最便宜 <span class="n">（前 {min(12, len(rk.get('rows') or []))} 名 / 池 {rk.get('pool', 0)} 个）</span></h2>
  {rank_html}

  {intel_html}

  {dir_html}

  {radar_html}

  {fc_html}

  {ev_html}

  {positions_html}

  {picker_html}

  {rental_html}

  {micro_html}

  {predict_html}

  {backtest_html}

  {kline_html}

  <h2 id="prices">全池价格 <span class="n">（{len(items)} 个标的）</span></h2>
  <div class="tw"><table>
    <thead><tr><th scope="col">标的</th><th scope="col" class="num">现价</th><th scope="col" class="num">24h</th>
    <th scope="col" class="num">7d</th><th scope="col" class="num">z-score</th><th scope="col" class="num">在售</th><th scope="col">60 日走势</th></tr></thead>
    <tbody>{''.join(rows_html)}</tbody>
  </table></div>

  <h2 id="arb">跨平台比价（已扣手续费）</h2>
  {arb_html}

  {cal_html}

  <h2 id="sig-all">全部信号 <span class="n">（最近 {len(sigs)} 条）</span></h2>
  <ul class="sig">{sig_html}</ul>

  {sig_acc_html}

  <a href="#top" id="back-top" title="回到顶部">↑</a>
  <footer>
    <div>推送状态：{_alert_status(conn)}</div>
    <details>
      <summary>说明与免责（点开）</summary>
      <div class="body">
        数据来源：Steam 社区市场公开端点 / BUFF 网页接口（本人自用，低频查询）。<br>
        价格为挂单价，不等于成交价；z-score 基于 30 日均值。本页面仅供个人参考，不构成任何投资建议。<br>
        跨平台价差已按各平台费率扣除卖出费（Steam 为 5% + 10%、对净额计费，非 ×0.85）；
        买入后 {config.LOCK_DAYS} 天交易冷却期内无法转售，任何"今天买今天卖"的价差都不可实现。<br>
        Steam 钱包余额不可提现、不可转账，只能用于 Steam 内消费，挂刀折扣不构成套现。
        费率随平台政策变动，可在 <code>collector/fees.py</code> 或用环境变量覆盖。<br>
        涨色 <span class="up">红</span> / 跌色 <span class="down">绿</span>，遵循国内习惯。<br>
        本页不注册 Service Worker：离线缓存会让你看到过期价格，
        比打不开更危险——宁可打开慢一点，也不给你一份三天前的"最新价"。
      </div>
    </details>
  </footer>
</div></body></html>"""


def write_item(conn, item_id: int) -> Path:
    """单标的深析页写盘（docs/item/<slug>.html）。Pages 部署整个 docs/。"""
    page = build_item(conn, item_id)
    out_dir = Path(__file__).resolve().parents[1] / "docs" / "item"
    out_dir.mkdir(parents=True, exist_ok=True)
    item = conn.execute("SELECT * FROM items WHERE id = ?",
                        (item_id,)).fetchone()
    slug = "".join(c for c in (item["cn_name"] or item["market_hash_name"])
                   if c.isalnum()) or f"item-{item_id}"
    out = out_dir / f"{slug}.html"
    out.write_text(page, encoding="utf-8")
    return out


def write(conn) -> str:
    config.DOCS_DIR.mkdir(parents=True, exist_ok=True)
    out = config.DOCS_DIR / "index.html"
    out.write_text(build(conn), encoding="utf-8")
    # 图标与 manifest：已存在就跳过，只有第一次跑会花约 1.5 秒
    icons.write(config.DOCS_DIR)
    icons.write_manifest(config.DOCS_DIR)
    # .nojekyll：GitHub Pages 默认跑 Jekyll，遇到下划线开头的文件会静默丢弃，
    # 也容易把 manifest 当模板处理。这个空文件让它原样发布。
    (config.DOCS_DIR / ".nojekyll").write_text("", encoding="utf-8")
    return str(out)
