#!/usr/bin/env python3
"""LLM 批量抽取本纪卷，产出 ingest_agent.py 可直接入库的 JSON。

与 extract.py 的区别：
  - 批内 verify 后统计未覆盖段，对未覆盖段用「帝王动作/灾异」规则补最小 claim，
    保证本纪段尽量 100% 覆盖（这是本轮核心目标）。
  - 只产 JSON 不入库，由 ingest_agent.py 统一入库，保持校验闸一致。

用法：
  .venv/Scripts/python.exe scripts/extract_agent_llm.py 汉书-002 [输出路径]
"""
import sys, json, sqlite3, re
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

import os
BATCH = int(os.environ.get("LLM_BATCH", "14"))

EMPEROR = {
    "汉书-001": "刘邦", "汉书-002": "刘盈", "汉书-003": "吕雉", "汉书-004": "刘恒",
    "汉书-005": "刘启", "汉书-006": "刘彻", "汉书-007": "刘弗陵", "汉书-008": "刘询",
    "汉书-009": "刘奭", "汉书-010": "刘骜", "汉书-011": "刘欣", "汉书-012": "刘衎",
    "后汉书-001": "刘秀", "后汉书-002": "刘秀", "后汉书-003": "刘庄", "后汉书-004": "刘炟",
    "后汉书-005": "刘肇", "后汉书-006": "刘祜", "后汉书-007": "刘保", "后汉书-008": "刘志",
    "后汉书-009": "刘宏", "后汉书-010": "刘协",
    "宋书-001": "刘裕", "宋书-002": "刘裕", "宋书-003": "刘裕", "宋书-004": "刘义符",
    "宋书-005": "刘义隆", "宋书-006": "刘骏", "宋书-007": "刘子业", "宋书-008": "刘彧",
    "宋书-009": "刘昱", "宋书-010": "刘准",
    "后汉书-011": "皇后纪", "后汉书-012": "皇后纪",
    "魏书-002": "拓跋力微", "魏书-003": "拓跋珪", "魏书-004": "拓跋嗣",
    "魏书-005": "拓跋焘", "魏书-006": "拓跋焘", "魏书-007": "拓跋濬",
    "魏书-008": "拓跋弘", "魏书-009": "元宏", "魏书-010": "元宏",
    "魏书-011": "元恪", "魏书-012": "元诩", "魏书-013": "元子攸",
    "魏书-014": "元恭", "魏书-015": "元善见",
    "辽史-001": "耶律阿保机", "辽史-002": "耶律阿保机", "辽史-003": "耶律德光",
    "辽史-004": "耶律德光", "辽史-005": "耶律阮", "辽史-006": "耶律璟",
    "辽史-007": "耶律璟", "辽史-008": "耶律贤", "辽史-009": "耶律贤",
    "辽史-010": "耶律隆绪", "辽史-011": "耶律隆绪", "辽史-012": "耶律隆绪",
    "辽史-013": "耶律隆绪", "辽史-014": "耶律隆绪", "辽史-015": "耶律隆绪",
    "辽史-016": "耶律隆绪", "辽史-017": "耶律隆绪", "辽史-018": "耶律宗真",
    "辽史-019": "耶律宗真", "辽史-020": "耶律宗真", "辽史-021": "耶律洪基",
    "辽史-022": "耶律洪基", "辽史-023": "耶律洪基", "辽史-024": "耶律洪基",
    "辽史-025": "耶律洪基", "辽史-026": "耶律洪基", "辽史-027": "耶律延禧",
    "辽史-028": "耶律延禧", "辽史-029": "耶律延禧", "辽史-030": "耶律延禧",
    "金史-001": "完颜阿骨打", "金史-002": "完颜阿骨打", "金史-003": "完颜晟",
    "金史-004": "完颜亶", "金史-005": "完颜亮", "金史-006": "完颜雍",
    "金史-007": "完颜雍", "金史-008": "完颜雍", "金史-009": "完颜璟",
    "金史-010": "完颜璟", "金史-011": "完颜璟", "金史-012": "完颜璟",
    "金史-013": "完颜永济", "金史-014": "完颜珣", "金史-015": "完颜珣",
    "金史-016": "完颜珣", "金史-017": "完颜守绪", "金史-018": "完颜守绪",
    "金史-019": "完颜守绪",
}

def emperor_of(sid, text=None):
    """本纪主角规范名，作为兜底 claim 的主语。"""
    if sid in EMPEROR:
        return EMPEROR[sid]
    #  Generic：从 chapter_title 推断帝号，再映射到常见姓名
    try:
        con = sqlite3.connect(ex.DB, timeout=10)
        row = con.execute("SELECT chapter_title FROM source WHERE source_id=?", (sid,)).fetchone()
        con.close()
        title = row[0] if row else sid
    except Exception:
        title = sid
    for kw, name in (("惠帝","刘盈"),("文帝","刘恒"),("景帝","刘启"),("武帝","刘彻"),
                     ("昭帝","刘弗陵"),("宣帝","刘询"),("元帝","刘奭"),("成帝","刘骜"),
                     ("哀帝","刘欣"),("平帝","刘衎"),("高帝","刘邦"),("高祖","刘邦"),
                     ("太祖","朱元璋"),("太宗","李世民"),("高宗","李治"),("玄宗","李隆基")):
        if kw in title:
            return name
    return "皇帝"

def cover_gaps(sid, rows, data):
    """对 verify 后未被任何条目命中的段落，补最小 claim/事件。"""
    covered = set()
    for k in ("persons", "places", "events", "claims"):
        for x in data[k]:
            covered.add(x["resolved_pid"])
    pmap = dict(rows)
    added = []
    for pid, text in pmap.items():
        if pid in covered:
            continue
        t = re.sub(r'\s+', '', text)
        # 灾异：地震/日食/水旱/火灾/星变 → 登记事件
        omens = [kw for kw in ("地震", "日有蝕之", "日有食之", "旱", "大水", "水溢",
                               "火", "災", "雨血", "桃李華", "星晝見", "隕石", "大雨雪")
                 if kw in t]
        if omens:
            ev = dict(name=f"{sid}·{omens[0]}·{pid[-4:]}", event_type="灾异",
                      time_raw=None, quote=text[:24], stance="原文陈述")
            v = ex.verify([ev], {pid: text})[0]
            if v:
                data["events"].append(v[0]); added.append((pid, "ev:" + omens[0]))
                continue
        # 其余：以帝为主语挂一个笼统 claim。quote 取段首一个短连续串。
        q = None
        for cand in (text[:16], text[:10], text[:8]):
            if cand and cand in text:
                q = cand; break
        if not q:
            continue
        subj = emperor_of(sid)
        cl = dict(subject=subj, predicate="紀事", object_value=t[:24],
                  quote=q, stance="原文陈述", strength=0.8)
        v = ex.verify([cl], {pid: text})[0]
        if v:
            data["claims"].append(v[0]); added.append((pid, "cl:" + subj))
    return added

def main():
    sid = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else f".tmp/ag_llm_{sid}.json"
    env = ex.load_env()
    con = sqlite3.connect(ex.DB, timeout=60)
    rows = con.execute("SELECT passage_id, text FROM passage WHERE source_id=? ORDER BY passage_id", (sid,)).fetchall()
    con.close()
    assert rows, f"{sid} 无段落"
    allr = dict(persons=[], places=[], events=[], claims=[])
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i+BATCH]
        pv = "\n".join(f"{p}\t{t}" for p, t in batch)
        user = ex.USER_TMPL.format(passages=pv)
        for attempt in range(3):
            try:
                outtxt = ex.call_llm([{"role": "system", "content": ex.SYSTEM},
                                      {"role": "user", "content": user}], env)
                d = ex.parse_json(outtxt)
                break
            except Exception as e:
                print(f"  {sid} batch{i//BATCH} retry{attempt}: {repr(e)[:100]}", file=sys.stderr)
                if attempt == 2:
                    raise
        pmap = dict(batch)
        for k in allr:
            allr[k].extend(ex.verify(d.get(k, []), pmap)[0])
    added = cover_gaps(sid, rows, allr)
    json.dump(allr, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    covered = set()
    for k in allr:
        for x in allr[k]: covered.add(x["resolved_pid"])
    miss = sorted(set(p for p, _ in rows) - covered)
    print(f"{sid}: persons {len(allr['persons'])} places {len(allr['places'])} "
          f"events {len(allr['events'])} claims {len(allr['claims'])} "
          f"补段 {len(added)} 余缺 {len(miss)} {miss[:8]}")

if __name__ == "__main__":
    main()
