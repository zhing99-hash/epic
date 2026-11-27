#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 graph.json 内嵌进模板，产出可直接双击打开的单文件离线快照

注意：输出是 web/snapshot.html（离线备份），不是线上入口 web/index.html。
线上入口是薄客户端，走 /api/v1/* 实时取数。

    python scripts/build_viewer.py

内嵌而非 fetch 的原因：本地 file:// 打开时浏览器禁止 fetch 本地 JSON（CORS），
单文件内嵌才能做到「双击即看、不依赖任何服务」。
"""

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
TMPL = ROOT / "web" / "template.html"
DATA = ROOT / "web" / "data" / "graph.json"
OUT = ROOT / "web" / "snapshot.html"

PLACEHOLDER = "/*__DATA__*/{meta:{},persons:[],edges:[],events:[],dynasties:[]}"


def main():
    if not DATA.exists():
        raise SystemExit("先跑 scripts/export.py 生成 graph.json")
    tmpl = TMPL.read_text(encoding="utf-8")
    if PLACEHOLDER not in tmpl:
        raise SystemExit("模板里的数据占位符被改坏了，找不到 " + PLACEHOLDER[:24])
    data = json.loads(DATA.read_text(encoding="utf-8"))
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    html = tmpl.replace(PLACEHOLDER, payload)
    OUT.write_text(html, encoding="utf-8")
    print(f"生成 {OUT.relative_to(ROOT)}  {OUT.stat().st_size/1048576:.1f} MB")
    print(f"  人物 {len(data['persons']):,} / 关系边 {len(data['edges']):,} / 事件 {len(data['events']):,} / 朝代 {len(data.get('dynasties') or []):,}")


if __name__ == "__main__":
    main()
