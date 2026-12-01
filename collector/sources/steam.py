"""Steam 社区市场：官方未公开的公开端点，20 次/分钟、1000 次/天（按 IP）。"""
import re
import time

import requests

from .. import config

URL = "https://steamcommunity.com/market/priceoverview/"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://steamcommunity.com/market/",
}

_NUM = re.compile(r"[-+]?\d[\d,]*\.?\d*")


def _to_float(s):
    """'¥ 1,234.56' → 1234.56；'¥--' / None → None"""
    if not s or not isinstance(s, str):
        return None
    m = _NUM.search(s.replace("\u00a0", " "))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


class SteamError(RuntimeError):
    pass


def fetch_one(session: requests.Session, market_hash_name: str) -> dict:
    """返回 {sell_min, volume}；失败抛 SteamError。"""
    params = {
        "appid": 730,
        "currency": config.STEAM_CURRENCY,
        "market_hash_name": market_hash_name,
        "country": config.STEAM_COUNTRY,
    }
    r = session.get(URL, params=params, headers=HEADERS, timeout=config.STEAM_TIMEOUT)

    if r.status_code == 429:
        raise SteamError("429 限流（降低频率或换出口 IP）")
    if r.status_code != 200:
        raise SteamError(f"HTTP {r.status_code}")

    try:
        data = r.json()
    except ValueError:
        raise SteamError("返回非 JSON（多为被拦截或需要登录）")

    if not data.get("success"):
        raise SteamError("success=false（标的名拼写错误或该区无在售）")

    low = _to_float(data.get("lowest_price"))
    med = _to_float(data.get("median_price"))
    vol_raw = (data.get("volume") or "").replace(",", "")
    volume = int(vol_raw) if vol_raw.isdigit() else None

    return {"sell_min": low, "median": med, "volume": volume}


def collect(items, on_item, on_health):
    """遍历标的池；on_item(item, payload) 落库，on_health(...) 记健康度。

    连续 8 次 429 直接熔断中止：429 退避一次 30 秒，逐个硬刚会把整个
    采集窗口（Actions job 有时限）耗光——2026-11-30 那次 15 连 429
    白等 8 分钟就是这么来的。熔断比逐个退避诚实：整个出口 IP 已被
    风控，剩下的标的结果只会一样。
    """
    ok = fail = 0
    last_code = None
    started = time.time()
    msg = ""
    streak_429 = 0

    with requests.Session() as s:
        s.headers.update(HEADERS)
        for idx, item in enumerate(items):
            name = item["market_hash_name"]
            try:
                payload = fetch_one(s, name)
                if payload.get("sell_min") is None:
                    raise SteamError("无有效价格")
                on_item(item, payload)
                ok += 1
                streak_429 = 0
            except Exception as e:                     # noqa: BLE001
                fail += 1
                last_code = 429 if "429" in str(e) else last_code
                msg = f"{name}: {e}"
                print(f"  [steam] FAIL {name} -> {e}")
                if "429" in str(e):
                    # 限流只能退避，硬刚会把 IP 打死
                    time.sleep(30)
                    streak_429 += 1
                    if streak_429 >= 8:
                        skipped = len(items) - idx - 1
                        print(f"  [steam] 连续 {streak_429} 次 429，出口 IP 已被风控，"
                              f"熔断中止（剩余 {skipped} 个标的不浪费时间）")
                        msg = f"熔断: 连续{streak_429}次429; 最后: {msg}"
                        break
            if idx < len(items) - 1:
                time.sleep(config.STEAM_INTERVAL)

    on_health("steam", ok, fail, last_code, int((time.time() - started) * 1000), msg)
    return ok, fail
