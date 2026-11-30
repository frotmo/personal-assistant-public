"""配置加载：读取 config.yaml，相对路径统一相对项目根目录解析。"""

from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_config(path: Path | None = None) -> dict:
    path = path or PROJECT_ROOT / "config.yaml"
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["kb"]["root"] = str(PROJECT_ROOT / cfg["kb"]["root"])
    for key in ("db_path", "tasks_dir", "drafts_dir"):
        cfg["storage"][key] = str(PROJECT_ROOT / cfg["storage"][key])
    return cfg