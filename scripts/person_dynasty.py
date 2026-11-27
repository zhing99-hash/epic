#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人物多朝代归属（person_dynasty 表）

为什么需要多朝代
----------------
一个人物可以横跨多个朝代：刘邦生于秦、起于秦末、创立汉朝，
《史记》里他在卷五～七（秦本纪/秦始皇本纪/项羽本纪）出现，
在卷八以后（高祖本纪及汉代列传）也大量出现。
只记一个朝代会把「生于秦」这段证据丢掉。

原方案（scripts/build_dynasty.py）把 person.dynasty_id 做成单值，
按三类证据投票取票数最多的朝代。问题不在投票本身，
而在于**投票把次高的朝代直接丢弃了**。

本脚本的做法
------------
1. 新建 person_dynasty(person_id, dynasty_id, n_claim, n_mention, n_total, is_primary)
   —— 一个人可以有多行，每行一个朝代，带证据计数。
2. 证据来源与 build_dynasty.py 同源：
   - claim 作主语 → source.dynasty_id
   - claim 作宾语 → source.dynasty_id
   - mention → passage → source.dynasty_id
   同一 (人, 朝代) 的多类证据合并计数。
3. person.dynasty_id 继续保留，但语义明确为「主朝代」
   （证据最多的那个），保证既有查询与视图不变。
   → 主朝代一定同时出现在 person_dynasty 里，两边口径自洽。

阈值
----
n_total 至少 1 才算「有证据归属」；但只留 1 条 mention 的弱归属会
把大量只被顺带提及的人物塞进邻朝代，故设 MIN_EVIDENCE 门槛，
低于门槛的朝代不写入（但会在报告里列出，供人工判断）。

用法：
    python scripts/person_dynasty.py             # dry-run
    python scripts/person_dynasty.py --apply
"""
import argparse
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

# 一条 mention 就认定归属太松：先秦人物在后世史书里被顺带提一句很常见。
MIN_EVIDENCE = 2

DDL = """
CREATE TABLE IF NOT EXISTS person_dynasty (
    person_id   TEXT NOT NULL,
    dynasty_id  TEXT NOT NULL,
    n_claim     INTEGER NOT NULL DEFAULT 0,
    n_mention   INTEGER NOT NULL DEFAULT 0,
    n_total     INTEGER NOT NULL DEFAULT 0,
    is_primary  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (person_id, dynasty_id)
);
CREATE INDEX IF NOT EXISTS idx_pd_dynasty ON person_dynasty(dynasty_id);
CREATE INDEX IF NOT EXISTS idx_pd_person   ON person_dynasty(person_id);
"""


def collect(con):
    """返回 {(pid, dyn): [n_claim, n_mention]}"""
    ev = defaultdict(lambda: [0, 0])

    for r in con.execute("""
        SELECT cl.subject_id sid, s.dynasty_id dy, COUNT(*) n
          FROM claim cl JOIN source s ON s.source_id = cl.source_id
         WHERE cl.subject_type = 'person' AND s.dynasty_id IS NOT NULL
         GROUP BY cl.subject_id, s.dynasty_id"""):
        ev[(r["sid"], r["dy"])][0] += r["n"]

    for r in con.execute("""
        SELECT cl.object_id oid, s.dynasty_id dy, COUNT(*) n
          FROM claim cl JOIN source s ON s.source_id = cl.source_id
         WHERE cl.object_type = 'person' AND s.dynasty_id IS NOT NULL
         GROUP BY cl.object_id, s.dynasty_id"""):
        ev[(r["oid"], r["dy"])][0] += r["n"]

    for r in con.execute("""
        SELECT m.entity_id eid, s.dynasty_id dy, COUNT(*) n
          FROM mention m
          JOIN passage ps ON ps.passage_id = m.passage_id
          JOIN source  s  ON s.source_id = ps.source_id
         WHERE m.entity_type = 'person' AND s.dynasty_id IS NOT NULL
         GROUP BY m.entity_id, s.dynasty_id"""):
        ev[(r["eid"], r["dy"])][1] += r["n"]

    return ev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min-evidence", type=int, default=MIN_EVIDENCE)
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    ev = collect(con)

    # claim / mention 里可能残留指向已删除人物的悬空 id，先剔除
    alive = {r[0] for r in con.execute("SELECT person_id FROM person")}
    dangling = {k for k in ev if k[0] not in alive}
    for k in dangling:
        del ev[k]
    if dangling:
        print(f"  剔除悬空 person_id {len(dangling)} 个")

    print("=" * 72)
    print("人物多朝代归属")
    print("=" * 72)

    # 过滤弱证据
    kept = {}
    weak = defaultdict(int)
    for (pid, dy), (nc, nm) in ev.items():
        n = nc + nm
        if n >= args.min_evidence:
            kept[(pid, dy)] = (nc, nm, n)
        else:
            weak[pid] += 1

    # 每人至少留证据最多的一个朝代，别把人整个丢掉
    by_person = defaultdict(list)
    for (pid, dy), v in kept.items():
        by_person[pid].append((dy, v))
    for pid in by_person:
        by_person[pid].sort(key=lambda kv: (-kv[1][2], kv[0]))

    # 无强证据的人：保留票数最高的那个朝代（哪怕只有 1 条）
    for pid, cnt in weak.items():
        if pid in by_person:
            continue
        cands = [(dy, (nc, nm, nc + nm)) for (p, dy), (nc, nm) in ev.items() if p == pid]
        if cands:
            cands.sort(key=lambda kv: (-kv[1][2], kv[0]))
            by_person[pid] = [cands[0]]

    n_multi = sum(1 for pid, v in by_person.items() if len(v) > 1)
    print(f"  有朝代归属的人物   {len(by_person):,}")
    print(f"  其中跨多个朝代     {n_multi:,}")
    print(f"  归属关系总行数     {sum(len(v) for v in by_person.values()):,}")

    # 跨朝代人数最多的若干人
    top = sorted(by_person.items(), key=lambda kv: -len(kv[1]))[:12]
    print("\n  跨朝代最多的人物：")
    for pid, v in top:
        nm = con.execute(
            "SELECT COALESCE(display_name, canonical_name) FROM person WHERE person_id=?",
            (pid,)).fetchone()[0]
        detail = "  ".join(f"{dy}:{x[2]}" for dy, x in v)
        print(f"    {nm:<10} {len(v)} 个朝代   {detail}")

    # 各朝代人数（含跨朝代重复计入）
    dist = defaultdict(int)
    for pid, v in by_person.items():
        for dy, _ in v:
            dist[dy] += 1
    print("\n  各朝代人数（含跨朝代者重复计入）：")
    for r in con.execute("""SELECT dynasty_id, name, order_no FROM dynasty ORDER BY order_no"""):
        print(f"    {r['dynasty_id']:20s} {r['name']:8s} {dist.get(r['dynasty_id'], 0):6d}")

    # 刘邦这类跨朝代人物的实证
    print("\n  抽样核验（跨朝代人物）：")
    for pid, v in top[:6]:
        nm = con.execute(
            "SELECT COALESCE(display_name, canonical_name) FROM person WHERE person_id=?",
            (pid,)).fetchone()[0]
        for dy, (nc, nm2, n) in v:
            s = con.execute(
                """SELECT DISTINCT s.book, s.chapter_title FROM claim cl
                   JOIN source s ON s.source_id=cl.source_id
                   WHERE cl.subject_id=? AND s.dynasty_id=?
                   LIMIT 2""", (pid, dy)).fetchall()
            src = "、".join(f"{x['book']}·{x['chapter_title']}" for x in s)
            print(f"    {nm:<8} {dy:<12} 证据{n:>5}（论断{nc}/提及{nm2}）  {src}")

    if not args.apply:
        print("\n（dry-run，未写库。加 --apply 执行）")
        return

    con.executescript(DDL)
    cur = con.cursor()
    cur.execute("DELETE FROM person_dynasty")
    rows = []
    primary = {}
    for pid, v in by_person.items():
        for i, (dy, (nc, nm2, n)) in enumerate(v):
            rows.append((pid, dy, nc, nm2, n, 1 if i == 0 else 0))
        primary[pid] = v[0][0]
    cur.executemany(
        """INSERT INTO person_dynasty
           (person_id, dynasty_id, n_claim, n_mention, n_total, is_primary)
           VALUES (?,?,?,?,?,?)""", rows)
    cur.executemany("UPDATE person SET dynasty_id=? WHERE person_id=?",
                    [(dy, pid) for pid, dy in primary.items()])
    con.commit()

    print(f"\n已写入 person_dynasty {len(rows):,} 行，回写 person.dynasty_id {len(primary):,} 条。")
    con.close()


if __name__ == "__main__":
    main()
