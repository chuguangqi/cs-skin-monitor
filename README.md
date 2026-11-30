# CS 饰品价格监控（个人自用）

监控 Steam 社区市场 / BUFF 的饰品价格，计算涨跌与偏离度，命中规则后推送到手机。
**零服务器成本**：采集跑在 GitHub Actions，数据存仓库里的 SQLite，看板走 GitHub Pages。

> 仅供本人参考，不构成任何投资建议。数据来自公开端点，低频查询，不分发、不商业化。

---

## 一、它现在能做什么

| 能力 | 说明 |
|---|---|
| 采集 | Steam `priceoverview`（在售价/24h 成交量）、BUFF `goods/info`（在售/求购/挂单量） |
| 指标 | 24h / 7d 涨跌、30 日 z-score、在售量变化、60 日走势、市场宽度 |
| 预警 | 急跌、扫货、偏离均值、持仓止损、交易冷却到期（6 小时冷却去重） |
| 推送 | 飞书 / 企微机器人、Bark、Telegram；未配置则 DRY RUN 只打印 |
| 看板 | 单文件静态 HTML，无 CDN 依赖，GitHub Pages 直接托管 |

**不做**：自动交易、开箱竞猜、对外分发数据、任何"目标价/收益承诺"。

---

## 二、目录结构

```
collector/
  config.py        全部配置走环境变量
  store.py         SQLite 读写（WAL）
  sources/steam.py Steam 采集（20 次/分钟限流 + 429 退避）
  sources/buff.py  BUFF 采集（需 Cookie）
  indicators.py    指标计算（纯标准库）
  rules.py         5 条预警规则 + 冷却去重
  notify.py        推送渠道
  report.py        生成 docs/index.html
  run.py           入口
scripts/
  resolve_buff_ids.py  批量解析 BUFF goods_id 并回填标的池
tests/
  test_resolve.py      解析逻辑的离线用例
  fixtures/            BUFF 响应夹具（含 Cookie 失效场景）
schema.sql         表结构
watchlist.json     标的池（要监控哪些饰品）
```

---

## 三、本地先跑通（不联网，30 秒）

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt    # macOS/Linux: .venv/bin/pip
.venv/Scripts/python -m collector.run --selftest
```

自测会合成 60 天数据，注入「急跌 / 扫货 / 偏离均值 / 持仓浮亏 / 冷却到期」五种行情，
并**断言 5 条规则全部命中**，最后生成 `docs/index.html` 让你先看效果。

---

## 四、部署到 GitHub（约 5 分钟）

### 1. 建仓库并推上去

```bash
git init -b main
git add -A
git commit -m "feat: CS 饰品价格监控 MVP"
git remote add origin https://github.com/<你的用户名>/cs-skin-monitor.git
git push -u origin main
```

### 2. 开 Pages

仓库 → **Settings → Pages → Source 选 `GitHub Actions`**（不是 Deploy from a branch）。

### 3. 加 Secrets（可选，按需）

Settings → Secrets and variables → Actions → New repository secret：

| Secret | 用途 |
|---|---|
| `BUFF_COOKIE` | BUFF 登录 Cookie，不填就只采 Steam |
| `FEISHU_WEBHOOK` | 飞书群机器人 Webhook |
| `BARK_URL` | 形如 `https://api.day.app/你的Key` |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | Telegram 推送 |

### 4. 手动跑一次

Actions → 左侧 `collect` → 右上 **Run workflow**。
跑完在 Actions 日志里能看到每个源的成功/失败数；Pages 地址形如
`https://<用户名>.github.io/cs-skin-monitor/`。

> 定时任务每 30 分钟一次。GitHub 的 cron 有 5–20 分钟延迟，属正常。

---

## 五、填 BUFF 的 goods_id

`watchlist.json` 里 `buff_goods_id` 默认为 `null`，此时 BUFF 源会被跳过（日志会写明）。

### 自动填（推荐）

```bash
# 先看看能不能匹配上，不改文件
python scripts/resolve_buff_ids.py --dry-run

# 没问题就写入
python scripts/resolve_buff_ids.py
```

脚本按 `market_hash_name`（Steam 标准名）做归一化精确匹配：
去掉 `★`、统一全半角括号、压空格、忽略大小写。

**一个标准名对应多个商品时不自动写入**（多普勒相位、表面淬火图案这类），
会列出来让你去商品页复制 `https://buff.163.com/goods/<数字>` 里的数字手工填。
写错比没写更糟，所以这里宁可停一下。

| 退出码 | 含义 |
|---|---|
| 0 | 全部解析成功 |
| 1 | 有歧义或未找到，需要人工补 |
| 2 | 参数/文件问题（找不到 watchlist、没配 Cookie） |
| 3 | Cookie 失效（`Login Required`），更新后重跑即可，脚本可重复执行 |

离线验证（**不需要 Cookie**）：

```bash
python scripts/resolve_buff_ids.py --fixture tests/fixtures/buff_ok.json --dry-run
python -m unittest discover -s tests -v      # 6 个用例，覆盖匹配/歧义/失效/写回格式
```

### BUFF Cookie 获取
1. 浏览器登录 buff.163.com
2. F12 → Network → 刷新 → 点任意 `buff.163.com/api/...` 请求
3. Request Headers → 复制整条 `Cookie` 的值

> Cookie 会过期（通常数周），失效后日志出现 `Login Required`，重新复制即可。

---

## 六、数据怎么存（0 成本方案的关键）

数据是仓库里的 `data/prices.db`，每次 Actions 跑完自动 commit 回去，靠 Git 做版本与备份。

**体积估算**：24 个标的 × 48 次/天 ≈ 1150 行/天，约 250KB/天，Git 压缩后更小。
标的扩到 200 个、跑一年会到几百 MB —— 那时再换 Turso / Neon 免费库，把 `store.py`
的写入改成 HTTP 即可（接口已按"一个函数一种写法"隔离，替换成本很低）。

嫌 commit 太频繁，把 `collect.yml` 的 cron 改成 `0 * * * *`（每小时）即可。

---

## 七、已知限制（实测结论，别踩坑）

1. **国内网络抓不到 Steam**：本机实测 `steamcommunity.com` 连接被重置、`api.steampowered.com` 超时。
   所以采集必须跑在 GitHub Actions（海外 IP）上，本地只做自测。
2. **BUFF 不带 Cookie 一律返回 `Login Required`**，这是设计如此，不是 bug。
3. **挂单价 ≠ 成交价**：BUFF 的 `sell_min_price` 是最低挂单，急跌时可能挂着一堆卖不掉的单。
   看趋势可以，别拿它当"能卖出的价"。
4. **z-score 在单边行情里会一直很高**，属正常，规则里已降级为 `watch` 不影响强提醒。
5. **GitHub Actions 的 cron 不准**，且仓库 60 天无提交会自动停用定时任务（每月手动跑一次即可）。

---

## 八、下一步（按性价比排序）

1. 多平台比价：加 C5 / IGXE / 悠悠，算**扣手续费后的真实价差**
2. 悠悠租赁收益率（需申请开放平台 appKey，个人可申，频率极低）
3. 回测框架：把规则跑在历史数据上，看命中率再调阈值
4. 事件雷达：Valve 更新公告、Major 赛程 —— 这类黑天鹅模型学不到，只能靠公告监控

---

## 九、免责

本项目为个人自用工具，数据来自各平台公开接口，不保证准确性与时效性。
不提供任何交易、代持、资金撮合功能，不构成投资建议。使用者自行承担全部风险。
