#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从抽取载荷回填 event.time_raw（修正 ingest 键名不一致导致的时间丢失）

背景：
    build 脚本里 `ev(name, traw, quote, n)` 生成的载荷键名先后变过两次：
    早期用 `time_raw`（宋史 / 旧唐书 / 晋书 / 隋书…），
    后期用 `raw`（元史 / 明史 / 清史稿）。
    而 scripts/ingest_agent.py 只读 `e.get("time_raw")`，
    于是后期三部的 1 万多个事件，纪年字段全是空。

    这不是抽取时没写，是入库时读错键。原始载荷（.tmp/ag_*.json）还在，
    所以可以原样回填，不需要重跑抽取。

用法：
    python scripts/fix_event_time.py            # 干跑，只报数
    python scripts/fix_event_time.py --apply    # 写入（先备份到 .tmp/event_time_backup.csv）
"""
import argparse
import csv
import glob
import io
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from extract import norm_key, _md5  # noqa: E402

DB = ROOT / "db" / "history.db"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--glob", default=".tmp/ag_*.json")
    args = ap.parse_args()

    files = sorted(glob.glob(str(ROOT / args.glob)))
    print(f"载荷文件 {len(files)} 个")

    # (source_id, name) -> raw
    want = {}
    for f in files:
        try:
            d = json.load(io.open(f, encoding="utf-8"))
        except Exception as e:
            print("  跳过（解析失败）", Path(f).name, e)
            continue
        sid = d.get("source_id")
        if not sid:
            continue
        for e in d.get("events") or []:
            raw = e.get("raw") or e.get("time_raw")
            name = e.get("name")
            if not raw or not name:
                continue
            want[(sid, norm_key(name))] = (raw, name)

    print(f"载荷里带纪年的事件 {len(want):,} 条")

    con = sqlite3.connect(DB, timeout=60)
    hits, filled = [], 0
    for (sid, key), (raw, name) in want.items():
        eid = "evt-" + _md5(f"{key}|{sid}")[:12]
        row = con.execute("SELECT time_raw FROM event WHERE event_id=?", (eid,)).fetchone()
        if not row:
            continue
        hits.append((eid, sid, name, raw, row[0]))
        if not row[0]:
            filled += 1

    print(f"库内可对应上的事件 {len(hits):,} 条，其中纪年为空、待回填 {filled:,} 条")
    by_book = {}
    for _, sid, _, _, old in hits:
        if not old:
            b = sid.split("-")[0]
            by_book[b] = by_book.get(b, 0) + 1
    for b, n in sorted(by_book.items(), key=lambda x: -x[1]):
        print(f"  {b:<8} {n:>6}")

    if not args.apply:
        print("\n干跑结束。加 --apply 写入。")
        return

    with io.open(ROOT / ".tmp/event_time_backup.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["event_id", "source_id", "name", "old_time_raw"])
        for eid, sid, name, raw, old in hits:
            if not old:
                w.writerow([eid, sid, name, ""])

    n = 0
    for eid, sid, name, raw, old in hits:
        if old:
            continue
        con.execute("UPDATE event SET time_raw=? WHERE event_id=? AND (time_raw IS NULL OR time_raw='')",
                    (raw, eid))
        n += 1
    con.commit()
    print(f"\n已回填 {n:,} 条。备份：.tmp/event_time_backup.csv")

    print("\n复核：")
    for r in con.execute("""SELECT substr(p.source_id,1,instr(p.source_id,'-')-1) b,
                                   count(DISTINCT e.event_id) n,
                                   sum(CASE WHEN e.time_raw IS NOT NULL AND e.time_raw<>'' THEN 1 ELSE 0 END) w
                            FROM event e
                            JOIN mention m ON m.entity_id=e.event_id AND m.entity_type='event'
                            JOIN passage p ON p.passage_id=m.passage_id
                            GROUP BY b HAVING n>0 ORDER BY n DESC"""):
        print(f"  {r[0]:<8} 事件 {r[1]:>6}  有纪年 {r[2]:>6}")
    con.close()


if __name__ == "__main__":
    main()
