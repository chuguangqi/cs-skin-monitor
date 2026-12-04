"""集中配置：一切通过环境变量覆盖，代码里不出现密钥。"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: "Path | None" = None, override: bool = False) -> int:
    """读仓库根目录的 .env，返回载入的键数。

    `.env.example` 一直教人建 `.env`，但代码只读 os.getenv —— 本地填了不生效，
    而且没有任何提示，是最容易卡住的一步。这里用标准库补上，不引新依赖。

    已有环境变量默认不被覆盖：Actions 里 secrets 通过 env 注入，
    优先级必须高于仓库里的文件，否则本地调试用的 Cookie 会盖掉线上的。
    """
    p = Path(path) if path else ROOT / ".env"
    try:
        text = p.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, OSError):
        return 0
    n = 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key in os.environ and not override:
            continue
        os.environ[key] = val
        n += 1
    return n


load_dotenv()

DATA_DIR = Path(os.getenv("DATA_DIR") or ROOT / "data")
DB_PATH = Path(os.getenv("DB_PATH") or DATA_DIR / "prices.db")
DOCS_DIR = Path(os.getenv("DOCS_DIR") or ROOT / "docs")
WATCHLIST_PATH = ROOT / "watchlist.json"
PLATFORMS_PATH = Path(os.getenv("PLATFORMS_PATH") or ROOT / "platforms.json")
EVENTS_PATH = Path(os.getenv("EVENTS_PATH") or ROOT / "events.json")

# Steam 市场：currency=23 是人民币，country=CN
STEAM_CURRENCY = os.getenv("STEAM_CURRENCY", "23")
STEAM_COUNTRY = os.getenv("STEAM_COUNTRY", "CN")
STEAM_INTERVAL = float(os.getenv("STEAM_INTERVAL", "3.1"))  # 20 次/分钟 → 3.0s 以上
STEAM_TIMEOUT = float(os.getenv("STEAM_TIMEOUT", "20"))

# BUFF 网页接口需要登录态 Cookie，不带就返回 {"code":"Login Required"}
# 间隔 1.5s 时 Actions 出口 IP 实测 14/40 撞 429（2026-12-01 首轮线上数据）；
# 放宽到 3.5s：40 个标的约 2.3 分钟，对每小时一轮的节奏毫无压力，
# 换取接近零的 429 率——漏采一轮的代价比慢一分钟大。
BUFF_COOKIE = (os.getenv("BUFF_COOKIE") or "").strip()
BUFF_INTERVAL = float(os.getenv("BUFF_INTERVAL", "3.5"))
BUFF_TIMEOUT = float(os.getenv("BUFF_TIMEOUT", "20"))

# 通用采集器（platforms.json 里声明的第三方平台）
GENERIC_TIMEOUT = float(os.getenv("GENERIC_TIMEOUT", "15"))
# 单个扩展平台的总采集预算（秒），超过即中止，避免慢接口把 Actions 跑超时
GENERIC_MAX_SECONDS = float(os.getenv("GENERIC_MAX_SECONDS", "300"))

# 悠悠有品开放平台（appKey + 签名）。签名方案见 collector/sources/uu.py
UU_APP_KEY = (os.getenv("UU_APP_KEY") or "").strip()
UU_APP_SECRET = (os.getenv("UU_APP_SECRET") or "").strip()
UU_PRIVATE_KEY = (os.getenv("UU_PRIVATE_KEY") or "").strip()
UU_SIGN_SCHEME = (os.getenv("UU_SIGN_SCHEME") or "md5").lower()   # md5 | rsa
UU_MARKET_PATH = (os.getenv("UU_MARKET_PATH") or "").strip()      # 必须按文档显式配置

# C5GAME 开放平台（app-key 单凭据，无签名；需账号有生效的 API 套餐）

# 手动报价文件（任意平台看到的价贴进来，当一个数据源）
MANUAL_QUOTES_PATH = Path(os.getenv("MANUAL_QUOTES_PATH") or DATA_DIR / "manual_quotes.json")
C5_APP_KEY = (os.getenv("C5_APP_KEY") or "").strip()
# 部分接口限 1 次/300 秒，所以默认按 300s 排；周度校准只采 5 个标的
UU_INTERVAL = float(os.getenv("UU_INTERVAL", "300"))
UU_MAX_SECONDS = float(os.getenv("UU_MAX_SECONDS", "840"))

# 预测：14 天是平台规则强加的下限（买入后 7×24h 冷却才能再卖）
HORIZON_DAYS = int(os.getenv("HORIZON_DAYS", "14"))
LABEL_SRC = os.getenv("LABEL_SRC", "buff")                        # 标签用哪个源的价格
LABEL_PLATFORM = os.getenv("LABEL_PLATFORM", "buff")              # 按哪个平台的费率扣
BUCKET_SHRINK_K = float(os.getenv("BUCKET_SHRINK_K", "20"))       # 贝叶斯收缩强度
BUCKET_MIN_N = int(os.getenv("BUCKET_MIN_N", "15"))               # 样本少于此不出信号

# ---------------------------------------------------------------- 通知渠道
# 手机端收预警的几条路，填哪条就走哪条，可以同时填多条（互为备份）。
# 国内手机最省事的是 Server酱 / PushPlus（微信直达），邮件是通用兜底。
FEISHU_WEBHOOK = (os.getenv("FEISHU_WEBHOOK") or "").strip()
BARK_URL = (os.getenv("BARK_URL") or "").strip()
TG_BOT_TOKEN = (os.getenv("TG_BOT_TOKEN") or "").strip()
TG_CHAT_ID = (os.getenv("TG_CHAT_ID") or "").strip()
SERVERCHAN_KEY = (os.getenv("SERVERCHAN_KEY") or "").strip()
PUSHPLUS_TOKEN = (os.getenv("PUSHPLUS_TOKEN") or "").strip()

SMTP_HOST = (os.getenv("SMTP_HOST") or "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT") or "465")
SMTP_USER = (os.getenv("SMTP_USER") or "").strip()
SMTP_PASS = (os.getenv("SMTP_PASS") or "").strip()   # QQ/163 是「授权码」，不是登录密码
SMTP_TO = (os.getenv("SMTP_TO") or "").strip() or SMTP_USER
SMTP_SSL = (os.getenv("SMTP_SSL") or "1").lower() not in ("0", "false", "no")

DRY_RUN = (os.getenv("DRY_RUN") or "").lower() in ("1", "true", "yes")

# ---------------------------------------------------------------- 推送策略
# 分级推送：strong 立刻发，其余攒到日报。这是「不把用户逼到关通知」的关键——
# 每小时推一条「某标的偏离均线 2.6 个标准差」，第三天就会被静音，然后真信号也收不到。
ALERT_DIGEST_HOUR = int(os.getenv("ALERT_DIGEST_HOUR", "9"))    # 日报时点（本地时区整点）
QUIET_FROM = int(os.getenv("QUIET_FROM", "23"))                 # 静默时段起点（含）
QUIET_TO = int(os.getenv("QUIET_TO", "8"))                       # 静默时段终点（不含）
QUIET_BLOCK_STRONG = (os.getenv("QUIET_BLOCK_STRONG") or "0").lower() in ("1", "true", "yes")
ALERT_DEDUPE_H = float(os.getenv("ALERT_DEDUPE_H", "18"))       # 同一标的同一规则 N 小时内不重推
ALERT_MAX_LINES = int(os.getenv("ALERT_MAX_LINES", "12"))       # 单条消息最多几条信号
ALERT_MAX_CHARS = int(os.getenv("ALERT_MAX_CHARS", "1500"))     # 单条消息字数上限（留出手机通知摘要的余量）
ALERT_DIGEST_LOOKBACK_H = float(os.getenv("ALERT_DIGEST_LOOKBACK_H", "24"))

# 页面新鲜度：超过这个小时数没成功采集，看板顶部横幅转红。
# 没有这条，「没消息」和「没情况」看起来一模一样。
STALE_HOURS = float(os.getenv("STALE_HOURS", "3"))

# ---------------------------------------------------------------- 长期运行
# 免费方案里先死的不是代码，是三样东西：登录 Cookie、数据库体积、定时额度。
# 三者的共同点是静默失效——不主动报警，等你发现时已经断了几周，
# 而断掉期间的标签（真实成交价）事后补不回来。
# 库体积闸门：GitHub 对单个文件 100 MB 直接拒绝 push。那时采集照常跑、
# 提交全失败，看板停在旧日期，日志里只有一行 push 错误。40 标的每小时
# 约写 170 KB（快照 80 行 + 索引），一年约 60 MB，所以 40 MB 报警
# 等于提前约 5 个月给出迁移窗口。
DB_WARN_MB = float(os.getenv("DB_WARN_MB", "40"))
# 手动维护时默认保留多少天。400 天足够 14 天标签窗口 + 84 天条件概率
# + 一整年的季节对比。只有 --maintain --prune-days 显式调用才会真删。
KEEP_DAYS_DEFAULT = int(os.getenv("KEEP_DAYS_DEFAULT", "400"))

# 看板地址（GitHub Pages）。推送消息末尾会带上它——手机上点通知直接跳过来，
# 不用再去翻书签。留空就不带。
PAGE_URL = (os.getenv("PAGE_URL") or "").strip()

# 预警阈值（单位：百分比数值，如 8 表示 8%）
TH_P24H_DROP = float(os.getenv("TH_P24H_DROP", "8"))
TH_P7D_UP = float(os.getenv("TH_P7D_UP", "15"))
TH_SELL_CNT_DROP = float(os.getenv("TH_SELL_CNT_DROP", "30"))
TH_ZSCORE = float(os.getenv("TH_ZSCORE", "2.5"))
TH_POS_STOP = float(os.getenv("TH_POS_STOP", "-10"))
TH_BREADTH = float(os.getenv("TH_BREADTH", "70"))
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "6"))
# 关注的饰品 24h 涨幅/跌幅超这条线就推（用户点名「涨 20% 提醒我」，全池生效）
BIGMOVE_PCT = float(os.getenv("BIGMOVE_PCT", "20"))
# 在售数量异动阈值：24h 在售量变化 ≥|30%| 触发监测信号（supply_shock）
TH_SUPPLY_SHOCK = float(os.getenv("TH_SUPPLY_SHOCK", "30"))
MIN_VOLUME_CNY = float(os.getenv("MIN_VOLUME_CNY", "0"))  # 0 = 不按成交额过滤

# 跨平台价差（全部扣完手续费后判断）
TH_ARB_NET = float(os.getenv("TH_ARB_NET", "8"))          # 真实价差 >= 8% 才算机会
TH_SWAP_MAX = float(os.getenv("TH_SWAP_MAX", "0.78"))     # 挂刀 <= 78 折算划算
TH_QUOTE_MAX_AGE_H = float(os.getenv("TH_QUOTE_MAX_AGE_H", "3"))  # 报价超过 3h 视为过期
LOCK_DAYS = int(os.getenv("LOCK_DAYS", "7"))              # 饰品交易冷却天数

# 手上真正能动用的钱（元）。填了之后看板多一节「小资金视角」：只列买得起的，
# 并算出每件「回本要涨多少、14 天常规波动够不够、一笔钱能买几注」。
# 0 = 关闭（默认）。这不是筛选偏好，是硬约束：名次再高，买不起也与你无关。
BUDGET_CNY = float(os.getenv("BUDGET_CNY", "0") or 0)

# ---------------------------------------------------------------- AI 三级链路
# 自填 key → GITHUB_TOKEN 走 GitHub Models → 无 key 规则降级（自动判定，不手填）
AI_API_KEY = (os.getenv("AI_API_KEY") or "").strip()


def _ai_provider_guess() -> str:
    """没显式设置 AI_PROVIDER 时按凭据猜：custom | github | none。"""
    if AI_API_KEY:
        return "custom"
    if os.getenv("GITHUB_TOKEN"):
        return "github"
    return "none"


AI_PROVIDER = os.getenv("AI_PROVIDER", "").strip().lower() or _ai_provider_guess()
AI_BASE_URL = (os.getenv("AI_BASE_URL") or "").strip()
AI_MODEL = (os.getenv("AI_MODEL") or "").strip()
AI_TIMEOUT = float(os.getenv("AI_TIMEOUT", "25"))
AI_MAX_TOKENS = int(os.getenv("AI_MAX_TOKENS", "1200"))
AI_DAILY_MAX = int(os.getenv("AI_DAILY_MAX", "8"))      # 每日调用上限，防刷爆额度
AI_REFRESH_H = float(os.getenv("AI_REFRESH_H", "6"))    # 缓存有效期（小时）


def _ai_provider_guess() -> str:
    """没显式设置 AI_PROVIDER 时按凭据猜：custom | github | none。"""
    if AI_API_KEY:
        return "custom"
    if os.getenv("GITHUB_TOKEN"):
        return "github"
    return "none"


# ---------------------------------------------------------------- 涨幅雷达
# 每天 9 点后推一条「相对强势」短名单到手机。
# 门槛按真实数据定：全池「涨 5% 概率」中位只有 10%，RADAR_MIN_P 设成 35 会
# 永远选不出标的，等于关掉功能。要调门槛先跑 intel.direction.build 看分布。
RADAR_TOP_N = int(os.getenv("RADAR_TOP_N", "5"))
RADAR_MIN_P = float(os.getenv("RADAR_MIN_P", "12"))     # p_up5 达标线（% 概率 ×100）
RADAR_MIN_MED = float(os.getenv("RADAR_MIN_MED", "0"))  # med_net 达标线（比例）
RADAR_MAX_SPAN = float(os.getenv("RADAR_MAX_SPAN", "35"))   # 区间过宽的排除（%）
RADAR_PRICE_MIN = float(os.getenv("RADAR_PRICE_MIN", "1"))
RADAR_PRICE_MAX = float(os.getenv("RADAR_PRICE_MAX", "50000"))
RADAR_HOUR = int(os.getenv("RADAR_HOUR", "9"))          # 推送时点（本地时区整点）
RADAR_COOLDOWN_H = float(os.getenv("RADAR_COOLDOWN_H", "48"))  # 同一名单冷却（小时）
RADAR_AI = (os.getenv("RADAR_AI", "1")).lower() not in ("0", "false", "no")
# p_up5 超过这条线（×100）后按上限计分——最高档校准崩了（预测 22.9% 实际 11.5%），
# 不封顶会让雷达偏向「看起来要大涨」的噪声标的（交接文档 §3.2 短期补丁）
RADAR_P_CAP = float(os.getenv("RADAR_P_CAP", "15"))
