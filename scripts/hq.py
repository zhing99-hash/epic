#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""hq —— 二十五史知识库查询命令行（read-only）

    python scripts/hq.py stats                          # 全库统计
    python scripts/hq.py stats --book 明史                # 单书统计
    python scripts/hq.py person 张居正                    # 人物卡：身份 + 事迹时间线 + 关系
    python scripts/hq.py person 张居正 --limit 0           # 不限条数
    python scripts/hq.py place 武昌                       # 地点相关事迹
    python scripts/hq.py event 武昌新軍變                   # 事件
    python scripts/hq.py claim 铁路国有 --book 清史稿        # 按关键词/谓词搜 claim
    python scripts/hq.py search 馬關條約                   # 原文全文检索（trigram）
    python scripts/hq.py passage 清史稿-026-p0043          # 单段原文 + 该段全部抽取结果
    python scripts/hq.py rel 李鸿章                        # 人物关系边
    python scripts/hq.py qc                               # 质量校验报告
    python scripts/hq.py sql "select ..."                 # 只读 SQL 直通

统一开关： --json 输出 JSON；--full 不截断引文；--limit N 控制条数（默认 20）
数据库只读打开，不会污染 history.db。
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

TRUNC = 58

# 库存的是简体人名 + 繁体原文引文，查询词必须两路都试
try:
    import opencc
    _T2S = opencc.OpenCC("t2s").convert
    _S2T = opencc.OpenCC("s2t").convert
except Exception:                                    # 没装 opencc 时退化为原样
    _T2S = _S2T = lambda s: s


def variants(kw):
    out = []
    for v in (kw, _T2S(kw), _S2T(kw)):
        if v and v not in out:
            out.append(v)
    return out


def or_like(cols, vals):
    """(a like ? or b like ?) 组合，返回 (sql片段, 参数)"""
    parts, params = [], []
    for c in cols:
        for v in vals:
            parts.append(f"{c} like ?")
            params.append("%" + v + "%")
    return "(" + " or ".join(parts) + ")", params


# ---------------- 基础 ----------------

def connect():
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def cut(s, n=TRUNC, full=False):
    if s is None:
        return ""
    s = " ".join(str(s).split())
    return s if full or len(s) <= n else s[: n - 1] + "…"


def table(rows, headers, widths, limit=None):
    """极简等宽表。中文按 2 字宽对齐。"""
    def w(s):
        return sum(2 if ord(c) > 127 else 1 for c in str(s))
    def pad(s, width):
        s = str(s)
        cur = w(s)
        if cur > width:
            while w(s) > width - 1:
                s = s[:-1]
            s += "…"
            cur = w(s)
        return s + " " * max(0, width - cur)

    print("  " + "  ".join(pad(h, x) for h, x in zip(headers, widths)))
    print("  " + "  ".join("-" * x for x in widths))
    shown = rows if limit in (None, 0) else rows[:limit]
    for r in shown:
        print("  " + "  ".join(pad(v, x) for v, x in zip(r, widths)))
    if limit and len(rows) > limit:
        print(f"  ... 另有 {len(rows)-limit} 条，--limit 0 可全看")


def dump_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


# ---------------- 人物 ----------------

def find_person(con, name):
    """精确 → 前缀 → 包含 → 别名，逐级放宽；每个层级都同时试简/繁两种写法。
    走 v_person：它把 canonical_name 里的消歧括号拆成了 name_clean + qualifier。"""
    vs = variants(name)
    exact = " or ".join(["canonical_name = ?"] * len(vs))
    prefix = " or ".join(["canonical_name like ?"] * len(vs))
    contains, cparams = or_like(["canonical_name"], vs)
    alias, aparams = or_like(["aliases"], vs)
    for sql, params in [
        (f"select * from v_person where {exact}", vs),
        (f"select * from v_person where {prefix} order by n_claim desc limit 20",
         [v + "%" for v in vs]),
        (f"select * from v_person where {contains} order by n_claim desc limit 20", cparams),
        (f"select * from v_person where {alias} order by n_claim desc limit 20", aparams),
    ]:
        rows = con.execute(sql, params).fetchall()
        if len(rows) == 1:
            return rows[0], []
        if len(rows) > 1:
            hit = [r for r in rows if r["canonical_name"] in vs]
            if len(hit) == 1:
                return hit[0], []
            return None, rows
    return None, []


def cmd_person(con, args):
    p, cands = find_person(con, args.name)
    if p is None and cands:
        print(f"「{args.name}」有 {len(cands)} 个候选：")
        table([(r["name_clean"], r["qualifier"] or "-", r["identity"] or "-",
                r["dynasty_name"] or "-", r["n_claim"])
               for r in cands], ("姓名", "限定语", "身份", "朝代", "事迹"), (12, 20, 30, 8, 6))
        return
    if p is None:
        print(f"未找到人物：{args.name}")
        return

    base = con.execute("""
        select count(distinct source_id) n_src,
               sum(case when stance='文引证' then 1 else 0 end) n_quote
        from claim where subject_id = ?""", (p["person_id"],)).fetchone()

    info = {
        "person_id": p["person_id"],
        "姓名": p["name_clean"],
        "限定语": p["qualifier"],
        "身份": p["identity"],
        "别名": json.loads(p["aliases"] or "[]"),
        "生": p["birth_raw"], "卒": p["death_raw"],
        "朝代": p["dynasty_name"],
        "claim总数": p["n_claim"],
        "涉及卷数": base["n_src"],
        "文引证": base["n_quote"] or 0,
    }
    if args.json:
        claims = [dict(r) for r in con.execute("""
            select source_id, chapter_title, seq, predicate, object_value, stance, quote
            from v_person_claims where person_id = ?
            order by source_id, seq""", (p["person_id"],))]
        info["claims"] = claims
        info["relations"] = [dict(r) for r in con.execute("""
            select rel_type, from_name, to_name, quote, evidence_type
            from v_relation_evidence
            where from_id = ? or to_id = ?""", (p["person_id"], p["person_id"]))]
        dump_json(info)
        return

    title = f"\n【{info['姓名']}】{info['身份'] or '（无身份记录）'}"
    if info["限定语"]:
        title += f"   〔消歧限定：{info['限定语']}〕"
    print(title)
    if info["别名"]:
        print(f"  别名：{'、'.join(info['别名'])}")
    if info["生"] or info["卒"]:
        print(f"  生卒：{info['生'] or '?'} — {info['卒'] or '?'}")
    print(f"  朝代：{info['朝代'] or '-'}   事迹 {info['claim总数']} 条 / 见 {info['涉及卷数']} 卷"
          f" / 其中原始引文 {info['文引证']} 条")

    rows = con.execute("""
        select source_id, chapter_title, predicate, object_value, quote, stance
        from v_person_claims where person_id = ? order by source_id, seq""",
        (p["person_id"],)).fetchall()
    if rows:
        print("\n  事迹（按书卷序）：")
        table([(r["source_id"].replace("清史稿", "清史稿"), r["predicate"], cut(r["object_value"]),
                cut(r["quote"], 40, args.full), "引" if r["stance"] == "文引证" else "")
               for r in rows],
              ("出处", "谓词", "结果", "原文", ""), (14, 16, 20, 44, 2), args.limit)

    rels = con.execute("""
        select rel_type, from_name, to_name, quote, evidence_type from v_relation_evidence
        where from_id = ? or to_id = ?""", (p["person_id"], p["person_id"])).fetchall()
    if rels:
        nq = sum(1 for r in rels if r["evidence_type"] == "quote")
        nc = len(rels) - nq
        print(f"\n  关系（引文实证 {nq} / 语境推定 {nc}）：")
        table([(r["rel_type"].replace("关系.", ""), r["from_name"], r["to_name"],
                "实证" if r["evidence_type"] == "quote" else "推定",
                cut(r["quote"], 36))
               for r in rels], ("类型", "从", "到", "证据", "原文"), (8, 12, 12, 4, 40), args.limit)


# ---------------- 地名 / 事件 ----------------

def cmd_place(con, args):
    cond, params = or_like(["name"], variants(args.name))
    rows = con.execute(f"select * from place where {cond} limit 20", params).fetchall()
    if not rows:
        print(f"未找到地点：{args.name}")
        return
    if args.json:
        dump_json([dict(r) for r in rows])
        return
    table([(r["place_id"], r["name"], r["name_modern"] or "-", r["admin_region"] or "-")
           for r in rows], ("ID", "地名", "今地", "行政区"), (16, 10, 14, 12))

    pid = rows[0]["place_id"]
    cl = con.execute("""
        select source_id, chapter_title, subject_name, predicate, object_value, quote
        from v_place_claims where place_id = ? order by source_id, passage_id""", (pid,)).fetchall()
    print(f"\n  {rows[0]['name']} 相关事迹 {len(cl)} 条：")
    table([(r["source_id"], r["subject_name"], r["predicate"], cut(r["quote"], 40))
           for r in cl], ("出处", "人物", "谓词", "原文"), (14, 12, 16, 44), args.limit)


def cmd_event(con, args):
    cond, params = or_like(["name"], variants(args.name))
    rows = con.execute(f"select * from event where {cond} limit 30", params).fetchall()
    if not rows:
        print(f"未找到事件：{args.name}")
        return
    if args.json:
        dump_json([dict(r) for r in rows])
        return
    table([(r["event_id"][:18], r["name"], r["time_raw"] or "-", r["year_start"] or "-",
            cut(r["summary"], 34))
           for r in rows], ("ID", "事件", "原文纪年", "年", "摘要"), (20, 22, 16, 6, 36), args.limit)


def cmd_rel(con, args):
    p, cands = find_person(con, args.name)
    if p is None:
        print(f"未找到人物：{args.name}")
        return
    rows = con.execute("""
        select rel_type, from_name, to_name, source_id, quote, evidence_type
        from v_relation_evidence
        where from_id = ? or to_id = ? order by rel_type""", (p["person_id"], p["person_id"])).fetchall()
    nq = sum(1 for r in rows if r["evidence_type"] == "quote")
    print(f"\n【{p['canonical_name']}】关系边 {len(rows)} 条（引文实证 {nq} / 语境推定 {len(rows)-nq}）")
    table([(r["rel_type"].replace("关系.", ""), r["from_name"], "→", r["to_name"],
            "实证" if r["evidence_type"] == "quote" else "推定",
            r["source_id"], cut(r["quote"], 30))
           for r in rows], ("类型", "从", "", "到", "证据", "出处", "原文"), (8, 12, 2, 12, 4, 12, 34), args.limit)


# ---------------- claim 检索 ----------------

def cmd_claim(con, args):
    where, params = [], []
    if args.keyword:
        cond, p = or_like(["predicate", "object_value", "quote"], variants(args.keyword))
        where.append(cond)
        params += p
    if args.book:
        where.append("book = ?")
        params.append(args.book)
    if args.predicate:
        where.append("predicate like ?")
        params.append(args.predicate + "%")
    if args.source:
        where.append("source_id = ?")
        params.append(args.source)
    if args.stance:
        where.append("stance = ?")
        params.append(args.stance)
    if not where:
        print("请至少给一个筛选条件（关键词 / --book / --predicate / --source / --stance）")
        return
    sql = ("select claim_id, source_id, subject_name, predicate, object_value, quote, stance "
           "from v_claim where " + " and ".join(where) + " order by source_id, passage_id")
    rows = con.execute(sql, params).fetchall()
    if args.json:
        dump_json([dict(r) for r in rows])
        return
    print(f"命中 {len(rows)} 条")
    table([(r["source_id"], r["subject_name"], r["predicate"], cut(r["object_value"], 18),
            cut(r["quote"], 40, args.full), "引" if r["stance"] == "文引证" else "")
           for r in rows], ("出处", "主体", "谓词", "结果", "原文", ""),
          (13, 11, 15, 19, 42, 2), args.limit)


def cmd_search(con, args):
    """原文检索：≥3 字走 trigram FTS（快），2 字回退 LIKE（全表扫但可接受）；
    查询词同时试简/繁两路，因为 text_s 是简体、原文是繁体。"""
    kw = args.keyword
    seen, rows = set(), []
    for v in variants(kw):
        if len(v) >= 3:
            sql = """select p.passage_id, p.source_id, s.book, s.chapter_title, p.seq,
                            snippet(passage_fts, 0, '【', '】', '…', 18) snip
                     from passage_fts f join passage p on p.rowid = f.rowid
                     join source s on s.source_id = p.source_id
                     where passage_fts match ? order by p.source_id, p.seq"""
            try:
                got = con.execute(sql, ('"%s"' % v,)).fetchall()
            except sqlite3.OperationalError:
                got = []
        else:
            got = []
        if not got and len(v) >= 2:
            got = con.execute("""select p.passage_id, p.source_id, s.book, s.chapter_title, p.seq,
                                        substr(p.text_s, max(1, instr(p.text_s, ?)-14), 64) snip
                                 from passage p join source s on s.source_id = p.source_id
                                 where p.text_s like ? order by p.source_id, p.seq""",
                              (v, "%" + v + "%")).fetchall()
        for r in got:
            if r["passage_id"] in seen:
                continue
            seen.add(r["passage_id"])
            rows.append(r)
    if not rows:
        print(f"未检索到「{kw}」（原文检索按简繁两路各试一次）")
        return
    if args.json:
        dump_json([dict(r) for r in rows])
        return
    print(f"命中 {len(rows)} 段")
    table([(r["passage_id"], r["book"], cut(r["chapter_title"], 16), cut(r["snip"], 62))
           for r in rows], ("段落", "书", "篇目", "原文片段"), (22, 8, 18, 64), args.limit)


def cmd_passage(con, args):
    row = con.execute("""select p.*, s.book, s.chapter_title, s.volume_label
                         from passage p join source s on s.source_id = p.source_id
                         where p.passage_id = ?""", (args.pid,)).fetchone()
    if not row:
        print(f"未找到段落：{args.pid}")
        return
    cs = con.execute("""select claim_id, subject_name, predicate, object_value, stance, quote
                        from v_claim where passage_id = ?""", (args.pid,)).fetchall()
    es = con.execute("""select e.name, e.time_raw, m.surface from mention m
                        join event e on e.event_id = m.entity_id
                        where m.passage_id = ? and m.entity_type='event'""", (args.pid,)).fetchall()
    ps = con.execute("""select pl.name, m.surface from mention m
                        join place pl on pl.place_id = m.entity_id
                        where m.passage_id = ? and m.entity_type='place'""", (args.pid,)).fetchall()
    if args.json:
        dump_json({"passage": dict(row), "claims": [dict(r) for r in cs],
                   "events": [dict(r) for r in es], "places": [dict(r) for r in ps]})
        return
    print(f"\n【{row['passage_id']}】{row['book']}·{row['chapter_title']}  seq={row['seq']}")
    print("-" * 70)
    print(row["text"])
    print("-" * 70)
    print(f"claim {len(cs)} 条 / 事件 {len(es)} 个 / 地名 {len(ps)} 个")
    if cs:
        table([(r["subject_name"], r["predicate"], cut(r["object_value"], 20),
                cut(r["quote"], 44, args.full), "引" if r["stance"] == "文引证" else "")
               for r in cs], ("主体", "谓词", "结果", "引文", ""), (12, 16, 22, 46, 2), 0)
    if es:
        print("\n  事件登记：" + "；".join(e["name"] for e in es))
    if ps:
        print("  地名：" + "、".join(sorted({x["name"] for x in ps})))


# ---------------- 统计 / 质检 ----------------

def cmd_stats(con, args):
    if args.book:
        r = con.execute("select * from v_stats_book where book = ?", (args.book,)).fetchone()
        if not r:
            print("无此书：", args.book)
            return
        if args.json:
            dump_json(dict(r)); return
        print(f"\n【{args.book}】")
        print(f"  卷数 {r['n_source']}   段落 {r['n_passage']:,}   字数 {r['n_char']:,}")
        print(f"  claim {r['n_claim']:,}   涉及人物 {r['n_person']:,}   文引证 {r['n_quote_claim']:,}")
        ch = con.execute("""select source_id, chapter_title, n_passage, n_claim, n_person, n_quote_claim
                            from v_stats_chapter where book = ? order by chapter_no""",
                         (args.book,)).fetchall()
        print()
        table([(c["source_id"], cut(c["chapter_title"], 20), c["n_passage"], c["n_claim"],
                c["n_person"], c["n_quote_claim"]) for c in ch],
              ("卷", "篇目", "段", "claim", "人物", "文引证"), (14, 22, 5, 7, 6, 6), args.limit)
        return

    rows = con.execute("select * from v_stats_book order by n_claim desc").fetchall()
    if args.json:
        dump_json([dict(r) for r in rows]); return
    print("\n全书库规模：")
    table([(r["book"], r["n_source"], f"{r['n_passage']:,}", f"{r['n_char']:,}",
            f"{r['n_claim']:,}", f"{r['n_person']:,}", r["n_quote_claim"])
           for r in rows], ("书", "卷", "段", "字数", "claim", "人物", "文引证"),
          (12, 5, 9, 11, 9, 8, 7), args.limit)
    st = con.execute("select * from v_stats_stance").fetchall()
    print("\nstance 分布：")
    table([(r["stance"], f"{r['n']:,}", f"{r['pct']}%") for r in st],
          ("标签", "条数", "占比"), (12, 10, 7), 0)


def cmd_qc(con, args):
    checks = [
        ("v_qc_orphan_subject", "主语指向不存在的人物"),
        ("v_qc_orphan_object", "宾语指向不存在的人物"),
        ("v_qc_short_quote", "引文短于 4 字"),
        ("v_qc_empty_identity", "人物无身份"),
        ("v_qc_dup_claim", "同主语同谓词同引文重复"),
        ("v_qc_passage_no_claim", "既无 claim 也无事件的段"),
        ("v_qc_long_predicate", "谓词超过 14 字"),
        ("v_qc_bad_rel_type", "关系类型非规范"),
    ]
    total = con.execute("select count(*) from claim").fetchone()[0]
    out = {}
    print(f"\n质量校验（claim 总量 {total:,}）")
    for v, label in checks:
        n = con.execute(f"select count(*) from {v}").fetchone()[0]
        out[v] = n
        print(f"  {label:<26} {n:>7}")
    low = con.execute("""select source_id, chapter_title, n_passage, n_covered, pct
                         from v_qc_chapter_coverage where pct < 90
                         order by (n_passage-n_covered) desc""").fetchall()
    print(f"\n  覆盖率 <90% 的卷：{len(low)}")
    table([(r["source_id"], cut(r["chapter_title"], 20), f"{r['n_covered']}/{r['n_passage']}",
            f"{r['pct']}%") for r in low],
          ("卷", "篇目", "覆盖", "比例"), (14, 22, 9, 7), args.limit)
    if args.json:
        dump_json(out)


def cmd_sql(con, args):
    q = args.query.strip()
    if not q.lower().startswith(("select", "with", "explain", "pragma")):
        print("只允许只读查询（select / with / explain / pragma）")
        return
    try:
        cur = con.execute(q)
    except sqlite3.Error as e:
        print("SQL 错误：", e)
        return
    rows = cur.fetchall()
    if not rows:
        print("（无结果）")
        return
    if args.json:
        dump_json([dict(r) for r in rows])
        return
    headers = rows[0].keys()
    widths = []
    for h in headers:
        m = max([len(str(h))] + [sum(2 if ord(ch) > 127 else 1 for ch in str(r[h] or "")) for r in rows])
        widths.append(min(m, 46))
    table([tuple(r[h] for h in headers) for r in rows], headers, widths, args.limit)


# ---------------- 入口 ----------------

def main():
    # 子解析器会用自己的默认值覆盖父命名空间，所以三个通用开关要在子命令前后都能用：
    # 先预扫一遍拿到「写在子命令之前」的那份，解析完再合并。
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--json", action="store_true")
    pre.add_argument("--full", action="store_true")
    pre.add_argument("--limit", type=int)
    pre_args, _ = pre.parse_known_args()

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="JSON 输出")
    common.add_argument("--full", action="store_true", help="引文不截断")
    common.add_argument("--limit", type=int, default=20, help="条数上限，0 为不限（默认 20）")

    ap = argparse.ArgumentParser(prog="hq", description="二十五史知识库查询", parents=[common])
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name, fn in [("person", cmd_person), ("place", cmd_place),
                     ("event", cmd_event), ("rel", cmd_rel)]:
        s = sub.add_parser(name, parents=[common])
        s.add_argument("name")
        s.set_defaults(func=fn)

    s = sub.add_parser("claim", parents=[common])
    s.add_argument("keyword", nargs="?")
    s.add_argument("--book"); s.add_argument("--source")
    s.add_argument("--predicate"); s.add_argument("--stance")
    s.set_defaults(func=cmd_claim)

    s = sub.add_parser("search", parents=[common]); s.add_argument("keyword")
    s.set_defaults(func=cmd_search)
    s = sub.add_parser("passage", parents=[common]); s.add_argument("pid")
    s.set_defaults(func=cmd_passage)
    s = sub.add_parser("stats", parents=[common]); s.add_argument("--book")
    s.set_defaults(func=cmd_stats)
    s = sub.add_parser("qc", parents=[common]); s.set_defaults(func=cmd_qc)
    s = sub.add_parser("sql", parents=[common]); s.add_argument("query")
    s.set_defaults(func=cmd_sql)

    args = ap.parse_args()
    if pre_args.json:
        args.json = True
    if pre_args.full:
        args.full = True
    if pre_args.limit is not None:
        args.limit = pre_args.limit
    con = connect()
    try:
        args.func(con, args)
    finally:
        con.close()


if __name__ == "__main__":
    main()
