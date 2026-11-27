#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""指标看板 —— 把「项目现在什么水平」压缩成四组能判读的数字。

为什么单独写一个脚本而不塞进 audit.py：
    audit.py 的职责是**质量审计**（抽出来的东西对不对），它慢、要抽样、要人看。
    看板要的是**速度与趋势**（现在覆盖率多少、画像几个人有），
    两者跑一次的成本差一个数量级，混在一起会让人不敢跑。
    另外看板要输出 JSON 供 DASHBOARD.md / 前端消费，审计结果不需要。

四组指标，每组都带「判读」而不只是数字：
    A 抽取覆盖   —— 决定知识库还值不值得继续投
    B 画像覆盖   —— 决定「人物卡」这个卖点能不能立起来
    C 关系密度   —— 决定关系网是不是只有少数名人
    D 六轴分布   —— 查系统性偏高/偏低（这是轴词典最常见的系统性错误）

用法：
    ./.venv/Scripts/python.exe scripts/dashboard.py
    ./.venv/Scripts/python.exe scripts/dashboard.py --json out.json
    ./.venv/Scripts/python.exe scripts/dashboard.py --md docs/DASHBOARD.md
"""
import json
import sqlite3
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

# 与 API /persons 一致的口径：排除泛称与被标为非具体人物的实体。
# 这个过滤条件必须在看板里复现一遍 —— 否则看板人数比 API 多出几百，
# 会让人以为 API 漏数据（历史上出现过这个误判）。
NOT_PERSON = "note IS NULL OR (note NOT LIKE '泛称：%' AND note NOT LIKE '非具体人物%')"


def pct(a, b):
    return round(a / b * 100, 1) if b else 0.0


def collect(con):
    c = con.cursor()
    m = {}

    # ---------- A 抽取覆盖 ----------
    m["n_source"] = c.execute("SELECT count(*) FROM source").fetchone()[0]
    m["n_passage"] = c.execute("SELECT count(*) FROM passage").fetchone()[0]
    m["n_char"] = c.execute("SELECT sum(length(text)) FROM passage").fetchone()[0] or 0
    m["n_passage_claimed"] = c.execute(
        "SELECT count(DISTINCT passage_id) FROM claim").fetchone()[0]
    # 有事件登记也算覆盖过：有些段是纯事件（「祀大社大稷」），没有 claim 但已被读过。
    # 只按 claim 算会把这类段误报成漏段 —— 这是之前踩过的假阴性。
    # 注意 event 表**没有 passage_id**，事件与段落的关联在 mention 表
    # （entity_type='event'），直接 JOIN event.passage_id 会报 no such column。
    m["n_passage_covered"] = c.execute("""
        SELECT count(*) FROM passage pa WHERE EXISTS (
            SELECT 1 FROM claim cl WHERE cl.passage_id = pa.passage_id
            UNION ALL
            SELECT 1 FROM mention mn
             WHERE mn.passage_id = pa.passage_id AND mn.entity_type = 'event')
    """).fetchone()[0]
    m["n_source_done"] = c.execute("""
        SELECT count(*) FROM (
            SELECT pa.source_id FROM passage pa WHERE EXISTS (
                SELECT 1 FROM claim cl WHERE cl.passage_id = pa.passage_id)
            GROUP BY pa.source_id)
    """).fetchone()[0]

    m["n_person"] = c.execute(
        f"SELECT count(*) FROM person WHERE {NOT_PERSON}").fetchone()[0]
    # 「有证据」必须分两级。之前把「claim 作主语 OR 被 mention 到」合并算，
    # 得到 99.8% —— 这个数字毫无判读价值：mention 只要段落里出现名字就有一条，
    # 几乎覆盖全部人物。真正有意义的是「当过 claim 主语」（被论断过）。
    m["n_person_claimed"] = c.execute(
        f"SELECT count(*) FROM person p WHERE ({NOT_PERSON}) AND EXISTS ("
        "SELECT 1 FROM claim cl WHERE cl.subject_id = p.person_id)").fetchone()[0]
    m["n_person_mention"] = c.execute(
        f"SELECT count(*) FROM person p WHERE ({NOT_PERSON}) AND EXISTS ("
        "SELECT 1 FROM mention mn WHERE mn.entity_id = p.person_id"
        " AND mn.entity_type = 'person')").fetchone()[0]
    m["n_claim"] = c.execute("SELECT count(*) FROM claim").fetchone()[0]
    m["n_mention"] = c.execute("SELECT count(*) FROM mention").fetchone()[0]
    m["n_place"] = c.execute("SELECT count(*) FROM place").fetchone()[0]
    m["n_event"] = c.execute("SELECT count(*) FROM event").fetchone()[0]

    # ---------- B 画像覆盖 ----------
    m["n_person_any_axis"] = c.execute(
        "SELECT count(DISTINCT person_id) FROM person_trait WHERE score IS NOT NULL"
    ).fetchone()[0]
    # 完整六轴：六个双极轴都有判出极性
    m["n_person_six_axis"] = c.execute("""
        SELECT count(*) FROM (
            SELECT person_id FROM person_trait
            WHERE score IS NOT NULL
              AND axis IN ('进取','刚柔','疑信','宽容','决疑','义利')
            GROUP BY person_id HAVING count(DISTINCT axis) = 6)
    """).fetchone()[0]
    m["n_person_3axis"] = c.execute("""
        SELECT count(*) FROM (
            SELECT person_id FROM person_trait WHERE score IS NOT NULL
            GROUP BY person_id HAVING count(DISTINCT axis) >= 3)
    """).fetchone()[0]
    m["trait_claim_total"] = c.execute("SELECT count(*) FROM trait_claim").fetchone()[0]
    m["trait_claim_scored"] = c.execute(
        "SELECT count(*) FROM trait_claim WHERE score IS NOT NULL").fetchone()[0]
    m["trait_claim_pending"] = c.execute(
        "SELECT count(*) FROM trait_claim WHERE method='pending'").fetchone()[0]
    # 三观标签不是 method，而是 predicate 落在三观轴的 claim —— 它们不走极性打分
    # （三观是三分类不是双极），所以单独计数，别混进「规则判出」里。
    m["trait_claim_value"] = c.execute(
        "SELECT count(*) FROM trait_claim WHERE axis IN "
        "('三观.政治','三观.价值','三观.思想')").fetchone()[0]
    m["n_value_label"] = c.execute("SELECT count(*) FROM person_value").fetchone()[0]
    m["n_situation_row"] = c.execute(
        "SELECT count(*) FROM person_trait_situation").fetchone()[0]
    m["n_conflict"] = c.execute(
        "SELECT count(*) FROM person_trait_conflict").fetchone()[0]
    m["n_conflict_sit"] = c.execute(
        "SELECT count(*) FROM person_trait_conflict WHERE conflict_type='情境差异'"
    ).fetchone()[0]
    m["n_conflict_src"] = c.execute(
        "SELECT count(*) FROM person_trait_conflict WHERE conflict_type='史料对立'"
    ).fetchone()[0]

    # ---------- C 关系密度 ----------
    m["n_edge"] = c.execute("SELECT count(*) FROM relation").fetchone()[0]
    m["n_edge_quote"] = c.execute(
        "SELECT count(*) FROM relation WHERE evidence_type='quote'").fetchone()[0]
    m["n_edge_context"] = c.execute(
        "SELECT count(*) FROM relation WHERE evidence_type='context'").fetchone()[0]
    m["n_person_edge"] = c.execute(
        "SELECT count(DISTINCT from_id) FROM relation").fetchone()[0]
    m["rel_types"] = c.execute(
        "SELECT rel_type, count(*) FROM relation GROUP BY rel_type "
        "ORDER BY count(*) DESC").fetchall()

    # ---------- D 六轴分布 ----------
    # 只统计双极轴：三观是三分类，混进来会让「正/负」失去意义。
    m["axis_dist"] = c.execute("""
        SELECT axis,
               count(*) AS n,
               sum(CASE WHEN score > 0.19 THEN 1 ELSE 0 END) AS pos,
               sum(CASE WHEN score < -0.19 THEN 1 ELSE 0 END) AS neg,
               round(avg(score), 3) AS mean
        FROM person_trait
        WHERE score IS NOT NULL AND axis IN ('进取','刚柔','疑信','宽容','决疑','义利')
        GROUP BY axis
        ORDER BY CASE axis WHEN '进取' THEN 1 WHEN '刚柔' THEN 2 WHEN '疑信' THEN 3
                           WHEN '宽容' THEN 4 WHEN '决疑' THEN 5 ELSE 6 END
    """).fetchall()

    # 置信度分布：判断画像是不是「一堆低可信度条目凑数」
    m["conf_bucket"] = c.execute("""
        SELECT CASE WHEN confidence >= 0.7 THEN '高(≥0.7)'
                    WHEN confidence >= 0.4 THEN '中(0.4~0.7)'
                    ELSE '低(<0.4)' END AS b, count(*)
        FROM person_trait WHERE score IS NOT NULL GROUP BY b ORDER BY b
    """).fetchall()
    return m


def report(m):
    L = []
    A = L.append
    A("=" * 68)
    A("知识图谱指标看板")
    A("=" * 68)

    A("\n【A 抽取覆盖】—— 决定还值不值得继续投")
    A(f"  史书/卷         {m['n_source']:>8,} 篇        {m['n_char']:>12,} 字")
    A(f"  已抽篇目        {m['n_source_done']:>8,} 篇        {pct(m['n_source_done'], m['n_source']):>5.1f}%")
    A(f"  有 claim 的段   {m['n_passage_claimed']:>8,} / {m['n_passage']:,}   {pct(m['n_passage_claimed'], m['n_passage']):>5.1f}%")
    A(f"  覆盖口径段      {m['n_passage_covered']:>8,} / {m['n_passage']:,}   {pct(m['n_passage_covered'], m['n_passage']):>5.1f}%   ← 含纯事件段")
    A(f"  人物            {m['n_person']:>8,}        有论断(claim 主语) {m['n_person_claimed']:,}"
      f"（{pct(m['n_person_claimed'], m['n_person'])}%）")
    A(f"  仅被提及        {m['n_person'] - m['n_person_claimed']:>8,}        从未当过 claim 主语"
      f"（占比 {pct(m['n_person'] - m['n_person_claimed'], m['n_person'])}%）")
    A(f"  claim/mention   {m['n_claim']:>8,} / {m['n_mention']:,}")
    A(f"  地点/事件       {m['n_place']:>8,} / {m['n_event']:,}")
    A(f"  判读：段落覆盖 {pct(m['n_passage_covered'], m['n_passage'])}% 是当前最大瓶颈。")

    A("\n【B 画像覆盖】—— 决定「人物卡」能不能立起来")
    A(f"  有人任一轴画像  {m['n_person_any_axis']:>8,} / {m['n_person']:,}   {pct(m['n_person_any_axis'], m['n_person']):>5.1f}%")
    A(f"  有 ≥3 轴        {m['n_person_3axis']:>8,}                 {pct(m['n_person_3axis'], m['n_person']):>5.1f}%")
    A(f"  完整六轴        {m['n_person_six_axis']:>8,}                 {pct(m['n_person_six_axis'], m['n_person']):>5.1f}%")
    A(f"  trait_claim     {m['trait_claim_total']:>8,} 条：已判出极性 {m['trait_claim_scored']:,}"
      f"（{pct(m['trait_claim_scored'], m['trait_claim_total'])}%）"
      f" / 三观标签 {m['trait_claim_value']:,} / 待判 {m['trait_claim_pending']:,}")
    A(f"  情境行/矛盾     {m['n_situation_row']:,} / {m['n_conflict']}（情境差异 {m['n_conflict_sit']} / 史料对立 {m['n_conflict_src']}）")
    if m["conf_bucket"]:
        A("  置信度分布      " + "  ".join(f"{b} {n:,}人" for b, n in m["conf_bucket"]))
    A(f"  判读：六轴完整体 {m['n_person_six_axis']} 人。规则判出 "
      f"{pct(m['trait_claim_scored'], m['trait_claim_total'])}%（规则+LLM），"
      f"剩余 {m['trait_claim_pending']:,} 条待判 → 画像覆盖要靠 LLM 补标推进，"
      f"规则词表追不上性格记载的长尾。")

    A("\n【C 关系密度】—— 决定关系网是不是只有少数名人")
    A(f"  关系边          {m['n_edge']:>8,}        引文实证 {m['n_edge_quote']:,}"
      f"（{pct(m['n_edge_quote'], m['n_edge'])}%） / 语境推定 {m['n_edge_context']:,}")
    A(f"  有边的人物      {m['n_person_edge']:>8,} / {m['n_person']:,}   {pct(m['n_person_edge'], m['n_person']):>5.1f}%")
    if m["n_person_edge"]:
        A(f"  人均边数        {m['n_edge'] / m['n_person_edge']:>8.1f} 条（仅有边者）")
    for rt, n in m["rel_types"]:
        A(f"    {rt:<12} {n:>8,}")
    A(f"  判读：{pct(m['n_person_edge'], m['n_person'])}% 的人有边。"
      f"边集中在少数名人身上，扩覆盖会自然改善，不必单独修。")

    A("\n【D 六轴分布】—— 查系统性偏正/偏负")
    A(f"  {'轴':<6}{'总人数':>8}{'正向':>8}{'反向':>8}{'均值':>8}   形态")
    for axis, n, pos, neg, mean in m["axis_dist"]:
        pr, nr = pct(pos or 0, n), pct(neg or 0, n)
        flag = ""
        # 单边超过 85% 是危险信号：要么该轴词表只收了一个方向的词，
        # 要么该轴在这个语料里天然单极 —— 都要人工看一眼才知道是哪种。
        if pr >= 85:
            flag = "  ⚠ 严重偏正"
        elif nr >= 85:
            flag = "  ⚠ 严重偏负"
        elif pr >= 70 or nr >= 70:
            flag = "  · 偏斜"
        A(f"  {axis:<6}{n:>8,}{pos or 0:>8,}{neg or 0:>8,}{mean if mean is not None else 0:>8.3f}{flag}")
    A("  判读：单边 ≥85% 说明该轴词表可能只收了一个方向（实测踩过：宽容轴漏收")
    A("        「轻慢/侮辱/无礼/素慢」导致刘邦单向偏高）。偏斜不等于错，但要看一眼。")
    A("=" * 68)
    return "\n".join(L)


def to_md(m):
    """生成 DASHBOARD.md —— 供交付/汇报时直接引用，避免每次手抄数字。"""
    L = [f"# 知识图谱指标看板", "",
         f"> 由 `scripts/dashboard.py` 生成，数字来自 `db/history.db` 实时统计。", ""]
    L += ["## A 抽取覆盖", "",
          "| 指标 | 数值 | 占比 |", "|---|---|---|",
          f"| 史书篇目 | {m['n_source']:,} | — |",
          f"| 已抽篇目 | {m['n_source_done']:,} | {pct(m['n_source_done'], m['n_source'])}% |",
          f"| 有 claim 的段 | {m['n_passage_claimed']:,} / {m['n_passage']:,} | {pct(m['n_passage_claimed'], m['n_passage'])}% |",
          f"| 覆盖口径段（含纯事件） | {m['n_passage_covered']:,} / {m['n_passage']:,} | {pct(m['n_passage_covered'], m['n_passage'])}% |",
          f"| 人物 | {m['n_person']:,}（当过 claim 主语 {m['n_person_claimed']:,}） | {pct(m['n_person_claimed'], m['n_person'])}% |",
          f"| 仅被提及、无论断 | {m['n_person'] - m['n_person_claimed']:,} | {pct(m['n_person'] - m['n_person_claimed'], m['n_person'])}% |",
          f"| claim / mention | {m['n_claim']:,} / {m['n_mention']:,} | — |",
          f"| 地点 / 事件 | {m['n_place']:,} / {m['n_event']:,} | — |", ""]
    L += ["## B 画像覆盖", "",
          "| 指标 | 人数 | 占比 |", "|---|---|---|",
          f"| 任一轴有画像 | {m['n_person_any_axis']:,} | {pct(m['n_person_any_axis'], m['n_person'])}% |",
          f"| ≥3 轴 | {m['n_person_3axis']:,} | {pct(m['n_person_3axis'], m['n_person'])}% |",
          f"| 完整六轴 | {m['n_person_six_axis']:,} | {pct(m['n_person_six_axis'], m['n_person'])}% |", "",
          f"`trait_claim` {m['trait_claim_total']:,} 条：已判出极性 {m['trait_claim_scored']:,}"
          f"（{pct(m['trait_claim_scored'], m['trait_claim_total'])}%）、"
          f"三观标签 {m['trait_claim_value']:,}、待 LLM 判定 {m['trait_claim_pending']:,}。", "",
          f"矛盾归因 {m['n_conflict']} 条（情境差异 {m['n_conflict_sit']} / 史料对立 {m['n_conflict_src']}）。", ""]
    L += ["## C 关系密度", "",
          "| 指标 | 数值 |", "|---|---|",
          f"| 关系边 | {m['n_edge']:,} |",
          f"| 引文实证 / 语境推定 | {m['n_edge_quote']:,} / {m['n_edge_context']:,} |",
          f"| 有边的人物 | {m['n_person_edge']:,} / {m['n_person']:,}（{pct(m['n_person_edge'], m['n_person'])}%） |", ""]
    L += ["| 关系类型 | 边数 |", "|---|---|"]
    L += [f"| {rt} | {n:,} |" for rt, n in m["rel_types"]]
    L += ["", "## D 六轴分布", "",
          "| 轴 | 人数 | 正向 | 反向 | 均值 |", "|---|---|---|---|---|"]
    for axis, n, pos, neg, mean in m["axis_dist"]:
        L.append(f"| {axis} | {n:,} | {pos or 0:,}（{pct(pos or 0, n)}%） | "
                 f"{neg or 0:,}（{pct(neg or 0, n)}%） | {mean if mean is not None else 0:.3f} |")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="把指标写成 JSON")
    ap.add_argument("--md", help="把指标写成 Markdown")
    args = ap.parse_args()

    if not DB.exists():
        raise SystemExit(f"找不到 {DB}")
    con = sqlite3.connect(DB, timeout=60)
    m = collect(con)
    con.close()

    print(report(m))

    if args.json:
        # axis_dist / rel_types / conf_bucket 是 sqlite3 的 tuple，转成可 JSON 的结构
        out = dict(m)
        out["axis_dist"] = [
            {"axis": a, "n": n, "pos": p or 0, "neg": g or 0, "mean": mn}
            for a, n, p, g, mn in m["axis_dist"]]
        out["rel_types"] = [{"rel_type": r, "n": n} for r, n in m["rel_types"]]
        out["conf_bucket"] = [{"bucket": b, "n": n} for b, n in m["conf_bucket"]]
        Path(args.json).write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[JSON] {args.json}")

    if args.md:
        Path(args.md).write_text(to_md(m), encoding="utf-8")
        print(f"[MD]   {args.md}")


if __name__ == "__main__":
    main()
