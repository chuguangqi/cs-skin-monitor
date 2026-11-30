"""推送策略：决定「发不发、发几条、什么时候发」，然后交给 channels 发出去。

这一层存在的理由是一个具体的失败模式：每小时跑一次、每次几十个标的，
如果每条信号都推，一天能收到上百条。人不会读完，只会把通知关掉——
关掉之后，真正重要的那条也收不到了。所以：

1. **分级**：strong 立即推；notice / watch 攒到每日一条。
2. **静默**：夜里只放 strong（可关闭）。
3. **去重**：同一标的同一规则 18 小时内只推一次；只认「推送成功」的记录，
   失败的要重试——否则一次网络抖动就吃掉一条信号。
4. **限量**：单条消息最多 12 行 / 1500 字，超出的写「还有 N 条」。
   手机通知栏只显示前两行，长消息等于没发。
5. **带链接**：末尾附看板地址，点通知直接跳到页面看全貌。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import channels, config, store

LEVEL_ICON = {"strong": "🔴", "notice": "🟡", "watch": "🔵"}
LEVEL_CN = {"strong": "强", "notice": "提示", "watch": "观察"}
LEVEL_RANK = {"strong": 3, "notice": 2, "watch": 1}


@dataclass
class Batch:
    kind: str                       # immediate / digest
    title: str
    body: str
    signals: list


# ---------------------------------------------------------------- 时间窗
def local_now(now=None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone()


def in_quiet_hours(now=None) -> bool:
    """跨零点的静默窗口，例如 23 → 8 表示 [23,24) ∪ [0,8)。"""
    h = local_now(now).hour
    lo, hi = config.QUIET_FROM, config.QUIET_TO
    if lo == hi:
        return False
    if lo < hi:
        return lo <= h < hi
    return h >= lo or h < hi


def is_digest_hour(now=None) -> bool:
    return local_now(now).hour == config.ALERT_DIGEST_HOUR


# ---------------------------------------------------------------- 文本
def _one(s) -> str:
    return f"{LEVEL_ICON.get(s['level'], '•')} {s['message']}"


def _clip(lines: list[str], max_lines: int, max_chars: int) -> tuple[list[str], int]:
    """按行数和字数双上限截断，返回 (保留的行, 被截掉的条数)。"""
    kept, used = [], 0
    for i, line in enumerate(lines):
        if len(kept) >= max_lines:
            return kept, len(lines) - i
        if used + len(line) + 1 > max_chars:
            return kept, len(lines) - i
        kept.append(line)
        used += len(line) + 1
    return kept, 0


def compose(kind: str, sigs: list, breadth=None, *, top: list | None = None,
            now=None) -> Batch:
    """把一组信号拼成一条可读的消息。

    top 是当日横截面前三名，用于日报——只看信号不看价格位置，
    等于知道「刚才有人跑」，不知道「现在该看哪个」。
    """
    when = local_now(now).strftime("%m-%d %H:%M")
    n_strong = sum(1 for s in sigs if s["level"] == "strong")

    if kind == "immediate":
        title = f"饰品预警 {len(sigs)} 条" + (f"（强 {n_strong}）" if n_strong else "")
    else:
        title = f"饰品日报 {when}" + (f"（强 {n_strong}）" if n_strong else "")

    lines = [_one(s) for s in sigs]
    kept, dropped = _clip(lines, config.ALERT_MAX_LINES,
                          max(400, config.ALERT_MAX_CHARS - 200))
    body = list(kept)
    if dropped:
        body.append(f"……还有 {dropped} 条，完整列表见看板")

    tail = []
    if breadth and breadth.get("up") is not None:
        tail.append(f"大盘：涨 {breadth['up']} / 跌 {breadth['down']} / "
                    f"平 {breadth['flat']}（下跌占比 {breadth['down_ratio']:.0f}%）")
    if top:
        names = "、".join(f"{t['name']}（{t['score']:.0f} 分）" for t in top[:3])
        tail.append(f"今日相对最便宜：{names}")
    if config.PAGE_URL:
        tail.append(config.PAGE_URL)
    if tail:
        body.append("")
        body.extend(tail)

    return Batch(kind=kind, title=title, body="\n".join(body), signals=sigs)


# ---------------------------------------------------------------- 决策
def _norm(s) -> dict:
    """Signal 对象或 dict 统一成 dict。去重需要 item_id，这里一并补齐。"""
    if isinstance(s, dict):
        return {"item_id": s.get("item_id"), "rule": s["rule"],
                "level": s.get("level", "watch"), "message": s["message"]}
    return {"item_id": getattr(s, "item_id", None), "rule": s.rule,
            "level": s.level, "message": s.message}


def decide(sigs: list, *, conn=None, now=None) -> dict:
    """分级 + 静默 + 去重。返回 {immediate, digest, held, quiet}。"""
    now = now or datetime.now(timezone.utc)
    quiet = in_quiet_hours(now)
    since = (now - timedelta(hours=config.ALERT_DEDUPE_H)).isoformat()

    immediate, digest, held = [], [], []
    for s in sigs:
        row = _norm(s)
        # 全局信号（item_id=None，例如「数据源全挂」）也要去重，
        # 否则数据源挂一整晚就会每小时推一次同样的话。
        if conn is not None and store.alerted_recently(
                conn, row["item_id"], row["rule"], since):
            continue

        if row["level"] == "strong":
            if quiet and config.QUIET_BLOCK_STRONG:
                held.append(row)
            else:
                immediate.append(row)
        elif quiet:
            held.append(row)
        else:
            digest.append(row)

    return {"immediate": immediate, "digest": digest, "held": held, "quiet": quiet}


def digest_backlog(conn, *, now=None) -> list[dict]:
    """过去 24 小时命中、但还没成功推送过的信号（每个标的每条规则只取最新一条）。"""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=config.ALERT_DIGEST_LOOKBACK_H)).isoformat()
    rows = conn.execute(
        """SELECT s.id, s.item_id, s.ts, s.rule, s.level, s.message,
                  COALESCE(i.cn_name, i.market_hash_name) AS name
           FROM signals s LEFT JOIN items i ON i.id = s.item_id
           WHERE s.ts >= ? ORDER BY s.ts DESC""",
        (since,),
    ).fetchall()

    seen, out = set(), []
    for r in rows:
        key = (r["item_id"], r["rule"])
        if key in seen:
            continue
        seen.add(key)
        if r["item_id"] is not None and store.alerted_recently(
                conn, r["item_id"], r["rule"], since):
            continue
        out.append({"item_id": r["item_id"], "rule": r["rule"],
                    "level": r["level"], "message": r["message"]})
    out.sort(key=lambda x: -LEVEL_RANK.get(x["level"], 0))
    return out


# ---------------------------------------------------------------- 发送
def _deliver_batch(conn, batch: Batch, chans: list[dict], *,
                   dry_run: bool, post=None, mail=None) -> list[str]:
    report = []
    for ch in chans:
        limit = channels.max_chars(ch["key"])
        body = batch.body
        if len(body) > limit:
            body = body[:limit - 20] + "\n……（已截断，见看板）"
        ok, detail = channels.deliver(ch, batch.title, body, post=post, mail=mail)
        report.append(f"{ch['label']}:{'ok' if ok else 'ERR ' + detail}")
        if conn is not None:
            head = batch.signals[0] if batch.signals else {}
            store.save_alert(conn, kind=batch.kind,
                             rule=head.get("rule", "batch"),
                             level=head.get("level", "notice"),
                             channel=ch["key"], ok=ok, detail=detail,
                             item_id=head.get("item_id"))
    return report


def send(signals, breadth=None, conn=None, *, now=None, top=None,
         post=None, mail=None) -> str:
    """入口。返回一句人话描述发了什么。"""
    chans = channels.configured()

    if not signals and not (conn and is_digest_hour(now)):
        return "无新信号，不推送"

    batches: list[Batch] = []
    with_conn = conn
    plan = decide(signals, conn=with_conn, now=now) if signals else \
        {"immediate": [], "digest": [], "held": [], "quiet": in_quiet_hours(now)}

    if plan["immediate"]:
        batches.append(compose("immediate", plan["immediate"], breadth, now=now))

    # 日报：到点才发，且要把「之前几轮攒下、还没通知过」的一起带上。
    # 不给这层兜底的话，一条 notice 信号如果在静默时段命中、之后又没再命中，
    # 就永远不会出现在任何一条消息里——它确实进了库，但你永远不知道。
    if conn is not None and is_digest_hour(now) and not plan["quiet"]:
        pool = plan["digest"] or digest_backlog(conn, now=now)
        if pool:
            batches.append(compose("digest", pool, breadth, top=top, now=now))

    if not batches:
        held = len(plan["held"])
        why = "静默时段" if plan["quiet"] else "无到点要发的"
        return f"{why}，暂缓 {held} 条（不推送）"

    if config.DRY_RUN or not chans:
        print("--- DRY RUN（未配置渠道或显式关闭），以下内容未发送 ---")
        for b in batches:
            print(f"[{b.kind}] {b.title}")
            print(b.body)
            print()
        return "dry-run"

    out = []
    for b in batches:
        got = _deliver_batch(conn, b, chans, dry_run=False, post=post, mail=mail)
        out.append(f"{b.kind}({len(b.signals)}条)→" + ", ".join(got))
    return " | ".join(out)


# ---------------------------------------------------------------- 自检
def test(post=None, mail=None) -> tuple[bool, list[str]]:
    """给每个已配渠道发一条测试消息。

    配置完必须能一条命令验证「到底通不通」。否则只能等真出事的那天才发现
    token 早就过期了——而那天你恰好最需要它。
    """
    chans = channels.configured()
    if not chans:
        return False, ["未配置任何推送渠道（BARK_URL / SERVERCHAN_KEY / "
                       "PUSHPLUS_TOKEN / FEISHU_WEBHOOK / SMTP_* 任选其一）"]

    when = local_now().strftime("%Y-%m-%d %H:%M")
    title = f"饰品监控测试 {when}"
    body = ("这是一条测试消息。收到说明推送链路通了。\n"
            "渠道自检只验证「能不能送到」，不代表有信号。\n"
            + (config.PAGE_URL or ""))

    results, all_ok = [], True
    for ch in chans:
        ok, detail = channels.deliver(ch, title, body, post=post, mail=mail)
        all_ok = all_ok and ok
        results.append(f"{ch['label']}: {'✓' if ok else '✗'} {detail}")
    return all_ok, results
