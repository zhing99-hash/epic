"""史记三家注拆分：正文 / 注文 分离

问题：
    《史记三家注》= 史记正文 + 裴骃《集解》+ 司马贞《索隐》+ 张守节《正义》，
    注文用 〈 〉 包裹夹在正文中间。实测《项羽本纪》篇：正文 11,220 字，
    全文 25,373 字 —— 注文占 56%。

    直接入库的后果：
      1. 正文与《史记》完全重复 -> claim/mention/person 全部翻倍，统计失真
      2. 注文混在正文里 -> 模型分不清哪句是司马迁写的、哪句是唐人注的
         （这正是 schema 里 stance 字段要区分的「原文陈述」vs「后世评价」）

做法：
    按 〈...〉 切分（支持嵌套与跨行），得两份产物：
      data/raw_jz/<篇>.body.txt  正文（与史记同源，默认不入库，仅用于校验对齐）
      data/raw_jz/<篇>.note.txt  注文（每行一条，标注注家），供抽取「后世评价/地理考据/异文」

用法：
    python scripts/split_commentary.py            # 全部
    python scripts/split_commentary.py --check    # 只做校验，不写文件
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "data" / "raw" / "史记三家注"
OUT = ROOT / "data" / "raw_jz"

# 注家标记，出现在 〈 之后
SCHOLARS = ["集解", "索隱", "索隐", "正義", "正义", "考證", "考证"]


def split_one(text: str):
    """返回 (正文, [注文...])"""
    notes = []
    body_parts = []
    depth = 0
    buf = []
    note = []
    for ch in text:
        if ch == "〈":
            if depth == 0:
                body_parts.append("".join(buf))
                buf = []
            else:
                note.append(ch)
            depth += 1
        elif ch == "〉":
            depth -= 1
            if depth == 0:
                notes.append("".join(note).strip())
                note = []
            elif depth > 0:
                note.append(ch)
        else:
            (note if depth > 0 else buf).append(ch)
    body_parts.append("".join(buf))
    body = re.sub(r"\s+", "", "".join(body_parts))
    return body, [n for n in notes if len(n) > 4]


def classify(note: str) -> str:
    """判断注文出自哪家：集解/索隐/正义"""
    head = note[:6]
    for s in ["集解"]:
        if s in head:
            return "集解"
    for s in ["索隱", "索隐"]:
        if s in head:
            return "索隐"
    for s in ["正義", "正义"]:
        if s in head:
            return "正义"
    return "未标"


# 同一对〈〉内常并存三家注（如「《地理志》… 索隱 縣名… 正義 《括地誌》…」），
# 必须按注家名再次切分，否则整段会被归给第一个出现的注家，立场年份全错。
RE_SCHOLAR_SPLIT = re.compile(r"(集解|索隱|索隐|正義|正义)")


def split_note_by_scholar(note: str):
    """把一条〈〉内混排的注文拆成 [(注家, 文本)]"""
    marks = list(RE_SCHOLAR_SPLIT.finditer(note))
    if not marks:
        return [("未标", note.strip())] if len(note.strip()) > 4 else []
    out = []
    # 首个标记之前的文字：可能属前一注家续文，挂到「未标」以外的首段
    if marks[0].start() > 0:
        head = note[:marks[0].start()].strip()
        if len(head) > 4:
            out.append(("未标", head))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(note)
        body = note[m.end():end].strip()
        who = "索隐" if m.group(1) in ("索隱", "索隐") else (
            "正义" if m.group(1) in ("正義", "正义") else "集解")
        if len(body) > 3:
            out.append((who, body))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = ap.parse_args()

    files = sorted(f for f in SRC.glob("*.txt") if "目錄" not in f.name)
    if not OUT.exists() and not args.check:
        OUT.mkdir(parents=True, exist_ok=True)

    stat = {"files": 0, "body_chars": 0, "note_chars": 0, "notes": 0}
    by_scholar = {"集解": 0, "索隐": 0, "正义": 0, "未标": 0}
    rows = []

    for f in files:
        text = f.read_text(encoding="utf-8")
        body, notes = split_one(text)
        if not notes:
            print(f"  ⚠️ {f.stem}: 未发现注文，跳过")
            continue
        # 一条〈〉内可能混排三家注，展开成 (注家, 文本)
        pieces = []
        for n in notes:
            pieces.extend(split_note_by_scholar(n))
        if not pieces:
            continue
        stat["files"] += 1
        stat["body_chars"] += len(body)
        stat["notes"] += len(pieces)
        for who, txt in pieces:
            by_scholar[who] += 1
            stat["note_chars"] += len(txt)

        if not args.check:
            (OUT / f"{f.stem}.body.txt").write_text(body, encoding="utf-8")
            lines = [f"[{who}] {re.sub(r'\\s+', '', txt)}" for who, txt in pieces]
            (OUT / f"{f.stem}.note.txt").write_text("\n".join(lines) + "\n",
                                                    encoding="utf-8")
        rows.append({"file": f.stem, "body": len(body), "notes": len(pieces),
                     "note_chars": sum(len(t) for _, t in pieces)})

    print(f"处理 {stat['files']} 篇｜正文 {stat['body_chars']:,} 字｜"
          f"注文 {stat['notes']:,} 条 / {stat['note_chars']:,} 字")
    print("注家分布:", {k: v for k, v in by_scholar.items() if v})
    if rows:
        rows.sort(key=lambda r: -r["note_chars"])
        print("\n注文最丰富的 5 篇（后世评价密度最高）:")
        for r in rows[:5]:
            print(f"  {r['file']:<24} 正文 {r['body']:>6} 字 | "
                  f"注 {r['notes']:>3} 条 / {r['note_chars']:>6} 字")

    meta = {
        "source": "史记三家注（汉典古籍）",
        "split_rule": "〈...〉 内为注文，支持嵌套",
        "stat": stat,
        "by_scholar": by_scholar,
        "files": rows,
    }
    (ROOT / "data" / "meta" / "commentary_stat.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.check:
        print(f"\n产物：data/raw_jz/（{stat['files']*2} 个文件）")


if __name__ == "__main__":
    main()
