"""BUFF 网页接口：必须带登录 Cookie，否则返回 {"code":"Login Required"}。

合规边界（重要）：
- 官方开发者 API（buff.163.com/developer/documentation）需要实名审核，
  且协议限定用于"购买/赠送至本人 Steam 账号、不得提供给第三方"。
- 本模块走的是网页端的公开 JSON 端点，仅供本人自用、低频查询。
  不要提高频率、不要对外分发数据、不要拿它做商业化。
"""
import time

import requests

from .. import config

BASE = "https://buff.163.com/api/market"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://buff.163.com/market/csgo",
}


class BuffError(RuntimeError):
    pass


def _cookie_header() -> dict:
    if not config.BUFF_COOKIE:
        raise BuffError("未配置 BUFF_COOKIE（见 .env.example）")
    return {"Cookie": config.BUFF_COOKIE}


def fetch_one(session: requests.Session, goods_id: str) -> dict:
    """GET /api/market/goods/info 一次拿到在售最低价、求购最高价、在售/求购量。"""
    r = session.get(
        f"{BASE}/goods/info",
        params={"game": "csgo", "goods_id": goods_id},
        headers={**HEADERS, **_cookie_header()},
        timeout=config.BUFF_TIMEOUT,
    )
    if r.status_code != 200:
        raise BuffError(f"HTTP {r.status_code}")

    try:
        data = r.json()
    except ValueError:
        raise BuffError("返回非 JSON（可能被风控拦截）")

    code = data.get("code")
    if code == "Login Required":
        raise BuffError("Login Required：Cookie 失效或未配置")
    if code != "OK":
        raise BuffError(f"接口返回 code={code}")

    info = (data.get("data") or {}).get("goods_infos") or {}
    if isinstance(info, dict):
        # goods_infos 在部分版本里是 {goods_id: {...}}
        info = next(iter(info.values())) if info else {}

    def _num(key):
        v = info.get(key)
        try:
            return float(v) if v not in (None, "", "0") else None
        except (TypeError, ValueError):
            return None

    def _int(key):
        v = info.get(key)
        try:
            return int(float(v)) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    return {
        "sell_min": _num("sell_min_price"),
        "buy_max": _num("buy_max_price"),
        "sell_cnt": _int("sell_num"),
        "buy_cnt": _int("buy_num"),
    }


def collect(items, on_item, on_health):
    ok = fail = 0
    started = time.time()
    msg = ""

    # 没有 goods_id 的标的直接跳过，不浪费时间
    targets = [i for i in items if i["buff_goods_id"]]
    if not targets:
        on_health("buff", 0, 0, None, 0, "标的池无 buff_goods_id，跳过（先跑 resolve_buff_ids）")
        print("  [buff] 跳过：没有任何标的配置了 buff_goods_id")
        return 0, 0

    with requests.Session() as s:
        s.headers.update(HEADERS)
        for idx, item in enumerate(targets):
            gid = item["buff_goods_id"]
            try:
                payload = fetch_one(s, gid)
                if payload.get("sell_min") is None:
                    raise BuffError("无有效价格")
                on_item(item, payload)
                ok += 1
            except Exception as e:                     # noqa: BLE001
                fail += 1
                msg = f"{item['market_hash_name']}: {e}"
                print(f"  [buff] FAIL {item['market_hash_name']} -> {e}")
                if "Login Required" in str(e):
                    break                              # Cookie 挂了，后面的必然全挂
            if idx < len(targets) - 1:
                time.sleep(config.BUFF_INTERVAL)

    on_health("buff", ok, fail, None, int((time.time() - started) * 1000), msg)
    return ok, fail
