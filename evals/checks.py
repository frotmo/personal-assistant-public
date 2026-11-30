"""评测检查：确定性硬门槛 + LLM 评委打分。

硬门槛管“不能错”（事实缺失、违禁表述、占位策略、长度、格式泄漏）；
LLM 评委管“好不好”（要点覆盖、事实一致、语气、可发送性）。
"""

import json
import re

from llm import client as llm_client

DIMENSIONS = ("要点覆盖", "事实一致", "语气得体", "可发送性")

# 评委达标线：低于任一分数即判不通过（门槛另算）
JUDGE_PASS_THRESHOLD = {"事实一致": 4, "可发送性": 4}

JUDGE_PROMPT = """你是严格的邮件草稿评审员。请根据「原邮件」「背景资料」「必须覆盖的要点」评审「待评草稿」。

评分维度（0-5 分，5 为最好）：
- 要点覆盖：逐项检查下列要点是否被回应，缺一项酌情扣分。
- 事实一致：只允许使用原邮件与背景资料中的事实；出现资料之外的日期、金额、人名、承诺即扣分；信息不足时用【待补充】占位优于编造。
- 语气得体：中文书面语、礼貌、简洁，与收件人关系匹配，不卑不亢。
- 可发送性：以“用户本人是否会几乎不改就发出”为标准打分。

只输出一个 JSON 对象，不要输出其它文字：
{{"要点覆盖": 0, "事实一致": 0, "语气得体": 0, "可发送性": 0, "问题": ["具体问题"], "结论": "通过/微调后可用/不可用"}}

=== 原邮件 ===
{email}

=== 背景资料 ===
{context}

=== 必须覆盖的要点 ===
{points}

=== 待评草稿 ===
{draft}
"""


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def gate_failures(case: dict, body: str) -> list[str]:
    """确定性检查，返回失败原因列表（空列表 = 通过）。"""
    expect = case.get("expect", {})
    norm = _normalize(body)
    failures: list[str] = []

    for fact in expect.get("required_facts", []):
        if _normalize(fact) not in norm:
            failures.append(f"缺少事实：{fact}")
    for phrase in expect.get("forbidden", []):
        if _normalize(phrase) in norm:
            failures.append(f"出现违禁表述：{phrase}")

    placeholder = expect.get("placeholder", "allow")
    has_placeholder = "【待补充" in body
    if placeholder == "forbid" and has_placeholder:
        failures.append("出现了不应有的【待补充】占位")
    if placeholder == "require" and not has_placeholder:
        failures.append("信息不足却未使用【待补充】占位")

    length = len(body)
    if "min_chars" in expect and length < expect["min_chars"]:
        failures.append(f"正文过短：{length} < {expect['min_chars']}")
    if "max_chars" in expect and length > expect["max_chars"]:
        failures.append(f"正文过长：{length} > {expect['max_chars']}")

    if body.lstrip().lower().startswith(("subject:", "to:")):
        failures.append("正文混入了主题/收件人头部")
    return failures


def parse_judge_reply(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("评委输出中未找到 JSON")
    data = json.loads(match.group(0))
    scores: dict[str, float] = {}
    for dim in DIMENSIONS:
        value = data.get(dim)
        if not isinstance(value, (int, float)):
            raise ValueError(f"评委输出缺少评分字段：{dim}")
        scores[dim] = max(0.0, min(5.0, float(value)))
    problems = data.get("问题") or []
    if not isinstance(problems, list):
        problems = [str(problems)]
    return {
        "scores": scores,
        "problems": [str(p) for p in problems],
        "conclusion": str(data.get("结论", "")),
    }


def judge_draft(llm_cfg: dict, case: dict, body: str) -> dict:
    email = case["email"]
    points = case.get("expect", {}).get("required_points", [])
    prompt = JUDGE_PROMPT.format(
        email=f"发件人：{email['from']}\n主题：{email['subject']}\n\n{email['body'].strip()}",
        context=case.get("context", "（无）").strip(),
        points="\n".join(f"- {p}" for p in points) or "（无）",
        draft=body.strip(),
    )
    # 推理模型的 reasoning 也计入 max_tokens，预算不宜太紧；解析失败重试一次
    last_error: Exception | None = None
    for _ in range(2):
        raw = llm_client.chat(llm_cfg, [{"role": "user", "content": prompt}], max_tokens=2000)
        try:
            return parse_judge_reply(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = exc
    raise ValueError(f"评委输出无法解析：{last_error}")