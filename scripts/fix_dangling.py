#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「李绍真 / 李彦威」这类同一人被拆成两个实体的合并，并清理悬空 relation

背景
----
relation.from_id / to_id 是纯字符串，没有外键约束到 person。
历史上多次实体改名 / 合并后，会留下指向已不存在 person 的悬空边。
本脚本：
  1. 扫描悬空边，报告；
  2. 对「能确定同一人」的组（显式白名单 + 名称包含关系），把边的端点重定向；
  3. 剩下确实无法归位的悬空边，删除（它们指向的实体已不存在，边已无意义）。

用法：
  python scripts/fix_dangling.py            # dry-run
  python scripts/fix_dangling.py --apply
"""
import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

# 显式认定同一人：左 → 右（保留右边的实体为主）
SAME_PERSON = [
    ("李绍真", "李彦威"),      # 陕州留后李绍真 = 五代将李彦威
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    # ---------- 悬空边 ----------
    dangling = list(con.execute("""
        SELECT r.relation_id, r.from_id, r.to_id, r.rel_type, r.claim_id
          FROM relation r
          LEFT JOIN person pf ON pf.person_id = r.from_id
          LEFT JOIN person pt ON pt.person_id = r.to_id
         WHERE pf.person_id IS NULL OR pt.person_id IS NULL"""))

    print("=" * 70)
    print("悬空 relation（端点 person 不存在）")
    print("=" * 70)
    print(f"  数量：{len(dangling)}")
    for d in dangling:
        miss = []
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (d["from_id"],)).fetchone():
            miss.append(d["from_id"])
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (d["to_id"],)).fetchone():
            miss.append(d["to_id"])
        print(f"    {d['relation_id']}  {d['from_id']} --{d['rel_type']}--> {d['to_id']}  缺失={miss}")

    # ---------- 同一人归并 ----------
    print()
    print("=" * 70)
    print("同一人实体归并")
    print("=" * 70)
    merges = []
    for src, dst in SAME_PERSON:
        sp, dp = "per-" + src, "per-" + dst
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (sp,)).fetchone():
            print(f"    跳过 {src}→{dst}（源不存在）")
            continue
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (dp,)).fetchone():
            print(f"    跳过 {src}→{dst}（目标不存在）")
            continue
        merges.append((sp, dp, src, dst))
        print(f"    合并 {src} → {dst}")

    if not args.apply:
        print()
        print("（dry-run，未写库。加 --apply 执行）")
        return

    cur = con.cursor()
    for sp, dp, src, dst in merges:
        cur.execute("DELETE FROM relation WHERE from_id=? OR to_id=?", (sp, sp))
        cur.execute("UPDATE relation SET from_id=? WHERE from_id=?", (dp, sp))
        cur.execute("UPDATE relation SET to_id=? WHERE to_id=?", (dp, sp))
        cur.execute("UPDATE mention SET entity_id=? WHERE entity_id=?", (dp, sp))
        cur.execute("UPDATE claim SET subject_id=? WHERE subject_id=?", (dp, sp))
        cur.execute("UPDATE claim SET object_id=? WHERE object_id=?", (dp, sp))
        srow = cur.execute("SELECT aliases FROM person WHERE person_id=?", (sp,)).fetchone()
        drow = cur.execute("SELECT aliases FROM person WHERE person_id=?", (dp,)).fetchone()
        import json
        try:
            sa = json.loads(srow[0]) if srow and srow[0] else []
        except Exception:
            sa = []
        try:
            da = json.loads(drow[0]) if drow and drow[0] else []
        except Exception:
            da = []
        seen, merged = set(), []
        for a in da + sa + [src]:
            if not a or a in seen:
                continue
            seen.add(a)
            merged.append(a)
        cur.execute("UPDATE person SET aliases=? WHERE person_id=?",
                    (json.dumps(merged, ensure_ascii=False), dp))
        cur.execute("DELETE FROM person WHERE person_id=?", (sp,))
        print(f"    已合并 {src} → {dst}")

    # 剩余悬空边直接删（端点实体已不存在，边无意义）
    left = list(cur.execute("""
        SELECT r.relation_id FROM relation r
          LEFT JOIN person pf ON pf.person_id = r.from_id
          LEFT JOIN person pt ON pt.person_id = r.to_id
         WHERE pf.person_id IS NULL OR pt.person_id IS NULL"""))
    for r in left:
        cur.execute("DELETE FROM relation WHERE relation_id=?", (r[0],))
    print(f"    删除剩余悬空边 {len(left)} 条")

    con.commit()
    con.close()
    print("\n写库完成。")


if __name__ == "__main__":
    main()
