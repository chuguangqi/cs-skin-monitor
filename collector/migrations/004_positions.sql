-- v4：持仓账本——已平仓成交记录。
-- positions 表是「未平仓持仓」（买入录入）；卖出落账时把该笔写入
-- realized_trades（买入价快照进本表，不依赖 positions 存活），并删除
-- positions 对应行——open positions 与 realized trades 两个视图各自干净。
-- P&L 口径：双边手续费（fees.cost_to_buy / fees.net_proceeds），平台费率按
-- 平仓平台算（买入平台若不同需人工在 note 里说明——当前系统按单一平台记账）。
CREATE TABLE IF NOT EXISTS realized_trades (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id     INTEGER NOT NULL REFERENCES items(id),
  buy_price   REAL    NOT NULL,          -- 买入成本价快照
  sell_price  REAL    NOT NULL,          -- 卖出价快照
  qty         INTEGER NOT NULL DEFAULT 1,
  pnl_pct     REAL    NOT NULL,          -- 净盈亏率（扣双边费）
  pnl_cny     REAL    NOT NULL,          -- 净盈亏金额（按 qty）
  fee_pct     REAL    NOT NULL,          -- 双边费率合计（记账用）
  platform    TEXT    NOT NULL,          -- 平仓平台（费率来源）
  closed_at   TEXT    NOT NULL,          -- 平仓时间
  note        TEXT
);

CREATE INDEX IF NOT EXISTS idx_realized_item ON realized_trades(item_id);
CREATE INDEX IF NOT EXISTS idx_realized_closed ON realized_trades(closed_at);
