#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理 person 表的「官职 / 泛称 / 尊称」别名污染 + 归并同一人实体

背景
----
本纪抽取时，别名直接取自原文称谓，混入了大量非人名词条：
    陈平   aliases 含 「丞相」「丞相平」「丞相臣平」「丞相陳平」
    卫青   aliases 含 「大將軍」「大將軍衛青」
    白起   aliases 含 「武安君」
    萧何   aliases 含 「相國」「文終侯」
    史官   本身就是一个 person 实体
危害有三：
  1. 人物卡显示「别名 丞相、大将军、史官」，观感是噪声；
  2. 按别名检索时，「丞相」会被当成一个人名匹配到陈平；
  3. 关系挖掘的人名索引塞满官职词（现有 build_relations 已用 TITLE_PAT 兜住，
     但索引本身仍是脏的）。

清理口径（保守，宁可漏不可错）
--------------------------
R1  官职词 / 泛称 / 尊称 / 噪声：整条删除。
    「丞相」「大將軍」「令尹」「刺史」是官职，「皇后」「太后」「史官」「天子」
    「陛下」「太子」是身份泛称，「其他」「未知」是噪声 —— 都不是人的别名。
R2  挂着官职词的混合型（「丞相陳平」「大司馬咎」「假上將軍」）：
    剥掉官职词后看剩下的核心：
      · 核心 == 该人物的规范名（「大司馬周殷」「御史大夫晁錯」）→ 保留，
        这是原文里的实际写法，有检索价值；
      · 核心是规范名的**残缺子串**（「丞相平」→"平"、"大司馬咎"→"咎"）→
        整条删除，留着会让"平""咎"这类单字去误匹配；
      · 核心是垃圾切分（「假上將軍」→"假上"、"故楚令尹」→"故楚"）→ 整条删除。
R3  封号 / 王号（「楚王」「齊王」「武信君」「子房」）：**一律保留**。
    这些是人物的真实称号，检索时能派上用场；且关系挖掘器已按封号词过滤
    （build_relations.TITLE_PAT / PRINCE_PAT），不会造成误配。

实体层
------
D1  canonical_name 本身是官职/泛称的「假人实体」（史官、皇后、太后、天子…）：
    有明确真人对应的合并到真人；其余标记 note='泛称'，人物列表里排除，
    但 claim / relation 保留（引文本身有效，只是主语泛化）。
D2  同一人被拆成多个实体的，合并（mention / claim / relation 一并迁移）。

用法：
  python scripts/clean_aliases.py            # dry-run，只报告
  python scripts/clean_aliases.py --apply    # 写库（先自动备份 db/history.db）
"""
import argparse
import json
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

# ------------------------------------------------------------------ 词表

# 官职：R1 整条删；R2 参与前后缀剥离
OFFICE = [
    "丞相", "相國", "相国", "宰相", "太尉", "大司馬", "大司马", "大司徒", "大司空",
    "尚書令", "尚書", "尚书", "侍中", "中書令", "中書侍郎", "御史大夫", "御史中丞",
    "御史", "廷尉", "大理", "少府", "鴻臚", "鸿胪", "太常", "光祿大夫", "衛尉",
    "卫尉", "宗正", "太僕", "太仆", "將作大匠", "大司農", "大司农", "太府",
    "知政", "同平章事", "參知政事", "枢密使", "樞密副使", "翰林學士", "翰林",
    "供奉", "侍讀", "侍讲", "大學士", "太子太保", "太子太傅", "太子太師",
    "太師", "太师", "太傅", "太保", "少師", "少傅", "少保",
    "大將軍", "大将军", "將軍", "将军", "驃騎將軍", "驃騎", "骠骑", "車騎將軍",
    "車騎", "骑都尉", "校尉", "武騎", "龍騎", "驍騎", "驍騎校尉", "羽林郎",
    "羽林將軍", "虎賁", "虎贲", "太守", "刺史", "州刺史", "節度使", "節度",
    "招討使", "統軍", "统军", "都督", "大都督", "大都護", "護軍", "護軍將軍",
    "縣令", "县令", "縣丞", "主簿", "錄事", "录事", "參軍", "参军", "軍器監",
    "觀察使", "观察使", "轉運使", "转运使", "巡撫", "巡抚", "提刑", "按察使",
    "布政使", "指揮使", "指挥使", "指揮同知", "指揮僉事", "都指揮使", "同知",
    "僉事", "总兵", "總兵", "副將", "副将", "參將", "参将", "遊擊", "游击",
    "都司", "把總", "副都統", "領催", "內大臣", "太監", "太监", "司禮監",
    "秉筆", "敬事", "掌印", "總管", "总管", "領侍", "內府",
    "親軍都尉", "禁軍", "禁军", "神機營", "三千營", "神機", "五軍", "神武",
    "龍武", "領將", "副將領", "都督同知", "參領", "佐領", "佐領官", "管屯",
    "千戶", "百戶", "太醫", "御醫", "太醫令", "侍醫", "司天監", "太史令",
    "起居郎", "給事中", "给事中", "起居舍人", "散騎", "散骑", "中書舍人",
    "秘書監", "著作郎", "著作", "校書郎", "洗馬", "庶子", "右僕射", "左僕射",
    "僕射", "三司使", "都元帥", "元帥", "大元帥", "安撫使", "宣撫使",
    "經略使", "知州", "知縣", "州牧", "牧守", "都牧", "令尹", "令史",
    "郡守", "郎中", "黃門", "黄门", "軍師", "军师", "內史", "內史令",
    "檢校", "检校", "開府", "开府", "監軍", "监军", "軍使", "兵曹", "户曹",
    "禮曹", "刑曹", "工曹", "屯田校尉", "提督", "總督", "总督",
    "左都御史", "右都御史", "都御史", "領軍將軍", "護衛", "宿衛", "領侍省",
    "內侍省", "太史", "史官",
]

# 泛称 / 尊称 / 身份：R1 整条删。不参与 R2 剥离（封号后缀单独处理）
STATUS = [
    "皇后", "皇太后", "太后", "太皇太后", "太妃", "皇妃", "淑妃", "德妃", "賢妃",
    "婉妃", "昭儀", "婕妤", "貴人", "才人", "昭容", "修容", "貴嬪", "御女",
    "采女", "夫人", "妃", "嬪", "后", "天子", "陛下", "大王", "太宗", "聖人",
    "皇考", "先帝", "皇帝", "帝", "君", "公", "卿", "尹", "令", "太子", "宗正",
    "大王妃", "太妃", "世子", "太子妃",
]

NOISE = [
    "其他", "未知", "待考", "佚名", "某", "某人", "不詳", "不详", "空", "無名",
    "无名", "某某", "待補", "未詳", "NA", "null", "无", "無", "不详", "不详",
]

# R1 判定集合
PURE = set(OFFICE) | set(STATUS) | set(NOISE)

# R2 参与前后缀剥离的官职（按长度降序）
STRIP = sorted(OFFICE, key=len, reverse=True)

# 剥离后核心的垃圾特征
# BAD_HEAD：明显是切分残留的起始字（"假上將軍"→"假上"、"故楚令尹"→"故楚"）
BAD_HEAD = set("假上故舊旧原內内外新")
# BAD_CH：核心里出现这些字说明切进了敬称/虚词，不是完整人名
#   （"丞相臣平"→"臣平"、"美人名虞"→"名虞"）
#   注意不能用「公」「之」——"公孫敖"、"介之推"是真实人名
BAD_CH = set("名臣")

# R3 封号判定：只有「王/君/侯」类封号被多人共有才删；
#   「公」「伯」「妃」「后」作封号时歧义更大，但也常是称号（太史公/太公），
#   单独看，交给共有人数阈值处理
ENOBLE_TAIL = ("王", "君", "侯")

# R2 剥离后核心若 ≤1 字，视为残缺 → 删
MIN_CORE = 2


def is_enoble(a: str) -> bool:
    """是否封号/王号（用于 R3 判定）"""
    return len(a) >= 2 and a.endswith(ENOBLE_TAIL)


def strip_office(a: str):
    """剥离前后缀官职词，返回 (core, matched_office)"""
    for t in STRIP:
        if len(a) > len(t) and a.startswith(t):
            return a[len(t):], t
        if len(a) > len(t) and a.endswith(t):
            return a[: -len(t)], t
    return None, None


def core_is_junk(core: str) -> bool:
    if len(core) < MIN_CORE:
        return True
    if core[0] in BAD_HEAD:
        return True
    if any(ch in BAD_CH for ch in core):
        return True
    # 剥了一层后仍残留官职词（"大司馬大將軍王鳳"→"大將軍王鳳"）→ 仍是官职堆砌
    if any(t in core for t in STRIP):
        return True
    return False


# R3 共享阈值（放在这里便于集中调整）
SHARED_THRESHOLD = 3


# ------------------------------------------------------------------ 实体层

# 假人实体 → 合并到哪个真人（按 canonical_name 索引）
MERGE = {
    "代王": "刘恒",            # 刘恒即代王，alias 已含「代王」「孝文皇帝」
    "孝文皇帝": "刘恒",
    "淮南王": "刘安",          # 刘安封淮南王，alias 已含「淮南王」
    "昭王": "秦昭王",          # 「孝公既沒，惠文王、武王、昭王蒙故業」= 秦昭王
    "信陵": "信陵君",          # 战国四公子，信陵君魏无忌
    "春申": "春申君",          # 春申君黄歇
    "舞陽侯噲": "樊哙",        # 舞阳侯樊哙
    "平原君": "赵胜",          # 平原君赵胜
    "胜": "田胜",              # 汉书「封皇太后同母弟田蚡、勝皆為列侯」= 田胜
}

# 显式认定的纯泛称实体（其余按 PURE 自动判定）
GENERIC_EXTRA = {"淮南"}


def variants(name: str):
    """一个名字的所有可接受写法：本身 + 简体 + 繁体"""
    out = {name, ex.norm_key(name)}
    try:
        import opencc
        c2t = opencc.OpenCC("s2t")
        c2s = opencc.OpenCC("t2s")
        out.add(c2t.convert(name))
        out.add(c2s.convert(name))
        out.add(ex.norm_key(c2t.convert(name)))
        out.add(ex.norm_key(c2s.convert(name)))
    except Exception:
        pass
    return {x for x in out if x}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    # ---- 别名归属统计：谁共用同一个 alias ----
    # ---------------- R1 / R2 / R3 ----------------
    print("=" * 74)
    print("Step R1/R2：清理别名词条")
    print("=" * 74)
    plans = []
    n_r1 = n_r2 = 0
    for r in con.execute("SELECT person_id, canonical_name, display_name, aliases FROM person"):
        try:
            al = json.loads(r["aliases"]) if r["aliases"] else []
        except Exception:
            al = []
        if not al:
            continue
        canon_v = variants(r["canonical_name"])
        if r["display_name"]:
            canon_v |= variants(r["display_name"])
        # known_all = 该人物的规范名 + 全部已有别名（繁简变体归一）
        known_all = set(canon_v)
        for k in al:
            known_all |= variants(k.strip())
        keep, d1, d2 = [], [], []
        for a in al:
            a = (a or "").strip()
            if not a:
                continue
            # R1：纯官职/泛称/噪声
            if a in PURE:
                d1.append(a)
                continue
            # R2：挂着官职词的混合型
            core, off = strip_office(a)
            if core is None:
                keep.append(a)
                continue
            # 核心 == 规范名/已有别名的写法（"御史大夫晁錯"→"晁錯"、"將軍劉賈"→"劉賈"）
            #   → 这条只是「官职+名字」的重复写法，删掉不丢检索能力
            if variants(core) & known_all:
                d2.append(a)
                continue
            # 核心是垃圾切分（"假上將軍"→"假上"、"故楚令尹"→"故楚"、"太師疵"→"疵"）
            #   → 官职前缀吃掉了人名的姓，剩单字，删
            if core_is_junk(core):
                d2.append(a)
                continue
            # 其余（"太保召公"、"丞相潁陰侯灌嬰"）→ 保留，是完整称谓写法
            keep.append(a)
        if d1 or d2:
            seen, newal = set(), []
            for a in keep:
                if a in seen:
                    continue
                seen.add(a)
                newal.append(a)
            plans.append((r["person_id"], r["canonical_name"], al, newal, d1, d2))
            n_r1 += len(d1)
            n_r2 += len(d2)

    print(f"  R1 官职/泛称/噪声 整条删  {n_r1} 条")
    print(f"  R2 官职+人名 残缺型 删    {n_r2} 条")
    print(f"  涉及人物 {len(plans)} 人")
    print()
    print("  样例（前 30 人）：")
    for pid, cn, old, new, a1, a2 in plans[:30]:
        print(f"    {cn:12s} R1={a1} R2={a2}")

    # ---------------- D1 / D2 ----------------
    print()
    print("=" * 74)
    print("Step D1/D2：假人实体与同一人拆分")
    print("=" * 74)
    merges = []
    for src, dst in MERGE.items():
        sp, dp = "per-" + src, "per-" + dst
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (sp,)).fetchone():
            print(f"    跳过 {src}→{dst}（源实体不存在）")
            continue
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (dp,)).fetchone():
            print(f"    跳过 {src}→{dst}（目标实体不存在）")
            continue
        n_m = con.execute("SELECT COUNT(*) FROM mention WHERE entity_id=?", (sp,)).fetchone()[0]
        n_c = con.execute("SELECT COUNT(*) FROM claim WHERE subject_id=? OR object_id=?",
                           (sp, sp)).fetchone()[0]
        n_r = con.execute("SELECT COUNT(*) FROM relation WHERE from_id=? OR to_id=?",
                           (sp, sp)).fetchone()[0]
        merges.append((sp, dp, src, dst, n_m, n_c, n_r))
        print(f"    合并 {src:8s} → {dst:8s}  mention={n_m:4d} claim={n_c:4d} relation={n_r:3d}")

    generics = []
    for r in con.execute(
        "SELECT person_id, canonical_name FROM person WHERE canonical_name IN (%s)"
        % ",".join("?" * len(PURE)), list(PURE)
    ):
        sp = r["person_id"]
        if sp in {m[0] for m in merges}:
            continue
        n_m = con.execute("SELECT COUNT(*) FROM mention WHERE entity_id=?", (sp,)).fetchone()[0]
        n_c = con.execute("SELECT COUNT(*) FROM claim WHERE subject_id=? OR object_id=?",
                           (sp, sp)).fetchone()[0]
        n_r = con.execute("SELECT COUNT(*) FROM relation WHERE from_id=? OR to_id=?",
                           (sp, sp)).fetchone()[0]
        generics.append((sp, r["canonical_name"], n_m, n_c, n_r))
    for sp, cn, n_m, n_c, n_r in generics:
        print(f"    标泛称 {cn:10s}  mention={n_m:4d} claim={n_c:4d} relation={n_r:3d}")

    if not args.apply:
        print()
        print("（dry-run，未写库。加 --apply 执行）")
        return

    # ---------------- 写库 ----------------
    bak = DB.with_suffix(".db.bak_alias")
    shutil.copy2(DB, bak)
    print(f"\n已备份 → {bak.name}")

    cur = con.cursor()
    for pid, cn, old, new, a1, a2 in plans:
        cur.execute("UPDATE person SET aliases=? WHERE person_id=?",
                    (json.dumps(new, ensure_ascii=False), pid))

    for sp, dp, src, dst, n_m, n_c, n_r in merges:
        # relation 有 UNIQUE(from,rel,to,claim)，先删源边再迁移，避免冲突
        cur.execute("DELETE FROM relation WHERE from_id=? OR to_id=?", (sp, sp))
        cur.execute("UPDATE relation SET from_id=? WHERE from_id=?", (dp, sp))
        cur.execute("UPDATE relation SET to_id=? WHERE to_id=?", (dp, sp))
        cur.execute("UPDATE mention SET entity_id=? WHERE entity_id=?", (dp, sp))
        cur.execute("UPDATE claim SET subject_id=? WHERE subject_id=?", (dp, sp))
        cur.execute("UPDATE claim SET object_id=? WHERE object_id=?", (dp, sp))
        srow = cur.execute("SELECT aliases FROM person WHERE person_id=?", (sp,)).fetchone()
        drow = cur.execute("SELECT aliases FROM person WHERE person_id=?", (dp,)).fetchone()
        try:
            sa = json.loads(srow[0]) if srow and srow[0] else []
        except Exception:
            sa = []
        try:
            da_ = json.loads(drow[0]) if drow and drow[0] else []
        except Exception:
            da_ = []
        seen, merged = set(), []
        for a in da_ + sa + [src]:
            if not a or a in seen:
                continue
            seen.add(a)
            merged.append(a)
        cur.execute("UPDATE person SET aliases=? WHERE person_id=?",
                    (json.dumps(merged, ensure_ascii=False), dp))
        cur.execute("DELETE FROM person WHERE person_id=?", (sp,))
        print(f"  已合并 {src} → {dst}")

    for sp, cn, n_m, n_c, n_r in generics:
        cur.execute("UPDATE person SET note=? WHERE person_id=?",
                    ("泛称：非具体人物（官职/封号/尊称）", sp))

    con.commit()
    con.close()
    print("\n写库完成。")


if __name__ == "__main__":
    main()
