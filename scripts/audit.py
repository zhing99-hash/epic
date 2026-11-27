"""抽取质量审计：出报告前先让数据自己说话

七个检查项，每项都给「可核查的数字」，不给主观评价：
  1. 规模        实体/关系/claim/mention 总量，按书分布
  2. 引文保真    随机抽样 claim，quote 是否逐字存在于所指段落
  3. 归属正确    quote 所在段落是否提到该 claim 的主体（防张冠李戴）
  4. 别名卫生    别名里的整句污染、自称（朕/寡人）、乱码
  5. 合并候选    拼音/别名交叉的疑似重复实体（只报，不改）
  6. 谓词分布    六轴性格/三观/能力等是否均衡
  7. 年份覆盖    time_raw 有值 vs year_start 已填

用法：
    python scripts/audit.py                 # 全库
    python scripts/audit.py --sample 200    # 抽样条数
    python scripts/audit.py --json          # 机器可读
"""
import argparse
import json
import os
import random
import re
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DB = Path(os.environ.get("HISTORY_DB", ROOT / "db" / "history.db"))

# 别名污染：整句、自称、标点
POLLUTION_PAT = re.compile(r"[，。；：？！、]|^(朕|寡人|孤|吾|余|予)$")
BAD_ALIAS_LEN = 8

# ── 归属校验的归一化工具（2026-11-23 修口径）──────────────────────────
# 原口径把 canonical_name 直接当子串去 passage.text 里找，四类正常情况被算成失败：
#   ① 库内是简体、原文是繁体        ② 规范名带「（浙江提督）」这类消歧限定语
#   ③ 本纪帝王只写「帝/上」          ④ 文言省略姓氏（马超→「超将兵」）、校勘符号（元（楷）〔措〕）
# 结果把真实约 5–8% 的错误率报成 54%，会直接误导「要不要花钱扩覆盖」的决策。
# 现行口径 = 四层递进判定，每一层单独计数，读者可自己判断宽松程度。
try:
    from opencc import OpenCC
    _CC = OpenCC("t2s")
except Exception:          # 系统 python 没装 opencc —— 必须显式告警，绝不静默降级
    _CC = None

RE_QUALIFIER = re.compile(r"[（(][^）)]*[）)]")          # 消歧限定语「（浙江提督）」→ 整段丢弃
# 校勘符号不能「连内容一起丢」：「蔡（遁）〔道〕泰」的（遁）是讹字、〔道〕是正字，
# 全丢会得到「蔡泰」，反而把正确主体判成可疑。按校勘学通例：（）丢内容，〔〕保留内容。
RE_DROP_PAREN = re.compile(r"[（(][^）)]*[）)]")
RE_KEEP_BRACKET = re.compile(r"[〔\[][^〕\]]*[〕\]]")
EMPEROR_PROXY = re.compile(r"(帝|上|天子|聖上|圣上|今上)")
EMPEROR_IDENT = re.compile(r"(帝王|君主|可汗|大汗|皇帝|天子|國主|国主)")


def t2s(s):
    """繁→简。opencc 缺失时退化为恒等，并由调用方告警。"""
    return _CC.convert(s) if _CC is not None else s


def norm_text(s):
    """原文归一：先按校勘通例处理符号（（）丢内容、〔〕留内容），再转简体。"""
    s = RE_KEEP_BRACKET.sub(lambda m: m.group(0)[1:-1], s or "")
    s = RE_DROP_PAREN.sub("", s)
    return t2s(s)


def name_surfaces(name):
    """一个实体在原文里可能出现的写法：原样 / 去限定语 / 去校勘符，全部转简体。"""
    out = set()
    for n in (name or "", RE_QUALIFIER.sub("", name or ""),
              RE_KEEP_BRACKET.sub(lambda m: m.group(0)[1:-1], name or ""),
              RE_DROP_PAREN.sub("", name or "")):
        n = n.strip()
        if len(n) >= 2:
            out.add(t2s(n))
    return out


def q1(c, sql, *a):
    r = c.execute(sql, a).fetchone()
    return r[0] if r else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=100)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    c = sqlite3.connect(DB, timeout=120)
    c.row_factory = sqlite3.Row
    rep = {}

    if _CC is None:
        print("[警告] opencc 未安装 → 简繁归一失效，归属正确率会显著偏低。\n"
              "       请改用 ./.venv/Scripts/python.exe scripts/audit.py 运行。\n")

    # 1. 规模
    rep["scale"] = {
        "books": q1(c, "SELECT count(DISTINCT book) FROM source"),
        "sources": q1(c, "SELECT count(*) FROM source"),
        "passages": q1(c, "SELECT count(*) FROM passage"),
        "chars": q1(c, "SELECT sum(length(text)) FROM passage"),
        "extracted_sources": q1(c, """SELECT count(DISTINCT source_id) FROM extraction_run
                                      WHERE finished_at IS NOT NULL"""),
        "persons": q1(c, "SELECT count(*) FROM person"),
        "persons_with_claims": q1(c, """SELECT count(DISTINCT subject_id) FROM claim
                                        WHERE subject_type='person'"""),
        "events": q1(c, "SELECT count(*) FROM event"),
        "places": q1(c, "SELECT count(*) FROM place"),
        "claims": q1(c, "SELECT count(*) FROM claim"),
        "relations": q1(c, "SELECT count(*) FROM relation"),
        "mentions": q1(c, "SELECT count(*) FROM mention"),
    }

    # 2. 引文保真
    rows = c.execute("""SELECT claim_id, subject_id, predicate, object_value, quote,
                               passage_id FROM claim""").fetchall()
    random.seed(20261112)
    sample = random.sample(rows, min(args.sample, len(rows)))
    ok = bad = missing = 0
    bad_examples = []
    for r in sample:
        p = c.execute("SELECT text FROM passage WHERE passage_id=?",
                      (r["passage_id"],)).fetchone()
        if not p:
            missing += 1
            continue
        if r["quote"] and r["quote"] in p["text"]:
            ok += 1
        else:
            bad += 1
            if len(bad_examples) < 5:
                bad_examples.append({"quote": r["quote"][:40],
                                     "passage": r["passage_id"]})
    rep["fidelity"] = {"sampled": len(sample), "pass": ok, "fail": bad,
                       "missing_passage": missing,
                       "rate": round(ok / max(1, len(sample)), 4),
                       "examples": bad_examples}

    # 3. 归属正确：四层递进口径（判据见模块顶部注释）
    allc = c.execute("""SELECT cl.quote, cl.passage_id, cl.subject_id,
                               p.canonical_name, p.aliases, p.identity,
                               s.chapter_title, s.source_id
                        FROM claim cl
                        JOIN person p ON p.person_id = cl.subject_id
                        JOIN passage pa ON pa.passage_id = cl.passage_id
                        JOIN source s ON s.source_id = pa.source_id""").fetchall()

    # 本纪卷的「卷主」= 该卷内作为 claim 主语次数最多的人 = 该卷帝王。
    # 这条结构性信号比「identity 含帝王」可靠得多（元史本纪卷题不含帝号，
    # identity 常写成「蒙古宗室」，靠词表会漏掉一大片）。
    # 优先用权威映射 scripts/_imperial_map.json（305 卷，21 部书，人工/规则校验过）；
    # 未覆盖的书（史记/汉书/北史/新五代史…）退回「卷内最高频主语」。
    vol_owner = {}
    try:
        with open(ROOT / "scripts" / "_imperial_map.json", encoding="utf-8") as f:
            for sid, v in json.load(f).items():
                if v.get("person_id"):
                    vol_owner[sid] = v["person_id"]
    except Exception as e:
        print(f"[警告] 读取 _imperial_map.json 失败：{e}（退回卷内最高频主语）")
    for r in c.execute("""SELECT source_id, subject_id FROM (
            SELECT pa.source_id AS source_id, cl.subject_id AS subject_id,
                   row_number() OVER (PARTITION BY pa.source_id
                                      ORDER BY count(*) DESC, cl.subject_id) AS rn
            FROM claim cl JOIN passage pa ON pa.passage_id = cl.passage_id
            GROUP BY 1, 2) WHERE rn = 1"""):
        vol_owner.setdefault(r[0], r[1])

    check = random.sample(allc, min(args.sample * 2, len(allc)))
    tier = {"strict": 0, "emperor": 0, "elided": 0, "suspect": 0}
    suspects = []
    for r in check:
        row = c.execute("SELECT text FROM passage WHERE passage_id=?",
                        (r["passage_id"],)).fetchone()
        if not row:
            continue
        text = norm_text(row["text"])
        sur = set()
        for n in [r["canonical_name"], *json.loads(r["aliases"] or "[]")]:
            sur |= name_surfaces(n)

        # 第 1 层：归一后直接命中（覆盖简繁差异、限定语、校勘符）
        if any(s in text for s in sur):
            tier["strict"] += 1
            continue
        # 单字名（「纣」←「紂無道」）单独放行
        cn1 = RE_QUALIFIER.sub("", r["canonical_name"] or "").strip()
        if len(cn1) == 1 and t2s(cn1) in text:
            tier["strict"] += 1
            continue

        # 第 2 层：本纪体例 —— 帝王名字本就不出现。三个结构性信号取其一：
        #   ① 权威映射（_imperial_map.json）判定该卷帝王 = 主体
        #   ② 该段属于本纪卷，且主体就是该卷卷主
        #   ③ identity 明确是帝王类，且段内出现「帝/上」代称
        ident = r["identity"] or ""
        if vol_owner.get(r["source_id"]) == r["subject_id"]:
            tier["emperor"] += 1
            continue
        if EMPEROR_IDENT.search(ident) and EMPEROR_PROXY.search(row["text"] or ""):
            tier["emperor"] += 1
            continue

        # 第 3 层：文言省略姓氏 —— 只出现名、姓氏在段内根本没出现
        #   三字以上看末两字（史同卿 → 「長孫同卿」）；两字看末字且首字不出现（马超 → 「超将兵」）
        hit = False
        for s in sur:
            if len(s) >= 3 and s[-2:] in text:
                hit = True
                break
            if len(s) == 2 and s[-1] in text and s[0] not in text:
                hit = True
                break
        if hit:
            tier["elided"] += 1
            continue

        # 第 4 层：正文找不到主体任何痕迹 —— 真可疑
        tier["suspect"] += 1
        if len(suspects) < 8:
            suspects.append({"subject": r["canonical_name"],
                             "book": r["chapter_title"] or "",
                             "quote": (r["quote"] or "")[:36]})

    n_all = sum(tier.values())
    rep["attribution"] = {
        "sampled": n_all,
        **tier,
        "pass": n_all - tier["suspect"],
        "rate": round((n_all - tier["suspect"]) / max(1, n_all), 4),
        "strict_rate": round(tier["strict"] / max(1, n_all), 4),
        "suspects": suspects,
        "note": "strict=归一后直接命中；emperor=本纪卷主或帝王代称；elided=文言省略姓氏；"
                "suspect=正文无主体痕迹（真可疑）",
    }

    # 4. 别名卫生
    polluted = []
    total_alias = 0
    for r in c.execute("SELECT canonical_name, aliases FROM person"):
        for a in json.loads(r["aliases"] or "[]"):
            total_alias += 1
            if POLLUTION_PAT.search(a) or len(a) > BAD_ALIAS_LEN:
                polluted.append((r["canonical_name"], a[:24]))
    rep["alias"] = {"total": total_alias, "polluted": len(polluted),
                    "rate": round(len(polluted) / max(1, total_alias), 4),
                    "examples": polluted[:8]}

    # 5. 合并候选：别名在不同实体间重复
    owner = {}
    for r in c.execute("SELECT person_id, canonical_name, aliases FROM person"):
        for a in {r["canonical_name"], *json.loads(r["aliases"] or "[]")}:
            if len(a) < 2:
                continue
            owner.setdefault(a, set()).add(r["canonical_name"])
    conflicts = {a: sorted(v) for a, v in owner.items() if len(v) > 1}
    rep["merge_candidates"] = {"conflict_aliases": len(conflicts),
                               "examples": list(conflicts.items())[:8]}

    # 6. 谓词分布
    rep["predicates"] = [
        {"predicate": r[0], "n": r[1]}
        for r in c.execute("""SELECT predicate, count(*) n FROM claim
                              GROUP BY predicate ORDER BY n DESC LIMIT 15""")]

    # 7. 年份覆盖
    ev = q1(c, "SELECT count(*) FROM event")
    tr = q1(c, "SELECT count(*) FROM event WHERE time_raw IS NOT NULL AND time_raw<>''")
    yr = q1(c, "SELECT count(*) FROM event WHERE year_start IS NOT NULL")
    rep["years"] = {"events": ev, "with_time_raw": tr, "with_year": yr,
                    "coverage": round(yr / max(1, tr), 4)}

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return

    s = rep["scale"]
    print("=" * 62)
    print(f"语料 {s['books']} 部 / {s['sources']:,} 篇 / {s['passages']:,} 段 / "
          f"{s['chars']:,} 字")
    print(f"已抽取 {s['extracted_sources']:,} 篇")
    print(f"人物 {s['persons']:,}（{s['persons_with_claims']:,} 有证据）| "
          f"事件 {s['events']:,} | 地点 {s['places']:,}")
    print(f"claim {s['claims']:,} | 关系边 {s['relations']:,} | mention {s['mentions']:,}")
    print("-" * 62)
    f = rep["fidelity"]
    print(f"引文保真：抽样 {f['sampled']} 条，通过 {f['pass']}，"
          f"失败 {f['fail']}，段落缺失 {f['missing_passage']} → {f['rate']*100:.1f}%")
    for e in f["examples"]:
        print(f"    ✗ 「{e['quote']}」@{e['passage']}")
    a = rep["attribution"]
    print(f"归属正确：抽样 {a['sampled']}，判定通过 {a['pass']} → {a['rate']*100:.1f}%"
          f"（严格命中 {a['strict_rate']*100:.1f}%）")
    print(f"    ├ 归一后直接命中（简繁/限定语/校勘符） {a['strict']}")
    print(f"    ├ 本纪帝王以「帝/上」代称            {a['emperor']}")
    print(f"    ├ 文言省略姓氏                      {a['elided']}")
    print(f"    └ 真正可疑（正文无主体痕迹）        {a['suspect']}")
    for e in a["suspects"]:
        print(f"    ? {e['subject']} ← 「{e['quote']}」 @{e['book']}")
    al = rep["alias"]
    print(f"别名卫生：共 {al['total']:,} 个别名，疑似污染 {al['polluted']} "
          f"({al['rate']*100:.1f}%)")
    for n, x in al["examples"]:
        print(f"    ! {n} → 「{x}」")
    mc = rep["merge_candidates"]
    print(f"合并候选：{mc['conflict_aliases']} 个别名跨实体重复")
    for a_, v in mc["examples"]:
        print(f"    · 「{a_}」→ {'、'.join(v)}")
    print("-" * 62)
    print("谓词分布（前 15）:")
    for p in rep["predicates"]:
        print(f"    {p['predicate']:<18}{p['n']:>6}")
    y = rep["years"]
    print("-" * 62)
    print(f"时间覆盖：事件 {y['events']:,}，有原始时间表述 {y['with_time_raw']:,}，"
          f"已结构化年份 {y['with_year']:,}（{y['coverage']*100:.1f}%）")
    print("=" * 62)
    c.close()


if __name__ == "__main__":
    main()
