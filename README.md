# CS 饰品价格监控（个人自用）

监控 Steam 社区市场 / BUFF 的饰品价格，计算涨跌与偏离度，命中规则后推送到手机。
**零服务器成本**：采集跑在 GitHub Actions，数据存仓库里的 SQLite，看板走 GitHub Pages。

> 仅供本人参考，不构成任何投资建议。数据来自公开端点，低频查询，不分发、不商业化。

---

## 一、它现在能做什么

| 能力 | 说明 |
|---|---|
| 采集 | Steam `priceoverview`（在售价/24h 成交量）、BUFF `goods/info`（在售/求购/挂单量）、`platforms.json` 声明式接入任意第三方平台 |
| 指标 | 24h / 7d 涨跌、30 日 z-score、在售量变化、60 日走势、市场宽度 |
| 跨平台 | **扣完手续费后的真实价差**、名义价差与真实价差的差额（费损）、挂刀折扣、报价时效校验 |
| 预警 | 急跌、扫货、偏离均值、持仓止损、交易冷却到期、跨平台套利（6 小时冷却去重） |
| 推送 | 飞书 / 企微机器人、Bark、Telegram；未配置则 DRY RUN 只打印 |
| 看板 | 单文件静态 HTML，无 CDN 依赖，GitHub Pages 直接托管 |

**不做**：自动交易、开箱竞猜、对外分发数据、任何"目标价/收益承诺"。

---

## 二、目录结构

```
collector/
  config.py        全部配置走环境变量
  store.py         SQLite 读写（WAL）
  fees.py          各平台手续费模型（纯函数）+ Steam 净额反解
  compare.py       跨平台价差 / 挂刀折扣 / 报价时效
  sources/steam.py Steam 采集（20 次/分钟限流 + 429 退避）
  sources/buff.py  BUFF 采集（需 Cookie）
  sources/generic.py 声明式采集器（接任意返回 JSON 的平台）
  indicators.py    指标计算（纯标准库）
  rules.py         6 条预警规则 + 冷却去重
  notify.py        推送渠道
  report.py        生成 docs/index.html
  run.py           入口
scripts/
  resolve_buff_ids.py  批量解析 BUFF goods_id 并回填标的池
tests/
  test_fees.py         手续费模型 17 个用例（含 5 个公开费率对照点）
  test_compare.py      价差/挂刀/时效 19 个用例（含库内端到端）
  test_generic.py      字段路径与归一化 16 个用例
  test_resolve.py      BUFF ID 解析 6 个用例
  fixtures/            BUFF / 通用平台响应夹具
schema.sql         表结构
watchlist.json     标的池（要监控哪些饰品）
platforms.json     第三方平台的声明式接入配置（默认全部关闭）
```

---

## 三、本地先跑通（不联网，30 秒）

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt    # macOS/Linux: .venv/bin/pip
.venv/Scripts/python -m collector.run --selftest
```

自测会合成 60 天双平台数据，注入「急跌 / 扫货 / 偏离均值 / 持仓浮亏 / 冷却到期 /
BUFF 折价套利」六种行情，**断言 6 条规则全部命中**，最后生成 `docs/index.html`。

```bash
python -m unittest discover -s tests    # 58 个用例，全部离线，不需要 Cookie 和网络
```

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

## 六、跨平台比价与手续费（这一节最值得看）

### 为什么必须扣费后再比较

两个平台的挂单价直接相减，得到的是**名义价差**，它几乎总是骗人的：

| 场景 | 名义价差 | 扣费后真实价差 |
|---|---|---|
| 在 A 平台 1000 买入，在 Steam 以 1120 卖出 | +12.0% | **−2.6%** |
| 同上，改在 BUFF 以 1120 卖出 | +12.0% | **+10.3%** |

同样 12% 的名义价差，卖给 Steam 是亏的，卖给 BUFF 才赚。原因只有一条：Steam 抽得多。

### Steam 的 15% 不能用 ×0.85 算

Steam 的两项费用（5% Steam 费 + 10% CS2 发行商费）都是**加在卖家净额上**，
而不是从买家支付价里扣 15%：

```
卖家净额 ¥100 → Steam 费 ¥5 + 游戏费 ¥10 → 买家支付 ¥115
反过来：买家支付 ¥100 → 卖家实收 ¥100 / 1.15 ≈ ¥86.97   ← 不是 ¥85
```

且两项各自 floor 到分、各自最低 1 分，所以只能整数分运算 + 二分反解。
`fees.steam_net_cents()` 的实现已用 5 个公开数据点逐分核对（见 `tests/test_fees.py`）：

| 买家支付 | 卖家实收 | 说明 |
|---|---|---|
| $0.03 | $0.01 | 极低价时触底到最低手续费 |
| $1.00 | $0.88 | 低价段比例失真 |
| $10.00 | $8.70 | |
| $100.00 | **$86.97** | 若误用 ×0.85 会算成 85，差近 2 个点 |

2 个点足以让「8% 才值得动手」的结论翻面，所以这里不能含糊。

### 各平台费率（会变，可覆盖）

| 平台 | 卖出费率 | 单笔封顶 | 提现 | 备注 |
|---|---|---|---|---|
| Steam | 15%（对净额） | 无 | 不可提现 | 余额只能买游戏/游戏内购 |
| 网易 BUFF | 1.5% | 无 | 1% | 官方公告已由 2.5% 下调；第三方站点到 2026 年中仍报 2.5% |
| 悠悠有品 | 1% | 无 | — | 普通卖家；VIP 折扣未建模 |
| C5GAME | 2% | ¥100 | 0.9% | CS2 抽成 |
| IGXE | 2.5% | ¥100 | — | 两个来源冲突（1% / 2.5%），取保守值 |

费率是「会变的事实」而非常量，所以全部可用环境变量覆盖：

```bash
FEE_BUFF_RATE=0.025    # 按保守值算
FEE_C5_CAP=100
```

### 三个必须和结论一起看的约束

1. **7 天交易冷却**：不管在哪个平台买入，7 天内不能在 Steam 交易。
   所以任何"今天买、今天卖"的价差**都不可实现**。看板和推送里每一条价差结论都会带上
   `需持有 7 天，最早 YYYY-MM-DD 可卖`。
2. **报价时效**：两侧报价都必须在 3 小时内（`TH_QUOTE_MAX_AGE_H`），
   否则标为「报价过期」、不推信号。用 6 小时前的 BUFF 价对比刚采的 Steam 价，
   算出来的是时间差不是市场差。
3. **Steam 余额不可提现**：挂刀折扣（`买入成本 ÷ Steam 实得余额`）不是套现通道，
   只有在你本来就要在 Steam 花钱时才是收益。

### 加一个新平台

`platforms.json` 是声明式的，不需要改代码：

```json
{
  "key": "c5",
  "enabled": true,
  "url": "https://实际接口地址/{market_hash_name}",
  "method": "GET",
  "interval": 2.0,
  "headers": { "Referer": "https://www.c5game.com/" },
  "map": {
    "sell_min": "data.sellPrice",
    "buy_max": "data.buyPrice",
    "sell_cnt": "data.sellCount"
  }
}
```

`map` 的值是字段路径：点号分层，数字段表示数组下标（`data.items.0.price`）。
只认 `sell_min / buy_max / sell_cnt / buy_cnt / volume` 五个字段，其余丢弃。

然后把 `key` 加进采集参数：`--sources steam,buff,c5`。

> **为什么 C5 / IGXE / 悠悠默认是关的**：这三家都没有可公开验证的报价接口。
> C5 与 IGXE 无公开文档；悠悠开放平台需要 appKey + RSA 签名，且市场类接口限
> **1 次/300 秒**——30 个标的轮询一圈要 2.5 小时，对预警毫无意义，只适合低频校准。
> 填一个猜的接口路径比不填更糟：它会静默抓到错误价格，而看板看起来一切正常。

---

## 七、数据怎么存（0 成本方案的关键）

数据是仓库里的 `data/prices.db`，每次 Actions 跑完自动 commit 回去，靠 Git 做版本与备份。

**体积估算**：24 个标的 × 48 次/天 ≈ 1150 行/天，约 250KB/天，Git 压缩后更小。
标的扩到 200 个、跑一年会到几百 MB —— 那时再换 Turso / Neon 免费库，把 `store.py`
的写入改成 HTTP 即可（接口已按"一个函数一种写法"隔离，替换成本很低）。

嫌 commit 太频繁，把 `collect.yml` 的 cron 改成 `0 * * * *`（每小时）即可。

---

## 八、已知限制（实测结论，别踩坑）

1. **国内网络抓不到 Steam**：本机实测 `steamcommunity.com` 连接被重置、`api.steampowered.com` 超时。
   所以采集必须跑在 GitHub Actions（海外 IP）上，本地只做自测。
2. **BUFF 不带 Cookie 一律返回 `Login Required`**，这是设计如此，不是 bug。
3. **挂单价 ≠ 成交价**：BUFF 的 `sell_min_price` 是最低挂单，急跌时可能挂着一堆卖不掉的单。
   看趋势可以，别拿它当"能卖出的价"。
4. **z-score 在单边行情里会一直很高**，属正常，规则里已降级为 `watch` 不影响强提醒。
5. **GitHub Actions 的 cron 不准**，且仓库 60 天无提交会自动停用定时任务（每月手动跑一次即可）。
6. **跨平台价差的两侧都是挂单价**，所以「扣费后有 40% 价差」不等于「能赚 40%」：
   真正的成交价取决于当时的对手盘，且两侧挂单量可能极小。看板上带「可考虑」的标的最多
   说明"值得去看一眼盘口"，不是"可以下单"。
7. **挂刀折扣不是套现**：Steam 余额不可提现、不可转账，折扣 71 折只对
   "本来就要在 Steam 买游戏"的人成立。想变现只能通过第三方平台，那是另一套成本。

---

## 九、下一步（按性价比排序）

1. 回测框架：把规则跑在历史数据上，看命中率再调阈值
2. 悠悠租赁收益率（需申请开放平台 appKey，个人可申，但市场接口 1 次/300 秒，
   只适合做每日校准，不适合进预警链路）
3. 事件雷达：Valve 更新公告、Major 赛程 —— 这类黑天鹅模型学不到，只能靠公告监控
4. 成交价采样：目前只有挂单价，若能采到实际成交价，价差结论的可信度会上一个台阶

---

## 十、免责

本项目为个人自用工具，数据来自各平台公开接口，不保证准确性与时效性。
不提供任何交易、代持、资金撮合功能，不构成投资建议。使用者自行承担全部风险。
