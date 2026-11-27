#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 3 步：帝王—臣下专项边。

背景：本纪体裁「某人被授某官 / 奉某诏 / 迁某职」= **该朝皇帝授官**。
这类陈述的引文里**通常只出现臣下一个名字**（帝王名往往省略），
所以「引文里要有 2+ 人名才能建关系边」这条通则在本纪上失效 ——
而这恰恰是唐后人物（T 五代 / 宋辽金元明清）关系为零的根因：
唐前人物靠列传/实录的对话与奏议还能抽出双边，唐后本纪是纯编年实录。

本脚本用**语境证据**（evidence_type='context'）补这批边：
  · 目标端 = 该卷的在位帝王（由 scripts/imperial_map.py 定位，216 卷 100% 正确）
  · 源端   = 该段「官职/事件/施政」类 claim 的主语（本人）
  · 证据来自「本纪纪年语境」——该条记录发生在某帝在位期间，且是「某人任某职」

⚠ 风险控制：
  1. **剔除卷首世系段**。本纪卷首是帝王生平/世系（如宋史卷一前 11 段是
     宣祖、昭祖、庄祖的世系），这些段里的授官是**祖辈/前朝**的事，
     挂在本卷帝王身上会张冠李戴。实测世系段占比仅 1~6%（宋 2%/辽 1%/
     金 3%/元 6%/明 3%/清 1%），剔除后误判率可控。
  2. **要求主语确实在该段出现**（mention 表判定），排除 LLM 抽取时的挂靠错位。
  3. **排除帝本人**、泛称实体、已有引文实证边的组合。
  4. 同一 (臣下, 帝王) 只保留一条边（取第一条 claim），避免刷边。

用法：
  .venv/Scripts/python.exe scripts/build_emperor_relations.py            # 干跑
  .venv/Scripts/python.exe scripts/build_emperor_relations.py --apply    # 写库
  .venv/Scripts/python.exe scripts/build_emperor_relations.py --sample 30  # 抽样检查
"""
import sys, sqlite3, json, argparse, re, collections
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex
import era_map as E

try:
    import opencc
    _T2S = opencc.OpenCC("t2s")
except Exception:
    _T2S = None


def t2s(s):
    return _T2S.convert(s) if (_T2S and s) else s

DB = ex.DB
MAP = Path(__file__).parent / "_imperial_map.json"

BOOKS = ["宋史", "辽史", "金史", "元史", "明史", "清史稿", "旧唐书"]

# ── 卷首句式修正（imperial_map 的继承链在少数卷上不成立） ─────────────
VOL_OVERRIDE = {
    # 卷首直接是「天順元年…以兵迎帝於南宮」= 英宗复辟，非景帝
    "明史-012": ("per-朱祁镇", "朱祁镇", "英宗後紀（朱祁镇复辟，非景帝朱祁钰）"),
    # 卷题「文宗下」，卷首无諱
    "旧唐书-018": ("per-李昂", "李昂", "文宗下（唐文宗李昂）"),
    # 卷题「懿宗」，卷首无諱
    "旧唐书-021": ("per-李漼", "李漼", "懿宗（唐懿宗李漼）"),
}

# ── 卷内换帝切分点 ──────────────────────────────────────────────────
# 本纪一卷多帝时（如明史卷二十一「神宗二　光宗」），按段落文本里的
# 年号/帝号切换归属。规则：段文本含 keyword → 从该段起归属 after 帝王。
VOL_SPLIT = {
    "明史-021": [("泰昌", "per-朱由校", "泰昌元年（光宗崩、熹宗即位）")],
    "旧唐书-007": [("景雲", "per-李旦", "景雲元年（睿宗李旦即位）")],
    "旧唐书-014": [("元和", "per-李纯", "元和元年（宪宗李纯即位）")],
    "旧唐书-017": [("大和", "per-李昂", "大和元年（文宗李昂即位）")],
    "旧唐书-018": [("開成", "per-李昂", "開成元年（文宗李昂）")],
}

# 段首年份标记（判纪年段起点）
RE_ERA = re.compile(r"^(?:[　\s]{0,3})([\u4e00-\u9fff]{2,4})(元|[一二三四五六七八九十]{1,3})年")
RE_BARE = re.compile(r"^(?:[　\s]{0,3})([一二三四五六七八九十百]{1,3})年")
RE_GZ = re.compile(r"^(?:[　\s]{0,3})([甲乙丙丁戊己庚辛壬癸][子丑寅卯辰巳午未申酉戌亥]{0,1})"
                   r"(元|[一二三四五六七八九十]{1,3})年")
# 段落内出现的任意年号（用于「他朝年号」过滤）
RE_ERA_ANY = re.compile(r"([\u4e00-\u9fff]{2,4})(元|[一二三四五六七八九十]{1,3})年")

# 触发建边的谓词前缀：授官/任职/罢免/封赏/出使等
GRANT_PRED = ("官职.", "事件.", "施政.", "身份.", "能力.")
REL_TYPE = "关系.君臣"

# 强授官动词：引文里必须出现其一，否则不建边。
# ⚠ 两个坑：
#   1. 不能直接用 build_relations.py 的 GRANT_VERB —— 那个含「以」，
#      会把「遂妻以所撫馬公女，即高皇后也」这种叙述句误判成授官（实测）。
#   2. **动词表必须同时含繁简两种写法，且匹配时要同时试原文与 t2s 原文**。
#      历史教训：曾经写成「先 t2s 化再找繁体动词」，于是「為」永远匹配不上
#      （「右庶子房玄齡為中書令」这种最典型的授官句全被漏掉，召回率损失 40%+）。
#      现在表里简繁都列全，匹配时原文/简体都试。
STRONG_VERB = [
    "授", "拜", "封", "除", "为", "為", "爲", "迁", "遷", "徙", "署", "擢", "任",
    "加", "贬", "貶", "升", "晋", "晉", "进", "進", "充", "改", "置",
    "赐", "賜", "命", "遣", "罢", "罷", "立", "即位", "封爵", "赐爵", "賜爵",
    "进位", "進位", "进阶", "進階", "起复", "起復", "召", "擢用", "简", "簡",
]
# 「宣」单字歧义太大：「宣歙觀察使」「宣州」等地名会误判，
# 只有「宣詔/宣旨」才算宣授动作。
RE_XUAN = re.compile(r"宣[詔旨諭]")


def has_grant_verb(text):
    if not text:
        return False
    raw = text
    simp = t2s(text)
    for t in (raw, simp):
        if any(v in t for v in STRONG_VERB):
            return True
        if RE_XUAN.search(t):
            return True
    return False


# 负面语境：被斩杀 / 被俘 / 篡位自立的人不是「臣下」，不能建君臣边。
#   「斬馬林等」→ 马林是被歼的敌将（清史稿-002）
#   「共立雅里為主。雅里遂即位，改元神曆」→ 雅里是拥立的自立者（辽史-030）
RE_NEG_KILL = re.compile(r"[斬斩誅诛殺杀弒弑殁殗][其]?[^，。；、]{0,6}")
RE_NEG_USURP = re.compile(r"(自立|共立|羣僚共立|群僚共立|遂即位|即皇帝位|改元[^，。]{0,4}，命|擁立|拥立)[^，。]{0,12}")
# 被动/主动死亡：「鬼力赤為其下所弒」——这里的「為」是被动标记，不是授官。
# 主体名之后 14 字内出现死亡标记，即判为死亡语境（明史-006 实例）。
# ⚠ 死亡标记要同时列繁简（正文已 t2s 化，「弒→弑」「殺→杀」）。
RE_NEG_DIE = re.compile(r"所[弒弑殺杀誅诛殁殗]|被[杀殺]|遇害|死於死于|殁於殁于|殞於殞于")


def negative_context(quote, subject_name):
    """判断该 claim 是否处于「被杀 / 篡位 / 死亡」语境。"""
    q = t2s(quote or "")
    nm = t2s(subject_name or "")
    if not q or not nm:
        return False
    # 「斬X」「诛X」：X 紧跟杀动词之后
    for m in RE_NEG_KILL.finditer(q):
        if nm in m.group(0):
            return True
    # 主体名之后紧跟死亡标记（「鬼力赤為其下所弒」「某某遇害」）
    for m in re.finditer(re.escape(nm), q):
        if RE_NEG_DIE.search(q[m.start(): m.start() + 14]):
            return True
    # 「共立X为主」「X即位，改元」
    if RE_NEG_USURP.search(q) and nm in q:
        # 需确认主体就是那个自立者：名字出现在自立表述附近
        for m in RE_NEG_USURP.finditer(q):
            seg = q[max(0, m.start() - 14): m.end() + 14]
            if nm in seg:
                return True
    return False


def is_chronicle_start(text):
    for rx in (RE_ERA, RE_BARE, RE_GZ):
        if rx.match(text or ""):
            return True
    return False


def own_era_start(texts, own_eras):
    """找首个「段首 = 本朝年号+N年」的段序；找不到返回 None。"""
    for i, t in enumerate(texts):
        m = RE_ERA.match(t or "")
        if m and t2s(m.group(1)) in own_eras:
            return i
    return None


def ganzhi_start(texts):
    for i, t in enumerate(texts):
        if RE_GZ.match(t or ""):
            return i
    return None


def bare_start(texts):
    for i, t in enumerate(texts):
        if RE_BARE.match(t or ""):
            return i
    return None


def foreign_era(text, own_eras):
    """段落里是否出现**非本朝**的年号 —— 出现则该段是追述/他朝语境，不建边。"""
    if not text:
        return False
    for m in RE_ERA_ANY.finditer(text):
        e = t2s(m.group(1))
        if e in own_eras:
            continue
        # 裸年/通用词不算年号
        if len(e) >= 2 and e not in ("元年",):
            # 若是「XX年」形式且 XX 不是本朝年号，视为他朝年号
            if e not in COMMON_ERA:
                return True
    return False


# 常见非年号词（避免误判）
COMMON_ERA = {
    "元年", "仲年", "全年", "全年", "半年", "元年", "明年", "前年", "此年",
    "同年", "是年", "厥年", "初年", "元年", "三年", "五年", "十年", "百年",
    "千年", "万年", "一年", "二年", "四年", "六年", "七年", "八年", "九年",
    "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九",
    "二十", "三十", "四十", "五十", "六十", "七十", "八十", "九十",
}


def collect(con, mapping):
    """收集候选边。返回 (plan, stats)。

    plan 元素 = (source_id, seq, predicate, subject_id, 帝王名, quote, 段首文本)
    """
    emp_ids = set(v["person_id"] for v in mapping.values())
    for sid, (pid, nm, why) in VOL_OVERRIDE.items():
        emp_ids.add(pid)
    for sid, lst in VOL_SPLIT.items():
        for _, pid, _ in lst:
            emp_ids.add(pid)
    generic = set()
    for pid, note in con.execute("SELECT person_id, note FROM person WHERE note IS NOT NULL"):
        if note.startswith("泛称") or note.startswith("非具体人物"):
            generic.add(pid)

    # 主体名集合（简体化）：引文必须真的提到这个人
    # 注意「莽鹄立（汉军都统）」这类「名（限定语）」体例 —— 限定语不能进匹配，
    # 否则清史稿（满语译名 + 括号官职）会几乎全军覆没。
    names = {}
    for pid, canon, alias in con.execute("SELECT person_id, canonical_name, aliases FROM person"):
        ns = set()
        for n in {canon} | set(json.loads(alias or "[]")):
            n = (n or "").strip()
            if not n:
                continue
            m = re.match(r"^([^（(]{2,8})[（(]", n)
            if m:
                ns.add(t2s(m.group(1)))
            if len(n) >= 2:
                ns.add(t2s(n))
        names[pid] = {x for x in ns if len(x) >= 2}

    existing = set()
    for r in con.execute("""SELECT from_id, to_id FROM relation
                            WHERE rel_type=? AND from_type='person' AND to_type='person'""",
                         (REL_TYPE,)):
        existing.add((r[0], r[1]))

    rows = con.execute("""SELECT source_id, book, chapter_no, chapter_title FROM source
                           WHERE chapter_title LIKE '%紀%' ORDER BY book, chapter_no""").fetchall()
    plan = []
    stats = collections.Counter()
    seen = set()
    name_cache = {}

    def pname(pid):
        if pid not in name_cache:
            r = con.execute("SELECT canonical_name FROM person WHERE person_id=?",
                            (pid,)).fetchone()
            name_cache[pid] = r[0] if r else ""
        return name_cache[pid]

    for r in rows:
        sid, book = r["source_id"], r["book"]
        if book not in BOOKS:
            continue
        if sid not in mapping and sid not in VOL_OVERRIDE:
            stats["卷未定位"] += 1
            continue
        if sid in VOL_OVERRIDE:
            pid, nm, why = VOL_OVERRIDE[sid]
            emp = (pid, nm)
        else:
            v = mapping[sid]
            emp = (v["person_id"], v["name"])

        passages = con.execute("""SELECT passage_id, seq, text FROM passage
                                  WHERE source_id=? ORDER BY seq""", (sid,)).fetchall()
        if not passages:
            continue
        texts = [p["text"] or "" for p in passages]
        own_eras = {t2s(k) for k in E.BOOK_ERA.get(book, {})}

        # ── 纪年段起点 ──
        how = mapping.get(sid, {}).get("how", "")
        if how.startswith("继承") or how == "人工指定":
            start, kind = 0, "续卷"
        else:
            start = own_era_start(texts, own_eras)
            kind = "本朝年号"
            if start is None:
                start = ganzhi_start(texts); kind = "干支"
            if start is None:
                start = bare_start(texts); kind = "裸年"
            if start is None:
                start, kind = 0, "无标记"
        stats["起点:" + kind] += 1
        stats["世系段丢弃"] += start

        claims = con.execute("""SELECT claim_id, subject_id, predicate, quote, passage_id
                                FROM claim WHERE source_id=? AND subject_type='person'""",
                             (sid,)).fetchall()
        ment = collections.defaultdict(set)
        for m in con.execute("""SELECT passage_id, entity_id FROM mention
                                WHERE entity_type='person' AND passage_id IN
                                  (SELECT passage_id FROM passage WHERE source_id=?)""", (sid,)):
            ment[m[0]].add(m[1])
        pidx = {p["passage_id"]: i for i, p in enumerate(passages)}

        for c in claims:
            if not c["predicate"].startswith(GRANT_PRED):
                continue
            i = pidx.get(c["passage_id"])
            if i is None or i < start:
                stats["世系段claim丢弃"] += 1
                continue
            subj = c["subject_id"]
            if not subj:
                continue
            if subj in generic:
                stats["泛称排除"] += 1
                continue
            if subj in emp_ids:
                stats["帝本人排除"] += 1
                continue
            if subj not in ment.get(c["passage_id"], ()):
                stats["主语不在段内"] += 1
                continue
            ptext = passages[i]["text"] or ""
            if foreign_era(ptext, own_eras) or foreign_era(c["quote"] or "", own_eras):
                stats["他朝年号跳过"] += 1
                continue
            if not has_grant_verb(c["quote"]):
                stats["无授官动词跳过"] += 1
                continue
            # 引文必须**提到主体本人**（否则是 claim 挂靠错位 —— 实测
            # 「遣節度副使王智興率師赴行營」这条 claim 的主体是崔群，但引文里没他）
            q_s = t2s(c["quote"] or "")
            if q_s and not any(nm in q_s for nm in names.get(subj, ())):
                stats["引文未含主体跳过"] += 1
                continue
            if negative_context(c["quote"], pname(subj)):
                stats["负面语境跳过"] += 1
                continue
            who = emp
            for kw, after_pid, _ in VOL_SPLIT.get(sid, []):
                if kw in ptext or kw in (c["quote"] or ""):
                    who = (after_pid, pname(after_pid))
            key = (subj, who[0])
            if key in existing:
                stats["已有边跳过"] += 1
                continue
            if key in seen:
                stats["同卷重复"] += 1
                continue
            seen.add(key)
            plan.append((sid, passages[i]["seq"], c["predicate"], subj, who[0], who[1],
                         c["claim_id"], (c["quote"] or "")[:200], ptext[:120]))
            existing.add(key)
            stats["待建边"] += 1
    return plan, stats


def prune_dead_edges(con):
    """清掉已写入的 context 边里「死亡语境」假阳性。

    2026-11-20 补上被动死亡识别（「鬼力赤為其下所弒」里的「為」是被动标记）
    之后，早先写入的边里有一部分需要回退 —— 例如
    「殺宣撫使奧屯襄」「斬王仕信於西和州」这类被斩者不是「臣下」。
    """
    pn = {}

    def pname(pid):
        if pid not in pn:
            r = con.execute("SELECT canonical_name FROM person WHERE person_id=?",
                            (pid,)).fetchone()
            pn[pid] = r[0] if r else ""
        return pn[pid]

    bad = []
    for r in con.execute("""SELECT relation_id, from_id, to_id, claim_id
                            FROM relation WHERE evidence_type='context'""").fetchall():
        c = con.execute("SELECT quote FROM claim WHERE claim_id=?", (r["claim_id"],)).fetchone()
        q = c["quote"] if c else ""
        if negative_context(q, pname(r["from_id"])):
            bad.append((r["relation_id"], r["from_id"], pname(r["from_id"]), pname(r["to_id"]), q or ""))
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--prune-death", action="store_true",
                    help="只清理命中死亡语境的 context 假阳性边")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    if args.prune_death:
        bad = prune_dead_edges(con)
        print(f"\n命中死亡语境的 context 假阳性边 {len(bad)} 条：")
        for rid, fid, fn, tn, q in bad[:40]:
            print(f"    {fid} {fn} → {tn}  「{q[:44]}」")
        if args.apply:
            for rid, *_ in bad:
                con.execute("DELETE FROM relation WHERE relation_id=?", (rid,))
            con.commit()
            print(f"\n  已删除 {len(bad)} 条")
        else:
            print("\n（dry-run，加 --apply 执行删除）")
        con.close()
        return

    mapping = json.load(open(MAP, encoding="utf-8"))
    plan, stats = collect(con, mapping)

    print(f"\n候选边 {len(plan)} 条｜统计：")
    for k, v in stats.most_common():
        print(f"    {k:<16} {v}")

    bybook = collections.Counter()
    for x in plan:
        bybook[x[0].split("-")[0]] += 1
    print("\n  分书：")
    for b, n in bybook.most_common():
        print(f"    {b:<8} {n}")

    # 覆盖到多少人物
    subs = set(x[3] for x in plan)
    emps = set(x[4] for x in plan)
    print(f"\n  覆盖臣下 {len(subs)} 人｜触及帝王 {len(emps)} 人")

    if args.sample:
        print(f"\n  抽样 {args.sample} 条：")
        for row in plan[:args.sample]:
            print(f"    {row[0]:<12} seq={row[1]:<4} {row[2]:<10} {row[3]:<24} → {row[5]}")
            print(f"        引文: {row[7][:100]}")

    if not args.apply:
        print("\n（dry-run，未写库。加 --apply 执行）")
        con.close()
        return

    cur = con.cursor()
    n = 0
    for sid, seq, pred, subj, empid, empname, cid, quote, ptext in plan:
        rid = "rel-" + ex._md5(f"{subj}|{REL_TYPE}|{empid}|{cid}")[:16]
        dy = cur.execute("SELECT dynasty_id FROM source WHERE source_id=?", (sid,)).fetchone()[0]
        try:
            cur.execute(
                """INSERT OR IGNORE INTO relation(relation_id, from_type, from_id, rel_type,
                       to_type, to_id, claim_id, weight, source_id, dynasty_id, evidence_type)
                   VALUES(?,'person',?,?,'person',?,?,?,?,?,?)""",
                (rid, subj, REL_TYPE, empid, cid, 0.8, sid, dy, "context"))
            n += cur.rowcount
        except Exception as e:
            print(f"    写入失败 {rid}: {e}")
    con.commit()
    print(f"\n  已写入 {n} 条 context 君臣边")
    tot = con.execute("SELECT COUNT(*) FROM relation").fetchone()[0]
    ctxt = con.execute("SELECT COUNT(*) FROM relation WHERE evidence_type='context'").fetchone()[0]
    print(f"  relation 总数 {tot}｜其中 context 边 {ctxt}")
    con.close()


if __name__ == "__main__":
    main()
