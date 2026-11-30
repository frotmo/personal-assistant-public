"""邮件摘要：新邮件通知附 LLM 一句话摘要。尽力而为——LLM 失败时退回纯标题，绝不阻塞归档通知。"""

import logging

from llm import client

log = logging.getLogger("flows.mail_summary")

PROMPT = "用一句不超过60字的中文概括这封邮件的核心内容与需要收件人做的事（如无则只概括内容）。只输出这句话。"


def summarize(cfg: dict, subject: str, body: str) -> str:
    try:
        # deepseek-flash 是推理模型，reasoning 也计入 max_tokens，预算须留足
        out = client.chat(
            cfg["llm"],
            [{"role": "user", "content": f"{PROMPT}\n\n主题：{subject}\n\n正文（节选）：{body[:3000]}"}],
            max_tokens=1500,
        )
        lines = out.strip().splitlines()
        return lines[0][:120] if lines else ""
    except Exception as e:
        log.warning("邮件摘要生成失败，退回标题通知：%s", e)
        return ""