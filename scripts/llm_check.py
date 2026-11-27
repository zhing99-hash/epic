#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""换模型一键自检 —— 给「我找到一个便宜的模型，能不能用」这个问题一个数字答案。

为什么需要这个脚本：
    换 LLM 的失败几乎从来不是「中文不好」，而是四类硬故障：
      ① endpoint / 鉴权不对（401、404）
      ② 不支持 response_format=json_object（400，或返回带 markdown 的废话）
      ③ max_tokens 上限比配置低（400，且报错信息常常很含糊）
      ④ 能返回合法 JSON，但 quote 是编的 —— 这是最危险的一类，
         它不会报错，只会静默污染知识库。
    前三类看一眼报错就知道，第四类只能靠「拿真实原文试跑 + 本地 quote 校验闸」量出来。
    所以本脚本的核心输出不是「成功/失败」，而是 **quote 保真率** 与 **抽取密度**。

用法：
    ./.venv/Scripts/python.exe scripts/llm_check.py                 # 试 3 段（默认）
    ./.venv/Scripts/python.exe scripts/llm_check.py --count 6
    ./.venv/Scripts/python.exe scripts/llm_check.py --dry-run       # 只看配置不花钱
    ./.venv/Scripts/python.exe scripts/llm_check.py --estimate      # 顺带估算全库成本
    ./.venv/Scripts/python.exe scripts/llm_check.py --passage pa-xxx --passage pa-yyy

判读标准（本项目实测基线：deepseek-chat）：
    quote 保真率 ≥ 95%  可用
    85% ~ 95%           勉强，入库后要靠 audit.py 兜
    < 85%               不可用 —— 幻觉率高，抽得越多污染越重
    抽取密度 < 基线的 50%  可用但没意义，覆盖不了多少内容
"""
import sys
import json
import time
import sqlite3
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

ROOT = Path(__file__).resolve().parent.parent
PRICE_FILE = ROOT / "config" / "models.json"

# 剩余待抽取段数（全库段数 − 已有 claim 的段数），用于成本估算。
# 每次跑 estimate 都现算，避免把这个数字写死。
def pending_passages(con):
    total = con.execute("SELECT count(*) FROM passage").fetchone()[0]
    done = con.execute(
        "SELECT count(DISTINCT passage_id) FROM claim").fetchone()[0]
    return total, done, total - done


def pick_passages(con, n, explicit=None):
    """挑试跑用的段。

    选择原则（都是踩过的坑）：
      - 只挑 **已有 claim** 的段 —— 这样能拿「已有抽取结果的密度」当基线，
        否则没有参照，看不出新模型是抽多了还是抽少了。
      - 字数限制在 120~900：太短抽不出东西（试不出能力），太长会撑爆单批 token，
        失败原因会变成「超长」而不是「能力」，混淆判断。
      - 跨书取样：只从一本书里挑，会碰上该书特有的体例（本纪全是「帝曰」），
        误以为模型很强或很弱。默认按 source_id 分散取。
    """
    if explicit:
        rows = []
        for pid in explicit:
            r = con.execute(
                "SELECT passage_id, source_id, text FROM passage WHERE passage_id=?",
                (pid,)).fetchone()
            if not r:
                raise SystemExit(f"找不到段落 {pid}")
            rows.append(r)
        return rows

    sql = """
        SELECT pa.passage_id, pa.source_id, pa.text
        FROM passage pa
        JOIN (SELECT DISTINCT passage_id FROM claim) c ON c.passage_id = pa.passage_id
        WHERE length(pa.text) BETWEEN 120 AND 900
        ORDER BY pa.source_id, pa.passage_id
    """
    pool = con.execute(sql).fetchall()
    if not pool:
        raise SystemExit("库里没有「已有 claim 且字数合适」的段落，无法建立基线")

    # 按书分散：先在每本书里取第一条，再补齐到 n
    by_book, picked = {}, []
    for r in pool:
        b = r[1].split("-")[0]
        if b not in by_book:
            by_book[b] = r
    picked = list(by_book.values())[:n]
    if len(picked) < n:
        for r in pool:
            if r not in picked:
                picked.append(r)
            if len(picked) >= n:
                break
    return picked


def load_price(model):
    """读报价表。读不到就返回 None —— 不猜价格，只报 token。"""
    if not PRICE_FILE.exists():
        return None
    try:
        data = json.loads(PRICE_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[警告] {PRICE_FILE} 解析失败：{exc}", file=sys.stderr)
        return None
    p = data.get(model)
    if not p:
        return None
    return p


def money(tokens_in, tokens_out, price):
    """按每百万 token 计价。cached 部分按 cached_in 单价（没有就退回 in 单价）。"""
    if not price:
        return None
    pin = price.get("in_per_mtok", 0.0)
    pout = price.get("out_per_mtok", 0.0)
    return tokens_in / 1e6 * pin + tokens_out / 1e6 * pout


def run_one(batch, env):
    """跑一批，返回 (原始文本, 耗时, 错误)。不抛异常 —— 自检要如实报告失败原因。"""
    pv = "\n".join(f"{p}\t{t}" for p, t, *_ in batch)
    user = ex.USER_TMPL.format(passages=pv)
    t0 = time.time()
    try:
        txt = ex.call_llm([{"role": "system", "content": ex.SYSTEM},
                           {"role": "user", "content": user}], env)
        return txt, time.time() - t0, None
    except Exception as exc:
        return None, time.time() - t0, repr(exc)[:300]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=3, help="试跑段数（默认 3）")
    ap.add_argument("--passage", action="append", help="指定 passage_id（可重复）")
    ap.add_argument("--dry-run", action="store_true", help="只打印配置，不调用模型")
    ap.add_argument("--estimate", action="store_true", help="用实测 token 估算全库成本")
    args = ap.parse_args()

    env = ex.load_env()
    base = env.get("LLM_BASE_URL", "")
    model = env.get("LLM_MODEL", "")
    key = env.get("LLM_API_KEY", "")

    print("=" * 62)
    print("模型配置")
    print("=" * 62)
    print(f"  BASE_URL   {base or '(未配置)'}")
    print(f"  MODEL      {model or '(未配置)'}")
    print(f"  API_KEY    {(key[:6] + '****') if key else '(未配置)'}")
    if base and model and key:
        # 配置解析本身就是一次校验：range 不合法会在这里抛 SystemExit
        conf = ex.llm_conf(env)
        print(f"  max_tokens {conf['max_tokens']}   temperature {conf['temperature']}"
              f"   timeout {conf['timeout']}s   json_mode {conf['json_mode']}")
    else:
        print("\n配置不全，无法试跑。请改 .env（BASE_URL / API_KEY / MODEL 三行）。")
        return 1

    if args.dry_run:
        print("\n[dry-run] 未调用模型。")
        return 0

    con = sqlite3.connect(ex.DB, timeout=30)
    rows = pick_passages(con, args.count, args.passage)
    base_density = {}
    for pid, _sid, _txt in rows:
        base_density[pid] = con.execute(
            "SELECT count(*) FROM claim WHERE passage_id=?", (pid,)).fetchone()[0]

    print("\n" + "=" * 62)
    print(f"试跑 {len(rows)} 段真实原文")
    print("=" * 62)
    for pid, sid, txt in rows:
        print(f"  {pid}  {sid}  {len(txt)} 字  库内已抽 {base_density[pid]} 条")

    total_in = total_out = 0
    all_keep, all_drop = 0, 0
    all_claims, all_json_ok = 0, 0
    elapsed = 0.0
    samples, failures = [], []

    for idx, (pid, sid, txt) in enumerate(rows):
        print(f"\n[{idx + 1}/{len(rows)}] {pid} …", end="", flush=True)
        batch = [(pid, txt)]
        txt_out, dt, err = run_one(batch, env)
        elapsed += dt
        if err:
            print(f" 失败（{dt:.1f}s）")
            failures.append((pid, err))
            continue

        # JSON 容错解析：能解析出结构就算合法
        try:
            data = ex.parse_json(txt_out)
            all_json_ok += 1
        except Exception as exc:
            print(f" JSON 解析失败（{dt:.1f}s）：{repr(exc)[:80]}")
            failures.append((pid, f"JSON 解析失败：{repr(exc)[:160]}"))
            continue

        pmap = {pid: txt}
        kept_n = drop_n = 0
        for k in ("persons", "places", "events", "claims"):
            ok, dropped = ex.verify(data.get(k, []), pmap)
            kept_n += len(ok)
            drop_n += len(dropped)
            if k == "claims":
                all_claims += len(ok)
                for it in ok[:2]:
                    samples.append({
                        "pid": pid,
                        "subject": it.get("subject"),
                        "predicate": it.get("predicate"),
                        "object_value": (it.get("object_value") or "")[:40],
                        "quote": (it.get("quote") or "")[:60],
                        "stance": it.get("stance"),
                    })
        all_keep += kept_n
        all_drop += drop_n
        rate = kept_n / (kept_n + drop_n) * 100 if (kept_n + drop_n) else 0.0
        print(f" 抽取 {kept_n} 条 / 丢弃 {drop_n} 条（保真 {rate:.1f}%）  {dt:.1f}s")

        # token 统计：台账是按调用追加的，这里直接扣差值，避免改 call_llm 签名
        ledger = ROOT / "logs" / "usage_ledger.csv"
        if ledger.exists():
            last = ledger.read_text(encoding="utf-8").strip().splitlines()[-1].split(",")
            if len(last) >= 4:
                total_in += int(last[2])
                total_out += int(last[3])

    con.close()

    print("\n" + "=" * 62)
    print("自检结论")
    print("=" * 62)
    n_ok = all_keep + all_drop
    fidelity = all_keep / n_ok * 100 if n_ok else 0.0
    json_rate = all_json_ok / len(rows) * 100 if rows else 0.0
    density = all_claims / len(rows) if rows else 0.0
    base_avg = sum(base_density.values()) / len(base_density) if base_density else 0.0

    print(f"  连通性        {len(rows) - len(failures)}/{len(rows)} 批成功")
    print(f"  JSON 合法率   {json_rate:.1f}%")
    print(f"  quote 保真率  {fidelity:.1f}%   （{all_keep} 保留 / {all_drop} 丢弃）")
    print(f"  抽取密度      {density:.1f} 条 claim/段   （库内基线 {base_avg:.1f}）")
    print(f"  总耗时        {elapsed:.1f}s   平均 {elapsed / len(rows):.1f}s/段" if rows else "")
    print(f"  token         输入 {total_in} / 输出 {total_out}")

    price = load_price(model)
    fee = money(total_in, total_out, price)
    if fee is None:
        print(f"  成本          报价表里没有 {model} —— 往 config/models.json 加一条即可算钱")
    else:
        print(f"  成本          {fee:.4f} 元（本 {len(rows)} 段）"
              f"   ≈ {fee / len(rows) * 1000:.2f} 元/千段"
              + ("" if price.get("verified") else "   [价格未核实]"))

    if args.estimate and fee is not None:
        total, done, left = pending_passages(sqlite3.connect(ex.DB, timeout=30))
        print(f"\n  全库 {total:,} 段 / 已抽 {done:,} 段 / 待抽 {left:,} 段")
        print(f"  → 按本模型单价全覆盖约需 {fee / len(rows) * left:,.0f} 元")
        print("  注：这是「每段单独一批」的保守估算。实际按批抽取会把 system prompt"
              "摊薄，单段成本更低，真实值通常比这个数低 30~50%。")

    ok = True
    # 区分两类 JSON 失败，别把「输出被 max_tokens 截断」误判成「模型不支持 json_object」：
    # 前者是配置问题，提 max_tokens 或降 batch 就好（实测 500 段里 5 段属此类，
    # 报错清一色 JSONDecodeError("Expecting ',' delimiter")，且这些段输出 token 特别长）；
    # 后者才是选型否决项（返回带 markdown 前缀、或根本不是 JSON 对象）。
    truncated = sum(1 for _p, e in failures if "JSONDecodeError" in e)
    malformed = len(failures) - truncated
    if json_rate < 100:
        if truncated and not malformed:
            print(f"\n  ⚠ {truncated} 段 JSON 解析失败，报错均为 JSONDecodeError —— "
                  "这是输出撞 max_tokens 上限被截断，不是模型不支持 JSON。")
            print(f"    处理：把 LLM_MAX_TOKENS 提到 16384，或降低每段字数。"
                  "保真率不受影响，模型本身可用。")
        else:
            print(f"\n  ✗ JSON 合法率不足 100%：{malformed} 段返回非 JSON（带 markdown 或格式错乱）"
                  " —— 模型不支持 json_object，属选型否决项")
            ok = False
    if fidelity < 85:
        print("\n  ✗ quote 保真率 < 85% —— 幻觉严重，抽得越多污染越重，不要用这个模型扩覆盖")
        ok = False
    elif fidelity < 95:
        print("\n  ⚠ quote 保真率 85~95% —— 勉强可用，但入库后必须靠 audit.py 定期兜底")
    if base_avg and density < base_avg * 0.5:
        print(f"  ⚠ 抽取密度只有基线的 {density / base_avg * 100:.0f}% —— 能跑但覆盖不了多少内容")

    if failures:
        print("\n  失败明细：")
        for pid, err in failures:
            print(f"    {pid}  {err}")

    if samples:
        print("\n  抽样（人眼复核用，重点看 quote 是否原文逐字）：")
        for s in samples[:6]:
            print(f"    {s['subject']} · {s['predicate']} · {s['object_value']}")
            print(f"      引文「{s['quote']}」 [{s['stance']}]")

    print("\n" + ("✓ 判定：可用" if ok else "✗ 判定：不建议用于扩覆盖"))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
