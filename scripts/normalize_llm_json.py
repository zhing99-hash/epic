#!/usr/bin/env python3
"""规范化 LLM 抽取 JSON 的人名：用库内 person.aliases 反查，把 canonical/subject/object
对齐到已有 person 的 canonical_name，消除繁简/别名造成的实体分裂。

只改规范名字段，不动 surface（原文写法）、不动 quote。
冲突的 alias（同一 norm_key 对应多 canonical）跳过，保留原值。

用法：.venv/Scripts/python.exe scripts/normalize_llm_json.py .tmp/ag_llm_汉书-*.json
"""
import sys, json, sqlite3, re
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

def build_alias_map():
    con = sqlite3.connect(ex.DB, timeout=30)
    m = {}       # norm_key -> canonical_name
    conflict = set()
    for pid, canon, aliases in con.execute("SELECT person_id, canonical_name, aliases FROM person"):
        names = {canon} | set(json.loads(aliases or "[]"))
        for n in names:
            k = ex.norm_key(n)
            if not k or len(k) > 12:
                continue
            if k in m and m[k] != canon:
                conflict.add(k)
            else:
                m[k] = canon
    for k in conflict:
        m.pop(k, None)
    con.close()
    return m

def norm_file(path, amap):
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    def fix(n):
        if not n:
            return n
        return amap.get(ex.norm_key(n), n)
    changed = 0
    for p in d.get("persons", []):
        new = fix(p.get("canonical"))
        if new != p.get("canonical"):
            changed += 1
        p["canonical"] = new
    for c in d.get("claims", []):
        for f in ("subject", "object"):
            if c.get(f):
                new = fix(c[f])
                if new != c[f]:
                    changed += 1
                c[f] = new
    Path(path).write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return changed

if __name__ == "__main__":
    amap = build_alias_map()
    print(f"别名映射 {len(amap)} 条")
    for path in sys.argv[1:]:
        n = norm_file(path, amap)
        print(f"  {Path(path).name}: 规范 {n} 处")
