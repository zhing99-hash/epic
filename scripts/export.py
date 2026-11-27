#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""导出图库数据为 JSON，供前端展示

    python scripts/export.py                 # 导出到 web/data/graph.json
    python scripts/export.py --min-claims 3  # 只导出 claim>=3 的人物（减小体积）

导出内容：
- persons：人物卡（别名 / 身份 / 特质聚合 / 带原文的 claim / 出现篇目 / 所属朝代）
- relations：关系边（人物-关系-人物，带证据 claim）
- events：事件（类型 / 原文时间 / 出现段落数）
- dynasties：朝代清单（顺序 / 起讫年 / 人物数 / 论断数 / 篇目数），供首屏铺朝代卡片
- meta：全库规模，供前端显示
"""

import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DB = Path(os.environ.get("HISTORY_DB", ROOT / "db" / "history.db"))
OUT = ROOT / "web" / "data" / "graph.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-claims", type=int, default=1)
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    c = sqlite3.connect(DB, timeout=60)
    c.row_factory = sqlite3.Row
    q = lambda s, p=(): c.execute(s, p).fetchone()[0]

    # ---- 人物 ----
    persons = {}
    for r in c.execute("""SELECT p.person_id, p.canonical_name, p.display_name, p.aliases,
                                 p.identity, p.birth_raw, p.death_raw, p.dynasty_id, p.note,
                                 count(DISTINCT cl.claim_id) n_claim
                          FROM person p LEFT JOIN claim cl ON cl.subject_id=p.person_id
                          GROUP BY p.person_id"""):
        # 泛称（史官/皇后/太后…）与引文残句不是人，不进人物列表
        note = r["note"] or ""
        if note.startswith("泛称：") or note.startswith("非具体人物"):
            continue
        if r["n_claim"] < args.min_claims:
            continue
        persons[r["person_id"]] = {
            "id": r["person_id"],
            "name": r["canonical_name"],
            "display": r["display_name"] or r["canonical_name"],
            "aliases": json.loads(r["aliases"] or "[]"),
            "identity": r["identity"],
            "birth": r["birth_raw"],
            "death": r["death_raw"],
            "dyn": r["dynasty_id"],
            "claims": [],
            "chapters": [],
        }

    for r in c.execute("""SELECT c.subject_id, c.predicate, c.object_value, c.strength,
                                 c.quote, c.stance, c.passage_id, c.source_id, c.confidence,
                                 s.historiography
                          FROM claim c LEFT JOIN source s ON s.source_id=c.source_id
                          WHERE c.subject_id IS NOT NULL"""):
        p = persons.get(r["subject_id"])
        if p is None:
            continue
        p["claims"].append({
            "dim": r["predicate"].split(".")[0],
            "pred": r["predicate"],
            "val": r["object_value"],
            "str": r["strength"],
            "q": r["quote"],
            "stance": r["stance"],
            "pid": r["passage_id"],
            "src": r["source_id"],
            "histo": r["historiography"] or "未分级",
            "conf": r["confidence"],
        })

    # 出现篇目（供人物卡显示"见于某书某篇"）
    for r in c.execute("""SELECT m.entity_id, s.book, s.chapter_title, count(*) n
                          FROM mention m JOIN passage pa ON pa.passage_id=m.passage_id
                          JOIN source s ON s.source_id=pa.source_id
                          WHERE m.entity_type='person'
                          GROUP BY m.entity_id, pa.source_id"""):
        p = persons.get(r["entity_id"])
        if p is not None:
            p["chapters"].append({"book": r["book"], "title": r["chapter_title"], "n": r["n"]})

    # ---- 被 claim 引用的段落原文（支撑「点回原文」）----
    pids = {c["pid"] for p in persons.values() for c in p["claims"] if c.get("pid")}
    passages = {}
    CHUNK = 800
    pids = list(pids)
    for i in range(0, len(pids), CHUNK):
        part = pids[i:i + CHUNK]
        ph = ",".join("?" * len(part))
        for r in c.execute(f"""SELECT p.passage_id, p.text, s.book, s.chapter_title,
                                      s.historiography
                               FROM passage p JOIN source s ON s.source_id=p.source_id
                               WHERE p.passage_id IN ({ph})""", part):
            passages[r["passage_id"]] = {"t": r["text"], "b": r["book"],
                                         "c": r["chapter_title"],
                                         "h": r["historiography"] or "未分级"}

    # ---- 关系边 ----
    # e = evidence_type：quote=引文实证 / context=语境推定（本纪纪年语境推出）。
    # 前端必须分开显示，否则关系网密度会被高估。
    edges = []
    for r in c.execute("""SELECT r.from_id, r.to_id, r.rel_type, r.weight, cl.quote,
                                  cl.passage_id, r.evidence_type, r.source_id
                          FROM relation r LEFT JOIN claim cl ON cl.claim_id=r.claim_id"""):
        if r["from_id"] in persons and r["to_id"] in persons:
            edges.append({"s": r["from_id"], "t": r["to_id"], "r": r["rel_type"],
                          "w": r["weight"], "q": r["quote"], "pid": r["passage_id"],
                          "e": r["evidence_type"] or "quote", "src": r["source_id"]})

    # ---- 事件 ----
    # 事件与人物同段出现，即为「该事件涉及此人」。取每事件前 3 个高频关联人物，
    # 让时间轴上点开一个时段能直接看到人，而不只是一个事件名。
    ev_persons = {}
    for r in c.execute("""
        SELECT m.entity_id AS ev, per.canonical_name AS nm, count(*) k
        FROM mention m
        JOIN mention pm ON pm.passage_id = m.passage_id AND pm.entity_type = 'person'
        JOIN person per ON per.person_id = pm.entity_id
        WHERE m.entity_type = 'event'
        GROUP BY m.entity_id, per.canonical_name
        ORDER BY m.entity_id, k DESC"""):
        lst = ev_persons.setdefault(r["ev"], [])
        if len(lst) < 3:
            lst.append(r["nm"])

    events = []
    for r in c.execute("""SELECT e.event_id, e.name, e.event_type, e.time_raw, e.summary,
                                 e.year_start, count(m.mention_id) n
                          FROM event e LEFT JOIN mention m
                            ON m.entity_id=e.event_id AND m.entity_type='event'
                          GROUP BY e.event_id ORDER BY n DESC"""):
        events.append({"id": r["event_id"], "name": r["name"], "type": r["event_type"],
                       "time": r["time_raw"], "n": r["n"],
                       "year": r["year_start"],
                       "ps": ev_persons.get(r["event_id"], [])})

    dated = sum(1 for e in events if isinstance(e["year"], int))
    # 没有任何原文 mention 的事件（多为早期批次登记后未落段）不导出，避免前端空点
    n_events_all = len(events)
    events = [e for e in events if e["n"] > 0]
    dated = sum(1 for e in events if isinstance(e["year"], int))

        # ---- 朝代归属（一个人可横跨多个朝代，如刘邦：汉＋秦）----
    pd_map = defaultdict(list)
    for r in c.execute("""SELECT pd.person_id, pd.dynasty_id, d.name, pd.n_total,
                                  pd.n_claim, pd.n_mention, pd.is_primary
                           FROM person_dynasty pd
                           JOIN dynasty d ON d.dynasty_id = pd.dynasty_id
                          ORDER BY pd.is_primary DESC, pd.n_total DESC"""):
        pd_map[r["person_id"]].append({
            "id": r["dynasty_id"], "name": r["name"], "n": r["n_total"],
            "nc": r["n_claim"], "nm": r["n_mention"], "pri": bool(r["is_primary"]),
        })
    for pid, p in persons.items():
        p["dyns"] = pd_map.get(pid, [])
        if p["dyns"]:
            p["dyn"] = p["dyns"][0]["id"]
        else:
            p["dyn"] = None

    # ---- 人物画像（六轴 / 情境 / 三观标签 / 矛盾归因）----
    # 只给有画像的人挂字段，避免 24,315 人每人多几百字节把快照撑大。
    # 字段名用短名（ax/sc/n/cf 等）与 edges 的 s/t/r 一致，控制体积。
    trait_map = {}
    for r in c.execute("""SELECT person_id, axis, score, n_claim, n_pos, n_neg,
                                 n_situation, confidence, pos_label, neg_label, ord
                          FROM v_person_trait
                          WHERE score IS NOT NULL AND ABS(score) >= 0.2
                          ORDER BY ord"""):
        trait_map.setdefault(r["person_id"], {"ax": [], "sit": [], "val": [], "cf": [],
                                             "np": 0})["ax"].append({
            "a": r["axis"], "s": round(r["score"], 2), "n": r["n_claim"],
            "p": r["n_pos"], "g": r["n_neg"], "si": r["n_situation"],
            "c": r["confidence"], "pl": r["pos_label"], "nl": r["neg_label"],
        })
    for r in c.execute("""SELECT person_id, axis, situation, score, n_claim, n_pos, n_neg
                          FROM v_person_trait_situation
                          WHERE score IS NOT NULL"""):
        trait_map.setdefault(r["person_id"], {"ax": [], "sit": [], "val": [], "cf": [],
                                             "np": 0})["sit"].append({
            "a": r["axis"], "t": r["situation"], "s": round(r["score"], 2),
            "n": r["n_claim"], "p": r["n_pos"], "g": r["n_neg"],
        })
    for r in c.execute("""SELECT person_id, axis, label, n_claim FROM v_person_value"""):
        trait_map.setdefault(r["person_id"], {"ax": [], "sit": [], "val": [], "cf": [],
                                             "np": 0})["val"].append({
            "a": r["axis"], "l": r["label"], "n": r["n_claim"],
        })
    for r in c.execute("""SELECT person_id, axis, axis_label, conflict_type, detail, n_claim
                          FROM v_person_trait_conflict"""):
        trait_map.setdefault(r["person_id"], {"ax": [], "sit": [], "val": [], "cf": [],
                                             "np": 0})["cf"].append({
            "a": r["axis"], "al": r["axis_label"], "k": r["conflict_type"],
            "d": r["detail"], "n": r["n_claim"],
        })
    for r in c.execute("""SELECT person_id, COUNT(*) FROM trait_claim
                          WHERE method='pending' GROUP BY person_id"""):
        trait_map.setdefault(r[0], {"ax": [], "sit": [], "val": [], "cf": [],
                                   "np": 0})["np"] = r[1]
    for pid, t in trait_map.items():
        if pid in persons:
            persons[pid]["tr"] = t

    # ---- 朝代（供离线快照首屏铺朝代卡片）----
    # n_person       = person_dynasty 里该朝代的人数（含跨朝代者重复计入）
    # n_person_claim = 其中有原文引文（本次导出收录）的人数
    # n_claim / n_source = 该朝代论断数 / 篇目数
    dyn_all = defaultdict(int)
    for r in c.execute("""SELECT pd.dynasty_id, COUNT(*) n
                             FROM person_dynasty pd JOIN person p ON p.person_id = pd.person_id
                            WHERE p.note IS NULL OR (p.note NOT LIKE '泛称：%'
                                  AND p.note NOT LIKE '非具体人物%')
                            GROUP BY pd.dynasty_id"""):
        dyn_all[r["dynasty_id"]] = r["n"]
    dyn_claim = defaultdict(int)
    for pid, ds in pd_map.items():
        if pid in persons:
            for d in ds:
                dyn_claim[d["id"]] += 1
    dyn_claims = {r[0]: r[1] for r in c.execute(
        """SELECT s.dynasty_id, COUNT(*) FROM claim cl
           JOIN source s ON s.source_id = cl.source_id
           WHERE s.dynasty_id IS NOT NULL GROUP BY s.dynasty_id""")}
    dyn_source = {r[0]: r[1] for r in c.execute(
        """SELECT dynasty_id, COUNT(*) FROM source
           WHERE dynasty_id IS NOT NULL GROUP BY dynasty_id""")}
    dynasties = []
    for r in c.execute("""SELECT dynasty_id, name, order_no, year_start, year_end
                           FROM dynasty ORDER BY order_no"""):
        dynasties.append({
            "id": r["dynasty_id"], "name": r["name"], "order_no": r["order_no"],
            "ys": r["year_start"], "ye": r["year_end"],
            "n_person": dyn_all.get(r["dynasty_id"], 0),
            "n_person_all": dyn_all.get(r["dynasty_id"], 0),
            "n_person_claim": dyn_claim.get(r["dynasty_id"], 0),
            "n_claim": dyn_claims.get(r["dynasty_id"], 0),
            "n_source": dyn_source.get(r["dynasty_id"], 0),
        })

    meta = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "sources": q("SELECT count(*) FROM source"),
        "passages": q("SELECT count(*) FROM passage"),
        "chars": q("SELECT sum(length(text)) FROM passage"),
        "persons_all": q("SELECT count(*) FROM person"),
        "claims_all": q("SELECT count(*) FROM claim"),
        "edges": len(edges),
        "edges_quote": sum(1 for e in edges if e["e"] == "quote"),
        "edges_context": sum(1 for e in edges if e["e"] == "context"),
        "events": len(events),
        "events_all": n_events_all,
        "events_dated": dated,
        "extracted": q("""SELECT count(DISTINCT source_id) FROM extraction_run
                          WHERE finished_at IS NOT NULL"""),
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    data = {"meta": meta, "persons": list(persons.values()), "edges": edges,
            "events": events, "passages": passages, "dynasties": dynasties}
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"导出 {out.relative_to(ROOT)}  {out.stat().st_size/1048576:.1f} MB")
    print(f"  人物 {len(persons):,}（全库 {meta['persons_all']:,}）"
          f" | 关系边 {len(edges):,}（引文实证 {meta['edges_quote']:,}"
          f" / 语境推定 {meta['edges_context']:,}）"
          f" | 事件 {len(events):,} | 原文段落 {len(passages):,}")
    print(f"  朝代 {len(dynasties)}（归属关系 {sum(d['n_person'] for d in dynasties):,} 条人次，"
          f"其中有引文 {sum(d['n_person_claim'] for d in dynasties):,}）")
    print(f"  篇目 {meta['sources']:,} / 段落 {meta['passages']:,} / {meta['chars']:,} 字")
    c.close()


if __name__ == "__main__":
    main()
