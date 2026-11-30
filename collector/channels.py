"""推送渠道：把「标题 + 正文」变成一次具体请求。

这一层只做传输，不做决策（发不发、发几条在 notify.py）。拆开的理由：
请求体可以纯函数构造并断言，不需要联网也能测出「URL 拼错」「字段名写错」
「消息体传成 GET」这类问题——这些错误在真实推送里表现为「没收到」，
而「没收到」和「没有信号」在手机上长得一模一样，事后极难区分。

六条渠道都留了，但不需要全配。国内手机最省事的是 Server酱 / PushPlus
（微信直达），邮件是通用兜底：不依赖任何第三方 key，只要一个能发信的邮箱。
"""
from __future__ import annotations

import json
import smtplib
import ssl
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import requests

from . import config

UA = "cs-skin-monitor/1.0 (+personal use)"

# 各渠道单条消息的字数上限。数值偏保守：手机上一条通知的摘要只显示前两行，
# 正文再长也没人展开看，超长时宁可在末尾写「还有 N 条」。
MAX_CHARS = {
    "bark": 1200,
    "feishu": 4000,
    "tg": 3500,
    "serverchan": 3000,
    "pushplus": 3000,
    "smtp": 20000,
}


def configured() -> list[dict]:
    """当前环境配了哪些渠道。空列表 = 没配任何渠道，只能 dry-run。"""
    out = []
    if config.BARK_URL:
        out.append({"key": "bark", "label": "Bark", "kind": "http",
                    "target": config.BARK_URL})
    if config.SERVERCHAN_KEY:
        out.append({"key": "serverchan", "label": "Server酱", "kind": "http",
                    "target": config.SERVERCHAN_KEY})
    if config.PUSHPLUS_TOKEN:
        out.append({"key": "pushplus", "label": "PushPlus", "kind": "http",
                    "target": config.PUSHPLUS_TOKEN})
    if config.FEISHU_WEBHOOK:
        out.append({"key": "feishu", "label": "飞书", "kind": "http",
                    "target": config.FEISHU_WEBHOOK})
    if config.TG_BOT_TOKEN and config.TG_CHAT_ID:
        out.append({"key": "tg", "label": "Telegram", "kind": "http",
                    "target": f"{config.TG_BOT_TOKEN}|{config.TG_CHAT_ID}"})
    if config.SMTP_HOST and config.SMTP_USER and config.SMTP_PASS:
        out.append({"key": "smtp", "label": "邮件", "kind": "smtp",
                    "target": config.SMTP_TO})
    return out


def max_chars(key: str) -> int:
    return MAX_CHARS.get(key, 1500)


# ---------------------------------------------------------------- 请求构造
def request_for(chan: dict, title: str, body: str) -> dict:
    """把渠道 + 文本变成一个 requests 调用描述。纯函数，可断言。"""
    key, target = chan["key"], chan["target"]

    if key == "bark":
        # 走 POST /push 而不是拼 GET 路径：正文里的 / % ? 会破坏 URL 结构，
        # 之前那版把整段文本塞进路径，一条含「¥1,014.50」的消息就会 404。
        return {"method": "POST", "url": f"{target.rstrip('/')}/push",
                "json": {"title": title, "body": body, "group": "CS饰品",
                         "level": "timeSensitive", "icon": ""},
                "headers": {"User-Agent": UA}, "timeout": 10}

    if key == "serverchan":
        return {"method": "POST", "url": f"https://sctapi.ftqq.com/{target}.send",
                "data": {"title": title[:100], "desp": body},
                "headers": {"User-Agent": UA}, "timeout": 10}

    if key == "pushplus":
        return {"method": "POST", "url": "https://www.pushplus.plus/send",
                "json": {"token": target, "title": title[:100],
                         "content": body, "template": "markdown"},
                "headers": {"User-Agent": UA}, "timeout": 10}

    if key == "feishu":
        return {"method": "POST", "url": target,
                "json": {"msg_type": "text",
                         "content": {"text": f"{title}\n{body}"}},
                "headers": {"User-Agent": UA}, "timeout": 10}

    if key == "tg":
        token, chat = target.split("|", 1)
        return {"method": "POST",
                "url": f"https://api.telegram.org/bot{token}/sendMessage",
                "json": {"chat_id": chat, "text": f"{title}\n{body}",
                         "disable_web_page_preview": True},
                "headers": {"User-Agent": UA}, "timeout": 10}

    raise ValueError(f"未知渠道: {key}")


def _judge(key: str, status: int, text: str) -> tuple[bool, str]:
    """HTTP 200 不等于送达。Server酱/PushPlus/Bark 都会用 200 包一个失败码。

    只看状态码会把「token 过期」当成「发送成功」，然后你就永远等不到消息，
    还以为是没有信号。所以每家都要读自己的 code 字段。
    """
    body = (text or "").strip()[:300]
    if status >= 400:
        return False, f"HTTP {status} {body}"

    try:
        data = json.loads(body) if body.startswith(("{", "[")) else {}
    except ValueError:
        data = {}

    if key == "serverchan":
        code = data.get("code")
        if code not in (0, "0", None):
            return False, f"code={code} {data.get('message') or body}"
    elif key == "pushplus":
        code = data.get("code")
        if code not in (200, "200", None):
            return False, f"code={code} {data.get('msg') or body}"
    elif key == "bark":
        code = data.get("code")
        if code not in (200, "200", None):
            return False, f"code={code} {data.get('message') or body}"
    elif key == "tg":
        if data.get("ok") is False:
            return False, f"{data.get('description') or body}"
    elif key == "feishu":
        code = data.get("code") or data.get("StatusCode")
        if code not in (0, "0", None):
            return False, f"code={code} {data.get('msg') or body}"

    return True, f"HTTP {status}"


def deliver(chan: dict, title: str, body: str, *,
            post=None, mail=None) -> tuple[bool, str]:
    """真正发送。post / mail 可注入，测试时不联网。"""
    if chan["kind"] == "smtp":
        return (mail or send_mail)(title, body)

    req = request_for(chan, title, body)
    fn = post or (lambda r: requests.request(**r))
    try:
        resp = fn(req)
    except Exception as exc:                             # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return _judge(chan["key"], getattr(resp, "status_code", 0),
                  getattr(resp, "text", ""))


def send_mail(title: str, body: str) -> tuple[bool, str]:
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = formataddr(("CS 饰品监控", config.SMTP_USER))
    msg["To"] = config.SMTP_TO
    try:
        if config.SMTP_SSL:
            srv = smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT,
                                   timeout=20, context=ssl.create_default_context())
        else:
            srv = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20)
            srv.starttls(context=ssl.create_default_context())
        with srv:
            srv.login(config.SMTP_USER, config.SMTP_PASS)
            srv.sendmail(config.SMTP_USER, [x.strip() for x in config.SMTP_TO.split(",")],
                         msg.as_string())
    except Exception as exc:                             # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return True, f"已投递 {config.SMTP_TO}"
