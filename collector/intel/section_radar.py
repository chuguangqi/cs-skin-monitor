"""页面板块 #radar：涨幅雷达。

状态条（今天推没推、上次推了啥）+ 名单 + 规则说明。
名单是「波动描述上的相对强势」，不是买入建议——警告条必须常驻。
"""
from __future__ import annotations

import html
from datetime import datetime, timezone

from . import radar


def render(s: dict, push_state: dict | None = None) -> str:
    rows = s.get("rows") or []
    mode = s.get("mode", radar.MODE_NONE)
    state = push_state or {}

    if not rows:
        return f"""
  <h2 id="radar">涨幅雷达 <span class="n">（{mode_cn(mode)}）</span></h2>
  <div class="banner warn">本轮没有达标候选（绝对模式要求 p_up5 ≥
  {config_min_p()}%、中位非负、区间宽 ≤ 35%）。相对模式也没给出名单时，
  说明全池今天都在弱势——这本身就是信息。</div>"""

    trs = []
    for r in rows:
        lp = r.get("limit_price")
        lp_s = f"¥{lp:,.2f}" if lp else "—"
        trs.append(f"""
        <tr>
          <td class="num" data-label="">{r.get('radar_rank')}</td>
          <td class="name" data-label="">{html.escape(r['name'])}</td>
          <td class="num" data-label="">¥{r['ask']:,.2f}</td>
          <td class="num" data-label="">{r['med_net'] * 100:+.1f}%</td>
          <td class="num m-hide" data-label="">{r['band'][0]:,.2f} ~ {r['band'][2]:,.2f}</td>
          <td class="num m-hide" data-label="">{r['span_pct']:.1f}%</td>
          <td class="num" data-label="">{r['p_up5'] * 100:.1f}%</td>
          <td class="num" data-label="">{r['p_drop5'] * 100:.1f}%</td>
          <td class="num" data-label="">{lp_s}</td>
        </tr>""")

    last_push = state.get("last_push")
    last_s = "从未推送"
    if last_push:
        try:
            last_s = datetime.fromisoformat(last_push).astimezone().strftime("%m-%d %H:%M")
        except Exception:
            last_s = str(last_push)[:16]
    mode_note = {
        radar.MODE_UP: "绝对达标模式：p_up5 ≥ 门槛且中位非负。",
        radar.MODE_RELATIVE: ("<b>相对模式</b>：绝对达标没有标的，按「跌得最少 + "
                              "区间最窄」给了 3 只——这是同池相对排序，"
                              "<b>不是会涨的名单</b>。"),
    }.get(mode, "")

    return f"""
  <h2 id="radar">涨幅雷达 <span class="n">（{mode_cn(mode)} · 池 {s.get('pool', 0)} 只 ·
  达标 {s.get('eligible', 0)} 只）</span></h2>
  <div class="banner warn">⚠️ <b>这不是会涨的名单。</b>单品方向已被数据证伪
  （7 天方向准确率 64.5%，低于永远猜跌的 68.7%）。这是波动描述上的相对强势，
  「涨 5% 概率」只能排序，不能当上涨概率报数。</div>
  <div class="tw"><table>
    <thead><tr><th scope="col" class="num">#</th><th scope="col">标的</th>
    <th scope="col" class="num">现价</th><th scope="col" class="num">7天中位</th>
    <th scope="col" class="num m-hide">区间</th><th scope="col" class="num m-hide">宽度</th>
    <th scope="col" class="num">涨5%</th><th scope="col" class="num">跌5%</th>
    <th scope="col" class="num">挂单价</th></tr></thead>
    <tbody>{''.join(trs)}</tbody>
  </table></div>
  <p class="muted">推送状态：今日 {state.get('today_pushed') and '已推送' or '未推送'} ·
  上次推送 {last_s} · 冷却 {cooldown_h()} 小时 · 每天 {radar_hour()} 点后推一条</p>
  <p class="muted">规则：{mode_note}挂单价 = 现价下方 0.4σ√7（不低于区间下界）。
  挂单成交是坏事（成交组 7 天净收益 −11.9%），这条与本名单一起读。</p>"""


def mode_cn(mode: str) -> str:
    return {"up": "绝对达标", "relative": "相对排序", "none": "无候选"}.get(mode, mode)


def config_min_p() -> str:
    from .. import config
    return f"{config.RADAR_MIN_P:.0f}"


def cooldown_h() -> str:
    from .. import config
    return f"{config.RADAR_COOLDOWN_H:.0f}"


def radar_hour() -> str:
    from .. import config
    return f"{config.RADAR_HOUR}"
