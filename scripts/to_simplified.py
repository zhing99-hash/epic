#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""繁简镜像生成器

为检索层生成简体镜像，原文（繁体）永久保留不动。

**重要：简体镜像只用于检索，不用于实体抽取。**
繁简转换会合并同音异义字，造成不可逆的信息损失：
    髮（头发） / 發（出发）  → 都变成「发」
    後（后面） / 后（皇后）  → 都变成「后」
    鬥（争斗） / 斗（量器）  → 都变成「斗」
    幹（做事） / 乾（干燥）  → 都变成「干」
抽取层必须读繁体原文，否则「髮」和「發」分不开，人名地名会串。

用法：
    python scripts/to_simplified.py             # 全量生成
    python scripts/to_simplified.py 史记         # 只处理一部书
"""

import json
import sys
import time
from datetime import datetime
from pathlib import Path

import opencc

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
SIMP = ROOT / "data" / "raw_s"

CC = opencc.OpenCC("t2s")


def convert_file(src: Path, dst: Path) -> int:
    text = src.read_text(encoding="utf-8")
    out = CC.convert(text)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(out, encoding="utf-8")
    return len(out)


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else None
    books = sorted(p for p in RAW.iterdir() if p.is_dir())
    if target:
        books = [p for p in books if p.name == target]
        if not books:
            raise SystemExit(f"未找到书目：{target}")

    t0 = time.time()
    grand = 0
    for bdir in books:
        files = sorted(bdir.glob("*.txt"))
        if not files:
            continue
        out_dir = SIMP / bdir.name
        chars = 0
        for f in files:
            chars += convert_file(f, out_dir / f.name)
        # 复制元数据，注明这是派生数据
        meta_src = bdir / "_meta.json"
        if meta_src.exists():
            meta = json.loads(meta_src.read_text(encoding="utf-8"))
            meta["derived_from"] = str(bdir.relative_to(ROOT)).replace("\\", "/")
            meta["transform"] = "opencc t2s（仅用于检索，不可用于抽取）"
            meta["generated_at"] = datetime.now().isoformat(timespec="seconds")
            (out_dir / "_meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        grand += chars
        print(f"  {bdir.name:<8}{len(files):>4} 篇  {chars:>9,} 字")

    print(f"\n镜像完成：{grand:,} 字，耗时 {time.time()-t0:.1f}s")
    print(f"输出：{SIMP}")


if __name__ == "__main__":
    main()
