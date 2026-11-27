"""生成语料总清单与朝代表状态（可反复运行，纯文件操作，不碰数据库）

为什么不直接读 _meta.json 的字段：
    早期采集的 _meta.json 有 valid_chapters/valid_chars，后续补采的书目没有，
    字段结构随脚本版本漂移。清单必须从**磁盘实际文件**重新计算，
    才不会被元数据的版本差异带偏。

用法：python scripts/finalize_corpus.py
产物：data/meta/corpus_manifest.json、data/meta/chronology.json（更新 status）
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
META = ROOT / "data" / "meta"

# 书 → 覆盖朝代
DYN_MAP = {
    "史记": ["pre-qin", "qin", "han"], "史记三家注": ["pre-qin", "qin", "han"],
    "汉书": ["han"], "后汉书": ["han"],
    "三国志": ["three-kingdoms"], "晋书": ["jin"],
    "宋书": ["south-north"], "南齐书": ["south-north"], "梁书": ["south-north"],
    "陈书": ["south-north"], "魏书": ["south-north"], "北齐书": ["south-north"],
    "周书": ["south-north"], "南史": ["south-north"], "北史": ["south-north"],
    "隋书": ["sui"],
    "旧唐书": ["tang"], "新唐书": ["tang"],
    "旧五代史": ["five-dyn"], "新五代史": ["five-dyn"],
    "宋史": ["song-liao-jin"], "辽史": ["song-liao-jin"], "金史": ["song-liao-jin"],
    "元史": ["yuan"], "明史": ["ming"], "清史稿": ["qing"],
    "资治通鉴": ["pre-qin", "qin", "han", "three-kingdoms", "jin", "south-north",
                 "sui", "tang", "five-dyn"],
}


def scan_book(d: Path) -> dict:
    files = sorted(d.glob("*.txt"))
    chars = 0
    empty = []
    for f in files:
        t = re.sub(r"\s", "", f.read_text(encoding="utf-8"))
        n = len(t)
        chars += n
        if n < 300:
            empty.append(f.stem)
    meta = {}
    mf = d / "_meta.json"
    if mf.exists():
        meta = json.loads(mf.read_text(encoding="utf-8"))
    return {
        "book": d.name,
        "chapters_total": len(files),
        "chapters_valid": len(files) - len(empty),
        "chars_valid": chars,
        "empty_pages": empty,
        "source_url": meta.get("source_url") or "https://gj.zdic.net/",
        "failed_batches": len(meta.get("failed", [])),
        "dynasties": DYN_MAP.get(d.name, []),
    }


def main():
    books = [scan_book(d) for d in sorted(RAW.iterdir()) if d.is_dir()]
    have = {b["book"] for b in books}

    chrono = json.loads((META / "chronology.json").read_text(encoding="utf-8"))
    for d in chrono["dynasties"]:
        pri = [s["title"] for s in d["sources"] if s.get("priority") == 1]
        got = [t for t in pri if t in have]
        d["collected_books"] = got
        d["status"] = "collected" if pri and len(got) == len(pri) else (
            "collecting" if got else "pending")
    chrono["updated"] = datetime.now().strftime("%Y-%m-%d")
    (META / "chronology.json").write_text(
        json.dumps(chrono, ensure_ascii=False, indent=2), encoding="utf-8")

    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "汉典古籍 gj.zdic.net（公版古籍）",
        "books": books,
        "total_books": len(books),
        "total_chapters": sum(b["chapters_total"] for b in books),
        "total_chapters_valid": sum(b["chapters_valid"] for b in books),
        "total_chars_valid": sum(b["chars_valid"] for b in books),
    }
    (META / "corpus_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"书目 {len(books)} 部 | 篇目 {manifest['total_chapters']} "
          f"（有效 {manifest['total_chapters_valid']}）| "
          f"字数 {manifest['total_chars_valid']:,}")
    print("\n朝代表：")
    for d in chrono["dynasties"]:
        mark = {"collected": "已采", "collecting": "采集中", "pending": "待采"}[d["status"]]
        tot = sum(b["chapters_valid"] for b in books if b["book"] in d["collected_books"])
        print(f"  {d['order']:>2}. {d['name']:<8}{mark:<6}"
              f"{','.join(d['collected_books']) or '—':<28}{tot:>5} 篇")


if __name__ == "__main__":
    main()
