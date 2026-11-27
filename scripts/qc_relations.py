#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关系边质检：验证挖掘出的边是否真的成立。

三条硬校验（任一不过即判为可疑）：
  ① 关系人姓名必须**逐字出现在引文里**（防止 find_names 切错边界）
  ② 关系人不能是泛称/非具体人物实体（note 标记）
  ③ 关系人不能与主语同名（自环）

另外统计每类边在各朝代的分布，供人工抽样。
"""
import sys, sqlite3, argparse, random, json
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex
import build_relations as br


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=40)
    args = ap.parse_args()

    con = sqlite3.connect(br.DB)
    con.row_factory = sqlite3.Row

    names = {}
    nonperson = set()
    aliases = {}
    for r in con.execute("SELECT person_id, canonical_name, display_name, aliases, note FROM person"):
        names[r["person_id"]] = r["display_name"] or r["canonical_name"]
        aliases[r["person_id"]] = set(json.loads(r["aliases"] or "[]")) | {
            r["canonical_name"], r["display_name"] or ""}
        if r["note"] and (r["note"].startswith("泛称：") or r["note"].startswith("非具体人物")):
            nonperson.add(r["person_id"])

    edges = br.mine(con, 2, False)
    existing = set(con.execute("SELECT from_id, to_id FROM relation"))
    new = [e for e in edges if (e[0], e[1]) not in existing]
    print(f"候选 {len(edges)}｜新增 {len(new)}")

    bad = []
    ok = []
    for sid, oid, rt, cid, srcid, quote in new:
        q = quote or ""
        # 繁简归一后再比对：库里是简体规范名，引文是繁体原文
        q_t = br._S2T.convert(q) if br._S2T else q
        reasons = []
        oname = names.get(oid, oid)
        # ① 关系人姓名（规范名或任一别名）必须出现在引文里
        hit = False
        for c in aliases.get(oid, {oname}):
            c = (c or "").strip()
            if not c:
                continue
            if c in q:
                hit = True
                break
            if br._S2T and br._S2T.convert(c) in q_t:
                hit = True
                break
        if not hit:
            reasons.append("姓名不在引文中")
        # ② 泛称
        if oid in nonperson:
            reasons.append("泛称/非具体人物")
        # ③ 自环
        if sid == oid:
            reasons.append("自环")
        if reasons:
            bad.append((sid, oid, rt, cid, q, reasons))
        else:
            ok.append((sid, oid, rt, cid, q))

    print(f"通过 {len(ok)}｜可疑 {len(bad)}")
    if bad:
        print("\n可疑样本（前 20）：")
        for sid, oid, rt, cid, q, rs in bad[:20]:
            print(f"  {names.get(sid, sid)} -> {names.get(oid, oid)} [{rt}] {'/'.join(rs)}")
            print(f"      {q[:80]}")

    print("\n各朝代新增边分布：")
    dy = Counter()
    for sid, oid, rt, cid, srcid, q in new:
        r = con.execute("SELECT dynasty_id FROM source WHERE source_id=?", (srcid,)).fetchone()
        dy[r[0] if r else "?"] += 1
    for k, v in dy.most_common():
        print(f"  {k:<16} {v:>5}")

    if args.sample:
        random.seed(11)
        print(f"\n随机抽样 {min(args.sample, len(ok))} 条（供人工核）：")
        for sid, oid, rt, cid, q in random.sample(ok, min(args.sample, len(ok))):
            r = con.execute("SELECT book, chapter_title FROM source WHERE source_id="
                             "(SELECT source_id FROM claim WHERE claim_id=?)", (cid,)).fetchone()
            print(f"  {names.get(sid, sid)} -> {names.get(oid, oid)} [{rt}]  "
                  f"《{r[0] if r else '?'}》{r[1] if r else ''}")
            print(f"      「{q[:70]}」")
    con.close()


if __name__ == "__main__":
    main()
