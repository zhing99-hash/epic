#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""建立 person → 朝代 的归属映射（写回 person.dynasty_id）

背景
----
source.dynasty_id 标的是「这部书所记内容的朝代」，是书级属性；
person.dynasty_id 原本全库为 NULL，前端无法按朝代组织人物。
v_person 视图里那个子查询只统计「作为 claim 主语」的情况，覆盖不全
（8484 人没有 claim，却有 8392 人有 mention）。

本脚本对每个人物汇总三类证据，按票数投票：
  1. claim 作主语 → source.dynasty_id
  2. claim 作宾语 → source.dynasty_id
  3. mention → passage → source.dynasty_id
同一朝代在多个来源出现时按「不同证据条数」投票，票数并列时取书名序最小的，
保证结果稳定可复现。

资治通鉴的 source.dynasty_id 为 NULL（它是跨朝代通史），
且库内没有从它抽出的 claim / mention，因此不参与投票。

用法：
  python scripts/build_dynasty.py            # dry-run，只报告
  python scripts/build_dynasty.py --apply
"""
import argparse
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    votes = defaultdict(lambda: defaultdict(int))

    # 1) claim 作主语
    for r in con.execute("""
        SELECT cl.subject_id sid, s.dynasty_id dy, COUNT(*) n
          FROM claim cl JOIN source s ON s.source_id = cl.source_id
         WHERE cl.subject_type = 'person' AND s.dynasty_id IS NOT NULL
         GROUP BY cl.subject_id, s.dynasty_id"""):
        votes[r["sid"]][r["dy"]] += r["n"]

    # 2) claim 作宾语
    for r in con.execute("""
        SELECT cl.object_id oid, s.dynasty_id dy, COUNT(*) n
          FROM claim cl JOIN source s ON s.source_id = cl.source_id
         WHERE cl.object_type = 'person' AND s.dynasty_id IS NOT NULL
         GROUP BY cl.object_id, s.dynasty_id"""):
        votes[r["oid"]][r["dy"]] += r["n"]

    # 3) mention → passage → source
    for r in con.execute("""
        SELECT m.entity_id eid, s.dynasty_id dy, COUNT(*) n
          FROM mention m
          JOIN passage ps ON ps.passage_id = m.passage_id
          JOIN source  s  ON s.source_id = ps.source_id
         WHERE m.entity_type = 'person' AND s.dynasty_id IS NOT NULL
         GROUP BY m.entity_id, s.dynasty_id"""):
        votes[r["eid"]][r["dy"]] += r["n"]

    # 汇总并投票
    decided = {}
    for pid, tally in votes.items():
        best = max(tally.items(), key=lambda kv: (kv[1], kv[0]))
        decided[pid] = best[0]

    print("=" * 70)
    print("person → 朝代 映射")
    print("=" * 70)
    total = con.execute("SELECT COUNT(*) FROM person").fetchone()[0]
    print(f"  人物总数        {total}")
    print(f"  可定朝代        {len(decided)}")
    print(f"  无朝代证据      {total - len(decided)}")

    dist = defaultdict(int)
    for dy in decided.values():
        dist[dy] += 1
    print()
    print("  朝代分布：")
    for r in con.execute("""SELECT d.dynasty_id, d.name, d.order_no
                              FROM dynasty d ORDER BY d.order_no"""):
        print(f"    {r[0]:20s} {r[1]:8s} {dist.get(r[0], 0):6d} 人")

    # 无朝代证据的人：有 claim / mention 但来源书 dynasty 为空，或完全无记录
    print()
    print("  无朝代证据的样本：")
    n = 0
    for r in con.execute("SELECT person_id, canonical_name FROM person"):
        if r["person_id"] in decided:
            continue
        n += 1
        if n <= 12:
            print(f"    {r['canonical_name']}")
    if n > 12:
        print(f"    … 共 {n} 人")

    if not args.apply:
        print()
        print("（dry-run，未写库。加 --apply 执行）")
        return

    cur = con.cursor()
    for pid, dy in decided.items():
        cur.execute("UPDATE person SET dynasty_id=? WHERE person_id=?", (dy, pid))
    con.commit()
    con.close()
    print(f"\n已写回 {len(decided)} 条人物朝代归属。")


if __name__ == "__main__":
    main()
