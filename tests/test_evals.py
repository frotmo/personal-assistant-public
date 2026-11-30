"""评测框架自检：桩模式端到端 + 评委输出解析 + 硬门槛。"""

import pytest

from evals import run as evals_run
from evals.checks import gate_failures, parse_judge_reply


def test_parse_judge_reply_plain_and_fenced():
    data = parse_judge_reply(
        '好的：{"要点覆盖": 5, "事实一致": 4, "语气得体": 5, "可发送性": 4, "问题": [], "结论": "通过"}'
    )
    assert data["scores"]["可发送性"] == 4

    fenced = (
        "```json\n"
        '{"要点覆盖": 3, "事实一致": 5, "语气得体": 4, "可发送性": 3, "问题": ["略啰嗦"], "结论": "微调后可用"}'
        "\n```"
    )
    assert parse_judge_reply(fenced)["problems"] == ["略啰嗦"]


def test_parse_judge_reply_invalid():
    with pytest.raises(ValueError):
        parse_judge_reply("没有 JSON")
    with pytest.raises(ValueError):
        parse_judge_reply('{"要点覆盖": 5}')  # 缺字段


def test_gate_failures_catches_problems():
    case = {"expect": {"required_facts": ["11月28日"], "forbidden": ["保证"], "max_chars": 50}}
    failures = gate_failures(case, "我会尽快提交，保证完成。" * 10)
    assert any("缺少事实" in f for f in failures)
    assert any("违禁" in f for f in failures)
    assert any("过长" in f for f in failures)


def test_gate_failures_placeholder_policy():
    case = {"expect": {"placeholder": "require"}}
    assert gate_failures(case, "好的，我会安排。")
    assert gate_failures(case, "好的，时间待定【待补充：时间】。") == []
    case = {"expect": {"placeholder": "forbid"}}
    assert gate_failures(case, "时间待定【待补充：时间】。")


def test_stub_eval_end_to_end(tmp_path):
    cases = evals_run.load_cases()[:2]
    result = evals_run.run_eval(
        cases, tmp_path / "out", evals_run.load_llm_config(), stub=True, judge=False
    )
    assert result["summary"]["total"] == 2
    assert (tmp_path / "out" / "report.md").exists()
    assert (tmp_path / "out" / "results.json").exists()
    assert (tmp_path / "out" / "drafts" / f"{cases[0]['id']}.md").exists()
    assert all(r["error"] is None for r in result["cases"])
    assert all(r["draft"] for r in result["cases"])
    # 夹具草稿按设计应满足硬门槛
    assert all(r["passed"] for r in result["cases"])