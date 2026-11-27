#!/usr/bin/env python3
"""agent 直抽入库通道（不走 DeepSeek）。

工作流：
  1) 取原文批次（agent 读）：
     python scripts/ingest_agent.py --source 旧五代史-033 --from 0 --count 8
     → 打印段落 id + 原文，agent 直接阅读分析
  2) agent 产出 JSON 文件（格式与 LLM 通道一致，见 extract.SYSTEM/USER_TMPL），入库：
     python scripts/ingest_agent.py --source 旧五代史-033 --file .tmp/ag_x.json [--finish]

校验闸与 DeepSeek 通道完全一致：quote 必须在本批段落中逐字出现，否则丢弃。
落库逻辑复用 extract.py 的 upsert_* / verify / add_mention。

extraction_run 记账：model='agent:direct'，多篇分批调用时 passages_in/claims_out
累加；--finish 置 finished_at（供续跑的 skip-done 判断「该篇已完成」）。
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

DB = ex.DB


def get_passages(conn, sid, frm, count):
    rows = conn.execute(
        "SELECT passage_id, text FROM passage WHERE source_id=? ORDER BY passage_id",
        (sid,)).fetchall()
    return rows[frm:frm + count], len(rows)


def ensure_run(conn, sid):
    row = conn.execute(
        "SELECT run_id FROM extraction_run WHERE source_id=? AND model='agent:direct'",
        (sid,)).fetchone()
    if row:
        return row[0]
    run_id = f"{sid}-ag-{datetime.now().strftime('%Y%m%d%H%M%S')}"
    conn.execute(
        "INSERT INTO extraction_run(run_id, source_id, model, notes) VALUES(?,?,?,?)",
        (run_id, sid, "agent:direct", "agent direct extraction"))
    conn.commit()
    return run_id


def ingest(conn, sid, data, pmap, finish):
    """校验 + 落库，逻辑与 extract.main() 一致，extractor 标记为 agent。"""
    persons, dp = ex.verify(data.get("persons", []), pmap)
    events, de = ex.verify(data.get("events", []), pmap)
    places, dl = ex.verify(data.get("places", []), pmap)
    claims, dc = ex.verify(data.get("claims", []), pmap)

    n_p, n_e, n_l, n_c = len(persons), len(events), len(places), len(claims)
    dropped = [x[0] for x in dp + de + dl + dc]

    run_id = ensure_run(conn, sid)

    n_fail_subj = 0
    for p in persons:
        rpid = ex.upsert_person(conn, p.get("canonical") or p.get("surface"),
                                surface=p.get("surface"), aliases=p.get("aliases"),
                                identity=p.get("identity"),
                                birth_raw=p.get("birth_raw"), death_raw=p.get("death_raw"))
        if rpid:
            ex.add_mention(conn, p.get("resolved_pid"), p.get("surface"), "person", rpid)

    for pl in places:
        rpid = ex.upsert_place(conn, pl.get("name"))
        if rpid:
            ex.add_mention(conn, pl.get("resolved_pid"), pl.get("name"), "place", rpid)

    for e in events:
        # 载荷里的纪年键名历史上变过两次：早期 time_raw、后期 raw。
        # 两个都读，否则事件纪年会静默丢空（本纪系列曾因此丢掉 9,450 条，见 fix_event_time.py）。
        epid = ex.upsert_event(conn, e.get("name"), event_type=e.get("event_type"),
                               time_raw=e.get("time_raw") or e.get("raw"), source_id=sid)
        if epid:
            ex.add_mention(conn, e.get("resolved_pid"), e.get("name"), "event", epid)

    for c in claims:
        cpid = c.get("resolved_pid")
        if not cpid:
            continue
        subj = (c.get("subject") or "").strip()
        if not subj:
            n_fail_subj += 1
            continue
        spid = ex.upsert_person(conn, subj)
        opid = None
        if str(c.get("predicate", "")).startswith("关系.") and c.get("object"):
            opid = ex.upsert_person(conn, c["object"])
        strength = c.get("strength")
        if not isinstance(strength, (int, float)):
            strength = None
        cid = "cl-" + ex._md5(f"{subj}|{c.get('predicate')}|{c['quote'].strip()}")[:16]
        conf = c.get("confidence")
        if not isinstance(conf, (int, float)):
            conf = 0.8 if c.get("stance") == "原文陈述" else 0.5
        conn.execute(
            "INSERT OR IGNORE INTO claim(claim_id,subject_type,subject_id,predicate,"
            "object_type,object_id,object_value,strength,quote,passage_id,source_id,"
            "stance,confidence,extractor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, "person", spid, c.get("predicate", ""),
             "person", opid, c.get("object_value"), strength,
             c["quote"].strip(), cpid, sid, c.get("stance"),
             conf, "agent:direct"))
        if spid:
            ex.add_mention(conn, cpid, subj, "person", spid, resolution="claim-subject")
        if spid and opid:
            conn.execute(
                "INSERT OR IGNORE INTO relation(relation_id,from_type,from_id,"
                "rel_type,to_type,to_id,claim_id,weight) VALUES(?,?,?,?,?,?,?,?)",
                ("rel-" + ex._md5(f"{spid}|{c['predicate']}|{opid}|{cid}")[:16],
                 "person", spid, c["predicate"], "person", opid, cid, strength))
    n_drop = len(dropped) + n_fail_subj

    # 只统计本批实际被引用的段落数：重复调用（fix 补录）或校验全失败时不虚增
    used_pids = {it["resolved_pid"] for it in persons + events + places + claims
                 if it.get("resolved_pid")}
    conn.execute(
        "UPDATE extraction_run SET passages_in = passages_in + ?,"
        " claims_out = claims_out + ?, dropped = dropped + ? WHERE run_id=?",
        (len(used_pids), n_c, n_drop, run_id))
    if finish:
        conn.execute(
            "UPDATE extraction_run SET finished_at=datetime('now','localtime')"
            " WHERE run_id=?", (run_id,))
    conn.commit()

    print(f"入库：人物{n_p} 事件{n_e} 地点{n_l} claim{n_c}，拦截{n_drop}条")
    for it, why in (dp + de + dl + dc)[:10]:
        print(f"  🚫 {why}: {json.dumps(it, ensure_ascii=False)[:150]}")
    return n_p, n_e, n_l, n_c, n_drop


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="source_id，如 旧五代史-033")
    ap.add_argument("--from", dest="frm", type=int, default=0, help="起始段序号（0 基）")
    ap.add_argument("--count", type=int, default=8, help="本批段数")
    ap.add_argument("--file", help="agent 产出的 JSON 文件路径")
    ap.add_argument("--finish", action="store_true", help="本批为该篇最后一批，标记完成")
    args = ap.parse_args()

    conn = __import__("sqlite3").connect(DB, timeout=60)
    sid = args.source

    if not args.file:
        # 取批次模式：打印段落给 agent 读
        rows, total = get_passages(conn, sid, args.frm, args.count)
        done = conn.execute(
            "SELECT passages_in FROM extraction_run WHERE source_id=? AND model='agent:direct'",
            (sid,)).fetchone()
        print(f"# {sid} 总 {total} 段 | 批次 [{args.frm}..{args.frm+len(rows)-1}]"
              + (f" | agent 已处理 {done[0]} 段" if done else ""))
        for pid, text in rows:
            print(f"\n[{pid}]\n{text}")
        if args.frm + len(rows) >= total:
            print("\n# （最后一批，入库时加 --finish）")
        conn.close()
        return

    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    # 批次范围必须与 data 声明一致：用 --from/--count 圈定段落做 quote 校验的 pmap
    rows, total = get_passages(conn, sid, args.frm, args.count)
    if not rows:
        print("无待处理段落（检查 --from 范围）")
        conn.close()
        return
    pmap = {pid: text for pid, text in rows}
    ingest(conn, sid, data, pmap, args.finish)
    conn.close()


if __name__ == "__main__":
    main()
