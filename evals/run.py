"""邮件拟稿离线评测：复刻生产拟稿管线，对用例批量出稿并打分。

每个用例在独立沙箱里走真实链路：归档邮件 → KB 索引与检索 → LLM 拟稿 → 草稿文件，
然后依次过确定性硬门槛与 LLM 评委，产出 Markdown 报告 + JSON 结果。

用法（在项目根目录）：
    python -m evals.run                 # 真实调用模型 + LLM 评委
    python -m evals.run --no-judge      # 只跑硬门槛
    python -m evals.run --stub          # 离线桩模式：用用例里的 stub_reply，不调 API
    python -m evals.run --case deadline_reply --limit 1
    python -m evals.run --list          # 列出全部用例
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

import yaml

from core import db as core_db
from core.config import PROJECT_ROOT
from evals.checks import DIMENSIONS, JUDGE_PASS_THRESHOLD, gate_failures, judge_draft
from kb import indexer
from llm import client as llm_client
from mail import drafts as mail_drafts
from mail import sync as mail_sync

CASES_PATH = Path(__file__).resolve().parent / "cases.yaml"


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data["cases"]


def load_llm_config() -> dict:
    for name in ("config.yaml", "config.example.yaml"):
        path = PROJECT_ROOT / name
        if path.exists():
            return yaml.safe_load(path.read_text(encoding="utf-8"))["llm"]
    raise RuntimeError("找不到 config.yaml 或 config.example.yaml")


def _build_raw(case: dict) -> tuple[bytes, str]:
    email = case["email"]
    message_id = f"<{case['id']}@eval.local>"
    msg = EmailMessage()
    msg["From"] = email["from"]
    msg["To"] = email["to"]
    msg["Subject"] = email["subject"]
    msg["Date"] = format_datetime(datetime.fromisoformat(email["date"]))
    msg["Message-ID"] = message_id
    msg.set_content(email["body"].strip() + "\n")
    return msg.as_bytes(), message_id


def _run_one(case: dict, out_dir: Path, llm_cfg: dict, judge_enabled: bool) -> dict:
    started = time.monotonic()
    result = {
        "id": case["id"],
        "desc": case.get("desc", ""),
        "to": "",
        "subject": "",
        "draft": "",
        "gates": [],
        "judge": None,
        "judge_error": None,
        "passed": False,
        "reason": "",
        "error": None,
        "elapsed_ms": 0,
    }
    try:
        case_root = out_dir / "work" / case["id"]
        kb_root = case_root / "kb"
        (kb_root / "个人资料").mkdir(parents=True, exist_ok=True)
        (kb_root / "个人资料" / "评测背景.md").write_text(
            "# 背景\n\n" + case.get("context", "（无）").strip() + "\n", encoding="utf-8"
        )
        db_file = case_root / "state.db"
        conn = core_db.connect(db_file)
        try:
            raw, message_id = _build_raw(case)
            mail_sync.process_message(conn, kb_root, "eval", 1, 1, raw)
            kb_conn = indexer.connect(db_file)
            try:
                indexer.sync(kb_root, kb_conn)
            finally:
                kb_conn.close()

            cfg = {"llm": llm_cfg, "kb": {"root": str(kb_root)}, "storage": {"db_path": str(db_file)}}
            draft_id = mail_drafts.create_draft(conn, cfg, "eval", message_id, case_root / "drafts")
            draft_path = case_root / "drafts" / f"draft-{draft_id}.md"
            content = draft_path.read_text(encoding="utf-8")
            to, subject, body = mail_drafts.parse_draft(content)
        finally:
            conn.close()

        (out_dir / "drafts").mkdir(parents=True, exist_ok=True)
        (out_dir / "drafts" / f"{case['id']}.md").write_text(content, encoding="utf-8")
        result.update({"to": to, "subject": subject, "draft": body})
        result["gates"] = gate_failures(case, body)
        if judge_enabled:
            try:
                result["judge"] = judge_draft(llm_cfg, case, body)
            except Exception as exc:
                result["judge_error"] = str(exc)
        result["passed"], result["reason"] = _decide(result, judge_enabled)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["reason"] = "运行失败"
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


def _decide(result: dict, judge_enabled: bool) -> tuple[bool, str]:
    if result["gates"]:
        return False, "硬门槛未通过：" + "；".join(result["gates"])
    if not judge_enabled:
        return True, "仅门槛模式通过"
    if result["judge_error"]:
        return False, "评委调用失败：" + result["judge_error"]
    if not result["judge"]:
        return False, "评委未返回结果"
    low = [
        f"{dim} {result['judge']['scores'][dim]:g} < {limit}"
        for dim, limit in JUDGE_PASS_THRESHOLD.items()
        if result["judge"]["scores"][dim] < limit
    ]
    if low:
        return False, "评委低分：" + "，".join(low)
    return True, "通过（门槛+评委）"


def _summarize(results: list[dict]) -> dict:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    gate_failed = sum(1 for r in results if not r["passed"] and r["gates"])
    judge_failed = sum(
        1 for r in results if not r["passed"] and not r["gates"] and (r["judge_error"] or r["judge"])
    )
    errors = sum(1 for r in results if r["error"])
    mean_scores = {}
    for dim in DIMENSIONS:
        values = [r["judge"]["scores"][dim] for r in results if r.get("judge")]
        mean_scores[dim] = round(sum(values) / len(values), 2) if values else None
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 3) if total else 0.0,
        "gate_failed": gate_failed,
        "judge_failed": judge_failed,
        "errors": errors,
        "mean_scores": mean_scores,
    }


def _write_report(out_dir: Path, meta: dict, results: list[dict], summary: dict) -> None:
    mode = "桩模式（离线夹具，不调用模型）" if meta["stub"] else "真实模型"
    judge_state = "开启（同一模型自评）" if meta["judge"] else "关闭"
    lines = [
        "# 邮件拟稿离线评测报告",
        "",
        f"- 生成时间：{meta['created_at']}",
        f"- 模式：{mode}　评委：{judge_state}",
        f"- 模型：{meta['model']}　用例数：{summary['total']}　总耗时：{meta['elapsed_s']}s",
        "",
        "## 总览",
        "",
        f"- 首稿通过率：**{summary['passed']}/{summary['total']}（{summary['pass_rate']:.0%}）**",
        f"- 硬门槛失败：{summary['gate_failed']}　评委低分/失败：{summary['judge_failed']}　运行错误：{summary['errors']}",
        "",
    ]
    if any(v is not None for v in summary["mean_scores"].values()):
        lines += ["| 维度 | 平均分（0-5） |", "|---|---|"]
        lines += [f"| {dim} | {v if v is not None else '—'} |" for dim, v in summary["mean_scores"].items()]
        lines.append("")

    lines += [
        "## 明细",
        "",
        "| 用例 | 硬门槛 | 要点覆盖 | 事实一致 | 语气得体 | 可发送性 | 结论 |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if r["error"]:
            gate_cell = "—"
        else:
            gate_cell = "通过" if not r["gates"] else f"失败（{len(r['gates'])}）"
        scores = r["judge"]["scores"] if r.get("judge") else {}
        cells = [str(int(scores[dim])) if dim in scores else "—" for dim in DIMENSIONS]
        verdict = "通过" if r["passed"] else "未通过"
        lines.append(f"| {r['id']}：{r['desc']} | {gate_cell} | " + " | ".join(cells) + f" | {verdict} |")
    lines.append("")

    problems = [r for r in results if not r["passed"]]
    lines += ["## 未通过详情", ""]
    if not problems:
        lines.append("（无）")
    for r in problems:
        lines.append(f"- **{r['id']}**：{r['reason']}")
        for gate in r["gates"]:
            lines.append(f"  - 门槛：{gate}")
        if r.get("judge", {}).get("problems"):
            for problem in r["judge"]["problems"]:
                lines.append(f"  - 评委：{problem}")
    lines += [
        "",
        "## 说明与局限",
        "",
        "- 评测复刻生产拟稿管线（归档 → KB 检索 → LLM 拟稿），只读、不外发，不经过发送审批门。",
        "- 用例均为合成数据；桩模式的 stub_reply 是夹具，仅验证链路与报告，不代表模型效果。",
        "- 评委与拟稿使用同一模型，存在自评偏差；结论适合做回归对比，不替代人工抽检。",
        "- 每条用例的完整草稿见 `drafts/<id>.md`，机器可读结果见 `results.json`。",
    ]
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_eval(
    cases: list[dict],
    out_dir: Path,
    llm_cfg: dict,
    *,
    stub: bool = False,
    judge: bool = True,
) -> dict:
    out_dir = Path(out_dir)
    (out_dir / "work").mkdir(parents=True, exist_ok=True)
    judge_enabled = judge and not stub
    started = time.monotonic()

    results: list[dict] = []
    original_chat = llm_client.chat
    stub_state = {"text": ""}
    if stub:

        def _fake_chat(cfg, messages, max_tokens=4000):
            return stub_state["text"]

        llm_client.chat = _fake_chat
    try:
        for index, case in enumerate(cases, start=1):
            stub_state["text"] = str(case.get("stub_reply") or "（桩模式未提供草稿）").strip()
            print(f"[{index}/{len(cases)}] {case['id']} …", flush=True)
            results.append(_run_one(case, out_dir, llm_cfg, judge_enabled))
    finally:
        llm_client.chat = original_chat

    summary = _summarize(results)
    meta = {
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "stub": stub,
        "judge": judge_enabled,
        "model": llm_cfg.get("model", ""),
        "elapsed_s": int(time.monotonic() - started),
    }
    _write_report(out_dir, meta, results, summary)
    (out_dir / "results.json").write_text(
        json.dumps({"meta": meta, "summary": summary, "cases": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("")
    print(f"首稿通过率：{summary['passed']}/{summary['total']}（{summary['pass_rate']:.0%}）")
    means = summary["mean_scores"]
    if any(v is not None for v in means.values()):
        print("维度均分：" + " · ".join(f"{dim} {v if v is not None else '—'}" for dim, v in means.items()))
    print(f"报告：{out_dir / 'report.md'}")
    return {"meta": meta, "summary": summary, "cases": results}


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(
        prog="python -m evals.run", description="邮件拟稿离线评测（复刻生产拟稿管线）"
    )
    parser.add_argument("--stub", action="store_true", help="离线桩模式：用用例里的 stub_reply，不调用 API")
    parser.add_argument("--no-judge", action="store_true", help="只跑硬门槛，不调用 LLM 评委")
    parser.add_argument("--case", action="append", default=None, help="只跑指定用例 id，可重复")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 个用例")
    parser.add_argument("--out", default=None, help="输出目录（默认 data/eval/run-<时间戳>）")
    parser.add_argument("--list", action="store_true", help="列出全部用例后退出")
    args = parser.parse_args(argv)

    cases = load_cases()
    if args.list:
        for case in cases:
            print(f"{case['id']}：{case.get('desc', '')}")
        return 0

    if args.case:
        wanted = set(args.case)
        unknown = wanted - {c["id"] for c in cases}
        if unknown:
            parser.error(f"未知用例：{', '.join(sorted(unknown))}")
        cases = [c for c in cases if c["id"] in wanted]
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        parser.error("没有可运行的用例")

    llm_cfg = load_llm_config()
    api_key_env = llm_cfg.get("api_key_env", "")
    if not args.stub and not os.environ.get(api_key_env):
        parser.error(f"环境变量 {api_key_env} 未设置；可用 --stub 离线运行")

    out_dir = (
        Path(args.out)
        if args.out
        else PROJECT_ROOT / "data" / "eval" / f"run-{datetime.now():%Y%m%d-%H%M%S}"
    )
    run_eval(cases, out_dir, llm_cfg, stub=args.stub, judge=not args.no_judge)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())