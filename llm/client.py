"""LLM 客户端：OpenAI 兼容 chat 接口，标准库实现，模型经 config 切换。"""

import json
import os
import urllib.error
import urllib.request


def chat(llm_cfg: dict, messages: list[dict], max_tokens: int = 4000) -> str:
    # 推理模型（如 deepseek-flash）的 reasoning 也计入 max_tokens，预算须留足
    api_key = os.environ.get(llm_cfg["api_key_env"], "")
    if not api_key:
        raise RuntimeError(f"环境变量 {llm_cfg['api_key_env']} 未设置")
    payload = {
        "model": llm_cfg["model"],
        "messages": messages,
        "max_tokens": max_tokens,
    }
    req = urllib.request.Request(
        llm_cfg["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"LLM 请求失败 HTTP {e.code}: {e.read()[:200].decode(errors='replace')}") from e
    return data["choices"][0]["message"]["content"]