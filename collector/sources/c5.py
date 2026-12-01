"""C5GAME 开放平台采集器（批量在售价）。

官方文档口径（opendoc.c5game.com）：
  - POST https://openapi.c5game.com/merchant/product/price/batch?app-key=xxx
  - body: {"appId":"730","marketHashNames":["AK-47 | Redline (Field-Tested)", ...]}
  - 返回 data 为 {market_hash_name: {itemId, price, count, website}} 的字典
  - price 单位是元（C5 以人民币计价），count 是在售数量
  - 限流默认 50 qps，全池 40 个标的一次请求即可，无逐标的间隔
  - **会员制**（2026-09-10 公告）：账号需有生效的 API 套餐（免费版/个人版/专业版），
    没有套餐时接口返回 errorCode=401110「当前没有生效的API套餐」——
    key 本身有效与否与套餐无关，两件事分开判断。

合规边界：与 buff.py 同口径——网页端公开 JSON 端点，仅供本人自用、低频查询，
不对外分发数据。
"""
import time

import requests

from .. import config

BASE = "https://openapi.c5game.com"
BATCH_PATH = "/merchant/product/price/batch"
APP_ID = "730"          # CSGO/CS2 的 Steam appid
BATCH_LIMIT = 40       # 单次请求最多带多少个名字（保守值，接口未明示上限）

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Content-Type": "application/json",
    "Accept-Encoding": "gzip, br, zstd, deflate",
    "Referer": "https://www.c5game.com/",
}


class C5Error(RuntimeError):
    pass


def parse_batch(payload: dict) -> dict:
    """把批量接口返回解析成 {market_hash_name: {sell_min, sell_cnt}}。

    纯函数，无网络无库——返回结构、失败码、单位换算都在这里钉死。
    规则：
    - success=false 或 errorCode != 0 → C5Error（调用方据此判断 key/套餐问题）；
    - price 可能是字符串或数字（官方示例是数字），统一 float；
    - price/count 缺失或 ≤0 的条目直接丢弃，不进库（零价格会污染统计）。
    """
    if not isinstance(payload, dict):
        raise C5Error("返回不是 JSON 对象")
    if payload.get("success") is False or payload.get("errorCode") not in (0, None):
        code = payload.get("errorCode")
        msg = payload.get("errorMsg") or "未知错误"
        hint = ("（账号没有生效的 API 套餐，去个人中心开通；"
                "若已开通则是 key 有误）" if code == 401110 else "")
        raise C5Error(f"接口返回错误 {code}: {msg}{hint}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise C5Error("响应缺少 data 字典")
    out = {}
    for name, item in data.items():
        if not isinstance(item, dict):
            continue
        try:
            price = float(item.get("price"))
        except (TypeError, ValueError):
            continue
        try:
            cnt = int(item.get("count") or 0)
        except (TypeError, ValueError):
            cnt = 0
        if price <= 0:
            continue
        out[name] = {"sell_min": round(price, 2), "sell_cnt": cnt}
    return out


def fetch_batch(session: requests.Session, app_key: str,
                names: list[str]) -> dict:
    """一次请求采回一批饰品的在售价。app_key 缺失直接报错，不发请求。"""
    if not app_key:
        raise C5Error("未配置 C5_APP_KEY（在个人中心-API管理申请 app-key）")
    if not names:
        return {}
    r = session.post(
        f"{BASE}{BATCH_PATH}",
        params={"app-key": app_key},
        json={"appId": APP_ID, "marketHashNames": names[:BATCH_LIMIT]},
        headers=HEADERS,
        timeout=config.GENERIC_TIMEOUT,
    )
    if r.status_code != 200:
        raise C5Error(f"HTTP {r.status_code}")
    try:
        payload = r.json()
    except ValueError:
        raise C5Error("返回非 JSON（可能被风控拦截）")
    return parse_batch(payload)


def collect(items, on_item, on_health):
    """全池一次批量采集。C5 的 50qps 限额下不需要逐标的间隔。"""
    key = config.C5_APP_KEY
    started = time.time()
    # items 可能是 dict 也可能是 sqlite3.Row（两种都不支持 .get 混用，
    # 统一用下标取值 + 容错）
    def _name(i):
        try:
            v = i["market_hash_name"]
        except (KeyError, IndexError, TypeError):
            return ""
        return (v or "").strip() if isinstance(v, str) else str(v or "")

    names = [_name(i) for i in items]
    names = [n for n in names if n]
    if not names:
        on_health("c5", 0, 0, None, 0, "标的池为空，跳过")
        return 0, 0
    try:
        got = fetch_batch(requests.Session(), key, names)
    except Exception as e:                                   # noqa: BLE001
        on_health("c5", 0, len(names), None, int((time.time() - started) * 1000),
                  str(e))
        print(f"  [c5] FAIL 全池批量请求失败 -> {e}")
        return 0, len(names)
    ok = 0
    for it in items:
        name = _name(it)
        payload = got.get(name)
        if payload is None:
            continue          # 该条目接口没返回（可能下架/名称不匹配）
        on_item(it, {**payload, "_src": "c5"})
        ok += 1
    miss = len(names) - ok
    on_health("c5", ok, miss, None, int((time.time() - started) * 1000),
              "" if miss == 0 else f"{miss} 个标的接口未返回")
    return ok, miss
