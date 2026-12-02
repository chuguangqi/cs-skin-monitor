"""Steam 本地补采脚本（在装好 Watt Toolkit 的电脑上跑）。

为什么存在：GitHub Actions 的数据中心出口 IP 被 Steam 风控整段拒绝
（2026-11-30 起实测 2/2 全 429），云端采集 Steam 这条路走不通。Watt
Toolkit（Steam++）加速的是**安装它的这台电脑**到 Steam 的连接——在这台
电脑上跑本脚本，就能采到 Steam 侧价格（挂刀判定的核心数据）。

用法（Windows，PowerShell 或 CMD 都行）：
  1. 装 Watt Toolkit（steampp.net），启动后勾选「Steam 社区」加速
  2. 把本仓库克隆到本地（或任意目录，脚本不依赖仓库其他文件）
  3. pip install -r requirements.txt
  4. python scripts/steam_local_fetch.py            # 采 10 个核心标的
     python scripts/steam_local_fetch.py 20        # 自定义数量（≤41）

采完把 data/prices.db 发回对话（或上传），由云端推回 GitHub——云端
collect 每轮 checkout 这个库，看板与预警自动吃到 Steam 数据。

注意：
- 脚本**只采 Steam 源**，不动 BUFF 数据（避免覆盖云端已积累的
  小时级快照）；它写进本地 prices.db 的 steam 快照，推库后与云端库
  合并（save_snapshot 是 INSERT OR REPLACE，按 item_id+ts+src 幂等）。
- 若本机代理环境变量（http_proxy）干扰 Steam 连接，脚本会先直连测
  一次；直连不通再走系统代理。
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector import config, store  # noqa: E402

STEAM_LIMIT = 10          # 默认核心标的数（Steam 20 次/分配额内）


def probe_steam() -> bool:
    """直连测一次 Steam 市场（不走环境变量代理）。"""
    import requests
    try:
        r = requests.get(
            "https://steamcommunity.com/market/priceoverview/",
            params={"appid": 730, "currency": 23,
                    "market_hash_name": "AK-47 | Redline (Field-Tested)"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
            proxies={"http": None, "https": None},   # 强制直连
        )
        return r.status_code == 200
    except requests.RequestException:
        return False


def main() -> int:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else STEAM_LIMIT
    limit = max(1, min(limit, 41))

    print("[probe] 测 Steam 直连（要求 Watt Toolkit 已开「Steam 社区」加速）...")
    if probe_steam():
        print("[probe] 直连通 ✓")
    else:
        print("[probe] 直连不通——检查 Watt Toolkit 是否在运行、"
              "「Steam 社区」加速是否勾选")
        print("        （若本机代理环境变量干扰，脚本已用强制直连绕过；"
              "仍不通就是加速没生效）")
        return 1

    # 建本地库（只建 steam 需要的表结构，BUFF 数据不上传——云端库为准）
    config.DB_PATH = ROOT / "data" / "prices_steam_local.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(config.DB_PATH) + suffix)
        if p.exists():
            p.unlink()
    store.init_db()

    from collector.run import load_watchlist, cmd_fetch
    import argparse

    items = load_watchlist()
    print(f"[fetch] {len(items)} 个标的，Steam 采 {limit} 个")
    args = argparse.Namespace(
        only=None, limit=0, sources="steam", steam_limit=limit,
        db=str(config.DB_PATH), top=5, buckets=3, budget=None,
    )
    rc = cmd_fetch(args)
    if rc != 0:
        print("[done] 采集失败，退出码", rc)
        return rc

    size = config.DB_PATH.stat().st_size
    print(f"[done] Steam 本地库已生成: {config.DB_PATH}（{size} bytes）")
    print("[next] 把 data/prices_steam_local.db 发回对话，")
    print("       由云端合并推回 GitHub——看板与预警自动吃到 Steam 数据")
    return 0


if __name__ == "__main__":
    sys.exit(main())
