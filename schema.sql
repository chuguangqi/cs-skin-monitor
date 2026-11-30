-- 饰品价格监控 · 最小可用表结构
PRAGMA journal_mode = WAL;

-- 标的池：跨平台 ID 的唯一映射（整个项目的地基）
CREATE TABLE IF NOT EXISTS items (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    market_hash_name  TEXT    NOT NULL UNIQUE,   -- Steam 标准名，作为主键锚点
    cn_name           TEXT,
    buff_goods_id     TEXT,                      -- BUFF 的 goods_id
    uu_template_id    TEXT,                      -- 悠悠模板 ID（预留）
    category          TEXT,
    active            INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 价格快照：一行 = 一个标的、一个来源、一个时间点
CREATE TABLE IF NOT EXISTS price_snapshots (
    item_id   INTEGER NOT NULL,
    ts        TEXT    NOT NULL,   -- ISO8601 UTC
    src       TEXT    NOT NULL,   -- steam / buff / uu
    sell_min  REAL,               -- 在售最低价（元）
    buy_max   REAL,               -- 求购最高价（元）
    sell_cnt  INTEGER,            -- 在售数量
    buy_cnt   INTEGER,            -- 求购数量
    volume    INTEGER,            -- 24h 成交量（Steam 有，BUFF 常无）
    PRIMARY KEY (item_id, ts, src)
);

CREATE INDEX IF NOT EXISTS idx_snap_item_src_ts
    ON price_snapshots (item_id, src, ts DESC);

-- 采集健康度：源挂了要能自己报警，否则数据断了你都不知道
CREATE TABLE IF NOT EXISTS source_health (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    src        TEXT NOT NULL,
    ok_cnt     INTEGER NOT NULL DEFAULT 0,
    fail_cnt   INTEGER NOT NULL DEFAULT 0,
    http_code  INTEGER,
    elapsed_ms INTEGER,
    msg        TEXT
);

-- 信号：规则命中的结果，带冷却去重
CREATE TABLE IF NOT EXISTS signals (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id  INTEGER NOT NULL,
    ts       TEXT    NOT NULL,
    rule     TEXT    NOT NULL,
    level    TEXT    NOT NULL,   -- strong / notice / watch
    message  TEXT    NOT NULL,
    payload  TEXT,
    notified INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sig_item_rule_ts
    ON signals (item_id, rule, ts DESC);

-- 持仓：成本、数量、可售时间（饰品 7 天交易冷却）
CREATE TABLE IF NOT EXISTS positions (
    item_id         INTEGER PRIMARY KEY,
    buy_price       REAL    NOT NULL,
    qty             INTEGER NOT NULL DEFAULT 1,
    buy_date        TEXT,
    trade_lock_until TEXT,
    note            TEXT
);
