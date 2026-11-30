#!/usr/bin/env python
"""用 BUFF 的搜索接口批量解析 goods_id，回填到 watchlist.json。

用法：
    python scripts/resolve_buff_ids.py                 # 只处理 buff_goods_id 为空的
    python scripts/resolve_buff_ids.py --dry-run       # 只看匹配结果，不改文件
    python scripts/resolve_buff_ids.py --force         # 全部重解析
    python scripts/resolve_buff_ids.py --verify        # 回查 goods/info 二次确认

离线验证（不需要 Cookie / 不需要联网）：
    python scripts/resolve_buff_ids.py --fixture tests/fixtures/buff_ok.json --dry-run

匹配策略：以 market_hash_name（Steam 标准名）为锚点做归一化精确匹配。
一个标准名对应多个商品（多普勒相位、表面淬火图案等）时判为歧义，不自动写入，
交给人眼看 —— 写错了比没写更糟。
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from collector import config  # noqa: E402

SEARCH_URL = "https://buff.163.com/api/market/goods"
INFO_URL = "https://buff.163.com/api/market/goods/info"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://buff.163.com/market/csgo",
}

WEAR_CN = {
    "Factory New": "崭新出厂",
    "Minimal Wear": "略有磨损",
    "Field-Tested": "久经沙场",
    "Well-Worn": "破损不堪",
    "Battle-Scarred": "战痕累累",
}


# ------------------------------------------------------------------ 读写
def load_watchlist(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        data = {"items": data}
    data.setdefault("items", [])
    for it in data["items"]:
        # 注释行不补字段：补了会在文件里多出一行 "buff_goods_id": null，
        # 每次跑都产生无意义的 diff。
        if (it.get("market_hash_name") or "").strip():
            it.setdefault("buff_goods_id", None)
    return data


def dump_watchlist(data: dict, path: Path) -> None:
    """一个标的占一行，便于 Git diff 时一眼看出改了哪个。"""
    lines = ["{"]
    for k, v in data.items():
        if k == "items":
            continue
        lines.append(f'  {json.dumps(k, ensure_ascii=False)}: '
                     f'{json.dumps(v, ensure_ascii=False)},')
    lines.append('  "items": [')
    items = data["items"]
    for i, it in enumerate(items):
        lines.append("    " + json.dumps(it, ensure_ascii=False)
                     + ("," if i < len(items) - 1 else ""))
    lines.append("  ]")
    lines.append("}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ 匹配
def norm(s: str) -> str:
    """归一化：去星号、统一括号、压空格、转小写。"""
    s = (s or "").replace("★", "").replace("（", "(").replace("）", ")")
    s = s.replace("™", "").replace("｜", "|")
    return re.sub(r"\s+", " ", s).strip().lower()


def score(item: dict, cand: dict) -> float:
    """1.0 = 标准名完全一致；0.9 = 中文名完全一致；0 = 不匹配。"""
    want = norm(item["market_hash_name"])
    got = norm(cand.get("market_hash_name") or "")
    if got and got == want:
        return 1.0
    cn = norm(item.get("cn_name") or "")
    if cn and norm(cand.get("name") or "") == cn:
        return 0.9
    return 0.0


def gid_of(cand: dict):
    for k in ("id", "goods_id"):
        if cand.get(k) not in (None, ""):
            return str(cand[k])
    return None


# ------------------------------------------------------------------ 采集
class Api:
    """夹具优先，没有夹具才走网络 —— 保证逻辑可离线验证。"""

    def __init__(self, cookie: str, fixture: Path | None = None):
        self.fixture = fixture
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        if cookie:
            self.session.headers["Cookie"] = cookie
        self.requests_made = 0

    def _payload(self, ok_body: dict, what: str) -> dict:
        if self.fixture:
            raw = json.loads(self.fixture.read_text(encoding="utf-8"))
            # 夹具可以是单个响应，也可以是 {"search":..., "info":...}
            if "search" in raw or "info" in raw:
                return raw.get(what, {})
            return raw
        return ok_body

    def search(self, keyword: str):
        if self.fixture:
            data = self._payload({}, "search")
        else:
            self.requests_made += 1
            r = self.session.get(
                SEARCH_URL,
                params={"game": "csgo", "page_num": 1, "page_size": 20, "search": keyword},
                timeout=config.BUFF_TIMEOUT,
            )
            if r.status_code != 200:
                raise RuntimeError(f"搜索 HTTP {r.status_code}")
            data = r.json()

        code = data.get("code")
        if code == "Login Required":
            raise PermissionError("Login Required：Cookie 未配置或已失效")
        if code != "OK":
            raise RuntimeError(f"搜索返回 code={code}")
        return ((data.get("data") or {}).get("items") or [])

    def verify(self, gid: str) -> str | None:
        """回查 goods/info，返回该 id 真实的 market_hash_name。"""
        if self.fixture:
            data = self._payload({}, "info")
        else:
            self.requests_made += 1
            r = self.session.get(INFO_URL, params={"game": "csgo", "goods_id": gid},
                                 timeout=config.BUFF_TIMEOUT)
            if r.status_code != 200:
                return None
            data = r.json()
        if data.get("code") != "OK":
            return None
        info = (data.get("data") or {}).get("goods_infos") or {}
        if isinstance(info, dict) and gid in info:
            info = info[gid]
        elif isinstance(info, dict):
            info = next(iter(info.values()), {})
        return (info or {}).get("market_hash_name")


# ------------------------------------------------------------------ 主流程
def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="回填 BUFF goods_id 到 watchlist.json")
    p.add_argument("--watchlist", default=str(ROOT / "watchlist.json"))
    p.add_argument("--force", action="store_true", help="已填过的也重新解析")
    p.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    p.add_argument("--verify", action="store_true", help="回查 goods/info 二次确认")
    p.add_argument("--fixture", default=None, help="离线夹具 JSON，替代真实请求")
    p.add_argument("--interval", type=float, default=config.BUFF_INTERVAL)
    args = p.parse_args(argv)

    path = Path(args.watchlist)
    if not path.exists():
        print(f"✗ 找不到标的池文件: {path}")
        return 2
    if args.fixture and not Path(args.fixture).exists():
        print(f"✗ 找不到夹具文件: {args.fixture}")
        return 2

    try:
        data = load_watchlist(path)
    except json.JSONDecodeError as e:
        print(f"✗ {path} 不是合法 JSON（第 {e.lineno} 行第 {e.colno} 列）")
        return 2

    api = Api(config.BUFF_COOKIE, Path(args.fixture) if args.fixture else None)

    if not args.fixture and not config.BUFF_COOKIE:
        print("✗ 未配置 BUFF_COOKIE。先用 --fixture 离线验证，或设置环境变量后重试：")
        print("  export BUFF_COOKIE='...'   # Windows: set BUFF_COOKIE=...")
        return 2

    filled, ambiguous, missing, kept = [], [], [], 0
    # 分节注释行（只有 _comment、没有 market_hash_name）要跳过，
    # 否则 item["market_hash_name"] 直接抛 KeyError，整批处理中断。
    # 它们在写回时原样保留——那是文件里的结构，不是待解析的标的。
    real = [it for it in data["items"] if (it.get("market_hash_name") or "").strip()]
    targets = [it for it in real if args.force or not it.get("buff_goods_id")]

    print(f"[resolve] 待处理 {len(targets)} 个 / 共 {len(real)} 个"
          f"（另有 {len(data['items']) - len(real)} 行注释跳过）\n")

    for idx, item in enumerate(targets):
        label = item.get("cn_name") or item["market_hash_name"]
        keyword = item.get("cn_name") or item["market_hash_name"]
        try:
            cands = api.search(keyword)
            if not cands:
                # 中文名没搜到，退回英文标准名再试一次
                cands = api.search(item["market_hash_name"])
        except PermissionError as e:
            print(f"\n✗ {e}\n  已处理 {idx} 个，剩余请更新 Cookie 后重跑（脚本可重复执行）")
            return 3
        except RuntimeError as e:
            print(f"  ! {label}: 搜索失败 {e}")
            missing.append((label, "请求失败"))
            continue

        scored = [(score(item, c), c) for c in cands]
        scored = [(s, c) for s, c in scored if s > 0]
        scored.sort(key=lambda x: -x[0])

        if not scored:
            print(f"  ✗ {label}: 未找到匹配")
            missing.append((label, "无匹配"))
        else:
            best = scored[0][0]
            top = [c for s, c in scored if s == best]
            if len(top) > 1:
                ids = ", ".join(gid_of(c) or "?" for c in top)
                print(f"  ? {label}: 命中 {len(top)} 个同标准名商品（{ids}），需人工指定")
                ambiguous.append((label, ids))
            else:
                gid = gid_of(top[0])
                if not gid:
                    print(f"  ✗ {label}: 候选缺少 id 字段")
                    missing.append((label, "缺 id"))
                else:
                    if args.verify:
                        real = api.verify(gid)
                        if real and norm(real) != norm(item["market_hash_name"]):
                            print(f"  ✗ {label}: 二次确认不符（实际 {real}）")
                            missing.append((label, "确认失败"))
                            continue
                    item["buff_goods_id"] = gid
                    filled.append((label, gid))
                    print(f"  ✓ {label} → {gid}")

        if idx < len(targets) - 1 and not args.fixture:
            time.sleep(args.interval)

    print("\n" + "=" * 62)
    print(f"填入 {len(filled)} | 歧义 {len(ambiguous)} | 未找到 {len(missing)}"
          f" | 跳过(已有) {kept} | 请求 {api.requests_made} 次")

    if ambiguous:
        print("\n需人工指定（去商品页复制 URL 里的数字）：")
        for label, ids in ambiguous:
            print(f"  · {label}  候选: {ids}")
    if missing:
        print("\n未解析：")
        for label, why in missing:
            print(f"  · {label}  ({why})")

    if args.dry_run:
        print("\n[dry-run] 未写入文件")
    elif filled:
        dump_watchlist(data, path)
        print(f"\n已写入 {path}")
    else:
        print("\n无变更，未写入")

    # 有歧义/未找到时返回非 0，方便在 CI 或手动流程里当"未完成"信号
    return 0 if not (ambiguous or missing) else 1


if __name__ == "__main__":
    sys.exit(main())
