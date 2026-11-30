"""生成单文件静态看板（docs/index.html），不依赖任何前端框架或 CDN。"""
import html
from datetime import datetime, timezone

from . import compare, config, cross_section, fees, indicators, store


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
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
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


LEVEL_CN = {"strong": "强", "notice": "提示", "watch": "观察"}


def _sig_row(s) -> str:
    level = s["level"] if s["level"] in LEVEL_CN else "watch"
    when = s["ts"][:16].replace("T", " ")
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
          <td class="name">{html.escape(r['name'])}
            <span class="sub">{html.escape(r['category'] or '')} · {'/'.join(r['platforms'])}</span></td>
          <td class="route">{html.escape(fees.label(r['buy_src']))} ¥{r['buy_price']:,.2f}
            <span class="arrow">→</span>{html.escape(fees.label(r['sell_src']))} ¥{r['sell_price']:,.2f}</td>
          <td class="num muted">{r['gross_pct']:+.1f}%</td>
          <td class="num {'arb-ok' if r['realizable'] else ('arb-bad' if r['net_pct'] < 0 else '')}">
            {r['net_pct']:+.1f}%</td>
          <td class="num muted">−{r['fee_drag']:.1f}pt</td>
          <td class="num {swap_cls}">{swap_cell}</td>
          <td><span class="tag {cls}">{label}</span></td>
        </tr>""")
    return f"""
  <table>
    <thead><tr><th>标的</th><th>买入 → 卖出</th><th class="num">名义价差</th>
    <th class="num">扣费后</th><th class="num">费损</th><th class="num">挂刀</th><th>结论</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table>
  <p class="hint">「名义价差」是两个挂单价直接相减，看着漂亮但没有意义；
  「扣费后」才是买入成本与卖出净收入之差。费损 = 两者相差的百分点。
  「挂刀」= 买入成本 ÷ Steam 卖出后实得余额，数字越小越划算。</p>"""


def _rank_table(res, limit: int = 12) -> str:
    """当日横截面。分数是相对便宜程度，不是收益预测——标题与提示都要写清。"""
    if not res.get("rows"):
        return ("<p class='muted empty'>暂无可比较的报价。横截面需要同一时点上至少"
                "两个标的的卖一价与买一价；库里没有满足条件的数据时这里为空。</p>")
    trs = []
    for r in res["rows"][:limit]:
        raw = r["raw"]
        share = "—" if raw["value"] is None else f"{(1 - raw['value']) * 100:.0f}%"
        peer = "—" if raw["peer"] is None else f"{-raw['peer'] * 100:+.1f}%"
        dem = "—" if raw["demand"] is None else f"{raw['demand']:.2f}"
        fr = "—" if r["friction_pct"] is None else f"{r['friction_pct']:.2f}pt"
        tags = "".join(f"<span class='tag warn'>{html.escape(t)}</span> " for t in r["flags"])
        trs.append(f"""
        <tr class="{'rk-top' if r['rank'] <= 3 else ''}">
          <td class="num">{r['rank']}</td>
          <td class="name">{html.escape(r['name'])}
            <span class="sub">{html.escape(r['category'] or '')}</span></td>
          <td class="num rk-score">{r['score']:.1f}</td>
          <td class="num">¥{r['px']:,.2f}</td>
          <td class="num">{share}</td>
          <td class="num">{peer}</td>
          <td class="num">{dem}</td>
          <td class="num">{fr}</td>
          <td>{tags or '<span class="muted">—</span>'}</td>
        </tr>""")
    deg = ""
    if res.get("degenerate"):
        names = "、".join(cross_section.SIGNAL_CN[k] for k in res["degenerate"])
        deg = f"<br>今日无区分力、已退出加权的信号：{html.escape(names)}（全池取值几乎相同）。"
    exc = ""
    if res.get("excluded"):
        exc = f"<br>已排除 {len(res['excluded'])} 个报价超时或无比价的标的。"
    return f"""
  <table>
    <thead><tr><th class="num">#</th><th>标的</th><th class="num">综合分</th>
    <th class="num">现价</th><th class="num">60 日分位</th><th class="num">相对板块</th>
    <th class="num">买/卖</th><th class="num">摩擦</th><th>标记</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table>
  <p class="hint">「综合分」= 六个信号在池内的等权百分位：自身估值分位（越低越好）、
  板块内相对（比同板块多跌多少）、买盘压力（求购/在售）、挂单收缩、跨平台折价、低摩擦。
  等权是刻意的——一个时点几十条观测拟合不出可信权重，等权至少让每一分都能追到来源。
  <br><b>这是同一时点的相对便宜程度，不是涨跌预测。</b>价格便宜可以更便宜；
  「摩擦」那一列（买卖价差 + 双边手续费）才是真正的门槛，价格不涨过这个数，买了就是亏。{deg}{exc}</p>"""


def build(conn) -> str:
    items = store.active_items(conn)
    b = indicators.breadth(conn)
    rows_html = []
    for it in items:
        st = indicators.compute(conn, it["id"])
        if not st:
            rows_html.append(
                f"<tr><td>{html.escape(it['cn_name'] or it['market_hash_name'])}</td>"
                f"<td colspan='6' class='muted'>数据不足（至少需要 2 个采集点）</td></tr>")
            continue
        name = html.escape(it["cn_name"] or it["market_hash_name"])
        rows_html.append(f"""
        <tr>
          <td class="name">{name}<span class="sub">{html.escape(it['category'] or '')}</span></td>
          <td class="num">¥{st['last']:,.2f}</td>
          <td class="num {_cls(st['chg_24h'])}">{_fmt(st['chg_24h'])}</td>
          <td class="num {_cls(st['chg_7d'])}">{_fmt(st['chg_7d'])}</td>
          <td class="num {'zhi' if abs(st['zscore']) >= config.TH_ZSCORE else ''}">{st['zscore']:+.2f}</td>
          <td class="num">{st['sell_cnt'] if st['sell_cnt'] is not None else '—'}</td>
          <td>{_spark(st['spark'])}</td>
        </tr>""")

    sigs = store.recent_signals(conn, limit=25)
    sig_html = "".join(_sig_row(s) for s in sigs) \
        or "<li class='muted'>暂无信号（数据量够了才会触发）</li>"

    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    demo = "selftest" in config.DB_PATH.name
    banner = ('<div class="banner">⚠️ 当前为自测合成数据，仅用于验证链路，不是真实行情。'
              '真实数据在 Actions 跑完 --fetch 后覆盖本页。</div>') if demo else ""

    arb = compare.scan(conn, items, lock_days=config.LOCK_DAYS)
    ast = compare.stats(arb)
    arb_html = _arb_table(arb)
    rk = cross_section.rank_any(conn, src=config.LABEL_SRC,
                                platform=config.LABEL_PLATFORM, items=items)
    rank_html = _rank_table(rk)
    best_swap_cell = (f"{ast['best_swap'] * 100:.1f} 折"
                      if ast["best_swap"] is not None else "—")
    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CS 饰品监控</title>
<style>
  :root {{ --bg:#f6f7f9; --card:#fff; --line:#e5e7eb; --txt:#1f2328; --muted:#6b7280;
           --up:#d9480f; --down:#2f9e44; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:20px; background:var(--bg); color:var(--txt);
          font:14px/1.6 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:1080px; margin:0 auto; }}
  h1 {{ font-size:18px; margin:0 0 4px; }}
  .stamp {{ color:var(--muted); font-size:12px; margin-bottom:16px; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(120px,1fr)); gap:10px; margin-bottom:16px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }}
  .card .k {{ color:var(--muted); font-size:12px; }}
  .card .v {{ font-size:20px; font-weight:600; margin-top:2px; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card);
           border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
  th {{ text-align:left; font-weight:500; color:var(--muted); font-size:12px;
        padding:10px 12px; border-bottom:1px solid var(--line); background:#fafbfc; }}
  td {{ padding:10px 12px; border-bottom:1px solid var(--line); }}
  tr:last-child td {{ border-bottom:0; }}
  .name {{ font-weight:500; }}
  .name .sub {{ display:block; color:var(--muted); font-size:11px; font-weight:400; }}
  .num {{ font-variant-numeric:tabular-nums; text-align:right; white-space:nowrap; }}
  .up {{ color:var(--up); }} .down {{ color:var(--down); }} .flat {{ color:var(--muted); }}
  .zhi {{ font-weight:700; color:#5f3dc4; }}
  .muted {{ color:var(--muted); }}
  h2 {{ font-size:14px; margin:22px 0 8px; }}
  ul.sig {{ list-style:none; padding:0; margin:0; background:var(--card);
            border:1px solid var(--line); border-radius:10px; }}
  ul.sig li {{ padding:9px 12px; border-bottom:1px solid var(--line); }}
  ul.sig li:last-child {{ border-bottom:0; }}
  .lv {{ display:inline-block; font-size:11px; padding:1px 6px; border-radius:4px;
         margin-right:6px; color:#fff; }}
  .lv.strong {{ background:#d9480f; }} .lv.notice {{ background:#f59f00; }}
  .lv.watch {{ background:#4dabf7; }}
  .stime {{ color:var(--muted); font-size:11px; margin-right:8px; }}
  footer {{ color:var(--muted); font-size:11px; margin-top:18px; line-height:1.7; }}
  .banner {{ background:#fff4e6; border:1px solid #ffd8a8; color:#a8560b;
             padding:8px 12px; border-radius:8px; font-size:12px; margin-bottom:14px; }}
  .arb-ok {{ color:#1c7ed6; font-weight:600; }}
  .arb-bad {{ color:var(--muted); }}
  .arb-yes {{ background:#f1f8ff; }}
  .rk-score {{ font-weight:600; color:#1c7ed6; }}
  .rk-top {{ background:#f8fbff; }}
  .tag.warn {{ background:#fff4e6; color:#a8560b; }}
  .route {{ font-size:12px; white-space:nowrap; }}
  .route .arrow {{ color:var(--muted); margin:0 5px; }}
  .tag {{ display:inline-block; font-size:11px; padding:1px 6px; border-radius:4px; white-space:nowrap; }}
  .tag.yes {{ background:#d0ebff; color:#1864ab; }}
  .tag.stale {{ background:#f1f3f5; color:#868e96; }}
  .tag.no {{ background:transparent; color:var(--muted); }}
  .hint {{ color:var(--muted); font-size:11px; margin:8px 0 0; line-height:1.7; }}
  .empty {{ padding:14px; background:var(--card); border:1px solid var(--line);
            border-radius:10px; margin:0; }}
</style></head><body><div class="wrap">
  <h1>CS 饰品价格监控</h1>
  {banner}
  <div class="stamp">更新于 {now} · 标的 {b['total']} 个 · 数据源 Steam{'+BUFF' if config.BUFF_COOKIE else ''}</div>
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
  <table>
    <thead><tr><th>标的</th><th class="num">现价</th><th class="num">24h</th>
    <th class="num">7d</th><th class="num">z-score</th><th class="num">在售</th><th>60 日走势</th></tr></thead>
    <tbody>{''.join(rows_html)}</tbody>
  </table>
  <h2>今日横截面：谁相对最便宜</h2>
  {rank_html}
  <h2>跨平台比价（已扣手续费）</h2>
  {arb_html}
  <h2>最新信号</h2>
  <ul class="sig">{sig_html}</ul>
  <footer>
    数据来源：Steam 社区市场公开端点 / BUFF 网页接口（本人自用，低频查询）。<br>
    价格为挂单价，不等于成交价；z-score 基于 30 日均值。本页面仅供个人参考，不构成任何投资建议。<br>
    跨平台价差已按各平台费率扣除卖出费（Steam 为 5% + 10%、对净额计费，非 ×0.85）；
    买入后 {config.LOCK_DAYS} 天交易冷却期内无法转售，任何"今天买今天卖"的价差都不可实现。<br>
    Steam 钱包余额不可提现、不可转账，只能用于 Steam 内消费，挂刀折扣不构成套现。
    费率随平台政策变动，可在 <code>collector/fees.py</code> 或用环境变量覆盖。<br>
    涨色 <span class="up">红</span> / 跌色 <span class="down">绿</span>，遵循国内习惯。
  </footer>
</div></body></html>"""


def write(conn) -> str:
    config.DOCS_DIR.mkdir(parents=True, exist_ok=True)
    out = config.DOCS_DIR / "index.html"
    out.write_text(build(conn), encoding="utf-8")
    return str(out)
