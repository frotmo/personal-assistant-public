"""定时流程调度：由 systemd timer 每 10 分钟驱动，运行到期的流程。"""

import logging

from core import db
from core.config import load_config
from flows import runner

log = logging.getLogger("run_flows")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = load_config()
    with db.connection(cfg["storage"]["db_path"]) as conn:
        flows_cfg = runner.load_flow_config()
        for name in runner.registry():
            fcfg = flows_cfg.get(name, {})
            if not runner.is_due(name, fcfg, conn):
                continue
            try:
                runner.run_flow(name, cfg, conn)
            except Exception:
                log.exception("流程 %s 运行失败，下次调度重试", name)


if __name__ == "__main__":
    main()
