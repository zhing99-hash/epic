"""只读查询助手：抽取进程运行时直接连库会报 "unable to open database file"
（Windows 下 WAL 的 -shm 被写进程独占），此时自动降级为「复制一份再查」。

用法：
    python scripts/dbq.py "SELECT COUNT(*) FROM person"
    python scripts/dbq.py --short "SELECT book, COUNT(*) FROM source GROUP BY book"
"""
import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"


def connect():
    try:
        con = sqlite3.connect(DB, timeout=15)
        con.execute("SELECT 1 FROM person LIMIT 1").fetchone()
        return con, False
    except sqlite3.Error:
        pass
    tmp = Path(tempfile.gettempdir()) / "hist_ro_copy.db"
    shutil.copy2(DB, tmp)
    return sqlite3.connect(tmp), True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sql")
    ap.add_argument("--short", action="store_true", help="每行用制表符拼接输出")
    args = ap.parse_args()
    con, copied = connect()
    try:
        rows = con.execute(args.sql).fetchall()
    except sqlite3.Error as exc:
        print(f"查询失败：{exc}")
        return
    if copied:
        print("[原库被抽取进程独占，已读副本]", file=sys.stderr)
    for r in rows:
        print("\t".join("" if v is None else str(v) for v in r) if args.short else r)


if __name__ == "__main__":
    main()
