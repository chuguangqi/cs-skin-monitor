"""页面板块 #fc：挂单成交概率。

4 KPI + 单品 10 列表（窄屏隐藏 3 列）+「成交是坏事」条。
唯一有真实信号的模型（AUC 0.58–0.77），但结论反直觉：成交是坏事。
"""
from __future__ import annotations

import html

from . import forecast


def _p(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def render(d: dict, ev: dict | None = None, preds: dict | None = None) -> str:
    rows = d.get("rows") or []
    if not rows:
        return ('<h2 id="fc">挂单 <span class="n">（成交概率）</span></h2>'
                '<div class="banner bad">数据不足，本节暂不可用：'
                '需要至少 20 个交易日的日收盘。</div>')
    ev = ev or {}
    preds = preds or {}

    k_stats = ev.get("k") or {}
    best_k = max(k_stats.items(), key=lambda kv: kv[1].get("auc") or 0)[0] \
        if k_stats else None
    auc_best = (k_stats.get(best_k or 0) or {}).get("auc") if best_k else None
    gamma = ev.get("gamma")
    auc_s = f"{auc_best:.2f}" if auc_best is not None else "—"
    gamma_s = f"{gamma:.2f}" if gamma is not None else "—"

    # 单品表：direction 行 + forecast 预测
    trs = []
    for r in rows:
        p = preds.get(r["item_id"]) or {}
        fills = p.get("fill") or {}
        k5 = fills.get(5, 0)
        sigma_s = f"{r['sigma_pct']:.1f}%" if r.get("sigma_pct") else "—"
        lp_s = f"{p['limit_price']:,.2f}" if p.get("limit_price") else "—"
        trs.append(f"""
        <tr>
          <td class="name" data-label="">{html.escape(r['name'])}</td>
          <td class="num" data-label="">¥{r['ask']:,.2f}</td>
          <td class="num m-hide" data-label="">{sigma_s}</td>
          <td class="num" data-label="">{_p(k5)}</td>
          <td class="num m-hide" data-label="">{_p(fills.get(2))}</td>
          <td class="num m-hide" data-label="">{_p(fills.get(8))}</td>
          <td class="num" data-label="">{lp_s}</td>
          <td data-label="">{html.escape(p.get('cond') or '')}</td>
          <td class="m-hide" data-label="">{html.escape(p.get('action') or '')}</td>
        </tr>""")

    k_table = ""
    if k_stats:
        k_rows = []
        for k, s in sorted(k_stats.items()):
            auc_s = f"{s['auc']:.3f}" if s.get("auc") is not None else "—"
            k_rows.append(
                f"<tr><td>{k}%</td><td class='num'>{auc_s}</td>"
                f"<td class='num'>{_p(s.get('pred'))}</td>"
                f"<td class='num'>{_p(s.get('act'))}</td>"
                f"<td class='num'>{s.get('n')}</td></tr>")
        k_table = f"""
        <h3>分档成绩单（走前检验，n={ev.get('n', 0)}）</h3>
        <div class="tw"><table>
          <thead><tr><th scope="col">压价幅度</th><th scope="col" class="num">AUC</th>
          <th scope="col" class="num">预测成交</th><th scope="col" class="num">实际成交</th>
          <th scope="col" class="num">样本</th></tr></thead>
          <tbody>{''.join(k_rows)}</tbody>
        </table></div>"""

    return f"""
  <h2 id="fc">挂单 <span class="n">（成交概率 · 7 天 · 压价 5% 主口径）</span></h2>
  <div class="banner warn">⚠️ <b>成交是坏事。</b>实证：成交组 7 天净收益
  <b>−11.9%</b>（n=699），未成交组 <b>−7.2%</b>（n=3,676）。挂单成交说明价格
  继续跌到了你的价位，你接的是下跌中的刀；没成交说明它涨走了，而你不该追。
  「挂单等待」在普跌行情里是负期望。</div>
  <div class="cards">
    <div class="card"><div class="k">最佳压价档 AUC</div>
      <div class="v">{auc_s}</div></div>
    <div class="card"><div class="k">再校准系数 γ</div>
      <div class="v">{gamma_s}</div></div>
    <div class="card"><div class="k">成交组 7 天净收益</div>
      <div class="v down">−11.9%</div></div>
    <div class="card"><div class="k">未成交组 7 天净收益</div>
      <div class="v down">−7.2%</div></div>
  </div>
  <div class="tw"><table>
    <thead><tr><th scope="col">标的</th><th scope="col" class="num">现价</th>
    <th scope="col" class="num m-hide">日波动</th><th scope="col" class="num">成交率(5%)</th>
    <th scope="col" class="num m-hide">成交率(2%)</th><th scope="col" class="num m-hide">成交率(8%)</th>
    <th scope="col" class="num">挂单价</th><th scope="col">条件</th>
    <th scope="col" class="m-hide">动作</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>
  {k_table}
  <p class="muted">AUC 0.58–0.77 是真有区分度的（本项目唯一有信号的模型），
  但「能不能成交」与「该不该买」是两件事：成交概率高 ≠ 期望收益为正。</p>"""
