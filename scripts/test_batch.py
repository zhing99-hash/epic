"""测试提高 batch（每次送更多段落）能否显著降本而不被截断。

成本结构：每次调用固定开销 ≈ 系统提示（约 1,000 token）+ 输出。
把 6 段/调用 提到 10 段/调用，调用次数降 40%，
但输出 token 也涨 40%+，风险是撞 max_tokens=8192 导致 JSON 截断。

用法：python scripts/test_batch.py [段数]
不写库，只测 tokens 与解析成功率。
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(ROOT / "scripts"))

import requests  # noqa: E402
import sqlite3  # noqa: E402

from extract import SYSTEM, USER_TMPL, load_env, parse_json  # noqa: E402

nseg = int(sys.argv[1]) if len(sys.argv) > 1 else 10
env = load_env()
base = env["LLM_BASE_URL"].rstrip("/")

con = sqlite3.connect(ROOT / "db" / "history.db")
con.row_factory = sqlite3.Row
rows = con.execute("""
    SELECT passage_id, seq, text FROM passage
    WHERE source_id = '旧五代史-010' ORDER BY seq LIMIT ?
""", (nseg,)).fetchall()

block = "\n\n".join(f"[{r['passage_id']}] {r['text'][:900]}" for r in rows)
user = USER_TMPL.format(passages=block)
print(f"样本 旧五代史-010 前 {len(rows)} 段 | {sum(len(r['text']) for r in rows)} 字 | 提示 {len(user)} 字")

t0 = time.time()
r = requests.post(f"{base}/chat/completions",
                  headers={"Authorization": f"Bearer {env['LLM_API_KEY']}",
                           "Content-Type": "application/json"},
                  json={"model": env["LLM_MODEL"],
                        "messages": [{"role": "system", "content": SYSTEM},
                                     {"role": "user", "content": user}],
                        "temperature": 0.1, "max_tokens": 8192,
                        "response_format": {"type": "json_object"}},
                  timeout=300)
dt = time.time() - t0
if r.status_code != 200:
    print("失败", r.status_code, r.text[:200])
    sys.exit(1)
d = r.json()
u = d["usage"]
content = d["choices"][0]["message"]["content"]
print(f"{dt:.0f}s | 输入 {u['prompt_tokens']} (命中 {u.get('prompt_cache_hit_tokens',0)}) "
      f"| 输出 {u['completion_tokens']} | finish={d['choices'][0].get('finish_reason')}")
try:
    data = parse_json(content)
    print(f"✅ JSON 解析成功：人物 {len(data.get('persons',[]))} "
          f"事件 {len(data.get('events',[]))} 地点 {len(data.get('places',[]))} "
          f"claim {len(data.get('claims',[]))}")
except Exception as exc:
    print(f"❌ 解析失败（很可能被 8192 截断）：{exc}\n尾部 120 字：{content[-120:]}")
