#!/usr/bin/env python
"""一条命令配好 BUFF Cookie：校验 → 写 .env → 回填 goods_id → 给 Secret 命令。

**Cookie 到底在哪儿需要**（2026-11 实测）：
- 搜索接口 `/api/market/goods` 需要 Cookie → 解析 goods_id 时必需
- 详情接口 `/api/market/goods/info` 游客可读 → **日常采集不需要 Cookie**
所以它是一次性凭据：解析完 40 个 ID 就能扔，过期不会让报价断供。
只有「以后新增标的要重新解析」时才需要再来一次。

为什么还需要这个脚本：Cookie 从浏览器到生效，中间有四道会静默失败的手工步骤。

1. 复制时带上了 `Cookie:` 前缀、换行、或者只复制了一半（最常见）
2. 粘贴进 `set BUFF_COOKIE=...`，Windows 下引号会被算进值里
3. 忘了 .env 只是给人看的（老版本代码根本不读它）
4. 填完 watchlist 忘了把 Cookie 加进 GitHub Secrets，
   于是换电脑/换环境后无法再解析新标的

用法：
    python scripts/setup_buff.py                     # 交互粘贴，全流程
    python scripts/setup_buff.py --check-only        # 只校验，不联网不改文件
    python scripts/setup_buff.py --cookie-file c.txt --write-env
    python scripts/setup_buff.py --stdin --no-resolve   # 只配 Secret，不解析 ID

Cookie 不落任何仓库跟踪的文件：只写进 .env（已在 .gitignore），
打印时只说字段数不露值，不进 shell history 也不进命令行参数。
"""
import argparse
import getpass
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from collector import config  # noqa: E402

# BUFF 登录态必需的两个字段。session 决定「是不是登录了」，
# csrf 用于写操作——只读接口不带也能跑，但带上说明复制得更完整。
REQUIRED_FIELDS = ["session"]
RECOMMENDED_FIELDS = ["csrf"]

HINT = """\
怎么拿到 Cookie（约 30 秒）：
  1. 浏览器登录 https://buff.163.com
  2. 按 F12 → Network（网络）标签
  3. 页面里点任意饰品进入详情页，列表里会出现 goods/info 之类的请求
  4. 点开任一 buff.163.com 的请求 → Request Headers → 找到 `Cookie:`
  5. 右键该请求 → Copy → Copy as cURL，或直接双击 Cookie 值全选复制
     （复制整行 "Cookie: xxx" 也行，本脚本会自动剥掉前缀）
"""


# ------------------------------------------------------------------ 纯函数
def normalize_cookie(raw: str) -> str:
    """把各种粘贴形态收敛成可直接放进请求头的 Cookie 串。

    处理：Cookie: 前缀、换行/制表符（多行复制）、首尾空白、
    分号后多余空格、末尾分号、被 shell 引号包住的值。
    """
    s = (raw or "").strip()
    if not s:
        return ""
    # 从浏览器 Copy as cURL 会带一整行，甚至有换行
    s = s.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    low = s.lower()
    if low.startswith("cookie:"):
        s = s[len("cookie:"):].strip()
    # 被引号包住的（set BUFF_COOKIE="..." 时引号会进值里）
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    parts = []
    for seg in s.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        # "a=1" 之外还有 "a = 1" 这种带空格的写法
        if "=" in seg:
            k, v = seg.split("=", 1)
            seg = f"{k.strip()}={v.strip()}"
        parts.append(seg)
    return "; ".join(parts)


def inspect_cookie(cookie: str) -> dict:
    """本地结构校验。不联网，但能挡住绝大多数「复制错了」。"""
    res = {"ok": False, "fields": [], "problems": [], "warnings": []}
    c = normalize_cookie(cookie)
    if not c:
        res["problems"].append("Cookie 是空的")
        return res

    names = []
    for seg in c.split(";"):
        if "=" in seg:
            names.append(seg.split("=", 1)[0].strip())
    res["fields"] = names

    # 粘成 URL 或整段请求头的人不少，先拦掉这两种
    if c.lower().startswith("http") or "buff.163.com" in c.lower():
        res["problems"].append("这看起来是网址，不是 Cookie —— 需要的是 Cookie: 后面那一串")
        return res
    if "user-agent" in c.lower() or "referer" in c.lower():
        res["problems"].append("粘贴里混进了其它请求头，只保留 Cookie 那一行")
        return res
    if not names:
        res["problems"].append("没有任何 key=value 结构，不像 Cookie")
        return res

    for f in REQUIRED_FIELDS:
        if f not in names:
            res["problems"].append(
                f"缺少 `{f}` 字段 —— 多半是没登录就复制，或只复制了一部分")
    for f in RECOMMENDED_FIELDS:
        if f not in names:
            res["warnings"].append(f"没有 `{f}` 字段（只读采集不需要，但通常说明复制不完整）")

    # session 值太短基本是截断
    for seg in c.split(";"):
        if seg.startswith("session="):
            v = seg.split("=", 1)[1].strip()
            if len(v) < 16:
                res["problems"].append(f"session 值只有 {len(v)} 个字符，像是复制被截断了")

    res["ok"] = not res["problems"]
    return res


def describe(cookie: str) -> str:
    """整串 Cookie 的对外描述：只说有几个字段、多长，不露任何值。

    早先版本显示前 6 后 4，结果 `session=AbCdEf…wxyz` 会被人读成
    「字段名被截断了」——既没给出有用信息，又把凭据露了一截。
    """
    c = normalize_cookie(cookie)
    if not c:
        return "空"
    n = len([s for s in c.split(";") if "=" in s])
    return f"{n} 个字段 / {len(c)} 字符"


def mask(value: str, head: int = 4, tail: int = 4) -> str:
    """单个字段值打码，用于日志里指认「是不是同一个」。"""
    s = value or ""
    if len(s) <= head + tail + 3:
        return "*" * len(s)
    return f"{s[:head]}…{s[-tail:]}"


def upsert_env(text: str, key: str, value: str) -> str:
    """在 .env 文本里替换或追加一行，保留注释与其它键的顺序。"""
    lines = text.splitlines()
    out, done = [], False
    for line in lines:
        stripped = line.strip()
        head = stripped[7:].strip() if stripped.startswith("export ") else stripped
        name = head.split("=", 1)[0].strip() if "=" in head else ""
        if name == key:
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{key}={value}")
    return "\n".join(out) + "\n"


def classify_probe(status_code: int, body: dict) -> str:
    """把一次探测请求判成 ok / login_required / unknown。

    只把明确的 Login Required 判成失效。其它错误（下架、风控页、5xx）
    判 unknown —— 拿「不知道」冒充「Cookie 坏了」会让人白白重取一次。
    """
    if status_code != 200:
        return "unknown"
    code = (body or {}).get("code")
    if code == "Login Required":
        return "login_required"
    if code == "OK":
        return "ok"
    return "unknown"


# ------------------------------------------------------------------ 主流程
def read_cookie(args) -> str:
    if args.cookie:
        return args.cookie
    if args.cookie_file:
        return Path(args.cookie_file).read_text(encoding="utf-8")
    if args.stdin:
        return sys.stdin.read()
    if config.BUFF_COOKIE and not args.ask:
        print(f"[setup] 复用已有的 BUFF_COOKIE（{describe(config.BUFF_COOKIE)}）；"
              f"要换一份加 --ask")
        return config.BUFF_COOKIE
    if not sys.stdin.isatty():
        return ""
    print(HINT)
    # 用 getpass 会让粘贴不回显，反而看不出有没有粘上；这里明示不回显风险
    return input("把 Cookie 粘到这里后回车（不会写进 shell history）：").strip()


def probe(cookie: str, gid: str):
    """用已填好的 goods_id 试一次真实请求。失败不抛，交给调用方判。"""
    try:
        import requests
    except ImportError:                                  # pragma: no cover
        return "unknown", "未安装 requests"
    try:
        r = requests.get(
            "https://buff.163.com/api/market/goods/info",
            params={"game": "csgo", "goods_id": gid},
            headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/124.0 Safari/537.36"),
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://buff.163.com/market/csgo",
                "Cookie": cookie,
            },
            timeout=config.BUFF_TIMEOUT,
        )
    except Exception as e:                               # noqa: BLE001
        return "unknown", f"网络不可达（{type(e).__name__}）—— 不影响 Cookie 本身"
    try:
        body = r.json()
    except ValueError:
        return "unknown", "返回非 JSON（可能被风控拦）"
    return classify_probe(r.status_code, body), f"HTTP {r.status_code} code={body.get('code')}"


def first_filled_gid(watchlist: Path):
    import json
    try:
        data = json.loads(watchlist.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    items = data if isinstance(data, list) else data.get("items") or []
    for it in items:
        if (it.get("buff_goods_id") or "").strip():
            return str(it["buff_goods_id"]).strip()
    return None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="配好 BUFF Cookie 并回填 goods_id")
    p.add_argument("--cookie", default=None, help="直接给 Cookie 串（会留在 shell history，慎用）")
    p.add_argument("--cookie-file", default=None, help="从文件读（推荐，文件可删）")
    p.add_argument("--stdin", action="store_true", help="从标准输入读")
    p.add_argument("--ask", action="store_true", help="忽略已有的环境变量，强制重新输入")
    p.add_argument("--check-only", action="store_true", help="只做本地校验，不联网、不写文件")
    p.add_argument("--write-env", action="store_true", help="写入仓库根目录的 .env（已 gitignore）")
    p.add_argument("--env-path", default=str(ROOT / ".env"))
    p.add_argument("--no-resolve", action="store_true", help="不回填 goods_id")
    p.add_argument("--force", action="store_true", help="已填过的 goods_id 也重新解析")
    p.add_argument("--verify", action="store_true", help="回查 goods/info 二次确认名称")
    p.add_argument("--dry-run", action="store_true", help="解析但不写入 watchlist.json")
    p.add_argument("--watchlist", default=str(ROOT / "watchlist.json"))
    args = p.parse_args(argv)

    raw = read_cookie(args)
    cookie = normalize_cookie(raw)
    if not cookie:
        print("✗ 没拿到 Cookie。")
        print(HINT)
        return 2

    chk = inspect_cookie(cookie)
    print(f"[setup] 收到 Cookie：{describe(cookie)}（值不显示）")
    print(f"[setup] 字段：{', '.join(chk['fields'][:8])}"
          + (" …" if len(chk["fields"]) > 8 else ""))
    for w in chk["warnings"]:
        print(f"  ! {w}")
    if not chk["ok"]:
        for prob in chk["problems"]:
            print(f"✗ {prob}")
        print("\nCookie 结构不对，先修好再往下走：")
        print(HINT)
        return 2
    print("✓ 结构校验通过（含 session）")

    if args.check_only:
        print("\n[check-only] 未联网、未写任何文件。")
        print("真正确认能否取到数据，跑一次： python -m collector.run --fetch --sources buff --limit 1")
        return 0

    env_path = Path(args.env_path)
    if args.write_env:
        old = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        new = upsert_env(old, "BUFF_COOKIE", cookie)
        if new != old:
            env_path.write_text(new, encoding="utf-8")
            print(f"✓ 已写入 {env_path}（在 .gitignore 里，不会进仓库）")
        else:
            print(f"✓ {env_path} 里的 BUFF_COOKIE 已是这个值")
    else:
        print("· 未写 .env（要写加 --write-env）")

    # 让后续流程（resolve / run）在同一次进程里就能用上
    os.environ["BUFF_COOKIE"] = cookie
    config.BUFF_COOKIE = cookie

    # 已填过的 id 可以当探针：一条请求就能确认「结构对且真的能取到数」
    gid = first_filled_gid(Path(args.watchlist))
    probe_state = "skipped"
    if gid:
        probe_state, detail = probe(cookie, gid)
        if probe_state == "ok":
            print(f"✓ 真实请求通过（goods_id={gid}，{detail}）")
        elif probe_state == "login_required":
            print(f"✗ 结构像 Cookie，但服务端仍要求登录（{detail}）")
            print("  多半是这份登录态已过期 —— 重新登录再取一次。")
            return 3
        else:
            print(f"· 探测没拿到结论（{detail}）。不拦你，继续回填。")
    else:
        print("· 池子里还没有 goods_id，跳过探测（回填过程本身就是探针）")

    rc = 0
    if args.no_resolve:
        print("· 跳过 goods_id 回填（--no-resolve）")
    else:
        import resolve_buff_ids
        argv2 = ["--watchlist", args.watchlist]
        if args.force:
            argv2.append("--force")
        if args.verify:
            argv2.append("--verify")
        if args.dry_run:
            argv2.append("--dry-run")
        print("\n" + "-" * 62)
        rc = resolve_buff_ids.main(argv2)
        print("-" * 62)

    print("\n可选的最后一步：把 Cookie 加进 GitHub Secrets")
    print("  采集不需要它（详情接口游客可读），加它是为了以后在线上新增标的时")
    print("  还能重新解析 goods_id，不用回来翻这份 .env。")
    print("    gh secret set BUFF_COOKIE")
    print("  回车后 gh 会提示粘贴并隐藏输入 —— 不进 shell history，也不进进程列表。")
    print("  别用 --body 或 --env-file：前者会把 Cookie 写进 history，")
    print("  后者会把 .env 里所有变量一起设成 secret。")
    print("  配完验一次采集链：Actions → buff-check → Run workflow")
    if rc != 0:
        print(f"\n[注意] 回填返回 {rc}：有标的歧义或未找到，见上面的清单。")
    return rc


if __name__ == "__main__":
    sys.exit(main())
