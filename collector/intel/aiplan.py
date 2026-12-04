"""AI 在既有动作里选一个，记录 agreed 算一致率。

AI 不做新决策——它只在人类写好的动作集合里挑一个（买 / 等 / 放弃 / 挂单），
这样一致率（agreed）才有意义：AI 与规则的分歧是可审计的信号，不是自由发挥。
字段名用 limit_price 避开 SQL 保留字（坑 #12）。
"""
from __future__ import annotations

from . import brief

ACTIONS = ("buy", "wait", "skip", "limit")
ACTION_CN = {"buy": "买入", "wait": "继续等", "skip": "放弃", "limit": "挂单"}


def plan(conn, item: dict, actions: list[str] | None = None) -> dict:
    """让 AI 在动作集合里挑一个。失败/编造 → 规则默认。"""
    actions = actions or list(ACTIONS)
    prompt = (
        f"你是纪律严明的交易员助手。标的：{item.get('name')}，"
        f"现价 ¥{item.get('ask')}，7 天中位 {item.get('med_net', 0) * 100:+.1f}%，"
        f"区间 [{item.get('band', [0, 0, 0])[0]}, {item.get('band', [0, 0, 0])[2]}]。"
        f"只能从 {actions} 里选一个，输出 JSON {{\"action\": \"...\", \"why\": \"<=40字\"}}。"
        "纪律：方向已被证伪，默认保守。")
    got = brief.ask_json(prompt)
    if not got or got.get("action") not in actions:
        return {"action": "wait", "why": "AI 不可用，规则默认继续等",
                "agreed": None, "source": "rule"}
    return {"action": got["action"],
            "why": str(got.get("why", ""))[:80],
            "agreed": None, "source": brief.provider()["provider"]}
