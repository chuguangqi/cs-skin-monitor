"""AI 调用总闸：缓存、日预算、JSON 提取、事实校验。

三级链路（自动判定，不手填）：
1. custom：AI_API_KEY + AI_BASE_URL（自填 OpenAI 兼容端点）
2. github：GITHUB_TOKEN 走 GitHub Models
3. none：无 key → _fallback() 规则文案，页面标 source: "rule"（设计，不是故障）

两条硬规矩：
- **日预算**：AI_DAILY_MAX(8) 次/天，超了直接降级规则文案——AI 是锦上添花，
  不能让它把 Actions 额度刷爆。
- **事实校验**（_verify）：AI 说的标的必须在名单里、说的百分比必须在合理带内。
  AI 会编数字（幻觉），编造的标的与百分比一律拦下、回退规则文案。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import config

CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "ai_cache"
_DAILY_COUNT: dict[str, int] = {}
_FACT_CACHE: dict[str, dict] = {}


# ---------------------------------------------------------------- 链路判定
def provider() -> dict:
    """当前 AI 链路。返回 {provider, model, base_url, ok}。"""
    if config.AI_PROVIDER == "custom" and config.AI_API_KEY:
        return {"provider": "custom", "model": config.AI_MODEL or "gpt-4o-mini",
                "base_url": config.AI_BASE_URL or "",
                "ok": True}
    if config.AI_PROVIDER in ("github", "") and os.getenv("GITHUB_TOKEN"):
        return {"provider": "github",
                "model": config.AI_MODEL or "openai/gpt-4o-mini",
                "base_url": "https://models.inference.ai.azure.com",
                "ok": True}
    return {"provider": "none", "model": None, "base_url": None, "ok": False}


# ---------------------------------------------------------------- 缓存与预算
def _cache_key(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _cache_read(key: str) -> str | None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    p = CACHE_DIR / f"{key}.json"
    if not p.exists():
        return None
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
        if time.time() - meta.get("ts", 0) > config.AI_REFRESH_H * 3600:
            return None
        return meta.get("text")
    except Exception:
        return None


def _cache_write(key: str, text: str) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / f"{key}.json").write_text(
        json.dumps({"ts": time.time(), "text": text}, ensure_ascii=False),
        encoding="utf-8")


def _daily_left() -> int:
    """今日剩余调用次数。跨天重置。"""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _DAILY_COUNT.get("day") != today:
        _DAILY_COUNT.clear()
        _DAILY_COUNT["day"] = today
        _DAILY_COUNT["n"] = 0
    return max(0, config.AI_DAILY_MAX - _DAILY_COUNT.get("n", 0))


def _spend_one() -> bool:
    if _daily_left() <= 0:
        return False
    _DAILY_COUNT["n"] = _DAILY_COUNT.get("n", 0) + 1
    return True


# ---------------------------------------------------------------- HTTP
def _post_json(url: str, payload: dict, headers: dict) -> tuple[int, str]:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST")
    with urllib.request.urlopen(req, timeout=config.AI_TIMEOUT) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def _extract_json(text: str) -> dict | None:
    """从模型输出里抠 JSON。容忍 markdown 代码块与前后废话。"""
    if not text:
        return None
    t = text.strip()
    if t.startswith("```"):
        t = t.split("```")[1]
        if t.startswith("json"):
            t = t[4:]
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for start, end in (("{", "}"), ("[", "]")):
        i = t.find(start)
        if i < 0:
            continue
        depth = 0
        for j in range(i, len(t)):
            if t[j] == start:
                depth += 1
            elif t[j] == end:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(t[i:j + 1])
                    except json.JSONDecodeError:
                        break
    return None


def _verify(items: list[dict], got: dict) -> tuple[bool, str]:
    """事实校验：标的必须在名单里、百分比必须在合理带内。编造一律拦下。"""
    names = {r["name"] for r in items}
    for it in got.get("items") or []:
        if it.get("name") not in names:
            return False, f"编造标的：{it.get('name')}"
        for k in ("up5", "drop5", "med_net"):
            v = it.get(k)
            if v is not None and not (-1.0 <= float(v) <= 1.5):
                return False, f"{it.get('name')} 的 {k} 越界：{v}"
    return True, ""


# ---------------------------------------------------------------- 入口
def ask_json(prompt: str, *, facts: dict | None = None,
             extract: type | None = None) -> dict | None:
    """问 AI 要 JSON。失败/超预算/编造 → None，由调用方走规则降级。"""
    prov = provider()
    if not prov["ok"] or not _spend_one():
        return None
    key = _cache_key(prompt)
    cached = _cache_read(key)
    if cached is not None:
        try:
            return _extract_json(cached)
        except Exception:
            pass
    try:
        if prov["provider"] == "custom":
            url = (prov["base_url"] or "https://api.openai.com/v1/chat/completions")
            status, body = _post_json(
                url,
                {"model": prov["model"], "messages": [
                    {"role": "user", "content": prompt}],
                 "max_tokens": config.AI_MAX_TOKENS},
                {"Authorization": f"Bearer {config.AI_API_KEY}"})
        else:  # github models
            status, body = _post_json(
                "https://models.inference.ai.azure.com/chat/completions",
                {"model": prov["model"], "messages": [
                    {"role": "user", "content": prompt}],
                 "max_tokens": config.AI_MAX_TOKENS},
                {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"})
        data = json.loads(body)
        text = data["choices"][0]["message"]["content"]
        _cache_write(key, text)
        got = _extract_json(text)
        if got is None:
            return None
        if facts is not None:
            ok, why = _verify(facts.get("items") or [], got)
            if not ok:
                return None
        return got
    except Exception:
        return None


def review_radar(s: dict) -> dict | None:
    """雷达 AI 复核：让模型对名单做风险挑刺（不是让它预测涨跌）。"""
    items = [{"name": r["name"], "p_up5": round(r["p_up5"] * 100, 1),
              "med_net": round(r["med_net"] * 100, 1)} for r in s["rows"]]
    prompt = (
        "你是严谨的风险复核员，任务是**挑刺**不是附和。下面是涨幅雷达名单"
        "（波动描述，方向上已被证伪）：\n"
        + json.dumps(items, ensure_ascii=False) +
        "\n请只输出 JSON：{\"note\": \"一句话风险提示，<=60字\"}。"
        "没有值得提示的风险就写「无额外风险」。不要预测涨跌，不要新增标的。")
    got = ask_json(prompt, facts={"items": s["rows"]})
    if not got or not got.get("note"):
        return None
    return {"note": str(got["note"])[:120], "source": provider()["provider"]}


def _fallback() -> dict:
    """规则文案降级。页面标 source: "rule"，这是设计不是故障。"""
    return {"note": "AI 不可用（未配 key 或超日预算），本条为规则文案。", "source": "rule"}
