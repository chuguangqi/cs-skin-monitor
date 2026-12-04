"""页面板块 #intel：旧三因子研判（已降级为参考）。

交接文档 §5：这一节在 direction/radar/forecast 上线后降级——三因子是
「相对便宜」的横截面口径，不含时间维度推断；涨跌预测与挂单成交概率
才是新的主角。这里保留它做对照，标题写明「已降级为参考」。
"""
from __future__ import annotations

import html

from .. import cross_section


def render(rk: dict) -> str:
    rows = rk.get("rows") or []
    if not rows:
        return ''
    trs = []
    for r in rows[:12]:
        parts = " · ".join(
            f"{cross_section.SIGNAL_CN[k]} {r['parts'][k]:.0f}"
            for k in r.get("used", [])[:3])
        trs.append(f"""
        <tr>
          <td class="num" data-label="">{r['rank']}</td>
          <td class="name" data-label="">{html.escape(r['name'])}</td>
          <td class="num" data-label="">{r['score']:.1f}</td>
          <td class="num m-hide" data-label="">{r['px']:,.2f}</td>
          <td class="num m-hide" data-label="">{r['friction_pct'] and f"{r['friction_pct']:.1f}pt" or '—'}</td>
          <td data-label="">{html.escape(parts)}</td>
        </tr>""")
    return f"""
  <h2 id="intel">三因子研判 <span class="n">（已降级为参考）</span></h2>
  <p class="muted">旧的「谁相对便宜」横截面口径。主角已换成「涨跌预测」（幅度分布）
  与「挂单」（成交概率）两节，本节只作对照。</p>
  <div class="tw"><table>
    <thead><tr><th scope="col" class="num">名次</th><th scope="col">标的</th>
    <th scope="col" class="num">综合分</th><th scope="col" class="num m-hide">现价</th>
    <th scope="col" class="num m-hide">摩擦</th><th scope="col">主要信号</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>"""
