"""可选的 AI 自动打标（BYOK）。

配置了 OPENAI_API_KEY 才调用 OpenAI 兼容接口；未配置或调用失败时
静默返回空列表，绝不因无 key 阻断入库。
环境变量：OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL（或 LOOPLOOP_AI_MODEL）。
"""

from __future__ import annotations

import json
import os

from looploop.db import parse_tags


def ai_configured() -> bool:
    return bool(os.environ.get("OPENAI_API_KEY"))


def suggest_tags(title: str, content: str) -> list[str]:
    if not ai_configured():
        return []
    try:
        from openai import OpenAI

        client = OpenAI(
            api_key=os.environ["OPENAI_API_KEY"],
            base_url=os.environ.get("OPENAI_BASE_URL") or None,
            timeout=20.0,
        )
        model = os.environ.get("LOOPLOOP_AI_MODEL") or os.environ.get(
            "OPENAI_MODEL", "gpt-4o-mini"
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "给下面的内容打 2-4 个简短中文标签，只输出 JSON 数组，如 [\"AI\",\"产品\"]。",
                },
                {"role": "user", "content": f"标题：{title}\n\n{content[:2000]}"},
            ],
            temperature=0,
        )
        text = (resp.choices[0].message.content or "").strip()
        start, end = text.find("["), text.rfind("]")
        if start >= 0 and end > start:
            return parse_tags(json.loads(text[start : end + 1]))
        return parse_tags(text)
    except Exception:  # noqa: BLE001 打标失败静默降级
        return []
