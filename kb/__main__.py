"""知识库 CLI：python -m kb index | search "问题" | status"""

import argparse
import sys
from pathlib import Path

from core import db
from core.config import load_config
from kb import indexer, search


def main() -> None:
    parser = argparse.ArgumentParser(prog="kb", description="个人知识库索引与检索")
    parser.add_argument("--root", help="知识库目录（默认取 config.yaml）")
    parser.add_argument("--db", help="索引数据库路径（默认取 config.yaml）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("index", help="增量同步索引")
    p_search = sub.add_parser("search", help="全文检索")
    p_search.add_argument("query")
    p_search.add_argument("-n", type=int, default=5, help="返回条数")
    sub.add_parser("status", help="索引统计")
    args = parser.parse_args()

    cfg = load_config()
    root = Path(args.root or cfg["kb"]["root"])
    db_path = Path(args.db or cfg["storage"]["db_path"])
    root.mkdir(parents=True, exist_ok=True)

    with db.connection(db_path) as conn:
        if args.cmd == "index":
            stats = indexer.sync(root, conn)
            print(f"索引完成：更新 {stats['changed']}，删除 {stats['removed']}，不变 {stats['unchanged']}")
        elif args.cmd == "search":
            results = search.search(conn, args.query, args.n)
            if not results:
                print("无结果")
            for r in results:
                print(f"[{r.score:.2f}] {r.citation}\n    {r.snippet}\n")
        elif args.cmd == "status":
            docs = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
            sections = conn.execute("SELECT COUNT(*) FROM kb_fts").fetchone()[0]
            print(f"文档 {docs} 篇，段落 {sections} 条，库路径 {root}")


if __name__ == "__main__":
    sys.exit(main())
