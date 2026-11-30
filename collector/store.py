"""SQLite 读写层。所有写操作都做幂等，重复跑不会产生脏数据。"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config

SCHEMA = (Path(__file__).resolve().parent.parent / "schema.sql").read_text(encoding="utf-8")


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


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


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


def save_snapshot(conn, item_id: int, src: str, *, sell_min=None, buy_max=None,
                  sell_cnt=None, buy_cnt=None, volume=None, ts: str | None = None) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO price_snapshots
           (item_id, ts, src, sell_min, buy_max, sell_cnt, buy_cnt, volume)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (item_id, ts or utc_now(), src, sell_min, buy_max, sell_cnt, buy_cnt, volume),
    )


def history(conn, item_id: int, src: str, days: int = 60):
    since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    return conn.execute(
        """SELECT ts, sell_min, buy_max, sell_cnt, buy_cnt, volume
           FROM price_snapshots
           WHERE item_id = ? AND src = ? AND ts >= ?
           ORDER BY ts""",
        (item_id, src, since),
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


def recent_signals(conn, limit: int = 50):
    return conn.execute(
        """SELECT s.*, i.market_hash_name, i.cn_name
           FROM signals s JOIN items i ON i.id = s.item_id
           ORDER BY s.ts DESC LIMIT ?""",
        (limit,),
    ).fetchall()


def vacuum() -> None:
    with connect() as conn:
        conn.execute("VACUUM")


def db_size_mb() -> float:
    try:
        return round(config.DB_PATH.stat().st_size / 1024 / 1024, 2)
    except FileNotFoundError:
        return 0.0
