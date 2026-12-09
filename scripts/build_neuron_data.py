#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从 graph.json 提取「人物神经元网络」前端数据 —— 以项羽为核心。

设计原则（与项目其他产物一致）：
  - 只用真实数据：每个叶子卡片对应一条真实 claim / relation / event / 引文，
    绝不编造。前端显示的日期/元数据都要能挂回 passage。
  - 精简：graph.json 有 66MB，浏览器直接读不可行。这里只提核心人物 + 5 个
    关系簇 + 每簇若干叶子，输出 ~50KB 的 neuron_data.js。
  - 引文保真：quote 是原文（繁体），一字不改，前端单独渲染。
"""
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "web" / "data" / "graph.json"
OUT = ROOT / "web" / "neuron_data.js"

# 中心人物
CORE_NAME = "项羽"

# 5 个神经元簇：名称 / 图标 / 颜色 / 数据源
CLUSTERS = [
    ("性格画像", "sparkles", "#7c8cff", "性格"),
    ("三观立场", "compass", "#a855f7", "三观"),
    ("人物关系", "link", "#22d3ee", "关系"),
    ("能力才略", "bolt", "#f472b6", "能力"),
    ("史料引文", "scroll", "#34d399", "引文"),
]
MAX_LEAVES = 6  # 每簇最多几条：太多会让二级分支变成一团乱麻


def pick_quotes(person):
    """从所有 claim 里挑引文质量最高的（有原文、长度适中、原文陈述优先）。"""
    seen = set()
    out = []
    for c in sorted(person.get("claims", []),
                    key=lambda x: (x.get("stance") != "原文陈述", -(len(x.get("q") or "")))):
        q = (c.get("q") or "").strip()
        if not q or q in seen or len(q) > 90:
            continue
        seen.add(q)
        out.append({
            "title": (c.get("val") or c.get("pred") or "史料原文")[:26],
            "sub": c.get("pred", ""),
            "body": q,
            "meta": {"source": c.get("src") or "", "stance": c.get("stance") or "",
                     "conf": c.get("conf"), "pid": c.get("pid") or ""},
        })
        if len(out) >= MAX_LEAVES:
            break
    return out


def main():
    d = json.loads(SRC.read_text(encoding="utf-8"))
    P = {p["id"]: p for p in d["persons"]}
    core = next(p for p in d["persons"] if p["name"] == CORE_NAME)

    # 关系：按类型聚合，取每类代表
    rels = defaultdict(list)
    for e in d["edges"]:
        if e["s"] == core["id"]:
            other, outgoing = e["t"], True
        elif e["t"] == core["id"]:
            other, outgoing = e["s"], False
        else:
            continue
        if other in P:
            rels[e["r"]].append((P[other], e, outgoing))

    REL_MAP = {"关系.亲属": "亲属", "关系.同僚": "同僚", "关系.敌对": "敌对",
               "关系.君臣": "君臣", "关系.举荐": "举荐", "关系.师承": "师承"}
    rel_leaves = []
    for rtype, items in sorted(rels.items(), key=lambda kv: -len(kv[1])):
        # 每类挑 claims 最多的代表（信息最丰富）
        person, edge, outgoing = max(items, key=lambda x: len(x[0].get("claims", [])))
        rel_leaves.append({
            "title": person["name"],
            "sub": REL_MAP.get(rtype, rtype) + (f"（{'我→对方' if outgoing else '对方→我'}）" if False else ""),
            "body": f"{CORE_NAME} 与 {person['name']}：{REL_MAP.get(rtype, rtype)}关系。{edge.get('q') or ''}",
            "meta": {"source": edge.get("src") or "", "stance": "原文陈述" if edge.get("e") == "quote" else "语境推定",
                     "conf": edge.get("w"), "pid": edge.get("pid") or ""},
        })
        if len(rel_leaves) >= 8:
            break

    def claim_leaves(dim, limit=MAX_LEAVES):
        out = []
        for c in sorted([x for x in core["claims"] if x.get("dim") == dim],
                        key=lambda x: -(abs(x.get("str") or 0) + (0.3 if x.get("q") else 0))):
            out.append({
                "title": (c.get("val") or c.get("pred") or "")[:26],
                "sub": c.get("pred", ""),
                "body": c.get("q") or c.get("val") or "",
                "meta": {"source": c.get("src") or "", "stance": c.get("stance") or "",
                         "conf": c.get("conf"), "pid": c.get("pid") or ""},
            })
            if len(out) >= limit:
                break
        return out

    clusters = []
    for name, icon, color, key in CLUSTERS:
        if key == "关系":
            leaves = rel_leaves
        elif key == "引文":
            leaves = pick_quotes(core)
        else:
            leaves = claim_leaves(key)
        clusters.append({
            "id": key, "name": name, "icon": icon, "color": color,
            "leaves": leaves,
        })

    core_out = {
        "name": core["name"], "display": core.get("display") or core["name"],
        "identity": core.get("identity") or "", "dyn": core.get("dyn") or "",
        "n_claim": len(core.get("claims", [])),
        "n_rel": sum(len(v) for v in rels.values()),
        "traits": [{"axis": a["a"], "score": a["s"], "n": a["n"]} for a in (core.get("tr") or {}).get("ax", [])],
    }

    payload = {
        "meta": {"core": CORE_NAME, "generated_from": "web/data/graph.json",
                 "note": "所有卡片文本均来自真实图谱数据，引文为原文繁体"},
        "core": core_out, "clusters": clusters,
    }
    js = "window.NEURON_DATA = " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n"
    OUT.write_text(js, encoding="utf-8")
    print(f"已生成 {OUT}  ({len(js.encode('utf-8')):,} 字节)")
    for c in clusters:
        print(f"  {c['name']}: {len(c['leaves'])} 叶")
    print(f"  核心: {core_out['name']}  claims={core_out['n_claim']}  rels={core_out['n_rel']}")


if __name__ == "__main__":
    main()
