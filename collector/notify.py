"""推送：飞书/企微机器人、Bark、Telegram。没配就走 DRY_RUN，只打印不发送。"""
import requests

from . import config

LEVEL_ICON = {"strong": "🔴", "notice": "🟡", "watch": "🔵"}


def _text(signals, breadth=None) -> str:
    lines = []
    if breadth:
        lines.append(f"大盘：涨 {breadth['up']} / 跌 {breadth['down']} / 平 {breadth['flat']}"
                     f"（下跌占比 {breadth['down_ratio']:.0f}%）")
        lines.append("")
    for s in signals[:20]:
        lines.append(f"{LEVEL_ICON.get(s.level, '•')} {s.message}")
    return "\n".join(lines)


def send(signals, breadth=None) -> str:
    """返回发送结果描述。"""
    if not signals:
        return "无新信号，不推送"

    body = _text(signals, breadth)

    if config.DRY_RUN or not any([config.FEISHU_WEBHOOK, config.BARK_URL, config.TG_BOT_TOKEN]):
        print("--- DRY RUN，未配置推送渠道 ---")
        print(body)
        return "dry-run"

    sent = []
    if config.FEISHU_WEBHOOK:
        try:
            r = requests.post(config.FEISHU_WEBHOOK, json={
                "msg_type": "text",
                "content": {"text": f"CS 饰品预警（{len(signals)} 条）\n{body}"},
            }, timeout=10)
            sent.append(f"feishu:{r.status_code}")
        except Exception as e:                          # noqa: BLE001
            sent.append(f"feishu:ERR {e}")

    if config.BARK_URL:
        try:
            base = config.BARK_URL.rstrip("/")
            r = requests.get(f"{base}/CS饰品预警/{requests.utils.quote(body[:500])}",
                             timeout=10)
            sent.append(f"bark:{r.status_code}")
        except Exception as e:                          # noqa: BLE001
            sent.append(f"bark:ERR {e}")

    if config.TG_BOT_TOKEN and config.TG_CHAT_ID:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{config.TG_BOT_TOKEN}/sendMessage",
                json={"chat_id": config.TG_CHAT_ID, "text": body}, timeout=10)
            sent.append(f"tg:{r.status_code}")
        except Exception as e:                          # noqa: BLE001
            sent.append(f"tg:ERR {e}")

    return ", ".join(sent)
