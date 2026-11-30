"""生成单文件静态看板（docs/index.html），不依赖任何前端框架或 CDN。"""
import html
from datetime import datetime, timezone

from . import config, indicators, store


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
</style></head><body><div class="wrap">
  <h1>CS 饰品价格监控</h1>
  {banner}
  <div class="stamp">更新于 {now} · 标的 {b['total']} 个 · 数据源 Steam{'+BUFF' if config.BUFF_COOKIE else ''}</div>
  <div class="cards">
    <div class="card"><div class="k">上涨</div><div class="v up">{b['up']}</div></div>
    <div class="card"><div class="k">下跌</div><div class="v down">{b['down']}</div></div>
    <div class="card"><div class="k">持平</div><div class="v">{b['flat']}</div></div>
    <div class="card"><div class="k">下跌占比</div><div class="v">{b['down_ratio']:.0f}%</div></div>
    <div class="card"><div class="k">数据库</div><div class="v">{store.db_size_mb()}M</div></div>
  </div>
  <table>
    <thead><tr><th>标的</th><th class="num">现价</th><th class="num">24h</th>
    <th class="num">7d</th><th class="num">z-score</th><th class="num">在售</th><th>60 日走势</th></tr></thead>
    <tbody>{''.join(rows_html)}</tbody>
  </table>
  <h2>最新信号</h2>
  <ul class="sig">{sig_html}</ul>
  <footer>
    数据来源：Steam 社区市场公开端点 / BUFF 网页接口（本人自用，低频查询）。<br>
    价格为挂单价，不等于成交价；z-score 基于 30 日均值。本页面仅供个人参考，不构成任何投资建议。<br>
    涨色 <span class="up">红</span> / 跌色 <span class="down">绿</span>，遵循国内习惯。
  </footer>
</div></body></html>"""


def write(conn) -> str:
    config.DOCS_DIR.mkdir(parents=True, exist_ok=True)
    out = config.DOCS_DIR / "index.html"
    out.write_text(build(conn), encoding="utf-8")
    return str(out)
