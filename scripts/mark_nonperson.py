#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标记「非具体人物」实体，使其不出现在人物列表里

背景
----
人物表里混着两类根本不是人的实体：

1. **泛称 / 称谓**：史官、皇后、太后、天子、陛下、太尉、大司马……
   已在 scripts/clean_aliases.py 标过 note='泛称：非具体人物（官职/封号/尊称）'。
2. **引文残句被当成人名**：抽取时从原文切出一段话当成名字，例如
   「〈內外謂新野君」「伊謂」「杜公謂」「王庭胤之祖，定州节度使」
   「姚𫖮曾祖，湖州司功参军」—— 这些是史书里的叙述片段，不是人。

本脚本把第 2 类也标上 note，并在人物列表接口里统一排除
（note 以「泛称：」或「非具体人物」开头的实体不出现在列表中）。

排除而非删除
------------
这些实体的 mention / claim 仍留在库里（它们确实在原文里出现过，
主张语时也是原文事实），只是不再作为「人物」呈现给用户。
直接删会连带删掉引文证据，得不偿失。

判定规则（刻意保守，宁可漏不可错）
--------------------------------
- 名字以「〈《「”“」开头 —— 一定是引文残句；
- 名字含「謂」 —— 文言里「謂」几乎只出现在叙述句里；
- 名字含「之祖，」「之父，」「曾祖，」「高祖，」等 —— 是亲属描述句；
- 名字长度 ≥ 8 且含「，」且**不含全角括号** —— 是「人名（限定语）」以外的描述性长句。
  含「（」的排除在外：「王氏（选侍，熹宗生母）」是正常的同名消歧限定语。

用法：
    python scripts/mark_nonperson.py            # dry-run
    python scripts/mark_nonperson.py --apply
"""
import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

HEAD_CHARS = "〈《「“”"
# 谓字残句
RE_WEI = re.compile(r"謂")
# 亲属描述
RE_KIN = re.compile(r"(之曾祖|曾祖|高祖|之祖|之父|之母|之兄|之弟)([，、])")
# 描述性长句
RE_LONG = re.compile(r"[，、]")
# 分段里出现这些字就不是人名，而是官职 / 地名 / 封号
NOT_NAME_CH = set("王公侯伯子令尹尉將军州县郡府部衙陰陽山川城鎮關内外內前後")


def _is_name_list(name: str) -> bool:
    """「吉本、耿纪、韦晃」这种并列人名 —— 是实体合并错误，不是残句。

    与残句的区别：全用「、」分隔、没有「，」、每段都是 2–4 字的姓名，
    且段内不含官职/地名/封号用字。
    """
    if "，" in name:
        return False
    parts = [p for p in name.split("、") if p]
    if len(parts) < 2:
        return False
    for p in parts:
        if not (2 <= len(p) <= 4):
            return False
        if any(ch in NOT_NAME_CH for ch in p):
            return False
    return True


def classify(name: str) -> str:
    """返回 'residue'（引文残句，应排除）/ 'namelist'（并列人名，应拆分）/ ''（正常）"""
    if not name:
        return ""
    if name[0] in HEAD_CHARS:
        return "residue"
    if RE_WEI.search(name):
        return "residue"
    if RE_KIN.search(name):
        return "residue"
    if "、" in name and _is_name_list(name):
        return "namelist"
    if len(name) >= 8 and RE_LONG.search(name) and "（" not in name:
        return "residue"
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = con.execute("""
        SELECT p.person_id, p.canonical_name, p.display_name, p.note,
               (SELECT COUNT(*) FROM claim c WHERE c.subject_id = p.person_id) nc,
               (SELECT COUNT(*) FROM mention m WHERE m.entity_id = p.person_id
                                                AND m.entity_type='person') nm
          FROM person p""").fetchall()

    hits, namelists = [], []
    for r in rows:
        if r["note"] and (r["note"].startswith("泛称：") or r["note"].startswith("非具体人物")):
            continue          # 已标记过
        kind = classify(r["canonical_name"])
        if kind == "residue":
            hits.append(r)
        elif kind == "namelist":
            namelists.append(r)

    print("=" * 72)
    print("非具体人物实体标记")
    print("=" * 72)
    print(f"  引文残句（应排除）  {len(hits)} 个")
    tot_c = sum(h["nc"] for h in hits)
    tot_m = sum(h["nm"] for h in hits)
    print(f"    涉及论断 {tot_c} 条 / 提及 {tot_m} 条（claim 仍保留，只是不再当人物展示）")
    print(f"  并列人名（应拆分，不排除）  {len(namelists)} 个")
    print()
    for h in sorted(hits, key=lambda x: -x["nc"]):
        print(f"    论断{h['nc']:>3} 提及{h['nm']:>3}  {h['canonical_name'][:44]}")
    if namelists:
        print("\n  并列人名（本次不动，另行拆分）：")
        for h in namelists:
            print(f"    论断{h['nc']:>3} 提及{h['nm']:>3}  {h['canonical_name'][:44]}")

    if not args.apply:
        print("\n（dry-run，未写库。加 --apply 执行）")
        return

    cur = con.cursor()
    cur.executemany(
        "UPDATE person SET note=? WHERE person_id=?",
        [("非具体人物：引文残句或亲属描述", h["person_id"]) for h in hits])
    cur.executemany(
        "UPDATE person SET note=? WHERE person_id=?",
        [("实体合并错误：多个并列人名被并成一人，待拆分", h["person_id"])
         for h in namelists])
    con.commit()
    print(f"\n已标记残句 {len(hits)} 个、并列人名 {len(namelists)} 个。")
    con.close()


if __name__ == "__main__":
    main()
