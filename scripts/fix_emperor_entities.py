#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 3 步前置（2/2）：帝王实体修缮。

imperial_map.py 的定位能力依赖两件事，本脚本负责把这两件事的地基铺平：
  ① 帝王实体**存在且唯一** —— 否则「卷 → 帝王」会指错人；
  ② 帝王实体的 **dynasty_id 正确** —— imperial_map.match() 按朝代过滤，错标即失配。

实测（2026-11-20 干跑）发现的四类问题：
  A. dynasty_id 错标：耶律阿保机/德光/阮/兀欲/突欲/述律 → five-dynasties（应 liao）；
     per-趙炅 → liao（应 song）；per-宋主炅/頊/禎 → liao、per-宋主桓/钦宗/高宗/主 → jurchen
     （应 song）；per-李恒 → song（实为唐穆宗，应 tang）。
  B. 实体缺失（卷首諱名能抽到，库里查无此人）：
     宋太宗赵炅 → 实体为繁体 per-趙炅（需改朝代）；金太祖完颜旻、元明宗和世㻎（实体写作
     「和世㻋」）、明成祖朱棣（实体写作封号「燕王棣」，且挂着 **88 条 claim**）、
     清宣宗颙琰/文宗旻宁/穆宗奕詝/德宗载淳/宣统载湉（繁体带括号体例，库里全缺）、
     唐睿宗李旦/代宗李豫/穆宗李恒（同名被宋代将领占用）。
  C. 同一帝王裂成多实体（他称/庙号体例）：燕王棣→朱棣、宋主炅→趙炅、宋主頊→赵顼、
     宋主桓+宋钦宗→赵桓、宋主禎→赵祯、宋高宗+宋主→赵构。
  D. 諱名没进 alias：卷首「諱炅」「諱頊」等单字諱名无法命中 canonical「趙炅」「赵顼」。

归并顺序：**先删源边再迁移**（避 relation UNIQUE 约束），并迁移
mention.entity_id / claim.subject_id / claim.object_id / relation 两端 /
person_dynasty 两端。

用法：
  .venv/Scripts/python.exe scripts/fix_emperor_entities.py           # dry-run
  .venv/Scripts/python.exe scripts/fix_emperor_entities.py --apply
"""
import sys, sqlite3, json, argparse, shutil
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

try:
    import opencc
    _T2S = opencc.OpenCC("t2s")
except Exception:
    _T2S = None

DB = ex.DB


def t2s(s):
    return _T2S.convert(s) if (_T2S and s) else s


# ── A. dynasty_id 修正 ───────────────────────────────────────────────
DY_FIX = {
    # 辽太祖/太宗/世宗（另两位）被误判为五代
    "per-耶律阿保机": "liao",
    "per-耶律德光": "liao",
    "per-耶律阮": "liao",
    "per-耶律兀欲": "liao",
    "per-耶律突欲": "liao",
    "per-耶律述律": "liao",
    # 宋太宗（实体是繁体「趙炅」）
    "per-趙炅": "song",
    # 「宋主XX」「宋XX宗」他称帝王，原被扔进辽/金
    "per-宋主炅": "song",
    "per-宋主頊": "song",
    "per-宋主禎": "song",
    "per-宋主桓": "song",
    "per-宋钦宗": "song",
    "per-宋高宗": "song",
    "per-宋主": "song",
    # 完顏阿骨打（金太祖本名）被错标进辽
    "per-完顏阿骨打": "jurchen",
    # ⚠ per-李恒 是**宋代将领**（identity「李寿将为周抚等败于江阳」），不是唐穆宗，
    #   保持 song 不动；唐穆宗另有实体 per-李恒（唐穆宗）。
}

# ── 身份修正（庙号错位） ───────────────────────────────────────────
# 2026-11-20 首轮 CREATE 时把清史稿五帝的庙号整体错位一位，
# 库内已存在庙号正确的实体（per-颙琰（仁宗）…），本轮归并过去并修正 identity。
IDENT_FIX = {
    "per-颙琰（仁宗）": "仁宗（嘉庆皇帝）",
    "per-旻宁（宣宗）": "宣宗（道光皇帝）",
    "per-奕𬣞（文宗）": "文宗（咸丰皇帝）",
    "per-载淳（穆宗）": "穆宗（同治皇帝）",
    "per-载湉（德宗·光绪帝）": "德宗（光绪皇帝）",
}


# ── B. 缺失帝王实体补建 ───────────────────────────────────────────────
# (person_id, canonical_name, 諱名, dynasty_id, identity, note)
CREATE = [
    ("per-朱棣", "朱棣", "棣", "ming", "帝王",
     "明成祖，讳棣，太祖第四子；原库内以封号「燕王棣」立实体，本条为规范实体"),
    ("per-完颜旻", "完颜旻", "旻", "jurchen", "帝王",
     "金太祖，本讳阿骨打，世祖第二子"),
    ("per-和世㻎", "和世㻎", "和世㻎", "yuan", "帝王",
     "元明宗（懿璘质班之兄），原库内写作「和世㻋」（㻋/㻎 异体）"),
    ("per-朱载坻", "朱载坻", "載坻", "ming", "帝王", "明穆宗"),
    ("per-颙琰", "颙琰", "顒琰", "qing", "帝王", "清仁宗（嘉庆皇帝）"),
    ("per-旻宁", "旻宁", "旻寧", "qing", "帝王", "清宣宗（道光皇帝）"),
    ("per-奕詝", "奕詝", "奕詝", "qing", "帝王", "清文宗（咸丰皇帝）"),
    ("per-载淳", "载淳", "載淳", "qing", "帝王", "清穆宗（同治皇帝）"),
    ("per-载湉", "载湉", "載湉", "qing", "帝王", "清德宗（光绪皇帝）"),
    ("per-妥懽帖睦尔", "妥懽帖睦尔", "妥懽帖睦爾", "yuan", "帝王",
     "元顺帝；原库内写作「妥懽帖木尔」「妥懽帖木耳」两种异写"),
    ("per-李旦", "李旦", "旦", "tang", "帝王", "唐睿宗"),
    ("per-李豫", "李豫", "豫", "tang", "帝王", "唐代宗"),
    ("per-李恒（唐穆宗）", "李恒（唐穆宗）", "恆", "tang", "帝王",
     "唐穆宗，恒字；库内「李恒」被同名宋代将领占用，故加限定语"),
]


# ── C. 同一帝王归并 ─────────────────────────────────────────────────
MERGE = {
    "per-燕王棣": "per-朱棣",
    "per-宋主炅": "per-趙炅",
    "per-宋主頊": "per-赵顼",
    "per-宋主桓": "per-赵桓",
    "per-宋钦宗": "per-赵桓",
    "per-宋主禎": "per-赵祯",
    "per-宋高宗": "per-赵构",
    "per-宋主": "per-赵构",
    "per-和世㻋": "per-和世㻎",
    "per-完顏阿骨打": "per-完颜阿骨打",
    "per-永濟": "per-完颜永济",
    # 清史稿五帝：首轮新建的庙号错位实体 → 库内庙号正确的实体
    "per-颙琰": "per-颙琰（仁宗）",
    "per-旻宁": "per-旻宁（宣宗）",
    "per-奕詝": "per-奕𬣞（文宗）",
    "per-载淳": "per-载淳（穆宗）",
    "per-载湉": "per-载湉（德宗·光绪帝）",
    # 元顺帝：两种异写并到规范实体
    "per-妥懽帖木尔": "per-妥懽帖睦尔",
    "per-妥懽帖木耳": "per-妥懽帖睦尔",
    # 奕詝的两个重复实体
    "per-奕𬣞（皇四子·文宗）": "per-奕𬣞（文宗）",
}


# ── D. 在位帝王的諱名补 alias（供卷首「諱X」定位） ──────────────────
# person_id -> 追加的 alias（简体名 + 繁体諱名 + 常见异写）
EXTRA_ALIAS = {
    "per-赵匡胤": ["匡胤"],
    "per-趙炅": ["炅", "赵炅", "宋太宗"],
    "per-赵祯": ["禎", "赵祯", "宋仁宗"],
    "per-赵恒": ["恆", "恒", "德昌", "德昌", "宋真宗"],
    "per-赵曙": ["曙", "宋英宗"],
    "per-赵顼": ["頊", "赵顼", "宋神宗"],
    "per-赵煦": ["煦", "宋哲宗"],
    "per-赵佶": ["佶", "宋徽宗"],
    "per-赵桓": ["桓", "宋钦宗"],
    "per-赵构": ["構", "宋高宗", "赵构"],
    "per-赵昚": ["昚", "宋孝宗"],
    "per-赵惇": ["惇", "宋光宗"],
    "per-赵扩": ["擴", "宋宁宗"],
    "per-赵昀": ["昀", "宋理宗"],
    "per-赵禥": ["禥", "宋度宗"],
    "per-赵昺": ["昺", "宋少帝"],
    "per-耶律阿保机": ["億", "耶律億", "辽太祖"],
    "per-耶律德光": ["德光", "辽太宗"],
    "per-耶律阮": ["阮", "辽世宗"],
    "per-耶律璟": ["璟", "辽穆宗"],
    "per-耶律贤": ["賢", "辽景宗"],
    "per-耶律隆绪": ["隆緒", "辽圣宗"],
    "per-耶律宗真": ["宗真", "辽兴宗"],
    "per-耶律洪基": ["洪基", "辽道宗"],
    "per-耶律延禧": ["延禧", "辽天祚帝"],
    "per-完颜旻": ["旻", "完颜阿骨打", "阿骨打", "金太祖"],
    "per-完颜晟": ["晟", "完颜吴乞买", "金太宗"],
    "per-完颜亶": ["亶", "完颜合剌", "金熙宗"],
    "per-完颜亮": ["迪古乃", "完颜迪古乃", "金海陵王"],
    "per-完颜雍": ["雍", "金世宗"],
    "per-完颜璟": ["璟", "金章宗"],
    "per-完颜永济": ["永濟", "完颜兴胜", "金卫绍王"],
    "per-完颜阿骨打": ["阿骨打", "完顏阿骨打"],
    "per-完颜珣": ["珣", "金宣宗"],
    "per-完颜宗峻": ["宗峻", "完颜绳果", "金徽宗"],
    "per-完颜宗尧": ["宗堯", "完颜宗辅", "金睿宗"],
    "per-铁木真": ["鐵木真", "成吉思汗"],
    "per-窝阔台": ["窩闊台", "元太宗"],
    "per-蒙哥": ["元宪宗"],
    "per-忽必烈": ["元世祖"],
    "per-铁穆耳": ["鐵穆耳", "元仁宗"],
    "per-海山": ["元武宗"],
    "per-爱育黎拔力八达": ["愛育黎拔", "元睿宗"],
    "per-硕德八剌": ["碩德八剌", "元英宗"],
    "per-也孙铁木儿": ["也孫鐵木", "元泰定帝"],
    "per-和世㻎": ["和世", "元明宗"],
    "per-图帖睦尔": ["圖帖睦爾", "元文宗"],
    "per-懿璘质班": ["懿璘質班", "元宁宗"],
    "per-朱元璋": ["元璋", "明太祖"],
    "per-朱允炆": ["允炆", "明建文帝"],
    "per-朱棣": ["棣", "燕王棣", "明成祖"],
    "per-朱高炽": ["高熾", "明仁宗"],
    "per-朱瞻基": ["瞻基", "明宣宗"],
    "per-朱祁镇": ["祁鎮", "明英宗"],
    "per-朱祁钰": ["祁鈺", "明代宗"],
    "per-朱见深": ["見深", "明宪宗"],
    "per-朱祐樘": ["祐樘", "明孝宗"],
    "per-朱厚照": ["厚照", "明武宗"],
    "per-朱厚熜": ["厚熜", "明世宗"],
    "per-朱载坻": ["載坻", "明穆宗"],
    "per-朱翊钧": ["翊鈞", "明神宗"],
    "per-朱由校": ["由校", "明熹宗"],
    "per-朱由检": ["由檢", "明庄烈帝"],
    "per-努尔哈齐": ["努爾哈齊", "清太祖"],
    "per-皇太极": ["皇太極", "清太宗"],
    "per-福临（世祖章皇帝）": ["福臨", "清世祖"],
    "per-玄烨（圣祖）": ["玄燁", "清圣祖"],
    "per-胤禛（世宗）": ["胤禛", "清世宗"],
    "per-弘历（高宗）": ["弘曆", "清高宗"],
    "per-颙琰（仁宗）": ["顒琰", "颙琰", "清仁宗"],
    "per-旻宁（宣宗）": ["旻寧", "旻宁", "清宣宗"],
    "per-奕𬣞（文宗）": ["奕詝", "奕𬣞", "清文宗"],
    "per-载淳（穆宗）": ["載淳", "载淳", "清穆宗"],
    "per-载湉（德宗·光绪帝）": ["載湉", "载湉", "清德宗", "光绪"],
    "per-妥懽帖睦尔": ["妥懽帖睦爾", "妥懽贴睦尔", "妥懽帖木尔", "妥懽帖木耳", "元顺帝"],
    "per-李渊": ["淵", "唐高祖"],
    "per-李世民": ["世民", "唐太宗"],
    "per-李治": ["治", "唐高宗"],
    "per-武则天": ["曌", "唐则天后"],
    "per-李显": ["顯", "唐中宗"],
    "per-李旦": ["旦", "唐睿宗"],
    "per-李隆基": ["隆基", "唐玄宗"],
    "per-李亨": ["亨", "唐肃宗"],
    "per-李豫": ["豫", "唐代宗"],
    "per-李适": ["適", "唐德宗"],
    "per-李诵": ["誦", "唐顺宗"],
    "per-李纯": ["純", "唐宪宗"],
    "per-李恒（唐穆宗）": ["恆", "唐穆宗"],
    "per-李湛（唐敬宗）": ["湛", "唐敬宗"],
    "per-李昂": ["昂", "唐文宗"],
    "per-李炎": ["炎", "唐武宗"],
    "per-李忱": ["忱", "唐宣宗"],
    "per-李漼": ["漼", "唐懿宗"],
    "per-李儇": ["儇", "唐僖宗"],
    "per-李晔": ["曄", "唐昭宗"],
    "per-李柷": ["柷", "唐哀帝"],
}


def load_alias(con, pid):
    row = con.execute("SELECT aliases FROM person WHERE person_id=?", (pid,)).fetchone()
    return set(json.loads(row[0] or "[]")) if row else set()


def save_alias(con, pid, al):
    con.execute("UPDATE person SET aliases=? WHERE person_id=?",
                (json.dumps(sorted(set(al)), ensure_ascii=False), pid))


# ── E. 在位帝王的繁简分裂自动归并 ───────────────────────────────────
# 全库有 594 组「繁简/同名分裂」（1196 个实体），整体归并超出本步范围。
# 但**在位帝王**的分裂会直接污染「卷 → 帝王」匹配（同一名字两个实体都是候选，
# 置信度被误判成 mid），且前端人物页会显示成好几个人。
# 做法：以 EXTRA_ALIAS 的 key 为「在位帝王白名单」，凡 t2s(规范名) 相同者，
#       把繁体侧并入简体侧（简体侧是库内主流写法）。
def emperor_siblings(con):
    """返回 [(待归并id, 目标id)]，仅限在位帝王白名单内的繁简同名义体。"""
    canon = {}
    for pid, c in con.execute("SELECT person_id, canonical_name FROM person"):
        canon.setdefault(t2s(c or ""), []).append((pid, c or ""))
    white = set(EXTRA_ALIAS)
    out = []
    for key, group in canon.items():
        # 组内简体侧（t2s 后不变）与繁体侧
        simp = [(p, c) for p, c in group if is_simp(c)]
        trad = [(p, c) for p, c in group if not is_simp(c)]
        if not simp or not trad:
            continue
        # 只处理白名单里的实体（两侧至少一侧在白名单）
        hit_s = [x for x in simp if x[0] in white]
        hit_t = [x for x in trad if x[0] in white]
        if not hit_s and not hit_t:
            continue
        tgt = (hit_s or simp)[0][0]
        for p, c in trad:
            if p == tgt:
                continue
            out.append((p, tgt))
    return out


def is_simp(s):
    """是否已是简体（t2s 后不变）。"""
    return t2s(s or "") == (s or "")


def do_merge(con, src, dst):
    """把实体 src 并入 dst：删源边 → 迁移 claim/mention/relation/person_dynasty
    → 并别名 → 删源实体。"""
    cur = con.cursor()
    # ① 先删源的相关边（避 UNIQUE 冲突）
    cur.execute("DELETE FROM relation WHERE from_id=? OR to_id=?", (src, src))
    # ② 迁移 claim / mention
    cur.execute("UPDATE claim SET subject_id=? WHERE subject_id=?", (dst, src))
    cur.execute("UPDATE claim SET object_id=? WHERE object_id=?", (dst, src))
    cur.execute("UPDATE mention SET entity_id=? WHERE entity_id=?", (dst, src))
    # ③ 迁移 relation 两端（逐边 DELETE + INSERT OR REPLACE，避开 UNIQUE 冲突）
    rows = cur.execute("SELECT relation_id, from_type, from_id, rel_type, to_type, to_id, "
                        "claim_id, weight, source_id, dynasty_id, evidence_type "
                        "FROM relation WHERE from_id=? OR to_id=?",
                        (src, src)).fetchall()
    for r in rows:
        nf = dst if r[2] == src else r[2]
        nt = dst if r[5] == src else r[5]
        nid = "rel-" + ex._md5(f"{nf}|{r[3]}|{nt}|{r[6]}")[:16]
        cur.execute("DELETE FROM relation WHERE relation_id=?", (r[0],))
        cur.execute(
            """INSERT OR REPLACE INTO relation(relation_id, from_type, from_id, rel_type,
                   to_type, to_id, claim_id, weight, source_id, dynasty_id, evidence_type)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (nid, r[1], nf, r[3], r[4], nt, r[6], r[7], r[8], r[9], r[10]))
    # ④ 别名并入目标
    sa = load_alias(con, src)
    da = load_alias(con, dst)
    save_alias(con, dst, da | sa | {src.split("-", 1)[1]})
    cur.execute("DELETE FROM person WHERE person_id=?", (src,))
    # ⑤ person_dynasty 迁移
    rows = cur.execute("SELECT dynasty_id, n_claim, n_mention, n_total, is_primary "
                        "FROM person_dynasty WHERE person_id=?", (src,)).fetchall()
    for r in rows:
        cur.execute(
            """INSERT INTO person_dynasty(person_id, dynasty_id, n_claim, n_mention,
                   n_total, is_primary) VALUES(?,?,?,?,?,?)
               ON CONFLICT(person_id, dynasty_id) DO UPDATE SET
                   n_claim=n_claim+excluded.n_claim,
                   n_mention=n_mention+excluded.n_mention,
                   n_total=n_total+excluded.n_total""",
            (dst, r[0], r[1], r[2], r[3], r[4]))
    cur.execute("DELETE FROM person_dynasty WHERE person_id=?", (src,))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    print("=" * 74)
    print("帝王实体修缮")
    print("=" * 74)

    # ── A. dynasty 修正 ──
    print("\n[A] dynasty_id 修正")
    for pid, dy in DY_FIX.items():
        r = con.execute("SELECT canonical_name, dynasty_id FROM person WHERE person_id=?",
                        (pid,)).fetchone()
        if not r:
            print(f"    跳过 {pid}（实体不存在）")
            continue
        if r["dynasty_id"] == dy:
            print(f"    {pid:<22} 已是 {dy}，跳过")
            continue
        print(f"    {pid:<22} {r['dynasty_id']} → {dy}")
        if args.apply:
            con.execute("UPDATE person SET dynasty_id=? WHERE person_id=?", (dy, pid))

    # ── B. 补建缺失实体 ──
    print("\n[B] 补建缺失帝王实体")
    pending_created = set()
    for pid, name, hui, dy, ident, note in CREATE:
        exists = con.execute("SELECT 1 FROM person WHERE person_id=?", (pid,)).fetchone()
        if exists:
            print(f"    跳过 {pid}（已存在）")
            continue
        al = sorted(set([name, hui, t2s(hui)]))
        print(f"    新建 {pid:<22} {name:<16} 諱={hui}  [{dy}]")
        pending_created.add(pid)
        if args.apply:
            con.execute(
                """INSERT INTO person(person_id, canonical_name, display_name, surname,
                       given_name, aliases, dynasty_id, identity, is_disputed, note)
                   VALUES(?,?,?,?,?,?,?,?,0,?)""",
                (pid, name, name, name[0] if len(name) > 1 else None,
                 t2s(hui) if hui else None,
                 json.dumps(al, ensure_ascii=False), dy, ident, note))

    # ── C. 归并 ──
    print("\n[C] 同帝王归并")
    plan = []
    for src, dst in MERGE.items():
        s = con.execute("SELECT person_id, canonical_name FROM person WHERE person_id=?",
                        (src,)).fetchone()
        d = con.execute("SELECT person_id, canonical_name FROM person WHERE person_id=?",
                        (dst,)).fetchone()
        if not s:
            print(f"    跳过 {src} → {dst}（源实体不存在）")
            continue
        if not d and dst not in pending_created:
            print(f"    跳过 {src} → {dst}（目标实体不存在）")
            continue
        nc = con.execute("SELECT COUNT(*) FROM claim WHERE subject_id=? OR object_id=?",
                         (src, src)).fetchone()[0]
        nm = con.execute("SELECT COUNT(*) FROM mention WHERE entity_id=?", (src,)).fetchone()[0]
        nr = con.execute("SELECT COUNT(*) FROM relation WHERE from_id=? OR to_id=?",
                         (src, src)).fetchone()[0]
        dname = d["canonical_name"] if d else dst
        print(f"    {s['canonical_name']:<10} → {dname:<18} "
              f"论断{nc:>4} 提及{nm:>4} 边{nr:>4}")
        plan.append((src, dst))

    if args.apply:
        cur = con.cursor()
        for src, dst in plan:
            do_merge(con, src, dst)

    # ── D. 諱名补 alias ──
    print("\n[D] 在位帝王补諱名 alias")
    for pid, extra in EXTRA_ALIAS.items():
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (pid,)).fetchone():
            print(f"    跳过 {pid}（实体不存在）")
            continue
        cur_al = load_alias(con, pid)
        add = [a for a in extra if a not in cur_al]
        if not add:
            continue
        print(f"    {pid:<24} +{len(add)}: {'、'.join(add)}")
        if args.apply:
            save_alias(con, pid, cur_al | set(add))

    # ── E. 在位帝王繁简归并 ──
    print("\n[E] 在位帝王繁简归并")
    sib = emperor_siblings(con)
    for src, dst in sib:
        s = con.execute("SELECT canonical_name FROM person WHERE person_id=?", (src,)).fetchone()
        d = con.execute("SELECT canonical_name FROM person WHERE person_id=?", (dst,)).fetchone()
        if not s or not d:
            continue
        nc = con.execute("SELECT COUNT(*) FROM claim WHERE subject_id=? OR object_id=?",
                         (src, src)).fetchone()[0]
        print(f"    {s[0]:<14} → {d[0]:<14} (论断{nc})")
    if args.apply:
        for src, dst in sib:
            if con.execute("SELECT 1 FROM person WHERE person_id=?", (src,)).fetchone():
                do_merge(con, src, dst)
        print(f"    已归并 {len(sib)} 组")

    # ── F. identity 修正（庙号错位） ──
    print("\n[F] 在位帝王 identity 修正")
    for pid, ident in IDENT_FIX.items():
        r = con.execute("SELECT canonical_name, identity FROM person WHERE person_id=?",
                        (pid,)).fetchone()
        if not r:
            print(f"    跳过 {pid}（实体不存在）")
            continue
        if r["identity"] == ident:
            continue
        print(f"    {r['canonical_name']:<16} {r['identity']} → {ident}")
        if args.apply:
            con.execute("UPDATE person SET identity=? WHERE person_id=?", (ident, pid))

    if not args.apply:
        print("\n（dry-run，未写库。加 --apply 执行）")
        con.close()
        return

    con.commit()
    print("\n  已写库。复核：")
    print(f"    person 总数 {con.execute('SELECT COUNT(*) FROM person').fetchone()[0]:,}")
    print(f"    悬空 relation "
          f"{con.execute('SELECT COUNT(*) FROM relation r LEFT JOIN person p ON p.person_id=r.from_id WHERE p.person_id IS NULL').fetchone()[0]}")
    for pid in ["per-朱棣", "per-完颜旻", "per-和世㻎", "per-趙炅", "per-赵构", "per-赵桓"]:
        r = con.execute("SELECT canonical_name, dynasty_id FROM person WHERE person_id=?",
                        (pid,)).fetchone()
        print(f"    {pid:<20} {r['canonical_name'] if r else '—'}")
    con.close()


if __name__ == "__main__":
    main()
