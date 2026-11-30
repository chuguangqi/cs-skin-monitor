"""悠悠有品开放平台采集器。

已知（官方文档，非推测）：
  - POST 到 https://gw-openapi.youpin898.com，业务参数在 JSON body
  - 公共参数 appKey / timestamp，timestamp 格式 `yyyy-MM-dd HH:mm:ss`，GMT+8
  - 服务端容忍时间误差 10 分钟
  - sign 放在 URL 查询参数里，不在 body
  - 部分接口限 1 次/300 秒

未知（必须实测）：
  - 签名算法。文档有两种常见形态，本模块都实现：
      A. md5(app_secret + 排序后"k=v&k=v" + app_secret).upper()
      B. SHA256withRSA(排序串, 应用私钥) → Base64
    用 scripts/probe_uu_sign.py 各打一次，看哪个返回 code == 0。

**频率硬限制**：1 次/300 秒 × 40 标的 = 200 分钟/轮，而单个 Actions job
上限 15 分钟只能拿到 3 个。所以本模块只用于周度校准（Top 5 标的），
不做预警数据源 —— 这是算术，不是设计取舍。
"""
import base64
import hashlib
import time
from datetime import datetime, timedelta, timezone

import requests

from .. import config

BASE = "https://gw-openapi.youpin898.com"
TZ_CN = timezone(timedelta(hours=8))

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Content-Type": "application/json; charset=utf-8",
    "Accept": "application/json",
}


class UUError(RuntimeError):
    pass


# ---------------------------------------------------------------- 签名
def sorted_query(params: dict) -> str:
    """按参数名 ASCII 升序拼成 `a=1&b=2`，跳过 sign 与空值。

    这是所有主流开放平台的统一约定；顺序错了签名对不上，
    且服务端只会回一个笼统的"签名错误"，所以这里必须严格。
    """
    items = []
    for k in sorted(params):
        v = params[k]
        if k == "sign" or v is None or v == "":
            continue
        items.append(f"{k}={v}")
    return "&".join(items)


def sign_md5(app_secret: str, query: str) -> str:
    """候选 A：md5(secret + 排序串 + secret) 大写。"""
    raw = f"{app_secret}{query}{app_secret}".encode("utf-8")
    return hashlib.md5(raw).hexdigest().upper()


def sign_rsa(private_key_pem: str, query: str) -> str:
    """候选 B：SHA256withRSA 后 Base64。需要 cryptography 包，未装则报错。"""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as e:
        raise UUError("RSA 签名需要 cryptography 包：pip install cryptography") from e

    key = serialization.load_pem_private_key(
        private_key_pem.encode("utf-8"), password=None)
    sig = key.sign(query.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(sig).decode("ascii")


def uu_timestamp(now: datetime | None = None) -> str:
    return (now or datetime.now(TZ_CN)).astimezone(TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


def make_sign(body: dict, scheme: str = "md5",
              app_secret: str | None = None,
              private_key: str | None = None) -> str:
    query = sorted_query(body)
    if scheme == "rsa":
        if not private_key:
            raise UUError("RSA 签名需要应用私钥（UU_PRIVATE_KEY）")
        return sign_rsa(private_key, query)
    if not app_secret:
        raise UUError("MD5 签名需要应用密钥（UU_APP_SECRET）")
    return sign_md5(app_secret, query)


# ---------------------------------------------------------------- 签名探测
SIGN_WORDS = ("签名", "sign", "驗簽", "验签", "signature")
PATH_WORDS = ("接口", "路径", "不存在", "not found", "invalid url", "404", "api")


def classify(resp, err: str | None = None) -> str:
    """把一次探测响应归类成 sign_ok / sign_bad / unknown / error。

    之所以能这样判：服务端先校验签名、后解析路径，所以
    「路径不存在」本身就说明签名通过了。这让探测不需要知道真实接口路径。

    该性质已实测（2026-11-30）：用假 appKey 打不存在的路径，服务端返回
    `{'code': 4001, 'msg': '验签失败'}` 而不是 404。
    """
    if err:
        low = err.lower()
        if any(w in low for w in ("404", "not found")):
            return "unknown"          # HTTP 层就断了，没走到签名校验
        return "error"

    if not isinstance(resp, dict):
        return "unknown"

    code = resp.get("code")
    if code in (0, "0", 200, "200"):
        return "sign_ok"

    msg = str(resp.get("msg") or resp.get("message") or "")
    low = msg.lower()
    if any(w in low for w in SIGN_WORDS):
        return "sign_bad"
    if any(w in low for w in PATH_WORDS):
        return "sign_ok"              # 签名过了，只是路径不对
    return "unknown"


# ---------------------------------------------------------------- 请求
def call(path: str, params: dict, *, scheme: str = "md5",
         timeout: float = 15.0) -> dict:
    """发一个已签名的请求，原样返回 JSON（不判断业务码，交给调用方）。"""
    app_key = config.UU_APP_KEY
    if not app_key:
        raise UUError("未配置 UU_APP_KEY")

    body = {"appKey": app_key, "timestamp": uu_timestamp(), **params}
    sign = make_sign(body, scheme, config.UU_APP_SECRET, config.UU_PRIVATE_KEY)
    url = BASE + path

    with requests.Session() as s:
        s.headers.update(DEFAULT_HEADERS)
        r = s.post(url, params={"sign": sign}, json=body, timeout=timeout)
    if r.status_code != 200:
        raise UUError(f"HTTP {r.status_code}: {r.text[:200]}")
    try:
        return r.json()
    except ValueError as e:
        raise UUError(f"响应不是 JSON: {r.text[:200]}") from e


# ---------------------------------------------------------------- 采集
def collect(items, on_item, on_health, ids=None, *, path: str | None = None,
            interval: float | None = None, max_seconds: float | None = None):
    """周度校准采集。

    ids: {item_id: 悠悠模板 ID}，来自 store.item_ids(conn, "uu")。
    path: 市场行情接口路径，必须在拿到文档后显式配置——
          猜路径比不配更糟：它会静默抓到错的数据，而看板看起来一切正常。
    """
    key = "uu"
    started = time.time()
    interval = config.UU_INTERVAL if interval is None else interval
    max_seconds = config.UU_MAX_SECONDS if max_seconds is None else max_seconds
    ids = ids or {}

    if not path or not path.startswith("/"):
        on_health(key, 0, 0, None, 0, "未配置接口路径（见 scripts/probe_uu_sign.py）")
        print(f"  [{key}] 跳过：未配置接口路径")
        return 0, 0
    if not config.UU_APP_KEY:
        on_health(key, 0, 0, None, 0, "未配置 UU_APP_KEY")
        print(f"  [{key}] 跳过：未配置 UU_APP_KEY")
        return 0, 0
    if not ids:
        on_health(key, 0, 0, None, 0, "item_ids 表里没有 uu 映射，先跑 resolve 或手工填")
        print(f"  [{key}] 跳过：没有可采的悠悠模板 ID")
        return 0, 0

    targets = [it for it in items if it["id"] in ids]
    if not targets:
        on_health(key, 0, 0, None, 0, "标的池与 uu 映射无交集")
        return 0, 0

    ok = fail = skipped = 0
    msg = ""

    for idx, it in enumerate(targets):
        if time.time() - started > max_seconds:
            skipped = len(targets) - idx
            msg = f"已达 {max_seconds:.0f}s 预算上限，剩余 {skipped} 个未采"
            print(f"  [{key}] {msg}")
            break
        try:
            raw = call(path, {"templateId": ids[it["id"]]})
            payload = parse_market(raw)
            if not payload.get("sell_min"):
                raise UUError(f"响应里没有价格（code={raw.get('code')} msg={raw.get('msg')}）")
            on_item(it, payload)
            ok += 1
        except Exception as e:                              # noqa: BLE001
            fail += 1
            msg = f"{it['cn_name'] or it['market_hash_name']}: {e}"
            print(f"  [{key}] FAIL {msg}")
        if idx < len(targets) - 1:
            time.sleep(interval)

    if skipped:
        fail += skipped
    on_health(key, ok, fail, None, int((time.time() - started) * 1000), msg)
    return ok, fail


def _num(x):
    try:
        if x is None or x == "" or x == "--":
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_market(raw: dict) -> dict:
    """从悠悠市场行情响应里取价格与在租量。

    字段路径先容错多种形态：官方字段名一旦变化，这里只改一处，
    不用动采集主流程。取不到就返回空 dict，由调用方判失败——
    绝不返回 0，0 会被当成真实价格污染统计。
    """
    data = raw.get("data") if isinstance(raw, dict) else None
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        data = raw if isinstance(raw, dict) else {}

    def pick(*keys):
        for k in keys:
            if k in data:
                v = _num(data[k])
                if v is not None:
                    return v
        return None

    out = {}
    sell = pick("marketPrice", "sellPrice", "minSellPrice", "price")
    buy = pick("purchasePrice", "buyPrice", "maxBuyPrice")
    rent = pick("dailyRent", "leasePrice", "rentPrice")
    if sell:
        out["sell_min"] = sell
    if buy:
        out["buy_max"] = buy
    if rent:
        out["rent_daily"] = rent
    cnt = pick("onSaleCount", "sellCount", "listingCount")
    if cnt is not None:
        out["sell_cnt"] = int(cnt)
    return out
