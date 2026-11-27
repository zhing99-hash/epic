#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 event.time_raw 里的「年号＋年数」解析成公元年，填 event.year_start

为什么只做明清元三部：
    这三部的年号体系封闭、无跨朝代重名歧义，规则可穷举且可验证。
    唐宋年号大量复用（上元、天寶、紹興…），同一书内也有重名，
    必须靠上下文消歧，留给带证据约束的模型回填（scripts/backfill_years.py）。

口径：
    公元年 = 该年号元年 + (年数 - 1)。只取年，不落月日。
    年份必须落在该书覆盖窗口内，越界一律丢弃（不猜）。
    只填空值，已有 year_start 不动。
    干支纪年、「居数月」「明年」等相对表述一律跳过。

用法：
    python scripts/backfill_era_years.py            # 干跑
    python scripts/backfill_era_years.py --apply    # 写入（备份 .tmp/era_year_backup.csv）
"""
import argparse
import csv
import io
import re
import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

MING = {
    "洪武": 1368, "建文": 1399, "永樂": 1403, "永乐": 1403, "洪熙": 1425,
    "宣德": 1426, "正統": 1436, "正统": 1436, "景泰": 1450, "天順": 1457,
    "天顺": 1457, "成化": 1465, "弘治": 1488, "正德": 1506, "嘉靖": 1522,
    "隆慶": 1567, "隆庆": 1567, "萬曆": 1573, "万历": 1573, "泰昌": 1620,
    "天啟": 1621, "天启": 1621, "崇禎": 1628, "崇祯": 1628,
}
QING = {
    "天命": 1616, "天聰": 1627, "天聪": 1627, "崇德": 1636, "順治": 1644,
    "顺治": 1644, "康熙": 1662, "雍正": 1723, "乾隆": 1736, "嘉慶": 1796,
    "嘉庆": 1796, "道光": 1821, "咸豐": 1851, "咸丰": 1851, "同治": 1862,
    "光緒": 1875, "光绪": 1875, "宣統": 1909, "宣统": 1909,
}
YUAN = {
    "中統": 1260, "中统": 1260, "至元": 1264, "元貞": 1295, "元贞": 1295,
    "大德": 1297, "至大": 1308, "皇慶": 1312, "皇庆": 1312, "延祐": 1314,
    "至治": 1321, "泰定": 1324, "致和": 1328, "天曆": 1328, "天历": 1328,
    "至順": 1330, "至顺": 1330, "至正": 1341,
}


SONG = {
    "建隆": 960, "乾德": 963, "開寶": 968, "太平興國": 976, "雍熙": 984,
    "端拱": 988, "淳化": 990, "至道": 995, "咸平": 998, "景德": 1004,
    "大中祥符": 1008, "天禧": 1017, "乾興": 1022, "天聖": 1023, "明道": 1032,
    "景祐": 1034, "寶元": 1038, "康定": 1040, "慶曆": 1041, "皇祐": 1049,
    "至和": 1054, "嘉祐": 1056, "治平": 1064, "熙寧": 1068, "元豐": 1078,
    "元祐": 1086, "紹聖": 1094, "元符": 1098, "建中靖國": 1101, "崇寧": 1102,
    "大觀": 1107, "政和": 1111, "重和": 1118, "宣和": 1119, "靖康": 1126,
    "建炎": 1127, "紹興": 1131, "隆興": 1163, "乾道": 1165, "淳熙": 1174,
    "紹熙": 1190, "慶元": 1195, "嘉泰": 1201, "開禧": 1205, "嘉定": 1208,
    "寶慶": 1225, "紹定": 1228, "端平": 1234, "嘉熙": 1237, "淳祐": 1241,
    "寶祐": 1253, "開慶": 1259, "景定": 1260, "咸淳": 1265, "德祐": 1275,
    "景炎": 1276, "祥興": 1278,
}

# 书 -> (年号表, 允许年份窗口)
BOOKS = {
    "明史": (MING, (1368, 1644)),
    "清史稿": (QING, (1616, 1912)),
    "元史": (YUAN, (1260, 1368)),
    "宋史": (SONG, (960, 1279)),
}

# 原文正体、查询常用简体，两套键都要能匹配
try:
    from opencc import OpenCC
    _t2s = OpenCC("t2s").convert
    for _tbl in (MING, QING, YUAN, SONG):
        for _k, _v in list(_tbl.items()):
            _tbl.setdefault(_t2s(_k), _v)
except ImportError:
    pass

CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
      "六": 6, "七": 7, "八": 8, "九": 9}


def cn_num(s):
    """一到六十的中文数字。"""
    if s == "元":
        return 1
    if "十" not in s:
        return CN.get(s) if len(s) == 1 else None
    head, _, tail = s.partition("十")
    tens = CN.get(head, 1) if head else 1
    ones = CN.get(tail, 0) if tail else 0
    if tail and tail not in CN:
        return None
    return tens * 10 + ones


def parse(raw, table):
    best = None
    for era in sorted(table, key=len, reverse=True):
        for m in re.finditer(re.escape(era) + r"(元|[一二三四五六七八九十]{1,3})年", raw):
            n = cn_num(m.group(1))
            if not n:
                continue
            year = table[era] + n - 1
            if best is None:
                best = (year, era, n)
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB, timeout=60)
    rows = con.execute("""
        SELECT DISTINCT e.event_id, e.time_raw,
               substr(p.source_id, 1, instr(p.source_id, '-') - 1) book
        FROM event e
        JOIN mention m ON m.entity_id = e.event_id AND m.entity_type = 'event'
        JOIN passage p ON p.passage_id = m.passage_id
        WHERE e.year_start IS NULL AND e.time_raw IS NOT NULL AND e.time_raw <> ''
    """).fetchall()
    print(f"有纪年但无公元年的事件 {len(rows):,} 条")

    hits, miss, oob = [], 0, 0
    for eid, raw, book in rows:
        conf = BOOKS.get(book)
        if not conf:
            miss += 1
            continue
        table, (lo, hi) = conf
        got = parse(raw, table)
        if not got:
            miss += 1
            continue
        year, era, n = got
        if not (lo <= year <= hi):
            oob += 1
            continue
        hits.append((eid, book, raw, year, era, n))

    print(f"可解析 {len(hits):,} 条 / 解析不出 {miss:,} 条 / 越界丢弃 {oob:,} 条")
    per = {}
    for _, book, *_ in hits:
        per[book] = per.get(book, 0) + 1
    for b, n in sorted(per.items(), key=lambda x: -x[1]):
        print(f"  {b:<6} {n:>6}")

    for h in hits[:6]:
        print(f"  例：{h[1]} {h[2]}  ->  {h[3]}（{h[4]}{h[5]}年）")

    if not args.apply:
        print("\n干跑结束。加 --apply 写入。")
        con.close()
        return

    with io.open(ROOT / ".tmp/era_year_backup.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["event_id", "book", "time_raw", "year_start"])
        w.writerows([(h[0], h[1], h[2], "") for h in hits])

    n = 0
    for eid, book, raw, year, era, num in hits:
        con.execute("UPDATE event SET year_start=? WHERE event_id=? AND year_start IS NULL",
                    (year, eid))
        n += 1
    con.commit()
    print(f"\n已写入 {n:,} 条。备份：.tmp/era_year_backup.csv")

    dated = con.execute("SELECT COUNT(*) FROM event WHERE year_start IS NOT NULL").fetchone()[0]
    print(f"全库有公元年的事件：{dated:,}")
    con.close()


if __name__ == "__main__":
    main()
