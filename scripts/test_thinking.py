"""对比 thinking 开/关 的 token 消耗与抽取质量（同一批真实输入）。

背景：deepseek-flash 默认开启 thinking，reasoning_tokens 按输出计费，
实测每篇成本 ¥0.53，是关掉 thinking 后预估的 3 倍以上。
本脚本用同一批史料分别跑两种模式，比较 token 与产出条目数，
供「要不要关 thinking」的决策提供实测依据（不写库）。
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(ROOT / "scripts"))

import requests
from extract import SYSTEM, USER_TMPL, load_env, parse_json  # noqa: E402
import sqlite3  # noqa: E402

env = load_env()
base = env["LLM_BASE_URL"].rstrip("/")

# 取一篇尚未抽取的段落作样本（宋史第一篇，避免与新五代史重复计费）
con = sqlite3.connect(ROOT / "db" / "history.db")
con.row_factory = sqlite3.Row
rows = con.execute("""
    SELECT passage_id, seq, text FROM passage
    WHERE source_id = '宋史-001' ORDER BY seq LIMIT 6
""").fetchall()
print(f"样本：宋史-001 前 {len(rows)} 段，共 {sum(len(r['text']) for r in rows)} 字")

block = "\n\n".join(f"[{r['passage_id']}] {r['text'][:900]}" for r in rows)
user = USER_TMPL.format(passages=block)
print(f"提示词长度：{len(user)} 字")


def call(extra=None):
    payload = {"model": env["LLM_MODEL"],
               "messages": [{"role": "system", "content": SYSTEM},
                            {"role": "user", "content": user}],
               "temperature": 0.1, "max_tokens": 8192,
               "response_format": {"type": "json_object"}}
    if extra:
        payload.update(extra)
    t0 = time.time()
    r = requests.post(f"{base}/chat/completions",
                      headers={"Authorization": f"Bearer {env['LLM_API_KEY']}",
                               "Content-Type": "application/json"},
                      json=payload, timeout=300)
    dt = time.time() - t0
    if r.status_code != 200:
        return {"err": f"HTTP {r.status_code}: {r.text[:200]}"}
    d = r.json()
    u = d.get("usage", {})
    try:
        data = parse_json(d["choices"][0]["message"]["content"])
    except Exception as exc:
        return {"err": f"解析失败 {exc}", "usage": u, "secs": dt}
    return {
        "usage": u, "secs": dt,
        "persons": len(data.get("persons", [])),
        "events": len(data.get("events", [])),
        "places": len(data.get("places", [])),
        "claims": len(data.get("claims", [])),
        "sample_claim": (data.get("claims") or [{}])[0],
    }


def show(tag, res):
    if "err" in res:
        print(f"\n[{tag}] 失败：{res['err']}")
        return
    u = res["usage"]
    think = (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
    print(f"\n[{tag}] {res['secs']:.0f}s | 输入 {u['prompt_tokens']} "
          f"(命中 {u.get('prompt_cache_hit_tokens', 0)}) | 输出 {u['completion_tokens']} "
          f"(其中思考 {think})")
    print(f"  产出：人物 {res['persons']} 事件 {res['events']} "
          f"地点 {res['places']} claim {res['claims']}")
    sc = res["sample_claim"]
    if sc:
        print(f"  样例 claim：{sc.get('subject')} | {sc.get('predicate')} | "
              f"{str(sc.get('object'))[:40]} | 引文 {str(sc.get('quote'))[:30]}")


print("\n=== A. 默认（thinking 开） ===")
a = call()
show("thinking开", a)
time.sleep(3)

print("\n=== B. thinking 关 ===")
b = call({"thinking": {"type": "disabled"}})
show("thinking关", b)

if "usage" in a and "usage" in b:
    ta = a["usage"]["completion_tokens"]
    tb = b["usage"]["completion_tokens"]
    print(f"\n输出 token：{ta} → {tb}，降幅 {(1 - tb / ta) * 100:.0f}%")
    print(f"用时：{a['secs']:.0f}s → {b['secs']:.0f}s")
    print(f"items 总数：{a['persons']+a['events']+a['claims']} → "
          f"{b['persons']+b['events']+b['claims']}")
