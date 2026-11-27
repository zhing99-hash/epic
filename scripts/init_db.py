#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""语料入库：原始文本 -> SQLite

用法：
    python scripts/init_db.py                 # 全量重建
    python scripts/init_db.py --keep          # 保留已有数据，只补新书
    python scripts/init_db.py --keep --skip-existing   # 只导入库里还没有的篇目（最快）

--skip-existing 的意义：采集和抽取会长时间占用数据库写锁，
重写已有 3 万段落既慢又容易和抽取撞车，只补新篇目可以把写事务压到几秒。

产物：db/history.db
"""

import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import opencc

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
META = ROOT / "data" / "meta"
DB_DIR = ROOT / "db"
DB = DB_DIR / "history.db"
SCHEMA = DB_DIR / "schema.sql"

# 不入库的书目：注释本，正文与正史重复（详由 scripts/split_commentary.py 处理注文）
SKIP_BOOKS = {"史记三家注"}

# 史料分级（historiography）：正史 / 编年 / 别史 / 杂史 / 野史 / 笔记 / 注引
# 未列出的书默认 NULL，采集新书时在此登记级别。
HISTIOGRAPHY = {
    "史记": "正史", "汉书": "正史", "后汉书": "正史", "三国志": "正史",
    "晋书": "正史", "宋书": "正史", "南齐书": "正史", "梁书": "正史",
    "陈书": "正史", "魏书": "正史", "北齐书": "正史", "周书": "正史",
    "隋书": "正史", "南史": "正史", "北史": "正史", "旧唐书": "正史",
    "新唐书": "正史", "旧五代史": "正史", "新五代史": "正史", "宋史": "正史",
    "辽史": "正史", "金史": "正史", "元史": "正史", "明史": "正史",
    "清史稿": "正史",
    "资治通鉴": "编年",
}

CC = opencc.OpenCC("t2s")


def split_passages(text: str):
    """把篇目文本切成段落，返回 [(text, is_table)]。

    表格块形如：
        [TABLE 1]
        國名\t侯功
        平陽。\t以中涓從起沛
        [/TABLE]
    表格内每行独立成段（is_table=1），供年表类结构化解析。
    """
    out, buf, in_tbl = [], [], False
    for line in text.split("\n"):
        s = line.rstrip()
        if s.startswith("[TABLE"):
            if buf:
                out.append(("\n".join(buf).strip(), 0))
                buf = []
            in_tbl = True
            continue
        if s.startswith("[/TABLE]"):
            in_tbl = False
            continue
        if in_tbl:
            if s.strip():
                out.append((s.strip(), 1))
            continue
        if not s.strip():
            if buf:
                out.append(("\n".join(buf).strip(), 0))
                buf = []
        else:
            buf.append(s)
    if buf:
        out.append(("\n".join(buf).strip(), 0))
    return [(t, k) for t, k in out if t]


def parse_period(p: str):
    """'约前2070—前221' -> (-2070, -221)"""
    nums = re.findall(r"前(\d+)|(\d{3,4})", p)
    vals = []
    for a, b in nums:
        vals.append(-int(a) if a else int(b))
    if len(vals) >= 2:
        return vals[0], vals[1]
    return (vals[0], vals[0]) if vals else (None, None)


def book_dynasty_map():
    """书名 -> 朝代 id 列表（一书可跨多个朝代）"""
    chrono = json.loads((META / "chronology.json").read_text(encoding="utf-8"))
    m = {}
    for d in chrono["dynasties"]:
        for s in d["sources"]:
            m.setdefault(s["title"], []).append(d["id"])
    return m


def build(keep: bool = False, skip_existing: bool = False):
    if DB.exists() and not keep:
        DB.unlink()
        print(f"已删除旧库 {DB.name}")

    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=60)
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))

    done_sources = set()
    if skip_existing:
        done_sources = {r[0] for r in conn.execute(
            "SELECT source_id FROM source WHERE char_count > 0")}
        print(f"库内已有 {len(done_sources)} 篇，将跳过")

    # 朝代
    chrono = json.loads((META / "chronology.json").read_text(encoding="utf-8"))
    for d in chrono["dynasties"]:
        ys, ye = parse_period(d["period"])
        conn.execute(
            "INSERT OR REPLACE INTO dynasty(dynasty_id,name,order_no,year_start,year_end) VALUES(?,?,?,?,?)",
            (d["id"], d["name"], d["order"], ys, ye))
    print(f"朝代 {len(chrono['dynasties'])} 个")

    dmap = book_dynasty_map()
    tot_src = tot_pass = tot_chars = 0

    for bdir in sorted(p for p in RAW.iterdir() if p.is_dir()):
        book = bdir.name
        # 《史记三家注》= 史记正文 + 三家注，正文与《史记》完全重复。
        # 直接入库会让 claim/mention/人物统计翻倍，故不入库；
        # 注文已由 scripts/split_commentary.py 拆到 data/raw_jz/ 单独使用。
        if book in SKIP_BOOKS:
            print(f"  跳过 {book}（注释本，正文与正史重复）")
            continue
        meta_path = bdir / "_meta.json"
        if not meta_path.exists():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        dyn_ids = dmap.get(book, [])
        dyn = dyn_ids[0] if len(dyn_ids) == 1 else (dyn_ids[0] if dyn_ids else None)

        for ch in meta["chapters"]:
            if ch.get("empty_source"):
                continue
            f = bdir / ch["file"]
            if not f.exists():
                continue
            text = f.read_text(encoding="utf-8")
            paras = split_passages(text)
            if not paras:
                continue

            sid = f"{book}-{ch['seq']:03d}"
            if sid in done_sources:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO source(source_id,book,chapter_no,chapter_title,"
                "volume_label,dynasty_id,text_path,simpl_path,char_count,historiography)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (sid, book, ch["seq"], ch["title"], None, dyn,
                 str(f.relative_to(ROOT)).replace("\\", "/"),
                 str(f.relative_to(ROOT)).replace("\\", "/").replace("raw", "raw_s", 1),
                 sum(len(p) for p, _ in paras),
                 HISTIOGRAPHY.get(book)))

            rows = []
            for i, (ptext, is_tbl) in enumerate(paras, 1):
                rows.append((f"{sid}-p{i:04d}", sid, i, ptext,
                             CC.convert(ptext), is_tbl))
            conn.executemany(
                "INSERT OR REPLACE INTO passage(passage_id,source_id,seq,text,text_s,is_table) "
                "VALUES(?,?,?,?,?,?)", rows)
            tot_src += 1
            tot_pass += len(rows)
            tot_chars += sum(len(p) for p, _ in paras)

    conn.execute("INSERT INTO passage_fts(passage_fts) VALUES('rebuild')")
    conn.commit()

    print(f"篇目 {tot_src} / 段落 {tot_pass:,} / {tot_chars:,} 字")

    # 自检
    q = lambda s: conn.execute(s).fetchone()[0]
    print("\n--- 自检 ---")
    print("source :", q("SELECT count(*) FROM source"))
    print("passage:", q("SELECT count(*) FROM passage"))
    print("表格段 :", q("SELECT count(*) FROM passage WHERE is_table=1"))
    n = q("SELECT count(*) FROM passage_fts WHERE passage_fts MATCH '項羽'")
    print("FTS 搜「項羽」(简体索引，查询繁体):", n)
    n2 = q("SELECT count(*) FROM passage_fts WHERE passage_fts MATCH '项羽'")
    print("FTS 搜「项羽」:", n2)
    sample = conn.execute(
        "SELECT passage_id, substr(text,1,40) FROM passage WHERE text_s LIKE '%鸿门%' LIMIT 3"
    ).fetchall()
    print("含「鸿门」的段落:", len(sample))
    for s in sample:
        print("   ", s[0], s[1])
    conn.close()


if __name__ == "__main__":
    build(keep="--keep" in sys.argv, skip_existing="--skip-existing" in sys.argv)
