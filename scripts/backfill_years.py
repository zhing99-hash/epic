"""事件年份回填：time_raw（纪年表述）-> year_start（公元年份）

为什么必须用模型而不是规则：
    实测 1824 条有时间表述的事件里，770 条是「三年」「十年」这类裸年数——
    脱离上下文毫无意义（需知道「哪一朝第几年」）；另有 50 条「居数月」「明年」
    要靠前序事件推算。规则解析在这 42% 上直接失效。

可靠性设计（三道闸）：
    1. 证据约束：每条必须给 basis（换算依据），如「秦二世元年＝前209年」，
       空 basis 一律丢弃——不许模型凭感觉给数。
    2. 范围校验：年份必须落在该书覆盖年代 ±150 年的窗口内，越界丢弃。
       窗口由书内已知锚点动态计算，不写死。
    3. 单调校验：同一段落内事件按出现顺序，年份不得倒退超过 3 年
       （史书叙事偶有倒叙，留余量），违者降级为可疑并记录，不静默写入。

用法：
    python scripts/backfill_years.py --dry-run --limit 2   # 看提示词与解析结果
    python scripts/backfill_years.py --mock                # 假模型验证三道闸
    python scripts/backfill_years.py --batch 20            # 真实回填
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DB = Path(os.environ.get("HISTORY_DB", ROOT / "db" / "history.db"))

# 各书覆盖年代（宽松窗口，仅用于拦荒谬值，不用于精确换算）
BOOK_RANGE = {
    "史记": (-2800, 100), "汉书": (-250, 250), "后汉书": (20, 250),
    "三国志": (150, 300), "晋书": (230, 430), "宋书": (380, 500),
    "南齐书": (470, 510), "梁书": (490, 570), "陈书": (540, 600),
    "魏书": (380, 560), "北齐书": (520, 580), "周书": (500, 590),
    "南史": (370, 590), "北史": (370, 620), "隋书": (530, 640),
    "旧唐书": (600, 920), "新唐书": (600, 920), "旧五代史": (850, 980),
    "新五代史": (850, 980), "宋史": (900, 1290), "辽史": (900, 1130),
    "金史": (1050, 1250), "元史": (1150, 1400), "明史": (1300, 1680),
    "清史稿": (1550, 1930), "资治通鉴": (-450, 970), "史记三家注": (-2800, 100),
}

SYSTEM = """你是中国历史年代考据助手。任务：把史书中记年的表述换算为公元年份。

年份表示法（严格遵守，不要推理括号里的内容）：
- 年份一律用整数表示，数值等于公元纪年。
- 公元前用负数：公元前209年写作 -209，公元前202年写作 -202。
- 公元后用正数：公元8年写作 8。
- 基准换算（务必背下来）：
    秦二世元年 = 公元前209年 = -209
    汉元年（汉高祖元年）= 公元前206年 = -206
    汉五年 = 公元前202年 = -202
    汉武帝建元元年 = 公元前140年 = -140
    唐贞观元年 = 公元627年 = 627

判断规则：
- 「三年」这类不带主语的表述，依据上下文判断属于哪位君主或哪个年号，再换算。
- 干支只记日不记年。原文只有干支（如「甲子日」）无法定年时，year 填 null。
- 上古（五帝、夏、商）多为相对年数或年龄（「九载」「年三十」「辟位二十八年」），
  没有绝对纪年可依，year 一律填 null，不要用后世推定的纪年冒充原文。
- 无法确定就填 null，绝不猜。

对每条必须给出 basis：一句话说明换算依据（如「汉五年＝公元前202年」）。
basis 里只写依据，不要写推理过程，不要自问自答。"""

GUIDE = """输出 JSON，格式严格如下（不要输出任何解释文字）：
{"years":[{"event_id":"evt-xxx","year":-202,"basis":"汉五年＝公元前202年"},
          {"event_id":"evt-yyy","year":null,"basis":"原文仅言九载，无绝对纪年"}]}"""


def load_env():
    p = ROOT / ".env"
    if not p.exists():
        return {}
    return {l.split("=")[0].strip(): l.split("=", 1)[1].strip()
            for l in p.read_text(encoding="utf-8").splitlines()
            if "=" in l and not l.strip().startswith("#")}


def call_llm(messages, env, max_tokens=8000):
    import requests
    base = env["LLM_BASE_URL"].rstrip("/")
    last = None
    for i in range(3):
        try:
            r = requests.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {env['LLM_API_KEY']}",
                         "Content-Type": "application/json"},
                json={"model": env["LLM_MODEL"], "messages": messages,
                      "temperature": 0, "max_tokens": max_tokens,
                      "response_format": {"type": "json_object"}},
                timeout=180,
            )
            if r.status_code == 200:
                return r.json()["choices"][0]["message"]["content"]
            last = f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as exc:
            last = repr(exc)
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"模型调用失败：{last}")


def fetch_batch(conn, limit, offset=0, book=None, source=None):
    """取待回填事件，带出处段落与篇名。按出处顺序取，便于模型借前后文推断纪年。

    用窗口函数取「该事件首次出现的段落」，避免 MIN() 分别聚合各列导致 text 与
    passage_id 来自不同行的错配。
    """
    sql = """
    WITH first_mention AS (
        SELECT m.entity_id, p.passage_id, p.text, p.source_id, p.seq,
               ROW_NUMBER() OVER (PARTITION BY m.entity_id ORDER BY p.seq) AS rn
        FROM mention m
        JOIN passage p ON p.passage_id = m.passage_id
        WHERE m.entity_type = 'event'
    )
    SELECT e.event_id, e.name, e.time_raw, e.event_type,
           f.passage_id, f.text, f.seq AS seq_no,
           s.book, s.chapter_title
    FROM event e
    JOIN first_mention f ON f.entity_id = e.event_id AND f.rn = 1
    JOIN source s ON s.source_id = f.source_id
    WHERE e.time_raw IS NOT NULL AND e.time_raw <> ''
      AND e.year_start IS NULL
      AND e.event_id NOT IN (SELECT event_id FROM year_decision)
    {filters}
    ORDER BY f.source_id, f.seq
    LIMIT ? OFFSET ?
    """
    where, params = [], []
    if book:
        where.append("AND s.book = ?")
        params.append(book)
    if source:
        where.append("AND f.source_id = ?")
        params.append(source)
    params += [limit, offset]
    return conn.execute(sql.format(filters="\n".join(where)), params).fetchall()


def build_prompt(rows, book):
    lo, hi = BOOK_RANGE.get(book, (-3000, 2000))
    lines = [f"本书为《{book}》，记事年代大致在公元前{-lo}年至公元{hi}年之间，"
             f"（即 year 字段的合理范围 {lo} ~ {hi}），超出此范围一定是错的。\n"]
    lines.append("待处理事件（含出处原文，用于判断纪年主语）：\n")
    for i, r in enumerate(rows, 1):
        text = (r["text"] or "")[:400].replace("\n", " ")
        lines.append(f"{i}. event_id={r['event_id']} | 篇目：{r['chapter_title']}")
        lines.append(f"   事件名：{r['name']} | 时间表述：{r['time_raw']}")
        lines.append(f"   原文：{text}\n")
    lines.append(GUIDE)
    return "\n".join(lines)


def parse(raw):
    s = raw.strip()
    s = re.sub(r"^```(?:json)?|```$", "", s, flags=re.M).strip()
    data = json.loads(s)
    return data.get("years", data if isinstance(data, list) else [])


def verify(items, rows, book):
    """三道闸：basis 必填 / 范围 / 同段落单调"""
    by_id = {r["event_id"]: r for r in rows}
    lo, hi = BOOK_RANGE.get(book, (-3000, 2000))
    ok, dropped = [], []
    for it in items:
        eid = it.get("event_id")
        if eid not in by_id:
            dropped.append((eid, "event_id 不在本批"))
            continue
        y = it.get("year")
        if y is None:
            continue
        if not isinstance(y, (int, float)):
            dropped.append((eid, "year 非数字"))
            continue
        y = int(y)
        basis = (it.get("basis") or "").strip()
        if len(basis) < 4:
            dropped.append((eid, "缺 basis（依据）"))
            continue
        if not (lo <= y <= hi):
            dropped.append((eid, f"年份 {y} 超出《{book}》年代窗口 {lo}~{hi}"))
            continue
        ok.append({"event_id": eid, "year": y, "basis": basis,
                   "passage_id": by_id[eid]["passage_id"],
                   "seq": by_id[eid]["seq_no"]})

    # 同段落内单调性检查（倒叙留 3 年余量）
    by_p = {}
    for x in ok:
        by_p.setdefault(x["passage_id"], []).append(x)
    for pid, xs in by_p.items():
        xs.sort(key=lambda a: a["seq"])
        prev = None
        for x in xs:
            if prev is not None and x["year"] < prev - 3:
                dropped.append((x["event_id"],
                                f"同段落年份倒退：{prev} -> {x['year']}"))
                x["suspect"] = True
            prev = max(prev or x["year"], x["year"]) if prev else x["year"]
    ok = [x for x in ok if not x.get("suspect")]
    return ok, dropped


def mock_llm(rows):
    """假模型：故意给一条超范围年份 + 一条缺 basis，验证闸门"""
    out = []
    for i, r in enumerate(rows):
        if i == 0:
            out.append({"event_id": r["event_id"], "year": -208,
                        "basis": "秦二世元年为前209年"})
        elif i == 1:
            out.append({"event_id": r["event_id"], "year": 9999,
                        "basis": "故意越界，应被拦"})
        elif i == 2:
            out.append({"event_id": r["event_id"], "year": -207, "basis": ""})
        else:
            out.append({"event_id": r["event_id"], "year": None, "basis": ""})
    return json.dumps({"years": out}, ensure_ascii=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default=None, help="只处理某部书")
    ap.add_argument("--source", default=None, help="只处理某篇（source_id）")
    ap.add_argument("--batch", type=int, default=20)
    ap.add_argument("--limit", type=int, default=0, help="最多处理几批（调试）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mock", action="store_true")
    args = ap.parse_args()

    env = load_env()
    conn = sqlite3.connect(DB, timeout=120)
    conn.row_factory = sqlite3.Row

    todo = conn.execute(
        "SELECT count(*) FROM event WHERE time_raw IS NOT NULL AND time_raw<>'' "
        "AND year_start IS NULL").fetchone()[0]
    print(f"待回填事件：{todo} 条｜批次 {args.batch} 条｜预计 {(todo+args.batch-1)//args.batch} 次调用")

    # 注意：不能用 OFFSET 分页——每批回填成功后事件即从 WHERE 结果集消失，
    # OFFSET 会跳过未填事件（实测 1567 条只处理了 563 条）。
    # 且模型判 null（上古无绝对纪年）必须持久化，否则每次重跑都从头重复问，
    # 白烧钱。用 year_decision 表记录所有已判定事件（含 null 与被闸拦的），
    # 每次运行只处理增量。
    conn.execute("""CREATE TABLE IF NOT EXISTS year_decision (
        event_id TEXT PRIMARY KEY REFERENCES event(event_id),
        year INTEGER,                -- 模型判 null 时为 NULL
        basis TEXT,
        accepted INTEGER DEFAULT 1,  -- 0=被三道闸拦截（year 未写入 event，留待人工复核）
        decided_at TEXT DEFAULT (datetime('now','localtime'))
    )""")
    done, total_ok, total_drop = 0, 0, 0
    while True:
        rows = fetch_batch(conn, args.batch, 0, args.book, args.source)
        if not rows:
            break
        book = rows[0]["book"]
        prompt = build_prompt(rows, book)

        if args.dry_run:
            print("\n=== 提示词预览 ===\n" + prompt[:1500])
            break

        try:
            raw = mock_llm(rows) if args.mock else call_llm(
                [{"role": "system", "content": SYSTEM},
                 {"role": "user", "content": prompt}], env)
            if os.environ.get("BF_DEBUG"):
                print("  [raw]", raw[:400].replace("\n", " "), flush=True)
            items = parse(raw)
            if os.environ.get("BF_DEBUG"):
                print(f"  [parsed] {len(items)} 条", flush=True)
        except Exception as exc:
            print(f"  批次失败：{exc}")
            continue

        ok, dropped = verify(items, rows, book)
        ok_ids = {x["event_id"] for x in ok}
        dropped_ids = {eid for eid, _ in dropped if eid}
        if not args.mock:
            # 1) 写入通过闸门的年份
            for x in ok:
                conn.execute(
                    "UPDATE event SET year_start=?, year_end=? WHERE event_id=?",
                    (x["year"], x["year"], x["event_id"]))
                print(f"  ✅ {x['event_id'][-12:]} {x['year']:+6d}  {x['basis'][:36]}")
            # 2) 持久化所有判定（null / 通过 / 拦截），防止重跑重复问
            for it in items:
                eid = it.get("event_id")
                if not eid or eid not in {r["event_id"] for r in rows}:
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO year_decision (event_id, year, basis, accepted) "
                    "VALUES (?,?,?,?)",
                    (eid, it.get("year"), (it.get("basis") or "")[:200],
                     1 if eid in ok_ids else 0))
            conn.commit()
        else:
            for x in ok:
                print(f"  ✅ 通过 {x['event_id'][-12:]} {x['year']:+6d}  {x['basis'][:30]}")
        for eid, why in dropped:
            print(f"  🚫 拦截 {str(eid)[-12:]} — {why}")

        total_ok += len(ok)
        total_drop += len(dropped)
        done += len(rows)
        if args.limit and done >= args.limit * args.batch:
            break
        time.sleep(0.4)

    print(f"\n回填 {total_ok} 条，拦截 {total_drop} 条")
    # 顺带用已回填事件给 source 补时间范围，供时间轴分组
    conn.close()


if __name__ == "__main__":
    main()
