"""SQLite 读写层。所有写操作都做幂等，重复跑不会产生脏数据。"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config

_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = (_ROOT / "schema.sql").read_text(encoding="utf-8")
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# 版本号 → 迁移文件。schema.sql 视为已冻结的 v1 基线，所有变更走后续版本。
# 只有登记在这里的迁移才会被执行，文件放错目录不会误跑。
MIGRATIONS = [
    (2, "002_forecast.sql"),
    (3, "003_alert.sql"),
    (4, "004_positions.sql"),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def connect():
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _columns(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def init_db() -> None:
    """建库 + 增量迁移。

    原来的实现每次 executescript(SCHEMA) 全量跑，加一列之后第二次启动就会
    duplicate column 报错。现在按 _migrations 版本表只跑未应用过的迁移。

    两层幂等：
      1) 版本表挡住已应用的迁移，不重跑；
      2) 迁移脚本内部全用 IF NOT EXISTS / 列预检，即使某次跑一半失败，
         下次重跑也不会因对象已存在而卡住。
    """
    with connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS _migrations ("
            "  version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {r[0] for r in conn.execute("SELECT version FROM _migrations")}

        # v1：基线表结构
        if 1 not in applied:
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO _migrations (version, applied_at) VALUES (1, ?)",
                         (utc_now(),))

        # v2+：登记过的迁移
        for version, filename in MIGRATIONS:
            if version in applied:
                continue
            path = MIGRATIONS_DIR / filename
            if not path.exists():
                raise FileNotFoundError(f"迁移 v{version} 的脚本不存在: {path}")

            # ALTER TABLE ADD COLUMN 不幂等，必须先探测列
            if version == 2 and "median" not in _columns(conn, "price_snapshots"):
                conn.execute("ALTER TABLE price_snapshots ADD COLUMN median REAL")

            conn.executescript(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO _migrations (version, applied_at) VALUES (?, ?)",
                         (version, utc_now()))


def applied_versions(conn) -> list[int]:
    return [r[0] for r in conn.execute("SELECT version FROM _migrations ORDER BY version")]


def upsert_items(conn, items) -> int:
    sql = """
    INSERT INTO items (market_hash_name, cn_name, buff_goods_id, category, active)
    VALUES (?, ?, ?, ?, 1)
    ON CONFLICT(market_hash_name) DO UPDATE SET
        cn_name       = COALESCE(excluded.cn_name, items.cn_name),
        buff_goods_id = COALESCE(excluded.buff_goods_id, items.buff_goods_id),
        category      = COALESCE(excluded.category, items.category)
    """
    for it in items:
        conn.execute(sql, (it["market_hash_name"], it.get("cn_name"),
                           it.get("buff_goods_id"), it.get("category")))
    return len(items)


def active_items(conn):
    return conn.execute(
        "SELECT * FROM items WHERE active = 1 ORDER BY id"
    ).fetchall()


# save_snapshot 接受的字段；run.py 用它判断哪些字段能落库
SNAPSHOT_FIELDS = ("sell_min", "buy_max", "sell_cnt", "buy_cnt", "volume", "median")


def save_snapshot(conn, item_id: int, src: str, *, sell_min=None, buy_max=None,
                  sell_cnt=None, buy_cnt=None, volume=None, median=None,
                  ts: str | None = None) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO price_snapshots
           (item_id, ts, src, sell_min, buy_max, sell_cnt, buy_cnt, volume, median)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (item_id, ts or utc_now(), src, sell_min, buy_max, sell_cnt, buy_cnt,
         volume, median),
    )


def history(conn, item_id: int, src: str, days: int = 60, before=None):
    """取 N 天历史。

    before 为 as-of 截止点（datetime 或 ISO 字符串）。传它才能做无前视的回测：
    不传时截止到当前时刻，等价于旧行为。始终带 ts <= 上界，即使库里误存了
    未来数据也不会污染计算。
    """
    end = before or datetime.now(timezone.utc)
    if isinstance(end, str):
        end = datetime.fromisoformat(end)
    end = end.replace(microsecond=0)
    since = (end - timedelta(days=days)).isoformat()
    return conn.execute(
        """SELECT ts, sell_min, buy_max, sell_cnt, buy_cnt, volume, median
           FROM price_snapshots
           WHERE item_id = ? AND src = ? AND ts >= ? AND ts <= ?
           ORDER BY ts""",
        (item_id, src, since, end.isoformat()),
    ).fetchall()


def last_price_at(conn, item_id: int, src: str, before: str):
    """取 before 之前最近的一条价格，用于算 N 小时前的变化。"""
    return conn.execute(
        """SELECT sell_min, buy_max FROM price_snapshots
           WHERE item_id = ? AND src = ? AND ts <= ?
             AND COALESCE(sell_min, buy_max) IS NOT NULL
           ORDER BY ts DESC LIMIT 1""",
        (item_id, src, before),
    ).fetchone()


def log_health(conn, src: str, ok: int, fail: int, http_code=None,
               elapsed_ms=None, msg=None) -> None:
    conn.execute(
        """INSERT INTO source_health (ts, src, ok_cnt, fail_cnt, http_code, elapsed_ms, msg)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (utc_now(), src, ok, fail, http_code, elapsed_ms, msg),
    )


def last_signal_ts(conn, item_id: int, rule: str):
    row = conn.execute(
        "SELECT ts FROM signals WHERE item_id = ? AND rule = ? ORDER BY ts DESC LIMIT 1",
        (item_id, rule),
    ).fetchone()
    return row["ts"] if row else None


def save_signal(conn, item_id: int, rule: str, level: str, message: str, payload: dict) -> int:
    cur = conn.execute(
        """INSERT INTO signals (item_id, ts, rule, level, message, payload)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (item_id, utc_now(), rule, level, message,
         json.dumps(payload, ensure_ascii=False)),
    )
    return cur.lastrowid


def positions(conn):
    return conn.execute(
        """SELECT p.*, i.market_hash_name, i.cn_name
           FROM positions p JOIN items i ON i.id = p.item_id"""
    ).fetchall()


def save_position(conn, item_id: int, buy_price: float, *, qty: int = 1,
                  platform: str = "buff", trade_lock_until: str | None = None,
                  note: str = "") -> None:
    """记买入持仓（open position）。同一标的重复记 = 覆盖（新买入替换旧持仓）。

    trade_lock_until：平台规则——买入后 7×24h 才能再卖，调用方传冷却到期时间。
    """
    conn.execute(
        """INSERT OR REPLACE INTO positions
           (item_id, buy_price, qty, buy_date, trade_lock_until, note)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (item_id, buy_price, qty, utc_now(), trade_lock_until, note),
    )
    conn.commit()


def realized_trades(conn, limit: int = 100):
    """已平仓成交（最近 limit 笔）。"""
    return conn.execute(
        """SELECT r.*, i.market_hash_name, i.cn_name
           FROM realized_trades r JOIN items i ON i.id = r.item_id
           ORDER BY r.closed_at DESC LIMIT ?""",
        (limit,),
    ).fetchall()


def open_position(conn, item_id: int):
    """单个标的的未平仓持仓；没有返回 None。"""
    return conn.execute(
        "SELECT * FROM positions WHERE item_id = ?", (item_id,)
    ).fetchone()


def _fee_total(platform: str) -> float:
    """双边费率合计（买入侧 + 卖出侧），记账展示用。

    买入侧各家都不收买家费（BUYER_FEE），卖出侧取 rule(platform).rate。
    """
    from .fees import BUYER_FEE, rule
    return float(rule(platform).rate) + float(BUYER_FEE.get(platform, 0.0))


def record_sale(conn, item_id: int, sell_price: float, *, platform: str = "buff",
                qty: int | None = None, closed_at: str | None = None,
                note: str = "") -> dict | None:
    """卖出落账：关闭 open position，算净盈亏写 realized_trades。

    P&L 口径（与 forecasts/fees 一致）：
      cost   = fees.cost_to_buy(platform, buy_price)   买入总成本（含费）
      proceeds = fees.net_proceeds(platform, sell_price) 卖出净得（含费）
      pnl_pct = proceeds / cost - 1
    没有 open position（没记录过买入）→ 返回 None，不写任何东西。
    """
    from .fees import cost_to_buy, net_proceeds, rule

    pos = open_position(conn, item_id)
    if pos is None:
        return None
    buy_price = float(pos["buy_price"])
    q = int(qty or pos["qty"] or 1)
    cost = cost_to_buy(platform, buy_price)
    proceeds = net_proceeds(platform, sell_price) * q
    pnl_pct = proceeds / (cost * q) - 1 if cost > 0 else 0.0
    pnl_cny = proceeds - cost * q
    ts = closed_at or utc_now()
    conn.execute(
        """INSERT INTO realized_trades
           (item_id, buy_price, sell_price, qty, pnl_pct, pnl_cny, fee_pct,
            platform, closed_at, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                 (item_id, buy_price, sell_price, q, pnl_pct, pnl_cny,
         _fee_total(platform), platform, ts, note),
    )
    conn.execute("DELETE FROM positions WHERE item_id = ?", (item_id,))
    conn.commit()
    return {"item_id": item_id, "buy_price": buy_price, "sell_price": sell_price,
            "qty": q, "pnl_pct": pnl_pct, "pnl_cny": pnl_cny, "closed_at": ts}


def recent_signals(conn, limit: int = 50):
    return conn.execute(
        """SELECT s.*, i.market_hash_name, i.cn_name
           FROM signals s JOIN items i ON i.id = s.item_id
           ORDER BY s.ts DESC LIMIT ?""",
        (limit,),
    ).fetchall()


def recent_signals_by_item(conn, item_id: int, limit: int = 20):
    """单个标的的信号历史（自选分析用）。索引 idx_sig_item_rule_ts 支撑。"""
    return conn.execute(
        """SELECT s.*, i.market_hash_name, i.cn_name
           FROM signals s JOIN items i ON i.id = s.item_id
           WHERE s.item_id = ?
           ORDER BY s.ts DESC LIMIT ?""",
        (item_id, limit),
    ).fetchall()


def vacuum() -> None:
    with connect() as conn:
        conn.execute("VACUUM")


# ---------------------------------------------------------------- 跨平台 ID
def set_item_id(conn, item_id: int, platform: str, platform_item_id: str) -> None:
    conn.execute(
        """INSERT INTO item_ids (item_id, platform, platform_item_id)
           VALUES (?, ?, ?)
           ON CONFLICT(item_id, platform) DO UPDATE SET
               platform_item_id = excluded.platform_item_id""",
        (item_id, platform, str(platform_item_id)),
    )


def item_ids(conn, platform: str) -> dict[int, str]:
    """{item_id: platform_item_id}，采集器用它决定哪些标的能采。"""
    return {
        r["item_id"]: r["platform_item_id"]
        for r in conn.execute(
            "SELECT item_id, platform_item_id FROM item_ids WHERE platform = ?",
            (platform,),
        )
    }


# ---------------------------------------------------------------- 标签
def save_label(conn, item_id: int, asof_ts: str, horizon_days: int,
               entry_price: float, exit_price: float,
               ret_net: float, ret_excess: float) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO labels
           (item_id, asof_ts, horizon_days, entry_price, exit_price, ret_net, ret_excess)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (item_id, asof_ts, horizon_days, entry_price, exit_price, ret_net, ret_excess),
    )


def labels(conn, horizon_days: int, since: str | None = None):
    sql = "SELECT * FROM labels WHERE horizon_days = ?"
    args: list = [horizon_days]
    if since:
        sql += " AND asof_ts >= ?"
        args.append(since)
    return conn.execute(sql + " ORDER BY asof_ts, item_id", args).fetchall()


def label_count(conn, horizon_days: int | None = None) -> int:
    if horizon_days is None:
        row = conn.execute("SELECT COUNT(*) c FROM labels").fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) c FROM labels WHERE horizon_days = ?",
                           (horizon_days,)).fetchone()
    return row["c"]


# ---------------------------------------------------------------- 租金
def save_rent(conn, item_id: int, platform: str, *, daily_rent=None,
              available_cnt=None, rent_cnt=None, ts: str | None = None) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO rent_quotes
           (item_id, ts, platform, daily_rent, available_cnt, rent_cnt)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (item_id, ts or utc_now(), platform, daily_rent, available_cnt, rent_cnt),
    )


def last_rent(conn, item_id: int, platform: str = "uu"):
    return conn.execute(
        """SELECT * FROM rent_quotes WHERE item_id = ? AND platform = ?
           ORDER BY ts DESC LIMIT 1""",
        (item_id, platform),
    ).fetchone()


def db_size_mb() -> float:
    try:
        return round(config.DB_PATH.stat().st_size / 1024 / 1024, 2)
    except FileNotFoundError:
        return 0.0


# ---------------------------------------------------------------- 长期运行体检
def snapshot_stats(conn) -> dict:
    """快照表的时间跨度与行数。用来判断「数据在长，还是断了」。"""
    row = conn.execute(
        """SELECT MIN(ts) AS oldest, MAX(ts) AS newest, COUNT(*) AS rows
           FROM price_snapshots"""
    ).fetchone()
    items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    return {
        "oldest": row["oldest"],
        "newest": row["newest"],
        "rows": row["rows"] or 0,
        "items": items,
    }


def prune_snapshots(conn, keep_days: int, *, dry_run: bool = True) -> dict:
    """删掉 keep_days 天以前的快照与健康日志，返回各方将被影响的行数。

    这是全项目**唯一**会减少数据的函数，所以默认 dry_run=True：先报数，
    确认之后再真删。两者走同一条 SQL 条件，报出来的数就是会删的数，
    不会出现「说删 100 行、实际删 1000 行」。
    """
    if keep_days < 1:
        raise ValueError("keep_days 必须 >= 1")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).replace(
        microsecond=0).isoformat()

    # 快照和健康日志用同一个截止点；signals 是结论，不随快照清（它很轻）。
    targets = {
        "price_snapshots": ("SELECT COUNT(*) FROM price_snapshots WHERE ts < ?", (cutoff,)),
        "source_health": ("SELECT COUNT(*) FROM source_health WHERE ts < ?", (cutoff,)),
    }
    out = {"cutoff": cutoff, "keep_days": keep_days, "dry_run": dry_run, "rows": {}}
    for table, (count_sql, params) in targets.items():
        out["rows"][table] = conn.execute(count_sql, params).fetchone()[0]
        if not dry_run:
            conn.execute(f"DELETE FROM {table} WHERE ts < ?", params)
    return out


# ---------------------------------------------------------------- 推送日志
def save_alert(conn, *, kind: str, rule: str, level: str, channel: str,
               ok: bool, detail: str | None = None,
               item_id: int | None = None, ts: str | None = None) -> None:
    conn.execute(
        """INSERT INTO alert_log (ts, kind, item_id, rule, level, channel, ok, detail)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (ts or utc_now(), kind, item_id, rule, level, channel, 1 if ok else 0,
         (detail or "")[:400]),
    )


def alerted_recently(conn, item_id, rule: str, since: str) -> bool:
    """这条信号在 since 之后是否已经推送成功过。

    只认 ok=1：推送失败的不算「已通知」，下一轮必须再试。
    否则一次网络抖动就会让某个信号永久消失。
    """
    # item_id 可能为空（如「数据源全挂」这类全局信号，不挂在某个标的上）。
    # SQL 里 NULL = NULL 永远不成立，直接比较会漏掉这类记录，导致同一件事每小时推一次。
    row = conn.execute(
        """SELECT 1 FROM alert_log
           WHERE COALESCE(item_id, -1) = COALESCE(?, -1)
             AND rule = ? AND ok = 1 AND ts >= ? LIMIT 1""",
        (item_id, rule, since),
    ).fetchone()
    return row is not None


def last_alert(conn, ok: bool | None = None):
    sql = "SELECT * FROM alert_log"
    args: list = []
    if ok is not None:
        sql += " WHERE ok = ?"
        args.append(1 if ok else 0)
    return conn.execute(sql + " ORDER BY ts DESC LIMIT 1", args).fetchone()


def alerts_between(conn, start: str, end: str, kind: str | None = None):
    sql = "SELECT * FROM alert_log WHERE ts >= ? AND ts <= ?"
    args: list = [start, end]
    if kind:
        sql += " AND kind = ?"
        args.append(kind)
    return conn.execute(sql + " ORDER BY ts", args).fetchall()


def last_ok_fetch(conn):
    """最后一次有成功请求的采集时间。页面新鲜度就靠它。"""
    row = conn.execute(
        "SELECT MAX(ts) t FROM source_health WHERE ok_cnt > 0"
    ).fetchone()
    if row and row["t"]:
        return row["t"]
    row = conn.execute("SELECT MAX(ts) t FROM price_snapshots").fetchone()
    return row["t"] if row else None
