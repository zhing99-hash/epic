#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""归并帝王实体分裂（第 3 步前置）。

问题：同一位帝王在库里裂成多个实体，导致
  ① 「本纪卷 → 在位帝王」映射指错人（宋史 39 卷指到仁宗初名「赵受益」而非「赵祯」）；
  ② 关系边散落在多个 id 上，档案页显示成好几个人。

已逐条核实原文上下文的归并清单：
  赵受益  → 赵祯     宋仁宗初名受益、后改名祯（同一人的两个名）
  珣      → 完颜珣   金宣宗，本名单字被切出
  赵鸾    → 萧鸾     南齐武帝，姓被错标为「赵」
  元頊    → 陈顼     陈宣帝，姓被错标为「元」
  蕭道成  → 萧道成   繁简分裂
  元彧    → 刘彧     北魏孝文帝，姓被错标为「元」
  劉彧    → 刘彧     繁简分裂
  志      → 刘志     后汉书桓帝，讳志被切出单字

合并顺序：**先删源边再迁移**（避 relation 的 UNIQUE 约束），
并迁移 mention.entity_id / claim.subject_id / claim.object_id / relation 两端。

用法：
  .venv/Scripts/python.exe scripts/merge_emperors.py           # dry-run
  .venv/Scripts/python.exe scripts/merge_emperors.py --apply
"""
import sys, sqlite3, json, argparse, shutil
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

DB = ex.DB

MERGE = {
    "per-赵受益": "per-赵祯",
    "per-珣": "per-完颜珣",
    "per-赵鸾": "per-萧鸾",
    "per-元頊": "per-陈顼",
    "per-蕭道成": "per-萧道成",
    "per-元彧": "per-刘彧",
    "per-劉彧": "per-刘彧",
    "per-志": "per-刘志",
}
# 归并后需补的「諱名」别名：卷首提取靠的是諱名（受益/頊/鸾…），
# 源实体的规范名是全名（赵祯/陈顼/萧鸾），不补则卷→帝王映射会失配。
EXTRA_ALIAS = {
    "per-赵祯": ["受益"],
    "per-陈顼": ["頊"],
    "per-萧鸾": ["鸾"],
    "per-刘彧": ["彧"],
    "per-完颜珣": ["宣宗"],
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    print("=" * 72)
    print("帝王实体归并")
    print("=" * 72)
    plan = []
    for src, dst in MERGE.items():
        s = con.execute("SELECT person_id, canonical_name, aliases FROM person WHERE person_id=?",
                        (src,)).fetchone()
        d = con.execute("SELECT person_id, canonical_name, aliases FROM person WHERE person_id=?",
                        (dst,)).fetchone()
        if not s or not d:
            print(f"  跳过 {src} → {dst}（实体不存在）")
            continue
        nc = con.execute("SELECT COUNT(*) FROM claim WHERE subject_id=? OR object_id=?",
                         (src, src)).fetchone()[0]
        nm = con.execute("SELECT COUNT(*) FROM mention WHERE entity_id=?", (src,)).fetchone()[0]
        nr = con.execute("SELECT COUNT(*) FROM relation WHERE from_id=? OR to_id=?",
                         (src, src)).fetchone()[0]
        print(f"  {s['canonical_name']:<8} → {d['canonical_name']:<10} "
              f"论断{nc:>4} 提及{nm:>4} 边{nr:>4}")
        plan.append((src, dst))

    if not args.apply:
        print("\n（dry-run，未写库。加 --apply 执行）")
        con.close()
        return

    bak = Path(DB).with_suffix(".db.bak_merge_emp")
    shutil.copy2(DB, bak)
    print(f"\n  已备份 {bak.name}")

    cur = con.cursor()
    for src, dst in plan:
        # ① 先删源的相关边（避 UNIQUE 冲突）
        cur.execute("DELETE FROM relation WHERE from_id=? OR to_id=?", (src, src))
        # ② 迁移 claim / mention
        cur.execute("UPDATE claim SET subject_id=? WHERE subject_id=?", (dst, src))
        cur.execute("UPDATE claim SET object_id=? WHERE object_id=?", (dst, src))
        cur.execute("UPDATE mention SET entity_id=? WHERE entity_id=?", (dst, src))
        # ③ 迁移 relation 两端
        cur.execute("UPDATE relation SET from_id=? WHERE from_id=?", (dst, src))
        cur.execute("UPDATE relation SET to_id=? WHERE to_id=?", (dst, src))
        # ④ 别名并入目标并去重
        ra = con.execute("SELECT aliases FROM person WHERE person_id=?", (src,)).fetchone()
        da = con.execute("SELECT aliases FROM person WHERE person_id=?", (dst,)).fetchone()
        sa = set(json.loads(ra[0] or "[]"))
        da_set = set(json.loads(da[0] or "[]"))
        merged = sorted(da_set | sa | {src.split("-", 1)[1]}
                        | set(EXTRA_ALIAS.get(dst, [])))
        cur.execute("UPDATE person SET aliases=? WHERE person_id=?",
                    (json.dumps(merged, ensure_ascii=False), dst))
        # ⑤ 删源实体
        cur.execute("DELETE FROM person WHERE person_id=?", (src,))
        print(f"  已合并 {src} → {dst}（别名 {len(sa)} 条并入）")
    con.commit()

    # 复核
    print("\n  复核：")
    print(f"    person 总数 {cur.execute('SELECT COUNT(*) FROM person').fetchone()[0]:,}")
    for src, dst in plan:
        a = con.execute("SELECT COUNT(*) FROM claim WHERE subject_id=?", (dst,)).fetchone()[0]
        print(f"    {dst} 论断数 {a}")
    print(f"    悬空 relation "
          f"{cur.execute('SELECT COUNT(*) FROM relation r LEFT JOIN person p ON p.person_id=r.from_id WHERE p.person_id IS NULL').fetchone()[0]}")
    con.close()


if __name__ == "__main__":
    main()
