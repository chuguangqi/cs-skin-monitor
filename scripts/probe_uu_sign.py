"""探测悠悠开放平台的签名算法。

为什么要单独写这个脚本：官方文档写了「appKey + timestamp + sign」，
但没写清 sign 是对什么串、用什么算法算的。而签名错了所有请求都失败，
报错又只有一句笼统的「签名错误」，分不清是算法错、时间戳错、还是路径错。

**探测策略：不猜接口路径。**
用一个刻意不存在的路径打请求，靠响应消息区分三件事：
  - 消息提到签名 / sign      → 签名算法不对
  - 消息提到接口 / 不存在 / 路径 → 签名过了，只是路径不对
  - code == 0                → 完全打通
这样在完全不知道真实接口路径的情况下，也能确定签名算法对不对。

**这个策略已经过实测验证**（2026-11-30）：用假 appKey 打
`/open/v1/api/__sign_probe__`，服务端返回 `{'code': 4001, 'msg': '验签失败'}`，
而不是 404 —— 说明它先校验签名、后解析路径。因此「路径不存在」这个结果
本身就等价于「签名通过」。

用法：
    export UU_APP_KEY=xxx
    export UU_APP_SECRET=xxx          # md5 方案需要
    export UU_PRIVATE_KEY="$(cat key.pem)"   # rsa 方案需要
    python scripts/probe_uu_sign.py

    # 若已知真实接口路径，可直接验证
    python scripts/probe_uu_sign.py --path /open/v1/api/xxx

退出码：0 找到可用方案 / 2 缺凭据 / 3 所有可用方案都不通 / 4 网络问题
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collector import config                       # noqa: E402
from collector.sources import uu                   # noqa: E402

# 刻意不存在的路径：只用来触发服务端的签名校验，不当作真实配置
PROBE_PATH = "/open/v1/api/__sign_probe__"

# 判定逻辑放在 uu 模块里，与采集器共用同一份实现
from collector.sources.uu import classify          # noqa: E402


def main(argv=None):
    p = argparse.ArgumentParser(description="探测悠悠开放平台签名算法")
    p.add_argument("--path", default="", help="已知的真实接口路径（可选）")
    p.add_argument("--scheme", default="", help="只测指定方案：md5 或 rsa")
    args = p.parse_args(argv)

    if not config.UU_APP_KEY:
        print("✗ 未配置 UU_APP_KEY")
        print("  export UU_APP_KEY=<控制台里的 AppKey>")
        return 2

    schemes = [args.scheme] if args.scheme else ["md5", "rsa"]
    if "md5" in schemes and not config.UU_APP_SECRET:
        print("· 跳过 md5：未配置 UU_APP_SECRET")
        schemes.remove("md5")
    if "rsa" in schemes and not config.UU_PRIVATE_KEY:
        print("· 跳过 rsa：未配置 UU_PRIVATE_KEY")
        schemes.remove("rsa")

    if not schemes:
        print("✗ 没有任何可用的凭据（UU_APP_SECRET 或 UU_PRIVATE_KEY 至少要有一个）")
        return 2

    path = args.path or PROBE_PATH
    print(f"探测路径: {path}" + ("（刻意不存在，仅用于触发签名校验）" if not args.path else ""))
    print(f"时间戳  : {uu.uu_timestamp()}  (GMT+8)")
    print()

    results = {}
    for scheme in schemes:
        label = "MD5(secret+排序串+secret)" if scheme == "md5" else "SHA256withRSA+Base64"
        try:
            resp = uu.call(path, {"probe": "1"}, scheme=scheme)
            verdict = classify(resp, None)
            print(f"[{scheme}] {label}")
            print(f"    响应: {str(resp)[:220]}")
        except uu.UUError as e:
            resp, err = None, str(e)
            verdict = classify(None, err)
            print(f"[{scheme}] {label}")
            print(f"    异常: {err[:220]}")
        except Exception as e:                      # noqa: BLE001
            verdict = "error"
            print(f"[{scheme}] {label}")
            print(f"    网络: {type(e).__name__}: {e}")

        results[scheme] = verdict
        mark = {"sign_ok": "✓ 签名通过", "sign_bad": "✗ 签名被拒",
                "unknown": "? 无法判定", "error": "✗ 请求失败"}[verdict]
        print(f"    判定: {mark}\n")

    good = [s for s, v in results.items() if v == "sign_ok"]
    if good:
        scheme = good[0]
        print(f"结论：签名算法是 `{scheme}`")
        print(f"  请设置  UU_SIGN_SCHEME={scheme}")
        if not args.path:
            print("  下一步：从语雀文档复制一个只读的市场接口路径，然后")
            print("         python scripts/probe_uu_sign.py --path <该路径>")
            print("         拿到 code=0 再把该路径填进 UU_MARKET_PATH。")
        else:
            print(f"  并设置  UU_MARKET_PATH={args.path}")
        return 0

    if all(v == "unknown" for v in results.values()):
        print("结论：无法判定。服务端在签名校验之前就返回了 404，说明需要一个真实路径。")
        print("  请从文档取一个只读接口，用 --path 重试。")
        return 3

    tried = "/".join(schemes)
    print(f"结论：试过的方案（{tried}）都被拒。请核对：")
    print("  1) AppKey / Secret 是否与控制台一致（注意首尾空格）")
    print("  2) 本机时间是否准确（服务端容忍 10 分钟）")
    print("  3) 文档是否要求签名字段名用 app_key 而不是 appKey")
    return 3


if __name__ == "__main__":
    sys.exit(main())
