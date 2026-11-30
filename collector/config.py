"""集中配置：一切通过环境变量覆盖，代码里不出现密钥。"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR") or ROOT / "data")
DB_PATH = Path(os.getenv("DB_PATH") or DATA_DIR / "prices.db")
DOCS_DIR = Path(os.getenv("DOCS_DIR") or ROOT / "docs")
WATCHLIST_PATH = ROOT / "watchlist.json"
PLATFORMS_PATH = Path(os.getenv("PLATFORMS_PATH") or ROOT / "platforms.json")

# Steam 市场：currency=23 是人民币，country=CN
STEAM_CURRENCY = os.getenv("STEAM_CURRENCY", "23")
STEAM_COUNTRY = os.getenv("STEAM_COUNTRY", "CN")
STEAM_INTERVAL = float(os.getenv("STEAM_INTERVAL", "3.1"))  # 20 次/分钟 → 3.0s 以上
STEAM_TIMEOUT = float(os.getenv("STEAM_TIMEOUT", "20"))

# BUFF 网页接口需要登录态 Cookie，不带就返回 {"code":"Login Required"}
BUFF_COOKIE = (os.getenv("BUFF_COOKIE") or "").strip()
BUFF_INTERVAL = float(os.getenv("BUFF_INTERVAL", "1.5"))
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
# 部分接口限 1 次/300 秒，所以默认按 300s 排；周度校准只采 5 个标的
UU_INTERVAL = float(os.getenv("UU_INTERVAL", "300"))
UU_MAX_SECONDS = float(os.getenv("UU_MAX_SECONDS", "840"))

# 预测：14 天是平台规则强加的下限（买入后 7×24h 冷却才能再卖）
HORIZON_DAYS = int(os.getenv("HORIZON_DAYS", "14"))
LABEL_SRC = os.getenv("LABEL_SRC", "buff")                        # 标签用哪个源的价格
LABEL_PLATFORM = os.getenv("LABEL_PLATFORM", "buff")              # 按哪个平台的费率扣
BUCKET_SHRINK_K = float(os.getenv("BUCKET_SHRINK_K", "20"))       # 贝叶斯收缩强度
BUCKET_MIN_N = int(os.getenv("BUCKET_MIN_N", "15"))               # 样本少于此不出信号

# 通知渠道，任选其一填
FEISHU_WEBHOOK = (os.getenv("FEISHU_WEBHOOK") or "").strip()
BARK_URL = (os.getenv("BARK_URL") or "").strip()
TG_BOT_TOKEN = (os.getenv("TG_BOT_TOKEN") or "").strip()
TG_CHAT_ID = (os.getenv("TG_CHAT_ID") or "").strip()
DRY_RUN = (os.getenv("DRY_RUN") or "").lower() in ("1", "true", "yes")

# 预警阈值（单位：百分比数值，如 8 表示 8%）
TH_P24H_DROP = float(os.getenv("TH_P24H_DROP", "8"))
TH_P7D_UP = float(os.getenv("TH_P7D_UP", "15"))
TH_SELL_CNT_DROP = float(os.getenv("TH_SELL_CNT_DROP", "30"))
TH_ZSCORE = float(os.getenv("TH_ZSCORE", "2.5"))
TH_POS_STOP = float(os.getenv("TH_POS_STOP", "-10"))
TH_BREADTH = float(os.getenv("TH_BREADTH", "70"))
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "6"))
MIN_VOLUME_CNY = float(os.getenv("MIN_VOLUME_CNY", "0"))  # 0 = 不按成交额过滤

# 跨平台价差（全部扣完手续费后判断）
TH_ARB_NET = float(os.getenv("TH_ARB_NET", "8"))          # 真实价差 >= 8% 才算机会
TH_SWAP_MAX = float(os.getenv("TH_SWAP_MAX", "0.78"))     # 挂刀 <= 78 折算划算
TH_QUOTE_MAX_AGE_H = float(os.getenv("TH_QUOTE_MAX_AGE_H", "3"))  # 报价超过 3h 视为过期
LOCK_DAYS = int(os.getenv("LOCK_DAYS", "7"))              # 饰品交易冷却天数
