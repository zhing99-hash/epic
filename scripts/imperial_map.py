#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 3 步前置（1/2）：建立「本纪卷 → 在位帝王」映射。

为什么需要：本纪一卷一帝。卷内「某人被授某官 / 奉某诏」= 该朝皇帝授官，
可构成「君臣」边 —— 这类边**只需 1 个人名**（臣下），不受「引文含 2+ 人名」
这个本纪体裁瓶颈的限制，是唐后人物从零关系拉到有关系的唯一可行路径。

定位在位者：读卷首正文，各史本纪开头都是统一的帝王介绍句式：
    「X皇帝…諱Y」/「姓Z氏，諱Y」/「X皇帝，姓Z氏，諱Y」/「初名W」
  → 提取「諱名」(+「姓」+「初名」作辅助)，在本朝代内匹配 person。
  匹配不到 → **新建**该帝王实体（本名即规范名，identity='帝王'）。
  卷首无帝王介绍（续卷，如清史稿本紀三「崇德元年夏四月…」）→ 继承上一卷。

匹配策略（2026-11-20 三路，取代早期「单字子串」）：
  路径 1  諱名 ∈ {规范名, 别名}            —— 任意长度，精确命中（最可靠）
  路径 2  姓+諱名 ∈ {规范名, 别名}          —— 任意长度，解决**单字諱名**（宋 11 帝）
  路径 3  諱名 ⊂ 别名（子串），且 len≥2     —— 兜底
  ⚠ 单字諱名**禁用子串路径**：「炅」会命中 毛炅/鲁炅/杨炅，
    「晖」「朗」「益」「泰」「安」「宗」这类更会满库命中。

已排除的坑（实测）：
  · 庙号子串匹配会误配到「曹氏（仁宗曹皇后）」→ 不用庙号，用「諱名」
  · 庙号在库里几乎没有 alias（宋史帝王的 alias 只有本名）→ 庙号路线整体废弃
  · 「反查卷内 identity='帝王' 最多的人」在元史失效（帝王标的是「蒙古大汗」，
    且忽必烈在早期卷也有大量 claim）
  · **「继承」早于「新建」触发**（旧版 bug）→ 卷首有諱名却匹配不到时，
    会错误沿用上一个帝王，实测宋史 47 卷只识别出 2 帝（赵匡胤 8 + 赵祯 39）。
    现改为「匹配 → 人工指定 → 新建 → **最后才继承**」。

用法：
  .venv/Scripts/python.exe scripts/imperial_map.py             # 干跑
  .venv/Scripts/python.exe scripts/imperial_map.py --apply     # 写映射表
"""
import sys, sqlite3, json, argparse, re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

try:
    import opencc
    _T2S = opencc.OpenCC("t2s")
except Exception:
    _T2S = None

DB = ex.DB
OUT = Path(__file__).parent / "_imperial_map.json"

RE_BENJI = re.compile(r"(本紀|本纪|帝紀|帝纪)")
EXCLUDE_IDS = {"明史-334", "清史稿-533"}
# 「諱X」/「讳X」（中间允许空格：明史「諱載 垕」）
RE_HUI = re.compile(r"(?:諱|讳)\s*([\u4e00-\u9fff](?:\s*[\u4e00-\u9fff]){0,5})")
# 「姓X氏」
RE_XING = re.compile(r"姓\s*([\u4e00-\u9fff]{1,5})氏")
# 「初名X」
RE_CHUMING = re.compile(r"初名\s*([\u4e00-\u9fff]{1,6})")
# 帝王介绍句的判定：句首附近出现「皇帝」
RE_EMP = re.compile(r"[\u4e00-\u9fff]{1,12}皇帝")
# 「順帝名妥懽貼睦爾」—— 元史顺帝卷首无「皇帝」字样，只有「帝名X」
RE_EMP_NAME = re.compile(r"[\u4e00-\u9fff]{1,10}帝\s*名\s*([\u4e00-\u9fff]{2,6})")
# 「初名X」
RE_CHUMING = re.compile(r"初名\s*([\u4e00-\u9fff]{1,6})")
# 「字X」
RE_ZI = re.compile(r"字\s*([\u4e00-\u9fff]{1,3})")


def t2s(s):
    return _T2S.convert(s) if (_T2S and s) else s


def benji_sources(con):
    rows = con.execute(
        """SELECT source_id, book, chapter_no, chapter_title, dynasty_id, text_path
           FROM source ORDER BY book, chapter_no""").fetchall()
    out = []
    for sid, book, cno, ctitle, dy, tpath in rows:
        if sid in EXCLUDE_IDS or book == "资治通鉴":
            continue
        if RE_BENJI.search(ctitle or ""):
            out.append((sid, book, cno, ctitle, dy, tpath))
    return out


def name_variants(canon, alias):
    """规范名/别名集合。

    「福临（世祖章皇帝）」这类「名（庙号）」体例的规范名，必须把括号前那段
    也算作一个名字，否则卷首「諱福臨」匹配不到（清史稿 11 帝全是这个体例）。
    """
    out = set()
    for n in ({canon} | set(alias)):
        n = (n or "").strip()
        if not n:
            continue
        out.add(n)
        m = re.match(r"^([^（(]{1,8})[（(]", n)
        if m:
            out.add(m.group(1))
    return {x for x in out if x}


def load_people(con):
    ppl = {}
    for pid, canon, alias, dy, note in con.execute(
            "SELECT person_id, canonical_name, aliases, dynasty_id, note FROM person"):
        if note and (note.startswith("泛称：") or note.startswith("非具体人物")):
            continue
        try:
            al = json.loads(alias or "[]")
        except Exception:
            al = []
        names = name_variants(canon, al)
        ppl[pid] = {"names": names, "simp": {t2s(n) for n in names},
                    "dynasty": dy, "id": pid}
    nclaim = {}
    for pid, n in con.execute(
            "SELECT subject_id, COUNT(*) FROM claim WHERE subject_id LIKE 'per-%' "
            "GROUP BY subject_id"):
        nclaim[pid] = n
    for pid in ppl:
        ppl[pid]["n_claim"] = nclaim.get(pid, 0)
    return ppl


def match(ppl, dy, hui, xing=None):
    """在指定朝代内按「諱名」匹配 person。返回 (候选列表, 命中路径)。

    路径 1  諱名精确命中规范名/别名
    路径 2  姓+諱名精确命中（解单字諱名）
    路径 3  諱名子串命中（仅 len≥2）
    """
    hui_s = t2s(hui or "").replace(" ", "")
    if not hui_s:
        return [], None
    exact, combo, contains = [], [], []
    for pid, p in ppl.items():
        if p["dynasty"] != dy:
            continue
        names_s = p["simp"]
        if hui_s in names_s:                       # 路径 1
            exact.append(p)
        elif len(hui_s) >= 2 and any(hui_s in n for n in names_s):
            contains.append(p)                     # 路径 3
    if xing:
        xing_s = t2s(xing)
        combo_name = xing_s + hui_s
        for pid, p in ppl.items():
            if p["dynasty"] != dy:
                continue
            if combo_name in p["simp"]:             # 路径 2
                combo.append(p)
    # 路径 1/2 命中时**丢弃路径 3**：子串匹配会把「載 垕」误配到嘉靖帝（朱载垕）
    # 而非穆宗（朱载坻）—— 明史卷十九穆宗原文正是「諱載 垕」。
    if exact or combo:
        contains = []
    out = exact + combo + contains
    out.sort(key=lambda x: -x["n_claim"])
    return out, ("exact" if exact else "combo" if combo else "contains" if contains else None)


# 皇族姓氏：匹配不到实体时按「姓 + 諱名」新建该帝王
SURNAME = {
    "宋史": "赵", "辽史": "耶律", "金史": "完颜", "明史": "朱",
    "旧唐书": "李", "新唐书": "李", "晋书": "司马", "宋书": "刘",
    "南齐书": "萧", "梁书": "萧", "陈书": "陈", "隋书": "杨",
    "魏书": "拓跋", "北齐书": "高", "周书": "宇文", "后汉书": "刘",
    "汉书": "刘", "旧五代史": "朱", "新五代史": "朱",
}
# 人工指定：卷首无帝王介绍、也不能靠继承（续卷）的特殊卷
OVERRIDE = {
    "宋史-047": ("per-赵昺", "赵昺", "宋少帝（原卷题「瀛國公」，卷首无帝王介绍）"),
    # 唐高宗之后、武周之前 —— 卷首无「諱」字样，但本卷记的是武周
    "旧唐书-006": ("per-武则天", "武则天", "則天皇后（卷题「則天皇后」，卷首无諱）"),
    # 金史卷一「世紀」= 金朝世系源流卷（开篇「金之先，出靺鞨氏」），非某帝实录
    "金史-001": (None, None, "世紀卷（金朝世系源流），非帝王实录，不建边"),
}
# 明确不建边的卷（世系卷 / 卷名目录）
SKIP_SOURCE = set(OVERRIDE) - {"宋史-047", "旧唐书-006"}


def build_person(con, name, hui, dy, note, apply=False):
    """新建帝王实体：person_id = per-<简体名>，given_name 记諱名。"""
    pid = "per-" + ex.norm_key(name)
    if con.execute("SELECT 1 FROM person WHERE person_id=?", (pid,)).fetchone():
        return pid
    if not apply:
        return pid
    alias = [name, hui, t2s(hui)]
    con.execute(
        """INSERT INTO person(person_id, canonical_name, display_name, surname, given_name,
                              aliases, dynasty_id, identity, is_disputed, note)
           VALUES(?,?,?,?,?,?,?,?,0,?)""",
        (pid, name, name, name[0] if len(name) > 1 else None,
         t2s(hui) if hui else None,
         json.dumps(sorted(set(a for a in alias if a)), ensure_ascii=False),
         dy, "帝王", note))
    return pid


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    ppl = load_people(con)
    srcs = benji_sources(con)
    print("=" * 78)
    print("本纪卷 → 在位帝王（卷首「諱名」提取法）")
    print("=" * 78)

    mapping = {}
    last_emp = {}
    last_xing = {}          # 每本书最近一次出现的皇族姓
    unresolved = []
    created = []

    for sid, book, cno, ctitle, dy, tpath in srcs:
        head = ""
        if tpath:
            try:
                head = Path(tpath).read_text(encoding="utf-8", errors="ignore")[:600]
            except Exception:
                head = ""
        cands = []
        how = ""
        hui = ""
        xing = None
        # ① 「X皇帝…諱Y」—— 最常见的帝王介绍句
        m_emp = RE_EMP.search(head)
        if m_emp:
            region = head[max(0, m_emp.start() - 60): m_emp.start() + 260]
            mh = RE_HUI.search(region)
            mx = RE_XING.search(region)
            mc = RE_CHUMING.search(region)
            if mx:
                xing = mx.group(1)
                last_xing[book] = xing
            if mh:
                hui = mh.group(1)
                cands, path = match(ppl, dy, hui, xing=xing)
                how = f"諱{hui}({path})"
                if not cands and mc:
                    cands, path = match(ppl, dy, mc.group(1), xing=xing)
                    how = f"初名{mc.group(1)}({path})"
                    hui = mc.group(1)
        # ② 「順帝名妥懽貼睦爾」—— 元史顺帝卷首无「皇帝」字样
        if not cands:
            m2 = RE_EMP_NAME.search(head[:200])
            if m2:
                hui = m2.group(1)
                cands, path = match(ppl, dy, hui, xing=xing)
                how = f"帝名{hui}({path})"
        # ③ 无「皇帝」但卷首有「諱X」—— 金史海陵「廢帝海陵庶人亮…本諱迪古乃」、
        #    卫绍王「衛紹王諱永濟」。限定在卷首 200 字内，避免抓正文。
        if not cands:
            m3 = RE_HUI.search(head[:200])
            if m3:
                hui = m3.group(1)
                cands, path = match(ppl, dy, hui, xing=xing)
                how = f"諱{hui}({path})"
        # 姓线索兜底：卷首没写姓就用本书上一次出现的皇族姓
        eff_xing = xing or last_xing.get(book) or SURNAME.get(book)

        # ① 匹配（已在上面完成）→ ② 人工指定 → ③ 新建 → ④ 继承
        if not cands and sid in OVERRIDE:
            pid, nm, why = OVERRIDE[sid]
            if pid is None:
                unresolved.append((sid, book, ctitle, why))
                continue
            cands = [{"id": pid, "n_claim": 0, "simp": {nm}, "names": {nm}, "canon": nm}]
            how = "人工指定"
        if not cands and hui and eff_xing:
            # 库里没有该帝王实体 → 先在全库（不限朝代）找「姓+諱名」，命中就复用
            combo_name = t2s(eff_xing) + t2s(hui).replace(" ", "")
            reuse = [p for p in ppl.values()
                     if combo_name in p["simp"] or (len(hui) >= 2 and hui.replace(" ", "") in p["simp"])]
            if reuse:
                reuse.sort(key=lambda x: -x["n_claim"])
                cands = [reuse[0]]
                how = f"全局复用{how}"
            else:
                # ⚠ 不盲目新建：卷首「諱某書名」这类**校勘注**会误触发新建
                #   （实测 新五代史-001「變諱某書名」→ 建出「朱某書名」）。
                #   缺失的实体一律人工补进 fix_emperor_entities.py 的 CREATE 清单。
                unresolved.append((sid, book, ctitle,
                                   f"諱「{hui}」全库无对应实体，需人工补建"))
                continue
        if not cands and book in last_emp:
            cands = last_emp[book]
            how = "继承"
        if not cands:
            unresolved.append((sid, book, ctitle, "无法定位"))
            continue
        top = cands[0]
        # 规范名（优先 canonical；新建实体干跑时库里还没有，回落到候选自带名）
        row = con.execute("SELECT canonical_name FROM person WHERE person_id=?",
                           (top["id"],)).fetchone()
        canon = row[0] if row else top.get("canon") or sorted(top["simp"])[0]
        nxt = cands[1]["n_claim"] if len(cands) > 1 else 0
        # 路径 1（諱名精确）/ 路径 2（姓+諱名）本质唯一，直接算高置信；
        # 只有子串路径才需要用 claim 数拉开差距。
        if how.endswith("(exact)") or how.endswith("(combo)") or how == "人工指定":
            conf = "high"
        else:
            conf = "high" if (len(cands) == 1 or top["n_claim"] >= max(nxt * 3, 1)) else "mid"
        mapping[sid] = {"person_id": top["id"], "name": canon, "conf": conf,
                        "how": how, "book": book}
        last_emp[book] = [top]
        if conf != "high":
            unresolved.append((sid, book, ctitle,
                               f"{how} → 首位 {canon}，候选 " +
                               "、".join(f"{c['id']}" for c in cands[1:4])))

    ok = sum(1 for v in mapping.values() if v["conf"] == "high")
    print(f"  定位 {len(mapping)} / {len(srcs)} 卷｜高置信 {ok}｜待复核 {len(mapping) - ok}")
    print(f"  完全无法定位 {len(unresolved) - (len(mapping) - ok)} 卷")
    if created:
        print(f"\n  新建帝王实体 {len(created)} 个：")
        for sid, nm in created:
            print(f"    {sid:<14} {nm}")
    if unresolved:
        print("\n  待人工确认：")
        for u in unresolved:
            print(f"    {u[0]:<14} {u[1]:<8} {u[2][:30]:<32} {u[3]}")

    print("\n  各书帝王映射：")
    bybook = {}
    for sid, v in mapping.items():
        bybook.setdefault(v["book"], {})
        bybook[v["book"]][v["name"]] = bybook[v["book"]].get(v["name"], 0) + 1
    for b in sorted(bybook):
        print(f"    {b}: " + "、".join(f"{k}({v})" for k, v in bybook[b].items()))

    if args.apply:
        con.commit()
        OUT.write_text(json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n  已写入 {OUT}")
    con.close()


if __name__ == "__main__":
    main()
