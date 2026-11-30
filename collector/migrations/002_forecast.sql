-- 迁移 002：预测 / 标签 / 租赁 / 事件
--
-- 设计原则：不改 price_snapshots 的主键与既有列（除了一个 nullable 的 median），
-- 新语义一律进新表。理由：PK(item_id, ts, src) 意味着同一时刻只能存一种报价，
-- 租价与卖价无法共存；改 PK 在 SQLite 需要 12 步重建表，不值得。
--
-- 本文件必须幂等：全部 IF NOT EXISTS。ALTER 由 store.py 预检列存在性后执行，
-- 因为 SQLite 的 ADD COLUMN 第二次跑会直接报 duplicate column。

-- 跨平台 ID 映射：替代 items.uu_template_id 这个死列
-- （store.py 的 INSERT 从来不含该列，填了也写不进库）
CREATE TABLE IF NOT EXISTS item_ids (
    item_id          INTEGER NOT NULL,
    platform         TEXT    NOT NULL,   -- uu / c5 / igxe
    platform_item_id TEXT    NOT NULL,
    PRIMARY KEY (item_id, platform)
);

-- 租金：与卖价不同语义，必须分表
CREATE TABLE IF NOT EXISTS rent_quotes (
    item_id       INTEGER NOT NULL,
    ts            TEXT    NOT NULL,
    platform      TEXT    NOT NULL,      -- uu
    daily_rent    REAL,                  -- 日租金（元）
    available_cnt INTEGER,               -- 可租数量
    rent_cnt      INTEGER,               -- 在租数量
    PRIMARY KEY (item_id, ts, platform)
);

-- 标签：未来 N 天的可实现净收益与超额收益
-- 右删失样本不写入（未满 horizon 的锚点跳过），不做任何填充
CREATE TABLE IF NOT EXISTS labels (
    item_id      INTEGER NOT NULL,
    asof_ts      TEXT    NOT NULL,       -- 锚点时间
    horizon_days INTEGER NOT NULL,
    entry_price  REAL,                   -- 买入价 = sell_min(t0)
    exit_price   REAL,                   -- 卖出价 = buy_max(t0+N)
    ret_net      REAL,                   -- 扣手续费后的净收益
    ret_excess   REAL,                   -- 减去池内中位数，剥掉市场 beta
    PRIMARY KEY (item_id, asof_ts, horizon_days)
);

CREATE INDEX IF NOT EXISTS idx_labels_asof
    ON labels (asof_ts, horizon_days);

-- 预测留痕：事后可审计「当时到底说了什么」，而不是事后改口径
CREATE TABLE IF NOT EXISTS forecasts (
    item_id      INTEGER NOT NULL,
    asof_ts      TEXT    NOT NULL,
    horizon_days INTEGER NOT NULL,
    bucket_key   TEXT,                   -- 状态分桶键，如 "mom:m1|vol:q2"
    pred_ret     REAL,                   -- 收缩后的预期超额收益
    win_rate     REAL,                   -- 历史同状态胜率
    n            INTEGER,                -- 该桶样本数
    shrink       REAL,                   -- 收缩后的等效样本量 n+k
    PRIMARY KEY (item_id, asof_ts, horizon_days)
);

-- 分桶统计缓存：可随时由 labels 重建，不存原始观测
CREATE TABLE IF NOT EXISTS bucket_stats (
    bucket_key   TEXT    NOT NULL,
    horizon_days INTEGER NOT NULL,
    n            INTEGER NOT NULL DEFAULT 0,
    mean         REAL,
    win_rate     REAL,
    p25          REAL,
    p75          REAL,
    computed_at  TEXT,
    PRIMARY KEY (bucket_key, horizon_days)
);

-- 事件日历：Valve 更新、Major、箱子轮换、印花下架
-- manual=1 表示人工维护（公告到价格影响的映射无法自动推导）
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT    NOT NULL,        -- update / major / case / sticker / platform
    title       TEXT,
    expected_ts TEXT,                    -- 预计发生时间
    window_start TEXT,                   -- 影响窗口起点（提前埋伏用）
    source_url  TEXT,
    manual      INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events (expected_ts);
