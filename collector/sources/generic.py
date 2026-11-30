"""通用 JSON 采集器：用声明式配置接入任意返回 JSON 的交易平台。

为什么不做成每个平台一个硬编码模块：
C5GAME、IGXE 没有公开的报价接口文档，悠悠有品的开放平台需要 appKey + RSA 签名
且市场类接口限 1 次/300 秒。凭据和接口细节都在用户手里，我这边无法验证。
硬编码一堆没跑过的请求路径，比不做更糟——它看起来能用，实际全是猜的。

所以这里只做「把 JSON 里的某个值按路径取出来」这一件事，平台差异全部进配置：
    url 模板、请求方法、请求头、字段映射、采集间隔。

配置示例见 platforms.json。字段路径支持点号与数组下标：
    "data.items.0.sell_price"   →  obj["data"]["items"][0]["sell_price"]
"""
import json
import time
from pathlib import Path

import requests

from .. import config

DEFAULT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 允许写入 price_snapshots 的字段，其余一律丢弃，避免脏字段进库
ALLOWED = ("sell_min", "buy_max", "sell_cnt", "buy_cnt", "volume")


class GenericError(RuntimeError):
    pass


# ---------------------------------------------------------------- 路径取值（纯函数）
def pick(obj, path: str):
    """按 "a.b.0.c" 取值；任一层缺失返回 None，不抛错（缺字段是常态）。

    数字段自动当作列表下标。字符串里带点的键无法表达，属已知限制——
    这类平台需要在外层加一层映射，而不是在这里堆特例。
    """
    if not path:
        return obj
    cur = obj
    for seg in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            if seg in cur:
                cur = cur[seg]
            elif seg.isdigit() and seg in {str(k) for k in cur}:
                cur = cur[seg]
            else:
                return None
        elif isinstance(cur, (list, tuple)):
            if not seg.isdigit():
                return None
            i = int(seg)
            cur = cur[i] if 0 <= i < len(cur) else None
        else:
            return None
    return cur


def _num(v):
    """价格类：清洗成 float；空值/'--'/非数字返回 None。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("¥", "").replace("￥", "")
    if not s or s in {"-", "--", "null", "None"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _int(v):
    f = _num(v)
    return None if f is None else int(f)


def normalize(raw: dict, mapping: dict) -> dict:
    """把平台原始 JSON 按映射整理成统一的 payload。缺的字段不写进去。"""
    out = {}
    for field, path in (mapping or {}).items():
        if field not in ALLOWED:
            continue
        v = pick(raw, path)
        val = _int(v) if field in ("sell_cnt", "buy_cnt", "volume") else _num(v)
        if val is not None:
            out[field] = val
    return out


# ---------------------------------------------------------------- 配置
def load_platforms(path: Path | None = None) -> list[dict]:
    p = Path(path or config.PLATFORMS_PATH)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        print(f"  [generic] 配置文件读取失败 {p}: {e}")
        return []
    rows = data.get("platforms", data if isinstance(data, list) else [])
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        r = dict(r)
        r.setdefault("enabled", False)
        r.setdefault("method", "GET")
        r.setdefault("headers", {})
        r.setdefault("map", {})
        r.setdefault("interval", 2.0)
        r.setdefault("url", "")
        out.append(r)
    return out


def _field(item, name: str, default=None):
    """兼容 dict 与 sqlite3.Row 的取值。

    Row 有 keys() 但不支持 .get()，dict 支持 .get() 但缺键会抛 KeyError，
    所以两者都用下标 + 捕获异常，统一成一个入口。
    """
    try:
        v = item[name]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def _render(url: str, item: dict) -> str:
    """把 {market_hash_name} / {buff_goods_id} 等占位符替换掉。"""
    vals = {
        "market_hash_name": _field(item, "market_hash_name", ""),
        "buff_goods_id": _field(item, "buff_goods_id", ""),
        "cn_name": _field(item, "cn_name", ""),
    }
    try:
        return url.format(**vals)
    except KeyError as e:
        raise GenericError(f"URL 模板里有未知占位符 {e}")


# ---------------------------------------------------------------- 采集
def collect(platform: dict, items, on_item, on_health) -> tuple[int, int]:
    """采集一个平台。配置可能来自手写的 platforms.json，字段允许缺失。"""
    key = platform.get("key") or "unknown"
    url_tpl = platform.get("url") or ""
    mapping = platform.get("map") or {}
    started = time.time()
    msg = ""

    if not url_tpl:
        on_health(key, 0, 0, None, 0, "未配置 url，跳过")
        print(f"  [{key}] 跳过：未配置 url")
        return 0, 0
    if not mapping:
        on_health(key, 0, 0, None, 0, "未配置 map，无法解析字段")
        print(f"  [{key}] 跳过：未配置字段映射 map")
        return 0, 0

    headers = {**DEFAULT_HEADERS, **(platform.get("headers") or {})}
    method = (platform.get("method") or "GET").upper()
    interval = float(platform.get("interval") or 0)
    ok = fail = 0
    budget = float(platform.get("max_seconds") or config.GENERIC_MAX_SECONDS)
    skipped = 0

    with requests.Session() as s:
        s.headers.update(headers)
        for idx, item in enumerate(items):
            # 硬预算：悠悠那类 interval=300s 的接口，24 个标的会把 Actions 跑满 2 小时。
            # 到点就停并把剩余标的记进健康度，不要静默拖到 workflow 超时被杀。
            if time.time() - started > budget:
                skipped = len(items) - idx
                msg = (f"已达 {budget:.0f}s 采集中止，剩余 {skipped} 个标的未采"
                       f"（调小标的数或降低 interval）")
                print(f"  [{key}] {msg}")
                break
            try:
                url = _render(url_tpl, item)
                if method == "POST":
                    r = s.post(url, json={"name": _field(item, "market_hash_name", "")},
                               timeout=config.GENERIC_TIMEOUT)
                else:
                    r = s.get(url, timeout=config.GENERIC_TIMEOUT)
                if r.status_code != 200:
                    raise GenericError(f"HTTP {r.status_code}")
                raw = r.json()
                payload = normalize(raw, mapping)
                if not payload.get("sell_min") and not payload.get("buy_max"):
                    raise GenericError("映射后无有效价格（检查 map 路径）")
                on_item(item, payload)
                ok += 1
            except Exception as e:                          # noqa: BLE001
                fail += 1
                nm = _field(item, "market_hash_name", "?")
                msg = f"{nm}: {e}"
                print(f"  [{key}] FAIL {nm} -> {e}")
            if idx < len(items) - 1:
                time.sleep(interval)

    if skipped:
        fail += skipped
        msg = f"已达 {budget:.0f}s 采集中止，剩余 {skipped} 个标的未采"
    on_health(key, ok, fail, None, int((time.time() - started) * 1000), msg)
    return ok, fail
