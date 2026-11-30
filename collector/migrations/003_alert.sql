-- 迁移 003：推送日志
--
-- 为什么单独一张表而不是复用 signals：
-- signals 记的是「规则命中了」，这张表记的是「有没有送到你手机上」。
-- 两者会不一致——推送失败时信号照样落库。不分开的话，
-- 排查「为什么没收到」时看到的全是「信号已生成」，永远查不出所以然。

CREATE TABLE IF NOT EXISTS alert_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT    NOT NULL,
    kind     TEXT    NOT NULL,      -- immediate / digest / test
    item_id  INTEGER,               -- 汇总类消息为 NULL
    rule     TEXT    NOT NULL,
    level    TEXT    NOT NULL,
    channel  TEXT    NOT NULL,
    ok       INTEGER NOT NULL,      -- 1 成功 / 0 失败
    detail   TEXT
);

CREATE INDEX IF NOT EXISTS idx_alert_log_rule ON alert_log(item_id, rule, ts);
CREATE INDEX IF NOT EXISTS idx_alert_log_ts ON alert_log(ts);
