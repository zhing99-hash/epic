#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""用 LLM 补判规则判不出极性的性格/三观 claim。

为什么要这一步：
    纯规则在 claim 级能判出 27.9%，但**人物级只有 3.1% 的人有任一轴**、
    完整六轴只有 2 人。原因是性格类 claim 的分布极度长尾 —— 规则词表
    覆盖了高频表述（猜忌/宽厚/进取），剩下的是「不肯竟學」「每自比於管仲」
    这类必须读懂语境才能判的句子。靠人写词表追这个长尾是无穷工作。

    所以规则负责高频、可复现的部分，LLM 负责长尾语义，两者结果都落在
    trait_claim 这张缓存表里，下游 build_traits.py 不区分来源。

三道本地闸（LLM 判错比不判更糟，所以宁可丢）：
    ① claim_id 必须在本批输入里 —— 防它张冠李戴到别人身上
    ② evidence 必须是该 claim 的 quote 连续子串 —— 防编造依据
    ③ axis 必须合法、score 必须在 [-1,1]
    任何一条不过就丢弃，该条保持 pending，不会污染画像。

用法：
    ./.venv/Scripts/python.exe scripts/trait_llm.py --dry-run          # 只打印 1 批 prompt
    ./.venv/Scripts/python.exe scripts/trait_llm.py --limit 5          # 试跑 5 批
    ./.venv/Scripts/python.exe scripts/trait_llm.py                    # 全量
    ./.venv/Scripts/python.exe scripts/trait_llm.py --stats            # 只看待判规模
"""
import sys
import json
import time
import sqlite3
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex
import trait_axes as T

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

BATCH = 10          # 每批条数：同一人的多条尽量放一批，让模型看到这个人的整体表现
SITUATIONS = T.SITUATION_ORDER

# evidence 校验要过简繁一道：原文是繁体，模型有时把依据转成简体写回来
# （实测丢弃 35 条里约一半是「行钦以飞语上奏」← 原文「行欽以飛語上奏」）。
# 这不是编造，是转写差异，直接丢会浪费正确判定。但必须显式告警 ——
# 系统 python 没装 opencc 时会静默退化成严格匹配，静默降级是本项目明令禁止的。
try:
    from opencc import OpenCC
    _T2S = OpenCC("t2s").convert
except Exception:
    _T2S = None
    print("[警告] opencc 不可用：evidence 只做严格匹配，简繁转写差异会被误丢（约 1%）",
          file=sys.stderr)

SYSTEM = """你是史料语义标注员。任务：判断一条史书记载是否在描述某人的**性格或三观**，若是则给出轴与极性。

铁律（违反则该条作废）：
1. 只判断**主体本人**的特质。文中其他人、其他势力的行为不算。
   反例：「项羽恐诸侯背叛」—— 背叛的是诸侯，不是项羽的义利取向，应返回 null。
   反例：「因有人进谗言而获罪」—— 谗言是他人行为，不是主体的疑信取向，应返回 null。
2. evidence 必须是给定 quote 中【逐字连续出现】的片段，不超过 20 字。
   它是你的判断依据，不是你的解释。
3. 拿不准就返回 null。**判不出比判错好**。情绪（怒/惧/喜）、遭遇（被围/获罪）、
   他人评价（人皆称其贤）都不算主体特质。
4. score 是极性强度，不是好坏评价：
   - 进取轴：+1 = 积极有为/主动请命，-1 = 守成/退让/不肯作为
   - 刚柔轴：+1 = 强硬果决/刚狠，-1 = 隐忍圆融/柔和
   - 疑信轴：+1 = 推诚待下/用人不疑，-1 = 猜忌多疑
   - 宽容轴：+1 = 宽厚容人/不念旧恶，-1 = 严刑峻法/诛戮残忍
   - 决疑轴：+1 = 当机立断/纳谏，-1 = 优柔反复/拒谏
   - 义利轴：+1 = 重名节道义/辞让，-1 = 逐利徇私
   注意：残忍属于宽容轴（负），不属于刚柔轴；「刚狠」在刚柔轴是正。
5. 三观轴（三观.政治 / 三观.价值 / 三观.思想）是**分类不是极性**，
   这类只填 axis 与 label（如 分权/集权/仁政/法治/儒家/道家），score 填 null。

输出严格 JSON，不要 markdown，不要解释：
{"items":[{"claim_id":"cl-xxx","axis":"宽容","score":-0.8,"evidence":"坑杀秦卒","situation":"军事","label":null}]}
不判的条目返回 {"claim_id":"cl-xxx","axis":null,"score":null,"evidence":null,"situation":null,"label":null}
必须对输入的每一条都给出一条输出，顺序与输入一致。"""

USER_TMPL = """以下是待判条目（每行：claim_id | 人物 | 谓词 | 记载内容 | 原文引文）：

{rows}

逐条判断并输出 JSON。"""


def axis_ok(axis):
    return axis in T.BIPOLAR_AXES or axis in T.TRIAD_AXES


def norm_axis(raw):
    """把模型返回的轴名归一到六轴/三观的短名。

    实测模型会照着输入行的 predicate 抄回「性格.刚柔」而不是轴名「刚柔」——
    这不是错误答案，是它把轴名理解成了谓词全称。直接判非法会把 6% 的正确
    判定丢掉（试跑 50 条里 3 条全是这一类）。所以先尝试经 trait_axes.axis_of
    归一，归不了才算非法。
    """
    if not raw:
        return None
    raw = str(raw).strip()
    if axis_ok(raw):
        return raw
    via_pred = T.axis_of(raw)
    if via_pred and axis_ok(via_pred):
        return via_pred
    # 「三观.儒家」这类：轴合法但 label 混在轴名里，取前缀
    if raw.startswith("三观."):
        for ax in T.TRIAD_AXES:
            if raw == ax or raw.startswith(ax):
                return ax
    return None


def load_pending(con, limit_persons=None):
    """取待判条目，按人物聚批。

    为什么不按 claim_id 顺序批：同一人物的多条放在一起，模型能据此校正方向
    （单看「不肯竟學」判不出是进取还是别的，配合此人其它记载就容易了）。
    同时避免「一人几十条被切到不同批」导致同一人判出互相矛盾的方向。
    """
    rows = con.execute("""
        SELECT tc.claim_id, tc.person_id, tc.predicate,
               c.subject_id, c.object_value, c.quote
        FROM trait_claim tc JOIN claim c ON c.claim_id = tc.claim_id
        WHERE tc.method = 'pending'
        ORDER BY tc.person_id, tc.claim_id
    """).fetchall()
    return rows


def build_batches(rows, size=BATCH):
    """按 person_id 连续聚批（rows 已按 person_id 排序）。"""
    out, cur = [], []
    for r in rows:
        cur.append(r)
        if len(cur) >= size:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def render_rows(batch, names):
    lines = []
    for cid, pid, pred, _sid, val, quote in batch:
        nm = names.get(pid, pid)
        q = (quote or "").replace("\n", " ")
        v = (val or "").replace("\n", " ")
        lines.append(f"{cid} | {nm} | {pred} | {v[:60]} | {q[:120]}")
    return "\n".join(lines)


def judge(batch, names, env):
    """跑一批，返回 (通过列表, 丢弃列表, 原始文本)。"""
    user = USER_TMPL.format(rows=render_rows(batch, names))
    txt = ex.call_llm([{"role": "system", "content": SYSTEM},
                       {"role": "user", "content": user}], env)
    data = ex.parse_json(txt)
    items = data.get("items") or []
    by_id = {r[0]: r for r in batch}
    ok, dropped = [], []
    for it in items:
        cid = (it.get("claim_id") or "").strip()
        if cid not in by_id:
            dropped.append((cid, "claim_id 不在本批输入"))
            continue
        axis = it.get("axis")
        if axis in (None, "", "null"):
            continue                      # 模型主动弃判，属正常结果，不算丢弃
        axis = norm_axis(axis)
        if axis is None:
            dropped.append((cid, f"非法轴 {it.get('axis')!r}"))
            continue
        score = it.get("score")
        ev = (it.get("evidence") or "").strip()
        quote = by_id[cid][5] or ""
        # evidence 必须是原引文的连续子串 —— 这是防编造依据的核心一道闸。
        # 简繁差异单独放行（见文件头 _T2S 说明），其余一律丢弃。
        if ev and ev not in quote:
            if _T2S is not None and _T2S(ev) in _T2S(quote):
                pass                      # 转写差异，判定保留
            else:
                dropped.append((cid, f"evidence 不在原文：{ev[:20]}"))
                continue
        if axis in T.TRIAD_AXES:
            score = None                  # 三观是分类，极性无意义
            # 三观必须有 label 才有信息量：person_value 是按 hits 里的标签累加的，
            # 没有标签这条判定到了下游什么也产生不了。此时不入库，保持 pending。
            lb = (it.get("label") or "").strip()
            if not lb:
                continue
            hits_json = json.dumps([lb], ensure_ascii=False)
        else:
            try:
                score = float(score)
            except (TypeError, ValueError):
                dropped.append((cid, f"score 非数值 {score!r}"))
                continue
            if not (-1.0 <= score <= 1.0):
                dropped.append((cid, f"score 越界 {score}"))
                continue
            # hits 字段的约定是 **JSON 数组**（规则侧写的是命中词表，三观侧写的是标签）。
            # 写成裸字符串会让 build_traits 的 json.loads 直接崩 —— 实测踩过。
            hits_json = json.dumps([ev], ensure_ascii=False) if ev else None
        sit = it.get("situation")
        if sit not in SITUATIONS:
            sit = T.situation_of(quote or "", by_id[cid][4] or "")
        ok.append({
            "claim_id": cid, "axis": axis, "score": score,
            "evidence": ev, "situation": sit, "label": it.get("label"),
            "hits_json": hits_json,
        })
    return ok, dropped, txt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, help="只跑前 N 批（试跑用）")
    ap.add_argument("--dry-run", action="store_true", help="只打印 1 批 prompt，不调用模型")
    ap.add_argument("--stats", action="store_true", help="只看待判规模")
    ap.add_argument("--apply", action="store_true", help="写库（不加只打印统计）")
    ap.add_argument("--show", type=int, default=0, help="打印前 N 条判定明细供人眼复核")
    args = ap.parse_args()

    con = sqlite3.connect(DB, timeout=90)
    rows = load_pending(con)
    batches = build_batches(rows)

    print(f"待判 {len(rows):,} 条 / {len(batches)} 批（每批 {BATCH}）")
    if args.stats:
        d = con.execute("""SELECT person_id, count(*) FROM trait_claim
                           WHERE method='pending' GROUP BY person_id
                           ORDER BY 2 DESC LIMIT 5""").fetchall()
        n_ppl = con.execute(
            "SELECT count(DISTINCT person_id) FROM trait_claim "
            "WHERE method='pending'").fetchone()[0]
        print(f"涉及 {n_ppl:,} 人")
        print("待判最多的人：" + "  ".join(f"{p}({n})" for p, n in d))
        con.close()
        return 0
    if not rows:
        print("没有待判条目。")
        con.close()
        return 0

    names = dict(con.execute("SELECT person_id, canonical_name FROM person").fetchall())

    if args.dry_run:
        print("\n" + "=" * 60 + "\n第 1 批 prompt\n" + "=" * 60)
        print(USER_TMPL.format(rows=render_rows(batches[0], names)))
        con.close()
        return 0

    env = ex.load_env()
    todo = batches[:args.limit] if args.limit else batches
    n_ok = n_drop = n_err = n_null = 0
    t0 = time.time()
    hits = []          # 通过的条目
    drop_log = []

    for i, b in enumerate(todo):
        try:
            ok, dropped, _txt = judge(b, names, env)
        except Exception as exc:
            n_err += 1
            print(f"  [{i + 1}/{len(todo)}] 失败：{repr(exc)[:120]}", file=sys.stderr)
            continue
        n_ok += len(ok)
        n_drop += len(dropped)
        n_null += len(b) - len(ok) - len(dropped)
        hits.extend(ok)
        drop_log.extend(dropped)
        if (i + 1) % 5 == 0 or i + 1 == len(todo):
            el = time.time() - t0
            print(f"  [{i + 1}/{len(todo)}] 判出 {n_ok} / 弃判 {n_null} / 丢弃 {n_drop}"
                  f" / 失败 {n_err} 批   已用 {el:.0f}s", flush=True)

    if args.show and hits:
        bmap = {r[0]: r for r in rows}
        print("\n判定明细（人眼复核：轴与极性是否对着原文）：")
        for h in hits[:args.show]:
            r = bmap.get(h["claim_id"])
            if not r:
                continue
            _cid, pid, pred, _sid, val, quote = r
            print(f"  {names.get(pid, pid)}  [{pred}]  {str(val)[:44]}")
            print(f"      → {h['axis']} {h['score'] if h['score'] is not None else '(分类)'}"
                  f"  依据「{h['evidence']}」  情境 {h['situation']}")

    total = n_ok + n_null + n_drop
    print(f"\n{'=' * 60}")
    print(f"判出 {n_ok}（{n_ok / total * 100:.1f}%）  弃判 {n_null}（{n_null / total * 100:.1f}%）"
          f"  丢弃 {n_drop}（{n_drop / total * 100:.1f}%）  失败 {n_err} 批")
    if drop_log:
        print("\n丢弃明细（前 8 条）：")
        for cid, why in drop_log[:8]:
            print(f"  {cid}  {why}")

    if not args.apply:
        print("\n[未写库] 加 --apply 才落库。")
        con.close()
        return 0

    # 写库：只更新 method='pending' 的行，规则已判的绝不覆盖。
    # 这是硬约束 —— 规则判出的是可复现的高置信结果，被 LLM 覆盖会让结果无法回溯。
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    n_upd = 0
    for h in hits:
        cur = con.execute("""
            UPDATE trait_claim SET axis=?, score=?, method='llm', hits=?, situation=?,
                   updated_at=?
            WHERE claim_id=? AND method='pending'
        """, (h["axis"], h["score"], h["hits_json"], h["situation"], ts, h["claim_id"]))
        n_upd += cur.rowcount
    con.commit()
    print(f"\n[写库] 更新 {n_upd} 条（method: pending → llm）")

    left = con.execute("SELECT count(*) FROM trait_claim WHERE method='pending'").fetchone()[0]
    print(f"剩余待判 {left:,} 条")
    print("\n下一步：重跑 scripts/build_traits.py 让画像表吸收这批判定。")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
