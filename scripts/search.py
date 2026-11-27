#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""图库检索与人物档案（命令行版）

    python scripts/search.py kw 鸿门宴           # 原文检索（任意长度，2 字自动降级 LIKE）
    python scripts/search.py person 项羽          # 人物档案：别名、性格/三观聚合、代表原文
    python scripts/search.py rel 项羽             # 关系网：谁和谁什么关系
    python scripts/search.py event 巨鹿           # 事件检索
    python scripts/search.py stats                # 全库规模

检索说明：索引建在简体镜像上，输入繁体也能查（自动转简体）。
>=3 字走 FTS trigram（子串匹配），1-2 字走 LIKE
——unicode61 对中文整句只有一个 token，搜「项羽」只中 6 条，是坏索引的表现。
"""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

try:
    from opencc import OpenCC
    _cc = OpenCC("t2s")
    t2s = _cc.convert
except ImportError:
    t2s = lambda s: s

ROOT = Path(__file__).resolve().parent.parent
# 抽取运行时数据库被独占，可用 HISTORY_DB 指向副本查询
DB = Path(os.environ.get("HISTORY_DB", ROOT / "db" / "history.db"))


def conn():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def snippet(text, kw, width=34):
    i = text.find(kw)
    if i < 0:
        return text[:width * 2]
    a, b = max(0, i - width), min(len(text), i + len(kw) + width)
    return ("…" if a else "") + text[a:i] + f"【{kw}】" + text[i + len(kw):b] + ("…" if b < len(text) else "")


def cmd_kw(kw, limit):
    c = conn()
    q = t2s(kw)
    if len(q) >= 3:
        sql = """SELECT p.passage_id, p.text_s, s.book, s.chapter_title
                 FROM passage_fts f JOIN passage p ON p.rowid=f.rowid
                 JOIN source s ON s.source_id=p.source_id
                 WHERE passage_fts MATCH ? LIMIT ?"""
        rows = c.execute(sql, (f'"{q}"', limit)).fetchall()
        how = "FTS trigram"
    else:
        sql = """SELECT p.passage_id, p.text_s, s.book, s.chapter_title
                 FROM passage p JOIN source s ON s.source_id=p.source_id
                 WHERE p.text_s LIKE ? LIMIT ?"""
        rows = c.execute(sql, (f"%{q}%", limit)).fetchall()
        how = "LIKE"
    total = c.execute("SELECT count(*) FROM passage WHERE text_s LIKE ?", (f"%{q}%",)).fetchone()[0]
    print(f"「{kw}」共 {total:,} 段命中，显示前 {len(rows)} 条（{how}）\n")
    for r in rows:
        print(f"  {r['book']}·{r['chapter_title']}  [{r['passage_id']}]")
        print(f"    {snippet(r['text_s'], q)}")
    c.close()


def find_person(c, name):
    """按规范名或别名找人；优先规范名精确匹配"""
    key = t2s(name.strip())
    r = c.execute("SELECT * FROM person WHERE person_id=?", ("per-" + key,)).fetchone()
    if r:
        return r
    for row in c.execute("SELECT * FROM person"):
        if any(t2s(a) == key for a in json.loads(row["aliases"] or "[]")):
            return row
    return None


def cmd_person(name, detail):
    c = conn()
    p = find_person(c, name)
    if not p:
        print(f"未找到人物「{name}」。可能尚未抽取，或用了表字（试试 search.py kw {name}）")
        return
    pid = p["person_id"]
    aliases = [a for a in json.loads(p["aliases"] or "[]") if a != p["canonical_name"]]
    srcs = c.execute("""SELECT s.book, s.chapter_title, count(*) n
                        FROM mention m JOIN passage pa ON pa.passage_id=m.passage_id
                        JOIN source s ON s.source_id=pa.source_id
                        WHERE m.entity_id=? GROUP BY pa.source_id ORDER BY n DESC""",
                     (pid,)).fetchall()
    print(f"══ {p['canonical_name']} ══")
    if aliases:
        print(f"别名：{'、'.join(aliases[:12])}")
    if p["identity"]:
        print(f"身份：{p['identity']}")
    if p["birth_raw"] or p["death_raw"]:
        print(f"生卒原文：{p['birth_raw'] or '?'} — {p['death_raw'] or '?'}")
    print(f"出现于 {len(srcs)} 篇：" + "、".join(f"{s['book']}·{s['chapter_title']}" for s in srcs[:5]))

    rows = c.execute("""SELECT predicate, object_value, strength, quote, stance, passage_id
                        FROM claim WHERE subject_id=? ORDER BY predicate""", (pid,)).fetchall()
    if not rows:
        print("\n（暂无带证据的特质记录）")
        return
    agg = {}
    for r in rows:
        agg.setdefault(r["predicate"].split(".")[0], []).append(r)
    print(f"\n── 特质汇总（共 {len(rows)} 条，每条都带原文）")
    for dim in ["性格", "三观", "能力", "关系", "官职"]:
        if dim not in agg:
            continue
        items = agg[dim]
        avg = sum(r["strength"] or 0 for r in items) / len(items)
        print(f"  {dim}  {len(items)} 条  平均强度 {avg:+.2f}")
        for r in items[:detail]:
            print(f"    · {r['object_value']}")
            print(f"      「{r['quote'][:52]}」 {r['stance']} → {r['passage_id']}")
    c.close()


def cmd_rel(name):
    c = conn()
    p = find_person(c, name)
    if not p:
        print(f"未找到人物「{name}」")
        return
    pid = p["person_id"]
    rows = c.execute("""SELECT r.rel_type, r.weight, cl.quote,
                        p1.canonical_name a, p2.canonical_name b
                        FROM relation r
                        JOIN person p1 ON p1.person_id=r.from_id
                        JOIN person p2 ON p2.person_id=r.to_id
                        LEFT JOIN claim cl ON cl.claim_id=r.claim_id
                        WHERE r.from_id=? OR r.to_id=?""", (pid, pid)).fetchall()
    print(f"══ {p['canonical_name']} 的关系网（{len(rows)} 条）══\n")
    out = {}
    for r in rows:
        other = r["b"] if r["a"] == p["canonical_name"] else r["a"]
        out.setdefault(r["rel_type"], []).append((other, r["quote"] or ""))
    for k, vs in out.items():
        names = sorted({v[0] for v in vs})
        print(f"  {k}：{'、'.join(names[:14])}")
        if vs and vs[0][1]:
            print(f"    证据「{vs[0][1][:46]}」")
    c.close()


def cmd_event(kw):
    c = conn()
    rows = c.execute("""SELECT e.name, e.event_type, e.time_raw, e.place_id,
                        count(m.mention_id) n
                        FROM event e LEFT JOIN mention m
                          ON m.entity_id=e.event_id AND m.entity_type='event'
                        WHERE e.name LIKE ? GROUP BY e.event_id
                        ORDER BY n DESC LIMIT 15""", (f"%{t2s(kw)}%",)).fetchall()
    print(f"「{kw}」相关事件 {len(rows)} 条\n")
    for r in rows:
        print(f"  {r['name']}  [{r['event_type'] or '?'}]  时间：{r['time_raw'] or '未载'}  出现 {r['n']} 段")
    c.close()


def cmd_stats():
    c = conn()
    q = lambda s: c.execute(s).fetchone()[0]
    print(f"篇目 {q('SELECT count(*) FROM source'):,}  |  段落 {q('SELECT count(*) FROM passage'):,}  "
          f"|  字数 {q('SELECT sum(length(text)) FROM passage'):,}")
    print(f"人物 {q('SELECT count(*) FROM person'):,}  |  事件 {q('SELECT count(*) FROM event'):,}  "
          f"|  地点 {q('SELECT count(*) FROM place'):,}")
    print(f"claim {q('SELECT count(*) FROM claim'):,}  |  关系边 {q('SELECT count(*) FROM relation'):,}  "
          f"|  原文锚点 {q('SELECT count(*) FROM mention'):,}")
    print(f"已抽取篇目 {q('SELECT count(DISTINCT source_id) FROM extraction_run WHERE finished_at IS NOT NULL')}")
    print("\n特质维度分布：")
    for r in c.execute("""SELECT predicate, count(*) n FROM claim
                          GROUP BY predicate ORDER BY n DESC LIMIT 12"""):
        print(f"  {r['predicate']:<12}{r['n']:,}")
    c.close()


def main():
    ap = argparse.ArgumentParser(description="历史图库检索")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s1 = sub.add_parser("kw"); s1.add_argument("word"); s1.add_argument("--limit", type=int, default=8)
    s2 = sub.add_parser("person"); s2.add_argument("name"); s2.add_argument("--detail", type=int, default=4)
    s3 = sub.add_parser("rel"); s3.add_argument("name")
    s4 = sub.add_parser("event"); s4.add_argument("word")
    sub.add_parser("stats")
    a = ap.parse_args()
    {"kw": lambda: cmd_kw(a.word, a.limit),
     "person": lambda: cmd_person(a.name, a.detail),
     "rel": lambda: cmd_rel(a.name),
     "event": lambda: cmd_event(a.word),
     "stats": cmd_stats}[a.cmd]()


if __name__ == "__main__":
    main()
