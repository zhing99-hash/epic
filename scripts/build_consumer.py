#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""构建消费端：索引 + 可读视图 + 校验视图 + 统计视图（幂等，可反复跑）

    python scripts/build_consumer.py            # 建索引与视图，打印耗时
    python scripts/build_consumer.py --check    # 只跑校验视图，出质量报告
    python scripts/build_consumer.py --no-index # 跳过索引（已建好时快速重建视图）

设计口径：
- history.db 里的表是「抽取产物」，字段名偏机器可读（subject_id / object_value）。
  这里建一层视图，把 id 翻译成人名、把出处翻译成「书名·篇名」，供 CLI / API / 人肉查询直接用。
- 校验视图（v_qc_*）只做「可疑项列举」，不做自动修数；修不修由人看过后决定。
- 索引只加不删，全部 IF NOT EXISTS。
"""
import argparse
import sqlite3
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

INDEXES = [
    # 消费端最常按来源过滤（按书/按卷导出、分卷统计）
    ("idx_claim_source", "claim(source_id)"),
    ("idx_claim_stance", "claim(stance)"),
    ("idx_claim_predicate", "claim(predicate)"),
    # 反向查「谁做过 X」：object_id 指向人物
    ("idx_claim_object", "claim(object_type, object_id)"),
    # 同主语同谓词聚合（人物卡的时间线排序）
    ("idx_claim_subj_pred", "claim(subject_id, predicate)"),
    # 卷内顺序取段
    ("idx_passage_source_seq", "passage(source_id, seq)"),
    # 事件按地点/名称反查
    ("idx_event_place", "event(place_id)"),
    ("idx_event_name", "event(name)"),
    # 地点同名合并
    ("idx_place_name", "place(name)"),
    # 关系图按类型筛
    ("idx_rel_type", "relation(rel_type)"),
]

# ---------------- 可读视图 ----------------

VIEWS_READ = {
    # 人物卡：把「本名」与「消歧限定语」拆开。
    # 库里的 canonical_name 形如「黎元洪（第二十一混成协统领）」「张休（汉嘉）」，
    # 括号是用同名异人消歧的限定语，不是名字的一部分，也不该拆掉（拆了就合并成一个人）。
    # person.dynasty_id 已由 scripts/build_dynasty.py 写回（全库 100% 覆盖），
    # 这里直接取该字段，不再用 claim 子查询重算（那会漏掉只作宾语、
    # 或只有 mention 没有 claim 的人物）。
    "v_person": """
CREATE VIEW v_person AS
SELECT p.person_id,
       p.canonical_name,
       CASE WHEN instr(p.canonical_name, '（') > 0
            THEN substr(p.canonical_name, 1, instr(p.canonical_name, '（') - 1)
            ELSE p.canonical_name END                                AS name_clean,
       CASE WHEN instr(p.canonical_name, '（') > 0
            THEN rtrim(substr(p.canonical_name, instr(p.canonical_name, '（') + 1), '）')
            ELSE NULL END                                            AS qualifier,
       p.display_name,
       p.identity,
       p.aliases,
       p.courtesy,
       p.posthumous,
       p.birth_raw,
       p.death_raw,
       p.birth_year,
       p.death_year,
       p.native_place_id,
       p.dynasty_id,
       (SELECT d.name FROM dynasty d WHERE d.dynasty_id = p.dynasty_id)  AS dynasty_name,
       (SELECT COUNT(*) FROM claim cl WHERE cl.subject_id = p.person_id) AS n_claim
FROM person p
""",
    # 一条 claim 摊平成「谁 - 做了什么 - 原文怎么说 - 出自哪」
    "v_claim": """
CREATE VIEW v_claim AS
SELECT cl.claim_id,
       cl.subject_type,
       cl.subject_id,
       p.canonical_name            AS subject_name,
       p.identity                  AS subject_identity,
       cl.predicate,
       cl.object_type,
       cl.object_id,
       COALESCE(p2.canonical_name, cl.object_value) AS object_name,
       cl.object_value,
       cl.stance,
       cl.strength,
       cl.confidence,
       cl.quote,
       cl.passage_id,
       cl.source_id,
       s.book,
       s.chapter_no,
       s.chapter_title,
       s.volume_label,
       s.dynasty_id,
       ps.seq,
       s.book || '·' || COALESCE(s.chapter_title, '') AS from_text
FROM claim cl
LEFT JOIN person  p  ON p.person_id  = cl.subject_id
LEFT JOIN person  p2 ON p2.person_id = cl.object_id AND cl.object_type = 'person'
LEFT JOIN source  s  ON s.source_id  = cl.source_id
LEFT JOIN passage ps ON ps.passage_id = cl.passage_id
""",
    # 人物卡：一个人全部事迹，按书卷段排序
    "v_person_claims": """
CREATE VIEW v_person_claims AS
SELECT p.person_id,
       p.canonical_name,
       p.display_name,
       p.identity,
       p.aliases,
       p.birth_raw,
       p.death_raw,
       cl.claim_id,
       cl.predicate,
       cl.object_value,
       cl.stance,
       cl.quote,
       cl.source_id,
       s.book,
       s.chapter_title,
       cl.passage_id,
       ps.seq
FROM person p
JOIN claim cl ON cl.subject_id = p.person_id
LEFT JOIN source  s  ON s.source_id  = cl.source_id
LEFT JOIN passage ps ON ps.passage_id = cl.passage_id
""",
    # 地点视角：靠 mention 把「段落里出现的地名」与「该段的 claim」连起来
    "v_place_claims": """
CREATE VIEW v_place_claims AS
SELECT pl.place_id,
       pl.name           AS place_name,
       pl.name_modern,
       pl.admin_region,
       m.surface         AS mention_surface,
       cl.claim_id,
       cl.subject_id,
       p.canonical_name  AS subject_name,
       cl.predicate,
       cl.object_value,
       cl.quote,
       cl.source_id,
       s.book,
       s.chapter_title,
       cl.passage_id
FROM mention m
JOIN place pl ON pl.place_id = m.entity_id AND m.entity_type = 'place'
JOIN claim cl ON cl.passage_id = m.passage_id
LEFT JOIN person p ON p.person_id = cl.subject_id
LEFT JOIN source s ON s.source_id = cl.source_id
""",
    # 事件视角：事件名 / 原文纪年 / 出现段落 / 相关 claim
    "v_event_claims": """
CREATE VIEW v_event_claims AS
SELECT e.event_id,
       e.name            AS event_name,
       e.event_type,
       e.time_raw,
       e.year_start,
       e.place_id,
       m.surface         AS mention_surface,
       cl.claim_id,
       cl.subject_id,
       p.canonical_name  AS subject_name,
       cl.predicate,
       cl.object_value,
       cl.quote,
       cl.source_id,
       s.book,
       s.chapter_title,
       cl.passage_id
FROM mention m
JOIN event e ON e.event_id = m.entity_id AND m.entity_type = 'event'
JOIN claim cl ON cl.passage_id = m.passage_id
LEFT JOIN person p ON p.person_id = cl.subject_id
LEFT JOIN source s ON s.source_id = cl.source_id
""",
    # 人物关系边（含证据）
    # evidence_type 是一等字段，不是附注：
    #   quote   = 引文实证 —— 引文原文里直接出现两人关系表述
    #   context = 语境推定 —— 关系由「本纪纪年语境」推出（臣下在本朝皇帝纪年段内被授官/任事），
    #              引文通常不含帝王名。强度弱一级，消费端必须分开显示，否则关系网看起来比实际更密。
    "v_relation_evidence": """
CREATE VIEW v_relation_evidence AS
SELECT r.relation_id,
       r.rel_type,
       r.from_id,
       pf.canonical_name AS from_name,
       pf.dynasty_id     AS from_dynasty,
       r.to_id,
       pt.canonical_name AS to_name,
       pt.dynasty_id     AS to_dynasty,
       r.weight,
       r.evidence_type,
       r.source_id       AS rel_source_id,
       cl.quote,
       cl.source_id,
       s.book,
       s.chapter_title
FROM relation r
LEFT JOIN person pf ON pf.person_id = r.from_id
LEFT JOIN person pt ON pt.person_id = r.to_id
LEFT JOIN claim  cl ON cl.claim_id  = r.claim_id
LEFT JOIN source s  ON s.source_id  = cl.source_id
""",
}

# ---------------- 统计视图 ----------------

VIEWS_STATS = {
    "v_stats_book": """
CREATE VIEW v_stats_book AS
SELECT s.book,
       COUNT(DISTINCT s.source_id)                                  AS n_source,
       COUNT(DISTINCT ps.passage_id)                                AS n_passage,
       (SELECT COUNT(*) FROM claim cl WHERE cl.source_id IN
            (SELECT source_id FROM source WHERE book = s.book))    AS n_claim,
       (SELECT COUNT(*) FROM claim cl WHERE cl.source_id IN
            (SELECT source_id FROM source WHERE book = s.book)
              AND cl.stance = '文引证')                            AS n_quote_claim,
       (SELECT COUNT(DISTINCT cl.subject_id) FROM claim cl WHERE cl.source_id IN
            (SELECT source_id FROM source WHERE book = s.book))    AS n_person,
       (SELECT SUM(char_count) FROM source s2 WHERE s2.book = s.book) AS n_char,
       MIN(s.chapter_no)                                            AS chapter_min,
       MAX(s.chapter_no)                                            AS chapter_max
FROM source s
LEFT JOIN passage ps ON ps.source_id = s.source_id
GROUP BY s.book
""",
    "v_stats_stance": """
CREATE VIEW v_stats_stance AS
SELECT stance, COUNT(*) AS n,
       ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM claim), 2) AS pct
FROM claim GROUP BY stance ORDER BY n DESC
""",
    "v_stats_chapter": """
CREATE VIEW v_stats_chapter AS
SELECT s.source_id, s.book, s.chapter_no, s.chapter_title,
       COUNT(DISTINCT ps.passage_id)                                AS n_passage,
       (SELECT COUNT(*) FROM claim cl WHERE cl.source_id = s.source_id)        AS n_claim,
       (SELECT COUNT(DISTINCT cl.subject_id) FROM claim cl
         WHERE cl.source_id = s.source_id)                          AS n_person,
       (SELECT COUNT(*) FROM claim cl WHERE cl.source_id = s.source_id
         AND cl.stance = '文引证')                                  AS n_quote_claim,
       s.char_count
FROM source s
LEFT JOIN passage ps ON ps.source_id = s.source_id
GROUP BY s.source_id
""",
    # 朝代总览：前端首屏的朝代卡片直接读这个视图
    "v_stats_dynasty": """
CREATE VIEW v_stats_dynasty AS
SELECT d.dynasty_id,
       d.name           AS dynasty_name,
       d.order_no,
       d.year_start,
       d.year_end,
       (SELECT COUNT(*) FROM person p
         WHERE p.dynasty_id = d.dynasty_id)                          AS n_person,
       (SELECT COUNT(*) FROM person p
         WHERE p.dynasty_id = d.dynasty_id
           AND p.identity IS NOT NULL)                               AS n_identified,
       (SELECT COUNT(*) FROM claim cl JOIN source s ON s.source_id = cl.source_id
         WHERE s.dynasty_id = d.dynasty_id)                          AS n_claim,
       (SELECT COUNT(DISTINCT cl.subject_id) FROM claim cl
          JOIN source s ON s.source_id = cl.source_id
         WHERE s.dynasty_id = d.dynasty_id)                          AS n_person_with_claim,
       (SELECT COUNT(*) FROM source s
         WHERE s.dynasty_id = d.dynasty_id)                          AS n_source,
       (SELECT SUM(s.char_count) FROM source s
         WHERE s.dynasty_id = d.dynasty_id)                          AS n_char,
       (SELECT COUNT(*) FROM relation r
          JOIN person p ON p.person_id = r.from_id
         WHERE p.dynasty_id = d.dynasty_id)                          AS n_relation
FROM dynasty d
""",
}

# ---------------- 校验视图 ----------------
# 每个视图列一类可疑项；正常库里前四个应接近 0。

VIEWS_QC = {
    # 主语指向不存在的 person
    "v_qc_orphan_subject": """
CREATE VIEW v_qc_orphan_subject AS
SELECT cl.claim_id, cl.subject_type, cl.subject_id, cl.predicate, cl.source_id, cl.passage_id
FROM claim cl
LEFT JOIN person p ON p.person_id = cl.subject_id
WHERE p.person_id IS NULL
""",
    # 宾语声明为 person 但人物不存在（object_value 是自由文本时不算错）
    "v_qc_orphan_object": """
CREATE VIEW v_qc_orphan_object AS
SELECT cl.claim_id, cl.object_id, cl.object_value, cl.predicate, cl.source_id, cl.passage_id
FROM claim cl
LEFT JOIN person p ON p.person_id = cl.object_id
WHERE cl.object_type = 'person' AND cl.object_id IS NOT NULL AND p.person_id IS NULL
""",
    # 引文过短（<4 字），不足以支撑一条断言
    "v_qc_short_quote": """
CREATE VIEW v_qc_short_quote AS
SELECT cl.claim_id, cl.subject_id, cl.predicate, cl.quote, cl.source_id, cl.passage_id
FROM claim cl
WHERE LENGTH(TRIM(cl.quote)) < 4
""",
    # 人物没有身份
    "v_qc_empty_identity": """
CREATE VIEW v_qc_empty_identity AS
SELECT p.person_id, p.canonical_name, p.dynasty_id,
       (SELECT COUNT(*) FROM claim cl WHERE cl.subject_id = p.person_id) AS n_claim
FROM person p
WHERE p.identity IS NULL OR TRIM(p.identity) = ''
""",
    # 同一主语 + 同一谓词 + 同一引文 重复抽取
    "v_qc_dup_claim": """
CREATE VIEW v_qc_dup_claim AS
SELECT subject_id, predicate, quote, COUNT(*) AS n,
       GROUP_CONCAT(claim_id) AS claim_ids
FROM claim
GROUP BY subject_id, predicate, quote
HAVING COUNT(*) > 1
""",
    # 已被抽取过的卷里，既无 claim 也无事件登记的正文段（真漏段）。表格篇不计。
    # 注意：本纪里大量句子只记事件不记人物（「祀大社大稷」「河工成」），
    # 这类段由 eva() 登记事件、不产生 claim，属正常覆盖，不能算漏。
    "v_qc_passage_no_claim": """
CREATE VIEW v_qc_passage_no_claim AS
SELECT ps.passage_id, ps.source_id, ps.seq, LENGTH(ps.text) AS n_char
FROM passage ps
WHERE EXISTS (SELECT 1 FROM claim cl WHERE cl.source_id = ps.source_id)
  AND COALESCE(ps.is_table, 0) = 0
  AND NOT EXISTS (SELECT 1 FROM claim cl WHERE cl.passage_id = ps.passage_id)
  AND NOT EXISTS (SELECT 1 FROM mention m
                  WHERE m.passage_id = ps.passage_id AND m.entity_type = 'event')
""",
    # 逐卷覆盖率：有 claim 或有事件登记即算覆盖
    "v_qc_chapter_coverage": """
CREATE VIEW v_qc_chapter_coverage AS
SELECT s.source_id, s.book, s.chapter_no, s.chapter_title,
       COUNT(ps.passage_id)                                        AS n_passage,
       SUM(CASE WHEN EXISTS (SELECT 1 FROM claim cl WHERE cl.passage_id = ps.passage_id)
                  OR EXISTS (SELECT 1 FROM mention m WHERE m.passage_id = ps.passage_id
                             AND m.entity_type = 'event')
                THEN 1 ELSE 0 END)                                 AS n_covered,
       ROUND(100.0 * SUM(CASE WHEN EXISTS (SELECT 1 FROM claim cl
                   WHERE cl.passage_id = ps.passage_id)
                  OR EXISTS (SELECT 1 FROM mention m WHERE m.passage_id = ps.passage_id
                             AND m.entity_type = 'event')
                THEN 1 ELSE 0 END)
             / COUNT(ps.passage_id), 1)                            AS pct
FROM source s
JOIN passage ps ON ps.source_id = s.source_id AND COALESCE(ps.is_table, 0) = 0
WHERE EXISTS (SELECT 1 FROM claim cl WHERE cl.source_id = s.source_id)
GROUP BY s.source_id
""",
    # 谓词过长（叙述句被误当谓词）
    "v_qc_long_predicate": """
CREATE VIEW v_qc_long_predicate AS
SELECT claim_id, subject_id, predicate, LENGTH(predicate) AS n_char, source_id
FROM claim WHERE LENGTH(predicate) > 14
""",
    # 关系类型不是「关系.xxx」规范写法
    "v_qc_bad_rel_type": """
CREATE VIEW v_qc_bad_rel_type AS
SELECT relation_id, rel_type, from_id, to_id
FROM relation WHERE rel_type NOT LIKE '关系.%'
""",
}

# ---------------- 画像视图（2026-11-23 新增，scripts/build_traits.py 产出）-------
# 六轴定义放成视图而非前端硬编码：轴的两极语义属于数据契约，
# 调整轴定义时只改 build_traits/trait_axes，前端零改动。
VIEWS_TRAIT = {
    "v_trait_axis": """
CREATE VIEW v_trait_axis AS
SELECT '进取' AS axis, '进取 / 保守' AS label, '变法图强' AS pos_label,
       '守成循旧' AS neg_label, 1 AS ord
UNION ALL SELECT '刚柔', '刚 / 柔', '强硬果决', '隐忍圆融', 2
UNION ALL SELECT '疑信', '疑 / 信', '推诚待下', '多疑猜忌', 3
UNION ALL SELECT '宽容', '宽 / 苛', '宽厚容人', '严刑峻法', 4
UNION ALL SELECT '决疑', '决 / 疑', '当机立断', '优柔反复', 5
UNION ALL SELECT '义利', '义 / 利', '名节道义', '现实功利', 6
""",
    "v_person_trait": """
CREATE VIEW v_person_trait AS
SELECT t.person_id, p.canonical_name, t.axis, a.label AS axis_label,
       a.pos_label, a.neg_label, a.ord,
       t.score, t.n_claim, t.n_pos, t.n_neg, t.n_quote, t.n_context,
       t.n_situation, t.confidence, t.method
FROM person_trait t
JOIN person p ON p.person_id = t.person_id
LEFT JOIN v_trait_axis a ON a.axis = t.axis
""",
    "v_person_trait_situation": """
CREATE VIEW v_person_trait_situation AS
SELECT s.person_id, p.canonical_name, s.axis, s.situation, s.score,
       s.n_claim, s.n_pos, s.n_neg
FROM person_trait_situation s
JOIN person p ON p.person_id = s.person_id
""",
    "v_person_value": """
CREATE VIEW v_person_value AS
SELECT v.person_id, p.canonical_name, v.axis, v.label, v.n_claim, v.n_quote, v.method
FROM person_value v
JOIN person p ON p.person_id = v.person_id
""",
    "v_person_trait_conflict": """
CREATE VIEW v_person_trait_conflict AS
SELECT c.conflict_id, c.person_id, p.canonical_name, c.axis,
       a.label AS axis_label, c.conflict_type, c.situation, c.detail,
       c.claim_ids, c.n_claim
FROM person_trait_conflict c
JOIN person p ON p.person_id = c.person_id
LEFT JOIN v_trait_axis a ON a.axis = c.axis
""",
    # 画像覆盖率：给审计看板用，判断「能不能上雷达图」
    "v_stats_trait_coverage": """
CREATE VIEW v_stats_trait_coverage AS
SELECT (SELECT count(*) FROM person) AS n_person,
       (SELECT count(DISTINCT person_id) FROM person_trait) AS n_person_any_axis,
       (SELECT count(*) FROM person_trait) AS n_trait_row,
       (SELECT count(DISTINCT person_id) FROM trait_claim WHERE score IS NOT NULL) AS n_person_scored,
       (SELECT count(*) FROM trait_claim) AS n_claim_total,
       (SELECT count(*) FROM trait_claim WHERE score IS NOT NULL) AS n_claim_scored,
       (SELECT count(*) FROM trait_claim WHERE method='pending') AS n_claim_pending,
       (SELECT count(*) FROM person_trait_conflict) AS n_conflict
""",
}


def build_indexes(con):
    print("== 索引 ==")
    rows = {r[0] for r in con.execute("select name from sqlite_master where type='index'")}
    for name, spec in INDEXES:
        if name in rows:
            print(f"  跳过 {name}（已存在）")
            continue
        t0 = time.time()
        con.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {spec}")
        con.commit()
        print(f"  + {name:<24} {time.time()-t0:5.1f}s")


def build_views(con, views, tag):
    print(f"== 视图：{tag} ==")
    for name, sql in views.items():
        con.execute(f"DROP VIEW IF EXISTS {name}")
        con.execute(sql)
        print(f"  + {name}")
    con.commit()


def report_check(con):
    print("\n== 质量校验 ==")
    checks = [
        ("v_qc_orphan_subject", "主语指向不存在的人物"),
        ("v_qc_orphan_object", "宾语指向不存在的人物"),
        ("v_qc_short_quote", "引文短于 4 字"),
        ("v_qc_empty_identity", "人物无身份"),
        ("v_qc_dup_claim", "同主语同谓词同引文重复"),
        ("v_qc_passage_no_claim", "已抽取书中无 claim 的段落"),
        ("v_qc_long_predicate", "谓词超过 14 字"),
        ("v_qc_bad_rel_type", "关系类型非规范"),
    ]
    total = con.execute("select count(*) from claim").fetchone()[0]
    bad = 0
    for view, label in checks:
        n = con.execute(f"select count(*) from {view}").fetchone()[0]
        flag = "" if n == 0 else ("  ← 需关注" if n > total * 0.001 else "")
        print(f"  {label:<28} {n:>7}{flag}")
        bad += n
    print(f"  {'合计可疑项':<28} {bad:>7}   （claim 总量 {total:,}）")

    print("\n  -- 逐卷覆盖率 <90% 的卷（前 10） --")
    rows = con.execute("""select source_id, chapter_title, n_passage, n_covered, pct
                          from v_qc_chapter_coverage where pct < 90
                          order by (n_passage - n_covered) desc limit 10""").fetchall()
    if not rows:
        print("     无")
    for r in rows:
        print(f"     {r[0]:<14} {r[1][:22]:<24} {r[3]}/{r[2]}  {r[4]}%")
    n_low = con.execute("select count(*) from v_qc_chapter_coverage where pct < 90").fetchone()[0]
    n_all = con.execute("select count(*) from v_qc_chapter_coverage").fetchone()[0]
    print(f"     合计 {n_low} / {n_all} 卷覆盖不足 90%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只跑校验视图")
    ap.add_argument("--no-index", action="store_true", help="跳过索引")
    args = ap.parse_args()

    con = sqlite3.connect(DB, timeout=120)
    con.execute("PRAGMA journal_mode=WAL")

    if not args.check:
        if not args.no_index:
            build_indexes(con)
        build_views(con, VIEWS_READ, "可读")
        build_views(con, VIEWS_STATS, "统计")
        build_views(con, VIEWS_TRAIT, "画像")
    build_views(con, VIEWS_QC, "校验")
    report_check(con)

    print("\n== 规模 ==")
    for t in ["person", "place", "event", "claim", "mention", "passage", "source", "relation"]:
        print(f"  {t:<9} {con.execute('select count(*) from '+t).fetchone()[0]:>8,}")
    try:
        r = con.execute("SELECT * FROM v_stats_trait_coverage").fetchone()
        if r:
            cols = [d[0] for d in con.execute("SELECT * FROM v_stats_trait_coverage").description]
            d = dict(zip(cols, r))
            tot = d["n_claim_total"] or 1
            print("\n== 画像覆盖 ==")
            print(f"  性格/三观 claim {d['n_claim_total']:,}，已判极性 {d['n_claim_scored']:,}"
                  f"（{d['n_claim_scored']*100/tot:.1f}%），待 LLM {d['n_claim_pending']:,}")
            print(f"  有任一轴的人物 {d['n_person_any_axis']:,} / {d['n_person']:,}"
                  f"（{d['n_person_any_axis']*100/max(d['n_person'],1):.1f}%），"
                  f"矛盾归因 {d['n_conflict']} 条")
    except Exception as e:
        print(f"  （画像视图检查跳过：{e}）")
    con.close()


if __name__ == "__main__":
    main()
