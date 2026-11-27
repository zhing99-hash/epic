#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 2 步：关系模型扩容。

背景：relation 表原来只有 (from_type, from_id, rel_type, to_type, to_id, claim_id, weight)，
没有 source_id / dynasty_id / evidence_type，导致
  ① 无法按朝代统计关系、无法出朝代关系图；
  ② 无法区分「引文实证的边」与「由本纪纪年语境推定的边」——
     第 3 步会引入上万条语境推定边，没有这个字段就等于把两种证据混在一起，前端无法呈现。

做法：
  1. ALTER TABLE 加三列
  2. 老边回填：source_id / dynasty_id 由 claim_id → source 推导；evidence_type='quote'
  3. 建索引
  4. 顺带再清一次悬空边（端点 person 不存在）

用法：
  .venv/Scripts/python.exe scripts/migrate_relation_model.py          # dry-run
  .venv/Scripts/python.exe scripts/migrate_relation_model.py --apply
"""
import sys, sqlite3, argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

DB = ex.DB

NEW_COLS = [
    ("source_id", "TEXT"),
    ("dynasty_id", "TEXT"),
    ("evidence_type", "TEXT"),
]


def cols(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    print("=" * 72)
    print("关系模型扩容：source_id / dynasty_id / evidence_type")
    print("=" * 72)

    have = cols(con, "relation")
    todo = [(n, t) for n, t in NEW_COLS if n not in have]
    print(f"  relation 现有列 {len(have)}：{have}")
    print(f"  待新增：{todo or '无'}")

    n_rel = con.execute("SELECT COUNT(*) FROM relation").fetchone()[0]
    n_link = con.execute(
        """SELECT COUNT(*) FROM relation r JOIN claim c ON c.claim_id=r.claim_id"""
    ).fetchone()[0]
    n_dang = con.execute(
        """SELECT COUNT(*) FROM relation r
           LEFT JOIN claim c ON c.claim_id=r.claim_id
           WHERE c.claim_id IS NULL""").fetchone()[0]
    print(f"  关系边 {n_rel:,}｜能关联到 claim 的 {n_link:,}｜claim 缺失的 {n_dang:,}")

    # 悬空边（端点 person 不存在）
    dangling = con.execute(
        """SELECT COUNT(*) FROM relation r
           LEFT JOIN person p ON p.person_id=r.from_id
           WHERE r.from_type='person' AND p.person_id IS NULL""").fetchone()[0]
    dangling2 = con.execute(
        """SELECT COUNT(*) FROM relation r
           LEFT JOIN person p ON p.person_id=r.to_id
           WHERE r.to_type='person' AND p.person_id IS NULL""").fetchone()[0]
    print(f"  悬空边：from 侧 {dangling:,} / to 侧 {dangling2:,}")

    # 各朝代边分布（回填后可用于核对）
    print("\n  回填后各朝代关系边分布（预览）：")
    for r in con.execute(
        """SELECT s.dynasty_id, COUNT(*) n FROM relation rel
           JOIN claim c ON c.claim_id=rel.claim_id
           JOIN source s ON s.source_id=c.source_id
           GROUP BY s.dynasty_id ORDER BY n DESC"""):
        print(f"    {r[0]:<16} {r[1]:>6}")

    if not args.apply:
        print("\n（dry-run，未写库。加 --apply 执行）")
        con.close()
        return

    cur = con.cursor()
    for name, typ in todo:
        cur.execute(f"ALTER TABLE relation ADD COLUMN {name} {typ}")
        print(f"  + ADD COLUMN {name} {typ}")

    # 回填：source_id / dynasty_id 来自 claim → source
    cur.execute(
        """UPDATE relation SET source_id = (
               SELECT s.source_id FROM claim c JOIN source s ON s.source_id=c.source_id
               WHERE c.claim_id = relation.claim_id)
           WHERE source_id IS NULL""")
    cur.execute(
        """UPDATE relation SET dynasty_id = (
               SELECT s.dynasty_id FROM claim c JOIN source s ON s.source_id=c.source_id
               WHERE c.claim_id = relation.claim_id)
           WHERE dynasty_id IS NULL""")
    cur.execute(
        """UPDATE relation SET evidence_type='quote'
           WHERE evidence_type IS NULL""")

    # 顺带清悬空边
    cur.execute(
        """DELETE FROM relation WHERE from_type='person' AND from_id NOT IN
           (SELECT person_id FROM person)""")
    cur.execute(
        """DELETE FROM relation WHERE to_type='person' AND to_id NOT IN
           (SELECT person_id FROM person)""")

    for idx, ddl in [
        ("idx_relation_dyn", "CREATE INDEX IF NOT EXISTS idx_relation_dyn ON relation(dynasty_id)"),
        ("idx_relation_src", "CREATE INDEX IF NOT EXISTS idx_relation_src ON relation(source_id)"),
        ("idx_relation_evi", "CREATE INDEX IF NOT EXISTS idx_relation_evi ON relation(evidence_type)"),
        ("idx_relation_from", "CREATE INDEX IF NOT EXISTS idx_relation_from ON relation(from_id)"),
        ("idx_relation_to", "CREATE INDEX IF NOT EXISTS idx_relation_to ON relation(to_id)"),
    ]:
        cur.execute(ddl)
    con.commit()

    print("\n  回填后核对：")
    for q, label in [
        ("SELECT COUNT(*) FROM relation", "关系边总数"),
        ("SELECT COUNT(*) FROM relation WHERE source_id IS NOT NULL", "有 source_id"),
        ("SELECT COUNT(*) FROM relation WHERE dynasty_id IS NOT NULL", "有 dynasty_id"),
        ("SELECT COUNT(*) FROM relation WHERE evidence_type='quote'", "evidence_type=quote"),
        ("""SELECT COUNT(*) FROM relation r LEFT JOIN person p ON p.person_id=r.from_id
            WHERE r.from_type='person' AND p.person_id IS NULL""", "剩余悬空 from"),
        ("""SELECT COUNT(*) FROM relation r LEFT JOIN person p ON p.person_id=r.to_id
            WHERE r.to_type='person' AND p.person_id IS NULL""", "剩余悬空 to"),
    ]:
        print(f"    {label:<22} {cur.execute(q).fetchone()[0]:>8,}")
    con.close()


if __name__ == "__main__":
    main()
