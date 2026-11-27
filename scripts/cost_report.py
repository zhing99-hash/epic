"""抽取成本核算：用余额差 + token 台账校准真实单价，估算各书成本。

为什么需要：DeepSeek 的 deepseek-chat 实际路由到 deepseek-flash，且 thinking
模式默认开启，reasoning_tokens 按输出计费——按官方价目表估算会低估 3 倍以上。
只有「余额实际扣减 ÷ 台账 token」才能拿到真实单价。

用法：
    python scripts/cost_report.py               # 现状 + 估算
    python scripts/cost_report.py --snapshot    # 打基准点（换书/换模型时用）
    python scripts/cost_report.py --calibrate   # 用基准点算真实单价
"""
import argparse
import csv
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"
LEDGER = ROOT / "logs" / "usage_ledger.csv"
SNAPSHOT = ROOT / "logs" / "cost_snapshot.json"

# 各书体量（篇数 / 段落 / 万字）。成本按「调用次数」算，不是按字数——
# 每调用固定送 BATCH 段，而各书分段粒度差 2 倍（旧唐书 148 字/段 vs 宋史 68 字/段），
# 所以宋史这种碎段书按字估会严重低估。
BOOKS = [
    ("史记", 130, 6201, 72),
    ("新五代史", 75, 2901, 36),
    ("旧五代史", 152, 2919, 82),
    ("旧唐书", 215, 16106, 238),
    ("新唐书", 249, 33292, 224),
    ("宋史", 497, 72473, 490),
]


def load_env():
    p = ROOT / ".env"
    return {l.split("=")[0].strip(): l.split("=", 1)[1].strip()
            for l in p.read_text(encoding="utf-8").splitlines()
            if "=" in l and not l.strip().startswith("#")}


def balance(env):
    out = subprocess.run(
        ["curl", "-s", "-H", f"Authorization: Bearer {env['LLM_API_KEY']}",
         "https://api.deepseek.com/user/balance"],
        capture_output=True, text=True).stdout
    return float(json.loads(out)["balance_infos"][0]["total_balance"])


def ledger():
    if not LEDGER.exists():
        return 0, 0, 0, 0
    rows = list(csv.DictReader(LEDGER.open(encoding="utf-8")))
    return (len(rows),
            sum(int(r["prompt_tokens"]) for r in rows),
            sum(int(r["completion_tokens"]) for r in rows),
            sum(int(r["cached_tokens"]) for r in rows))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--calibrate", action="store_true")
    args = ap.parse_args()
    env = load_env()
    bal = balance(env)
    n, p, c, hit = ledger()

    print(f"账户余额：¥{bal:.2f}")
    print(f"台账累计：{n:,} 次调用 | 输入 {p:,}（缓存命中 {hit:,}） | 输出 {c:,}")
    if n:
        print(f"平均每调用：输入 {p/n:,.0f} / 输出 {c/n:,.0f} token")

    if args.snapshot:
        SNAPSHOT.write_text(json.dumps(
            {"balance": bal, "calls": n, "prompt": p, "completion": c,
             "hit": hit, "at": __import__("time").strftime("%Y-%m-%d %H:%M")},
            ensure_ascii=False), encoding="utf-8")
        print(f"\n基准点已存：{SNAPSHOT.name}")
        return

    if args.calibrate and SNAPSHOT.exists():
        s = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        dcalls, dp, dc = n - s["calls"], p - s["prompt"], c - s["completion"]
        spend = s["balance"] - bal
        if dcalls and spend > 0:
            per_call = spend / dcalls
            per_m_out = spend / dc * 1e6 if dc else 0
            per_m_in = spend / dp * 1e6 if dp else 0
            print(f"\n=== 实测（自 {s['at']}） ===")
            print(f"新增 {dcalls} 次调用，扣费 ¥{spend:.2f} → ¥{per_call:.4f}/次")
            print(f"折算单价：输入≈¥{per_m_in:.2f}/M  输出≈¥{per_m_out:.2f}/M")
            print(f"（官方价目表 flash 峰值 $0.30/$1.20≈¥2.1/¥8.5，"
                  f"若实测显著偏高则 thinking 未关或走了 pro 路由）")
            # 外推：调用次数 = 段落数 / batch
            con = sqlite3.connect(DB)
            done = {r[0]: (r[1], r[2]) for r in con.execute(
                "SELECT s.book, COUNT(*), SUM(r.passages_in) FROM extraction_run r "
                "JOIN source s ON s.source_id=r.source_id GROUP BY s.book")}
            batch = 6
            print(f"\n=== 各书成本外推（¥{per_call:.4f}/次 × 段数/{batch}）===")
            print(f"{'书':<8}{'已完成':>6}{'总篇':>6}{'已花费':>9}{'全本预估':>10}")
            tot = 0
            for bk, total_n, seg, _ in BOOKS:
                d, seg_done = done.get(bk, (0, 0))
                spent = seg_done / batch * per_call
                est = seg / batch * per_call
                if d < total_n:
                    tot += est - spent
                print(f"{bk:<8}{d:>6}{total_n:>6}{spent:>8.2f}元{est:>9.1f}元")
            print(f"\n剩余未完成部分预估：¥{tot:.1f}（余额 ¥{bal:.2f}）")
            print(f"提高 batch 可降本：batch 10 ≈ 省 30%，batch 12 ≈ 省 40%"
                  f"（风险：输出超 8192 token 被截断）")
            return

    if not SNAPSHOT.exists():
        print("\n无基准点，先跑 --snapshot 再 --calibrate")
    return


if __name__ == "__main__":
    main()
