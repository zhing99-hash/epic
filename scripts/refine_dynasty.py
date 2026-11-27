#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""细化 dynasty 粒度：拆分「宋辽金」，并给 source 打上更准的 dynasty_id

背景
----
现有 dynasty 表 13 项，把宋、辽、金合成一个「宋辽金」节点，对人物浏览
粒度太粗（6789 人挤在一格里）；同时 source.dynasty_id 是书级属性，
《史记》全书都记为 pre-qin，导致秦、汉的人物也落进「先秦」。

本脚本按「本纪实际记载的朝代」给每个 source 打标：
  · 每一本史书的本纪（纪年体）所记朝代是明确的，按书对应；
  · 《史记》跨朝代，按卷号分段：秦始皇本纪及以前记先秦/秦，
    项羽本纪及以后记汉（楚汉之际归入秦→汉过渡）。
  · 列传/志/表类卷册跨越多朝代，保持书级归属。

同时新增 dynasty 行：把 song 拆为 song / liao / jin 三个。

用法：
  python scripts/refine_dynasty.py            # dry-run
  python scripts/refine_dynasty.py --apply
"""
import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

# ---- 每部书整体所属朝代（列传/志/表沿用）----
BOOK_DYNASTY = {
    "史记": "pre-qin", "汉书": "han", "后汉书": "han", "三国志": "three-kingdoms",
    "晋书": "jin", "宋书": "northern-southern", "南齐书": "northern-southern",
    "梁书": "northern-southern", "陈书": "northern-southern",
    "魏书": "northern-southern", "北齐书": "northern-southern",
    "周书": "northern-southern", "南史": "northern-southern", "北史": "northern-southern",
    "隋书": "sui", "旧唐书": "tang", "新唐书": "tang",
    "旧五代史": "five-dynasties", "新五代史": "five-dynasties",
    "宋史": "song", "辽史": "liao", "金史": "jurchen",
    "元史": "yuan", "明史": "ming", "清史稿": "qing",
    "资治通鉴": None,   # 跨朝代通史，不参与人物朝代归属
}

# ---- 《史记》按卷号细分 ----
# 卷 1–4：五帝/夏/殷/周 → 先秦；卷 5–6：秦本纪/秦始皇本纪 → 秦；
# 卷 7 项羽本纪（楚汉之际）→ 秦；卷 8 起 → 汉
SJ_RANGE = [
    (1, 4, "pre-qin"),
    (5, 7, "qin"),
    (8, 130, "han"),
]

# ---- 本纪卷的识别：标题含「本纪」「帝紀」「紀」「世家」不适用 ----
BENJI_HINT = ("本紀", "本纪", "帝紀", "帝纪", "世紀", "世纪")


def is_benji(chapter_title: str) -> bool:
    t = (chapter_title or "").replace("　", "")
    return any(h in t for h in BENJI_HINT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    # ---------- 1) 新增 dynasty 行 ----------
    print("=" * 70)
    print("新增朝代节点")
    print("=" * 70)
    new_rows = [
        # dynasty_id, name, order_no, year_start, year_end
        ("qin", "秦", 2, -221, -206),
        ("song", "宋", 10, 960, 1279),
        ("liao", "辽", 11, 907, 1125),
        ("jurchen", "金", 12, 1115, 1234),
    ]
    for did, name, order, ys, ye in new_rows:
        exist = con.execute("SELECT name, order_no FROM dynasty WHERE dynasty_id=?", (did,)).fetchone()
        if exist:
            print(f"  {did:8s} 已存在 → {exist['name']}（order {exist['order_no']}）")
        else:
            print(f"  {did:8s} 新增 {name}  order={order}  {ys}~{ye}")

    # ---------- 2) 重排 order_no ----------
    print()
    print("  order_no 重排（插入 liao/jin 后各朝顺延）：")

    # ---------- 3) 给 source 打标 ----------
    print()
    print("=" * 70)
    print("source → dynasty 重标")
    print("=" * 70)
    updates = []   # (source_id, old, new)
    for r in con.execute("SELECT source_id, book, chapter_no, chapter_title, dynasty_id FROM source"):
        book, cn, ct, old = r["book"], r["chapter_no"], r["chapter_title"], r["dynasty_id"]
        if book == "史记":
            new = None
            for lo, hi, dy in SJ_RANGE:
                if lo <= cn <= hi:
                    new = dy
                    break
            new = new or "pre-qin"
        elif book == "资治通鉴":
            new = None
        else:
            new = BOOK_DYNASTY.get(book)
            # 本纪卷沿用书级归属即可（本纪只记一朝）
        if new != old:
            updates.append((r["source_id"], old, new))

    from collections import Counter
    print("  变更分布：")
    for (old, new), n in Counter((o, n) for _, o, n in updates).most_common():
        print(f"    {str(old):20s} → {str(new):20s} {n:5d} 卷")

    # 按书看变更
    print()
    print("  各书变更数：")
    per_book = Counter()
    for sid, old, new in updates:
        b = con.execute("SELECT book FROM source WHERE source_id=?", (sid,)).fetchone()["book"]
        per_book[b] += 1
    for b, n in per_book.most_common():
        print(f"    {b:10s} {n:5d} 卷")

    # ---------- 4) 人物朝代重算预览 ----------
    print()
    print("=" * 70)
    print("人物朝代重算预览（用新 source 标）")
    print("=" * 70)
    newmap = {}
    for r in con.execute("SELECT source_id, book, chapter_no, dynasty_id FROM source"):
        newmap[r["source_id"]] = r["dynasty_id"]
    for sid, old, new in updates:
        newmap[sid] = new

    votes = {}
    for r in con.execute("""
        SELECT cl.subject_id sid, s.source_id src, COUNT(*) n
          FROM claim cl JOIN source s ON s.source_id = cl.source_id
         WHERE cl.subject_type = 'person' GROUP BY cl.subject_id, s.source_id"""):
        dy = newmap.get(r["src"])
        if dy:
            votes.setdefault(r["sid"], {})
            votes[r["sid"]][dy] = votes[r["sid"]].get(dy, 0) + r["n"]
    for r in con.execute("""
        SELECT cl.object_id oid, s.source_id src, COUNT(*) n
          FROM claim cl JOIN source s ON s.source_id = cl.source_id
         WHERE cl.object_type = 'person' GROUP BY cl.object_id, s.source_id"""):
        dy = newmap.get(r["src"])
        if dy:
            votes.setdefault(r["oid"], {})
            votes[r["oid"]][dy] = votes[r["oid"]].get(dy, 0) + r["n"]
    for r in con.execute("""
        SELECT m.entity_id eid, s.source_id src, COUNT(*) n
          FROM mention m
          JOIN passage ps ON ps.passage_id = m.passage_id
          JOIN source  s  ON s.source_id = ps.source_id
         WHERE m.entity_type = 'person' GROUP BY m.entity_id, s.source_id"""):
        dy = newmap.get(r["src"])
        if dy:
            votes.setdefault(r["eid"], {})
            votes[r["eid"]][dy] = votes[r["eid"]].get(dy, 0) + r["n"]

    dist = Counter()
    for tally in votes.values():
        dist[max(tally.items(), key=lambda kv: (kv[1], kv[0]))[0]] += 1
    print("  新分布：")
    for dy, n in dist.most_common():
        print(f"    {dy:20s} {n:6d} 人")
    print(f"    （合计 {sum(dist.values())} / {con.execute('SELECT COUNT(*) FROM person').fetchone()[0]}）")

    if not args.apply:
        print()
        print("（dry-run，未写库。加 --apply 执行）")
        return

    # ---------- 写库 ----------
    cur = con.cursor()
    # dynasty 表：更新 song 名称，插入 liao/jin，重排 order_no
    cur.execute("UPDATE dynasty SET name='宋', year_start=960, year_end=1279 WHERE dynasty_id='song'")
    for did, name, order, ys, ye in new_rows:
        if did in ("qin", "song", "jin"):
            continue
        cur.execute("INSERT OR REPLACE INTO dynasty(dynasty_id,name,order_no,year_start,year_end)"
                    " VALUES(?,?,?,?,?)", (did, name, order, ys, ye))
    # 重排 order_no
    order_map = [
        ("pre-qin", 1), ("qin", 2), ("han", 3), ("three-kingdoms", 4), ("jin", 5),
        ("northern-southern", 6), ("sui", 7), ("tang", 8), ("five-dynasties", 9),
        ("song", 10), ("liao", 11), ("jurchen", 12), ("yuan", 13),
        ("ming", 14), ("qing", 15),
    ]
    for did, o in order_map:
        cur.execute("UPDATE dynasty SET order_no=? WHERE dynasty_id=?", (o, did))

    # source 重标
    for sid, old, new in updates:
        cur.execute("UPDATE source SET dynasty_id=? WHERE source_id=?", (new, sid))

    con.commit()

    # 重算人物朝代
    import subprocess
    print()
    print("重算 person.dynasty_id …")
    con.close()
    subprocess.run([sys.executable, str(Path(__file__).parent / "build_dynasty.py"), "--apply"],
                   check=True)
    print("\n写库完成。")


if __name__ == "__main__":
    main()
