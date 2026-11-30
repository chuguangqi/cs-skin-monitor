"""各平台手续费模型 —— 全部是纯函数，无 I/O，可单测。

本模块存在的唯一理由：**跨平台价差必须扣完手续费才可信**。
两个挂单价相减得到的"价差"是假的，扣费后可能直接归零甚至倒挂。

一个最容易算错、且会系统性扭曲结论的点：
    Steam 的 15% 是加在【卖家净额】上，不是从【买家支付价】里扣 15%。
    买家付 ¥100 → 卖家实收 ¥100 / 1.15 ≈ ¥86.97，不是 ¥100 × 0.85 = ¥85。
    前者实得比例 86.97%，后者 85%，差近 2 个点。
    对一个"真实价差 8% 才值得动手"的决策来说，2 个点足以把结论翻面。

    且 Steam 两项费用各自 floor 到分、各自最低 1 分，所以只能整数分运算 + 反解。
    本实现的反解结果已用 4 个公开数据点核对（见 tests/test_fees.py）：
    $0.03→$0.01、$0.25→$0.22、$1.00→$0.88、$10.00→$8.70、$100.00→$86.97。

其余平台（BUFF / 悠悠 / C5 / IGXE）是对成交价直接乘费率，部分有单笔封顶，
与 Steam 是两套算法，不能共用一条公式。

费率是"会变的事实"，不是常量：BUFF 官方公告已把出售费率由 2.5% 下调至 1.5%，
但第三方站点到 2026 年中仍报 2.5%。所以每个费率都可用环境变量覆盖，
默认值取有官方出处者，冲突时取保守（对用户不利）的一侧。
"""
import os
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP


@dataclass(frozen=True)
class FeeRule:
    key: str
    label: str
    rate: float                  # 卖出费率（对成交价的简化模型）
    cap_cny: float | None        # 单笔手续费封顶（元）；None = 不封顶
    withdraw_rate: float         # 提现费率（单独计，默认不进交易净额）
    note: str


# ---------------------------------------------------------------- 费率表
# 覆盖方式：FEE_<KEY>_RATE / FEE_<KEY>_CAP，例如 FEE_BUFF_RATE=0.025
def _env_rate(key: str, default: float) -> float:
    raw = os.getenv(f"FEE_{key.upper()}_RATE")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_cap(key: str, default: float | None) -> float | None:
    raw = os.getenv(f"FEE_{key.upper()}_CAP")
    if raw is None or raw == "":
        return default
    try:
        v = float(raw)
        return None if v <= 0 else v
    except ValueError:
        return default


_RULES = {
    "steam": FeeRule(
        "steam", "Steam 社区市场", 0.15, None, 0.0,
        "5% Steam 费 + 10% CS2 费，均按下单净额计、各自 floor 到分且最低 1 分；"
        "余额不可提现，只能买游戏",
    ),
    "buff": FeeRule(
        "buff", "网易 BUFF", 0.015, None, 0.01,
        "官方公告出售费已由 2.5% 下调至 1.5%；第三方站点到 2026 年中仍报 2.5%，"
        "此处取官方 1.5%，可用 FEE_BUFF_RATE=0.025 改保守值",
    ),
    "uu": FeeRule(
        "uu", "悠悠有品", 0.01, None, 0.0,
        "普通卖家 1%；VIP 另有折扣，未建模",
    ),
    "c5": FeeRule(
        "c5", "C5GAME", 0.02, 100.0, 0.009,
        "CS2 抽成 2%，单笔 100 元封顶",
    ),
    "igxe": FeeRule(
        "igxe", "IGXE", 0.025, 100.0, 0.0,
        "两个来源冲突（1% 与 2.5%），取保守值 2.5%，单笔 100 元封顶",
    ),
}

# 买家侧这几家都不收买家费，故买入成本 = 挂单在售价
BUYER_FEE = {k: 0.0 for k in _RULES}

STEAM_BASE_RATE = 0.05        # Steam 交易费
STEAM_GAME_RATE = 0.10        # CS2 发行商费
STEAM_MIN_FEE_CENTS = 1       # 每项最低 1 分，共 2 分


def rule(key: str) -> FeeRule:
    """取费率规则；未知平台抛 KeyError，避免静默按 0 费率算出假价差。"""
    k = (key or "").lower()
    if k not in _RULES:
        raise KeyError(f"未知平台: {key}（已支持: {', '.join(_RULES)}）")
    r = _RULES[k]
    return FeeRule(r.key, r.label, _env_rate(k, r.rate), _env_cap(k, r.cap_cny),
                   r.withdraw_rate, r.note)


def platforms() -> list[str]:
    return list(_RULES)


def label(key: str) -> str:
    try:
        return rule(key).label
    except KeyError:
        return key


# ---------------------------------------------------------------- 分制工具
def _cents(x) -> int:
    """元 → 整数分，四舍五入到分。用 Decimal 避免 0.1+0.2 类浮点误差。"""
    return int((Decimal(str(x)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _yuan(c: int) -> float:
    return float(Decimal(c) / 100)


# ---------------------------------------------------------------- Steam 专用
def steam_fee_cents(net_cents: int) -> int:
    """卖家净额（分）→ 两项手续费合计（分）。各 floor 到分、各最低 1 分。"""
    if net_cents <= 0:
        return 0
    f_steam = max(STEAM_MIN_FEE_CENTS, net_cents * 5 // 100)
    f_game = max(STEAM_MIN_FEE_CENTS, net_cents * 10 // 100)
    return f_steam + f_game


def steam_net_cents(buyer_pays_cents: int) -> int:
    """买家支付（分）→ 卖家实收（分）。二分反解，单调保证唯一。

    约束：净额 + 手续费(净额) <= 买家支付，取满足该式的最大净额。
    """
    if buyer_pays_cents <= 0:
        return 0
    lo, hi = 0, buyer_pays_cents
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if mid + steam_fee_cents(mid) <= buyer_pays_cents:
            lo = mid
        else:
            hi = mid - 1
    return lo


def steam_net_from_buyer(buyer_pays_cny: float) -> float:
    """买家支付 ¥x → 卖家 Steam 钱包实收 ¥y。"""
    return _yuan(steam_net_cents(_cents(buyer_pays_cny)))


def steam_buyer_pays(net_wanted_cny: float) -> float:
    """卖家想实收 ¥x → 买家需要支付 ¥y（正解，用于定挂牌价）。"""
    c = _cents(net_wanted_cny)
    return _yuan(c + steam_fee_cents(c))


def steam_effective_rate(buyer_pays_cny: float) -> float:
    """以买家支付价为分母的实际费率，约 13.04%，不是 15%。"""
    p = _cents(buyer_pays_cny)
    if p <= 0:
        return 0.0
    return (p - steam_net_cents(p)) / p


# ---------------------------------------------------------------- 通用接口
def net_proceeds(platform: str, buyer_pays_cny: float) -> float:
    """某平台按 ¥buyer_pays 卖出后，卖家到手多少（只扣卖出费，未扣提现费）。"""
    if buyer_pays_cny is None or buyer_pays_cny <= 0:
        return 0.0
    r = rule(platform)
    if r.key == "steam":
        return steam_net_from_buyer(buyer_pays_cny)
    price_c = _cents(buyer_pays_cny)
    # 费率算出来的是「元」，必须先换成「分」再从分制总额里扣，否则会少扣 100 倍
    fee_c = int((Decimal(price_c) * Decimal(str(r.rate)))
                .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if r.cap_cny is not None:
        fee_c = min(fee_c, _cents(r.cap_cny))
    return _yuan(max(0, price_c - fee_c))


def net_after_withdraw(platform: str, buyer_pays_cny: float) -> float:
    """再扣提现费，得到真正能落进银行卡的金额（Steam 恒为 0：余额不可提现）。"""
    net = net_proceeds(platform, buyer_pays_cny)
    r = rule(platform)
    if r.key == "steam":
        return 0.0
    return round(net * (1 - r.withdraw_rate), 2)


def cost_to_buy(platform: str, listed_price_cny: float) -> float:
    """买入成本：这几家买家侧 0 费，故等于挂单价。留接口以便将来接有买家费的平台。"""
    if listed_price_cny is None:
        return 0.0
    r = rule(platform)
    return round(listed_price_cny * (1 + BUYER_FEE.get(r.key, 0.0)), 2)


def summary_table() -> list[dict]:
    """给看板/文档用：各平台费率一览。"""
    out = []
    for k in _RULES:
        r = rule(k)
        out.append({
            "key": k,
            "label": r.label,
            "rate": r.rate,
            "cap": r.cap_cny,
            "withdraw": r.withdraw_rate,
            "note": r.note,
        })
    return out
