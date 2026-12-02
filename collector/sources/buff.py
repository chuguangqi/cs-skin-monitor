"""BUFF 网页接口。

登录要求（实测，2026-11）：
- `/api/market/goods`（搜索/列表）**需要** Cookie，不带返回 Login Required
- `/api/market/goods/info`（单品详情）**不需要** Cookie，游客态就能拿到价格

这条差异决定了 Cookie 的真实定位：它只在**一次性回填 goods_id** 时必要，
日常采集不依赖它。所以 Cookie 过期不会让报价断供，只影响新增标的的解析。

合规边界（重要）：
- 官方开发者 API（buff.163.com/developer/documentation）需要实名审核，
  且协议限定用于"购买/赠送至本人 Steam 账号、不得提供给第三方"。
- 本模块走的是网页端的公开 JSON 端点，仅供本人自用、低频查询。
  不要提高频率、不要对外分发数据、不要拿它做商业化。
"""
import time
from datetime import datetime, timezone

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
    """有就带上，没有也不阻断 —— info 接口游客可读。

    早先版本在这里直接抛错，等于把一个「可选」凭据写成了硬依赖，
    让整条采集链在没有 Cookie 时完全停摆。
    """
    return {"Cookie": config.BUFF_COOKIE} if config.BUFF_COOKIE else {}


def _pick_info(data: dict, goods_id: str) -> dict:
    """从响应里挑出真正带价格的那一层，兼容两种结构。

    旧结构：data.goods_infos = {goods_id: {sell_min_price: ...}}
    新结构（2026-11 实测）：goods_infos 是空 dict，价格直接铺在 data 顶层

    只认 goods_infos 的话，新结构下每个标的都会被判「无有效价格」，
    表现为「Cookie 配好了、采集 ok=0」——最难查的那种坏法。
    """
    if not isinstance(data, dict):
        return {}
    infos = data.get("goods_infos")
    if isinstance(infos, dict) and infos:
        got = infos.get(str(goods_id))
        if not isinstance(got, dict):
            got = next(iter(infos.values()), {})
        if isinstance(got, dict) and got.get("sell_min_price") not in (None, "", "0"):
            return got
    return data


def _steam_cny(raw: dict):
    """从 raw.data.goods_info 取 steam_price_cny（值级转换）。

    注意不能复用 _num——那个接收键名再查 info；这里拿到的是值。
    """
    v = (raw.get("goods_info") or {}).get("steam_price_cny")
    try:
        return float(v) if v not in (None, "", "0") else None
    except (TypeError, ValueError):
        return None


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

    raw = data.get("data") or {}
    info = _pick_info(raw, goods_id)
    if not info:
        raise BuffError("响应里没有商品数据（goods_id 可能不存在）")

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
        # Steam 参考价（BUFF 转引）：Steam 直连被风控时的间接 Steam 数据源。
        # steam_price_cny 是人民币口径（Steam CN 市场），直接可当 steam 快照用。
        # 注意它不在 info 顶层（新结构价格铺顶层），在 goods_info（单数）子对象里——
        # info 里没有就回 raw.data.goods_info 取。
        "steam_price_cny": (_num("steam_price_cny")
                            or _steam_cny(raw)),
    }


def parse_history_points(points: list) -> list[tuple]:
    """把 BUFF price_history 的点位解析成 [(datetime_utc, 在售最低价)]。

    纯函数，无网络无库——历史端点一次性给全年日线，这是 K 线判定和
    60 日位置分位能立刻生效的数据来源。规则：
    - 点位格式 [毫秒时间戳, 价格]；时间戳非法或价格 None/≤0 的点直接丢弃；
    - 同一时间戳重复出现时保留最后一次（字典语义，天然去重）；
    - 返回按时间升序。
    """
    out: dict = {}
    for p in points or []:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            continue
        ms, price = p[0], p[1]
        if not isinstance(ms, (int, float)) or ms <= 0:
            continue
        try:
            price = float(price)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        ts = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        out[ts] = price
    return sorted(out.items())


def fetch_price_history(session: requests.Session, goods_id: str,
                        days: int = 365) -> list[tuple]:
    """GET /api/market/goods/price_history/buff/v2 拉历史日线。

    该端点**需要 Cookie**（实测 2026-12，游客态返回 Login Required），
    所以历史回补是一次性/低频动作，不是日常采集的一部分。
    返回 [(utc_datetime, 在售最低价)]，按时间升序。
    """
    r = session.get(
        f"{BASE}/goods/price_history/buff/v2",
        params={"game": "csgo", "goods_id": goods_id,
                "currency": "CNY", "days": days},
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
        raise BuffError("Login Required：历史接口需要有效 Cookie")
    if code != "OK":
        raise BuffError(f"接口返回 code={code}")
    lines = ((data.get("data") or {}).get("lines")) or []
    sell = next((l for l in lines if l.get("key") == "sell_min_price_history"),
                None)
    if sell is None:
        raise BuffError("响应缺少 sell_min_price_history 线")
    return parse_history_points(sell.get("points") or [])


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
