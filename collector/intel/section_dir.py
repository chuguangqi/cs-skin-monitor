"""页面板块 #dir：涨跌预测（幅度分布）。

结论条 + 4 KPI + 警告条 + 概率表 + 成绩单。
文案纪律（交接文档 §3.2）：p_up5 只能排序不能报数；30 天只展示中位与区间。
"""
from __future__ import annotations

import html

from . import direction


def _p_or_dash(p) -> str:
    return "—" if p is None else f"{p * 100:.1f}%"


def render(d: dict, evals: dict | None = None) -> str:
    rows = d.get("rows") or []
    if not rows:
        return ('<h2 id="dir">涨跌预测 <span class="n">（幅度分布）</span></h2>'
                '<div class="banner bad">数据不足，本节暂不可用：'
                '需要至少 20 个交易日的日收盘。</div>')
    ev = evals or {}
    med_nets = [r["med_net"] for r in rows]
    med_med = sorted(med_nets)[len(med_nets) // 2]
    up_med = sorted(r["p_up5"] for r in rows)[len(rows) // 2]
    drop_med = sorted(r["p_drop5"] for r in rows)[len(rows) // 2]
    span_med = sorted(r["span_pct"] for r in rows)[len(rows) // 2]
    h = d.get("h_main", 7)

    warn = ''
    if d.get("market_note"):
        warn += f'<div class="banner warn">{html.escape(d["market_note"])}</div>'
    if d.get("regime_note"):
        warn += f'<div class="banner warn">{html.escape(d["regime_note"])}</div>'
    warn += ('<div class="banner warn">⚠️ 幅度分布不是方向预测：单品「涨还是跌」'
             '已被数据证伪（7 天方向准确率 64.5%，低于永远猜跌的 68.7%）。'
             '区间与中位可用；「涨 5% 概率」只能排序，不能当上涨概率报数。</div>')

    trs = []
    med_cls = "down" if med_med < 0 else ""
    for r in sorted(rows, key=lambda x: -(x["p_up5"] - x["p_drop5"])):
        band = r.get("band") or [0, 0, 0]
        trs.append(f"""
        <tr>
          <td class="name" data-label="">{html.escape(r['name'])}</td>
          <td class="num" data-label="">¥{r['ask']:,.2f}</td>
          <td class="num" data-label="">{r['med_net'] * 100:+.1f}%</td>
          <td class="num m-hide" data-label="">¥{band[0]:,.2f} ~ ¥{band[2]:,.2f}</td>
          <td class="num m-hide" data-label="">{r['span_pct']:.1f}%</td>
          <td class="num" data-label="">{_p_or_dash(r['p_up5'])}</td>
          <td class="num" data-label="">{_p_or_dash(r['p_drop5'])}</td>
          <td class="num m-hide" data-label="">{_p_or_dash(r.get('p_up'))}</td>
          <td class="num m-hide" data-label="">{r.get('long_med') and f"{r['long_med'] * 100:+.1f}%" or '—'}</td>
          <td data-label="">{html.escape(r['trend'])}</td>
        </tr>""")
    table = f"""
    <div class="tw"><table>
      <thead><tr><th scope="col">标的</th><th scope="col" class="num">现价</th>
      <th scope="col" class="num">{h}天中位</th><th scope="col" class="num m-hide">区间</th>
      <th scope="col" class="num m-hide">宽度</th><th scope="col" class="num">涨5%</th>
      <th scope="col" class="num">跌5%</th><th scope="col" class="num m-hide">收涨</th>
      <th scope="col" class="num m-hide">30天中位</th><th scope="col">趋势</th>
      </tr></thead>
      <tbody>{''.join(trs)}</tbody>
    </table></div>"""

    # 成绩单（走前检验）
    score = ""
    if ev.get("n", 0) >= 30:
        bins = [b for b in (ev.get("bins_drop5") or []) if b["n"] >= 30]
        bin_rows = "".join(
            f"<tr><td>{b['lo']}%–{b['hi']}%</td><td class='num'>{b['pred']}%</td>"
            f"<td class='num'>{b['act']}%</td><td class='num'>{b['n']}</td></tr>"
            for b in bins)
        score = f"""
        <h3>成绩单（走前检验，n={ev['n']}）</h3>
        <div class="tw"><table>
          <thead><tr><th scope="col">预测跌5%分桶</th><th scope="col" class="num">预测</th>
          <th scope="col" class="num">实际</th><th scope="col" class="num">样本</th></tr></thead>
          <tbody>{bin_rows}</tbody>
        </table></div>
        <p class="muted">区间覆盖 {ev.get('cover') and f"{ev['cover'] * 100:.1f}%" or '—'} ·
        方向命中 {ev.get('hit') and f"{ev['hit'] * 100:.1f}%" or '—'} ·
        IC {ev.get('ic') and f"{ev['ic']:+.3f}" or '—'}（IC≈0 与「永远猜跌」基线
        68.7% 一起读：方向信息不在价格里）</p>"""

    return f"""
  <h2 id="dir">涨跌预测 <span class="n">（幅度分布 · {h} 天为主口径 ·
  池 {d.get('coverage', {}).get('n', 0)} 只）</span></h2>
  {warn}
  <div class="cards">
    <div class="card"><div class="k">{h}天中位净收益</div>
      <div class="v {med_cls}">{med_med * 100:+.1f}%</div></div>
    <div class="card"><div class="k">涨5%概率中位</div>
      <div class="v">{up_med * 100:.1f}%</div></div>
    <div class="card"><div class="k">跌5%概率中位</div>
      <div class="v down">{drop_med * 100:.1f}%</div></div>
    <div class="card"><div class="k">区间宽度中位</div>
      <div class="v">{span_med:.1f}%</div></div>
  </div>
  {table}
  {score}
  <p class="muted">口径：med_net = 中位预测价 ÷ 现价 − 1，<b>不扣费</b>；
  与「期望值」板块的净收益（扣 BUFF 手续费）相差约 4 个点，是定义不同不是 bug。
  30 天只展示中位（尾部概率低估 11 个点，已知缺陷）。</p>"""
